# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

import logging

from azure.mgmt.rdbms.postgresql_flexibleservers.models import AuthConfig, ServerForUpdate

from c7n.exceptions import PolicyValidationError
from c7n.utils import type_schema
from c7n_azure.actions.base import AzureBaseAction
from c7n_azure.provider import resources
from c7n_azure.resources.arm import ArmResourceManager


@resources.register('postgresql-flexibleserver')
class PostgreSQLFlexibleServer(ArmResourceManager):

    class resource_type(ArmResourceManager.resource_type):
        doc_groups = ['Databases']

        service = 'azure.mgmt.rdbms.postgresql_flexibleservers'
        client = 'PostgreSQLManagementClient'
        enum_spec = ('servers', 'list', None)
        default_report_fields = (
            'name',
            'location',
            'resourceGroup'
        )
        resource_type = 'Microsoft.DBforPostgreSQL/flexibleServers'


@PostgreSQLFlexibleServer.action_registry.register('set-auth-config')
class SetAuthConfigAction(AzureBaseAction):
    """Action that updates the authentication methods of a PostgreSQL Flexible Server.

    Uses the same keys and values as ``properties.authConfig`` on the resource.
    Settings that are not in the policy are left as-is.

    Azure allows password authentication to be disabled on a server that has no
    Microsoft Entra administrator, which leaves no way to log in. This action skips
    a server, and logs a warning, if the update would leave it without Entra
    authentication or without an Entra administrator while password authentication
    is disabled. To move a server to Entra only authentication, enable
    ``activeDirectoryAuth``, add an administrator, then disable ``passwordAuth``.

    :example:

    Disable password authentication on servers that use Entra authentication.

    .. code-block:: yaml

        policies:
          - name: postgresql-flexibleserver-entra-only-auth
            resource: azure.postgresql-flexibleserver
            filters:
              - type: value
                key: properties.authConfig.activeDirectoryAuth
                value: Enabled
              - type: value
                key: properties.authConfig.passwordAuth
                op: ne
                value: Disabled
            actions:
              - type: set-auth-config
                passwordAuth: Disabled

    :example:

    Enable Entra authentication and keep password authentication as it is.

    .. code-block:: yaml

        policies:
          - name: postgresql-flexibleserver-enable-entra-auth
            resource: azure.postgresql-flexibleserver
            filters:
              - type: value
                key: properties.authConfig.activeDirectoryAuth
                op: ne
                value: Enabled
            actions:
              - type: set-auth-config
                activeDirectoryAuth: Enabled
    """

    schema = type_schema(
        'set-auth-config',
        activeDirectoryAuth={'enum': ['Enabled', 'Disabled']},
        passwordAuth={'enum': ['Enabled', 'Disabled']},
    )

    log = logging.getLogger('custodian.azure.postgresql-flexibleserver.SetAuthConfigAction')

    def validate(self):
        methods = [self.data.get('activeDirectoryAuth'), self.data.get('passwordAuth')]
        if not any(methods):
            raise PolicyValidationError(
                "set-auth-config requires activeDirectoryAuth or passwordAuth")
        if methods == ['Disabled', 'Disabled']:
            raise PolicyValidationError(
                "set-auth-config can not disable both activeDirectoryAuth and passwordAuth")
        return self

    def _prepare_processing(self):
        self.client = self.manager.get_client()

    def _process_resource(self, resource):
        group, name = resource['resourceGroup'], resource['name']

        # Read fresh, because the server may have changed since it was listed. Set every
        # field: AuthConfig enables password authentication when it is not given.
        current = self.client.servers.get(group, name).auth_config or AuthConfig(
            active_directory_auth='Disabled')
        updated = AuthConfig(
            active_directory_auth=self.data.get(
                'activeDirectoryAuth', current.active_directory_auth),
            password_auth=self.data.get('passwordAuth', current.password_auth),
            tenant_id=current.tenant_id or None,
        )
        if updated.active_directory_auth == 'Enabled' and not updated.tenant_id:
            updated.tenant_id = self.session.get_tenant_id()

        if (updated.active_directory_auth, updated.password_auth) == (
                current.active_directory_auth, current.password_auth):
            return 'Authentication settings already up to date.'

        reason = self._get_lockout_reason(group, name, current, updated)
        if reason:
            self.log.warning(
                "Skipping '%s' in resource group '%s', the update would leave no way to log in: %s",
                name, group, reason)
            return 'No changes made.'

        self.client.servers.begin_update(group, name, ServerForUpdate(auth_config=updated)).result()
        return 'Updated authentication settings.'

    def _get_lockout_reason(self, group, name, current, updated):
        if updated.password_auth != 'Disabled':
            return None
        if updated.active_directory_auth != 'Enabled':
            return 'Entra authentication is not enabled.'
        if current.password_auth != 'Disabled' and not any(
                self.client.administrators.list_by_server(group, name)):
            return 'the server has no Entra administrator.'
        return None
