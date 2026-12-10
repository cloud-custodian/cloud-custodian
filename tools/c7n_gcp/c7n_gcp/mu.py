# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0

import base64
import collections.abc
from collections import namedtuple
import json
import logging
import hashlib

from c7n_gcp.client import errors
from c7n.mu import generate_requirements, get_exec_options, custodian_archive as base_archive
from c7n.utils import local_session

from googleapiclient.errors import HttpError

log = logging.getLogger('c7n_gcp.mu')


OUTPUT_PACKAGE_MAP = {
    'metrics.gcp': 'google-cloud-monitoring',
    'log.gcp': 'google-cloud-logging',
    'blob.gs': 'google-cloud-storage',
}


def custodian_archive(packages=None, deps=()):
    if not packages:
        packages = []
    packages.append('c7n_gcp')
    archive = base_archive(packages)

    # Requirements are fetched server-side, which helps for binary extensions
    # but for pure python packages, if we have a local install and its
    # relatively small, it might be faster to just upload.
    #
    # note we pin requirements to the same versions installed locally.
    requirements = set()
    requirements.update((
        'boto3',
        'jmespath',
        'retrying',
        'python-dateutil',
        'pyrate-limiter',
        'google-auth',
        'google-auth-httplib2',
        'google-api-python-client'))
    requirements.update(deps)
    archive.add_contents(
        'requirements.txt',
        generate_requirements(requirements, ignore=('setuptools',), include_self=True))
    return archive


class CloudFunctionManager:

    def __init__(self, session_factory, region):
        self.session_factory = session_factory
        self.session = local_session(session_factory)
        self.client = self.session.client(
            'cloudfunctions', 'v1', 'projects.locations.functions')
        self.region = region

    def list_functions(self, prefix=None):
        """List extant cloud functions."""
        return self.client.execute_command(
            'list',
            {'parent': "projects/{}/locations/{}".format(
                self.session.get_default_project(),
                self.region)}
        ).get('functions', [])

    def remove(self, func):
        project = self.session.get_default_project()

        # delete event sources
        for e in func.events:
            e.remove(func)
        func_name = "projects/{}/locations/{}/functions/{}".format(
            project, self.region, func.name)
        try:
            return self.client.execute_command('delete', {'name': func_name})
        except errors.HttpError as e:
            if e.resp.status != 404:
                raise

    def publish(self, func):
        """publish the given function."""
        project = self.session.get_default_project()
        func_name = "projects/{}/locations/{}/functions/{}".format(
            project, self.region, func.name)
        func_info = self.get(func.name)
        source_url = None

        archive = func.get_archive()
        if not func_info or self._delta_source(archive, func_name):
            source_url = self._upload(archive, self.region)

        config = func.get_config(self.session)
        config['name'] = func_name
        if source_url:
            config['sourceUploadUrl'] = source_url

        # todo - we'll really need before() and after() for pre-provisioning of
        # resources (ie topic for function stream on create) and post provisioning (schedule
        # invocation of extant function).
        #
        # convergent event source creation
        for e in func.events:
            e.add(func)

        if func_info is None:
            log.info("creating function")
            response = self.client.execute_command(
                'create', {
                    'location': "projects/{}/locations/{}".format(
                        project, self.region),
                    'body': config})
        else:
            delta = delta_resource(func_info, config, ('httpsTrigger',))
            if not delta:
                response = None
            else:
                update_mask = ','.join(delta)
                log.info("updating function config %s", update_mask)
                response = self.client.execute_command(
                    'patch', {
                        'name': func_name,
                        'body': config,
                        'updateMask': update_mask})
        return response

    def metrics(self, funcs, start, end, period=5 * 60):
        """Get the metrics for a set of functions."""

    def logs(self, func, start, end):
        """Get the logs for a given function."""

    def get(self, func_name, qualifier=None):
        """Get the details on a given function."""
        project = self.session.get_default_project()
        func_name = "projects/{}/locations/{}/functions/{}".format(
            project, self.region, func_name)
        try:
            return self.client.execute_query('get', {'name': func_name})
        except errors.HttpError as e:
            if e.resp.status != 404:
                raise

    def _get_http_client(self, client):
        # Upload source, we need a class sans credentials as we're
        # posting to a presigned url.
        return self.client.get_http()

    def _delta_source(self, archive, func_name):
        checksum = archive.get_checksum(hasher=hashlib.md5)
        source_info = self.client.execute_command(
            'generateDownloadUrl', {'name': func_name, 'body': {}})
        http = self._get_http_client(self.client)
        source_headers, _ = http.request(source_info['downloadUrl'], 'HEAD')
        # 'x-goog-hash': 'crc32c=tIfQ9A==, md5=DqrN06/NbVGsG+3CdrVK+Q=='
        deployed_checksum = source_headers['x-goog-hash'].split(',')[-1].split('=', 1)[-1]
        modified = deployed_checksum != checksum
        log.debug("archive modified:%s checksum %r deployed checksum %r",
                  modified, checksum, deployed_checksum)
        return modified

    def _upload(self, archive, region):
        """Upload function source and return source url
        """
        # Generate source upload url
        url = self.client.execute_command(
            'generateUploadUrl',
            {'parent': 'projects/{}/locations/{}'.format(
                self.session.get_default_project(),
                region)}).get('uploadUrl')
        log.debug("uploading function code %s", url)
        http = self._get_http_client(self.client)
        headers, response = http.request(
            url, method='PUT',
            headers={
                'content-type': 'application/zip',
                'Content-Length': '%d' % archive.size,
                'x-goog-content-length-range': '0,104857600'
            },
            body=open(archive.path, 'rb')
        )
        log.info("function code uploaded")
        if headers['status'] != '200':
            raise RuntimeError("%s\n%s" % (headers, response))
        return url


