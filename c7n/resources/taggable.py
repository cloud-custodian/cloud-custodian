# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
"""An abstract resource for any AWS resource that the tagging API can see."""

from botocore.exceptions import ClientError
from jsonschema import Draft7Validator

from c7n import query
from c7n.exceptions import PolicyExecutionError, PolicyValidationError
from c7n.manager import resources
from c7n.utils import chunks, local_session


# Each item in a taggable policy's query block is a mapping with one key.
QUERY_SCHEMAS = {
    "non_compliant": {"type": "boolean"},
    "resource_types": {
        "type": "array", "minItems": 1, "items": {"type": "string"}},
    "with_tags": {
        "type": "array",
        "minItems": 1,
        "maxItems": 50,
        "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["Key"],
            "properties": {
                "Key": {"type": "string"},
                "Values": {
                    "type": "array", "maxItems": 20, "items": {"type": "string"}},
            },
        },
    },
}


class DescribeTaggable(query.DescribeSource):

    # The maximum page size of the API.
    page_size = 100

    def get_query_params(self, query_params):
        """Merge the items of the policy's query block into one mapping."""
        params = dict(query_params or {})
        for item in self.manager.data.get("query", ()):
            params.update(item)
        return params

    def get_tagging_params(self, query):
        params = {"ResourcesPerPage": self.page_size}
        if query.get("non_compliant"):
            params["IncludeComplianceDetails"] = True
            params["ExcludeCompliantResources"] = True
        if query.get("resource_types"):
            params["ResourceTypeFilters"] = query["resource_types"]
        if query.get("with_tags"):
            params["TagFilters"] = query["with_tags"]
        return params

    def get_client(self):
        return local_session(self.manager.session_factory).client(
            "resourcegroupstaggingapi", region_name=self.manager.config.region)

    def check_tag_policy(self):
        """Fail when no tag policy applies to the account.

        Without a tag policy, a non_compliant query finds nothing, and the
        empty result looks like every resource complies.
        """
        client = local_session(self.manager.session_factory).client("organizations")
        try:
            self.manager.retry(
                client.describe_effective_policy, PolicyType="TAG_POLICY")
        except ClientError as e:
            code = e.response["Error"]["Code"]
            if code in (
                    "EffectivePolicyNotFoundException",
                    "AWSOrganizationsNotInUseException"):
                raise PolicyExecutionError(
                    "%s: non_compliant needs an AWS Organizations tag policy that "
                    "applies to account %s, and none applies (%s)" % (
                        self.manager.data["name"],
                        self.manager.config.account_id, code))
            if code != "AccessDeniedException":
                raise
            self.manager.log.warning(
                "%s: cannot check for a tag policy on account %s without "
                "organizations:DescribeEffectivePolicy. If no tag policy applies, "
                "non_compliant returns no resources." % (
                    self.manager.data["name"], self.manager.config.account_id))

    def resources(self, query_params):
        if query_params.get("non_compliant"):
            self.check_tag_policy()
        paginator = self.get_client().get_paginator("get_resources")
        paginator.PAGE_ITERATOR_CLS = query.RetryPageIterator
        results = paginator.paginate(**self.get_tagging_params(query_params))
        return results.build_full_result().get("ResourceTagMappingList", [])

    def get_resources(self, ids, cache=True):
        client = self.get_client()
        results = []
        for arns in chunks(ids, self.page_size):
            response = self.manager.retry(
                client.get_resources, ResourceARNList=arns)
            results.extend(response.get("ResourceTagMappingList", []))
        return results

    def augment(self, resources):
        return resources


