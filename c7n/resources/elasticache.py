# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
from datetime import datetime
import re

from concurrent.futures import as_completed
from botocore.exceptions import ClientError
from dateutil.tz import tzutc
from dateutil.parser import parse

from c7n.actions import (
    ActionRegistry, BaseAction, ModifyVpcSecurityGroupsAction)
from c7n.exceptions import PolicyValidationError
from c7n.filters import FilterRegistry, AgeFilter, Filter
from c7n.filters.core import ComparableVersion
import c7n.filters.vpc as net_filters
from c7n.filters.kms import KmsRelatedFilter
from c7n.filters.offhours import OffHour, OnHour
from c7n.manager import resources
from c7n.query import QueryResourceManager, TypeInfo, DescribeSource, ConfigSource
from c7n.tags import universal_augment
from c7n.utils import (
    local_session, chunks, snapshot_identifier, type_schema, jmespath_search,
    get_retry, QueryParser)

from .aws import shape_validate

filters = FilterRegistry('elasticache.filters')
actions = ActionRegistry('elasticache.actions')

TTYPE = re.compile('cache.t1')
RESTORE_PREFIX = 'c7n:restore:'


class ElastiCacheQueryParser(QueryParser):

    QuerySchema = {
        'ShowCacheNodeInfo': bool,
        'ShowCacheClustersNotInReplicationGroups': bool,
    }
    type_name = "ElastiCache"
    multi_value = False
    value_key = 'Value'


class DescribeElastiCache(DescribeSource):
    """
    Allows to use query to retrieve more information

    :example

    .. code-block:: yaml

        policies:
          - name: cache-node-with-default-port
            resource: aws.cache-cluster
            query:
              - ShowCacheNodeInfo: true
            filters:
              - type: list-item
                key: CacheNodes
                attrs:
                  - type: value
                    key: Endpoint.Port
                    value: 11211
    """

    def get_query_params(self, query_params):
        query_params = query_params or {}
        queries = ElastiCacheQueryParser.parse(self.manager.data.get('query', []))
        for q in queries:
            query_params.update(q)
        return query_params


@resources.register('cache-cluster')
class ElastiCacheCluster(QueryResourceManager):

    class resource_type(TypeInfo):
        service = 'elasticache'
        arn_type = 'cluster'
        arn_separator = ":"
        enum_spec = ('describe_cache_clusters',
                     'CacheClusters[]', None)
        name = id = 'CacheClusterId'
        filter_name = 'CacheClusterId'
        filter_type = 'scalar'
        date = 'CacheClusterCreateTime'
        dimension = 'CacheClusterId'
        universal_taggable = True
        cfn_type = 'AWS::ElastiCache::CacheCluster'
        permissions_augment = ("elasticache:ListTagsForResource",)

    filter_registry = filters
    action_registry = actions
    permissions = ('elasticache:ListTagsForResource',)
    augment = universal_augment

    source_mapping = {
        'describe': DescribeElastiCache,
        'config': ConfigSource
    }


filters.register('offhour', OffHour)


@filters.register('security-group')
class SecurityGroupFilter(net_filters.SecurityGroupFilter):

    RelatedIdsExpression = "SecurityGroups[].SecurityGroupId"


@filters.register('subnet')
class SubnetFilter(net_filters.SubnetFilter):
    """Filters elasticache clusters based on their associated subnet

    :example:

    .. code-block:: yaml

            policies:
              - name: elasticache-in-subnet-x
                resource: cache-cluster
                filters:
                  - type: subnet
                    key: SubnetId
                    value: subnet-12ab34cd
    """

    RelatedIdsExpression = ""

    def get_related_ids(self, resources):
        group_ids = set()
        for r in resources:
            group_ids.update(
                [s['SubnetIdentifier'] for s in
                 self.groups[r['CacheSubnetGroupName']]['Subnets']])
        return group_ids

    def process(self, resources, event=None):
        self.groups = {
            r['CacheSubnetGroupName']: r for r in
            self.manager.get_resource_manager(
                'cache-subnet-group').resources()}
        return super(SubnetFilter, self).process(resources, event)


@filters.register('vpc')
class VpcFilter(net_filters.VpcFilter):
    """Filters elasticache clusters based on their associated VPCs

    :example:

    .. code-block:: yaml

        policies:
          - name: cache-node-with-default-vpc
            resource: aws.cache-cluster
            filters:
              - type: vpc
                key: IsDefault
                value: false
    """

    RelatedIdsExpression = ""

    def get_related_ids(self, resources):
        return {
            self.groups[res['CacheSubnetGroupName']]['VpcId'] for res in resources
        }

    def process(self, resources, event=None):
        self.groups = {
            r['CacheSubnetGroupName']: r
            for r in self.manager.get_resource_manager('cache-subnet-group').resources()
        }
        return super().process(resources, event)