def delta_resource(old_config, new_config, ignore=()):
    found = []
    for k in new_config:
        if k in ignore:
            continue
        if new_config[k] != old_config.get(k):
            found.append(k)
    return found


class CloudFunction:

    def __init__(self, func_data, archive=None):
        self.func_data = func_data
        self.archive = archive

    @property
    def name(self):
        return self.func_data['name']

    @property
    def timeout(self):
        return self.func_data.get('timeout', '60s')

    @property
    def memory_size(self):
        return self.func_data.get('memory-size', 512)

    @property
    def service_account(self):
        return self.func_data.get('service-account', None)

    @property
    def runtime(self):
        return self.func_data.get('runtime', 'python311')

    @property
    def labels(self):
        return dict(self.func_data.get('labels', {}))

    @property
    def environment(self):
        return self.func_data.get('environment', {})

    @property
    def network(self):
        return self.func_data.get('network')

    @property
    def max_instances(self):
        return self.func_data.get('max-instances')

    @property
    def events(self):
        return [e for e in self.func_data.get('events', ())]

    def get_archive(self):
        return self.archive

    def get_config(self, session):
        labels = self.labels
        labels['deployment-tool'] = 'custodian'
        conf = {
            'name': self.name,
            'timeout': self.timeout,
            'entryPoint': 'handler',
            'runtime': self.runtime,
            'labels': labels,
            'availableMemoryMb': self.memory_size}

        # This value used to be available by default but its been removed
        # on newer runtimes, explicitly set the value to ensure presence.
        conf['environmentVariables'] = {
            'GOOGLE_CLOUD_PROJECT': session.get_default_project()
        }

        if self.environment:
            conf['environmentVariables'].update(self.environment)

        if self.network:
            conf['network'] = self.network

        if self.max_instances:
            conf['maxInstances'] = self.max_instances

        if self.service_account:
            conf['serviceAccountEmail'] = self.service_account

        for e in self.events:
            conf.update(e.get_config(self))
        return conf


