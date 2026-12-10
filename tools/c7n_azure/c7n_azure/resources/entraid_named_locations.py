# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

import logging

import requests

from c7n.actions import BaseAction
from c7n.exceptions import PolicyExecutionError, PolicyValidationError
from c7n.filters import Filter, ValueFilter
from c7n.utils import type_schema
from c7n_azure.provider import resources
from c7n_azure.graph_utils import GraphResourceManager, GraphTypeInfo, GraphSource

log = logging.getLogger('custodian.azure.entraid.named_locations')

# Properties Microsoft Graph documents as updatable, and the properties Graph
# requires when creating one, by named location subtype. A new writable subtype
# is one entry here; both action schemas and the update action's runtime check
# are derived from it.
#
# Graph also has privateLinkNamedLocation and compliantNetworkNamedLocation.
# Neither documents updatable properties, so they are deliberately absent and
# the update action skips them rather than guessing at a request body.
NAMED_LOCATION_SUBTYPES = {
    '#microsoft.graph.ipNamedLocation': {
        'create_required': ('displayName', 'ipRanges'),
        'properties': {
            'displayName': {'type': 'string'},
            'isTrusted': {'type': 'boolean'},
            'ipRanges': {
                'type': 'array',
                'minItems': 1,
                'items': {
                    'type': 'object',
                    'required': ['@odata.type', 'cidrAddress'],
                    'additionalProperties': False,
                    'properties': {
                        '@odata.type': {'enum': [
                            '#microsoft.graph.iPv4CidrRange',
                            '#microsoft.graph.iPv6CidrRange',
                        ]},
                        'cidrAddress': {'type': 'string'},
                    },
                },
            },
        },
    },
    '#microsoft.graph.countryNamedLocation': {
        'create_required': ('displayName', 'countriesAndRegions'),
        'properties': {
            'displayName': {'type': 'string'},
            'countriesAndRegions': {
                'type': 'array',
                'minItems': 1,
                'items': {'type': 'string'},
            },
            'includeUnknownCountriesAndRegions': {'type': 'boolean'},
        },
    },
}

NAMED_LOCATIONS_ENDPOINT = 'identity/conditionalAccess/namedLocations'

# anyOf rather than oneOf: displayName is valid on both subtypes and so matches
# both branches, which oneOf rejects.
NAMED_LOCATION_UPDATE_SCHEMA = {'anyOf': [
    {
        'type': 'object',
        'minProperties': 1,
        'additionalProperties': False,
        'properties': subtype['properties'],
    }
    for subtype in NAMED_LOCATION_SUBTYPES.values()
]}

# A whole named location body, for creating one. The discriminator is required
# here because there is no matched resource to read it off.
NAMED_LOCATION_CREATE_SCHEMA = {'anyOf': [
    {
        'type': 'object',
        'additionalProperties': False,
        'required': ['@odata.type', *subtype['create_required']],
        'properties': {
            '@odata.type': {'enum': [odata_type]}, **subtype['properties']},
    }
    for odata_type, subtype in NAMED_LOCATION_SUBTYPES.items()
]}