filters.register('network-location', net_filters.NetworkLocation)


@filters.register('upgrade-available')
class UpgradeAvailable(Filter):
    """Scans for ElastiCache clusters available upgrade versions

    This will check all the ElastiCache clusters on the resources, and return
    a list of viable upgrade options.

    :example:

    .. code-block:: yaml

            policies:
              - name: elasticache-upgrade-available
                resource: cache-cluster
                filters:
                  - type: upgrade-available
                    major: False

    """

    schema = type_schema(
        'upgrade-available',
        major={'type': 'boolean'},
        value={'type': 'boolean'},
    )
    permissions = ('elasticache:DescribeServiceUpdates',)

    def process(self, resources, event=None):
        client = local_session(self.manager.session_factory).client('elasticache')
        # If `major` is `True`, we should include major version upgrades if found.
        check_major = self.data.get('major', False)
        # If `value` is `True`, we should include even matching upgrade versions.
        check_upgrade_extant = self.data.get('value', True)
        results = []

        # Get all available service updates
        paginator = client.get_paginator('describe_service_updates')
        page_iterator = paginator.paginate(
            ServiceUpdateStatus=['available']
        )

        # Build a mapping of available upgrades:
        # {
        #   engine: {
        #     full_version: ComparableVersion,
        #   }
        # }
        available_upgrades = {}

        for page in page_iterator:
            for service_update in page['ServiceUpdates']:
                engine_name = service_update.get('Engine', '').lower()
                engine_version = service_update.get('EngineVersion', '')
                _, version = _parse_engine_version(engine_version)

                if engine_name and version:
                    available_upgrades.setdefault(engine_name, {})
                    # Process the version information once, rather than N-times below.
                    cversion = ComparableVersion(version)
                    available_upgrades[engine_name].setdefault(version, cversion)

        for resource in resources:
            resource_engine = resource.get('Engine', '').lower()
            resource_version = resource.get('EngineVersion', '')
            resource_version_info = ComparableVersion(resource_version)

            # Check if any available upgrades match this resource's engine
            for engine_name, engine_versions in available_upgrades.items():
                if engine_name != resource_engine:
                    continue

                # Check the major version.
                for full_version, upgrade_version in engine_versions.items():
                    if upgrade_version < resource_version_info:
                        # The resource is newer that the upgrade. Skip.
                        continue

                    # The upgrade either matches or is higher. Check the filter
                    # settings if we should include it.
                    if upgrade_version == resource_version_info:
                        if not check_upgrade_extant:
                            continue

                        results.append(resource)

                    # The parsed upgrade version is greater than resource version.
                    # Check the major version, as well as the filter settings, to
                    # see if we should include it.
                    if upgrade_version.version[0] == resource_version_info.version[0]:
                        results.append(resource)
                    elif check_major:
                        # It's a larger major version, but we're supposed to
                        # include it.
                        results.append(resource)

        return results


