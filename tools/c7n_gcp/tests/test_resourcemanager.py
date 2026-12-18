# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import datetime
import logging
import os
import sys
import time
from unittest import mock

import google.auth
from google.auth.transport.requests import AuthorizedSession
import pytest
from pytest_terraform import terraform

from c7n_gcp.resources.resourcemanager import (
    DlpDiscoveryConfigsFilter, FolderIamPolicyFilter, HierarchyAction, OrganizationIamPolicyFilter
)

from gcp_common import BaseTest


from c7n.exceptions import (
    PolicyExecutionError,
    PolicyValidationError,
    ResourceLimitExceeded,
)


TOKEN_COUNT_METRIC = 'aiplatform.googleapis.com/publisher/online_serving/token_count'
TOKEN_COUNT_ANNOTATION = f'{TOKEN_COUNT_METRIC}.ALIGN_SUM.REDUCE_SUM'

ORG_ID = '999999999999'
FOLDER_ID = '111111111111'
UPPER_FOLDER_ID = '222222222222'
OTHER_FOLDER_ID = '333333333333'
ORG_PARENT = {'type': 'organization', 'id': ORG_ID}
FOLDER_PARENT = {'type': 'folder', 'id': FOLDER_ID}
ANCESTRY = [
    ('project', 'p'), ('folder', FOLDER_ID), ('folder', UPPER_FOLDER_ID), ('organization', ORG_ID)]


class LimitsTest(BaseTest):
    def test_policy_resource_limits(self):
        parent = 'organizations/926683928810'
        session_factory = self.replay_flight_data('folder-query')

        p = self.load_policy(
            {'name': 'limits',
             "max-resources-percent": 2.5,
             'resource': 'gcp.folder',
             'query':
                 [{'parent': parent}]},
            session_factory=session_factory)

        p.ctx.metrics.flush = mock.MagicMock()
        output = self.capture_logging('custodian.policy', level=logging.ERROR)
        self.assertRaises(ResourceLimitExceeded, p.run)
        self.assertTrue("policy:limits exceeded resource-limit:2.5% found:1 total:"
                        in output.getvalue())
        self.assertEqual(
            p.ctx.metrics.buf[0]['MetricName'], 'ResourceLimitExceeded')

    def test_policy_resource_limits_count(self):
        session_factory = self.replay_flight_data('disk-query')
        p = self.load_policy(
            {'name': 'limits',
             'resource': 'gcp.disk',
             'max-resources': 1},
            session_factory=session_factory)

        p.ctx.metrics.flush = mock.MagicMock()
        output = self.capture_logging('custodian.policy', level=logging.ERROR)
        self.assertRaises(ResourceLimitExceeded, p.run)
        self.assertTrue("policy:limits exceeded resource-limit:1 found:"
                        in output.getvalue())
        self.assertEqual(
            p.ctx.metrics.buf[0]['MetricName'], 'ResourceLimitExceeded')