PolicyHandlerTemplate = """\

import base64
import json
import traceback
import os
import logging
import sys
import pprint

from flask import Request, Response

log = logging.getLogger('custodian.gcp')

# get messages to cloud logging in structured format so we can filter on severity.

class CloudLoggingFormatter(logging.Formatter):
    '''Produces messages compatible with google cloud logging'''
    def format(self, record: logging.LogRecord) -> str:
        s = super().format(record)
        return json.dumps(
            {
                "message": s,
                "severity": record.levelname,
                "timestamp": {"seconds": int(record.created), "nanos": 0},
            }
        )


def init():
    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stdout)
    formatter = CloudLoggingFormatter(fmt="[%(name)s] %(message)s")
    handler.setFormatter(formatter)
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)


init()


def run(event, context=None):

    # gcp likes to change values incompatibily, SIGNATURE is current value.
    # per documentation python3.7 runtimes is supposed to use the TRIGGER, but
    # it seems like that is not the case. newer runtimes all use SIGNATURE
    trigger_type = os.environ.get(
        'FUNCTION_TRIGGER_TYPE',
        os.environ.get('FUNCTION_SIGNATURE_TYPE', '')
    )

    if isinstance(event, Request):
        event = event.get_json(silent=True)

    log.info("starting function execution trigger:%s event:%s", trigger_type, event)
    if trigger_type in ('HTTP_TRIGGER', 'http',):
        event = {'request': event}
    else:
        event = json.loads(base64.b64decode(event['data']).decode('utf-8'))

    try:
        from c7n_gcp.handler import run
        result = run(event, context)
        log.info("function execution complete")
        if trigger_type in ('HTTP_TRIGGER', 'http',):
            return json.dumps(result), 200, (('Content-Type', 'application/json'),)
        return result
    except Exception as e:
        traceback.print_exc()
        raise
"""


class PolicyFunction(CloudFunction):

    def __init__(self, policy, archive=None, events=()):
        self.policy = policy
        self.func_data = self.policy.data['mode']
        self.archive = archive or custodian_archive(
            deps=self.get_output_deps())
        self._events = events

    def get_output_deps(self):
        deps = []
        self.policy.ctx.initialize()

        outputs = (
            ('metrics', self.policy.ctx.metrics),
            ('blob', self.policy.ctx.output),
            ('log', self.policy.ctx.logs)
        )
        for (output_type, instance) in outputs:
            if not instance:
                continue
            if f"{output_type}.{instance.type}" not in OUTPUT_PACKAGE_MAP:
                continue
            deps.append(OUTPUT_PACKAGE_MAP[f"{output_type}.{instance.type}"])
        return deps

    @property
    def name(self):
        return self.policy.name

    @property
    def events(self):
        return self._events

    def get_archive(self):
        self.archive.add_contents('main.py', PolicyHandlerTemplate)
        self.archive.add_contents(
            'config.json', json.dumps({
                'execution-options': get_exec_options(self.policy.options),
                'policies': [self.policy.data]},
                indent=2))
        self.archive.close()
        return self.archive

    def get_config(self, session):
        config = super(PolicyFunction, self).get_config(session)
        config['entryPoint'] = 'run'
        return config


class EventSource:

    def __init__(self, session, data=None):
        self.data = data
        self.session = session

    @property
    def prefix(self):
        return self.data.get('prefix', 'custodian-auto-')

    def add(self, func):
        """Default no-op
        """

    def remove(self, func):
        """Default no-op
        """

    def get_config(self, func):
        return {}


class HTTPEvent(EventSource):
    """Internet exposed http endpoint for cloud function"""

    def get_config(self, func):
        return {'httpsTrigger': {}}


class BucketEvent(EventSource):

    trigger = 'google.storage.object.finalize'
    collection_id = 'cloudfunctions.projects.buckets'

    events = [
        # finalize is basically on write
        'google.storage.object.finalize',
        'google.storage.object.archive',
        'google.storage.object.delete',
        'google.storage.object.metadataUpdate',
        'providers/cloud.storage/eventTypes/object.change']

    def get_config(self, func):
        return {
            'eventTrigger': {
                'eventType': self.data.get('event', self.trigger),
                'resource': self.data['bucket']}}