@actions.register('delete')
class DeleteElastiCacheCluster(BaseAction):
    """Delete an ElastiCache cluster or all members of a replication group.

    Use a filter to limit which clusters are deleted. Set ``copy-restore-info``
    to tag the cluster or replication group with the settings needed to restore
    its final snapshot. This requires a standalone VPC cache or all members of
    a non-sharded replication group. AUTH tokens, Outposts and
    standalone at-rest encryption are unsupported. Tagging failures stop deletion.

    :example:

    .. code-block:: yaml

            policies:
              - name: elasticache-offhours-delete
                resource: aws.cache-cluster
                filters:
                  - type: offhour
                    default_tz: et
                    offhour: 20
                actions:
                  - type: delete
                    copy-restore-info: true

    :example:

    .. code-block:: yaml

            policies:
              - name: elasticache-delete-stale-clusters
                resource: cache-cluster
                filters:
                  - type: value
                    value_type: age
                    key: CacheClusterCreateTime
                    op: ge
                    value: 90
                actions:
                  - type: delete
                    skip-snapshot: false
    """

    schema = type_schema(
        'delete', **{'skip-snapshot': {'type': 'boolean'},
                     'copy-restore-info': {'type': 'boolean'}})
    permissions = ('elasticache:DeleteCacheCluster', 'elasticache:DescribeReplicationGroups',
                   'elasticache:DeleteReplicationGroup')

    def validate(self):
        if self.data.get('skip-snapshot') and self.data.get('copy-restore-info'):
            raise PolicyValidationError("skip-snapshot conflicts with copy-restore-info")
        return self

    def get_permissions(self):
        permissions = self.permissions
        if not self.data.get('skip-snapshot'):
            permissions += ('elasticache:CreateSnapshot',)
        if self.data.get('copy-restore-info'):
            permissions += ('elasticache:AddTagsToResource',)
        return permissions

    def process(self, clusters):
        skip = self.data.get('skip-snapshot', False)
        copy_info = self.data.get('copy-restore-info', False)

        def final_snapshot_name(identifier):
            name = snapshot_identifier('Final', identifier)
            return name.lower() if copy_info else name

        client = local_session(
            self.manager.session_factory).client('elasticache')

        clusters_to_delete = []
        replication_groups_to_delete = set()
        for cluster in clusters:
            if cluster.get('ReplicationGroupId') in self.fetch_global_ds_rpgs():
                self.log.info(
                  f"Skipping {cluster['CacheClusterId']}: associated with a global datastore")
                continue
            if cluster.get('ReplicationGroupId', ''):
                replication_groups_to_delete.add(cluster['ReplicationGroupId'])
            else:
                clusters_to_delete.append(cluster)
        # added if statement to handle differences in parameters if snapshot is skipped
        for cluster in clusters_to_delete:
            params = {'CacheClusterId': cluster['CacheClusterId']}
            if _cluster_eligible_for_snapshot(cluster) and not skip:
                params['FinalSnapshotIdentifier'] = final_snapshot_name(cluster['CacheClusterId'])
                self.log.debug(
                    "Taking final snapshot of %s", cluster['CacheClusterId'])
            else:
                self.log.debug(
                    "Skipping final snapshot of %s", cluster['CacheClusterId'])
            if copy_info and not self.copy_restore_info(
                    client, cluster, params.get('FinalSnapshotIdentifier')):
                continue
            client.delete_cache_cluster(**params)
            self.log.info(
                'Deleted ElastiCache cluster: %s',
                cluster['CacheClusterId'])

        by_id = {c["CacheClusterId"]: c for c in clusters}
        for replication_group in replication_groups_to_delete:
            # NOTE don't delete the group if it's not empty
            rg = client.describe_replication_groups(
                ReplicationGroupId=replication_group)["ReplicationGroups"][0]
            if not all(cluster in by_id for cluster in rg["MemberClusters"]):
                # NOTE mark members for better presentation on notifications
                for c in clusters:
                    if c.get("ReplicationGroupId") == replication_group:
                        c["MemberClusters"] = rg["MemberClusters"]
                self.log.info(f'{replication_group} is not empty: {rg["MemberClusters"]}')
                continue

            params = {'ReplicationGroupId': replication_group,
                      'RetainPrimaryCluster': False}
            if not skip:
                params['FinalSnapshotIdentifier'] = final_snapshot_name(replication_group)
            if copy_info:
                member = by_id[rg['MemberClusters'][0]]
                if not self.copy_restore_info(
                        client, member, params.get('FinalSnapshotIdentifier'), rg):
                    continue
            client.delete_replication_group(**params)

            self.log.info(
                'Deleted ElastiCache replication group: %s',
                replication_group)

    def copy_restore_info(self, client, cluster, snapshot_name, group=None):
        source = group or cluster
        if not snapshot_name or not _cluster_eligible_for_restore(cluster, group):
            self.log.warning("Skipping unsupported cache %s for snapshot restore",
                             cluster['CacheClusterId'])
            return False

        info = {
            'SnapshotName': snapshot_name,
            'SecurityGroupIds': ' '.join(g['SecurityGroupId'] for g in cluster['SecurityGroups']),
            'TransitEncryptionEnabled': source.get('TransitEncryptionEnabled', False),
        }
        for key in ('NetworkType', 'IpDiscovery', 'TransitEncryptionMode'):
            if source.get(key):
                info[key] = source[key]
        if group:
            # A final snapshot may identify only the primary, even for a group.
            info.update(
                ReplicationGroupId=group['ReplicationGroupId'],
                ReplicationGroupDescription=group['Description'],
                MultiAZEnabled=group['MultiAZ'] == 'enabled',
                AutomaticFailoverEnabled=group['AutomaticFailover'] == 'enabled',
                AtRestEncryptionEnabled=group['AtRestEncryptionEnabled'],
                SnapshotRetentionLimit=group['SnapshotRetentionLimit'],
                NumCacheClusters=len(group['MemberClusters']),
                UserGroupIds=' '.join(group.get('UserGroupIds', ())),
                KmsKeyId=group.get('KmsKeyId', ''))
            if group.get('SnapshotWindow'):
                info['SnapshotWindow'] = group['SnapshotWindow']
        else:
            info['CacheClusterId'] = cluster['CacheClusterId']

        self.manager.retry(
            client.add_tags_to_resource, ResourceName=source['ARN'],
            Tags=[{'Key': RESTORE_PREFIX + k, 'Value': str(v)} for k, v in info.items()])
        return True

    def fetch_global_ds_rpgs(self):
        rpgs = self.manager.get_resource_manager('elasticache-group').resources(augment=False)
        global_rpgs = get_global_datastore_association(rpgs)
        return global_rpgs


