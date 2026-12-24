# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import patch

import requests

from c7n_azure.graph_utils import get_required_permissions_for_endpoint
from c7n_azure.resources.entraid_user_registration_details import (
    EntraIDUserRegistrationDetails,
)
from tests_azure.azure_common import BaseTest

REQUEST = (
    'c7n_azure.resources.entraid_user_registration_details.'
    'EntraIDUserRegistrationDetails.make_graph_request'
)
ENDPOINT = 'reports/authenticationMethods/userRegistrationDetails'


def _details(user_id, user_type='member', is_admin=False, mfa_registered=True,
             mfa_capable=True, methods=('microsoftAuthenticatorPush',)):
    """A userRegistrationDetails record shaped like the Microsoft Graph v1.0 response."""
    return {
        'id': user_id,
        'userPrincipalName': f'{user_id}@contoso.com',
        'userDisplayName': f'User {user_id}',
        'userType': user_type,
        'isAdmin': is_admin,
        'isSsprRegistered': False,
        'isSsprEnabled': False,
        'isSsprCapable': False,
        'isMfaRegistered': mfa_registered,
        'isMfaCapable': mfa_capable,
        'isPasswordlessCapable': False,
        'lastUpdatedDateTime': '2026-12-20T19:15:41.6195833Z',
        'methodsRegistered': list(methods),
        'isSystemPreferredAuthenticationMethodEnabled': True,
        'systemPreferredAuthenticationMethods': ['push'] if methods else [],
        'userPreferredMethodForSecondaryAuthentication': 'push' if methods else '',
    }


def _http_error(status, message=None):
    response = requests.models.Response()
    response.status_code = status
    return requests.exceptions.HTTPError(message or f'{status} Error', response=response)


class EntraIDUserRegistrationDetailsTest(BaseTest):

    def _policy(self, filters=None):
        return self.load_policy({
            'name': 'registration-details',
            'resource': 'azure.entraid-user-registration-details',
            'filters': filters or [],
        })

    def test_schema_validate(self):
        with self.sign_out_patch():
            p = self.load_policy({
                'name': 'admins-not-mfa-capable',
                'resource': 'azure.entraid-user-registration-details',
                'filters': [{'isAdmin': True}, {'isMfaCapable': False}],
            }, validate=True)
            self.assertTrue(p)

    def test_resource_type(self):
        resource_type = EntraIDUserRegistrationDetails.resource_type
        self.assertEqual(resource_type.service, 'graph')
        self.assertEqual(resource_type.id, 'id')
        self.assertEqual(resource_type.name, 'userDisplayName')
        self.assertEqual(resource_type.date, 'lastUpdatedDateTime')
        self.assertTrue(resource_type.global_resource)
        self.assertEqual(resource_type.permissions, ('AuditLog.Read.All',))
        self.assertIn('methodsRegistered', resource_type.default_report_fields)

    def test_endpoint_permission_is_least_privileged(self):
        self.assertEqual(get_required_permissions_for_endpoint(ENDPOINT), ['AuditLog.Read.All'])
        self.assertEqual(
            get_required_permissions_for_endpoint(f'{ENDPOINT}?$skiptoken=RFNwdAIAAQAAAB'),
            ['AuditLog.Read.All'])

    @patch(REQUEST)
    def test_get_resources_follows_next_link(self, mock_request):
        next_link = f'https://graph.microsoft.com/v1.0/{ENDPOINT}?$skiptoken=abc'
        mock_request.side_effect = [
            {'value': [_details('u1')], '@odata.nextLink': next_link},
            {'value': [_details('u2')]},
        ]
        resources = self._policy().resource_manager.get_graph_resources()

        self.assertEqual([r['id'] for r in resources], ['u1', 'u2'])
        self.assertEqual(
            [c.args[0] for c in mock_request.call_args_list], [ENDPOINT, next_link])

    @patch(REQUEST)
    def test_permission_error_is_logged_and_raised(self, mock_request):
        mock_request.side_effect = _http_error(403)
        p = self._policy()
        with self.assertLogs(
                'custodian.azure.entraid.user_registration_details', 'ERROR') as logs:
            with self.assertRaises(requests.exceptions.HTTPError):
                p.run()
        self.assertTrue(any('AuditLog.Read.All' in line for line in logs.output))

    @patch(REQUEST)
    def test_server_error_is_raised_without_permission_message(self, mock_request):
        mock_request.side_effect = _http_error(500, 'Server error for url: ...X403Y')
        p = self._policy()
        with patch('c7n_azure.resources.entraid_user_registration_details.log') as mock_log:
            with self.assertRaises(requests.exceptions.HTTPError):
                p.resource_manager.get_graph_resources()
        mock_log.error.assert_not_called()

    @patch(REQUEST)
    def test_admins_not_mfa_capable(self, mock_request):
        mock_request.return_value = {'value': [
            _details('admin-ok', is_admin=True),
            _details('admin-registered-not-capable', is_admin=True, mfa_capable=False),
            _details('user-not-capable', mfa_capable=False),
        ]}
        resources = self._policy([{'isAdmin': True}, {'isMfaCapable': False}]).run()
        self.assertEqual([r['id'] for r in resources], ['admin-registered-not-capable'])

    @patch(REQUEST)
    def test_members_without_mfa(self, mock_request):
        mock_request.return_value = {'value': [
            _details('member-with-mfa'),
            _details('member-without-mfa', mfa_registered=False, mfa_capable=False,
                     methods=()),
            _details('guest-without-mfa', user_type='guest', mfa_registered=False,
                     mfa_capable=False, methods=()),
        ]}
        resources = self._policy([{'userType': 'member'}, {'isMfaRegistered': False}]).run()
        self.assertEqual([r['id'] for r in resources], ['member-without-mfa'])

    @patch(REQUEST)
    def test_mobile_phone_only(self, mock_request):
        mock_request.return_value = {'value': [
            _details('phone-only', methods=('mobilePhone',)),
            _details('phone-and-app', methods=('mobilePhone', 'microsoftAuthenticatorPush')),
            _details('none', mfa_registered=False, mfa_capable=False, methods=()),
        ]}
        resources = self._policy([
            {'type': 'value', 'key': 'methodsRegistered', 'value': ['mobilePhone']},
        ]).run()
        self.assertEqual([r['id'] for r in resources], ['phone-only'])
