# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
"""Most tags tests within their corresponding resource tags, we use this
module to test some universal tagging infrastructure not directly exposed.
"""
import os
import time
import jsonschema
from datetime import datetime
from freezegun import freeze_time
from unittest.mock import MagicMock, call, patch

from botocore.exceptions import ClientError

from c7n import tags as tagmod
from c7n.tags import universal_retry, coalesce_copy_user_tags
from c7n.exceptions import PolicyExecutionError, PolicyValidationError
from c7n.utils import FormatDate, yaml_load

from .common import BaseTest

import pytest
from pytest_terraform import terraform


@pytest.mark.audited
@terraform('tag_action_filter_call')
def test_tag_action_filter_call(test, tag_action_filter_call):
    aws_region = 'us-east-1'
    session_factory = test.replay_flight_data('test_action_filter_call', region=aws_region)

    p = test.load_policy(
        {
            'name': 'delete_marked_for_op_tag',
            'resource': 'ec2',
            'filters': [
                {
                    'State.Name': 'running'
                },
                {
                    'type': 'marked-for-op',
                    'tag': 'action_tag',
                    'op': 'stop'
                }
            ],
            'actions': ['stop'],
        },
        session_factory=session_factory,
        config={'region': aws_region},
    )

    resources = p.run()
    test.assertEqual(len(resources), 1)

    stopped_ec2_instance_id = tag_action_filter_call['aws_instance.past_stop.id']
    if test.recording:
        time.sleep(0.25)
    ec2 = session_factory().resource('ec2')
    instance = ec2.Instance(stopped_ec2_instance_id)
    test.assertEqual(instance.state['Name'], 'stopping')


class TagInterpolationTest(BaseTest):
    def __tag_interpolation_helper(self, resource_name, resources):

        mock_factory = MagicMock()
        mock_factory.region = 'us-east-1'

        create_tags = mock_factory().client(resource_name).create_tags

        tag_resources = mock_factory().client('resourcegroupstaggingapi').tag_resources
        tag_resources.return_value = {}

        policy = self.load_policy(
            {
                "name": "test-tag-interpolation",
                "resource": resource_name,
                "actions": [
                    {
                        "type": "tag",
                        "tags": {
                            "tag_account_id": "{account_id}",
                            "tag_now": "{now}",
                            "tag_region": "{region}",
                        },
                    }
                ],
            },
            session_factory=mock_factory,
        )
        policy.expand_variables(policy.get_variables())
        policy.resource_manager.actions[0].process(resources)

        return (create_tags, tag_resources)

    @freeze_time("2022-06-27 12:34:56")
    def test_ec2_tag_interpolation(self):
        (create_tags, _) = self.__tag_interpolation_helper(
            'ec2', [{'InstanceId': 'i-12345'}]
        )
        create_tags.assert_called_once_with(
            Resources=['i-12345'],
            Tags=[
                {'Key': 'tag_account_id', 'Value': self.account_id},
                {'Key': 'tag_now', 'Value': '2022-06-27 12:34:56'},
                {'Key': 'tag_region', 'Value': 'us-east-1'},
            ],
            DryRun=False,
        )

    @freeze_time("2022-06-27 12:34:56")
    def test_rds_tag_interpolation(self):
        (_, tag_resources) = self.__tag_interpolation_helper(
            'rds', [{'DBInstanceIdentifier': 'xxx', 'DBInstanceArn': 'arn:xxx'}]
        )
        tag_resources.assert_called_once_with(
            ResourceARNList=['arn:xxx'],
            Tags={
                'tag_account_id': self.account_id,
                'tag_now': '2022-06-27 12:34:56',
                'tag_region': 'us-east-1',
            },
        )

    @freeze_time("2022-06-27 12:34:56")
    def test_kms_key_tag_interpolation(self):
        (_, tag_resources) = self.__tag_interpolation_helper(
            'kms-key', [{'KeyId': 'xxx', 'Arn': 'arn:xxx'}]
        )
        tag_resources.assert_called_once_with(
            ResourceARNList=['arn:xxx'],
            Tags={
                'tag_account_id': self.account_id,
                'tag_now': '2022-06-27 12:34:56',
                'tag_region': 'us-east-1',
            },
        )


class UniversalTagTest(BaseTest):

    def test_auto_tag_registration(self):
        try:
            self.load_policy({
                'name': 'sfn-auto',
                'resource': 'step-machine',
                'mode': {'type': 'cloudtrail',
                         'events': [{'ids': 'some', 'source': 'thing', 'event': 'wicked'}]},
                'actions': [{'type': 'auto-tag-user', 'tag': 'creator'}]})
        except Exception as e:
            self.fail('auto-tag policy failed to load %s' % e)

    def test_universal_augment_resource_missing_tags(self):
        session_factory = self.replay_flight_data('test_tags_universal_augment_missing_tags')
        cache_cluster_id = 'arn:aws:elasticache:us-east-1:644160558196:cluster:test'
        client = session_factory().client('elasticache')
        tags = client.list_tags_for_resource(ResourceName=cache_cluster_id)
        self.assertEqual(len(tags['TagList']), 0)
        policy = self.load_policy(
            {
                'name': 'elasticache-no-tags',
                'resource': 'cache-cluster',
                'filters': [
                    {'CacheClusterId': 'test'}
                ]
            },
            session_factory=session_factory
        )
        results = policy.run()
        self.assertTrue('Tags' in results[0])

    def test_retry_no_error(self):
        mock = MagicMock()
        mock.side_effect = [{"Result": 42}]
        self.assertEqual(universal_retry(mock, []), {"Result": 42})
        mock.assert_called_once()

    def test_retry_failure_reduced_set(self):
        sleep = MagicMock()
        self.patch(time, "sleep", sleep)
        method = MagicMock()
        method.side_effect = [
            {"FailedResourcesMap": {"arn:abc": {"ErrorCode": "ThrottlingException"}}},
            {"Result": 32},
        ]
        self.assertEqual(
            universal_retry(method, ["arn:abc", "arn:def"]), {"Result": 32}
        )
        sleep.assert_called_once()
        self.assertTrue(
            method.call_args_list == [
                call(ResourceARNList=["arn:abc", "arn:def"]),
                call(ResourceARNList=["arn:abc"]),
            ]
        )

    def test_retry_pass_error(self):
        method = MagicMock()
        method.side_effect = [
            {"FailedResourcesMap": {"arn:abc": {"ErrorCode": "PermissionDenied"}}}
        ]
        self.assertRaises(Exception, universal_retry, method, ["arn:abc"])

    def test_mark_for_op_deprecations(self):
        policy = self.load_policy({
            'name': 'dep-test',
            'resource': 'ec2',
            'actions': [{'type': 'mark-for-op', 'op': 'stop'}]})

        self.assertDeprecation(policy, """
            policy 'dep-test'
              actions:
                mark-for-op: optional fields deprecated (one of 'hours' or 'days' must be specified)
            """)

    def test_unmark_deprecations(self):
        policy = self.load_policy({
            'name': 'dep-test',
            'resource': 'ec2',
            'filters': [{'tag:foo': 'exists'}],
            'actions': [{'type': 'unmark', 'tags': ['foo']}]})

        self.assertDeprecation(policy, """
            policy 'dep-test'
              actions:
                remove-tag: alias 'unmark' has been deprecated
            """)