class PubSubSource(EventSource):

    trigger = 'providers/cloud.pubsub/eventTypes/topic.publish'
    collection_id = 'pubsub.projects.topics'

    # data -> topic

    def get_config(self, func):
        return {
            'eventTrigger': {
                'eventType': self.trigger,
                'failurePolicy': {},
                'service': 'pubsub.googleapis.com',
                'resource': self.get_topic_param()}}

    def get_topic_param(self, topic=None, project=None):
        return 'projects/{}/topics/{}'.format(
            project or self.session.get_default_project(),
            topic or self.data['topic'])

    def ensure_topic(self):
        """Verify the pub/sub topic exists.

        Returns the topic qualified name.
        """
        client = self.session.client('pubsub', 'v1', 'projects.topics')
        topic = self.get_topic_param()
        try:
            client.execute_command('get', {'topic': topic})
        except HttpError as e:
            if e.resp.status != 404:
                raise
        else:
            return topic

        # bug in discovery doc.. apis say body must be empty but its required in the
        # discovery api for create.
        client.execute_command('create', {'name': topic, 'body': {}})
        return topic

    def ensure_iam(self, publisher=None):
        """Ensure the given identities are in the iam role bindings for the topic.
        """
        topic = self.get_topic_param()
        client = self.session.client('pubsub', 'v1', 'projects.topics')
        policy = client.execute_command('getIamPolicy', {'resource': topic})
        policy.pop('etag')
        found = False
        for binding in policy.get('bindings', {}):
            if binding['role'] != 'roles/pubsub.publisher':
                continue
            if publisher in binding['members']:
                return
            found = binding

        if not found:
            policy.setdefault(
                'bindings', {'members': [publisher], 'role': 'roles/pubsub.publisher'})
        else:
            found['members'].append(publisher)

        client.execute_command('setIamPolicy', {'resource': topic, 'body': {'policy': policy}})

    def add(self, func):
        self.ensure_topic()

    def remove(self, func):
        if not self.data.get('topic').startswith(self.prefix):
            return
        client = self.session.client('pubsub', 'v1', 'projects.topics')
        client.execute_command('delete', {'topic': self.get_topic_param()})


class SecurityCenterSubscriber(EventSource):

    def __init__(self, session, data, resource):
        self.session = session
        self.data = data
        self.resource = resource

    def notification_name(self):
        return "custodian-auto-scc-{}".format(self.resource.type)

    def ensure_notification_config(self):
        """Verify the notification config exists.

        Returns the notification config name.
        """
        client = self.session.client('securitycenter', 'v1', 'organizations.notificationConfigs')
        config_name = "organizations/{}/notificationConfigs/{}".format(self.data["org"],
         self.notification_name())
        try:
            client.execute_command('get', {'name': config_name})
        except HttpError as e:
            if e.resp.status != 404:
                raise
        else:
            return config_name

        config_body = {
            'name': self.notification_name(),
            'description': 'auto created by cloud custodian \
                for resource {}'.format(self.resource.type),
            'pubsubTopic': "projects/{}/topics/{}".format(self.session.get_default_project(),
             self.data['topic']),
            'streamingConfig': {
                "filter": "resource.type=\"{}\"".format(self.resource.resource_type.scc_type)
            }
        }
        client.execute_command('create', {
            'configId': self.notification_name(),
            'parent': 'organizations/{}'.format(self.data["org"]),
            'body': config_body})
        return config_name

    def add(self, func):
        self.ensure_notification_config()

    def remove(self, func):
        client = self.session.client('securitycenter', 'v1', 'organizations.notificationConfigs')
        config_name = "organizations/{}/notificationConfigs/{}".format(self.data["org"],
         self.notification_name())
        client.execute_command('delete', {'name': config_name})


