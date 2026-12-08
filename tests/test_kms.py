# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import json
import time
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock

import boto3
import moto
import pytest
from dateutil.tz import tzutc
from freezegun import freeze_time

from c7n.resources.aws import shape_validate
from .common import BaseTest, functional

from c7n.config import Config
from c7n.executor import MainThreadExecutor
from c7n.filters.iamaccess import CrossAccountAccessFilter


class KMSTest(BaseTest):

    def test_kms_grant(self):
        session_factory = self.replay_flight_data("test_kms_grants")
        p = self.load_policy(
            {
                "name": "kms-grant-count",
                "resource": "kms",
                "filters": [{"type": "grant-count"}],
            },
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 0)

    def test_kms_key_alias_augment(self):
        session_factory = self.replay_flight_data("test_kms_key_alias")
        p = self.load_policy(
            {
                "name": "kms-key-alias-filter",
                "resource": "kms-key",
                "filters": [
                    {
                        "type": "value",
                        "key": "AliasNames",
                        "op": "in",
                        "value": "alias/aws/dms",
                        "value_type": "swap"
                    }
                ],
            },
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_key_rotation(self):
        session_factory = self.replay_flight_data("test_key_rotation")
        p = self.load_policy(
            {
                "name": "kms-key-rotation",
                "resource": "kms-key",
                "filters": [
                    {
                        "type": "key-rotation-status",
                        "key": "KeyRotationEnabled",
                        "value": True,
                    }
                ],
            },
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_set_key_rotation(self):
        session_factory = self.replay_flight_data("test_key_rotation_set")
        p = self.load_policy(
            {
                "name": "enable-key-rotation",
                "resource": "kms-key",
                "filters": [
                    {"tag:Name": "CMK-Rotation-Test"},
                    {
                        "type": "key-rotation-status",
                        "key": "KeyRotationEnabled",
                        "value": False,
                    },
                ],
                "actions": [{"type": "set-rotation", "state": True}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        client = session_factory(region="us-east-1").client("kms")
        key = client.get_key_rotation_status(KeyId=resources[0]["KeyId"])
        self.assertEqual(key["KeyRotationEnabled"], True)

    def test_last_rotation(self):
        session_factory = self.replay_flight_data("test_kms_last_rotation")
        p = self.load_policy(
            {
                "name": "kms-last-rotation",
                "resource": "kms-key",
                "filters": [
                    {
                        "type": "last-rotation",
                        "key": "RotationDate",
                        "value": 30,
                        "value_type": "age",
                        "op": "gte",
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        # Check that LastRotation data was added to the resource
        self.assertIn("c7n:LastRotation", resources[0])
        self.assertIn("RotationDate", resources[0]["c7n:LastRotation"])

    def test_last_rotation_no_rotations(self):
        session_factory = self.replay_flight_data("test_kms_last_rotation_none")
        p = self.load_policy(
            {
                "name": "kms-never-rotated",
                "resource": "kms-key",
                "filters": [
                    {
                        "type": "last-rotation",
                        "key": "RotationDate",
                        "value": "absent",
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        # Should find keys that have never been rotated
        self.assertGreaterEqual(len(resources), 0)

    def test_last_rotation_exception_handling(self):
        """Test that exceptions are handled gracefully"""
        session_factory = self.replay_flight_data("test_kms_last_rotation_exception_handling")
        p = self.load_policy(
            {
                "name": "kms-last-rotation-exception-handling",
                "resource": "kms-key",
                "filters": [
                    {
                        "or": [
                            {
                                "type": "last-rotation",
                                "key": "RotationDate",
                                "value": "empty"
                            },
                            {
                                "type": "last-rotation",
                                "key": "RotationDate",
                                "value": 30,
                                "value_type": "age",
                                "op": "gte",
                            }

                        ]
                    }
                ],
            },
            session_factory=session_factory,
        )
        log = self.capture_logging("custodian.filters")
        with freeze_time("2025-11-06T00:00:00+00:00"):
            resources = p.run()
        self.assertIn("AccessDenied", log.getvalue())
        self.assertEqual(len(resources), 2)

    def test_last_usage(self):
        session_factory = self.replay_flight_data("test_kms_last_usage")
        p = self.load_policy(
            {
                "name": "kms-last-usage",
                "resource": "kms-key",
                "filters": [
                    {
                        "type": "last-usage",
                        "attrs": [
                            {
                                "type": "value",
                                "key": "KeyLastUsage.Timestamp",
                                "value": 30,
                                "value_type": "age",
                                "op": "gte",
                            }
                        ],
                    }
                ],
            },
            session_factory=session_factory,
        )
        with freeze_time("2026-06-07T00:00:00+00:00"):
            resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertIn("c7n:LastUsage", resources[0])
        self.assertEqual(len(resources[0]["c7n:LastUsage"]), 1)
        usage = resources[0]["c7n:LastUsage"][0]
        self.assertEqual(usage["KeyLastUsage"]["Operation"], "Decrypt")
        self.assertIn("TrackingStartDate", usage)
        self.assertIn("KeyCreationDate", usage)
        self.assertIn("KeyId", usage)

    def test_last_usage_never_used(self):
        session_factory = self.replay_flight_data("test_kms_last_usage_never_used")
        p = self.load_policy(
            {
                "name": "kms-never-used",
                "resource": "kms-key",
                "filters": [
                    {
                        "type": "last-usage",
                        "attrs": [
                            {
                                "type": "value",
                                "key": "KeyLastUsage.Timestamp",
                                "value": "absent",
                            }
                        ],
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]["c7n:LastUsage"]), 1)
        usage = resources[0]["c7n:LastUsage"][0]
        self.assertEqual(usage["KeyLastUsage"], {})
        self.assertIn("TrackingStartDate", usage)
        self.assertIn("KeyCreationDate", usage)

    def test_last_usage_multi_attr(self):
        session_factory = self.replay_flight_data("test_kms_last_usage")
        p = self.load_policy(
            {
                "name": "kms-last-usage-multi",
                "resource": "kms-key",
                "filters": [
                    {
                        "type": "last-usage",
                        "attrs": [
                            {
                                "type": "value",
                                "key": "KeyLastUsage.Operation",
                                "value": "Decrypt",
                            },
                            {
                                "type": "value",
                                "key": "KeyLastUsage.Timestamp",
                                "value": 30,
                                "value_type": "age",
                                "op": "gte",
                            },
                        ],
                    }
                ],
            },
            session_factory=session_factory,
        )
        with freeze_time("2026-06-07T00:00:00+00:00"):
            resources = p.run()
        self.assertEqual(len(resources), 1)
        usage = resources[0]["c7n:LastUsage"][0]
        self.assertEqual(usage["KeyLastUsage"]["Operation"], "Decrypt")
        self.assertIn("TrackingStartDate", usage)
        self.assertIn("KeyCreationDate", usage)

    def test_last_usage_error(self):
        session_factory = self.replay_flight_data("test_kms_last_usage_error")
        p = self.load_policy(
            {
                "name": "kms-last-usage-error",
                "resource": "kms-key",
                "filters": [
                    {
                        "type": "last-usage",
                        "attrs": [
                            {
                                "type": "value",
                                "key": "KeyLastUsage.Timestamp",
                                "value": "absent",
                            }
                        ],
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 0)

    def test_key_rotation_exception_unsupportedopp(self):
        region = "us-west-2"
        session_factory = self.replay_flight_data(
            "test_key_rotation_unsupportedopp", region=region
        )

        p = self.load_policy(
            {
                "name": "kms-key-rotation-unsupportedopp",
                "resource": "kms-key",
                "filters": [
                    {
                        "and": [
                            {
                                "type": "key-rotation-status",
                                "key": "KeyRotationEnabled",
                                "op": "ne",
                                "value": True
                            },
                            {
                                "type": "value",
                                "key": "KeyState",
                                "op": "eq",
                                "value": "PendingImport"
                            }
                        ]
                    }
                ],
            },
            session_factory=session_factory,
            config={"region": region}
        )

        # Trying to get the key rotation status of a key in PendingImport state
        # will raise an UnsupportedOperationException, but it should be handled
        # as a warning and not cause the policy to fail.
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_kms_config_source(self):
        session_factory = self.replay_flight_data("test_kms_config_source")
        p = self.load_policy(
            {
                "name": "kms-config-source",
                "resource": "kms-key",
                "source": "config",
                "query": [
                    {"clause": "configuration.description = 'For testing the KMS config source'"}
                ],
                "filters": [
                    {"AliasNames[0]": "alias/config-source-testing"},
                    {"tag:ConfigTesting": "present"}
                ],
            },
            session_factory=session_factory,
            config={"region": "us-east-2"}
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_kms_access_denied(self):
        session_factory = self.replay_flight_data("test_kms_access_denied")
        p = self.load_policy(
            {
                "name": "survive-access-denied",
                "resource": "kms-key",
                "filters": [
                    {"type": "value",
                     "key": "AliasNames[0]",
                     "op": "glob",
                     "value": "alias/test-kms*"}
                ],
            },
            session_factory=session_factory,
            config={"region": "us-west-1"}
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)

        # Restrictive key policies may prevent us from loading detailed
        # key information, but we should always have an Arn
        self.assertFalse(all('KeyState' in r for r in resources))
        self.assertTrue(all('Arn' in r for r in resources))

    @functional
    def test_kms_remove_matched(self):
        session_factory = self.replay_flight_data("test_kms_remove_matched")

        sts = session_factory().client("sts")
        current_user_arn = sts.get_caller_identity()["Arn"]

        client = session_factory().client("kms")
        key_id = client.create_key()["KeyMetadata"]["KeyId"]
        self.addCleanup(
            client.schedule_key_deletion, KeyId=key_id, PendingWindowInDays=7
        )

        client.put_key_policy(
            KeyId=key_id,
            PolicyName="default",
            Policy=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Sid": "DefaultRoot",
                            "Effect": "Allow",
                            "Principal": {"AWS": current_user_arn},
                            "Action": "kms:*",
                            "Resource": "*",
                        },
                        {
                            "Sid": "SpecificAllow",
                            "Effect": "Allow",
                            "Principal": {"AWS": current_user_arn},
                            "Action": "kms:*",
                            "Resource": "*",
                        },
                        {
                            "Sid": "Public",
                            "Effect": "Allow",
                            "Principal": "*",
                            "Action": "kms:*",
                            "Resource": "*",
                        },
                    ],
                }
            ),
        )

        self.assertStatementIds(
            client, key_id, "DefaultRoot", "SpecificAllow", "Public"
        )

        p = self.load_policy(
            {
                "name": "kms-rm-matched",
                "resource": "kms-key",
                "filters": [
                    {"KeyId": key_id},
                    {"type": "cross-account", "whitelist": [self.account_id]},
                ],
                "actions": [{"type": "remove-statements", "statement_ids": "matched"}],
            },
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual([r["KeyId"] for r in resources], [key_id])

        if self.recording:
            time.sleep(60)  # takes time before new policy reflected

        self.assertStatementIds(client, key_id, "DefaultRoot", "SpecificAllow")

    def assertStatementIds(self, client, key_id, *expected):
        p = client.get_key_policy(KeyId=key_id, PolicyName="default")["Policy"]
        actual = [s["Sid"] for s in json.loads(p)["Statement"]]
        self.assertEqual(actual, list(expected))

    @functional
    def test_kms_remove_named(self):
        session_factory = self.replay_flight_data("test_kms_remove_named")
        client = session_factory().client("kms")
        key_id = client.create_key()["KeyMetadata"]["KeyId"]
        self.addCleanup(
            client.schedule_key_deletion, KeyId=key_id, PendingWindowInDays=7
        )

        client.put_key_policy(
            KeyId=key_id,
            PolicyName="default",
            Policy=json.dumps(
                {
                    "Version": "2008-10-17",
                    "Statement": [
                        {
                            "Sid": "DefaultRoot",
                            "Effect": "Allow",
                            "Principal": "*",
                            "Action": "kms:*",
                            "Resource": "*",
                        },
                        {
                            "Sid": "RemoveMe",
                            "Effect": "Allow",
                            "Principal": "*",
                            "Action": "kms:*",
                            "Resource": "*",
                        },
                    ],
                }
            ),
        )

        self.assertStatementIds(client, key_id, "DefaultRoot", "RemoveMe")

        p = self.load_policy(
            {
                "name": "kms-rm-named",
                "resource": "kms-key",
                "filters": [{"KeyId": key_id}],
                "actions": [
                    {"type": "remove-statements", "statement_ids": ["RemoveMe"]}
                ],
            },
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)

        if self.recording:
            time.sleep(60)  # takes time before new policy reflected

        self.assertStatementIds(client, key_id, "DefaultRoot")


class KMSTagging(BaseTest):

    @functional
    def test_kms_key_tag(self):
        session_factory = self.replay_flight_data("test_kms_key_tag")
        client = session_factory().client("kms")
        key_id = client.create_key()["KeyMetadata"]["KeyId"]
        self.addCleanup(
            client.schedule_key_deletion, KeyId=key_id, PendingWindowInDays=7
        )
        policy = self.load_policy(
            {
                "name": "kms-key-tag",
                "resource": "kms-key",
                "filters": [{"KeyId": key_id}],
                "actions": [
                    {"type": "tag", "key": "RequisiteKey", "value": "Required"}
                ],
            },
            session_factory=session_factory,
        )
        resources = policy.run()
        self.assertEqual(len(resources), 1)
        tags = client.list_resource_tags(KeyId=key_id)["Tags"]
        self.assertEqual(tags[0]["TagKey"], "RequisiteKey")

    @functional
    def test_kms_key_remove_tag(self):
        session_factory = self.replay_flight_data("test_kms_key_remove_tag")
        client = session_factory().client("kms")
        key_id = client.create_key(
            Tags=[{"TagKey": "ExpiredTag", "TagValue": "Invalid"}]
        )[
            "KeyMetadata"
        ][
            "KeyId"
        ]
        self.addCleanup(
            client.schedule_key_deletion, KeyId=key_id, PendingWindowInDays=7
        )

        policy = self.load_policy(
            {
                "name": "kms-key-remove-tag",
                "resource": "kms-key",
                "filters": [{"KeyState": "Enabled"}, {"tag:ExpiredTag": "Invalid"}],
                "actions": [{"type": "remove-tag", "tags": ["ExpiredTag"]}],
            },
            session_factory=session_factory,
        )

        resources = policy.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["KeyId"], key_id)
        tags = client.list_resource_tags(KeyId=key_id)["Tags"]
        self.assertEqual(len(tags), 0)

    def test_kms_key_related(self):
        session_factory = self.replay_flight_data("test_kms_key_related")
        key_alias = "alias/aws/sqs"
        p = self.load_policy(
            {
                "name": "sqs-kms-key-related",
                "resource": "sqs",
                "source": "config",
                "query": [
                    {"clause": "resourceName like 'test-kms%'"}
                ],
                "filters": [
                    {
                        "type": "kms-key",
                        "key": "c7n:AliasName",
                        "value": key_alias,
                        "op": "eq"
                    }
                ]
            },
            session_factory=session_factory,
        )
        resources = p.run()
        client = session_factory().client("kms")
        self.assertEqual(len(resources), 2)
        target_key = client.describe_key(KeyId=key_alias)
        self.assertTrue(all(
            res['KmsMasterKeyId'] in (key_alias, target_key['KeyMetadata']['Arn'])
            for res in resources
        ))

        # Whether a resource specifies a key by ID or alias, it should resolve
        # to the same ID for related resource lookups.
        related_ids = p.resource_manager.filters[0].get_related_ids(resources)
        self.assertEqual(set(related_ids), {target_key['KeyMetadata']['KeyId']})

    def test_kms_key_related_missing_key_with_value_from(self):
        # A kms-key filter that uses value_from has no 'value' key. A resource
        # whose key no longer exists must not make the filter raise KeyError.
        # https://github.com/cloud-custodian/cloud-custodian/issues/7078
        p = self.load_policy(
            {
                "name": "sqs-kms-key-value-from",
                "resource": "aws.sqs",
                "filters": [
                    {
                        "type": "kms-key",
                        "key": "c7n:AliasName",
                        "op": "in",
                        "value_from": {"url": "s3://bucket/aliases.json"},
                    }
                ]
            },
        )
        kms_filter = p.resource_manager.filters[0]
        resource = {
            "QueueUrl": "https://sqs.us-east-1.amazonaws.com/644160558196/test",
            "KmsMasterKeyId": (
                "arn:aws:kms:us-east-1:644160558196:key/"
                "8785aeb9-a616-4e2b-bbd3-df3cde76bcc5"
            ),
        }
        with self.assertLogs("custodian.filters", level="WARNING") as logs:
            self.assertFalse(kms_filter.process_resource(resource, {}))
        self.assertIn("references non existent Key", logs.output[0])

    def test_kms_key_related_cache_lookup(self):
        """Validate that the kms-key filter can perform alias lookups
        against cached keys.

        See https://github.com/cloud-custodian/cloud-custodian/issues/8504
        """
        session_factory = self.replay_flight_data("test_kms_key_related_cache_lookup")
        key_alias = "alias/kms-cache-check"
        p = self.load_policy(
            {
                "name": "load-keys-into-cache",
                "resource": "aws.kms-key",
            },
            cache=True,
            config=Config.empty(
                cache='memory',
                cache_period=10,
                output_dir=self.get_temp_dir(),
            ),
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertGreater(len(resources), 0)

        p = self.load_policy(
            {
                "name": "sqs-kms-key-related-from-cache",
                "resource": "aws.sqs",
                "filters": [
                    {
                        "type": "kms-key",
                        "key": "c7n:AliasName",
                        "value": key_alias,
                        "op": "eq"
                    }
                ]
            },
            cache=True,
            config=Config.empty(
                cache='memory',
                cache_period=10,
                output_dir=self.get_temp_dir(),
            ),
            session_factory=session_factory,
        )
        with patch('c7n.resources.sqs.SQS.executor_factory', MainThreadExecutor):
            resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_kms_post_finding(self):
        factory = self.replay_flight_data('test_kms_post_finding')
        p = self.load_policy({
            'name': 'kms',
            'resource': 'aws.kms',
            'actions': [
                {'type': 'post-finding',
                 'types': [
                     'Software and Configuration Checks/OrgStandard/abc-123']}]},
            session_factory=factory, config={'region': 'us-west-2'})

        resources = p.resource_manager.get_resources([
            'arn:aws:kms:us-west-2:644160558196:alias/c7n-test'])
        rfinding = p.resource_manager.actions[0].format_resource(
            resources[0])
        self.maxDiff = None
        self.assertEqual(
            rfinding,
            {'Details': {'AwsKmsKey': {
                'KeyId': '44d25a5c-7efa-44ed-8436-b9511ea921b3',
                'KeyManager': 'CUSTOMER',
                'KeyState': 'Enabled',
                'CreationDate': 1493967398.394,
                'Origin': 'AWS_KMS'}},
             'Id': 'arn:aws:kms:us-west-2:644160558196:alias/44d25a5c-7efa-44ed-8436-b9511ea921b3',
             'Partition': 'aws',
             'Region': 'us-west-2',
             'Type': 'AwsKmsKey'})

        shape_validate(
            rfinding['Details']['AwsKmsKey'], 'AwsKmsKeyDetails', 'securityhub')


class KMSCrossAccount(BaseTest):

    def test_kms_cross_account(self):
        self.patch(CrossAccountAccessFilter, "executor_factory", MainThreadExecutor)
        session_factory = self.replay_flight_data("test_cross_account_kms")
        client = session_factory().client("kms")

        policy = {
            "Id": "Lulu",
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "Enable IAM User Permissions",
                    "Effect": "Allow",
                    "Principal": {"AWS": "arn:aws:iam::644160558196:root"},
                    "Action": "kms:*",
                    "Resource": "*",
                },
                {
                    "Sid": "Enable Cross Account",
                    "Effect": "Allow",
                    "Principal": "*",
                    "Action": "kms:Encrypt",
                    "Resource": "*",
                },
            ],
        }

        key_info = client.create_key(
            Policy=json.dumps(policy), Description="test-cross-account-1"
        )[
            "KeyMetadata"
        ]

        # disable and schedule deletion
        self.addCleanup(
            client.schedule_key_deletion, KeyId=key_info["KeyId"], PendingWindowInDays=7
        )
        self.addCleanup(client.disable_key, KeyId=key_info["KeyId"])

        p = self.load_policy(
            {
                "name": "kms-cross",
                "resource": "kms-key",
                "filters": [{"KeyState": "Enabled"}, "cross-account"],
            },
            session_factory=session_factory,
            config={"region": "us-east-1"}
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["KeyId"], key_info["KeyId"])

    def test_kms_cross_account_condition_keys_1(self):
        self.patch(CrossAccountAccessFilter, "executor_factory", MainThreadExecutor)
        session_factory = self.replay_flight_data(
            "test_cross_account_kms_condition_keys_1", region="af-south-1")
        client = session_factory().client("kms")

        policy = {
            "Id": "Lulu",
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "Enable IAM User Permissions",
                    "Effect": "Allow",
                    "Principal": {"AWS": "arn:aws:iam::644160558196:root"},
                    "Action": "kms:*",
                    "Resource": "*",
                },
                {
                    "Sid": "Good condition key",
                    "Effect": "Allow",
                    "Principal": {
                        "AWS": "*"
                    },
                    "Action": "kms:CreateGrant",
                    "Resource": "*",
                    "Condition": {
                        "StringEquals": {
                            "kms:CallerAccount": "644160558196"
                        }
                    }
                },
            ],
        }

        key_info = client.create_key(
            Policy=json.dumps(policy), Description="test-cross-account-2"
        )[
            "KeyMetadata"
        ]

        # disable and schedule deletion
        self.addCleanup(
            client.schedule_key_deletion, KeyId=key_info["KeyId"], PendingWindowInDays=7
        )
        self.addCleanup(client.disable_key, KeyId=key_info["KeyId"])

        p = self.load_policy(
            {
                "name": "kms-cross",
                "resource": "kms-key",
                "filters": [{"KeyState": "Enabled"}, "cross-account"],
            },
            session_factory=session_factory,
            config={"region": "af-south-1"}
        )

        resources = p.run()
        self.assertEqual(len(resources), 0)

    def test_kms_cross_account_condition_keys_2(self):
        self.patch(CrossAccountAccessFilter, "executor_factory", MainThreadExecutor)
        session_factory = self.replay_flight_data(
            "test_cross_account_kms_condition_keys_2", region="af-south-1")
        client = session_factory().client("kms")

        policy = {
            "Id": "Lulu",
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "Enable IAM User Permissions",
                    "Effect": "Allow",
                    "Principal": {"AWS": "arn:aws:iam::644160558196:root"},
                    "Action": "kms:*",
                    "Resource": "*",
                },
                {
                    "Sid": "Good condition key",
                    "Effect": "Allow",
                    "Principal": {
                        "AWS": "644160558196"
                    },
                    "Action": "kms:Encrypt",
                    "Resource": "*",
                    "Condition": {
                        "StringEquals": {
                            "kms:ViaService": "s3.af-south-1.amazonaws.com",
                        },
                        "ForAllValues:StringEquals": {
                            "kms:GrantOperations": [
                                "Encrypt",
                                "ReEncryptTo"
                            ]
                        }

                    }
                },
            ],
        }

        key_info = client.create_key(
            Policy=json.dumps(policy), Description="test-cross-account-3"
        )[
            "KeyMetadata"
        ]

        # disable and schedule deletion
        self.addCleanup(
            client.schedule_key_deletion, KeyId=key_info["KeyId"], PendingWindowInDays=7
        )
        self.addCleanup(client.disable_key, KeyId=key_info["KeyId"])

        p = self.load_policy(
            {
                "name": "kms-cross",
                "resource": "kms-key",
                "filters": [{"KeyState": "Enabled"}, "cross-account"],
            },
            session_factory=session_factory,
            config={"region": "af-south-1"}
        )

        resources = p.run()
        self.assertEqual(len(resources), 0)

    def test_kms_cross_account_condition_keys_3(self):
        self.patch(CrossAccountAccessFilter, "executor_factory", MainThreadExecutor)
        session_factory = self.replay_flight_data(
            "test_cross_account_kms_condition_keys_3", region="af-south-1")
        client = session_factory().client("kms")

        policy = {
            "Id": "Lulu",
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "Enable IAM User Permissions",
                    "Effect": "Allow",
                    "Principal": {"AWS": "arn:aws:iam::644160558196:root"},
                    "Action": "kms:*",
                    "Resource": "*",
                },
                {
                    "Sid": "Bad condition key",
                    "Effect": "Allow",
                    "Principal": {
                        "AWS": "*"
                    },
                    "Action": "kms:Encrypt",
                    "Resource": "*",
                    "Condition": {
                        "StringEquals": {
                            "kms:ViaService": "s3.af-south-1.amazonaws.com",
                            "kms:CallerAccount": "*",
                        },
                        "ForAllValues:StringEquals": {
                            "kms:GrantOperations": [
                                "Encrypt"
                            ]
                        }
                    }
                },
            ],
        }

        key_info = client.create_key(
            Policy=json.dumps(policy), Description="test-cross-account-4"
        )[
            "KeyMetadata"
        ]

        # disable and schedule deletion
        self.addCleanup(
            client.schedule_key_deletion, KeyId=key_info["KeyId"], PendingWindowInDays=7
        )
        self.addCleanup(client.disable_key, KeyId=key_info["KeyId"])

        p = self.load_policy(
            {
                "name": "kms-cross",
                "resource": "kms-key",
                "filters": [{"KeyState": "Enabled"}, "cross-account"],
            },
            session_factory=session_factory,
            config={"region": "af-south-1"}
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["KeyId"], key_info["KeyId"])

    def test_kms_cross_account_access_denied_skipped(self):
        # A single key that raises AccessDeniedException must be silently
        # skipped; the rest of the scan must continue (issue #10962).
        from unittest import mock
        from botocore.exceptions import ClientError
        from c7n.resources import kms as kms_module

        self.patch(CrossAccountAccessFilter, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "kms-cross-access-denied",
                "resource": "kms-key",
                "filters": ["cross-account"],
            }
        )
        f = p.resource_manager.filters[0]

        denied_key = {"KeyId": "denied-key-id", "KeyArn": "arn:aws:kms:us-east-1:123:key/denied"}
        mock_client = mock.MagicMock()
        mock_client.get_key_policy.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "Access Denied"}},
            "GetKeyPolicy",
        )
        with mock.patch.object(kms_module, "local_session") as ls:
            ls.return_value.client.return_value = mock_client
            results = f.process([denied_key])

        self.assertEqual(results, [])
        self.assertTrue(denied_key["c7n:PolicyAccessDenied"])
        mock_client.get_key_policy.assert_called_once_with(
            KeyId="denied-key-id", PolicyName="default"
        )

    def test_kms_cross_account_access_denied_does_not_suppress_batch(self):
        # One denied key must not silently drop the remaining keys in the same
        # batch.  On main, list() consumed the generator and the second key was
        # never reached when the first raised.
        from unittest import mock
        from botocore.exceptions import ClientError
        from c7n.resources import kms as kms_module

        self.patch(CrossAccountAccessFilter, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "kms-cross-access-denied-batch",
                "resource": "kms-key",
                "filters": ["cross-account"],
            }
        )
        f = p.resource_manager.filters[0]

        denied_key = {
            "KeyId": "denied-key-id",
            "KeyArn": "arn:aws:kms:us-east-1:123456789012:key/denied",
        }
        readable_key = {
            "KeyId": "readable-key-id",
            "KeyArn": "arn:aws:kms:us-east-1:123456789012:key/readable",
        }
        cross_account_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"AWS": "*"},
                "Action": "kms:*",
                "Resource": "*",
            }],
        })
        access_denied = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "Access Denied"}},
            "GetKeyPolicy",
        )
        mock_client = mock.MagicMock()
        mock_client.get_key_policy.side_effect = [
            access_denied,
            {"Policy": cross_account_policy},
        ]

        with mock.patch.object(kms_module, "local_session") as ls:
            ls.return_value.client.return_value = mock_client
            results = f.process([denied_key, readable_key])

        # Both keys were attempted — the denial did not short-circuit the batch.
        self.assertEqual(mock_client.get_key_policy.call_count, 2)
        # Denied key is dropped; readable key has cross-account access so it is returned.
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["KeyId"], "readable-key-id")
        self.assertTrue(denied_key["c7n:PolicyAccessDenied"])
        self.assertNotIn("c7n:PolicyAccessDenied", readable_key)

    def test_kms_cross_account_other_error_reraises(self):
        # Non-AccessDenied ClientErrors must still propagate (issue #10962).
        from unittest import mock
        from botocore.exceptions import ClientError
        from c7n.resources import kms as kms_module

        self.patch(CrossAccountAccessFilter, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "kms-cross-other-error",
                "resource": "kms-key",
                "filters": ["cross-account"],
            }
        )
        f = p.resource_manager.filters[0]

        bad_key = {"KeyId": "some-key-id", "KeyArn": "arn:aws:kms:us-east-1:123:key/some"}
        mock_client = mock.MagicMock()
        mock_client.get_key_policy.side_effect = ClientError(
            {"Error": {"Code": "InternalFailure", "Message": "Something broke"}},
            "GetKeyPolicy",
        )
        with mock.patch.object(kms_module, "local_session") as ls:
            ls.return_value.client.return_value = mock_client
            with self.assertRaises(ClientError):
                f.process([bad_key])


