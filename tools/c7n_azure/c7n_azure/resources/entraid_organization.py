# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

import logging
import requests

from c7n.actions import BaseAction
from c7n.exceptions import PolicyValidationError
from c7n.filters import Filter
from c7n.utils import type_schema
from c7n_azure.provider import resources
from c7n_azure.graph_utils import (
    GraphResourceManager, GraphTypeInfo, GraphSource, EntraIDDiagnosticSettingsFilter
)
from c7n_azure.resources.entraid_named_locations import (
    NAMED_LOCATION_CREATE_SCHEMA, NAMED_LOCATIONS_ENDPOINT
)

log = logging.getLogger('custodian.azure.entraid.organization')


@resources.register('entraid-organization')
class EntraIDOrganization(GraphResourceManager):
    """EntraID Organization resource for tenant-level settings.

    Provides access to organization-level configuration.

    Permissions: See Graph API Permissions Reference section.

    Available filters: value, security-defaults

    :example:

    Check if security defaults are disabled:

    .. code-block:: yaml

        policies:
          - name: security-defaults-check
            resource: azure.entraid-organization
            filters:
              - type: security-defaults
                enabled: false

    Check if password lockout threshold exceeds 10 attempts:

    .. code-block:: yaml

        policies:
          - name: lockout-threshold-compliance
            resource: azure.entraid-organization
            filters:
              - type: password-lockout-threshold
                max_threshold: 10
    """

    def __init__(self, ctx, data):
        super().__init__(ctx, data)
        # Use our custom GraphSource instead of the default source
        self.source = GraphSource(self)

    class resource_type(GraphTypeInfo):
        doc_groups = ['EntraID', 'Identity']
        enum_spec = ('organization', 'list', None)
        id = 'id'
        name = 'displayName'
        date = 'createdDateTime'
        default_report_fields = (
            'displayName',
            'id',
            'createdDateTime',
            'verifiedDomains'
        )
        permissions = ('Organization.Read.All', 'Directory.Read.All')

    def make_graph_request(self, endpoint, method='GET', data=None):
        """Override to use beta API for directory settings endpoints."""
        if endpoint.startswith('settings') or endpoint.startswith('directorySettingTemplates'):
            # Directory settings require beta API
            try:
                session = self.get_client()
                session._initialize_session()
                from c7n_azure.graph_utils import get_required_permissions_for_endpoint
                try:
                    get_required_permissions_for_endpoint(endpoint, method)
                except ValueError:
                    log.error(f"Cannot make Graph API request to unmapped endpoint: {endpoint}")
                    raise
                scope = 'https://graph.microsoft.com/.default'
                token = session.credentials.get_token(scope)
                headers = {
                    'Authorization': f'Bearer {token.token}',
                    'Content-Type': 'application/json'
                }
                # Use beta API for directory settings
                url = f'https://graph.microsoft.com/beta/{endpoint}'
                response = requests.request(
                    method, url, headers=headers, json=data, timeout=30)
                response.raise_for_status()
                # PATCH and DELETE answer 204 No Content, and Graph has moved
                # beta endpoints to 202 before now: decode only a real body.
                if not response.content:
                    return None
                return response.json()
            except Exception as e:
                log.error(f"Microsoft Graph beta API request failed for {endpoint}: {e}")
                raise
        else:
            # Use parent's v1.0 implementation for other endpoints
            return super().make_graph_request(endpoint, method, data)

    def get_graph_resources(self):
        """Get resources from Microsoft Graph API for use with GraphSource."""
        try:
            response = self.make_graph_request('organization')
            resources = response.get('value', [])

            log.debug(f"Retrieved {len(resources)} organization settings from Graph API")
            return resources
        except Exception as e:
            log.error(f"Error retrieving organization settings: {e}")
            return []

    def get_directory_setting_templates(self):
        """Every directory setting template Entra ID offers this tenant."""
        return self.list_graph_collection('directorySettingTemplates')

    def get_directory_setting_for_template(self, template_id):
        """This tenant's directory setting for ``template_id``, or None.

        A template the tenant has never configured has no setting of its own:
        Entra ID applies the template's defaults, and there is nothing to read
        or to patch.
        """
        for setting in self.list_graph_collection('settings'):
            if setting.get('templateId') == template_id:
                return setting
        return None


