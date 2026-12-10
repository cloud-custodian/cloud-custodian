# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

import logging
import requests
import re
from urllib.parse import urlsplit

from c7n.utils import local_session, type_schema
from c7n.filters import ValueFilter
from c7n_azure.constants import MSGRAPH_RESOURCE_ID
from c7n_azure.query import QueryResourceManager, TypeInfo, TypeMeta, DescribeSource
from c7n_azure.provider import resources

log = logging.getLogger('custodian.azure.graph')

# Hosts of the published Microsoft Graph service root endpoints (global, US Government L4,
# US Government L5 (DOD) and China operated by 21Vianet):
# https://learn.microsoft.com/en-us/graph/deployments#microsoft-graph-and-graph-explorer-service-root-endpoints
GRAPH_SERVICE_ROOT_HOSTS = frozenset({
    'graph.microsoft.com',
    'graph.microsoft.us',
    'dod-graph.microsoft.us',
    'microsoftgraph.chinacloudapi.cn',
})


def is_graph_service_url(url):
    """Return True if an absolute URL points at a Microsoft Graph service root host.

    The host is compared exactly, so a look-alike such as ``graph.microsoft.com.example.net``
    or a URL carrying credentials or a non-default port is refused.
    """
    parts = urlsplit(url)
    return (
        parts.scheme == 'https'
        and parts.hostname in GRAPH_SERVICE_ROOT_HOSTS
        and parts.port is None
        and parts.username is None
    )


class GraphSource(DescribeSource):
    """Custom source for Microsoft Graph API resources.

    This source integrates with Cloud Custodian's filtering framework while
    using Microsoft Graph API instead of Azure Resource Manager APIs.
    """

    def get_resources(self, query=None):
        """Get resources from Microsoft Graph API.

        Errors are not swallowed here: an empty list would look like an empty
        tenant to the policy, so failures propagate like they do for ARM sources.
        ``make_graph_request`` already logs request errors.
        """
        return self.manager.get_graph_resources()


# Microsoft Graph API Endpoint to Permissions Mapping
# This ensures we only request the minimum permissions needed for each operation
GRAPH_ENDPOINT_PERMISSIONS = {
    # User endpoints
    'users': ['User.Read.All'],
    'users/{id}': ['User.Read.All'],
    'users/{id}/authentication/methods': ['UserAuthenticationMethod.Read.All'],
    'users/{id}/transitiveMemberOf': ['GroupMember.Read.All'],
    # Identity Protection endpoints
    'identityProtection/riskyUsers/{id}': ['IdentityRiskyUser.Read.All'],

    # Group endpoints
    'groups': ['Group.Read.All'],
    'groups/{id}': ['Group.Read.All'],
    'groups/{id}/members': ['GroupMember.Read.All'],
    'groups/{id}/members/$count': ['GroupMember.Read.All'],
    'groups/{id}/owners': ['Group.Read.All'],
    'groups/{id}/owners/$count': ['Group.Read.All'],

    # Organization endpoints
    'organization': ['Organization.Read.All'],

    # Application and service principal endpoints
    'applications': ['Application.Read.All'],
    'servicePrincipals': ['Application.Read.All'],

    # Policy endpoints (require beta API)
    'identity/conditionalAccess/policies': ['Policy.Read.All'],
    'identity/conditionalAccess/namedLocations': ['Policy.Read.All'],
    'identity/conditionalAccess/namedLocations/{id}': ['Policy.Read.All'],
    'policies/identitySecurityDefaultsEnforcementPolicy': ['Policy.Read.All'],

    # Authorization Policy endpoints
    'policies/authorizationPolicy': ['Policy.Read.All'],

    # Directory Settings endpoints (beta API)
    'settings': ['Directory.Read.All'],
    'settings/{id}': ['Directory.ReadWrite.All'],
    'directorySettingTemplates': ['Directory.Read.All'],

    # Batch endpoint
    '$batch': ['Directory.Read.All'],  # Inherits permissions from individual requests
}


