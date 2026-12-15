# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
from botocore.exceptions import ClientError

from c7n.actions import BaseAction
from c7n.exceptions import PolicyExecutionError
from c7n.filters import CrossAccountAccessFilter
from c7n.filters.policystatement import HasStatementFilter
from c7n.filters.vpc import SecurityGroupFilter, SubnetFilter, NetworkLocation
from c7n.manager import resources
from c7n.query import (
    ChildDescribeSource,
    ChildResourceManager,
    DescribeSource,
    QueryResourceManager,
    TypeInfo,
)
from c7n.tags import universal_augment
from c7n.utils import get_retry, local_session, type_schema


class DescribeFileSystem(DescribeSource):

    def augment(self, resources):
        resources = super().augment(resources)
        for r in resources:
            r['Tags'] = [
                {'Key': t['key'], 'Value': t['value']}
                for t in r.pop('tags', [])]
        return resources


@resources.register('s3files-file-system')
class FileSystem(QueryResourceManager):
    """AWS S3 Files - File System

    An S3 Files file system provides file system interface access to
    the data of a backing general purpose S3 bucket.

    https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files.html
    """

    class resource_type(TypeInfo):
        service = 's3files'
        enum_spec = ('list_file_systems', 'fileSystems', None)
        detail_spec = ('get_file_system', 'fileSystemId', 'fileSystemId', None)
        arn = 'fileSystemArn'
        id = 'fileSystemId'
        name = 'name'
        date = 'creationTime'
        cfn_type = 'AWS::S3Files::FileSystem'
        universal_taggable = object()

    source_mapping = {'describe': DescribeFileSystem}


@resources.register('s3files-mount-target')
class MountTarget(ChildResourceManager):
    """AWS S3 Files - Mount Target

    Mount targets are the VPC network interfaces through which an
    S3 Files file system is reachable over NFS.

    :example:

    .. code-block:: yaml

        policies:
          - name: s3files-mount-target-subnet
            resource: aws.s3files-mount-target
            filters:
              - type: subnet
                key: State
                value: available
    """

    class resource_type(TypeInfo):
        service = 's3files'
        parent_spec = ('s3files-file-system', 'fileSystemId', None)
        enum_spec = ('list_mount_targets', 'mountTargets', None)
        detail_spec = ('get_mount_target', 'mountTargetId', 'mountTargetId', None)
        name = id = 'mountTargetId'
        arn = False
        cfn_type = 'AWS::S3Files::MountTarget'


@MountTarget.filter_registry.register('subnet')
class MountTargetSubnetFilter(SubnetFilter):

    RelatedIdsExpression = "subnetId"


@MountTarget.filter_registry.register('security-group')
class MountTargetSecurityGroupFilter(SecurityGroupFilter):

    RelatedIdsExpression = "securityGroups[]"


MountTarget.filter_registry.register('network-location', NetworkLocation)


class DescribeAccessPoint(ChildDescribeSource):

    def augment(self, resources):
        return universal_augment(self.manager, super().augment(resources))


@resources.register('s3files-access-point')
class AccessPoint(ChildResourceManager):
    """AWS S3 Files - Access Point

    S3 Files access points are EFS-style entry points into a file
    system, pinning NFS clients to a POSIX identity and root
    directory. They carry no resource policy and no public access
    configuration; file system access is governed by the file system
    policy (see the ``cross-account`` and ``has-statement``
    filters on ``aws.s3files-file-system``).

    :example:

    .. code-block:: yaml

        policies:
          - name: s3files-access-point-root-user
            resource: aws.s3files-access-point
            filters:
              - type: value
                key: posixUser.uid
                value: 0
    """

    class resource_type(TypeInfo):
        service = 's3files'
        parent_spec = ('s3files-file-system', 'fileSystemId', None)
        enum_spec = ('list_access_points', 'accessPoints', None)
        arn = 'accessPointArn'
        id = 'accessPointId'
        name = 'name'
        cfn_type = 'AWS::S3Files::AccessPoint'
        universal_taggable = object()

    source_mapping = {'describe-child': DescribeAccessPoint}


class FileSystemPolicyMixin:
    """Annotates file systems with their resource policy under c7n:Policy."""

    policy_attribute = 'c7n:Policy'

    def policy_annotate(self, client, resource):
        if self.policy_attribute in resource:
            return resource
        try:
            resp = client.get_file_system_policy(
                fileSystemId=resource['fileSystemId'])
            resource[self.policy_attribute] = resp.get('policy')
        except client.exceptions.ResourceNotFoundException:
            resource[self.policy_attribute] = None
        return resource


