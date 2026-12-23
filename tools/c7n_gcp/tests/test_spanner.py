# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

import time

import pytest
from pytest_terraform import terraform

from c7n.exceptions import PolicyValidationError
from c7n.testing import C7N_FUNCTIONAL
from c7n_gcp.client import get_default_project
from gcp_common import BaseTest, event_data


class SpannerInstanceTest(BaseTest):

    def test_spanner_instance_query(self):
        session_factory = self.replay_flight_data('spanner-instance-query')

        policy = {
            'name': 'all-spanner-instances',
            'resource': 'gcp.spanner-instance'
        }

        policy = self.load_policy(
            policy,
            session_factory=session_factory)

        resources = policy.run()
        self.assertEqual(resources[0]['displayName'], 'test-instance')
        self.assertEqual(
            policy.resource_manager.get_urns(resources),
            [
                "gcp:spanner::cloud-custodian:instance/test-instance",
            ],
        )

    def test_spanner_instance_get(self):
        session_factory = self.replay_flight_data('spanner-instance-get')
        policy = self.load_policy(
            {'name': 'one-spanner-instance',
             'resource': 'gcp.spanner-instance',
             'mode': {
                 'type': 'gcp-audit',
                 'methods': []
             }},
            session_factory=session_factory)

        exec_mode = policy.get_execution_mode()
        event = event_data('spanner-instance-get.json')
        instances = exec_mode.run(event, None)

        self.assertEqual(instances[0]['state'], 'READY')
        self.assertEqual(instances[0]['config'],
                         'projects/cloud-custodian/instanceConfigs/regional-asia-east1')
        self.assertEqual(instances[0]['name'],
                         'projects/cloud-custodian/instances/custodian-spanner-1')
        self.assertEqual(
            policy.resource_manager.get_urns(instances),
            [
                "gcp:spanner::cloud-custodian:instance/custodian-spanner-1",
            ],
        )

    def test_spanner_instance_delete(self):
        project_id = self.project_id
        deleting_instance_name = 'spanner-instance-0'
        non_deleting_instance_name = 'spanner-instance-1'
        session_factory = self.replay_flight_data('spanner-instance-delete',
                                                  project_id=project_id)
        base_policy = {'name': 'spanner-instance-delete',
                       'resource': 'gcp.spanner-instance'}
        policy = self.load_policy(
            dict(base_policy,
                 filters=[{'displayName': deleting_instance_name}],
                 actions=[{'type': 'delete'}]
                 ),
            session_factory=session_factory)

        resources = policy.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['displayName'], deleting_instance_name)

        if self.recording:
            time.sleep(10)

        client = policy.resource_manager.get_client()
        result = client.execute_query(
            'list', {'parent': 'projects/' + project_id})
        instances = result['instances']
        self.assertEqual(len(instances), 1)
        self.assertEqual(instances[0]['displayName'], non_deleting_instance_name)

    def test_spanner_instance_patch_node_count(self):
        project_id = self.project_id
        patching_instance_name = 'spanner-instance-0'
        non_patching_instance_name = 'spanner-instance-1'

        session_factory = self.replay_flight_data('spanner-instance-patch',
                                                  project_id=project_id)
        base_policy = {'name': 'spanner-instance-patch',
                       'resource': 'gcp.spanner-instance'}
        policy = self.load_policy(
            dict(base_policy,
                 filters=[{'type': 'value',
                           'key': 'nodeCount',
                           'value': 1,
                           'op': 'greater-than'}],
                 actions=[{'type': 'set',
                           'nodeCount': 1}]
                 ),
            session_factory=session_factory)

        resources = policy.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['displayName'], patching_instance_name)

        if self.recording:
            time.sleep(5)

        client = policy.resource_manager.get_client()
        result = client.execute_query(
            'list', {'parent': 'projects/' + project_id})
        instances = result['instances']

        self.assertEqual(len(instances), 2)
        self.assertEqual(instances[0]['displayName'], patching_instance_name)
        self.assertEqual(instances[1]['displayName'], non_patching_instance_name)
        self.assertEqual(instances[0]['nodeCount'], 1)
        self.assertEqual(instances[1]['nodeCount'], 1)

    def test_spanner_instance_set_iam_policy_add(self):
        """
        The case combines all 3 possible ways for the members to form within a single role:
        - the members specified in a policy already exist in a resource;
        - there are existing members in addition to the ones specified in the policy;
        - a new role is added.
        """
        project_id = self.project_id
        resource_name = 'spanner-instance-0'
        resource_full_name = 'projects/%s/instances/%s' % (project_id, resource_name)
        session_factory = self.replay_flight_data(
            'spanner-instance-set-iam-policy-add', project_id=project_id)
        policy = self.load_policy(
            {'name': 'spanner-instance-set-iam-policy-add',
             'resource': 'gcp.spanner-instance',
             'actions': [{'type': 'set-iam-policy',
                          'add-bindings':
                              [{'members': ['user:yauhen_shaliou@comelfo.com'],
                                'role': 'roles/owner'},
                               {'members': ['user:alex.karpitski@gmail.com'],
                                'role': 'roles/viewer'},
                               {'members': ['user:mediapills@gmail.com'],
                                'role': 'roles/editor'}
                               ]}]},
            session_factory=session_factory)

        client = policy.resource_manager.get_client()
        actual_bindings = client.execute_query('getIamPolicy', {'resource': resource_full_name})
        self.assertEqual(actual_bindings['bindings'],
                         [{'members': ['user:yauhen_shaliou@comelfo.com'],
                           'role': 'roles/owner'},
                          {'members': ['user:dkhanas@gmail.com'],
                           'role': 'roles/viewer'}])

        resources = policy.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['name'], resource_full_name)

        if self.recording:
            time.sleep(1)

        actual_bindings = client.execute_query('getIamPolicy', {'resource': resource_full_name})
        self.assertEqual(actual_bindings['bindings'],
                         [{'members': ['user:mediapills@gmail.com'],
                           'role': 'roles/editor'},
                          {'members': ['user:yauhen_shaliou@comelfo.com'],
                           'role': 'roles/owner'},
                          {'members': ['user:alex.karpitski@gmail.com',
                                       'user:dkhanas@gmail.com'],
                           'role': 'roles/viewer'}])

    def test_spanner_instance_set_iam_policy_remove(self):
        """
        The case combines all 3 possible ways for the members to form within a single role:
        - no existing members are filtered out by a policy;
        - a part of the existing members is filtered out by the policy;
        - a role is removed completely.
        """
        project_id = self.project_id
        resource_name = 'spanner-instance-0'
        resource_full_name = 'projects/%s/instances/%s' % (project_id, resource_name)
        session_factory = self.replay_flight_data('spanner-instance-set-iam-policy-remove',
                                                  project_id=project_id)
        policy = self.load_policy(
            {'name': 'spanner-instance-set-iam-policy-remove',
             'resource': 'gcp.spanner-instance',
             'actions': [{'type': 'set-iam-policy',
                          'remove-bindings':
                              [{'members': ['user:alex.karpitski@gmail.com',
                                            'user:pavel_mitrafanau@epam.com'],
                                'role': 'roles/viewer'},
                               {'members': ['user:mediapills@gmail.com'],
                                'role': 'roles/editor'
                                }]}]},
            session_factory=session_factory)

        client = policy.resource_manager.get_client()
        actual_bindings = client.execute_query('getIamPolicy', {'resource': resource_full_name})
        self.assertEqual(actual_bindings['bindings'],
                         [{'members': ['user:mediapills@gmail.com'],
                           'role': 'roles/editor'},
                          {'members': ['user:yauhen_shaliou@comelfo.com'],
                           'role': 'roles/owner'},
                          {'members': ['user:alex.karpitski@gmail.com',
                                       'user:dkhanas@gmail.com'],
                           'role': 'roles/viewer'}])

        resources = policy.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['name'], resource_full_name)

        if self.recording:
            time.sleep(1)

        actual_bindings = client.execute_query('getIamPolicy', {'resource': resource_full_name})
        self.assertEqual(actual_bindings['bindings'],
                         [{'members': ['user:yauhen_shaliou@comelfo.com'],
                           'role': 'roles/owner'},
                          {'members': ['user:dkhanas@gmail.com'],
                           'role': 'roles/viewer'}])

    def test_spanner_instance_filter_iam_query(self):
        project_id = self.project_id
        factory = self.replay_flight_data('spanner-instance-filter-iam', project_id=project_id)
        p = self.load_policy({
            'name': 'spanner-instance-filter-iam',
            'resource': 'gcp.spanner-instance',
            'filters': [{
                'type': 'iam-policy',
                'doc': {
                    'key': "bindings[?(role=='roles\\editor' || role=='roles\\owner')]",
                    'op': 'ne',
                    'value': []
                }
            }]
        }, session_factory=factory)
        resources = p.run()

        self.assertEqual(1, len(resources))
        self.assertEqual('projects/cloud-custodian/instances/spanner-instance-2',
                         resources[0]['name'])