class MarkForOpTimezoneTest(BaseTest):

    def mark_policy(self, **action):
        return self.load_policy({
            'name': 'mark-tz',
            'resource': 'ec2',
            'actions': [dict(type='mark-for-op', op='stop', **action)]})

    @freeze_time("2026-11-17 20:00:00")
    def test_mark_for_op_tz_names(self):
        # use a non utc local zone, so falling back to it shows in the stamp
        with patch.dict(os.environ, {'TZ': 'America/New_York'}):
            for tz, days, hours, expected in [
                ('Asia/Tokyo', 0, 1, '2026/11/18 0600 JST'),
                ('Asia/Tokyo', 1, 0, '2026/11/19'),
                ('UTC', 0, 1, '2026/11/17 2100 UTC'),
                ('jst', 0, 1, '2026/11/18 0600 JST'),
            ]:
                policy = self.mark_policy(tz=tz, days=days, hours=hours)
                action = policy.resource_manager.actions[0]
                self.assertEqual(
                    action.get_config_values()['action_date'], expected)

    def test_mark_for_op_invalid_tz(self):
        with self.assertRaisesRegex(
                PolicyValidationError, 'Invalid timezone specified not-a-zone'):
            self.mark_policy(tz='not-a-zone', hours=1)
        with self.assertRaisesRegex(
                PolicyValidationError, 'Invalid timezone specified'):
            self.mark_policy(tz='', hours=1)

    def test_marked_for_op_tz_validation(self):
        def marked_policy(tz):
            return self.load_policy({
                'name': 'marked-tz',
                'resource': 'ec2',
                'filters': [{'type': 'marked-for-op', 'op': 'stop', 'tz': tz}]})

        for tz in ('utc', 'UTC', 'Asia/Tokyo'):
            marked_policy(tz)
        with self.assertRaisesRegex(
                PolicyValidationError, "Invalid timezone specified 'not-a-zone'"):
            marked_policy('not-a-zone')


class CoalesceCopyUserTags(BaseTest):
    def test_copy_bool_user_tags(self):
        tags = [{'Key': 'test-key', 'Value': 'test-value'}]
        resource = {
            'Tags': tags
        }

        copy_tags = True
        user_tags = []

        final_tags = coalesce_copy_user_tags(resource, copy_tags, user_tags)
        self.assertEqual(final_tags, tags)

        copy_tags = False
        user_tags = {'test-key-1': 'test-value'}

        final_tags = coalesce_copy_user_tags(resource, copy_tags, user_tags)
        self.assertEqual(final_tags, [{'Key': 'test-key-1', 'Value': 'test-value'}])

    def test_copy_list_user_tags(self):
        tags = [
            {
                'Key': 'test-key-1',
                'Value': 'test-value'
            },
            {
                'Key': 'test-key',
                'Value': 'test-value'
            }
        ]
        resource = {
            'Tags': tags
        }

        copy_tags = ['test-key-1']
        user_tags = []

        final_tags = coalesce_copy_user_tags(resource, copy_tags, user_tags)
        self.assertEqual(final_tags, [{'Key': 'test-key-1', 'Value': 'test-value'}])

    def test_copy_asterisk_user_tags(self):
        tags = [
            {
                'Key': 'test-key-1',
                'Value': 'test-value'
            },
            {
                'Key': 'test-key',
                'Value': 'test-value'
            }
        ]

        resource = {
            'Tags': tags
        }

        copy_tags = ['*']
        user_tags = []
        final_tags = coalesce_copy_user_tags(resource, copy_tags, user_tags)
        self.assertEqual(final_tags, tags)

    def test_empty_resource_tags(self):
        resource = {}
        copy_tags = ['test-key-1']
        user_tags = {'user-key': 'test-value'}
        final_tags = coalesce_copy_user_tags(resource, copy_tags, user_tags)
        self.assertEqual(final_tags, [{'Key': 'user-key', 'Value': 'test-value'}])

    def test_copy_user_tags_conflict(self):
        tags = [
            {
                'Key': 'test-key-1',
                'Value': 'test-value'
            },
            {
                'Key': 'test-key',
                'Value': 'test-value'
            }
        ]

        resource = {
            'Tags': tags
        }

        copy_tags = ['*']
        user_tags = [{'Key': 'test-key', 'Value': 'test-value-user'}]
        final_tags = coalesce_copy_user_tags(resource, copy_tags, user_tags)
        self.assertEqual(len(final_tags), 2)
        self.assertTrue({'Key': 'test-key-1', 'Value': 'test-value'} in final_tags)
        self.assertTrue({'Key': 'test-key', 'Value': 'test-value-user'} in final_tags)

    def test_empty_response(self):
        resource = {}
        user_tags = {}
        copy_tags = []
        final_tags = coalesce_copy_user_tags(resource, copy_tags, user_tags)
        self.assertEqual(final_tags, [])


