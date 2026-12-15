# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import time

from c7n.actions import BaseAction
from c7n.manager import resources
from c7n.filters.kms import KmsRelatedFilter
from c7n.query import QueryResourceManager, TypeInfo, DescribeSource, ConfigSource
from c7n.tags import universal_augment
from c7n.utils import local_session, type_schema


class DescribeBackup(DescribeSource):

    def augment(self, resources):
        resources = super(DescribeBackup, self).augment(resources)
        client = local_session(self.manager.session_factory).client('backup')
        results = []
        for r in resources:
            plan = r.pop('BackupPlan', {})
            r.update(plan)
            try:
                tags = client.list_tags(ResourceArn=r['BackupPlanArn']).get('Tags', {})
            except client.exceptions.ResourceNotFoundException:
                continue
            r['Tags'] = [{'Key': k, 'Value': v} for k, v in tags.items()]
            results.append(r)
        return results

    def get_resources(self, resource_ids, cache=True):
        client = local_session(self.manager.session_factory).client('backup')
        resources = []

        for rid in resource_ids:
            try:
                r = client.get_backup_plan(BackupPlanId=rid)
                plan = r.pop('BackupPlan', {})
                r.update(plan)
                resources.append(r)
            except client.exceptions.ResourceNotFoundException:
                continue
        return resources


@resources.register('backup-plan')
class BackupPlan(QueryResourceManager):

    class resource_type(TypeInfo):
        service = 'backup'
        enum_spec = ('list_backup_plans', 'BackupPlansList', None)
        detail_spec = ('get_backup_plan', 'BackupPlanId', 'BackupPlanId', None)
        id = 'BackupPlanName'
        name = 'BackupPlanId'
        arn = 'BackupPlanArn'
        config_type = cfn_type = 'AWS::Backup::BackupPlan'
        universal_taggable = object()
        permissions_augment = ("backup:ListTags",)

    source_mapping = {
        'describe': DescribeBackup,
        'config': ConfigSource
    }


@BackupPlan.action_registry.register('delete')
class BackupPlanDeleteAction(BaseAction):
    """
    Action to delete a backup plan.

    Only works against empty Backup Plans (unless `remove-selections` is
    provided, which will empty them out for you).

    :example:

    .. code-block:: yaml

        policies:
          - name: backup-plan-removal
            resource: aws.backup-plan
            filters:
              - type: value
                key: "BackupPlanName"
                value: "test-backup-plan"
                op: eq
            actions:
              - type: delete
                # If there are any selections still in the plan, remove them first.
                remove-selections: true
    """

    schema = type_schema('delete', **{'remove-selections': {'type': 'boolean'}})
    permissions = (
        "backup:ListBackupSelections",
        "backup:DeleteBackupSelection",
        "backup:DeleteBackupPlan",
    )

    def process(self, resources):
        client = local_session(self.manager.session_factory).client(
            self.manager.get_model().service
        )

        for r in resources:
            self.process_resource(client, r)

    def get_selections_for_plan(self, client, backup_plan_id):
        selections = []
        paginator = client.get_paginator('list_backup_selections')

        result = self.manager.retry(
            paginator.paginate(BackupPlanId=backup_plan_id).build_full_result
        )
        for selection_data in result.get("BackupSelectionsList", []):
            selections.append(selection_data['SelectionId'])

        return selections

    def process_resource(self, client, resource):
        backup_plan_id = resource['BackupPlanId']

        # Without `remove-selections`, a non-empty plan makes the delete call
        # raise, which is surfaced to the user.
        if self.data.get("remove-selections", False):
            for selection_id in self.get_selections_for_plan(client, backup_plan_id):
                self.manager.retry(
                    client.delete_backup_selection,
                    BackupPlanId=backup_plan_id,
                    SelectionId=selection_id,
                    ignore_err_codes=('ResourceNotFoundException',),
                )

        self.manager.retry(
            client.delete_backup_plan,
            BackupPlanId=backup_plan_id,
            ignore_err_codes=('ResourceNotFoundException',),
        )