class SpannerDatabaseInstanceTest(BaseTest):

    def test_spanner_database_instance_query(self):
        session_factory = self.replay_flight_data('spanner-database-instance-query')

        policy = self.load_policy(
            {'name': 'all-spanner-database-instances',
             'resource': 'gcp.spanner-database-instance'},
            session_factory=session_factory)

        resources = policy.run()
        self.assertEqual(resources[0]['c7n:spanner-instance']['displayName'], 'custodian-spanner')
        self.assertEqual(resources[0]['c7n:spanner-instance']['state'], 'READY')
        self.assertEqual(resources[0]['c7n:spanner-instance']['nodeCount'], 1)
        self.assertEqual(
            policy.resource_manager.get_urns(resources),
            [
                "gcp:spanner::cloud-custodian:database/custodian-spanner/custodian-database",
                "gcp:spanner::cloud-custodian:database/custodian-spanner/custodian-favorite-database",  # noqa: E501
            ],
        )

    def test_spanner_database_instance_get(self):
        session_factory = self.replay_flight_data('spanner-database-instance-get')
        policy = self.load_policy(
            {'name': 'one-spanner-database-instance',
             'resource': 'gcp.spanner-database-instance',
             'mode': {
                 'type': 'gcp-audit',
                 'methods': []
             }},
            session_factory=session_factory)

        exec_mode = policy.get_execution_mode()
        event = event_data('spanner-database-instance-get.json')

        instances = exec_mode.run(event, None)

        self.assertEqual(instances[0]['state'], 'READY')
        self.assertEqual(instances[0]['c7n:spanner-instance']['displayName'], 'custodian-spanner-1')
        self.assertEqual(instances[0]['c7n:spanner-instance']['name'],
                         'projects/cloud-custodian/instances/custodian-spanner-1')
        self.assertEqual(
            policy.resource_manager.get_urns(instances),
            [
                "gcp:spanner::cloud-custodian:database/custodian-spanner-1/db-1",
            ],
        )

    def test_spanner_database_instance_delete(self):
        session_factory = self.replay_flight_data('spanner-database-instance-delete')
        base_policy = {'name': 'gcp-spanner-databases-instance-delete',
                       'resource': 'gcp.spanner-database-instance'}
        policy = self.load_policy(
            dict(base_policy,
                 filters=[{'type': 'value',
                           'key': 'name',
                           'op': 'contains',
                           'value': 'dev'}],
                 actions=[{'type': 'delete'}]
                 ),
            session_factory=session_factory)
        resources = policy.run()
        self.assertEqual(2, len(resources))
        self.assertEqual(resources[0]['name'].rsplit('/', 1)[-1], 'custodian-database-dev-0')
        self.assertEqual(resources[1]['name'].rsplit('/', 1)[-1], 'custodian-database-dev-1')

        if self.recording:
            time.sleep(5)

        policy = self.load_policy(base_policy, session_factory=session_factory)
        resources = policy.run()
        self.assertEqual(2, len(resources))
        self.assertEqual(resources[0]['name'].rsplit('/', 1)[-1], 'custodian-database-prod')
        self.assertEqual(resources[1]['name'].rsplit('/', 1)[-1], 'custodian-database-qa')

    def test_spanner_database_instance_set_iam_policy(self):
        """
        Among the two possible cases of getting no IAM policies in a resource, the one tested there
        involves filtering everything out with mentioning all the members in a policy.
        """
        project_id = self.project_id
        instance_name = 'spanner-instance-0'
        resource_name = 'custodian-database-0'
        resource_full_name = 'projects/%s/instances/%s/databases/%s' % (
            project_id, instance_name, resource_name)
        session_factory = self.replay_flight_data(
            'spanner-database-instance-set-iam-policy-remove-all', project_id=project_id)
        policy = self.load_policy(
            {'name': 'spanner-database-instance-set-iam-policy-remove-all',
             'resource': 'gcp.spanner-database-instance',
             'actions': [{'type': 'set-iam-policy',
                          'remove-bindings': [{'role': 'roles/owner',
                                        'members': ['user:yauhen_shaliou@comelfo.com']},
                                       {'role': 'roles/viewer',
                                        'members': ['user:dkhanas@gmail.com']}]}]},
            session_factory=session_factory)

        client = policy.resource_manager.get_client()
        actual_bindings = client.execute_query('getIamPolicy', {'resource': resource_full_name})
        self.assertEqual(actual_bindings['bindings'],
                         [{'role': 'roles/owner',
                           'members': ['user:yauhen_shaliou@comelfo.com']},
                          {'role': 'roles/viewer',
                           'members': ['user:dkhanas@gmail.com']}])

        resources = policy.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['name'], resource_full_name)

        if self.recording:
            time.sleep(1)

        actual_bindings = client.execute_query('getIamPolicy', {'resource': resource_full_name})
        self.assertFalse('bindings' in actual_bindings)

    def test_set_iam_policy_remove_bindings_star(self):
        policy = self.load_policy(
            {'name': 'spanner-database-instance-set-iam-policy-remove-with-star',
             'resource': 'gcp.spanner-database-instance',
             'actions': [{'type': 'set-iam-policy'}]})
        test_method = policy.resource_manager.actions[0]._remove_bindings

        existing_bindings = [{'role': 'roles/owner',
                              'members': ['user:yauhen_shaliou@comelfo.com']},
                             {'role': 'roles/viewer',
                              'members': ['user:dkhanas@gmail.com']}]
        bindings_to_remove = [{'role': 'roles/owner',
                               'members': '*'}]
        expected_bindings = [{'role': 'roles/viewer',
                              'members': ['user:dkhanas@gmail.com']}]

        self.assertEqual(test_method(existing_bindings, bindings_to_remove), expected_bindings)

    def test_set_iam_policy_remove_bindings_preserves_condition(self):
        """
        Tests that a binding's ``condition`` field is preserved when only some members are
        removed and the binding survives. Previously, ``_remove_bindings`` constructed a fresh
        ``{'role': ..., 'members': ...}`` dict, silently dropping any extra fields such as
        ``condition``. The fix uses ``{**existing_binding, 'members': updated_members}`` so
        that all original fields are retained.
        """
        policy = self.load_policy(
            {'name': 'spanner-database-instance-set-iam-policy-condition',
             'resource': 'gcp.spanner-database-instance',
             'actions': [{'type': 'set-iam-policy'}]})
        test_method = policy.resource_manager.actions[0]._remove_bindings

        condition = {
            'title': 'Expires 2025',
            'expression': "request.time < timestamp('2025-01-01T00:00:00Z')",
        }
        existing_bindings = [
            {'role': 'roles/owner',
             'members': ['serviceAccount:sa@project.iam.gserviceaccount.com',
                         'user:alice@example.com'],
             'condition': condition},
        ]
        bindings_to_remove = [
            {'role': 'roles/owner',
             'members': ['serviceAccount:sa@project.iam.gserviceaccount.com']},
        ]
        expected_bindings = [
            {'role': 'roles/owner',
             'members': ['user:alice@example.com'],
             'condition': condition},
        ]

        self.assertEqual(test_method(existing_bindings, bindings_to_remove), expected_bindings)


