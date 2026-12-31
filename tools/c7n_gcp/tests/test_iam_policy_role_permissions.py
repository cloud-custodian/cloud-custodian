# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import pytest
from googleapiclient.errors import HttpError
from jsonschema import validate
from jsonschema.exceptions import ValidationError

from c7n_gcp.filters.iampolicy import (
    IamPolicyFilter,
    fetch_role_permissions,
    role_permissions_match,
)


class FakeResponse:
    def __init__(self, status):
        self.status = status
        self.reason = 'Not Found'


class FakeClient:
    def __init__(self, roles):
        self.roles = roles

    def execute_command(self, verb, args):
        assert verb == 'get'
        # BASIC omits includedPermissions, so the lookup must ask for FULL.
        assert args.get('view') == 'FULL'
        if args['name'] not in self.roles:
            raise HttpError(FakeResponse(404), b'{"error": "not found"}')
        return {'includedPermissions': self.roles[args['name']]}


class FakeSession:
    def __init__(self, clients):
        self.clients = clients
        self.requested = []

    def client(self, service, version, component):
        self.requested.append((service, version, component))
        return self.clients[component]


def test_role_permissions_match_any_of():
    granted = {'resourcemanager.projects.get', 'resourcemanager.projects.setIamPolicy'}
    assert role_permissions_match(
        granted, ['resourcemanager.projects.setIamPolicy'])
    assert not role_permissions_match(granted, ['iam.serviceAccounts.setIamPolicy'])
    assert not role_permissions_match(set(), ['resourcemanager.projects.setIamPolicy'])


def test_role_permissions_match_value_filter():
    granted = {'storage.objects.get', 'storage.objects.list'}
    assert role_permissions_match(granted, {'op': 'intersect', 'value': ['storage.objects.get']})
    assert not role_permissions_match(
        granted, {'op': 'intersect', 'value': ['storage.buckets.delete']})


def test_fetch_role_permissions_predefined():
    session = FakeSession({
        'roles': FakeClient({'roles/owner': ['resourcemanager.projects.setIamPolicy']})})
    perms = fetch_role_permissions(session, 'roles/owner')
    assert perms == {'resourcemanager.projects.setIamPolicy'}
    assert session.requested == [('iam', 'v1', 'roles')]


def test_fetch_role_permissions_custom_roles():
    session = FakeSession({
        'projects.roles': FakeClient({'projects/p1/roles/r1': ['a.b']}),
        'organizations.roles': FakeClient({'organizations/o1/roles/r2': ['c.d']}),
    })
    assert fetch_role_permissions(session, 'projects/p1/roles/r1') == {'a.b'}
    assert fetch_role_permissions(session, 'organizations/o1/roles/r2') == {'c.d'}
    assert session.requested == [
        ('iam', 'v1', 'projects.roles'), ('iam', 'v1', 'organizations.roles')]


def test_fetch_role_permissions_deleted_role():
    session = FakeSession({'roles': FakeClient({})})
    assert fetch_role_permissions(session, 'roles/gone') == set()


def test_schema_role_permissions_only():
    validate(
        {'type': 'iam-policy', 'user-role': {
            'user': 'user:a@example.com',
            'role-permissions': ['resourcemanager.projects.setIamPolicy']}},
        IamPolicyFilter.schema)


def test_schema_role_and_permissions():
    schema = IamPolicyFilter.schema
    user_role = schema['properties']['user-role']
    assert user_role['anyOf'] == [{'required': ['role']}, {'required': ['role-permissions']}]
    assert set(user_role['properties']) >= {'user', 'role', 'role-permissions'}


def test_schema_requires_role_or_permissions():
    with pytest.raises(ValidationError):
        validate(
            {'type': 'iam-policy', 'user-role': {'user': 'user:a@example.com'}},
            IamPolicyFilter.schema)


def test_filter_matches_bindings_by_role_permissions_and_caches_lookups(monkeypatch):
    from types import SimpleNamespace

    from c7n_gcp.filters import iampolicy as iampolicy_module

    granted = {
        'roles/owner': {'resourcemanager.projects.setIamPolicy'},
        'roles/viewer': {'resourcemanager.projects.get'},
    }
    policies = {
        'proj-with-owner': [
            {'role': 'roles/owner', 'members': ['serviceAccount:a@example.com']},
            {'role': 'roles/viewer', 'members': ['serviceAccount:b@example.com']},
        ],
        'proj-viewer-only': [
            {'role': 'roles/viewer', 'members': ['serviceAccount:a@example.com']},
        ],
    }
    lookups = []

    def fake_fetch(session, role):
        lookups.append(role)
        return granted.get(role, set())

    client = SimpleNamespace(
        execute_command=lambda verb, args: {'bindings': policies[args['resource']]})
    session = SimpleNamespace(client=lambda *args: client)
    monkeypatch.setattr(iampolicy_module, 'local_session', lambda factory: session)
    monkeypatch.setattr(iampolicy_module, 'fetch_role_permissions', fake_fetch)

    manager = SimpleNamespace(
        get_model=lambda: SimpleNamespace(service='cloudresourcemanager', version='v1',
                                          component='projects'),
        session_factory=None,
        resource_type=SimpleNamespace(id='name'))

    f = IamPolicyFilter(
        {'type': 'iam-policy', 'user-role': {
            'user': {'op': 'glob', 'value': 'serviceAccount:*'},
            'role-permissions': {'op': 'intersect',
                                 'value': ['resourcemanager.projects.setIamPolicy']}}},
        manager)

    resources = [{'name': 'proj-with-owner'}, {'name': 'proj-viewer-only'}]
    matched = f.process(resources)

    assert [r['name'] for r in matched] == ['proj-with-owner']
    assert matched[0]['c7n:matched-iam-bindings'] == [
        {'role': 'roles/owner', 'member': 'serviceAccount:a@example.com'}]
    # One lookup per distinct role, not per binding or per resource.
    assert sorted(lookups) == ['roles/owner', 'roles/viewer']
