# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
from ..azure_common import BaseTest, arm_template, cassette_name, strict_cassette
from c7n_azure.resources.cosmos_db import (CosmosDBChildResource, CosmosDBFirewallRulesFilter,
                                           CosmosFirewallBypassFilter, CosmosSetFirewallAction,
                                           PORTAL_IPS, LEGACY_PORTAL_IPS, MONGO_PORTAL_IPS,
                                           CASSANDRA_PORTAL_IPS, AZURE_CLOUD_IPS,
                                           THROUGHPUT_MULTIPLIER)
from c7n_azure.session import Session
from unittest.mock import patch, Mock
from netaddr import IPSet
from parameterized import parameterized

from c7n.utils import local_session


def get_ext_ip():
    # local external ip needs to be added to the database when recording
    from requests import get
    return get('https://checkip.amazonaws.com').text.rstrip()


def get_portal_ips():
    # https://learn.microsoft.com/en-us/azure/cosmos-db/how-to-configure-firewall
    return set('13.91.105.215,4.210.172.107,13.88.56.148,40.91.218.243'.split(','))


def get_legacy_portal_ips():
    # retired in 2024 but still on older accounts, the firewall_action cassette has these
    return set('104.42.195.92,40.76.54.131,52.176.6.30,52.169.50.45,52.187.184.26'.split(','))


def get_azuredc_ip():
    # this means "azure datacenters only"
    return '0.0.0.0'


def get_ip_rules(ip_str):
    if ip_str == '':
        return []
    return [{'ipAddressOrRange': ip} for ip in ip_str.replace(' ', '').split(',')]


