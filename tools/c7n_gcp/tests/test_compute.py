# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

import functools
import re
import time
from unittest import mock

from c7n_gcp.resources.compute import InstanceSetIpForwarding, Snapshot
from gcp_common import BaseTest, audit_event_recorder, event_data
from googleapiclient.errors import HttpError
from c7n_gcp.client import Session, get_default_project
from c7n.utils import local_session
from pytest_terraform import terraform


class InstanceTest(BaseTest):

    def test_instance_query(self):
        factory = self.replay_flight_data('instance-query', project_id="cloud-custodian")
        p = self.load_policy(
            {'name': 'all-instances',
             'resource': 'gcp.instance'},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 4)
        self.assertEqual(
            p.resource_manager.get_urns(resources),
            [
                'gcp:compute:us-east1-b:cloud-custodian:instance/custodian-dev',
                'gcp:compute:us-central1-b:cloud-custodian:instance/c7n-jenkins',
                'gcp:compute:us-central1-b:cloud-custodian:instance/drone',
                'gcp:compute:us-east1-d:cloud-custodian:instance/custodian',
            ],
        )

    def test_instance_get(self):
        factory = self.replay_flight_data('instance-get')
        p = self.load_policy(
            {'name': 'one-instance',
             'resource': 'gcp.instance'},
            session_factory=factory)
        instance = p.resource_manager.get_resource(
            {"instance_id": "2966820606951926687",
             "project_id": "cloud-custodian",
             "resourceName": "projects/cloud-custodian/zones/us-central1-b/instances/c7n-jenkins",
             "zone": "us-central1-b"})
        self.assertEqual(instance['status'], 'RUNNING')

    def test_stop_instance(self):
        project_id = self.project_id
        factory = self.replay_flight_data('instance-stop', project_id=project_id)
        p = self.load_policy(
            {'name': 'istop',
             'resource': 'gcp.instance',
             'filters': [{'name': 'instance-1'}, {'status': 'RUNNING'}],
             'actions': ['stop']},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

        client = p.resource_manager.get_client()
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = instance-1',
                     'zone': resources[0]['zone'].rsplit('/', 1)[-1]})
        self.assertEqual(result['items'][0]['status'], 'STOPPING')

    def test_start_instance(self):
        project_id = self.project_id
        factory = self.replay_flight_data('instance-start', project_id=project_id)
        p = self.load_policy(
            {'name': 'istart',
             'resource': 'gcp.instance',
             'filters': [{'tag:env': 'dev'}, {'status': 'TERMINATED'}],
             'actions': ['start']},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

        if self.recording:
            time.sleep(3)

        client = p.resource_manager.get_client()
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'labels.env=dev',
                     'zone': resources[0]['zone'].rsplit('/', 1)[-1]})
        self.assertEqual(result['items'][0]['status'], 'PROVISIONING')

    def test_delete_instance(self):
        project_id = self.project_id
        factory = self.replay_flight_data('instance-terminate', project_id=project_id)
        p = self.load_policy(
            {'name': 'iterm',
             'resource': 'gcp.instance',
             'filters': [{'name': 'instance-1'}],
             'actions': ['delete']},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        if self.recording:
            time.sleep(1)
        client = p.resource_manager.get_client()
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = instance-1',
                     'zone': resources[0]['zone'].rsplit('/', 1)[-1]})
        self.assertEqual(result['items'][0]['status'], 'STOPPING')

    def test_label_instance(self):
        project_id = self.project_id
        factory = self.replay_flight_data('instance-label', project_id=project_id)
        p = self.load_policy(
            {'name': 'ilabel',
             'resource': 'gcp.instance',
             'filters': [{'name': 'test-ingwar'}],
             'actions': [{'type': 'set-labels',
                          'labels': {'test_label': 'test_value'}}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        if self.recording:
            time.sleep(1)
        client = p.resource_manager.get_client()
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = test-ingwar',
                     'zone': resources[0]['zone'].rsplit('/', 1)[-1]})
        self.assertEqual(result['items'][0]['labels']['test_label'], 'test_value')

    def test_mark_for_op_instance(self):
        project_id = self.project_id
        factory = self.replay_flight_data('instance-label', project_id=project_id)
        p = self.load_policy(
            {'name': 'ilabel',
             'resource': 'gcp.instance',
             'filters': [{'type': 'marked-for-op',
                          'op': 'stop'}],
             'actions': [{'type': 'mark-for-op',
                          'op': 'start'}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        if self.recording:
            time.sleep(1)
        client = p.resource_manager.get_client()
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = test-ingwar',
                     'zone': resources[0]['zone'].rsplit('/', 1)[-1]})
        self.assertTrue(result['items'][0]['labels']['custodian_status']
                        .startswith("resource_policy-start"))

    def test_detach_disks_from_instance(self):
        project_id = self.project_id
        factory = self.replay_flight_data('instance-detach-disks', project_id=project_id)
        p = self.load_policy(
            {'name': 'idetach',
             'resource': 'gcp.instance',
             'filters': [{'name': 'test-ingwar'}],
             'actions': [{'type': 'detach-disks'}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        if self.recording:
            time.sleep(5)
        client = p.resource_manager.get_client()
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = test-ingwar',
                     'zone': resources[0]['zone'].rsplit('/', 1)[-1]})
        self.assertIsNone(result['items'][0].get("disks"))

    def test_create_machine_instance_from_instance(self):
        project_id = self.project_id
        factory = self.replay_flight_data('instance-create-machine-instance', project_id=project_id)
        p = self.load_policy(
            {'name': 'icmachineinstance',
             'resource': 'gcp.instance',
             'filters': [{'name': 'test-ingwar'}],
             'actions': [{'type': 'create-machine-image'}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_filter_effective_firewall(self):
        project_id = self.project_id
        factory = self.replay_flight_data('instance-effective-firewall', project_id=project_id)
        p = self.load_policy(
            {'name': 'test-instance-effective-firewall',
             'resource': 'gcp.instance',
             'filters': [
                 {'type': 'effective-firewall',
                 'key': 'firewalls[*].name',
                 'value': 'default-allow-ssh',
                 'op': 'in',
                 'value_type': 'swap'}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_image_filter_iam_query(self):
        project_id = self.project_id
        factory = self.replay_flight_data('image-filter-iam', project_id=project_id)
        p = self.load_policy({
            'name': 'image-filter-iam',
            'resource': 'gcp.image',
            'filters': [{
                'type': 'iam-policy',
                'doc': {'key': 'bindings[*].members[]',
                        'op': 'intersect',
                        'value': ['allUsers', 'allAuthenticatedUsers']}
            }]
        }, session_factory=factory)
        resources = p.run()

        self.assertEqual(1, len(resources))
        self.assertEqual('image-1', resources[0]['name'])


@terraform('gcp_instance')
def test_instance_pause_resume(test, gcp_instance):
    project_id = test.project_id
    factory = test.replay_flight_data('instance-pause-resume', project_id=project_id)
    policy = test.load_policy({
        'name': 'gcp-instance',
        'resource': 'gcp.instance',
        'filters': [{'name': gcp_instance['google_compute_instance.default.name']}],
        'actions': ['suspend']
    }, session_factory=factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['status'] == 'RUNNING'

    if test.recording:
        time.sleep(60)

    instance = policy.resource_manager.get_resource({
        "project_id": gcp_instance["google_compute_instance.default.project"],
        "resourceName": gcp_instance["google_compute_instance.default.id"],
        "zone": gcp_instance["google_compute_instance.default.zone"],
    })
    assert instance['status'] == 'SUSPENDED'

    policy = test.load_policy({
        'name': 'gcp-instance',
        'resource': 'gcp.instance',
        'filters': [{'name': gcp_instance['google_compute_instance.default.name']}],
        'actions': ['resume']
    }, session_factory=factory)
    resources = policy.run()
    assert len(resources) == 1

    if test.recording:
        time.sleep(60)

    instance = policy.resource_manager.get_resource({
        "project_id": gcp_instance["google_compute_instance.default.project"],
        "resourceName": gcp_instance["google_compute_instance.default.id"],
        "zone": gcp_instance["google_compute_instance.default.zone"],
    })
    assert instance['status'] == 'RUNNING'


def test_instance_refresh(test):
    factory = test.replay_flight_data('instance-refresh', project_id='cloud-custodian')
    p = test.load_policy(
        {'name': 'all-instances', 'resource': 'gcp.instance'},
        session_factory=factory
    )
    client = p.resource_manager.get_client()
    resource = p.resource_manager.resource_type.refresh(
        client,
        {'selfLink': "https://www.googleapis.com/compute/v1/projects/stacklet-kapilt/zones/us-central1-a/instances/instance-1"}
    )
    assert resource['labels'] == {'env': 'dev'}
    assert resource['labelFingerprint'] == "GHZ1Un204L0="


@terraform('gcp_instance_set_can_ip_forward')
def test_instance_set_can_ip_forward(test, gcp_instance_set_can_ip_forward):
    project_id = gcp_instance_set_can_ip_forward['google_compute_instance.default.project']
    factory = test.replay_flight_data(
        'instance-set-can-ip-forward', project_id=project_id)

    instance_name = gcp_instance_set_can_ip_forward['google_compute_instance.default.name']
    policy = test.load_policy(
        {
            'name': 'gcp-instance-set-ip-forwarding',
            'resource': 'gcp.instance',
            'filters': [
                {'name': instance_name},
                {
                    'type': 'value',
                    'key': 'canIpForward',
                    'op': 'eq',
                    'value': False,
                },
            ],
            'actions': [
                {
                    'type': 'set-ip-forwarding',
                    'enabled': True,
                }
            ],
        },
        session_factory=factory,
    )

    # Replay serves the recorded GET regardless of what was sent, so check
    # the update request itself.
    with mock.patch.object(
            InstanceSetIpForwarding, 'invoke_api', autospec=True,
            side_effect=InstanceSetIpForwarding.invoke_api) as invoke_api:
        resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['name'] == instance_name

    assert invoke_api.call_count == 1
    _, _, op_name, params = invoke_api.call_args.args
    assert op_name == 'update'
    assert params['body']['canIpForward'] is True
    assert params['body']['machineType'] == resources[0]['machineType']
    assert params['minimalAction'] == 'REFRESH'
    assert params['mostDisruptiveAllowedAction'] == 'REFRESH'

    # The update is an async zonal operation; poll until it is reflected.
    for _ in range(10):
        instance = policy.resource_manager.get_resource({
            'project_id': project_id,
            'resourceName': gcp_instance_set_can_ip_forward['google_compute_instance.default.id'],
            'zone': gcp_instance_set_can_ip_forward['google_compute_instance.default.zone'],
        })
        if instance['canIpForward'] or not test.recording:
            break
        time.sleep(2)
    assert instance['canIpForward'] is True
    assert instance['machineType'] == resources[0]['machineType']


class DiskTest(BaseTest):

    def test_disk_query(self):
        factory = self.replay_flight_data('disk-query', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'all-disks',
             'resource': 'gcp.disk'},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 6)

        self.assertEqual(
            p.resource_manager.get_urns(resources),
            [
                'gcp:compute:us-east1-b:cloud-custodian:disk/custodian-dev',
                'gcp:compute:us-east1-c:cloud-custodian:disk/drone-upgrade',
                'gcp:compute:us-east1-d:cloud-custodian:disk/custodian',
                'gcp:compute:us-central1-b:cloud-custodian:disk/c7n-jenkins',
                'gcp:compute:us-central1-b:cloud-custodian:disk/drone',
                'gcp:compute:us-central1-b:cloud-custodian:disk/drone-11-1'
            ],
        )

    def test_disk_snapshot(self):
        factory = self.replay_flight_data('disk-snapshot', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'all-images',
             'resource': 'gcp.disk',
             'filters': [
                 {'name': 'c7n-jenkins'}],
             'actions': ['snapshot']},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_disk_snapshot_add_date(self):
        factory = self.replay_flight_data('disk-snapshot', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'all-images',
             'resource': 'gcp.disk',
             'filters': [
                 {'name': 'c7n-jenkins'}],
             'actions': [{'type': 'snapshot', 'name_format': "{disk[name]:.50}-{now:%Y-%m-%d}"}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_disk_delete(self):
        project_id = self.project_id
        resource_name = 'c7n-jenkins'
        factory = self.replay_flight_data('disk-delete', project_id=project_id)
        policy = self.load_policy(
            {'name': 'all-images',
             'resource': 'gcp.disk',
             'filters': [
                 {'name': resource_name}],
             'actions': ['delete']},
            session_factory=factory)
        resources = policy.run()
        self.assertEqual(resources[0]['name'], resource_name)

        client = policy.resource_manager.get_client()
        zone = resources[0]['zone'].rsplit('/', 1)[-1]
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = instance-1',
                     'zone': zone})

        self.assertEqual(len(result['items']["zones/{}".format(zone)]['disks']), 0)

    def test_label_disk(self):
        project_id = self.project_id
        factory = self.replay_flight_data('disk-label', project_id=project_id)
        p = self.load_policy(
            {'name': 'disk-label',
             'resource': 'gcp.disk',
             'filters': [{'name': 'test-ingwar'}],
             'actions': [{'type': 'set-labels',
                          'labels': {'test_label': 'test_value'}}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        if self.recording:
            time.sleep(1)
        client = p.resource_manager.get_client()
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = test-ingwar',
                     'zone': resources[0]['zone'].rsplit('/', 1)[-1]})
        self.assertEqual(result['items'][0]['labels']['test_label'], 'test_value')

    def test_recommend_disk(self):
        project_id = self.project_id
        factory = self.replay_flight_data('disk-recommend', project_id=project_id)
        p = self.load_policy({
            'name': 'disk-label',
            'resource': 'gcp.disk',
            'filters': [{'type': 'recommend',
                         'id': 'google.compute.disk.IdleResourceRecommender'}]},
            session_factory=factory)
        assert p.get_permissions() == {
            'compute.disks.list',
            'recommender.computeDiskIdleResourceRecommendations.get',
            'recommender.computeDiskIdleResourceRecommendations.list'
        }
        resources = p.run()
        assert len(resources) == 2
        assert resources[0]['c7n:recommend'][0]['recommenderSubtype'] == 'SNAPSHOT_AND_DELETE_DISK'

    def test_recommend_disk_none_operations(self):
        """Recommendations missing operationGroups should be skipped, not raise TypeError."""
        project_id = 'cloud-custodian'
        factory = self.replay_flight_data('disk-recommend', project_id=project_id)
        p = self.load_policy({
            'name': 'disk-recommend-none',
            'resource': 'gcp.disk',
            'filters': [{'type': 'recommend',
                         'id': 'google.compute.disk.IdleResourceRecommender'}]},
            session_factory=factory)
        rec_filter = p.resource_manager.filters[0]
        rec_filter.rec_info = {'id': 'google.compute.disk.IdleResourceRecommender'}

        # A recommendation with no content/operationGroups causes the JMESPath
        # query to return None.  Before the fix this raised TypeError.
        recommends_with_none = [
            {"name": "empty-rec", "stateInfo": {"state": "ACTIVE"}},
        ]
        resources = [
            {"name": "disk-1", "selfLink": "https://example.com/disk-1"},
        ]
        result = rec_filter.match_resources(recommends_with_none, resources)
        assert result == []

    def test_recommend_disk_several_recommendations(self):
        """A resource several recommendations name is returned once, with all of them."""
        factory = self.replay_flight_data('disk-recommend', project_id='cloud-custodian')
        p = self.load_policy({
            'name': 'disk-recommend-several',
            'resource': 'gcp.disk',
            'filters': [{'type': 'recommend',
                         'id': 'google.compute.disk.IdleResourceRecommender'}]},
            session_factory=factory)
        rec_filter = p.resource_manager.filters[0]
        link = "https://www.googleapis.com/compute/v1/projects/p/zones/z/disks/disk-1"
        rid = "//compute.googleapis.com/projects/p/zones/z/disks/disk-1"
        recommends = [
            {"name": name,
             "content": {"operationGroups": [{"operations": [{"resource": rid}]}]}}
            for name in ("rec-1", "rec-2")
        ]
        resources = [{"name": "disk-1", "selfLink": link}]
        result = rec_filter.match_resources(recommends, resources)
        assert len(result) == 1
        assert [rec["name"] for rec in result[0]["c7n:recommend"]] == ["rec-1", "rec-2"]

    def test_disk_snapshots_filter(self):
        factory = self.replay_flight_data('disk-snapshots-filter', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'disks-with-snapshots',
             'resource': 'gcp.disk',
             'filters': [
                 {'type': 'snapshots',
                  'count': 1,
                  'count_op': 'gte'}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 2)
        names = {r['name'] for r in resources}
        self.assertEqual(names, {'c7n-jenkins', 'drone'})

    def test_disk_snapshots_filter_attrs(self):
        factory = self.replay_flight_data('disk-snapshots-filter', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'disks-with-ready-snapshots',
             'resource': 'gcp.disk',
             'filters': [
                 {'type': 'snapshots',
                  'attrs': [
                      {'type': 'value',
                       'key': 'status',
                       'value': 'READY'}]}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 2)
        for r in resources:
            self.assertIn('c7n:Snapshots', r)

    def test_disk_no_snapshots_filter(self):
        factory = self.replay_flight_data('disk-snapshots-filter', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'disks-without-snapshots',
             'resource': 'gcp.disk',
             'filters': [
                 {'type': 'snapshots',
                  'count': 0,
                  'count_op': 'eq'}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['name'], 'custodian-dev')

    def test_label_regional_disk(self):
        project_id = self.project_id
        factory = self.replay_flight_data('disk-regional-label', project_id=project_id)
        p = self.load_policy(
            {'name': 'disk-label',
             'resource': 'gcp.disk',
             'filters': [{'name': 'c7n-regional-jenkins'}],
             'actions': [{'type': 'set-labels',
                          'labels': {'test_label': 'test_value'}}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        session = local_session(p.resource_manager.session_factory)
        client = session.client('compute', 'v1', 'regionDisks')
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = c7n-regional-jenkins',
                     'region': resources[0]['region'].rsplit('/', 1)[-1]})
        self.assertEqual(result['items'][0]['labels']['test_label'], 'test_value')

    def test_regional_disk_snapshot(self):
        factory = self.replay_flight_data('disk-regional-snapshot', project_id=self.project_id)
        p = self.load_policy(
            {'name': 'regional-disk-snapshot',
             'resource': 'gcp.disk',
             'filters': [
                 {'name': 'c7n-regional-jenkins'}],
             'actions': ['snapshot']},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

    def test_regional_disk_delete(self):
        project_id = self.project_id
        resource_name = 'c7n-regional-jenkins'
        factory = self.replay_flight_data('disk-regional-delete', project_id=project_id)
        policy = self.load_policy(
            {'name': 'regional-disk-delete',
             'resource': 'gcp.disk',
             'filters': [
                 {'name': resource_name}],
             'actions': ['delete']},
            session_factory=factory)
        resources = policy.run()
        self.assertEqual(resources[0]['name'], resource_name)

        if self.recording:
            time.sleep(10)
        session = local_session(policy.resource_manager.session_factory)
        client = session.client('compute', 'v1', 'regionDisks')
        region = resources[0]['region'].rsplit('/', 1)[-1]
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = {}'.format(resource_name),
                     'region': region})
        self.assertEqual(len(result.get('items', [])), 0)


@terraform('disk_audit')
def test_disk_audit_mode(test, disk_audit):
    """gcp-audit resolution of zonal and regional disks, on create and update.

    Zonal disk events identify the disk by a numeric ``disk_id`` label,
    regional ones carry no disk identity at all -- and a ``location`` label
    rather than ``region`` -- so resolution goes through ``resourceName``.
    """
    project_id = test.project_id
    names = {
        'zonal': disk_audit.outputs['zonal_disk_name']['value'],
        'regional': disk_audit.outputs['regional_disk_name']['value'],
        }
    scopes = {
        'zonal': ('disks', {'zone': disk_audit.outputs['zone']['value']}),
        'regional': ('regionDisks', {'region': disk_audit.outputs['region']['value']}),
        }

    # (base event file, disk scope, mutating method)
    recordings = (
        ('disk-zonal-create.json', 'zonal', 'insert'),
        ('disk-regional-create.json', 'regional', 'insert'),
        ('disk-zonal-update.json', 'zonal', 'setLabels'),
        ('disk-regional-update.json', 'regional', 'setLabels'),
        )

    # The files those recordings produce. Every entry of an operation is
    # delivered to a deployed policy as its own event, so each is exercised.
    events = (
        ('disk-zonal-create-first.json', 'zonal'),
        ('disk-zonal-create-last.json', 'zonal'),
        ('disk-regional-create-first.json', 'regional'),
        ('disk-regional-create-last.json', 'regional'),
        ('disk-zonal-update-first-last.json', 'zonal'),
        ('disk-regional-update-first-last.json', 'regional'),
        )

    policy_session_factory = test.replay_flight_data(
        'disk-audit', project_id=project_id)

    if test.recording:
        # Setup, not the behavior being replayed: mutating the disks
        # produces the update events, and the recorder polls Cloud Logging
        # for all four. A plain session keeps those responses -- which
        # include the caller's email and ip -- out of the flight data.
        setup_session_factory = functools.partial(Session, project_id=project_id)
        setup_session = setup_session_factory()
        for scope, name in names.items():
            component, loc = scopes[scope]
            client = setup_session.client('compute', 'v1', component)

            # Updating labels is always two requests:
            # 1. A get, for the labelFingerprint, to demonstrate that
            #    you are updating data that is current.
            # 2. The actual update.
            disk = client.execute_command(
                'get', {'project': project_id, 'disk': name, **loc})
            client.execute_command(
                'setLabels',
                {'project': project_id, 'resource': name, **loc,
                 'body': {'labels': {'c7n-audit': 'recorded'},
                          'labelFingerprint': disk['labelFingerprint']}})
        for event_file, scope, method in recordings:
            # Terraform created both disks before this body ran, so the
            # create queries need a window reaching back past that.
            audit_event_recorder(
                setup_session_factory,
                event_file,
                method='compute.{}.{}'.format(scopes[scope][0], method),
                resource_name=names[scope],
                start_time_skew_seconds=900,
                ).record()
        # Sessions and their http transports are cached globally, ignoring
        # the factory asked for; without this the policy below reuses
        # setup_session and records nothing. (Same reason it is built
        # directly above rather than via local_session.)
        test.cleanUp()

    policy = test.load_policy(
        {'name': 'disk-audit',
         'resource': 'gcp.disk',
         'mode': {
             'type': 'gcp-audit',
             'methods': ['v1.compute.disks.insert',
                         'v1.compute.disks.setLabels',
                         'v1.compute.regionDisks.insert',
                         'v1.compute.regionDisks.setLabels']}},
        session_factory=policy_session_factory)
    exec_mode = policy.get_execution_mode()

    for event_file, scope in events:
        [resource] = exec_mode.run(event_data(event_file), None)
        assert resource['name'] == names[scope], event_file


class SnapshotTest(BaseTest):

    def test_snapshot_query(self):
        factory = self.replay_flight_data(
            'snapshot-query', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'all-disks',
             'resource': 'gcp.snapshot'},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

        self.assertEqual(
            p.resource_manager.get_urns(resources),
            [
                'gcp:compute::cloud-custodian:snapshot/snapshot-1'
            ],
        )

    def test_snapshot_delete(self):
        factory = self.replay_flight_data(
            'snapshot-delete', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'all-disks',
             'resource': 'gcp.snapshot',
             'filters': [
                 {'name': 'snapshot-1'}],
             'actions': ['delete']},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        self.assertEqual(
            p.resource_manager.get_urns(resources),
            [
                'gcp:compute::cloud-custodian:snapshot/snapshot-1'
            ],
        )


@terraform('snapshot_labels')
def test_snapshot_labels(test, snapshot_labels):
    snapshot = snapshot_labels['google_compute_snapshot.default']
    project_id = snapshot['project']
    name = snapshot['name']
    label_fingerprint = snapshot['label_fingerprint']
    labels = snapshot['labels']

    # Confirm the starting label
    assert labels['env'] == 'default'

    # Update the label using the action
    factory = test.replay_flight_data('snapshot-labels', project_id=project_id)
    policy = test.load_policy(
        {
            'name': 'snapshot-labels',
            'resource': 'gcp.snapshot',
            'filters': [{'name': name}],
            'actions': [
                {'type': 'set-labels',
                 'labels': {'env': 'not-the-default'}}
            ],
        },
        session_factory=factory,
    )
    resources = policy.run()
    assert len(resources) == 1

    # Refresh and confirm that the label and fingerprint updated
    client = policy.resource_manager.get_client()
    resource = Snapshot.resource_type.refresh(client, resources[0])
    assert resource['labels']['env'] == 'not-the-default'
    assert resource['labelFingerprint'] != label_fingerprint


def test_image_refresh(test):
    factory = test.replay_flight_data('image-refresh', project_id='cloud-custodian')
    p = test.load_policy(
        {'name': 'all-images', 'resource': 'gcp.image'},
        session_factory=factory
    )
    client = p.resource_manager.get_client()
    resource = p.resource_manager.resource_type.refresh(
        client,
        {'selfLink': 'https://www.googleapis.com/compute/v1/projects/stacklet-kapilt/global/images/image-1-dev'}
    )
    assert resource['labels'] == {'env': 'dev'}
    assert resource['labelFingerprint'] == "GHZ1Un204L0="


class ImageTest(BaseTest):

    def test_image_query(self):
        factory = self.replay_flight_data(
            'image-query', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'all-images',
             'resource': 'gcp.image'},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

        self.assertEqual(
            p.resource_manager.get_urns(resources),
            [
                'gcp:compute::cloud-custodian:image/image-1'
            ],
        )

    def test_image_delete(self):
        factory = self.replay_flight_data(
            'image-delete', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'all-images',
             'resource': 'gcp.image',
             'filters': [
                 {'name': 'image-1'}],
             'actions': ['delete']},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)

        self.assertEqual(
            p.resource_manager.get_urns(resources),
            [
                'gcp:compute::cloud-custodian:image/image-1'
            ],
        )

    def test_recommend_image_prefix_names(self):
        # Each image matches only its own recommendation, not one for an image
        # whose name is a prefix of its own, and is returned once.
        factory = self.replay_flight_data(
            'image-recommend-prefix-names', project_id='cloud-custodian')
        p = self.load_policy(
            {'name': 'idle-images',
             'resource': 'gcp.image',
             'filters': [{'type': 'recommend',
                          'id': 'google.compute.image.IdleResourceRecommender'}]},
            session_factory=factory)
        resources = p.run()
        assert sorted(r['name'] for r in resources) == [
            'app-image', 'app-image-arm', 'base-image']
        for r in resources:
            assert [rec['content']['overview']['resourceName']
                    for rec in r['c7n:recommend']] == [r['name']]

    def test_label_image(self):
        project_id = self.project_id
        image_name = 'image-1'
        factory = self.replay_flight_data(
            'image-set-label', project_id)
        p = self.load_policy(
            {'name': 'label-image',
            'resource': 'gcp.image',
            'filters': [
                {'name': image_name}],
            'actions': [{'type': 'set-labels',
                        'labels': {'test_label': 'test_value'}}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        client = p.resource_manager.get_client()
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = image-1'})
        self.assertEqual(result['items'][0]['labels']['test_label'], 'test_value')

    def test_unlabel_image(self):
        project_id = self.project_id
        image_name = 'image-1'
        factory = self.replay_flight_data(
            'image-remove-label', project_id)
        p = self.load_policy(
            {'name': 'label-image',
            'resource': 'gcp.image',
            'filters': [
                {'name': image_name}],
            'actions': [{'type': 'set-labels',
                        'remove': ['test_label']}]},
            session_factory=factory)
        resources = p.run()
        self.assertEqual(len(resources), 1)
        client = p.resource_manager.get_client()
        result = client.execute_query(
            'list', {'project': project_id,
                     'filter': 'name = image-1'})
        self.assertEqual(result['items'][0]['labels'].get('test_label'), None)


class InstanceTemplateTest(BaseTest):
    def test_instance_template_query(self):
        project_id = self.project_id
        resource_name = 'custodian-instance-template'
        session_factory = self.replay_flight_data(
            'instance-template-query', project_id=project_id)

        policy = self.load_policy(
            {'name': 'gcp-instance-template-dryrun',
             'resource': 'gcp.instance-template'},
            session_factory=session_factory)
        resources = policy.run()

        self.assertEqual(resources[0]['name'], resource_name)
        self.assertEqual(
            policy.resource_manager.get_urns(resources),
            [
                f'gcp:compute::{project_id}:instance-template/custodian-instance-template'
            ],
        )

    def test_instance_template_get(self):
        resource_name = 'custodian-instance-template'
        session_factory = self.replay_flight_data(
            'instance-template-get')

        policy = self.load_policy(
            {'name': 'gcp-instance-template-audit',
             'resource': 'gcp.instance-template',
             'mode': {
                 'type': 'gcp-audit',
                 'methods': ['beta.compute.instanceTemplates.insert']
             }},
            session_factory=session_factory)

        exec_mode = policy.get_execution_mode()
        event = event_data('instance-template-create.json')
        resources = exec_mode.run(event, None)
        self.assertEqual(resources[0]['name'], resource_name)
        self.assertEqual(
            policy.resource_manager.get_urns(resources),
            [
                'gcp:compute::cloud-custodian:instance-template/custodian-instance-template'
            ],
        )

    def test_instance_template_delete(self):
        project_id = self.project_id
        resource_name = 'instance-template-to-delete'
        resource_full_name = 'projects/%s/global/instanceTemplates/%s' % (project_id, resource_name)
        session_factory = self.replay_flight_data(
            'instance-template-delete', project_id=project_id)

        policy = self.load_policy(
            {'name': 'gcp-instance-template-delete',
             'resource': 'gcp.instance-template',
             'filters': [{
                 'type': 'value',
                 'key': 'name',
                 'value': resource_name
             }],
             'actions': [{'type': 'delete'}]},
            session_factory=session_factory)

        resources = policy.run()
        self.assertEqual(resources[0]['name'], resource_name)

        if self.recording:
            time.sleep(1)

        client = policy.resource_manager.get_client()
        try:
            result = client.execute_query(
                'get', {'project': project_id,
                        'instanceTemplate': resource_name})
            self.fail('found deleted resource: %s' % result)
        except HttpError as e:
            self.assertTrue(re.match(".*The resource '%s' was not found.*" %
                                     resource_full_name, str(e)))


class AutoscalerTest(BaseTest):
    def test_autoscaler_query(self):
        project_id = self.project_id
        resource_name = 'micro-instance-group-1-to-10'
        session_factory = self.replay_flight_data('autoscaler-query', project_id=project_id)

        policy = self.load_policy(
            {'name': 'gcp-autoscaler-dryrun',
             'resource': 'gcp.autoscaler'},
            session_factory=session_factory)
        resources = policy.run()

        self.assertEqual(resources[0]['name'], resource_name)
        self.assertEqual(
            policy.resource_manager.get_urns(resources),
            [
                # NOTE: zonal resource
                f'gcp:compute:us-central1-a:{project_id}:autoscaler/micro-instance-group-1-to-10'
            ],
        )

    def test_autoscaler_get(self):
        resource_name = 'instance-group-1'
        session_factory = self.replay_flight_data('autoscaler-get')

        policy = self.load_policy(
            {'name': 'gcp-autoscaler-audit',
             'resource': 'gcp.autoscaler',
             'mode': {
                 'type': 'gcp-audit',
                 'methods': ['v1.compute.autoscalers.insert']
             }},
            session_factory=session_factory)

        exec_mode = policy.get_execution_mode()
        event = event_data('autoscaler-insert.json')
        resources = exec_mode.run(event, None)

        self.assertEqual(resources[0]['name'], resource_name)
        self.assertEqual(
            policy.resource_manager.get_urns(resources),
            [
                # NOTE: zonal resource
                'gcp:compute:us-central1-a:cloud-custodian:autoscaler/instance-group-1'
            ],
        )

    def test_autoscaler_set(self):
        project_id = self.project_id
        factory = self.replay_flight_data('autoscaler-set', project_id=project_id)

        p = self.load_policy(
            {'name': 'gcp-autoscaler-set',
             'resource': 'gcp.autoscaler',
             'filters': [{'name': 'instance-group-2'}],
             'actions': [{'type': 'set',
                          'coolDownPeriodSec': 30,
                          'cpuUtilization': {
                              'utilizationTarget': 0.7
                          },
                          'loadBalancingUtilization': {
                              'utilizationTarget': 0.7
                          },
                          'minNumReplicas': 1,
                          'maxNumReplicas': 4
                          }]},
            session_factory=factory)

        resources = p.run()
        self.assertEqual(len(resources), 1)

        if self.recording:
            time.sleep(3)

        client = p.resource_manager.get_client()
        result = client.execute_query(
            'list', {'project': project_id,
                     'zone': 'us-central1-a',
                     'filter': 'name = instance-group-2'})

        result_policy = result['items'][0]['autoscalingPolicy']

        self.assertEqual(result_policy['coolDownPeriodSec'], 30)
        self.assertEqual(result_policy['cpuUtilization']['utilizationTarget'], 0.7)
        self.assertEqual(result_policy['loadBalancingUtilization']['utilizationTarget'], 0.7)
        self.assertEqual(result_policy['minNumReplicas'], 1)
        self.assertEqual(result_policy['maxNumReplicas'], 4)


@terraform('compute_project_common_instance_metadata_set')
def test_compute_project_set_common_instance_metadata(
        test, compute_project_common_instance_metadata_set):
    project_id = compute_project_common_instance_metadata_set[
        'google_compute_project_metadata_item.default.project']
    factory = test.replay_flight_data(
        'compute-project-set-common-instance-metadata', project_id=project_id)

    policy = test.load_policy(
        {
            'name': 'gcp-compute-project-set-common-instance-metadata',
            'resource': 'gcp.compute-project',
            'filters': [{'name': project_id}],
            'actions': [
                {
                    'type': 'set-common-instance-metadata',
                    'metadata': {'c7n-test-key': 'updated-value'},
                }
            ],
        },
        session_factory=factory,
    )

    resources = policy.run()
    assert len(resources) == 1

    if test.recording:
        time.sleep(2)

    client = policy.resource_manager.get_client()
    result = client.execute_command('get', {'project': project_id})
    items = {
        i['key']: i['value']
        for i in result.get('commonInstanceMetadata', {}).get('items', [])
    }
    assert items.get('c7n-test-key') == 'updated-value'


@terraform('compute_project_common_instance_metadata_remove')
def test_compute_project_remove_common_instance_metadata(
        test, compute_project_common_instance_metadata_remove):
    project_id = compute_project_common_instance_metadata_remove[
        'google_compute_project_metadata_item.default.project']
    factory = test.replay_flight_data(
        'compute-project-remove-common-instance-metadata', project_id=project_id)
    policy = test.load_policy(
        {
            'name': 'gcp-compute-project-remove-common-instance-metadata',
            'resource': 'gcp.compute-project',
            'filters': [{'name': project_id}],
            'actions': [
                {
                    'type': 'set-common-instance-metadata',
                    'remove': ['c7n-test-key'],
                }
            ],
        },
        session_factory=factory,
    )

    resources = policy.run()
    assert len(resources) == 1

    if test.recording:
        time.sleep(2)

    client = policy.resource_manager.get_client()
    result = client.execute_command('get', {'project': project_id})
    items = {
        i['key']: i['value']
        for i in result.get('commonInstanceMetadata', {}).get('items', [])
    }
    assert 'c7n-test-key' not in items


@terraform('gcp_instance_metadata_set')
def test_instance_set_metadata(test, gcp_instance_metadata_set):
    project_id = gcp_instance_metadata_set['google_compute_instance.default.project']
    factory = test.replay_flight_data(
        'instance-set-metadata', project_id=project_id)

    instance_name = gcp_instance_metadata_set['google_compute_instance.default.name']
    policy = test.load_policy(
        {
            'name': 'gcp-instance-set-metadata',
            'resource': 'gcp.instance',
            'filters': [{'name': instance_name}],
            'actions': [
                {
                    'type': 'set-metadata',
                    'metadata': {'c7n-test-key': 'updated-value'},
                }
            ],
        },
        session_factory=factory,
    )

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['name'] == instance_name

    if test.recording:
        time.sleep(2)

    instance = policy.resource_manager.get_resource({
        'project_id': project_id,
        'resourceName': gcp_instance_metadata_set['google_compute_instance.default.id'],
        'zone': gcp_instance_metadata_set['google_compute_instance.default.zone'],
    })
    items = {
        i['key']: i['value']
        for i in instance.get('metadata', {}).get('items', [])
    }
    assert items.get('c7n-test-key') == 'updated-value'


@terraform('gcp_instance_metadata_remove')
def test_instance_remove_metadata(test, gcp_instance_metadata_remove):
    project_id = gcp_instance_metadata_remove['google_compute_instance.default.project']
    factory = test.replay_flight_data(
        'instance-remove-metadata', project_id=project_id)

    instance_name = gcp_instance_metadata_remove['google_compute_instance.default.name']
    policy = test.load_policy(
        {
            'name': 'gcp-instance-remove-metadata',
            'resource': 'gcp.instance',
            'filters': [
                {'name': instance_name},
                {
                    'type': 'value',
                    'key': "metadata.items[?key=='c7n-test-key'].value | [0]",
                    'op': 'eq',
                    'value': 'updated-value',
                },
            ],
            'actions': [
                {
                    'type': 'set-metadata',
                    'remove': ['c7n-test-key'],
                }
            ],
        },
        session_factory=factory,
    )

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['name'] == instance_name

    if test.recording:
        time.sleep(2)

    instance = policy.resource_manager.get_resource({
        'project_id': project_id,
        'resourceName': gcp_instance_metadata_remove['google_compute_instance.default.id'],
        'zone': gcp_instance_metadata_remove['google_compute_instance.default.zone'],
    })
    items = {
        i['key']: i['value']
        for i in instance.get('metadata', {}).get('items', [])
    }
    assert 'c7n-test-key' not in items


class ProjectTest(BaseTest):

    def test_projects(self):
        project_id = self.project_id
        session_factory = self.replay_flight_data('project-query', project_id=project_id)

        policy = self.load_policy(
            {'name': 'gcp-projects',
             'resource': 'gcp.compute-project'},
            session_factory=session_factory)
        resources = policy.run()

        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['name'], project_id)

    def test_recommend_api_error_is_raised(self):
        # A Recommender API that is disabled or denied fails the policy
        # instead of matching no resources.
        factory = self.replay_flight_data(
            'project-recommend-api-disabled', project_id='cloud-custodian')
        p = self.load_policy({
            'name': 'project-recommend-api-disabled',
            'resource': 'gcp.compute-project',
            'filters': [{'type': 'recommend',
                         'id': 'google.compute.commitment.UsageCommitmentRecommender'}]},
            session_factory=factory)
        with self.assertRaises(HttpError) as cm:
            p.run()
        self.assertEqual(cm.exception.resp.status, 403)


class TestInstanceGroupManager(BaseTest):

    def test_query(self):
        project_id = self.project_id
        factory = self.replay_flight_data(
            'test_instance_group_manager_query', project_id=project_id)
        p = self.load_policy(
            {'name': 'gcp-instance-group-manager',
             'resource': 'gcp.instance-group-manager'},
            session_factory=factory)

        resources = p.run()

        self.assertEqual(1, len(resources))
        self.assertEqual('instance-group-2', resources[0]['name'])


# NOTE: Flight data for Region Commitment tests was manually modified because
# we cannot reliably test against actual commitments in the test project. Since the
# minimum is a 12 month commitment
class RegionCommitmentTest(BaseTest):

    def test_region_commitment_query(self):
        project_id = get_default_project()
        session_factory = self.replay_flight_data(
            'region-commitment-query', project_id=project_id)
        policy = self.load_policy(
            {
                'name': 'region-commitment-query',
                'resource': 'gcp.region-commitment'
            },
            session_factory=session_factory
        )

        resources = policy.run()

        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]['name'], 'c7n-test')
        urns = policy.resource_manager.get_urns(resources)
        self.assertEqual(
            urns,
            [f'gcp:compute:us-central1:{project_id}:region-commitment/c7n-test']
        )

    def test_region_commitment_get(self):
        project_id = get_default_project()
        session_factory = self.replay_flight_data(
            'region-commitment-get', project_id=project_id)
        policy = self.load_policy(
            {
                'name': 'region-commitment-get',
                'resource': 'gcp.region-commitment'
            },
            session_factory=session_factory
        )
        client = policy.resource_manager.get_client()
        resource = policy.resource_manager.resource_type.get(
            client,
            {
                'resourceName':
                    f'projects/{project_id}/regions/us-central1/commitments/c7n-test'
            }
        )

        self.assertEqual(resource['name'], 'c7n-test')
        self.assertEqual(resource['status'], 'ACTIVE')