@EntraIDOrganization.filter_registry.register('security-defaults')
class SecurityDefaultsFilter(Filter):
    """Filter based on security defaults configuration.

    :example:

    Find organizations with security defaults disabled:

    .. code-block:: yaml

        policies:
          - name: security-defaults-disabled
            resource: azure.entraid-organization
            filters:
              - type: security-defaults
                enabled: false
    """

    schema = type_schema('security-defaults', enabled={'type': 'boolean'})

    def process(self, resources, event=None):  # pylint: disable=unused-argument
        enabled_required = self.data.get('enabled', True)
        filtered = []
        for resource in resources:
            security_defaults = resource.get('securityDefaults', {})
            is_enabled = security_defaults.get('isEnabled', False)
            if bool(is_enabled) == bool(enabled_required):
                filtered.append(resource)
        return filtered


@EntraIDOrganization.filter_registry.register('password-lockout-threshold')
class PasswordLockoutThresholdFilter(Filter):
    """Filter based on password lockout threshold configuration.

    Checks the account lockout threshold setting from Directory Settings.
    Requires Microsoft Graph beta API and Directory.Read.All permission.

    :example:

    Find organizations where lockout threshold is greater than 10:

    .. code-block:: yaml

        policies:
          - name: lockout-threshold-too-high
            resource: azure.entraid-organization
            filters:
              - type: password-lockout-threshold
                max_threshold: 10
    """

    schema = type_schema('password-lockout-threshold', max_threshold={'type': 'integer'})

    def _get_password_rule_template_id(self):
        """Get the Password Rule Settings template ID dynamically."""
        try:
            templates = self.manager.get_directory_setting_templates()

            # Search for password-related template by displayName
            password_template = None
            for template in templates:
                display_name = template.get('displayName', '')
                # Look for common password policy template names
                if any(keyword in display_name.lower() for keyword in
                       ['password', 'lockout', 'authentication']):
                    password_template = template
                    log.debug(f"Found password template: {display_name}")
                    break

            if not password_template:
                # Log available templates for debugging
                template_names = [t.get('displayName', 'Unknown') for t in templates]
                log.error(
                    f"No password-related template found. Available templates: {template_names}")
                return None

            template_id = password_template.get('id')
            if not template_id:
                log.error("Password template ID not found")
                return None

            log.debug(f"Found password template ID: {template_id}")
            return template_id

        except Exception as e:
            log.error(f"Error retrieving password template: {e}")
            return None

    def process(self, resources, event=None):  # pylint: disable=unused-argument
        max_threshold = self.data.get('max_threshold', 10)
        filtered = []

        # Get the Password Rule Settings template ID dynamically
        template_id = self._get_password_rule_template_id()
        if not template_id:
            log.warning("Cannot proceed without Password Rule Settings template ID")
            return filtered

        for resource in resources:
            try:
                password_settings = self.manager.get_directory_setting_for_template(
                    template_id)
                if not password_settings:
                    log.warning("Password Rule Settings not found in directory settings")
                    continue

                # Extract LockoutThreshold from settings values
                lockout_threshold = None
                values = password_settings.get('values', [])

                for value in values:
                    if value.get('name') == 'LockoutThreshold':
                        try:
                            lockout_threshold = int(value.get('value', '0'))
                        except (ValueError, TypeError):
                            log.warning(f"Invalid LockoutThreshold value: {value.get('value')}")
                            continue
                        break

                if lockout_threshold is None:
                    log.warning("LockoutThreshold not found in Password Rule Settings")
                    continue

                # Apply filter logic - include if threshold exceeds max_threshold
                if lockout_threshold > max_threshold:
                    # Add lockout threshold info to resource for reporting
                    resource['lockoutThreshold'] = lockout_threshold
                    filtered.append(resource)

            except Exception as e:
                log.error(f"Error checking password lockout threshold: {e}")
                continue

        return filtered


# Register diagnostic settings filter for EntraID organization
EntraIDOrganization.filter_registry.register('diagnostic-settings', EntraIDDiagnosticSettingsFilter)