@resources.register('entraid-named-location')
class EntraIDNamedLocation(GraphResourceManager):
    """EntraID Named Location resource for managing locations in Conditional Access policies.

    Named locations are trusted IP ranges or countries/regions that can be used in
    Conditional Access policies. This resource type supports querying and managing
    both IP-based and country/region-based named locations.

    Permissions:
    - Policy.Read.All for reading named locations
    - Policy.ReadWrite.ConditionalAccess for modifying named locations

    :example:

    Find all IP-based named locations:

    .. code-block:: yaml

        policies:
          - name: ip-named-locations
            resource: azure.entraid-named-location
            filters:
              - type: location-type
                location-type: ipNamedLocation

    :example:

    Find named locations containing specific IP ranges:

    .. code-block:: yaml

        policies:
          - name: specific-ip-ranges
            resource: azure.entraid-named-location
            filters:
              - type: location-type
                location-type: ipNamedLocation
              - type: value
                key: ipRanges[*].cidrAddress
                op: contains
                value: "10.0.0.0/8"
    """

    def __init__(self, ctx, data):
        super().__init__(ctx, data)
        self.source = GraphSource(self)

    class resource_type(GraphTypeInfo):
        doc_groups = ['EntraID', 'Identity']
        enum_spec = (NAMED_LOCATIONS_ENDPOINT, 'list', None)
        detail_spec = (NAMED_LOCATIONS_ENDPOINT, 'get', 'id')
        id = 'id'
        name = 'displayName'
        date = 'createdDateTime'
        default_report_fields = (
            'displayName',
            'createdDateTime',
            'modifiedDateTime',
            'id'
        )
        permissions = ('Policy.Read.All',)

    def get_graph_resources(self):
        """Get named locations from Microsoft Graph API."""
        try:
            response = self.make_graph_request(NAMED_LOCATIONS_ENDPOINT)
            resources = response.get('value', [])

            log.debug(f"Retrieved {len(resources)} named locations from Graph API")

            # Add computed fields
            resources = self.augment(resources)

            log.debug(f"Returning {len(resources)} named locations after augmentation")
            return resources
        except Exception as e:
            log.error(f"Error retrieving EntraID named locations: {e}")
            if "Insufficient privileges" in str(e) or "403" in str(e):
                log.error(
                    "Insufficient privileges to read named locations. "
                    "Required permission: Policy.Read.All"
                )
            return []

    def augment(self, resources):
        """Augment named location resources with additional fields."""
        try:
            for resource in resources:
                # Add computed fields based on location type
                odata_type = resource.get('@odata.type', '')
                resource['c7n:IsIPLocation'] = (
                    '#microsoft.graph.ipNamedLocation' in odata_type
                )
                resource['c7n:IsCountryLocation'] = (
                    '#microsoft.graph.countryNamedLocation' in odata_type
                )

                # Add total IP ranges count for IP-based locations
                if resource['c7n:IsIPLocation']:
                    ip_ranges = resource.get('ipRanges', [])
                    resource['c7n:IPRangesCount'] = len(ip_ranges)

                # Add total countries count for country-based locations
                if resource['c7n:IsCountryLocation']:
                    countries = resource.get('countriesAndRegions', [])
                    resource['c7n:CountriesCount'] = len(countries)

        except Exception as e:
            log.warning(f"Failed to augment EntraID named locations: {e}")

        return resources


@EntraIDNamedLocation.filter_registry.register('location-type')
class LocationTypeFilter(Filter):
    """Filter named locations by type (IP-based or country-based).

    :example:

    Find all country-based named locations:

    .. code-block:: yaml

        policies:
          - name: country-named-locations
            resource: azure.entraid-named-location
            filters:
              - type: location-type
                location-type: countryNamedLocation
    """

    schema = type_schema('location-type',
                        **{
                            'location-type': {
                                'type': 'string',
                                'enum': ['ipNamedLocation', 'countryNamedLocation']
                            }
                        })

    def process(self, resources, event=None):
        location_type = self.data.get('location-type', 'ipNamedLocation')

        filtered = []
        for resource in resources:
            if '@odata.type' in resource:
                if location_type == 'ipNamedLocation' and resource['c7n:IsIPLocation']:
                    filtered.append(resource)
                elif location_type == 'countryNamedLocation' and resource['c7n:IsCountryLocation']:
                    filtered.append(resource)

        return filtered


@EntraIDNamedLocation.filter_registry.register('ip-range-count')
class IPRangeCountFilter(ValueFilter):
    """Filter IP-based named locations by number of IP ranges.

    This filter uses the c7n:IPRangesCount annotation added during resource augmentation.
    It supports all standard ValueFilter operators (greater-than, less-than, equal, etc.).

    :example:

    Find named locations with more than 10 IP ranges:

    .. code-block:: yaml

        policies:
          - name: large-ip-locations
            resource: azure.entraid-named-location
            filters:
              - type: location-type
                location-type: ipNamedLocation
              - type: ip-range-count
                value: 10
                op: greater-than
    """

    schema = type_schema('ip-range-count', rinherit=ValueFilter.schema)
    schema_alias = True

    def __init__(self, data, manager=None):
        # Set the key to the annotation that contains the IP ranges count
        data['key'] = 'c7n:IPRangesCount'
        super(IPRangeCountFilter, self).__init__(data, manager)

    def process(self, resources, event=None):
        # Filter out non-IP locations before applying the value filter
        ip_locations = [r for r in resources if r.get('c7n:IsIPLocation')]
        return super(IPRangeCountFilter, self).process(ip_locations, event)


