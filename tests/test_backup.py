# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import pytest
from botocore.exceptions import ClientError
from pytest_terraform import terraform

from c7n.resources import backup

from .common import BaseTest


class BackupTest(BaseTest):
    def test_augment(self):
        factory = self.replay_flight_data("test_backup_augment")
        p = self.load_policy(
            {'name': 'all-backup', 'resource': 'aws.backup-plan'}, session_factory=factory
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        plan = resources.pop()
        self.assertEqual(plan['Tags'], [{'Key': 'App', 'Value': 'Backups'}])
        self.assertTrue('Rules' in plan)

        self.assertEqual(p.resource_manager.get_arns([plan]), [plan['BackupPlanArn']])
        resources = p.resource_manager.get_resources([plan['BackupPlanId']])
        self.assertEqual(len(resources), 1)


class BackupPlanTest(BaseTest):
    def test_backup_plan_tag_untag(self):
        factory = self.replay_flight_data("test_backup_plan_tag_untag")
        p = self.load_policy(
            {
                "name": "backup-plan-tag",
                "resource": "backup-plan",
                "filters": [{"tag:target-tag": "present"}],
                "actions": [
                    {"type": "remove-tag", "tags": ["target-tag"]},
                ],
            },
            session_factory=factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        client = factory().client("backup")
        tag = client.list_tags(ResourceArn=resources[0]['BackupPlanArn'])
        self.assertEqual(len(tag.get('Tags')), 0)

    def test_backup_plan_delete(self):
        factory = self.replay_flight_data("test_backup_plan_delete")
        p = self.load_policy(
            {
                "name": "backup-plan-delete",
                "resource": "backup-plan",
                "filters": [
                    {
                        "type": "value",
                        "key": "BackupPlanName",
                        "value": "test-backup-plan",
                    },
                ],
                "actions": [
                    {
                        "type": "delete",
                    },
                ],
            },
            session_factory=factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

        # Verify the backup plan was deleted
        client = factory().client("backup")
        plans = client.list_backup_plans().get('BackupPlansList', [])
        plan_ids = [p['BackupPlanId'] for p in plans]
        self.assertNotIn(resources[0]['BackupPlanId'], plan_ids)

    def test_backup_plan_delete_with_selections_fails(self):
        factory = self.replay_flight_data("test_backup_plan_delete_with_selections_fails")
        p = self.load_policy(
            {
                "name": "backup-plan-delete",
                "resource": "backup-plan",
                "filters": [
                    {
                        "type": "value",
                        "key": "BackupPlanName",
                        "value": "test-backup-plan",
                    },
                ],
                "actions": [
                    {
                        "type": "delete",
                    },
                ],
            },
            session_factory=factory,
        )
        with self.assertRaises(ClientError) as ctx:
            p.run()
        self.assertEqual(ctx.exception.response['Error']['Code'], 'InvalidRequestException')

    def test_backup_plan_delete_with_remove_selections(self):
        factory = self.replay_flight_data("test_backup_plan_delete_with_remove_selections")
        p = self.load_policy(
            {
                "name": "backup-plan-delete",
                "resource": "backup-plan",
                "filters": [
                    {
                        "type": "value",
                        "key": "BackupPlanName",
                        "value": "test-backup-plan",
                    },
                ],
                "actions": [
                    {
                        "type": "delete",
                        "remove-selections": True,
                    },
                ],
            },
            session_factory=factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

        # Verify the backup plan was deleted
        client = factory().client("backup")
        plans = client.list_backup_plans().get('BackupPlansList', [])
        plan_ids = [p['BackupPlanId'] for p in plans]
        self.assertNotIn(resources[0]['BackupPlanId'], plan_ids)


def vault_names(factory):
    vaults = factory().client("backup").list_backup_vaults().get('BackupVaultList', [])
    return [v['BackupVaultName'] for v in vaults]


@terraform('backup_vault_get_resources')
def test_backup_vault_get_resources(test, backup_vault_get_resources):
    factory = test.replay_flight_data('test_backup_vault_get_resources')
    name = backup_vault_get_resources['aws_backup_vault.test.name']
    p = test.load_policy(
        {"name": "backup-vault", "resource": "backup-vault"}, session_factory=factory
    )
    resources = p.resource_manager.get_resources([name])
    assert len(resources) == 1
    assert resources[0]['BackupVaultArn'] == backup_vault_get_resources[
        'aws_backup_vault.test.arn']
    assert resources[0]['Tags'] == [{'Key': 'target-tag', 'Value': 'target-value'}]


@terraform('backup_vault_tag_untag')
def test_backup_vault_tag_untag(test, backup_vault_tag_untag):
    factory = test.replay_flight_data("test_backup_vault_tag_untag")
    p = test.load_policy(
        {
            "name": "backup-vault-tag",
            "resource": "backup-vault",
            "filters": [
                {"BackupVaultName": backup_vault_tag_untag['aws_backup_vault.test.name']},
                {"tag:target-tag": "present"},
            ],
            "actions": [
                {"type": "remove-tag", "tags": ["target-tag"]},
            ],
        },
        session_factory=factory,
    )
    resources = p.run()
    assert len(resources) == 1
    client = factory().client("backup")
    tags = client.list_tags(ResourceArn=resources[0]['BackupVaultArn'])
    assert tags.get('Tags') == {}


@terraform('backup_vault_kms_filter')
def test_backup_vault_kms_filter(test, backup_vault_kms_filter):
    factory = test.replay_flight_data('test_backup_vault_kms_filter')
    p = test.load_policy(
        {
            'name': 'test-backup-vault-kms-filter',
            'resource': 'backup-vault',
            'filters': [
                {'BackupVaultName': backup_vault_kms_filter['aws_backup_vault.test.name']},
                {'type': 'kms-key', 'key': 'c7n:AliasName', 'value': 'alias/aws/backup'},
            ],
        },
        session_factory=factory,
    )
    resources = p.run()
    assert len(resources) == 1
    assert resources[0]['EncryptionKeyArn'] == backup_vault_kms_filter[
        'aws_backup_vault.test.kms_key_arn']


@terraform('backup_vault_delete')
def test_backup_vault_delete(test, backup_vault_delete):
    factory = test.replay_flight_data("test_backup_vault_delete")
    name = backup_vault_delete['aws_backup_vault.test.name']
    p = test.load_policy(
        {
            "name": "backup-vault-delete",
            "resource": "backup-vault",
            "filters": [{"BackupVaultName": name}],
            "actions": [{"type": "delete"}],
        },
        session_factory=factory,
    )
    resources = p.run()
    assert len(resources) == 1
    assert name not in vault_names(factory)


@terraform('backup_vault_delete_recovery_points_fails')
def test_backup_vault_delete_with_recovery_points_fails(
    test, backup_vault_delete_recovery_points_fails
):
    factory = test.replay_flight_data("test_backup_vault_delete_with_recovery_points_fails")
    name = backup_vault_delete_recovery_points_fails['aws_backup_vault.test.name']
    p = test.load_policy(
        {
            "name": "backup-vault-delete",
            "resource": "backup-vault",
            "filters": [{"BackupVaultName": name}],
            "actions": [{"type": "delete"}],
        },
        session_factory=factory,
    )
    with pytest.raises(ClientError) as excinfo:
        p.run()
    assert excinfo.value.response['Error']['Code'] == 'InvalidRequestException'


@terraform('backup_vault_delete_remove_recovery_points')
def test_backup_vault_delete_with_remove_recovery_points(
    test, backup_vault_delete_remove_recovery_points
):
    factory = test.replay_flight_data("test_backup_vault_delete_with_remove_recovery_points")
    if not test.recording:
        test.patch(backup.time, 'sleep', lambda _: None)
    name = backup_vault_delete_remove_recovery_points['aws_backup_vault.test.name']
    p = test.load_policy(
        {
            "name": "backup-vault-delete",
            "resource": "backup-vault",
            "filters": [{"BackupVaultName": name}],
            "actions": [{"type": "delete", "remove-recovery-points": True}],
        },
        session_factory=factory,
    )
    resources = p.run()
    assert len(resources) == 1
    assert resources[0]['NumberOfRecoveryPoints'] > 0
    assert name not in vault_names(factory)
