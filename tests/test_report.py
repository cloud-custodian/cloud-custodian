# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
from datetime import datetime
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from c7n.exceptions import InvalidOutputConfig
from c7n.reports import csvout, report
from c7n.reports.csvout import (
    Formatter,
    sanitize_csv_rows,
    sanitize_csv_value,
    strip_output_path,
)
from .common import BaseTest, load_data


class TestReportSources(BaseTest):

    def setUp(self):
        self.options = SimpleNamespace(
            field=[], no_default_fields=False, all_findings=False, format="csv"
        )
        self.start_date = datetime(2026, 1, 1)

    def test_unsupported_sources_are_rejected_before_context_initialization(self):
        for scheme, backend in [
            ("azure", "Azure Blob Storage"),
            ("gs", "Google Cloud Storage"),
        ]:
            with self.subTest(scheme=scheme):
                local = self.load_policy({"name": "local", "resource": "ec2"})
                remote = self.load_policy(
                    {"name": "remote", "resource": "ec2"},
                    output_dir=f"{scheme}://example/private-prefix",
                )
                initialize = Mock(side_effect=AssertionError("Initialized report context"))
                self.patch(local.ctx, "initialize", initialize)
                self.patch(remote.ctx, "initialize", initialize)
                output, raw = StringIO(), StringIO()
                with self.assertRaisesRegex(InvalidOutputConfig, backend) as error:
                    report([local, remote], self.start_date, self.options, output, raw)
                initialize.assert_not_called()
                self.assertNotIn("private-prefix", str(error.exception))
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(raw.getvalue(), "")

    def test_local_sources(self):
        policy = self.load_policy({"name": "example", "resource": "ec2"})
        self.patch(policy.ctx, "initialize", Mock())
        root = Path(self.get_temp_dir())
        for name in ("azure-reports", "gs-reports"):
            with self.subTest(name=name):
                directory = root / name
                directory.mkdir()
                (directory / "resources.json").write_text('[{"InstanceId": "i-example"}]')
                policy.options.output_dir = name
                policy.ctx.output = SimpleNamespace(type="file", root_dir=directory)
                output = StringIO()
                report([policy], self.start_date, self.options, output)
                self.assertIn("i-example", output.getvalue())

    def test_s3_source(self):
        policy = self.load_policy(
            {"name": "example", "resource": "ec2"}, output_dir="s3://bucket/logs"
        )
        self.patch(policy.ctx, "initialize", Mock())
        policy.ctx.output = SimpleNamespace(
            type="s3", config={"netloc": "bucket", "path": "logs/example/2026/01/01/00"}
        )
        reader = Mock(return_value=[{
            "InstanceId": "i-example", "CustodianDate": self.start_date
        }])
        self.patch(csvout, "record_set", reader)
        output = StringIO()
        report([policy], self.start_date, self.options, output)
        reader.assert_called_once_with(
            policy.session_factory, "bucket", "logs/example", self.start_date
        )
        self.assertIn("i-example", output.getvalue())


class TestEC2Report(BaseTest):

    def setUp(self):
        data = load_data("report.json")
        self.records = data["ec2"]["records"]
        self.headers = data["ec2"]["headers"]
        self.rows = data["ec2"]["rows"]
        self.p = self.load_policy({"name": "report-test-ec2", "resource": "ec2"})

    def test_default_csv(self):
        self.patch(self.p.resource_manager.resource_type,
                   'default_report_fields', ())
        formatter = Formatter(self.p.resource_manager.resource_type)
        self.assertEqual(
            formatter.to_csv([self.records['full']]),
            [['InstanceId-1', '', 'LaunchTime-1']])

    def test_csv(self):
        p = self.load_policy({"name": "report-test-ec2", "resource": "ec2"})
        formatter = Formatter(p.resource_manager.resource_type)
        tests = [
            (["full"], ["full"]),
            (["minimal"], ["minimal"]),
            (["full", "minimal"], ["full", "minimal"]),
            (["full", "duplicate", "minimal"], ["full", "minimal"]),
        ]
        for rec_ids, row_ids in tests:
            recs = list(map(lambda x: self.records[x], rec_ids))
            rows = list(map(lambda x: self.rows[x], row_ids))
            self.assertEqual(formatter.to_csv(recs), rows)

    def test_custom_fields(self):
        # Test the ability to include custom fields.
        extra_fields = [
            "custom_field=CustomField",
            "missing_field=MissingField",
            "custom_tag=tag:CustomTag",
        ]

        # First do a test with adding custom fields to the normal ones
        formatter = Formatter(
            self.p.resource_manager.resource_type, extra_fields=extra_fields
        )
        recs = [self.records["full"]]
        rows = [self.rows["full_custom"]]
        self.assertEqual(formatter.to_csv(recs), rows)

        # Then do a test with only having custom fields
        formatter = Formatter(
            self.p.resource_manager.resource_type,
            extra_fields=extra_fields,
            include_default_fields=False,
        )
        recs = [self.records["full"]]
        rows = [self.rows["minimal_custom"]]
        self.assertEqual(formatter.to_csv(recs), rows)

    def test_formatter_jmespath_key(self):
        # models a k8s resource, or any that has a jmespath expression for
        # their id and name
        class FakeResource:
            class TypeInfo:
                id = 'metadata.uid'
                name = 'metadata.name'

        formatter = Formatter(
            resource_type=FakeResource.TypeInfo
        )
        records = [
            {'metadata': {'uid': 'foo', 'name': 'bar'}},
            {'metadata': {'uid': 'foo', 'name': 'bar'}}
        ]
        result = formatter.uniq_by_id(records=records)
        self.assertEqual(len(result), 1)