@EntraIDNamedLocation.filter_registry.register('countries-count')
class CountriesCountFilter(ValueFilter):
    """Filter country-based named locations by number of countries/regions.

    This filter uses the c7n:CountriesCount annotation added during resource augmentation.
    It supports all standard ValueFilter operators (greater-than, less-than, equal, etc.).

    :example:

    Find named locations with more than 5 countries:

    .. code-block:: yaml

        policies:
          - name: multi-country-locations
            resource: azure.entraid-named-location
            filters:
              - type: location-type
                location-type: countryNamedLocation
              - type: countries-count
                value: 5
                op: greater-than
    """

    schema = type_schema('countries-count', rinherit=ValueFilter.schema)
    schema_alias = True

    def __init__(self, data, manager=None):
        # Set the key to the annotation that contains the countries count
        data['key'] = 'c7n:CountriesCount'
        super(CountriesCountFilter, self).__init__(data, manager)

    def process(self, resources, event=None):
        # Filter out non-country locations before applying the value filter
        country_locations = [r for r in resources if r.get('c7n:IsCountryLocation')]
        return super(CountriesCountFilter, self).process(country_locations, event)


# BaseAction, not AzureBaseAction: AzureBaseAction swallows per-resource errors
# outside pytest, so a tenant refusing every PATCH would report success. Its
# logging also assumes an ARM record's name and resourceGroup, which Graph has not.
@EntraIDNamedLocation.action_registry.register('update')
class UpdateNamedLocation(BaseAction):
    """Update an EntraID named location.

    Property names follow the Microsoft Graph named location resource; only
    supplied properties are updated.

    A location whose subtype does not accept a supplied property is skipped and
    logged, because Graph silently ignores a property the subtype lacks and
    still returns success. Add a ``location-type`` filter to target one kind.

    ``ipRanges`` and ``countriesAndRegions`` replace the whole collection: an
    entry left out is removed. Omit them to leave the existing entries alone.
    ``isTrusted`` tells Conditional Access it may relax controls for that
    network, and ``includeUnknownCountriesAndRegions`` decides whether IP
    addresses that map to no country count as inside a country location.

    :example:

    Mark an approved corporate network as trusted:

    .. code-block:: yaml

        policies:
          - name: trust-corporate-network
            resource: azure.entraid-named-location
            filters:
              - type: value
                key: displayName
                value: Corporate trusted network
              - type: value
                key: isTrusted
                value: false
            actions:
              - type: update
                properties:
                  isTrusted: true
    """

    schema = type_schema(
        'update',
        required=['properties'],
        properties=NAMED_LOCATION_UPDATE_SCHEMA,
    )
    permissions = ('Policy.Read.All', 'Policy.ReadWrite.ConditionalAccess')

    def validate(self):
        # A bare "actions: [update]" bypasses the schema's required properties,
        # so this is the only place it can be refused.
        if not self.data.get('properties'):
            raise PolicyValidationError(
                f"update action requires 'properties' on {self.manager.data}")
        return self

    def process(self, resources):
        properties = self.data['properties']
        failed = []

        for resource in resources:
            location_id = resource.get('id')
            odata_type = resource.get('@odata.type', '')
            subtype = NAMED_LOCATION_SUBTYPES.get(odata_type)

            if subtype is None:
                log.warning(
                    f"Skipping named location {location_id}: "
                    f"unsupported type {odata_type or 'unknown'}")
                continue

            unsupported = properties.keys() - subtype['properties'].keys()
            if unsupported:
                log.warning(
                    f"Skipping named location {location_id}: "
                    f"{odata_type} does not accept {sorted(unsupported)}")
                continue

            try:
                self.manager.make_graph_request(
                    f"{NAMED_LOCATIONS_ENDPOINT}/{location_id}",
                    method='PATCH',
                    # Graph requires the subtype discriminator on every PATCH
                    data={**properties, '@odata.type': odata_type})
            except requests.exceptions.RequestException:
                log.exception(f"Failed to update named location {location_id}")
                failed.append(str(location_id))
                continue

            log.info(f"Updated named location {location_id}: {sorted(properties)}")

        if failed:
            raise PolicyExecutionError(
                f"Failed to update named locations: {', '.join(failed)}")
