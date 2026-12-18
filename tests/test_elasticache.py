# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import datetime
from unittest.mock import Mock

from botocore.exceptions import ClientError

from c7n.exceptions import PolicyValidationError
from c7n.resources import elasticache
from c7n.resources.aws import shape_validate
from c7n.resources.elasticache import _cluster_eligible_for_snapshot, _parse_engine_version
from c7n.testing import mock_datetime_now

from .common import BaseTest


class TestElastiCacheCluster(BaseTest):

    def test_eligibility_snapshot(self):
        # so black box testing, due to use of private interface.

        self.assertTrue(
            _cluster_eligible_for_snapshot(
                {'Engine': 'redis', 'CacheNodeType': 'cache.t2.medium'}))
        self.assertFalse(
            _cluster_eligible_for_snapshot(
                {'Engine': 'redis', 'CacheNodeType': 'cache.t1.medium'}))
        self.assertFalse(
            _cluster_eligible_for_snapshot(
                {'Engine': 'memcached', 'CacheNodeType': 'cache.t2.medium'}))

    def test_parse_engine_version(self):
        # Test the version parsing function
        self.assertEqual(_parse_engine_version("redis-7.0"), ("redis", "7.0"))
        self.assertEqual(_parse_engine_version("memcached-1.6.12"), ("memcached", "1.6.12"))
        self.assertEqual(_parse_engine_version("valkey-7.2"), ("valkey", "7.2"))

        # Test edge cases
        self.assertEqual(_parse_engine_version(""), (None, None))
        self.assertEqual(_parse_engine_version("invalid"), (None, None))
        self.assertEqual(_parse_engine_version("redis"), (None, None))
        self.assertEqual(_parse_engine_version(None), (None, None))
        self.assertEqual(_parse_engine_version("redis-7.0 and onwards"), ("redis", "7.0"))

    def test_elasticache_security_group(self):
        session_factory = self.replay_flight_data("test_elasticache_security_group")
        p = self.load_policy(
            {
                "name": "elasticache-cluster-simple",
                "resource": "cache-cluster",
                "filters": [
                    {"type": "security-group", "key": "GroupName", "value": "default"}
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)
        self.assertEqual(
            sorted([r["CacheClusterId"] for r in resources]),
            ["myec-001", "myec-002", "myec-003"],
        )

    def test_elasticache_subnet_filter(self):
        session_factory = self.replay_flight_data(
            "test_elasticache_subnet_group_filter"
        )
        p = self.load_policy(
            {
                "name": "elasticache-cluster-simple",
                "resource": "cache-cluster",
                "filters": [
                    {"type": "subnet", "key": "MapPublicIpOnLaunch", "value": False}
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)
        self.assertEqual(
            sorted([r["CacheClusterId"] for r in resources]),
            ["myec-001", "myec-002", "myec-003"],
        )

    def test_elasticache_vpc_filter(self):
        session_factory = self.replay_flight_data(
            "test_elasticache_vpc_filter"
        )
        p = self.load_policy(
            {
                "name": "elasticache-cluster-vpc",
                "resource": "aws.cache-cluster",
                "filters": [
                    {"type": "vpc", "key": "IsDefault", "value": True}
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['c7n:matched-vpcs'], ['vpc-f1516b97'])

    def test_elasticache_cluster_simple(self):
        session_factory = self.replay_flight_data("test_elasticache_cluster_simple")
        p = self.load_policy(
            {"name": "elasticache-cluster-simple", "resource": "cache-cluster"},
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)

    def test_elasticache_cluster_simple_filter(self):
        session_factory = self.replay_flight_data("test_elasticache_cluster_simple")
        p = self.load_policy(
            {
                "name": "elasticache-cluster-simple-filter",
                "resource": "cache-cluster",
                "filters": [{"type": "value", "key": "Engine", "value": "redis"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)

    def test_elasticache_upgrade_available_filter(self):
        session_factory = self.replay_flight_data("test_elasticache_upgrade_available")
        p = self.load_policy(
            {
                "name": "elasticache-upgrade-available-filter",
                "resource": "cache-cluster",
                "filters": [
                    {
                        "type": "upgrade-available",
                        # Do NOT include major releases.
                        "major": False,
                        # Do NOT include matching minor releases.
                        "value": False,
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        # Of the three resources, only one should come back here.
        # One resource should be excluded, due to being behind in major versions.
        # One resource should be excluded, due to being the latest release.
        self.assertEqual(len(resources), 1)

    def test_elasticache_upgrade_available_filter_include_major(self):
        session_factory = self.replay_flight_data("test_elasticache_upgrade_available")
        p = self.load_policy(
            {
                "name": "elasticache-upgrade-available-filter",
                "resource": "cache-cluster",
                "filters": [
                    {
                        "type": "upgrade-available",
                        "major": True,
                        # Do NOT include matching minor releases.
                        "value": False,
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)

    def test_elasticache_upgrade_available_filter_none(self):
        session_factory = self.replay_flight_data(
            "test_elasticache_upgrade_available_none"
        )
        p = self.load_policy(
            {
                "name": "elasticache-upgrade-available-filter",
                "resource": "cache-cluster",
                "filters": [
                    {
                        "type": "upgrade-available",
                        "major": False,
                        # Don't include extant either.
                        "value": False,
                    }
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 0)

    def test_elasticache_sharded_snapshot_copy_tags(self):
        factory = self.replay_flight_data("test_elasticache_sharded_copy_cluster_tags")
        client = factory().client("elasticache")
        snap_tags = {
            t["Key"]: t["Value"]
            for t in client.list_tags_for_resource(
                ResourceName="arn:aws:elasticache:us-east-2:644160558196:snapshot:zero-bytes"
            )[
                "TagList"
            ]
        }
        self.assertEqual(snap_tags, {"App": "MegaCache"})
        p = self.load_policy(
            {
                "name": "test-copy-cluster-tags",
                "resource": "cache-snapshot",
                "actions": [
                    {
                        "type": "copy-cluster-tags",
                        "tags": ["App", "Env", "Zone", "Color"],
                    }
                ],
            },
            config=dict(region="us-east-2"),
            session_factory=factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["SnapshotName"], "zero-bytes")
        arn = p.resource_manager.get_arns(resources)[0]
        snap_tags = {
            t["Key"]: t["Value"]
            for t in client.list_tags_for_resource(ResourceName=arn)["TagList"]
        }
        self.assertEqual(
            snap_tags, {"App": "MegaCache", "Color": "Blue", "Env": "Dev", "Zone": "12"}
        )

    def test_elasticache_snapshot_copy_cluster_tags(self):
        session_factory = self.replay_flight_data("test_elasticache_copy_cluster_tags")
        client = session_factory().client("elasticache")
        results = client.list_tags_for_resource(
            ResourceName="arn:aws:elasticache:us-east-1:644160558196:snapshot:myec-backup"
        )[
            "TagList"
        ]
        tags = {t["Key"]: t["Value"] for t in results}
        self.assertEqual(tags, {})

        policy = self.load_policy(
            {
                "name": "test-copy-cluster-tags",
                "resource": "cache-snapshot",
                "actions": [{"type": "copy-cluster-tags", "tags": ["tagkey"]}],
            },
            config=dict(region="us-east-1"),
            session_factory=session_factory,
        )

        resources = policy.run()
        arn = policy.resource_manager.generate_arn(resources[0]["SnapshotName"])
        results = client.list_tags_for_resource(ResourceName=arn)["TagList"]
        tags = {t["Key"]: t["Value"] for t in results}
        self.assertEqual(tags["tagkey"], "tagval")

    def test_elasticache_cluster_available(self):
        session_factory = self.replay_flight_data("test_elasticache_cluster_available")
        p = self.load_policy(
            {
                "name": "elasticache-cluster-available",
                "resource": "cache-cluster",
                "filters": [
                    {"type": "value", "key": "CacheClusterStatus", "value": "available"}
                ],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)
        self.assertEqual(resources[0]["CacheClusterStatus"], "available")

    def test_elasticache_cluster_mark(self):
        session_factory = self.replay_flight_data("test_elasticache_cluster_mark")
        client = session_factory().client("elasticache")
        p = self.load_policy(
            {
                "name": "elasticache-cluster-mark",
                "resource": "cache-cluster",
                "filters": [{"type": "value", "key": "Engine", "value": "redis"}],
                "actions": [{"type": "mark-for-op", "days": 30, "op": "delete"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)
        arn = p.resource_manager.generate_arn(resources[0]["CacheClusterId"])
        tags = client.list_tags_for_resource(ResourceName=arn)
        tag_map = {t["Key"]: t["Value"] for t in tags["TagList"]}
        self.assertTrue("maid_status" in tag_map)

    def test_elasticache_cluster_unmark(self):
        session_factory = self.replay_flight_data("test_elasticache_cluster_unmark")
        client = session_factory().client("elasticache")

        p = self.load_policy(
            {
                "name": "elasticache-cluster-unmark",
                "resource": "cache-cluster",
                "filters": [{"type": "value", "key": "Engine", "value": "redis"}],
                "actions": [{"type": "unmark"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        arn = p.resource_manager.generate_arn(resources[0]["CacheClusterId"])
        self.assertEqual(len(resources), 3)
        tags = client.list_tags_for_resource(ResourceName=arn)
        self.assertFalse("maid_status" in tags)

    def test_delete_snapshot_permissions(self):
        for options, snapshot, tagging in (
                ({}, True, False),
                ({'copy-restore-info': True}, True, True),
                ({'skip-snapshot': True}, False, False)):
            with self.subTest(options=options):
                policy = self.load_policy({
                    'name': 'cache-delete', 'resource': 'cache-cluster',
                    'actions': [{'type': 'delete', **options}]})
                permissions = policy.get_permissions()
                self.assertEqual('elasticache:CreateSnapshot' in permissions, snapshot)
                self.assertEqual('elasticache:AddTagsToResource' in permissions, tagging)

    def test_elasticache_cluster_delete(self):
        session_factory = self.replay_flight_data("test_elasticache_cluster_delete")
        log_output = self.capture_logging('custodian.actions')
        p = self.load_policy(
            {
                "name": "elasticache-cluster-delete",
                "resource": "cache-cluster",
                "filters": [{"type": "value", "key": "Engine", "value": "redis"}],
                "actions": [{"type": "delete"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)
        assert "Deleted ElastiCache replication group: myec" in log_output.getvalue()

    def test_elasticache_cluster_skip_delete_if_not_empty(self):
        session_factory = self.replay_flight_data("test_elasticache_cluster_skip_delete")
        log_output = self.capture_logging('custodian.actions')
        p = self.load_policy(
            {
                "name": "elasticache-cluster-skip-delete",
                "resource": "cache-cluster",
                "filters": [{"type": "value", "key": "CacheClusterId", "value": "myec-001"}],
                "actions": [{"type": "delete"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        assert "Deleted ElastiCache replication group: myec" not in log_output.getvalue()
        assert "myec is not empty" in log_output.getvalue()

    def test_elasticache_cluster_snapshot(self):
        session_factory = self.replay_flight_data("test_elasticache_cluster_snapshot")
        p = self.load_policy(
            {
                "name": "elasticache-cluster-snapshot",
                "resource": "cache-cluster",
                "actions": [{"type": "snapshot"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 3)

    def test_elasticache_global_ds_cluster_delete(self):
        session_factory = self.replay_flight_data("test_elasticache_global_ds_cluster_delete")
        log_output = self.capture_logging('custodian.actions')
        p = self.load_policy(
            {
                "name": "elasticache-cluster-delete",
                "resource": "cache-cluster",
                "filters": [{
                    "type": "value",
                    "key": "CacheParameterGroup.CacheParameterGroupName",
                    "value": "global-datastore",
                    "op": "contains"}],
                "actions": [{"type": "delete"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['CacheClusterId'], 'c7n-test-global-001')
        assert "Skipping c7n-test-global-001" in log_output.getvalue()


class TestElastiCacheSubnetGroup(BaseTest):

    def test_elasticache_subnet_group(self):
        session_factory = self.replay_flight_data("test_elasticache_subnet_group")
        p = self.load_policy(
            {"name": "elasticache-subnet-group", "resource": "cache-subnet-group"},
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)


class TestElastiCacheRestore(BaseTest):

    def setUp(self):
        super().setUp()
        self.client = Mock()
        session = Mock()
        session.client.return_value = self.client
        self.patch(elasticache, 'local_session', lambda factory: session)
        self.cluster = {
            'CacheClusterId': 'myec-001', 'CacheClusterStatus': 'available',
            'Engine': 'redis', 'CacheNodeType': 'cache.t3.small',
            'SecurityGroups': [{'SecurityGroupId': 'sg-123'}],
            'ARN': 'arn:aws:elasticache:us-east-1:123456789012:cluster:myec-001'}
        self.delete = self.load_policy({
            'name': 'elasticache-offhours-delete', 'resource': 'cache-cluster',
            'filters': [{'type': 'offhour', 'offhour': 20, 'default_tz': 'et'}],
            'actions': [{'type': 'delete', 'copy-restore-info': True}]},
            validate=True).resource_manager.actions[0]
        self.patch(self.delete, 'fetch_global_ds_rpgs', lambda: set())
        self.restore = self.load_policy({
            'name': 'elasticache-onhours-restore', 'resource': 'cache-snapshot',
            'filters': [{'type': 'latest', 'automatic': False},
                        {'type': 'onhour', 'onhour': 7, 'default_tz': 'et'}],
            'actions': [{'type': 'restore', 'restore_options': {
                'CacheNodeType': 'cache.t3.small'}}]}, validate=True).resource_manager.actions[0]

    def final_snapshot(self, delete):
        factory = self.replay_flight_data('test_elasticache_snapshot')
        snapshots = factory().client('elasticache').describe_snapshots()['Snapshots']
        snapshot = next(s for s in snapshots if s['SnapshotName'].startswith('final-'))
        # The recorded Redis 3.2.4 snapshot predates TLS and RBAC support.
        snapshot.update(EngineVersion='7.1', CacheParameterGroupName='default.redis7')
        snapshot['SnapshotName'] = delete.call_args.kwargs['FinalSnapshotIdentifier']
        snapshot['Tags'] = self.client.add_tags_to_resource.call_args.kwargs['Tags'] + [
            {'Key': 'maid_offhours', 'Value': 'on'}, {'Key': 'aws:reserved', 'Value': 'v'}]
        return snapshot

    def test_standalone(self):
        self.cluster['Tags'] = [{'Key': 'maid_offhours', 'Value': 'on'}]
        with mock_datetime_now(datetime.datetime(2025, 1, 6, 20), datetime):
            self.delete.process(self.delete.manager.filter_resources([self.cluster]))
        snapshot = self.final_snapshot(self.client.delete_cache_cluster)
        with mock_datetime_now(datetime.datetime(2025, 1, 7, 7), datetime):
            self.restore.process(self.restore.manager.filter_resources([snapshot]))
        params = self.client.create_cache_cluster.call_args.kwargs
        shape_validate(params, 'CreateCacheClusterMessage', 'elasticache')
        self.assertEqual(params['CacheClusterId'], 'myec-001')
        self.assertEqual(params['SnapshotName'], snapshot['SnapshotName'])
        self.assertEqual(params['CacheNodeType'], 'cache.t3.small')
        self.assertEqual(params['CacheSubnetGroupName'], 'msg')
        self.assertEqual(params['SecurityGroupIds'], ['sg-123'])
        self.assertEqual(params['Tags'], [{'Key': 'maid_offhours', 'Value': 'on'}])
        self.client.create_replication_group.assert_not_called()
        self.client.create_cache_cluster.side_effect = ClientError(
            {'Error': {'Code': 'CacheClusterAlreadyExists'}}, 'CreateCacheCluster')
        self.restore.process([snapshot])

    def group_snapshot(self):
        factory = self.replay_flight_data('test_elasticache_cluster_delete')
        client = factory().client('elasticache')
        group = client.describe_replication_groups()['ReplicationGroups'][0]
        group.update(ClusterEnabled=False, TransitEncryptionEnabled=True,
                     TransitEncryptionMode='required', UserGroupIds=['users'])
        self.client.describe_replication_groups.return_value = {'ReplicationGroups': [group]}
        clusters = client.describe_cache_clusters()['CacheClusters']
        self.delete.process(clusters)
        self.client.add_tags_to_resource.assert_called_once()
        self.assertEqual(self.client.add_tags_to_resource.call_args.kwargs['ResourceName'],
                         group['ARN'])
        self.client.delete_replication_group.assert_called_once()
        return self.final_snapshot(self.client.delete_replication_group)

    def test_replication_group(self):
        snapshot = self.group_snapshot()
        tags = {t['Key']: t['Value'] for t in snapshot['Tags']}
        self.assertEqual(tags['c7n:restore:NumCacheClusters'], '3')
        self.assertNotIn('c7n:restore:MemberClusters', tags)
        self.restore.process([snapshot])
        params = self.client.create_replication_group.call_args.kwargs
        shape_validate(params, 'CreateReplicationGroupMessage', 'elasticache')
        self.assertEqual(params['EngineVersion'], '7.1')
        self.assertEqual(params['CacheParameterGroupName'], 'default.redis7')
        self.assertEqual(params['TransitEncryptionMode'], 'required')
        self.assertEqual(params['ReplicationGroupId'], 'myec')
        self.assertEqual(params['NumCacheClusters'], 3)
        self.assertEqual(params['SnapshotRetentionLimit'], 1)
        self.assertEqual(params['UserGroupIds'], ['users'])
        self.assertTrue(params['MultiAZEnabled'])
        self.assertTrue(params['TransitEncryptionEnabled'])
        self.client.create_cache_cluster.assert_not_called()
        snapshot['Tags'] = [t for t in snapshot['Tags']
                            if t['Key'] != 'c7n:restore:UserGroupIds']
        self.restore.process([snapshot])
        self.client.create_replication_group.assert_called_once()

    def test_restore_continues_after_create_error(self):
        group = self.group_snapshot()
        self.delete.process([self.cluster])
        cluster = self.final_snapshot(self.client.delete_cache_cluster)
        error = ClientError(
            {'Error': {'Code': 'InvalidParameterCombination'}}, 'CreateReplicationGroup')
        self.client.create_replication_group.side_effect = error

        with self.assertRaises(ClientError) as raised:
            self.restore.process([group, cluster])

        self.assertIs(raised.exception, error)
        self.client.create_cache_cluster.assert_called_once()

    def test_restore_raises_last_create_error(self):
        group = self.group_snapshot()
        self.delete.process([self.cluster])
        cluster = self.final_snapshot(self.client.delete_cache_cluster)
        self.client.create_replication_group.side_effect = ClientError(
            {'Error': {'Code': 'InvalidParameterCombination'}}, 'CreateReplicationGroup')
        last_error = ClientError({'Error': {'Code': 'AccessDenied'}}, 'CreateCacheCluster')
        self.client.create_cache_cluster.side_effect = last_error

        with self.assertRaises(ClientError) as raised:
            self.restore.process([group, cluster])

        self.client.create_replication_group.assert_called_once()
        self.assertIs(raised.exception, last_error)

    def test_skip_sharded_group(self):
        factory = self.replay_flight_data('test_elasticache_cluster_delete')
        client = factory().client('elasticache')
        self.client.describe_replication_groups.return_value = client.describe_replication_groups()
        self.delete.process(client.describe_cache_clusters()['CacheClusters'])
        self.client.add_tags_to_resource.assert_not_called()
        self.client.delete_replication_group.assert_not_called()

    def test_latest_keeps_standalone_after_cluster_id_reuse(self):
        a = self.group_snapshot()
        b = dict(a, SnapshotName='other', ReplicationGroupId='other', Tags=[],
                 NodeSnapshots=[{'SnapshotCreateTime': '2025-01-02'}])
        standalone = dict(a, SnapshotName='standalone', Tags=[
            {'Key': 'c7n:restore:SnapshotName', 'Value': 'standalone'},
            {'Key': 'c7n:restore:CacheClusterId', 'Value': a['CacheClusterId']},
            {'Key': 'c7n:restore:SecurityGroupIds', 'Value': 'sg-123'},
            {'Key': 'c7n:restore:TransitEncryptionEnabled', 'Value': 'False'}],
            NodeSnapshots=[{'SnapshotCreateTime': '2025-01-03'}])
        latest = self.restore.manager.filters[0]
        self.assertCountEqual(latest.process([a, b, standalone]), [a, b, standalone])
        missing = dict(a, SnapshotName='missing', Tags=[],
                       NodeSnapshots=[{'SnapshotCreateTime': '2025-01-02'}])
        selected = latest.process([a, missing, standalone])
        self.assertEqual(selected, [standalone])
        self.restore.process(selected)
        self.client.create_cache_cluster.assert_called_once()
        self.client.create_replication_group.assert_not_called()

    def test_latest_skips_older_groups_when_tags_missing(self):
        a = self.group_snapshot()
        b = dict(a, SnapshotName='other', ReplicationGroupId='other',
                 Tags=[dict(t, Value='other') if t['Key'] in (
                     'c7n:restore:SnapshotName', 'c7n:restore:ReplicationGroupId')
                     else t for t in a['Tags']],
                 NodeSnapshots=[{'SnapshotCreateTime': '2025-01-02'}])
        missing = dict(a, SnapshotName='unknown', Tags=[],
                       NodeSnapshots=[{'SnapshotCreateTime': '2025-01-03'}])
        for snapshots in ([a, b, missing], [missing, b, a]):
            with mock_datetime_now(datetime.datetime(2025, 1, 8, 7), datetime):
                selected = self.restore.manager.filter_resources(snapshots)
            self.assertEqual(selected, [])
            self.restore.process(selected)
        self.client.create_replication_group.assert_not_called()

    def test_restore_skips_conflicting_group(self):
        snapshot = self.group_snapshot()
        snapshot['ReplicationGroupId'] = 'other'
        selected = self.restore.manager.filters[0].process([snapshot])
        self.assertEqual(selected, [snapshot])
        self.restore.process(selected)
        self.client.create_replication_group.assert_not_called()
        self.client.create_cache_cluster.assert_not_called()

    def test_latest_missing_tags(self):
        old = self.group_snapshot()
        new = dict(old, SnapshotName='new', Tags=[],
                   NodeSnapshots=[{'SnapshotCreateTime': '2025-01-07'}])
        latest = self.restore.manager.filters[0]
        for snapshots in ([old, new], [new, old]):
            self.assertEqual(latest.process(snapshots), [new])
            with mock_datetime_now(datetime.datetime(2025, 1, 8, 7), datetime):
                selected = self.restore.manager.filter_resources(snapshots)
            self.assertEqual(selected, [])
            self.restore.process(selected)
        self.client.create_replication_group.assert_not_called()
        self.client.create_cache_cluster.assert_not_called()

    def test_latest_ignores_historical_primary(self):
        old = self.group_snapshot()
        current = dict(old, CacheClusterId='myec-002', SnapshotName='current',
                       NodeSnapshots=[{'SnapshotCreateTime': '2025-01-06'}])
        missing = dict(old, SnapshotName='unknown', Tags=[],
                       NodeSnapshots=[{'SnapshotCreateTime': '2025-01-07'}])
        latest = self.restore.manager.filters[0]
        # Retaining a backup from a previous primary must not change the result.
        for snapshots in ([current, missing], [old, current, missing], [missing, current, old]):
            self.assertCountEqual(latest.process(snapshots), [current, missing])

    def test_restore_skips_incomplete_snapshots(self):
        self.delete.process([self.cluster])
        s = self.final_snapshot(self.client.delete_cache_cluster)
        self.restore.process([dict(s, Tags=[]), dict(s, SnapshotStatus='creating'),
                              dict(s, SnapshotSource='automated'),
                              dict(s, SnapshotName='copy'), dict(s, Tags=s['Tags'][:1])])
        self.client.create_cache_cluster.assert_not_called()
        self.client.create_replication_group.assert_not_called()

    def test_delete_requires_restore_info(self):
        self.delete.process([dict(self.cluster, **override) for override in (
            {'Engine': 'memcached'}, {'AuthTokenEnabled': True}, {'SecurityGroups': []})])
        self.client.add_tags_to_resource.assert_not_called()
        self.client.add_tags_to_resource.side_effect = RuntimeError('tag quota')
        with self.assertRaises(RuntimeError):
            self.delete.process([self.cluster])
        self.client.delete_cache_cluster.assert_not_called()


class TestElastiCacheSnapshot(BaseTest):

    def test_elasticache_snapshot(self):
        session_factory = self.replay_flight_data("test_elasticache_snapshot")
        p = self.load_policy(
            {"name": "elasticache-snapshot", "resource": "cache-snapshot"},
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 4)

    def test_restore_validation(self):
        with self.assertRaises(PolicyValidationError):
            self.load_policy({'name': 'invalid', 'resource': 'cache-cluster', 'actions': [
                {'type': 'delete', 'skip-snapshot': True, 'copy-restore-info': True}]})
        with self.assertRaises(PolicyValidationError):
            self.load_policy({'name': 'invalid', 'resource': 'cache-snapshot',
                              'actions': ['restore']})
        with self.assertRaises(PolicyValidationError):
            self.load_policy({'name': 'invalid', 'resource': 'cache-snapshot',
                              'filters': ['latest'], 'actions': [
                                  {'type': 'restore', 'restore_options': {'SnapshotName': 'old'}}]})
        for nested in ({'not': ['latest']}, {'or': ['latest', {'Engine': 'redis'}]}):
            with self.assertRaises(PolicyValidationError):
                self.load_policy({'name': 'invalid', 'resource': 'cache-snapshot',
                                  'filters': [nested], 'actions': ['restore']})
        self.load_policy({'name': 'valid', 'resource': 'cache-snapshot',
                          'filters': [{'Engine': 'redis'}, 'latest'], 'actions': ['restore']})

    def test_latest(self):
        latest = elasticache.LatestSnapshot({'automatic': False})

        def snapshot(name, day, source='manual'):
            return {'ReplicationGroupId': name, 'SnapshotName': name, 'SnapshotSource': source,
                    'NodeSnapshots': [{'SnapshotCreateTime': '2025-01-0%d' % day}]}

        old, new = snapshot('myec', 1), snapshot('myec', 2)
        other, auto = snapshot('other', 1), snapshot('myec', 3, 'automated')
        self.assertEqual(latest.process([new, other, old, auto]), [new, other])
        self.assertEqual(elasticache.LatestSnapshot({}).process([new, auto]), [auto])
        self.assertEqual(latest.process([old, dict(new, NodeSnapshots=[{}]), other]), [other])

    def test_latest_prefers_snapshot_group(self):
        latest = elasticache.LatestSnapshot({'automatic': False})

        def snapshot(cluster, group, day):
            return {'CacheClusterId': cluster, 'SnapshotSource': 'manual',
                    'Tags': [{'Key': 'c7n:restore:ReplicationGroupId', 'Value': group}],
                    'NodeSnapshots': [{'SnapshotCreateTime': '2025-01-0%d' % day}]}

        # Cluster x was reused. The AWS group ID on the newest snapshot
        # also takes precedence over its conflicting restore tag.
        a = snapshot('x', 'a', 1)
        b = snapshot('x', 'b', 2)
        newest = dict(snapshot('y', 'a', 3), ReplicationGroupId='b')
        for snapshots in ([a, b, newest], [b, a, newest], [newest, b, a]):
            self.assertCountEqual(latest.process(snapshots), [a, newest])

    def test_latest_by_cluster(self):
        factory = self.replay_flight_data('test_elasticache_snapshot')
        policy = self.load_policy({'name': 'latest', 'resource': 'cache-snapshot',
                                   'filters': ['latest']}, session_factory=factory)
        snapshots = policy.run()
        self.assertEqual(len(snapshots), 3)
        names = {s['CacheClusterId']: s['SnapshotName'] for s in snapshots}
        self.assertEqual(names['myec-001'], 'final-myec-2017-06-23')

    def test_elasticache_snapshot_age_filter(self):
        factory = self.replay_flight_data("test_elasticache_snapshot")
        p = self.load_policy(
            {
                "name": "elasticache-snapshot-age-filter",
                "resource": "cache-snapshot",
                "filters": [{"type": "age", "days": 2, "op": "gt"}],
            },
            session_factory=factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 4)

    def test_elasticache_snapshot_mark(self):
        session_factory = self.replay_flight_data("test_elasticache_snapshot_mark")
        client = session_factory().client("elasticache")
        p = self.load_policy(
            {
                "name": "elasticache-snapshot-mark",
                "resource": "cache-snapshot",
                "filters": [
                    {
                        "type": "value",
                        "key": "SnapshotName",
                        "value": "backup-myec-001-2017-06-23",
                    }
                ],
                "actions": [{"type": "mark-for-op", "days": 30, "op": "delete"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        arn = p.resource_manager.generate_arn(resources[0]["SnapshotName"])
        self.assertEqual(len(resources), 1)
        tags = client.list_tags_for_resource(ResourceName=arn)
        tag_map = {t["Key"]: t["Value"] for t in tags["TagList"]}
        self.assertTrue("maid_status" in tag_map)

    def test_elasticache_snapshot_unmark(self):
        session_factory = self.replay_flight_data("test_elasticache_snapshot_unmark")
        client = session_factory().client("elasticache")

        p = self.load_policy(
            {
                "name": "elasticache-snapshot-unmark",
                "resource": "cache-snapshot",
                "filters": [
                    {
                        "type": "value",
                        "key": "SnapshotName",
                        "value": "backup-myec-001-2017-06-23",
                    }
                ],
                "actions": [{"type": "unmark"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        arn = p.resource_manager.generate_arn(resources[0]["SnapshotName"])
        self.assertEqual(len(resources), 1)
        tags = client.list_tags_for_resource(ResourceName=arn)
        self.assertFalse("maid_status" in tags)

    def test_elasticache_snapshot_delete(self):
        factory = self.replay_flight_data("test_elasticache_snapshot_delete")
        p = self.load_policy(
            {
                "name": "elasticache-snapshot-delete",
                "resource": "cache-snapshot",
                "actions": ["delete"],
            },
            session_factory=factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 4)


class TestModifyVpcSecurityGroupsAction(BaseTest):

    def test_elasticache_remove_matched_security_groups(self):
        #
        # Test conditions:
        #    - running 2 Elasticache replication group in default VPC with 3 clusters
        #        - translates to 6 clusters
        #    - a default security group with id 'sg-7a3fcb13' exists
        #    - security group named PROD-ONLY-Test-Security-Group exists in VPC and is attached to
        #      one replication group
        #        - translates to 3 clusters marked non-compliant
        #
        # Results in 6 clusters with default Security Group attached
        session_factory = self.replay_flight_data(
            "test_elasticache_remove_matched_security_groups"
        )
        client = session_factory().client("elasticache", region_name="ca-central-1")

        p = self.load_policy(
            {
                "name": "elasticache-remove-matched-security-groups",
                "resource": "cache-cluster",
                "filters": [
                    {
                        "type": "security-group",
                        "key": "GroupName",
                        "value": "(.*PROD-ONLY.*)",
                        "op": "regex",
                    }
                ],
                "actions": [
                    {
                        "type": "modify-security-groups",
                        "remove": "matched",
                        "isolation-group": "sg-7a3fcb13",
                    }
                ],
            },
            session_factory=session_factory,
        )
        clean_p = self.load_policy(
            {
                "name": "elasticache-verifyremove-matched-security-groups",
                "resource": "cache-cluster",
                "filters": [
                    {"type": "security-group", "key": "GroupName", "value": "default"}
                ],
            },
            session_factory=session_factory,
        )

        resources = p.run()

        waiter = client.get_waiter("replication_group_available")
        waiter.wait()
        clean_resources = clean_p.run()

        # clusters autoscale across AZs, so they get -001, -002, etc appended
        self.assertIn("sg-test-base", resources[0]["CacheClusterId"])

        self.assertEqual(len(resources), 3)
        self.assertEqual(len(resources[0]["SecurityGroups"]), 1)
        # show that it was indeed a replacement of security groups
        self.assertEqual(len(clean_resources[0]["SecurityGroups"]), 1)
        self.assertEqual(len(clean_resources), 6)

    def test_elasticache_add_security_group(self):
        # Test conditions:
        #   - running Elasticache replication group in default VPC with 3 clusters
        #    - a default security group with id 'sg-7a3fcb13' exists
        #    - security group named PROD-ONLY-Test-Security-Group exists in VPC and is not attached
        #        - translates to 3 clusters marked to get new group attached
        #
        # Results in 3 clusters with default Security Group and PROD-ONLY-Test-Security-Group

        session_factory = self.replay_flight_data("test_elasticache_add_security_group")
        client = session_factory().client("elasticache", region_name="ca-central-1")

        p = self.load_policy(
            {
                "name": "add-sg-to-prod-elasticache",
                "resource": "cache-cluster",
                "filters": [
                    {"type": "security-group", "key": "GroupName", "value": "default"}
                ],
                "actions": [{"type": "modify-security-groups", "add": "sg-6360920a"}],
            },
            session_factory=session_factory,
        )
        clean_p = self.load_policy(
            {
                "name": "validate-add-sg-to-prod-elasticache",
                "resource": "cache-cluster",
                "filters": [
                    {"type": "security-group", "key": "GroupName", "value": "default"},
                    {
                        "type": "security-group",
                        "key": "GroupName",
                        "value": "PROD-ONLY-Test-Security-Group",
                    },
                ],
            },
            session_factory=session_factory,
        )

        resources = p.run()
        waiter = client.get_waiter("replication_group_available")
        waiter.wait()
        clean_resources = clean_p.run()

        self.assertEqual(len(resources), 3)
        self.assertIn("sg-test-base", resources[0]["CacheClusterId"])
        self.assertEqual(len(resources[0]["SecurityGroups"]), 1)
        self.assertEqual(len(clean_resources[0]["SecurityGroups"]), 2)
        self.assertEqual(len(clean_resources), 3)


class TestElastiCacheReplicationGroup(BaseTest):

    def test_elasticache_replication_group(self):
        session_factory = self.replay_flight_data("test_elasticache_replication_group")
        p = self.load_policy(
            {"name": "elasticache-rg", "resource": "elasticache-group"},
            session_factory=session_factory,)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['ReplicationGroupId'], 'test-c7n-rg')

    def test_elasticache_replication_group_delete(self):
        session_factory = self.replay_flight_data("test_elasticache_replication_group_delete")
        p = self.load_policy(
            {
                "name": "replication-group-enc-delete",
                "resource": "elasticache-group",
                "filters": [{"type": "value", "key": "AtRestEncryptionEnabled", "value": False}],
                "actions": [{"type": "delete", "snapshot": True}],
            },
            session_factory=session_factory,)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['ReplicationGroupId'], 'c7n-delete')
        client = session_factory().client("elasticache")
        response = client.describe_replication_groups(ReplicationGroupId='c7n-delete')
        self.assertEqual(response.get('ReplicationGroups')[0].get('Status'), 'deleting')

    def test_elasticache_replication_group_tag(self):
        # the elasticache resource uses the universal_taggable wrapper for the AWS
        # resource tagging API - this test ensures that API works for RGs
        session_factory = self.replay_flight_data(
            "test_elasticache_replication_group_tag")
        p = self.load_policy(
            {
                "name": "tag-ElastiCacheReplicationGroup",
                "resource": "elasticache-group",
                "filters": [{"tag:Tagging": "absent"}],
                "actions": [{"type": "tag", "key": "Tagging", "value": "added"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

        client = session_factory().client("elasticache")
        response = client.describe_replication_groups(ReplicationGroupId='c7n-tagging')
        while response.get('ReplicationGroups')[0].get('Status') == 'modifying':
            response = client.describe_replication_groups(ReplicationGroupId='c7n-tagging')
        arn = p.resource_manager.get_arns(resources)[0]
        tags = client.list_tags_for_resource(ResourceName=arn)["TagList"]
        self.assertEqual(tags[0]["Value"], "added")

    def test_replication_group_global_ds_cluster_delete(self):
        session_factory = self.replay_flight_data("test_replication_group_global_ds_cluster_delete")
        log_output = self.capture_logging('custodian.actions')
        p = self.load_policy(
            {
                "name": "elasticache-cluster-delete",
                "resource": "aws.elasticache-group",
                "filters": [{
                    "type": "value",
                    "key": "GlobalReplicationGroupInfo.GlobalReplicationGroupId",
                    "value": "ldgnf-c7n-test-global",
                    "op": "eq"}],
                "actions": [{"type": "delete"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['ReplicationGroupId'], 'c7n-test-global')
        assert "Skipping c7n-test-global" in log_output.getvalue()


class TestElastiCacheUser(BaseTest):

    def test_elasticache_user(self):
        session_factory = self.replay_flight_data("test_elasticache_user")
        client = session_factory().client("elasticache")
        p = self.load_policy(
            {
                "name": "elasticache-user-tag",
                "resource": "elasticache-user",
                "filters": [{"type": "value", "key": "UserId", "value": "c7n-user"}],
                "actions": [{"type": "tag", "key": "test-tag", "value": "test-value"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['UserId'], 'c7n-user')

        p = self.load_policy(
            {
                "name": "elasticache-user-untag",
                "resource": "elasticache-user",
                "filters": [{"type": "value", "key": "tag:test-tag", "value": "test-value"}],
                "actions": [{"type": "remove-tag", "tags": ["test-tag"]}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['UserId'], 'c7n-user')
        tags = client.list_tags_for_resource(
            ResourceName='arn:aws:elasticache:us-east-1:123456789012:user:c7n-user')["TagList"]
        assert len(tags) == 0

    def test_elasticache_user_modify(self):
        session_factory = self.replay_flight_data("test_elasticache_user_modify")
        client = session_factory().client("elasticache")
        p = self.load_policy(
            {
                "name": "elasticache-user-modify",
                "resource": "elasticache-user",
                "filters": [{"type": "value", "key": "UserId", "value": "c7n-user"}],
                "actions": [{
                    "type": "modify",
                    "attributes": {
                        "AccessString": "on +@all",
                        "AuthenticationMode": {
                            "Type": "password",
                            "Passwords": ["c7n-user-password"]
                        }
                    }
                }],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        users = client.describe_users(UserId='c7n-user')["Users"]
        assert users[0]["AccessString"] == "on +@all"
        assert users[0]["Authentication"]["Type"] == "password"
        assert users[0]["Authentication"]["PasswordCount"] == 1

    def test_elasticache_user_delete(self):
        session_factory = self.replay_flight_data("test_elasticache_user_delete")
        client = session_factory().client("elasticache")
        p = self.load_policy(
            {
                "name": "elasticache-user-delete",
                "resource": "elasticache-user",
                "filters": [{"type": "value", "key": "UserId", "value": "c7n-user"}],
                "actions": [{"type": "delete"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        users = client.describe_users(UserId='c7n-user')["Users"]
        assert users[0]["Status"] == "deleting"

    def test_elasticace_query_node_info(self):
        session_factory = self.replay_flight_data("test_elasticache_query_node_info")
        p = self.load_policy(
            {
                "name": "elasticache-node-default-port",
                "resource": "aws.cache-cluster",
                "query": [{
                    "Name": "ShowCacheNodeInfo",
                    "Value": True
                }],
                "filters": [{
                    "type": "list-item",
                    "key": "CacheNodes",
                    "attrs": [{
                        "type": "value",
                        "key": "Endpoint.Port",
                        "value": 11211
                    }]
                }],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)


class TestReservedCacheNodes(BaseTest):

    def test_reserved_cache_nodes(self):
        session_factory = self.replay_flight_data("test_reserved_cache_nodes")
        p = self.load_policy(
            {
                "name": "reserved-cache-nodes",
                "resource": "aws.elasticache-reserved",
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['ReservedCacheNodeId'], 'test-reservation')
        self.assertEqual(resources[0]['State'], 'active')

    def test_reserved_cache_nodes_filter(self):
        session_factory = self.replay_flight_data("test_reserved_cache_nodes_filtered")
        p = self.load_policy(
            {
                "name": "reserved-cache-nodes-active",
                "resource": "aws.elasticache-reserved",
                "filters": [{"type": "value", "key": "State", "value": "active"}],
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['State'], 'active')
