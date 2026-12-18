# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import json
import logging
import isodate
import operator
from abc import ABCMeta, abstractmethod
from concurrent.futures import as_completed
from datetime import timedelta

from azure.mgmt.costmanagement.models import (QueryAggregation,
                                              QueryComparisonExpression,
                                              QueryDataset, QueryDefinition,
                                              QueryFilter, QueryGrouping,
                                              QueryTimePeriod, TimeframeType)
from c7n_azure.tags import TagHelper
from c7n_azure.utils import (IpRangeHelper, Math, ResourceIdParser,
                             StringUtils, ThreadHelper, now, utcnow, is_resource_group)
from dateutil.parser import parse
from azure.core.exceptions import HttpResponseError
from azure.core.rest import HttpRequest
from msrestazure.tools import parse_resource_id

from c7n_azure.provider import resources
from c7n.filters import Filter, FilterValidationError, ListItemFilter, ValueFilter
from c7n.filters.core import PolicyValidationError
from c7n.exceptions import PolicyExecutionError
from c7n.filters.metrics import METRIC_WINDOW_ALIGNMENT
from c7n.filters.related import RelatedResourceFilter
from c7n.filters.offhours import OffHour, OnHour, Time
from c7n.utils import chunks, get_annotation_prefix, type_schema, snap_to_period_start

scalar_ops = {
    'eq': operator.eq,
    'equal': operator.eq,
    'ne': operator.ne,
    'not-equal': operator.ne,
    'gt': operator.gt,
    'greater-than': operator.gt,
    'ge': operator.ge,
    'gte': operator.ge,
    'le': operator.le,
    'lte': operator.le,
    'lt': operator.lt,
    'less-than': operator.lt
}


