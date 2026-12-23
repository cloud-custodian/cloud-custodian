# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import json
import logging
import os
import tempfile
import time
from unittest import mock
from unittest import TestCase

from .common import load_data, BaseTest, functional

import freezegun
import pytest
from pytest_terraform import terraform
from dateutil import parser

import botocore.session
from botocore.stub import Stubber
from c7n.exceptions import PolicyExecutionError, PolicyValidationError
from c7n.executor import MainThreadExecutor
from c7n import tags as c7n_tags
from c7n.filters.iamaccess import CrossAccountAccessFilter, PolicyChecker
from c7n.mu import LambdaManager, LambdaFunction, PythonPackageArchive
from botocore.exceptions import ClientError
from c7n.resources.aws import shape_validate
from c7n.resources.sns import SNS
from c7n.resources.iam import (
    UserMfaDevice,
    UsedIamPolicies,
    UnusedIamPolicies,
    AllowAllIamPolicies,
    UsedInstanceProfiles,
    UnusedInstanceProfiles,
    UsedIamRole,
    UnusedIamRole,
    IamGroupUsers,
    UserPolicy,
    GroupMembership,
    UserCredentialReport,
    UserAccessKey,
    IamUserInlinePolicy,
    IamRoleInlinePolicy,
    IamGroupInlinePolicy,
    RoleRemoveTag,
    RoleTag,
    SetPolicy,
    SetUserPolicy,
    SpecificIamRoleManagedPolicy,
    SpecificIamUserManagedPolicy,
    NoSpecificIamRoleManagedPolicy,
    PolicyQueryParser,
    UserRemoveTag,
    UserTag,
    UserServiceSpecificCredentials,
    UserGroupDelete,
    PolicyDenyPermissions,
)
from c7n.resources import iam as iam_module
from c7n.utils import local_session


class UserCredentialReportTest(BaseTest):

    def test_credential_report_generate(self):
        session_factory = self.replay_flight_data("test_iam_user_unused_keys")
        p = self.load_policy(
            {
                "name": "user-access-unused-keys",
                "resource": "iam-user",
                "filters": [
                    {
                        "type": "credential",
                        "key": "access_keys.last_used_date",
                        "report_delay": 0.01,
                        "value": "empty",
                    }
                ],
            },
            session_factory=session_factory,
            cache=True,
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)
        self.assertEqual(
            sorted([r["UserName"] for r in resources]),
            ["Hazmat", "kapilt"],
        )

    def test_credential_report_generate_in_progress(self):
        session_factory = self.replay_flight_data("test_iam_user_unused_keys_report_in_progress")
        p = self.load_policy(
            {
                "name": "user-access-unused-keys",
                "resource": "iam-user",
                "filters": [
                    {
                        "type": "credential",
                        "key": "access_keys.last_used_date",
                        "report_delay": 0.01,
                        "value": "empty",
                    }
                ],
            },
            session_factory=session_factory,
            cache=True,
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)
        self.assertEqual(
            sorted([r["UserName"] for r in resources]),
            ["Hazmat", "kapilt"],
        )

    def test_credential_access_key_multifilter_delete(self):
        factory = self.replay_flight_data('test_iam_user_credential_multi_delete')
        p = self.load_policy({
            'name': 'user-cred-multi',
            'resource': 'iam-user',
            'filters': [
                {'UserName': 'kapil'},
                {"type": "credential",
                 "report_max_age": 1543724277,
                 "key": "access_keys.last_used_date",
                 "value": 30,
                 'op': 'greater-than',
                 "value_type": "age"},
                {"type": "credential",
                 "report_max_age": 1543724277,
                 "key": "access_keys.last_rotated",
                 "value": 900,
                 "op": "greater-than",
                 'value_type': 'age'}],
            'actions': [
                {'type': 'remove-keys',
                 'matched': True}]},
            session_factory=factory)

        with freezegun.freeze_time('2020-01-01'):
            resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]['c7n:matched-keys']), 1)
        client = factory().client('iam')
        if self.recording:
            time.sleep(1)
        keys = client.list_access_keys(UserName='kapil').get('AccessKeyMetadata')
        self.assertEqual(len(keys), 1)
        dt = parser.parse(resources[0]['c7n:matched-keys'][0]['last_rotated'])
        self.assertNotEqual(keys[0]['CreateDate'], dt)
        self.assertEqual(
            p.resource_manager.get_arns(resources),
            ["arn:aws:iam::644160558196:user/kapil"])

    def test_credential_access_key_multifilter_delete_noop(self):
        factory = self.replay_flight_data('test_iam_user_credential_multi_delete_noop')
        p = self.load_policy({
            'name': 'user-cred-multi-noop',
            'resource': 'iam-user',
            'source': 'config',
            'filters': [
                {'UserName': 'test1'},
                {"type": "credential",
                 "report_max_age": 1543724277,
                 "key": "access_keys.last_rotated",
                 "value": 30,
                 'op': 'gt',
                 "value_type": "age"},
                {"type": "credential",
                 "report_max_age": 1543724277,
                 "key": "access_keys.active",
                 "value": True,
                 "op": "eq"}],
            'actions': [
                {'type': 'remove-keys',
                 'matched': True}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]['c7n:matched-keys']), 0)
        client = factory().client('iam')
        keys = client.list_access_keys(UserName='test1').get('AccessKeyMetadata')
        self.assertEqual(len(keys), 2)

    def test_credential_access_key_reverse_filter_delete(self):
        access_key_filters = [
            {"type": "credential",
             "report_max_age": 1585865564,
             "key": "access_keys.last_used_date",
             "value": 90,
             'op': 'gte',
             "value_type": "age"},
            {"type": "credential",
             "report_max_age": 1585865564,
             "key": "access_keys.last_rotated",
             "value": 90,
             "op": "gte",
             'value_type': 'age'}]

        # Given:
        # - Two access key filters
        # - A single user with two access keys
        # - Each access key matching one filter but not the other
        #
        # Nesting the access key filters inside an 'or' block
        # should yield 2 matched keys, while the default 'and'
        # behavior should match 1.

        factory = self.replay_flight_data(
            'test_iam_user_credential_reverse_filter_delete'
        )
        p = self.load_policy({
            'name': 'user-cred-multi-reverse-or',
            'resource': 'iam-user',
            'filters': [
                {'UserName': 'zscholl'},
                {'or': access_key_filters}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]['c7n:matched-keys']), 2)

        factory = self.replay_flight_data(
            'test_iam_user_credential_reverse_filter_delete'
        )
        p = self.load_policy({
            'name': 'user-cred-multi-reverse-and',
            'resource': 'iam-user',
            'filters': [
                {'UserName': 'zscholl'},
                *access_key_filters],
            'actions': [
                {'type': 'remove-keys',
                 'disable': True,
                 'matched': True}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]['c7n:matched-keys']), 1)

    def test_access_key_last_service(self):
        # Note we're reusing the old console users flight records
        session_factory = self.replay_flight_data("test_iam_user_console_old")
        p = self.load_policy(
            {
                "name": "user-access-iam",
                "resource": "iam-user",
                "filters": [
                    {
                        "type": "credential",
                        "report_max_age": 86400 * 7,
                        "key": "access_keys.last_used_service",
                        "value": "iam",
                    }
                ],
            },
            session_factory=session_factory,
            cache=True,
        )
        with freezegun.freeze_time("2016-11-25T20:27"):
            resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(sorted([r["UserName"] for r in resources]), ["kapil"])

    def test_old_console_users(self):
        session_factory = self.replay_flight_data("test_iam_user_console_old")
        p = self.load_policy(
            {
                "name": "old-console-only-users",
                "resource": "iam-user",
                "filters": [
                    {
                        "type": "credential",
                        "report_delay": 0.01,
                        "key": "access_keys",
                        "value": "absent",
                    },
                    {
                        "type": "credential",
                        "key": "password_last_used",
                        "value_type": "age",
                        "value": 30,
                        "op": "greater-than",
                    },
                ],
            },
            session_factory=session_factory,
            cache=True,
        )

        with freezegun.freeze_time("2016-11-25T20:27:00+00:00"):
            resources = p.run()
        self.assertEqual(len(resources), 3)
        self.assertEqual(
            sorted([r["UserName"] for r in resources]), ["anthony", "chrissy", "matt"]
        )

    def test_record_transform(self):
        info = {
            "access_key_2_active": "false",
            "password_next_rotation": "2017-01-24T13:15:33+00:00",
            "access_key_2_last_rotated": "N/A",
            "mfa_active": "true",
            "cert_1_active": "false",
            "cert_1_last_rotated": "N/A",
            "access_key_1_last_used_date": "N/A",
            "arn": "arn:aws:iam::644160558196:user/anthony",
            "cert_2_active": "false",
            "password_enabled": "true",
            "access_key_2_last_used_region": "N/A",
            "password_last_changed": "2016-10-26T13:15:33+00:00",
            "access_key_1_last_rotated": "N/A",
            "user_creation_time": "2016-10-06T16:11:27+00:00",
            "access_key_1_last_used_service": "N/A",
            "user": "anthony",
            "password_last_used": "2016-10-26T13:14:37+00:00",
            "cert_2_last_rotated": "N/A",
            "access_key_2_last_used_date": "N/A",
            "access_key_2_last_used_service": "N/A",
            "access_key_1_last_used_region": "N/A",
            "access_key_1_active": "false",
        }
        credential = UserCredentialReport({}, None)
        credential.process_user_record(info)
        self.assertEqual(
            info,
            {
                "arn": "arn:aws:iam::644160558196:user/anthony",
                "mfa_active": True,
                "password_enabled": True,
                "password_last_changed": "2016-10-26T13:15:33+00:00",
                "password_last_used": "2016-10-26T13:14:37+00:00",
                "password_next_rotation": "2017-01-24T13:15:33+00:00",
                "user": "anthony",
                "user_creation_time": "2016-10-06T16:11:27+00:00",
            },
        )

    def test_record_transform_with_keys(self):
        info = {
            "access_key_2_active": "false",
            "password_next_rotation": "2017-01-24T13:15:33+00:00",
            "access_key_2_last_rotated": "N/A",
            "mfa_active": "true",
            "cert_1_active": "false",
            "cert_1_last_rotated": "N/A",
            "access_key_1_last_used_date": "N/A",
            "arn": "arn:aws:iam::644160558196:user/anthony",
            "cert_2_active": "false",
            "password_enabled": "true",
            "access_key_2_last_used_region": "N/A",
            "password_last_changed": "2016-10-26T13:15:33+00:00",
            "access_key_1_last_rotated": "2019-12-04T13:22:47+00:00",
            "user_creation_time": "2016-10-06T16:11:27+00:00",
            "access_key_1_last_used_service": "N/A",
            "user": "anthony",
            "password_last_used": "2016-10-26T13:14:37+00:00",
            "cert_2_last_rotated": "N/A",
            "access_key_2_last_used_date": "N/A",
            "access_key_2_last_used_service": "N/A",
            "access_key_1_last_used_region": "N/A",
            "access_key_1_active": "false",
        }
        credential = UserCredentialReport({}, None)
        credential.process_user_record(info)
        self.assertEqual(
            info,
            {
                "access_keys": [{
                    "active": False,
                    "last_rotated": "2019-12-04T13:22:47+00:00",
                    "last_used_date": None,
                    "last_used_region": None,
                    "last_used_service": None
                }],
                "arn": "arn:aws:iam::644160558196:user/anthony",
                "mfa_active": True,
                "password_enabled": True,
                "password_last_changed": "2016-10-26T13:15:33+00:00",
                "password_last_used": "2016-10-26T13:14:37+00:00",
                "password_next_rotation": "2017-01-24T13:15:33+00:00",
                "user": "anthony",
                "user_creation_time": "2016-10-06T16:11:27+00:00",
            },
        )


class IamTagRetry(BaseTest):

    def test_iam_tag_actions_retry_concurrent_modification(self):
        self.patch(time, "sleep", lambda _: None)
        cases = (
            (RoleTag, "tag_role", "RoleName"),
            (RoleRemoveTag, "untag_role", "RoleName"),
            (UserTag, "tag_user", "UserName"),
            (UserRemoveTag, "untag_user", "UserName"),
        )

        for action_class, operation_name, id_key in cases:
            with self.subTest(operation=operation_name):
                resource = {id_key: "resource-one"}
                missing = {id_key: "resource-missing"}
                if operation_name.startswith("untag_"):
                    tag_key, tags = "TagKeys", ["Env"]
                else:
                    tag_key, tags = "Tags", [{"Key": "Env", "Value": "Dev"}]
                client = botocore.session.get_session().create_client(
                    "iam",
                    region_name="us-east-1",
                    aws_access_key_id="access-key",
                    aws_secret_access_key="secret-key",
                )
                expected = {**resource, tag_key: tags}
                missing_expected = {**missing, tag_key: tags}
                stubber = Stubber(client)
                stubber.add_client_error(
                    operation_name,
                    service_error_code="ConcurrentModification",
                    service_message="simultaneous change",
                    http_status_code=409,
                    expected_params=expected,
                )
                stubber.add_response(operation_name, {}, expected)
                stubber.add_client_error(
                    operation_name,
                    service_error_code="NoSuchEntity",
                    service_message="missing",
                    http_status_code=404,
                    expected_params=missing_expected,
                )

                action = action_class({}, mock.Mock())
                with stubber, mock.patch.object(
                    client, operation_name, wraps=getattr(client, operation_name)
                ) as operation:
                    action.process_resource_set(client, [resource, missing], tags)

                self.assertEqual(operation.call_count, 3)
                self.assertEqual(
                    operation.call_args_list,
                    [
                        mock.call(**expected),
                        mock.call(**expected),
                        mock.call(**missing_expected),
                    ],
                )

    def test_iam_tag_retry_uses_single_attempt_budget(self):
        sleep = mock.Mock()
        self.patch(time, "sleep", sleep)
        client = botocore.session.get_session().create_client(
            "iam",
            region_name="us-east-1",
            aws_access_key_id="access-key",
            aws_secret_access_key="secret-key",
        )
        expected = {
            "RoleName": "resource-one",
            "Tags": [{"Key": "Env", "Value": "Dev"}],
        }
        stubber = Stubber(client)
        for attempt in range(8):
            throttled = attempt % 2 == 0
            stubber.add_client_error(
                "tag_role",
                service_error_code="Throttling" if throttled else "ConcurrentModification",
                service_message="retry",
                http_status_code=429 if throttled else 409,
                expected_params=expected,
            )

        action = RoleTag({}, mock.Mock())
        with stubber, mock.patch.object(
            client, "tag_role", wraps=client.tag_role
        ) as operation:
            with self.assertRaises(ClientError):
                action.process_resource_set(
                    client,
                    [{"RoleName": "resource-one"}],
                    [{"Key": "Env", "Value": "Dev"}],
                )

        self.assertEqual(operation.call_count, 8)
        self.assertEqual(sleep.call_count, 7)