@actions.register('snapshot')
class SnapshotElastiCacheCluster(BaseAction):
    """Action to snapshot an elasticache cluster

    :example:

    .. code-block:: yaml

            policies:
              - name: elasticache-cluster-snapshot
                resource: cache-cluster
                filters:
                  - type: value
                    key: CacheClusterStatus
                    op: not-in
                    value: ["deleted","deleting","creating"]
                actions:
                  - snapshot
    """

    schema = type_schema('snapshot')
    permissions = ('elasticache:CreateSnapshot',)

    def process(self, clusters):
        set_size = len(clusters)
        clusters = [c for c in clusters if _cluster_eligible_for_snapshot(c)]
        if set_size != len(clusters):
            self.log.info(
                "action:snapshot implicitly filtered from %d to %d clusters for snapshot support",
                set_size, len(clusters))

        with self.executor_factory(max_workers=2) as w:
            futures = []
            client = local_session(self.manager.session_factory).client('elasticache')
            for cluster in clusters:
                futures.append(
                    w.submit(self.process_cluster_snapshot, client, cluster))

            for f in as_completed(futures):
                if f.exception():
                    self.log.error(
                        "Exception creating cache cluster snapshot \n %s",
                        f.exception())
        return clusters

    def process_cluster_snapshot(self, client, cluster):
        client.create_snapshot(
            SnapshotName=snapshot_identifier(
                'Backup',
                cluster['CacheClusterId']),
            CacheClusterId=cluster['CacheClusterId'])


@actions.register('modify-security-groups')
class ElasticacheClusterModifyVpcSecurityGroups(ModifyVpcSecurityGroupsAction):
    """Modify security groups on an Elasticache cluster.

    Looks at the individual clusters and modifies the Replication
    Group's configuration for Security groups so all nodes get
    affected equally

    """
    permissions = ('elasticache:ModifyReplicationGroup',)

    def process(self, clusters):
        replication_group_map = {}
        client = local_session(
            self.manager.session_factory).client('elasticache')
        groups = super(
            ElasticacheClusterModifyVpcSecurityGroups, self).get_groups(
                clusters)
        for idx, c in enumerate(clusters):
            # build map of Replication Groups to Security Groups
            replication_group_map[c['ReplicationGroupId']] = groups[idx]

        for idx, r in enumerate(replication_group_map.keys()):
            client.modify_replication_group(
                ReplicationGroupId=r,
                SecurityGroupIds=replication_group_map[r])


@resources.register('cache-subnet-group')
class ElastiCacheSubnetGroup(QueryResourceManager):

    class resource_type(TypeInfo):
        service = 'elasticache'
        arn_type = 'subnetgroup'
        enum_spec = ('describe_cache_subnet_groups',
                     'CacheSubnetGroups', None)
        name = id = 'CacheSubnetGroupName'
        filter_name = 'CacheSubnetGroupName'
        filter_type = 'scalar'
        cfn_type = 'AWS::ElastiCache::SubnetGroup'


@resources.register('cache-snapshot')
class ElastiCacheSnapshot(QueryResourceManager):

    class resource_type(TypeInfo):
        service = 'elasticache'
        arn_type = 'snapshot'
        arn_separator = ":"
        enum_spec = ('describe_snapshots', 'Snapshots', None)
        name = id = 'SnapshotName'
        filter_name = 'SnapshotName'
        filter_type = 'scalar'
        date = 'StartTime'
        universal_taggable = True

    permissions = ('elasticache:ListTagsForResource',)

    def augment(self, resources):
        return universal_augment(self, resources)


ElastiCacheSnapshot.filter_registry.register('onhour', OnHour)


@ElastiCacheSnapshot.filter_registry.register('age')
class ElastiCacheSnapshotAge(AgeFilter):
    """Filters elasticache snapshots based on their age (in days)

    :example:

    .. code-block:: yaml

            policies:
              - name: elasticache-stale-snapshots
                resource: cache-snapshot
                filters:
                  - type: age
                    days: 30
                    op: ge
    """

    schema = type_schema(
        'age', days={'type': 'number'},
        op={'$ref': '#/definitions/filters_common/comparison_operators'})

    date_attribute = 'dummy'

    @staticmethod
    def get_resource_date(snapshot):
        """ Override superclass method as there is no single snapshot date attribute.
        """
        def to_datetime(v):
            if not isinstance(v, datetime):
                v = parse(v)
            if not v.tzinfo:
                v = v.replace(tzinfo=tzutc())
            return v

        times = [n.get('SnapshotCreateTime') for n in snapshot.get('NodeSnapshots', ())]
        if times and all(times):
            return min(map(to_datetime, times))