class MetricFilter(Filter):
    """

    Filters Azure resources based on live metrics from the Azure monitor

    Click `here
    <https://docs.microsoft.com/en-us/azure/monitoring-and-diagnostics/monitoring-supported-metrics/>`_
    for a full list of metrics supported by Azure resources.

    :example:

    Find all VMs with an average Percentage CPU greater than 75% over last 2 hours

    .. code-block:: yaml

        policies:
          - name: vm-percentage-cpu
            resource: azure.vm
            filters:
              - type: metric
                metric: Percentage CPU
                aggregation: average
                op: gt
                threshold: 75
                timeframe: 2

    :example:

    Find VMs with a maximum Percentage CPU at or below 10% over the last 24 hours (note the use of
    ``no_data_action: to_zero`` to treat missing metric values as zeroes)

    .. code-block:: yaml

        policies:
          - name: find-underused-vms
            description: Find VMs with maximum cpu <= 10% over the last 24 hours
            resource: azure.vm
            filters:
              - type: metric
                metric: Percentage CPU
                aggregation: maximum
                op: lte
                threshold: 10
                timeframe: 24
                no_data_action: to_zero

    :example:

    Find KeyVaults with more than 1000 API hits in the last hour

    .. code-block:: yaml

        policies:
          - name: keyvault-hits
            resource: azure.keyvault
            filters:
              - type: metric
                metric: ServiceApiHit
                aggregation: total
                op: gt
                threshold: 1000
                timeframe: 1

    :example:

    Find SQL servers with less than 10% average DTU consumption
    across all databases over last 24 hours

    .. code-block:: yaml

        policies:
          - name: dtu-consumption
            resource: azure.sqlserver
            filters:
              - type: metric
                metric: dtu_consumption_percent
                aggregation: average
                op: lt
                threshold: 10
                timeframe: 24
                filter:  "DatabaseResourceId eq '*'"

    The ``period_start`` key allows you to align the metric window in two ways.
    By default, using ``auto``, the window is computed relative to the current time.
    Alternatively, setting it to ``start-of-day`` aligns the window to full UTC calendar days,
    beginning at 00:00:00 UTC and ending at current day 00:00:00 UTC.

    :example:

    Find VMs with average CPU below 20% for the last full UTC day

    .. code-block:: yaml

        policies:
          - name: vm-low-cpu-last-full-day
            resource: azure.vm
            filters:
              - type: metric
                metric: Percentage CPU
                aggregation: average
                op: lt
                threshold: 20
                timeframe: 24
                period_start: start-of-day

    The ``percentile`` key reduces the points Azure Monitor returns for each
    ``interval`` to that percentile, computed by Custodian, instead of applying
    ``aggregation`` again over the whole window. ``aggregation`` still picks the
    value Azure Monitor returns for each point. Points with no value are left
    out unless ``no_data_action`` is ``to_zero``, and a resource with no points
    at all follows ``no_data_action`` (``to_zero`` reads it as 0). Chain one
    filter per percentile to require several of them.

    With ``percentile`` set, the filter writes only the percentile it compared
    to ``c7n:metrics``, as ``{'percentile': 95, 'value': 3.85}`` under the usual
    key followed by ``, p95``. To keep the points as well, chain a filter with
    the same query and no ``percentile``.

    Chained filters share one Azure Monitor call per resource when their
    ``metric``, ``metric_namespace``, ``aggregation``, ``interval``,
    ``timeframe``, ``period_start``, ``filter`` and ``dimensions`` are the
    same. Filters at the top level and in ``and``/``or``/``not`` blocks of
    one policy run share the call; a new run makes a new one.

    :example:

    Find PostgreSQL flexible servers whose five-minute average CPU stayed under
    35% at the median and under 75% at the 99th percentile over the last 30 days

    .. code-block:: yaml

        policies:
          - name: underused-postgresql-servers
            resource: azure.postgresql-flexibleserver
            filters:
              - type: metric
                metric: cpu_percent
                aggregation: average
                interval: PT5M
                timeframe: 720
                period_start: start-of-day
                percentile: 50
                op: lt
                threshold: 35
              - type: metric
                metric: cpu_percent
                aggregation: average
                interval: PT5M
                timeframe: 720
                period_start: start-of-day
                percentile: 99
                op: lt
                threshold: 75

    The ``dimensions`` key lets a policy filter a resource by a metric of that
    resource's parent, restricted back to the resource itself with an OData
    filter clause. When ``dimensions`` is set, the filter queries the parent
    resource's scope, taken from the ``c7n:parent-id`` annotation, instead of
    the resource's own id. Each dimension's ``value`` accepts a literal
    string, or one of two sentinels: ``resource-name`` (the resource's own
    ``name``) or ``resource-id`` (the resource's own ``id``). Because those
    two strings are reserved as sentinels, a dimension value can't currently
    be the literal string ``resource-name`` or ``resource-id`` themselves.

    :example:

    Find Azure OpenAI model deployments with no requests in the last week,
    by querying the parent Cognitive Services account's ``AzureOpenAIRequests``
    metric and filtering it back to the deployment via the
    ``ModelDeploymentName`` dimension

    .. code-block:: yaml

        policies:
          - name: unused-openai-deployments
            resource: azure.cognitiveservice-deployment
            filters:
              - type: metric
                metric: AzureOpenAIRequests
                metric_namespace: Microsoft.CognitiveServices/accounts
                aggregation: total
                op: lte
                threshold: 0
                timeframe: 168
                interval: P1D
                no_data_action: to_zero
                dimensions:
                  - name: ModelDeploymentName
                    value: resource-name

    """

    DEFAULT_TIMEFRAME = 24
    DEFAULT_INTERVAL = 'P1D'
    DEFAULT_AGGREGATION = 'average'

    aggregation_funcs = {
        'average': Math.mean,
        'total': Math.sum,
        'count': Math.sum,
        'minimum': Math.min,
        'maximum': Math.max
    }

    schema = {
        'type': 'object',
        'required': ['type', 'metric', 'op', 'threshold'],
        'additionalProperties': False,
        'properties': {
            'type': {'enum': ['metric']},
            'metric': {'type': 'string'},
            'op': {'enum': list(scalar_ops.keys())},
            'threshold': {'type': 'number'},
            'metric_namespace': {'type': 'string'},
            'timeframe': {'type': 'number'},
            'period_start': {'type': 'string', 'enum': METRIC_WINDOW_ALIGNMENT},
            'interval': {'enum': [
                'PT1M', 'PT5M', 'PT15M', 'PT30M', 'PT1H', 'PT6H', 'PT12H', 'P1D']},
            'aggregation': {'enum': ['total', 'average', 'count', 'minimum', 'maximum']},
            'percentile': {'type': 'number', 'minimum': 0, 'maximum': 100},
            'no_data_action': {'enum': ['include', 'exclude', 'to_zero']},
            'filter': {'type': 'string'},
            'dimensions': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['name', 'value'],
                    'properties': {
                        'name': {'type': 'string'},
                        'value': {'type': 'string'},
                    },
                },
            },
        }
    }
    schema_alias = True

    def __init__(self, data, manager=None):
        super(MetricFilter, self).__init__(data, manager)
        # Metric name as defined by Azure SDK
        self.metric = self.data.get('metric')
        # gt (>), ge  (>=), eq (==), le (<=), lt (<)
        self.op = scalar_ops[self.data.get('op')]
        # Value to compare metric value with self.op
        self.threshold = self.data.get('threshold')
        # Number of hours from current UTC time
        self.timeframe = float(self.data.get('timeframe', self.DEFAULT_TIMEFRAME))
        # Interval as defined by Azure SDK
        self.interval = isodate.parse_duration(self.data.get('interval', self.DEFAULT_INTERVAL))
        # Aggregation as defined by Azure SDK
        self.aggregation = self.data.get('aggregation', self.DEFAULT_AGGREGATION)
        # Aggregation function to be used locally
        self.func = self.aggregation_funcs[self.aggregation]
        # Percentile of the aggregated points, used in place of self.func when set
        self.percentile = self.data.get('percentile')
        # Used to reduce the set of metric data returned
        self.filter = self.data.get('filter', None)
        # Include or exclude resources if there is no metric data available
        self.no_data_action = self.data.get('no_data_action', 'exclude')
        # default to no namespace if not passed in
        self.metricnamespace = self.data.get("metric_namespace", None)
        # default to false if not passed in
        self.period_start = self.data.get('period_start', 'auto')
        self.dimensions = self.data.get('dimensions', [])

    def process(self, resources, event=None):
        # Import utcnow function as it may have been overridden for testing purposes
        from c7n_azure.utils import utcnow

        # Shared with the other filters of this filter pass. Managers without
        # one, such as a test double, give each call its own cache.
        get_cache = getattr(self.manager, 'get_filter_pass_cache', None)
        self._pass_cache = get_cache() if callable(get_cache) else {}

        # Get timespan. Filters in one filter pass use the same window, so chained
        # filters can share the points even when period_start is auto.
        windows = self._pass_cache.setdefault('metric-windows', {})
        window_key = (self.timeframe, self.period_start)
        if window_key not in windows:
            end_time = utcnow()
            start_time = end_time - timedelta(hours=self.timeframe)
            start_time, end_time = snap_to_period_start(start_time, end_time, self.period_start)
            windows[window_key] = "{}/{}".format(start_time, end_time)
        self.timespan = windows[window_key]

        # Create Azure Monitor client
        self.client = self.manager.get_client('azure.mgmt.monitor.MonitorManagementClient')

        # Process each resource in a separate thread, returning all that pass filter
        with self.executor_factory(max_workers=3) as w:
            processed = list(w.map(self.process_resource, resources))
            return [item for item in processed if item is not None]

    def get_metric_data(self, resource):
        cache = self._pass_cache.setdefault('metric-points', {})
        cache_key = (resource['id'], self.get_resource_id(resource), self.metricnamespace,
                     self.timespan, self._get_metrics_cache_key())
        if cache_key in cache:
            metrics_data, m = cache[cache_key]
        else:
            try:
                metrics_data = self.client.metrics.list(
                    self.get_resource_id(resource),
                    timespan=self.timespan,
                    interval=isodate.duration_isoformat(self.interval),
                    metricnames=self.metric,
                    aggregation=self.aggregation,
                    metricnamespace=self.metricnamespace,
                    filter=self.get_filter(resource)
                )
            except HttpResponseError:
                self.log.exception("Could not get metric: %s on %s" % (
                    self.metric, resource['id']))
                return None

            if len(metrics_data.value) > 0 and len(metrics_data.value[0].timeseries) > 0:
                m = [getattr(item, self.aggregation)
                    for item in metrics_data.value[0].timeseries[0].data]
            else:
                m = None
            # Raw points, so a later filter with another no_data_action reads them unchanged
            cache[cache_key] = (metrics_data, m)

        if self.no_data_action == "to_zero":
            if m is None:
                m = [0]
            else:
                m = [0 if v is None else v for v in m]

        if self.percentile is None:
            self._write_metric_to_resource(resource, metrics_data, m)

        return m

    _DIMENSION_VALUE_SENTINELS = {
        'resource-name': lambda r: r.get('name'),
        'resource-id': lambda r: r.get('id'),
    }

    def resolve_dimension_value(self, resource, value):
        resolver = self._DIMENSION_VALUE_SENTINELS.get(value)
        return resolver(resource) if resolver else value

    def get_resource_id(self, resource):
        if self.dimensions and 'c7n:parent-id' in resource:
            return resource['c7n:parent-id']
        return resource['id']

    def get_filter(self, resource):
        if not self.dimensions:
            return self.filter
        clauses = []
        for d in self.dimensions:
            value = self.resolve_dimension_value(resource, d['value'])
            if value is None:
                raise PolicyExecutionError(
                    "policy:%s Could not resolve dimension %s for resource %s" % (
                        self.manager.ctx.policy.name, d['name'], resource.get('id')))
            clauses.append("%s eq '%s'" % (d['name'], str(value).replace("'", "''")))
        dim_filter = " and ".join(clauses)
        return "%s and %s" % (self.filter, dim_filter) if self.filter else dim_filter

    def _write_metric_to_resource(self, resource, metrics_data, m):
        resource_metrics = resource.setdefault(get_annotation_prefix('metrics'), {})
        resource_metrics[self._get_metrics_cache_key()] = {
            'metrics_data': metrics_data.as_dict(),
            'measurement': m,
        }

    def _get_metrics_cache_key(self):
        return "{}, {}, {}, {}, {}, {}".format(
            self.metric,
            self.aggregation,
            self.timeframe,
            self.interval,
            self.filter,
            self.dimensions,
        )

    def _write_percentile_to_resource(self, resource, value):
        resource_metrics = resource.setdefault(get_annotation_prefix('metrics'), {})
        key = self._get_metrics_cache_key()
        if self.metricnamespace:
            key = "{}, {}".format(key, self.metricnamespace)
        key = "{}, p{:g}".format(key, self.percentile)
        resource_metrics[key] = {'percentile': self.percentile, 'value': value}

    def passes_op_filter(self, resource):
        m_data = self.get_metric_data(resource)
        if m_data is None:
            return self.no_data_action == 'include'
        if self.percentile is None:
            aggregate_value = self.func(m_data)
        else:
            aggregate_value = Math.percentile(m_data, self.percentile)
            if aggregate_value is None:
                # Azure returned a series with no points; to_zero reads it as 0, like the mean does
                if self.no_data_action != 'to_zero':
                    return self.no_data_action == 'include'
                aggregate_value = 0
            self._write_percentile_to_resource(resource, aggregate_value)
        return self.op(aggregate_value, self.threshold)

    def process_resource(self, resource):
        return resource if self.passes_op_filter(resource) else None


