.. _advanced:

Advanced Usage
==============

* :ref:`run-multiple-regions`
* :ref:`report-multiple-regions`
* :ref:`scheduling-policy-execution`
* :ref:`policy_resource_limits`
* :ref:`report-custom-fields`
* :ref:`policy-variable-expansion`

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



.. _policy_date_variables:

Dates in policies
-----------------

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

.. _policy-variable-expansion:

Policy variable expansion
-------------------------

Policy authors can take advantage of variables to make policies easier to manage. These variables come in multiple forms:

File-level ``vars`` block
~~~~~~~~~~~~~~~~~~~~~~~~~

A ``vars`` block at the top of a policy file allows multiple policies to reference the same shared value. The :doc:`Elastic IP cleanup policy </aws/examples/eipgarbagecollect>` is a good illustration - it defines shared values at the top of the file including a common policy execution mode:

.. code-block:: yaml

  vars:
    run_mode: &run_mode
      type: periodic
      schedule: "rate(1 day)"
      tags:
        app: "c7n"
        env: "tools"
        account: "{account_id}"

In this example ``&run_mode`` represents a *YAML anchor*. If several policies in the same file need to run on the same schedule, they can use the *YAML alias* ``*run_mode`` in their ``mode`` blocks. That avoids some risk of typos or inconsistencies, and allows the mode to be changed in a single place later:

.. code-block:: yaml

  policies:
    - name: unused-eip-mark
      resource: network-addr
      mode:
        <<: *run_mode

    - name: unused-eip-unmark-if-in-use
      resource: network-addr
      mode:
        <<: *run_mode

TODO
----

* Standard runtime variables

  * account_id

  * region

  * now

  * less used but available: partition, policy

* Filter/action-level variables

* Disambiguate `c7n-org variables </tools/c7n-org.html#defining-and-using-variables>`_