def _restore_tags(snapshot):
    return {t['Key'].removeprefix(RESTORE_PREFIX): t['Value']
            for t in snapshot.get('Tags', ()) if t['Key'].startswith(RESTORE_PREFIX)}


@ElastiCacheSnapshot.filter_registry.register('latest')
class LatestSnapshot(Filter):
    """Return the latest snapshot per source, including automatic backups by default."""

    schema = type_schema('latest', automatic={'type': 'boolean'})
    permissions = ('elasticache:DescribeSnapshots',)

    def process(self, resources, event=None):
        if not self.data.get('automatic', True):
            resources = [s for s in resources if s['SnapshotSource'] == 'manual']

        latest = {}
        untagged = {}
        # An undated snapshot may still be creating. It blocks older backups.
        pending = datetime.max.replace(tzinfo=tzutc())
        for s in resources:
            tags = _restore_tags(s)
            cluster = s.get('CacheClusterId')
            group = s.get('ReplicationGroupId') or tags.get('ReplicationGroupId')
            key = ('group', group) if group else ('cluster', cluster)
            date = ElastiCacheSnapshotAge.get_resource_date(s) or pending
            if key not in latest or date > latest[key][0]:
                latest[key] = (date, s)
            if not group and cluster and not tags.get('CacheClusterId'):
                untagged[cluster] = max(date, untagged.get(cluster, date))

        # Only compare a group's latest snapshot with backups of that same primary.
        results = []
        for key, (date, s) in latest.items():
            missing = untagged.get(s.get('CacheClusterId'))
            if key[0] == 'group' and missing and missing >= date:
                continue
            if date != pending:
                results.append(s)
        return results