def get_required_permissions_for_endpoint(endpoint, method='GET'):
    """Get the minimum required permissions for a Graph API endpoint."""
    # Normalize endpoint by replacing specific IDs with {id} placeholder
    normalized_endpoint = endpoint

    # Replace UUIDs and specific IDs with {id} placeholder for lookup
    normalized_endpoint = re.sub(r'/[0-9a-fA-F-]{8,}', '/{id}', normalized_endpoint)

    # For write operations, we need ReadWrite permissions
    if method in ['PATCH', 'POST', 'PUT', 'DELETE']:
        if 'users' in normalized_endpoint:
            return ['User.ReadWrite.All']
        elif 'groups' in normalized_endpoint:
            return ['Group.ReadWrite.All']
        elif 'authentication' in normalized_endpoint:
            return ['UserAuthenticationMethod.ReadWrite.All']
        elif normalized_endpoint in (
                'identity/conditionalAccess/namedLocations',
                'identity/conditionalAccess/namedLocations/{id}'):
            return ['Policy.Read.All', 'Policy.ReadWrite.ConditionalAccess']

    # Check for exact match first
    if normalized_endpoint in GRAPH_ENDPOINT_PERMISSIONS:
        return GRAPH_ENDPOINT_PERMISSIONS[normalized_endpoint]

    # Check for pattern matches
    for pattern, permissions in GRAPH_ENDPOINT_PERMISSIONS.items():
        if pattern in normalized_endpoint:
            return permissions

    # Fail-fast for unmapped endpoints rather than using overprivileged .default
    log.error(
        f"No permissions mapping found for endpoint: {endpoint}. "
        f"This endpoint must be explicitly mapped in GRAPH_ENDPOINT_PERMISSIONS "
        f"to ensure minimum required permissions."
    )
    raise ValueError(
        f"Unmapped Graph API endpoint: {endpoint}. "
        f"Add permission mapping to prevent overprivileged access."
    )


class GraphTypeInfo(TypeInfo, metaclass=TypeMeta):
    """Type info for Microsoft Graph resources"""
    id = 'id'
    name = 'displayName'
    date = 'createdDateTime'
    global_resource = True
    service = 'graph'
    resource_endpoint = MSGRAPH_RESOURCE_ID
    diagnostic_settings_enabled = True

    @classmethod
    def extra_args(cls, parent_resource):
        return {}


class GraphResourceManager(QueryResourceManager):
    """Base class for Microsoft Graph API resources.

    Provides common Graph API client functionality for all EntraID resources.
    """

    def get_client(self):
        """Get Microsoft Graph client session"""
        session = local_session(self.session_factory)
        # Default to Microsoft Graph session for Graph operations
        return session.get_session_for_resource(MSGRAPH_RESOURCE_ID)

    def make_graph_request(self, endpoint, method='GET', data=None):
        """Make a request to Microsoft Graph API with minimum required permissions.

        ``endpoint`` is a path relative to the v1.0 root, or an absolute URL such as an
        ``@odata.nextLink``. An absolute URL must be on a Microsoft Graph service root host,
        so the bearer token is never sent anywhere else.
        """
        absolute = endpoint.startswith(('https://', 'http://'))
        if absolute and not is_graph_service_url(endpoint):
            log.error(f"Refusing Graph API request to a non-Graph URL: {endpoint}")
            raise ValueError(f"Not a Microsoft Graph service URL: {endpoint}")
        try:
            session = self.get_client()
            session._initialize_session()
            # Get specific permissions for this endpoint instead of using .default
            try:
                get_required_permissions_for_endpoint(endpoint, method)
            except ValueError:
                log.error(f"Cannot make Graph API request to unmapped endpoint: {endpoint}")
                raise

            # Request token for Microsoft Graph API
            # Note: Individual permissions like User.Read.All are enforced at
            # the app registration level
            # The scope for Microsoft Graph API should always be
            # https://graph.microsoft.com/.default
            scope = 'https://graph.microsoft.com/.default'

            token = session.credentials.get_token(scope)

            headers = {
                'Authorization': f'Bearer {token.token}',
                'Content-Type': 'application/json'
            }

            # Add ConsistencyLevel header for advanced queries using $count
            # This is required per Microsoft Graph API documentation:
            # https://learn.microsoft.com/en-us/graph/aad-advanced-queries
            if '$count' in endpoint:
                headers['ConsistencyLevel'] = 'eventual'

            # An absolute URL (such as an @odata.nextLink) was checked above and is used as-is
            if absolute:
                url = endpoint
            else:
                url = f'https://graph.microsoft.com/v1.0/{endpoint}'

            if method == 'GET':
                response = requests.get(url, headers=headers, timeout=30)
            elif method == 'PATCH':
                response = requests.patch(url, headers=headers, json=data, timeout=30)
            else:
                response = requests.request(method, url, headers=headers, json=data, timeout=30)

            response.raise_for_status()
            # Successful PATCH/DELETE return 204 No Content, which has no JSON body
            if response.status_code == 204:
                return None
            return response.json()
        except requests.exceptions.RequestException as e:
            log.error(f"Microsoft Graph API request failed for {endpoint}: {e}")
            raise

    def list_graph_collection(self, endpoint):
        """Return every item of a Microsoft Graph collection, following ``@odata.nextLink``.

        Collections such as applications, service principals, users and groups can span
        several pages. ``@odata.nextLink`` is an absolute URL and is passed back to
        ``make_graph_request`` unchanged, so subclasses that override it pick it up.
        """
        items = []
        while endpoint:
            response = self.make_graph_request(endpoint)
            items.extend(response.get('value', []))
            endpoint = response.get('@odata.nextLink')
        return items

    def make_batched_graph_request(self, batch):
        """Make a batched request to Microsoft Graph API."""
        try:
            session = self.get_client()
            session._initialize_session()

            try:
                get_required_permissions_for_endpoint('$batch', 'POST')
            except ValueError:
                log.error("Cannot make Graph API batch request to unmapped endpoint: $batch")
                raise

            # Request token for Microsoft Graph API
            scope = 'https://graph.microsoft.com/.default'
            token = session.credentials.get_token(scope)
            url = 'https://graph.microsoft.com/v1.0/$batch'

            headers = {
                'Authorization': f'Bearer {token.token}',
                'Content-Type': 'application/json'
            }

            mut_batch = batch[:]
            results = []

            while mut_batch:
                sub_batch = mut_batch[:20]
                mut_batch = mut_batch[20:]

                batch_obj = {"requests": sub_batch}

                response = requests.post(url, headers=headers, json=batch_obj, timeout=30)
                response.raise_for_status()

                results.extend(response.json().get('responses', []))

            return results

        except requests.exceptions.RequestException as e:
            log.error(f"Microsoft Graph API request failed for $batch: {e}")
            raise

    @staticmethod
    def register_graph_specific(registry, resource_class):
        """Register Graph-specific filters and actions for Graph resource managers."""

        if not issubclass(resource_class, GraphResourceManager):
            return

        # Register EntraID-specific diagnostic settings filter if enabled
        if resource_class.resource_type.diagnostic_settings_enabled:
            resource_class.filter_registry.register(
                'diagnostic-settings', EntraIDDiagnosticSettingsFilter)