DEFAULT_TAG = "custodian_status"


class TagActionFilter(Filter):
    """Filter resources for tag specified future action

    Filters resources by a 'custodian_status' tag which specifies a future
    date for an action.

    The filter parses the tag values looking for an 'op@date'
    string. The date is parsed and compared to do today's date, the
    filter succeeds if today's date is gte to the target date.

    The optional 'skew' parameter provides for incrementing today's
    date a number of days into the future. An example use case might
    be sending a final notice email a few days before terminating an
    instance, or snapshotting a volume prior to deletion.

    The optional 'skew_hours' parameter provides for incrementing the current
    time a number of hours into the future.

    Optionally, the 'tz' parameter can get used to specify the timezone
    in which to interpret the clock (default value is 'utc')

    :example:

    .. code-block :: yaml

       policies:
        - name: vm-stop-marked
          resource: azure.vm
          filters:
            - type: marked-for-op
              # The default tag used is custodian_status
              # but that is configurable
              tag: custodian_status
              op: stop
              # Another optional tag is skew
              tz: utc


    """
    schema = type_schema(
        'marked-for-op',
        tag={'type': 'string'},
        tz={'type': 'string'},
        skew={'type': 'number', 'minimum': 0},
        skew_hours={'type': 'number', 'minimum': 0},
        op={'type': 'string'})
    schema_alias = True
    current_date = None
    log = logging.getLogger('custodian.azure.filters.TagActionFilter')

    def validate(self):
        op = self.data.get('op')
        if self.manager and op not in self.manager.action_registry.keys():
            raise PolicyValidationError(
                "Invalid marked-for-op op:%s in %s" % (op, self.manager.data))

        tz = Time.get_tz(self.data.get('tz', 'utc'))
        if not tz:
            raise PolicyValidationError(
                "Invalid timezone specified '%s' in %s" % (
                    self.data.get('tz'), self.manager.data))
        return self

    def process(self, resources, event=None):
        self.tag = self.data.get('tag', DEFAULT_TAG)
        self.op = self.data.get('op', 'stop')
        self.skew = self.data.get('skew', 0)
        self.skew_hours = self.data.get('skew_hours', 0)
        self.tz = Time.get_tz(self.data.get('tz', 'utc'))
        return super(TagActionFilter, self).process(resources, event)

    def __call__(self, i):
        v = i.get('tags', {}).get(self.tag, None)

        if v is None:
            return False
        if ':' not in v or '@' not in v:
            return False

        _, tgt = v.rsplit(':', 1)
        action, action_date_str = tgt.strip().split('@', 1)

        if action != self.op:
            return False

        try:
            action_date = parse(action_date_str)
        except Exception:
            self.log.error("could not parse tag:%s value:%s on %s" % (
                self.tag, v, i['InstanceId']))
            return False

        # current_date must match timezones with the parsed date string
        if action_date.tzinfo:
            action_date = action_date.astimezone(self.tz)
            current_date = now(tz=self.tz)
        else:
            current_date = now()

        return current_date >= (
            action_date - timedelta(days=self.skew, hours=self.skew_hours))


