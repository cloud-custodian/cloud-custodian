# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import time
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.stub import Stubber

from c7n.exceptions import PolicyExecutionError, PolicyValidationError

from .zpill import ACCOUNT_ID


def taggable_policy(test, query, **kw):
    data = {"name": "taggable", "resource": "aws.taggable"}
    if query is not None:
        data["query"] = query
    data.update(kw.pop("data", {}))
    return test.load_policy(data, **kw)


@pytest.mark.parametrize("query, message", [
    (None, "requires a query block"),
    ([{"non_tagged": True}], "invalid aws.taggable query item"),
    ([{"non_compliant": True, "resource_types": ["ec2:instance"]}],
     "needs exactly one of"),
    ([{"non_compliant": 123}], "query non_compliant: 123 is not of type 'boolean'"),
    ([{"resource_types": []}], "query resource_types"),
    ([{"with_tags": [{"Values": ["a"]}]}], "'Key' is a required property"),
    ([{"with_tags": [{"Key": "App", "Value": "a"}]}], "query with_tags"),
    ([{"resource_types": ["ec2:instance"]}, {"resource_types": ["ec2:volume"]}],
     "query key resource_types appears more than once"),
])
def test_taggable_query_validation(test, query, message):
    with pytest.raises(PolicyValidationError) as excinfo:
        taggable_policy(test, query)
    assert message in str(excinfo.value)


def test_taggable_has_no_actions(test):
    with pytest.raises(PolicyValidationError):
        taggable_policy(
            test, [{"non_compliant": True}],
            data={"actions": [{"type": "tag", "key": "Owner", "value": "x"}]})
    manager = taggable_policy(test, [{"non_compliant": True}]).resource_manager
    # only the actions every AWS resource gets, such as notify, and none that tag
    tag_actions = {
        "tag", "mark", "remove-tag", "untag", "unmark", "rename-tag",
        "mark-for-op", "auto-tag-user", "copy-related-tag"}
    assert not tag_actions.intersection(manager.action_registry.keys())
    assert "notify" in manager.action_registry.keys()


def test_taggable_query_params(test):
    policy = taggable_policy(test, [
        {"non_compliant": True},
        {"resource_types": ["ec2:instance", "ec2:security-group"]},
        {"with_tags": [{"Key": "App", "Values": ["Apple", "Orange"]}]},
    ])
    source = policy.resource_manager.source
    query = source.get_query_params(None)
    assert source.get_tagging_params(query) == {
        "ResourcesPerPage": 100,
        "IncludeComplianceDetails": True,
        "ExcludeCompliantResources": True,
        "ResourceTypeFilters": ["ec2:instance", "ec2:security-group"],
        "TagFilters": [{"Key": "App", "Values": ["Apple", "Orange"]}],
    }


def test_taggable_query_params_defaults(test):
    source = taggable_policy(test, [{"non_compliant": False}]).resource_manager.source
    assert source.get_tagging_params(source.get_query_params(None)) == {
        "ResourcesPerPage": 100}


def test_taggable_empty_query(test):
    # an empty query returns every tagged resource in the region
    source = taggable_policy(test, []).resource_manager.source
    assert source.get_tagging_params(source.get_query_params(None)) == {
        "ResourcesPerPage": 100}


def stubbed_tagging_client(test, source):
    client = boto3.client(
        "resourcegroupstaggingapi", region_name="us-east-1",
        aws_access_key_id="x", aws_secret_access_key="x")
    stubber = Stubber(client)
    stubber.activate()
    test.addCleanup(stubber.deactivate)
    test.patch(source, "get_client", lambda: client)
    test.patch(time, "sleep", MagicMock())
    return stubber


def test_taggable_retries_throttled_pages(test):
    policy = taggable_policy(test, [])
    stubber = stubbed_tagging_client(test, policy.resource_manager.source)
    stubber.add_client_error("get_resources", "ThrottlingException")
    stubber.add_response(
        "get_resources",
        {"ResourceTagMappingList": [{"ResourceARN": "arn:a", "Tags": []}]},
        {"ResourcesPerPage": 100})

    assert [r["ResourceARN"] for r in policy.run()] == ["arn:a"]
    stubber.assert_no_pending_responses()


def test_taggable_retries_throttled_arn_lookups(test):
    policy = taggable_policy(test, [])
    stubber = stubbed_tagging_client(test, policy.resource_manager.source)
    stubber.add_client_error("get_resources", "RequestLimitExceeded")
    stubber.add_response(
        "get_resources",
        {"ResourceTagMappingList": [{"ResourceARN": "arn:a", "Tags": []}]},
        {"ResourceARNList": ["arn:a"]})

    resources = policy.resource_manager.get_resources(["arn:a"])
    assert [r["ResourceARN"] for r in resources] == ["arn:a"]
    stubber.assert_no_pending_responses()


