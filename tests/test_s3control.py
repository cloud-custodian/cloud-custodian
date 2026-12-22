# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import time
from unittest import mock
from botocore.exceptions import ClientError
from .zpill import ACCOUNT_ID
import pytest
from pytest_terraform import terraform
from c7n.resources import s3control
from .common import (
    BaseTest
)


@terraform('s3_access_point', teardown=terraform.TEARDOWN_IGNORE)
def test_s3_access_point(test, s3_access_point):
    factory = test.replay_flight_data('s3_access_point_query')
    client = factory().client('s3control')
    sts_client = factory().client('sts')
    account_id = sts_client.get_caller_identity()['Account']
    p = test.load_policy(
        {
            'name': 'ap',
            'resource': 'aws.s3-access-point',
            'filters': ['cross-account'],
            'actions': ['delete'],
        },
        session_factory=factory,
        config={'account_id': account_id}
    )

    resources = p.run()
    assert len(resources) == 1
    assert resources[0]['Name'].startswith('c7n-ap-')

    if test.recording:
        time.sleep(2)

    with pytest.raises(ClientError):
        client.get_access_point(
            AccountId=p.options['account_id'], Name=resources[0]['Name']
        )


@pytest.mark.parametrize('resource,list_method,result_key,id_key', [
    ('aws.s3-access-point', 'list_access_points', 'AccessPointList', 'Name'),
    ('aws.s3-access-point-multi', 'list_multi_region_access_points', 'AccessPoints', 'Name'),
    (
        'aws.s3-directory-access-point',
        'list_access_points_for_directory_buckets',
        'AccessPointList',
        'Name',
    ),
    (
        'aws.s3-storage-lens',
        'list_storage_lens_configurations',
        'StorageLensConfigurationList',
        'Id',
    ),
])
def test_s3_control_get_resources(test, resource, list_method, result_key, id_key):
    p = test.load_policy(
        {'name': 'ap', 'resource': resource},
        config={'account_id': ACCOUNT_ID},
    )
    manager = p.resource_manager
    client = mock.Mock()
    client.can_paginate.return_value = False
    listed_resources = [{id_key: 'alpha'}, {id_key: 'beta'}, {id_key: 'gamma'}]
    list_resources = getattr(client, list_method)
    list_resources.return_value = {result_key: listed_resources}
    test.patch(manager, 'get_client', lambda: client)

    assert manager.resources(augment=False) == listed_resources
    assert manager.get_resources(['gamma', 'missing', 'alpha'], augment=False) == [
        {id_key: 'alpha'}, {id_key: 'gamma'}
    ]
    assert list_resources.call_args_list == [
        mock.call(AccountId=ACCOUNT_ID), mock.call(AccountId=ACCOUNT_ID)
    ]


def test_s3_directory_access_point_filter(test):
    access_point_name = 'c7n-test-cross-account-ap--use1-az4--xa-s3'
    session_factory = test.replay_flight_data(
        'test_s3_directory_access_point_filter')

    p = test.load_policy(
        {
            'name': 's3-directory-access-point',
            'resource': 'aws.s3-directory-access-point',
        },
        config={'account_id': ACCOUNT_ID},
        session_factory=session_factory,
    )

    resources = p.run()
    assert len(resources) == 1
    assert resources[0]['Name'] == access_point_name