class FlowLogsFilter(ValueFilter, metaclass=ABCMeta):
    """Base filter for resources that reference flow logs via a list of
    ``properties.flowLogs`` references (e.g. Network Security Groups and
    Virtual Networks). The Azure API only returns a reference (``id``) to
    each flow log, so this filter resolves each one to its full properties
    (including ``retentionPolicy``) before evaluating the subfilter.
    """

    schema = type_schema('flow-logs', rinherit=ValueFilter.schema)

    annotation_key = 'c7n:flow-logs'
    log = logging.getLogger('custodian.azure.filters.FlowLogsFilter')
    client = None

    def process(self, resources, event=None):
        # Only the flow-log GETs run in parallel. Matching stays serial in
        # ValueFilter.process, because ValueFilter.match keeps per-resource state
        # on the filter (e.g. self.v for value_path) and isn't thread-safe. That
        # also leaves resource_count, which needs no lookups, to ValueFilter.
        if self.data.get('value_type') != 'resource_count':
            self.client = self.manager.get_client()

            _, exceptions = ThreadHelper.execute_in_parallel(
                resources=resources,
                event=event,
                execution_method=self._annotate_resources,
                executor_factory=self.executor_factory,
                log=self.log
            )

            # execute_in_parallel drops any chunk that raised. Re-raise so a failed
            # lookup fails the policy instead of silently omitting resources.
            if exceptions:
                raise exceptions[0]

        return super().process(resources, event)

    def _annotate_resources(self, resources, event):
        for resource in resources:
            if self.annotation_key not in resource['properties']:
                resource['properties'][self.annotation_key] = {
                    'logs': self._get_flow_logs(resource)
                }

    def _get_flow_logs(self, resource):
        parsed_ids = [
            parse_resource_id(log['id'])
            for log in resource['properties'].get('flowLogs', [])
        ]

        if self.client is None:
            self.client = self.manager.get_client()

        return [
            self.client.flow_logs.get(
                parsed_id['resource_group'],
                parsed_id['name'],
                parsed_id['resource_name']
            ).serialize(True).get('properties')
            for parsed_id in parsed_ids
        ]

    def __call__(self, resource):
        # Already annotated when reached via process(); this covers direct calls.
        self._annotate_resources([resource], None)
        return super().__call__(resource['properties'][self.annotation_key])


class DiagnosticSettingsFilter(ValueFilter):
    """The diagnostic settings filter is implicitly just the ValueFilter
    on the diagnostic settings for an azure resource.

    :example:

    Find Load Balancers that have logs for both LoadBalancerProbeHealthStatus category and
    LoadBalancerAlertEvent category enabled.
    The use of value_type: swap is important for these examples because it swaps the value
    and the evaluated key so that it evaluates the value provided is in the logs.

    .. code-block:: yaml

        policies:
          - name: find-load-balancers-with-logs-enabled
            resource: azure.loadbalancer
            filters:
              - type: diagnostic-settings
                key: logs[?category == 'LoadBalancerProbeHealthStatus'][].enabled
                value: True
                op: in
                value_type: swap
              - type: diagnostic-settings
                key: logs[?category == 'LoadBalancerAlertEvent'][].enabled
                value: True
                op: in
                value_type: swap

    :example:

    Find KeyVaults that have logs enabled for the AuditEvent category.

    .. code-block:: yaml

        policies:
          - name: find-keyvaults-with-logs-enabled
            resource: azure.keyvault
            filters:
              - type: diagnostic-settings
                key: logs[?category == 'AuditEvent'][].enabled
                value: True
                op: in
                value_type: swap

    :example:

    Find KeyVaults that don't send AuditEvent logs anywhere. A log entry that uses a
    category group has ``category_group`` set instead of ``category``. On a Key Vault
    both the ``audit`` and ``allLogs`` groups include AuditEvent, so either one counts.
    The filter matches a resource when any one of its settings matches, and Azure may
    list unconfigured groups such as ``audit`` as disabled.

    .. code-block:: yaml

        policies:
          - name: find-keyvaults-without-audit-logs
            resource: azure.keyvault
            filters:
              - not:
                - type: diagnostic-settings
                  key: >-
                    logs[?(category == 'AuditEvent' || category_group == 'audit'
                    || category_group == 'allLogs') && enabled]
                  value: not-null
    """

    schema = type_schema('diagnostic-settings', rinherit=ValueFilter.schema)
    schema_alias = True
    log = logging.getLogger('custodian.azure.filters.DiagnosticSettingsFilter')
    api_version = '2021-05-01-preview'

    def process(self, resources, event=None):
        futures = []
        results = []
        # Process each resource in a separate thread, returning all that pass filter
        with self.executor_factory(max_workers=3) as w:
            for resource_set in chunks(resources, 20):
                futures.append(w.submit(self.process_resource_set, resource_set))

            for f in as_completed(futures):
                if f.exception():
                    self.log.warning(
                        "Diagnostic settings filter error: %s" % f.exception())
                    continue
                else:
                    results.extend(f.result())

            return results

    def process_resource_set(self, resources):
        #: :type: azure.mgmt.resource.ResourceManagementClient
        client = self.manager.get_client('azure.mgmt.resource.ResourceManagementClient')
        matched = []
        for resource in resources:
            settings = [self._normalize(s) for s in self.get_raw_settings(client, resource['id'])]
            # put an empty item in when no diag settings, so the absent operator can function
            if not settings:
                settings = [{}]
            filtered_settings = super(DiagnosticSettingsFilter, self).process(settings, event=None)

            if filtered_settings:
                matched.append(resource)

        return matched

    @classmethod
    def get_raw_settings(cls, client, scope_id):
        """List the diagnostic settings on a resource or subscription id, in the shape
        Azure's REST API returns them: properties nested, camelCase keys.

        Not the monitor SDK: azure-mgmt-monitor 7.0 has no diagnostic settings, and older
        releases list at 2017-05-01-preview, where Azure leaves out any setting that uses
        a category group such as allLogs.
        """
        response = client.resources.get_by_id(
            # Named arguments: azure-mgmt-resource 26 makes api_version keyword-only.
            resource_id=f"{scope_id}/providers/Microsoft.Insights/diagnosticSettings",
            api_version=cls.api_version,
            # The response is a list, not one resource, so keep the raw JSON.
            # text(), not json(): older azure-mgmt-resource releases return
            # responses that have no json() method.
            cls=lambda pipeline_response, deserialized, headers: json.loads(
                pipeline_response.http_response.text()))
        return response.get('value') or []

    @classmethod
    def _normalize(cls, setting):
        """Shape a raw diagnostic setting the way the monitor SDK's as_dict() did, which
        existing policies are written against: properties flattened, snake_case keys,
        nulls dropped. Fields that model didn't know, such as category_group, are kept.
        """
        setting = dict(setting)
        setting.update(setting.pop('properties', None) or {})
        return cls._snake_case_keys(setting)

    @classmethod
    def _snake_case_keys(cls, value):
        if isinstance(value, dict):
            return {StringUtils.camel_to_snake(k): cls._snake_case_keys(v)
                    for k, v in value.items() if v is not None}
        if isinstance(value, list):
            return [cls._snake_case_keys(v) for v in value]
        return value


