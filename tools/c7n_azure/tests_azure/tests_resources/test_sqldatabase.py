# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
from azure.core.exceptions import HttpResponseError
from azure.mgmt.sql.models import (
    DatabaseUpdate,
    FailoverGroup,
    Sku,
    BackupShortTermRetentionPolicy,
)
from ..azure_common import BaseTest, arm_template, cassette_name, requires_arm_polling
from c7n_azure.resources.sqldatabase import (
    BackupRetentionPolicyHelper,
    ShortTermBackupRetentionPolicyAction,
    SqlDatabase,
)
from c7n_azure.session import Session
from c7n_azure.utils import ResourceIdParser
from unittest.mock import MagicMock, patch

from c7n.exceptions import PolicyValidationError
from c7n.utils import local_session


class SqlDatabaseTest(BaseTest):

    def setUp(self):
        super(SqlDatabaseTest, self).setUp()
        self.client = local_session(Session).client('azure.mgmt.sql.SqlManagementClient')

    def test_sql_database_schema_validate(self):
        with self.sign_out_patch():
            p = self.load_policy({
                'name': 'test-sql-database-schema-validate',
                'resource': 'azure.sql-database'
            }, validate=True)
            self.assertTrue(p)

            # test alias for back-compatibility
            p = self.load_policy({
                'name': 'test-sql-database-schema-validate',
                'resource': 'azure.sqldatabase'
            }, validate=True)
            self.assertTrue(p)

    @arm_template('sqlserver.json')
    def test_get_database_by_name(self):
        p = self.load_policy({
            'name': 'test-get-database-by-name',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cctestdb'
                },
                {
                    'type': 'value',
                    'key': 'sku.tier',
                    'op': 'eq',
                    'value': 'Standard'
                }
            ]
        })

        resources = p.run()
        self._assert_found_only_test_database(resources)

    @arm_template('sqlserver.json')
    def _assert_found_only_test_database(self, resources):
        self.assertEqual(len(resources), 1)
        db = resources[0]

        self.assertEqual(db.get('name'), 'cctestdb')

    @arm_template('sqlserver.json')
    @patch('azure.mgmt.sql.operations.DatabasesOperations.begin_update')
    def test_resize_action(self, update_mock):
        p = self.load_policy({
            'name': 'resize-sqldatabase',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'value': 'cctestdb'
                }
            ],
            'actions': [
                {
                    'type': 'resize',
                    'tier': 'Standard',
                    'capacity': 100,
                    'max_size_bytes': 21474836480
                }
            ],
        })

        self.resources = p.run()
        self.assertEqual(len(self.resources), 1)
        self.assertEqual(self.resources[0]['name'], 'cctestdb')

        parent_id = ResourceIdParser.get_resource_name(self.resources[0]['c7n:parent-id'])
        expected_db_update = DatabaseUpdate(sku=Sku(capacity=100, tier='Standard', name='Standard'),
                                            max_size_bytes=21474836480)

        update_mock.assert_called_once()
        _, args, _ = update_mock.mock_calls[0]
        self.assertEqual('test_sqlserver', args[0])
        self.assertEqual(parent_id, args[1])
        self.assertEqual('cctestdb', args[2])
        self.assertEqual(expected_db_update, args[3])

    def test_data_encryption_filter(self):
        p = self.load_policy({
            'name': 'test-azure-sql-database',
            'resource': 'azure.sql-database',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'value': 'cctestdb'
                },
                {
                    'type': 'transparent-data-encryption',
                    'enabled': True
                }],
        })
        resources = p.run()
        self.assertEqual(1, len(resources))

    def test_data_masking_filter(self):
        p = self.load_policy({
            'name': 'test-azure-sql-database',
            'resource': 'azure.sql-database',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'value': 'cctestdb'
                },
                {
                    'type': 'data-masking-policy',
                    'enabled': False
                }],
        })
        resources = p.run()
        self.assertEqual(1, len(resources))