class TestStorageLens(BaseTest):

    def test_s3_storage_lens(self):
        factory = self.replay_flight_data('s3_storage_lens')
        p = self.load_policy(
            {
                'name': 's3_storage_lens',
                'resource': 'aws.s3-storage-lens',
                'filters': [
                    {
                        "type": "value",
                        "key": "Id",
                        "op": "eq",
                        "value": "test-2",
                    }
                ],
                'actions': [
                    {
                        'type': 'tag',
                        'tags': {'resource': 'storagelens'}
                    },
                    {
                        'type': 'remove-tag',
                        'tags': ['owner']
                    }
                ]
            },
            session_factory=factory
        )

        resources = p.run()
        assert len(resources) == 1
        client = factory().client('s3control')
        tags = client.get_storage_lens_configuration_tagging(
            AccountId=self.account_id, ConfigId=resources[0]['Id'])
        self.assertEqual(len(tags['Tags']), 1)
        self.assertEqual(tags['Tags'], [
            {'Key': 'resource', 'Value': 'storagelens'}
            ])

    def test_s3_storage_lens_mark_for_op(self):
        session_factory = self.replay_flight_data("test_s3_storage_lens_mark_for_op")
        p = self.load_policy(
            {
                "name": "s3-storage-lens-mark",
                "resource": "aws.s3-storage-lens",
                "filters": [
                    {'tag:owner': 'policy'},
                ],
                "actions": [
                    {
                        "type": "mark-for-op",
                        "tag": "custodian_cleanup",
                        "op": "delete",
                        "days": 1,
                    }
                ],
            },
            session_factory=session_factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

        p = self.load_policy(
            {
                "name": "s3-storage-lens-marked",
                "resource": "aws.s3-storage-lens",
                "filters": [
                    {
                        "type": "marked-for-op",
                        "tag": "custodian_cleanup",
                        "op": "delete",
                        "skew": 3,
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        assert resources[0]['Id'] == 'test-dashboard'

    def test_s3_storage_lens_delete(self):
        session_factory = self.replay_flight_data('test_s3_storage_lens_delete')
        p = self.load_policy(
            {
                'name': 'storage-lens-delete',
                'resource': 's3-storage-lens',
                'filters': [
                    {
                        "type": "value",
                        "key": "Id",
                        "op": "eq",
                        "value": "test-3",
                    }
                ],
                'actions': [{'type': 'delete'}]
            },
            session_factory=session_factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        client = session_factory().client('s3control')
        with self.assertRaises(ClientError) as e:
            resources = client.get_storage_lens_configuration(
                    ConfigId='test-3',
                    AccountId=self.account_id)
        self.assertEqual(e.exception.response['Error']['Code'], 'NoSuchConfiguration')


class TestMultiRegionAccessPoint(BaseTest):

    def test_s3_multi_region_access_point(self):
        factory = self.replay_flight_data('test_s3_multi_region_access_point', region='us-west-2')
        p = self.load_policy(
            {
                'name': 'mr-access-point',
                'resource': 'aws.s3-access-point-multi',
                'filters': [
                    {'type': 'cross-account'}
                ],
            },
            session_factory=factory,
            config={'region': 'us-west-2'}
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)


def test_s3_directory_access_point_cross_account(test):
    access_point_name = 'c7n-test-cross-account-ap--use1-az4--xa-s3'
    session_factory = test.replay_flight_data(
        'test_s3_directory_access_point_cross_account')

    p = test.load_policy(
        {
            'name': 's3-directory-access-point-cross-account',
            'resource': 'aws.s3-directory-access-point',
            'filters': [
                {'type': 'cross-account'},
            ],
        },
        config={'account_id': ACCOUNT_ID},
        session_factory=session_factory,
    )
    resources = p.run()
    assert len(resources) == 1
    assert resources[0]['Name'] == access_point_name
    assert 'CrossAccountViolations' in resources[0]


def test_s3_directory_access_point_cross_account_access_denied(test):
    p = test.load_policy(
        {
            'name': 's3-directory-access-point-cross-account-denied',
            'resource': 'aws.s3-directory-access-point',
            'filters': [{'type': 'cross-account'}],
        },
        config={'account_id': ACCOUNT_ID},
    )
    f = p.resource_manager.filters[0]
    client = mock.MagicMock()
    client.get_access_point_policy.side_effect = ClientError(
        {'Error': {'Code': 'AccessDenied', 'Message': 'not authorized'}},
        'GetAccessPointPolicy')
    resource = {'Name': 'c7n-test-denied-ap--use1-az4--xa-s3'}
    with mock.patch.object(s3control, 'local_session') as ls:
        ls.return_value.client.return_value = client
        resources = f.process([resource])
    assert resources == []
    assert resource['c7n:DeniedMethods'] == ['get_access_point_policy']