class DescribeVault(DescribeSource):

    def augment(self, resources):
        return universal_augment(self.manager, super(DescribeVault, self).augment(resources))


@resources.register('backup-vault')
class BackupVault(QueryResourceManager):

    class resource_type(TypeInfo):
        service = 'backup'
        enum_spec = ('list_backup_vaults', 'BackupVaultList', None)
        detail_spec = ('describe_backup_vault', 'BackupVaultName', 'BackupVaultName', None)
        name = id = 'BackupVaultName'
        arn = 'BackupVaultArn'
        arn_type = 'backup-vault'
        universal_taggable = object()
        config_type = cfn_type = 'AWS::Backup::BackupVault'

    source_mapping = {
        'describe': DescribeVault,
        'config': ConfigSource
    }


@BackupVault.filter_registry.register('kms-key')
class KmsFilter(KmsRelatedFilter):

    RelatedIdsExpression = 'EncryptionKeyArn'


@BackupVault.action_registry.register('delete')
class BackupVaultDeleteAction(BaseAction):
    """
    Action to delete a backup vault.

    Only works against empty Backup Vaults (unless `remove-recovery-points` is
    provided, which will empty them out for you).

    :example:

    .. code-block:: yaml

        policies:
          - name: backup-vault-removal
            resource: aws.backup-vault
            filters:
              - type: value
                key: "BackupVaultName"
                value: "test-vault"
            actions:
              - type: delete
                # If there are any recovery points still in the vault, remove them first.
                remove-recovery-points: true
    """

    schema = type_schema('delete', **{'remove-recovery-points': {'type': 'boolean'}})
    permissions = (
        "backup:ListRecoveryPointsByBackupVault",
        "backup:DeleteRecoveryPoint",
        "backup:DeleteBackupVault",
    )
    poll_interval = 10
    max_polls = 30

    def process(self, resources):
        client = local_session(self.manager.session_factory).client(
            self.manager.get_model().service
        )
        vault_names = [r['BackupVaultName'] for r in resources]

        # Without `remove-recovery-points`, a non-empty vault makes the delete
        # call raise, which is surfaced to the user.
        timed_out = set()
        if self.data.get("remove-recovery-points", False):
            emptying = [n for n in vault_names if self.delete_recovery_points(client, n)]
            timed_out = self.wait_for_recovery_points_deleted(client, emptying)

        for name in vault_names:
            if name in timed_out:
                continue
            self.manager.retry(
                client.delete_backup_vault,
                BackupVaultName=name,
                ignore_err_codes=('ResourceNotFoundException',),
            )

    def get_recovery_points_for_vault(self, client, backup_vault_name):
        recovery_points = []
        paginator = client.get_paginator('list_recovery_points_by_backup_vault')

        result = self.manager.retry(
            paginator.paginate(BackupVaultName=backup_vault_name).build_full_result
        )
        for recovery_point_data in result.get("RecoveryPoints", []):
            recovery_points.append(recovery_point_data['RecoveryPointArn'])

        return recovery_points

    def delete_recovery_points(self, client, backup_vault_name):
        recovery_points = self.get_recovery_points_for_vault(client, backup_vault_name)
        for recovery_point_arn in recovery_points:
            self.manager.retry(
                client.delete_recovery_point,
                BackupVaultName=backup_vault_name,
                RecoveryPointArn=recovery_point_arn,
                ignore_err_codes=('ResourceNotFoundException',),
            )
        return bool(recovery_points)

    def wait_for_recovery_points_deleted(self, client, vault_names):
        # Recovery point deletion is asynchronous; a vault delete fails until they're gone.
        pending = set(vault_names)
        for attempt in range(self.max_polls):
            if not pending:
                break
            if attempt:
                time.sleep(self.poll_interval)
            pending = {n for n in pending if self.get_recovery_points_for_vault(client, n)}
        if pending:
            self.log.warning(
                "Timed out waiting for recovery points to delete, skipping backup vaults: %s",
                ", ".join(sorted(pending)),
            )
        return pending
