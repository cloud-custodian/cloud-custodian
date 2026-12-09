# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

from unittest import mock

import pytest
from parameterized import parameterized

from c7n.exceptions import PolicyExecutionError, PolicyValidationError
from c7n_azure.session import Session
from c7n_azure.resources.private_endpoint import (
    build_dns_zone_group,
    build_endpoint_name,
    build_private_endpoint,
)

from ..azure_common import BaseTest, arm_template, cassette_name, strict_cassette

SUB_ID = '00000000-0000-0000-0000-000000000000'
SUB = f'/subscriptions/{SUB_ID}'
SUBNET_ID = (f'{SUB}/resourceGroups/net/providers/Microsoft.Network'
             '/virtualNetworks/vnet1/subnets/endpoints')
ZONE_ID = (f'{SUB}/resourceGroups/net/providers/Microsoft.Network'
           '/privateDnsZones/privatelink.vaultcore.azure.net')
VAULT_ID = f'{SUB}/resourceGroups/app/providers/Microsoft.KeyVault/vaults/cctestkv'

# templates/private-endpoint.json, provisioned into the resource group
# provision.sh derives from the template's name.
RECORDING_RG = 'test_private-endpoint'
VNET_NAME = 'c7n-pe-vnet'
SUBNET_NAME = 'endpoints'
ZONE_NAME = 'privatelink.vaultcore.azure.net'
EXISTING_ENDPOINT = 'c7n-pe-existing'
# The endpoint the action creates. The template does not provision it.
ACTION_ENDPOINT = 'c7n-pe-keyvault'


class PrivateEndpointSchemaTest(BaseTest):

    def test_private_endpoint_schema_validate(self) -> None:
        with self.sign_out_patch():
            policy = self.load_policy({
                'name': 'test-azure-private-endpoint',
                'resource': 'azure.private-endpoint',
            }, validate=True)
        assert policy

    def test_connection_state_filter_schema_validate(self) -> None:
        # The status lives on the endpoint as well as on the target, and only
        # the endpoint records which sub-resource the connection covers.
        with self.sign_out_patch():
            policy = self.load_policy({
                'name': 'test-azure-private-endpoint-pending',
                'resource': 'azure.private-endpoint',
                'filters': [{
                    'type': 'value',
                    'key': 'properties.privateLinkServiceConnections[].properties.'
                           'privateLinkServiceConnectionState.status',
                    'op': 'contains',
                    'value': 'Pending',
                }],
            }, validate=True)
        assert policy

    def test_inherited_arm_action_schema_validate(self) -> None:
        # ArmResourceManager registers delete/tag/lock on every ARM resource;
        # this fails if the resource stops inheriting from it.
        with self.sign_out_patch():
            policy = self.load_policy({
                'name': 'test-azure-private-endpoint-delete',
                'resource': 'azure.private-endpoint',
                'actions': ['delete'],
            }, validate=True)
        assert policy


class SetPrivateEndpointBodyTest(BaseTest):
    """The request body, which a recorded cassette cannot check.

    VCR matches on method and URL and never looks at the body, so an endpoint
    built against the wrong subnet, target or sub-resource replays green. These
    asserts are the only thing between a typo here and a policy that quietly
    builds the wrong endpoint.
    """

    def test_build_private_endpoint_body(self) -> None:
        assert build_private_endpoint(VAULT_ID, SUBNET_ID, 'eastus', 'vault') == {
            'location': 'eastus',
            'properties': {
                'subnet': {'id': SUBNET_ID},
                'privateLinkServiceConnections': [{
                    'name': 'c7n',
                    'properties': {
                        'privateLinkServiceId': VAULT_ID,
                        'groupIds': ['vault'],
                    },
                }],
            },
        }

    def test_build_dns_zone_group_body(self) -> None:
        # Azure rejects a config with no name of its own, even though the REST
        # sample omits it.
        assert build_dns_zone_group(ZONE_ID) == {
            'properties': {
                'privateDnsZoneConfigs': [{
                    'name': 'privatelink-vaultcore-azure-net',
                    'properties': {'privateDnsZoneId': ZONE_ID},
                }],
            },
        }