def test_taggable_permissions(test):
    policy = taggable_policy(test, [
        {"non_compliant": True}, {"resource_types": ["ec2:instance"]}])
    assert policy.resource_manager.get_permissions() == (
        "tag:GetResources", "organizations:DescribeEffectivePolicy")
    assert policy.get_permissions() == {
        "tag:GetResources", "organizations:DescribeEffectivePolicy"}

    # the tag policy check only runs for non_compliant queries
    policy = taggable_policy(test, [{"resource_types": ["ec2:instance"]}])
    assert policy.get_permissions() == {"tag:GetResources"}


@pytest.mark.parametrize("flight_data, code", [
    ("test_taggable_no_tag_policy", "EffectivePolicyNotFoundException"),
    ("test_taggable_no_organization", "AWSOrganizationsNotInUseException"),
])
def test_taggable_non_compliant_needs_tag_policy(test, flight_data, code):
    # Without a tag policy the query would return nothing, which looks like
    # full compliance, so the policy fails instead.
    factory = test.replay_flight_data(flight_data)
    policy = taggable_policy(
        test, [{"non_compliant": True}],
        session_factory=factory, config={"account_id": ACCOUNT_ID})
    with pytest.raises(PolicyExecutionError) as excinfo:
        policy.run()
    assert str(excinfo.value) == (
        "taggable: non_compliant needs an AWS Organizations tag policy that "
        "applies to account %s, and none applies (%s)" % (ACCOUNT_ID, code))


def test_taggable_tag_policy_check_denied(test, caplog):
    factory = test.replay_flight_data("test_taggable_tag_policy_denied")
    policy = taggable_policy(
        test, [{"non_compliant": True}],
        session_factory=factory, config={"account_id": ACCOUNT_ID})
    assert len(policy.run()) == 3
    assert "without organizations:DescribeEffectivePolicy" in caplog.text


def test_taggable_passes_query_to_api(test):
    policy = taggable_policy(test, [{"resource_types": ["ec2:instance"]}])
    source = policy.resource_manager.source
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value.build_full_result.return_value = {
        "ResourceTagMappingList": [{"ResourceARN": "arn:a", "Tags": []}]}
    test.patch(source, "get_client", lambda: client)

    assert policy.run() == [{"ResourceARN": "arn:a", "Tags": []}]
    client.get_paginator.assert_called_once_with("get_resources")
    client.get_paginator.return_value.paginate.assert_called_once_with(
        ResourcesPerPage=100, ResourceTypeFilters=["ec2:instance"])


def test_taggable_noncompliant(test):
    factory = test.replay_flight_data("test_taggable_noncompliant")
    policy = taggable_policy(
        test, [{"non_compliant": True}, {"resource_types": ["ec2:instance", "ec2:security-group"]}],
        session_factory=factory, config={"account_id": ACCOUNT_ID})

    resources = policy.run()
    # both pages of results
    assert [r["ResourceARN"].rsplit("/", 1)[1] for r in resources] == [
        "sg-0a1b2c3d4e5f60001", "i-0a1b2c3d4e5f60002", "sg-0a1b2c3d4e5f60003"]
    assert resources[1]["ComplianceDetails"]["MissingTagKeys"] == ["Owner", "Env"]


def test_taggable_value_filters(test):
    factory = test.replay_flight_data("test_taggable_noncompliant")
    policy = taggable_policy(
        test, [{"non_compliant": True}],
        data={"filters": [{"tag:Owner": "absent"}, {"tag:App": "present"}]},
        session_factory=factory, config={"account_id": ACCOUNT_ID})

    resources = policy.run()
    assert [r["ResourceARN"].rsplit("/", 1)[1] for r in resources] == [
        "i-0a1b2c3d4e5f60002"]


def test_taggable_get_resources_by_arn(test):
    policy = taggable_policy(test, [{"non_compliant": True}])
    source = policy.resource_manager.source
    client = MagicMock()
    client.get_resources.side_effect = lambda ResourceARNList: {
        "ResourceTagMappingList": [{"ResourceARN": a, "Tags": []} for a in ResourceARNList]}
    test.patch(source, "get_client", lambda: client)

    arns = ["arn:aws:sqs:us-east-1:%s:queue-%d" % (ACCOUNT_ID, i) for i in range(150)]
    resources = policy.resource_manager.get_resources(arns)
    assert [r["ResourceARN"] for r in resources] == arns
    # the api accepts at most 100 arns per call
    assert [len(c.kwargs["ResourceARNList"]) for c in client.get_resources.call_args_list] == [
        100, 50]