class IamUserTag(BaseTest):

    def test_iam_user_actions(self):
        factory = self.replay_flight_data('test_iam_user_tags')
        p = self.load_policy({
            'name': 'iam-tag',
            'resource': 'iam-user',
            'filters': [{
                'tag:Role': 'Dev'}],
            'actions': [
                {'type': 'tag',
                 'tags': {'Env': 'Dev'}},
                {'type': 'remove-tag',
                 'tags': ['Role']},
                {'type': 'mark-for-op',
                 'op': 'delete',
                 'days': 2}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

        client = factory().client('iam')
        if self.recording:
            time.sleep(1)
        user = client.get_user(UserName=resources[0]['UserName']).get('User')
        self.assertEqual(
            {t['Key']: t['Value'] for t in resources[0]['Tags']},
            {'Role': 'Dev'})
        self.assertEqual(
            {t['Key']: t['Value'] for t in user['Tags']},
            {'Env': 'Dev',
             'maid_status': 'Resource does not meet policy: delete@2019/01/25'})

    def test_iam_user_add_remove_groups(self):
        factory = self.replay_flight_data('test_iam_user_add_remove_groups')
        client = factory().client('iam')
        response = client.list_groups_for_user(UserName='Bob')
        self.assertEqual(len(response.get('Groups')), 0)
        p = self.load_policy({
            'name': 'add-remove-user',
            'resource': 'iam-user',
            'filters': [{'type': 'value', 'key': 'UserName', 'value': 'Bob'}],
            'actions': [
                {'type': 'set-groups', 'state': 'add', 'group': 'AdminGroup'}
            ]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        response = client.list_groups_for_user(UserName='Bob')
        self.assertEqual(len(response.get('Groups')), 1)
        self.assertEqual(response.get('Groups')[0]['GroupName'], 'AdminGroup')
        p = self.load_policy({
            'name': 'add-remove-user',
            'resource': 'iam-user',
            'filters': [{'type': 'value', 'key': 'UserName', 'value': 'Bob'}],
            'actions': [
                {'type': 'set-groups', 'state': 'remove', 'group': 'AdminGroup'}
            ]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        response = client.list_groups_for_user(UserName='Bob')
        self.assertEqual(len(response.get('Groups')), 0)


class IAMMFAFilter(BaseTest):

    def test_iam_mfa_filter(self):
        self.patch(UserMfaDevice, "executor_factory", MainThreadExecutor)
        session_factory = self.replay_flight_data("test_iam_mfa_filter")
        p = self.load_policy(
            {
                "name": "iam-mfa",
                "resource": "iam-user",
                "filters": [{"type": "mfa-device", "value": []}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)


@terraform('iam_role_delete', teardown=terraform.TEARDOWN_IGNORE)
def test_iam_role_delete(test, iam_role_delete):
    session_factory = test.replay_flight_data('test_iam_role_delete')
    client = session_factory().client('iam')
    pdata = {
        'name': 'group-delete',
        'resource': 'iam-role',
        'mode': {
            'type': 'cloudtrail',
            'events': [{
                'source': 'source',
                'event': 'event',
                'ids': "RoleNames"}]
        },
        'actions': [{'type': 'delete', 'force': True}]
    }

    event = {'detail': {
        'eventName': 'event', 'eventSource': 'source',
        'RoleNames': [iam_role_delete['aws_iam_role.test_role.name']]}}
    if test.recording:
        time.sleep(3)
    p = test.load_policy(pdata, session_factory=session_factory)
    resources = p.push(event)
    assert len(resources) == 1

    with pytest.raises(client.exceptions.NoSuchEntityException):
        client.get_role(RoleName=iam_role_delete['aws_iam_role.test_role.name'])

    with pytest.raises(client.exceptions.NoSuchEntityException):
        client.list_instance_profiles_for_role(
            RoleName=iam_role_delete['aws_iam_role.test_role.name'])

    with pytest.raises(client.exceptions.NoSuchEntityException):
        client.remove_role_from_instance_profile(
            RoleName=iam_role_delete['aws_iam_role.test_role.name'],
            InstanceProfileName='test_profile')

    with pytest.raises(client.exceptions.NoSuchEntityException):
        client.delete_instance_profile(InstanceProfileName='test_profile')


class IamRoleTest(BaseTest):

    def test_iam_role_post(self):
        factory = self.replay_flight_data("test_security_hub_iam_role")
        policy = self.load_policy(
            {
                "name": "iam-role-finding",
                "resource": "iam-role",
                "filters": [{"type": "value", "key": "RoleName", "value": "app1"}],
                "actions": [
                    {
                        "type": "post-finding",
                        "severity": 10,
                        "severity_normalized": 10,
                        "types": [
                            "Software and Configuration Checks/AWS Security Best Practices"
                        ],
                    }
                ],
            },
            config={"account_id": "101010101111"},
            session_factory=factory,
        )

        resources = policy.resource_manager.get_resources(['app1'])
        self.assertEqual(len(resources), 1)
        rfinding = policy.resource_manager.actions[0].format_resource(
            resources[0])
        self.maxDiff = None
        self.assertIn('AssumeRolePolicyDocument', rfinding['Details']['AwsIamRole'])
        rfinding['Details']['AwsIamRole'].pop('AssumeRolePolicyDocument')
        self.assertEqual(rfinding, {
            'Details': {'AwsIamRole': {
                'CreateDate': '2018-05-24T13:34:59+00:00',
                'MaxSessionDuration': 3600,
                'Path': '/',
                'RoleId': 'AROAIGK7B2VUDZL4I73HK',
                'RoleName': 'app1'}},
            'Id': 'arn:aws:iam::101010101111:role/app1',
            'Partition': 'aws',
            'Region': 'us-east-1',
            'Type': 'AwsIamRole'})
        shape_validate(rfinding['Details']['AwsIamRole'], 'AwsIamRoleDetails', 'securityhub')

    def test_iam_role_inuse(self):
        session_factory = self.replay_flight_data("test_iam_role_inuse")
        self.patch(UsedIamRole, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-inuse-role",
                "resource": "iam-role",
                "filters": [{"type": "used", "state": True}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_iam_role_unused(self):
        session_factory = self.replay_flight_data("test_iam_role_unused")
        self.patch(UnusedIamRole, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {"name": "iam-inuse-role", "resource": "iam-role", "filters": ["unused"]},
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(
            p.resource_manager.get_arns(resources),
            ['arn:aws:iam::644160558196:role/service-role/AmazonSageMaker-ExecutionRole-20180108T122369'])  # NOQA

        self.assertDeprecation(p, """
            policy 'iam-inuse-role'
              filters:
                unused: filter has been deprecated (use the 'used' filter with 'state' attribute)
            """)

    def test_iam_role_get_resources(self):
        session_factory = self.replay_flight_data("test_iam_role_get_resource")
        p = self.load_policy(
            {"name": "iam-role-exists", "resource": "iam-role"},
            session_factory=session_factory,
        )
        resources = p.resource_manager.get_resources(
            ['cloudcustodian-test']
        )
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['RoleId'], "AROAIGK7B2VUDZL4I73HK")

    def test_iam_role_actions(self):
        factory = self.replay_flight_data('test_iam_role_tags')
        p = self.load_policy({
            'name': 'iam-role-tag',
            'resource': 'iam-role',
            'filters': [{
                'tag:Role': 'Dev'}],
            'actions': [
                {'type': 'tag',
                 'tags': {'Env': 'Dev'}},
                {'type': 'remove-tag',
                 'tags': ['Application']},
                {'type': 'mark-for-op',
                 'op': 'delete',
                 'days': 2}
            ]
        },
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

        client = factory().client('iam')
        if self.recording:
            time.sleep(1)
        role = client.get_role(RoleName=resources[0]['RoleName']).get('Role')
        self.assertEqual(
            {'Role': 'Dev'},
            {t['Key']: t['Value'] for t in resources[0]['Tags'] if t['Key'] == 'Role'})
        self.assertEqual(
            {'Dev'},
            {t['Value'] for t in role['Tags'] if t['Key'] == 'Env'})
        self.assertNotIn(
            {'Application'},
            {t['Key'] for t in role['Tags']})
        self.assertEqual(
            {'maid_status': 'Resource does not meet policy: delete@2019/01/25'},
            {t['Key']: t['Value'] for t in resources[0]['Tags'] if t['Key'] == 'maid_status'})

    def test_iam_role_set_boundary(self):
        factory = self.replay_flight_data('test_iam_role_set_boundary')
        p = self.load_policy({
            'name': 'boundary',
            'resource': 'iam-role',
            'filters': [
                {'RoleName': 'accountmgr-dev'},
                {'PermissionsBoundary': 'absent'}
            ],
            'actions': [{
                'type': 'set-boundary',
                'policy': 'arn:aws:iam::644160558196:policy/BlackListIamList'
            }]},
            session_factory=factory)
        resources = p.run()
        assert len(resources) == 1
        assert resources[0]['RoleName'] == 'accountmgr-dev'
        if self.recording:
            time.sleep(2)
        client = factory().client('iam')
        assert client.get_role(RoleName='accountmgr-dev')[
            'Role'].get('PermissionsBoundary', {}) == {
                'PermissionsBoundaryType': 'Policy',
                'PermissionsBoundaryArn': 'arn:aws:iam::644160558196:policy/BlackListIamList',
        }

    def test_iam_role_remove_boundary(self):
        factory = self.replay_flight_data('test_iam_role_remove_boundary')
        p = self.load_policy({
            'name': 'boundary',
            'resource': 'iam-role',
            'filters': [
                {'RoleName': 'accountmgr-dev'},
                {'PermissionsBoundary': 'present'}
            ],
            'actions': [{
                'type': 'set-boundary',
                'state': 'absent',
            }]},
            session_factory=factory)
        p.resource_manager.execution_factory = MainThreadExecutor
        resources = p.run()
        assert len(resources) == 1
        assert resources[0]['RoleName'] == 'accountmgr-dev'
        if self.recording:
            time.sleep(5)
        client = factory().client('iam')
        assert client.get_role(RoleName='accountmgr-dev')[
            'Role'].get('PermissionsBoundary', {}) == {}


class IamUserTest(BaseTest):

    def test_iam_user_set_boundary(self):
        factory = self.replay_flight_data('test_iam_user_set_boundary')
        p = self.load_policy({
            'name': 'boundary',
            'resource': 'iam-user',
            'filters': [
                {'UserName': 'devbot'},
                {'PermissionsBoundary': 'absent'}],
            'actions': [{
                'type': 'set-boundary',
                'policy': 'arn:aws:iam::644160558196:policy/BlackListIamList',
            }]},
            session_factory=factory)

        resources = p.run()
        assert len(resources) == 1
        assert resources[0]['UserName'] == 'devbot'

        if self.recording:
            time.sleep(1)
        client = factory().client('iam')
        assert client.get_user(UserName='devbot')['User'].get('PermissionsBoundary', {}) == {
            'PermissionsBoundaryType': 'Policy',
            'PermissionsBoundaryArn': 'arn:aws:iam::644160558196:policy/BlackListIamList'
        }

    def test_iam_user_boundary_remove(self):
        factory = self.replay_flight_data('test_iam_user_remove_boundary')
        p = self.load_policy({
            'name': 'boundary',
            'resource': 'iam-user',
            'filters': [
                {'UserName': 'devbot'},
                {'PermissionsBoundary': 'present'}],
            'actions': [{
                'type': 'set-boundary', 'state': 'absent'}]},
            session_factory=factory)

        resources = p.run()
        assert len(resources) == 1
        assert resources[0]['UserName'] == 'devbot'

        if self.recording:
            time.sleep(1)
        client = factory().client('iam')
        assert client.get_user(UserName='devbot')['User'].get('PermissionsBoundary', {}) == {}

    def test_iam_user_set_policy(self):
        session_factory = self.replay_flight_data("test_iam_user_set_policy")
        client = session_factory().client("iam")

        p = self.load_policy(
            {
                "name": "iam-user-set-policy",
                "resource": "aws.iam-user",
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "attached",
                        "arn": "arn:aws:iam::123456789012:policy/my-iam-policy"
                    }
                ]
            },
            session_factory=session_factory
        )
        resources = p.run()

        self.assertEqual(len(resources), 1)
        self.assertIn('test', resources[0]['UserName'])

        policies = client.list_attached_user_policies(UserName="test")
        self.assertEqual(len(policies['AttachedPolicies']), 1)
        self.assertEqual(policies['AttachedPolicies'][0]["PolicyName"], "my-iam-policy")

        p = self.load_policy(
            {
                "name": "iam-user-set-policy",
                "resource": "aws.iam-user",
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "detached",
                        "arn": "*"
                    }
                ]
            },
            session_factory=session_factory
        )
        resources = p.run()

        self.assertEqual(len(resources), 1)
        self.assertIn('test', resources[0]['UserName'])

        policies = client.list_attached_user_policies(UserName="test")
        self.assertEqual(len(policies['AttachedPolicies']), 0)

    def test_iam_user_usage_no_such_entity(self):
        p = self.load_policy({
            'name': 'usage-check',
            'resource': 'iam-user',
            'filters': [
                {'type': 'usage',
                 'ServiceNamespace': 'dynamodb',
                 'TotalAuthenticatedEntities': 1,
                 'poll-delay': 0.1,
                 'match-operator': 'any'}]})

        # A lot of mock to get to an error on a specific api call.
        p.resource_manager.session_factory = sf = mock.MagicMock()
        sf.region = 'us-east-1'
        sf.return_value = f = mock.MagicMock()
        f.client.return_value = c = mock.MagicMock()
        c.generate_service_last_accessed_details.side_effect = ClientError(
            {'Error': {'Code': 'ResourceNotFoundException',
                       'Message': 'MonkeyWrench'}},
            'generate_service_last_accessed_details')
        c.exceptions.NoSuchEntityException = ClientError

        resources = p.resource_manager.filter_resources(
            [{'UserName': 'Kapil', 'Arn': 'arn:x'}])
        self.assertEqual(resources, [])

    def test_iam_user_augment_access_denied(self):
        p = self.load_policy({
            'name': 'iam-user-augment-access-denied',
            'resource': 'iam-user'})

        p.resource_manager.session_factory = sf = mock.MagicMock()
        sf.region = 'issue-10291'
        sf.return_value = f = mock.MagicMock()
        f.client.return_value = c = mock.MagicMock()
        c.get_user.side_effect = ClientError(
            {'Error': {'Code': 'AccessDenied',
                       'Message': 'MonkeyWrench'}},
            'get_user')
        c.exceptions.NoSuchEntityException = ClientError

        with self.assertRaises(ClientError) as ctx:
            p.resource_manager.source.augment([{'UserName': 'Kapil'}])
        self.assertEqual(ctx.exception.response['Error']['Code'], 'AccessDenied')

    def test_iam_role_augment_not_found(self):
        p = self.load_policy({
            'name': 'iam-role-augment-not-found',
            'resource': 'iam-role'})

        p.resource_manager.session_factory = sf = mock.MagicMock()
        sf.region = 'us-east-1'
        sf.return_value = f = mock.MagicMock()
        f.client.return_value = c = mock.MagicMock()
        c.get_role.side_effect = ClientError(
            {'Error': {'Code': 'AccessDenied',
                       'Message': 'The role with name test-role cannot be found.'}},
            'get_role')

        with self.assertRaises(ClientError) as ctx:
            p.resource_manager.source.augment([{'RoleName': 'test-role'}])
        self.assertEqual(ctx.exception.response['Error']['Code'], 'AccessDenied')

    def test_iam_role_augment_resource_not_found_ignored(self):
        p = self.load_policy({
            'name': 'iam-role-augment-resource-not-found',
            'resource': 'iam-role'})

        p.resource_manager.session_factory = sf = mock.MagicMock()
        sf.region = 'us-east-1'
        sf.return_value = f = mock.MagicMock()
        f.client.return_value = c = mock.MagicMock()
        c.get_role.side_effect = ClientError(
            {'Error': {'Code': 'ResourceNotFoundException',
                       'Message': 'The role with name test-role cannot be found.'}},
            'get_role')

        results = p.resource_manager.source.augment([{'RoleName': 'test-role'}])
        self.assertEqual(results, [])

    def test_iam_user_usage(self):
        factory = self.replay_flight_data('test_iam_user_usage')
        p = self.load_policy({
            'name': 'usage-check',
            'resource': 'iam-user',
            'mode': {
                'type': 'cloudtrail',
                'events': [{'event': '', 'source': '', 'ids': 'ids'}]},
            'filters': [
                {'UserName': 'kapil'},
                {'type': 'usage',
                 'ServiceNamespace': 'dynamodb',
                 'TotalAuthenticatedEntities': 1,
                 'poll-delay': 0.1,
                 'match-operator': 'any'}]}, session_factory=factory)
        resources = p.push({'detail': {
            'eventName': '', 'eventSource': '', 'ids': ['kapil']}}, None)
        self.assertEqual(len(resources), 1)

    def test_iam_user_check_permissions_validation(self):
        invalid_actions = ['', '*', ':', 'iam', 's3:', ':GetObject']
        valid_actions = ['*:*', 's3:GetObject', 'iam:GetUser']

        def _policy_with_action(action):
            return {
                "name": "check-permissions-test-policy",
                "resource": "aws.iam-user",
                'filters': [{'type': 'check-permissions', 'match': 'allowed', 'actions': [action]}],
            }

        for action in invalid_actions:
            self.assertRaises(PolicyValidationError, self.load_policy, _policy_with_action(action))

        for action in valid_actions:
            p = self.load_policy(_policy_with_action(action))
            p.validate()

    def test_iam_user_check_permissions(self):
        factory = self.replay_flight_data('test_iam_user_check_permissions')
        p = self.load_policy({
            'name': 'perm-check',
            'resource': 'iam-user',
            'mode': {
                'type': 'cloudtrail',
                'events': [{'event': '', 'source': '', 'ids': 'ids'}],
            },
            'filters': [
                {'UserName': 'kapil'},
                {'type': 'check-permissions',
                 'match': {'EvalDecision': 'allowed'},
                 'actions': ['sqs:CreateUser']}]},
            session_factory=factory)
        resources = p.push({'detail': {
            'eventName': '', 'eventSource': '', 'ids': ['kapil']}}, None)
        self.assertEqual(len(resources), 1)
        self.assertTrue('c7n:perm-matches' in resources[0])

    @functional
    def test_iam_user_delete(self):
        # To get this test to work against live AWS I had to attach the
        # following explicit policy.  Even root accounts don't work
        # without this policy:
        #
        # {
        #     "Version": "2012-10-17",
        #     "Statement": [{
        #         "Effect": "Allow",
        #         "Action": ["iam:*"],
        #         "Resource": "*"
        #     }]
        # }

        factory = self.replay_flight_data("test_iam_user_delete")
        name = "alice"
        client = factory().client("iam")
        client.create_user(UserName=name, Path="/test/")
        p = self.load_policy(
            {
                "name": "iam-user-delete",
                "resource": "iam-user",
                "filters": [{"UserName": name}],
                "actions": ["delete"],
            },
            session_factory=factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        users = client.list_users(PathPrefix="/test/").get("Users", [])
        self.assertEqual(users, [])

    def test_iam_user_access_key_multi_chain(self):
        factory = self.replay_flight_data(
            'test_iam_user_access_key_multi_chain')
        p = self.load_policy({
            'name': 'key-chain',
            'resource': 'iam-user',
            'source': 'config',
            'query': [
                {'clause': "resourceId = 'AIDAIFSHVFT46NXYGWMEI'"}],
            'filters': [
                {'type': 'access-key',
                 'key': 'Status',
                 'value': 'Active'},
                {'type': 'access-key',
                 'match-operator': 'and',
                 'value_type': 'age',
                 'key': 'CreateDate',
                 'op': 'greater-than',
                 'value': 10000},
            ],
            'actions': [
                {'type': 'remove-keys',
                 'matched': True}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]['c7n:AccessKeys']), 2)
        self.assertEqual(len(resources[0]['c7n:matched-keys']), 1)
        self.assertEqual(
            resources[0]['c7n:matched-keys'][0]['AccessKeyId'],
            'AKIAI5PSD5WUP3AO2OPA')

    def test_iam_user_access_key_multi(self):
        factory = self.replay_flight_data('test_iam_user_access_key_multi')
        p = self.load_policy({
            'name': 'user-del',
            'resource': 'iam-user',
            'filters': [
                {'UserName': 'kapil'},
                {'type': 'access-key', 'key': 'Status', 'value': 'Active'},
                {'type': 'access-key', 'key': 'CreateDate',
                 'value_type': 'age', 'value': 90, 'op': 'greater-than'}
            ]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]['c7n:matched-keys']), 1)
        self.assertEqual(
            resources[0]['c7n:matched-keys'][0]['c7n:match-type'], 'access')

    def test_iam_user_ssh_key_filter(self):
        factory = self.replay_flight_data('test_iam_user_ssh_key_filter')
        p = self.load_policy({
            'name': 'iam-user-old-ssh-keys',
            'source': 'config',
            'query': [
                {'clause': "resourceName = 'test3'"},
            ],
            'resource': 'iam-user',
            'filters': [
                {'type': 'ssh-key', 'key': 'Status', 'value': 'Active'},
                {'type': 'ssh-key', 'key': 'UploadDate',
                 'value_type': 'age', 'value': 90, 'op': 'greater-than'},
            ]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]['c7n:matched-ssh-keys']), 1)

    def test_iam_user_delete_ssh_keys(self):
        factory = self.replay_flight_data('test_iam_user_delete_ssh_keys')
        user_name = 'test2'
        p = self.load_policy({
            'name': 'iam-user-delete-ssh-keys',
            'resource': 'iam-user',
            'source': 'config',
            'query': [
                {'clause': "resourceName = 'test2'"},
            ],
            'filters': [
                {'type': 'ssh-key', 'key': 'Status', 'value': 'Active'},
            ],
            'actions': [
                {'type': 'delete-ssh-keys'},
            ]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]['c7n:matched-ssh-keys']), 1)
        client = p.session_factory().client('iam')
        keys = client.list_ssh_public_keys(UserName=user_name)['SSHPublicKeys']
        self.assertEqual(len(keys), 0)

    def test_iam_user_delete_some_access(self):
        # TODO: this test could use a rewrite
        factory = self.replay_flight_data("test_iam_user_delete_options")
        p = self.load_policy(
            {
                "name": "iam-user-delete",
                "resource": "iam-user",
                "filters": [
                    {"UserName": "test_user"},
                    {"type": "access-key", "key": "Status", "value": "Active"},
                    {"type": "credential", "report_max_age": 1543724277,
                     "key": "password_enabled", "value": True}],
                "actions": [{
                    "type": "delete",
                    "options": ["console-access", "access-keys"]}],
            },
            session_factory=factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)
        resources = p.run()
        self.assertFalse(resources)

        p = self.load_policy(
            {
                "name": "iam-user-delete",
                "resource": "iam-user",
                "filters": [{"UserName": "test_user"}],
            },
            session_factory=factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_iam_user_policy(self):
        session_factory = self.replay_flight_data("test_iam_user_admin_policy")
        self.patch(UserPolicy, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-user-policy",
                "resource": "iam-user",
                "filters": [
                    {
                        "type": "policy",
                        "key": "PolicyName",
                        "value": "AdministratorAccess",
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(resources[0]["UserName"], "alphabet_soup")

    def test_iam_user_policy_include_via(self):
        session_factory = self.replay_flight_data("test_iam_user_admin_policy_include_via")
        self.patch(UserPolicy, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-user-policy",
                "resource": "iam-user",
                "filters": [
                    {
                        "type": "policy",
                        "key": "PolicyName",
                        "value": "AdministratorAccess",
                        "include-via": True,
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)
        self.assertEqual(resources[0]["UserName"], "alphabet_soup_1")
        self.assertEqual(len(resources[0]["c7n:Policies"]), 2)
        self.assertEqual(resources[1]["UserName"], "alphabet_soup_2")
        self.assertEqual(len(resources[1]["c7n:Policies"]), 2)

    def test_iam_user_policy_dedup(self):
        # A user with more than one matching policy must be returned exactly
        # once, matched users keep their input order, and non-matching users
        # are excluded. Guards the dedup behavior of UserPolicy.process.
        self.patch(UserPolicy, "executor_factory", MainThreadExecutor)
        f = UserPolicy(
            {"type": "policy", "key": "PolicyName", "value": "AdministratorAccess"},
            mock.MagicMock(),
        )
        admin = {"PolicyName": "AdministratorAccess"}
        readonly = {"PolicyName": "ReadOnlyAccess"}
        resources = [
            {"UserName": "u1", "c7n:Policies": [admin, admin]},
            {"UserName": "u2", "c7n:Policies": [readonly]},
            {"UserName": "u3", "c7n:Policies": [readonly, admin]},
        ]
        with mock.patch.object(UserPolicy, "user_policies"):
            matched = f.process(resources)
        self.assertEqual([r["UserName"] for r in matched], ["u1", "u3"])

    def test_iam_user_access_key_filter(self):
        session_factory = self.replay_flight_data("test_iam_user_access_key_active")
        self.patch(UserAccessKey, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-user-with-key",
                "resource": "iam-user",
                "filters": [{"type": "access-key", "key": "Status", "value": "Active"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["UserName"], "alphabet_soup")

    def test_iam_user_login_profile(self):
        session_factory = self.replay_flight_data('test_iam_user_login_profile')
        p = self.load_policy(
            {
                "name": "iam-users-with-console-access",
                "resource": "iam-user",
                "filters": [{"type": "login-profile"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["UserName"], "test-user-console-access")

    def test_iam_user_service_specific_credentials_filter(self):
        session_factory = self.replay_flight_data(
            "test_iam_user_service_specific_credentials_filter"
        )
        self.patch(UserServiceSpecificCredentials, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-user-with-service-specific-credentials",
                "resource": "iam-user",
                "filters": [
                    {
                        "type": "service-specific-credentials",
                        "key": "Status",
                        "value": "Active",
                    },
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["UserName"], "testuser-8aa8c470")
        self.assertTrue("c7n:ServiceSpecificCredentials" in resources[0])
        self.assertTrue("c7n:matched-service-specific-credentials" in resources[0])

    def test_iam_user_service_specific_credentials_filter_by_service(self):
        session_factory = self.replay_flight_data(
            "test_iam_user_service_specific_credentials_service"
        )
        self.patch(UserServiceSpecificCredentials, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-user-with-codecommit-credentials",
                "resource": "iam-user",
                "filters": [
                    {
                        "type": "service-specific-credentials",
                        "key": "ServiceName",
                        "value": "codecommit.amazonaws.com",
                    },
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["UserName"], "testuser-8aa8c470")
        self.assertEqual(len(resources[0]["c7n:matched-service-specific-credentials"]), 3)
        self.assertEqual(
            resources[0]["c7n:matched-service-specific-credentials"][0]["ServiceName"],
            "codecommit.amazonaws.com"
        )
        # Active, page 1.
        self.assertEqual(
            resources[0]["c7n:matched-service-specific-credentials"][0]["ServiceSpecificCredentialId"],
            "ACCACKCEVSQ6C2EXAMPLE"
        )
        self.assertEqual(
            resources[0]["c7n:matched-service-specific-credentials"][1]["ServiceName"],
            "codecommit.amazonaws.com"
        )
        # Inactive, page 1.
        self.assertEqual(
            resources[0]["c7n:matched-service-specific-credentials"][1]["ServiceSpecificCredentialId"],
            "ACCACKCEVSQ6A1EX4MPLE"
        )
        # Active, page 2.
        self.assertEqual(
            resources[0]["c7n:matched-service-specific-credentials"][2]["ServiceName"],
            "codecommit.amazonaws.com"
        )
        self.assertEqual(
            resources[0]["c7n:matched-service-specific-credentials"][2]["ServiceSpecificCredentialId"],
            "ACCACKCEVSQ6F7EXAMPLE"
        )

    def test_iam_user_service_specific_credentials_filter_by_age(self):
        session_factory = self.replay_flight_data(
            "test_iam_user_service_specific_credentials_age"
        )
        self.patch(UserServiceSpecificCredentials, "executor_factory", MainThreadExecutor)
        with freezegun.freeze_time("2021-01-15"):
            p = self.load_policy(
                {
                    "name": "iam-user-with-old-service-credentials",
                    "resource": "iam-user",
                    "filters": [
                        {
                            "type": "service-specific-credentials",
                            "key": "CreateDate",
                            "value_type": "age",
                            "value": 90,
                            "op": "greater-than",
                        },
                    ],
                },
                session_factory=session_factory,
            )
            resources = p.run()
            self.assertEqual(len(resources), 1)
            self.assertEqual(resources[0]["UserName"], "testuser-8aa8c470")

    def test_iam_user_delete_service_specific_credentials(self):
        session_factory = self.replay_flight_data(
            "test_iam_user_delete_service_specific_credentials"
        )
        p = self.load_policy(
            {
                "name": "iam-user-delete-service-credentials",
                "resource": "iam-user",
                "filters": [
                    {
                        "UserName": "testuser-8aa8c470",
                    },
                ],
                "actions": [
                    {
                        "type": "delete",
                        "options": ["service-specific-credentials"],
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)


@terraform('iam_user', teardown=terraform.TEARDOWN_IGNORE)
def test_iam_user_disable_ssh_keys(test, iam_user):
    factory = test.replay_flight_data('test_iam_user_disable_ssh_keys')
    username = iam_user['aws_iam_user.user.name']

    if test.recording:
        time.sleep(5)

    p = test.load_policy({
        'name': 'iam-user-ssh-keys',
        'resource': 'iam-user',
        'filters': [
            {
                'type': 'value',
                'key': 'UserName',
                'value': username
            },
            {'type': 'ssh-key', 'key': 'Status', 'value': 'Active'},
        ],
        'actions': [
            {'type': 'delete-ssh-keys', 'disable': True, 'matched': True},
        ]},
        session_factory=factory)

    resources = p.run()
    test.assertEqual(len(resources), 1)
    test.assertEqual(len(resources[0]['c7n:matched-ssh-keys']), 1)

    client = p.session_factory().client('iam')
    keys = client.list_ssh_public_keys(UserName=username)['SSHPublicKeys']
    test.assertTrue(all(
        key['Status'] == 'Inactive' for key in keys
    ))


class IamUserGroupMembership(BaseTest):

    def test_iam_user_group_membership(self):
        session_factory = self.replay_flight_data("test_iam_user_group_membership")
        self.patch(GroupMembership, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-admin-users",
                "resource": "iam-user",
                "filters": [{"type": "group", "key": "GroupName", "value": "QATester"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["UserName"], "kapil")
        self.assertTrue(resources[0]["c7n:Groups"])


class IamInstanceProfileFilterUsage(BaseTest):

    def test_iam_instance_profile_inuse(self):
        session_factory = self.replay_flight_data("test_iam_instance_profile_inuse")
        self.patch(UsedInstanceProfiles, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-inuse-profiles",
                "resource": "iam-profile",
                "filters": ["used"],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(
            p.resource_manager.get_arns(resources),
            ['arn:aws:iam::644160558196:instance-profile/root_joshua'])

    def test_iam_instance_profile_unused(self):
        session_factory = self.replay_flight_data("test_iam_instance_profile_unused")
        self.patch(UnusedInstanceProfiles, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-unused-profiles",
                "resource": "iam-profile",
                "filters": ["unused"],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["Arn"], "arn:aws:iam::644160558196:instance-profile/mandeep")
        self.assertEqual(resources[0]["InstanceProfileName"], "mandeep")


class IamInstanceProfileTags(BaseTest):

    def test_iam_profile_tag_filter(self):
        session_factory = self.replay_flight_data("test_iam_profile_tag_filter")
        p = self.load_policy(
            {
                "name": "iam-profile-missing-owner",
                "resource": "iam-profile",
                "filters": [{"tag:Owner": "absent"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(
            [r["InstanceProfileName"] for r in resources], ["untagged-profile"])
        self.assertEqual(resources[0]["Tags"], [])

        p = self.load_policy(
            {
                "name": "iam-profile-owner",
                "resource": "iam-profile",
                "filters": [{"tag:Owner": "platform"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        # pathed-profile has a non-root path, its arn carries the path
        self.assertEqual(
            [r["InstanceProfileName"] for r in resources],
            ["app-profile", "pathed-profile"])
        self.assertEqual(
            {t["Key"]: t["Value"] for t in resources[0]["Tags"]},
            {"Owner": "platform", "Environment": "dev"})

    def test_iam_profile_tag_actions(self):
        session_factory = self.replay_flight_data("test_iam_profile_tag_actions")
        p = self.load_policy(
            {
                "name": "iam-profile-tag",
                "resource": "iam-profile",
                "filters": [{"tag:Owner": "absent"}],
                "actions": [
                    {"type": "tag", "key": "Owner", "value": "platform"},
                    {"type": "remove-tag", "tags": ["Stale"]},
                ],
            },
            session_factory=session_factory,
        )
        self.assertIn("mark-for-op", p.resource_manager.action_registry)
        self.assertIn("marked-for-op", p.resource_manager.filter_registry)
        # placebo replay does not record request parameters, so spy on the
        # tagging api calls made by the actions and assert what was sent.
        with mock.patch.object(
                c7n_tags, "universal_retry", wraps=c7n_tags.universal_retry) as retry:
            resources = p.run()
        self.assertEqual(
            [r["InstanceProfileName"] for r in resources], ["app-profile"])
        arn = "arn:aws:iam::123456789012:instance-profile/app-profile"
        calls = {c.args[0].__name__: c.kwargs for c in retry.call_args_list}
        self.assertEqual(sorted(calls), ["tag_resources", "untag_resources"])
        self.assertEqual(
            calls["tag_resources"],
            {"ResourceARNList": [arn], "Tags": {"Owner": "platform"}})
        self.assertEqual(
            calls["untag_resources"],
            {"ResourceARNList": [arn], "TagKeys": ["Stale"]})


class IamInstanceProfileActions(BaseTest):

    def test_iam_instance_profile_set_role(self):
        session_factory = self.replay_flight_data("test_iam_instance_profile_set_role")
        client = session_factory().client("iam")
        p = self.load_policy(
            {
                "name": "iam-instance-profile-set-role",
                "resource": "iam-profile",
                "actions": [
                    {"type": "set-role", "role": "my-test-role"}
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)
        instance_profiles = client.list_instance_profiles()
        for profile in instance_profiles['InstanceProfiles']:
            self.assertEqual(profile['Roles'][0]['RoleName'], 'my-test-role')

    def test_iam_instance_profile_set_role_remove(self):
        session_factory = self.replay_flight_data("test_iam_instance_profile_set_role_remove")
        client = session_factory().client("iam")
        p = self.load_policy(
            {
                "name": "iam-instance-profile-set-role-remove",
                "resource": "iam-profile",
                "actions": [
                    {"type": "set-role", "role": ""}
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)
        instance_profiles = client.list_instance_profiles()
        for profile in instance_profiles['InstanceProfiles']:
            self.assertEqual(len(profile['Roles']), 0)

    def test_iam_instance_profile_set_policy_attached(self):
        session_factory = self.replay_flight_data("test_iam_instance_profile_set_policy_attached")
        client = session_factory().client("iam")
        p = self.load_policy(
            {
                "name": "iam-instance-profile-set-policy",
                "resource": "iam-profile",
                "filters": [
                    {
                        "not": [
                            {
                                "type": "has-specific-managed-policy",
                                "key": "PolicyArn",
                                "value": "arn:aws:iam::aws:policy/AdministratorAccess"
                            }
                        ],
                    },
                    {
                        "type": "value",
                        "key": "Roles[].RoleName",
                        "value": "AmazonSSMRoleForInstancesQuickSetup",
                        "op": "in",
                        "value_type": "swap"
                    }
                ],
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "attached",
                        "arn": "arn:aws:iam::aws:policy/AdministratorAccess"
                    }
                ]
            },
            session_factory=session_factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        instance_profiles = client.list_instance_profiles()
        for profile in instance_profiles['InstanceProfiles']:
            if profile['Roles'][0]['RoleName'] == "AmazonSSMRoleForInstancesQuickSetup":
                policies = client.list_attached_role_policies(
                        RoleName="AmazonSSMRoleForInstancesQuickSetup"
                )
                self.assertEqual(len(policies['AttachedPolicies']), 1)
                self.assertEqual(
                        policies['AttachedPolicies'][0]["PolicyName"], "AdministratorAccess"
                )

    def test_iam_instance_profile_set_policy_detached(self):
        session_factory = self.replay_flight_data("test_iam_instance_profile_set_policy_detached")
        client = session_factory().client("iam")
        p = self.load_policy(
            {
                "name": "iam-instance-profile-set-policy",
                "resource": "iam-profile",
                "filters": [
                    {
                        "type": "has-specific-managed-policy",
                        "key": "PolicyArn",
                        "value": "arn:aws:iam::aws:policy/AdministratorAccess"
                    },
                    {
                        "type": "value",
                        "key": "Roles[].RoleName",
                        "value": "AmazonSSMRoleForInstancesQuickSetup",
                        "op": "in",
                        "value_type": "swap"
                    }
                ],
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "detached",
                        "arn": "arn:aws:iam::aws:policy/AdministratorAccess"
                    }
                ]
            },
            session_factory=session_factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        instance_profiles = client.list_instance_profiles()
        for profile in instance_profiles['InstanceProfiles']:
            if profile['Roles'][0]['RoleName'] == "AmazonSSMRoleForInstancesQuickSetup":
                policies = client.list_attached_role_policies(
                        RoleName="AmazonSSMRoleForInstancesQuickSetup"
                )
                self.assertEqual(len(policies['AttachedPolicies']), 0)

    def test_iam_instance_profile_set_policy_wildcard(self):
        session_factory = self.replay_flight_data("test_iam_instance_profile_set_policy_wildcard")
        client = session_factory().client("iam")
        p = self.load_policy(
            {
                "name": "iam-instance-profile-set-policy",
                "resource": "iam-profile",
                "filters": [
                    {
                        "type": "value",
                        "key": "Roles[].RoleName",
                        "value": "AmazonSSMRoleForInstancesQuickSetup",
                        "op": "in",
                        "value_type": "swap"
                    }
                ],
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "detached",
                        "arn": "*"
                    }
                ]
            },
            session_factory=session_factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        instance_profiles = client.list_instance_profiles()
        for profile in instance_profiles['InstanceProfiles']:
            if profile['Roles'][0]['RoleName'] == "AmazonSSMRoleForInstancesQuickSetup":
                policies = client.list_attached_role_policies(
                        RoleName="AmazonSSMRoleForInstancesQuickSetup"
                )
                self.assertEqual(len(policies['AttachedPolicies']), 0)

    def test_iam_instance_profile_set_policy_nosuchentity(self):
        session_factory = self.replay_flight_data(
            "test_iam_instance_profile_set_policy_nosuchentity"
        )
        client = session_factory().client("iam")
        p = self.load_policy(
            {
                "name": "iam-instance-profile-set-policy",
                "resource": "iam-profile",
                "filters": [
                    {
                        "type": "value",
                        "key": "Roles[].RoleName",
                        "value": "AmazonSSMRoleForInstancesQuickSetup",
                        "op": "in",
                        "value_type": "swap"
                    }
                ],
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "detached",
                        "arn": "arn:aws:iam::aws:policy/AdministratorAccessDoesNotExist"
                    }
                ]
            },
            session_factory=session_factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertRaises(
            client.exceptions.NoSuchEntityException,
            client.get_policy,
            PolicyArn="arn:aws:iam::aws:policy/AdministratorAccessDoesNotExist")


class IamPolicyFilterUsage(BaseTest):

    def test_iam_user_policy_permission(self):
        session_factory = self.replay_flight_data('test_iam_policy_check_permission')
        p = self.load_policy({
            'name': 'iam-policy-check',
            'resource': 'iam-policy',
            'mode': {'type': 'cloudtrail', 'events': [
                {'ids': 'ids', 'source': '', 'event': ''}]},
            'filters': [
                {'type': 'check-permissions',
                 'match': 'allowed',
                 'actions': ['ecr:PutImage']}]},
            session_factory=session_factory)
        resources = p.push({'detail': {
            'eventName': '', 'eventSource': '',
            'ids': ["arn:aws:iam::644160558196:policy/service-role/codebuild-policy"]}},
            None)
        self.assertEqual(len(resources), 1)
        self.assertTrue('c7n:policy' in resources[0])
        self.assertTrue('c7n:perm-matches' in resources[0])

    def test_iam_policy_get_resources(self):
        session_factory = self.replay_flight_data("test_iam_policy_get_resource")
        p = self.load_policy(
            {"name": "iam-attached-profiles", "resource": "iam-policy"},
            session_factory=session_factory,
        )
        resources = p.resource_manager.get_resources(
            ["arn:aws:iam::aws:policy/AWSHealthFullAccess"]
        )
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["PolicyName"], "AWSHealthFullAccess")

    def test_iam_attached_policies(self):
        session_factory = self.replay_flight_data("test_iam_policy_attached")
        self.patch(UsedIamPolicies, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-attached-profiles",
                "resource": "iam-policy",
                "filters": ["used"],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 6)

    def test_iam_unattached_policies(self):
        session_factory = self.replay_flight_data("test_iam_policy_unattached")
        self.patch(UnusedIamPolicies, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-attached-profiles",
                "resource": "iam-policy",
                "filters": ["unused"],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)


class IamPolicy(BaseTest):
    def test_iam_policy_delete(self):
        factory = self.replay_flight_data('test_iam_policy_delete')
        p = self.load_policy({
            'name': 'delete-policy',
            'resource': 'iam-policy',
            # Deprecated query format.  Use [{'Scope': 'Local'}] instead.
            'query': [{'Name': 'Scope', 'Value': 'Local'}],
            'filters': [
                {'AttachmentCount': 0},
                {'type': 'value', 'key': 'DefaultVersionId', 'value': 'v1', 'op': 'ne'},
            ],
            'actions': ['delete']},
            session_factory=factory)

        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['PolicyName'], 'IamCreateRoleAndCreatePolicy')

        if self.recording:
            time.sleep(3)

        client = factory().client('iam')
        self.assertRaises(
            client.exceptions.NoSuchEntityException,
            client.get_policy,
            PolicyArn=resources[0]['Arn'])

    def test_iam_query_parser(self):
        queries = [
            {'Scope': 'Local'},
            {'OnlyAttached': True},
            {'MaxItems': 100}
        ]

        self.assertEqual(queries, PolicyQueryParser.parse(queries))

        queries = [{'Name': 'Scope', 'Value': 'Local'}, {'Name': 'OnlyAttached', 'Value': True}]
        result_queries = [{'Scope': 'Local'}, {'OnlyAttached': True}]
        self.assertEqual(result_queries, PolicyQueryParser.parse(queries))

        self.assertRaises(PolicyValidationError, PolicyQueryParser.parse,
                          {'Name': 'Scope', 'Value': ['All', 'Local']})

        self.assertRaises(PolicyValidationError, PolicyQueryParser.parse,
                          [{'Name': 'Scope', 'Value': 'Local'}, {'OnlyAttached': True}])

        self.assertRaises(PolicyValidationError, PolicyQueryParser.parse,
                          [{'Scope': ['All', 'Local']}])

        self.assertRaises(PolicyValidationError, PolicyQueryParser.parse, [{'scope': 'Local'}])

        self.assertRaises(PolicyValidationError, PolicyQueryParser.parse,
                          [{'OnlyAttached': 'True'}])

        self.assertRaises(PolicyValidationError, PolicyQueryParser.parse,
                          [{'Filters': [{'Name': 'Scope'}, {'Values': ['Local']}]}])

        self.assertRaises(PolicyValidationError, PolicyQueryParser.parse,
                          [{'Filters': [{'Name': 'Scope'}, {'Values': ['Local']}]}])

        self.assertRaises(PolicyValidationError, PolicyQueryParser.parse,
                          [{'Scope': 'Local'}, {'Scope': 'All'}])

        self.assertRaises(PolicyValidationError, PolicyQueryParser.parse,
                          [{'MaxItems': '100'}])

    def test_iam_has_allow_all_policies(self):
        session_factory = self.replay_flight_data("test_iam_policy_allow_all")
        self.patch(UnusedIamPolicies, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-has-allow-all",
                "resource": "iam-policy",
                "filters": [
                    {
                        "type": "value",
                        "key": "PolicyName",
                        "value": "MyAdminPolicy",
                    },
                    "has-allow-all",
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_iam_has_allow_all_policies_list_form(self):
        # Regression test: Action/Resource are valid in IAM policy JSON as
        # either a bare string ("*") or a single-element list (["*"]). The
        # filter previously only matched the string form via
        # isinstance(..., str), silently missing an equally common
        # full-admin policy written with list syntax.
        f = AllowAllIamPolicies(data={}, manager=None)
        resource = {'Arn': 'arn:aws:iam::644160558196:policy/ListFormAdmin',
                    'DefaultVersionId': 'v1'}

        def get_policy_version(document):
            client = mock.MagicMock()
            client.get_policy_version.return_value = {
                'PolicyVersion': {'Document': document}}
            return client

        # list-form Action/Resource: must be detected as allow-all
        client = get_policy_version({
            'Statement': [{
                'Effect': 'Allow',
                'Action': ['*'],
                'Resource': ['*'],
            }]
        })
        self.assertTrue(f.has_allow_all_policy(client, resource))

        # mixed string/list form: must also be detected
        client = get_policy_version({
            'Statement': [{
                'Effect': 'Allow',
                'Action': '*',
                'Resource': ['*'],
            }]
        })
        self.assertTrue(f.has_allow_all_policy(client, resource))

        # list form with extra entries alongside "*": still allow-all, since
        # "*" in either list already grants access to everything regardless
        # of the other (redundant) entries.
        client = get_policy_version({
            'Statement': [{
                'Effect': 'Allow',
                'Action': ['*'],
                'Resource': ['*', 'arn:aws:s3:::some-bucket'],
            }]
        })
        self.assertTrue(f.has_allow_all_policy(client, resource))

        # list form without "*" in either list: not allow-all
        client = get_policy_version({
            'Statement': [{
                'Effect': 'Allow',
                'Action': ['s3:GetObject'],
                'Resource': ['arn:aws:s3:::some-bucket'],
            }]
        })
        self.assertFalse(f.has_allow_all_policy(client, resource))


@terraform('iam_user_group', teardown=terraform.TEARDOWN_IGNORE)
def test_iam_group_delete(test, iam_user_group):
    session_factory = test.replay_flight_data('test_iam_group_delete')
    client = session_factory().client('iam')

    pdata = {
        'name': 'group-delete',
        'resource': 'iam-group',
        'mode': {
            'type': 'cloudtrail',
            'events': [{
                'source': 'source',
                'event': 'event',
                'ids': "GroupNames"}]
        },
        'actions': ['delete']
    }
    event = {'detail': {
        'eventName': 'event', 'eventSource': 'source',
        'GroupNames': [iam_user_group['aws_iam_group.sandbox_devs.name']]}}

    if test.recording:
        time.sleep(3)

    p = test.load_policy(pdata, session_factory=session_factory)
    with pytest.raises(PolicyExecutionError, match='sandbox_developers'):
        p.push(event)

    pdata['actions'] = [{'type': 'delete', 'force': True}]

    p = test.load_policy(pdata, session_factory=session_factory)
    resources = p.push(event)
    assert len(resources) == 1

    with pytest.raises(client.exceptions.NoSuchEntityException):
        client.get_group(GroupName=resources[0]['GroupName'])


def test_iam_group_delete_continues_after_conflict(caplog):
    client = botocore.session.get_session().create_client(
        'iam',
        region_name='us-east-1',
        aws_access_key_id='access-key',
        aws_secret_access_key='secret-key',
    )
    groups = [
        {'GroupName': name, 'Arn': 'arn:aws:iam::123456789012:group/%s' % name}
        for name in ('has-policy', 'empty-1', 'empty-2')
    ]
    stubber = Stubber(client)
    stubber.add_client_error(
        'delete_group',
        service_error_code='DeleteConflict',
        service_message='Cannot delete entity, must delete policies first.',
        http_status_code=409,
        expected_params={'GroupName': 'has-policy'},
    )
    stubber.add_response('delete_group', {}, {'GroupName': 'empty-1'})
    stubber.add_response('delete_group', {}, {'GroupName': 'empty-2'})

    action = UserGroupDelete({}, mock.Mock())
    with stubber, mock.patch.object(iam_module, 'local_session') as session:
        session.return_value.client.return_value = client
        with pytest.raises(PolicyExecutionError, match='has-policy'):
            action.process(groups)
        stubber.assert_no_pending_responses()

    assert 'must delete policies first' in caplog.text


# The terraform fixture sets up resources, which happens before we
# actually enter the test:
@terraform('iam_delete_provider_oidc', teardown=terraform.TEARDOWN_IGNORE)
def test_iam_delete_provider_oidc_action(test, iam_delete_provider_oidc):
    # The 'iam_delete_provider_oidc' argument allows us to access the
    # data in the 'tf_resources.json' file inside the
    # 'tests/terraform/iam_delete_provider_oidc' directory.  Here's how
    # we access the IAM provider's arn using a 'dotted' notation:
    arn = iam_delete_provider_oidc['aws_iam_openid_connect_provider.test_oidc_provider.arn']

    # Uncomment to following line when you're recording the first time:
    # session_factory = test.record_flight_data('iam_delete_provider_oidc')

    # If you already recorded the interaction with AWS for this test,
    # you can just replay it.  In which case, the files containing the
    # responses from AWS are gonna be found inside the
    # 'tests/data/placebo/iam_delete_provider_oidc' directory:
    session_factory = test.replay_flight_data('iam_delete_provider_oidc')

    # Set up an 'iam' boto client for the test:
    client = session_factory().client('iam')

    # Execute the 'delete' action that we want to test:
    pdata = {
        'name': 'delete',
        'resource': 'iam-oidc-provider',
        'filters': [
            {
                'type': 'value',
                'key': 'Url',
                'value': 'accounts.google.com',
            },
        ],
        'actions': [
            {
                'type': 'delete',
            },
        ],
    }
    policy = test.load_policy(pdata, session_factory=session_factory)
    resources = policy.run()

    # Here's the number of resources that the policy resolved,
    # i.e. the resources that passed the filters:
    assert len(resources) == 1
    assert resources[0]['Arn'] == arn

    # We're testing that our delete action worked because the iam
    # provider now no longer exists:
    with pytest.raises(client.exceptions.NoSuchEntityException):
        client.get_open_id_connect_provider(OpenIDConnectProviderArn=arn)


# The terraform fixture sets up resources, which happens before we
# actually enter the test:
@terraform('iam_delete_provider_saml', teardown=terraform.TEARDOWN_IGNORE)
def test_iam_delete_provider_saml_action(test, iam_delete_provider_saml):
    # The 'iam_delete_provider_saml' argument allows us to access the
    # data in the 'tf_resources.json' file inside the
    # 'tests/terraform/iam_delete_provider_saml' directory.  Here's how
    # we access the IAM provider's arn using a 'dotted' notation:
    arn = iam_delete_provider_saml['aws_iam_saml_provider.test_saml_provider.arn']

    # Uncomment to following line when you're recording the first time:
    # session_factory = test.record_flight_data('iam_delete_provider_saml')

    # If you already recorded the interaction with AWS for this test,
    # you can just replay it.  In which case, the files containing the
    # responses from AWS are gonna be found inside the
    # 'tests/data/placebo/iam_delete_provider_saml' directory:
    session_factory = test.replay_flight_data('iam_delete_provider_saml')

    # Set up an 'iam' boto client for the test:
    client = session_factory().client('iam')

    # Execute the 'delete' action that we want to test:
    pdata = {
        'name': 'delete',
        'resource': 'iam-saml-provider',
        'filters': [
            {
                'type': 'value',
                'key': 'tag:Name',
                'value': 'testprovider',
            },
        ],
        'actions': [
            {
                'type': 'delete',
            },
        ],
    }
    policy = test.load_policy(pdata, session_factory=session_factory)
    resources = policy.run()

    # Here's the number of resources that the policy resolved,
    # i.e. the resources that passed the filters:
    assert len(resources) == 1
    assert resources[0]['Arn'] == arn

    # We're testing that our delete action worked because the iam
    # provider now no longer exists:
    with pytest.raises(client.exceptions.NoSuchEntityException):
        client.get_saml_provider(SAMLProviderArn=arn)


# The terraform fixture sets up resources, which happens before we
# actually enter the test:
@terraform('iam_delete_certificate', teardown=terraform.TEARDOWN_IGNORE)
def test_iam_delete_certificate_action(test, iam_delete_certificate):
    # The 'iam_delete_certificate' argument allows us to access the
    # data in the 'tf_resources.json' file inside the
    # 'tests/terraform/iam_delete_certificate' directory.  Here's how
    # we access the cert's name using a 'dotted' notation:
    iam_cert_name = iam_delete_certificate['aws_iam_server_certificate.test_cert_alt.name']
    iam_cert_arn = iam_delete_certificate['aws_iam_server_certificate.test_cert_alt.arn']

    # Uncomment to following line when you're recording the first time:
    # session_factory = test.record_flight_data('iam_delete_certificate')

    # If you already recorded the interaction with AWS for this test,
    # you can just replay it.  In which case, the files containing the
    # responses from AWS are gonna be found inside the
    # 'tests/data/placebo/iam_delete_certificate' directory:
    session_factory = test.replay_flight_data('iam_delete_certificate')

    # Set up an 'iam' boto client for the test:
    client = session_factory().client('iam')

    # Execute the 'delete' action that we want to test:
    pdata = {
        'name': 'delete',
        'resource': 'iam-certificate',
        'filters': [
            {
                'type': 'value',
                'key': 'ServerCertificateName',
                'value': iam_cert_name,
                'op': 'eq',
            },
        ],
        'actions': [
            {
                'type': 'delete',
            },
        ],
    }
    policy = test.load_policy(pdata, session_factory=session_factory)
    resources = policy.run()

    # Here's the number of resources that the policy resolved,
    # i.e. the resources that passed the filters:
    assert len(resources) == 1
    assert resources[0]['Arn'] == iam_cert_arn

    # We're testing that our delete action worked because the iam
    # certificate now no longer exists:
    with pytest.raises(client.exceptions.NoSuchEntityException):
        client.get_server_certificate(ServerCertificateName=iam_cert_name)


DENY_SID = 'c7nDenyPermissions'

ALLOW_ALL = {'Effect': 'Allow', 'Action': '*', 'Resource': '*'}

PROBE_ARN = 'arn:aws:iam::644160558196:policy/probe'

SCOPE_ALL = {'Resource': ['*']}

KEY_ARN = 'arn:aws:kms:us-east-1:644160558196:key/abc-123'


def deny_stmt(actions, sid=DENY_SID, **scope):
    return {
        'Sid': sid,
        'Effect': 'Deny',
        'Action': list(actions),
        **(scope or {'Resource': ['*']}),
    }


def test_apply_deny_statement_appends_when_absent():
    statements = [dict(ALLOW_ALL, Sid='A')]
    result, changed = PolicyDenyPermissions.apply_deny_statement(
        statements, ['kms:Decrypt', 'kms:ReEncryptFrom'], SCOPE_ALL, DENY_SID)

    assert changed is True
    assert result == [
        dict(ALLOW_ALL, Sid='A'),
        deny_stmt(['kms:Decrypt', 'kms:ReEncryptFrom']),
    ]


def test_apply_deny_statement_is_idempotent():
    statements = [dict(ALLOW_ALL, Sid='A'), deny_stmt(['kms:Decrypt'])]
    result, changed = PolicyDenyPermissions.apply_deny_statement(
        statements, ['kms:Decrypt'], SCOPE_ALL, DENY_SID)

    assert changed is False
    # unchanged means the same list object back, not a rebuilt copy
    assert result is statements


def test_apply_deny_statement_ignores_action_order():
    # The filter may hand back actions in any order; that must not cost a
    # policy version, since a managed policy only keeps five.
    statements = [deny_stmt(['kms:Decrypt', 'kms:ReEncryptFrom'])]
    _, changed = PolicyDenyPermissions.apply_deny_statement(
        statements, ['kms:ReEncryptFrom', 'kms:Decrypt'], SCOPE_ALL, DENY_SID)

    assert changed is False


def test_apply_deny_statement_replaces_rather_than_duplicating():
    statements = [dict(ALLOW_ALL, Sid='A'), deny_stmt(['kms:Decrypt'])]
    result, changed = PolicyDenyPermissions.apply_deny_statement(
        statements, ['kms:Decrypt', 'kms:ReEncryptFrom'], SCOPE_ALL, DENY_SID)

    assert changed is True
    assert [s for s in result if s.get('Sid') == DENY_SID] == [
        deny_stmt(['kms:Decrypt', 'kms:ReEncryptFrom'])]


def test_apply_deny_statement_leaves_a_foreign_sid_alone():
    statements = [deny_stmt(['kms:Decrypt'], sid='someone-elses')]
    result, changed = PolicyDenyPermissions.apply_deny_statement(
        statements, ['kms:Decrypt'], SCOPE_ALL, DENY_SID)

    assert changed is True
    assert result == [
        deny_stmt(['kms:Decrypt'], sid='someone-elses'),
        deny_stmt(['kms:Decrypt']),
    ]


def test_apply_deny_statement_merge_unions_existing_actions():
    statements = [deny_stmt(['kms:Decrypt'])]
    result, changed = PolicyDenyPermissions.apply_deny_statement(
        statements, ['s3:GetObject'], SCOPE_ALL, DENY_SID, merge=True)

    assert changed is True
    assert result == [deny_stmt(['kms:Decrypt', 's3:GetObject'])]


def test_apply_deny_statement_merge_is_idempotent():
    statements = [deny_stmt(['kms:Decrypt', 's3:GetObject'])]
    _, changed = PolicyDenyPermissions.apply_deny_statement(
        statements, ['s3:GetObject'], SCOPE_ALL, DENY_SID, merge=True)

    assert changed is False


def test_apply_deny_statement_refuses_a_statement_it_did_not_write():
    # Carries the sid but also a Condition, so rewriting it into the managed
    # shape would drop the condition and narrow what it denies.
    statements = [{
        'Sid': DENY_SID, 'Effect': 'Deny',
        'Action': ['kms:Decrypt'], 'Resource': ['*'],
        'Condition': {'StringNotEquals': {'aws:SourceVpc': 'vpc-0123456789abcdef0'}}}]

    with pytest.raises(ValueError, match='was not written by this action'):
        PolicyDenyPermissions.apply_deny_statement(statements, ['kms:Decrypt'], SCOPE_ALL, DENY_SID)


def test_apply_deny_statement_refuses_a_scalar_action():
    # This action only ever writes sorted lists, and IAM hands a document
    # back as its author wrote it, so a bare string under our sid is
    # somebody else's statement however much the rest of it looks like ours.
    statements = [{
        'Sid': DENY_SID, 'Effect': 'Deny',
        'Action': 'kms:Decrypt', 'Resource': ['*']}]

    with pytest.raises(ValueError, match='was not written by this action'):
        PolicyDenyPermissions.apply_deny_statement(
            statements, ['s3:GetObject'], SCOPE_ALL, DENY_SID, merge=True)


def test_apply_deny_statement_refuses_an_allow_with_its_sid():
    statements = [{
        'Sid': DENY_SID, 'Effect': 'Allow',
        'Action': ['kms:Decrypt'], 'Resource': ['*']}]

    with pytest.raises(ValueError, match='was not written by this action'):
        PolicyDenyPermissions.apply_deny_statement(statements, ['kms:Decrypt'], SCOPE_ALL, DENY_SID)


def test_apply_deny_statement_refuses_a_scalar_scope():
    # Terraform's jsonencode and the IAM console both write Resource as a
    # bare string, and this action never does. "*" and ["*"] mean the same
    # thing to IAM, but the statement is still not ours to rewrite.
    statements = [{
        'Sid': DENY_SID, 'Effect': 'Deny',
        'Action': ['kms:Decrypt'], 'Resource': '*'}]

    with pytest.raises(ValueError, match='was not written by this action'):
        PolicyDenyPermissions.apply_deny_statement(
            statements, ['kms:Decrypt'], SCOPE_ALL, DENY_SID, merge=True)


def test_apply_deny_statement_refuses_a_scope_change_while_merging():
    # The actions denied so far were denied everywhere. Carrying them onto a
    # NotResource would allow them on the excepted key, which is not what
    # narrowing the scope for a new action asked for.
    statements = [deny_stmt(['kms:Decrypt'])]

    with pytest.raises(ValueError, match='refusing to move them'):
        PolicyDenyPermissions.apply_deny_statement(
            statements, ['s3:GetObject'], {'NotResource': [KEY_ARN]},
            DENY_SID, merge=True)


def test_apply_deny_statement_refuses_duplicate_sids():
    # Each passes the shape check on its own, but the rebuild keeps one
    # statement, so the other's deny would be dropped.
    statements = [
        deny_stmt(['kms:Decrypt']),
        deny_stmt(['s3:GetObject'], NotResource=['arn:aws:s3:::keep']),
    ]

    with pytest.raises(ValueError, match='carry the sid'):
        PolicyDenyPermissions.apply_deny_statement(statements, ['kms:Decrypt'], SCOPE_ALL, DENY_SID)


def test_apply_deny_statement_ignores_scope_order():
    # A resources list built from a set arrives in a different order each
    # run. That must not read as a change and cost a policy version.
    statements = [deny_stmt(['kms:Decrypt'], Resource=['arn:a', 'arn:b'])]
    _, changed = PolicyDenyPermissions.apply_deny_statement(
        statements, ['kms:Decrypt'], {'Resource': ['arn:b', 'arn:a']}, DENY_SID)

    assert changed is False


def test_apply_deny_statement_deduplicates_actions():
    result, _ = PolicyDenyPermissions.apply_deny_statement(
        [], ['kms:Decrypt', 'kms:Decrypt'], SCOPE_ALL, DENY_SID)

    assert result[-1]['Action'] == ['kms:Decrypt']


def test_apply_deny_statement_takes_a_not_resource_scope():
    result, changed = PolicyDenyPermissions.apply_deny_statement(
        [], ['kms:Decrypt'], {'NotResource': [KEY_ARN]}, DENY_SID)

    assert changed is True
    assert result == [deny_stmt(['kms:Decrypt'], NotResource=[KEY_ARN])]
    assert 'Resource' not in result[0]


class LimitExceeded(ClientError):
    # botocore's is a ClientError subclass, and process() has an
    # `except ClientError` arm, so a bare Exception would take a path that
    # does not exist in production - and would skip manager.retry entirely,
    # since get_retry only inspects ClientError.
    def __init__(self, message=''):
        super().__init__(
            {'Error': {'Code': 'LimitExceeded', 'Message': message}},
            'CreatePolicyVersion')


def make_resource():
    # DefaultVersionId is deliberately stale: the action must ignore it and
    # re-read the live default, so no test here depends on its value.
    return {'Arn': PROBE_ARN, 'DefaultVersionId': 'stale'}


def make_client(version_count=1, statements=None, at_cap=False):
    client = mock.MagicMock()
    client.exceptions.LimitExceededException = LimitExceeded
    client.get_policy.return_value = {
        'Policy': {'DefaultVersionId': f'v{version_count}'}}
    client.get_policy_version.return_value = {
        'PolicyVersion': {'Document': {
            'Version': '2012-10-17',
            'Statement': statements if statements is not None else [dict(ALLOW_ALL)],
        }}}
    if at_cap:
        # IAM only reports the cap when the write is attempted, and the
        # message is the only thing telling it apart from a size limit.
        client.create_policy_version.side_effect = [
            LimitExceeded('Cannot exceed quota for PolicyVersionsPerPolicy: 5'), None]
    # CreateDate deliberately runs opposite to VersionId, so a test asserting
    # the "oldest" version was pruned pins sorting by date and not by id.
    client.list_policy_versions.return_value = {
        'Versions': [
            {'VersionId': f'v{i}',
             'IsDefaultVersion': i == version_count,
             'CreateDate': parser.parse(f'2026-01-{version_count - i + 1:02d}T00:00:00Z')}
            for i in range(1, version_count + 1)
        ]}
    return client


def run_action(test, action_data, resource, client, filters=None):
    policy_data = {
        'name': 'iam-policy-deny',
        'resource': 'aws.iam-policy',
        'actions': [action_data]}
    if filters is not None:
        policy_data['filters'] = filters
    p = test.load_policy(policy_data)
    with mock.patch.object(iam_module, 'local_session') as ls:
        ls.return_value.client.return_value = client
        p.resource_manager.actions[0].process([resource])


def test_deny_permissions_writes_the_document(test):
    resource = make_resource()
    client = make_client()

    run_action(
        test,
        {'type': 'deny-permissions', 'actions': ['kms:Decrypt', 'kms:ReEncryptFrom']},
        resource, client)

    client.delete_policy_version.assert_not_called()
    client.create_policy_version.assert_called_once()

    kwargs = client.create_policy_version.call_args.kwargs
    assert kwargs['PolicyArn'] == PROBE_ARN
    assert kwargs['SetAsDefault'] is True

    document = json.loads(kwargs['PolicyDocument'])
    assert document['Version'] == '2012-10-17'
    assert document['Statement'] == [
        dict(ALLOW_ALL),
        deny_stmt(['kms:Decrypt', 'kms:ReEncryptFrom']),
    ]


def test_deny_permissions_scopes_resources(test):
    key_arn = 'arn:aws:kms:us-west-2:644160558196:key/abc'
    resource = make_resource()
    client = make_client()

    run_action(
        test,
        {'type': 'deny-permissions',
         'actions': ['kms:Decrypt'],
         'resources': [key_arn]},
        resource, client)

    document = json.loads(client.create_policy_version.call_args.kwargs['PolicyDocument'])
    assert document['Statement'][-1]['Resource'] == [key_arn]


def test_deny_permissions_skips_when_already_applied(test):
    resource = make_resource()
    client = make_client(
        statements=[dict(ALLOW_ALL), deny_stmt(['kms:Decrypt'])])

    run_action(
        test,
        {'type': 'deny-permissions', 'actions': ['kms:Decrypt']},
        resource, client)

    client.create_policy_version.assert_not_called()
    client.list_policy_versions.assert_not_called()


def test_deny_permissions_skips_at_the_version_cap_without_prune(test, caplog):
    # Freeing a slot means deleting a version someone may be keeping to roll
    # back to. Appending a Deny should not do that on its own, so leave the
    # policy alone and say why.
    resource = make_resource()
    client = make_client(version_count=5, at_cap=True)

    with caplog.at_level(logging.WARNING):
        run_action(
            test,
            {'type': 'deny-permissions', 'actions': ['kms:Decrypt']},
            resource, client)

    client.delete_policy_version.assert_not_called()
    assert client.create_policy_version.call_count == 1
    assert 'five version cap' in caplog.text


def test_deny_permissions_prunes_oldest_non_default_at_cap(test):
    resource = make_resource()
    client = make_client(version_count=5, at_cap=True)

    run_action(
        test,
        {'type': 'deny-permissions',
         'actions': ['kms:Decrypt'],
         'prune-versions': True},
        resource, client)

    # v5 is the default and cannot go; v4 is the oldest of the rest by CreateDate
    client.delete_policy_version.assert_called_once_with(
        PolicyArn=PROBE_ARN, VersionId='v4')
    # first write hit the cap, the second landed after the prune
    assert client.create_policy_version.call_count == 2


def test_deny_permissions_skips_aws_managed_policies(test):
    resource = {
        'Arn': 'arn:aws:iam::aws:policy/AWSHealthFullAccess',
        'DefaultVersionId': 'v1',
        'c7n:policy': {'Document': {'Statement': [dict(ALLOW_ALL)]}},
    }
    client = make_client()

    run_action(
        test,
        {'type': 'deny-permissions', 'actions': ['kms:Decrypt']},
        resource, client)

    client.create_policy_version.assert_not_called()


def test_deny_permissions_rereads_the_live_default_version(test):
    # The resource dict carries a stale DefaultVersionId, since c7n caches
    # resources for 15 minutes; writing from it would revert anything changed
    # in between.
    resource = make_resource()
    client = make_client(version_count=3)

    run_action(
        test,
        {'type': 'deny-permissions', 'actions': ['kms:Decrypt']},
        resource, client)

    client.get_policy.assert_called_once_with(PolicyArn=PROBE_ARN)
    client.get_policy_version.assert_called_once_with(
        PolicyArn=PROBE_ARN, VersionId='v3')
    client.create_policy_version.assert_called_once()


def test_deny_permissions_matched_takes_actions_from_the_filter(test):
    resource = make_resource()
    resource['c7n:perm-matches'] = [
        {'EvalActionName': 'kms:ReEncryptFrom', 'EvalDecision': 'allowed'},
        {'EvalActionName': 'kms:Decrypt', 'EvalDecision': 'allowed'},
    ]
    client = make_client()

    run_action(
        test,
        {'type': 'deny-permissions', 'actions': 'matched'},
        resource, client,
        filters=[{
            'type': 'check-permissions',
            'match': 'allowed',
            'actions': ['kms:Decrypt', 'kms:ReEncryptFrom']}])

    document = json.loads(client.create_policy_version.call_args.kwargs['PolicyDocument'])
    assert document['Statement'][-1]['Action'] == ['kms:Decrypt', 'kms:ReEncryptFrom']


def test_deny_permissions_matched_keeps_earlier_denies(test):
    # An earlier run denied the KMS actions. The simulator now reports them as
    # explicitDeny, so check-permissions leaves them out of c7n:perm-matches and
    # hands over only the newly allowed s3:GetObject. Rewriting the Deny from
    # that alone would lift the KMS denies.
    resource = make_resource()
    resource['c7n:perm-matches'] = [
        {'EvalActionName': 's3:GetObject', 'EvalDecision': 'allowed'},
    ]
    client = make_client(statements=[
        dict(ALLOW_ALL),
        deny_stmt(['kms:Decrypt', 'kms:ReEncryptFrom']),
    ])

    run_action(
        test,
        {'type': 'deny-permissions', 'actions': 'matched'},
        resource, client,
        filters=[{
            'type': 'check-permissions',
            'match': 'allowed',
            'match-operator': 'or',
            'actions': ['kms:Decrypt', 'kms:ReEncryptFrom', 's3:GetObject']}])

    document = json.loads(client.create_policy_version.call_args.kwargs['PolicyDocument'])
    assert document['Statement'] == [
        dict(ALLOW_ALL),
        deny_stmt(['kms:Decrypt', 'kms:ReEncryptFrom', 's3:GetObject']),
    ]


def test_deny_permissions_leaves_a_conditional_deny_with_its_sid_alone(test):
    # Someone else's Deny already uses the Sid. Rewriting it into the managed
    # shape would drop its Condition and swap a VPC-scoped deny-all for a Deny
    # on kms:Decrypt alone, opening up everything else it blocked.
    resource = make_resource()
    client = make_client(statements=[
        dict(ALLOW_ALL),
        {'Sid': DENY_SID,
         'Effect': 'Deny',
         'Action': ['*'],
         'Resource': ['*'],
         'Condition': {'StringNotEquals': {'aws:SourceVpc': 'vpc-0123456789abcdef0'}}},
    ])

    run_action(
        test, {'type': 'deny-permissions', 'actions': ['kms:Decrypt']}, resource, client)

    client.create_policy_version.assert_not_called()


def test_deny_permissions_honours_a_custom_sid(test):
    resource = make_resource()
    client = make_client()

    run_action(
        test,
        {'type': 'deny-permissions', 'actions': ['kms:Decrypt'], 'sid': 'MyDeny'},
        resource, client)

    document = json.loads(client.create_policy_version.call_args.kwargs['PolicyDocument'])
    assert document['Statement'][-1] == deny_stmt(['kms:Decrypt'], sid='MyDeny')


def test_deny_permissions_accepts_a_bare_statement_object(test):
    # A policy document may carry Statement as a single object, not an array.
    resource = make_resource()
    client = make_client(statements=dict(ALLOW_ALL))

    run_action(
        test, {'type': 'deny-permissions', 'actions': ['kms:Decrypt']}, resource, client)

    document = json.loads(client.create_policy_version.call_args.kwargs['PolicyDocument'])
    assert document['Statement'] == [dict(ALLOW_ALL), deny_stmt(['kms:Decrypt'])]


def test_deny_permissions_skips_a_policy_deleted_mid_run(test):
    resource = make_resource()
    client = make_client()
    client.get_policy.side_effect = ClientError(
        {'Error': {'Code': 'NoSuchEntity', 'Message': 'gone'}}, 'GetPolicy')

    run_action(
        test, {'type': 'deny-permissions', 'actions': ['kms:Decrypt']}, resource, client)

    client.create_policy_version.assert_not_called()


def test_deny_permissions_except_resources_writes_not_resource(test):
    resource = make_resource()
    client = make_client()

    run_action(
        test,
        {'type': 'deny-permissions',
         'actions': ['kms:Decrypt'],
         'except-resources': [KEY_ARN]},
        resource, client)

    document = json.loads(client.create_policy_version.call_args.kwargs['PolicyDocument'])
    assert document['Statement'][-1] == deny_stmt(
        ['kms:Decrypt'], NotResource=[KEY_ARN])


def test_deny_permissions_does_not_prune_for_a_size_limit(test):
    # LimitExceeded is the only limit error IAM has, so it also covers
    # PolicySize. Pruning cannot help there, and the retry would fail the
    # same way, so a rollback point would be spent for nothing.
    resource = make_resource()
    client = make_client(version_count=5)
    client.create_policy_version.side_effect = LimitExceeded(
        'Cannot exceed quota for PolicySize: 6144')

    with pytest.raises(LimitExceeded):
        run_action(
            test, {'type': 'deny-permissions', 'actions': ['kms:Decrypt']},
            resource, client)

    client.delete_policy_version.assert_not_called()


def test_deny_permissions_matched_ignores_evaluations_that_are_not_allowed(test, caplog):
    # An implicit deny is silence another policy can speak over. Making it
    # explicit here would override all of them, so it is dropped and said out
    # loud rather than written into the statement.
    resource = make_resource()
    resource['c7n:perm-matches'] = [
        {'EvalActionName': 'kms:Decrypt', 'EvalDecision': 'allowed'},
        {'EvalActionName': 'iam:PassRole', 'EvalDecision': 'implicitDeny'},
    ]
    client = make_client()

    with caplog.at_level(logging.WARNING):
        run_action(
            test,
            {'type': 'deny-permissions', 'actions': 'matched'},
            resource, client,
            filters=[{
                'type': 'check-permissions',
                'match': 'allowed',
                'match-operator': 'or',
                'actions': ['kms:Decrypt', 'iam:PassRole']}])

    document = json.loads(client.create_policy_version.call_args.kwargs['PolicyDocument'])
    assert document['Statement'][-1]['Action'] == ['kms:Decrypt']
    assert "Not denying already-denied actions" in caplog.text
    assert "'iam:PassRole'" in caplog.text


def test_deny_permissions_rejects_both_resource_forms(test):
    # IAM returns InvalidInput for a statement carrying Resource and
    # NotResource, so this has to fail at policy load instead.
    with pytest.raises(PolicyValidationError, match='cannot set both resources'):
        test.load_policy({
            'name': 'iam-policy-deny',
            'resource': 'aws.iam-policy',
            'actions': [{
                'type': 'deny-permissions',
                'actions': ['kms:Decrypt'],
                'resources': ['*'],
                'except-resources': [KEY_ARN]}]},
            validate=True)


def test_deny_permissions_rejects_excepting_every_resource(test):
    # NotResource ['*'] excludes everything, so the Deny matches nothing and
    # silently replaces a statement that did deny something.
    with pytest.raises(PolicyValidationError, match='except-resources cannot contain'):
        test.load_policy({
            'name': 'iam-policy-deny',
            'resource': 'aws.iam-policy',
            'actions': [{
                'type': 'deny-permissions',
                'actions': ['kms:Decrypt'],
                'except-resources': ['*']}]},
            validate=True)


def test_deny_permissions_rejects_a_malformed_action_name(test):
    # IAM answers MalformedPolicyDocument, which process() re-raises after the
    # loop, so one config typo would take down the whole run.
    for action in ('*:*', 'Decrypt', '', 'kms:Decrypt:extra', ':Decrypt'):
        with pytest.raises(
                PolicyValidationError, match=r'neither \* nor service:Action'):
            test.load_policy({
                'name': 'iam-policy-deny',
                'resource': 'aws.iam-policy',
                'actions': [{'type': 'deny-permissions', 'actions': [action]}]},
                validate=True)


def test_deny_permissions_allows_a_bare_star_action(test):
    # A bare * is legal IAM, unlike *:* - validation must not confuse them.
    test.load_policy({
        'name': 'iam-policy-deny',
        'resource': 'aws.iam-policy',
        'actions': [{'type': 'deny-permissions', 'actions': ['*']}]},
        validate=True)


def test_deny_permissions_matched_requires_check_permissions(test):
    with pytest.raises(PolicyValidationError, match='requires a check-permissions filter'):
        test.load_policy({
            'name': 'iam-policy-deny',
            'resource': 'aws.iam-policy',
            'actions': [{'type': 'deny-permissions', 'actions': 'matched'}]},
            validate=True)


def test_deny_permissions_matched_requires_match_allowed(test):
    # match: denied annotates only actions the simulator already denies, every
    # one of which get_deny_actions drops. The policy would run and write
    # nothing, so say so at load instead.
    with pytest.raises(
            PolicyValidationError, match='requires check-permissions match: allowed'):
        test.load_policy({
            'name': 'iam-policy-deny',
            'resource': 'aws.iam-policy',
            'filters': [{
                'type': 'check-permissions',
                'match': 'denied',
                'actions': ['kms:Decrypt']}],
            'actions': [{'type': 'deny-permissions', 'actions': 'matched'}]},
            validate=True)


def test_deny_permissions_permissions(test):
    p = test.load_policy({
        'name': 'iam-policy-deny',
        'resource': 'aws.iam-policy',
        'actions': [{'type': 'deny-permissions', 'actions': ['kms:Decrypt']}]})
    assert set(p.resource_manager.actions[0].get_permissions()) == {
        'iam:GetPolicy',
        'iam:GetPolicyVersion',
        'iam:ListPolicyVersions',
        'iam:CreatePolicyVersion',
        'iam:DeletePolicyVersion',
    }


@terraform('iam_policy_deny_permissions')
def test_iam_policy_deny_permissions(test, iam_policy_deny_permissions):
    policy_arn = iam_policy_deny_permissions['aws_iam_policy.wildcard.arn']
    policy_name = iam_policy_deny_permissions['aws_iam_policy.wildcard.name']

    session_factory = test.replay_flight_data('iam_policy_deny_permissions')
    client = session_factory().client('iam')

    # Placebo stores responses and replays them whatever the request was, so
    # the recorded post-state below passes no matter what document the action
    # sent. Hook the request to see what it actually wrote. It has to be
    # before-parameter-build: placebo answers before-call itself, and botocore
    # stops at the first handler that returns a response.
    sent = []
    local_session(session_factory).events.register(
        'before-parameter-build.iam.CreatePolicyVersion',
        lambda params, **kw: sent.append(json.loads(params['PolicyDocument'])))

    p = test.load_policy({
        'name': 'iam-policy-deny-permissions',
        'resource': 'aws.iam-policy',
        'filters': [
            # narrow before check-permissions so the simulator runs once
            {'type': 'value', 'key': 'PolicyName', 'value': policy_name},
            {'type': 'check-permissions',
             'match': 'allowed',
             'match-operator': 'or',
             'actions': ['kms:Decrypt', 'kms:ReEncryptFrom']}],
        'actions': [{'type': 'deny-permissions', 'actions': 'matched'}]},
        session_factory=session_factory)

    resources = p.run()

    # The document grants kms:Decrypt through Action "*" without naming it,
    # which is why check-permissions matches and a name-based removal would not.
    assert len(resources) == 1
    assert resources[0]['Arn'] == policy_arn

    default_version = client.get_policy(
        PolicyArn=policy_arn)['Policy']['DefaultVersionId']
    document = client.get_policy_version(
        PolicyArn=policy_arn,
        VersionId=default_version)['PolicyVersion']['Document']

    assert [s for s in document['Statement'] if s.get('Sid') == DENY_SID] == [
        deny_stmt(['kms:Decrypt', 'kms:ReEncryptFrom'])]
    # the original grant is left in place; the Deny is what neutralises it
    assert {'Sid': 'AllowAll', 'Effect': 'Allow',
            'Action': '*', 'Resource': '*'} in document['Statement']

    # and the document c7n actually put on the wire matches the recording
    assert len(sent) == 1
    assert [s for s in sent[0]['Statement'] if s.get('Sid') == DENY_SID] == [
        deny_stmt(['kms:Decrypt', 'kms:ReEncryptFrom'])]


class IamGroupTests(BaseTest):

    def test_iam_group_used_users(self):
        session_factory = self.replay_flight_data("test_iam_group_used_users")
        self.patch(IamGroupUsers, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-group-used",
                "resource": "iam-group",
                "filters": [{"type": "has-users", "value": True}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)
        self.assertEqual(
            p.resource_manager.get_arns(resources),
            ['arn:aws:iam::644160558196:group/Admins',
             'arn:aws:iam::644160558196:group/powerusers'])

    def test_iam_group_unused_users(self):
        session_factory = self.replay_flight_data("test_iam_group_unused_users")
        self.patch(IamGroupUsers, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-group-unused",
                "resource": "iam-group",
                "filters": [{"type": "has-users", "value": False}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_iam_group_get_resources(self):
        session_factory = self.replay_flight_data("test_iam_group_get_resource")
        p = self.load_policy(
            {"name": "iam-group-exists", "resource": "iam-group"},
            session_factory=session_factory,
        )
        resources = p.resource_manager.get_resources(
            ["ServiceCatalogUsers"]
        )
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["GroupId"], "AGPAI6NICSNT546VPVZGS")

    def test_iam_group_with_managed_policy(self):
        session_factory = self.replay_flight_data("test_iam_group_with_managed_policy")
        p = self.load_policy(
            {
                "name": "iam-groups-have-ses-send-policy",
                "resource": "aws.iam-group",
                "filters": [
                    {
                        "type": "has-specific-managed-policy",
                        "value": "AmazonSESFullAccess"
                    }
                ]
            },
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_iam_group_set_policy(self):
        session_factory = self.replay_flight_data("test_iam_group_set_policy")
        client = session_factory().client("iam")

        p = self.load_policy(
            {
                "name": "iam-group-set-policy",
                "resource": "aws.iam-group",
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "attached",
                        "arn": "arn:aws:iam::123456789012:policy/my-iam-policy"
                    }
                ]
            },
            session_factory=session_factory
        )
        resources = p.run()

        self.assertEqual(len(resources), 1)
        self.assertIn('test', resources[0]['GroupName'])

        policies = client.list_attached_group_policies(GroupName="test")
        self.assertEqual(len(policies['AttachedPolicies']), 1)
        self.assertEqual(policies['AttachedPolicies'][0]["PolicyName"], "my-iam-policy")

        p = self.load_policy(
            {
                "name": "iam-group-set-policy",
                "resource": "aws.iam-group",
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "detached",
                        "arn": "*"
                    }
                ]
            },
            session_factory=session_factory
        )
        resources = p.run()

        self.assertEqual(len(resources), 1)
        self.assertIn('test', resources[0]['GroupName'])

        policies = client.list_attached_group_policies(GroupName="test")
        self.assertEqual(len(policies['AttachedPolicies']), 0)


class IamManagedPolicyUsage(BaseTest):

    def test_iam_role_has_specific_managed_policy(self):
        session_factory = self.replay_flight_data(
            "test_iam_role_no_specific_managed_policy"
        )
        self.patch(SpecificIamRoleManagedPolicy, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-role-with-specific-managed-policy",
                "resource": "iam-role",
                "filters": [
                    {
                        "type": "has-specific-managed-policy",
                        "value": "TestForSpecificMP",
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_iam_role_no_specific_managed_policy(self):
        session_factory = self.replay_flight_data(
            "test_iam_role_no_specific_managed_policy"
        )
        self.patch(
            NoSpecificIamRoleManagedPolicy, "executor_factory", MainThreadExecutor
        )
        p = self.load_policy(
            {
                "name": "iam-role-no-specific-managed-policy",
                "resource": "iam-role",
                "filters": [
                    {
                        "type": "no-specific-managed-policy",
                        "value": "DoesNotExistPolicy",
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)


class IamInlinePolicyUsage(BaseTest):

    def test_iam_user_has_inline_policy(self):
        session_factory = self.replay_flight_data("test_iam_user_has_inline_policy")
        self.patch(IamUserInlinePolicy, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-user-with-inline-policy",
                "resource": "iam-user",
                "filters": [
                    {
                        "type": "value",
                        "key": "UserName",
                        "op": "in",
                        "value": ["andrewalexander", "kapil", "scot@sixfeetup.com"],
                    },
                    {"type": "has-inline-policy", "value": True},
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["UserName"], "kapil")
        self.assertEqual(resources[0]["c7n:InlinePolicies"][0],
            "policygen-andrewalexander-201612112039")

    def test_iam_user_no_inline_policy(self):
        session_factory = self.replay_flight_data("test_iam_user_no_inline_policy")
        self.patch(IamUserInlinePolicy, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-user-without-inline-policy",
                "resource": "iam-user",
                "filters": [
                    {
                        "type": "value",
                        "key": "UserName",
                        "op": "in",
                        "value": ["andrewalexander", "kapil", "scot@sixfeetup.com"],
                    },
                    {"type": "has-inline-policy", "value": False},
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)
        self.assertEqual(
            sorted([r["UserName"] for r in resources]),
            ["andrewalexander", "scot@sixfeetup.com"],
        )
        self.assertFalse(resources[0]["c7n:InlinePolicies"])

    def test_iam_role_has_inline_policy(self):
        session_factory = self.replay_flight_data("test_iam_role_has_inline_policy")
        self.patch(IamRoleInlinePolicy, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-role-with-inline-policy",
                "resource": "iam-role",
                "filters": [{"type": "has-inline-policy", "value": True}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(
            resources[0]['c7n:InlinePolicies'][0],
            "oneClick_lambda_basic_execution_1466943062384")

    def test_iam_role_no_inline_policy(self):
        session_factory = self.replay_flight_data("test_iam_role_has_inline_policy")
        self.patch(IamRoleInlinePolicy, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-role-without-inline-policy",
                "resource": "iam-role",
                "filters": [{"type": "has-inline-policy", "value": False}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertFalse(resources[0]["c7n:InlinePolicies"])

    def test_iam_group_has_inline_policy(self):
        session_factory = self.replay_flight_data("test_iam_group_has_inline_policy")
        self.patch(IamGroupInlinePolicy, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-group-with-inline-policy",
                "resource": "iam-group",
                "filters": [{"type": "has-inline-policy", "value": True}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(
            resources[0]['c7n:InlinePolicies'][0],
            "Access-Key-and-Read-Only-Access")

    def test_iam_group_has_inline_policy2(self):
        session_factory = self.replay_flight_data("test_iam_group_has_inline_policy")
        self.patch(IamGroupInlinePolicy, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-group-with-inline-policy",
                "resource": "iam-group",
                "filters": [{"type": "has-inline-policy"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(
            resources[0]['c7n:InlinePolicies'][0],
            "Access-Key-and-Read-Only-Access")

    def test_iam_group_no_inline_policy(self):
        session_factory = self.replay_flight_data("test_iam_group_no_inline_policy")
        self.patch(IamGroupInlinePolicy, "executor_factory", MainThreadExecutor)
        p = self.load_policy(
            {
                "name": "iam-group-without-inline-policy",
                "resource": "iam-group",
                "filters": [{"type": "has-inline-policy", "value": False}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)
        self.assertFalse(resources[0]["c7n:InlinePolicies"])

    def test_iam_group_delete_inline_policies(self):
        session_factory = self.replay_flight_data("test_iam_group_delete_inline_policies")
        p = self.load_policy(
            {
                "name": "iam-delete-group-policies",
                "resource": "aws.iam-group",
                "actions": [{
                    "type": "delete-inline-policies"
                }],
            },
            session_factory=session_factory,
        )
        resources = {r["GroupName"]: r for r in p.run()}
        noncompliant_group = "test1"
        self.assertIn(noncompliant_group, resources)
        self.assertEqual(len(resources[noncompliant_group]["c7n:InlinePolicies"]), 1)

        client = session_factory().client("iam")
        inline_policies_after = client.list_group_policies(GroupName=noncompliant_group)
        self.assertEqual(len(inline_policies_after["PolicyNames"]), 0)


class GlacierCrossAccount(BaseTest):

    def test_glacier_cross_account(self):
        self.patch(CrossAccountAccessFilter, "executor_factory", MainThreadExecutor)
        session_factory = self.replay_flight_data("test_cross_account_glacier")
        client = session_factory().client("glacier")
        name = "c7n-cross-check"

        url = client.create_vault(vaultName=name)["location"]
        self.addCleanup(client.delete_vault, vaultName=name)

        account_id = url.split("/")[1]
        arn = "arn:aws:glacier:%s:%s:vaults/%s" % (
            os.environ.get("AWS_DEFAULT_REGION", "us-east-1"), account_id, name
        )

        policy = {
            "Id": "Foo",
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Action": "glacier:UploadArchive",
                    "Resource": arn,
                    "Effect": "Allow",
                    "Principal": "*",
                }
            ],
        }

        client.set_vault_access_policy(
            vaultName=name, policy={"Policy": json.dumps(policy)}
        )

        p = self.load_policy(
            {
                "name": "glacier-cross",
                "resource": "glacier",
                "filters": ["cross-account"],
            },
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["VaultName"], name)


LAMBDA_SRC = """\
def handler(event, context):
    return {'Success': True}
"""


class LambdaCrossAccount(BaseTest):

    role = "arn:aws:iam::644160558196:role/lambda_basic_execution"

    def test_lambda_cross_account(self):
        self.patch(CrossAccountAccessFilter, "executor_factory", MainThreadExecutor)

        session_factory = self.replay_flight_data("test_cross_account_lambda")
        client = session_factory().client("lambda")
        name = "c7n-cross-check"

        tmp_dir = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, tmp_dir)
        archive = PythonPackageArchive()
        archive.add_contents("handler.py", LAMBDA_SRC)
        archive.close()

        func = LambdaFunction(
            {
                "runtime": "python2.7",
                "name": name,
                "description": "",
                "handler": "handler.handler",
                "memory_size": 128,
                "timeout": 5,
                "role": self.role,
            },
            archive,
        )
        manager = LambdaManager(session_factory)
        manager.publish(func)
        self.addCleanup(manager.remove, func)

        client.add_permission(
            FunctionName=name,
            StatementId="oops",
            Principal="*",
            Action="lambda:InvokeFunction",
        )

        p = self.load_policy(
            {
                "name": "lambda-cross",
                "resource": "lambda",
                "filters": ["cross-account"],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["FunctionName"], name)


class ECRCrossAccount(BaseTest):

    @functional
    def test_ecr_cross_account(self):
        session_factory = self.replay_flight_data("test_cross_account_ecr")
        client = session_factory().client("ecr")
        repo_name = "c7n/cross-check"

        client.create_repository(repositoryName=repo_name)["repository"]
        self.addCleanup(client.delete_repository, repositoryName=repo_name)

        policy = {
            "Id": "Foo",
            "Version": "2012-10-17",
            "Statement": [
                {"Action": "ecr:BatchGetImage", "Effect": "Allow", "Principal": "*"}
            ],
        }

        client.set_repository_policy(
            repositoryName=repo_name, policyText=json.dumps(policy)
        )

        p = self.load_policy(
            {"name": "ecr-cross", "resource": "ecr", "filters": ["cross-account"]},
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["repositoryName"], repo_name)


class SQSCrossAccount(BaseTest):

    def test_sqs_cross_account(self):

        session_factory = self.replay_flight_data("test_cross_account_sqs")
        client = session_factory().client("sqs")
        queue_name = "c7n-cross-check"
        url = client.create_queue(QueueName=queue_name)["QueueUrl"]
        self.addCleanup(client.delete_queue, QueueUrl=url)
        account_id = url.split("/")[3]
        arn = "arn:aws:sqs:%s:%s:%s" % (
            os.environ.get("AWS_DEFAULT_REGION", "us-east-1"), account_id, queue_name
        )

        policy = {
            "Id": "Foo",
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Action": "SQS:SendMessage",
                    "Effect": "Allow",
                    "Resource": arn,
                    "Principal": "*",
                }
            ],
        }

        client.set_queue_attributes(
            QueueUrl=url, Attributes={"Policy": json.dumps(policy)}
        )

        p = self.load_policy(
            {"name": "sqs-cross", "resource": "sqs", "filters": ["cross-account"]},
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["QueueUrl"], url)


class SNSCrossAccount(BaseTest):

    def test_sns_cross_account(self):
        self.patch(SNS, "executor_factory", MainThreadExecutor)

        session_factory = self.replay_flight_data("test_cross_account_sns")
        client = session_factory().client("sns")
        topic_name = "c7n-cross-check"
        arn = client.create_topic(Name=topic_name)["TopicArn"]
        self.addCleanup(client.delete_topic, TopicArn=arn)

        policy = {
            "Id": "Foo",
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Action": "SNS:Publish",
                    "Effect": "Allow",
                    "Resource": arn,
                    "Principal": "*",
                }
            ],
        }

        client.set_topic_attributes(
            TopicArn=arn, AttributeName="Policy", AttributeValue=json.dumps(policy)
        )

        p = self.load_policy(
            {"name": "sns-cross", "resource": "sns", "filters": ["cross-account"]},
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["TopicArn"], arn)

    @functional
    def test_sns_cross_account_endpoint_condition(self):
        self.patch(SNS, "executor_factory", MainThreadExecutor)

        session_factory = self.replay_flight_data(
            "test_cross_account_sns_endpoint_condition"
        )
        client = session_factory().client("sns")
        topic_name = "c7n-endpoint-condition-test"
        arn = client.create_topic(Name=topic_name)["TopicArn"]
        self.addCleanup(client.delete_topic, TopicArn=arn)

        policy = {
            "Id": "Foo",
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Action": "SNS:Publish",
                    "Effect": "Allow",
                    "Resource": arn,
                    "Principal": "*",
                    "Condition": {
                        "StringLike": {"SNS:Endpoint": "@capitalone.com"},
                        "StringEquals": {"AWS:SourceOwner": "644160558196"},
                    },
                }
            ],
        }

        client.set_topic_attributes(
            TopicArn=arn, AttributeName="Policy", AttributeValue=json.dumps(policy)
        )

        p = self.load_policy(
            {
                "name": "sns-cross",
                "resource": "sns",
                "filters": [{"TopicArn": arn}, "cross-account"],
            },
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 0)

        p = self.load_policy(
            {
                "name": "sns-cross",
                "resource": "sns",
                "filters": [
                    {"TopicArn": arn},
                    {
                        "type": "cross-account",
                        "whitelist_endpoints": ["@whitelist.com"],
                        "whitelist_conditions": ["aws:UserName"]
                    },
                ],
            },
            session_factory=session_factory,
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)


class CrossAccountChecker(TestCase):

    def test_not_principal_allowed(self):
        policy = {
            "Id": "Foo",
            "Version": "2012-10-17",
            "Statement": [
                {"Action": "SQS:ReceiveMessage", "Effect": "Deny", "Principal": "*"},
                {
                    "Action": "SQS:SendMessage",
                    "Effect": "Allow",
                    "NotPrincipal": "90120",
                },
            ],
        }

        checker = PolicyChecker({"allowed_accounts": {"221800032964"}})

        self.assertTrue(bool(checker.check(policy)))

    def test_sqs_policies(self):
        policies = load_data("iam/sqs-policies.json")

        checker = PolicyChecker({"allowed_accounts": {"221800032964"}})
        for p, expected in zip(
            policies, [False, True, True, False, False, False, False, False]
        ):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_iam_policies(self):
        policies = load_data("iam/iam-policies.json")

        checker = PolicyChecker({
            "allowed_accounts": [
                "111111111111",
                "cognito-identity.amazonaws.com",
            ]
        })
        for p, expected in zip(
            policies, [False, True, True, False, False, True]
        ):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_principal_org_id(self):
        statements = [
            {'Actions': ['Deploy', 'UnshareApplication'],
             'Principal': ['*'],
             'StatementId': 'cab89702-05f0-4751-818e-ced6e98ef5f9',
             'Effect': 'Allow',
             'Condition': {
                 'StringEquals': {
                     'aws:PrincipalOrgID': ['o-4pmkskbcf9']}}},
            {'Actions': ['Deploy'],
             'Principal': ['619193117841'],
             'StatementId': 'b364d84f-62d2-411c-9787-3636b2b1975c',
             'Effect': 'Allow'}
        ]

        checker = PolicyChecker({
            'allowed_orgid': ['o-4pmkskbcf9']})

        for statement, expected in zip(statements, [False, True]):
            self.assertEqual(
                bool(checker.handle_statement(statement)), expected)

        checker = PolicyChecker({})
        for statement, expected in zip(statements, [True, True]):
            self.assertEqual(
                bool(checker.handle_statement(statement)), expected)

    def test_s3_policies(self):
        policies = load_data("iam/s3-policies.json")
        checker = PolicyChecker(
            {
                "allowed_accounts": {"123456789012"},
                "allowed_vpc": {"vpc-12345678"},
                "allowed_vpce": {"vpce-12345678", "vpce-87654321"},
            }
        )
        for p, expected in zip(
            policies,
            [
                True,
                False,
                False,
                True,
                False,
                True,
                False,
                True,
                False,
                True,
                False,
                True,
                False,
                True,
            ],
        ):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_s3_policies_vpc(self):
        policies = load_data("iam/s3-policies.json")
        checker = PolicyChecker({"allowed_accounts": {"123456789012"}})
        for p, expected in zip(
            policies,
            [
                True,
                False,
                False,
                True,
                False,
                True,
                False,
                False,
                False,
                False,
                False,
                True,
                False,
                True,
            ],
        ):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_s3_policies_multiple_conditions(self):
        policies = load_data("iam/s3-conditions.json")
        checker = PolicyChecker(
            {
                "allowed_accounts": {"123456789012"},
                "allowed_vpc": {"vpc-12345678"},
            }
        )
        for p, expected in zip(policies, [False, True]):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_s3_everyone_only(self):
        policies = load_data("iam/s3-principal.json")
        checker = PolicyChecker({"everyone_only": True})
        for p, expected in zip(policies, [True, True, False, False, False, False]):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_s3_return_allowed_only(self):
        policies = load_data("iam/s3-principal.json")
        checker = PolicyChecker({"return_allowed": True})
        for p, expected in zip(policies, [False, False, False, True, True, True]):
            allowances = checker.check(p)
            self.assertEqual(bool(allowances), expected)

    def test_s3_principal_org_id(self):
        policies = load_data("iam/s3-orgid.json")
        checker = PolicyChecker(
            {
                "allowed_orgid": {"o-goodorg"}
            }
        )
        for p, expected in zip(policies, [False, True]):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_s3_policies_multiple_keys(self):
        policies = load_data("iam/s3-condition-multi-keys.json")
        checker = PolicyChecker(
            {
                "allowed_accounts": {"123456789012"},
                "allowed_orgid": {"o-goodorg"}
            }
        )
        for p, expected in zip(policies, [False, True]):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_s3_resource_org_id(self):
        policies = load_data("iam/s3-resource-orgid.json")
        checker = PolicyChecker(
            {
                "allowed_orgid": {"o-goodorg"}
            }
        )
        for p, expected in zip(policies, [False, True]):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)
        checker = PolicyChecker(
            {
                "allowed_orgid": {}
            }
        )
        for p, expected in zip(policies, [True, True]):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_s3_arn_condition(self):
        policies = load_data("iam/s3-arn-conditions.json")
        checker = PolicyChecker(
            {
                "allowed_accounts": {"123456789012"}
            }
        )
        for p, expected in zip(policies, [False, True]):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)
        checker = PolicyChecker(
            {
                "allowed_accounts": {}
            }
        )
        for p, expected in zip(policies, [True, True]):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_s3_principal_account(self):
        policies = load_data("iam/s3-principal-accounts.json")
        checker = PolicyChecker(
            {
                "allowed_accounts": {"123456789012"}
            }
        )
        for p, expected in zip(policies, [False, True]):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)
        checker = PolicyChecker(
            {
                "allowed_accounts": {}
            }
        )
        for p, expected in zip(policies, [True, True]):
            violations = checker.check(p)
            self.assertEqual(bool(violations), expected)

    def test_org_id_with_wildcard_principal_arn(self):
        """Test that org ID condition allows wildcard principal ARNs."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {"aws:PrincipalOrgID": "o-allowed"},
                    "ArnLike": {"aws:PrincipalArn": "arn:aws:iam::*:role/MyRole"}
                }
            }]
        }

        # With allowed org ID, should pass (no violations)
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 0)

        # Without allowed org ID, should fail (has violations)
        checker = PolicyChecker({"allowed_orgid": set()})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 1)

    def test_principal_org_paths_allowed(self):
        """Test that aws:PrincipalOrgPaths is treated as org-scoping condition."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "ForAnyValue:StringLike": {
                        "aws:PrincipalOrgPaths": [
                            "o-allowed/r-ab12/ou-ab12-aaaabbbb/*"
                        ]
                    },
                    "ArnLike": {
                        "aws:PrincipalArn": "arn:aws:iam::*:role/MyRole"
                    }
                }
            }]
        }

        # Allowed org ID extracted from path → no violation
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 0)

        # No allowed org ID → violation
        checker = PolicyChecker({"allowed_orgid": set()})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 1)

        # Wrong org ID → violation
        checker = PolicyChecker({"allowed_orgid": {"o-other"}})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 1)

    def test_principal_org_paths_allowed_org_unit(self):
        parent_ou_path = "o-allowed/r-ab12/ou-ab12-prod/*"
        nested_ou_path = "o-allowed/r-ab12/ou-ab12-prod/ou-ab12-prod-team/*"
        wildcard_ou_path = "o-allowed/*/ou-ab12-prod/ou-ab12-prod-team/*"

        def policy_for(path):
            return {
                "Version": "2012-10-17",
                "Statement": [{
                    "Effect": "Allow",
                    "Principal": "*",
                    "Action": "s3:GetObject",
                    "Resource": "*",
                    "Condition": {
                        "ForAnyValue:StringLike": {
                            "aws:PrincipalOrgPaths": [path]
                        }
                    }
                }]
            }

        prod = {"o-allowed/r-ab12/ou-ab12-prod"}
        team = {"o-allowed/r-ab12/ou-ab12-prod/ou-ab12-prod-team"}
        dev = {"o-allowed/r-ab12/ou-ab12-dev"}

        checker = PolicyChecker({"allowed_org_units": prod})
        self.assertEqual(len(checker.check(policy_for(parent_ou_path))), 0)
        self.assertEqual(len(checker.check(policy_for(nested_ou_path))), 0)
        self.assertEqual(len(checker.check(policy_for(wildcard_ou_path))), 0)

        checker = PolicyChecker({"allowed_org_units": team})
        self.assertEqual(len(checker.check(policy_for(parent_ou_path))), 1)
        self.assertEqual(len(checker.check(policy_for(nested_ou_path))), 0)
        self.assertEqual(len(checker.check(policy_for(wildcard_ou_path))), 0)

        checker = PolicyChecker({"allowed_org_units": dev})
        self.assertEqual(len(checker.check(policy_for(parent_ou_path))), 1)
        self.assertEqual(len(checker.check(policy_for(nested_ou_path))), 1)
        self.assertEqual(len(checker.check(policy_for(wildcard_ou_path))), 1)

    def test_principal_org_paths_org_unit_does_not_match_whole_org(self):
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "ForAnyValue:StringLike": {
                        "aws:PrincipalOrgPaths": ["o-allowed/*"]
                    }
                }
            }]
        }
        checker = PolicyChecker({
            "allowed_org_units": {"o-allowed/r-ab12/ou-ab12-prod"}})
        self.assertEqual(len(checker.check(policy)), 1)

    def test_principal_org_paths_wildcard_pinned_by_literal_anchors(self):
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "ForAnyValue:StringLike": {
                        "aws:PrincipalOrgPaths": [
                            "o-allowed/*/ou-ab12-prod/*"
                        ]
                    }
                }
            }]
        }
        checker = PolicyChecker({
            "allowed_org_units": {"o-allowed/r-ab12/ou-ab12-prod"}})
        self.assertEqual(len(checker.check(policy)), 0)

        # Same shape but org segment wildcarded — must be denied
        policy["Statement"][0]["Condition"]["ForAnyValue:StringLike"][
            "aws:PrincipalOrgPaths"] = ["*/r-ab12/ou-ab12-prod/*"]
        self.assertEqual(len(checker.check(policy)), 1)

    def test_principal_org_paths_combines_orgid_and_org_unit(self):
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "ForAnyValue:StringLike": {
                        "aws:PrincipalOrgPaths": [
                            "o-trusted/r-aa11/ou-aa11-anything/*",
                            "o-other/r-bb22/ou-bb22-prod/*",
                        ]
                    }
                }
            }]
        }

        checker = PolicyChecker({
            "allowed_orgid": {"o-trusted"},
            "allowed_org_units": {"o-other/r-bb22/ou-bb22-prod"},
        })
        self.assertEqual(len(checker.check(policy)), 0)

        checker = PolicyChecker({"allowed_orgid": {"o-trusted"}})
        self.assertEqual(len(checker.check(policy)), 1)

    def test_principal_org_paths_uses_real_aws_set_operator(self):
        """Regression: real AWS operator is ``ForAnyValue:StringLike``, not
        ``ForAnyValues...``. The plural form was never matched, so the
        condition was dropped and the wildcard principal looked public."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "ForAnyValue:StringLike": {
                        "aws:PrincipalOrgPaths": [
                            "o-allowed/r-ab12/ou-ab12-aaaabbbb/*"
                        ]
                    }
                }
            }]
        }

        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        # operator must be normalized, not silently dropped
        conditions = checker.normalize_conditions(policy["Statement"][0])
        self.assertEqual(
            [c["key"] for c in conditions], ["aws:principalorgpaths"])
        self.assertEqual(len(checker.check(policy)), 0)

        checker = PolicyChecker({"allowed_orgid": {"o-other"}})
        self.assertEqual(len(checker.check(policy)), 1)

    def _public_statement_policy(self, condition):
        return {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": condition,
            }]
        }

    def test_for_all_values_without_null_guard_is_not_restrictive(self):
        """ForAllValues is true when the key is absent from the request, so
        on its own it does not keep out principals outside the org or VPC
        endpoint (#2392)."""
        cases = [
            ({"ForAllValues:StringEquals": {"aws:PrincipalOrgID": "o-allowed"}},
             {"allowed_orgid": {"o-allowed"}}),
            ({"ForAllValues:StringLike": {
                "aws:PrincipalOrgPaths": ["o-allowed/r-ab12/*"]}},
             {"allowed_orgid": {"o-allowed"}}),
            ({"ForAllValues:StringEquals": {"aws:SourceVpce": "vpce-allowed"}},
             {"allowed_vpce": {"vpce-allowed"}}),
            ({"ForAllValues:StringEquals": {"aws:SourceAccount": "123456789012"}},
             {"allowed_accounts": {"123456789012"}}),
        ]
        for condition, config in cases:
            policy = self._public_statement_policy(condition)
            checker = PolicyChecker(config)
            self.assertEqual(checker.normalize_conditions(policy["Statement"][0]), [])
            self.assertEqual(len(checker.check(policy)), 1, condition)

    def test_for_all_values_with_null_guard_is_restrictive(self):
        """A Null condition that requires the key makes ForAllValues match
        only requests that carry an allowed value."""
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        for null_value in ("false", False, ["false"]):
            policy = self._public_statement_policy({
                "ForAllValues:StringEquals": {"aws:PrincipalOrgID": "o-allowed"},
                "Null": {"aws:PrincipalOrgID": null_value},
            })
            self.assertEqual(
                [c["key"] for c in checker.normalize_conditions(policy["Statement"][0])],
                ["aws:principalorgid"])
            self.assertEqual(len(checker.check(policy)), 0, null_value)

        # The guard still needs an allowed value
        checker = PolicyChecker({"allowed_orgid": {"o-other"}})
        self.assertEqual(len(checker.check(policy)), 1)

    def test_for_all_values_null_guard_must_require_the_same_key(self):
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        for null_condition in (
                {"aws:PrincipalOrgID": "true"},
                {"aws:PrincipalOrgID": ["true", "false"]},
                {"aws:SourceVpce": "false"}):
            policy = self._public_statement_policy({
                "ForAllValues:StringEquals": {"aws:PrincipalOrgID": "o-allowed"},
                "Null": null_condition,
            })
            self.assertEqual(len(checker.check(policy)), 1, null_condition)

    def test_negated_set_operators_are_not_restrictive(self):
        """ForAnyValue:StringNotEquals matches every org except the listed
        one, so it must not count as an org restriction."""
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        for operator in (
                "ForAnyValue:StringNotEquals",
                "ForAnyValue:StringNotLike",
                "ForAllValues:StringNotEquals"):
            policy = self._public_statement_policy({
                operator: {"aws:PrincipalOrgID": "o-allowed"},
                "Null": {"aws:PrincipalOrgID": "false"},
            })
            self.assertEqual(checker.normalize_conditions(policy["Statement"][0]), [])
            self.assertEqual(len(checker.check(policy)), 1, operator)

        checker = PolicyChecker({"allowed_accounts": {"123456789012"}})
        policy = self._public_statement_policy({
            "ForAnyValue:ArnNotLike": {
                "aws:PrincipalArn": "arn:aws:iam::123456789012:root"}})
        self.assertEqual(len(checker.check(policy)), 1)

        # NotIpAddress is not restrictive inside a set operator either
        checker = PolicyChecker({})
        policy = self._public_statement_policy({
            "ForAnyValue:NotIpAddress": {"aws:SourceIp": "10.0.0.0/8"}})
        self.assertEqual(checker.normalize_conditions(policy["Statement"][0]), [])
        self.assertEqual(len(checker.check(policy)), 1)

    def test_if_exists_set_operators_are_not_restrictive(self):
        """IfExists is true when the key is absent from the request."""
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        policy = self._public_statement_policy({
            "ForAnyValue:StringLikeIfExists": {
                "aws:PrincipalOrgPaths": "o-allowed/*"}})
        self.assertEqual(checker.normalize_conditions(policy["Statement"][0]), [])
        self.assertEqual(len(checker.check(policy)), 1)

    def test_not_ip_address_is_not_restrictive(self):
        """NotIpAddress allows every address except the listed ones, and is
        true when aws:SourceIp is absent (requests through a VPC endpoint)."""
        checker = PolicyChecker({})
        for value in ("203.0.113.0/24", ["203.0.113.0/24", "2001:db8::/32"]):
            policy = self._public_statement_policy({
                "NotIpAddress": {"aws:SourceIp": value}})
            self.assertEqual(checker.normalize_conditions(policy["Statement"][0]), [])
            self.assertEqual(len(checker.check(policy)), 1, value)

    def test_ip_address_matching_every_address_is_not_restrictive(self):
        """An IpAddress range of 0.0.0.0/0 or ::/0 matches every requester."""
        checker = PolicyChecker({})
        for value in (
                "0.0.0.0/0",
                "::/0",
                ["203.0.113.0/24", "0.0.0.0/0"],
                ["203.0.113.0/24", "::/0"],
                # ranges that only cover every address together
                ["0.0.0.0/1", "128.0.0.0/1"],
                ["::/1", "8000::/1"]):
            policy = self._public_statement_policy({
                "IpAddress": {"aws:SourceIp": value}})
            self.assertEqual(checker.normalize_conditions(policy["Statement"][0]), [])
            self.assertEqual(len(checker.check(policy)), 1, value)

        policy = self._public_statement_policy({
            "ForAnyValue:IpAddress": {"aws:SourceIp": "0.0.0.0/0"}})
        self.assertEqual(checker.normalize_conditions(policy["Statement"][0]), [])
        self.assertEqual(len(checker.check(policy)), 1)

        # a specific range still restricts the statement, including ranges of
        # both versions that don't cover all of either one
        for value in (
                "203.0.113.0/24",
                "2001:db8::/32",
                ["198.51.100.7/32"],
                ["0.0.0.0/1", "::/1"]):
            policy = self._public_statement_policy({
                "IpAddress": {"aws:SourceIp": value}})
            self.assertEqual(len(checker.check(policy)), 0, value)

    def test_open_ip_conditions_still_combine_with_other_conditions(self):
        """Dropping an IP condition that restricts nothing must not hide a
        restrictive condition in the same statement."""
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        for ip_condition in (
                {"NotIpAddress": {"aws:SourceIp": "203.0.113.0/24"}},
                {"IpAddress": {"aws:SourceIp": "0.0.0.0/0"}}):
            policy = self._public_statement_policy(dict(
                ip_condition,
                StringEquals={"aws:PrincipalOrgID": "o-allowed"}))
            self.assertEqual(len(checker.check(policy)), 0, ip_condition)

            policy = self._public_statement_policy(dict(
                ip_condition,
                StringEquals={"aws:PrincipalOrgID": "o-other"}))
            self.assertEqual(len(checker.check(policy)), 1, ip_condition)

    def test_source_ip_handler_matches_normalization(self):
        """handle_aws_sourceip gives the same answer when called directly."""
        checker = PolicyChecker({})
        statement = self._public_statement_policy({})["Statement"][0]
        for op, values, restrictive in (
                ("IpAddress", ("203.0.113.0/24",), True),
                ("IpAddress", ("0.0.0.0/0",), False),
                ("IpAddress", ("0.0.0.0/1", "128.0.0.0/1"), False),
                ("ForAnyValue:IpAddress", ("::/0",), False),
                ("NotIpAddress", ("203.0.113.0/24",), False)):
            condition = {"op": op, "key": "aws:sourceip", "values": values}
            self.assertEqual(checker.handle_condition(statement, condition), restrictive, op)

    def test_whitelisted_source_ip_conditions_are_kept(self):
        """whitelist_conditions: [aws:SourceIp] trusts every aws:SourceIp
        condition, including ones that don't restrict access."""
        checker = PolicyChecker({"whitelist_conditions": ["aws:SourceIp"]})
        for condition in (
                {"NotIpAddress": {"aws:SourceIp": "203.0.113.0/24"}},
                {"IpAddress": {"aws:SourceIp": "0.0.0.0/0"}}):
            policy = self._public_statement_policy(condition)
            self.assertEqual(len(checker.check(policy)), 0, condition)

    def test_other_ip_keys_are_not_dropped(self):
        """Only aws:SourceIp has a handler. Other IP keys such as
        aws:VpcSourceIp keep falling through to the conservative no-handler
        path, even with a range covering every address."""
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        policy = self._public_statement_policy({
            "IpAddress": {"aws:VpcSourceIp": "0.0.0.0/0"},
            "StringEquals": {"aws:PrincipalOrgID": "o-allowed"}})
        self.assertEqual(len(checker.check(policy)), 1)

    def test_source_ip_values_that_are_not_strings_or_lists(self):
        """Malformed values don't raise, and keep counting as restrictive as
        before."""
        checker = PolicyChecker({})
        for value in (None, 5):
            policy = self._public_statement_policy({
                "IpAddress": {"aws:SourceIp": value}})
            self.assertEqual(len(checker.check(policy)), 0, value)

    def test_set_operator_conditions_still_combine_with_other_conditions(self):
        """Skipping a non-restrictive condition must not hide a restrictive one
        in the same statement, since conditions are ANDed."""
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        policy = self._public_statement_policy({
            "ForAllValues:StringEquals": {"aws:TagKeys": ["team"]},
            "StringEquals": {"aws:PrincipalOrgID": "o-allowed"},
        })
        self.assertEqual(len(checker.check(policy)), 0)

        policy = self._public_statement_policy({
            "ForAnyValue:StringEquals": {"aws:PrincipalOrgID": "o-allowed"},
            "ForAnyValue:StringNotEquals": {"aws:PrincipalOrgID": "o-blocked"},
        })
        self.assertEqual(len(checker.check(policy)), 0)

    def test_org_id_with_specific_non_whitelisted_account(self):
        """Test that org ID doesn't save specific non-whitelisted account."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {
                        "aws:PrincipalOrgID": "o-allowed",
                        "aws:PrincipalAccount": "999999999999"
                    }
                }
            }]
        }

        # Even with allowed org ID, specific non-whitelisted account causes violation
        checker = PolicyChecker({
            "allowed_orgid": {"o-allowed"},
            "allowed_accounts": {"123456789012"}
        })
        violations = checker.check(policy)
        self.assertEqual(len(violations), 1)

    def test_org_id_with_whitelisted_account(self):
        """Test that org ID + whitelisted account passes."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {
                        "aws:PrincipalOrgID": "o-allowed",
                        "aws:PrincipalAccount": "123456789012"
                    }
                }
            }]
        }

        # Both org ID and account are whitelisted, should pass
        checker = PolicyChecker({
            "allowed_orgid": {"o-allowed"},
            "allowed_accounts": {"123456789012"}
        })
        violations = checker.check(policy)
        self.assertEqual(len(violations), 0)

    def test_org_id_with_non_principal_condition_violation(self):
        """Test that org ID doesn't save non-principal condition violations."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {
                        "aws:PrincipalOrgID": "o-allowed",
                        "aws:SourceVpc": "vpc-badbadbad"
                    }
                }
            }]
        }

        # Org ID is allowed but VPC is not, should fail
        checker = PolicyChecker({
            "allowed_orgid": {"o-allowed"},
            "allowed_vpc": {"vpc-goodgood"}
        })
        violations = checker.check(policy)
        self.assertEqual(len(violations), 1)

    def test_resource_org_id_with_wildcard_principal(self):
        """Test that aws:ResourceOrgID also acts as scoping condition."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {"aws:ResourceOrgID": "o-allowed"},
                    "ArnLike": {"aws:PrincipalArn": "arn:aws:iam::*:role/*"}
                }
            }]
        }

        # With allowed resource org ID, should pass
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 0)

    def test_no_org_id_with_wildcard_principal_arn(self):
        """Test that without org ID, wildcard principal ARN fails."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "ArnLike": {"aws:PrincipalArn": "arn:aws:iam::*:role/MyRole"}
                }
            }]
        }

        # Without org ID, wildcard in ARN should fail
        checker = PolicyChecker({"allowed_accounts": {"123456789012"}})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 1)

    def test_multiple_wildcard_conditions_with_org_id(self):
        """Test multiple wildcard principal conditions with org ID."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {"aws:PrincipalOrgID": "o-allowed"},
                    "ArnLike": {
                        "aws:PrincipalArn": "arn:aws:iam::*:role/*",
                        "aws:SourceArn": "arn:aws:s3:::*"
                    }
                }
            }]
        }

        # All wildcards should be allowed with org ID
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 0)

    def test_org_id_with_mixed_principal_arns_and_whitelisted_account(self):
        """Test org ID with mixed wildcard and already-whitelisted PrincipalArn values."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {"aws:PrincipalOrgID": "o-allowed"},
                    "ArnLike": {
                        "aws:PrincipalArn": [
                            "arn:aws:iam::123456789012:role/AllowedRole",
                            "arn:aws:iam::*:role/*"
                        ]
                    }
                }
            }]
        }

        checker = PolicyChecker({
            "allowed_orgid": {"o-allowed"},
            "allowed_accounts": {"123456789012"}
        })
        violations = checker.check(policy)
        self.assertEqual(len(violations), 0)

    def test_unknown_condition_handler_conservative(self):
        """Test that unknown condition handlers are treated conservatively."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {
                        "aws:UnknownConditionKey": "some-value"
                    }
                }
            }]
        }

        # Unknown condition should cause statement to be flagged as violation
        checker = PolicyChecker({"allowed_accounts": {"123456789012"}})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 1)

    def test_unknown_condition_with_org_id(self):
        """Test that unknown conditions prevent org ID special case."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {
                        "aws:PrincipalOrgID": "o-allowed",
                        "aws:UnknownConditionKey": "some-value"
                    },
                    "ArnLike": {
                        "aws:PrincipalArn": "arn:aws:iam::*:role/*"
                    }
                }
            }]
        }

        # Even with org ID, unknown condition should cause conservative rejection
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 1)

    def test_whitelist_patterns_deleted_principals(self):
        """Test that whitelist_patterns skips principals matching IAM unique ID patterns."""
        # Simulates what AWS does when a principal is deleted: the ARN is replaced
        # with the unique identifier (e.g. AROA*, AIDA*, etc.)
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {
                    "AWS": [
                        "arn:aws:iam::111122223333:role/role-name",
                        "AIDACKCEVSQ6C2EXAMPLE",
                        "AROADBQP57FF2AEXAMPLE",
                    ]
                },
                "Action": "s3:GetObject",
                "Resource": "*",
            }]
        }

        # Without whitelist_patterns, deleted principal unique IDs trigger a violation
        checker = PolicyChecker({"allowed_accounts": {"111122223333"}})
        violations = checker.check(policy)
        self.assertEqual(len(violations), 1)

        # With whitelist_patterns matching IAM unique IDs, no violation
        checker = PolicyChecker({
            "allowed_accounts": {"111122223333"},
            "whitelist_patterns": ["AIDA*", "AROA*"],
        })
        violations = checker.check(policy)
        self.assertEqual(len(violations), 0)

    def test_whitelist_patterns_only_matching_skipped(self):
        """Test that whitelist_patterns only skips principals that match the pattern."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {
                    "AWS": [
                        "arn:aws:iam::999999999999:role/external-role",
                        "AIDACKCEVSQ6C2EXAMPLE",
                    ]
                },
                "Action": "s3:GetObject",
                "Resource": "*",
            }]
        }

        # Whitelisting the deleted-principal pattern still flags the cross-account role
        checker = PolicyChecker({
            "allowed_accounts": {"111122223333"},
            "whitelist_patterns": ["AIDA*"],
        })
        violations = checker.check(policy)
        self.assertEqual(len(violations), 1)

    def test_check_with_string_policy(self):
        """Test that check() accepts a JSON string as input."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"AWS": "arn:aws:iam::999999999999:root"},
                "Action": "*",
                "Resource": "*",
            }]
        }
        checker = PolicyChecker({"allowed_accounts": {"123456789012"}})
        violations = checker.check(json.dumps(policy))
        self.assertEqual(len(violations), 1)

    def test_handle_action_check_actions(self):
        """Test handle_action() when check_actions is configured."""
        checker = PolicyChecker({"check_actions": ["s3:GetObject", "s3:PutObject"]})

        # Action matches check_actions → should be considered
        s_match = {"Action": "s3:GetObject", "Effect": "Allow", "Principal": "*"}
        self.assertTrue(checker.handle_action(s_match))

        # Action list with one match → True
        s_list_match = {"Action": ["s3:DeleteObject", "s3:PutObject"],
                        "Effect": "Allow", "Principal": "*"}
        self.assertTrue(checker.handle_action(s_list_match))

        # Action does not match check_actions → skip
        s_no_match = {"Action": "iam:ListUsers", "Effect": "Allow", "Principal": "*"}
        self.assertFalse(checker.handle_action(s_no_match))

    def test_handle_action_not_action(self):
        """A NotAction statement covers every checked action it doesn't list."""
        checker = PolicyChecker({"check_actions": ["s3:GetObject", "s3:PutObject"]})

        # None of the checked actions are excluded
        s_other = {"NotAction": "s3:DeleteBucket", "Effect": "Allow", "Principal": "*"}
        self.assertTrue(checker.handle_action(s_other))

        # One checked action is excluded, the other is still granted
        s_partial = {"NotAction": ["s3:Get*"], "Effect": "Allow", "Principal": "*"}
        self.assertTrue(checker.handle_action(s_partial))

        # Every checked action is excluded
        s_all = {"NotAction": ["s3:GetObject", "s3:Put*"],
                 "Effect": "Allow", "Principal": "*"}
        self.assertFalse(checker.handle_action(s_all))

        policy = {
            "Version": "2012-10-17",
            "Statement": [
                dict(s_other, Sid="AllowAllButDeleteBucket"),
                dict(s_all, Sid="AllowAllButGetAndPut"),
                {"Sid": "DenyAllButGet", "Effect": "Deny", "Principal": "*",
                 "NotAction": "s3:GetObject", "Resource": "*"},
            ]
        }
        violations = checker.check(policy)
        self.assertEqual([v["Sid"] for v in violations], ["AllowAllButDeleteBucket"])

    def test_handle_principal_empty(self):
        """Test handle_principal() with an empty/None Principal value."""
        checker = PolicyChecker({"allowed_accounts": {"123456789012"}})

        # None principal is treated as a potential violation (conservative)
        s = {"Effect": "Allow", "Action": "*", "Principal": None}
        self.assertTrue(checker.handle_principal(s))

    def test_handle_principal_cloudfront(self):
        """Test that CloudFront Origin Access Identity principals are skipped."""
        checker = PolicyChecker({"allowed_accounts": {"123456789012"}})
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {
                    "AWS": (
                        "arn:aws:iam::cloudfront:user/"
                        "CloudFront Origin Access Identity EXH52BD8319I2"
                    )
                },
                "Action": "s3:GetObject",
                "Resource": "*",
            }]
        }
        # CloudFront principal should be ignored – no violation
        violations = checker.check(policy)
        self.assertEqual(len(violations), 0)

    def test_handle_condition_no_op(self):
        """Test handle_condition() returns False when the condition has no op."""
        checker = PolicyChecker({"allowed_accounts": {"123456789012"}})
        condition = {"op": None, "key": "aws:sourceaccount", "values": ["999999999999"]}
        result = checker.handle_condition({}, condition)
        self.assertFalse(result)

    def test_handle_condition_whitelist_conditions_match(self):
        """Test handle_condition() returns True when key is in whitelist_conditions."""
        checker = PolicyChecker({
            "allowed_accounts": {"123456789012"},
            "whitelist_conditions": ["aws:userid"],
        })
        condition = {"op": "StringEquals", "key": "aws:userid", "values": ["AIDAUSER123"]}
        result = checker.handle_condition({}, condition)
        self.assertTrue(result)

    def test_handle_aws_sourceowner(self):
        """Test handle_aws_sourceowner() condition handler."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "sns:Publish",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {"aws:SourceOwner": "999999999999"}
                }
            }]
        }
        # Source owner in allowed accounts → no violation
        checker = PolicyChecker({"allowed_accounts": {"999999999999"}})
        self.assertEqual(len(checker.check(policy)), 0)

        # Source owner NOT in allowed accounts → violation
        checker2 = PolicyChecker({"allowed_accounts": {"123456789012"}})
        self.assertEqual(len(checker2.check(policy)), 1)

    def test_handle_aws_sourceip(self):
        """Test handle_aws_sourceip() always allows (returns False = no violation)."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "IpAddress": {"aws:SourceIp": "10.0.0.0/8"}
                }
            }]
        }
        checker = PolicyChecker({})
        # IP condition whitelists the statement → no violation
        self.assertEqual(len(checker.check(policy)), 0)

    def test_handle_s3_dataaccesspointaccount(self):
        """Test handle_s3_dataaccesspointaccount() condition handler."""
        policy = {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {"s3:DataAccessPointAccount": "123456789012"}
                }
            }]
        }
        # Matching account → no violation
        checker = PolicyChecker({"allowed_accounts": {"123456789012"}})
        self.assertEqual(len(checker.check(policy)), 0)

        # Non-matching account → violation
        checker2 = PolicyChecker({"allowed_accounts": {"111111111111"}})
        self.assertEqual(len(checker2.check(policy)), 1)

    def _called_via_policy(self, conditions):
        return {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "kms:Decrypt",
                "Resource": "*",
                "Condition": conditions,
            }]
        }

    def test_called_via_with_org_id(self):
        policy = self._called_via_policy({
            "StringEquals": {"aws:PrincipalOrgID": "o-allowed"},
            "ForAnyValue:StringEquals": {
                "aws:CalledVia": "cloudformation.amazonaws.com"},
        })
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        self.assertEqual(checker.check(policy), [])

        checker = PolicyChecker({"allowed_orgid": {"o-other"}})
        self.assertEqual(len(checker.check(policy)), 1)

    def test_called_via_first_and_last_with_account(self):
        policy = self._called_via_policy({
            "StringEquals": {
                "aws:PrincipalAccount": "123456789012",
                "aws:CalledViaFirst": "cloudformation.amazonaws.com",
                "aws:CalledViaLast": "dynamodb.amazonaws.com",
            },
        })
        checker = PolicyChecker({"allowed_accounts": {"123456789012"}})
        self.assertEqual(checker.check(policy), [])

        checker = PolicyChecker({"allowed_accounts": {"111111111111"}})
        self.assertEqual(len(checker.check(policy)), 1)

    def test_called_via_alone_is_violation(self):
        policy = self._called_via_policy({
            "ForAnyValue:StringEquals": {
                "aws:CalledVia": "cloudformation.amazonaws.com"},
        })
        checker = PolicyChecker({"allowed_orgid": {"o-allowed"}})
        self.assertEqual(len(checker.check(policy)), 1)

    def test_called_via_whitelist_condition(self):
        policy = self._called_via_policy({
            "ForAnyValue:StringEquals": {
                "aws:CalledVia": "cloudformation.amazonaws.com"},
        })
        checker = PolicyChecker({"whitelist_conditions": ["aws:CalledVia"]})
        self.assertEqual(checker.check(policy), [])

    def test_get_whitelist_patterns(self):
        """Test CrossAccountAccessFilter.get_whitelist_patterns() without _from."""
        f = CrossAccountAccessFilter.__new__(CrossAccountAccessFilter)
        f.data = {'whitelist_patterns': ['AIDA*', 'AROA*']}
        f.manager = None

        patterns = f.get_whitelist_patterns()
        self.assertEqual(patterns, ['AIDA*', 'AROA*'])

    def test_get_whitelist_patterns_from(self):
        """Test CrossAccountAccessFilter.get_whitelist_patterns() with whitelist_patterns_from."""
        f = CrossAccountAccessFilter.__new__(CrossAccountAccessFilter)
        f.data = {
            'whitelist_patterns': ['AIDA*'],
            'whitelist_patterns_from': {
                'url': 's3://bucket/patterns.txt', 'format': 'txt'
            }
        }
        mock_manager = mock.MagicMock()
        f.manager = mock_manager

        with mock.patch('c7n.filters.iamaccess.ValuesFrom') as mock_vf_cls:
            mock_vf_instance = mock.MagicMock()
            mock_vf_instance.get_values.return_value = ['AROA*', 'AGPA*']
            mock_vf_cls.return_value = mock_vf_instance

            patterns = f.get_whitelist_patterns()

        self.assertEqual(patterns, ['AIDA*', 'AROA*', 'AGPA*'])
        mock_vf_cls.assert_called_once_with(f.data['whitelist_patterns_from'], mock_manager)

    def _make_filter(self, filter_data):
        """Helper to build a CrossAccountAccessFilter with a mock manager."""
        mock_manager = mock.MagicMock()
        mock_manager.config.account_id = '123456789012'
        return CrossAccountAccessFilter(filter_data, mock_manager)

    def test_cross_account_filter_process_violation(self):
        """CrossAccountAccessFilter.process() flags cross-account violation."""
        f = self._make_filter({'type': 'cross-account'})

        cross_acct_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"AWS": "arn:aws:iam::999999999999:root"},
                "Action": "*",
                "Resource": "*",
            }]
        })
        allowed_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"AWS": "arn:aws:iam::123456789012:root"},
                "Action": "*",
                "Resource": "*",
            }]
        })
        # Resource with no Policy attribute → should be excluded
        resources = [
            {'Policy': cross_acct_policy},
            {'Policy': allowed_policy},
            {},  # no policy → __call__ returns False
        ]
        results = f.process(resources)
        self.assertEqual(len(results), 1)
        self.assertIn('CrossAccountViolations', results[0])

    def test_cross_account_filter_return_allowed(self):
        """CrossAccountAccessFilter.__call__() with return_allowed=True."""
        f = self._make_filter({'type': 'cross-account', 'return_allowed': True})

        allowed_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"AWS": "arn:aws:iam::123456789012:root"},
                "Action": "*",
                "Resource": "*",
            }]
        })
        results = f.process([{'Policy': allowed_policy}])
        self.assertEqual(len(results), 1)
        self.assertIn('CrossAccountAllowlists', results[0])

    def test_cross_account_filter_whitelist_account(self):
        """CrossAccountAccessFilter.get_accounts() respects whitelist."""
        f = self._make_filter({
            'type': 'cross-account',
            'whitelist': ['999999999999'],
        })
        cross_acct_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"AWS": "arn:aws:iam::999999999999:root"},
                "Action": "*",
                "Resource": "*",
            }]
        })
        # whitelisted account → no violation
        self.assertEqual(len(f.process([{'Policy': cross_acct_policy}])), 0)

    def test_cross_account_filter_whitelist_from(self):
        """CrossAccountAccessFilter.get_accounts() with whitelist_from branch."""
        f = self._make_filter({
            'type': 'cross-account',
            'whitelist_from': {'url': 's3://b/accounts.txt', 'format': 'txt'},
        })
        cross_acct_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"AWS": "arn:aws:iam::999999999999:root"},
                "Action": "*",
                "Resource": "*",
            }]
        })
        with mock.patch('c7n.filters.iamaccess.ValuesFrom') as mock_vf_cls:
            mock_vf_cls.return_value.get_values.return_value = ['999999999999']
            results = f.process([{'Policy': cross_acct_policy}])
        self.assertEqual(len(results), 0)

    def test_cross_account_filter_whitelist_vpc_from(self):
        """CrossAccountAccessFilter.get_vpcs() with whitelist_vpc_from branch."""
        f = self._make_filter({
            'type': 'cross-account',
            'whitelist_vpc_from': {'url': 's3://b/vpcs.txt', 'format': 'txt'},
        })
        vpc_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "*",
                "Resource": "*",
                "Condition": {"StringEquals": {"aws:SourceVpc": "vpc-aabbccdd"}}
            }]
        })
        with mock.patch('c7n.filters.iamaccess.ValuesFrom') as mock_vf_cls:
            mock_vf_cls.return_value.get_values.return_value = ['vpc-aabbccdd']
            results = f.process([{'Policy': vpc_policy}])
        self.assertEqual(len(results), 0)

    def test_cross_account_filter_whitelist_vpce_from(self):
        """CrossAccountAccessFilter.get_vpces() with whitelist_vpce_from branch."""
        f = self._make_filter({
            'type': 'cross-account',
            'whitelist_vpce_from': {'url': 's3://b/vpces.txt', 'format': 'txt'},
        })
        vpce_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "*",
                "Resource": "*",
                "Condition": {"StringEquals": {"aws:SourceVpce": "vpce-11223344"}}
            }]
        })
        with mock.patch('c7n.filters.iamaccess.ValuesFrom') as mock_vf_cls:
            mock_vf_cls.return_value.get_values.return_value = ['vpce-11223344']
            results = f.process([{'Policy': vpce_policy}])
        self.assertEqual(len(results), 0)

    def test_cross_account_filter_whitelist_orgids_from(self):
        """CrossAccountAccessFilter.get_orgids() with whitelist_orgids_from branch."""
        f = self._make_filter({
            'type': 'cross-account',
            'whitelist_orgids_from': {'url': 's3://b/orgids.txt', 'format': 'txt'},
        })
        orgid_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "*",
                "Resource": "*",
                "Condition": {
                    "StringEquals": {"aws:PrincipalOrgID": "o-example123"}
                }
            }]
        })
        with mock.patch('c7n.filters.iamaccess.ValuesFrom') as mock_vf_cls:
            mock_vf_cls.return_value.get_values.return_value = ['o-example123']
            results = f.process([{'Policy': orgid_policy}])
        self.assertEqual(len(results), 0)

    def test_cross_account_filter_whitelist_org_units(self):
        f = self._make_filter({
            'type': 'cross-account',
            'whitelist_org_units': ['o-example/r-ab12/ou-ab12-prod'],
        })
        orgpath_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "*",
                "Resource": "*",
                "Condition": {
                    "ForAnyValue:StringLike": {
                        "aws:PrincipalOrgPaths": [
                            "o-example/r-ab12/ou-ab12-prod/*"
                        ]
                    }
                }
            }]
        })
        self.assertEqual(len(f.process([{'Policy': orgpath_policy}])), 0)

    def test_cross_account_filter_whitelist_org_units_from(self):
        f = self._make_filter({
            'type': 'cross-account',
            'whitelist_org_units_from': {'url': 's3://b/ous.txt', 'format': 'txt'},
        })
        orgpath_policy = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": "*",
                "Action": "*",
                "Resource": "*",
                "Condition": {
                    "ForAnyValue:StringLike": {
                        "aws:PrincipalOrgPaths": [
                            "o-example/r-ab12/ou-ab12-prod/*"
                        ]
                    }
                }
            }]
        })
        with mock.patch('c7n.filters.iamaccess.ValuesFrom') as mock_vf_cls:
            mock_vf_cls.return_value.get_values.return_value = [
                'o-example/r-ab12/ou-ab12-prod']
            results = f.process([{'Policy': orgpath_policy}])
        self.assertEqual(len(results), 0)

    def test_cross_account_filter_whitelist_org_units_rejects_wildcard(self):
        f = self._make_filter({
            'type': 'cross-account',
            'whitelist_org_units': ['o-example/r-ab12/ou-ab12-prod/*'],
        })
        with self.assertRaises(PolicyValidationError):
            f.process([{'Policy': '{"Statement": []}'}])

    def test_cross_account_filter_whitelist_org_units_rejects_bare_ou(self):
        f = self._make_filter({
            'type': 'cross-account',
            'whitelist_org_units': ['ou-ab12-prod'],
        })
        with self.assertRaises(PolicyValidationError):
            f.process([{'Policy': '{"Statement": []}'}])