class PolicyCompliantFilter(Filter):
    """Filter resources based on Azure Policy compliance status

    Filter resources by their current Azure Policy compliance status.

    You can specify if you want to filter compliant or non-compliant resources.

    You can provide a list of Azure Policy definitions display names or names to limit
    amount of non-compliant resources. By default it returns a list of all non-compliant
    resources.

    .. code-block :: yaml

       policies:
        - name: non-compliant-vms
          resource: azure.vm
          filters:
            - type: policy-compliant
              compliant: false
              definitions:
                - "Definition display name 1"
                - "Definition display name 2"

    """
    schema = type_schema('policy-compliant', required=['type', 'compliant'],
                         compliant={'type': 'boolean'},
                         definitions={'type': 'array'})
    schema_alias = True

    def __init__(self, data, manager=None):
        super(PolicyCompliantFilter, self).__init__(data, manager)
        self.compliant = self.data['compliant']
        self.definitions = self.data.get('definitions')

    def process(self, resources, event=None):
        s = self.manager.get_session()
        definition_ids = None

        # Translate definitions display names into ids
        if self.definitions:
            policyClient = s.client("azure.mgmt.resource.policy.PolicyClient")
            definitions = [d for d in policyClient.policy_definitions.list()]
            definition_ids = [d.id.lower() for d in definitions
                              if d.display_name in self.definitions or
                              d.name in self.definitions]

        # Find non-compliant resources
        client = s.client('azure.mgmt.policyinsights.PolicyInsightsClient')
        query = client.policy_states.list_query_results_for_subscription(
            policy_states_resource='latest', subscription_id=s.subscription_id)
        # 'latest' returns compliant states alongside non-compliant ones, so the state
        # itself has to be checked; matching on the definition alone matches everything.
        non_compliant = [
            f.resource_id.lower() for f in query
            if f.compliance_state and f.compliance_state.lower() == 'noncompliant'
            and (not definition_ids or f.policy_definition_id.lower() in definition_ids)]

        if self.compliant:
            return [r for r in resources if r['id'].lower() not in non_compliant]
        else:
            return [r for r in resources if r['id'].lower() in non_compliant]


class PolicyComponentsFilter(ListItemFilter):
    """Filter resources on the Azure Policy compliance of their components

    Azure Policy definitions in a Resource Provider mode -- the ``Microsoft.*.Data``
    modes -- are evaluated against a resource's components rather than against the
    resource itself, and write no record to the policy states that ``policy-compliant``
    reads. Component compliance is only available through this filter.

    What a component is depends on the mode: pods and containers under
    ``Microsoft.Kubernetes.Data``, certificates and keys under ``Microsoft.KeyVault.Data``.
    Each item is a component compliance record carrying ``componentId``, ``componentType``,
    ``complianceState`` and the definition that produced it; for Kubernetes ``componentId``
    is ``namespace/name``. Unless ``count`` is used, the components that matched are
    annotated onto the resource under ``c7n:PolicyComponents``.

    Only states evaluated in the last 24 hours are considered, which is the query's own
    default window. The Kubernetes add-on reports every 15 minutes and comfortably fits
    inside it; a mode evaluated on the slower standard cycle may not.

    A component is reported once per assignment that reaches it, so the same pod comes
    back twice when a definition is assigned directly and again through an initiative.
    Match on ``policyAssignmentName`` as well when counting, or the count doubles.

    :example:

    Clusters with a component that fails the host namespace sharing built-in.

    .. code-block:: yaml

        policies:
          - name: aks-pods-sharing-host-namespaces
            resource: azure.aks
            filters:
              - type: policy-components
                attrs:
                  - complianceState: NonCompliant
                  - policyDefinitionName: 47a1ee2f-2a2a-4576-bf2a-e0e36709c2b8
    """

    schema = type_schema(
        'policy-components',
        attrs={'$ref': '#/definitions/filters_common/list_item_attrs'},
        count={'type': 'number'},
        count_op={'$ref': '#/definitions/filters_common/comparison_operators'},
    )
    annotate_items = True
    item_annotation_key = 'c7n:PolicyComponents'

    # policyStates can expand component detail, but only at resource scope, and the
    # expansion carries just id/type/name/timestamp/complianceState -- no per-component
    # policy definition, so a definition cannot be named. Kubernetes mode also writes no
    # parent policy state for the expansion to hang off. Hence componentPolicyStates.
    #
    # It has no operation group in azure-mgmt-policyinsights 1.0.1, and the 1.1.0bN
    # previews that add one paginate with GET, while ARM serves this endpoint by POST
    # only. So issue the request directly rather than take that dependency. Going through
    # the client keeps the session's auth, retry and api-stats policies.
    api_version = '2024-10-01'

    def get_item_values(self, resource):
        client = self.manager.get_session().client(
            'azure.mgmt.policyinsights.PolicyInsightsClient')
        url = (f"{resource['id']}/providers/Microsoft.PolicyInsights"
               "/componentPolicyStates/latest/queryResults")
        response = client._send_request(HttpRequest(
            'POST', url, params={'api-version': self.api_version}))
        # A failed query is left to raise. The permission it needs is held at the
        # subscription, so the ordinary failure is every resource rather than one, and
        # answering "no non-compliant components" because the components could not be
        # read is the silence this filter exists to remove.
        response.raise_for_status()
        # Unlike policyStates, this query carries no nextLink in its contract, so the
        # whole set comes back in one body.
        return response.json().get('value', [])