class ShortTermBackupRetentionPolicyFilterTest(BaseTest):

    def test_validate_short_term_backup_retention_policy_filter_schema_validate(self):
        with self.sign_out_patch():
            p = self.load_policy({
                'name': 'short-term-schema-validate',
                'resource': 'azure.sqldatabase',
                'filters': [
                    {
                        'type': 'short-term-backup-retention-policy',
                        'op': 'gte',
                        'retention-period-days': 60
                    }
                ]
            }, validate=True)
            self.assertTrue(p)

    def test_find_database_with_short_term_retention_at_14_days(self):
        p = self.load_policy({
            'name': 'find-database-with-short-term-retention-at-14-days',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cctestdb'
                },
                {
                    'type': 'short-term-backup-retention-policy',
                    'retention-period-days': 14
                }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_filter_database_with_short_term_retention_at_14_days(self):
        p = self.load_policy({
            'name': 'find-database-with-short-term-retention-at-14-days',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cctestdb'
                },
                {
                    'type': 'short-term-backup-retention-policy',
                    'op': 'ne',
                    'retention-period-days': 14
                }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 0)


class LongTermBackupRetentionPolicyFilterTest(BaseTest):

    def test_validate_long_term_backup_retention_policy_filter_schema_validate(self):
        with self.sign_out_patch():
            p = self.load_policy({
                'name': 'long-term-schema-validate',
                'resource': 'azure.sqldatabase',
                'filters': [
                    {
                        'type': 'long-term-backup-retention-policy',
                        'backup-type': 'weekly',
                        'op': 'gt',
                        'retention-period': 1,
                        'retention-period-units': 'year'
                    }
                ]
            }, validate=True)
            self.assertTrue(p)

    def test_find_database_with_weekly_backup_retention_less_than_2_months(self):

        p = self.load_policy({
            'name': 'find-db-with-weekly-backup-retention-less-than-2-months',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cclongtermretentiondb',
                },
                {
                    'type': 'long-term-backup-retention-policy',
                    'backup-type': 'weekly',
                    'op': 'lt',
                    'retention-period': 2,
                    'retention-period-units': 'months',
                }
            ]
        })

        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_filter_database_with_yearly_backup_retention_more_than_18_months(self):

        p = self.load_policy({
            'name': 'filter-db-with-yearly-backup-retention-more-than-18-months',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cctestdb'
                },
                {
                    'type': 'long-term-backup-retention-policy',
                    'backup-type': 'yearly',
                    'op': 'lte',
                    'retention-period': 18,
                    'retention-period-units': 'months'
                }
            ]
        })

        resources = p.run()
        self.assertEqual(len(resources), 0)

    def test_find_database_with_long_term_policy_using_filter_or_operator(self):

        p = self.load_policy({
            'name': 'test-find-database-with-long-term-policy-using-filter-or-operator',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cclongtermretentiondb'
                },
                {
                    'or': [
                        {
                            'type': 'long-term-backup-retention-policy',
                            'backup-type': 'monthly',
                            'op': 'gte',
                            'retention-period': 12,
                            'retention-period-units': 'months'
                        },
                        {
                            'type': 'long-term-backup-retention-policy',
                            'backup-type': 'monthly',
                            'op': 'gte',
                            'retention-period': 1,
                            'retention-period-units': 'year'
                        },
                    ]
                }
            ]
        })

        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_filter_database_with_retention_period_unit_mismatch(self):

        p = self.load_policy({
            'name': 'test-filter-database-with-retention-period-unit-mismatch',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cctestdb'
                },
                {
                    'type': 'long-term-backup-retention-policy',
                    'backup-type': 'weekly',
                    'op': 'eq',
                    'retention-period': 2,
                    'retention-period-units': 'weeks'
                }
            ]
        })

        resources = p.run()
        self.assertEqual(len(resources), 0)


class ShortTermBackupRetentionPolicyActionSchemaTest(BaseTest):

    def test_schema_with_valid_short_term_retention_period_values(self):
        for period in ShortTermBackupRetentionPolicyAction.VALID_RETENTION_PERIOD_DAYS:
            self._test_retention_period_days(days=period, valid=True)

    def test_schema_with_invalid_short_term_retention_period_values(self):
        for period in [5, 10, 20, 100]:
            self._test_retention_period_days(days=period, valid=False)

    def _test_retention_period_days(self, days, valid=True):

        def do_validation():
            with self.sign_out_patch():
                p = self.load_policy({
                    'name': 'short-term-action-schema-validate',
                    'resource': 'azure.sqldatabase',
                    'actions': [
                        {
                            'type': 'update-short-term-backup-retention-policy',
                            'retention-period-days': days
                        }
                    ]
                }, validate=True)
                return p

        if valid:
            p = do_validation()
            self.assertTrue(p, "Expected {} to be a valid retention period".format(days))
        else:
            with self.assertRaises(PolicyValidationError,
                    msg="Expected {} to be an invalid retention period".format(days)):
                do_validation()


