# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0


import sys
import types
from unittest import mock

from .common import BaseTest

from c7n.provider import get_resource_class, import_resource_classes
from c7n.resources import load_resources
from c7n.resources.resource_map import ResourceMap


def get_mixed_resource_map():
    healthy_module = types.ModuleType("c7n_test_healthy_module")
    healthy_resource = type("HealthyResource", (), {})
    direct_resource = type("DirectResource", (), {})
    healthy_module.HealthyResource = healthy_resource
    resource_map = {
        "x.healthy": "c7n_test_healthy_module.HealthyResource",
        "x.missing": "nope_missing_module.MissingResource",
        "x.direct": direct_resource,
    }
    return resource_map, healthy_module, healthy_resource, direct_resource


class ProviderTest(BaseTest):

    def test_import_resource_classes(self):
        rtypes, missing = import_resource_classes(
            ResourceMap, ('aws.ec2', 'aws.app-elb', 'aws.foobar'))
        self.assertEqual(len(rtypes), 2)
        self.assertEqual([r.type for r in rtypes], ['ec2', 'app-elb'])
        self.assertEqual(missing, ['aws.foobar'])

    def test_import_resource_classes_missing_module_all_types(self):
        resource_map = {
            "x.alpha": "nope_missing_module.Alpha",
            "x.beta": "nope_missing_module.Beta",
        }
        with self.assertLogs("c7n.providers", level="WARNING") as logs:
            rtypes, missing = import_resource_classes(
                resource_map, ["x.alpha", "x.beta"])
        self.assertEqual(rtypes, [])
        self.assertEqual(missing, [])
        self.assertIn("unable to import x.alpha from nope_missing_module", logs.output[0])
        self.assertIn("unable to import x.beta from nope_missing_module", logs.output[1])

    def test_import_resource_classes_missing_module_tuple_input(self):
        resource_map = {
            "x.alpha": "nope_missing_module.Alpha",
            "x.beta": "nope_missing_module.Beta",
        }
        with self.assertLogs("c7n.providers", level="WARNING") as logs:
            rtypes, missing = import_resource_classes(
                resource_map, ("x.alpha", "x.beta"))
        self.assertEqual(rtypes, [])
        self.assertEqual(missing, [])
        self.assertEqual(len(logs.output), 2)

    def test_import_resource_classes_missing_module_type_subset(self):
        resource_map = {
            "x.alpha": "nope_missing_module.Alpha",
            "x.beta": "nope_missing_module.Beta",
        }
        with self.assertLogs("c7n.providers", level="WARNING") as logs:
            rtypes, missing = import_resource_classes(resource_map, ["x.alpha"])
        self.assertEqual(rtypes, [])
        self.assertEqual(missing, [])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("unable to import x.alpha from nope_missing_module", logs.output[0])

    def test_import_resource_classes_missing_module_mixed_resources(self):
        resource_map, healthy_module, healthy_resource, direct_resource = get_mixed_resource_map()
        requested = ["x.healthy", "x.missing", "x.direct", "x.unknown"]
        with mock.patch.dict(sys.modules, {"c7n_test_healthy_module": healthy_module}):
            with self.assertLogs("c7n.providers", level="WARNING") as logs:
                rtypes, missing = import_resource_classes(resource_map, requested)
        self.assertEqual(rtypes, [healthy_resource, direct_resource])
        self.assertEqual(missing, ["x.unknown"])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("unable to import x.missing from nope_missing_module", logs.output[0])
        self.assertEqual(requested, ["x.healthy", "x.missing", "x.direct", "x.unknown"])

    def test_import_resource_classes_missing_module_wildcard(self):
        resource_map, healthy_module, healthy_resource, direct_resource = get_mixed_resource_map()
        with mock.patch.dict(sys.modules, {"c7n_test_healthy_module": healthy_module}):
            with self.assertLogs("c7n.providers", level="WARNING") as logs:
                rtypes, missing = import_resource_classes(resource_map, ("*",))
        self.assertEqual(rtypes, [healthy_resource, direct_resource])
        self.assertEqual(missing, [])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("unable to import x.missing from nope_missing_module", logs.output[0])

#    def test_import_resource_classes_wildcard(self):
#        rtypes = import_resource_classes(ResourceMap, ('*',))

    def test_get_resource_class(self):
        with self.assertRaises(KeyError) as ectx:
            get_resource_class('aws.xyz')
        self.assertIn("resource: xyz", str(ectx.exception))

        with self.assertRaises(KeyError) as ectx:
            get_resource_class('xyz.foo')
        self.assertIn("provider: xyz", str(ectx.exception))

        load_resources(('aws.ec2',))
        ec2 = get_resource_class('aws.ec2')
        self.assertEqual(ec2.type, 'ec2')