class AzureOffHour(OffHour):

    # Override get_tag_value because Azure stores tags differently from AWS
    def get_tag_value(self, i):
        tag_value = TagHelper.get_tag_value(resource=i,
                                            tag=self.tag_key,
                                            utf_8=True)

        if tag_value is not False:
            tag_value = tag_value.lower().strip("'\"")
        return tag_value


class AzureOnHour(OnHour):

    # Override get_tag_value because Azure stores tags differently from AWS
    def get_tag_value(self, i):
        tag_value = TagHelper.get_tag_value(resource=i,
                                            tag=self.tag_key,
                                            utf_8=True)

        if tag_value is not False:
            tag_value = tag_value.lower().strip("'\"")
        return tag_value


class FirewallRulesFilter(Filter, metaclass=ABCMeta):
    """Filters resources by the firewall rules

    Rules can be specified as x.x.x.x-y.y.y.y or x.x.x.x or x.x.x.x/y.

    With the exception of **equal** all modes reference total IP space and ignore
    specific notation.

    **include**: True if all IP space listed is included in firewall.

    **any**: True if any overlap in IP space exists.

    **only**: True if firewall IP space only includes IPs from provided space
    (firewall is subset of provided space).

    **equal**: the list of IP ranges or CIDR that firewall rules must match exactly.

    **IMPORTANT**: this filter ignores all bypass rules. If you want to ensure your resource is
    not available for other Azure Cloud services or from the Portal, please use ``firewall-bypass``
    filter.

    :example:

    .. code-block:: yaml

            policies:
                - name: servers-with-firewall
                  resource: azure.sqlserver
                  filters:
                      - type: firewall-rules
                        include:
                            - '131.107.160.2-131.107.160.3'
                            - 10.20.20.0/24

    :example:

    For SQL Server and Postresql Server, Azure represents the service bypass as firewall rule
    allowing traffic from "0.0.0.0" (this allows traffic from all other azure services). By
    default the firewall filter for these resources ignores this rule during evaluation. To
    include it in the evaluation set the "include-azure-services" flag to true. For example,
    to find all Postgresql Servers where traffic is allowed from all Azure services:

    .. code-block:: yaml

        policies:
          - name: postgres-servers-open-from-azure
            resource: azure.sqlserver
            filters:
              - type: firewall-rules
                include-azure-services: true
                equal:
                  - '0.0.0.0'

    """

    schema = {
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'type': {'enum': ['firewall-rules']},
            'include': {'type': 'array', 'items': {'type': 'string'}},
            'any': {'type': 'array', 'items': {'type': 'string'}},
            'only': {'type': 'array', 'items': {'type': 'string'}},
            'equal': {'type': 'array', 'items': {'type': 'string'}},
            'include-azure-services': {'type': 'boolean'}
        },
        'oneOf': [
            {"required": ["type", "include"]},
            {"required": ["type", "any"]},
            {"required": ["type", "only"]},
            {"required": ["type", "equal"]}
        ]
    }

    schema_alias = True
    log = logging.getLogger('custodian.azure.filters.FirewallRulesFilter')

    def __init__(self, data, manager=None):
        super(FirewallRulesFilter, self).__init__(data, manager)
        self.policy_include = None
        self.policy_equal = None
        self.policy_any = None
        self.policy_only = None
        self.client = None

    def process(self, resources, event=None):
        self.policy_include = IpRangeHelper.parse_ip_ranges(self.data, 'include')
        self.policy_equal = IpRangeHelper.parse_ip_ranges(self.data, 'equal')
        self.policy_any = IpRangeHelper.parse_ip_ranges(self.data, 'any')
        self.policy_only = IpRangeHelper.parse_ip_ranges(self.data, 'only')

        self.client = self.manager.get_client()

        result, _ = ThreadHelper.execute_in_parallel(
            resources=resources,
            event=event,
            execution_method=self._check_resources,
            executor_factory=self.executor_factory,
            log=self.log
        )

        return result

    def _check_resources(self, resources, event):
        return [r for r in resources if self._check_resource(r)]

    @abstractmethod
    def _query_rules(self, resource):
        """
        Queries firewall rules for a resource. Override in concrete classes.
        :param resource:
        :return: A set of netaddr.IPSet with rules defined for the resource.
        """
        raise NotImplementedError()

    def _check_resource(self, resource):
        resource_rules = self._query_rules(resource)
        ok = self._check_rules(resource_rules)
        return ok

    def _check_rules(self, resource_rules):
        if self.policy_equal is not None:
            return self.policy_equal == resource_rules

        elif self.policy_include is not None:
            return self.policy_include.issubset(resource_rules)

        elif self.policy_any is not None:
            return not self.policy_any.isdisjoint(resource_rules)

        elif self.policy_only is not None:
            return resource_rules.issubset(self.policy_only)
        else:  # validated earlier, can never happen
            raise FilterValidationError("Internal error.")


