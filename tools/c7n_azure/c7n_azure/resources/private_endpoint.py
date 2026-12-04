# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

from msrestazure.tools import parse_resource_id

from c7n.exceptions import PolicyExecutionError, PolicyValidationError
from c7n.utils import type_schema
from c7n_azure.actions.base import AzureBaseAction
from c7n_azure.provider import resources
from c7n_azure.resources.arm import ArmResourceManager

# Azure renames the connection on the target side to '<resourceName>.<guid>', so
# this name is never read back and only has to be stable within the endpoint.
CONNECTION_NAME = 'c7n'

# Microsoft.Network/privateEndpoints names are 2-64 characters, unique per
# resource group.
MAX_ENDPOINT_NAME = 64

# Azure allows exactly one DNS zone group per endpoint, so its name is fixed.
DNS_ZONE_GROUP_NAME = 'default'


@resources.register('private-endpoint')
class PrivateEndpoint(ArmResourceManager):
    """Private Endpoint Resource

    A private endpoint is a network interface in one of your subnets that
    reaches a target resource over the Azure backbone instead of the internet.
    It carries no traffic until the target's owner approves the connection, so
    an endpoint sitting at ``Pending`` is doing nothing.

    It also records which sub-resource it covers, in
    ``properties.privateLinkServiceConnections[].properties.groupIds``, which
    the connection list on the target does not always give you.

    :example:

    Find private endpoints still waiting on approval.

    .. code-block:: yaml

        policies:
          - name: private-endpoints-pending-approval
            resource: azure.private-endpoint
            filters:
              - type: value
                key: >-
                  properties.privateLinkServiceConnections[].properties.privateLinkServiceConnectionState.status
                op: contains
                value: Pending

    """

    class resource_type(ArmResourceManager.resource_type):
        doc_groups = ['Networking']

        service = 'azure.mgmt.network'
        client = 'NetworkManagementClient'
        enum_spec = ('private_endpoints', 'list_by_subscription', None)
        default_report_fields = (
            'name',
            'location',
            'resourceGroup',
        )
        resource_type = 'Microsoft.Network/privateEndpoints'


def build_private_endpoint(target_id: str, subnet_id: str, location: str,
                           group_id: str) -> dict:
    """Build the request body for an endpoint pointing at a resource.

    Split out so a unit test can check it, because cassettes match on method
    and URL and never look at the body, so a wrong subnet, target or group id
    replays green.

    ``location`` is the subnet's vnet's region, not the target's. The endpoint
    has to sit with the vnet and the target can be somewhere else.
    """
    return {
        'location': location,
        'properties': {
            'subnet': {'id': subnet_id},
            'privateLinkServiceConnections': [{
                'name': CONNECTION_NAME,
                'properties': {
                    'privateLinkServiceId': target_id,
                    'groupIds': [group_id],
                },
            }],
        },
    }


def build_dns_zone_group(zone_id: str) -> dict:
    """Build the request body for an endpoint's private DNS zone group.

    Each config needs a name of its own. The REST sample leaves it out and the
    write comes back ``InvalidRequestFormat: item.Name is null``. The zone name
    with its dots swapped for hyphens is what the portal picks, and it stays
    unique if more zones ever go in one group.
    """
    return {
        'properties': {
            'privateDnsZoneConfigs': [{
                'name': zone_id.rsplit('/', 1)[-1].replace('.', '-'),
                'properties': {'privateDnsZoneId': zone_id},
            }],
        },
    }


def build_endpoint_name(resource_name: str, group_id: str) -> str:
    """Derive a stable endpoint name for a resource and sub-resource.

    It has to come out the same every run. Writing the same name again updates
    in place and costs nothing, but a generated name would add a second billed
    endpoint every run, and a truncated one could point at a resource that only
    shares a name prefix. So this raises rather than cutting the name short.
    """
    name = f'c7n-{resource_name}-{group_id}'
    if len(name) > MAX_ENDPOINT_NAME:
        raise PolicyExecutionError(
            f"set-private-endpoint derived the name '{name}' "
            f"({len(name)} characters), over the {MAX_ENDPOINT_NAME} character "
            f"limit for a private endpoint. Set 'name' on the action to choose "
            f"a shorter one.")
    return name


