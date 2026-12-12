# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import time
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from c7n.exceptions import PolicyExecutionError

from .common import BaseTest


class S3FilesFileSystemTest(BaseTest):

    def test_s3files_file_system_query(self):
        session_factory = self.replay_flight_data('test_s3files_file_system_query')
        p = self.load_policy(
            {'name': 's3files-fs-query',
             'resource': 'aws.s3files-file-system'},
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        fs = resources[0]
        self.assertEqual(fs['Tags'], [{'Key': 'Env', 'Value': 'test'}])
        self.assertTrue(fs['bucket'])
        self.assertTrue(fs['fileSystemArn'].startswith('arn:aws:s3files:'))

    def test_s3files_cross_account(self):
        session_factory = self.replay_flight_data('test_s3files_cross_account')
        p = self.load_policy(
            {'name': 's3files-cross-account',
             'resource': 'aws.s3files-file-system',
             'filters': [{'type': 'cross-account'}]},
            session_factory=session_factory)
        resources = p.run()
        # wildcard principal statement in the file system policy
        self.assertEqual(len(resources), 1)
        self.assertTrue(resources[0]['c7n:Policy'])

    def test_s3files_has_statement(self):
        session_factory = self.replay_flight_data('test_s3files_has_statement')
        p = self.load_policy(
            {'name': 's3files-has-statement',
             'resource': 'aws.s3files-file-system',
             'filters': [
                 {'type': 'has-statement',
                  'statements': [
                      {'Effect': 'Allow',
                       'Action': 's3files:ClientMount'}]}]},
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_s3files_no_policy(self):
        session_factory = self.replay_flight_data('test_s3files_no_policy')
        p = self.load_policy(
            {'name': 's3files-no-policy',
             'resource': 'aws.s3files-file-system',
             'filters': [{'type': 'cross-account'}]},
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 0)

    def test_s3files_file_system_tag(self):
        session_factory = self.replay_flight_data('test_s3files_file_system_tag')
        p = self.load_policy(
            {'name': 's3files-tag',
             'resource': 'aws.s3files-file-system',
             'filters': [{'tag:Owner': 'absent'}],
             'actions': [
                 {'type': 'tag', 'key': 'Owner', 'value': 'c7n-test'}]},
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        client = session_factory().client('s3files')
        tags = client.list_tags_for_resource(
            resourceId=resources[0]['fileSystemId'])['tags']
        self.assertIn(
            {'key': 'Owner', 'value': 'c7n-test'}, tags)


class S3FilesMountTargetTest(BaseTest):

    def test_s3files_mount_target_query(self):
        session_factory = self.replay_flight_data('test_s3files_mount_target_query')
        p = self.load_policy(
            {'name': 's3files-mt-query',
             'resource': 'aws.s3files-mount-target'},
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        mt = resources[0]
        self.assertTrue(mt['subnetId'])
        self.assertTrue(mt['securityGroups'])

    def test_s3files_mount_target_subnet(self):
        session_factory = self.replay_flight_data('test_s3files_mount_target_subnet')
        p = self.load_policy(
            {'name': 's3files-mt-subnet',
             'resource': 'aws.s3files-mount-target',
             'filters': [
                 {'type': 'subnet',
                  'key': 'State',
                  'value': 'available'}]},
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_s3files_mount_target_security_group(self):
        session_factory = self.replay_flight_data(
            'test_s3files_mount_target_security_group')
        p = self.load_policy(
            {'name': 's3files-mt-sg',
             'resource': 'aws.s3files-mount-target',
             'filters': [
                 {'type': 'security-group',
                  'key': 'GroupName',
                  'value': 'default'}]},
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)


class S3FilesAccessPointTest(BaseTest):

    def test_s3files_access_point_query(self):
        session_factory = self.replay_flight_data('test_s3files_access_point_query')
        p = self.load_policy(
            {'name': 's3files-ap-query',
             'resource': 'aws.s3files-access-point'},
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        ap = resources[0]
        self.assertTrue(ap['accessPointArn'].startswith('arn:aws:s3files:'))
        self.assertIn('rootDirectory', ap)
        self.assertIn('fileSystemId', ap)
        self.assertEqual(ap['Tags'], [{'Key': 'Env', 'Value': 'test'}])

    def test_s3files_access_point_tag(self):
        session_factory = self.replay_flight_data('test_s3files_access_point_tag')
        p = self.load_policy(
            {'name': 's3files-ap-tag',
             'resource': 'aws.s3files-access-point',
             'filters': [{'tag:Owner': 'absent'}],
             'actions': [
                 {'type': 'tag', 'key': 'Owner', 'value': 'c7n-test'}]},
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        client = session_factory().client('s3files')
        tags = client.list_tags_for_resource(
            resourceId=resources[0]['accessPointId'])['tags']
        self.assertIn({'key': 'Owner', 'value': 'c7n-test'}, tags)

    def test_s3files_file_system_delete(self):
        # the first DeleteFileSystem call is rejected while the mount
        # target is still being deleted, and the action retries it.
        self.patch(time, 'sleep', lambda delay: None)
        session_factory = self.replay_flight_data('test_s3files_file_system_delete')
        p = self.load_policy(
            {'name': 's3files-delete',
             'resource': 'aws.s3files-file-system',
             'actions': [{'type': 'delete'}]},
            session_factory=session_factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['fileSystemId'], 'fs-02d120d4ae6209b2d')

    def test_s3files_file_system_delete_order_and_force(self):
        p = self.load_policy(
            {'name': 's3files-delete-force',
             'resource': 'aws.s3files-file-system',
             'actions': [{'type': 'delete', 'force': True}]})
        client = mock.MagicMock()
        client.get_paginator.side_effect = lambda op: mock.MagicMock(
            paginate=mock.MagicMock(return_value=[{
                'list_access_points': {'accessPoints': [{'accessPointId': 'fsap-1'}]},
                'list_mount_targets': {'mountTargets': [{'mountTargetId': 'fsmt-1'}]},
            }[op]]))
        session = mock.MagicMock()
        session.client.return_value = client
        with mock.patch('c7n.resources.s3files.local_session', return_value=session):
            p.resource_manager.actions[0].process([{'fileSystemId': 'fs-1'}])
        client.delete_access_point.assert_called_once_with(accessPointId='fsap-1')
        client.delete_mount_target.assert_called_once_with(mountTargetId='fsmt-1')
        client.delete_file_system.assert_called_once_with(
            fileSystemId='fs-1', forceDelete=True)
        names = [c[0] for c in client.method_calls if c[0].startswith('delete_')]
        self.assertEqual(
            names, ['delete_access_point', 'delete_mount_target', 'delete_file_system'])

    def test_s3files_file_system_delete_continues_after_failure(self):
        # A failure on one file system is reported after the others are deleted.
        p = self.load_policy(
            {'name': 's3files-delete-batch',
             'resource': 'aws.s3files-file-system',
             'actions': [{'type': 'delete'}]})
        client = mock.MagicMock()
        client.exceptions.ResourceNotFoundException = type(
            'ResourceNotFoundException', (ClientError,), {})
        client.get_paginator.return_value.paginate.return_value = [{}]
        client.delete_file_system.side_effect = [
            ClientError(
                {'Error': {'Code': 'ValidationException', 'Message': 'pending export'}},
                'DeleteFileSystem'),
            {},
        ]
        session = mock.MagicMock()
        session.client.return_value = client
        with mock.patch('c7n.resources.s3files.local_session', return_value=session):
            with pytest.raises(PolicyExecutionError, match='fs-1'):
                p.resource_manager.actions[0].process(
                    [{'fileSystemId': 'fs-1'}, {'fileSystemId': 'fs-2'}])
        self.assertEqual(
            [c.kwargs['fileSystemId'] for c in client.delete_file_system.call_args_list],
            ['fs-1', 'fs-2'])

    def test_s3files_file_system_delete_already_gone(self):
        # Access points, mount targets and file systems removed by someone else
        # between listing and deleting are skipped without an error.
        p = self.load_policy(
            {'name': 's3files-delete-gone',
             'resource': 'aws.s3files-file-system',
             'actions': [{'type': 'delete'}]})
        client = mock.MagicMock()
        not_found = type('ResourceNotFoundException', (ClientError,), {})
        client.exceptions.ResourceNotFoundException = not_found
        client.get_paginator.side_effect = lambda op: mock.MagicMock(
            paginate=mock.MagicMock(return_value=[{
                'list_access_points': {'accessPoints': [{'accessPointId': 'fsap-1'}]},
                'list_mount_targets': {'mountTargets': [{'mountTargetId': 'fsmt-1'}]},
            }[op]]))
        error = {'Error': {'Code': 'ResourceNotFoundException', 'Message': 'gone'}}
        client.delete_access_point.side_effect = not_found(error, 'DeleteAccessPoint')
        client.delete_mount_target.side_effect = not_found(error, 'DeleteMountTarget')
        client.delete_file_system.side_effect = not_found(error, 'DeleteFileSystem')
        session = mock.MagicMock()
        session.client.return_value = client
        with mock.patch('c7n.resources.s3files.local_session', return_value=session):
            p.resource_manager.actions[0].process([{'fileSystemId': 'fs-1'}])
        client.delete_access_point.assert_called_once_with(accessPointId='fsap-1')
        client.delete_mount_target.assert_called_once_with(mountTargetId='fsmt-1')
        client.delete_file_system.assert_called_once_with(
            fileSystemId='fs-1', forceDelete=False)