class SetRolePolicyAction(BaseTest):
    def test_set_policy_attached(self):
        factory = self.replay_flight_data("test_iam_set_policy_attached")

        p = self.load_policy(
            {
                "name": "iam-attach-role-policy",
                "resource": "iam-role",
                "filters": [
                    {
                        "type": "no-specific-managed-policy",
                        "value": "my-iam-policy",
                    }
                ],
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "attached",
                        "arn": "arn:aws:iam::123456789012:policy/my-iam-policy",
                    }
                ]
            },
            session_factory=factory
        )

        resources = p.run()

        self.assertEqual(len(resources), 1)
        self.assertIn('test-role-us-east-1', resources[0]['RoleName'])

    def test_set_policy_detached(self):
        factory = self.replay_flight_data("test_iam_set_policy_detached")

        p = self.load_policy(
            {
                "name": "iam-attach-role-policy",
                "resource": "iam-role",
                "filters": [
                    {
                        "type": "has-specific-managed-policy",
                        "value": "my-iam-policy",
                    }
                ],
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "detached",
                        "arn": "arn:aws:iam::123456789012:policy/my-iam-policy",
                    }
                ]
            },
            session_factory=factory
        )

        resources = p.run()

        self.assertEqual(len(resources), 1)
        self.assertIn('test-role-us-east-1', resources[0]['RoleName'])

    def test_set_policy_matched(self):
        factory = self.replay_flight_data("test_iam_set_policy_matched")

        p = self.load_policy(
            {
                "name": "iam-role-detach-full-access",
                "resource": "aws.iam-role",
                "filters": [
                    {"RoleName": "test-role-us-east-1"},
                    {
                        "type": "has-specific-managed-policy",
                        "op": "glob",
                        "value": "*FullAccess",
                    }
                ],
                "actions": [
                    {"type": "set-policy", "state": "detached", "matched": True}
                ]
            },
            session_factory=factory
        )

        # record what the action detaches, while still making the real call
        detached = []
        detach_policy = SetPolicy.detach_policy

        def record(action, client, resource, policy_arn):
            detached.append((resource["RoleName"], policy_arn))
            return detach_policy(action, client, resource, policy_arn)

        self.patch(SetPolicy, "detach_policy", record)

        resources = p.run()

        # the role has two policies attached, only the one that matched goes
        self.assertEqual(len(resources), 1)
        self.assertEqual(
            detached,
            [("test-role-us-east-1", "arn:aws:iam::aws:policy/AmazonS3FullAccess")])

    def test_set_policy_matched_empty_annotation(self):
        p = self.load_policy(
            {
                "name": "iam-role-detach-full-access",
                "resource": "aws.iam-role",
                "filters": [
                    {
                        "type": "has-specific-managed-policy",
                        "op": "glob",
                        "value": "*FullAccess",
                    }
                ],
                "actions": [
                    {"type": "set-policy", "state": "detached", "matched": True}
                ]
            }
        )
        # an and block can intersect the annotation to empty, which detaches
        # nothing rather than falling back to every attached policy
        self.assertEqual(
            p.resource_manager.actions[0].get_policy_arns(None, {"RoleName": "r"}), [])

    def test_set_policy_matched_instance_profile(self):
        p = self.load_policy(
            {
                "name": "iam-profile-detach-full-access",
                "resource": "aws.iam-profile",
                "filters": [
                    {
                        "type": "has-specific-managed-policy",
                        "op": "glob",
                        "value": "*FullAccess",
                    }
                ],
                "actions": [
                    {"type": "set-policy", "state": "detached", "matched": True}
                ]
            }
        )
        profile = {
            "Roles": [{"RoleName": "test-role-us-east-1"}],
            "c7n:MatchedPolicies": [
                {
                    "PolicyName": "AmazonS3FullAccess",
                    "PolicyArn": "arn:aws:iam::aws:policy/AmazonS3FullAccess",
                }
            ],
        }
        action = p.resource_manager.actions[0]
        self.assertEqual(
            action.get_policy_arns(None, profile),
            ["arn:aws:iam::aws:policy/AmazonS3FullAccess"])

        # the detach has to name the profile's role, not the profile itself
        client = botocore.session.get_session().create_client(
            "iam",
            region_name="us-east-1",
            aws_access_key_id="access-key",
            aws_secret_access_key="secret-key",
        )
        stubber = Stubber(client)
        stubber.add_response(
            "detach_role_policy",
            {},
            {
                "RoleName": "test-role-us-east-1",
                "PolicyArn": "arn:aws:iam::aws:policy/AmazonS3FullAccess",
            },
        )
        with stubber:
            action.detach_policy(
                client, profile, "arn:aws:iam::aws:policy/AmazonS3FullAccess")
        stubber.assert_no_pending_responses()

    def test_set_policy_detaches_from_the_resources_own_role(self):
        # placebo replays its canned response whatever the request says, so the
        # role name actually sent is only provable with a stub
        client = botocore.session.get_session().create_client(
            "iam",
            region_name="us-east-1",
            aws_access_key_id="access-key",
            aws_secret_access_key="secret-key",
        )
        stubber = Stubber(client)
        stubber.add_response(
            "detach_role_policy",
            {},
            {
                "RoleName": "test-role-us-east-1",
                "PolicyArn": "arn:aws:iam::aws:policy/AmazonS3FullAccess",
            },
        )

        action = SetPolicy({"state": "detached", "matched": True}, mock.Mock())
        with stubber:
            action.detach_policy(
                client,
                {"RoleName": "test-role-us-east-1"},
                "arn:aws:iam::aws:policy/AmazonS3FullAccess")
        stubber.assert_no_pending_responses()

    def test_set_policy_matched_validation(self):
        managed_policy = {
            "type": "has-specific-managed-policy", "op": "glob", "value": "*FullAccess"}
        detach_matched = {"type": "set-policy", "state": "detached", "matched": True}
        cases = (
            ("no filter writes the annotation",
             [{"tag:Name": "Pratyush"}], detach_matched,
             "has-specific-managed-policy"),
            ("the only such filter sits inside a not block",
             [{"not": [managed_policy]}], detach_matched,
             "outside a not"),
            ("the filter is nested deeper inside a not block",
             [{"not": [{"or": [managed_policy, {"tag:Name": "x"}]}]}], detach_matched,
             "outside a not"),
            ("what matched is already attached",
             [managed_policy],
             {"type": "set-policy", "state": "attached", "matched": True},
             "not supported for state: attached"),
            ("arn and matched are exclusive",
             [managed_policy],
             {"type": "set-policy", "state": "detached", "arn": "*", "matched": True},
             "one of arn or matched"),
            ("one of them is required",
             [managed_policy], {"type": "set-policy", "state": "detached"},
             "one of arn or matched"),
        )
        for label, filters, action, message in cases:
            with self.subTest(label):
                with self.assertRaisesRegex(PolicyValidationError, message):
                    self.load_policy(
                        {
                            "name": "iam-policy-error",
                            "resource": "aws.iam-role",
                            "filters": filters,
                            "actions": [action],
                        }
                    )

    def test_set_policy_matched_user(self):
        p = self.load_policy(
            {
                "name": "iam-user-detach-full-access",
                "resource": "aws.iam-user",
                "filters": [
                    {
                        "type": "has-specific-managed-policy",
                        "key": "PolicyArn",
                        "op": "glob",
                        "value": "arn:aws:iam::aws:policy/*FullAccess",
                    }
                ],
                "actions": [
                    {"type": "set-policy", "state": "detached", "matched": True}
                ]
            }
        )
        attached = [
            {
                "PolicyName": "AmazonS3FullAccess",
                "PolicyArn": "arn:aws:iam::aws:policy/AmazonS3FullAccess",
            },
            {
                "PolicyName": "AWSLambda_ReadOnlyAccess",
                "PolicyArn": "arn:aws:iam::aws:policy/AWSLambda_ReadOnlyAccess",
            },
        ]
        # the user filter satisfies the matched guard, same as the role one
        p.validate()

        filtr = p.resource_manager.filters[0]
        self.patch(
            type(filtr),
            "get_managed_policies",
            lambda self, client, user_set: [
                u.update({self.annotation_key: list(attached)}) for u in user_set],
        )

        user = {"UserName": "alice"}
        self.assertEqual(filtr.process([user]), [user])

        # the user has two policies attached, only the one that matched goes
        action = p.resource_manager.actions[0]
        self.assertEqual(
            action.get_policy_arns(None, user),
            ["arn:aws:iam::aws:policy/AmazonS3FullAccess"])

    def test_has_specific_managed_policy_user_lists_user_policies(self):
        # the user filter has to read the user's own attachments, and the
        # detach has to name the user, not a role
        client = botocore.session.get_session().create_client(
            "iam",
            region_name="us-east-1",
            aws_access_key_id="access-key",
            aws_secret_access_key="secret-key",
        )
        attached = {
            "PolicyName": "AmazonS3FullAccess",
            "PolicyArn": "arn:aws:iam::aws:policy/AmazonS3FullAccess",
        }
        stubber = Stubber(client)
        stubber.add_response(
            "list_attached_user_policies",
            {"AttachedPolicies": [attached]},
            {"UserName": "alice"},
        )
        stubber.add_response(
            "detach_user_policy",
            {},
            {
                "UserName": "alice",
                "PolicyArn": "arn:aws:iam::aws:policy/AmazonS3FullAccess",
            },
        )

        filtr = SpecificIamUserManagedPolicy(
            {"type": "has-specific-managed-policy", "value": "AmazonS3FullAccess"},
            mock.Mock())
        user = {"UserName": "alice"}
        action = SetUserPolicy({"state": "detached", "matched": True}, mock.Mock())
        with stubber:
            filtr.get_managed_policies(client, [user])
            action.detach_policy(client, user, attached["PolicyArn"])
        stubber.assert_no_pending_responses()
        self.assertEqual(user[filtr.annotation_key], [attached])

    def test_set_policy_matched_user_detaches(self):
        factory = self.replay_flight_data("test_iam_user_set_policy_matched")

        # no key, so the filter falls back to matching on PolicyName
        p = self.load_policy(
            {
                "name": "iam-user-detach-full-access",
                "resource": "aws.iam-user",
                "filters": [
                    {"UserName": "test-user-matched-policy"},
                    {
                        "type": "has-specific-managed-policy",
                        "op": "glob",
                        "value": "*FullAccess",
                    }
                ],
                "actions": [
                    {"type": "set-policy", "state": "detached", "matched": True}
                ]
            },
            session_factory=factory
        )

        # record what the action detaches, while still making the real call
        detached = []
        detach_policy = SetUserPolicy.detach_policy

        def record(action, client, resource, policy_arn):
            detached.append((resource["UserName"], policy_arn))
            return detach_policy(action, client, resource, policy_arn)

        self.patch(SetUserPolicy, "detach_policy", record)

        resources = p.run()

        # the user has two policies attached, only the one that matched goes
        self.assertEqual(len(resources), 1)
        self.assertEqual(
            detached,
            [("test-user-matched-policy",
              "arn:aws:iam::aws:policy/AmazonS3FullAccess")])