class EntraIDDiagnosticSettingsFilter(ValueFilter):
    """Diagnostic settings filter for EntraID resources.

    EntraID diagnostic settings are tenant-level and accessed via the microsoft.aadiam provider,
    not per-resource like ARM resources.
    """
    schema = type_schema('diagnostic-settings', rinherit=ValueFilter.schema)
    schema_alias = True
    log = logging.getLogger('custodian.azure.entraid.DiagnosticSettingsFilter')

    def process(self, resources, event=None):
        """Process EntraID resources by checking tenant-level diagnostic settings."""

        # Get tenant-level diagnostic settings
        session = local_session(self.manager.session_factory)
        session.client('azure.mgmt.monitor.MonitorManagementClient')

        # EntraID diagnostic settings are tenant-level:
        # /providers/microsoft.aadiam/diagnosticSettings
        tenant_diagnostic_settings = []
        try:
            # List all EntraID diagnostic settings for the tenant
            # Use the correct EntraID diagnostic settings API endpoint
            import requests
            session_token = session.get_credentials()
            token = session_token.get_token('https://management.azure.com/.default')

            headers = {
                'Authorization': f'Bearer {token.token}',
                'Content-Type': 'application/json'
            }

            # Use the correct EntraID diagnostic settings API endpoint from our research
            url = ('https://management.azure.com/providers/microsoft.aadiam/'
                   'diagnosticSettings?api-version=2017-04-01-preview')
            response = requests.get(url, headers=headers, timeout=30)
            response.raise_for_status()

            data = response.json()
            tenant_diagnostic_settings = data.get('value', [])

            if not tenant_diagnostic_settings:
                tenant_diagnostic_settings = [{}]
        except requests.exceptions.HTTPError as e:
            errmsg = f"Failed to retrieve EntraID diagnostic settings: {e}."
            if response.status_code == 403:
                errmsg += " Ensure service principal has " \
                    "'Microsoft.AADIAM/diagnosticSettings/read' permission."
            self.log.error(errmsg)
            # If no settings available, use empty list so absent operator can function
            raise

        # Apply filter to diagnostic settings
        if not tenant_diagnostic_settings:
            tenant_diagnostic_settings = [{}]

        filtered_settings = super(EntraIDDiagnosticSettingsFilter, self).process(
            tenant_diagnostic_settings, event=None)

        # If diagnostic settings match the filter criteria, return all resources
        # since EntraID diagnostic settings apply to the entire tenant
        if filtered_settings:
            return resources
        else:
            return []


resources.subscribe(GraphResourceManager.register_graph_specific)
