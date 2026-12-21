# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
from azure.mgmt.monitor.models import AutoscaleSettingResource
from ..azure_common import BaseTest, arm_template, cassette_name
from c7n_azure.session import Session
from unittest.mock import MagicMock, patch

from c7n.exceptions import PolicyValidationError
from c7n.utils import local_session


class AppServicePlanTest(BaseTest):

    def setUp(self):
        super(AppServicePlanTest, self).setUp()
        self.session = local_session(Session)
        self.client = local_session(Session).client(
            'azure.mgmt.web.WebSiteManagementClient')
        self.update_mock_path =\
            'azure.mgmt.web.v{}.operations._app_service_plans_operations.' \
            'AppServicePlansOperations.update'\
            .format(self.client._get_api_version('app_service_plans').replace('-', '_'))

    def test_app_service_plan_schema_validate(self):
        with self.sign_out_patch():
            p = self.load_policy({
                'name': 'test-azure-appserviceplan-win',
                'resource': 'azure.appserviceplan',
                'filters': [
                    {'type': 'offhour',
                     'default_tz': "pt",
                     'offhour': 18,
                     'tag': 'schedule'},
                    {'type': 'onhour',
                     'default_tz': "pt",
                     'onhour': 18,
                     'tag': 'schedule'}],
                'actions': [
                    {'type': 'resize-plan',
                     'size': 'F1'}],
            }, validate=True)
            self.assertTrue(p)

        # size and count are missing
        with self.assertRaises(PolicyValidationError):
            self.load_policy({
                'name': 'test-azure-appserviceplan',
                'resource': 'azure.appserviceplan',
                'actions': [
                    {'type': 'resize-plan'}
                ]
            }, validate=True)

    @arm_template('appserviceplan.json')
    @cassette_name('window_plans')
    def test_resize_plan_win(self):
        with patch(self.update_mock_path) as update_mock:
            p = self.load_policy({
                'name': 'test-azure-appserviceplan-win',
                'resource': 'azure.appserviceplan',
                'filters': [
                    {'type': 'value',
                     'key': 'name',
                     'op': 'eq',
                     'value_type': 'normalize',
                     'value': 'cctest-appserviceplan-win'},
                    {'type': 'value',
                     'key': 'sku.name',
                     'op': 'eq',
                     'value': 'S1'}
                ],
                'actions': [
                    {'type': 'resize-plan',
                     'size': 'B1',
                     'count': 2}]
            }, validate=True)
            resources = p.run()
            self.assertEqual(1, len(resources))

            _, args, _ = update_mock.mock_calls[0]
            self.assertEqual('cctest-appserviceplan-win', args[1])
            self.assertEqual('B1', args[2].sku.name)
            self.assertEqual('BASIC', args[2].sku.tier)
            self.assertEqual(2, args[2].sku.capacity)

    @arm_template('appserviceplan-linux.json')
    @cassette_name('linux_plans')
    def test_resize_plan_linux(self):
        with patch(self.update_mock_path) as update_mock:
            p = self.load_policy({
                'name': 'test-azure-appserviceplan-linux',
                'resource': 'azure.appserviceplan',
                'filters': [
                    {'type': 'value',
                     'key': 'name',
                     'op': 'eq',
                     'value_type': 'normalize',
                     'value': 'cctest-appserviceplan-linux'},
                    {'type': 'value',
                     'key': 'sku.name',
                     'op': 'eq',
                     'value': 'S1'}
                ],
                'actions': [
                    {'type': 'resize-plan',
                     'size': 'B1',
                     'count': 3}]
            }, validate=True)
            resources = p.run()
            self.assertEqual(1, len(resources))

            _, args, _ = update_mock.mock_calls[0]
            self.assertEqual('cctest-appserviceplan-linux', args[1])
            self.assertEqual('B1', args[2].sku.name)
            self.assertEqual('BASIC', args[2].sku.tier)
            self.assertEqual(3, args[2].sku.capacity)

    @arm_template('appserviceplan.json')
    @cassette_name('window_plans')
    def test_resize_plan_from_resource_tag(self):
        with patch(self.update_mock_path) as update_mock:
            p = self.load_policy({
                'name': 'test-azure-appserviceplan',
                'resource': 'azure.appserviceplan',
                'filters': [
                    {'type': 'value',
                     'key': 'name',
                     'op': 'eq',
                     'value_type': 'normalize',
                     'value': 'cctest-appserviceplan-win'}],
                'actions': [
                    {'type': 'resize-plan',
                     'size': {
                         'type': 'resource',
                         'key': 'tags.sku'
                     }}],
            })
            resources = p.run()
            self.assertEqual(1, len(resources))

            _, args, _ = update_mock.mock_calls[0]
            self.assertEqual('cctest-appserviceplan-win', args[1])
            self.assertEqual('B1', args[2].sku.name)
            self.assertEqual('BASIC', args[2].sku.tier)

    @arm_template('appserviceplan.json')
    @patch('c7n_azure.resources.appserviceplan.ResizePlan.log.info')
    @cassette_name('window_plans')
    def test_resize_consumption_win(self, logger):
        p = self.load_policy({
            'name': 'test-azure-consumption-win',
            'resource': 'azure.appserviceplan',
            'filters': [
                {'type': 'value',
                 'key': 'name',
                 'op': 'eq',
                 'value_type': 'normalize',
                 'value': 'cctest-consumption-win'}
            ],
            'actions': [
                {'type': 'resize-plan',
                 'size': 'F1'}]
        }, validate=True)
        p.run()

        logger.assert_any_call(
            'Skipping cctest-consumption-win, '
            'because this App Service Plan is for Consumption Azure Functions.')

    @arm_template('appserviceplan-linux.json')
    @patch('c7n_azure.resources.appserviceplan.ResizePlan.log.info')
    @cassette_name('linux_plans')
    def test_resize_consumption_linux(self, logger):
        p = self.load_policy({
            'name': 'test-azure-appserviceplan-linux',
            'resource': 'azure.appserviceplan',
            'filters': [
                {'resourceGroup': 'test_appserviceplan-linux'},
                {'type': 'value',
                 'key': 'name',
                 'op': 'ne',
                 'value_type': 'normalize',
                 'value': 'cctest-appserviceplan-linux'}
            ],
            'actions': [
                {'type': 'resize-plan',
                 'size': 'F1'}]
        }, validate=True)
        resources = p.run()

        self.assertEqual(1, len(resources))

        logger.assert_any_call(
            'Skipping {}, because this App Service Plan is for Consumption Azure Functions.'.format(
                resources[0]['name']
            ))

    @arm_template('appserviceplan.json')
    @cassette_name('window_plans')
    def test_resize_plan_win_only_count(self):
        with patch(self.update_mock_path) as update_mock:
            p = self.load_policy({
                'name': 'test-azure-appserviceplan-win',
                'resource': 'azure.appserviceplan',
                'filters': [
                    {'type': 'value',
                     'key': 'name',
                     'op': 'eq',
                     'value_type': 'normalize',
                     'value': 'cctest-appserviceplan-win'},
                    {'type': 'value',
                     'key': 'sku.name',
                     'op': 'eq',
                     'value': 'S1'}
                ],
                'actions': [
                    {'type': 'resize-plan',
                     'count': 3}]
            }, validate=True)
            resources = p.run()
            self.assertEqual(1, len(resources))

            _, args, _ = update_mock.mock_calls[0]
            self.assertEqual('cctest-appserviceplan-win', args[1])
            self.assertEqual('S1', args[2].sku.name)
            self.assertEqual('Standard', args[2].sku.tier)
            self.assertEqual(3, args[2].sku.capacity)


