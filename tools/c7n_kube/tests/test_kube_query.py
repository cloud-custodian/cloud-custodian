# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
from unittest.mock import patch

from common_kube import KubeTest

from kubernetes.client import ApiClient, CoreV1Api


class TestResourceQuery(KubeTest):
    def get_query(self, query):
        manager = self.load_policy({"name": "pods", "resource": "k8s.pod"}).resource_manager
        # Set directly: the policy schema only allows a list, but programmatic
        # callers may build policy data with a single dict.
        if query is not None:
            manager.data["query"] = query
        return manager.get_resource_query()

    def test_query_fragments_merged_into_list_kwargs(self):
        self.assertEqual(
            self.get_query(
                [
                    {"field_selector": "status.phase=Running"},
                    {"label_selector": "app=nginx"},
                ]
            ),
            {"field_selector": "status.phase=Running", "label_selector": "app=nginx"},
        )

    def test_query_last_fragment_wins_on_collision(self):
        self.assertEqual(
            self.get_query([{"label_selector": "app=a"}, {"label_selector": "app=b"}]),
            {"label_selector": "app=b"},
        )

    def test_query_single_dict(self):
        self.assertEqual(
            self.get_query({"label_selector": "app=nginx"}), {"label_selector": "app=nginx"}
        )

    def test_query_missing_or_empty(self):
        for query in (None, [], {}):
            self.assertEqual(self.get_query(query), {})

    def test_query_passed_to_list_operation(self):
        p = self.load_policy(
            {
                "name": "pods",
                "resource": "k8s.pod",
                "query": [
                    {"field_selector": "status.phase=Running"},
                    {"label_selector": "app=nginx"},
                ],
            }
        )
        # Patch below the generated client so it still rejects unknown kwargs
        # (e.g. the former ``filter`` wrapper) before any http request.
        with patch.object(
            ApiClient,
            "call_api",
            return_value={"metadata": {}, "items": [{"metadata": {"name": "a"}}]},
        ) as call_api:
            with patch("c7n_kube.query.local_session") as local_session:
                local_session.return_value.client.return_value = CoreV1Api(ApiClient())
                resources = p.run()
        self.assertEqual(len(resources), 1)
        query_params = call_api.call_args.args[3]
        self.assertIn(("fieldSelector", "status.phase=Running"), query_params)
        self.assertIn(("labelSelector", "app=nginx"), query_params)
