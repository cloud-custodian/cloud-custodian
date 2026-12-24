# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

import logging

import requests

from c7n_azure.graph_utils import GraphResourceManager, GraphSource, GraphTypeInfo
from c7n_azure.provider import resources

log = logging.getLogger('custodian.azure.entraid.user_registration_details')

REGISTRATION_DETAILS_ENDPOINT = 'reports/authenticationMethods/userRegistrationDetails'


@resources.register('entraid-user-registration-details')
class EntraIDUserRegistrationDetails(GraphResourceManager):
    """EntraID user registration details report resource.

    One resource per user from the Microsoft Graph authentication methods registration
    report (``reports/authenticationMethods/userRegistrationDetails``). Each record says
    which authentication methods the user has registered and whether the user is capable
    of multifactor authentication, self-service password reset and passwordless sign-in,
    along with ``isAdmin`` and ``userType``.

    A single report call returns this for the whole tenant, where ``azure.entraid-user``
    reads each user's authentication methods with one request per user.

    The report does not include disabled users. ``lastUpdatedDateTime`` is when Microsoft
    last refreshed a user's record, so the data can lag a recent registration.

    Permissions:
    - AuditLog.Read.All for reading the registration report

    With delegated authentication the signed-in user also needs a role that can read the
    report, such as Reports Reader, Security Reader or Global Reader.

    :example:

    Find admins who can't complete multifactor authentication with a method the
    authentication methods policy allows:

    .. code-block:: yaml

        policies:
          - name: entraid-admins-not-mfa-capable
            resource: azure.entraid-user-registration-details
            filters:
              - isAdmin: true
              - isMfaCapable: false

    :example:

    Find member users who haven't registered any multifactor authentication method:

    .. code-block:: yaml

        policies:
          - name: entraid-members-without-mfa
            resource: azure.entraid-user-registration-details
            filters:
              - userType: member
              - isMfaRegistered: false

    :example:

    Find users whose only registered method is a mobile phone (SMS or voice):

    .. code-block:: yaml

        policies:
          - name: entraid-users-mobile-phone-only
            resource: azure.entraid-user-registration-details
            filters:
              - type: value
                key: methodsRegistered
                value: [mobilePhone]
    """

    def __init__(self, ctx, data):
        super().__init__(ctx, data)
        self.source = GraphSource(self)

    class resource_type(GraphTypeInfo):
        doc_groups = ['EntraID', 'Identity']
        enum_spec = (REGISTRATION_DETAILS_ENDPOINT, 'list', None)
        id = 'id'
        name = 'userDisplayName'
        date = 'lastUpdatedDateTime'
        default_report_fields = (
            'userDisplayName',
            'userPrincipalName',
            'userType',
            'isAdmin',
            'isMfaRegistered',
            'isMfaCapable',
            'isSsprCapable',
            'isPasswordlessCapable',
            'methodsRegistered',
            'lastUpdatedDateTime',
            'id'
        )
        permissions = ('AuditLog.Read.All',)

    def get_graph_resources(self):
        """Get every user's registration details from Microsoft Graph API."""
        try:
            resources = self.list_graph_collection(REGISTRATION_DETAILS_ENDPOINT)
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code in (401, 403):
                log.error(
                    "Insufficient privileges to read the user registration details report. "
                    "Required permission: AuditLog.Read.All"
                )
            raise
        log.debug(f"Retrieved {len(resources)} user registration details from Graph API")
        return resources