class FirewallBypassFilter(Filter, metaclass=ABCMeta):
    """Filters resources by the firewall bypass rules
    """

    @staticmethod
    def schema(values):
        return type_schema(
            'firewall-bypass',
            required=['mode', 'list'],
            **{
                'mode': {'enum': ['include', 'equal', 'any', 'only']},
                'list': {'type': 'array', 'items': {'enum': values}}
            })

    log = logging.getLogger('custodian.azure.filters.FirewallRulesFilter')

    def __init__(self, data, manager=None):
        super(FirewallBypassFilter, self).__init__(data, manager)
        self.mode = self.data['mode']
        self.list = set(self.data['list'])
        self.client = None

    def process(self, resources, event=None):
        self.client = self.manager.get_client()

        result, _ = ThreadHelper.execute_in_parallel(
            resources=resources,
            event=event,
            execution_method=self._check_resources,
            executor_factory=self.executor_factory,
            log=self.log
        )

        return result

    def _check_resources(self, resources, event):
        return [r for r in resources if self._check_resource(r)]

    @abstractmethod
    def _query_bypass(self, resource):
        """
        Queries firewall rules for a resource. Override in concrete classes.
        :param resource:
        :return: A set of netaddr.IPSet with rules defined for the resource.
        """
        raise NotImplementedError()

    def _check_resource(self, resource):
        bypass_set = set(self._query_bypass(resource))
        ok = self._check_bypass(bypass_set)
        return ok

    def _check_bypass(self, bypass_set):
        if self.mode == 'equal':
            return self.list == bypass_set

        elif self.mode == 'include':
            return self.list.issubset(bypass_set)

        elif self.mode == 'any':
            return not self.list.isdisjoint(bypass_set)

        elif self.mode == 'only':
            return bypass_set.issubset(self.list)
        else:  # validated earlier, can never happen
            raise FilterValidationError("Internal error.")


class ResourceLockFilter(Filter):
    """
    Filter locked resources.
    Lock can be of 2 types: ReadOnly and CanNotDelete. To filter any lock, use "Any" type.
    Lock type is optional, by default any lock will be applied to the filter.
    To get unlocked resources, use "Absent" type.

    :example:

    Get all keyvaults with ReadOnly lock:

    .. code-block :: yaml

       policies:
        - name: locked-keyvaults
          resource: azure.keyvault
          filters:
            - type: resource-lock
              lock-type: ReadOnly

    :example:

    Get all locked sqldatabases (any type of lock):

    .. code-block :: yaml

       policies:
        - name: locked-sqldatabases
          resource: azure.sqldatabase
          filters:
            - type: resource-lock

    :example:

    Get all unlocked resource groups:

    .. code-block :: yaml

       policies:
        - name: unlock-rgs
          resource: azure.resourcegroup
          filters:
            - type: resource-lock
              lock-type: Absent

    """

    schema = type_schema(
        'resource-lock', required=['type'],
        **{
            'lock-type': {'enum': ['ReadOnly', 'CanNotDelete', 'Any', 'Absent']},
        })

    schema_alias = True
    log = logging.getLogger('custodian.azure.filters.ResourceLockFilter')

    def __init__(self, data, manager=None):
        super(ResourceLockFilter, self).__init__(data, manager)
        self.lock_type = self.data.get('lock-type', 'Any')

    def process(self, resources, event=None):
        resources, exceptions = ThreadHelper.execute_in_parallel(
            resources=resources,
            event=event,
            execution_method=self._process_resource_set,
            executor_factory=self.executor_factory,
            log=self.log
        )
        if exceptions:
            raise exceptions[0]
        return resources

    def _process_resource_set(self, resources, event=None):
        client = self.manager.get_client('azure.mgmt.resource.locks.ManagementLockClient')
        result = []
        for resource in resources:
            if is_resource_group(resource):
                locks = [r.serialize(True) for r in
                         client.management_locks.list_at_resource_group_level(
                    resource['name'])]
            else:
                locks = [r.serialize(True) for r in client.management_locks.list_at_resource_level(
                    resource['resourceGroup'],
                    ResourceIdParser.get_namespace(resource['id']),
                    ResourceIdParser.get_resource_name(resource.get('c7n:parent-id')) or '',
                    ResourceIdParser.get_resource_type(resource['id']),
                    resource['name'])]

            if StringUtils.equal('Absent', self.lock_type) and not locks:
                result.append(resource)
            else:
                for lock in locks:
                    if StringUtils.equal('Any', self.lock_type) or \
                            StringUtils.equal(lock['properties']['level'], self.lock_type):
                        result.append(resource)
                        break

        return result