@EntraIDOrganization.action_registry.register('set-named-location')
class SetNamedLocation(BaseAction):
    """Create a named location in the tenant unless one already has that name.

    This sits on the organization, not on ``azure.entraid-named-location``,
    because an action only runs on resources that matched, and the gap it fills
    is a tenant that has no such location at all.

    Matching is on ``displayName``; an existing location with that name is left
    untouched. To change one, use the ``update`` action on
    ``azure.entraid-named-location``.

    ``@odata.type`` is required here, unlike on ``update``, because there is no
    matched location to read the subtype from. Marking a location trusted tells
    Conditional Access it may relax controls for that network.

    :example:

    Ensure the tenant has a trusted corporate network:

    .. code-block:: yaml

        policies:
          - name: ensure-trusted-corporate-network
            resource: azure.entraid-organization
            actions:
              - type: set-named-location
                location:
                  "@odata.type": "#microsoft.graph.ipNamedLocation"
                  displayName: Corporate trusted network
                  isTrusted: true
                  ipRanges:
                    - "@odata.type": "#microsoft.graph.iPv4CidrRange"
                      cidrAddress: "203.0.113.0/24"
    """

    schema = type_schema(
        'set-named-location',
        required=['location'],
        location=NAMED_LOCATION_CREATE_SCHEMA,
    )
    permissions = ('Policy.Read.All', 'Policy.ReadWrite.ConditionalAccess')

    def process(self, resources):
        # resources is ignored: the organization is a tenant singleton.
        location = self.data['location']
        name = location['displayName']

        existing = self.manager.list_graph_collection(NAMED_LOCATIONS_ENDPOINT)
        if any(r.get('displayName') == name for r in existing):
            log.info(f"Named location {name} already exists, leaving it alone")
            return

        self.manager.make_graph_request(
            NAMED_LOCATIONS_ENDPOINT, method='POST', data=location)
        log.info(f"Created named location {name}")


@EntraIDOrganization.action_registry.register('update-directory-setting')
class UpdateDirectorySetting(BaseAction):
    """Set named values in one of the tenant's directory settings.

    A directory setting is tenant-wide configuration created from a
    ``directorySettingTemplate``: Password Rule Settings, for instance, holds
    the account lockout threshold and duration. ``template_display_name`` is
    that template's own ``displayName`` and ``values`` names the entries to
    change inside the setting it produced.

    Graph keeps every directory setting value as a string, so the value in the
    example below is quoted; an unquoted number is refused by the schema.

    Graph lists ``GroupSettings.ReadWrite.All`` as the least privileged
    permission for this write and also accepts ``Directory.ReadWrite.All``,
    which is what c7n maps for ``settings/{id}``. A delegated token needs a
    role that may edit the template as well, Authentication Policy
    Administrator or User Administrator in the case of Password Rule Settings.

    Only the named entries change. Graph replaces the whole ``values``
    collection on write, so the setting is read first and every existing entry
    is sent back with the named ones substituted; an entry left out of
    ``values`` keeps what it had.

    Nothing is written when the named entries already hold those values, when
    the tenant has no setting for that template, or when the setting has no
    entry by one of those names.

    :example:

    Bring the account lockout threshold down to 10 attempts:

    .. code-block:: yaml

        policies:
          - name: lockout-threshold-remediate
            resource: azure.entraid-organization
            filters:
              - type: password-lockout-threshold
                max_threshold: 10
            actions:
              - type: update-directory-setting
                template_display_name: Password Rule Settings
                values:
                  LockoutThreshold: "10"
    """

    schema = type_schema(
        'update-directory-setting',
        required=['template_display_name', 'values'],
        template_display_name={'type': 'string'},
        values={
            'type': 'object',
            'minProperties': 1,
            'additionalProperties': {'type': 'string'},
        },
    )
    permissions = ('Directory.Read.All', 'Directory.ReadWrite.All')

    def validate(self):
        # A bare "actions: [update-directory-setting]" bypasses the schema's
        # required properties, so this is the only place it can be refused.
        if not self.data.get('values'):
            raise PolicyValidationError(
                "update-directory-setting action requires 'template_display_name' "
                f"and 'values' on {self.manager.data}")
        return self

    def process(self, resources):
        # resources is ignored: the organization is a tenant singleton, and the
        # directory setting it carries is tenant-wide.
        display_name = self.data['template_display_name']
        wanted = self.data['values']

        template_id = next(
            (t.get('id') for t in self.manager.get_directory_setting_templates()
             if t.get('displayName') == display_name), None)
        if not template_id:
            log.warning(f"No directory setting template named {display_name}")
            return

        setting = self.manager.get_directory_setting_for_template(template_id)
        if not setting:
            log.warning(f"Tenant has no {display_name} directory setting to update")
            return

        values = setting.get('values', [])
        missing = wanted.keys() - {v.get('name') for v in values}
        if missing:
            log.warning(f"{display_name} has no values named {sorted(missing)}")
            return

        # Graph replaces the whole collection on PATCH, so every existing entry
        # goes back with it or it is lost. Each one is copied rather than
        # rebuilt, so a property this action does not know about survives.
        merged = [dict(v, value=wanted[v['name']]) if v.get('name') in wanted else v
                  for v in values]

        if merged == values:
            log.info(f"{display_name} already matches, leaving it alone")
            return

        self.manager.make_graph_request(
            f"settings/{setting['id']}", method='PATCH', data={'values': merged})
        log.info(f"Updated {display_name}: {sorted(wanted)}")