class PeriodicEvent(EventSource):
    """Periodic serverless execution.

    Supports both http and pub/sub triggers.

    Note periodic requires the setup of app engine and is restricted
    to app engine locations.
    https://cloud.google.com/scheduler/docs/setup

    Schedule can be specified in either cron syntax or app engine schedule expression.
    https://cloud.google.com/scheduler/docs/configuring/cron-job-schedules

    Examples of schedule expressions.
    https://cloud.google.com/appengine/docs/standard/python/config/cronref
    """

    SCHEDULE_PAYLOAD = base64.b64encode(b'{"schedule": true}').decode('utf-8')

    def __init__(self, session, data, region):
        self.session = session
        self.data = data
        self.region = region

    @property
    def target_type(self):
        return self.data.get('target-type', 'http')

    def get_config(self, func):
        return self.get_target(func).get_config(func)

    def add(self, func):
        target = self.get_target(func)
        target.add(func)
        job = self.get_job_config(func, target)

        client = self.session.client(
            'cloudscheduler', 'v1beta1', 'projects.locations.jobs')

        delta = self.diff_job(client, job)
        if delta:
            log.info("update periodic function - %s" % (", ".join(delta)))
            return client.execute_command(
                'patch', {
                    'name': job['name'],
                    'updateMask': ','.join(delta),
                    'body': job})
        elif delta is not None:
            return
        return client.execute_command(
            'create', {
                'parent': 'projects/{}/locations/{}'.format(
                    self.session.get_default_project(),
                    self.region),
                'body': job})

    def remove(self, func):
        target = self.get_target(func)
        target.remove(func)
        job = self.get_job_config(func, target)

        if not job['name'].rsplit('/', 1)[-1].startswith(self.prefix):
            return

        client = self.session.client(
            'cloudscheduler', 'v1beta1', 'projects.locations.jobs')

        return client.execute_command('delete', {'name': job['name']})

    # Periodic impl

    @staticmethod
    def _http_target_changed(existing, target):
        if not isinstance(existing, dict):
            return True
        for key in ('uri', 'httpMethod', 'body'):
            if existing.get(key) != target.get(key):
                return True
        existing_headers = {k.lower(): v for k, v in (existing.get('headers') or {}).items()}
        for k, v in (target.get('headers') or {}).items():
            if existing_headers.get(k.lower()) != v:
                return True
        existing_oidc = existing.get('oidcToken') or {}
        target_oidc = target.get('oidcToken') or {}
        for k, v in target_oidc.items():
            if existing_oidc.get(k) != v:
                return True
        return False

    def diff_job(self, client, target_job):
        try:
            job = client.execute_query('get', {'name': target_job['name']})
        except HttpError as e:
            if e.resp.status != 404:
                raise
            return None

        delta = delta_resource(job, target_job, ignore=('httpTarget', 'pubSubTarget'))
        if 'httpTarget' in target_job and self._http_target_changed(
            job.get('httpTarget'), target_job['httpTarget']
        ):
            delta.append('httpTarget')
        if not delta:
            return False
        return delta

    def get_target(self, func):
        if self.target_type == 'http':
            return HTTPEvent(self.session, self.data)
        elif self.target_type == 'pubsub':
            config = dict(self.data)
            config['topic'] = '{}{}'.format(self.prefix, func.name)
            return PubSubSource(self.session, config)
        else:
            raise ValueError("Unknown periodic target: %s" % self.target_type)

    def get_job_config(self, func, target):
        job = {
            'name': "projects/{}/locations/{}/jobs/{}".format(
                self.session.get_default_project(),
                self.region,
                self.data.get('name', '{}{}'.format(self.prefix, func.name))),
            'schedule': self.data['schedule'],
            'timeZone': self.data.get('tz', 'Etc/UTC')}

        if self.target_type == 'http':
            job['httpTarget'] = {
                'uri': 'https://{}-{}.cloudfunctions.net/{}'.format(
                    self.region,
                    self.session.get_default_project(),
                    func.name),
                'httpMethod': 'POST',
                'headers': {
                    'Content-Type': 'application/json',
                },
                'body': self.SCHEDULE_PAYLOAD,
                'oidcToken': {
                    'serviceAccountEmail': self.data.get('service-account')
                }
            }
        elif self.target_type == 'pubsub':
            job['pubsubTarget'] = {
                'topicName': target.get_topic_param(),
                'data': self.SCHEDULE_PAYLOAD,
            }
        return job


LogInfo = namedtuple('LogInfo', 'name scope_type scope_id id')


