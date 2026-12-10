# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

from azure.mgmt.network.models import RetentionPolicyParameters
from msrestazure.tools import parse_resource_id

from c7n.exceptions import PolicyExecutionError, PolicyValidationError
from c7n.utils import type_schema
from c7n_azure.actions.base import AzureBaseAction
from c7n_azure.filters import FlowLogsFilter
from c7n_azure.provider import resources
from c7n_azure.resources.arm import ArmResourceManager


@resources.register('vnet')
class Vnet(ArmResourceManager):
    """Virtual Networks Resource

    :example:

    This set of policies will find all Virtual Networks that do not have DDOS protection enabled.

    .. code-block:: yaml

        policies:
          - name: find-vnets-ddos-protection-disabled
            resource: azure.vnet
            filters:
              - type: value
                key: properties.enableDdosProtection
                op: equal
                value: False

    """

    class resource_type(ArmResourceManager.resource_type):
        doc_groups = ['Networking']

        service = 'azure.mgmt.network'
        client = 'NetworkManagementClient'
        enum_spec = ('virtual_networks', 'list_all', None)
        resource_type = 'Microsoft.Network/virtualNetworks'


@Vnet.filter_registry.register('flow-logs')
class FlowLogs(FlowLogsFilter):
    """Filter a Virtual Network by its associated (virtual network) flow logs.

    :example:

    Find all virtual networks with no flow logs configured, or with a flow-log
    retention less than 90 days. A retention of 0 days means logs are retained
    indefinitely and is treated as compliant (CIS Azure Foundations 8.8).

    .. code-block:: yaml

        policies:
          - name: vnet-flow-log-retention-below-90-days
            resource: azure.vnet
            filters:
              - or:
                - type: flow-logs
                  key: logs
                  value: empty
                - and:
                  - type: flow-logs
                    key: logs[0].retentionPolicy.days
                    op: ne
                    value: 0
                  - type: flow-logs
                    key: logs[0].retentionPolicy.days
                    op: lt
                    value: 90
    """


@Vnet.action_registry.register('set-flow-log')
class SetFlowLog(AzureBaseAction):
    """Update the (virtual network) flow log already configured on a Virtual Network.

    This only edits an existing flow log (e.g. its retention or enabled state); it
    does not create one for a vnet that has none. ``storage-account``, if given,
    moves the flow log to a different storage account; otherwise the existing one
    is left as-is. A vnet with no existing flow log raises a ``PolicyExecutionError``
    rather than silently creating one, since choosing a storage account and Network
    Watcher for a brand-new flow log requires a decision this action doesn't make.

    ``retention`` sets an exact retention period in days (with ``0`` for indefinite
    retention). ``min-retention`` acts as a floor instead: it raises retention to
    at least ``min-retention`` days, leaving existing values at or above the floor
    or set to ``0`` (indefinite) untouched.

    :example:

    Bring vnets found by the ``flow-logs`` filter into compliance with a 90-day
    retention (CIS Azure Foundations 8.8).

    .. code-block:: yaml

        policies:
          - name: enable-vnet-flow-log-retention
            resource: azure.vnet
            filters:
              - and:
                - type: flow-logs
                  key: logs[0].retentionPolicy.days
                  op: ne
                  value: 0
                - type: flow-logs
                  key: logs[0].retentionPolicy.days
                  op: lt
                  value: 90
            actions:
              - type: set-flow-log
                enabled: true
                retention: 90
    """

    schema = type_schema(
        'set-flow-log',
        **{
            'storage-account': {'type': 'string'},
            'enabled': {'type': 'boolean'},
            'retention': {'type': 'integer', 'minimum': 0},
            'min-retention': {'type': 'integer', 'minimum': 1},
        }
    )

    def validate(self):
        if 'retention' in self.data and 'min-retention' in self.data:
            raise PolicyValidationError(
                "set-flow-log cannot specify both 'retention' and 'min-retention'")
        storage_account = self.data.get('storage-account')
        if storage_account is not None:
            parsed = parse_resource_id(storage_account)
            if not (
                    parsed.get('subscription') and
                    parsed.get('resource_group') and
                    parsed.get('namespace', '').lower() == 'microsoft.storage' and
                    parsed.get('type', '').lower() == 'storageaccounts' and
                    parsed.get('resource_name')):
                raise PolicyValidationError(
                    "set-flow-log storage-account must be a full resource id, "
                    f"got: {storage_account}")

    def _prepare_processing(self):
        self.client = self.manager.get_client()

    def _process_resources(self, resources, event):
        # AzureBaseAction logs and swallows per-resource errors outside pytest, so
        # the policy would report success with vnets left unchanged. Keep going
        # through the rest of the chunk, then raise one error listing every failure.
        self._prepare_processing()
        failures = []
        for r in resources:
            try:
                result = self._process_resource(r)
                if result is not None:
                    self._log_modified_resource(r, result)
            except Exception as e:
                self.log.exception(f"{self.type} failed for '{r['name']}'.",
                                   extra=self._get_action_log_metadata(r))
                failures.append(f"'{r['name']}': {e}")
        if failures:
            raise PolicyExecutionError(
                f"{self.type} failed for {len(failures)} resource(s): {'; '.join(failures)}")

    def handle_exceptions(self, exceptions):
        # Each parallel chunk raises its own aggregated error; report all of them.
        if len(exceptions) == 1:
            raise exceptions[0]
        raise PolicyExecutionError('; '.join(str(e) for e in exceptions))

    def _process_resource(self, resource):
        existing_logs = resource['properties'].get('flowLogs', [])
        if not existing_logs:
            raise PolicyExecutionError(
                f"set-flow-log only updates an existing flow log; '{resource['name']}' has none")

        parsed_id = parse_resource_id(existing_logs[0]['id'])
        watcher_rg = parsed_id['resource_group']
        watcher_name = parsed_id['name']
        flow_log_name = parsed_id['resource_name']

        # Flow logs have no partial update (only update_tags), and create_or_update
        # replaces the whole resource. Modify only the requested fields on the
        # existing model and PUT it back, so anything this action doesn't manage
        # (Traffic Analytics, format, tags, ...) is preserved.
        flow_log = self.client.flow_logs.get(watcher_rg, watcher_name, flow_log_name)
        changed = False
        if 'enabled' in self.data and flow_log.enabled != self.data['enabled']:
            flow_log.enabled = self.data['enabled']
            changed = True
        if 'retention' in self.data:
            retention = self.data['retention']
            retention_enabled = retention != 0
            policy = flow_log.retention_policy
            if policy is None or policy.days != retention or policy.enabled != retention_enabled:
                flow_log.retention_policy = RetentionPolicyParameters(
                    days=retention, enabled=retention_enabled)
                changed = True
        elif 'min-retention' in self.data:
            min_retention = self.data['min-retention']
            policy = flow_log.retention_policy
            if policy is None or policy.days is None or (
                    policy.days != 0 and policy.days < min_retention):
                flow_log.retention_policy = RetentionPolicyParameters(
                    days=min_retention, enabled=True)
                changed = True
        if 'storage-account' in self.data and (
                not flow_log.storage_id or
                flow_log.storage_id.lower() != self.data['storage-account'].lower()):
            flow_log.storage_id = self.data['storage-account']
            changed = True

        if not changed:
            return None

        self.client.flow_logs.begin_create_or_update(
            watcher_rg, watcher_name, flow_log_name, flow_log
        ).result()

        return f"flow log '{flow_log_name}' updated on network watcher '{watcher_name}'"
