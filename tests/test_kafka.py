# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import time
from unittest.mock import patch

from .common import BaseTest, load_data
from c7n.utils import jmespath_search


class KafkaTest(BaseTest):

    def test_kafka_cluster_metrics(self):
        factory = self.replay_flight_data('test_kafka_cluster_cross_account_filter')
        p = self.load_policy({
            'name': 'kafka-cluster-metrics',
            'resource': 'aws.kafka',
            'filters': [
                {'type': 'metrics',
                 'name': 'ActiveControllerCount',
                 'statistics': 'Minimum',
                 'value': 1,
                 'op': 'less-than'}]
        }, session_factory=factory, validate=True)

        with patch('c7n.filters.metrics.local_session') as metric_session:
            client = metric_session.return_value.client.return_value
            client.get_metric_statistics.return_value = {'Datapoints': [{'Minimum': 0}]}
            resources = p.run()

        self.assertEqual([r['ClusterName'] for r in resources], ['demo-cluster-1'])
        client.get_metric_statistics.assert_called_once()
        request = client.get_metric_statistics.call_args.kwargs
        self.assertEqual(request['Namespace'], 'AWS/Kafka')
        self.assertEqual(request['MetricName'], 'ActiveControllerCount')
        self.assertEqual(request['Dimensions'], [
            {'Name': 'Cluster Name', 'Value': 'demo-cluster-1'}])

    def test_tag_normalize(self):
        p = self.load_policy({'name': 'kafka', 'resource': 'aws.kafka'})
        resource = load_data('kafka.json')
        results = p.resource_manager.augment([resource])
        self.assertEqual(
            results[0]['Tags'],
            [{'Key': 'ResourceContact', 'Value': 'ouremailaddress@company.com'}])

    def test_subnet_filter(self):
        factory = self.replay_flight_data('test_kafka_subnet_filter')
        p = self.load_policy({
            'name': 'kafka',
            'resource': 'aws.kafka',
            'filters': [
                {'type': 'subnet',
                 'key': 'tag:NetworkLocation',
                 'value': 'Public'}]},
            session_factory=factory,
            config={'region': 'ap-northeast-2'})
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_subnet_filter_provisioned_serverless(self):
        factory = self.replay_flight_data('test_kafka_subnet_filter_provisioned_serverless')
        p = self.load_policy({
            'name': 'kafka',
            'resource': 'aws.kafka',
            'filters': [
                {'type': 'subnet',
                 'key': 'AvailabilityZone',
                 'value': 'us-east-1b'}]},
            session_factory=factory,)
        resources = p.run()
        self.assertEqual(len(resources), 2)
        self.assertEqual(resources[0]['ClusterType'], 'PROVISIONED')
        self.assertEqual(resources[0]['c7n:matched-subnets'], ['subnet-08f5a2e4c12adf737'])

        self.assertEqual(resources[1]['ClusterType'], 'SERVERLESS')
        self.assertEqual(resources[1]['c7n:matched-subnets'], ['subnet-08f5a2e4c12adf737'])

    def test_kafka_tag(self):
        factory = self.replay_flight_data('test_kafka_tag')
        p = self.load_policy({
            'name': 'kafka',
            'resource': 'aws.kafka',
            'filters': [
                {'tag:App': 'absent'},
                {'tag:Env': 'Dev'}],
            'actions': [
                {'type': 'tag',
                 'tags': {'App': 'Custodian'}},
                {'type': 'remove-tag',
                 'tags': ['Env']}]},
            session_factory=factory,
            config={'region': 'ap-northeast-2'}
        )
        resources = p.run()
        assert len(resources) == 1
        assert resources[0]['ClusterName'] == 'demo-cluster-1'
        client = factory().client('kafka', region_name='ap-northeast-2')
        assert client.list_tags_for_resource(
            ResourceArn=resources[0]['ClusterArn'])['Tags'] == {
                'App': 'Custodian'}

    def test_set_monitoring(self):
        factory = self.replay_flight_data('test_kafka_set_monitoring')
        p = self.load_policy({
            'name': 'kafka',
            'resource': 'aws.kafka',
            'filters': [
                {'tag:App': 'Custodian'},
                {'State': 'ACTIVE'},
                {'EnhancedMonitoring': 'DEFAULT'},
            ],
            'actions': [
                {'type': 'set-monitoring',
                 'config': {
                     'EnhancedMonitoring': 'PER_BROKER',
                     'OpenMonitoring': {
                         'Prometheus': {
                             'JmxExporter': {
                                 'EnabledInBroker': True}}}}}]},
            session_factory=factory,
            config={'region': 'ap-northeast-2'})
        resources = p.run()
        assert len(resources) == 1
        assert resources[0]['ClusterName'] == 'demo-cluster-1'
        if self.recording:
            time.sleep(5)

        info = factory().client('kafka', region_name='ap-northeast-2').describe_cluster(
            ClusterArn=resources[0]['ClusterArn'])['ClusterInfo']

        assert info['State'] == 'UPDATING'

    def test_delete(self):
        factory = self.replay_flight_data('test_kafka_delete')
        p = self.load_policy({
            'name': 'kafka',
            'resource': 'aws.kafka',
            'filters': [
                {'ClusterName': 'demo-cluster-1'}],
            'actions': [
                {'type': 'delete'},
            ]},
            session_factory=factory,
            config={'region': 'ap-northeast-2'})
        resources = p.run()
        self.assertEqual(len(resources), 1)

        if self.recording:
            time.sleep(5)

        client = factory().client('kafka', region_name='ap-northeast-2')
        cluster = client.describe_cluster(ClusterArn=resources[0]['ClusterArn']).get('ClusterInfo')
        self.assertEqual(cluster['State'], 'DELETING')

    def test_kafka_cluster_kms_filter(self):
        session_factory = self.replay_flight_data('test_kafka_cluster_kms_filter')
        kms = session_factory().client('kms', region_name='ap-northeast-2')
        expression = 'Provisioned.EncryptionInfo.EncryptionAtRest.DataVolumeKMSKeyId'
        p = self.load_policy(
            {
                'name': 'kafka-kms-filter',
                'resource': 'kafka',
                'filters': [
                    {
                        'type': 'kms-key',
                        'key': 'c7n:AliasName',
                        'value': 'alias/aws/kafka'
                    }
                ]
            },
            session_factory=session_factory,
            config={'region': 'ap-northeast-2'}
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        aliases = kms.list_aliases(KeyId=(jmespath_search(expression, resources[0])))
        self.assertEqual(aliases['Aliases'][0]['AliasName'], 'alias/aws/kafka')

    def test_kafka_cluster_provisioned_and_serverless(self):

        session_factory = self.replay_flight_data(
            'test_kafka_cluster_provisioned_and_serverless')
        p = self.load_policy(
            {
                'name': 'kafka-kms-filter',
                'resource': 'kafka',
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 2)
        self.assertEqual(resources[0]['ClusterType'], 'PROVISIONED')
        self.assertEqual(resources[1]['ClusterType'], 'SERVERLESS')

    def test_kafka_upgrade_available_filter(self):
        session_factory = self.replay_flight_data('test_kafka_upgrade_available')
        p = self.load_policy({
            'name': 'kafka-upgrade-available',
            'resource': 'aws.kafka',
            'filters': [
                {'type': 'upgrade-available',
                 'major': False}]
        }, session_factory=session_factory)

        resources = p.run()
        self.assertEqual(len(resources), 1)

        # Check that upgrade information was added
        cluster = resources[0]
        self.assertIn('c7n:kafka-upgrade-versions', cluster)
        self.assertIn('c7n:kafka-target-version', cluster)

        # Verify that target version is higher than current
        from c7n.vendored.distutils.version import LooseVersion
        current_version = (
            cluster.get("Provisioned", {})
            .get("CurrentBrokerSoftwareInfo", {})
            .get('KafkaVersion')
        )
        target_version = cluster.get('c7n:kafka-target-version')

        self.assertIsNotNone(current_version)
        self.assertIsNotNone(target_version)
        self.assertGreater(LooseVersion(target_version), LooseVersion(current_version))

    def test_kafka_upgrade_available_no_upgrades(self):
        session_factory = self.replay_flight_data('test_kafka_upgrade_available_no_upgrades')
        p = self.load_policy({
            'name': 'kafka-no-upgrades',
            'resource': 'aws.kafka',
            'filters': [
                {'type': 'upgrade-available',
                 'value': False}]  # Include clusters without upgrades
        }, session_factory=session_factory)

        resources = p.run()
        # Cluster should be here, but with no upgrade versions.
        self.assertEqual(len(resources), 1)

        cluster = resources[0]
        self.assertNotIn('c7n:kafka-upgrade-versions', cluster)

    def test_kafka_upgrade_available_major_versions(self):
        session_factory = self.replay_flight_data('test_kafka_upgrade_available_major')
        p = self.load_policy({
            'name': 'kafka-major-upgrades',
            'resource': 'aws.kafka',
            'filters': [
                {'type': 'upgrade-available',
                 'major': True}]  # Include major version upgrades
        }, session_factory=session_factory)

        resources = p.run()
        # This should return clusters that have minor version upgrades available
        self.assertEqual(len(resources), 1)

        cluster = resources[0]
        self.assertIn('c7n:kafka-upgrade-versions', cluster)
        self.assertIn('c7n:kafka-target-version', cluster)

    def test_kafka_cluster_cross_account_filter(self):
        session_factory = self.replay_flight_data('test_kafka_cluster_cross_account_filter')
        p = self.load_policy(
            {
                'name': 'kafka-cross-account-filter',
                'resource': 'kafka',
                'filters': [
                    {
                        'type': 'cross-account'
                    }
                ]
            },
            session_factory=session_factory,
            config={'region': 'us-east-1'}
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(
            resources[0]['CrossAccountViolations'][0]['Resource'],
            'arn:aws:kafka:us-east-1:644160558196:cluster/demo-cluster-1/b12690b6-7337-464f-b334-628d5575a4b0-21')

    def test_kafka_cross_account_filter_policy_not_found(self):
        """Test that get_resource_policy returns None when policy is not found."""
        import unittest.mock as mock

        session_factory = self.replay_flight_data('test_kafka_cluster_cross_account_filter')
        p = self.load_policy(
            {
                'name': 'kafka-cross-account-filter',
                'resource': 'kafka',
                'filters': [
                    {
                        'type': 'cross-account'
                    }
                ]
            },
            session_factory=session_factory,
            config={'region': 'us-east-1'}
        )

        # Get the filter instance
        f = p.resource_manager.filters[0]

        # Create a test resource without policy annotation
        test_resource = {
            'ClusterArn': 'arn:aws:kafka:us-east-1:123456789012:cluster/test-cluster',
            'ClusterType': 'PROVISIONED'
        }

        # Mock the retry method to return None (simulating ResourceNotFoundException)
        with mock.patch.object(f.manager, 'retry', return_value=None):
            policy = f.get_resource_policy(test_resource)

        # Verify that policy is None and no UnboundLocalError is raised
        self.assertIsNone(policy)
        # Verify that the policy annotation is set to None when policy is not found
        self.assertIn('c7n:Policy', test_resource)
        self.assertIsNone(test_resource['c7n:Policy'])


class TestKafkaClusterConfiguration(BaseTest):

    def test_configuration_delete(self):
        session_factory = self.replay_flight_data("test_kafka_configuration_delete")
        p = self.load_policy(
            {
                "name": "kafka",
                "resource": "aws.kafka-config",
                "filters": [{"Arn": "arn:aws:kafka:us-east-1:644160558196:"
                                "configuration/foo-config/72932df0-5080-40d1-b801-49fa8580952b-7"}],
                "actions": [{"type": "delete"}]
            },
            session_factory=session_factory,
            config={'region': 'us-east-1'}
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

        if self.recording:
            time.sleep(5)

        client = session_factory().client('kafka', region_name='us-east-1')
        cluster_configurations = client.list_configurations()
        self.assertFalse("arn:aws:kafka:us-east-1:644160558196:"
                            "configuration/foo-config"
                            "72932df0-5080-40d1-b801-49fa8580952b-7"
                            in cluster_configurations.get('Configurations'))


class TestKafkaBroker(BaseTest):
    """Tests for kafka-broker resource using recorded placebo fixtures."""

    def test_kafka_broker_query(self):
        """Test basic broker enumeration from provisioned cluster."""
        factory = self.replay_flight_data('test_kafka_broker_query')

        p = self.load_policy({
            'name': 'kafka-brokers',
            'resource': 'aws.kafka-broker',
        }, session_factory=factory)

        resources = p.run()
        self.assertGreaterEqual(len(resources), 2)

        for r in resources:
            self.assertIn('BrokerId', r)
            self.assertIn('c7n:parent-id', r)
            self.assertIn('ClusterName', r)
            self.assertIn('ClusterArn', r)

    def test_kafka_broker_metrics(self):
        """Test metrics filter on kafka brokers."""
        factory = self.replay_flight_data('test_kafka_broker_metrics')

        p = self.load_policy({
            'name': 'underutilized-kafka-brokers',
            'resource': 'aws.kafka-broker',
            'filters': [
                {'type': 'metrics',
                 'name': 'CpuUser',
                 'days': 14,
                 'value': 10,
                 'op': 'less-than'}
            ]
        }, session_factory=factory)

        resources = p.run()
        self.assertEqual(len(resources), 2)
        self.assertIn('c7n.metrics', resources[0])