class CosmosDBTest(BaseTest):

    def setUp(self):
        super(CosmosDBTest, self).setUp()

    def test_cosmos_db_schema_validate(self):
        with self.sign_out_patch():
            p = self.load_policy({
                'name': 'test-azure-cosmos-db',
                'resource': 'azure.cosmosdb'
            }, validate=True)
            self.assertTrue(p)

            p = self.load_policy({
                'name': 'test-azure-cosmos-db',
                'resource': 'azure.cosmosdb-database'
            }, validate=True)
            self.assertTrue(p)

            p = self.load_policy({
                'name': 'test-azure-cosmos-db',
                'resource': 'azure.cosmosdb-collection'
            }, validate=True)
            self.assertTrue(p)

            p = self.load_policy({
                'name': 'test-azure-cosmosdb',
                'resource': 'azure.cosmosdb',
                'filters': [
                    {'type': 'value',
                     'key': 'name',
                     'op': 'glob',
                     'value_type': 'normalize',
                     'value': 'cctestcosmosdb*'}],
                'actions': [
                    {'type': 'set-firewall-rules',
                     'bypass-rules': ['Portal'],
                     'ip-rules': ['11.12.13.14', '21.22.23.24']
                     }
                ]
            }, validate=True)
            self.assertTrue(p)

    @arm_template('cosmosdb.json')
    def test_find_by_name(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb',
            'filters': [
                {'type': 'value',
                 'key': 'name',
                 'op': 'glob',
                 'value_type': 'normalize',
                 'value': 'cctestcosmosdb*'}],
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)

    @arm_template('cosmosdb.json')
    def test_find_by_name_database(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb-database',
            'filters': [
                {'type': 'value',
                 'key': 'id',
                 'op': 'eq',
                 'value_type': 'normalize',
                 'value': 'cctestcdatabase'}],
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)

    @arm_template('cosmosdb.json')
    def test_find_by_name_collection(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb-collection',
            'filters': [
                {'type': 'value',
                 'key': 'id',
                 'op': 'eq',
                 'value_type': 'normalize',
                 'value': 'cccontainer'}],
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)

    @arm_template('cosmosdb.json')
    def test_collection_metrics_filter(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb-collection',
            'filters': [
                {'type': 'value',
                 'key': 'id',
                 'op': 'eq',
                 'value_type': 'normalize',
                 'value': 'cccontainer'},
                {'type': 'metric',
                 'metric': 'ProvisionedThroughput',
                 'op': 'le',
                 'aggregation': 'average',
                 'interval': 'PT5M',
                 'threshold': 1000}
            ]
        }, validate=True)
        resources = p.run()
        self.assertEqual(len(resources), 1)

    @arm_template('cosmosdb.json')
    def test_database_metrics_filter(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb-database',
            'filters': [
                {'type': 'value',
                 'key': 'id',
                 'op': 'eq',
                 'value_type': 'normalize',
                 'value': 'cctestcdatabase'},
                {'type': 'metric',
                 'metric': 'ProvisionedThroughput',
                 'op': 'le',
                 'aggregation': 'average',
                 'interval': 'PT5M',
                 'threshold': 1000}
            ]
        }, validate=True)
        resources = p.run()
        self.assertEqual(len(resources), 1)

    @arm_template('cosmosdb.json')
    @cassette_name('firewall_include')
    def test_firewall_rules_include(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb',
            'filters': [
                {'type': 'firewall-rules',
                 'include': [get_ext_ip()]}],
        }, validate=True)
        resources = p.run()
        self.assertEqual(1, len(resources))

    @arm_template('cosmosdb.json')
    @cassette_name('firewall_include')
    def test_firewall_rules_include_cidr(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb',
            'filters': [
                {'type': 'firewall-rules',
                 'include': [get_ext_ip() + '/32']}],
        }, validate=True)
        resources = p.run()
        self.assertEqual(1, len(resources))

    @arm_template('cosmosdb.json')
    @cassette_name('firewall')
    def test_firewall_rules_not_equal(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb',
            'filters': [
                {'type': 'firewall-rules',
                 'equal': ['1.0.0.0/1']}],
        }, validate=True)
        resources = p.run()
        self.assertEqual(0, len(resources))

    @arm_template('cosmosdb.json')
    @cassette_name('firewall')
    def test_firewall_bypass(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb',
            'filters': [
                {'type': 'firewall-bypass',
                 'mode': 'equal',
                 'list': ['Portal']}]
        })
        resources = p.run()
        self.assertEqual(1, len(resources))

    @arm_template('cosmosdb.json')
    def test_offer_collection(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb-collection',
            'filters': [
                {'type': 'offer',
                 'key': 'content.offerThroughput',
                 'op': 'gt',
                 'value': 100}],
        })
        resources = p.run()

        self.assertEqual(1, len(resources))
        self.assertEqual('Hash', resources[0]['partitionKey']['kind'])

    @arm_template('cosmosdb.json')
    def test_store_throughput_state_collection_action(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb-collection',
            'filters': [
                {
                    'type': 'value',
                    'key': 'id',
                    'op': 'eq',
                    'value': 'cccontainer'
                }
            ],
            'actions': [
                {
                    'type': 'save-throughput-state',
                    'state-tag': 'test-store-throughput'
                }
            ]
        })

        collections = p.run()
        self.assertEqual(len(collections), 1)

        account_name = collections[0]['c7n:parent']['name']

        # The tag can take longer than 60 seconds to commit
        self.sleep_in_live_mode(120)

        client = local_session(Session).client(
            'azure.mgmt.cosmosdb.CosmosDBManagementClient')
        cosmos_account = client.database_accounts.get('test_cosmosdb', account_name)
        self.assertTrue('test-store-throughput' in cosmos_account.tags)

        tag_value = cosmos_account.tags['test-store-throughput']
        expected_throughput = collections[0]['c7n:offer']['content']['offerThroughput']
        expected_scaled_throughput = int(expected_throughput / THROUGHPUT_MULTIPLIER)
        expected_tag_value = '{}:{}'.format(collections[0]['_rid'], expected_scaled_throughput)
        self.assertEqual(expected_tag_value, tag_value)


