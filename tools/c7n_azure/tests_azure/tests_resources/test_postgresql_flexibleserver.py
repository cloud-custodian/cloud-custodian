# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import MagicMock

from azure.mgmt.rdbms.postgresql_flexibleservers.models import (
    ActiveDirectoryAdministrator,
    Server,
)
from parameterized import parameterized

from c7n.exceptions import PolicyValidationError

from ..azure_common import BaseTest


class PostgreSQLFlexibleServerTest(BaseTest):
    def test_mysql_flexibleserver_schema_validate(self):
        p = self.load_policy({
            'name': 'test-azure-postgresql-flexibleserver',
            'resource': 'azure.postgresql-flexibleserver'
        }, validate=True)
        self.assertTrue(p)

    def test_find_by_name(self):
        p = self.load_policy({
            'name': 'test-azure-postgresql-flexibleserver',
            'resource': 'azure.postgresql-flexibleserver',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'value': 'pgtestsvc4'
                }
            ],
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)


class PostgreSQLFlexibleServerSetAuthConfigTest(BaseTest):
    resource = {'resourceGroup': 'test_rg', 'name': 'pgtest'}
    tenant_id = '00000000-0000-0000-0000-000000000001'

    def _load_action(self, **data):
        with self.sign_out_patch():
            p = self.load_policy({
                'name': 'test-set-auth-config',
                'resource': 'azure.postgresql-flexibleserver',
                'actions': [{'type': 'set-auth-config', **data}]
            }, validate=True)
        return p.resource_manager.actions[0]

    def _process(self, action, auth_config, has_admin=True):
        """Returns the authConfig sent to Azure, or None when there was no update."""
        client = MagicMock()
        client.servers.get.return_value = Server.deserialize(
            {'location': 'westus', 'properties': {'authConfig': auth_config}})
        client.administrators.list_by_server.return_value = iter(
            [ActiveDirectoryAdministrator(principal_name='admin')] if has_admin else [])
        action.client = client
        action.session = MagicMock()
        action.session.get_tenant_id.return_value = 'session-tenant'

        action._process_resource(self.resource)

        client.servers.get.assert_called_once_with('test_rg', 'pgtest')
        if not client.servers.begin_update.called:
            return None
        (group, name, parameters), _ = client.servers.begin_update.call_args
        self.assertEqual((group, name), ('test_rg', 'pgtest'))
        # Waits for the update to finish, so a failed update fails the action
        client.servers.begin_update.return_value.result.assert_called_once_with()
        body = parameters.serialize()
        self.assertEqual(list(body), ['properties'])
        self.assertEqual(list(body['properties']), ['authConfig'])
        return body['properties']['authConfig']

    @parameterized.expand([
        ('password', {'passwordAuth': 'Disabled'}),
        ('entra', {'activeDirectoryAuth': 'Enabled'}),
        ('both', {'activeDirectoryAuth': 'Enabled', 'passwordAuth': 'Disabled'}),
    ])
    def test_schema_accepts(self, _name, data):
        action = self._load_action(**data)
        self.assertEqual(action.data, {'type': 'set-auth-config', **data})

    @parameterized.expand([
        ('no_settings', {}),
        ('both_disabled', {'activeDirectoryAuth': 'Disabled', 'passwordAuth': 'Disabled'}),
        ('boolean', {'passwordAuth': False}),
        ('lower_case', {'passwordAuth': 'disabled'}),
        ('unknown_setting', {'passwordAuth': 'Disabled', 'tenantId': 'x'}),
    ])
    def test_schema_rejects(self, _name, data):
        with self.assertRaises(PolicyValidationError):
            self._load_action(**data)

    def test_disable_password_auth(self):
        auth_config = self._process(self._load_action(passwordAuth='Disabled'), {
            'activeDirectoryAuth': 'Enabled',
            'passwordAuth': 'Enabled',
            'tenantId': self.tenant_id,
        })
        self.assertEqual(auth_config, {
            'activeDirectoryAuth': 'Enabled',
            'passwordAuth': 'Disabled',
            'tenantId': self.tenant_id,
        })

    def test_enable_entra_auth_uses_session_tenant(self):
        auth_config = self._process(
            self._load_action(activeDirectoryAuth='Enabled'),
            {'activeDirectoryAuth': 'Disabled', 'passwordAuth': 'Enabled'},
            has_admin=False)
        self.assertEqual(auth_config, {
            'activeDirectoryAuth': 'Enabled',
            'passwordAuth': 'Enabled',
            'tenantId': 'session-tenant',
        })

    def test_enable_entra_auth_keeps_password_auth_disabled(self):
        # There was no way to log in before, so the missing administrator is no reason to skip.
        auth_config = self._process(
            self._load_action(activeDirectoryAuth='Enabled'),
            {'activeDirectoryAuth': 'Disabled', 'passwordAuth': 'Disabled'},
            has_admin=False)
        self.assertEqual(auth_config['passwordAuth'], 'Disabled')
        self.assertEqual(auth_config['activeDirectoryAuth'], 'Enabled')

    def test_server_without_auth_config(self):
        auth_config = self._process(self._load_action(activeDirectoryAuth='Enabled'), None)
        self.assertEqual(auth_config['passwordAuth'], 'Enabled')

    def test_no_update_when_already_set(self):
        auth_config = self._process(
            self._load_action(passwordAuth='Disabled'),
            {'activeDirectoryAuth': 'Enabled', 'passwordAuth': 'Disabled'})
        self.assertIsNone(auth_config)

    @parameterized.expand([
        ('no_administrator', {'passwordAuth': 'Disabled'},
            {'activeDirectoryAuth': 'Enabled', 'passwordAuth': 'Enabled'},
            'has no Entra administrator'),
        ('entra_auth_disabled', {'passwordAuth': 'Disabled'},
            {'activeDirectoryAuth': 'Disabled', 'passwordAuth': 'Enabled'},
            'Entra authentication is not enabled'),
        ('only_entra_auth_left', {'activeDirectoryAuth': 'Disabled'},
            {'activeDirectoryAuth': 'Enabled', 'passwordAuth': 'Disabled'},
            'Entra authentication is not enabled'),
        ('switch_without_administrator',
            {'activeDirectoryAuth': 'Enabled', 'passwordAuth': 'Disabled'},
            {'activeDirectoryAuth': 'Disabled', 'passwordAuth': 'Enabled'},
            'has no Entra administrator'),
    ])
    def test_skips_update_that_locks_everyone_out(self, _name, data, current, reason):
        action = self._load_action(**data)
        with self.assertLogs(action.log, 'WARNING') as logs:
            self.assertIsNone(self._process(action, current, has_admin=False))
        self.assertIn(reason, logs.output[0])
