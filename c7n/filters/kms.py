# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
from .core import ValueFilter
from .related import RelatedResourceFilter
from c7n.utils import type_schema


class KmsRelatedFilter(RelatedResourceFilter):
    """
    Filter a resource by its associated kms key and optionally the aliasname
    of the kms key by using 'c7n:AliasName'

    A key can have more than one alias. When filtering on 'c7n:AliasName',
    the filter matches if any of the key's aliases matches. Negated
    operators (``ne``, ``not-equal``, ``ni``, ``not-in``) match only if
    every alias passes the comparison.

    :example:

    Match a specific key alias:

        .. code-block:: yaml

            policies:
                - name: dms-encrypt-key-check
                  resource: dms-instance
                  filters:
                    - type: kms-key
                      key: "c7n:AliasName"
                      value: alias/aws/dms

    Or match against native key attributes such as ``KeyManager``, which
    more explicitly distinguishes between ``AWS`` and ``CUSTOMER``-managed
    keys. The above policy can also be written as:

        .. code-block:: yaml

            policies:
                - name: dms-aws-managed-key
                  resource: dms-instance
                  filters:
                    - type: kms-key
                      key: KeyManager
                      value: AWS
    """

    schema = type_schema(
        'kms-key', rinherit=ValueFilter.schema,
        **{'match-resource': {'type': 'boolean'},
           'operator': {'enum': ['and', 'or']}})
    RelatedResource = "c7n.resources.kms.Key"
    AnnotationKey = "matched-kms-key"
    AliasKey = "c7n:AliasName"
    NegatedOps = ('ne', 'not-equal', 'ni', 'not-in')

    def get_related(self, resources):
        resource_manager = self.get_resource_manager()
        related_ids = self.get_related_ids(resources)
        if len(related_ids) < self.FetchThreshold:
            related = resource_manager.get_resources(list(related_ids))
        else:
            related = resource_manager.resources()
        related_map = {}

        for r in related:
            # `AliasNames` is set when we fetch keys, but only for keys
            # which have aliases defined. Fall back to an empty string
            # to avoid lookup errors in filters.
            r['c7n:AliasName'] = r.get('AliasNames', ('',))[0]
            related_map[r['KeyId']] = r

        return related_map

    def get_related_ids(self, resources):
        related_ids = super().get_related_ids(resources)
        normalized_ids = set()
        for rid in related_ids:
            if rid.startswith('arn:'):  # key arn or alias arn
                if 'alias/' in rid:
                    rid = rid.rsplit(':', 1)[-1]  # alias name
                else:
                    rid = rid.rsplit('/', 1)[-1]  # key id
            if rid.startswith('alias/'):
                rid = self.alias_to_id.get(rid, rid)
            normalized_ids.add(rid)
        return normalized_ids

    def match(self, i):
        # A key may have several aliases, but 'c7n:AliasName' only holds the
        # first one. Evaluate an alias filter against each alias so that
        # the filter does not depend on alias ordering.
        aliases = i.get('AliasNames') if i is not None else None
        if not aliases or len(aliases) < 2 or self._filter_key() != self.AliasKey:
            return super().match(i)
        results = (super(KmsRelatedFilter, self).match({**i, self.AliasKey: alias})
                   for alias in aliases)
        if self.data.get('op') in self.NegatedOps:
            return all(results)
        return any(results)

    def _filter_key(self):
        if 'key' in self.data:
            return self.data['key']
        # shorthand form, e.g. {'c7n:AliasName': 'alias/foo'}
        if len(self.data) == 1:
            return next(iter(self.data))

    def process(self, resources, event=None):
        self.alias_to_id = self.key_alias_to_key_id()
        related = self.get_related(resources)
        return [r for r in resources if self.process_resource(r, related)]

    def key_alias_to_key_id(self):
        # convert key alias to key id for cache lookup
        # else cache lookup returns [] even if the key exists
        key_manager = self.get_resource_manager()
        alias_to_id = {}
        for kid, kaliases in key_manager.alias_map.items():
            alias_to_id.update({alias: kid for alias in kaliases})
        return alias_to_id