class SetPrivateEndpointAction(AzureBaseAction):
    """Create a private endpoint pointing at the matched resource.

    Name the subnet as ``vnet`` and ``subnet`` under ``network-resource-group``,
    or as a full ``subnet-id`` if you have one to hand. The zone goes the same
    two ways, ``private-dns-zone`` or ``private-dns-zone-id``. An endpoint has to
    go in the same subscription as its virtual network, so a ``subnet-id``
    pointing somewhere else is rejected.

    ``name`` renames the endpoint, which only makes sense for a policy matching
    one resource. Several resources under one name would each overwrite the
    last, so that is rejected too.

    Each resource that supports this sets its own ``group_id``, so a policy only
    has to name the subnet. Set ``group-id`` yourself to reach a different
    sub-resource.

    The endpoint is named ``c7n-<resource>-<group id>`` and lands in the matched
    resource's resource group, unless you set ``name`` or ``resource-group``.
    Running the policy again rewrites that same endpoint instead of adding
    another one.

    A zone is optional but you usually want one, because without it the endpoint
    gets a private IP that nothing resolves to. Every client in a vnet linked to
    that zone starts using the private IP straight away.
    ``requiredZoneNames`` on the target's ``privateLinkResources`` says which
    zone matches the sub-resource.

    The connection is approved as it is created if you hold
    ``privateEndpointConnectionsApproval/action`` on the target. Without that it
    lands ``Pending`` and carries no traffic, and the action warns rather than
    failing the run.

    Private endpoints are billed, so pair a broad policy with ``max-resources``.

    :example:

    Give every Key Vault a private endpoint, with DNS.

    .. code-block:: yaml

        policies:
          - name: keyvault-private-endpoint
            resource: azure.keyvault
            filters:
              - not:
                - type: value
                  key: properties.privateEndpointConnections
                  value: not-null
            actions:
              - type: set-private-endpoint
                network-resource-group: net
                vnet: vnet1
                subnet: endpoints
                private-dns-zone: privatelink.vaultcore.azure.net
    """

    schema = type_schema(
        'set-private-endpoint',
        **{
            # The subnet is either a full id or vnet plus subnet under
            # network-resource-group. Same for the zone.
            'subnet-id': {'type': 'string'},
            'vnet': {'type': 'string', 'minLength': 1},
            'subnet': {'type': 'string', 'minLength': 1},
            'private-dns-zone-id': {'type': 'string'},
            'private-dns-zone': {'type': 'string', 'minLength': 1},
            'network-resource-group': {'type': 'string', 'minLength': 1},
            'group-id': {'type': 'string', 'minLength': 1},
            'name': {
                'type': 'string',
                'minLength': 2,
                'maxLength': MAX_ENDPOINT_NAME,
                'pattern': '^[a-zA-Z0-9][a-zA-Z0-9._-]*[a-zA-Z0-9_]$',
            },
            'resource-group': {'type': 'string', 'minLength': 1},
        }
    )
    schema_alias = True

    permissions = (
        'Microsoft.Network/privateEndpoints/write',
        'Microsoft.Network/virtualNetworks/subnets/join/action',
        # _prepare_processing reads the vnet to find the subnet's region.
        'Microsoft.Network/virtualNetworks/read',
        # Only needed when private-dns-zone-id is set.
        'Microsoft.Network/privateEndpoints/privateDnsZoneGroups/write',
        'Microsoft.Network/privateDnsZones/join/action',
    )

    # Subclasses name the target's private link sub-resource, e.g. 'vault'.
    group_id = None

    def process(self, resources, event=None):
        # Every resource would PUT the same endpoint name and replace the one
        # before it, leaving only the last resource with an endpoint while the
        # run still reports success for all of them.
        if self.data.get('name') and len(resources) > 1:
            raise PolicyExecutionError(
                f"set-private-endpoint name applies to one resource, but "
                f"{len(resources)} matched. Leave name out to get "
                f"c7n-<resource>-<group id> for each of them.")
        return super().process(resources, event)

    def validate(self):
        self._validate_id('subnet-id', 'microsoft.network', 'virtualnetworks', 'subnets')
        self._validate_id('private-dns-zone-id', 'microsoft.network', 'privatednszones')

        named = {f for f in ('vnet', 'subnet') if self.data.get(f)}
        if self.data.get('subnet-id') and named:
            raise PolicyValidationError(
                "set-private-endpoint takes subnet-id or vnet and subnet, not both")
        if not self.data.get('subnet-id') and named != {'vnet', 'subnet'}:
            raise PolicyValidationError(
                "set-private-endpoint needs subnet-id, or vnet and subnet together")
        if self.data.get('private-dns-zone') and self.data.get('private-dns-zone-id'):
            raise PolicyValidationError(
                "set-private-endpoint takes private-dns-zone or private-dns-zone-id, "
                "not both")
        # The vnet is looked up once before any resource is in hand, so there is
        # no matched resource to borrow a resource group from.
        if (named or self.data.get('private-dns-zone')) \
                and not self.data.get('network-resource-group'):
            raise PolicyValidationError(
                "set-private-endpoint needs network-resource-group to go with "
                "vnet, subnet and private-dns-zone")

        if not self.data.get('group-id') and not self.group_id:
            raise PolicyValidationError(
                "set-private-endpoint needs group-id on this resource")
        return self

    def _validate_id(self, field, namespace, *types):
        """Check a resource id names exactly the type the field is for.

        A record set and its own zone parse to the same type and only differ
        further down, so walking the whole child chain is what rejects a vnet
        where a subnet is wanted, and a record set where a zone is wanted.
        """
        value = self.data.get(field)
        if value is None:
            return

        parsed = parse_resource_id(value)
        found = [(parsed.get('type'), parsed.get('name'))]
        level = 1
        while parsed.get(f'child_type_{level}'):
            found.append(
                (parsed[f'child_type_{level}'], parsed.get(f'child_name_{level}')))
            level += 1

        if (not parsed.get('subscription')
                or not parsed.get('resource_group')
                or (parsed.get('namespace') or '').lower() != namespace
                or [(found_type or '').lower() for found_type, _ in found] != list(types)
                or not all(name for _, name in found)):
            raise PolicyValidationError(
                f"set-private-endpoint {field} must be a full "
                f"{'/'.join((namespace,) + types)} resource id, got: {value}")

    def _network_id(self, *segments):
        """Build a Microsoft.Network id under the subscription being run."""
        return (f"/subscriptions/{self.subscription_id}"
                f"/resourceGroups/{self.data['network-resource-group']}"
                f"/providers/Microsoft.Network/{'/'.join(segments)}")

    def _prepare_processing(self):
        self.client = self.manager.get_client('azure.mgmt.network.NetworkManagementClient')
        self.subscription_id = self.manager.get_session().get_subscription_id()

        self.subnet_id = self.data.get('subnet-id') or self._network_id(
            'virtualNetworks', self.data['vnet'], 'subnets', self.data['subnet'])
        self.zone_id = self.data.get('private-dns-zone-id')
        if not self.zone_id and self.data.get('private-dns-zone'):
            self.zone_id = self._network_id(
                'privateDnsZones', self.data['private-dns-zone'])

        subnet = parse_resource_id(self.subnet_id)
        # "The private endpoint must be deployed in the same region and
        # subscription as the virtual network." The client only reaches the
        # subscription the policy runs against, so a subnet anywhere else would
        # be looked for in the wrong one.
        if (subnet.get('subscription') or '').lower() != self.subscription_id.lower():
            raise PolicyExecutionError(
                f"set-private-endpoint subnet-id is in subscription "
                f"{subnet.get('subscription')}, but an endpoint goes in the same "
                f"subscription as its virtual network, which is "
                f"{self.subscription_id}")

        # The endpoint has to sit in the subnet's region and the subnet id does
        # not carry one. The subnet is fixed by the policy, so this is one
        # lookup per chunk of resources rather than one per resource.
        self.location = self.client.virtual_networks.get(
            subnet['resource_group'], subnet['name']).location

    def _process_resources(self, resources, event):
        # AzureBaseAction logs and swallows per-resource errors outside pytest,
        # so a policy would report success with nothing created. Work through
        # the rest of the chunk, then raise one error naming every failure.
        self._prepare_processing()
        failures = []
        for r in resources:
            try:
                self._log_modified_resource(r, self._process_resource(r))
            except Exception as e:
                self.log.exception(f"{self.type} failed for '{r['name']}'.",
                                   extra=self._get_action_log_metadata(r))
                failures.append(f"'{r['name']}': {e}")
        if failures:
            raise PolicyExecutionError(
                f"{self.type} failed for {len(failures)} resource(s): "
                f"{'; '.join(failures)}")

    def handle_exceptions(self, exceptions):
        # Each parallel chunk raises its own aggregated error, so report all of them.
        if len(exceptions) == 1:
            raise exceptions[0]
        raise PolicyExecutionError('; '.join(str(e) for e in exceptions))

    def _process_resource(self, resource):
        group_id = self.data.get('group-id') or self.group_id
        name = self.data.get('name') or build_endpoint_name(resource['name'], group_id)
        resource_group = self.data.get('resource-group') or resource['resourceGroup']

        endpoint = self.client.private_endpoints.begin_create_or_update(
            resource_group,
            name,
            build_private_endpoint(
                resource['id'], self.subnet_id, self.location, group_id),
        ).result()

        zone_id = self.zone_id
        if zone_id:
            self.client.private_dns_zone_groups.begin_create_or_update(
                resource_group, name, DNS_ZONE_GROUP_NAME,
                build_dns_zone_group(zone_id),
            ).result()

        # The create response carries the connection state, so no second read.
        connection = endpoint.private_link_service_connections[0]
        status = connection.private_link_service_connection_state.status
        if status != 'Approved':
            self.log.warning(
                f"private endpoint '{name}' for '{resource['name']}' is {status} and "
                f"carries no traffic until the target's owner approves it",
                extra=self._get_action_log_metadata(resource))

        return f"created private endpoint '{name}' for '{group_id}' ({status})"