class SetPrivateEndpointNameTest(BaseTest):

    def test_name_is_derived_from_resource_and_group(self) -> None:
        assert build_endpoint_name('cctestkv', 'vault') == 'c7n-cctestkv-vault'

    def test_name_is_stable(self) -> None:
        # Re-PUT under the same name updates in place, so a stable name is what
        # keeps a re-run from creating a second billed endpoint.
        first = build_endpoint_name('cctestkv', 'vault')
        second = build_endpoint_name('cctestkv', 'vault')
        assert first == second

    def test_name_differs_per_sub_resource(self) -> None:
        assert build_endpoint_name('cctest', 'blob') != build_endpoint_name('cctest', 'table')

    def test_name_too_long_raises(self) -> None:
        # Truncating instead would let two resources sharing a long prefix
        # collapse onto one endpoint, and the second run would retarget it.
        with pytest.raises(PolicyExecutionError) as caught:
            build_endpoint_name('a' * 60, 'searchService')
        assert 'Set \'name\' on the action' in str(caught.value)


class SetPrivateEndpointActionSchemaTest(BaseTest):

    def test_action_schema_validate(self) -> None:
        with self.sign_out_patch():
            policy = self.load_policy({
                'name': 'test-azure-keyvault-private-endpoint',
                'resource': 'azure.keyvault',
                'actions': [{
                    'type': 'set-private-endpoint',
                    'subnet-id': SUBNET_ID,
                    'private-dns-zone-id': ZONE_ID,
                }],
            }, validate=True)
        assert policy

    def test_action_registered_on_search(self) -> None:
        with self.sign_out_patch():
            policy = self.load_policy({
                'name': 'test-azure-search-private-endpoint',
                'resource': 'azure.search',
                'actions': [{
                    'type': 'set-private-endpoint',
                    'subnet-id': SUBNET_ID,
                }],
            }, validate=True)
        assert policy

    def test_subnet_id_must_be_a_subnet(self) -> None:
        with self.sign_out_patch(), pytest.raises(PolicyValidationError) as caught:
            self.load_policy({
                'name': 'test-azure-keyvault-private-endpoint',
                'resource': 'azure.keyvault',
                'actions': [{
                    'type': 'set-private-endpoint',
                    # A vnet, not a subnet of one.
                    'subnet-id': f'{SUB}/resourceGroups/net/providers'
                                 '/Microsoft.Network/virtualNetworks/vnet1',
                }],
            }, validate=True)
        assert 'subnet-id' in str(caught.value)

    def test_dns_zone_id_must_be_a_private_dns_zone(self) -> None:
        with self.sign_out_patch(), pytest.raises(PolicyValidationError) as caught:
            self.load_policy({
                'name': 'test-azure-keyvault-private-endpoint',
                'resource': 'azure.keyvault',
                'actions': [{
                    'type': 'set-private-endpoint',
                    'subnet-id': SUBNET_ID,
                    # A public DNS zone, which resolves nothing privately.
                    'private-dns-zone-id': f'{SUB}/resourceGroups/net/providers'
                                           '/Microsoft.Network/dnsZones/example.com',
                }],
            }, validate=True)
        assert 'private-dns-zone-id' in str(caught.value)

    def test_dns_zone_id_must_not_be_a_record_set(self) -> None:
        # A record set parses with the same namespace and type as its zone, so
        # only comparing the whole chain rejects it.
        with self.sign_out_patch(), pytest.raises(PolicyValidationError) as caught:
            self.load_policy({
                'name': 'test-azure-keyvault-private-endpoint',
                'resource': 'azure.keyvault',
                'actions': [{
                    'type': 'set-private-endpoint',
                    'subnet-id': SUBNET_ID,
                    'private-dns-zone-id': f'{ZONE_ID}/A/www',
                }],
            }, validate=True)
        assert 'private-dns-zone-id' in str(caught.value)

    def test_name_pattern_rejects_leading_hyphen(self) -> None:
        with self.sign_out_patch(), pytest.raises(PolicyValidationError):
            self.load_policy({
                'name': 'test-azure-keyvault-private-endpoint',
                'resource': 'azure.keyvault',
                'actions': [{
                    'type': 'set-private-endpoint',
                    'subnet-id': SUBNET_ID,
                    'name': '-starts-with-a-hyphen',
                }],
            }, validate=True)


