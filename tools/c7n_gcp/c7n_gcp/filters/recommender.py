# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
"""
GCP Recommender filters
"""
import json
from pathlib import Path

import jmespath

from c7n.exceptions import PolicyValidationError
from c7n.filters.core import Filter
from c7n.utils import local_session, type_schema

from c7n_gcp.provider import resources as gcp_resources


RECOMMENDER_DATA_PATH = Path(__file__).parent / "recommender.json"
_RECOMMENDER_DATA = None


def get_recommender_data():
    global _RECOMMENDER_DATA
    if _RECOMMENDER_DATA is None:
        with open(RECOMMENDER_DATA_PATH) as fh:
            _RECOMMENDER_DATA = json.load(fh)
    return _RECOMMENDER_DATA


class RecommenderFilter(Filter):
    """Use GCP Resource Recommendations to filter resources

    for a complete list and applicable resource types see
    https://cloud.google.com/recommender/docs/recommenders

    ie. find idle compute disks to snapshot and delete.

    :example:

    .. code-block:: yaml

      policies:
        - name: gcp-unused-disk
          resource: gcp.disk
          filters:
           - type: recommend
             id: google.compute.disk.IdleResourceRecommender
          actions:
           - snapshot
           - delete

    """
    schema = type_schema(
        "recommend",
        id={"type": "string"},
        # state={'enum': ['ACTIVE', 'CLAIMED', 'SUCCEEDED', 'FAILED', 'DISMISSED']}
        # sub_type={'enum': 'string'}
        required=("id",),
    )
    schema_alias = True
    annotation_key = 'c7n:recommend'

    def get_permissions(self):
        rec_id = self.data.get("id")
        if not rec_id:
            return []
        prefix = get_recommender_data().get(rec_id, {}).get("permission_prefix")
        if not prefix:
            return []
        return [prefix + ".get", prefix + ".list"]

    def validate(self):
        rtype = "gcp.%s" % self.manager.type
        rec_id = self.data["id"]
        all_recs = get_recommender_data()

        if rec_id not in all_recs or all_recs[rec_id].get('resource', '') != rtype:
            valid_ids = {r["id"] for r in all_recs.values() if r.get("resource") == rtype}
            raise PolicyValidationError(
                f"recommendation id:{rec_id} is not valid for {rtype}, valid: {valid_ids}"
            )

        self.rec_info = all_recs[rec_id]

    def process(self, resources, event=None):
        session = local_session(self.manager.session_factory)
        recommendations = self.get_recommendations(session, resources)
        return self.match_resources(recommendations, resources)

    def get_recommendations(self, session, resources):
        client = session.client(
            "recommender", "v1", "projects.locations.recommenders.recommendations"
        )
        project = session.get_default_project()
        regions = self.get_regions(resources)

        recommends = []
        for r in regions:
            parent = (
                f"projects/{project}/locations/{r}/recommenders/{self.rec_info['id']}"
            )
            for page in client.execute_paged_query("list", {"parent": parent}):
                recommends.extend(page.get('recommendations', []))
        return recommends

    def match_resources(self, recommends, resources):
        rec_query = jmespath.compile('content.operationGroups[].operations[].resource')
        # Some resource operations are about creating new resources, ie snapshot disk
        # before delete; leave those out to focus on extant resources.
        rec_ids = [
            (rec, {rid for rid in rec_query.search(rec) or [] if "$" not in rid})
            for rec in recommends
        ]
        # A resource can match several recommendations; return it once, with all of
        # them in its annotation.
        results = []
        for resource in resources:
            matched = [rec for rec, rids in rec_ids if any(self.match_ids(rids, [resource]))]
            if matched:
                resource.setdefault(self.annotation_key, []).extend(matched)
                results.append(resource)
        return results

    def match_ids(self, rids, resources):
        # Recommendation resources are full resource names, ie.
        # //compute.googleapis.com/projects/p/global/images/name. Compare the
        # path after the service host with the whole of one of a resource's
        # names, or the end of one after a "/", never a substring: image "foo"
        # must not match image "foo-arm".
        paths = {r.split("/", 3)[-1] for r in rids}
        for r in resources:
            for name in self.resource_names(r):
                if any(name == p or name.endswith("/" + p) for p in paths):
                    yield r
                    break

    def resource_names(self, resource):
        """The names a resource goes by, for matching recommendations to it.

        Its name and selfLink, by default. A resource type whose recommendations
        name it some other way registers a subclass that overrides this.
        """
        return [
            name for name in (resource.get("name"), resource.get("selfLink"))
            if isinstance(name, str)
        ]

    def get_regions(self, resources):
        locator = self.manager.resource_type._get_location
        return list(set([locator(r) for r in resources]))

    @classmethod
    def register_resources(klass, registry, resource_class):
        data = get_recommender_data()
        rtype = "gcp.%s" % resource_class.type
        for rec in data.values():
            if rec.get("resource") == rtype:
                existing = resource_class.filter_registry.get("recommend")
                if existing and existing is not klass:
                    continue
                resource_class.filter_registry.register("recommend", klass)


gcp_resources.subscribe(RecommenderFilter.register_resources)