# NOTE: Normally, updating the retention policy on a DB requires ARM polling to know when the
# operation has finished. However, this polling happens client-side and causes the tests to complete
# slowly. In order to speed these up, the cassettes were manually modified to immediately return the
# completed operation.
@requires_arm_polling
class ShortTermBackupRetentionPolicyActionTest(BaseTest):

    @classmethod
    def setUpClass(cls, *args, **kwargs):
        super(ShortTermBackupRetentionPolicyActionTest, cls).setUpClass(*args, **kwargs)
        cls.client = local_session(Session).client('azure.mgmt.sql.SqlManagementClient') \
            .backup_short_term_retention_policies

    def tearDown(self, *args, **kwargs):
        super(ShortTermBackupRetentionPolicyActionTest, self).tearDown(*args, **kwargs)
        args = list(self.retention_policy_context)
        args.append(BackupShortTermRetentionPolicy(retention_days=14))
        reverted_policy = ShortTermBackupRetentionPolicyActionTest.client.begin_create_or_update(
            *args).result()
        self.assertEqual(reverted_policy.retention_days, 14)

    @arm_template('sqlserver.json')
    def test_update_short_term_backup_retention_policy(self):
        p = self.load_policy({
            'name': 'test-update-short-term-backup-retention-policy',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cctestdb'
                },
            ],
            'actions': [
                {
                    'type': 'update-short-term-backup-retention-policy',
                    'retention-period-days': 28
                }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.retention_policy_context = \
            BackupRetentionPolicyHelper.get_backup_retention_policy_context(resources[0])
        self._assert_retention_period_equal(28)

    def _assert_retention_period_equal(self, days):
        current_retention_period = ShortTermBackupRetentionPolicyActionTest.client.get(
            *self.retention_policy_context
        )
        self.assertEqual(current_retention_period.retention_days, days)


class LongTermBackupRetentionPolicyActionSchemaTest(BaseTest):

    def test_schema_for_long_term_backup_retention_policy_action(self):
        with self.sign_out_patch():
            p = self.load_policy({
                'name': 'long-term-action-schema-validate',
                'resource': 'azure.sqldatabase',
                'actions': [
                    {
                        'type': 'update-long-term-backup-retention-policy',
                        'backup-type': 'weekly',
                        'retention-period': 2,
                        'retention-period-units': 'weeks'
                    }
                ]
            }, validate=True)
            self.assertTrue(p)


# NOTE: Normally, updating the retention policy on a DB requires ARM polling to know when the
# operation has finished. However, this polling happens client-side and causes the tests to complete
# slowly. In order to speed these up, the cassettes were manually modified to immediately return the
# completed operation.
@requires_arm_polling
class LongTermBackupRetentionPolicyActionTest(BaseTest):

    @classmethod
    def setUpClass(cls, *args, **kwargs):
        super(LongTermBackupRetentionPolicyActionTest, cls).setUpClass(*args, **kwargs)
        cls.client = local_session(Session).client('azure.mgmt.sql.SqlManagementClient') \
            .long_term_retention_policies

    def tearDown(self, *args, **kwargs):
        default_long_term_policy = {
            'weekly_retention': 'P1M',
            'monthly_retention': 'P12M',
            'yearly_retention': None
        }

        super(LongTermBackupRetentionPolicyActionTest, self).tearDown(*args, **kwargs)

        params = list(self.retention_policy_context)
        params.append(default_long_term_policy)
        reverted_policy = LongTermBackupRetentionPolicyActionTest.client.begin_create_or_update(
            *params).result()

        self.assertEqual(reverted_policy.weekly_retention, 'P1M')
        self.assertEqual(reverted_policy.monthly_retention, 'P12M')
        self.assertEqual(reverted_policy.yearly_retention, 'PT0S')

    @arm_template('sqlserver.json')
    def test_update_weekly_retention_policy(self):

        p = self.load_policy({
            'name': 'test-update-weekly-retention-policy',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cclongtermretentiondb'
                },
            ],
            'actions': [
                {
                    'type': 'update-long-term-backup-retention-policy',
                    'backup-type': 'weekly',
                    'retention-period': 10,
                    'retention-period-units': 'days',
                }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.retention_policy_context = \
            BackupRetentionPolicyHelper.get_backup_retention_policy_context(resources[0])
        self._assert_retention_period_equal(
            BackupRetentionPolicyHelper.LongTermBackupType.weekly.retention_property,
            'P10D'
        )

    @arm_template('sqlserver.json')
    def test_update_monthly_retention_policy(self):
        p = self.load_policy({
            'name': 'test-update-monthly-retention-policy',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cclongtermretentiondb'
                },
            ],
            'actions': [
                {
                    'type': 'update-long-term-backup-retention-policy',
                    'backup-type': 'monthly',
                    'retention-period': 6,
                    'retention-period-units': 'weeks',
                }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.retention_policy_context = \
            BackupRetentionPolicyHelper.get_backup_retention_policy_context(resources[0])
        self._assert_retention_period_equal(
            BackupRetentionPolicyHelper.LongTermBackupType.monthly.retention_property,
            'P6W'
        )

    @arm_template('sqlserver.json')
    def test_update_yearly_retention_policy(self):
        p = self.load_policy({
            'name': 'test-update-yearly-retention-policy',
            'resource': 'azure.sqldatabase',
            'filters': [
                {
                    'type': 'value',
                    'key': 'name',
                    'op': 'eq',
                    'value': 'cclongtermretentiondb'
                },
            ],
            'actions': [
                {
                    'type': 'update-long-term-backup-retention-policy',
                    'backup-type': 'yearly',
                    'retention-period': 2,
                    'retention-period-units': 'years',
                }
            ]
        })
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.retention_policy_context = \
            BackupRetentionPolicyHelper.get_backup_retention_policy_context(resources[0])
        self._assert_retention_period_equal(
            BackupRetentionPolicyHelper.LongTermBackupType.yearly.retention_property,
            'P2Y'
        )

    def _assert_retention_period_equal(self, retention_property, period):
        current_retention_period = LongTermBackupRetentionPolicyActionTest.client.get(
            *self.retention_policy_context
        )
        self.assertEqual(getattr(current_retention_period, retention_property), period)


class SqlDatabaseDataEncryptionFilterTest(BaseTest):

    @cassette_name('data_encryption_filter')
    @arm_template('sqlserver.json')
    def test_filter(self):
        p = self.load_policy({
            'name': 'test-azure-sql-data-encryption',
            'resource': 'azure.sql-database',
            'filters': [
                {'type': 'data-encryption',
                 'enabled': False}],
        })
        resources = p.run()
        self.assertEqual(1, len(resources))
        self.assertEqual('9958f24e-907d-4b98-8b89-a8ac1d748225',
                         resources[0]['properties']['databaseId'])


class SqlDatabaseGeoReplicaFilterTest(BaseTest):

    SUBSCRIPTION_ID = '00000000-0000-0000-0000-000000000000'

    @classmethod
    def _server_id(cls, rg, server):
        return (
            f'/subscriptions/{cls.SUBSCRIPTION_ID}/resourceGroups/{rg}'
            f'/providers/Microsoft.Sql/servers/{server}'
        )

    @classmethod
    def _database(cls, rg, server, name, secondary_type=None, failover_group_id=None,
                  max_size_bytes=2147483648):
        server_id = cls._server_id(rg, server)
        props = {'maxSizeBytes': max_size_bytes}
        if secondary_type is not None:
            props['secondaryType'] = secondary_type
        if failover_group_id is not None:
            props['failoverGroupId'] = failover_group_id
        return {
            'id': f'{server_id}/databases/{name}',
            'name': name,
            'resourceGroup': rg,
            'c7n:parent-id': server_id,
            'properties': props,
        }

    @classmethod
    def _failover_group(cls, rg, server, name, role, database_ids):
        server_id = cls._server_id(rg, server)
        return FailoverGroup.deserialize({
            'id': f'{server_id}/failoverGroups/{name}',
            'name': name,
            'type': 'Microsoft.Sql/servers/failoverGroups',
            'properties': {
                'replicationRole': role,
                'replicationState': 'CATCH_UP',
                'databases': list(database_ids),
            },
        })

    def _run_filter(self, databases, failover_groups_by_server, filter_spec=None, actions=None):
        client = MagicMock()
        client.failover_groups.list_by_server.side_effect = (
            lambda resource_group_name, server_name: failover_groups_by_server.get(
                (resource_group_name.lower(), server_name.lower()), []
            )
        )
        policy_data = {
            'name': 'test-sql-database-geo-replica',
            'resource': 'azure.sql-database',
            'filters': [filter_spec if filter_spec is not None else {'type': 'geo-replica'}],
        }
        if actions is not None:
            policy_data['actions'] = actions

        with self.sign_out_patch(), \
                patch.object(SqlDatabase, 'get_client', return_value=client):
            policy = self.load_policy(policy_data, validate=True)
            with patch.object(policy.resource_manager.source, 'get_resources',
                              return_value=databases), \
                    patch.object(policy.resource_manager, 'augment', side_effect=lambda r: r):
                results = policy.run()
        return results, client

    def test_schema_validation(self):
        valid_filters = [
            {'type': 'geo-replica'},
            {'type': 'geo-replica', 'role': 'any'},
            {'type': 'geo-replica', 'role': 'primary'},
            {'type': 'geo-replica', 'role': 'secondary'},
            {'type': 'geo-replica', 'role': 'secondary', 'secondary-types': ['Geo', 'Standby']},
            {'type': 'geo-replica', 'secondary-types': []},
        ]
        with self.sign_out_patch():
            for spec in valid_filters:
                p = self.load_policy({
                    'name': 'validate-geo-replica',
                    'resource': 'azure.sql-database',
                    'filters': [spec],
                }, validate=True)
                self.assertTrue(p)

            for invalid_spec in [
                {'type': 'geo-replica', 'role': 'replica'},
                {'type': 'geo-replica', 'secondary-types': ['ReadOnly']},
            ]:
                with self.assertRaises(PolicyValidationError):
                    self.load_policy({
                        'name': 'validate-geo-replica-invalid',
                        'resource': 'azure.sql-database',
                        'filters': [invalid_spec],
                    }, validate=True)

    def test_empty_and_master_only_skip_failover_group_lookup(self):
        results, client = self._run_filter([], {})
        self.assertEqual([], results)
        client.failover_groups.list_by_server.assert_not_called()

        master = self._database('rg1', 'srv1', 'master')
        results, client = self._run_filter([master], {})
        self.assertEqual([], results)
        client.failover_groups.list_by_server.assert_not_called()

    def test_role_matching_and_server_deduplication(self):
        standalone = self._database('rg1', 'srv-primary', 'standalone-db')
        fg_primary = self._database('rg1', 'srv-primary', 'fg-db')
        geo_secondary = self._database('rg1', 'srv-primary', 'geo-sec', secondary_type='Geo')
        named_replica = self._database('rg1', 'srv-primary', 'named-rep', secondary_type='Named')
        standby_sec = self._database('rg1', 'srv-primary', 'standby-sec', secondary_type='Standby')
        fg_secondary_no_type = self._database('rg2', 'srv-secondary', 'fg-db')
        master = self._database('rg1', 'srv-primary', 'master')

        fg_by_server = {
            ('rg1', 'srv-primary'): [
                self._failover_group('rg1', 'srv-primary', 'fg1', 'Primary', [fg_primary['id']]),
            ],
            ('rg2', 'srv-secondary'): [
                self._failover_group(
                    'rg2', 'srv-secondary', 'fg1', 'Secondary', [fg_secondary_no_type['id']]
                ),
            ],
        }
        databases = [
            standalone, fg_primary, geo_secondary, named_replica,
            standby_sec, fg_secondary_no_type, master,
        ]

        # role: any (default) matches all failover-group members and secondaryType replicas.
        matched_any, client = self._run_filter(databases, fg_by_server)
        self.assertEqual(
            {'fg-db', 'geo-sec', 'named-rep', 'standby-sec'},
            {r['name'] for r in matched_any},
        )
        self.assertEqual(5, len(matched_any))
        # Failover groups are fetched once per unique parent server (not per database).
        self.assertEqual(2, client.failover_groups.list_by_server.call_count)

        # Primary and secondary failover-group members are annotated with c7n:FailoverGroups.
        fg_primary_res = next(r for r in matched_any if r['id'] == fg_primary['id'])
        fg_secondary_res = next(r for r in matched_any if r['id'] == fg_secondary_no_type['id'])
        self.assertEqual('fg1', fg_primary_res['c7n:FailoverGroups'][0]['name'])
        self.assertEqual('Primary',
                         fg_primary_res['c7n:FailoverGroups'][0]['properties']['replicationRole'])
        self.assertEqual('Secondary',
                         fg_secondary_res['c7n:FailoverGroups'][0]['properties']['replicationRole'])
        # Unrelated secondary on the same server does not inherit the server's failover group.
        geo_res = next(r for r in matched_any if r['id'] == geo_secondary['id'])
        self.assertNotIn('c7n:FailoverGroups', geo_res)

        # role: secondary excludes standalone DB and failover-group primary.
        matched_sec, _ = self._run_filter(
            [self._database('rg1', 'srv-primary', 'standalone-db'),
             self._database('rg1', 'srv-primary', 'fg-db'),
             self._database('rg1', 'srv-primary', 'geo-sec', secondary_type='Geo'),
             self._database('rg1', 'srv-primary', 'named-rep', secondary_type='Named'),
             self._database('rg1', 'srv-primary', 'standby-sec', secondary_type='Standby'),
             self._database('rg2', 'srv-secondary', 'fg-db')],
            fg_by_server,
            {'type': 'geo-replica', 'role': 'secondary'},
        )
        self.assertEqual(
            {geo_secondary['id'], named_replica['id'], standby_sec['id'],
             fg_secondary_no_type['id']},
            {r['id'] for r in matched_sec},
        )

        # role: primary matches only failover-group primary (not secondaries).
        matched_pri, _ = self._run_filter(
            [self._database('rg1', 'srv-primary', 'standalone-db'),
             self._database('rg1', 'srv-primary', 'fg-db'),
             self._database('rg1', 'srv-primary', 'geo-sec', secondary_type='Geo'),
             self._database('rg2', 'srv-secondary', 'fg-db')],
            fg_by_server,
            {'type': 'geo-replica', 'role': 'primary'},
        )
        self.assertEqual([fg_primary['id']], [r['id'] for r in matched_pri])

    def test_secondary_types_filtering_and_primary_exclusion(self):
        named_with_fg = self._database(
            'rg1', 'srv1', 'named-fg', secondary_type='Named'
        )
        geo_sec = self._database('rg1', 'srv1', 'geo-sec', secondary_type='Geo')
        standby_sec = self._database('rg1', 'srv1', 'standby-sec', secondary_type='Standby')
        fg_by_server = {
            ('rg1', 'srv1'): [
                self._failover_group('rg1', 'srv1', 'fg1', 'Primary', [named_with_fg['id']]),
            ],
        }

        matched, _ = self._run_filter(
            [geo_sec, standby_sec, self._database('rg1', 'srv1', 'named-only', 'Named')],
            {},
            {'type': 'geo-replica', 'role': 'secondary', 'secondary-types': ['Geo', 'Standby']},
        )
        self.assertEqual({'geo-sec', 'standby-sec'}, {r['name'] for r in matched})

        # Even if Named is excluded from secondary-types, a Named replica is never a primary.
        matched_primary, _ = self._run_filter(
            [named_with_fg],
            fg_by_server,
            {'type': 'geo-replica', 'role': 'primary', 'secondary-types': ['Geo']},
        )
        self.assertEqual([], matched_primary)

        # secondary-types: [] inspects failover-group membership only.
        matched_fg_only, _ = self._run_filter(
            [self._database('rg1', 'srv1', 'named-fg', secondary_type='Named'),
             self._database('rg1', 'srv1', 'geo-sec', secondary_type='Geo')],
            fg_by_server,
            {'type': 'geo-replica', 'secondary-types': []},
        )
        self.assertEqual(['named-fg'], [r['name'] for r in matched_fg_only])

    def test_case_insensitive_and_failover_group_id_fallback(self):
        fg_id = f"{self._server_id('RG1', 'SRV1')}/failoverGroups/FG1"
        db_upper = {
            'id': f"{self._server_id('RG1', 'SRV1')}/databases/APPDB",
            'name': 'APPDB',
            'resourceGroup': 'RG1',
            'c7n:parent-id': self._server_id('RG1', 'SRV1'),
            'properties': {'failoverGroupId': fg_id},
        }
        fg_lower = self._failover_group(
            'rg1', 'srv1', 'fg1', 'primary',
            [f"{self._server_id('rg1', 'srv1')}/databases/otherdb"],
        )
        matched_by_fg_id, _ = self._run_filter(
            [db_upper],
            {('rg1', 'srv1'): [fg_lower]},
            {'type': 'geo-replica', 'role': 'primary'},
        )
        self.assertEqual(['APPDB'], [r['name'] for r in matched_by_fg_id])
        self.assertEqual('fg1', matched_by_fg_id[0]['c7n:FailoverGroups'][0]['name'])

        # When list_by_server returns empty, failoverGroupId still guards role: any,
        # without guessing primary or secondary role.
        db_fallback = self._database('rg1', 'srv1', 'appdb', failover_group_id=fg_id)
        matched_any, _ = self._run_filter([db_fallback], {}, {'type': 'geo-replica'})
        self.assertEqual(['appdb'], [r['name'] for r in matched_any])

        matched_sec, _ = self._run_filter(
            [self._database('rg1', 'srv1', 'appdb', failover_group_id=fg_id)],
            {},
            {'type': 'geo-replica', 'role': 'secondary'},
        )
        self.assertEqual([], matched_sec)

        matched_pri, _ = self._run_filter(
            [self._database('rg1', 'srv1', 'appdb', failover_group_id=fg_id)],
            {},
            {'type': 'geo-replica', 'role': 'primary'},
        )
        self.assertEqual([], matched_pri)

    def test_not_geo_replica_guards_resize_action(self):
        standalone = self._database('rg1', 'srv1', 'standalone-db')
        fg_primary = self._database('rg1', 'srv1', 'fg-primary')
        geo_secondary = self._database('rg1', 'srv1', 'geo-secondary', secondary_type='Geo')
        fg_by_server = {
            ('rg1', 'srv1'): [
                self._failover_group('rg1', 'srv1', 'fg1', 'Primary', [fg_primary['id']]),
            ],
        }
        results, client = self._run_filter(
            [standalone, fg_primary, geo_secondary],
            fg_by_server,
            filter_spec={'not': [{'type': 'geo-replica'}]},
            actions=[{'type': 'resize', 'tier': 'Standard', 'capacity': 20}],
        )
        self.assertEqual(['standalone-db'], [r['name'] for r in results])
        client.databases.begin_update.assert_called_once()
        _, args, _ = client.databases.begin_update.mock_calls[0]
        self.assertEqual('standalone-db', args[2])

    def test_not_geo_replica_secondary_allows_primary_resize(self):
        standalone = self._database('rg1', 'srv1', 'standalone-db')
        fg_primary = self._database('rg1', 'srv1', 'fg-primary')
        geo_secondary = self._database('rg1', 'srv1', 'geo-secondary', secondary_type='Geo')
        fg_secondary = self._database('rg2', 'srv2', 'fg-secondary')
        fg_by_server = {
            ('rg1', 'srv1'): [
                self._failover_group('rg1', 'srv1', 'fg1', 'Primary', [fg_primary['id']]),
            ],
            ('rg2', 'srv2'): [
                self._failover_group('rg2', 'srv2', 'fg1', 'Secondary', [fg_secondary['id']]),
            ],
        }
        results, client = self._run_filter(
            [standalone, fg_primary, geo_secondary, fg_secondary],
            fg_by_server,
            filter_spec={'not': [{'type': 'geo-replica', 'role': 'secondary'}]},
            actions=[{'type': 'resize', 'tier': 'Standard', 'capacity': 20}],
        )
        self.assertEqual({'standalone-db', 'fg-primary'}, {r['name'] for r in results})
        resized_names = {call.args[2] for call in client.databases.begin_update.mock_calls}
        self.assertEqual({'standalone-db', 'fg-primary'}, resized_names)

    def test_failover_group_lookup_error_propagates(self):
        client = MagicMock()
        client.failover_groups.list_by_server.side_effect = HttpResponseError('Forbidden')
        db = self._database('rg1', 'srv1', 'appdb')

        with self.sign_out_patch(), \
                patch.object(SqlDatabase, 'get_client', return_value=client):
            policy = self.load_policy({
                'name': 'test-sql-database-geo-replica-error',
                'resource': 'azure.sql-database',
                'filters': [{'not': [{'type': 'geo-replica'}]}],
            }, validate=True)
            with patch.object(policy.resource_manager.source, 'get_resources',
                              return_value=[db]), \
                    patch.object(policy.resource_manager, 'augment', side_effect=lambda r: r):
                with self.assertRaises(HttpResponseError):
                    policy.run()