class AppServicePlanWebAppsFilterTest(BaseTest):
    def test_plan_with_running_apps_below_threshold(self):
        p = self.load_policy({
            'name': 'test-app-service-plan-running-app',
            'resource': 'azure.appserviceplan',
            'filters': [{
                'type': 'webapp',
                'attrs': [{
                    'type': 'value',
                    'key': 'properties.state',
                    'value': 'Running'
                }]
            }]
        })

        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]['c7n:WebApps']), 1)
        self.assertEqual(resources[0]['c7n:ListItemMatches'][0], '"c7n:WebApps"[0]')
        self.assertEqual(resources[0]['name'], 'cctest-appserviceplan-win')
        self.assertEqual(resources[0]['c7n:WebApps'][0]['name'],
                         'example-app-service-1234fasd142')
        self.assertEqual(resources[0]['c7n:WebApps'][0]['resourceGroup'],
                         'test_appserviceplan')
        self.assertEqual(resources[0]['c7n:WebApps'][0]['location'],
                         'East US')

    def test_plan_with_running_apps_above_threshold(self):
        with patch('c7n_azure.resources.appserviceplan.AppServicePlanWebAppsFilter.FetchThreshold',
                   1):
            p = self.load_policy({
                'name': 'test-app-service-plan-running-app',
                'resource': 'azure.appserviceplan',
                'filters': [{
                    'type': 'webapp',
                    'attrs': [{
                        'type': 'value',
                        'key': 'properties.state',
                        'value': 'Running'
                    }]
                }]
            })
            resources = p.run()

        self.assertEqual(len(resources), 1)
        self.assertEqual(len(resources[0]['c7n:WebApps']), 1)
        self.assertEqual(resources[0]['c7n:ListItemMatches'][0], '"c7n:WebApps"[0]')
        self.assertEqual(resources[0]['name'], 'cctest-appserviceplan-win')
        self.assertEqual(resources[0]['c7n:WebApps'][0]['name'],
                         'example-app-service-1234fasd142')
        self.assertEqual(resources[0]['c7n:WebApps'][0]['resourceGroup'],
                         'test_appserviceplan')
        self.assertEqual(resources[0]['c7n:WebApps'][0]['location'],
                         'East US')