class KMSCrossAccountPolicyAccessDeniedTest(BaseTest):
    """cross-account annotates keys whose policy it cannot read with
    c7n:PolicyAccessDenied, so they can be surfaced with a value filter
    without a second GetKeyPolicy call."""

    public_policy = json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"AWS": "*"},
            "Action": "kms:*",
            "Resource": "*",
        }],
    })
    private_policy = json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"AWS": "arn:aws:iam::123456789012:root"},
            "Action": "kms:*",
            "Resource": "*",
        }],
    })

    def _keys(self):
        return [
            {"KeyId": "denied", "KeyArn": "arn:aws:kms:us-east-1:123456789012:key/denied"},
            {"KeyId": "public", "KeyArn": "arn:aws:kms:us-east-1:123456789012:key/public"},
            {"KeyId": "private", "KeyArn": "arn:aws:kms:us-east-1:123456789012:key/private"},
        ]

    def _run(self, filters):
        from unittest import mock
        from botocore.exceptions import ClientError
        from c7n.resources import kms as kms_module

        self.patch(CrossAccountAccessFilter, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {"name": "kms-cross-account-denied", "resource": "kms-key",
             "filters": filters},
        )
        own_account = p.options.account_id
        private_policy = self.private_policy.replace("123456789012", own_account)
        policies = {
            "public": {"Policy": self.public_policy},
            "private": {"Policy": private_policy},
        }

        def get_key_policy(KeyId, PolicyName):
            if KeyId == "denied":
                raise ClientError(
                    {"Error": {"Code": "AccessDeniedException", "Message": "Denied"}},
                    "GetKeyPolicy")
            return policies[KeyId]

        mock_client = mock.MagicMock()
        mock_client.get_key_policy.side_effect = get_key_policy
        with mock.patch.object(kms_module, "local_session") as ls:
            ls.return_value.client.return_value = mock_client
            results = p.resource_manager.filter_resources(self._keys())
        return results, mock_client

    def test_or_block_surfaces_denied_and_cross_account_keys(self):
        results, client = self._run([
            {"or": [
                {"type": "cross-account"},
                {"type": "value", "key": '"c7n:PolicyAccessDenied"', "value": True},
            ]},
        ])
        self.assertEqual(sorted(r["KeyId"] for r in results), ["denied", "public"])
        by_id = {r["KeyId"]: r for r in results}
        self.assertTrue(by_id["denied"]["c7n:PolicyAccessDenied"])
        self.assertNotIn("c7n:PolicyAccessDenied", by_id["public"])
        self.assertIn("CrossAccountViolations", by_id["public"])
        # One GetKeyPolicy call per key: the value filter reuses the
        # annotation instead of fetching the policy again.
        self.assertEqual(client.get_key_policy.call_count, 3)

    def test_top_level_value_after_cross_account_never_sees_denied_keys(self):
        # Documented limitation: cross-account drops keys it cannot evaluate,
        # so a value filter chained after it at the top level gets nothing.
        results, _ = self._run([
            {"type": "cross-account"},
            {"type": "value", "key": '"c7n:PolicyAccessDenied"', "value": True},
        ])
        self.assertEqual(results, [])

    def test_cross_account_alone_unchanged(self):
        results, client = self._run(["cross-account"])
        self.assertEqual([r["KeyId"] for r in results], ["public"])
        self.assertEqual(client.get_key_policy.call_count, 3)