@ElastiCacheSnapshot.action_registry.register('restore')
class RestoreSnapshot(BaseAction):
    """Restore an ElastiCache cluster or replication group from a final snapshot.

    Delete the cache with ``copy-restore-info`` enabled to save restore settings
    as tags. Use ``latest`` with ``automatic: false`` before schedule or tag
    filters so they cannot hide newer backups. Use ``restore_options`` to
    override create parameters except ``SnapshotName``.
    Log delivery is not restored automatically. Configure it via ``restore_options``.

    :example:

    .. code-block:: yaml

            policies:
              - name: elasticache-onhours-restore
                resource: aws.cache-snapshot
                filters:
                  - type: latest
                    automatic: false
                  - type: onhour
                    default_tz: et
                    onhour: 7
                actions:
                  - restore
    """

    schema = type_schema('restore', restore_options={'type': 'object'})
    permissions = ('elasticache:CreateCacheCluster', 'elasticache:CreateReplicationGroup',
                   'elasticache:AddTagsToResource')
    restore_keys = {'SecurityGroupIds', 'TransitEncryptionEnabled'}
    group_keys = {
        'ReplicationGroupId', 'ReplicationGroupDescription', 'NumCacheClusters',
        'MultiAZEnabled', 'AutomaticFailoverEnabled', 'AtRestEncryptionEnabled',
        'SnapshotRetentionLimit', 'KmsKeyId', 'UserGroupIds'}
    snapshot_keys = (
        'SnapshotName', 'Engine', 'EngineVersion', 'CacheNodeType', 'Port',
        'CacheParameterGroupName', 'CacheSubnetGroupName', 'PreferredMaintenanceWindow',
        'AutoMinorVersionUpgrade', 'SnapshotRetentionLimit', 'SnapshotWindow')

    def validate(self):
        if not any(isinstance(f, LatestSnapshot) for f in self.manager.filters):
            raise PolicyValidationError("cache-snapshot restore requires a top-level latest filter")
        if 'SnapshotName' in self.data.get('restore_options', {}):
            raise PolicyValidationError("restore_options cannot override SnapshotName")
        return self

    def process(self, resources):
        client = local_session(self.manager.session_factory).client('elasticache')
        error = None
        for s in resources:
            if s['SnapshotStatus'] != 'available' or s['SnapshotSource'] != 'manual':
                continue
            tags = _restore_tags(s)
            if tags.get('SnapshotName') != s['SnapshotName']:
                continue
            group = s.get('ReplicationGroupId')
            if group and group != tags.get('ReplicationGroupId'):
                self.log.warning("Restore group mismatch on snapshot %s", s['SnapshotName'])
                continue
            keys = self.group_keys if 'ReplicationGroupId' in tags else {'CacheClusterId'}
            if not set(tags).issuperset(self.restore_keys | keys):
                self.log.warning("Missing restore tags on snapshot %s", s['SnapshotName'])
                continue
            try:
                params = self.get_restore_params(s, tags)
            except (KeyError, ValueError):
                self.log.warning("Invalid restore tags on snapshot %s", s['SnapshotName'])
                continue
            params.update(self.data.get('restore_options', {}))
            try:
                if 'ReplicationGroupId' in tags:
                    self.manager.retry(client.create_replication_group, **params,
                                       ignore_err_codes=('ReplicationGroupAlreadyExists',))
                else:
                    self.manager.retry(client.create_cache_cluster, **params,
                                       ignore_err_codes=('CacheClusterAlreadyExists',))
            except ClientError as e:
                error = e
                self.log.warning("Error restoring cache from snapshot %s: %s",
                                 s['SnapshotName'], e)
        if error:
            raise error

    def get_restore_params(self, snapshot, tags):
        params = {k: snapshot[k] for k in self.snapshot_keys if k in snapshot}
        params['Tags'] = [t for t in snapshot['Tags']
                          if not t['Key'].startswith((RESTORE_PREFIX, 'aws:'))]
        params['SecurityGroupIds'] = tags['SecurityGroupIds'].split()
        if snapshot.get('TopicArn'):
            params['NotificationTopicArn'] = snapshot['TopicArn']
        params.update({k: tags[k] for k in ('NetworkType', 'IpDiscovery') if k in tags})
        boolean = {'True': True, 'False': False}
        params['TransitEncryptionEnabled'] = boolean[tags['TransitEncryptionEnabled']]
        if 'ReplicationGroupId' not in tags:
            params.update(CacheClusterId=tags['CacheClusterId'], NumCacheNodes=1)
            if snapshot.get('PreferredAvailabilityZone'):
                params['PreferredAvailabilityZone'] = snapshot['PreferredAvailabilityZone']
            return params

        params.update(
            ReplicationGroupId=tags['ReplicationGroupId'],
            ReplicationGroupDescription=tags['ReplicationGroupDescription'],
            SnapshotRetentionLimit=int(tags['SnapshotRetentionLimit']),
            NumCacheClusters=int(tags['NumCacheClusters']))
        for key in ('MultiAZEnabled', 'AutomaticFailoverEnabled', 'AtRestEncryptionEnabled'):
            params[key] = boolean[tags[key]]
        for key in ('SnapshotWindow', 'KmsKeyId', 'TransitEncryptionMode'):
            if tags.get(key):
                params[key] = tags[key]
        if tags['UserGroupIds']:
            params['UserGroupIds'] = tags['UserGroupIds'].split()
        if snapshot.get('DataTiering') == 'enabled':
            params['DataTieringEnabled'] = True
        return params


@ElastiCacheSnapshot.action_registry.register('delete')
class DeleteElastiCacheSnapshot(BaseAction):
    """Action to delete elasticache snapshots

    To prevent unwanted deletion of elasticache snapshots, it is recommended to
    apply a filter

    :example:

    .. code-block:: yaml

            policies:
              - name: delete-elasticache-stale-snapshots
                resource: cache-snapshot
                filters:
                  - type: age
                    days: 30
                    op: ge
                actions:
                  - delete
    """

    schema = type_schema('delete')
    permissions = ('elasticache:DeleteSnapshot',)

    def process(self, snapshots):
        self.log.info("Deleting %d ElastiCache snapshots", len(snapshots))
        with self.executor_factory(max_workers=3) as w:
            futures = []
            client = local_session(self.manager.session_factory).client('elasticache')
            for snapshot_set in chunks(reversed(snapshots), size=50):
                futures.append(
                    w.submit(self.process_snapshot_set, client, snapshot_set))
                for f in as_completed(futures):
                    if f.exception():
                        self.log.error(
                            "Exception deleting snapshot set \n %s",
                            f.exception())
        return snapshots

    def process_snapshot_set(self, client, snapshots_set):
        for s in snapshots_set:
            client.delete_snapshot(SnapshotName=s['SnapshotName'])