class LogSubscriber(EventSource):
    """Composite as a log sink

    subscriber = LogSubscriber(dict(
        log='projects/custodian-1291/logs/cloudaudit.googleapis.com%2Factivity'))

    function = CloudFunction(dict(name='log-sub', events=[subscriber])
    """

    # filter, log, topic, name
    # optional scope, scope_id (if scope != default)
    # + pub sub

    def __init__(self, session, data):
        self.data = data
        self.session = session
        self.pubsub = PubSubSource(session, data)

    def get_log(self):
        scope_type, scope_id, _, log_id = self.data['log'].split('/', 3)
        return LogInfo(
            scope_type=scope_type, scope_id=scope_id,
            id=log_id, name=self.data['log'])

    def get_log_filter(self):
        return self.data.get('filter')

    def get_parent(self, log_info):
        """Get the parent container for the log sink"""
        if self.data.get('scope', 'log') == 'log':
            if log_info.scope_type != 'projects':
                raise ValueError("Invalid log subscriber scope")
            parent = "%s/%s" % (log_info.scope_type, log_info.scope_id)
        elif self.data['scope'] == 'project':
            parent = 'projects/{}'.format(
                self.data.get('scope_id', self.session.get_default_project()))
        elif self.data['scope'] == 'organization':
            parent = 'organizations/{}'.format(self.data['scope_id'])
        elif self.data['scope'] == 'folder':
            parent = 'folders/{}'.format(self.data['scope_id'])
        elif self.data['scope'] == 'billing':
            parent = 'billingAccounts/{}'.format(self.data['scope_id'])
        else:
            raise ValueError(
                'invalid log subscriber scope %s' % (self.data))
        return parent

    def get_sink(self, topic_info=""):
        log_info = self.get_log()
        parent = self.get_parent(log_info)
        log_filter = self.get_log_filter()
        scope = parent.split('/', 1)[0]

        sink = {
            'parent': parent,
            'uniqueWriterIdentity': False,
            # Sink body
            'body': {
                'name': self.data['name'],
                'destination': "pubsub.googleapis.com/%s" % topic_info
            }
        }

        if log_filter is not None:
            sink['body']['filter'] = log_filter
        if scope != 'projects':
            sink['body']['includeChildren'] = True
            sink['uniqueWriterIdentity'] = True

        sink_path = '%s/sinks/%s' % (sink['parent'], sink['body']['name'])

        return scope, sink_path, sink

    def ensure_sink(self):
        """Ensure the log sink and its pub sub topic exist."""
        topic_info = self.pubsub.ensure_topic()
        scope, sink_path, sink_info = self.get_sink(topic_info)
        client = self.session.client('logging', 'v2', '%s.sinks' % scope)
        try:
            sink = client.execute_command('get', {'sinkName': sink_path})
        except HttpError as e:
            if e.resp.status != 404:
                raise
            sink = client.execute_command('create', sink_info)
        else:
            delta = delta_resource(sink, sink_info['body'])
            if delta:
                sink_info['updateMask'] = ','.join(delta)
                sink_info['sinkName'] = sink_path
                sink_info.pop('parent')
                sink = client.execute_command('update', sink_info)
            else:
                return sink_path

        self.pubsub.ensure_iam(publisher=sink['writerIdentity'])
        return sink_path

    def add(self, func):
        """Create any configured log sink if doesn't exist."""
        return self.ensure_sink()

    def remove(self, func):
        """Remove any provisioned log sink if auto created"""
        if not self.data['name'].startswith(self.prefix):
            return
        parent = self.get_parent(self.get_log())
        _, sink_path, _ = self.get_sink()
        client = self.session.client(
            'logging', 'v2', '%s.sinks' % (parent.split('/', 1)[0]))
        try:
            client.execute_command(
                'delete', {'sinkName': sink_path})
        except HttpError as e:
            if e.resp.status != 404:
                raise

    def get_config(self, func):
        return self.pubsub.get_config(func)


def get_audit_record_selection(
        mode: collections.abc.Mapping[str, object],
) -> tuple[bool, bool]:
    """Return the effective first/last selections for a gcp-audit mode."""
    first = mode.get('first', False)
    return first, mode.get('last', not first)


class ApiSubscriber(EventSource):
    """Subscribe to individual api calls

    via audit log -> filtered sink -> pub/sub topic -> cloud function.
    """
    # https://cloud.google.com/logging/docs/reference/audit/auditlog/rest/Shared.Types/AuditLog

    # scope - project
    # api calls

    def __init__(self, session, data):
        self.data = data
        self.session = session

    def get_subscription(self, func):
        log_name = "{}/{}/logs/cloudaudit.googleapis.com%2Factivity".format(
            self.data.get('scope', 'projects'),
            self.session.get_default_project())
        log_filter = 'logName = "%s"' % log_name
        log_filter += " AND protoPayload.methodName = (%s)" % (
            ' OR '.join(['"%s"' % m for m in self.data['methods']]))
        first, last = get_audit_record_selection(self.data)
        phases = ['(NOT operation.first:* AND NOT operation.last:*)']

        if first:
            phases.append('operation.first = true')

        if last:
            phases.append('operation.last = true')

        log_filter += f" AND ({' OR '.join(phases)})"
        return {
            'topic': '{}audit-{}'.format(self.prefix, func.name),
            'name': '{}audit-{}'.format(self.prefix, func.name),
            'log': log_name,
            'filter': log_filter}

    def add(self, func):
        return LogSubscriber(self.session, self.get_subscription(func)).add(func)

    def remove(self, func):
        return LogSubscriber(self.session, self.get_subscription(func)).remove(func)

    def get_config(self, func):
        return LogSubscriber(self.session, self.get_subscription(func)).get_config(func)