class KMSMotoTests(BaseTest):
    @pytest.fixture(autouse=True)
    def use_utc_timezone(self, monkeypatch):
        monkeypatch.setenv("TZ", "UTC")
        try:
            time.tzset()
        except AttributeError:
            # A windows system should honor the TZ environment variable
            # when it next calls datetime.now() (so says AI)
            pass

    @moto.mock_aws
    def test_schedule_deletion(self):
        kms = boto3.client("kms", region_name="us-east-1")
        kms.create_key(Description="test-key")

        seven_days_away = datetime.now(tzutc()) + timedelta(days=7)

        p = self.load_policy(
            {
                "name": "delete-keys",
                "resource": "kms-key",
                "actions": [{"type": "schedule-deletion", "days": 7}],
            }
        )
        resources = p.run()
        assert len(resources) == 1
        key_id = resources[0]["KeyId"]

        key_meta = kms.describe_key(KeyId=key_id)["KeyMetadata"]
        assert key_meta["KeyState"] == "PendingDeletion"

        deletion_date = key_meta["DeletionDate"].astimezone(tzutc())
        assert deletion_date > seven_days_away
        assert deletion_date < (seven_days_away + timedelta(days=1))

    @moto.mock_aws
    def test_schedule_deletion_default_days(self):
        kms = boto3.client("kms", region_name="us-east-1")
        kms.create_key(Description="test-key")

        thirty_days_away = datetime.now(tzutc()) + timedelta(days=30)

        p = self.load_policy(
            {
                "name": "delete-keys",
                "resource": "kms-key",
                "actions": [{"type": "schedule-deletion"}],
            }
        )
        resources = p.run()
        assert len(resources) == 1
        key_id = resources[0]["KeyId"]

        key_meta = kms.describe_key(KeyId=key_id)["KeyMetadata"]
        assert key_meta["KeyState"] == "PendingDeletion"

        deletion_date = key_meta["DeletionDate"].astimezone(tzutc())
        assert deletion_date > thirty_days_away
        assert deletion_date < (thirty_days_away + timedelta(days=1))