class CostFilter(ValueFilter):
    """
    Filter resources by the cost consumed over a timeframe.

    Total cost for the resource includes costs for all of it child resources if billed
    separately (e.g. SQL Server and SQL Server Databases). Warning message is logged if we detect
    different currencies.

    Timeframe options:

      - Number of days before today

      - All days in current calendar period until today:

        - ``WeekToDate``
        - ``MonthToDate``

      - All days in the previous calendar period:

        - ``TheLastMonth``
        - ``TheLastBillingMonth``

    :examples:

    SQL servers that were cost more than 2000 in the last month.

    .. code-block:: yaml

            policies:
                - name: expensive-sql-servers-last-month
                  resource: azure.sqlserver
                  filters:
                  - type: cost
                    timeframe: TheLastMonth
                    op: gt
                    value: 2000

    SQL servers that were cost more than 2000 in the last 30 days not including today.

    .. code-block:: yaml

            policies:
                - name: expensive-sql-servers
                  resource: azure.sqlserver
                  filters:
                  - type: cost
                    timeframe: 30
                    op: gt
                    value: 2000
    """

    preset_timeframes = [i.value for i in TimeframeType if i.value != 'Custom']

    schema = type_schema('cost',
        rinherit=ValueFilter.schema,
        required=['timeframe'],
        key=None,
        **{
            'timeframe': {
                'oneOf': [
                    {'enum': preset_timeframes},
                    {"type": "number", "minimum": 1}
                ]
            }
        })

    schema_alias = True
    log = logging.getLogger('custodian.azure.filters.CostFilter')

    def __init__(self, data, manager=None):
        data['key'] = 'PreTaxCost'  # can also be Currency, but now only PreTaxCost is supported
        super(CostFilter, self).__init__(data, manager)
        self.cached_costs = None

    def __call__(self, i):
        if not self.cached_costs:
            self.cached_costs = self._query_costs()

        id = i['id'].lower() + "/"

        costs = [k.copy() for k in self.cached_costs if (k['ResourceId'] + '/').startswith(id)]

        if not costs:
            return False

        if any(c['Currency'] != costs[0]['Currency'] for c in costs):
            self.log.warning('Detected different currencies for the resource {0}. Costs array: {1}'
                             .format(i['id'], costs))

        total_cost = {
            'PreTaxCost': sum(c['PreTaxCost'] for c in costs),
            'Currency': costs[0]['Currency']
        }
        i[get_annotation_prefix('cost')] = total_cost
        result = super(CostFilter, self).__call__(total_cost)
        return result

    def fix_wrap_rest_response(self, data):
        """
        Azure REST API doesn't match the documentation and the python SDK fails to deserialize
        the response.
        This is a temporal workaround that converts the response into the correct form.
        :param data: partially deserialized response that doesn't match the the spec.
        :return: partially deserialized response that does match the the spec.
        """
        type = data.get('type', None)
        if type != 'Microsoft.CostManagement/query':
            return data
        data['value'] = [data]
        data['nextLink'] = data['properties']['nextLink']
        return data

    def _query_costs(self):
        manager = self.manager
        is_resource_group = manager.type == 'resourcegroup'

        client = manager.get_client('azure.mgmt.costmanagement.CostManagementClient')

        aggregation = {'totalCost': QueryAggregation(name='PreTaxCost', function='Sum')}

        grouping = [QueryGrouping(type='Dimension',
                                  name='ResourceGroupName' if is_resource_group else 'ResourceId')]

        query_filter = None
        if not is_resource_group:
            query_filter = QueryFilter(
                dimensions=QueryComparisonExpression(name='ResourceType',
                                                     operator='In',
                                                     values=[manager.resource_type.resource_type]))

        dataset = QueryDataset(grouping=grouping, aggregation=aggregation, filter=query_filter)

        timeframe = self.data['timeframe']
        time_period = None

        if timeframe not in CostFilter.preset_timeframes:
            end_time = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            start_time = end_time - timedelta(days=timeframe)
            timeframe = 'Custom'
            time_period = QueryTimePeriod(from_property=start_time, to=end_time)

        definition = QueryDefinition(type='ActualCost',
                                     timeframe=timeframe,
                                     time_period=time_period,
                                     dataset=dataset)

        subscription_id = manager.get_session().get_subscription_id()

        scope = '/subscriptions/' + subscription_id

        query = client.query.usage(scope, definition)

        if hasattr(query, '_derserializer'):
            original = query._derserializer._deserialize
            query._derserializer._deserialize = lambda target, data: \
                original(target, self.fix_wrap_rest_response(data))

        result_list = [{query.columns[i].name: v for i, v in enumerate(row)}
                       for row in query.rows]

        for r in result_list:
            if 'ResourceGroupName' in r:
                r['ResourceId'] = scope + '/resourcegroups/' + r.pop('ResourceGroupName')
            r['ResourceId'] = r['ResourceId'].lower()

        return result_list


class ParentFilter(Filter):
    """
    Meta filter that allows you to filter child resources by applying filters to their
    parent resources.

    You can use any filter supported by corresponding parent resource type.

    :examples:

    Find Azure KeyVault Keys from Key Vaults with ``owner:ProjectA`` tag.

    .. code-block:: yaml

        policies:
          - name: kv-keys-from-tagged-keyvaults
            resource: azure.keyvault-key
            filters:
              - type: parent
                filter:
                  type: value
                  key: tags.owner
                  value: ProjectA
    """

    schema = type_schema(
        'parent', filter={'type': 'object'}, required=['type'])
    schema_alias = True

    def __init__(self, data, manager=None):
        super(ParentFilter, self).__init__(data, manager)
        self.parent_manager = self.manager.get_parent_manager()
        self.parent_filter = self.parent_manager.filter_registry.factory(
            self.data['filter'],
            self.parent_manager)

    def process(self, resources, event=None):
        parent_resources = self.parent_filter.process(self.parent_manager.resources())
        parent_resources_ids = [p['id'] for p in parent_resources]
        parent_key = self.manager.resource_type.parent_key
        return [r for r in resources if r[parent_key] in parent_resources_ids]


class AzureAdvisorFilter(RelatedResourceFilter):
    """
    Filter resources by Azure Advisor Recommendations

    Select all categories with 'all'

    :example:

    .. code-block:: yaml

        policies:
          - name: disks-with-cost-recommendations
            resource: azure.disk
            filters:
              - type: advisor-recommendation
                category: Cost
                key: '[].properties.recommendationTypeId'
                op: contains
                value: '48eda464-1485-4dcf-a674-d0905df5054a'
    """

    RelatedResource = "c7n_azure.resources.advisor.AdvisorRecommendation"
    RelatedIdsExpression = "id"
    AnnotationKey = "AdvisorRecommendation"

    schema = type_schema(
        "advisor-recommendation",
        category={'type': 'string'},
        rinherit=RelatedResourceFilter.schema,
        required=['category']
    )

    def _add_annotations(self, related_ids, resource):
        resource[f"c7n:{self.AnnotationKey}"] = self._recommendation_map[
            resource['id'].lower()
        ]

    def get_related(self, resources):
        """
        get_related works a little bit differently here compared to other
        related resource filters namely due to the fact that the parent
        resource (e.g. disk) doesn't have an attribute pointing to a
        advisor recommendation. thus, we need to fetch all recommendations
        first, then map the recommendations to resource ids
        """

        resource_manager = self.get_resource_manager()
        category = self.data.get("category")

        if category == 'all':
            query = None
        else:
            query = {'filter': f"Category eq '{category}'"}

        related = resource_manager.resources(query=[query])
        self._recommendation_map = {}

        for r in related:
            self._recommendation_map.setdefault(
                r["properties"]["resourceMetadata"]["resourceId"].lower(), []
            ).append(r)
        return self._recommendation_map

    def get_related_ids(self, resource):
        # normalize to lower case
        return [i.lower() for i in super().get_related_ids(resource)]

    @classmethod
    def register_resource(cls, registry, resource_class):
        resource_class.filter_registry.register("advisor-recommendation", cls)


resources.subscribe(AzureAdvisorFilter.register_resource)
