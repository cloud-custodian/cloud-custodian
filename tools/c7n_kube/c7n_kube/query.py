# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

import logging

from c7n.actions import ActionRegistry
from c7n.exceptions import PolicyExecutionError, PolicyValidationError
from c7n.filters import FilterRegistry
from c7n.manager import ResourceManager
from c7n.query import sources
from c7n.utils import local_session

log = logging.getLogger("custodian.k8s.query")


class ResourceQuery:
    def __init__(self, session_factory):
        self.session_factory = session_factory

    def filter(self, resource_manager, **params):
        m = resource_manager.resource_type
        session = local_session(self.session_factory)
        client = session.client(m.group, m.version)

        enum_op, path, extra_args = m.enum_spec
        if extra_args:
            params.update(extra_args)
        return self._invoke_client_enum(client, enum_op, params, path)

    def _invoke_client_enum(self, client, enum_op, params, path):
        items = []
        params = dict(params)
        first = True
        # Deliberately unbounded, for consistency with c7n/query.py's own
        # AWS paginator (which also has no page cap).
        while True:
            res = getattr(client, enum_op)(**params)
            if not isinstance(res, dict):
                res = res.to_dict()
            if path and path in res:
                items.extend(res[path])
            elif first:
                # No path in the first response: return it unchanged (non-list
                # response shape).
                return res
            else:
                # A later page without the expected shape fails loud rather than
                # silently dropping the items already accumulated from earlier pages.
                raise PolicyExecutionError(
                    f"unexpected response on page after the first (missing "
                    f"{path!r}); {len(items)} item(s) already fetched would "
                    f"be silently dropped"
                )
            first = False
            metadata = res.get("metadata") or {}
            # .to_dict() renames the wire-format key "continue" (a reserved
            # word) to "_continue"; a raw dict response that never passed
            # through .to_dict() keeps the real wire key. Check both.
            token = metadata.get("continue") or metadata.get("_continue")
            if not token:
                return items
            params["_continue"] = token


@sources.register("describe-kube")
class DescribeSource:
    def __init__(self, manager):
        self.manager = manager
        self.query = ResourceQuery(manager.session_factory)

    def get_resources(self, query):
        if query is None:
            query = {}
        return self.query.filter(self.manager, **query)

    def get_permissions(self):
        return ()

    def augment(self, resources):
        return resources


class QueryMeta(type):
    """metaclass to have consistent action/filter registry for new resources."""

    def __new__(cls, name, parents, attrs):
        if "filter_registry" not in attrs:
            attrs["filter_registry"] = FilterRegistry("%s.filters" % name.lower())
        if "action_registry" not in attrs:
            attrs["action_registry"] = ActionRegistry("%s.actions" % name.lower())

        return super(QueryMeta, cls).__new__(cls, name, parents, attrs)


class QueryResourceManager(ResourceManager, metaclass=QueryMeta):
    def __init__(self, ctx, data):
        super(QueryResourceManager, self).__init__(ctx, data)
        self.source = self.get_source(self.source_type)

    def get_permissions(self):
        return ()

    def get_source(self, source_type):
        return sources.get(source_type)(self)

    def get_client(self):
        client = local_session(self.session_factory).client(
            self.resource_type.group, self.resource_type.version
        )
        return client

    def get_model(self):
        return self.resource_type

    def get_cache_key(self, query):
        return {
            "resource": self.__class__.__name__,
            "source_type": self.source_type,
            "query": query,
        }

    @property
    def source_type(self):
        return self.data.get("source", "describe-kube")

    def get_resource_query(self):
        """Flatten the policy ``query`` into kwargs for the list operation.

        ``query`` is a list of dicts (a single dict is also accepted) whose
        keys are list-call arguments of the kubernetes client, e.g.
        ``field_selector`` or ``label_selector``. Fragments are merged in
        order, so on key collisions the last fragment wins.
        """
        raw = self.data.get("query")
        if not raw:
            return {}
        if isinstance(raw, dict):
            raw = [raw]
        merged = {}
        for part in raw:
            merged.update(part)
        return merged

    def resources(self, query=None):
        q = query or self.get_resource_query()
        key = self.get_cache_key(q)
        resources = None
        if self._cache.load():
            resources = self._cache.get(key)
            if resources:
                self.log.debug(
                    "Using cached %s: %d"
                    % (
                        "%s.%s" % (self.__class__.__module__, self.__class__.__name__),
                        len(resources),
                    )
                )
        if resources is None:
            resources = self.augment(self.source.get_resources(q))
            self._cache.save(key, resources)
        return self.filter_resources(resources)

    def augment(self, resources):
        return resources


class CustomResourceQueryManager(QueryResourceManager, metaclass=QueryMeta):
    def get_resource_query(self):
        custom_resource = self.data["query"][0]
        return {
            "version": custom_resource["version"],
            "group": custom_resource["group"],
            "plural": custom_resource["plural"],
        }

    def validate(self):
        required_keys = {"group", "version", "plural"}
        if "query" not in self.data:
            raise PolicyValidationError(
                "Custom resources require query in policy with only "
                + "group, version, and plural attributes"
            )
        if set(list(self.data.get("query", [])[0].keys())) != required_keys:
            raise PolicyValidationError(
                "Custom resources require query in policy with only "
                + "group, version, and plural attributes"
            )
        return self


class TypeMeta(type):
    def __repr__(cls):
        return "<TypeInfo group:%s version:%s>" % (cls.group, cls.version)


class TypeInfo(metaclass=TypeMeta):
    group = None
    canonical_group = None
    version = None
    enum_spec = ()
    namespaced = True
    id = "metadata.uid"
    name = "metadata.name"


class CustomTypeInfo(TypeInfo, metaclass=TypeMeta):
    group = "CustomObjects"
    canonical_group = None
    version = ""
    enum_spec = ("list_cluster_custom_object", "items", None)
