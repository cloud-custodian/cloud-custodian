.. _advanced:

Advanced Usage
==============

* :ref:`run-multiple-regions`
* :ref:`report-multiple-regions`
* :ref:`report-custom-fields`
* :ref:`policy_resource_limits`

.. _run-multiple-regions:

Running against multiple regions
--------------------------------

By default Cloud Custodian determines the region to run against in the following
order:

 * the ``--region`` flag
 * the ``AWS_DEFAULT_REGION`` environment variable
 * the region set in the ``~/.aws/config`` file

It is possible to run policies against multiple regions by specifying the ``--region``
flag multiple times::

  custodian run -s out --region us-east-1 --region us-west-1 policy.yml

If a supplied region does not support the resource for a given policy that region will
be skipped.

The special ``all`` keyword can be used in place of a region to specify the policy
should run against `all applicable regions
<https://aws.amazon.com/about-aws/global-infrastructure/regional-product-services/>`_
for the policy's resource::

  custodian run -s out --region all policy.yml

Note: when running reports against multiple regions the output is placed in a different
directory than when running against a single region.  See the multi-region reporting
section below.

.. _report-multiple-regions:

Reporting against multiple regions
----------------------------------

When running against multiple regions the output files are placed in a different
location that when running against a single region.  When generating a report, specify
multiple regions the same way as with the ``run`` command::

   custodian report -s out --region us-east-1 --region us-west-1 policy.yml

A region column will be added to reports generated that include multiple regions to
indicate which region each row is from.

.. _scheduling-policy-execution:


Conditional Policy Execution
----------------------------

Cloud Custodian can skip policies that are included in a policy file when running if
the policy specifies conditions that aren't met by the current environment.


The available environment keys are


==========   ========================================================================
Key          Description
==========   ========================================================================
name         Name of the policy
region       Region the policy is being evaluated in.
resource     The resource type of the policy.
account_id   The account id (subscription, project) the policy is being evaluated in.
provider     The name of the cloud provider (aws, azure, gcp, etc)
policy       The policy data as structure
now          The current time
account      When running in c7n-org, current account info per account config file
==========   ========================================================================


As an example, one can set up policy conditions to only execute between a given
set of dates.

.. code-block:: yaml


  policies:

    # other compliance related policies that
    # should always be running...

    - name: holiday-break-stop
      description: |
        This policy will stop all EC2 instances
        if the current date is between  12-15-2018
        to 12-31-2018 when the policy is run.

        Use this in conjunction with a cron job
        to ensure that the environment is fully
        turned off during the break.
      resource: ec2
      conditions:
         - type: value
           key: now
           op: greater-than
           value_type: date
           value: "2018-12-15"
         - type: value
           key: now
           op: less-than
           value_type: date
           value: "2018-12-31"
      filters:
        - "tag:holiday-off-hours": present
      actions:
        - stop

    - name: holiday-break-start
      description: |
        This policy will start up all EC2 instances
        and only run on 1-1-2019.
      resource: ec2
      conditions:
        - type: value
          key: now
          value_type: date
          op: greater-than
          value: "2009-1-1"
        - type: value
          key: now
          value_type: date
          op: less-than
          value: "2019-1-1 23:59:59"
      filters:
        - "tag:holiday-off-hours": present
      actions:
        - start


If a policy is executing in a serverless mode, the above environment keys
are evaluated *during the deployment* of the policy using ``type: value``
conditions (any ``type: event`` conditions are skipped).  The *execution*
of the policy will evaluate these again, but will also include the
triggering ``event``.  These events can be evaluated using a ``type:
event`` condition.  This is useful for cases where you have a more complex
condition than can be handled by an event ``pattern`` expression, but you
want to short-circuit the execution before it queries the resources.

For instance, the below example will only deploy the policy to the
``us-west-2`` and ``us-east-2`` regions.  The policy will stop execution
before querying any resources if the event looks like it was created by a
service or automation identity matching a complex regular expression.

.. code-block:: yaml

  policies:
    - name: ec2-auto-tag-creator
      description: Auto-tag Creator on EC2 if not set.
      resource: aws.ec2
      mode:
        type: cloudtrail
        events:
         - RunInstances
      conditions:
        - type: value           ─▶ evaluated at deployment and execution
          key: region
          op: in
          value:
            - us-east-2
            - us-west-2
        - not:
          - type: event         ─▶ evaluated at execution only
            key: "detail.userIdentity.arn"
            op: regex-case
            value: '.*(CloudCustodian|Jenkins|AWS.*ServiceRole|LambdaFunction|\/sfr-|\/i-|\d{8,}$)'
      filters:
        - "tag:Creator": empty
      actions:
        - type: auto-tag-user
          tag: Creator