class OrganizationTest(BaseTest):
    def test_project_get(self):
        factory = self.replay_flight_data(
            'organization-get-resource', project_id='cloud-custodian')
        p = self.load_policy({'name': 'organization', 'resource': 'gcp.organization'},
                             session_factory=factory)
        org = p.resource_manager.get_resource({
            "resourceName": "//cloudresourcemanager.googleapis.com/"
            "organizations/111111111111"})
        self.assertEqual(org['lifecycleState'], 'ACTIVE')
        self.assertEqual(org['displayName'], 'custodian.com')
        self.assertEqual(
            p.resource_manager.get_urns([org]),
            [
                "gcp:cloudresourcemanager:::organization/111111111111",
            ],
        )

    def test_organization_query(self):
        organization_name = 'organizations/851339424791'
        session_factory = self.replay_flight_data('organization-query')

        policy = self.load_policy(
            {'name': 'gcp-organization-dryrun',
             'resource': 'gcp.organization'},
            session_factory=session_factory)

        organization_resources = policy.run()
        self.assertEqual(organization_resources[0]['name'], organization_name)
        self.assertEqual(
            policy.resource_manager.get_urns(organization_resources),
            [
                "gcp:cloudresourcemanager:::organization/851339424791",
            ],
        )

    def test_organization_set_iam_policy(self):
        resource_full_name = 'organizations/926683928810'
        get_iam_policy_params = {'resource': resource_full_name, 'body': {}}
        session_factory = self.replay_flight_data('organization-set-iam-policy')

        policy = self.load_policy(
            {'name': 'gcp-organization-set-iam-policy',
             'resource': 'gcp.organization',
             'filters': [{'type': 'value',
                          'key': 'name',
                          'value': resource_full_name}],
             'actions': [{'type': 'set-iam-policy',
                          'add-bindings':
                              [{'members': ['user:mediapills@gmail.com'],
                                'role': 'roles/owner'}]}]},
            session_factory=session_factory)

        client = policy.resource_manager.get_client()
        actual_bindings = client.execute_query('getIamPolicy', get_iam_policy_params)
        expected_bindings = [{'members': ['user:alex.karpitski@gmail.com',
                                          'user:dkhanas@gmail.com',
                                          'user:pavel_mitrafanau@epam.com',
                                          'user:yauhen_shaliou@comelfo.com'],
                              'role': 'roles/owner'}]
        self.assertEqual(actual_bindings['bindings'], expected_bindings)

        resources = policy.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['name'], resource_full_name)

        if self.recording:
            time.sleep(1)

        actual_bindings = client.execute_query('getIamPolicy', get_iam_policy_params)
        expected_bindings[0]['members'].insert(2, 'user:mediapills@gmail.com')
        self.assertEqual(actual_bindings['bindings'], expected_bindings)

    def test_organization_iam_policy_value_filter(self):
        factory = self.replay_flight_data('organization-iam-policy')
        p = self.load_policy({
            'name': 'resource',
            'resource': 'gcp.organization',
            'filters': [{
                'type': 'iam-policy',
                'doc':
                    {'key': 'bindings[*].members[]',
                    'op': 'contains',
                    'value': 'user:abc@gmail.com'}
            }]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

        for resource in resources:
            self.assertTrue('c7n:iamPolicy' in resource)
            bindings = resource['c7n:iamPolicy']['bindings']
            members = set()
            for binding in bindings:
                for member in binding['members']:
                    members.add(member)
            self.assertTrue('user:abc@gmail.com' in members)

    def test_organization_iam_policy_user_pair_filter(self):
        factory = self.replay_flight_data('organization-iam-policy')
        p = self.load_policy({
            'name': 'resource',
            'resource': 'gcp.organization',
            'filters': [{
                'type': 'iam-policy',
                'user-role':
                    {'user': "abcdefg",
                    'has': True,
                    'role': 'roles/admin'}
            }]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

        for resource in resources:
            self.assertTrue('c7n:iamPolicyUserRolePair' in resource)
            user_role_pair = resource['c7n:iamPolicyUserRolePair']
            self.assertTrue("abcdefg" in user_role_pair)
            self.assertTrue('roles/admin' in user_role_pair["abcdefg"])

    @mock.patch("c7n_gcp.resources.resourcemanager.SetIamPolicy._verb_arguments")
    def test_organization_iam_policy_filter_verb_arguments(self, mock_base_verb_arguments):
        organization = {'id': 'example_organization_id'}

        mock_manager = mock.Mock()
        mock_manager.resource_type = 'organization'

        mock_base_verb_arguments.return_value = {'body': {}}

        policy_filter = OrganizationIamPolicyFilter(data={}, manager=mock_manager)

        params = policy_filter._verb_arguments(organization)

        assert 'body' in params
        assert params['body'] == {}


class FolderTest(BaseTest):

    def test_folder_query(self):
        resource_name = 'folders/112838955399'
        parent = 'organizations/926683928810'
        session_factory = self.replay_flight_data('folder-query')

        policy = self.load_policy(
            {'name': 'gcp-folder-dryrun',
             'resource': 'gcp.folder',
             'query':
                 [{'parent': parent}]},
            session_factory=session_factory)

        resources = policy.run()
        self.assertEqual(resources[0]['name'], resource_name)
        self.assertEqual(resources[0]['parent'], parent)
        self.assertEqual(
            policy.resource_manager.get_urns(resources),
            [
                "gcp:cloudresourcemanager:::folder/112838955399",
            ],
        )

    def test_folder_iam_policy_value_filter(self):
        factory = self.replay_flight_data('folder-iam-policy')
        p = self.load_policy({
            'name': 'resource',
            'resource': 'gcp.folder',
            'query': [{
                'parent': 'organizations/111111111111'
            }],
            'filters': [{
                'type': 'iam-policy',
                'doc':
                    {'key': 'bindings[*].members[]',
                    'op': 'contains',
                    'value': 'user:abc@gmail.com'}
            }]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 3)

        for resource in resources:
            self.assertTrue('c7n:iamPolicy' in resource)
            bindings = resource['c7n:iamPolicy']['bindings']
            members = set()
            for binding in bindings:
                for member in binding['members']:
                    members.add(member)
            self.assertTrue('user:abc@gmail.com' in members)

    def test_folder_iam_policy_user_pair_filter(self):
        factory = self.replay_flight_data('folder-iam-policy')
        p = self.load_policy({
            'name': 'resource',
            'resource': 'gcp.folder',
            'query': [{
                'parent': 'organizations/111111111111'
            }],
            'filters': [{
                'type': 'iam-policy',
                'user-role':
                    {'user': "abcdefg",
                    'has': True,
                    'role': 'roles/admin'}
            }]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 3)

        for resource in resources:
            self.assertTrue('c7n:iamPolicyUserRolePair' in resource)
            user_role_pair = resource['c7n:iamPolicyUserRolePair']
            self.assertTrue("abcdefg" in user_role_pair)
            self.assertTrue('roles/admin' in user_role_pair["abcdefg"])

    @mock.patch("c7n_gcp.resources.resourcemanager.SetIamPolicy._verb_arguments")
    def test_folder_iam_policy_filter_verb_arguments(self, mock_base_verb_arguments):
        folder = {'id': 'example_folder_id'}

        mock_manager = mock.Mock()
        mock_manager.resource_type = 'folder'

        mock_base_verb_arguments.return_value = {'body': {}}

        policy_filter = FolderIamPolicyFilter(data={}, manager=mock_manager)

        params = policy_filter._verb_arguments(folder)

        assert 'body' in params
        assert params['body'] == {}


class ProjectTest(BaseTest):

    def test_recommend_matches_by_project_id_or_number(self):
        from c7n_gcp.resources.resourcemanager import ProjectRecommenderFilter

        p = self.load_policy({
            'name': 'project-recommend',
            'resource': 'gcp.project',
            'filters': [{'type': 'recommend',
                         'id': 'google.resourcemanager.projectUtilization.Recommender'}]})
        rec_filter = p.resource_manager.filters[0]
        assert isinstance(rec_filter, ProjectRecommenderFilter)

        def rec(name, rid):
            return {"name": name,
                    "content": {"operationGroups": [{"operations": [{"resource": rid}]}]}}

        by_number = {"name": "Display", "projectId": "p-one", "projectNumber": "111"}
        by_id = {"name": "Display", "projectId": "p-two", "projectNumber": "222"}
        prefixed = {"name": "Display", "projectId": "p-one-x", "projectNumber": "1110"}
        result = rec_filter.match_resources(
            [rec("rec-1", "//cloudresourcemanager.googleapis.com/projects/111"),
             rec("rec-2", "//cloudresourcemanager.googleapis.com/projects/p-two")],
            [by_number, by_id, prefixed])
        assert result == [by_number, by_id]
        assert [r["name"] for r in by_number["c7n:recommend"]] == ["rec-1"]
        assert "c7n:recommend" not in prefixed

    def generate_token_count_metric(self):
        credentials, _ = google.auth.default(
            scopes=['https://www.googleapis.com/auth/cloud-platform']
        )
        session = AuthorizedSession(credentials)
        model = 'gemini-2.5-flash'
        response = session.post(
            'https://us-central1-aiplatform.googleapis.com/v1/'
            f'projects/{self.project_id}/locations/us-central1/'
            f'publishers/google/models/{model}:generateContent',
            json={
                'contents': [
                    {
                        'role': 'user',
                        'parts': [{'text': 'Reply with: metric recording test'}],
                    },
                ],
            },
        )
        response.raise_for_status()

        deadline = time.time() + 300
        while True:
            end = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            response = session.get(
                f'https://monitoring.googleapis.com/v3/projects/'
                f'{self.project_id}/timeSeries',
                params={
                    'filter': f'metric.type = "{TOKEN_COUNT_METRIC}"',
                    'interval.startTime': (
                        end - datetime.timedelta(days=1)
                    ).isoformat(),
                    'interval.endTime': end.isoformat(),
                    'view': 'FULL',
                },
            )
            response.raise_for_status()
            if response.json().get('timeSeries'):
                return
            if time.time() >= deadline:
                raise RuntimeError('timed out waiting for token-count metric')
            time.sleep(10)

    def test_project_get(self):
        factory = self.replay_flight_data(
            'project-get-resource', project_id='cloud-custodian')
        p = self.load_policy({'name': 'project', 'resource': 'gcp.project'},
                             session_factory=factory)
        project = p.resource_manager.get_resource({
            "resourceName": "//cloudresourcemanager.googleapis.com/"
            "projects/cloud-custodian"})
        self.assertEqual(project['lifecycleState'], 'ACTIVE')
        self.assertEqual(project['name'], 'cloud-custodian')
        self.assertEqual(
            p.resource_manager.get_urns([project]),
            [
                "gcp:cloudresourcemanager:::project/cloud-custodian",
            ],
        )

    def test_project_metric_filter_rejects_resource_grouping(self):
        for field, value in (
            ('metric-key', 'resource.labels.project_id'),
            ('group-by-fields', ['resource.labels.project_id']),
        ):
            with self.subTest(field=field):
                with self.assertRaises(PolicyValidationError):
                    self.load_policy(
                        {
                            'name': 'project-metric-invalid',
                            'resource': 'gcp.project',
                            'filters': [
                                {
                                    'type': 'metrics',
                                    'name': 'example.googleapis.com/metric',
                                    'op': 'gt',
                                    'value': 0,
                                    field: value,
                                },
                            ],
                        },
                    )

    def test_project_metric_filter_distribution(self):
        # The subclass re-declares the whole schema, so the inherited
        # distribution reduction needs the key declared there too.
        policy = self.load_policy(
            {
                'name': 'project-metric-distribution',
                'resource': 'gcp.project',
                'filters': [
                    {
                        'type': 'metrics',
                        'name': 'aiplatform.googleapis.com/publisher/'
                                'online_serving/token_count',
                        'distribution': 'mean',
                        'op': 'gt',
                        'value': 0,
                    },
                ],
            },
        )
        metric_filter = policy.resource_manager.filters[0]
        metric_filter.initialize_metric()
        self.assertEqual(metric_filter.distribution, 'mean')
        self.assertEqual(
            metric_filter.get_point_value(
                {'distributionValue': {'count': '4', 'mean': 2.5}}),
            2.5,
        )

    def test_project_metric_filter_rejects_paginated_series(self):
        policy = self.load_policy(
            {
                'name': 'project-metric-paginated',
                'resource': 'gcp.project',
                'filters': [
                    {
                        'type': 'metrics',
                        'name': TOKEN_COUNT_METRIC,
                        'days': 1,
                        'aligner': 'ALIGN_SUM',
                        'op': 'gt',
                        'value': 0,
                    },
                ],
            },
        )
        metric_filter = policy.resource_manager.filters[0]
        series = {
            'metric': {'type': TOKEN_COUNT_METRIC},
            'resource': {
                'type': 'aiplatform.googleapis.com/PublisherModel',
                'labels': {'project_id': 'resource-project'},
            },
            'points': [
                {
                    'interval': {
                        'startTime': '2026-09-24T00:00:00Z',
                        'endTime': '2026-09-25T00:00:00Z',
                    },
                    'value': {'int64Value': '1'},
                },
            ],
        }
        client = mock.Mock()
        client.execute_query.return_value = {
            'timeSeries': [series],
            'nextPageToken': 'next-page',
        }
        client.execute_paged_query.return_value = iter(
            [
                {'timeSeries': [series], 'nextPageToken': 'next-page'},
                {'timeSeries': [series]},
            ]
        )
        session = mock.Mock()
        session.client.return_value = client

        with mock.patch(
            'c7n_gcp.resources.resourcemanager.local_session',
            return_value=session,
        ):
            with self.assertRaisesRegex(
                PolicyExecutionError,
                'project metric query returned more than one time series',
            ):
                metric_filter.process([{'projectId': 'resource-project'}])

    def test_project_metric_filter_uses_resource_project(self):
        policy = self.load_policy(
            {
                'name': 'project-metric-scope',
                'resource': 'gcp.project',
                'filters': [
                    {
                        'type': 'metrics',
                        'name': TOKEN_COUNT_METRIC,
                        'missing-value': 0,
                        'op': 'eq',
                        'value': 0,
                    },
                ],
            },
        )
        metric_filter = policy.resource_manager.filters[0]
        requests = []

        class Client:
            def execute_paged_query(self, verb, arguments):
                requests.append((verb, arguments))
                yield {}

        class Session:
            def client(self, service, version, component):
                return Client()

            def get_default_project(self):
                return 'default-project'

        with mock.patch(
            'c7n_gcp.resources.resourcemanager.local_session',
            return_value=Session(),
        ):
            resources = metric_filter.process([{'projectId': 'resource-project'}])

        self.assertEqual(len(resources), 1)
        self.assertEqual(requests[0][1]['name'], 'projects/resource-project')

    def test_project_metric_filter(self):
        project_id = self.project_id
        session_factory = self.replay_flight_data(
            'project-metric-filter', project_id=project_id)
        if self.recording:
            self.generate_token_count_metric()
        policy = self.load_policy(
            {
                'name': 'project-metric',
                'resource': 'gcp.project',
                'query': [{'filter': f'id:{project_id}'}],
                'filters': [
                    {
                        'type': 'metrics',
                        'name': TOKEN_COUNT_METRIC,
                        'days': 1,
                        'aligner': 'ALIGN_SUM',
                        'reducer': 'REDUCE_SUM',
                        'op': 'gt',
                        'value': 0,
                    },
                ],
            },
            session_factory=session_factory,
        )

        resources = policy.run()

        self.assertEqual(len(resources), 1)
        metric = resources[0]['c7n.metrics'][TOKEN_COUNT_ANNOTATION]
        self.assertGreater(
            int(metric['points'][0]['value']['int64Value']),
            0,
        )

        nonmatching_policy = self.load_policy(
            {
                'name': 'project-metric-nonmatching',
                'resource': 'gcp.project',
                'query': [{'filter': f'id:{project_id}'}],
                'filters': [
                    {
                        'type': 'metrics',
                        'name': TOKEN_COUNT_METRIC,
                        'days': 1,
                        'aligner': 'ALIGN_SUM',
                        'reducer': 'REDUCE_SUM',
                        'op': 'gt',
                        'value': 10**12,
                    },
                ],
            },
            session_factory=session_factory,
        )
        self.assertEqual(nonmatching_policy.run(), [])

    def test_project_metric_filter_missing_value(self):
        project_id = self.project_id
        session_factory = self.replay_flight_data(
            'project-metric-filter-missing-value', project_id=project_id)
        policy = self.load_policy(
            {
                'name': 'project-metric-missing-value',
                'resource': 'gcp.project',
                'query': [{'filter': f'id:{project_id}'}],
                'filters': [
                    {
                        'type': 'metrics',
                        'name': TOKEN_COUNT_METRIC,
                        'days': 1,
                        'aligner': 'ALIGN_SUM',
                        'reducer': 'REDUCE_SUM',
                        'filter': 'metric.labels.type = "does-not-exist"',
                        'missing-value': 0,
                        'op': 'eq',
                        'value': 0,
                    },
                ],
            },
            session_factory=session_factory,
        )

        resources = policy.run()

        self.assertEqual(len(resources), 1)
        self.assertIsNone(resources[0]['c7n.metrics'][TOKEN_COUNT_ANNOTATION])

    def test_project_metric_filter_rejects_multiple_series(self):
        project_id = self.project_id
        session_factory = self.replay_flight_data(
            'project-metric-filter-multiple-series', project_id=project_id)
        if self.recording:
            self.generate_token_count_metric()

        policy = self.load_policy(
            {
                'name': 'project-metric-multiple-series',
                'resource': 'gcp.project',
                'query': [{'filter': f'id:{project_id}'}],
                'filters': [
                    {
                        'type': 'metrics',
                        'name': TOKEN_COUNT_METRIC,
                        'days': 1,
                        'aligner': 'ALIGN_SUM',
                        'op': 'gt',
                        'value': 0,
                    },
                ],
            },
            session_factory=session_factory,
        )

        with self.assertRaisesRegex(
            PolicyExecutionError,
            'project metric query returned more than one time series',
        ):
            policy.run()

    @pytest.mark.skipif(
        sys.platform.startswith('win'), reason='windows file path fun')
    def test_propagate_tags(self):
        factory = self.replay_flight_data('project-propagate-tags')

        label_path = os.path.join(
            os.path.dirname(__file__), 'data', 'folder-labels.json')

        p = self.load_policy({
            'name': 'p-label',
            'resource': 'gcp.project',
            'query': [
                {'filter': 'parent.id:389734459213 parent.type:folder'}],
            'filters': [
                {'tag:cost-center': 'absent'}],
            'actions': [
                {'type': 'propagate-labels',
                 'folder-labels': {
                     'url': 'file://%s' % label_path}}
            ],
        }, session_factory=factory)
        resources = p.run()
        assert len(resources) == 3
        # verify we successfully filtered out non active projects
        assert {r['lifecycleState'] for r in resources} == {'ACTIVE', 'DELETE_REQUESTED'}
        # verify tags
        client = p.resource_manager.get_client()
        project = client.execute_query(
            'get', {'projectId': 'c7n-test-target'})
        assert project['labels'] == {'app': 'c7n',
                                     'cost-center': 'qa',
                                     'env_type': 'dev',
                                     'owner': 'testing'}

    def test_project_hierarchy(self):
        factory = self.replay_flight_data('project-hierarchy')
        p = self.load_policy({
            'name': 'p-parents',
            'resource': 'gcp.project',
            'query': [
                {'filter': 'parent.id:389734459213 parent.type:folder'}],
        }, session_factory=factory)
        resources = p.run()
        hierarchy = HierarchyAction({}, p.resource_manager)
        hierarchy.load_hierarchy(resources)
        assert hierarchy.folder_ids == set(('389734459213', '264112811077'))
        hierarchy.load_folders()
        assert hierarchy.folders == {
            '264112811077': {'createTime': '2020-11-05T15:31:46.060Z',
                             'displayName': 'apps',
                             'lifecycleState': 'ACTIVE',
                             'name': 'folders/264112811077',
                             'parent': 'organizations/11144'},
            '389734459213': {'createTime': '2020-11-05T15:32:49.681Z',
                             'displayName': 'ftests',
                             'lifecycleState': 'ACTIVE',
                             'name': 'folders/389734459213',
                             'parent': 'folders/264112811077'}}
        self.assertRaises(NotImplementedError, hierarchy.load_metadata)
        self.assertRaises(NotImplementedError, hierarchy.diff, [])
        self.assertEqual(
            p.resource_manager.get_urns(resources),
            [
                "gcp:cloudresourcemanager:::project/c7n-test-target",
                "gcp:cloudresourcemanager:::project/practical-truck-276716",
                "gcp:cloudresourcemanager:::project/hautomation",
            ],
        )

    def test_project_hierarchy_no_op(self):

        class Sub(HierarchyAction):
            # dummy impl for coverage check
            def load_hierarchy(self, resources):
                pass

            def diff(self, resources):
                return ()

            def load_metadata(self):
                pass

        factory = self.replay_flight_data('project-hierarchy')
        p = self.load_policy({
            'name': 'p-parents',
            'resource': 'gcp.project'}, session_factory=factory)
        hierarchy = Sub({}, p.resource_manager)
        hierarchy.process([])

    def test_project_delete(self):
        factory = self.replay_flight_data('project-delete')
        p = self.load_policy({
            'name': 'p-delete',
            'resource': 'gcp.project',
            'query': [
                {'filter': 'id:hautomation'}],
            'filters': [{
                'lifecycleState': 'ACTIVE'}],
            'actions': ['delete']},
            session_factory=factory)
        resources = p.run()
        assert len(resources) == 1
        assert resources[0]['projectId'] == 'hautomation'
        client = p.resource_manager.get_client()
        project = client.execute_query(
            'get', {'projectId': 'hautomation'})
        assert project['lifecycleState'] != 'ACTIVE'

    def test_project_label(self):
        factory = self.replay_flight_data('project-set-labels')
        p = self.load_policy({
            'name': 'p-set-labels',
            'resource': 'gcp.project',
            'query': [
                {'filter': 'id:c7n-test-target'}],
            'filters': [
                {'tag:app': 'absent'}],
            'actions': [{
                'type': 'set-labels',
                'labels': {
                    'env_type': 'dev',
                    'app': 'c7n'}
            }]}, session_factory=factory)
        resources = p.run()
        assert len(resources) == 1
        client = p.resource_manager.get_client()
        project = client.execute_query(
            'get', {'projectId': 'c7n-test-target'})
        assert project['labels'] == {'app': 'c7n', 'env_type': 'dev'}

    def test_project_set_iam_policy(self):
        resource_full_name = 'cloud-custodian'
        get_iam_policy_params = {'resource': resource_full_name, 'body': {}}
        session_factory = self.replay_flight_data(
            'project-set-iam-policy')

        policy = self.load_policy(
            {'name': 'gcp-project-set-iam-policy',
             'resource': 'gcp.project',
             'filters': [{'type': 'value',
                          'key': 'name',
                          'value': resource_full_name}],
             'actions': [{'type': 'set-iam-policy',
                          'add-bindings':
                              [{'members': ['user:mediapills@gmail.com'],
                                'role': 'roles/automl.admin'}]}]},
            session_factory=session_factory)

        client = policy.resource_manager.get_client()
        actual_bindings = client.execute_query('getIamPolicy', get_iam_policy_params)
        expected_bindings = [{'members': ['user:alex.karpitski@gmail.com'],
                              'role': 'roles/automl.admin'},
                             {'members': ['user:alex.karpitski@gmail.com'],
                              'role': 'roles/billing.projectManager'},
                             {'members': ['user:alex.karpitski@gmail.com'],
                              'role': 'roles/owner'}]
        self.assertEqual(actual_bindings['bindings'], expected_bindings)

        resources = policy.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['name'], resource_full_name)

        if self.recording:
            time.sleep(1)

        actual_bindings = client.execute_query('getIamPolicy', get_iam_policy_params)
        expected_bindings[0]['members'].append('user:mediapills@gmail.com')
        self.assertEqual(actual_bindings['bindings'], expected_bindings)

    def test_project_iam_policy_value_filter(self):
        factory = self.replay_flight_data('project-iam-policy')
        p = self.load_policy({
            'name': 'resource',
            'resource': 'gcp.project',
            'filters': [{
                'type': 'iam-policy',
                'doc':
                    {'key': 'bindings[*].members[]',
                    'op': 'contains',
                    'value': 'user:abc@gmail.com'}
            }]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 3)

        for resource in resources:
            self.assertTrue('c7n:iamPolicy' in resource)
            bindings = resource['c7n:iamPolicy']['bindings']
            members = set()
            for binding in bindings:
                for member in binding['members']:
                    members.add(member)
            self.assertTrue('user:abc@gmail.com' in members)

    def test_project_iam_policy_user_pair_filter(self):
        factory = self.replay_flight_data('project-iam-policy')
        p = self.load_policy({
            'name': 'resource',
            'resource': 'gcp.project',
            'filters': [{
                'type': 'iam-policy',
                'user-role':
                    {'user': "abcdefg",
                    'has': True,
                    'role': 'roles/admin'}
            }]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

        for resource in resources:
            self.assertTrue('c7n:iamPolicyUserRolePair' in resource)
            user_role_pair = resource['c7n:iamPolicyUserRolePair']
            self.assertTrue("abcdefg" in user_role_pair)
            self.assertTrue('roles/admin' in user_role_pair["abcdefg"])

    def test_project_iam_policy_user_role_value_filter_glob(self):
        """user-role with value filter objects (glob) annotates matched bindings."""
        factory = self.replay_flight_data('project-iam-policy')
        p = self.load_policy({
            'name': 'resource',
            'resource': 'gcp.project',
            'filters': [{
                'type': 'iam-policy',
                'user-role': {
                    'role': {'op': 'glob', 'value': 'roles/owner'},
                    'user': {'op': 'glob', 'value': 'serviceAccount:*'},
                }
            }]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['projectId'], 'custodian-test')
        matched = resources[0]['c7n:matched-iam-bindings']
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]['role'], 'roles/owner')
        self.assertEqual(
            matched[0]['member'], 'serviceAccount:abc@testproject.iam.gserviceaccount.com')

    def test_project_iam_policy_user_role_value_filter_glob_multi(self):
        """user-role value filter matching serviceAccounts across roles returns all matches."""
        factory = self.replay_flight_data('project-iam-policy')
        p = self.load_policy({
            'name': 'resource',
            'resource': 'gcp.project',
            'filters': [{
                'type': 'iam-policy',
                'user-role': {
                    'role': {'op': 'glob', 'value': 'roles/*'},
                    'user': {'op': 'glob', 'value': 'serviceAccount:*'},
                }
            }]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 2)
        project_ids = {r['projectId'] for r in resources}
        self.assertIn('custodian-test', project_ids)
        self.assertIn('custodian-test-2', project_ids)
        for r in resources:
            self.assertIn('c7n:matched-iam-bindings', r)
            for pair in r['c7n:matched-iam-bindings']:
                self.assertTrue(pair['member'].startswith('serviceAccount:'))

    def test_project_iam_policy_user_role_value_filter_has_false(self):
        """user-role with has: false returns resources with no matching pairs."""
        factory = self.replay_flight_data('project-iam-policy')
        p = self.load_policy({
            'name': 'resource',
            'resource': 'gcp.project',
            'filters': [{
                'type': 'iam-policy',
                'user-role': {
                    'has': False,
                    'role': {'op': 'glob', 'value': 'roles/owner'},
                    'user': {'op': 'glob', 'value': 'serviceAccount:*'},
                }
            }]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 2)
        project_ids = {r['projectId'] for r in resources}
        self.assertNotIn('custodian-test', project_ids)

    def test_compute_meta_filter(self):
        factory = self.replay_flight_data('project-compute-meta')

        p = self.load_policy(
            {
                'name': 'resource',
                'resource': 'gcp.project',
                'filters': [{
                    'type': 'compute-meta',
                    'key': 'commonInstanceMetadata.items[?key==`enable-oslogin`].value | [0]',
                    'value_type': 'normalize',
                    'op': 'ne',
                    'value': 'true'
                }]
            },
            session_factory=factory
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_project_missing_filter_false(self):
        factory = self.replay_flight_data('test_project_missing_filter_false')

        p = self.load_policy(
            {
                'name': 'resource',
                'resource': 'gcp.project',
                'filters': [{
                    'type': 'missing',
                    'policy': {
                        'resource': 'gcp.bucket'}
                }]
            },
            session_factory=factory
        )

        resources = p.run()
        self.assertEqual(len(resources), 0)

    def test_project_missing_filter_true(self):
        factory = self.replay_flight_data('test_project_missing_filter_true')

        p = self.load_policy(
            {
                'name': 'resource',
                'resource': 'gcp.project',
                'filters': [{
                    'type': 'missing',
                    'policy': {
                        'resource': 'gcp.bucket'}
                }]
            },
            session_factory=factory
        )

        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_project_missing_filter_permissions(self):

        p = self.load_policy(
            {
                'name': 'resource',
                'resource': 'gcp.project',
                'filters': [{
                    'type': 'missing',
                    'policy': {
                        'resource': 'gcp.bucket'}
                }]
            }
        )

        perms = p.resource_manager.filters[0].get_permissions()

        if not perms:
            self.fail('missing permissions on \"missing\" filter')


class TestAccessApprovalFilter(BaseTest):

    def test_access_approval_enabled(self):
        session_factory = self.replay_flight_data('filter-access-approval-enabled')
        p = self.load_policy(
            {'name': 'gcp-access-approval',
             'resource': 'gcp.project',
                "filters": [{
                    'type': 'access-approval',
                    'key': 'enrolledServices.cloudProduct',
                    'value': 'all'}]},
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_access_approval_disabled(self):
        session_factory = self.replay_flight_data('filter-access-approval-disabled')
        p = self.load_policy(
            {'name': 'gcp-access-approval',
             'resource': 'gcp.project',
                "filters": [{
                    'type': 'access-approval',
                    'key': 'name',
                    'value': 'absent'}]},
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_access_approval_disabled_precon(self):
        session_factory = self.replay_flight_data('filter-access-approval-disabled-precon')
        p = self.load_policy(
            {'name': 'gcp-access-approval',
             'resource': 'gcp.project',
                "filters": [{
                    'type': 'access-approval',
                    'key': 'name',
                    'value': 'absent'}]},
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)


class TestEssentialContactsFilter(BaseTest):

    def test_essentialcontacts_filter_true(self):
        session_factory = self.replay_flight_data("filter-essentialcontacts")
        p = self.load_policy(
            {
                "name": "test-essentialcontacts",
                "resource": "gcp.organization",
                "filters": [{
                    'type': 'essential-contacts',
                    'attrs': [{
                        'type': 'value',
                        'key': 'notificationCategorySubscriptions',
                        'value': 'TECHNICAL',
                        'op': 'contains'
                    }]
                }]
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 1)
        assert resources[0]['c7n:ListItemMatches'] == [
            {'c7n:MatchedFilters': ['notificationCategorySubscriptions'],
             'email': 'abc@def.com',
             'languageTag': 'en-US',
             'name': 'organizations/999999999999/contacts/0',
             'notificationCategorySubscriptions': ['PRODUCT_UPDATES', 'TECHNICAL'],
             'validateTime': '2023-02-16T19:44:02.003641Z',
             'validationState': 'VALID'},
        ]

    def test_essentialcontacts_filter_false(self):
        session_factory = self.replay_flight_data("filter-essentialcontacts")
        p = self.load_policy(
            {
                "name": "test-essentialcontacts",
                "resource": "gcp.organization",
                "filters": [{
                    'type': 'essential-contacts',
                    'attrs': [{'validationState': 'INVALID'}]
                }]
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(len(resources), 0)


class TestOrgPoliciesFilter(BaseTest):

    def test_org_policies_filter(self):
        session_factory = self.replay_flight_data("filter-org-policies")
        p = self.load_policy(
            {
                "name": "org-policy",
                "resource": "gcp.organization",
                "filters": [{
                    "type": "org-policy",
                    "attrs": [{
                        "type": "value",
                        "key": "constraint",
                        "value": "constraints/iam.allowedPolicyMemberDomains",
                        "op": "contains"
                    }]
                }]
            },
            session_factory=session_factory,
        )
        resources = p.run()
        self.assertEqual(resources[0]['c7n:ListItemMatches'], [{
            'constraint': 'constraints/iam.allowedPolicyMemberDomains',
            'etag': 'CPqZj6MGENDApK4C',
            'updateTime': '2023-05-16T18:35:38.633938Z',
            'listPolicy': {
                'allowedValues': ['is:C03xgje4y'],
                'inheritFromParent': True
                },
            'c7n:MatchedFilters': ['constraint']
        }])
        self.assertEqual(len(resources), 1)


@terraform("project_iam_policy_chained")
def test_project_iam_policy_user_role_value_filter_chained_appends(
    test, project_iam_policy_chained
):
    """Chained iam-policy user-role filters accumulate matched bindings instead of overwriting.

    Two sequential filters each match a different role/SA pair on the same project.
    The action's ``remove-bindings: matched`` then removes both accumulated pairs.
    """
    project_id = project_iam_policy_chained.resources['google_project']['project']['project_id']
    factory = test.replay_flight_data('project-iam-policy-chained-filters')
    p = test.load_policy(
        {
            'name': 'chained-iam-policy-filters',
            'resource': 'gcp.project',
            'filters': [
                {'type': 'value', 'key': 'projectId', 'value': project_id},
                {
                    'type': 'iam-policy',
                    'user-role': {
                        'role': {'op': 'glob', 'value': 'roles/owner'},
                        'user': {'op': 'glob', 'value': 'serviceAccount:*'},
                    },
                },
                {
                    'type': 'iam-policy',
                    'user-role': {
                        'role': {'op': 'glob', 'value': 'roles/editor'},
                        'user': {'op': 'glob', 'value': 'serviceAccount:*'},
                    },
                },
            ],
            'actions': [{'type': 'set-iam-policy', 'remove-bindings': 'matched'}],
        },
        session_factory=factory,
    )
    resources = p.run()
    assert len(resources) == 1
    matched = resources[0]['c7n:matched-iam-bindings']
    roles = {pair['role'] for pair in matched}
    assert 'roles/owner' in roles
    assert 'roles/editor' in roles


@terraform("project_iam_policy_chained")
def test_project_set_iam_policy_remove_matched(test, project_iam_policy_chained):
    """remove-bindings: matched removes only the (role, member) pairs annotated by the filter.

    The project has a SA bound to roles/owner (matched and removed) and
    roles/viewer (not matched, preserved).

    Policy:
      filters:
        - type: iam-policy
          user-role:
            role: {op: glob, value: 'roles/owner'}
            user: {op: glob, value: 'serviceAccount:*'}
      actions:
        - type: set-iam-policy
          remove-bindings: matched
    """
    sa_email = (
        'serviceAccount:'
        + project_iam_policy_chained.resources['google_service_account']['sa']['email']
    )
    project_id = project_iam_policy_chained.resources['google_project']['project']['project_id']
    factory = test.replay_flight_data('project-iam-policy-matched-action')

    policy = test.load_policy(
        {
            'name': 'remove-sa-owners',
            'resource': 'gcp.project',
            'filters': [
                {'type': 'value', 'key': 'projectId', 'value': project_id},
                {
                    'type': 'iam-policy',
                    'user-role': {
                        'role': {'op': 'glob', 'value': 'roles/owner'},
                        'user': {'op': 'glob', 'value': 'serviceAccount:*'},
                    },
                },
            ],
            'actions': [{'type': 'set-iam-policy', 'remove-bindings': 'matched'}],
        },
        session_factory=factory,
    )

    resources = policy.run()
    assert len(resources) == 1

    matched = resources[0]['c7n:matched-iam-bindings']
    assert len(matched) >= 1
    assert any(p['role'] == 'roles/owner' for p in matched)
    assert any(p['member'].startswith('serviceAccount:') for p in matched)

    client = policy.resource_manager.get_client()
    updated_policy = client.execute_query('getIamPolicy', {'resource': project_id})
    bindings = {b['role']: b['members'] for b in updated_policy.get('bindings', [])}

    assert sa_email not in bindings.get('roles/owner', [])

    assert sa_email in bindings.get('roles/viewer', [])


@terraform("project_dlp_discovery_configs")
def test_project_dlp_discovery_configs(test, project_dlp_discovery_configs):
    # recording needs the DLP API enabled and a quota project for user credentials
    discovery_config = project_dlp_discovery_configs.resources[
        'google_data_loss_prevention_discovery_config']['c7n']
    factory = test.replay_flight_data('project-dlp-discovery-configs')
    p = test.load_policy(
        {
            'name': 'project-dlp-discovery-configs',
            'resource': 'gcp.project',
            'query': [{'filter': f'id:{test.project_id}'}],
            'filters': [
                {'type': 'dlp-discovery-configs', 'attrs': [{'status': 'PAUSED'}]},
            ],
        },
        session_factory=factory,
    )

    resources = p.run()

    assert len(resources) == 1
    assert resources[0]['projectId'] == test.project_id
    matches = resources[0]['c7n:ListItemMatches']
    assert [m['name'] for m in matches] == [discovery_config['id']]


@pytest.mark.parametrize('resource_type, resource, component, parent', [
    pytest.param(
        'gcp.organization', {'name': f'organizations/{ORG_ID}'},
        'organizations.locations.discoveryConfigs', f'organizations/{ORG_ID}/locations/-',
        id='organization'),
    pytest.param(
        'gcp.project', {'projectId': 'cloud-custodian'},
        'projects.locations.discoveryConfigs', 'projects/cloud-custodian/locations/-',
        id='project'),
])
def test_dlp_discovery_configs_filter_get_item_values(
        test, resource_type, resource, component, parent):
    session = mock.Mock()
    client = session.client.return_value
    client.execute_paged_query.return_value = [
        {'discoveryConfigs': [{'name': 'c1'}]}, {'discoveryConfigs': [{'name': 'c2'}]}, {}]
    p = test.load_policy({
        'name': 'dlp-discovery-configs',
        'resource': resource_type,
        'filters': [{'type': 'dlp-discovery-configs'}],
    })
    dlp_filter = p.resource_manager.filters[0]

    with mock.patch('c7n_gcp.resources.resourcemanager.local_session', return_value=session):
        configs = dlp_filter.get_item_values(resource)

    assert configs == [{'name': 'c1'}, {'name': 'c2'}]
    session.client.assert_called_once_with('dlp', 'v2', component)
    client.execute_paged_query.assert_called_once_with('list', {'parent': parent})


def test_dlp_discovery_configs_filter_requires_parent():
    with pytest.raises(NotImplementedError, match="subclass responsibility"):
        DlpDiscoveryConfigsFilter(data={}, manager=mock.Mock()).get_parent({})


def dlp_config(name, status='RUNNING', folder=None, org=None, targets=('bigQueryTarget',)):
    config = {'name': name, 'status': status, 'targets': [{t: {}} for t in targets]}
    if folder:
        config['orgConfig'] = {'location': {'folderId': folder}}
    elif org:
        config['orgConfig'] = {'location': {'organizationId': org}}
    return config


def dlp_session(own=(), org_configs=()):
    dlp_projects, dlp_orgs, crm = mock.Mock(), mock.Mock(), mock.Mock()
    dlp_projects.execute_paged_query.return_value = [{'discoveryConfigs': list(own)}]
    dlp_orgs.execute_paged_query.return_value = [{'discoveryConfigs': list(org_configs)}]
    crm.execute_command.return_value = {
        'ancestor': [{'resourceId': {'type': t, 'id': i}} for t, i in ANCESTRY]}
    clients = {
        ('dlp', 'v2', 'projects.locations.discoveryConfigs'): dlp_projects,
        ('dlp', 'v2', 'organizations.locations.discoveryConfigs'): dlp_orgs,
        ('cloudresourcemanager', 'v1', 'projects'): crm,
    }
    session = mock.Mock()
    session.client.side_effect = lambda *args: clients[args]
    return session, dlp_orgs, crm


def run_dlp_inherited(test, session, projects, **data):
    p = test.load_policy({
        'name': 'dlp-inherited',
        'resource': 'gcp.project',
        'filters': [dict({'type': 'dlp-discovery-configs', 'inherited': True}, **data)],
    })
    with mock.patch('c7n_gcp.resources.resourcemanager.local_session', return_value=session):
        return p.resource_manager.filters[0].process(projects)


@pytest.mark.parametrize('parent, own, org_configs, expected', [
    pytest.param(ORG_PARENT, [dlp_config('own')], [], ['own'], id='own'),
    pytest.param(
        FOLDER_PARENT, [dlp_config('own')], [dlp_config('folder', folder=FOLDER_ID)],
        ['own', 'folder'], id='own-does-not-block'),
    pytest.param(
        FOLDER_PARENT, [], [dlp_config('folder', folder=FOLDER_ID)], ['folder'],
        id='parent-folder'),
    pytest.param(
        FOLDER_PARENT, [], [dlp_config('upper', folder=UPPER_FOLDER_ID)], ['upper'],
        id='nested-folder'),
    pytest.param(FOLDER_PARENT, [], [dlp_config('org', org=ORG_ID)], ['org'], id='org'),
    pytest.param(FOLDER_PARENT, [], [], [], id='none'),
    pytest.param(
        FOLDER_PARENT, [], [dlp_config('paused', 'PAUSED', folder=FOLDER_ID)], [],
        id='paused'),
    pytest.param(
        FOLDER_PARENT, [], [dlp_config('unset', 'STATUS_UNSPECIFIED', folder=FOLDER_ID)], [],
        id='unspecified-status'),
    pytest.param(
        FOLDER_PARENT, [], [dlp_config('sibling', folder=OTHER_FOLDER_ID)], [],
        id='sibling-folder'),
    pytest.param(
        FOLDER_PARENT, [],
        [dlp_config('org', org=ORG_ID), dlp_config('folder', folder=FOLDER_ID)],
        ['folder'], id='closest-wins'),
    pytest.param(
        FOLDER_PARENT, [],
        [dlp_config('upper', folder=UPPER_FOLDER_ID), dlp_config('folder', folder=FOLDER_ID)],
        ['folder'], id='nearest-folder-wins'),
    pytest.param(
        FOLDER_PARENT, [],
        [dlp_config('org', org=ORG_ID), dlp_config('paused', 'PAUSED', folder=FOLDER_ID)],
        ['org'], id='paused-does-not-block'),
    pytest.param(
        FOLDER_PARENT, [],
        [dlp_config('org', org=ORG_ID),
         dlp_config('secrets', folder=FOLDER_ID, targets=('secretsTarget',))],
        ['secrets', 'org'], id='other-type-does-not-block'),
    pytest.param(
        FOLDER_PARENT, [], [dlp_config('s3', org=ORG_ID, targets=('otherCloudTarget',))], [],
        id='other-cloud-not-inherited'),
    pytest.param(
        None, [dlp_config('own')], [dlp_config('org', org=ORG_ID)], ['own'],
        id='no-organization'),
])
def test_dlp_discovery_configs_inherited(test, parent, own, org_configs, expected):
    session, _, _ = dlp_session(own, org_configs)
    project = {'projectId': 'p', 'parent': parent} if parent else {'projectId': 'p'}

    matched = run_dlp_inherited(test, session, [project])

    assert [c['name'] for r in matched for c in r['c7n:ListItemMatches']] == expected


def test_dlp_discovery_configs_inherited_keeps_unclaimed_targets(test):
    org = dlp_config('org', org=ORG_ID, targets=('bigQueryTarget', 'cloudSqlTarget'))
    session, _, _ = dlp_session(org_configs=[org, dlp_config('folder', folder=FOLDER_ID)])

    matched = run_dlp_inherited(test, session, [{'projectId': 'p', 'parent': FOLDER_PARENT}])

    assert [(c['name'], c['targets']) for c in matched[0]['c7n:ListItemMatches']] == [
        ('folder', [{'bigQueryTarget': {}}]), ('org', [{'cloudSqlTarget': {}}])]


def test_dlp_discovery_configs_inherited_calls_and_copies(test):
    session, dlp_orgs, crm = dlp_session(org_configs=[dlp_config('org', org=ORG_ID)])
    projects = [
        {'projectId': 'a', 'parent': ORG_PARENT},
        {'projectId': 'b', 'parent': FOLDER_PARENT},
        {'projectId': 'c', 'parent': FOLDER_PARENT},
        {'projectId': 'd'},
    ]

    matched = run_dlp_inherited(test, session, projects, attrs=[{'status': 'RUNNING'}])

    assert [r['projectId'] for r in matched] == ['a', 'b', 'c']
    matches = [r['c7n:ListItemMatches'][0] for r in matched]
    assert len({id(m) for m in matches}) == 3
    assert all(m['c7n:MatchedFilters'] == ['status'] for m in matches)
    dlp_orgs.execute_paged_query.assert_called_once_with(
        'list', {'parent': f'organizations/{ORG_ID}/locations/-'})
    crm.execute_command.assert_called_once_with('getAncestry', {'projectId': 'b'})


def test_dlp_discovery_configs_inherited_ancestry_per_folder(test):
    session, _, crm = dlp_session(org_configs=[dlp_config('other', folder=OTHER_FOLDER_ID)])
    folder_of = {'a': FOLDER_ID, 'b': OTHER_FOLDER_ID}
    crm.execute_command.side_effect = lambda verb, params: {'ancestor': [
        {'resourceId': {'type': 'project', 'id': params['projectId']}},
        {'resourceId': {'type': 'folder', 'id': folder_of[params['projectId']]}},
        {'resourceId': {'type': 'organization', 'id': ORG_ID}}]}
    projects = [
        {'projectId': 'a', 'parent': FOLDER_PARENT},
        {'projectId': 'b', 'parent': {'type': 'folder', 'id': OTHER_FOLDER_ID}},
    ]

    matched = run_dlp_inherited(test, session, projects)

    assert [r['projectId'] for r in matched] == ['b']
    assert crm.execute_command.call_count == 2


def test_dlp_discovery_configs_inherited_permissions(test):
    def permissions(**data):
        p = test.load_policy({
            'name': 'dlp-permissions',
            'resource': 'gcp.project',
            'filters': [dict({'type': 'dlp-discovery-configs'}, **data)],
        })
        return p.resource_manager.filters[0].get_permissions()

    assert permissions() == ('dlp.jobTriggers.list',)
    assert permissions(inherited=True) == ('dlp.jobTriggers.list', 'resourcemanager.projects.get')


@terraform("gcp_project_set_iam_policy_audit_config")
def test_project_set_iam_policy_audit_configs(test, gcp_project_set_iam_policy_audit_config):
    project_id = gcp_project_set_iam_policy_audit_config.resources[
        'google_project']['project']['project_id']
    sa_email = (
        'serviceAccount:'
        + gcp_project_set_iam_policy_audit_config.resources[
            'google_service_account']['sa']['email']
    )

    def audit_log_types(policy, service):
        for ac in policy.get('auditConfigs', []):
            if ac['service'] == service:
                return {lc['logType'] for lc in ac.get('auditLogConfigs', [])}
        return set()

    def exempted_members(policy, service, log_type):
        for ac in policy.get('auditConfigs', []):
            if ac['service'] == service:
                for lc in ac.get('auditLogConfigs', []):
                    if lc['logType'] == log_type:
                        return set(lc.get('exemptedMembers', []))
        return set()

    def wait_for_policy(client, predicate, attempts=10):
        # IAM policy writes are eventually consistent. Replay consumes the same
        # recorded getIamPolicy responses in order, so the loop is deterministic.
        for _ in range(attempts):
            current = client.execute_query('getIamPolicy', {'resource': project_id})
            if predicate(current):
                break
            if test.recording:
                time.sleep(3)
        return current

    factory = test.replay_flight_data(
        'project-set-iam-policy-audit-configs',
        project_id=project_id,
    )
    policy1 = test.load_policy(
        {
            'name': 'add-audit-configs',
            'resource': 'gcp.project',
            'filters': [{'type': 'value', 'key': 'projectId', 'value': project_id}],
            'actions': [
                {
                    'type': 'set-iam-policy',
                    'add-audit-configs': [
                        {
                            'service': 'allServices',
                            'audit-log-configs': [
                                {'log-type': 'DATA_READ'},
                                {'log-type': 'DATA_WRITE'},
                            ],
                        }
                    ],
                }
            ],
        },
        session_factory=factory,
    )
    resources = policy1.run()
    assert len(resources) == 1

    client1 = policy1.resource_manager.get_client()
    updated1 = wait_for_policy(
        client1,
        lambda p: {'DATA_READ', 'DATA_WRITE'} <= audit_log_types(p, 'allServices'),
    )
    log_types1 = audit_log_types(updated1, 'allServices')
    assert 'DATA_READ' in log_types1
    assert 'DATA_WRITE' in log_types1

    policy2 = test.load_policy(
        {
            'name': 'remove-audit-config',
            'resource': 'gcp.project',
            'filters': [{'type': 'value', 'key': 'projectId', 'value': project_id}],
            'actions': [
                {
                    'type': 'set-iam-policy',
                    'remove-audit-configs': [
                        {
                            'service': 'allServices',
                            'audit-log-configs': [{'log-type': 'DATA_WRITE'}],
                        }
                    ],
                }
            ],
        },
        session_factory=factory,
    )
    resources = policy2.run()
    assert len(resources) == 1

    client2 = policy2.resource_manager.get_client()
    updated2 = wait_for_policy(
        client2,
        lambda p: 'DATA_WRITE' not in audit_log_types(p, 'allServices'),
    )
    log_types2 = audit_log_types(updated2, 'allServices')
    assert 'DATA_READ' in log_types2
    assert 'DATA_WRITE' not in log_types2

    policy3 = test.load_policy(
        {
            'name': 'audit-with-bindings',
            'resource': 'gcp.project',
            'filters': [{'type': 'value', 'key': 'projectId', 'value': project_id}],
            'actions': [
                {
                    'type': 'set-iam-policy',
                    'add-audit-configs': [
                        {
                            'service': 'allServices',
                            'audit-log-configs': [
                                {
                                    'log-type': 'DATA_READ',
                                    'exempted-members': [sa_email],
                                }
                            ],
                        }
                    ],
                    'add-bindings': [
                        {
                            'role': 'roles/logging.viewer',
                            'members': [sa_email],
                        }
                    ],
                }
            ],
        },
        session_factory=factory,
    )
    resources = policy3.run()
    assert len(resources) == 1

    client3 = policy3.resource_manager.get_client()
    updated3 = wait_for_policy(
        client3,
        lambda p: sa_email in exempted_members(p, 'allServices', 'DATA_READ') and any(
            b['role'] == 'roles/logging.viewer' and sa_email in b['members']
            for b in p.get('bindings', [])),
    )

    exempted = exempted_members(updated3, 'allServices', 'DATA_READ')
    assert sa_email in exempted

    bindings3 = {b['role']: b['members'] for b in updated3.get('bindings', [])}
    assert sa_email in bindings3.get('roles/logging.viewer', [])
    assert sa_email in bindings3.get('roles/viewer', [])


def audit_log_configs(policy):
    return {
        (ac['service'], lc['logType']): set(lc.get('exemptedMembers', []))
        for ac in policy.get('auditConfigs', []) for lc in ac.get('auditLogConfigs', [])}


def wait_for_iam_policy(test, client, project_id, predicate, attempts=10):
    # IAM policy writes are eventually consistent. Replay consumes the same
    # recorded getIamPolicy responses in order, so the loop is deterministic.
    for _ in range(attempts):
        current = client.execute_query('getIamPolicy', {'resource': project_id})
        if predicate(current):
            break
        if test.recording:
            time.sleep(3)
    return current


def run_audit_wildcard_policy(test, fixture, flight, action):
    project_id = fixture.resources['google_project']['project']['project_id']
    sa_email = 'serviceAccount:' + fixture.resources['google_service_account']['sa']['email']
    factory = test.replay_flight_data(flight, project_id=project_id)
    p = test.load_policy({
        'name': flight,
        'resource': 'gcp.project',
        'filters': [
            {'type': 'value', 'key': 'projectId', 'value': project_id},
            {'type': 'iam-policy', 'doc': {
                'key': 'auditConfigs[].auditLogConfigs[].exemptedMembers[]',
                'value': 'not-null'}},
        ],
        'actions': [dict({'type': 'set-iam-policy'}, **action)],
    }, session_factory=factory)

    assert len(p.run()) == 1

    updated = wait_for_iam_policy(
        test, p.resource_manager.get_client(), project_id,
        lambda policy: not any(audit_log_configs(policy).values()))
    # The audit-only update must leave existing role bindings untouched.
    bindings = {b['role']: b['members'] for b in updated.get('bindings', [])}
    assert sa_email in bindings.get('roles/viewer', [])
    return audit_log_configs(updated)


CLEAR_ALL_EXEMPTIONS = [{'service': '*', 'audit-log-configs': [
    {'log-type': t, 'exempted-members': '*'}
    for t in ('ADMIN_READ', 'DATA_READ', 'DATA_WRITE')]}]


@terraform("gcp_project_iam_audit_wildcard")
def test_project_set_iam_policy_audit_wildcard_remove(test, gcp_project_iam_audit_wildcard):
    configs = run_audit_wildcard_policy(
        test, gcp_project_iam_audit_wildcard, 'project-audit-wildcard-remove',
        {'remove-audit-configs': CLEAR_ALL_EXEMPTIONS})

    # Exemptions are cleared on every service, but each log type stays enabled.
    assert configs[('allServices', 'DATA_WRITE')] == set()
    assert configs[('storage.googleapis.com', 'DATA_READ')] == set()
    assert not any(configs.values())


@terraform("gcp_project_iam_audit_wildcard")
def test_project_set_iam_policy_audit_wildcard_add_remove(test, gcp_project_iam_audit_wildcard):
    configs = run_audit_wildcard_policy(
        test, gcp_project_iam_audit_wildcard, 'project-audit-wildcard-add-remove', {
            'add-audit-configs': [{'service': 'allServices', 'audit-log-configs': [
                {'log-type': t} for t in ('ADMIN_READ', 'DATA_READ', 'DATA_WRITE')]}],
            'remove-audit-configs': CLEAR_ALL_EXEMPTIONS,
        })

    # One setIamPolicy enables every log type and clears every exemption.
    for log_type in ('ADMIN_READ', 'DATA_READ', 'DATA_WRITE'):
        assert configs[('allServices', log_type)] == set()
    assert configs[('storage.googleapis.com', 'DATA_READ')] == set()
    assert not any(configs.values())


def set_iam_policy_action(test, **data):
    p = test.load_policy({
        'name': 'set-iam-policy-audit-configs',
        'resource': 'gcp.project',
        'actions': [dict({'type': 'set-iam-policy'}, **data)],
    }, validate=True)
    return p.resource_manager.actions[0]


@pytest.mark.parametrize('data, match', [
    ({'add-audit-configs': [
        {'service': '*', 'audit-log-configs': [{'log-type': 'DATA_READ'}]}]},
     "add-audit-configs does not support service"),
    ({'remove-audit-configs': [
        {'service': '*', 'audit-log-configs': [
            {'log-type': 'DATA_READ', 'exempted-members': '*'}, {'log-type': 'DATA_WRITE'}]}]},
     "requires exempted-members"),
    ({'add-audit-configs': [
        {'service': 'allServices', 'audit-log-configs': [
            {'log-type': 'DATA_READ', 'exempted-members': '*'}]}]},
     None),
])
def test_set_iam_policy_audit_configs_wildcard_validation(test, data, match):
    with pytest.raises(PolicyValidationError, match=match):
        set_iam_policy_action(test, **data)


def test_folder_set_iam_policy_registration(test):
    policy = test.load_policy({
        'name': 'folder-set-iam-policy',
        'resource': 'gcp.folder',
        'query': [{'parent': 'organizations/111111111111'}],
        'actions': [{
            'type': 'set-iam-policy',
            'add-bindings': [{
                'role': 'roles/viewer',
                'members': ['user:reader@example.com'],
            }],
        }],
    }, validate=True)

    action = policy.resource_manager.actions[0]
    assert 'resourcemanager.folders.setIamPolicy' in action.get_permissions()
    assert action._verb_arguments({'name': 'folders/222222222222'}) == {
        'resource': 'folders/222222222222',
        'body': {},
    }


# BEGIN folder IAM integration regressions


def folder_iam_bindings(policy):
    return {b['role']: set(b['members']) for b in policy.get('bindings', [])}


def folder_iam_audit_configs(policy):
    return {
        (ac['service'], lc['logType']): set(lc.get('exemptedMembers', []))
        for ac in policy.get('auditConfigs', [])
        for lc in ac.get('auditLogConfigs', [])
    }


def folder_iam_read(test, client, name, predicate):
    for _ in range(20):
        policy = client.execute_query('getIamPolicy', {
            'resource': name, 'body': {},
        })
        if predicate(policy):
            return policy
        if test.recording:
            time.sleep(3)
    raise AssertionError("Folder IAM policy did not reach the expected state")


def folder_iam_run(test, factory, folder, action, suffix):
    policy = test.load_policy({
        'name': 'folder-iam-' + suffix,
        'resource': 'gcp.folder',
        'query': [{'parent': folder['parent']}],
        'filters': [{'type': 'value', 'key': 'name', 'value': folder['name']}],
        'actions': [dict({'type': 'set-iam-policy'}, **action)],
    }, session_factory=factory, validate=True)
    resources = policy.run()
    assert [r['name'] for r in resources] == [folder['name']]


def folder_iam_setup(test, fixture, flight):
    folder = fixture.resources['google_folder']['test']
    member = fixture.resources['google_folder_iam_member']['preserved']['member']
    factory = test.replay_flight_data(flight)
    client = factory().client('cloudresourcemanager', 'v2', 'folders')
    baseline = folder_iam_read(test, client, folder['name'], lambda p: (
        member in folder_iam_bindings(p).get('roles/viewer', set())
        and member in folder_iam_bindings(p).get('roles/logging.viewer', set())
        and member in folder_iam_audit_configs(p).get(('allServices', 'DATA_WRITE'), set())
        and member in folder_iam_audit_configs(p).get(
            ('storage.googleapis.com', 'DATA_READ'), set())
    ))
    return folder, member, factory, client, baseline


@terraform('gcp_folder_iam_bindings')
def test_folder_set_iam_policy_bindings(test, gcp_folder_iam_bindings):
    folder, member, factory, client, baseline = folder_iam_setup(
        test, gcp_folder_iam_bindings, 'folder-set-iam-policy-bindings')
    expected = folder_iam_bindings(baseline)
    expected['roles/viewer'].remove(member)
    if not expected['roles/viewer']:
        del expected['roles/viewer']
    expected.setdefault('roles/monitoring.viewer', set()).add(member)
    original_audit = folder_iam_audit_configs(baseline)
    action = {
        'add-bindings': [{'role': 'roles/monitoring.viewer', 'members': [member]}],
        'remove-bindings': [{'role': 'roles/viewer', 'members': [member]}],
    }
    # Repeat the same remediation: it must not duplicate or restore members.
    for suffix in ('first', 'repeat'):
        folder_iam_run(test, factory, folder, action, suffix)
        updated = folder_iam_read(test, client, folder['name'],
                                  lambda p: folder_iam_bindings(p) == expected)
        assert folder_iam_audit_configs(updated) == original_audit

    folder_iam_run(test, factory, folder, {
        'remove-bindings': [
            {'role': 'roles/monitoring.viewer', 'members': [member]},
        ],
    }, 'remove-added')
    expected['roles/monitoring.viewer'].remove(member)
    if not expected['roles/monitoring.viewer']:
        del expected['roles/monitoring.viewer']
    updated = folder_iam_read(test, client, folder['name'],
                              lambda p: folder_iam_bindings(p) == expected)
    assert folder_iam_audit_configs(updated) == original_audit


@terraform('gcp_folder_iam_audit')
def test_folder_set_iam_policy_audit_exemptions(test, gcp_folder_iam_audit):
    folder, member, factory, client, baseline = folder_iam_setup(
        test, gcp_folder_iam_audit, 'folder-set-iam-policy-audit-exemptions')
    original_bindings = baseline.get('bindings', [])
    expected = {key: set() for key in folder_iam_audit_configs(baseline)}
    action = {'remove-audit-configs': [{
        'service': '*',
        'audit-log-configs': [
            {'log-type': log_type, 'exempted-members': '*'}
            for log_type in ('ADMIN_READ', 'DATA_READ', 'DATA_WRITE')
        ],
    }]}
    for suffix in ('audit-first', 'audit-repeat'):
        folder_iam_run(test, factory, folder, action, suffix)
        updated = folder_iam_read(test, client, folder['name'],
                                  lambda p: folder_iam_audit_configs(p) == expected)
        # Compare complete bindings so unrelated metadata is not silently lost.
        assert updated.get('bindings', []) == original_bindings
        assert ('allServices', 'DATA_WRITE') in folder_iam_audit_configs(updated)
        assert ('storage.googleapis.com', 'DATA_READ') in folder_iam_audit_configs(updated)

# END folder IAM integration regressions


# Folder IAM request-body regression coverage


@pytest.mark.parametrize('audit_only', [False, True])
def test_folder_set_iam_policy_request_body(test, audit_only):
    member = 'user:test-user@example.com'
    baseline = {
        'etag': 'test-policy-etag',
        'version': 3,
        'bindings': [
            {'role': 'roles/viewer', 'members': [member]},
            {
                'role': 'roles/logging.viewer',
                'members': ['user:retained@example.com'],
                'condition': {
                    'title': 'retained-condition',
                    'expression': 'request.time < timestamp("2030-01-01T00:00:00Z")',
                },
            },
        ],
        'auditConfigs': [{
            'service': 'allServices',
            'auditLogConfigs': [{'logType': 'DATA_WRITE', 'exemptedMembers': [member]}],
        }],
    }
    if audit_only:
        data = {'remove-audit-configs': [{
            'service': '*',
            'audit-log-configs': [{'log-type': 'DATA_WRITE', 'exempted-members': '*'}],
        }]}
    else:
        data = {
            'add-bindings': [{'role': 'roles/monitoring.viewer', 'members': [member]}],
            'remove-bindings': [{'role': 'roles/viewer', 'members': [member]}],
        }
    policy = test.load_policy({
        'name': 'folder-iam-request-body',
        'resource': 'gcp.folder',
        'query': [{'parent': 'folders/111111111111'}],
        'actions': [dict({'type': 'set-iam-policy'}, **data)],
    }, validate=True)
    action = policy.resource_manager.actions[0]
    resource = {'name': 'folders/222222222222'}
    model = policy.resource_manager.resource_type
    with mock.patch.object(action, '_get_existing_policy', return_value=baseline) as read:
        params = action.get_resource_params(model, resource)
    read.assert_called_once_with(model, resource)
    assert params['resource'] == resource['name']
    sent = params['body']['policy']
    assert sent['etag'] == baseline['etag']
    assert sent['version'] == baseline['version']
    if audit_only:
        assert params['body']['updateMask'] == 'etag,auditConfigs'
        assert 'bindings' not in sent
        assert sent['auditConfigs'] == [{
            'service': 'allServices',
            'auditLogConfigs': [{'logType': 'DATA_WRITE'}],
        }]
    else:
        assert 'updateMask' not in params['body']
        assert sent['auditConfigs'] == baseline['auditConfigs']
        assert folder_iam_bindings(sent) == {
            'roles/logging.viewer': {'user:retained@example.com'},
            'roles/monitoring.viewer': {member},
        }
        retained = next(b for b in sent['bindings'] if b['role'] == 'roles/logging.viewer')
        assert retained['condition'] == baseline['bindings'][1]['condition']
