# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

"""

**Security Notes**
- All resources request ONLY EntraID permissions, not SharePoint/Exchange/Teams data access
- Microsoft 365 groups may reference connected SharePoint/Teams resources but no direct access
- Unknown status (permission errors) causes resources to be skipped to avoid false results
"""

# Import all EntraID resources to ensure they are properly registered
from c7n_azure.resources.entraid_user import EntraIDUser  # noqa: F401
from c7n_azure.resources.entraid_group import EntraIDGroup  # noqa: F401
from c7n_azure.resources.entraid_organization import EntraIDOrganization  # noqa: F401
from c7n_azure.resources.entraid_conditional_access import EntraIDConditionalAccessPolicy  # noqa: F401
from c7n_azure.resources.entraid_security_defaults import EntraIDSecurityDefaults  # noqa: F401
from c7n_azure.resources.entraid_authorization_policy import EntraIDAuthorizationPolicy  # noqa: F401
from c7n_azure.resources.entraid_named_locations import EntraIDNamedLocation  # noqa: F401
from c7n_azure.resources.entraid_application import EntraIDApplication  # noqa: F401
from c7n_azure.resources.entraid_application import EntraIDServicePrincipal  # noqa: F401
from c7n_azure.resources.entraid_user_registration_details import (  # noqa: F401
    EntraIDUserRegistrationDetails,
)