class CosmosDBFirewallFilterTest(BaseTest):

    def test_query_firewall_disabled(self):
        resource = {'properties': {'ipRules': get_ip_rules(''),
                                   'isVirtualNetworkFilterEnabled': False}}
        expected = IPSet(['0.0.0.0/0'])
        self.assertEqual(expected, self._get_filter()._query_rules(resource))

    def test_query_block_everything(self):
        resource = {'properties': {'ipRules': get_ip_rules(''),
                                   'isVirtualNetworkFilterEnabled': True}}
        expected = IPSet()
        self.assertEqual(expected, self._get_filter()._query_rules(resource))

    def test_query_regular(self):
        resource = {'properties': {'ipRules': get_ip_rules('10.0.0.0/16,8.8.8.8'),
                                   'isVirtualNetworkFilterEnabled': False}}
        expected = IPSet(['10.0.0.0/16', '8.8.8.8'])
        self.assertEqual(expected, self._get_filter()._query_rules(resource))

    def test_query_regular_plus_portal(self):
        extra = ','.join(PORTAL_IPS)
        resource = {'properties': {'ipRules': get_ip_rules(extra + ',10.0.0.0/16,8.8.8.8'),
                                   'isVirtualNetworkFilterEnabled': False}}
        expected = IPSet(['10.0.0.0/16', '8.8.8.8'])
        self.assertEqual(expected, self._get_filter()._query_rules(resource))

    def test_query_regular_plus_cloud(self):
        extra = ', '.join(AZURE_CLOUD_IPS)
        resource = {'properties': {'ipRules': get_ip_rules(extra + ',10.0.0.0/16,8.8.8.8'),
                                   'isVirtualNetworkFilterEnabled': False}}
        expected = IPSet(['10.0.0.0/16', '8.8.8.8'])
        self.assertEqual(expected, self._get_filter()._query_rules(resource))

    def test_query_regular_plus_portal_cloud(self):
        extra = ','.join(PORTAL_IPS + AZURE_CLOUD_IPS)
        resource = {'properties': {'ipRules': get_ip_rules(extra + ',10.0.0.0/16,8.8.8.8'),
                                   'isVirtualNetworkFilterEnabled': False}}
        expected = IPSet(['10.0.0.0/16', '8.8.8.8'])
        self.assertEqual(expected, self._get_filter()._query_rules(resource))

    def test_query_regular_plus_partial_cloud(self):
        extra = ','.join(PORTAL_IPS[1:])
        resource = {'properties': {'ipRules': get_ip_rules(extra + ',10.0.0.0/16,8.8.8.8'),
                                   'isVirtualNetworkFilterEnabled': False}}
        expected = IPSet(['10.0.0.0/16', '8.8.8.8'] + PORTAL_IPS[1:])
        self.assertEqual(expected, self._get_filter()._query_rules(resource))

    def test_query_regular_plus_legacy_portal(self):
        extra = ','.join(LEGACY_PORTAL_IPS)
        resource = {'properties': {'ipRules': get_ip_rules(extra + ',10.0.0.0/16,8.8.8.8'),
                                   'isVirtualNetworkFilterEnabled': False}}
        expected = IPSet(['10.0.0.0/16', '8.8.8.8'])
        self.assertEqual(expected, self._get_filter()._query_rules(resource))

    def test_query_regular_plus_both_portal(self):
        extra = ','.join(PORTAL_IPS + LEGACY_PORTAL_IPS)
        resource = {'properties': {'ipRules': get_ip_rules(extra + ',10.0.0.0/16,8.8.8.8'),
                                   'isVirtualNetworkFilterEnabled': False}}
        expected = IPSet(['10.0.0.0/16', '8.8.8.8'])
        self.assertEqual(expected, self._get_filter()._query_rules(resource))

    def test_query_regular_plus_partial_legacy_portal(self):
        extra = ','.join(LEGACY_PORTAL_IPS[1:])
        resource = {'properties': {'ipRules': get_ip_rules(extra + ',10.0.0.0/16,8.8.8.8'),
                                   'isVirtualNetworkFilterEnabled': False}}
        expected = IPSet(['10.0.0.0/16', '8.8.8.8'] + LEGACY_PORTAL_IPS[1:])
        self.assertEqual(expected, self._get_filter()._query_rules(resource))

    def _get_filter(self, mode='equal'):
        data = {mode: ['10.0.0.0/8', '127.0.0.1']}
        return CosmosDBFirewallRulesFilter(data, Mock())