@ElastiCacheSnapshot.action_registry.register('copy-cluster-tags')
class CopyClusterTags(BaseAction):
    """
    Copy specified tags from Elasticache cluster to Snapshot
    :example:

    .. code-block:: yaml

            - name: elasticache-test
              resource: cache-snapshot
              filters:
                 - type: value
                   key: SnapshotName
                   op: in
                   value:
                    - test-tags-backup
              actions:
                - type: copy-cluster-tags
                  tags:
                    - tag1
                    - tag2
    """

    schema = type_schema(
        'copy-cluster-tags',
        tags={'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
        required=('tags',))

    def get_permissions(self):
        perms = self.manager.get_resource_manager('cache-cluster').get_permissions()
        perms.append('elasticache:AddTagsToResource')
        return perms

    def process(self, snapshots):
        client = local_session(self.manager.session_factory).client('elasticache')
        clusters = {r['CacheClusterId']: r for r in
                    self.manager.get_resource_manager('cache-cluster').resources()}
        copyable_tags = self.data.get('tags')

        for s in snapshots:
            # For replicated/sharded clusters it is possible for each
            # shard to have separate tags, we go ahead and tag the
            # snap with the union of tags with overlaps getting the
            # last value (arbitrary if mismatched).
            if 'CacheClusterId' not in s:
                cluster_ids = [ns['CacheClusterId'] for ns in s['NodeSnapshots']]
            else:
                cluster_ids = [s['CacheClusterId']]

            copy_tags = {}
            for cid in sorted(cluster_ids):
                if cid not in clusters:
                    continue

                cluster_tags = {t['Key']: t['Value'] for t in clusters[cid]['Tags']}
                snap_tags = {t['Key']: t['Value'] for t in s.get('Tags', ())}

                for k, v in cluster_tags.items():
                    if copyable_tags and k not in copyable_tags:
                        continue
                    if k.startswith('aws:'):
                        continue
                    if snap_tags.get(k, '') == v:
                        continue
                    copy_tags[k] = v

            if not copy_tags:
                continue

            if len(set(copy_tags).union(set(snap_tags))) > 50:
                self.log.error(
                    "Cant copy tags, max tag limit hit on snapshot:%s",
                    s['SnapshotName'])
                continue

            arn = self.manager.generate_arn(s['SnapshotName'])
            self.manager.retry(
                client.add_tags_to_resource,
                ResourceName=arn,
                Tags=[{'Key': k, 'Value': v} for k, v in copy_tags.items()])


def _parse_engine_version(engine_version):
    """Parse EngineVersion string into (engine_name, version) tuple

    Example inputs:
    - "redis-7.0" -> ("redis", "7.0")
    - "memcached-1.6.12" -> ("memcached", "1.6.12")
    - "valkey-7.2" -> ("valkey", "7.2")
    """
    if not engine_version or '-' not in engine_version:
        return None, None

    # Handle the strange `and onwards` verbiage.
    engine_version = engine_version.replace('and onwards', '').strip()

    parts = engine_version.split('-', 1)
    return parts[0].lower(), parts[1]


def _cluster_eligible_for_snapshot(cluster):
    # added regex search to filter unsupported cachenode types
    return (
        cluster['Engine'] != 'memcached' and not
        TTYPE.match(cluster['CacheNodeType'])
    )


def _cluster_eligible_for_restore(cluster, group):
    if not _cluster_eligible_for_snapshot(cluster) or cluster['CacheClusterStatus'] != 'available':
        return False
    if not cluster.get('SecurityGroups') or cluster.get('PreferredOutpostArn'):
        return False
    source = group or cluster
    if source.get('AuthTokenEnabled'):
        return False
    if not group:
        return not cluster.get('AtRestEncryptionEnabled')
    return (group['Status'] == 'available' and not group.get('ClusterEnabled', True)
            and group.get('ClusterMode') != 'compatible'
            and not group.get('MemberClustersOutpostArns'))


@resources.register('elasticache-group')
class ElastiCacheReplicationGroup(QueryResourceManager):

    class resource_type(TypeInfo):
        service = "elasticache"
        enum_spec = ('describe_replication_groups',
                     'ReplicationGroups[]', None)
        arn_type = 'replicationgroup'
        id = name = dimension = 'ReplicationGroupId'
        cfn_type = 'AWS::ElastiCache::ReplicationGroup'
        arn_separator = ":"
        universal_taggable = object()

    augment = universal_augment
    permissions = ('elasticache:DescribeReplicationGroups',)


@ElastiCacheReplicationGroup.filter_registry.register('kms-key')
class KmsFilter(KmsRelatedFilter):

    RelatedIdsExpression = 'KmsKeyId'


def get_global_datastore_association(resources):
    global_ds_rpgs = set()
    for r in resources:
        global_ds_association = jmespath_search(
            'GlobalReplicationGroupInfo.GlobalReplicationGroupId', r)
        if global_ds_association:
            global_ds_rpgs.add(r['ReplicationGroupId'])
    return global_ds_rpgs


@ElastiCacheReplicationGroup.action_registry.register('delete')
class DeleteReplicationGroup(BaseAction):
    """Action to delete a cache replication group

    :example:

    .. code-block:: yaml

            policies:
              - name: elasticache-delete-replication-group
                resource: aws.elasticache-group
                filters:
                  - type: value
                    key: AtRestEncryptionEnabled
                    value: False
                actions:
                  - type: delete
                    snapshot: False

    """
    schema = type_schema(
        'delete', **{'snapshot': {'type': 'boolean'}})

    valid_origin_states = ('available',)
    permissions = ('elasticache:DeleteReplicationGroup',)

    def process(self, resources):
        resources = self.filter_resources(resources, 'Status', self.valid_origin_states)
        client = local_session(self.manager.session_factory).client('elasticache')
        global_datastore_association_map = get_global_datastore_association(resources)
        for r in resources:
            if r['ReplicationGroupId'] in global_datastore_association_map:
                self.log.info(
                  f"Skipping {r['ReplicationGroupId']}: associated with a global datastore")
                continue
            params = {'ReplicationGroupId': r['ReplicationGroupId']}
            if self.data.get('snapshot', False):
                params.update({'FinalSnapshotIdentifier': r['ReplicationGroupId'] + '-snapshot'})
            self.manager.retry(client.delete_replication_group, **params, ignore_err_codes=(
                'ReplicationGroupNotFoundFault',))


@resources.register('elasticache-user')
class ElastiCacheUser(QueryResourceManager):

    class resource_type(TypeInfo):
        service = 'elasticache'
        enum_spec = ('describe_users', 'Users[]', None)
        arn_separator = ":"
        arn_type = 'user'
        arn = 'ARN'
        id = 'UserId'
        name = 'UserName'
        cfn_type = 'AWS::ElastiCache::User'
        universal_taggable = object()

    augment = universal_augment
    permissions = ('elasticache:DescribeUsers',)


@ElastiCacheUser.action_registry.register('delete')
class DeleteUser(BaseAction):
    """Action to delete a cache user

    :example:

    .. code-block:: yaml

            policies:
              - name: elasticache-delete-user
                resource: aws.elasticache-user
                filters:
                  - type: value
                    key: Authentication.Type
                    value: no-password
                actions:
                  - delete

    """
    schema = type_schema('delete')

    permissions = ('elasticache:DeleteUser',)

    def process(self, resources):
        client = local_session(self.manager.session_factory).client('elasticache')
        retry = get_retry(('ThrottlingException', 'InvalidUserStateFault'))
        for r in resources:
            retry(client.delete_user, UserId=r['UserId'], ignore_err_codes=('UserNotFoundFault',))


@ElastiCacheUser.action_registry.register('modify')
class ModifyUser(BaseAction):
    """Action to modify a cache user

    :example:

    .. code-block:: yaml

            policies:
              - name: elasticache-modify-user
                resource: aws.elasticache-user
                filters:
                  - type: value
                    key: Authentication.Type
                    value: no-password
                actions:
                  - type: modify
                    attributes:
                      AuthenticationMode:
                        Type: password
                        Passwords:
                          - "password"
    """

    permissions = ('elasticache:ModifyUser',)
    schema = type_schema(
        'modify',
        attributes={'type:': 'object'},
        required=('attributes',))
    shape = 'ModifyUserMessage'

    def validate(self):
        req = dict(self.data["attributes"])
        req["UserId"] = "validate"
        return shape_validate(
            req, self.shape, self.manager.resource_type.service
        )

    def process(self, resources):
        client = local_session(self.manager.session_factory).client('elasticache')
        retry = get_retry(('ThrottlingException', 'InvalidUserStateFault'))
        for r in resources:
            retry(client.modify_user, UserId=r['UserId'], **self.data["attributes"],
                ignore_err_codes=('UserNotFoundFault',))


@resources.register('elasticache-reserved')
class ReservedCacheNodes(QueryResourceManager):
    """Lists all the reserved cache nodes

    :example:

    .. code-block:: yaml

        policies:
          - name: reserved-cache-nodes-expiring
            resource: aws.elasticache-reserved
            filters:
              - type: value
                key: State
                value: active

    """

    class resource_type(TypeInfo):
        service = 'elasticache'
        name = id = 'ReservedCacheNodeId'
        date = 'StartTime'
        enum_spec = (
            'describe_reserved_cache_nodes',
            'ReservedCacheNodes',
            None,
        )
        filter_name = 'ReservedCacheNodeId'
        filter_type = 'scalar'
        arn_type = "reserved-instance"
        permissions_enum = ('elasticache:DescribeReservedCacheNodes',)
