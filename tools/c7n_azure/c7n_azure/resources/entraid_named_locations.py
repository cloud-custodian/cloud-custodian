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

# Properties Microsoft Graph documents as updatable, keyed by named location
# subtype. The subtype fixes both the discriminator the request body must carry
# and the properties Graph will accept, so a new subtype is one entry here: the
# action's schema and its runtime check are both derived from this table.
#
# Graph also has privateLinkNamedLocation and compliantNetworkNamedLocation.
# Neither documents updatable properties, so they are deliberately absent and
# the action skips them rather than guessing at a request body.
NAMED_LOCATION_PROPERTIES = {
    '#microsoft.graph.ipNamedLocation': {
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
    '#microsoft.graph.countryNamedLocation': {
        'displayName': {'type': 'string'},
        'countriesAndRegions': {
            'type': 'array',
            'minItems': 1,
            'items': {'type': 'string'},
        },
        'includeUnknownCountriesAndRegions': {'type': 'boolean'},
    },
}

NAMED_LOCATIONS_ENDPOINT = 'identity/conditionalAccess/namedLocations'


def named_location_create_schema():
    """Schema for a whole named location body, for creating one.

    Derived from NAMED_LOCATION_PROPERTIES so a new subtype needs no second
    edit. Unlike update, the discriminator is required in the policy because
    there is no matched resource to read it off, and Graph requires the
    subtype's own collection property on create.
    """
    branches = []
    for odata_type, properties in NAMED_LOCATION_PROPERTIES.items():
        collections = [k for k, v in properties.items() if v.get('type') == 'array']
        branches.append({
            'type': 'object',
            'additionalProperties': False,
            'required': ['@odata.type', 'displayName'] + collections,
            'properties': dict(
                properties, **{'@odata.type': {'enum': [odata_type]}}),
        })
    return {'anyOf': branches}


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
        enum_spec = ('identity/conditionalAccess/namedLocations', 'list', None)
        detail_spec = ('identity/conditionalAccess/namedLocations', 'get', 'id')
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
            response = self.make_graph_request('identity/conditionalAccess/namedLocations')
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


# BaseAction, not AzureBaseAction: AzureBaseAction logs and swallows per-resource
# errors outside pytest, so a tenant where every PATCH is refused would report
# success with the locations unchanged. Same reasoning as vnet.py SetFlowLog,
# which overrides _process_resources to get back the behaviour below. Its
# threading and its resource-group log line buy nothing for a Graph resource.
@EntraIDNamedLocation.action_registry.register('update')
class UpdateNamedLocation(BaseAction):
    """Update an EntraID named location through Microsoft Graph.

    Property names follow the Microsoft Graph named location resource. Only
    supplied properties are updated; anything left out keeps its current value.
    Works on both IP-based and country-based named locations.

    A location whose type does not accept a supplied property is skipped and
    logged; add a ``location-type`` filter to target one kind. Graph accepts a
    property the subtype does not have and silently ignores it, returning
    success, so without the skip an update would report that it had changed
    something it had not.

    ``ipRanges`` and ``countriesAndRegions`` replace the whole collection: Graph
    keeps only what the request carries, so an entry left out is removed. Omit
    them to leave the existing entries alone.

    ``isTrusted`` tells Conditional Access it may relax controls for that
    network.

    Permissions: Policy.Read.All and Policy.ReadWrite.ConditionalAccess

    :example:

    Trust one named location the organization has approved:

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

    :example:

    Stop counting unknown countries as part of a country named location:

    .. code-block:: yaml

        policies:
          - name: exclude-unknown-countries
            resource: azure.entraid-named-location
            filters:
              - type: location-type
                location-type: countryNamedLocation
              - type: value
                key: includeUnknownCountriesAndRegions
                value: true
            actions:
              - type: update
                properties:
                  includeUnknownCountriesAndRegions: false
    """

    schema = type_schema(
        'update',
        required=['properties'],
        # anyOf rather than oneOf: displayName is valid on both subtypes and so
        # matches both branches, which oneOf rejects. Each branch sets
        # additionalProperties false, so a body mixing IP and country
        # properties matches neither and is refused at policy load.
        properties={'anyOf': [
            {
                'type': 'object',
                'minProperties': 1,
                'additionalProperties': False,
                'properties': subtype_properties,
            }
            for subtype_properties in NAMED_LOCATION_PROPERTIES.values()
        ]},
    )
    permissions = ('Policy.Read.All', 'Policy.ReadWrite.ConditionalAccess')

    def validate(self):
        # c7n accepts a bare action name as shorthand, which bypasses the
        # schema's required properties, so this is the only place a policy
        # written as "actions: [update]" can be refused.
        if not self.data.get('properties'):
            raise PolicyValidationError(
                f"update action requires 'properties' on {self.manager.data}")
        return self

    def process(self, resources):
        properties = self.data['properties']
        supplied = set(properties)
        changed = sorted(supplied)
        failed = []

        for resource in resources:
            location_id = resource.get('id')
            odata_type = resource.get('@odata.type', '')
            updatable = NAMED_LOCATION_PROPERTIES.get(odata_type)

            if updatable is None:
                log.warning(
                    f"Skipping named location {location_id}: "
                    f"unsupported type {odata_type or 'unknown'}")
                continue

            unsupported = supplied - updatable.keys()
            if unsupported:
                log.warning(
                    f"Skipping named location {location_id}: "
                    f"{odata_type} does not accept {sorted(unsupported)}")
                continue

            body = dict(properties)
            # Graph requires the subtype discriminator in the body of every PATCH
            body['@odata.type'] = odata_type

            try:
                self.manager.make_graph_request(
                    f"{NAMED_LOCATIONS_ENDPOINT}/{location_id}",
                    method='PATCH', data=body)
            except (requests.exceptions.RequestException, ValueError):
                # Keep going: one rejected location should not strand the rest
                log.exception(f"Failed to update named location {location_id}")
                failed.append(str(location_id))
                continue

            log.info(f"Updated named location {location_id}: {changed}")

        if failed:
            raise PolicyExecutionError(
                f"Failed to update named locations: {', '.join(failed)}")