.. _policy_variables:

Policy variables
----------------

Policy values can use variables in braces, such as
``"{account_id}-logs"``, written in Python's format string syntax. Custodian
fills them in when it loads the policy.

Custodian supplies these standard variables:

==============   ==============================================================
Variable         Value
==============   ==============================================================
account_id       The account id (subscription, project) the policy runs in.
region           The region the policy runs in.
partition        The AWS partition, such as ``aws`` or ``aws-cn``.
now              The time of the run. See :ref:`policy_date_variables`.
==============   ==============================================================

You can supply your own variables too:

* ``custodian run`` takes ``--vars-file``, a YAML or JSON file that maps
  variable names to values.
* c7n-org takes a ``vars`` mapping on each account in its config file, and a
  top-level ``vars`` mapping for every account.
* c7n-left also supplies the CI environment as ``{env[NAME]}``.

.. code-block:: yaml

  # vars.yml
  charge_code: xyz

.. code-block:: yaml

  policies:

    - name: ec2-check-cost-center
      resource: aws.ec2
      filters:
        - "tag:CostCenter": "{charge_code}"

A standard variable always wins over one you supply with the same name.

Quote a value that is only a variable, such as ``"{charge_code}"``. Unquoted,
YAML reads it as a mapping. Do not put spaces inside the braces:
``{ charge_code }`` is not a variable.

If a variable that a string uses is missing, Custodian leaves the whole
string as written. In ``"{account_id}-{charge_code}"`` with no
``charge_code``, Custodian does not fill in ``{account_id}`` either. Give the
variable a default to avoid this.

Some filters and actions fill in their own variables when they run, such as
``{op}`` and ``{action_date}`` in ``mark-for-op``, or ``{queue_arn}`` in an SQS
``has-statement`` filter. Custodian leaves these strings for the filter or
action to fill in.

Two other things look similar but are separate:

* The top-level ``vars:`` key in a policy file holds YAML anchors for reuse
  across policies. It does not define variables.
* The ``--output-dir`` and ``--log-group`` options take their own variables,
  such as ``{uuid}``. See :ref:`usage`.

.. _policy_variable_defaults:

Default values
~~~~~~~~~~~~~~

For a simple case, put the default inline after a ``|``:

.. code-block:: yaml

  policies:

    - name: untagged-cost-center
      resource: aws.ec2
      filters:
        - "tag:CostCenter": "{charge_code|unknown}"

An inline default is plain text, and its value is always a string. Write it
with no spaces around the ``|``. The text cannot hold ``{``, ``}``, ``:`` or
``!``, so it cannot refer to another variable or hold an ARN or URL. An inline
default also cannot take a format spec. Custodian rejects a policy that breaks
these rules when it validates or loads the policy. Use ``var-defaults`` for
any other default.

The name before the ``|`` can look up a key, index or attribute. The default
applies when any part is missing. For example, in c7n-left
``{env[REPO]|local}`` gives ``local`` when ``REPO`` is not set.

For other cases, declare the defaults on the policy with ``var-defaults``:

.. code-block:: yaml

  policies:

    - name: old-instances-in-unknown-environments
      resource: aws.ec2
      var-defaults:
        environments: [dev, prod]
        max_age: 30
        # a default can use the standard variables
        role: "arn:aws:iam::{account_id}:role/Default"
      filters:
        - type: value
          key: "tag:Environment"
          op: not-in
          value: "{environments}"
        - type: value
          key: LaunchTime
          value_type: age
          op: greater-than
          value: "{max_age}"

Each default keeps its YAML type when the value is the variable alone, so
``"{environments}"`` becomes a list and ``"{max_age}"`` becomes a number.
The schema check runs before Custodian fills in variables, so use a typed default
only where the schema also accepts a string.

A default can refer to the standard variables and to the variables you supply,
but not to another default. A variable you supply always wins over its
default, and so does a standard variable.

.. note::

   Defaults apply when the policy loads. Do not give a default to a variable
   that a filter or action fills in when it runs, such as ``{queue_arn}``.
   The default would replace the value that the filter or action supplies.

.. _policy_date_variables:

Dates in policies
~~~~~~~~~~~~~~~~~