class SetPrivateEndpointResolutionTest(BaseTest):
    """What the action works out before it writes anything.

    A private endpoint has to go in the same subscription as its virtual
    network, so the subscription in a full id can only ever be the one c7n is
    pointed at and the short form loses nothing by leaving it out.
    """

    def _action(self, **fields):
        with self.sign_out_patch():
            policy = self.load_policy({
                'name': 'test-azure-keyvault-private-endpoint',
                'resource': 'azure.keyvault',
                'actions': [dict({'type': 'set-private-endpoint'}, **fields)],
            }, validate=True)
        return policy.resource_manager, policy.resource_manager.actions[0]

    def _prepare(self, manager, action, location='southcentralus'):
        with mock.patch.object(manager, 'get_client') as get_client, \
                mock.patch.object(Session, 'get_subscription_id', return_value=SUB_ID):
            get_client.return_value.virtual_networks.get.return_value.location = location
            action._prepare_processing()
        return get_client.return_value

    def test_short_form_resolves_to_the_full_ids(self) -> None:
        manager, action = self._action(**{
            'network-resource-group': 'net',
            'vnet': 'vnet1',
            'subnet': 'endpoints',
            'private-dns-zone': 'privatelink.vaultcore.azure.net',
        })
        self._prepare(manager, action)
        # Byte-for-byte what the long form spells out, which is why the recorded
        # cassettes replay against either.
        assert action.subnet_id == SUBNET_ID
        assert action.zone_id == ZONE_ID

    def test_long_form_still_resolves(self) -> None:
        manager, action = self._action(**{
            'subnet-id': SUBNET_ID,
            'private-dns-zone-id': ZONE_ID,
        })
        self._prepare(manager, action)
        assert action.subnet_id == SUBNET_ID
        assert action.zone_id == ZONE_ID

    def test_no_zone_leaves_it_unset(self) -> None:
        manager, action = self._action(**{'subnet-id': SUBNET_ID})
        self._prepare(manager, action)
        assert action.zone_id is None

    def test_location_is_read_from_the_vnet(self) -> None:
        # The endpoint goes in the subnet's region, and the subnet id does not
        # carry one, so this is the only place the region can come from. The
        # target's own region never reaches the body.
        manager, action = self._action(**{'subnet-id': SUBNET_ID})
        client = self._prepare(manager, action, location='westus2')
        assert action.location == 'westus2'
        client.virtual_networks.get.assert_called_once_with('net', 'vnet1')

    def test_subnet_in_another_subscription_is_rejected(self) -> None:
        # The client only reaches the subscription the policy runs against, and
        # Azure will not put an endpoint in a vnet outside it either.
        elsewhere = SUBNET_ID.replace(SUB_ID, '11111111-1111-1111-1111-111111111111')
        manager, action = self._action(**{'subnet-id': elsewhere})
        with pytest.raises(PolicyExecutionError) as caught:
            self._prepare(manager, action)
        assert '11111111-1111-1111-1111-111111111111' in str(caught.value)

    @parameterized.expand([
        ('both_subnet_forms',
         {'subnet-id': SUBNET_ID, 'vnet': 'vnet1', 'subnet': 'endpoints',
          'network-resource-group': 'net'}, 'not both'),
        ('vnet_without_subnet',
         {'network-resource-group': 'net', 'vnet': 'vnet1'}, 'together'),
        ('subnet_without_vnet',
         {'network-resource-group': 'net', 'subnet': 'endpoints'}, 'together'),
        ('neither_form', {}, 'together'),
        ('short_form_without_group',
         {'vnet': 'vnet1', 'subnet': 'endpoints'}, 'network-resource-group'),
        ('both_zone_forms',
         {'subnet-id': SUBNET_ID, 'private-dns-zone': 'z.local',
          'private-dns-zone-id': ZONE_ID}, 'not both'),
        ('short_zone_without_group',
         {'subnet-id': SUBNET_ID, 'private-dns-zone': 'z.local'},
         'network-resource-group'),
    ])
    def test_rejected(self, name: str, fields: dict, expected: str) -> None:
        with self.sign_out_patch(), pytest.raises(PolicyValidationError) as caught:
            self.load_policy({
                'name': 'test-azure-keyvault-private-endpoint',
                'resource': 'azure.keyvault',
                'actions': [dict({'type': 'set-private-endpoint'}, **fields)],
            }, validate=True)
        assert expected in str(caught.value)