class SAMLProviderTests(BaseTest):

    def test_saml_provider(self):
        factory = self.replay_flight_data('test_saml_provider')
        p = self.load_policy({
            'name': 'aws-saml',
            'resource': 'aws.iam-saml-provider'},
            session_factory=factory)

        resources = p.run()
        assert len(resources) == 1
        self.assertJmes(
            'IDPSSODescriptor.SingleSignOnService[0].Location',
            resources[0],
            'https://portal.sso.us-east-1.amazonaws.com/saml/assertion/MDMwNTk1ODQ3MDk5X2lucy')


class DeleteRoleAction(BaseTest):

    @functional
    def test_delete_role(self):
        factory = self.replay_flight_data("test_delete_role")
        policy_doc = json.dumps({
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {
                    "Service": "ec2.amazonaws.com"
                },
                "Action": "sts:AssumeRole"
            }]
        })
        client = factory().client("iam")
        client.create_role(
            RoleName="c7n-test-delete", AssumeRolePolicyDocument=policy_doc, Path='/pratyush/',
            Tags=[{'Key': 'Name', 'Value': 'pratyush'}])
        p = self.load_policy(
            {
                'name': 'iam-attach-role-policy',
                'resource': 'iam-role',
                'filters': [{'tag:Name': 'pratyush'}],
                "actions": ["delete"],
            },
            session_factory=factory
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertRaises(ClientError, client.get_role, RoleName=resources[0]['RoleName'])

    def test_set_policy_wildcard(self):
        factory = self.replay_flight_data("test_set_policy_wildcard")
        policy = self.load_policy(
            {
                'name': 'iam-force-delete-role',
                'resource': 'iam-role',
                'filters': [{'tag:Name': 'Pratyush'}],
                "actions": [
                    {
                        "type": "set-policy",
                        "state": "detached",
                        "arn": "*",
                    }
                ]
            },
            session_factory=factory
        )
        resources = policy.run()
        self.assertEqual(len(resources), 1)
        client = factory().client("iam")
        self.assertEqual(
            len((client.list_attached_role_policies(RoleName=resources[0]['RoleName']))
            ['AttachedPolicies']), 0)

    def test_set_policy_validation_error(self):
        self.assertRaises(
            PolicyValidationError,
            self.load_policy,
            {
                "name": "iam-policy-error",
                "resource": "iam-role",
                'filters': [{'tag:Name': 'Pratyush'}],
                "actions": [{"type": "set-policy", "state": "attached", "arn": "*"}],
            }
        )

    def test_set_policy_arn_construction(self):
        factory = self.replay_flight_data("test_set_policy_arn_construction")

        # Use set-policy with an explicit ARN
        p = self.load_policy(
            {
                "name": "iam-policy-error",
                "resource": "iam-role",
                "source": "config",
                "query": [{"clause": "resourceName = 'custodian-testing'"}],
                "actions": [{
                    "type": "set-policy",
                    "state": "attached",
                    "arn": "arn:aws:iam::{account_id}:policy/DeleteMe"
                }],
            },
            session_factory=factory
        )
        p.expand_variables(p.get_variables())
        resources = p.run()
        self.assertEqual(len(resources), 1)

        if self.recording:
            time.sleep(1)

        # Use a policy name
        p = self.load_policy(
            {
                "name": "iam-policy-error",
                "resource": "iam-role",
                "source": "config",
                "query": [{"clause": "resourceName = 'custodian-testing'"}],
                "filters": [{"type": "has-specific-managed-policy", "value": "DeleteMe"}],
                "actions": [{"type": "set-policy", "state": "detached", "arn": "DeleteMe"}],
            },
            session_factory=factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_force_delete_role(self):
        factory = self.replay_flight_data("test_force_delete_role")
        policy = self.load_policy(
            {
                'name': 'iam-force-delete-role',
                'resource': 'iam-role',
                'filters': [{'tag:Name': 'Pratyush'}],
                "actions": [{"type": "delete", "force": True}],
            },
            session_factory=factory
        )
        resources = policy.run()
        self.assertEqual(len(resources), 1)
        client = factory().client("iam")
        self.assertRaises(ClientError, client.get_role, RoleName=resources[0]['RoleName'])

    def test_delete_role_error(self):
        factory = self.replay_flight_data("test_delete_role_error")
        p = self.load_policy(
            {
                'name': 'iam-delete-profile-roles',
                'resource': 'iam-role',
                'filters': [{'tag:Name': 'CannotDelete'}],
                "actions": ["delete"],
            },
            session_factory=factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        client = factory().client("iam")
        self.assertTrue(
            client.get_role(RoleName=resources[0]['RoleName']), 'AWSServiceRoleForSupport')


class TestIamProfileHasSpecificManagedPolicyFilter(BaseTest):

    def test_iam_profile_has_specific_managed_policy_filter(self):
        factory = self.replay_flight_data("test_iam_profile_has_specific_managed_policy")
        p = self.load_policy(
            {
                "name": "iam-profile-has-admin-policy",
                "resource": "iam-profile",
                "filters": [
                    {
                        "type": "has-specific-managed-policy",
                        "value": "admin-policy",
                    }
                ],
            },
            config={"region": "us-west-2"},
            session_factory=factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)


class AccessKeyTest(BaseTest):

    def test_access_key_list(self):
        """Test basic enumeration of access keys."""
        factory = self.replay_flight_data("test_iam_access_key_list")
        p = self.load_policy(
            {
                "name": "iam-access-key-list",
                "resource": "iam-access-key"
            },
            session_factory=factory,
        )
        resources = p.run()
        self.assertTrue(len(resources) == 2)
        for resource in resources:
            # Verify required fields are present
            self.assertIn('AccessKeyId', resource)
            self.assertIn('UserName', resource)
            self.assertIn('Status', resource)
            self.assertIn('CreateDate', resource)

    def test_access_key_filter_by_age(self):
        """Test filtering access keys by age."""
        factory = self.replay_flight_data("test_iam_access_key_filter_age")
        p = self.load_policy(
            {
                "name": "iam-access-key-old",
                "resource": "iam-access-key",
                "filters": [
                    {
                        "type": "value",
                        "key": "CreateDate",
                        "value_type": "age",
                        "value": 90,
                        "op": "greater-than"
                    }
                ]
            },
            session_factory=factory,
        )

        with freezegun.freeze_time('2020-02-02'):
            resources = p.run()
        # Just check that we can run this without error
        # The actual age filter logic is handled by C7N core
        self.assertTrue(len(resources) == 1)