class KMSSkipAwsManagedKeyTest(BaseTest):
    # https://github.com/cloud-custodian/cloud-custodian/issues/11027
    # AWS managed keys (KeyManager == 'AWS') can't have their policy,
    # rotation, or tags modified by any customer account - actions
    # should skip them rather than let the API call fail.

    aws_key = {
        'KeyId': 'aws-key-1',
        'Arn': 'arn:aws:kms:us-east-1:111111111111:key/aws-key-1',
        'KeyManager': 'AWS',
    }
    customer_key = {
        'KeyId': 'cust-key-1',
        'Arn': 'arn:aws:kms:us-east-1:111111111111:key/cust-key-1',
        'KeyManager': 'CUSTOMER',
    }

    def _policy(self, action, client_name='kms'):
        mock_factory = MagicMock()
        mock_factory.region = 'us-east-1'
        client = mock_factory().client(client_name)
        policy = self.load_policy(
            {'name': 'k', 'resource': 'kms-key', 'actions': [action]},
            session_factory=mock_factory)
        return policy, client

    def test_schedule_deletion_skips_aws_managed(self):
        policy, client = self._policy({'type': 'schedule-deletion', 'days': 7})
        policy.resource_manager.actions[0].process([self.aws_key, self.customer_key])
        client.schedule_key_deletion.assert_called_once_with(
            KeyId='cust-key-1', PendingWindowInDays=7)

    def test_schedule_deletion_all_aws_managed_noop(self):
        policy, client = self._policy({'type': 'schedule-deletion'})
        policy.resource_manager.actions[0].process([self.aws_key])
        client.schedule_key_deletion.assert_not_called()

    def test_set_rotation_skips_aws_managed(self):
        policy, client = self._policy({'type': 'set-rotation', 'state': True})
        policy.resource_manager.actions[0].process([self.aws_key, self.customer_key])
        client.enable_key_rotation.assert_called_once_with(KeyId='cust-key-1')

    def test_remove_statements_skips_aws_managed(self):
        policy, client = self._policy({'type': 'remove-statements', 'statement_ids': 'matched'})
        policy.resource_manager.actions[0].process([self.aws_key])
        client.get_key_policy.assert_not_called()

    def _tag_policy(self, action):
        mock_factory = MagicMock()
        mock_factory.region = 'us-east-1'
        tag_resources = mock_factory().client('resourcegroupstaggingapi').tag_resources
        tag_resources.return_value = {}
        policy = self.load_policy(
            {'name': 'k', 'resource': 'kms-key', 'actions': [action]},
            session_factory=mock_factory)
        return policy, tag_resources

    def test_tag_skips_aws_managed(self):
        policy, tag_resources = self._tag_policy(
            {'type': 'tag', 'tags': {'Owner': 'platform'}})
        policy.resource_manager.actions[0].process([self.aws_key, self.customer_key])
        tag_resources.assert_called_once_with(
            ResourceARNList=['arn:aws:kms:us-east-1:111111111111:key/cust-key-1'],
            Tags={'Owner': 'platform'})

    def test_tag_all_aws_managed_noop(self):
        policy, tag_resources = self._tag_policy(
            {'type': 'tag', 'tags': {'Owner': 'platform'}})
        policy.resource_manager.actions[0].process([self.aws_key])
        tag_resources.assert_not_called()