class CosmosDBFirewallBypassFilterTest(BaseTest):

    scenarios = [
        [get_ip_rules(''), False, ['AzureCloud', 'Portal']],
        [get_ip_rules(''), True, []],
        [get_ip_rules('1.0.0.0'), True, []],
        [get_ip_rules(','.join(AZURE_CLOUD_IPS)), False, ['AzureCloud']],
        [get_ip_rules(','.join(PORTAL_IPS)), False, ['Portal']],
        [get_ip_rules(','.join(AZURE_CLOUD_IPS + PORTAL_IPS)), False, ['AzureCloud', 'Portal']],
        [get_ip_rules(','.join(AZURE_CLOUD_IPS + ['10.0.0.8'])), False, ['AzureCloud']],
        [get_ip_rules(','.join(PORTAL_IPS + ['10.0.0.8'])), False, ['Portal']],
        [get_ip_rules(','.join(AZURE_CLOUD_IPS + PORTAL_IPS + ['10.0.0.8'])), False,
         ['AzureCloud', 'Portal']],
        [get_ip_rules(','.join(LEGACY_PORTAL_IPS)), False, ['Portal']],
        [get_ip_rules(','.join(AZURE_CLOUD_IPS + LEGACY_PORTAL_IPS + ['10.0.0.8'])), False,
         ['AzureCloud', 'Portal']],
        [get_ip_rules(','.join(PORTAL_IPS + LEGACY_PORTAL_IPS)), False, ['Portal']],
        [get_ip_rules(','.join(PORTAL_IPS[1:] + ['10.0.0.8'])), False, []],
        [get_ip_rules(','.join(LEGACY_PORTAL_IPS[1:] + ['10.0.0.8'])), False, []],
    ]

    @parameterized.expand(scenarios)
    def test_run(self, ip_range, vnet_filter_enabled, expected):
        resource = {'properties': {'ipRules': ip_range,
                                   'isVirtualNetworkFilterEnabled': vnet_filter_enabled}}
        f = CosmosFirewallBypassFilter({'mode': 'equal', 'list': []}, Mock())
        self.assertEqual(expected, f._query_bypass(resource))