class SetPrivateEndpointNameGuardTest(BaseTest):

    def _resource(self, name: str) -> dict:
        return {'id': f'{VAULT_ID}{name}', 'name': name, 'resourceGroup': 'app'}

    def test_name_across_several_resources_is_rejected(self) -> None:
        # Each would PUT the same endpoint and replace the one before it, so
        # only the last keeps an endpoint while the run reports success for all.
        with self.sign_out_patch():
            policy = self.load_policy({
                'name': 'test-azure-keyvault-private-endpoint',
                'resource': 'azure.keyvault',
                'actions': [{
                    'type': 'set-private-endpoint',
                    'subnet-id': SUBNET_ID,
                    'name': 'shared-endpoint',
                }],
            }, validate=True)
        action = policy.resource_manager.actions[0]
        with pytest.raises(PolicyExecutionError) as caught:
            action.process([self._resource('kv1'), self._resource('kv2')])
        assert '2 matched' in str(caught.value)


class SetPrivateEndpointWaitTest(BaseTest):
    """The endpoint has to finish building before the zone group is written.

    ``begin_create_or_update().result()`` waits on its own, but only while the
    SDK's poller is the one doing the waiting. A caller that hands it a poller
    which returns the first reply straight back, as test harnesses do to keep
    recordings stable, writes the zone group against an endpoint Azure is still
    building and the whole run fails.
    """

    RESOURCE = {'id': VAULT_ID, 'name': 'cctestkv', 'resourceGroup': 'app'}

    def _action(self, **fields):
        with self.sign_out_patch():
            policy = self.load_policy({
                'name': 'test-azure-keyvault-private-endpoint',
                'resource': 'azure.keyvault',
                'actions': [dict({
                    'type': 'set-private-endpoint',
                    'subnet-id': SUBNET_ID,
                }, **fields)],
            }, validate=True)
        action = policy.resource_manager.actions[0]
        # What _prepare_processing works out, which has its own tests above.
        action.client = mock.Mock()
        action.subnet_id = SUBNET_ID
        action.zone_id = fields.get('private-dns-zone-id')
        action.location = 'southcentralus'
        action.READY_INTERVAL = 0
        return action

    def _endpoint(self, state: str, status: str = 'Approved') -> mock.Mock:
        return mock.Mock(provisioning_state=state, **{
            'private_link_service_connections': [
                mock.Mock(**{'private_link_service_connection_state.status': status})],
        })

    def test_the_zone_group_waits_for_the_endpoint(self) -> None:
        action = self._action(**{'private-dns-zone-id': ZONE_ID})
        action.client.private_endpoints.get.side_effect = [
            self._endpoint('Updating'), self._endpoint('Succeeded')]

        action._process_resource(self.RESOURCE)

        watched = ('private_endpoints.begin_create_or_update',
                   'private_endpoints.get',
                   'private_dns_zone_groups.begin_create_or_update')
        calls = [c[0] for c in action.client.mock_calls if c[0] in watched]
        assert calls == [
            'private_endpoints.begin_create_or_update',
            'private_endpoints.get',
            'private_endpoints.get',
            'private_dns_zone_groups.begin_create_or_update',
        ]

    def test_the_status_comes_from_the_readback(self) -> None:
        # The create reply carries the state Azure accepted the request with, so
        # a connection it goes on to approve can read Pending there.
        action = self._action()
        action.client.private_endpoints.begin_create_or_update.return_value \
            .result.return_value = self._endpoint('Updating', status='Pending')
        action.client.private_endpoints.get.return_value = self._endpoint('Succeeded')

        assert '(Approved)' in action._process_resource(self.RESOURCE)

    def test_a_failed_endpoint_is_reported(self) -> None:
        action = self._action()
        action.client.private_endpoints.get.return_value = self._endpoint('Failed')
        with pytest.raises(PolicyExecutionError) as caught:
            action._wait_until_ready('app', 'c7n-cctestkv-vault')
        assert 'came back Failed' in str(caught.value)
        # Reported on the first read rather than waited out to the timeout.
        assert action.client.private_endpoints.get.call_count == 1

    def test_an_endpoint_that_never_finishes_times_out(self) -> None:
        action = self._action()
        action.READY_TIMEOUT = 0
        action.client.private_endpoints.get.return_value = self._endpoint('Updating')
        with pytest.raises(PolicyExecutionError) as caught:
            action._wait_until_ready('app', 'c7n-cctestkv-vault')
        assert 'still Updating' in str(caught.value)
        assert action.client.private_endpoints.get.call_count == 1