The ``{now}`` variable interpolates the time of the run into policy values. It
takes an optional offset, an optional strftime, or both, in that order.

.. code-block:: yaml

  policies:

    - name: expiring-soon
      resource: aws.ec2
      actions:
        - type: tag
          key: expires
          # offset and strftime
          value: "retire after {now:+30d%Y-%m-%d}"

The offset is a sign, a number and a unit, where the unit is ``d`` for days,
``h`` for hours or ``M`` for minutes. ``+30d`` is thirty days from now and
``-7d`` is seven days ago. Several can be combined, so ``{now:-1d+2h}`` is
yesterday plus two hours.

An offset only counts at the front of the spec. A hyphen later in one is
literal, so ``{now:retain-30d_%Y%m%d}`` keeps the ``retain-30d_`` and a
strftime width such as ``%-3d`` is left to strftime.

With no strftime of its own, ``{now}`` renders in whatever format the resource
declares, and otherwise as a plain datetime. Google Cloud resources declare RFC
3339, ``2026-08-22T14:31:07Z``, because that is the shape its APIs return
timestamps in.

That matters when a date is compared as a string. The timestamps Google returns
sort correctly against each other, but a plain datetime does not sort against
them: ``2026-08-22 14:31:07`` is lower than every time on the same day, because
a space sorts below the ``T``. So the comparison below quietly matches jobs that
are older than the cutoff unless ``{now}`` comes out in the same shape as the
field it is compared to.

.. code-block:: yaml

  policies:

    - name: custom-jobs-from-the-last-90-days
      resource: gcp.vertex-ai-custom-job
      filters:
        - type: value
          key: createTime
          op: greater-than
          # renders as 2026-08-22T14:31:07Z, the same shape as createTime
          value: "{now:-90d}"

.. note::

   ``{now}`` is not expanded during serverless execution. The tag and notify
   actions resolve it themselves when they run, so a tag value still gets the
   time of the run. Anywhere else, such as the filter above, it reaches the
   policy unresolved, so use it in pull mode policies.

.. _policy_resource_limits:

Limiting how many resources custodian affects
---------------------------------------------

Custodian by default will operate on as many resources exist within an
environment that match a policy's filters. Custodian also allows policy
authors to stop policy execution if a policy affects more resources than
expected, either as a number of resources or as a percentage of total extant
resources.

.. code-block:: yaml

  policies:

    - name: log-delete
      description: |
        This policy will delete all log groups
        that haven't been written to in 5 days.

        As a safety belt, it will stop execution
        if the number of log groups that would
        be affected is more than 5% of the total
        log groups in the account's region.
      resource: aws.log-group
      max-resources-percent: 5
      filters:
        - type: last-write
          days: 5


Max resources can also be specified as an absolute number using
`max-resources` specified on a policy. When executing if the limit
is exceeded, policy execution is stopped before taking any actions::

  custodian run -s out policy.yml
  custodian.commands:ERROR policy: log-delete exceeded resource limit: 2.5% found: 1 total: 1

If metrics are being published :code:`(-m/--metrics)` then an additional
metric named `ResourceCount` will be published with the number
of resources that matched the policy.

Max resources can also be specified as an object with an `or` or `and` operator
if you would like both a resource percent and a resource amount enforced.


.. code-block:: yaml

  policies:

    - name: log-delete
      description: |
        This policy will not execute if
        the resources affected are over 50% of
        the total resource type amount and that
        amount is over 20.
      resource: aws.log-group
      max-resources:
        percent: 50
        amount: 20
        op: and
      filters:
        - type: last-write
          days: 5
      actions:
        - delete


.. _report-custom-fields:

Adding custom fields to reports
-------------------------------

Reports use a default set of fields that are resource-specific.  To add other fields
use the ``--field`` flag, which can be supplied multiple times.  The syntax is:
``--field KEY=VALUE`` where KEY is the header name (what will print at the top of
the column) and the VALUE is a JMESPath expression accessing the desired data::

  custodian report -s out --field Image=ImageId policy.yml

If hyphens or other special characters are present in the JMESPath it may require
quoting, e.g.::

  custodian report -s . --field "AccessKey1LastRotated"='"c7n:credential-report".access_keys[0].last_rotated' policy.yml

To remove the default fields and only add the desired ones, the ``--no-default-fields``
flag can be specified and then specific fields can be added in, e.g.::

  custodian report -s out --no-default-fields --field Image=ImageId policy.yml
