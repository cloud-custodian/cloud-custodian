# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

import os
import json
import pickle
import time
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
import pytest
from google.api_core.client_options import ClientOptions
from googleapiclient.errors import HttpError
from pytest_terraform import terraform
from google.auth.credentials import AnonymousCredentials
from googleapiclient import discovery

from c7n.exceptions import PolicyExecutionError, PolicyValidationError
from c7n.filters.core import FilterValidationError
from c7n_gcp.client import get_default_project
from gcp_common import BaseTest
from c7n_gcp.provider import resources
from c7n_gcp.resources.vertexai import (
    VertexAIQueryManager, VertexAITypeInfo,
    VERTEXAI_REGION_DATA_PATH, VertexAIEndpoint, VertexAIPublisherModel)


def _make_http_error(
    code: int,
    message: str,
    reason: str | None = None,
) -> HttpError:
    error = {'code': code, 'message': message}
    if reason:
        error['errors'] = [{'reason': reason}]
    return HttpError(
        Mock(status=code, reason=message),
        json.dumps({'error': error}).encode(),
        )


class VertexAIJobs:
    """Helper for creating/cleaning up ephemeral Vertex AI jobs in tests.

    Builds clients from ``test.session_factory``, which the test must set
    (typically via ``test.replay_flight_data(...)`` or
    ``test.record_flight_data(...)``) before calling create(), so that job
    creation shares the same recorded/replayed session as the rest of the
    test.

    Tracks every job created via create() and cleans them up (cancel, poll
    for a terminal state, then delete) even if the test itself fails. Pass
    ``deletable=False`` for job types whose API has no delete method (e.g.
    Tuning Jobs), which are only cancelled.
    """
    TERMINAL_STATES = {
        'JOB_STATE_SUCCEEDED', 'JOB_STATE_FAILED',
        'JOB_STATE_CANCELLED', 'JOB_STATE_EXPIRED'
    }

    def __init__(self, test, component, location='us-central1', deletable=True):
        self.test = test
        self.component = component
        self.location = location
        self.deletable = deletable
        self.created = []

    def _client(self, session):
        return session.client(
            'aiplatform', 'v1', self.component,
            client_options=ClientOptions(
                api_endpoint=f'https://{self.location}-aiplatform.googleapis.com'))

    def create(self, job_spec):
        session = self.test.session_factory()
        project = session.get_default_project()
        client = self._client(session)
        result = client.execute_command(
            'create',
            {'parent': f'projects/{project}/locations/{self.location}', 'body': job_spec})
        self.created.append((client, result['name']))
        return result

    def poll_terminal_state(self, client, name, attempts=6):
        """Poll a job until it reaches a terminal state.

        Returns the last fetched job, or None if the job no longer exists
        (a 404 while polling, e.g. it was already deleted).
        """
        return self.poll_state(client, name, self.TERMINAL_STATES, attempts)

    def poll_state(self, client, name, states, attempts=6):
        """Poll a job until its state is one of ``states``.

        Returns the last fetched job, or None if the job no longer exists.
        """
        return self.poll(client, name, lambda job: job.get('state') in states, attempts)

    def poll(self, client, name, predicate, attempts=6, description=None):
        """Poll a job until ``predicate(job)`` is true.

        Prints progress when a ``description`` of the awaited condition is
        given. Returns the last fetched job, or None if the job no longer
        exists.
        """
        if description:
            print(f'\nWaiting for {name} {description}...')
        job = None
        for attempt in range(1, attempts + 1):
            try:
                job = client.execute_query('get', {'name': name})
            except HttpError:
                return None
            if predicate(job):
                if description:
                    print(f'  Check {attempt}/{attempts}: {job.get("state")}, done')
                return job
            if description:
                print(f'  Check {attempt}/{attempts}: {job.get("state")}, '
                      f'retrying in 10 seconds...')
            if self.test.recording:
                time.sleep(10)
        return job

    def cleanup(self):
        for client, name in self.created:
            try:
                client.execute_command('cancel', {'name': name})
            except HttpError:
                pass

            if not self.deletable:
                continue

            # Cancellation is asynchronous, poll for a terminal state before
            # attempting delete, otherwise delete fails with FAILED_PRECONDITION.
            # The job may also already be gone if the test itself deleted it
            # via a c7n action, in which case there's nothing left to clean up.
            job = self.poll_terminal_state(client, name)
            if job is None:
                continue
            if job.get('state') not in self.TERMINAL_STATES:
                print(f'Warning: {name} did not reach a terminal state, '
                      f'skipping delete cleanup')
                continue

            try:
                client.execute_command('delete', {'name': name})
            except HttpError as e:
                print(f'Warning: failed to delete {name} during cleanup: {e}')


class VertexAIModels:
    """Helper for creating/cleaning up ephemeral Vertex AI models in tests.

    Vertex AI Models, unlike datasets/endpoints, have no Terraform resource,
    so tests upload a minimal Model directly through the API (mirroring
    VertexAIJobs above). Upload is a long-running operation; create() polls
    it to completion and returns the resulting Model.
    """

    def __init__(self, test):
        self.test = test
        self.created = []

    def _client(self, session, location, component='projects.locations.models'):
        return session.client(
            'aiplatform', 'v1', component,
            client_options=ClientOptions(
                api_endpoint=f'https://{location}-aiplatform.googleapis.com'))

    def create(self, location, display_name, labels=None):
        session = self.test.session_factory()
        project = session.get_default_project()
        client = self._client(session, location)
        operation = client.execute_command(
            'upload',
            {'parent': f'projects/{project}/locations/{location}',
             'body': {'model': {'displayName': display_name, 'labels': labels or {}}}})

        # The upload operation's name is already scoped under the model it
        # will produce (.../models/{id}/operations/{opid}), so the model can
        # be tracked for cleanup immediately -- before polling, which may
        # fail or time out -- rather than waiting for operation['response'].
        model_name = operation['name'].rsplit('/operations/', 1)[0]
        self.created.append((client, model_name))

        ops_client = self._client(session, location, 'projects.locations.models.operations')
        for _ in range(30):
            if operation.get('done'):
                break
            if self.test.recording:
                time.sleep(5)
            operation = ops_client.execute_query('get', {'name': operation['name']})

        return client.execute_query('get', {'name': model_name})

    def cleanup(self):
        for client, name in self.created:
            try:
                client.execute_command('delete', {'name': name})
            except HttpError:
                pass


class VertexAIEvaluationRuns:
    """Helper for creating/cleaning up ephemeral Vertex AI evaluation runs.

    Uses the computation-based EXACT_MATCH metric with a pre-supplied
    prediction/reference pair, so the run completes by pure computation --
    no model inference -- making it fast, free, and deterministic.
    """

    TERMINAL_STATES = {'SUCCEEDED', 'FAILED', 'CANCELLED'}

    def __init__(self, test):
        self.test = test
        self.created = []

    def _client(self, session, location, component):
        return session.client(
            'aiplatform', 'v1', component,
            client_options=ClientOptions(
                api_endpoint=f'https://{location}-aiplatform.googleapis.com'))

    def create(self, location, display_name, prediction='4', reference='4', fail=False):
        """Create an evaluation item, its evaluation set, and a run over it.

        By default the item has a matching prediction/reference, and the run
        succeeds. Pass `fail=True` to omit the candidate response, which
        produces a deterministic FAILED run (no metric score to aggregate).
        """
        session = self.test.session_factory()
        project = session.get_default_project()
        parent = f'projects/{project}/locations/{location}'

        evaluation_request = {
            'prompt': {'text': 'What is 2+2?'},
            'goldenResponse': {'text': reference},
            }
        if not fail:
            evaluation_request['candidateResponses'] = [
                {'candidate': 'model-under-test', 'text': prediction}]

        # Create an evaluation item:
        items_client = self._client(session, location, 'projects.locations.evaluationItems')
        item = items_client.execute_command(
            'create',
            {'parent': parent,
             'body': {
                 'displayName': f'{display_name}-item',
                 'evaluationItemType': 'REQUEST',
                 'evaluationRequest': evaluation_request,
                 }})
        self.created.append((items_client, item['name']))

        # Create its evaluation set:
        sets_client = self._client(session, location, 'projects.locations.evaluationSets')
        eval_set = sets_client.execute_command(
            'create',
            {'parent': parent,
             'body': {'displayName': f'{display_name}-set', 'evaluationItems': [item['name']]}})
        self.created.append((sets_client, eval_set['name']))

        # Create a run over it
        runs_client = self._client(session, location, 'projects.locations.evaluationRuns')
        run = runs_client.execute_command(
            'create',
            {'parent': parent,
             'body': {
                 'displayName': display_name,
                 'dataSource': {'evaluationSet': eval_set['name']},
                 'evaluationConfig': {
                     'metrics': [{'metric': 'exact_match',
                                  'computationBasedMetricSpec': {'type': 'EXACT_MATCH'}}]},
                 }})
        self.created.append((runs_client, run['name']))

        for _ in range(6):
            if run['state'] in self.TERMINAL_STATES:
                break
            if self.test.recording:
                time.sleep(5)
            run = runs_client.execute_query('get', {'name': run['name']})

        # Track the run's auto-created results set for cleanup, if any.
        results_set = run.get('evaluationResults', {}).get('evaluationSet')
        if results_set:
            self.created.append((sets_client, results_set))

        return run

    def cleanup(self):
        for client, name in reversed(self.created):
            try:
                client.execute_command('delete', {'name': name})
            except HttpError as e:
                print(f'Warning: failed to delete {name} during cleanup: {e}')


class VertexAIMetadataStoreArtifacts:
    """Helper for creating/cleaning up ephemeral Metadata Store artifacts.

    The Metadata Store itself is created via Terraform (no Terraform
    resource exists for artifacts), so artifacts are created directly
    through the API, mirroring VertexAIModels above.
    """

    def __init__(self, test, location='us-central1'):
        self.test = test
        self.location = location
        self.created = []

    def _client(self):
        session = self.test.session_factory()
        return session.client(
            'aiplatform', 'v1', 'projects.locations.metadataStores.artifacts',
            client_options=ClientOptions(
                api_endpoint=f'https://{self.location}-aiplatform.googleapis.com'))

    def create(self, store_name, artifact_id, display_name, labels=None):
        """Create an artifact under store_name.

        artifact_id is explicit rather than a service-generated UUID so
        recorded flight-data filenames stay well under Windows' MAX_PATH.
        """
        client = self._client()
        artifact = client.execute_command(
            'create',
            {'parent': store_name,
             'artifactId': artifact_id,
             'body': {
                 'displayName': display_name,
                 'schemaTitle': 'system.Artifact',
                 'labels': labels or {},
                 }})
        self.created.append((client, artifact['name']))
        return artifact

    def cleanup(self):
        for client, name in self.created:
            try:
                client.execute_command('delete', {'name': name})
            except HttpError:
                pass


def get_test_model_id(project_id, location):
    """Get full model resource name for testing.

    Uses the model ID from environment variable and constructs the full
    resource path for the specified location.

    Args:
        project_id: GCP project ID
        location: GCP location (e.g., 'us-central1')

    Returns:
        Full model resource path

    Raises:
        RuntimeError: If the required environment variable is not set
    """
    ENV_VARS = {
        'us-central1': 'GCP_VERTEX_AI_TEST_MODEL_ID_CENTRAL',
        'us-east1': 'GCP_VERTEX_AI_TEST_MODEL_ID_EAST'
    }

    env_var = ENV_VARS[location]
    if env_var not in os.environ:
        raise RuntimeError(
            f'Environment variable {env_var} is required for testing.\n'
            f'Set it to a valid model ID:\n'
            f'  export {env_var}="<ID>"'
        )

    model_id = os.environ[env_var]
    full_path = f'projects/{project_id}/locations/{location}/models/{model_id}'
    return full_path


def poll_for_state(
    policy,
    expected_states,
    test,
    max_attempts=6,
    wait_seconds=10,
    description='state change'
):
    """Poll a policy until resources reach expected state(s).

    Args:
        policy: Cloud Custodian policy to run
        expected_states: List of acceptable states (e.g., ['JOB_STATE_RUNNING'])
        test: Test fixture with recording attribute
        max_attempts: Maximum number of polling attempts
        wait_seconds: Seconds to wait between attempts (only in recording mode)
        description: Human-readable description for logging

    Returns:
        List of resources that match the expected states

    Raises:
        AssertionError: If no resources found or states don't match after all attempts
    """
    print(f'\nPolling for {description}...')
    resources = None

    for attempt in range(1, max_attempts + 1):
        print(f'  Check {attempt}/{max_attempts}:')

        # Only sleep in recording mode; replay uses recorded responses
        if test.recording:
            print(f'    Waiting {wait_seconds} seconds...')
            time.sleep(wait_seconds)

        resources = policy.run()

        if resources:
            current_state = resources[0].get('state')
            print(f'    Current state: {current_state}')

            if current_state in expected_states:
                print('    ✓ Reached expected state')
                break
        else:
            print('    No resources found')

    # Verify we got resources in the expected state
    if not resources:
        raise AssertionError(f'No resources found after {max_attempts} attempts')

    states = [r.get('state') for r in resources]
    if not all(r['state'] in expected_states for r in resources):
        raise AssertionError(
            f'Expected states {expected_states}, got: {states}'
        )

    return resources


def test_vertexai_dataset_resource_registered(test):
    """Test that gcp.vertex-ai-dataset resolves as a resource type."""
    policy = test.load_policy(
        {'name': 'vertexai-dataset-check',
         'resource': 'gcp.vertex-ai-dataset'})
    assert policy.resource_manager.resource_type.component == (
        'projects.locations.datasets')


def test_vertexai_model_resource_registered(test):
    """Test that gcp.vertex-ai-model resolves as a resource type."""
    policy = test.load_policy(
        {'name': 'vertexai-model-check',
         'resource': 'gcp.vertex-ai-model'})
    assert policy.resource_manager.resource_type.component == (
        'projects.locations.models')


def test_vertexai_evaluation_run_resource_registered(test):
    """Test that gcp.vertex-ai-evaluation-run resolves as a resource type."""
    policy = test.load_policy(
        {'name': 'vertexai-evaluation-run-check',
         'resource': 'gcp.vertex-ai-evaluation-run'})
    assert policy.resource_manager.resource_type.component == (
        'projects.locations.evaluationRuns')