class CosmosDBPortalIpsTest(BaseTest):
    resource_group = 'test_cosmosdb-firewall'
    recording_resource_group = resource_group
    other_ip = '1.2.3.4'
    sql = {'kind': 'GlobalDocumentDB', 'capabilities': []}
    mongo = {'kind': 'MongoDB', 'capabilities': []}
    cassandra = {'kind': 'GlobalDocumentDB', 'capabilities': [{'name': 'EnableCassandra'}]}

    def _account(self, api, ips):
        return {'name': 'cctestcosmosdb',
                'resourceGroup': 'test_rg',
                'kind': api['kind'],
                'properties': {'ipRules': get_ip_rules(','.join(ips + [self.other_ip])),
                               'capabilities': api['capabilities'],
                               'isVirtualNetworkFilterEnabled': False,
                               'readLocations': []}}

    def _policy(self, filters=(), actions=()):
        return self.load_policy({
            'name': 'test-cosmosdb-portal-bypass',
            'resource': 'azure.cosmosdb',
            'filters': [{'type': 'value',
                         'key': 'resourceGroup',
                         'value': self.resource_group},
                        *filters],
            'actions': list(actions),
        })

    @parameterized.expand([
        ('sql', sql, PORTAL_IPS, ['Portal']),
        ('mongo', mongo, PORTAL_IPS + MONGO_PORTAL_IPS, ['Portal']),
        ('mongo_missing_mongo_ips', mongo, PORTAL_IPS, []),
        ('mongo_legacy', mongo, LEGACY_PORTAL_IPS, ['Portal']),
        ('cassandra', cassandra, PORTAL_IPS + CASSANDRA_PORTAL_IPS, ['Portal']),
        ('cassandra_missing_cassandra_ips', cassandra, PORTAL_IPS, []),
        ('cassandra_with_mongo_ips', cassandra, PORTAL_IPS + MONGO_PORTAL_IPS, []),
    ])
    def test_bypass_filter(self, _name, api, ips, expected):
        f = CosmosFirewallBypassFilter({'mode': 'equal', 'list': []}, Mock())
        assert f._query_bypass(self._account(api, ips)) == expected

    @parameterized.expand([
        ('mongo', mongo, PORTAL_IPS + MONGO_PORTAL_IPS, []),
        ('cassandra', cassandra, PORTAL_IPS + CASSANDRA_PORTAL_IPS, []),
        ('mongo_missing_mongo_ips', mongo, PORTAL_IPS, PORTAL_IPS),
        ('sql_with_mongo_ips', sql, PORTAL_IPS + MONGO_PORTAL_IPS, MONGO_PORTAL_IPS),
    ])
    def test_rules_filter(self, _name, api, ips, leftover):
        f = CosmosDBFirewallRulesFilter({'equal': [self.other_ip]}, Mock())
        assert f._query_rules(self._account(api, ips)) == IPSet([self.other_ip, *leftover])

    @parameterized.expand([
        ('sql', sql, [], {'bypass-rules': ['Portal']}, PORTAL_IPS),
        ('mongo', mongo, [], {'bypass-rules': ['Portal']}, PORTAL_IPS + MONGO_PORTAL_IPS),
        ('cassandra', cassandra, [], {'bypass-rules': ['Portal']},
         PORTAL_IPS + CASSANDRA_PORTAL_IPS),
        ('legacy_append_keeps_legacy', sql, LEGACY_PORTAL_IPS, {'bypass-rules': ['Portal']},
         LEGACY_PORTAL_IPS + PORTAL_IPS),
        ('legacy_replace_moves_to_current', sql, LEGACY_PORTAL_IPS,
         {'append': False, 'ip-rules': [other_ip]}, PORTAL_IPS),
        ('current_replace_keeps_portal', mongo, PORTAL_IPS + MONGO_PORTAL_IPS,
         {'append': False, 'ip-rules': [other_ip]}, PORTAL_IPS + MONGO_PORTAL_IPS),
        ('replace_removes_portal', sql, PORTAL_IPS,
         {'append': False, 'ip-rules': [other_ip], 'bypass-rules': []}, []),
    ])
    def test_set_firewall_rules(self, _name, api, ips, options, portal):
        action = CosmosSetFirewallAction({'type': 'set-firewall-rules', **options})
        action.append = options.get('append', True)
        action.client = Mock()

        action._process_resource(self._account(api, ips))

        sent = action.client.database_accounts.begin_create_or_update.call_args[1]
        ip_rules = sent['create_update_parameters']['properties']['ipRules']
        assert {r['ipAddressOrRange'] for r in ip_rules} == {self.other_ip, *portal}

    def test_portal_ips_go_out_in_a_stable_order(self):
        """the ips come from a set, so without sorting the request body changes run to run"""
        account = self._account(self.mongo, [])
        action = CosmosSetFirewallAction(
            {'type': 'set-firewall-rules', 'bypass-rules': ['Portal', 'AzureCloud']})
        action.append = True
        action.client = Mock()
        action._process_resource(account)

        sent = action.client.database_accounts.begin_create_or_update.call_args[1]
        ip_rules = [r['ipAddressOrRange']
                    for r in sent['create_update_parameters']['properties']['ipRules']]
        assert ip_rules == [self.other_ip,
                            *sorted(PORTAL_IPS + MONGO_PORTAL_IPS),
                            *AZURE_CLOUD_IPS]

    @parameterized.expand([
        ('absent', {}),
        ('null', {'ipRules': None, 'virtualNetworkRules': None}),
    ])
    def test_missing_rule_lists(self, _name, rules):
        """an account with no rule lists, or null ones, reads as open and can be fixed"""
        account = {'name': 'cctestcosmosdb',
                   'resourceGroup': 'test_rg',
                   'kind': 'GlobalDocumentDB',
                   'properties': {'isVirtualNetworkFilterEnabled': False,
                                  'readLocations': [],
                                  **rules}}
        rules_filter = CosmosDBFirewallRulesFilter({'equal': []}, Mock())
        assert rules_filter._query_rules(account) == IPSet(['0.0.0.0/0'])
        bypass_filter = CosmosFirewallBypassFilter({'mode': 'equal', 'list': []}, Mock())
        assert bypass_filter._query_bypass(account) == ['AzureCloud', 'Portal']

        action = CosmosSetFirewallAction({'type': 'set-firewall-rules', 'bypass-rules': ['Portal']})
        action.append = True
        action.client = Mock()
        action._process_resource(account)

        sent = action.client.database_accounts.begin_create_or_update.call_args[1]
        properties = sent['create_update_parameters']['properties']
        assert {r['ipAddressOrRange'] for r in properties['ipRules']} == set(PORTAL_IPS)
        assert properties['virtualNetworkRules'] == []

    def _cases(self, resources):
        """account name -> its firewall ips, names are cctestcosmosfw-<case>-<unique suffix>"""
        return {r['name'].split('-')[1]: {i['ipAddressOrRange'] for i in r['properties']['ipRules']}
                for r in resources}

    @arm_template('cosmosdb-firewall.json')
    @strict_cassette('portal-bypass')
    def test_portal_bypass(self):
        """cosmosdb-firewall.json has accounts with portal access on (current, legacy, mongo,
        cass) and off (none, mongobase, cassnone). provision.sh resets them before re-recording
        """
        portal = {'type': 'firewall-bypass', 'mode': 'include', 'list': ['Portal']}
        only_other_ip = {'type': 'firewall-rules', 'equal': [self.other_ip]}

        # mongobase still shows the base portal ips since it's missing the mongo ones
        assert set(self._cases(self._policy(filters=[only_other_ip]).run())) == {
            'current', 'legacy', 'mongo', 'cass', 'none', 'cassnone'}

        p = self._policy(filters=[{'not': [portal]}], actions=[
            {'type': 'set-firewall-rules', 'bypass-rules': ['Portal']}])
        operations = type(local_session(Session).client(
            'azure.mgmt.cosmosdb.CosmosDBManagementClient').database_accounts)
        begin_create_or_update = operations.begin_create_or_update
        sent = []

        def wait_for_update(client, *args, **kwargs):
            sent.append(kwargs['create_update_parameters'])
            # the action doesn't wait on its updates, so wait on each one here before
            # the next goes out. while recording, vcr can miss a request sent while
            # another thread is polling. playback skips polling so this is instant
            poller = begin_create_or_update(client, *args, **kwargs)
            poller.wait()
            return poller

        # only the accounts without portal access get picked up and fixed
        with patch.object(operations, 'begin_create_or_update', wait_for_update):
            assert set(self._cases(p.run())) == {'none', 'mongobase', 'cassnone'}
        # the cassette doesn't keep request bodies, so on playback this is the only
        # check on what each update asked for
        assert self._cases(sent) == {
            'none': {self.other_ip, *PORTAL_IPS},
            'mongobase': {self.other_ip, *PORTAL_IPS, *MONGO_PORTAL_IPS},
            'cassnone': {self.other_ip, *PORTAL_IPS, *CASSANDRA_PORTAL_IPS},
        }

        after = self._cases(self._policy(filters=[portal, only_other_ip]).run())
        assert after == {
            'current': {self.other_ip, *PORTAL_IPS},
            'legacy': {self.other_ip, *LEGACY_PORTAL_IPS},
            'mongo': {self.other_ip, *PORTAL_IPS, *MONGO_PORTAL_IPS},
            'cass': {self.other_ip, *PORTAL_IPS, *CASSANDRA_PORTAL_IPS},
            'none': {self.other_ip, *PORTAL_IPS},
            'mongobase': {self.other_ip, *PORTAL_IPS, *MONGO_PORTAL_IPS},
            'cassnone': {self.other_ip, *PORTAL_IPS, *CASSANDRA_PORTAL_IPS},
        }