@FileSystem.filter_registry.register('cross-account')
class FileSystemCrossAccount(FileSystemPolicyMixin, CrossAccountAccessFilter):
    """Filter file systems whose policy grants access outside of
    allowed accounts or organizations.

    A file system without a policy does not evaluate IAM for NFS
    access at all; combine with ``has-statement`` to require a policy
    to be attached.

    :example:

    .. code-block:: yaml

        policies:
          - name: s3files-cross-account
            resource: aws.s3files-file-system
            filters:
              - type: cross-account
                whitelist_orgids:
                  - o-xxxxxxxxxx
    """
    permissions = ('s3files:GetFileSystemPolicy',)

    def process(self, resources, event=None):
        client = local_session(self.manager.session_factory).client('s3files')
        resources = [self.policy_annotate(client, r) for r in resources]
        return super().process(resources, event)


@FileSystem.filter_registry.register('has-statement')
class FileSystemHasStatement(FileSystemPolicyMixin, HasStatementFilter):
    """Find file systems with matching file system policy statements.

    :example:

    .. code-block:: yaml

        policies:
          - name: s3files-require-secure-transport
            resource: aws.s3files-file-system
            filters:
              - type: has-statement
                statements:
                  - Effect: Deny
                    Condition:
                        Bool:
                            "aws:SecureTransport": "false"
    """
    permissions = ('s3files:GetFileSystemPolicy',)

    def process(self, resources, event=None):
        client = local_session(self.manager.session_factory).client('s3files')
        resources = [self.policy_annotate(client, r) for r in resources]
        return super().process(resources, event)

    def get_std_format_args(self, fs):
        return {
            'file_system_arn': fs['fileSystemArn'],
            'account_id': self.manager.config.account_id,
            'region': self.manager.config.region,
        }


@FileSystem.action_registry.register('delete')
class DeleteFileSystem(BaseAction):
    """Delete S3 Files file systems.

    S3 only deletes a general purpose bucket once no S3 Files file
    system is attached to it, so this action is also what lets the
    ``delete`` action on ``aws.s3`` succeed for those buckets.

    The access points and mount targets of each file system are
    deleted first, as S3 Files requires. Deleting a mount target
    breaks any NFS mounts that use it.

    By default the delete fails for a file system that still has
    changes waiting to be exported to its bucket. Set ``force: true``
    to delete it anyway; those changes are lost.

    :example:

    .. code-block:: yaml

        policies:
          - name: s3files-delete-for-marked-buckets
            resource: aws.s3files-file-system
            filters:
              - type: value
                key: bucket
                op: in
                value:
                  - arn:aws:s3:::my-bucket-to-delete
            actions:
              - type: delete
    """

    schema = type_schema('delete', force={'type': 'boolean'})
    permissions = (
        's3files:ListAccessPoints',
        's3files:DeleteAccessPoint',
        's3files:ListMountTargets',
        's3files:DeleteMountTarget',
        's3files:DeleteFileSystem',
    )

    def process(self, resources):
        client = local_session(self.manager.session_factory).client('s3files')
        # mount targets and access points are deleted asynchronously, and
        # the file system cannot be deleted until they are gone.
        retry = get_retry(('ConflictException',), max_attempts=12)
        force = self.data.get('force', False)
        failed = []
        for r in resources:
            try:
                self.delete_access_points(client, r)
                self.delete_mount_targets(client, r)
                retry(client.delete_file_system,
                      fileSystemId=r['fileSystemId'], forceDelete=force)
            except client.exceptions.ResourceNotFoundException:
                continue
            except ClientError as e:
                # keep going so one file system does not block the rest
                self.log.error(
                    "delete failed for file system %s: %s", r['fileSystemId'], e)
                failed.append(r['fileSystemId'])
        if failed:
            raise PolicyExecutionError(
                "delete failed on %d file system(s): %s" % (len(failed), ", ".join(failed)))

    def delete_access_points(self, client, resource):
        paginator = client.get_paginator('list_access_points')
        for page in paginator.paginate(fileSystemId=resource['fileSystemId']):
            for ap in page.get('accessPoints', ()):
                try:
                    client.delete_access_point(accessPointId=ap['accessPointId'])
                except client.exceptions.ResourceNotFoundException:
                    continue

    def delete_mount_targets(self, client, resource):
        paginator = client.get_paginator('list_mount_targets')
        for page in paginator.paginate(fileSystemId=resource['fileSystemId']):
            for mt in page.get('mountTargets', ()):
                try:
                    client.delete_mount_target(mountTargetId=mt['mountTargetId'])
                except client.exceptions.ResourceNotFoundException:
                    continue