class TestSpannerInstanceBackup(BaseTest):

    def test_query(self):
        project_id = self.project_id
        session_factory = self.replay_flight_data('test-spanner-instance-backup',
                                                  project_id=project_id)
        policy = self.load_policy(
            {'name': 'spanner-instance-backup',
             'resource': 'gcp.spanner-backup',
             'filters': [{
                 'type': 'time-range',
                 'value': 29
             }]},
            session_factory=session_factory)

        resources = policy.run()

        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['name'],
                         'projects/cloud-custodian/instances/spanner-instance-0/backups/backup-1')

    def test_query_instance_display_name(self):
        # The instance's displayName differs from its id, so backups
        # have to be listed under the instance name.
        session_factory = self.replay_flight_data('spanner-backup-query')
        policy = self.load_policy(
            {'name': 'spanner-backup-query',
             'resource': 'gcp.spanner-backup'},
            session_factory=session_factory)

        resources = policy.run()

        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['name'],
                         'projects/cloud-custodian/instances/spanner-instance-1/backups/backup-1')
        self.assertEqual(resources[0]['c7n:spanner-instance']['displayName'],
                         'Production Spanner')

    def test_spanner_instance_backup_filter_iam_query(self):
        factory = self.replay_flight_data(
            'spanner-instance-backup-filter-iam', project_id='cloud-custodian')
        p = self.load_policy({
            'name': 'spanner-instance-backup-filter-iam',
            'resource': 'gcp.spanner-backup',
            'filters': [{
                'type': 'iam-policy',
                'doc': {
                    'key': "bindings[?(role=='roles/editor' || role=='roles/owner')]",
                    'op': 'ne',
                    'value': []
                }
            }]
        }, session_factory=factory)
        resources = p.run()

        self.assertEqual(1, len(resources))