class CosmosDBFirewallActionTest(BaseTest):

    @patch('azure.mgmt.cosmosdb.operations._database_accounts_operations.'
           'DatabaseAccountsOperations.begin_create_or_update')
    @arm_template('cosmosdb.json')
    @cassette_name('firewall_action')
    def test_set_ip_range_filter_append(self, update_mock):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb',
            'filters': [
                {'type': 'value',
                 'key': 'name',
                 'op': 'glob',
                 'value_type': 'normalize',
                 'value': 'cctestcosmosdb*'}],
            'actions': [
                {'type': 'set-firewall-rules',
                 'append': True,
                 'ip-rules': ['11.12.13.14', '21.22.23.24']
                 }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)

        self.assertEqual(1, len(update_mock.mock_calls))
        _, args, kwargs = update_mock.mock_calls[0]

        expected = set(['11.12.13.14', '21.22.23.24', get_ext_ip()])
        expected.update(get_portal_ips() | get_legacy_portal_ips())
        actual = set([ip['ipAddressOrRange']
                      for ip in kwargs['create_update_parameters']['properties']['ipRules']])

        self.assertEqual(resources[0]['resourceGroup'], args[0])
        self.assertEqual(resources[0]['name'], args[1])
        self.assertEqual(expected, actual)

    @patch('azure.mgmt.cosmosdb.operations._database_accounts_operations.'
           'DatabaseAccountsOperations.begin_create_or_update')
    @arm_template('cosmosdb.json')
    @cassette_name('firewall_action')
    def test_set_ip_range_filter_replace(self, update_mock):
        ext_ip = get_ext_ip()
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb',
            'filters': [
                {'type': 'value',
                 'key': 'name',
                 'op': 'glob',
                 'value_type': 'normalize',
                 'value': 'cctestcosmosdb*'}],
            'actions': [
                {'type': 'set-firewall-rules',
                 'append': False,
                 'ip-rules': [ext_ip, '11.12.13.14', '21.22.23.24']
                 }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)

        self.assertEqual(1, len(update_mock.mock_calls))
        _, args, kwargs = update_mock.mock_calls[0]

        expected = set(['11.12.13.14', '21.22.23.24', ext_ip])
        expected.update(get_portal_ips())
        actual = set([ip['ipAddressOrRange']
                      for ip in kwargs['create_update_parameters']['properties']['ipRules']])

        self.assertEqual(resources[0]['resourceGroup'], args[0])
        self.assertEqual(resources[0]['name'], args[1])
        self.assertEqual(expected, actual)

    @patch('azure.mgmt.cosmosdb.operations._database_accounts_operations.'
           'DatabaseAccountsOperations.begin_create_or_update')
    @arm_template('cosmosdb.json')
    @cassette_name('firewall_action')
    def test_set_ip_range_filter_replace_bypass(self, update_mock):
        ext_ip = get_ext_ip()
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb',
            'filters': [
                {'type': 'value',
                 'key': 'name',
                 'op': 'glob',
                 'value_type': 'normalize',
                 'value': 'cctestcosmosdb*'}],
            'actions': [
                {'type': 'set-firewall-rules',
                 'append': False,
                 'bypass-rules': ['Portal', 'AzureCloud'],
                 'ip-rules': [ext_ip, '11.12.13.14', '21.22.23.24']
                 }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)

        self.assertEqual(1, len(update_mock.mock_calls))
        _, args, kwargs = update_mock.mock_calls[0]

        expected = set(['11.12.13.14', '21.22.23.24', ext_ip, get_azuredc_ip()])
        expected.update(get_portal_ips())
        actual = set([ip['ipAddressOrRange']
                      for ip in kwargs['create_update_parameters']['properties']['ipRules']])

        self.assertEqual(resources[0]['resourceGroup'], args[0])
        self.assertEqual(resources[0]['name'], args[1])
        self.assertEqual(expected, actual)

    @patch('azure.mgmt.cosmosdb.operations._database_accounts_operations.'
           'DatabaseAccountsOperations.begin_create_or_update')
    @arm_template('cosmosdb.json')
    @cassette_name('firewall_action')
    def test_set_ip_range_filter_remove_bypass(self, update_mock):
        ext_ip = get_ext_ip()
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb',
            'filters': [
                {'type': 'value',
                 'key': 'name',
                 'op': 'glob',
                 'value_type': 'normalize',
                 'value': 'cctestcosmosdb*'}],
            'actions': [
                {'type': 'set-firewall-rules',
                 'append': False,
                 'bypass-rules': [],
                 'ip-rules': [ext_ip, '21.22.23.24']
                 }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)

        self.assertEqual(1, len(update_mock.mock_calls))
        _, args, kwargs = update_mock.mock_calls[0]

        self.assertEqual(resources[0]['resourceGroup'], args[0])
        self.assertEqual(resources[0]['name'], args[1])

        expected = set(['21.22.23.24', ext_ip])
        actual = set([ip['ipAddressOrRange']
                      for ip in kwargs['create_update_parameters']['properties']['ipRules']])

        self.assertEqual(expected, actual)

    @patch('azure.mgmt.cosmosdb.operations._database_accounts_operations.'
           'DatabaseAccountsOperations.begin_create_or_update')
    @arm_template('cosmosdb.json')
    @cassette_name('firewall_action')
    def test_set_vnet_append(self, update_mock):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb',
            'filters': [
                {'type': 'value',
                 'key': 'name',
                 'op': 'glob',
                 'value_type': 'normalize',
                 'value': 'cctestcosmosdb*'}],
            'actions': [
                {'type': 'set-firewall-rules',
                 'append': True,
                 'virtual-network-rules': ['id1', 'id2'],
                 'ip-rules': ['11.12.13.14', '21.22.23.24']
                 }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)

        _, args, kwargs = update_mock.mock_calls[0]

        expected = set(['11.12.13.14', '21.22.23.24', get_ext_ip()])
        expected.update(get_portal_ips() | get_legacy_portal_ips())
        actual = set([ip['ipAddressOrRange']
                      for ip in kwargs['create_update_parameters']['properties']['ipRules']])

        self.assertEqual(resources[0]['resourceGroup'], args[0])
        self.assertEqual(resources[0]['name'], args[1])
        self.assertEqual(expected, actual)
        self.assertEqual(
            {'id1', 'id2'},
            {r.id for r in
             kwargs['create_update_parameters']['properties']['virtualNetworkRules']})