class CopyRelatedResourceTag(BaseTest):
    def test_copy_related_resource_tag_all(self):
        session_factory = self.replay_flight_data("test_tags_copy_related_resource_tags_all")
        p = self.load_policy(
            {
                "name": "copy-related-resource-tags-snapshots-volumes",
                "resource": "ebs-snapshot",
                "filters": [
                    {
                        "Tags": "empty"
                    }
                ],
                "actions": [
                    {
                        "type": "copy-related-tag",
                        "resource": "ebs",
                        "key": "VolumeId",
                        "tags": "*"
                    }
                ]
            },
            session_factory=session_factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        client = session_factory().client('ec2', 'us-east-1')

        snap = client.describe_snapshots(SnapshotIds=[resources[0]['SnapshotId']])['Snapshots']
        vol = client.describe_volumes(VolumeIds=[resources[0]['VolumeId']])['Volumes']

        self.assertEqual(snap[0]['Tags'], vol[0]['Tags'])

    def test_copy_related_resource_tag_partial(self):
        session_factory = self.replay_flight_data("test_tags_copy_related_resource_tag_partial")
        p = self.load_policy(
            {
                "name": "copy-related-resource-tags-snapshots-volumes",
                "resource": "ebs-snapshot",
                "filters": [
                    {
                        "Tags": "empty"
                    }
                ],
                "actions": [
                    {
                        "type": "copy-related-tag",
                        "resource": "ebs",
                        "key": "VolumeId",
                        "tags": [
                            "tag1",
                            "tag3"
                        ]
                    }
                ]
            },
            session_factory=session_factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        client = session_factory().client('ec2', 'us-east-1')

        snap = client.describe_snapshots(SnapshotIds=[resources[0]['SnapshotId']])['Snapshots']
        vol = client.describe_volumes(VolumeIds=[resources[0]['VolumeId']])['Volumes']

        vol_tags = {t['Key']: t['Value'] for t in vol[0]['Tags']}
        snap_tags = {t['Key']: t['Value'] for t in snap[0]['Tags']}

        self.assertFalse(vol_tags == snap_tags)

        self.assertEqual(snap_tags['tag1'], vol_tags['tag1'])
        self.assertEqual(snap_tags['tag3'], vol_tags['tag3'])

        self.assertTrue(vol_tags['tag2'])
        self.assertFalse(snap_tags.get('tag2'))

    def test_copy_related_resource_tag_missing(self):
        session_factory = self.replay_flight_data("test_tags_copy_related_resource_tag_missing")
        p = self.load_policy(
            {
                "name": "copy-related-resource-tags-snapshots-volumes",
                "resource": "ebs-snapshot",
                "actions": [
                    {
                        "type": "copy-related-tag",
                        "resource": "ebs",
                        "key": "VolumeId",
                        "skip_missing": False,
                        "tags": [
                            "*"
                        ]
                    }
                ]
            },
            session_factory=session_factory
        )

        with self.assertRaises(PolicyExecutionError):
            p.run()

    def test_copy_related_resource_tag_validate(self):
        p = self.load_policy(
            {
                "name": "copy-related-resource-tags-snapshots-volumes",
                "resource": "ebs-snapshot",
                "actions": [
                    {
                        "type": "copy-related-tag",
                        "resource": "ebs",
                        "key": "VolumeId",
                        "skip_missing": False,
                        "tags": [
                            "*"
                        ]
                    }
                ]
            }
        )
        self.assertFalse(p.validate())

        policy = {
            "name": "copy-related-resource-tags-snapshots-volumes",
            "resource": "ebs-snapshot",
            "actions": [
                {
                    "type": "copy-related-tag",
                    "resource": "not-a-resource",
                    "key": "VolumeId",
                    "skip_missing": False,
                    "tags": [
                        "*"
                    ]
                }
            ]
        }
        self.assertRaises(PolicyValidationError, self.load_policy, policy)

    def test_copy_related_tag_empty(self):
        # check the case where the related expression doesn't return
        # value.
        output = self.capture_logging('custodian.actions')
        session_factory = self.replay_flight_data(
            'test_copy_related_resource_tag_empty')
        client = session_factory().client('ec2')
        p = self.load_policy({
            'name': 'copy-related-ec2',
            'resource': 'aws.eni',
            'actions': [{
                'type': 'copy-related-tag',
                'resource': 'ec2',
                'skip_missing': True,
                'key': 'Attachment.InstanceId',
                'tags': '*'}]},
            session_factory=session_factory)
        p.run()
        if self.recording:
            time.sleep(3)
        nics = client.describe_network_interfaces(
            NetworkInterfaceIds=['eni-0e1324ba169ed7b2f'])['NetworkInterfaces']
        self.assertEqual(
            nics[0]['TagSet'],
            [{'Key': 'Env', 'Value': 'Dev'},
             {'Key': 'Origin', 'Value': 'Home'}])
        self.assertEqual(
            output.getvalue().strip(),
            'Tagged 1 resources from related, missing-skipped 1 unchanged 0')

    def test_copy_related_resource_tag_multi_ref(self):
        session_factory = self.replay_flight_data('test_copy_related_resource_tag_multi_ref')
        client = session_factory().client('ec2')

        result = client.describe_volumes()['Volumes']
        self.assertEqual(len(result), 1)
        vol = result[0]

        self.assertEqual(vol['Tags'], [{'Key': 'test', 'Value': 'test'}])

        policy = """
        name: copy-tags-from-ebs-volume-to-snapshot
        resource: ebs-snapshot
        filters:
          - type: value
            key: Tags
            value: empty
        actions:
          - type: copy-related-tag
            resource: ebs
            skip_missing: True
            key: VolumeId
            tags: '*'
        """

        p = self.load_policy(yaml_load(policy), session_factory=session_factory)

        resources = p.run()

        self.assertEqual(len(resources), 3)

        if self.recording:
            time.sleep(10)

        all_snaps = client.describe_snapshots(OwnerIds=['self'])['Snapshots']

        self.assertEqual(len(all_snaps), 3)

        tagged_snaps = [e for e in all_snaps if e['VolumeId'] == vol['VolumeId']]
        untagged_snaps = [e for e in all_snaps if e['VolumeId'] != vol['VolumeId']]

        self.assertEqual(len(tagged_snaps), 2)
        self.assertEqual(tagged_snaps[0]['Tags'], vol['Tags'])
        self.assertEqual(tagged_snaps[1]['Tags'], vol['Tags'])

        self.assertEqual(len(untagged_snaps), 1)
        self.assertTrue('Tags' not in untagged_snaps[0].keys())

    def test_copy_related_tag_resourcegroupstaggingapi(self):
        session_factory = self.replay_flight_data("test_copy_related_tag_resourcegroupstaggingapi")
        ec2_client = session_factory().client("ec2")
        policy = {
            "name": "copy-tags-from-tags",
            "resource": "aws.ec2",
            "filters": [
                {
                    "type": "value",
                    "key": "tag:test-tag",
                    "value": "absent"
                },
            ],
            "actions": [
                {
                    "type": "copy-related-tag",
                    "resource": "resourcegroupstaggingapi",
                    "key": "tag:Foo",
                    "tags": "*"
                }
            ]
        }
        policy = self.load_policy(policy, session_factory=session_factory)
        resources = policy.run()
        self.assertEqual(len(resources), 1)
        tags = ec2_client.describe_tags(
            Filters=[
                {
                    "Name": "resource-id",
                    "Values": [resources[0]['InstanceId']]
                }
            ]
        )
        found = False
        for t in tags["Tags"]:
            if t['Key'] == 'test-tag':
                found = True
        self.assertTrue(found)

    def test_copy_related_tag_resourcegroupstaggingapi_batches(self):
        # GetResources accepts between 1 and 100 arns per call
        policy = self.load_policy({
            "name": "copy-tags-from-tags",
            "resource": "aws.ec2",
            "actions": [{
                "type": "copy-related-tag",
                "resource": "resourcegroupstaggingapi",
                "key": "tag:Foo",
                "tags": "*"
            }]
        })
        action = policy.resource_manager.actions[0]
        client = MagicMock()
        client.get_resources.side_effect = lambda ResourceARNList: {
            "ResourceTagMappingList": [
                {"ResourceARN": arn, "Tags": [{"Key": "App", "Value": arn}]}
                for arn in ResourceARNList]}
        arns = ["arn:aws:sqs:us-east-1:123456789012:q%d" % i for i in range(250)]

        with patch.object(tagmod.utils, "local_session") as local_session:
            local_session.return_value.client.return_value = client
            tag_map = action.get_resource_tag_map_universal(arns)
            self.assertEqual(
                [len(c.kwargs["ResourceARNList"]) for c in client.get_resources.call_args_list],
                [100, 100, 50])
            self.assertEqual(tag_map, {arn: {"App": arn} for arn in arns})

            client.get_resources.reset_mock()
            self.assertEqual(action.get_resource_tag_map_universal([]), {})
            client.get_resources.assert_not_called()

    def test_copy_related_tag_validate_aws_prefix(self):
        policy = {
            'name': 'copy-related-tag-aws-prefix',
            'resource': 'ami',
            'actions': [
                {
                    'type': 'copy-related-tag',
                    'resource': 'aws.ebs-snapshot',
                    'key': '',
                    'tags': '*',
                }
            ]
        }
        # policy will validate on load
        policy = self.load_policy(policy)

    def test_copy_related_tag_validate_aws_prefix_fake_resource(self):
        policy = {
            'name': 'copy-related-tag-aws-prefix',
            'resource': 'ami',
            'actions': [
                {
                    'type': 'copy-related-tag',
                    'resource': 'aws.not-real',
                    'key': '',
                    'tags': '*',
                }
            ]
        }
        self.assertRaises(PolicyValidationError, self.load_policy, policy)


@pytest.mark.parametrize("value, expected", [(0, "0"), (False, "False"), ("", "")])
@pytest.mark.parametrize("resource", ["ec2", "rds"])
def test_explicit_scalar_tag_value(test, resource, value, expected):
    session_factory = MagicMock()
    session_factory.region = 'us-east-1'
    client = session_factory().client.return_value
    client.tag_resources.return_value = {}
    policy = test.load_policy(
        {"name": "set-tag", "resource": resource,
         "actions": [{"type": "tag", "key": "Setting", "value": value}]},
        session_factory=session_factory)
    action = policy.resource_manager.actions[0]

    if resource == "ec2":
        action.process([{"InstanceId": "i-1"}])
        client.create_tags.assert_called_once_with(
            Resources=["i-1"], Tags=[{"Key": "Setting", "Value": expected}], DryRun=False)
    else:
        action.process([{"DBInstanceIdentifier": "db1", "DBInstanceArn": "arn:db1"}])
        client.tag_resources.assert_called_once_with(
            ResourceARNList=["arn:db1"], Tags={"Setting": expected})


class TagValueSchemaTest(BaseTest):
    """Tag values are strings, but unquoted YAML scalars have always been
    accepted and coerced. The fallback is a newer field and stays strict.
    """

    def validates(self, value):
        try:
            jsonschema.validate(
                {'X': value},
                {'type': 'object',
                 'additionalProperties': tagmod.tag_value_schema()})
            return True
        except jsonschema.ValidationError:
            return False

    def test_scalar_accepts_number_and_boolean(self):
        self.assertTrue(self.validates('plain'))
        self.assertTrue(self.validates(12345))
        self.assertTrue(self.validates(True))

    def test_default_value_must_be_a_string(self):
        self.assertTrue(
            self.validates({'type': 'resource', 'key': 'K', 'default-value': 'd'}))
        self.assertFalse(
            self.validates({'type': 'resource', 'key': 'K', 'default-value': 5}))
        self.assertFalse(
            self.validates({'type': 'resource', 'default-value': True}))

    def test_non_scalar_values_rejected(self):
        self.assertFalse(self.validates(['a']))
        self.assertFalse(self.validates(None))
        self.assertFalse(self.validates({'foo': 'bar'}))


class ResolveTagValueTest(BaseTest):
    def test_static_passthrough(self):
        self.assertEqual(
            tagmod.resolve_tag_value("plain", "K", {}, set()), "plain")

    def test_lookup_with_key_hit(self):
        r = {"State": {"Name": "running"}}
        spec = {"type": "resource", "key": "State.Name"}
        self.assertEqual(tagmod.resolve_tag_value(spec, "K", r, set()), "running")

    def test_lookup_with_key_miss_uses_default(self):
        spec = {"type": "resource", "key": "Nope", "default-value": "dv"}
        self.assertEqual(tagmod.resolve_tag_value(spec, "K", {}, set()), "dv")

    def test_lookup_with_key_miss_no_default_raises(self):
        spec = {"type": "resource", "key": "Nope"}
        with self.assertRaises(Exception):
            tagmod.resolve_tag_value(spec, "K", {}, set())

    def test_conditional_tag_absent_writes_default(self):
        spec = {"type": "resource", "default-value": "dv"}
        self.assertEqual(
            tagmod.resolve_tag_value(spec, "Owner", {}, set()), "dv")

    def test_conditional_tag_present_skips(self):
        spec = {"type": "resource", "default-value": "dv"}
        self.assertIs(
            tagmod.resolve_tag_value(spec, "Owner", {}, {"Owner"}),
            tagmod.TAG_VALUE_SKIP)

    def test_resource_tag_keys_list_and_dict(self):
        self.assertEqual(
            tagmod.resource_tag_keys({"Tags": [{"Key": "A", "Value": "1"}]}), {"A"})
        self.assertEqual(
            tagmod.resource_tag_keys({"Tags": {"B": "2"}}), {"B"})
        self.assertEqual(tagmod.resource_tag_keys({}), set())

    def test_has_dynamic(self):
        self.assertFalse(tagmod.has_dynamic_tag_values({"A": "x"}))
        self.assertTrue(
            tagmod.has_dynamic_tag_values({"A": {"type": "resource", "key": "k"}}))


class DynamicTagTest(BaseTest):
    def _run(self, resources, tags, resource='ec2'):
        mock_factory = MagicMock()
        mock_factory.region = 'us-east-1'
        create_tags = mock_factory().client(resource).create_tags
        create_tags.return_value = {}
        policy = self.load_policy(
            {"name": "d", "resource": resource,
             "actions": [{"type": "tag", "tags": tags}]},
            session_factory=mock_factory)
        policy.resource_manager.actions[0].process(resources)
        return create_tags

    def test_lookup_key_hit(self):
        create_tags = self._run(
            [{"InstanceId": "i-1", "State": {"Name": "running"}}],
            {"St": {"type": "resource", "key": "State.Name"}})
        create_tags.assert_called_once_with(
            Resources=["i-1"], Tags=[{"Key": "St", "Value": "running"}], DryRun=False)

    def test_lookup_key_miss_default(self):
        create_tags = self._run(
            [{"InstanceId": "i-1"}],
            {"St": {"type": "resource", "key": "Nope", "default-value": "dv"}})
        create_tags.assert_called_once_with(
            Resources=["i-1"], Tags=[{"Key": "St", "Value": "dv"}], DryRun=False)

    def test_conditional_skip_and_write_group_separately(self):
        create_tags = self._run(
            [{"InstanceId": "i-has", "Tags": [{"Key": "Owner", "Value": "x"}]},
             {"InstanceId": "i-missing"}],
            {"Owner": {"type": "resource", "default-value": "dv"}})
        # i-has -> skipped (empty payload, no call); i-missing -> Owner=dv
        create_tags.assert_called_once_with(
            Resources=["i-missing"], Tags=[{"Key": "Owner", "Value": "dv"}],
            DryRun=False)

    def test_dynamic_grouping_two_payloads(self):
        create_tags = self._run(
            [{"InstanceId": "i-1", "State": {"Name": "running"}},
             {"InstanceId": "i-2", "State": {"Name": "stopped"}},
             {"InstanceId": "i-3", "State": {"Name": "running"}}],
            {"St": {"type": "resource", "key": "State.Name"}})
        self.assertEqual(create_tags.call_count, 2)
        by_value = {c.kwargs["Tags"][0]["Value"]: set(c.kwargs["Resources"])
                    for c in create_tags.call_args_list}
        self.assertEqual(by_value["running"], {"i-1", "i-3"})
        self.assertEqual(by_value["stopped"], {"i-2"})

    def test_static_fast_path_single_call(self):
        create_tags = self._run(
            [{"InstanceId": "i-1"}, {"InstanceId": "i-2"}], {"K": "v"})
        create_tags.assert_called_once_with(
            Resources=["i-1", "i-2"], Tags=[{"Key": "K", "Value": "v"}], DryRun=False)

    @freeze_time("2022-06-27 12:34:56")
    def test_placeholder_interpolated_in_default_value(self):
        create_tags = self._run(
            [{"InstanceId": "i-1"}],
            {"Stamp": {"type": "resource", "key": "Nope",
                       "default-value": "created-{now}-in-{region}"}})
        create_tags.assert_called_once_with(
            Resources=["i-1"],
            Tags=[{"Key": "Stamp", "Value": "created-2022-06-27 12:34:56-in-us-east-1"}],
            DryRun=False)

    def test_now_resolved_once_for_the_whole_run(self):
        # a clock that moves on every read - the run should only read it once,
        # so every resource lands in one group with one timestamp
        ticks = [FormatDate(datetime(2022, 6, 27, 12, 34, 56)),
                 FormatDate(datetime(2022, 6, 27, 12, 34, 57))]
        with patch.object(FormatDate, "utcnow", side_effect=ticks) as utcnow:
            create_tags = self._run(
                [{"InstanceId": "i-1"}, {"InstanceId": "i-2"}],
                {"Stamp": {"type": "resource", "key": "Nope",
                           "default-value": "at-{now}"}})
        self.assertEqual(utcnow.call_count, 1)
        create_tags.assert_called_once_with(
            Resources=["i-1", "i-2"],
            Tags=[{"Key": "Stamp", "Value": "at-2022-06-27 12:34:56"}],
            DryRun=False)


class DynamicUniversalTagTest(BaseTest):
    def _run(self, resources, tags, resource='rds'):
        mock_factory = MagicMock()
        mock_factory.region = 'us-east-1'
        tag_resources = mock_factory().client('resourcegroupstaggingapi').tag_resources
        tag_resources.return_value = {}
        policy = self.load_policy(
            {"name": "d", "resource": resource,
             "actions": [{"type": "tag", "tags": tags}]},
            session_factory=mock_factory)
        policy.resource_manager.actions[0].process(resources)
        return tag_resources

    def test_universal_lookup_hit(self):
        tag_resources = self._run(
            [{"DBInstanceIdentifier": "x", "DBInstanceArn": "arn:x",
              "Engine": "postgres"}],
            {"Eng": {"type": "resource", "key": "Engine"}})
        tag_resources.assert_called_once_with(
            ResourceARNList=["arn:x"], Tags={"Eng": "postgres"})

    def test_universal_static_fast_path(self):
        tag_resources = self._run(
            [{"DBInstanceIdentifier": "x", "DBInstanceArn": "arn:x"}],
            {"K": "v"})
        tag_resources.assert_called_once_with(
            ResourceARNList=["arn:x"], Tags={"K": "v"})


# a syntactically valid instance id that doesn't exist, so ec2 answers the
# tag call with its real "resource gone" error rather than a malformed id one
GONE_INSTANCE_ID = 'i-0023456789abcdef0'


@terraform('ec2_instance_tag')
def test_native_tag_skips_gone_instance(test, ec2_instance_tag):
    """A terminated instance in the batch shouldn't cost the rest their tags.

    ec2 fails the whole create_tags call when any resource in it is gone,
    so we drop the ids it named and tag the rest. aws.ec2-instance-ami is
    the resource from #10999 - it tags via instance id.
    """
    aws_region = 'us-east-1'
    session_factory = test.replay_flight_data(
        'test_native_tag_skips_gone_instance', region=aws_region)

    instance_ids = [
        ec2_instance_tag['aws_instance.first.id'],
        ec2_instance_tag['aws_instance.second.id'],
    ]

    p = test.load_policy({
        'name': 'ec2-instance-ami-tag',
        'resource': 'aws.ec2-instance-ami',
        'actions': [
            {'type': 'tag', 'tags': {'App': 'Custodian'}},
            {'type': 'remove-tag', 'tags': ['App']}]},
        session_factory=session_factory, config={'region': aws_region})

    resources = [r for r in p.resource_manager.resources()
                 if r['InstanceId'] in instance_ids]
    test.assertEqual(len(resources), 2)

    # the batch ec2 rejects, plus the ones it should still tag
    resource_set = resources + [{'InstanceId': GONE_INSTANCE_ID}]
    tag, remove_tag = p.resource_manager.actions

    tag.process(resource_set)
    client = session_factory().client('ec2')
    tags = {
        i['InstanceId']: {t['Key']: t['Value'] for t in i.get('Tags', [])}
        for r in client.describe_instances(
            InstanceIds=instance_ids)['Reservations']
        for i in r['Instances']}
    for instance_id in instance_ids:
        test.assertEqual(tags[instance_id].get('App'), 'Custodian')

    # and the same salvage on the way back out
    remove_tag.id_key = 'InstanceId'
    remove_tag.process(resource_set)
    tags = {
        i['InstanceId']: {t['Key']: t['Value'] for t in i.get('Tags', [])}
        for r in client.describe_instances(
            InstanceIds=instance_ids)['Reservations']
        for i in r['Instances']}
    for instance_id in instance_ids:
        test.assertNotIn('App', tags[instance_id])


def test_universal_tag_skips_gone_snapshot(test):
    """The rgta path passes through the service's own resource gone fault.

    elasticache reports a deleted snapshot as SnapshotNotFoundFault, which
    universal_retry used to raise on - it only skipped
    ResourceNotFoundException. No fixture, a snapshot that isn't there is
    the point.
    """
    aws_region = 'us-east-1'
    session_factory = test.replay_flight_data(
        'test_universal_tag_skips_gone_snapshot', region=aws_region)

    p = test.load_policy({
        'name': 'cache-snapshot-tag',
        'resource': 'aws.cache-snapshot',
        'actions': [{'type': 'tag', 'tags': {'App': 'Custodian'}}]},
        session_factory=session_factory,
        config={'region': aws_region, 'account_id': test.account_id})

    # doesn't raise, the snapshot is skipped
    p.resource_manager.actions[0].process([{'SnapshotName': 'c7n-deleted'}])


class ResourceGoneTest(BaseTest):
    """Tag actions race with resource deletion, a resource which is gone by
    the time we tag it should be skipped, not abort the whole resource set.

    The recorded tests above cover what aws actually answers with. These
    cover our own control flow around it, which needs no api.
    """

    def client_error(self, code, message, op='CreateTags'):
        return ClientError(
            {'Error': {'Code': code, 'Message': message}}, op)

    def get_tag_action(self, name):
        p = self.load_policy({
            'name': 'tag-instances',
            'resource': 'aws.ec2',
            'actions': [
                {'type': 'tag', 'tags': {'Env': 'Dev'}},
                {'type': 'remove-tag', 'tags': ['Env']}]})
        action = {a.type: a for a in p.resource_manager.actions}[name]
        action.id_key = 'InstanceId'
        return action

    def test_extract_bad_resource_ids(self):
        # message shapes here are the ones in our recorded api data, see
        # tests/data/placebo - ec2 words them per resource type
        for code, message, expected in (
                ('InvalidNetworkInterfaceID.NotFound',
                 "The networkInterface ID 'eni-d834cdcf' does not exist",
                 ('eni-d834cdcf',)),
                ('InvalidVolume.NotFound',
                 "The volume 'vol-notfound' does not exist.",
                 ('vol-notfound',)),
                ('InvalidSnapshotID.Malformed',
                 'Invalid id: "snap-malformedsnap"',
                 ('snap-malformedsnap',)),
                # not an ec2 bad id error, nothing to skip
                ('UnauthorizedOperation', "You are not authorized", ()),
                ('SnapshotNotFoundFault', "'snap-1' not found", ())):
            self.assertEqual(
                tagmod.extract_bad_resource_ids(
                    self.client_error(code, message)),
                expected)

    def test_native_tag_raises_other_errors(self):
        action = self.get_tag_action('tag')
        client = MagicMock()
        client.create_tags.side_effect = self.client_error(
            'UnauthorizedOperation', "You are not authorized")
        self.assertRaises(
            ClientError,
            action.process_resource_set,
            client, [{'InstanceId': 'i-1'}], [{'Key': 'Env', 'Value': 'Dev'}])

    def test_native_tag_raises_on_unknown_bad_id(self):
        # we only skip the resources ec2 actually named, an id we don't
        # recognize means we don't understand the error - don't swallow it
        action = self.get_tag_action('tag')
        client = MagicMock()
        client.create_tags.side_effect = self.client_error(
            'InvalidInstanceID.NotFound',
            "The instance IDs 'i-9' do not exist")
        self.assertRaises(
            ClientError,
            action.process_resource_set,
            client, [{'InstanceId': 'i-1'}], [{'Key': 'Env', 'Value': 'Dev'}])

    def test_universal_retry_skips_gone_and_retries_throttle(self):
        # a throttle alongside a skip still retries the throttled arn
        self.patch(time, "sleep", MagicMock())
        method = MagicMock()
        method.side_effect = [
            {"FailedResourcesMap": {
                "arn:abc": {"ErrorCode": "ThrottlingException"},
                "arn:def": {"ErrorCode": "NotFoundException"}}},
            {"Result": 32},
        ]
        self.assertEqual(
            universal_retry(method, ["arn:abc", "arn:def"]), {"Result": 32})
        self.assertEqual(
            method.call_args_list,
            [call(ResourceARNList=["arn:abc", "arn:def"]),
             call(ResourceARNList=["arn:abc"])])

    def test_universal_retry_all_skipped_stops(self):
        # nothing left to retry, and the api rejects an empty arn list
        sleep = MagicMock()
        self.patch(time, "sleep", sleep)
        method = MagicMock()
        method.side_effect = [{
            "FailedResourcesMap": {
                "arn:abc": {"ErrorCode": "SnapshotNotFoundFault"}}}]
        universal_retry(method, ["arn:abc"])
        method.assert_called_once()
        sleep.assert_not_called()


class UniversalRetryErrorTest(BaseTest):
    """Test how universal_retry and the batch processor retry and report
    the failures for each resource from the Resource Groups Tagging API.
    """

    def setUp(self):
        super().setUp()
        self.sleep = MagicMock()
        self.patch(time, "sleep", self.sleep)

    def tagging_method(self, *responses):
        method = MagicMock(side_effect=list(responses))
        method.__name__ = 'tag_resources'
        return method

    def failed(self, **codes):
        return {"FailedResourcesMap": {
            arn: {"ErrorCode": code, "ErrorMessage": "msg", "StatusCode": 400}
            for arn, code in codes.items()}}

    def test_retries_each_service_throttle_code(self):
        for code in (
                'ThrottlingException', 'Throttling', 'RequestLimitExceeded',
                'TooManyRequestsException'):
            with self.subTest(code=code):
                method = self.tagging_method(self.failed(abc=code), {"Result": 1})
                self.assertEqual(universal_retry(method, ["abc", "def"]), {"Result": 1})
                self.assertEqual(
                    method.call_args_list,
                    [call(ResourceARNList=["abc", "def"]), call(ResourceARNList=["abc"])])

    def test_limit_exceeded_is_not_retried(self):
        # Some services report a tag quota as LimitExceededException.
        method = self.tagging_method(self.failed(abc="LimitExceededException"))
        with self.assertRaises(tagmod.ResourceGroupTagError) as ctx:
            universal_retry(method, ["abc"])
        self.assertEqual(list(ctx.exception.errors), ["abc"])
        method.assert_called_once()
        self.sleep.assert_not_called()

    def test_hard_error_still_retries_throttled_batch_mates(self):
        method = self.tagging_method(
            self.failed(abc="AccessDeniedException", ghi="Throttling"),
            {"Result": 1})
        with self.assertRaises(tagmod.ResourceGroupTagError) as ctx:
            universal_retry(method, ["abc", "def", "ghi"])
        self.assertEqual(
            method.call_args_list,
            [call(ResourceARNList=["abc", "def", "ghi"]), call(ResourceARNList=["ghi"])])
        self.assertEqual(list(ctx.exception.errors), ["abc"])

    def test_errors_collected_across_attempts(self):
        method = self.tagging_method(
            self.failed(abc="AccessDeniedException", ghi="RequestLimitExceeded"),
            self.failed(ghi="InvalidParameterException"))
        with self.assertRaises(tagmod.ResourceGroupTagError) as ctx:
            universal_retry(method, ["abc", "ghi"])
        self.assertEqual(
            {arn: e["ErrorCode"] for arn, e in ctx.exception.errors.items()},
            {"abc": "AccessDeniedException", "ghi": "InvalidParameterException"})

    def test_throttle_exhaustion_reports_throttled_arns(self):
        method = self.tagging_method(*[self.failed(abc="Throttling")] * 6)
        with self.assertRaises(tagmod.ResourceGroupTagError) as ctx:
            universal_retry(method, ["abc", "def"])
        self.assertEqual(method.call_count, 6)
        self.assertEqual(self.sleep.call_count, 5)
        self.assertEqual(
            {arn: e["ErrorCode"] for arn, e in ctx.exception.errors.items()},
            {"abc": "Throttling"})

    def test_error_shape(self):
        def failure(code, message):
            return {"ErrorCode": code, "ErrorMessage": message, "StatusCode": 400}

        method = self.tagging_method({"FailedResourcesMap": {
            "abc": failure("AccessDeniedException", "denied"),
            "def": failure("AccessDeniedException", "denied"),
            "ghi": failure("InvalidParameterException", "bad arn"),
            "jkl": failure("InvalidParameterException", "unsupported type"),
            "mno": {"ErrorCode": "InternalServiceException"}}})
        with self.assertRaises(tagmod.ResourceGroupTagError) as ctx:
            universal_retry(method, ["abc", "def", "ghi", "jkl", "mno"])
        e = ctx.exception
        # c7n-org reads e.response['Error'] from any ClientError. The tagging
        # API has no single error code for the call, so this is not one.
        self.assertNotIsInstance(e, ClientError)
        self.assertIsInstance(e, PolicyExecutionError)
        self.assertEqual(e.operation_name, 'tag_resources')
        self.assertEqual(e.errors["ghi"]["ErrorMessage"], "bad arn")
        self.assertEqual(
            str(e),
            "tag_resources failed for 5 resources "
            "(AccessDeniedException: 2, InternalServiceException: 1, "
            "InvalidParameterException: 2) "
            "AccessDeniedException (denied): abc, def; "
            "InternalServiceException: mno; "
            "InvalidParameterException (bad arn): ghi; "
            "InvalidParameterException (unsupported type): jkl")

    def run_batches(self, process_resource_set, resources, batch_size=1):
        from c7n.executor import MainThreadExecutor
        tagmod._common_tag_processer(
            MainThreadExecutor, batch_size, 1, None, process_resource_set,
            'id', resources, {'Env': 'Dev'}, MagicMock())

    def test_batch_errors_are_merged(self):
        def process_resource_set(client, resource_set, tags):
            raise tagmod.ResourceGroupTagError(
                'tag_resources',
                {r: {"ErrorCode": "AccessDeniedException"} for r in resource_set})

        with self.assertRaises(tagmod.ResourceGroupTagError) as ctx:
            self.run_batches(process_resource_set, ["abc", "def", "ghi"])
        self.assertEqual(sorted(ctx.exception.errors), ["abc", "def", "ghi"])
        self.assertEqual(ctx.exception.operation_name, 'tag_resources')

    def test_unexpected_error_takes_precedence(self):
        boom = ClientError({'Error': {'Code': 'AccessDenied', 'Message': ''}}, 'TagResources')

        def process_resource_set(client, resource_set, tags):
            if resource_set == ["def"]:
                raise boom
            raise tagmod.ResourceGroupTagError(
                'tag_resources', {resource_set[0]: {"ErrorCode": "Other"}})

        with self.assertRaises(ClientError) as ctx:
            self.run_batches(process_resource_set, ["abc", "def", "ghi"])
        self.assertIs(ctx.exception, boom)

    def test_universal_tag_action_reports_every_batch(self):
        p = self.load_policy({
            'name': 'tag-directories',
            'resource': 'aws.cloud-directory',
            'actions': [{'type': 'tag', 'key': 'Env', 'value': 'Dev'}]})
        arns = ["arn:aws:clouddirectory:us-east-1:123456789012:directory/%s" % i
                for i in "abcde"]
        client = MagicMock()
        client.tag_resources.__name__ = 'tag_resources'
        client.tag_resources.side_effect = [
            self.failed(**{arns[0]: "AccessDeniedException"}),
            {},
            self.failed(**{arns[4]: "InvalidParameterException"})]
        action = p.resource_manager.actions[0]
        action.batch_size = 2
        self.patch(action, 'get_client', lambda: client)

        with self.assertRaises(tagmod.ResourceGroupTagError) as ctx:
            action.process([{'DirectoryArn': arn} for arn in arns])
        self.assertEqual(
            client.tag_resources.call_args_list,
            [call(ResourceARNList=arns[:2], Tags={'Env': 'Dev'}),
             call(ResourceARNList=arns[2:4], Tags={'Env': 'Dev'}),
             call(ResourceARNList=arns[4:], Tags={'Env': 'Dev'})])
        self.assertEqual(sorted(ctx.exception.errors), [arns[0], arns[4]])

    def test_universal_tag_action_reports_every_tag_group(self):
        # Dynamic tag values split the resources into one group for each value.
        p = self.load_policy({
            'name': 'tag-databases',
            'resource': 'aws.rds',
            'actions': [{'type': 'tag', 'tags': {
                'Eng': {'type': 'resource', 'key': 'Engine'}}}]})
        resources = [
            {'DBInstanceIdentifier': name, 'DBInstanceArn': 'arn:%s' % name,
             'Engine': engine}
            for name, engine in (('a', 'postgres'), ('b', 'mysql'), ('c', 'aurora'))]
        client = MagicMock()
        client.tag_resources.__name__ = 'tag_resources'
        client.tag_resources.side_effect = lambda ResourceARNList, Tags: (
            {} if ResourceARNList == ['arn:b'] else
            self.failed(**{ResourceARNList[0]: "AccessDeniedException"}))
        action = p.resource_manager.actions[0]
        self.patch(action, 'get_client', lambda: client)

        with self.assertRaises(tagmod.ResourceGroupTagError) as ctx:
            action.process(resources)
        self.assertEqual(
            sorted(c.kwargs['ResourceARNList'][0]
                   for c in client.tag_resources.call_args_list),
            ['arn:a', 'arn:b', 'arn:c'])
        self.assertEqual(sorted(ctx.exception.errors), ['arn:a', 'arn:c'])