@terraform('spanner_backup')
def test_spanner_backup_iam(test):
    session_factory = test.replay_flight_data('spanner-backup-iam')
    policy = test.load_policy({
        'name': 'spanner-backup-iam',
        'resource': 'gcp.spanner-backup',
        'filters': [{
            'type': 'iam-policy',
            'doc': {
                'key': 'bindings[*].role',
                'op': 'intersect',
                'value': ['roles/editor', 'roles/owner']
            }
        }]
    }, session_factory=session_factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['c7n:iamPolicy']['bindings'][0]['role'] == 'roles/editor'


@terraform('spanner_backup_schedule')
def test_spanner_backup_schedule_query(test, spanner_backup_schedule):
    flight_name = 'sbs-qry'

    if C7N_FUNCTIONAL:
        project_id = get_default_project()
        session_factory = test.record_flight_data(flight_name, project_id=project_id)
    else:
        session_factory = test.replay_flight_data(flight_name)

    policy = test.load_policy(
        {
            'name': 'spanner-backup-schedule-query',
            'resource': 'gcp.spanner-database-instance',
            'filters': [
                {'type': 'value', 'key': 'name', 'op': 'glob', 'value': '*/databases/sbsd'},
                {'type': 'backup-schedule'}
            ],
        },
        session_factory=session_factory
    )

    resources = policy.run()
    # The one database (sbsd) has backup schedules so it should be returned.
    test.assertEqual(len(resources), 1)
    matched_schedules = resources[0]['c7n:ListItemMatches']
    schedule_names = {s['name'].rsplit('/', 1)[-1] for s in matched_schedules}
    # Spanner also exposes a default full backup schedule for the database.
    test.assertIn('default_daily_full_backup_schedule', schedule_names)
    test.assertIn('sbsl', schedule_names)


@terraform('spanner_backup_schedule')
def test_spanner_backup_schedule_filter_retention_exceeds_limit(test, spanner_backup_schedule):
    flight_name = 'sbs-ret-gt'

    if C7N_FUNCTIONAL:
        project_id = get_default_project()
        session_factory = test.record_flight_data(flight_name, project_id=project_id)
    else:
        session_factory = test.replay_flight_data(flight_name)

    policy = test.load_policy(
        {
            'name': 'gcp-spanner-backup-schedule-retention-exceeds-limit',
            'resource': 'gcp.spanner-database-instance',
            'filters': [
                {'type': 'value', 'key': 'name', 'op': 'glob', 'value': '*/databases/sbsd'},
                {
                    'type': 'backup-schedule',
                    'attrs': [
                        {
                            'type': 'value',
                            'key': 'retentionDuration',
                            'op': 'gt',
                            'value': 2592000,
                        }
                    ],
                }
            ],
        },
        session_factory=session_factory
    )

    resources = policy.run()
    # sbsl has retentionDuration 2678400s (> 2592000); default_daily has 604800s (< 2592000).
    # Only the database containing sbsl should match.
    test.assertEqual(len(resources), 1)
    matched_schedules = resources[0]['c7n:ListItemMatches']
    matched_names = {s['name'].rsplit('/', 1)[-1] for s in matched_schedules}
    test.assertIn('sbsl', matched_names)
    test.assertNotIn('default_daily_full_backup_schedule', matched_names)


@terraform('spanner_autoscaling')
def test_spanner_autoscaling_set(test, spanner_autoscaling):
    instance_name = spanner_autoscaling['google_spanner_instance.c7n.name']
    session_factory = test.replay_flight_data('spanner-autoscaling-set')
    policy = test.load_policy({
        'name': 'spanner-autoscaling-set',
        'resource': 'gcp.spanner-instance',
        'filters': [
            {'type': 'value', 'key': 'displayName', 'value': instance_name},
            {'type': 'value', 'key': 'autoscalingConfig', 'value': 'absent'},
        ],
        'actions': [{
            'type': 'set-autoscaling',
            'minNodes': 1,
            'maxNodes': 2,
            'highPriorityCpuUtilizationPercent': 65,
            'storageUtilizationPercent': 95,
        }],
    }, session_factory=session_factory)

    resources = policy.run()
    assert len(resources) == 1

    # The patch is a long-running operation; the instance keeps reporting its
    # old config until it completes, so poll until autoscaling shows up.
    client = policy.resource_manager.get_client()
    for _ in range(30):
        instance = client.execute_query('get', {'name': resources[0]['name']})
        if 'autoscalingConfig' in instance:
            break
        if test.recording:
            time.sleep(5)
    else:
        raise AssertionError('Timed out waiting for autoscalingConfig to be applied.')

    assert instance['autoscalingConfig'] == {
        'autoscalingLimits': {'minNodes': 1, 'maxNodes': 2},
        'autoscalingTargets': {
            'highPriorityCpuUtilizationPercent': 65,
            'storageUtilizationPercent': 95,
        },
    }
    # Fields outside the field mask are untouched.
    assert instance['labels'] == resources[0]['labels']
    assert instance['labels']['env'] == 'c7n-test'
    assert instance['displayName'] == instance_name


@terraform('spanner_autoscaled')
def test_spanner_autoscaling_update(test, spanner_autoscaled):
    instance_name = spanner_autoscaled['google_spanner_instance.c7n.name']
    session_factory = test.replay_flight_data('spanner-autoscaling-update')
    policy = test.load_policy({
        'name': 'spanner-autoscaling-update',
        'resource': 'gcp.spanner-instance',
        'filters': [
            {'type': 'value', 'key': 'displayName', 'value': instance_name},
            {'type': 'value', 'key': 'autoscalingConfig', 'value': 'present'},
        ],
        'actions': [{
            'type': 'set-autoscaling',
            'minNodes': 1,
            'maxNodes': 3,
            'storageUtilizationPercent': 95,
        }],
    }, session_factory=session_factory)

    resources = policy.run()
    assert len(resources) == 1

    # The patch is a long-running operation; poll until the new limit shows up.
    client = policy.resource_manager.get_client()
    for _ in range(30):
        instance = client.execute_query('get', {'name': resources[0]['name']})
        if instance['autoscalingConfig']['autoscalingLimits'].get('maxNodes') == 3:
            break
        if test.recording:
            time.sleep(5)
    else:
        raise AssertionError('Timed out waiting for autoscalingConfig to be updated.')

    assert instance['autoscalingConfig'] == {
        'autoscalingLimits': {'minNodes': 1, 'maxNodes': 3},
        'autoscalingTargets': {
            # Not in the policy, so the instance's existing target is kept.
            'totalCpuUtilizationPercent': 80,
            'storageUtilizationPercent': 95,
        },
    }


def _load_set_autoscaling(test, **action):
    return test.load_policy({
        'name': 'spanner-autoscaling',
        'resource': 'gcp.spanner-instance',
        'actions': [dict(type='set-autoscaling', **action)],
    }, validate=True)


@pytest.mark.parametrize('action, message', [
    ({}, 'not both'),
    ({'minNodes': 1, 'maxNodes': 2, 'minProcessingUnits': 1000, 'maxProcessingUnits': 2000},
     'not both'),
    ({'minNodes': 1, 'maxProcessingUnits': 2000}, 'not both'),
    ({'minNodes': 1}, 'requires both minNodes and maxNodes'),
    ({'maxProcessingUnits': 2000}, 'requires both minProcessingUnits and maxProcessingUnits'),
    ({'minNodes': 3, 'maxNodes': 2}, 'minNodes must not exceed maxNodes'),
    ({'minProcessingUnits': 3000, 'maxProcessingUnits': 2000},
     'minProcessingUnits must not exceed maxProcessingUnits'),
    ({'minNodes': 1, 'maxNodes': 11}, 'maxNodes must not exceed 10 times minNodes'),
    ({'minProcessingUnits': 1000, 'maxProcessingUnits': 11000},
     'maxProcessingUnits must not exceed 10 times minProcessingUnits'),
])
def test_spanner_autoscaling_invalid_limits(test, action, message):
    with pytest.raises(PolicyValidationError, match=message):
        _load_set_autoscaling(test, storageUtilizationPercent=95, **action)


@pytest.mark.parametrize('action', [
    {'storageUtilizationPercent': 100},
    {'storageUtilizationPercent': 9},
    {'storageUtilizationPercent': 95, 'highPriorityCpuUtilizationPercent': 95},
    {'storageUtilizationPercent': 95, 'totalCpuUtilizationPercent': 5},
    {'storageUtilizationPercent': 95, 'minNodes': 0},
    {'storageUtilizationPercent': 95, 'minProcessingUnits': 1500},
    {'minNodes': 1, 'maxNodes': 2},
])
def test_spanner_autoscaling_schema_bounds(test, action):
    with pytest.raises(PolicyValidationError, match='Failed to validate policy'):
        _load_set_autoscaling(test, **dict({'minNodes': 1, 'maxNodes': 2}, **action))


def test_spanner_autoscaling_max_ratio_allowed(test):
    _load_set_autoscaling(test, minNodes=1, maxNodes=10, storageUtilizationPercent=95)


def test_spanner_autoscaling_skips_ineligible_editions(test):
    policy = _load_set_autoscaling(
        test, minNodes=1, maxNodes=2, storageUtilizationPercent=95)
    action = policy.resource_manager.actions[0]
    resources = [
        {'name': 'standard', 'edition': 'STANDARD'},
        {'name': 'enterprise', 'edition': 'ENTERPRISE'},
        {'name': 'enterprise-plus', 'edition': 'ENTERPRISE_PLUS'},
        {'name': 'unspecified', 'edition': 'EDITION_UNSPECIFIED'},
        {'name': 'free'},
    ]
    assert [r['name'] for r in action.filter_resources(resources)] == [
        'enterprise', 'enterprise-plus']


def test_spanner_autoscaling_processing_units_params(test):
    policy = _load_set_autoscaling(
        test,
        minProcessingUnits=1000,
        maxProcessingUnits=3000,
        highPriorityCpuUtilizationPercent=65,
        totalCpuUtilizationPercent=80,
        storageUtilizationPercent=90,
    )
    action = policy.resource_manager.actions[0]
    name = 'projects/p/instances/i'
    params = action.get_resource_params(None, {'name': name})
    assert params == {
        'name': name,
        'body': {
            'instance': {
                'name': name,
                'autoscalingConfig': {
                    'autoscalingLimits': {
                        'minProcessingUnits': 1000, 'maxProcessingUnits': 3000},
                    'autoscalingTargets': {
                        'highPriorityCpuUtilizationPercent': 65,
                        'totalCpuUtilizationPercent': 80,
                        'storageUtilizationPercent': 90,
                    },
                },
            },
            'fieldMask': 'autoscalingConfig',
        },
    }


def test_spanner_autoscaling_keeps_existing_settings(test):
    policy = _load_set_autoscaling(
        test, minProcessingUnits=1000, maxProcessingUnits=3000, storageUtilizationPercent=90)
    action = policy.resource_manager.actions[0]
    asymmetric = [{'replicaSelection': {'location': 'us-east1'}}]
    name = 'projects/p/instances/i'
    params = action.get_resource_params(None, {
        'name': name,
        'autoscalingConfig': {
            'autoscalingLimits': {'minNodes': 1, 'maxNodes': 2},
            'autoscalingTargets': {
                'totalCpuUtilizationPercent': 80, 'storageUtilizationPercent': 95},
            'asymmetricAutoscalingOptions': asymmetric,
        },
    })
    assert params == {
        'name': name,
        'body': {
            'instance': {
                'name': name,
                'autoscalingConfig': {
                    'autoscalingLimits': {
                        'minProcessingUnits': 1000, 'maxProcessingUnits': 3000},
                    'autoscalingTargets': {
                        'totalCpuUtilizationPercent': 80, 'storageUtilizationPercent': 90},
                    'asymmetricAutoscalingOptions': asymmetric,
                },
            },
            'fieldMask': 'autoscalingConfig',
        },
    }