class AppServicePlanAutoscaleFilterTest(BaseTest):

    @staticmethod
    def _plan(name, rg='rg-test'):
        return {
            'id': (
                '/subscriptions/00000000-0000-0000-0000-000000000000'
                f'/resourceGroups/{rg}/providers/Microsoft.Web/serverfarms/{name}'
            ),
            'name': name,
            'resourceGroup': rg,
        }

    @staticmethod
    def _setting(name, target_uri, enabled=True):
        setting = AutoscaleSettingResource(
            location='eastus',
            profiles=[],
            enabled=enabled,
            target_resource_uri=target_uri,
        )
        setting.name = name
        return setting

    def _run_filter(self, filters, plans, settings):
        with self.sign_out_patch():
            p = self.load_policy({
                'name': 'test-appserviceplan-autoscale',
                'resource': 'azure.appserviceplan',
                'filters': filters,
            }, validate=True)
        client = MagicMock()
        client.autoscale_settings.list_by_subscription.return_value = settings
        with patch.object(p.resource_manager, 'get_client', return_value=client):
            return p.resource_manager.filter_resources(plans), client

    def test_schema_validation(self):
        with self.sign_out_patch():
            self.assertTrue(self.load_policy({
                'name': 'test-autoscale-valid',
                'resource': 'azure.appserviceplan',
                'filters': [
                    {'type': 'autoscale',
                     'attrs': [{'type': 'value', 'key': 'properties.enabled', 'value': True}]},
                    {'type': 'autoscale', 'count': 0, 'count_op': 'eq'},
                ],
            }, validate=True))
            with self.assertRaises(PolicyValidationError):
                self.load_policy({
                    'name': 'test-autoscale-invalid',
                    'resource': 'azure.appserviceplan',
                    'filters': [{'type': 'autoscale', 'unknown': True}],
                }, validate=True)

    def test_matches_enabled_setting_case_insensitive_and_annotates(self):
        active = self._plan('plan-active')
        disabled = self._plan('plan-disabled')
        none = self._plan('plan-none')
        settings = [
            self._setting('as-active', active['id'].upper() + '/', enabled=True),
            self._setting('as-disabled', disabled['id'], enabled=False),
            self._setting('as-orphan', None, enabled=True),
        ]
        matched, _ = self._run_filter(
            [{'type': 'autoscale',
              'attrs': [{'type': 'value', 'key': 'properties.enabled', 'value': True}]}],
            [active, disabled, none, {'name': 'no-id'}],
            settings,
        )
        self.assertEqual([r['name'] for r in matched], ['plan-active'])
        self.assertEqual(len(matched[0]['c7n:AutoscaleSettings']), 1)
        self.assertTrue(matched[0]['c7n:AutoscaleSettings'][0]['properties']['enabled'])

    def test_not_filter_excludes_only_active_autoscale(self):
        active = self._plan('plan-active')
        disabled = self._plan('plan-disabled')
        none = self._plan('plan-none')
        settings = [
            self._setting('as-active', active['id'], enabled=True),
            self._setting('as-disabled', disabled['id'], enabled=False),
        ]
        matched, _ = self._run_filter(
            [{'not': [{'type': 'autoscale',
                       'attrs': [{'type': 'value', 'key': 'properties.enabled', 'value': True}]}]}],
            [active, disabled, none],
            settings,
        )
        self.assertEqual([r['name'] for r in matched], ['plan-disabled', 'plan-none'])

    def test_count_zero_and_filter_pass_cache(self):
        active = self._plan('plan-active')
        disabled = self._plan('plan-disabled')
        none = self._plan('plan-none')
        settings = [
            self._setting('as-active', active['id'], enabled=True),
            self._setting('as-disabled', disabled['id'], enabled=False),
        ]
        matched, client = self._run_filter(
            [
                {'type': 'autoscale',
                 'attrs': [{'type': 'value', 'key': 'properties.enabled', 'value': True}],
                 'count': 0, 'count_op': 'eq'},
                {'type': 'autoscale',
                 'attrs': [{'type': 'value', 'key': 'properties.enabled', 'value': False}],
                 'count': 1, 'count_op': 'eq'},
            ],
            [active, disabled, none],
            settings,
        )
        self.assertEqual([r['name'] for r in matched], ['plan-disabled'])
        client.autoscale_settings.list_by_subscription.assert_called_once_with()

    def test_empty_resources_skips_api_call(self):
        matched, client = self._run_filter([{'type': 'autoscale'}], [], [])
        self.assertEqual(matched, [])
        client.autoscale_settings.list_by_subscription.assert_not_called()