class PrivateEndpointTest(BaseTest):
    recording_resource_group = RECORDING_RG

    @arm_template('private-endpoint.json')
    @cassette_name('private_endpoint_query')
    def test_private_endpoint_query(self) -> None:
        policy = self.load_policy({
            'name': 'test-azure-private-endpoint',
            'resource': 'azure.private-endpoint',
            'filters': [
                {'type': 'value', 'key': 'resourceGroup', 'value': RECORDING_RG},
                {'type': 'value', 'key': 'name', 'value': EXISTING_ENDPOINT},
            ],
        })
        resources = policy.run()

        assert len(resources) == 1
        endpoint = resources[0]
        assert endpoint['type'] == 'Microsoft.Network/privateEndpoints'
        assert endpoint['location'] == 'southcentralus'

        connections = endpoint['properties']['privateLinkServiceConnections']
        assert len(connections) == 1
        connection = connections[0]['properties']
        # The vault's name carries a uniqueString suffix, so assert the type
        # rather than the name.
        assert '/providers/Microsoft.KeyVault/vaults/' in connection['privateLinkServiceId']
        # groupIds is the reason this resource exists: the connection list on
        # the target does not always say which sub-resource it covers.
        assert connection['groupIds'] == ['vault']
        assert connection['privateLinkServiceConnectionState']['status'] == 'Approved'


class SetPrivateEndpointTest(BaseTest):
    recording_resource_group = RECORDING_RG

    def _id(self, suffix: str) -> str:
        # Playback patches get_subscription_id to DEFAULT_SUBSCRIPTION_ID, which
        # is what the cassette was scrubbed to; recording returns the real one,
        # which is what Azure needs in the request body.
        subscription = self.session.get_subscription_id()
        return (f'/subscriptions/{subscription}/resourceGroups/{RECORDING_RG}'
                f'/providers/Microsoft.Network/{suffix}')

    @arm_template('private-endpoint.json')
    @strict_cassette('set_private_endpoint')
    def test_set_private_endpoint(self) -> None:
        subnet_id = self._id(f'virtualNetworks/{VNET_NAME}/subnets/{SUBNET_NAME}')
        zone_id = self._id(f'privateDnsZones/{ZONE_NAME}')

        policy = self.load_policy({
            'name': 'keyvault-private-endpoint',
            'resource': 'azure.keyvault',
            'filters': [
                {'type': 'value', 'key': 'resourceGroup', 'value': RECORDING_RG},
                {'tag:c7n-test': 'private-endpoint'},
            ],
            'actions': [{
                'type': 'set-private-endpoint',
                # The vault's name carries a uniqueString suffix, so the derived
                # name differs per subscription and the recorded PUT URL would
                # not match on replay. build_endpoint_name is covered by
                # SetPrivateEndpointNameTest instead.
                'name': ACTION_ENDPOINT,
                'subnet-id': subnet_id,
                'private-dns-zone-id': zone_id,
            }],
        })
        resources = policy.run()
        assert len(resources) == 1

        client = policy.resource_manager.get_client(
            'azure.mgmt.network.NetworkManagementClient')
        # The cassette holds two reads of the endpoint on purpose. The action
        # waits on the first before writing the zone group, and this is the
        # second. Trimming either one breaks playback.
        endpoint = client.private_endpoints.get(RECORDING_RG, ACTION_ENDPOINT)
        # The endpoint sits in the subnet's region, which is not read from the
        # vault.
        assert endpoint.location == 'southcentralus'
        assert endpoint.subnet.id == subnet_id

        connection = endpoint.private_link_service_connections[0]
        assert connection.private_link_service_id == resources[0]['id']
        assert connection.group_ids == ['vault']

        # Without the zone group the endpoint has a private IP that nothing
        # resolves to, so the vault's public name keeps being used.
        group = client.private_dns_zone_groups.get(
            RECORDING_RG, ACTION_ENDPOINT, 'default')
        assert [c.private_dns_zone_id for c in group.private_dns_zone_configs] == [zone_id]