def test_vertexai_evaluation_run_multi_location(test):
    """Test querying Vertex AI Evaluation Runs across multiple locations."""
    test.session_factory = test.replay_flight_data('vertexai-evaluation-run-multi-location')

    runs = VertexAIEvaluationRuns(test)
    test.addCleanup(runs.cleanup)
    if test.recording:
        runs.create('us-central1', 'c7n-test-eval-run-central')
        runs.create('us-east1', 'c7n-test-eval-run-east')

    policy = test.load_policy(
        {'name': 'vertexai-evaluation-runs-multi-location',
         'resource': 'gcp.vertex-ai-evaluation-run',
         'query': [
             {'location': 'us-central1'},
             {'location': 'us-east1'}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()

    assert len(resources) >= 2
    locations = {r['name'].split('/')[3] for r in resources}
    assert 'us-central1' in locations
    assert 'us-east1' in locations


def test_vertexai_evaluation_run_filtering(test):
    """Test filtering Vertex AI Evaluation Runs on state.

    Uses a run that succeeds (matching prediction/reference) and one that
    fails (no candidate response to score) to prove the filter actually
    discriminates by state, not just returns everything.
    """
    test.session_factory = test.replay_flight_data('vertexai-evaluation-run-filtering')

    runs = VertexAIEvaluationRuns(test)
    test.addCleanup(runs.cleanup)
    if test.recording:
        runs.create('us-central1', 'c7n-test-eval-run-succeeded')
        runs.create('us-central1', 'c7n-test-eval-run-failed', fail=True)

    policy = test.load_policy(
        {'name': 'vertexai-evaluation-runs-failed',
         'resource': 'gcp.vertex-ai-evaluation-run',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value',
              'key': 'state',
              'value': 'FAILED'}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()

    assert len(resources) >= 1
    assert all(r['state'] == 'FAILED' for r in resources)
    assert not any(r['state'] == 'SUCCEEDED' for r in resources)


def test_vertexai_evaluation_run_augment_completion_time(test):
    """GET augment fires only when completionTime appears in filters."""
    test.session_factory = test.replay_flight_data('vertexai-evaluation-run-filtering')

    policy = test.load_policy(
        {'name': 'vertexai-evaluation-runs-completion-time',
         'resource': 'gcp.vertex-ai-evaluation-run',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value',
              'key': 'completionTime',
              'value_type': 'age',
              'op': 'greater-than',
              'value': 0}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()

    assert len(resources) >= 1
    assert all(r.get('completionTime') for r in resources), (
        'Expected completionTime to be populated via GET augment')


def test_vertexai_evaluation_run_no_augment_without_completion_time_filter(test):
    """No GET augment when completionTime is absent from filters."""
    test.session_factory = test.replay_flight_data('vertexai-evaluation-run-filtering')

    policy = test.load_policy(
        {'name': 'vertexai-evaluation-runs-no-augment',
         'resource': 'gcp.vertex-ai-evaluation-run',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value', 'key': 'state', 'value': 'FAILED'}
         ]},
        session_factory=test.session_factory)

    assert not policy.resource_manager._needs_completion_time()
    resources = policy.run()
    assert resources
    assert all('completionTime' not in r for r in resources)


def test_vertexai_evaluation_run_needs_completion_time_matching():
    """Only filter keys count: literal values are ignored, JMESPath keys match."""
    from c7n_gcp.utils import filter_tree_has_key

    literal = [{'type': 'value', 'key': 'state',
                'value': [{'key': 'completionTime'}]}]
    assert not filter_tree_has_key(literal, 'completionTime')
    assert not filter_tree_has_key([{'type': 'value', 'key': 'completionTimeX'}],
                                   'completionTime')
    assert not filter_tree_has_key(
        [{'type': 'value', 'key': "foo == 'completionTime'", 'value': True}],
        'completionTime')
    assert not filter_tree_has_key(
        [{'type': 'value', 'key': 'labels.name[0:3]', 'value': 'x'}],
        'completionTime')
    assert filter_tree_has_key(
        [{'not': [{'type': 'value', 'key': 'length(completionTime)', 'value': 1}]}],
        'completionTime')


def test_vertexai_evaluation_run_needs_completion_time_deeply_nested(test):
    """_needs_completion_time() must find completionTime at any nesting depth.

    The current two-level walk misses or > and > completionTime; this test
    proves a recursive traversal is required.
    """
    policy = test.load_policy(
        {'name': 'vertexai-evaluation-run-deep-filter',
         'resource': 'gcp.vertex-ai-evaluation-run',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'or': [
                 {'and': [
                     {'type': 'value',
                      'key': 'completionTime',
                      'op': 'greater-than',
                      'value': 30}
                 ]}
             ]}
         ]})
    assert policy.resource_manager._needs_completion_time(), (
        '_needs_completion_time() did not find completionTime nested '
        'inside or > and')


def test_vertexai_evaluation_run_cache_key_differs_by_augment_need(test):
    """Policies that need completionTime augment must get a distinct cache key.

    Without this, a policy that runs first and caches unaugmented resources
    will poison the cache for a later policy that requires completionTime.
    """
    query = [{'location': 'us-central1'}]

    augment_policy = test.load_policy(
        {'name': 'vertexai-evaluation-run-cache-augment',
         'resource': 'gcp.vertex-ai-evaluation-run',
         'query': query,
         'filters': [
             {'type': 'value',
              'key': 'completionTime',
              'op': 'greater-than',
              'value': 0}
         ]})

    no_augment_policy = test.load_policy(
        {'name': 'vertexai-evaluation-run-cache-no-augment',
         'resource': 'gcp.vertex-ai-evaluation-run',
         'query': query,
         'filters': [
             {'type': 'value', 'key': 'state', 'value': 'FAILED'}
         ]})

    q = {'filter': query}
    augment_key = augment_policy.resource_manager.get_cache_key(q)
    no_augment_key = no_augment_policy.resource_manager.get_cache_key(q)

    assert augment_key != no_augment_key, (
        'Cache key collision: both policies map to the same key, so the '
        'first run can poison the cache for the second')


@terraform('vertexai_dataset', scope='module')
def test_vertexai_dataset_multi_location(test, vertexai_dataset):
    """Test querying Vertex AI Datasets across multiple locations."""
    session_factory = test.replay_flight_data('vertexai-dataset-multi-location')

    policy = test.load_policy(
        {'name': 'vertexai-datasets-multi-location',
         'resource': 'gcp.vertex-ai-dataset',
         'query': [
             {'location': 'us-central1'},
             {'location': 'us-east1'}
         ]},
        session_factory=session_factory)

    resources = policy.run()

    assert len(resources) >= 2
    locations = {r['name'].split('/')[3] for r in resources}
    assert 'us-central1' in locations
    assert 'us-east1' in locations


@terraform('vertexai_dataset', scope='module')
def test_vertexai_dataset_filtering(test, vertexai_dataset):
    """Test filtering Vertex AI Datasets on metadataSchemaUri.

    Uses both fixture datasets (image schema vs. tabular schema) to prove
    the filter actually discriminates, not just returns everything.
    """
    session_factory = test.replay_flight_data('vertexai-dataset-filtering')

    policy = test.load_policy(
        {'name': 'vertexai-datasets-image-schema',
         'resource': 'gcp.vertex-ai-dataset',
         'query': [{'location': 'us-central1'}, {'location': 'us-east1'}],
         'filters': [
             {'type': 'value',
              'key': 'metadataSchemaUri',
              'op': 'glob',
              'value': '*image*'}
         ]},
        session_factory=session_factory)

    resources = policy.run()

    assert len(resources) >= 1
    assert all('image' in r['metadataSchemaUri'] for r in resources)
    assert not any('tabular' in r['metadataSchemaUri'] for r in resources)


def test_vertexai_model_multi_location(test):
    """Test querying Vertex AI Models across multiple locations."""
    test.session_factory = test.replay_flight_data('vertexai-model-multi-location')

    models = VertexAIModels(test)
    test.addCleanup(models.cleanup)
    if test.recording:
        models.create('us-central1', 'c7n-test-model-central')
        models.create('us-east1', 'c7n-test-model-east')

    policy = test.load_policy(
        {'name': 'vertexai-models-multi-location',
         'resource': 'gcp.vertex-ai-model',
         'query': [
             {'location': 'us-central1'},
             {'location': 'us-east1'}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()

    assert len(resources) >= 2
    locations = {r['name'].split('/')[3] for r in resources}
    assert 'us-central1' in locations
    assert 'us-east1' in locations


def test_vertexai_model_filtering(test):
    """Test filtering Vertex AI Models on labels.

    Uses two fixture models (one with an owner label, one without) to prove
    the filter actually discriminates, not just returns everything.
    """
    test.session_factory = test.replay_flight_data('vertexai-model-filtering')

    models = VertexAIModels(test)
    test.addCleanup(models.cleanup)
    if test.recording:
        models.create('us-central1', 'c7n-test-model-owned', labels={'owner': 'c7n'})
        models.create('us-central1', 'c7n-test-model-unowned')

    policy = test.load_policy(
        {'name': 'vertexai-models-missing-owner-label',
         'resource': 'gcp.vertex-ai-model',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value',
              'key': 'labels.owner',
              'value': 'absent'}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()

    assert len(resources) >= 1
    assert all('owner' not in r.get('labels', {}) for r in resources)


def test_vertexai_endpoint_multi_location(test):
    """Test querying Vertex AI Endpoints across multiple locations.

    This test verifies that we can query endpoints in multiple locations
    in a single policy run by specifying multiple locations in the query.
    """

    session_factory = test.replay_flight_data('vertexai-endpoint-multi-location')

    # Query both us-central1 and us-east1 in a single policy
    policy = test.load_policy(
        {'name': 'vertexai-endpoints-multi-location',
         'resource': 'gcp.vertex-ai-endpoint',
         'query': [
             {'location': 'us-central1'},
             {'location': 'us-east1'}
         ]},
        session_factory=session_factory)

    resources = policy.run()

    # Should find endpoints from both locations
    assert len(resources) >= 2

    # Verify we have resources from both locations
    locations = {r['name'].split('/')[3] for r in resources}
    assert 'us-central1' in locations
    assert 'us-east1' in locations

    # Verify each resource has the c7n:location annotation
    assert all('c7n:location' in r for r in resources)


def test_vertexai_query_manager_continues_after_disabled_error(test, caplog):
    policy = test.load_policy(
        {'name': 'vertexai-endpoint-disabled-location',
         'resource': 'gcp.vertex-ai-endpoint'})
    manager = policy.resource_manager
    session = Mock()
    session.get_default_project.return_value = 'cloud-custodian'
    locations = [
        {'name': 'us-east1'},
        {'name': 'us-central1'},
        ]
    location_manager = Mock()
    location_manager.resources.return_value = locations
    disabled_client = Mock()
    disabled_client.execute_paged_query.side_effect = _make_http_error(
        403,
        'Vertex AI API is disabled in us-east1',
        'accessNotConfigured',
        )
    endpoint = {
        'name': ('projects/cloud-custodian/locations/us-central1/'
                 'endpoints/endpoint-id'),
        }
    available_client = Mock()
    available_client.execute_paged_query.return_value = [
        {'endpoints': [endpoint]},
        ]

    with (
        patch('c7n_gcp.resources.vertexai.local_session', return_value=session),
        patch.object(
            manager,
            'get_resource_manager',
            return_value=location_manager,
            ),
        patch.object(
            manager,
            'get_location_client',
            side_effect=[disabled_client, available_client],
            ),
        caplog.at_level(logging.WARNING),
        ):
        resources = manager._fetch_resources({})

    assert resources == [endpoint]
    assert endpoint['c7n:location'] == locations[1]
    assert 'Vertex AI API is disabled in us-east1' in caplog.text


def test_vertexai_endpoint_get_urns(test):
    """Test URN generation for Vertex AI Endpoints.

    This test verifies that URNs are correctly generated for Vertex AI endpoints,
    which exercises the _get_location classmethod to extract location from resource names.
    """
    session_factory = test.replay_flight_data('vertexai-endpoint-multi-location')

    policy = test.load_policy({
        'name': 'test-endpoint-urns',
        'resource': 'gcp.vertex-ai-endpoint',
        'query': [
            {'location': 'us-central1'}
        ]
    }, session_factory=session_factory)

    resources = policy.run()
    assert len(resources) >= 1

    # Get URNs for the resources - this calls _get_location
    urns = policy.resource_manager.get_urns(resources)

    # Verify URN format: gcp:aiplatform:us-central1:project:endpoint/id
    assert len(urns) == len(resources)
    for urn in urns:
        assert urn.startswith('gcp:aiplatform:us-central1:')
        assert ':endpoint/' in urn


def test_vertexai_endpoint_metric_resource_name():
    resource = {
        'name': (
            'projects/cloud-custodian/locations/us-central1/'
            'endpoints/1234567890123456789'
        )
    }

    # Proper default metric key
    assert (
        VertexAIEndpoint.resource_type.get_metric_resource_name(resource)
        == '1234567890123456789'
    )

    # Explicitly passing the metric key works too
    assert (
        VertexAIEndpoint.resource_type.get_metric_resource_name(
            resource, metric_key='resource.labels.endpoint_id'
        )
        == '1234567890123456789'
    )


def _authorized_session():
    """Return a requests session signed with the default Google credentials.

    Only the recording helpers below use it; replay never calls Google.
    """
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    credentials, _ = google.auth.default(
        scopes=['https://www.googleapis.com/auth/cloud-platform'])
    return AuthorizedSession(credentials)


def _generate_publisher_model_traffic(project_id, location, model, calls=5):
    """Send generateContent calls to a Model Garden model.

    Only runs during recording, since Cloud Monitoring's token_count
    metric has no data until the model gets requests.
    """
    session = _authorized_session()
    url = (
        f'https://{location}-aiplatform.googleapis.com/v1/projects/'
        f'{project_id}/locations/{location}/publishers/google/models/'
        f'{model}:generateContent'
    )
    body = {'contents': [{'role': 'user', 'parts': [{'text': 'Say OK.'}]}]}
    for _ in range(calls):
        resp = session.post(url, json=body, timeout=30)
        resp.raise_for_status()


def _wait_for_metric(
        project_id, metric_filter, min_total=None, since=None, timeout=600, interval=30):
    """Poll Cloud Monitoring until ``metric_filter`` matches a time series.
    Avoids guessing a fixed propagation delay.

    With ``min_total``, keeps polling until the points add up to at least
    that many, so a recording doesn't capture a partial count. Pass
    ``since`` as the time the traffic was sent, so points left over from
    an earlier recording on the same resource don't count toward it.

    Keeps polling through throttling, server errors, and network errors,
    so one transient failure doesn't discard the recording.
    """
    import requests

    session = _authorized_session()
    url = f'https://monitoring.googleapis.com/v3/projects/{project_id}/timeSeries'
    deadline = time.time() + timeout
    total = 0
    while True:
        # Move the window forward each poll. A fixed end time never
        # covers points stamped after polling started.
        now = datetime.now(timezone.utc).replace(microsecond=0)
        start = since or now - timedelta(hours=6)
        params = {
            'filter': metric_filter,
            'interval.startTime': start.isoformat(),
            'interval.endTime': now.isoformat(),
            'view': 'FULL',
        }
        try:
            resp = session.get(url, params=params, timeout=30)
        except (requests.ConnectionError, requests.Timeout):
            resp = None
        if resp is not None and resp.status_code != 429 and resp.status_code < 500:
            resp.raise_for_status()
            series = resp.json().get('timeSeries', [])
            total = sum(
                int(point['value'].get('int64Value', 0))
                for one in series for point in one['points'])
            if series and (min_total is None or total >= min_total):
                return
        if time.time() >= deadline:
            if min_total is None:
                raise TimeoutError(
                    f'No time series matched {metric_filter} '
                    f'within {timeout}s of polling')
            raise TimeoutError(
                f'{metric_filter} totalled {total}, expected at least '
                f'{min_total}, within {timeout}s of polling')
        time.sleep(interval)


def test_vertexai_publisher_model_metrics(test):
    """Test the metrics filter against a live publisher-model metric.

    Recording this test sends Gemini calls, then polls Cloud Monitoring
    until ``token_count`` shows up for the model, instead of a fixed
    sleep. See ``_generate_publisher_model_traffic`` and
    ``_wait_for_metric`` above.
    """
    project_id = get_default_project()
    location = 'us-central1'
    model = 'gemini-2.5-flash'
    metric_type = 'aiplatform.googleapis.com/publisher/online_serving/token_count'

    session_factory = test.replay_flight_data(
        'vertex-ai-publisher-model-metrics')

    if test.recording:
        _generate_publisher_model_traffic(project_id, location, model)
        _wait_for_metric(
            project_id,
            f'metric.type = "{metric_type}" AND '
            f'resource.labels.model_user_id = "{model}"')

    policy = test.load_policy(
        {
            'name': 'publisher-model-token-count',
            'resource': 'gcp.vertex-ai-publisher-model',
            'filters': [
                {'type': 'value', 'key': 'name',
                 'value': f'publishers/google/models/{model}'},
                {
                    'type': 'metrics',
                    'name': metric_type,
                    'filter': 'metric.labels.type = "input"',
                    'aligner': 'ALIGN_SUM',
                    'reducer': 'REDUCE_SUM',
                    'group-by-fields': ['resource.labels.model_user_id'],
                    'days': 1,
                    'op': 'greater-than',
                    'value': 0,
                },
            ],
        },
        session_factory=session_factory,
    )

    resources = policy.run()

    assert len(resources) == 1
    metric_name = f'{metric_type}.ALIGN_SUM.REDUCE_SUM'
    metric = resources[0]['c7n.metrics'][metric_name]
    assert metric['resource']['labels']['model_user_id'] == model
    assert len(metric['points']) == 1


def test_vertexai_endpoint_metrics_invalid_metric_key(test):
    with pytest.raises(
        FilterValidationError,
        match="metric-key 'metric.labels.deployed_model_id' not supported",
    ):
        test.load_policy({
            'name': 'vertexai-endpoint-invalid-metric-key',
            'resource': 'gcp.vertex-ai-endpoint',
            'filters': [
                {'type': 'value', 'key': 'displayName', 'value': 'does-not-match'},
                {
                    'type': 'metrics',
                    'name': 'aiplatform.googleapis.com/prediction/online/prediction_count',
                    'metric-key': 'metric.labels.deployed_model_id',
                    'op': 'greater-than',
                    'value': 0,
                },
            ],
        }, validate=True)


def test_vertexai_publisher_model_metrics_invalid_metric_key(test):
    with pytest.raises(
        FilterValidationError,
        match="metric-key 'metric.labels.type' not supported",
    ):
        test.load_policy({
            'name': 'vertexai-publisher-model-invalid-metric-key',
            'resource': 'gcp.vertex-ai-publisher-model',
            'filters': [
                {
                    'type': 'metrics',
                    'name': 'aiplatform.googleapis.com/publisher/online_serving/token_count',
                    'metric-key': 'metric.labels.type',
                    'op': 'greater-than',
                    'value': 0,
                },
            ],
        }, validate=True)


@terraform("vertexai_endpoint_metrics")
def test_vertexai_endpoint_metrics(test, vertexai_endpoint_metrics):
    """
    Running this test in record mode is involved. See the readme in the terraform directory.
    """
    project_id = get_default_project()
    endpoint = vertexai_endpoint_metrics.resources["google_vertex_ai_endpoint"]["default"]
    endpoint_display_name = endpoint["display_name"]
    location = endpoint["location"]
    metric_type = "aiplatform.googleapis.com/prediction/online/prediction_count"
    session_factory = test.replay_flight_data(
        "vertexai_endpoint_metrics", project_id=project_id
    )

    policy = test.load_policy(
        {
            "name": "vertexai-endpoint-metrics",
            "resource": "gcp.vertex-ai-endpoint",
            "query": [{"location": location}],
            "filters": [
                {"type": "value", "key": "displayName", "value": endpoint_display_name},
                {
                    "type": "metrics",
                    "name": metric_type,
                    "aligner": "ALIGN_SUM",
                    "days": 1,
                    "op": "greater-than",
                    "value": 0,
                },
            ],
        },
        session_factory=session_factory,
    )

    resources = policy.run()

    assert len(resources) == 1
    assert resources[0]["displayName"] == endpoint_display_name
    metric_name = f"{metric_type}.ALIGN_SUM.REDUCE_NONE"
    assert metric_name in resources[0]["c7n.metrics"]
    assert resources[0]["c7n.metrics"][metric_name] is not None
    assert resources[0]["c7n.metrics"][metric_name]["points"]


def test_vertexai_endpoint_tuned_model_tokens_metric_unreduced(test):
    """
    tuned_model/online_serving/tokens carries a type label, so one endpoint
    returns an input series and an output series. Absent group-by-fields and a
    reducer to collapse them, the filter holds two values with no basis for
    choosing between them, and refuses the query. Running this test in record
    mode is involved. See the readme in
    tests/terraform/vertexai_tuned_model_metrics/.
    """
    project_id = get_default_project()
    location = "us-central1"
    metric_type = "aiplatform.googleapis.com/tuned_model/online_serving/tokens"
    # Matches the tunedModelDisplayName passed to tuningJobs.create in
    # run_tuning.py when this fixture was recorded.
    endpoint_display_name = "c7n-11097-distribution-metric-test"

    session_factory = test.replay_flight_data(
        "vertexai_endpoint_tuned_model_tokens_metric", project_id=project_id
    )

    policy = test.load_policy(
        {
            "name": "vertexai-endpoint-tuned-model-tokens",
            "resource": "gcp.vertex-ai-endpoint",
            "query": [{"location": location}],
            "filters": [
                {"type": "value", "key": "displayName", "value": endpoint_display_name},
                {
                    "type": "metrics",
                    "name": metric_type,
                    "aligner": "ALIGN_SUM",
                    "days": 1,
                    "op": "greater-than",
                    "value": 0,
                },
            ],
        },
        session_factory=session_factory,
    )

    with pytest.raises(PolicyExecutionError) as excinfo:
        policy.run()

    assert "returned multiple timeSeries" in str(excinfo.value)


def test_vertexai_endpoint_tuned_model_tokens_metric(test):
    """
    Regression test for GCPMetricsFilter failing on DISTRIBUTION-typed
    metrics (issue #11097). group-by-fields and REDUCE_SUM collapse the
    metric's input and output series server-side, so the filter receives one
    series per endpoint and reduces its distribution to a scalar. Running this
    test in record mode is involved. See the readme in
    tests/terraform/vertexai_tuned_model_metrics/.
    """
    project_id = get_default_project()
    location = "us-central1"
    metric_type = "aiplatform.googleapis.com/tuned_model/online_serving/tokens"
    # Matches the tunedModelDisplayName passed to tuningJobs.create in
    # run_tuning.py when this fixture was recorded.
    endpoint_display_name = "c7n-11097-distribution-metric-test"

    session_factory = test.replay_flight_data(
        "vertexai_endpoint_tuned_model_tokens_metric_reduced", project_id=project_id
    )

    policy = test.load_policy(
        {
            "name": "vertexai-endpoint-tuned-model-tokens",
            "resource": "gcp.vertex-ai-endpoint",
            "query": [{"location": location}],
            "filters": [
                {"type": "value", "key": "displayName", "value": endpoint_display_name},
                {
                    "type": "metrics",
                    "name": metric_type,
                    "aligner": "ALIGN_SUM",
                    "reducer": "REDUCE_SUM",
                    "group-by-fields": ["resource.labels.endpoint_id"],
                    "days": 1,
                    "op": "greater-than",
                    "value": 0,
                },
            ],
        },
        session_factory=session_factory,
    )

    resources = policy.run()

    assert len(resources) == 1
    metric_name = f"{metric_type}.ALIGN_SUM.REDUCE_SUM"
    series = resources[0]["c7n.metrics"][metric_name]
    distribution = series["points"][0]["value"]["distributionValue"]
    # Matching on greater-than 0 means count * mean cleared the threshold, so
    # the filter reduced the distribution rather than choking on the dict.
    assert int(distribution["count"]) * float(distribution["mean"]) > 0


def test_vertexai_endpoint_filtering(test,):
    """Test filtering Vertex AI Endpoints on common fields.

    This test explicitly verifies that value filters work correctly on
    endpoint displayName field.
    """
    session_factory = test.replay_flight_data('vertexai-endpoint-filtering')

    # Filter by displayName using regex
    policy = test.load_policy(
        {'name': 'filter-by-display-name',
         'resource': 'gcp.vertex-ai-endpoint',
         'query': [
             {'location': 'us-central1'},
             {'location': 'us-east1'}
         ],
         'filters': [
             {'type': 'value',
              'key': 'displayName',
              'op': 'regex',
              'value': '.*-central$'}
         ]},
        session_factory=session_factory)

    resources = policy.run()

    # Should only find endpoints with names ending in '-central'
    assert len(resources) >= 1
    assert all(r['displayName'].endswith('-central') for r in resources)


def test_vertexai_endpoint_delete(test):
    """Test deleting Vertex AI Endpoints.

    This test verifies that the delete action can successfully delete
    endpoints across multiple locations.
    """
    session_factory = test.replay_flight_data('vertexai-endpoint-delete')

    policy = test.load_policy(
        {'name': 'delete-test-endpoints',
         'resource': 'gcp.vertex-ai-endpoint',
         'query': [
             {'location': 'us-central1'}
         ],
         'filters': [
             {'type': 'value',
              'key': 'displayName',
              'op': 'regex',
              'value': 'c7n-.*'}
         ],
         'actions': [
             {'type': 'delete'}
         ]},
        session_factory=session_factory)

    resources = policy.run()

    # Verify that resources were found and deleted
    assert len(resources) >= 1

    # Verify all resources have the expected naming pattern
    assert all('c7n-' in r.get('displayName', '') for r in resources)

    # Re-query to verify the endpoint was actually deleted
    if test.recording:
        time.sleep(1)

    verify_policy = test.load_policy(
        {'name': 'verify-deletion',
         'resource': 'gcp.vertex-ai-endpoint',
         'query': [
             {'location': 'us-central1'}
         ],
         'filters': [
             {'type': 'value',
              'key': 'displayName',
              'op': 'regex',
              'value': 'c7n-.*'}
         ]},
        session_factory=session_factory)

    remaining_resources = verify_policy.run()

    # Verify that the endpoint no longer exists
    assert len(remaining_resources) == 0


def test_vertexai_endpoint_monitor(test):
    """Test creating Model Deployment Monitoring Jobs for Vertex AI Endpoints.

    This test verifies that the monitor action can successfully create
    monitoring jobs for endpoints with deployed models across multiple regions.
    It also tests that running the action again does not fail.
    """
    session_factory = test.replay_flight_data('vertexai-endpoint-monitor')
    # Replay uses a placeholder schema URI; a temporary record_flight_data swap can
    # still supply the real project-specific bucket via test.recording.
    schema_uri = 'gs://cloud-custodian-vertex-test-models/schema/instance_schema.yaml'
    if test.recording:
        session = session_factory()
        project_id = session.get_default_project()
        schema_uri = f'gs://{project_id}-vertex-test-models/schema/instance_schema.yaml'

    policy = test.load_policy(
        {'name': 'monitor-endpoints',
         'resource': 'gcp.vertex-ai-endpoint',
         'query': [
             {'location': 'us-central1'},
             {'location': 'us-east1'}
         ],
         'filters': [
             {'type': 'value',
              'key': 'deployedModels',
              'value': 'present'}
         ],
         'actions': [
             {'type': 'monitor',
              'analysis_instance_schema_uri': schema_uri}
         ]},
        session_factory=session_factory)

    resources = policy.run()

    # Verify that resources were found in both regions
    assert len(resources) >= 2

    # Verify all resources have deployed models
    assert all(r.get('deployedModels') for r in resources)

    locations = {r['name'].split('/')[3] for r in resources}
    assert 'us-central1' in locations
    assert 'us-east1' in locations

    session = session_factory()
    project_id = session.get_default_project()

    # Check both regions
    regions = ['us-central1', 'us-east1']
    total_c7n_jobs = 0

    for region in regions:
        # Query for the monitoring job we just created
        client_options = ClientOptions(
            api_endpoint=f'https://{region}-aiplatform.googleapis.com'
        )
        monitoring_client = session.client(
            'aiplatform', 'v1',
            'projects.locations.modelDeploymentMonitoringJobs',
            client_options=client_options
        )

        # List monitoring jobs
        response = monitoring_client.execute_command(
            'list',
            {'parent': f'projects/{project_id}/locations/{region}'}
        )

        monitoring_jobs = response.get('modelDeploymentMonitoringJobs', [])

        # Count monitoring jobs with c7n naming pattern
        c7n_jobs = [
            job for job in monitoring_jobs
            if job.get('displayName', '').startswith('c7n-monitor-')
        ]
        total_c7n_jobs += len(c7n_jobs)

        # Verify at least one monitoring job exists in this region
        assert len(c7n_jobs) >= 1, f'No monitoring jobs found in {region}'

    # Verify we have monitoring jobs in both regions
    assert total_c7n_jobs >= 2

    # Test idempotency: Run the monitor action again
    # wait 30 seconds to allow the monitoring job to enter running state
    if test.recording:
        time.sleep(30)
    log_output = test.capture_logging('custodian.actions', level=logging.WARNING)
    resources_retry = policy.run()
    assert len(resources_retry) >= 2

    # Verify we emit the expected warning when monitoring jobs already exist.
    logs = log_output.getvalue()
    assert 'Monitoring job already exists for endpoint' in logs


def test_vertexai_endpoint_monitor_no_schema(test):
    """Test creating Model Deployment Monitoring Jobs without schema URI.

    This test verifies that the monitor action works when no schema URI is provided.
    The monitoring job will be created but will remain in PENDING state until
    ~1000 prediction requests are received.
    """
    # Reuse the existing cassette since the API calls are the same
    session_factory = test.replay_flight_data('vertexai-endpoint-monitor')

    policy = test.load_policy(
        {'name': 'monitor-endpoints-no-schema',
         'resource': 'gcp.vertex-ai-endpoint',
         'query': [
             {'location': 'us-central1'}
         ],
         'filters': [
             {'type': 'value',
              'key': 'deployedModels',
              'value': 'present'}
         ],
         'actions': [
             {'type': 'monitor'}
         ]},
        session_factory=session_factory
    )

    log_output = test.capture_logging('custodian.actions', level=logging.WARNING)
    resources = policy.run()

    # Should still find endpoints and process the action without schema.
    assert len(resources) >= 1
    assert all(r.get('deployedModels') for r in resources)

    # Verify we emit the expected warning about missing schema.
    logs = log_output.getvalue()
    assert 'No analysis_instance_schema_uri provided.' in logs
    assert 'will remain in PENDING state' in logs


# Batch Prediction Job Tests
# Before running any of these test in recording mode. Complete the steps in
# tools/c7n_gcp/tests/terraform/vertexai_batch_prediction_job/vertex_batch.md to create the
# necessary test resources.

def test_vertexai_batch_prediction_job_multi_location(test):
    """Test querying Vertex AI Batch Prediction Jobs across multiple locations.

    This test verifies that we can query batch prediction jobs in multiple locations
    in a single policy run by specifying multiple locations in the query.
    """
    session_factory = test.replay_flight_data(
        'vertexai-batch-prediction-job-multi-location')

    # When recording, create batch prediction jobs via API
    if test.recording:
        session = session_factory()
        project_id = session.get_default_project()

        # Get terraform outputs from tf_resources.json
        tf_dir = os.path.join(
            os.path.dirname(__file__),
            'terraform/vertexai_batch_prediction_job'
        )
        tf_resources_file = os.path.join(tf_dir, 'tf_resources.json')

        with open(tf_resources_file, 'r') as f:
            tf_data = json.load(f)

        # Extract outputs
        outputs = tf_data['outputs']
        input_uri_us_central1 = outputs['input_uri_us_central1']['value']
        input_uri_us_east1 = outputs['input_uri_us_east1']['value']
        output_uri_us_central1 = outputs['output_uri_us_central1']['value']
        output_uri_us_east1 = outputs['output_uri_us_east1']['value']

        # Create batch prediction job in us-central1
        client_options_central = ClientOptions(
            api_endpoint='https://us-central1-aiplatform.googleapis.com'
        )
        client_central = session.client(
            'aiplatform', 'v1',
            'projects.locations.batchPredictionJobs',
            client_options=client_options_central
        )

        model_id_central = get_test_model_id(project_id, 'us-central1')

        job_config_central = {
            'displayName': 'c7n-test-batch-job-central',
            'model': model_id_central,
            'inputConfig': {
                'instancesFormat': 'jsonl',
                'gcsSource': {
                    'uris': [input_uri_us_central1]
                }
            },
            'outputConfig': {
                'predictionsFormat': 'jsonl',
                'gcsDestination': {
                    'outputUriPrefix': output_uri_us_central1
                }
            },
            'dedicatedResources': {
                'machineSpec': {
                    'machineType': 'n1-standard-2'
                },
                'startingReplicaCount': 1
            }
        }

        client_central.execute_command(
            'create',
            {
                'parent': f'projects/{project_id}/locations/us-central1',
                'body': job_config_central
            }
        )

        # Create batch prediction job in us-east1
        client_options_east = ClientOptions(
            api_endpoint='https://us-east1-aiplatform.googleapis.com'
        )
        client_east = session.client(
            'aiplatform', 'v1',
            'projects.locations.batchPredictionJobs',
            client_options=client_options_east
        )

        model_id_east = get_test_model_id(project_id, 'us-east1')

        job_config_east = {
            'displayName': 'c7n-test-batch-job-east',
            'model': model_id_east,
            'inputConfig': {
                'instancesFormat': 'jsonl',
                'gcsSource': {
                    'uris': [input_uri_us_east1]
                }
            },
            'outputConfig': {
                'predictionsFormat': 'jsonl',
                'gcsDestination': {
                    'outputUriPrefix': output_uri_us_east1
                }
            },
            'dedicatedResources': {
                'machineSpec': {
                    'machineType': 'n1-standard-2'
                },
                'startingReplicaCount': 1
            }
        }

        client_east.execute_command(
            'create',
            {
                'parent': f'projects/{project_id}/locations/us-east1',
                'body': job_config_east
            }
        )

    # Query both us-central1 and us-east1 in a single policy
    policy = test.load_policy(
        {'name': 'vertexai-batch-jobs-multi-location',
         'resource': 'gcp.vertex-ai-batch-prediction-job',
         'query': [
             {'location': 'us-central1'},
             {'location': 'us-east1'}
         ]},
        session_factory=session_factory)

    resources = policy.run()

    # Should find batch jobs from both locations
    assert len(resources) >= 2

    # Verify we have resources from both locations
    locations = {r['name'].split('/')[3] for r in resources}
    assert 'us-central1' in locations
    assert 'us-east1' in locations


def test_vertexai_batch_prediction_job_filtering(test):
    """Test filtering Vertex AI Batch Prediction Jobs on state.

    This test verifies that value filters work correctly on batch job state field.
    It filters for jobs in JOB_STATE_RUNNING state.
    """
    session_factory = test.replay_flight_data(
        'vertexai-batch-prediction-job-filtering')

    # When recording, create batch prediction jobs via API
    if test.recording:
        session = session_factory()
        project_id = session.get_default_project()

        # Get terraform outputs from tf_resources.json
        tf_dir = os.path.join(
            os.path.dirname(__file__),
            'terraform/vertexai_batch_prediction_job'
        )
        tf_resources_file = os.path.join(tf_dir, 'tf_resources.json')

        with open(tf_resources_file, 'r') as f:
            tf_data = json.load(f)

        # Extract outputs
        outputs = tf_data['outputs']
        input_uri_us_central1 = outputs['input_uri_us_central1']['value']
        output_uri_us_central1 = outputs['output_uri_us_central1']['value']

        # Create batch prediction job in us-central1
        client_options_central = ClientOptions(
            api_endpoint='https://us-central1-aiplatform.googleapis.com'
        )
        client_central = session.client(
            'aiplatform', 'v1',
            'projects.locations.batchPredictionJobs',
            client_options=client_options_central
        )

        model_id_central = get_test_model_id(project_id, 'us-central1')

        job_config_central = {
            'displayName': 'c7n-test-batch-job-filter',
            'model': model_id_central,
            'inputConfig': {
                'instancesFormat': 'jsonl',
                'gcsSource': {
                    'uris': [input_uri_us_central1]
                }
            },
            'outputConfig': {
                'predictionsFormat': 'jsonl',
                'gcsDestination': {
                    'outputUriPrefix': output_uri_us_central1
                }
            },
            'dedicatedResources': {
                'machineSpec': {
                    'machineType': 'n1-standard-2'
                },
                'startingReplicaCount': 1
            }
        }

        client_central.execute_command(
            'create',
            {
                'parent': f'projects/{project_id}/locations/us-central1',
                'body': job_config_central
            }
        )

    # Filter by state - looking for running jobs
    policy = test.load_policy(
        {'name': 'filter-by-state',
         'resource': 'gcp.vertex-ai-batch-prediction-job',
         'query': [
             {'location': 'us-central1'}
         ],
         'filters': [
             {'type': 'value',
              'key': 'state',
              'value': 'JOB_STATE_RUNNING'}
         ]},
        session_factory=session_factory)

    resources = policy.run()

    # When recording, should find the job we just created in running state
    # When replaying, verify all returned jobs are in running state
    if len(resources) > 0:
        assert all(r['state'] == 'JOB_STATE_RUNNING' for r in resources)


def test_vertexai_batch_prediction_job_get_urns(test):
    """Test URN generation for Vertex AI Batch Prediction Jobs.

    This test verifies that URNs are correctly generated for batch prediction jobs,
    which exercises the _get_location classmethod to extract location from resource names.
    """
    session_factory = test.replay_flight_data(
        'vertexai-batch-prediction-job-multi-location')

    policy = test.load_policy({
        'name': 'test-batch-job-urns',
        'resource': 'gcp.vertex-ai-batch-prediction-job',
        'query': [
            {'location': 'us-central1'}
        ]
    }, session_factory=session_factory)

    resources = policy.run()
    assert len(resources) >= 1

    # Get URNs for the resources - this calls _get_location
    urns = policy.resource_manager.get_urns(resources)

    # Verify URN format: gcp:aiplatform:us-central1:project:batch-prediction-job/id
    assert len(urns) == len(resources)
    for urn in urns:
        assert urn.startswith('gcp:aiplatform:us-central1:')
        assert ':batch-prediction-job/' in urn


# This test covers both stopping and deleting batch prediction jobs since they are closely related
# and both require waiting for state changes to take effect before the next action can be performed.
# if anything goes wrong during test execution it can leave behind test jobs which can cause
# recording failures due to duplicate job names having a state of failed. If this occurs, use the
# cleanup script in tests/scripts/cleanup_vertex_ai_batch_jobs.py to delete any leftover test jobs
# before re-recording the test.

def test_vertexai_batch_prediction_job_stop_and_delete(test):
    """Test stopping and deleting Vertex AI Batch Prediction Jobs.

    This test verifies that:
    1. A running batch prediction job can be stopped (cancelled)
    2. The stopped job can then be deleted
    """
    session_factory = test.replay_flight_data(
        'vertexai-batch-prediction-job-stop-and-delete')

    # When recording, create a batch prediction job to stop and delete
    if test.recording:
        session = session_factory()
        project_id = session.get_default_project()

        # Get terraform outputs from tf_resources.json
        tf_dir = os.path.join(
            os.path.dirname(__file__),
            'terraform/vertexai_batch_prediction_job'
        )
        tf_resources_file = os.path.join(tf_dir, 'tf_resources.json')

        with open(tf_resources_file, 'r') as f:
            tf_data = json.load(f)

        # Extract outputs
        outputs = tf_data['outputs']
        input_uri_us_central1 = outputs['input_uri_us_central1']['value']
        output_uri_us_central1 = outputs['output_uri_us_central1']['value']

        # Create batch prediction job in us-central1
        client_options_central = ClientOptions(
            api_endpoint='https://us-central1-aiplatform.googleapis.com'
        )
        client_central = session.client(
            'aiplatform', 'v1',
            'projects.locations.batchPredictionJobs',
            client_options=client_options_central
        )

        model_id_central = get_test_model_id(project_id, 'us-central1')

        job_config = {
            'displayName': 'c7n-test-stop-delete-job',
            'model': model_id_central,
            'inputConfig': {
                'instancesFormat': 'jsonl',
                'gcsSource': {
                    'uris': [input_uri_us_central1]
                }
            },
            'outputConfig': {
                'predictionsFormat': 'jsonl',
                'gcsDestination': {
                    'outputUriPrefix': output_uri_us_central1
                }
            },
            'dedicatedResources': {
                'machineSpec': {
                    'machineType': 'n1-standard-2'
                },
                'startingReplicaCount': 1
            }
        }

        response = client_central.execute_command(
            'create',
            {
                'parent': f'projects/{project_id}/locations/us-central1',
                'body': job_config
            }
        )

        print('\nJob created:')
        print(f'  Name: {response.get("name")}')
        print(f'  Display Name: {response.get("displayName")}')
        print(f'  Initial State: {response.get("state")}')

        # Wait for job to transition to running state
        check_running_policy = test.load_policy(
            {'name': 'check-running',
             'resource': 'gcp.vertex-ai-batch-prediction-job',
             'query': [
                 {'location': 'us-central1'}
             ],
             'filters': [
                 {'type': 'value',
                  'key': 'displayName',
                  'value': 'c7n-test-stop-delete-job'}
             ]},
            session_factory=session_factory)

        poll_for_state(
            check_running_policy,
            ['JOB_STATE_RUNNING'],
            test,
            description='job to start running'
        )

    # Step 1: Stop the running job
    stop_filters = [
        {'type': 'value',
         'key': 'state',
         'value': 'JOB_STATE_RUNNING'},
        {'type': 'value',
         'key': 'displayName',
         'value': 'c7n-test-stop-delete-job'}
    ]

    stop_policy = test.load_policy(
        {'name': 'stop-running-batch-jobs',
         'resource': 'gcp.vertex-ai-batch-prediction-job',
         'query': [
             {'location': 'us-central1'}
         ],
         'filters': stop_filters,
         'actions': [
             {'type': 'stop'}
         ]},
        session_factory=session_factory)

    stopped_resources = stop_policy.run()
    assert len(stopped_resources) >= 1, 'No running jobs found to stop'

    # Step 2: Wait for the stop action to take effect and verify cancellation
    verify_filters = [
        {'type': 'value',
         'key': 'displayName',
         'value': 'c7n-test-stop-delete-job'}
    ]

    verify_stop_policy = test.load_policy(
        {'name': 'verify-cancellation',
         'resource': 'gcp.vertex-ai-batch-prediction-job',
         'query': [
             {'location': 'us-central1'}
         ],
         'filters': verify_filters},
        session_factory=session_factory)

    cancelled_resources = poll_for_state(
        verify_stop_policy,
        ['JOB_STATE_CANCELLED', 'JOB_STATE_CANCELLING'],
        test,
        description='stop action to take effect'
    )

    # Wait for job to fully transition to CANCELLED (not just CANCELLING)
    # Jobs in CANCELLING state cannot be deleted
    # This runs in both recording and replay modes to consume all recorded API calls
    if cancelled_resources and cancelled_resources[0].get('state') == 'JOB_STATE_CANCELLING':
        recheck_filters = [
            {'type': 'value',
             'key': 'displayName',
             'value': 'c7n-test-stop-delete-job'}
        ]

        recheck_policy = test.load_policy(
            {'name': 'recheck-cancelled-state',
             'resource': 'gcp.vertex-ai-batch-prediction-job',
             'query': [
                 {'location': 'us-central1'}
             ],
             'filters': recheck_filters},
            session_factory=session_factory)

        poll_for_state(
            recheck_policy,
            ['JOB_STATE_CANCELLED'],
            test,
            description='full cancellation (CANCELLING → CANCELLED)'
        )

    # Step 3: Delete the cancelled job
    delete_filters = [
        {'type': 'value',
         'key': 'displayName',
         'value': 'c7n-test-stop-delete-job'}
    ]

    delete_policy = test.load_policy(
        {'name': 'delete-cancelled-batch-jobs',
         'resource': 'gcp.vertex-ai-batch-prediction-job',
         'query': [
             {'location': 'us-central1'}
         ],
         'filters': delete_filters,
         'actions': [
             {'type': 'delete'}
         ]},
        session_factory=session_factory)

    deleted_resources = delete_policy.run()

    # Verify that the job was found and deleted
    assert len(deleted_resources) >= 1

    # Wait for deletion to complete
    if test.recording:
        print('Waiting for deletion to complete...')
        time.sleep(5)

    # Step 4: Verify the job no longer exists
    verify_delete_filters = [
        {'type': 'value',
         'key': 'displayName',
         'value': 'c7n-test-stop-delete-job'}
    ]

    verify_delete_policy = test.load_policy(
        {'name': 'verify-deletion',
         'resource': 'gcp.vertex-ai-batch-prediction-job',
         'query': [
             {'location': 'us-central1'}
         ],
         'filters': verify_delete_filters},
        session_factory=session_factory)

    remaining_resources = verify_delete_policy.run()

    # Verify that the job no longer exists
    assert len(remaining_resources) == 0


def test_vertexai_endpoint_location_query_with_location(test):
    """Test location specification via query with 'location' key.

    This test verifies that endpoints can be queried from specific locations
    using the 'location' key in the query specification.
    """
    session_factory = test.replay_flight_data('vertexai-endpoint-location-query-location')

    policy = test.load_policy({
        'name': 'test-location-query-location',
        'resource': 'gcp.vertex-ai-endpoint',
        'query': [
            {'location': 'us-central1'},
            {'location': 'us-east1'}
        ]
    }, session_factory=session_factory)

    resources = policy.run()

    # Verify resources are only from the queried locations
    if resources:
        locations = {r['name'].split('/')[3] for r in resources}
        # All resources should be from the queried locations
        assert locations.issubset({'us-central1', 'us-east1'})


def test_vertexai_endpoint_location_config_region_singular(test):
    """Test location specification via config region (singular).

    This test verifies that endpoints can be queried from a single location
    using the --region config parameter (singular, not plural).
    """
    session_factory = test.replay_flight_data('vertexai-endpoint-location-config-region')
    policy = test.load_policy(
        {
            'name': 'test-location-config-region',
            'resource': 'gcp.vertex-ai-endpoint'
        },
        session_factory=session_factory,
        config=test.get_test_config(region='us-central1')
    )
    resources = policy.run()
    # Verify resources are only from the config region
    if resources:
        locations = {r['name'].split('/')[3] for r in resources}
        # All resources should be from us-central1
        assert locations == {'us-central1'}


def test_vertexai_endpoint_location_config_regions(test):
    """Test location specification via config regions.

    This test verifies that endpoints can be queried from specific locations
    using the --regions config parameter.
    """
    session_factory = test.replay_flight_data('vertexai-endpoint-location-config-regions')
    policy = test.load_policy(
        {
            'name': 'test-location-config-regions',
            'resource': 'gcp.vertex-ai-endpoint'
        },
        session_factory=session_factory,
        config=test.get_test_config(regions=['us-central1', 'us-west1'])
    )
    resources = policy.run()

    # Verify resources are only from the config regions
    if resources:
        locations = {r['name'].split('/')[3] for r in resources}
        # All resources should be from the config regions
        assert locations.issubset({'us-central1', 'us-west1'})


def test_vertexai_endpoint_location_default_all_regions(test):
    """Test default location behavior (all Vertex AI regions).

    This test verifies that when no query or config is specified,
    endpoints are queried from all Vertex AI supported regions.
    """
    session_factory = test.replay_flight_data(
        'vertexai-endpoint-location-default')

    # No query, no config - should use all Vertex AI regions
    policy = test.load_policy({
        'name': 'test-location-default',
        'resource': 'gcp.vertex-ai-endpoint'
    }, session_factory=session_factory)

    resources = policy.run()

    # Should query all Vertex AI regions, so resources could be from any region
    # Just verify that if we have resources, they have the location annotation
    if resources:
        assert all('c7n:location' in r for r in resources)


def test_vertexai_endpoint_monitor_invalid_schema_uri(test):
    """Test monitor action with invalid GCS schema URI validation"""
    policy = test.load_policy({
        'name': 'test-invalid-schema-uri-format',
        'resource': 'gcp.vertex-ai-endpoint',
        'filters': [{'displayName': 'test-endpoint'}],
        'actions': [{
            'type': 'monitor',
            'analysis_instance_schema_uri': 'gs://test-bucket/schema.yaml'
        }]
    })

    action = policy.resource_manager.actions[0]

    # Test 1: Invalid GCS URI format (not starting with gs://)
    try:
        action.validate_schema('https://invalid-url/schema.yaml')
        assert False, 'Should have raised ValueError for non-GCS URI'
    except ValueError as e:
        assert 'must be a GCS path' in str(e)

    # Test 2: Invalid file extension (not .yaml or .yml)
    try:
        action.validate_schema('gs://bucket/schema.json')
        assert False, 'Should have raised ValueError for non-YAML file'
    except ValueError as e:
        assert 'must be YAML format' in str(e)


def test_vertexai_endpoint_monitor_schema_yaml_validation(test):
    """Test monitor action schema YAML parsing and validation

    This test validates the schema validation logic by mocking GCS blob downloads
    to test various invalid schema formats without requiring actual GCS files.
    """
    session_factory = test.replay_flight_data('vertexai-endpoint-monitor')
    bucket_name = 'test-bucket'

    policy = test.load_policy({
        'name': 'test-schema-yaml-validation',
        'resource': 'gcp.vertex-ai-endpoint',
        'filters': [{'displayName': 'test-endpoint'}],
        'actions': [{
            'type': 'monitor',
            'analysis_instance_schema_uri': f'gs://{bucket_name}/schema/instance_schema.yaml'
        }]
    }, session_factory=session_factory)

    action = policy.resource_manager.actions[0]

    # Mock the GCS storage client to return test data
    with patch('c7n_gcp.resources.vertexai.storage.Client') as mock_storage_client:
        mock_client = Mock()
        mock_storage_client.return_value = mock_client
        mock_bucket = Mock()
        mock_blob = Mock()
        mock_bucket.blob.return_value = mock_blob
        mock_client.bucket.return_value = mock_bucket

        # Test 0: Valid schema (success case)
        mock_blob.download_as_text.return_value = (
            'type: object\nproperties:\n  field1:\n    type: string'
        )
        result = action.validate_schema(
            f'gs://{bucket_name}/schema/instance_schema.yaml'
        )
        assert result is True

        # Test 1: Invalid YAML content
        mock_blob.download_as_text.return_value = 'invalid: yaml: content: ['
        try:
            action.validate_schema(f'gs://{bucket_name}/schema/invalid.yaml')
            assert False, 'Should have raised ValueError for invalid YAML'
        except ValueError as e:
            assert 'is not valid YAML' in str(e)

        # Test 2: Schema is not a dict (e.g., a list)
        mock_blob.download_as_text.return_value = '- item1\n- item2'
        try:
            action.validate_schema(f'gs://{bucket_name}/schema/list.yaml')
            assert False, 'Should have raised ValueError for non-dict schema'
        except ValueError as e:
            assert 'Schema must be a YAML object (dict)' in str(e)

        # Test 3: Schema dict missing 'type' field
        mock_blob.download_as_text.return_value = 'properties:\n  field1:\n    type: string'
        try:
            action.validate_schema(f'gs://{bucket_name}/schema/no-type.yaml')
            assert False, 'Should have raised ValueError for missing type field'
        except ValueError as e:
            assert 'Schema must have a "type" field' in str(e)

    # Test 4: No schema URI provided (should return True)
    result = action.validate_schema(None)
    assert result is True


class VertexAIPublisherModelTest(BaseTest):
    """Test Vertex AI Publisher Models resource

    Tests the gcp.vertex-ai-publisher-model resource which provides access
    to the Vertex AI Model Garden catalog of publisher models.

    Note: This resource queries a read-only catalog provided by Google,
    so no terraform infrastructure is needed.

    API Version: Uses v1beta1 because v1 does not support list operations.
    If tests start failing, check if the v1beta1 API has been deprecated
    or if v1 has gained list support (see vertexai.py VertexAIPublisherModel for migration path).
    """

    def test_publisher_resource_query(self):
        """Test listing synthetic Vertex AI publishers from JSON data."""
        policy = self.load_policy(
            {'name': 'vertex-ai-publishers',
             'resource': 'gcp.vertex-ai-publisher'})

        resources = policy.run()

        self.assertGreaterEqual(len(resources), 1)
        for resource in resources:
            self.assertRegex(resource.get('name', ''), r'^publishers/[^/]+$')

    def test_publisher_model_query(self):
        """Test listing Vertex AI publisher models."""

        session_factory = self.replay_flight_data('vertex-ai-publisher-model-query')

        policy = self.load_policy(
            {'name': 'vertex-ai-publisher-models',
             'resource': 'gcp.vertex-ai-publisher-model'},
            session_factory=session_factory)

        resources = policy.run()

        self.assertGreaterEqual(len(resources), 1)

    def test_publisher_model_filter_by_launch_stage(self):
        """Test filtering publisher models by launch stage."""
        session_factory = self.replay_flight_data(
            'vertex-ai-publisher-model-filter-launch-stage')

        policy = self.load_policy(
            {'name': 'ga-publisher-models',
             'resource': 'gcp.vertex-ai-publisher-model',
             'filters': [
                 {'type': 'value',
                  'key': 'launchStage',
                  'value': 'GA'}
             ]},
            session_factory=session_factory)

        resources = policy.run()

        # Verify all returned models are GA
        self.assertIsNotNone(resources)
        for resource in resources:
            self.assertEqual(resource.get('launchStage'), 'GA',
                           f'Model {resource.get("name")} is not GA')

    def test_publisher_model_filter_by_name_pattern(self):
        """Test filtering publisher models by name pattern."""
        session_factory = self.replay_flight_data(
            'vertex-ai-publisher-model-filter-name')

        policy = self.load_policy(
            {'name': 'gemini-models',
             'resource': 'gcp.vertex-ai-publisher-model',
             'filters': [
                 {'type': 'value',
                  'key': 'name',
                  'op': 'regex',
                  'value': '.*gemini.*'}
             ]},
            session_factory=session_factory)

        resources = policy.run()

        # Verify all returned models have 'gemini' in the name
        self.assertIsNotNone(resources)
        for resource in resources:
            self.assertIn('gemini', resource.get('name', '').lower(),
                        f'Model {resource.get("name")} does not match pattern')

    def test_publisher_model_field_validation(self):
        """Test that expected fields are present in publisher model resources."""
        session_factory = self.replay_flight_data(
            'vertex-ai-publisher-model-fields')

        policy = self.load_policy(
            {'name': 'validate-fields',
             'resource': 'gcp.vertex-ai-publisher-model'},
            session_factory=session_factory)

        resources = policy.run()

        self.assertGreater(len(resources), 0, 'Should return at least one model')

        # Validate expected fields are present
        expected_fields = ['name', 'versionId', 'launchStage', 'publisherModelTemplate']
        model = resources[0]

        for field in expected_fields:
            self.assertIn(field, model, f'Missing expected field: {field}')

        # Validate field types
        self.assertIsInstance(model.get('name'), str)
        self.assertIsInstance(model.get('versionId'), str)
        self.assertIsInstance(model.get('launchStage'), str)

    def test_publisher_model_multiple_filters(self):
        """Test combining multiple filters on publisher models."""
        session_factory = self.replay_flight_data(
            'vertex-ai-publisher-model-multi-filter')

        policy = self.load_policy(
            {'name': 'ga-gemini-models',
             'resource': 'gcp.vertex-ai-publisher-model',
             'filters': [
                 {'type': 'value',
                  'key': 'launchStage',
                  'value': 'GA'},
                 {'type': 'value',
                  'key': 'name',
                  'op': 'regex',
                  'value': '.*gemini.*'}
             ]},
            session_factory=session_factory)

        resources = policy.run()

        # Verify all returned models match both filters
        self.assertIsNotNone(resources)
        for resource in resources:
            self.assertEqual(resource.get('launchStage'), 'GA')
            self.assertIn('gemini', resource.get('name', '').lower())

    def test_publisher_model_non_google_publisher(self):
        """Test filtering for non-Gemini publisher models.

        Note: This test filters the Google publisher results for non-Gemini models.
        The resource currently queries publishers/google, which may include models
        from various publishers in the Google catalog.
        """
        session_factory = self.replay_flight_data(
            'vertex-ai-publisher-model-non-google')

        policy = self.load_policy(
            {'name': 'non-gemini-models',
             'resource': 'gcp.vertex-ai-publisher-model',
             'filters': [
                 {'not': [
                     {'type': 'value',
                      'key': 'name',
                      'op': 'regex',
                      'value': '.*gemini.*'}
                 ]}
             ]},
            session_factory=session_factory)

        resources = policy.run()

        self.assertIsNotNone(resources)
        self.assertGreater(
            len(resources), 0, 'Expected at least one non-Gemini publisher model')

        for resource in resources:
            self.assertNotIn(
                'gemini',
                resource.get('name', '').lower(),
                f'Model {resource.get("name")} unexpectedly matched Gemini pattern'
            )

    def test_publisher_model_metric_resource_name(self):
        """Test get_metric_resource_name derives the bare model id
        across a few publishers.
        """
        cases = [
            ('publishers/google/models/gemini-1.5-pro', 'gemini-1.5-pro'),
            ('publishers/anthropic/models/claude-sonnet-4-5', 'claude-sonnet-4-5'),
            ('publishers/meta/models/llama-3.1-405b-instruct-maas',
             'llama-3.1-405b-instruct-maas'),
        ]
        for name, expected in cases:
            resource = {'name': name}
            self.assertEqual(
                VertexAIPublisherModel.resource_type.get_metric_resource_name(resource),
                expected)
            # Explicitly passing the metric key works too.
            self.assertEqual(
                VertexAIPublisherModel.resource_type.get_metric_resource_name(
                    resource, metric_key='resource.labels.model_user_id'),
                expected)

    def test_publisher_model_metrics_filter_registration(self):
        """Test the metrics filter registers on publisher models and
        defaults metric-key to the model id label."""
        policy = self.load_policy(
            {'name': 'publisher-model-dedicated-capacity',
             'resource': 'gcp.vertex-ai-publisher-model',
             'filters': [
                 {'type': 'metrics',
                  'name': 'aiplatform.googleapis.com/publisher/online_serving/'
                          'dedicated_token_limit',
                  'aligner': 'ALIGN_MAX',
                  'reducer': 'REDUCE_MAX',
                  'group-by-fields': [
                      'resource.labels.resource_container',
                      'resource.labels.publisher',
                      'resource.labels.model_user_id',
                  ],
                  'days': 1,
                  'op': 'gt',
                  'value': 0}
             ]})
        self.assertEqual(
            policy.resource_manager.resource_type.metric_key,
            'resource.labels.model_user_id')


@terraform('vertexai_endpoint_get_resource')
def test_vertexai_endpoint_get_resource(test, vertexai_endpoint_get_resource):
    """Test fetching a single Vertex AI Endpoint via get_resource().

    Exercises the resource manager's get_resource(), used by event-driven
    policies (e.g. gcp-audit mode), which must build a location-scoped
    client rather than the base class's global one (see PR #10889 review).
    """
    endpoint_name = vertexai_endpoint_get_resource.outputs['endpoint_name']['value']
    display_name = vertexai_endpoint_get_resource.outputs['endpoint_display_name']['value']

    # Flight data recorded here is host-qualified (see recorder.py), so
    # replay fails unless get_resource() actually builds a location-scoped
    # client rather than the base class's global one.
    session_factory = test.replay_flight_data('vertexai_endpoint_get_resource')

    policy = test.load_policy(
        {'name': 'vertexai-endpoint-get-resource',
         'resource': 'gcp.vertex-ai-endpoint'},
        session_factory=session_factory)

    resource = policy.resource_manager.get_resource({'resourceName': endpoint_name})
    assert resource['name'] == endpoint_name
    assert resource['displayName'] == display_name


def _query_index_endpoint(endpoint, deployed_index_id, calls=5):
    """Send findNeighbors calls to a public index endpoint.

    Only runs during recording, since ``query/request_count`` has no data
    until the endpoint gets queries.
    """
    session = _authorized_session()
    url = f'https://{endpoint["public_endpoint_domain_name"]}/v1/{endpoint["id"]}:findNeighbors'
    body = {
        'deployedIndexId': deployed_index_id,
        # Two values, matching the index's dimensions in main.tf.
        'queries': [{'datapoint': {'featureVector': [0.1, 0.2]}, 'neighborCount': 1}],
    }
    for _ in range(calls):
        resp = session.post(url, json=body, timeout=30)
        resp.raise_for_status()


@terraform('vertexai_index_endpoint', scope='session')
def test_vertexai_index_endpoint_query(test, vertexai_index_endpoint):
    suffix = vertexai_index_endpoint.resources['random_id']['suffix']['hex']
    session_factory = test.replay_flight_data('vertexai_index_endpoint_query')
    policy = test.load_policy(
        {
            'name': 'vertexai-index-endpoint-query',
            'resource': 'gcp.vertex-ai-index-endpoint',
            'query': [{'location': 'us-central1'}],
            'filters': [
                {'type': 'value', 'key': 'displayName', 'op': 'regex',
                 'value': f'c7n-test-.*-{suffix}'},
            ],
        },
        session_factory=session_factory,
    )

    resources = policy.run()

    tf_endpoints = vertexai_index_endpoint.resources['google_vertex_ai_index_endpoint']
    tf_deployed = vertexai_index_endpoint.resources[
        'google_vertex_ai_index_endpoint_deployed_index']
    deployed = {
        r['name'].split('/')[-1]: [d['id'] for d in r.get('deployedIndexes', [])]
        for r in resources
    }
    assert deployed == {
        tf_endpoints['busy']['name']: [tf_deployed['busy']['deployed_index_id']],
        tf_endpoints['idle']['name']: [tf_deployed['idle']['deployed_index_id']],
        tf_endpoints['empty']['name']: [],
    }
    assert sorted(policy.resource_manager.get_urns(resources)) == sorted(
        f'gcp:aiplatform:us-central1:{e["project"]}:index-endpoint/{e["name"]}'
        for e in tf_endpoints.values())


@terraform('vertexai_index_endpoint', scope='session')
def test_vertexai_index_endpoint_get_resource(test, vertexai_index_endpoint):
    endpoint = vertexai_index_endpoint.resources['google_vertex_ai_index_endpoint']['busy']
    session_factory = test.replay_flight_data('vertexai_index_endpoint_get_resource')
    policy = test.load_policy(
        {'name': 'vertexai-index-endpoint-get', 'resource': 'gcp.vertex-ai-index-endpoint'},
        session_factory=session_factory)

    resource = policy.resource_manager.get_resource({'resourceName': endpoint['id']})

    # The API names resources by project number, Terraform by project id.
    assert resource['name'].endswith(f'/indexEndpoints/{endpoint["name"]}')
    assert resource['displayName'] == endpoint['display_name']


@terraform('vertexai_index_endpoint', scope='session')
def test_vertexai_index_endpoint_metrics(test, vertexai_index_endpoint):
    """Select the endpoint that is deployed but never queried.

    Recording this test queries the busy endpoint, then polls Cloud
    Monitoring until ``request_count`` shows up for it.
    """
    resources = vertexai_index_endpoint.resources
    suffix = resources['random_id']['suffix']['hex']
    busy = resources['google_vertex_ai_index_endpoint']['busy']
    idle = resources['google_vertex_ai_index_endpoint']['idle']
    metric_type = 'aiplatform.googleapis.com/matching_engine/query/request_count'
    queries = 5
    session_factory = test.replay_flight_data('vertexai_index_endpoint_metrics')

    if test.recording:
        sent_at = datetime.now(timezone.utc).replace(microsecond=0)
        _query_index_endpoint(
            busy,
            resources['google_vertex_ai_index_endpoint_deployed_index']['busy'][
                'deployed_index_id'],
            calls=queries)
        _wait_for_metric(
            busy['project'],
            f'metric.type = "{metric_type}" AND '
            f'resource.labels.index_endpoint_id = "{busy["name"]}"',
            min_total=queries,
            since=sent_at)

    policy = test.load_policy(
        {
            'name': 'vertexai-index-endpoint-metrics',
            'resource': 'gcp.vertex-ai-index-endpoint',
            'query': [{'location': 'us-central1'}],
            'filters': [
                {'type': 'value', 'key': 'displayName', 'op': 'regex',
                 'value': f'c7n-test-.*-{suffix}'},
                {'type': 'value', 'key': 'deployedIndexes', 'value': 'not-null'},
                {
                    'type': 'metrics',
                    'name': metric_type,
                    'aligner': 'ALIGN_SUM',
                    'reducer': 'REDUCE_SUM',
                    'group-by-fields': ['resource.labels.index_endpoint_id'],
                    'days': 1,
                    'op': 'lte',
                    'value': 0,
                    'missing-value': 0,
                },
            ],
        },
        session_factory=session_factory,
    )

    matched = policy.run()

    assert [r['name'].split('/')[-1] for r in matched] == [idle['name']]
    # The busy endpoint is filtered out, so read its count off the filter.
    busy_series = policy.resource_manager.filters[-1].resource_metric_dict[busy['name']]
    assert busy_series['points'][0]['value']['int64Value'] == str(queries)


def test_vertexai_index_endpoint_metrics_invalid_metric_key(test):
    with pytest.raises(
        FilterValidationError,
        match="metric-key 'metric.labels.deployed_index_id' not supported",
    ):
        test.load_policy({
            'name': 'vertexai-index-endpoint-invalid-metric-key',
            'resource': 'gcp.vertex-ai-index-endpoint',
            'filters': [
                {
                    'type': 'metrics',
                    'name': 'aiplatform.googleapis.com/matching_engine/query/request_count',
                    'metric-key': 'metric.labels.deployed_index_id',
                    'op': 'greater-than',
                    'value': 0,
                },
            ],
        }, validate=True)


# Custom Job Tests

@pytest.fixture
def create_custom_job(test):
    """Create short-lived Vertex AI Custom Jobs for a test, and clean them up after.

    Yields a function ``(display_name, command, *args)`` that creates a
    Custom Job running the given command in a small public container. Every
    job created is cancelled and deleted after the test completes.
    """
    jobs = VertexAIJobs(test, 'projects.locations.customJobs')

    def _create_job(display_name, command, *args):
        return jobs.create({
            'displayName': display_name,
            'jobSpec': {
                'workerPoolSpecs': [{
                    'machineSpec': {'machineType': 'n1-standard-4'},
                    'replicaCount': 1,
                    'containerSpec': {
                        'imageUri': 'gcr.io/google.com/cloudsdktool/cloud-sdk:slim',
                        'command': [command],
                        'args': list(args)
                    }
                }]
            }
        })

    try:
        yield _create_job
    finally:
        jobs.cleanup()


@terraform('vertexai_custom_job', scope='module')
def test_vertexai_custom_job_query(test, vertexai_custom_job, create_custom_job):
    """Test creating, listing, filtering, and generating URNs for a Custom Job.

    Creates a short-lived Custom Job using a public container image, then
    verifies it can be enumerated and filtered on via a standard value filter.
    """
    display_name = vertexai_custom_job.outputs['job_display_name']['value']

    test.session_factory = test.replay_flight_data('vertexai_custom_job_query')

    create_custom_job(display_name, 'echo', 'hello from c7n test')

    policy = test.load_policy(
        {'name': 'vertexai-custom-job-query',
         'resource': 'gcp.vertex-ai-custom-job',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value',
              'key': 'displayName',
              'value': display_name}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['displayName'] == display_name

    urns = policy.resource_manager.get_urns(resources)
    assert len(urns) == 1
    assert urns[0].startswith('gcp:aiplatform:us-central1:')
    assert ':custom-job/' in urns[0]


@terraform('vertexai_custom_job', scope='module')
def test_vertexai_custom_job_cancel_and_delete(test, vertexai_custom_job, create_custom_job):
    """Test cancelling and deleting a Custom Job via the c7n actions.

    Creates a long-running Custom Job, cancels it via the ``cancel`` action,
    waits for it to reach a terminal state, then deletes it via the
    ``delete`` action and verifies it's gone.
    """
    display_name = vertexai_custom_job.outputs['job_display_name']['value'] + '-lifecycle'

    test.session_factory = test.replay_flight_data('vertexai_custom_job_cancel_and_delete')

    result = create_custom_job(display_name, 'sleep', '120')
    job_name = result['name']

    cancel_policy = test.load_policy(
        {'name': 'vertexai-custom-job-cancel',
         'resource': 'gcp.vertex-ai-custom-job',
         'query': [{'location': 'us-central1'}],
         'filters': [{'type': 'value', 'key': 'name', 'value': job_name}],
         'actions': [{'type': 'cancel'}]},
        session_factory=test.session_factory)

    resources = cancel_policy.run()
    assert len(resources) == 1
    assert resources[0]['name'] == job_name

    client = test.session_factory().client(
        'aiplatform', 'v1', 'projects.locations.customJobs',
        client_options=ClientOptions(
            api_endpoint='https://us-central1-aiplatform.googleapis.com'))

    job = VertexAIJobs(test, 'projects.locations.customJobs').poll_terminal_state(
        client, job_name)
    assert job is not None
    assert job['state'] == 'JOB_STATE_CANCELLED'

    delete_policy = test.load_policy(
        {'name': 'vertexai-custom-job-delete',
         'resource': 'gcp.vertex-ai-custom-job',
         'query': [{'location': 'us-central1'}],
         'filters': [{'type': 'value', 'key': 'name', 'value': job_name}],
         'actions': [{'type': 'delete'}]},
        session_factory=test.session_factory)

    resources = delete_policy.run()
    assert len(resources) == 1

    with pytest.raises(HttpError):
        client.execute_query('get', {'name': job_name})


@terraform('vertexai_custom_job', scope='module')
def test_vertexai_custom_job_field_filters(test, vertexai_custom_job, create_custom_job):
    """Test filtering Custom Jobs on the fields called out in the feature request.

    Covers ``state``, ``createTime``, ``labels``, and nested
    ``jobSpec.workerPoolSpecs[].machineSpec`` accelerator fields, all via the
    standard value filter.
    """
    display_name = vertexai_custom_job.outputs['job_display_name']['value'] + '-filters'

    test.session_factory = test.replay_flight_data('vertexai_custom_job_field_filters')

    result = create_custom_job(display_name, 'echo', 'hello from c7n test')
    job_name = result['name']

    policy = test.load_policy(
        {'name': 'vertexai-custom-job-field-filters',
         'resource': 'gcp.vertex-ai-custom-job',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value', 'key': 'name', 'value': job_name},
             {'type': 'value', 'key': 'state', 'op': 'in',
              'value': ['JOB_STATE_PENDING', 'JOB_STATE_QUEUED']},
             # Using a very big number because time advances and we only
             # care here that we can make the query.
             {'type': 'value', 'key': 'createTime', 'value_type': 'age',
              'op': 'less-than', 'value': 99999},
             {'type': 'value', 'key': 'labels.env', 'value': 'absent'},
             # This job has no accelerators; assert that the nested
             # jmespath filter expression correctly evaluates to zero,
             # rather than trivially matching (see PR #10891 review).
             {'type': 'value',
              'key': (
                  "length(jobSpec.workerPoolSpecs[?machineSpec.acceleratorType && "
                  "machineSpec.acceleratorType != 'ACCELERATOR_TYPE_UNSPECIFIED'])"),
              'op': 'eq', 'value': 0}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['name'] == job_name


@pytest.fixture
def create_hp_job(test):
    """Create short-lived Vertex AI Hyperparameter Tuning Jobs for a test.

    Yields a function ``(display_name, command, *args)`` that creates a
    single-trial Hyperparameter Tuning Job running the given command in a
    small public container. Every job created is cancelled and deleted
    after the test completes.
    """
    jobs = VertexAIJobs(test, 'projects.locations.hyperparameterTuningJobs')

    def _create_hp_job(display_name, command, *args):
        return jobs.create({
            'displayName': display_name,
            'maxTrialCount': 1,
            'parallelTrialCount': 1,
            'studySpec': {
                'metrics': [{'metricId': 'accuracy', 'goal': 'MAXIMIZE'}],
                'parameters': [{
                    'parameterId': 'lr',
                    'discreteValueSpec': {'values': [0.1, 0.2]}
                }]
            },
            'trialJobSpec': {
                'workerPoolSpecs': [{
                    'machineSpec': {'machineType': 'n1-standard-4'},
                    'replicaCount': 1,
                    'containerSpec': {
                        'imageUri': 'gcr.io/google.com/cloudsdktool/cloud-sdk:slim',
                        'command': [command],
                        'args': list(args)
                    }
                }]
            }
        })

    try:
        yield _create_hp_job
    finally:
        jobs.cleanup()


@terraform('vertexai_hyperparameter_tuning_job', scope='module')
def test_vertexai_hp_tuning_job_query(test, vertexai_hyperparameter_tuning_job, create_hp_job):
    """Test creating, listing, filtering, and generating URNs for a Hyperparameter
    Tuning Job.

    Creates a short-lived, single-trial Hyperparameter Tuning Job using a public
    container image, then verifies it can be enumerated and filtered on via a
    standard value filter.
    """
    display_name = vertexai_hyperparameter_tuning_job.outputs['job_display_name']['value']

    test.session_factory = test.replay_flight_data('vertexai_hp_tuning_job_query')

    create_hp_job(display_name, 'echo', 'hello from c7n test')

    policy = test.load_policy(
        {'name': 'vertexai-hp-tuning-job-query',
         'resource': 'gcp.vertex-ai-hyperparameter-tuning-job',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value',
              'key': 'displayName',
              'value': display_name}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['displayName'] == display_name

    urns = policy.resource_manager.get_urns(resources)
    assert len(urns) == 1
    assert urns[0].startswith('gcp:aiplatform:us-central1:')
    assert ':hyperparameter-tuning-job/' in urns[0]


@terraform('vertexai_hyperparameter_tuning_job', scope='module')
def test_vertexai_hp_tuning_job_cancel_and_delete(
        test, vertexai_hyperparameter_tuning_job, create_hp_job):
    """Test cancelling and deleting a Hyperparameter Tuning Job via the c7n actions.

    Creates a long-running Hyperparameter Tuning Job, cancels it via the
    ``cancel`` action, waits for it to reach a terminal state, then deletes it
    via the ``delete`` action and verifies it's gone.
    """
    display_name = vertexai_hyperparameter_tuning_job.outputs['job_display_name']['value'] \
        + '-lifecycle'

    test.session_factory = test.replay_flight_data('vertexai_hp_tuning_job_cancel_and_delete')

    result = create_hp_job(display_name, 'sleep', '120')
    job_name = result['name']

    cancel_policy = test.load_policy(
        {'name': 'vertexai-hp-tuning-job-cancel',
         'resource': 'gcp.vertex-ai-hyperparameter-tuning-job',
         'query': [{'location': 'us-central1'}],
         'filters': [{'type': 'value', 'key': 'name', 'value': job_name}],
         'actions': [{'type': 'cancel'}]},
        session_factory=test.session_factory)

    resources = cancel_policy.run()
    assert len(resources) == 1
    assert resources[0]['name'] == job_name

    client = test.session_factory().client(
        'aiplatform', 'v1', 'projects.locations.hyperparameterTuningJobs',
        client_options=ClientOptions(
            api_endpoint='https://us-central1-aiplatform.googleapis.com'))

    job = VertexAIJobs(test, 'projects.locations.hyperparameterTuningJobs').poll_terminal_state(
        client, job_name)
    assert job is not None
    assert job['state'] == 'JOB_STATE_CANCELLED'

    delete_policy = test.load_policy(
        {'name': 'vertexai-hp-tuning-job-delete',
         'resource': 'gcp.vertex-ai-hyperparameter-tuning-job',
         'query': [{'location': 'us-central1'}],
         'filters': [{'type': 'value', 'key': 'name', 'value': job_name}],
         'actions': [{'type': 'delete'}]},
        session_factory=test.session_factory)

    resources = delete_policy.run()
    assert len(resources) == 1

    with pytest.raises(HttpError):
        client.execute_query('get', {'name': job_name})


@pytest.mark.parametrize(
    'resource',
    ['gcp.vertex-ai-custom-job', 'gcp.vertex-ai-hyperparameter-tuning-job',
     'gcp.vertex-ai-tuning-job'],
    )
def test_vertexai_job_cancel_skips_non_cancellable_states(test, resource):
    """The cancel action skips jobs that aren't in a cancellable state."""
    policy = test.load_policy(
        {'name': 'vertexai-job-cancel',
         'resource': resource,
         'actions': [{'type': 'cancel'}]})

    running = {'name': 'running', 'state': 'JOB_STATE_RUNNING'}
    action = policy.resource_manager.actions[0]
    assert action.filter_resources([
        running,
        {'name': 'succeeded', 'state': 'JOB_STATE_SUCCEEDED'},
        {'name': 'cancelled', 'state': 'JOB_STATE_CANCELLED'},
        {'name': 'cancelling', 'state': 'JOB_STATE_CANCELLING'},
        ]) == [running]


@terraform('vertexai_hyperparameter_tuning_job', scope='module')
def test_vertexai_hp_tuning_job_field_filters(
        test, vertexai_hyperparameter_tuning_job, create_hp_job):
    """Test filtering Hyperparameter Tuning Jobs on the fields called out in the
    feature request.

    Covers ``parallelTrialCount``, ``maxTrialCount``, ``state``, ``createTime``,
    and ``labels``, all via the standard value filter.
    """
    display_name = vertexai_hyperparameter_tuning_job.outputs['job_display_name']['value'] \
        + '-filters'

    test.session_factory = test.replay_flight_data('vertexai_hp_tuning_job_field_filters')

    result = create_hp_job(display_name, 'echo', 'hello from c7n test')
    job_name = result['name']

    policy = test.load_policy(
        {'name': 'vertexai-hp-tuning-job-field-filters',
         'resource': 'gcp.vertex-ai-hyperparameter-tuning-job',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value', 'key': 'name', 'value': job_name},
             {'type': 'value', 'key': 'parallelTrialCount', 'value': 1},
             {'type': 'value', 'key': 'maxTrialCount', 'value': 1},
             {'type': 'value', 'key': 'state', 'op': 'in',
              'value': ['JOB_STATE_PENDING', 'JOB_STATE_QUEUED']},
             # Using a very big number because time advances and we only
             # care here that we can make the query.
             {'type': 'value', 'key': 'createTime', 'value_type': 'age',
              'op': 'less-than', 'value': 99999},
             {'type': 'value', 'key': 'labels.env', 'value': 'absent'}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['name'] == job_name


def test_vertexai_metadata_store_artifact_resource_registered(test):
    """Test that gcp.vertex-ai-metadata-store-artifact resolves as a resource type."""
    policy = test.load_policy(
        {'name': 'vertexai-metadata-store-artifact-check',
         'resource': 'gcp.vertex-ai-metadata-store-artifact'})
    assert policy.resource_manager.resource_type.component == (
        'projects.locations.metadataStores.artifacts')


def test_vertexai_metadata_store_artifact_get_urns(test):
    policy = test.load_policy(
        {'name': 'vertexai-metadata-store-artifact-urns',
         'resource': 'gcp.vertex-ai-metadata-store-artifact'})
    artifacts = [
        {'name': ('projects/cloud-custodian/locations/us-central1/'
                  'metadataStores/store-a/artifacts/labeled')},
        {'name': ('projects/cloud-custodian/locations/us-central1/'
                  'metadataStores/store-b/artifacts/labeled')},
        ]

    assert policy.resource_manager.resource_type.get_urns(
        artifacts,
        'cloud-custodian',
        ) == [
            ('gcp:aiplatform:us-central1:cloud-custodian:'
             'metadata-store-artifact/store-a/labeled'),
            ('gcp:aiplatform:us-central1:cloud-custodian:'
             'metadata-store-artifact/store-b/labeled'),
            ]


def test_vertexai_metadata_store_artifact_skips_client_without_stores(test):
    policy = test.load_policy(
        {'name': 'vertexai-metadata-store-artifact-empty-location',
         'resource': 'gcp.vertex-ai-metadata-store-artifact'})
    manager = policy.resource_manager
    session = Mock()
    session.get_default_project.return_value = 'cloud-custodian'
    location_manager = Mock()
    location_manager.resources.return_value = [{'name': 'us-central1'}]
    store_client = Mock()
    store_client.execute_paged_query.return_value = [{}]

    with (
        patch('c7n_gcp.resources.vertexai.local_session', return_value=session),
        patch.object(
            manager,
            'get_resource_manager',
            return_value=location_manager,
            ),
        patch.object(
            manager,
            'get_location_client',
            return_value=store_client,
            ) as get_location_client,
        ):
        resources = manager._fetch_resources({})

    assert resources == []
    get_location_client.assert_called_once_with(
        session,
        'us-central1',
        'projects.locations.metadataStores',
        )


def test_vertexai_metadata_store_artifact_continues_after_disabled_store_error(
    test,
    caplog,
):
    policy = test.load_policy(
        {'name': 'vertexai-metadata-store-artifact-disabled-location',
         'resource': 'gcp.vertex-ai-metadata-store-artifact'})
    manager = policy.resource_manager
    session = Mock()
    session.get_default_project.return_value = 'cloud-custodian'
    location_manager = Mock()
    location_manager.resources.return_value = [
        {'name': 'us-east1'},
        {'name': 'us-central1'},
        ]
    disabled_store_client = Mock()
    disabled_store_client.execute_paged_query.side_effect = _make_http_error(
        403,
        'Vertex AI API is disabled in us-east1',
        'accessNotConfigured',
        )
    store_client = Mock()
    store_client.execute_paged_query.return_value = [
        {'metadataStores': [{'name': 'store-name'}]},
        ]
    artifact = {
        'name': ('projects/cloud-custodian/locations/us-central1/'
                 'metadataStores/store-name/artifacts/artifact-id'),
        }
    artifact_client = Mock()
    artifact_client.execute_paged_query.return_value = [
        {'artifacts': [artifact]},
        ]

    with (
        patch('c7n_gcp.resources.vertexai.local_session', return_value=session),
        patch.object(
            manager,
            'get_resource_manager',
            return_value=location_manager,
            ),
        patch.object(
            manager,
            'get_location_client',
            side_effect=[disabled_store_client, store_client, artifact_client],
            ),
        caplog.at_level(logging.WARNING),
        ):
        resources = manager._fetch_resources({})

    assert [resource['name'] for resource in resources] == [artifact['name']]
    assert 'Vertex AI API is disabled in us-east1' in caplog.text


def test_vertexai_metadata_store_artifact_continues_after_disabled_artifact_error(
    test,
    caplog,
):
    policy = test.load_policy(
        {'name': 'vertexai-metadata-store-artifact-disabled-store',
         'resource': 'gcp.vertex-ai-metadata-store-artifact'})
    manager = policy.resource_manager
    session = Mock()
    session.get_default_project.return_value = 'cloud-custodian'
    location_manager = Mock()
    location_manager.resources.return_value = [{'name': 'us-central1'}]
    store_client = Mock()
    store_client.execute_paged_query.return_value = [
        {'metadataStores': [
            {'name': 'disabled-store'},
            {'name': 'available-store'},
            ]},
        ]
    artifact = {
        'name': ('projects/cloud-custodian/locations/us-central1/'
                 'metadataStores/available-store/artifacts/artifact-id'),
        }
    artifact_client = Mock()
    artifact_client.execute_paged_query.side_effect = [
        _make_http_error(
            403,
            'Vertex AI API is disabled for disabled-store',
            'accessNotConfigured',
            ),
        [{'artifacts': [artifact]}],
        ]

    with (
        patch('c7n_gcp.resources.vertexai.local_session', return_value=session),
        patch.object(
            manager,
            'get_resource_manager',
            return_value=location_manager,
            ),
        patch.object(
            manager,
            'get_location_client',
            side_effect=[store_client, artifact_client],
            ),
        caplog.at_level(logging.WARNING),
        ):
        resources = manager._fetch_resources({})

    assert [resource['name'] for resource in resources] == [artifact['name']]
    assert 'Vertex AI API is disabled for disabled-store' in caplog.text


def test_vertexai_metadata_store_artifact_propagates_other_http_errors(test):
    policy = test.load_policy(
        {'name': 'vertexai-metadata-store-artifact-api-error',
         'resource': 'gcp.vertex-ai-metadata-store-artifact'})
    manager = policy.resource_manager
    session = Mock()
    session.get_default_project.return_value = 'cloud-custodian'
    location_manager = Mock()
    location_manager.resources.return_value = [{'name': 'us-central1'}]
    store_client = Mock()
    error = _make_http_error(500, 'Vertex AI backend failure')
    store_client.execute_paged_query.side_effect = error

    with (
        patch('c7n_gcp.resources.vertexai.local_session', return_value=session),
        patch.object(
            manager,
            'get_resource_manager',
            return_value=location_manager,
            ),
        patch.object(
            manager,
            'get_location_client',
            return_value=store_client,
            ),
        pytest.raises(HttpError) as raised,
        ):
        manager._fetch_resources({})

    assert raised.value is error


@terraform('vertexai_metadata_store', scope='module')
def test_vertexai_metadata_store_artifact_filtering(test, vertexai_metadata_store):
    """Test aggregation and filtering across Metadata Stores.

    Creates one artifact in each Terraform-provisioned store. Both use the
    same store-scoped artifact ID; one is labeled and the other is not.
    """
    test.session_factory = test.replay_flight_data('va_artifact')

    project = test.session_factory().get_default_project()
    store_ids = [
        vertexai_metadata_store[
            'google_vertex_ai_metadata_store.central_a.name'],
        vertexai_metadata_store[
            'google_vertex_ai_metadata_store.central_b.name'],
        ]
    store_names = [
        f'projects/{project}/locations/us-central1/metadataStores/{store_id}'
        for store_id in store_ids
        ]

    artifacts = VertexAIMetadataStoreArtifacts(test)
    test.addCleanup(artifacts.cleanup)
    if test.recording:
        artifacts.create(
            store_names[0],
            'artifact',
            'c7n-test-artifact-labeled',
            {'owner': 'c7n'},
            )
        artifacts.create(
            store_names[1],
            'artifact',
            'c7n-test-artifact-unlabeled',
            )

    policy = test.load_policy(
        {'name': 'vertex-ai-artifacts-missing-owner-label',
         'resource': 'gcp.vertex-ai-metadata-store-artifact',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value', 'key': 'displayName', 'op': 'glob', 'value': 'c7n-test-artifact-*'}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()
    assert len(resources) == 2
    assert {
        resource['name'].split('/')[5]
        for resource in resources
        } == set(store_ids)
    assert len(set(policy.resource_manager.get_urns(resources))) == 2

    unlabeled = [r for r in resources if 'owner' not in r.get('labels', {})]
    labeled = [r for r in resources if r.get('labels', {}).get('owner') == 'c7n']
    assert len(labeled) == 1
    assert len(unlabeled) == 1

    policy = test.load_policy(
        {'name': 'vertex-ai-artifacts-missing-owner-label',
         'resource': 'gcp.vertex-ai-metadata-store-artifact',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value', 'key': 'displayName', 'op': 'glob', 'value': 'c7n-test-artifact-*'},
             {'type': 'value', 'key': 'labels.owner', 'value': 'absent'}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['displayName'] == 'c7n-test-artifact-unlabeled'

# The query block reaches the API as request parameters, and flight data
# cannot see that. recorder.py keys a fixture on method, host and path, with
# the query string dropped, and stores only the response, so a replay test
# passes whether or not a parameter was sent. These capture the call instead.


class _StubClient:

    def __init__(self, calls, component=None, pages=None):
        self.calls = calls
        self.component = component
        self.pages = pages or [{}]

    def execute_paged_query(self, verb, params):
        self.calls.append((self.component, verb, dict(params)))
        yield from self.pages


def _capture_calls(test, policy_data, pages_for=None):
    """Run a policy against stub clients and return the calls it made.

    Goes through resources() rather than _fetch_resources, so the real
    location manager runs and the cache key and region fan-out are live.
    """
    calls = []
    policy = test.load_policy(policy_data)

    def client(session, location, component):
        return _StubClient(calls, component, pages_for and pages_for(component))

    with patch('c7n_gcp.resources.vertexai.local_session') as session:
        session.return_value.get_default_project.return_value = 'test-project'
        with patch.object(
                policy.resource_manager, 'get_location_client', side_effect=client):
            policy.resource_manager.resources()
    return calls


def test_vertexai_query_params_reach_the_api(test):
    """Every key but location is a request parameter for the list call."""
    calls = _capture_calls(
        test,
        {'name': 'vertexai-custom-job-params',
         'resource': 'gcp.vertex-ai-custom-job',
         'query': [
             {'location': 'us-central1'},
             {'filter': 'state="JOB_STATE_FAILED"'}]})

    assert len(calls) == 1
    _, verb, params = calls[0]
    assert verb == 'list'
    assert params['filter'] == 'state="JOB_STATE_FAILED"'
    assert params['parent'].endswith('/locations/us-central1')
    assert set(params) == {'filter', 'parent'}


def test_vertexai_query_without_params_sends_only_parent(test):
    calls = _capture_calls(
        test,
        {'name': 'vertexai-custom-job-no-params',
         'resource': 'gcp.vertex-ai-custom-job',
         'query': [{'location': 'us-central1'}]})

    assert len(calls) == 1
    assert set(calls[0][2]) == {'parent'}


def test_vertexai_query_params_reach_every_location(test):
    """A multi-region enumerator has to carry the query into each region,
    otherwise the unfiltered ones quietly return everything.
    """
    calls = _capture_calls(
        test,
        {'name': 'vertexai-custom-job-every-location',
         'resource': 'gcp.vertex-ai-custom-job',
         'query': [
             {'location': 'us-central1'},
             {'location': 'us-east1'},
             {'filter': 'state="JOB_STATE_FAILED"'}]})

    assert len(calls) == 2
    assert all(p['filter'] == 'state="JOB_STATE_FAILED"' for _, _, p in calls)
    assert {p['parent'].rsplit('/', 1)[-1] for _, _, p in calls} == {
        'us-central1', 'us-east1'}


def test_vertexai_filter_only_query_reaches_all_regions(test):
    """A query naming no location still enumerates every region, and each
    one carries the filter.
    """
    with open(VERTEXAI_REGION_DATA_PATH) as fh:
        region_count = len(json.load(fh))

    calls = _capture_calls(
        test,
        {'name': 'vertexai-custom-job-filter-only',
         'resource': 'gcp.vertex-ai-custom-job',
         'query': [{'filter': 'state="JOB_STATE_FAILED"'}]})

    assert len(calls) == region_count
    assert all(p['filter'] == 'state="JOB_STATE_FAILED"' for _, _, p in calls)


def test_vertexai_artifact_query_params_reach_the_artifact_call(test):
    """Artifacts enumerate through their own fetch, and metadataStores.list
    accepts none of these parameters.
    """
    # two stores, so forwarding the filter to only the first one fails here
    stores_page = [{'metadataStores': [
        {'name': 'projects/p/locations/us-central1/metadataStores/default'},
        {'name': 'projects/p/locations/us-central1/metadataStores/second'}]}]

    calls = _capture_calls(
        test,
        {'name': 'vertexai-artifact-filter',
         'resource': 'gcp.vertex-ai-metadata-store-artifact',
         'query': [
             {'location': 'us-central1'},
             {'filter': 'display_name="keep"'}]},
        pages_for=lambda component: (
            stores_page if component.endswith('metadataStores') else [{}]))

    stores = [p for c, _, p in calls if c.endswith('metadataStores')]
    artifacts = [p for c, _, p in calls if c.endswith('artifacts')]

    assert len(stores) == 1
    assert set(stores[0]) == {'parent'}

    assert len(artifacts) == 2
    assert [a['filter'] for a in artifacts] == ['display_name="keep"'] * 2
    assert sorted(a['parent'] for a in artifacts) == [
        'projects/p/locations/us-central1/metadataStores/default',
        'projects/p/locations/us-central1/metadataStores/second']


def test_vertexai_query_cache_key_varies(test):
    """get_cache_key carries no policy name and no region, so whatever the
    query resolves to is the only thing separating two policies.
    """

    # c7n/cache.py keys on pickle bytes, not dict equality
    def cache_key(query, **config):
        policy = test.load_policy(
            {'name': 'vertexai-custom-job-cache-key',
             'resource': 'gcp.vertex-ai-custom-job',
             'query': query},
            config=config or None)
        manager = policy.resource_manager
        return pickle.dumps(manager.get_cache_key(manager.get_resource_query()))

    central = [{'location': 'us-central1'}]
    east = [{'location': 'us-east1'}]
    failed = 'state="JOB_STATE_FAILED"'
    running = 'state="JOB_STATE_RUNNING"'

    assert cache_key(central) == cache_key(central)
    assert cache_key(central) != cache_key(east)
    assert cache_key(central) != cache_key(central + [{'filter': failed}])

    # the filter VALUE has to reach the key, not just its presence
    assert (cache_key(central + [{'filter': failed}])
            != cache_key(central + [{'filter': running}]))

    # and so does a region that came from -r rather than from the query
    only_filter = [{'filter': failed}]
    assert (cache_key(only_filter, regions=['us-central1'])
            != cache_key(only_filter, regions=['us-east1']))


@pytest.mark.parametrize('query,expected', [
    ([{'filter': None}], 'non-empty string'),
    ([{'filter': ''}], 'non-empty string'),
    ([{'filter': '   '}], 'non-empty string'),
    ([{'filter': {'state': 'x'}}], 'non-empty string'),
    ([{'filter': ['a', 'b']}], 'non-empty string'),
    ([{'location': 'us-central-1'}], 'not a Vertex AI region'),
    ([{'location': 'US-CENTRAL1'}], 'not a Vertex AI region'),
    ([{'location': None}], 'non-empty string'),
    ([{'location': ['us-central1']}], 'non-empty string'),
])
def test_vertexai_query_rejects_bad_value(test, query, expected):
    """See _validate_query_value, an empty filter is the dangerous one."""
    with pytest.raises(PolicyValidationError) as caught:
        test.load_policy(
            {'name': 'vertexai-custom-job-bad-value',
             'resource': 'gcp.vertex-ai-custom-job',
             'query': query})
    assert expected in str(caught.value)


def test_vertexai_query_accepts_good_values(test):
    policy = test.load_policy(
        {'name': 'vertexai-custom-job-good-values',
         'resource': 'gcp.vertex-ai-custom-job',
         'query': [
             {'location': 'us-central1'},
             {'filter': 'create_time>"2026-11-01T00:00:00Z"'}]})

    assert policy.resource_manager.get_resource_query() == {
        'filter': 'create_time>"2026-11-01T00:00:00Z"'}


@pytest.mark.parametrize('param,value', [
    ('pageSize', 50),
    ('readMask', 'displayName'),
    ('parent', 'projects/p/locations/us-central1'),
    ('pageToken', 'abc'),
    ('orderBy', 'create_time desc'),
    ('gdcZone', 'us-central1-a'),
    ('locations', 'us-central1'),   # the typo that silently widened to all
])
def test_vertexai_query_rejects_keys_outside_the_allowlist(test, param, value):
    """The list method takes most of these and a policy still may not.

    parent and pageToken belong to c7n, the rest cannot narrow a result set
    or would drop fields the actions need, and a near miss like locations
    used to widen one region into every region.
    """
    with pytest.raises(PolicyValidationError) as caught:
        test.load_policy(
            {'name': 'vertexai-endpoint-unexposed-param',
             'resource': 'gcp.vertex-ai-endpoint',
             'query': [{param: value}]})
    assert f"got ['{param}']" in str(caught.value)


@pytest.mark.parametrize('query', ['us-central1', ['us-central1'], [None]])
def test_vertexai_query_rejects_non_object_entries(test, query):
    """set() over a string names every character, so guard the shape first.

    The core schema catches this before validate under the cli, but a policy
    built in process does not go through it.
    """
    with pytest.raises(PolicyValidationError) as caught:
        test.load_policy(
            {'name': 'vertexai-custom-job-bad-shape',
             'resource': 'gcp.vertex-ai-custom-job',
             'query': query},
            validate=False)
    assert 'objects' in str(caught.value)


def test_vertexai_query_rejects_mixed_location_entry(test):
    """A filter beside a location reads as scoping that one region.

    It is not. get_resource_query flattens every entry into one dict, so the
    filter goes to all of them. Reject the shape rather than honour a
    reading the API cannot support.
    """
    with pytest.raises(PolicyValidationError) as caught:
        test.load_policy(
            {'name': 'vertexai-custom-job-mixed-entry',
             'resource': 'gcp.vertex-ai-custom-job',
             'query': [
                 {'location': 'us-central1', 'filter': 'state="JOB_STATE_FAILED"'},
                 {'location': 'us-east1'}]})
    assert 'mixes location' in str(caught.value)


def test_vertexai_query_rejects_repeated_param(test):
    with pytest.raises(PolicyValidationError) as caught:
        test.load_policy(
            {'name': 'vertexai-custom-job-two-filters',
             'resource': 'gcp.vertex-ai-custom-job',
             'query': [
                 {'filter': 'state="JOB_STATE_FAILED"'},
                 {'filter': 'display_name="x"'}]})
    assert 'more than once' in str(caught.value)


def test_vertexai_query_param_rejected_in_event_mode(test):
    """get_resource serves event modes and never sees the query, so a
    filter there would silently apply in pull mode only.
    """
    with pytest.raises(PolicyValidationError) as caught:
        test.load_policy(
            {'name': 'vertexai-custom-job-event-filter',
             'resource': 'gcp.vertex-ai-custom-job',
             'mode': {
                 'type': 'gcp-audit',
                 'methods': [
                     'google.cloud.aiplatform.v1.JobService.CreateCustomJob']},
             'query': [{'filter': 'state="JOB_STATE_FAILED"'}]})
    assert 'gcp-audit' in str(caught.value)


def test_vertexai_location_only_query_allowed_in_event_mode(test):
    """location is c7n's own key, not a request parameter, so it stays legal."""
    policy = test.load_policy(
        {'name': 'vertexai-custom-job-event-location',
         'resource': 'gcp.vertex-ai-custom-job',
         'mode': {
             'type': 'gcp-audit',
             'methods': ['google.cloud.aiplatform.v1.JobService.CreateCustomJob']},
         'query': [{'location': 'us-central1'}]})

    assert policy.resource_manager.get_resource_query() is None


def test_vertexai_query_param_allowed_in_periodic_mode(test):
    """gcp-periodic runs PullMode, so the query does reach the list call."""
    policy = test.load_policy(
        {'name': 'vertexai-custom-job-periodic-filter',
         'resource': 'gcp.vertex-ai-custom-job',
         'mode': {
             'type': 'gcp-periodic',
             'schedule': '0 * * * *',
             'service-account': 'c7n@cloud-custodian.iam.gserviceaccount.com'},
         'query': [{'filter': 'state="JOB_STATE_FAILED"'}]})

    assert policy.resource_manager.get_resource_query() == {
        'filter': 'state="JOB_STATE_FAILED"'}


def test_vertexai_query_params_match_the_api():
    """Every declared query param has to be one the client will accept.

    The stub clients above accept any keyword, so nothing else catches a
    resource declaring a parameter its list method does not take. That would
    surface as a TypeError from googleapiclient part way through a real run.
    A wrong value type raises ValueError, which still proves the name is good.
    """
    service = discovery.build(
        'aiplatform', 'v1', static_discovery=True,
        credentials=AnonymousCredentials(), cache_discovery=False)

    assert not set(VertexAITypeInfo.query_params) & {'parent', 'pageToken'}, (
        'the shared floor lets a policy set a parameter c7n owns')

    checked = 0
    for name, klass in sorted(resources.items()):
        if not (isinstance(klass, type)
                and issubclass(klass, VertexAIQueryManager)):
            continue
        checked += 1

        segments = klass.resource_type.component.split('.')
        component = service
        for segment in segments:
            component = getattr(component, segment)()

        # each nesting level adds a segment to the parent, and the generated
        # method checks it against a pattern before it checks anything else
        parent = '/'.join(f'{segment}/x' for segment in segments[:-1])

        declared = set(klass.resource_type.query_params)
        assert not declared & {'parent', 'pageToken'}, (
            f'gcp.{name} lets a policy set a parameter c7n owns')

        for param in declared:
            try:
                component.list(parent=parent, **{param: 1})
            except TypeError as error:
                raise AssertionError(
                    f'gcp.{name} declares {param!r}, which '
                    f'{klass.resource_type.component}.list rejects') from error
            except ValueError:
                pass

    # an empty registry would walk the loop zero times and pass
    assert checked, 'no Vertex AI query managers were checked'


@pytest.fixture
def create_tuning_job(test):
    """Create short-lived Vertex AI Tuning Jobs for a test.

    Yields a function ``(display_name, training_data_uri, **job_fields)``
    that starts a single-epoch supervised fine-tuning job on a small Gemini
    model. Extra keyword arguments (e.g. ``labels``, ``serviceAccount``) are
    added to the job body. Tuning Jobs have no delete API, so every job
    created is only cancelled after the test completes.
    """
    jobs = VertexAIJobs(test, 'projects.locations.tuningJobs', deletable=False)

    def _create_tuning_job(display_name, training_data_uri, **job_fields):
        job_spec = {
            'baseModel': 'gemini-2.5-flash-lite',
            'tunedModelDisplayName': display_name,
            'supervisedTuningSpec': {
                'trainingDatasetUri': training_data_uri,
                'hyperParameters': {'epochCount': 1},
            },
            **job_fields
        }
        # The Tuning Service Agent's grant on a custom service account can
        # take several minutes to propagate after the Terraform apply, and
        # until then create is rejected. Retry that rejection only.
        attempts = 10
        print(f'\nCreating tuning job {display_name}...')
        for attempt in range(1, attempts + 1):
            try:
                job = jobs.create(job_spec)
            except HttpError as e:
                if 'serviceAccountTokenCreator' not in str(e) or attempt == attempts:
                    raise
                print(f'  Attempt {attempt}/{attempts}: waiting on service account '
                      f'IAM propagation, retrying in 30 seconds...')
                if test.recording:
                    time.sleep(30)
                continue
            print(f'  Attempt {attempt}/{attempts}: created {job["name"]}')
            return job

    try:
        yield _create_tuning_job
    finally:
        jobs.cleanup()


def tuning_job_client(test):
    return test.session_factory().client(
        'aiplatform', 'v1', 'projects.locations.tuningJobs',
        client_options=ClientOptions(
            api_endpoint='https://us-central1-aiplatform.googleapis.com'))


@terraform('vertexai_tuning_job', scope='module')
def test_vertexai_tuning_job_query(test, vertexai_tuning_job, create_tuning_job):
    """Test listing, filtering, and generating URNs for a Tuning Job."""
    outputs = vertexai_tuning_job.outputs
    display_name = outputs['job_display_name']['value']

    test.session_factory = test.replay_flight_data('vertexai_tuning_job_query')

    create_tuning_job(display_name, outputs['training_data_uri']['value'])

    policy = test.load_policy(
        {'name': 'vertexai-tuning-job-query',
         'resource': 'gcp.vertex-ai-tuning-job',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value',
              'key': 'tunedModelDisplayName',
              'value': display_name}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['tunedModelDisplayName'] == display_name

    urns = policy.resource_manager.get_urns(resources)
    assert len(urns) == 1
    assert urns[0].startswith('gcp:aiplatform:us-central1:')
    assert ':tuning-job/' in urns[0]


@terraform('vertexai_tuning_job', scope='module')
def test_vertexai_tuning_job_cancel(test, vertexai_tuning_job, create_tuning_job):
    """Test cancelling a Tuning Job via the ``cancel`` action."""
    outputs = vertexai_tuning_job.outputs
    display_name = outputs['job_display_name']['value'] + '-cancel'

    test.session_factory = test.replay_flight_data('vertexai_tuning_job_cancel')

    job_name = create_tuning_job(
        display_name, outputs['training_data_uri']['value'])['name']

    policy = test.load_policy(
        {'name': 'vertexai-tuning-job-cancel',
         'resource': 'gcp.vertex-ai-tuning-job',
         'query': [{'location': 'us-central1'}],
         'filters': [{'type': 'value', 'key': 'name', 'value': job_name}],
         'actions': [{'type': 'cancel'}]},
        session_factory=test.session_factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['name'] == job_name

    job = VertexAIJobs(test, 'projects.locations.tuningJobs').poll_terminal_state(
        tuning_job_client(test), job_name, attempts=30)
    assert job is not None
    assert job['state'] == 'JOB_STATE_CANCELLED'


@terraform('vertexai_tuning_job', scope='module')
def test_vertexai_tuning_job_field_filters(test, vertexai_tuning_job, create_tuning_job):
    """Test filtering a running Tuning Job on the fields its policies use.

    Covers ``state`` and ``startTime`` (runtime limit), ``serviceAccount``
    (approved service accounts), and the ``owner``, ``dataset-id`` and
    ``data-classification`` labels (required metadata).
    """
    # Recording in a project that has never run a Tuning Job: Google only
    # creates the Tuning Service Agent on a project's first tuning job, so
    # the fixture's token creator binding fails with "does not exist".
    # Temporarily comment out ``tuning_agent_token_creator`` in the
    # Terraform fixture, record another tuning job test (e.g.
    # test_vertexai_tuning_job_cancel) to create the agent, then restore it
    # and record this test.
    outputs = vertexai_tuning_job.outputs
    display_name = outputs['job_display_name']['value'] + '-filters'
    service_account = outputs['service_account_email']['value']

    test.session_factory = test.replay_flight_data('vertexai_tuning_job_field_filters')

    job_name = create_tuning_job(
        display_name, outputs['training_data_uri']['value'],
        serviceAccount=service_account,
        labels={
            'owner': 'c7n-test',
            'dataset-id': 'c7n-addition',
            'data-classification': 'confidential',
        })['name']

    # startTime is only set once the job starts running, and the API only
    # returns serviceAccount some time after the job is created.
    job = VertexAIJobs(test, 'projects.locations.tuningJobs').poll(
        tuning_job_client(test), job_name,
        lambda job: job.get('state') == 'JOB_STATE_RUNNING' and 'serviceAccount' in job,
        attempts=60, description='to be running with its service account')
    assert job is not None
    assert job['state'] == 'JOB_STATE_RUNNING'
    assert job['serviceAccount'] == service_account

    policy = test.load_policy(
        {'name': 'vertexai-tuning-job-field-filters',
         'resource': 'gcp.vertex-ai-tuning-job',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value', 'key': 'name', 'value': job_name},
             {'type': 'value', 'key': 'state', 'value': 'JOB_STATE_RUNNING'},
             {'type': 'value', 'key': 'startTime', 'value_type': 'age',
              'op': 'greater-than', 'value': 0},
             {'type': 'value', 'key': 'serviceAccount', 'op': 'in',
              'value': [service_account]},
             {'type': 'value', 'key': 'labels.owner', 'op': 'regex',
              'value': '^[a-z0-9._@+-]+$'},
             {'type': 'value', 'key': 'labels."dataset-id"', 'op': 'regex',
              'value': '^[a-z0-9._-]+$'},
             {'type': 'value', 'key': 'labels."data-classification"', 'op': 'in',
              'value': ['public', 'private', 'confidential', 'restricted']},
         ]},
        session_factory=test.session_factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['name'] == job_name


@terraform('vertexai_tuning_job', scope='module')
def test_vertexai_tuning_job_missing_metadata(test, vertexai_tuning_job, create_tuning_job):
    """Test that a Tuning Job without labels or a service account is flagged.

    Mirrors the required-metadata and approved-service-account policies:
    absent labels fail the ``not`` blocks, and an unset ``serviceAccount``
    is ``not-in`` the approved list.
    """
    outputs = vertexai_tuning_job.outputs
    display_name = outputs['job_display_name']['value'] + '-bare'

    test.session_factory = test.replay_flight_data('vertexai_tuning_job_missing_metadata')

    job_name = create_tuning_job(
        display_name, outputs['training_data_uri']['value'])['name']

    policy = test.load_policy(
        {'name': 'vertexai-tuning-job-missing-metadata',
         'resource': 'gcp.vertex-ai-tuning-job',
         'query': [{'location': 'us-central1'}],
         'filters': [
             {'type': 'value', 'key': 'name', 'value': job_name},
             {'type': 'value', 'key': 'serviceAccount', 'op': 'not-in',
              'value': [outputs['service_account_email']['value']]},
             {'or': [
                 {'not': [{'type': 'value', 'key': 'labels.owner',
                           'op': 'regex', 'value': '^[a-z0-9._@+-]+$'}]},
                 {'not': [{'type': 'value', 'key': 'labels."dataset-id"',
                           'op': 'regex', 'value': '^[a-z0-9._-]+$'}]},
                 {'not': [{'type': 'value', 'key': 'labels."data-classification"',
                           'op': 'in',
                           'value': ['public', 'private', 'confidential', 'restricted']}]},
             ]},
         ]},
        session_factory=test.session_factory)

    resources = policy.run()
    assert len(resources) == 1
    assert resources[0]['name'] == job_name


def test_vertexai_tuning_job_unavailable_location(test, caplog):
    """A location that rejects listing Tuning Jobs is skipped, not fatal.

    me-central2 answers tuningJobs.list with a 403 even though the rest of
    Vertex AI is available there.
    """
    test.session_factory = test.replay_flight_data('vertexai_tuning_job_unavailable_location')

    policy = test.load_policy(
        {'name': 'vertexai-tuning-job-unavailable-location',
         'resource': 'gcp.vertex-ai-tuning-job',
         'query': [
             {'location': 'us-central1'},
             {'location': 'me-central2'}
         ]},
        session_factory=test.session_factory)

    resources = policy.run()

    assert resources
    assert {r['c7n:location']['name'] for r in resources} == {'us-central1'}
    assert 'tuning jobs are not available there' in caplog.text
    assert "locations/me-central2" in caplog.text


def test_vertexai_tuning_job_query_filter_reaches_the_api(test):
    """The query filter goes to tuningJobs.list rather than being dropped."""
    calls = _capture_calls(
        test,
        {'name': 'vertexai-tuning-job-filter',
         'resource': 'gcp.vertex-ai-tuning-job',
         'query': [
             {'location': 'us-central1'},
             {'filter': 'state="JOB_STATE_RUNNING"'}]})

    assert len(calls) == 1
    component, verb, params = calls[0]
    assert component == 'projects.locations.tuningJobs'
    assert verb == 'list'
    assert params['filter'] == 'state="JOB_STATE_RUNNING"'
    assert set(params) == {'filter', 'parent'}


def test_vertexai_tuning_job_permission_denied_fails(test):
    """A 403 that is not LOCATION_POLICY_VIOLATED is a real access problem,
    so the policy fails instead of reporting no tuning jobs there.
    """
    policy = test.load_policy(
        {'name': 'vertexai-tuning-job-permission-denied',
         'resource': 'gcp.vertex-ai-tuning-job',
         'query': [{'location': 'us-central1'}]})
    manager = policy.resource_manager
    session = Mock()
    session.get_default_project.return_value = 'cloud-custodian'
    location_manager = Mock()
    location_manager.resources.return_value = [{'name': 'us-central1'}]
    client = Mock()
    error = _make_http_error(
        403, "Permission 'aiplatform.tuningJobs.list' denied on resource",
        reason='forbidden')
    client.execute_paged_query.side_effect = error

    with (
        patch('c7n_gcp.resources.vertexai.local_session', return_value=session),
        patch.object(manager, 'get_resource_manager', return_value=location_manager),
        patch.object(manager, 'get_location_client', return_value=client),
        pytest.raises(HttpError) as raised,
        ):
        manager._fetch_resources({})

    assert raised.value is error