class CosmosDBThroughputActionsTest(BaseTest):
    def setUp(self, *args, **kwargs):
        super(CosmosDBThroughputActionsTest, self).setUp(*args, **kwargs)
        self.client = local_session(Session).client(
            'azure.mgmt.cosmosdb.CosmosDBManagementClient')
        sub_id = local_session(Session).get_subscription_id()[-12:]
        account_name = "cctestcosmosdb%s" % sub_id
        key = CosmosDBChildResource.get_cosmos_key(
            'test_cosmosdb', account_name, self.client, readonly=False)
        # Reuse the same cached client the resources under test go through
        # (see CosmosDBChildResource.get_cosmos_data_client) rather than
        # constructing a separate one: azure-cosmos v4 spawns a background
        # endpoint health-check on every CosmosClient construction, and a
        # second, uncached client here would race that background call
        # against whichever cassette happens to be active at the time.
        self.data_client = CosmosDBChildResource.get_cosmos_data_client(
            'https://%s.documents.azure.com:443/' % account_name, key)
        self.offer = None

    def tearDown(self, *args, **kwargs):
        super(CosmosDBThroughputActionsTest, self).tearDown(*args, **kwargs)
        if self.offer:
            self.offer['content']['offerThroughput'] = 400
            self.data_client.client_connection.ReplaceOffer(
                self.offer['_self'],
                self.offer
            )

    @cassette_name('test_replace_offer_collection_action')
    def test_replace_offer_collection_action(self):
        p = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb-collection',
            'filters': [
                {
                    'type': 'value',
                    'key': 'id',
                    'op': 'eq',
                    'value': 'cccontainer'
                },
                {
                    'type': 'offer',
                    'key': 'content.offerThroughput',
                    'op': 'eq',
                    'value': 400
                }
            ],
            'actions': [
                {
                    'type': 'replace-offer',
                    'throughput': 500
                }
            ]
        })
        collections = p.run()
        self.offer = collections[0]['c7n:offer']

        self.assertEqual(len(collections), 1)
        self._assert_offer_throughput_equals(500, collections[0]['_self'])

    @cassette_name('test_restore_throughput_state_updates_throughput_from_tag')
    def test_restore_throughput_state_updates_throughput_from_tag(self):

        p1 = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb-collection',
            'filters': [
                {
                    'type': 'value',
                    'key': 'id',
                    'op': 'eq',
                    'value': 'cccontainer'
                }
            ],
            'actions': [
                {
                    'type': 'save-throughput-state',
                    'state-tag': 'test-restore-throughput'
                }
            ]
        })

        collections = p1.run()
        self.assertEqual(len(collections), 1)

        collection_offer = collections[0]['c7n:offer']
        self.offer = collection_offer

        throughput_to_restore = collection_offer['content']['offerThroughput']

        collection_offer['content']['offerThroughput'] = throughput_to_restore + 100

        self.data_client.client_connection.ReplaceOffer(
            collection_offer['_self'],
            collection_offer
        )

        self._assert_offer_throughput_equals(throughput_to_restore + 100, collections[0]['_self'])

        p2 = self.load_policy({
            'name': 'test-azure-cosmosdb',
            'resource': 'azure.cosmosdb-collection',
            'filters': [
                {
                    'type': 'value',
                    'key': 'id',
                    'op': 'eq',
                    'value': 'cccontainer'
                },
            ],
            'actions': [
                {
                    'type': 'restore-throughput-state',
                    'state-tag': 'test-restore-throughput'
                }
            ]
        })

        collections = p2.run()

        self.assertEqual(len(collections), 1)
        self._assert_offer_throughput_equals(throughput_to_restore, collections[0]['_self'])

    def _assert_offer_throughput_equals(self, throughput, resource_self):
        self.sleep_in_live_mode()
        offers = self.data_client.client_connection.ReadOffers()
        offer = next((o for o in offers if o['resource'] == resource_self), None)
        self.assertIsNotNone(offer)
        self.assertEqual(throughput, offer['content']['offerThroughput'])