@resources.register("taggable")
class Taggable(query.QueryResourceManager):
    """Any AWS resource that the Resource Groups Tagging API can see.

    This resource queries across resource types, so one policy can find
    resources in many services. The API filters on the server, through
    the policy's ``query`` block. The block is required, and each item in
    it is a mapping with one key:

    - ``non_compliant`` (boolean): return only resources that do not
      comply with the AWS Organizations tag policy on the account. The
      tag policy can be in reporting mode. Each resource then carries
      ``ComplianceDetails``, which lists its missing and noncompliant keys.
    - ``resource_types`` (list): return only these resource types, in the
      ``service:type`` form of the tagging API, for example ``ec2:instance``.
    - ``with_tags`` (list): return only resources with these tags. Each
      entry has a ``Key`` and an optional list of ``Values``. A resource
      matches an entry if it has the key with any of the values.

    Each key can appear once. An empty block, ``query: []``, returns every
    tagged resource in the region.

    **Prerequisites for non_compliant**

    ``non_compliant`` reports against AWS Organizations tag policies. Before
    you use it:

    1. Make sure the account is a member of an organization.
    2. Enable tag policies in AWS Organizations.
    3. Attach a tag policy that applies to the account. Reporting mode is
       enough. The policy does not need to enforce anything.

    When ``non_compliant`` is set, Custodian checks for a tag policy first.
    If no tag policy applies to the account, the policy fails with an error.
    Without the check, the query returns no resources, which looks like full
    compliance. The check needs ``organizations:DescribeEffectivePolicy``.
    Without that permission, Custodian logs a warning and runs the query.

    AWS evaluates only the tag keys that the tag policy defines. It does not
    report a resource with no tags at all as noncompliant.

    Each result is a tagging API record: ``ResourceARN``, ``Tags`` and,
    with ``non_compliant``, ``ComplianceDetails``. Custodian filters work
    on these records, for example ``tag:Owner: absent``.

    This resource is read only. It has no actions that change resources.
    To change a resource, use a policy on its resource type.

    The tagging API returns only resources that have a tag, or had one
    before. A resource that never had a tag is not in its results.

    :example:

    Find EC2 instances and security groups that break the tag policy
    of the account:

    .. code-block:: yaml

      policies:
        - name: taggable-non-compliant
          resource: aws.taggable
          query:
            - non_compliant: true
            - resource_types: [ec2:instance, ec2:security-group]

    :example:

    Find resources with any of three App values and no Owner tag:

    .. code-block:: yaml

      policies:
        - name: taggable-app-owner
          resource: aws.taggable
          query:
            - with_tags:
                - Key: App
                  Values: [Apple, Orange, Grapefruit]
          filters:
            - tag:Owner: absent
    """

    source_mapping = {"describe": DescribeTaggable}

    class resource_type(query.TypeInfo):
        service = "resourcegroupstaggingapi"
        permission_prefix = "tag"
        id = name = arn = "ResourceARN"

    permissions = ("tag:GetResources",)

    def get_permissions(self):
        params = self.source.get_query_params(None)
        if params.get("non_compliant"):
            return self.permissions + ("organizations:DescribeEffectivePolicy",)
        return self.permissions

    def validate(self):
        if "query" not in self.data:
            raise PolicyValidationError(
                "%s: aws.taggable requires a query block, valid keys are %s" % (
                    self.data["name"], ", ".join(sorted(QUERY_SCHEMAS))))
        seen = set()
        for item in self.data["query"]:
            if len(item) != 1 or next(iter(item)) not in QUERY_SCHEMAS:
                raise PolicyValidationError(
                    "%s: invalid aws.taggable query item %s, each item needs "
                    "exactly one of %s" % (
                        self.data["name"], item, ", ".join(sorted(QUERY_SCHEMAS))))
            key, value = next(iter(item.items()))
            if key in seen:
                raise PolicyValidationError(
                    "%s: aws.taggable query key %s appears more than once" % (
                        self.data["name"], key))
            seen.add(key)
            error = next(
                Draft7Validator(QUERY_SCHEMAS[key]).iter_errors(value), None)
            if error is not None:
                raise PolicyValidationError(
                    "%s: invalid aws.taggable query %s: %s" % (
                        self.data["name"], key, error.message))
        return self