class TestASGReport(BaseTest):

    def setUp(self):
        data = load_data("report.json")
        self.records = data["asg"]["records"]
        self.headers = data["asg"]["headers"]
        self.rows = data["asg"]["rows"]

    def test_csv(self):
        p = self.load_policy({"name": "report-test-asg", "resource": "asg"})
        formatter = Formatter(p.resource_manager.resource_type)
        tests = [
            (["full"], ["full"]),
            (["minimal"], ["minimal"]),
            (["full", "minimal"], ["full", "minimal"]),
            (["full", "duplicate", "minimal"], ["full", "minimal"]),
        ]
        for rec_ids, row_ids in tests:
            recs = list(map(lambda x: self.records[x], rec_ids))
            rows = list(map(lambda x: self.rows[x], row_ids))
            self.assertEqual(formatter.to_csv(recs), rows)


class TestELBReport(BaseTest):

    def setUp(self):
        data = load_data("report.json")
        self.records = data["elb"]["records"]
        self.headers = data["elb"]["headers"]
        self.rows = data["elb"]["rows"]

    def test_csv(self):
        p = self.load_policy({"name": "report-test-elb", "resource": "elb"})
        formatter = Formatter(p.resource_manager.resource_type)
        tests = [
            (["full"], ["full"]),
            (["minimal"], ["minimal"]),
            (["full", "minimal"], ["full", "minimal"]),
            (["full", "duplicate", "minimal"], ["full", "minimal"]),
        ]
        for rec_ids, row_ids in tests:
            recs = list(map(lambda x: self.records[x], rec_ids))
            rows = list(map(lambda x: self.rows[x], row_ids))
            self.assertEqual(formatter.to_csv(recs), rows)


class TestMultiReport(BaseTest):

    def setUp(self):
        data = load_data("report.json")
        self.records = data["ec2"]["records"]
        self.headers = data["ec2"]["headers"]
        self.rows = data["ec2"]["rows"]

    def test_csv(self):
        # Test the extra headers for multi-policy
        p = self.load_policy({"name": "report-test-ec2", "resource": "ec2"})
        formatter = Formatter(
            p.resource_manager.resource_type,
            include_region=True,
            include_policy=True,
        )
        tests = [(["minimal"], ["minimal_multipolicy"])]
        for rec_ids, row_ids in tests:
            recs = list(map(lambda x: self.records[x], rec_ids))
            rows = list(map(lambda x: self.rows[x], row_ids))
            self.assertEqual(formatter.to_csv(recs), rows)

    def test_s3_base_output_path(self):
        """When searching S3 to populate a report, the base output path
        should end with the policy name."""

        policy_name = "my_c7n_policy"
        output_paths = [
            f"logs/{policy_name}",
            f"/logs/{policy_name}",
            f"logs/{policy_name}/2021/01/01/01/",
            f"/logs/{policy_name}/with/more/extra/path/segments",
        ]

        self.assertTrue(all(
            strip_output_path(p, policy_name) == f"logs/{policy_name}"
            for p in output_paths
        ))


class TestCsvSanitize(BaseTest):

    def test_sanitize_csv_value(self):
        self.assertEqual(sanitize_csv_value("=cmd|'/c calc'!A1"), "'=cmd|'/c calc'!A1")
        self.assertEqual(sanitize_csv_value("+1+1"), "'+1+1")
        self.assertEqual(sanitize_csv_value("-2+3"), "'-2+3")
        self.assertEqual(sanitize_csv_value("@SUM(A1)"), "'@SUM(A1)")
        self.assertEqual(sanitize_csv_value("\tHYPERLINK"), "'\tHYPERLINK")
        # ordinary values and non-strings are returned untouched
        self.assertEqual(sanitize_csv_value("i-0abc123"), "i-0abc123")
        self.assertEqual(sanitize_csv_value(""), "")
        self.assertEqual(sanitize_csv_value(5), 5)

    def test_formula_tag_value_is_neutralized(self):
        # a Name tag an attacker set on a resource reaches a report cell
        p = self.load_policy({"name": "report-test-ec2", "resource": "ec2"})
        formatter = Formatter(
            p.resource_manager.resource_type,
            extra_fields=["name=tag:Name"],
            include_default_fields=False,
        )
        record = {
            "LaunchTime": "2020-01-01T00:00:00+00:00",
            "Tags": [{"Key": "Name", "Value": "=cmd|'/c calc'!A1"}],
        }
        rows = formatter.to_csv([record], unique=False)
        self.assertEqual(rows, [["=cmd|'/c calc'!A1"]])
        self.assertEqual(sanitize_csv_rows(rows), [["'=cmd|'/c calc'!A1"]])
