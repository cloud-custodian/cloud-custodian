# Copyright The Cloud Custodian Authors.
# SPDX-License-Identifier: Apache-2.0
import sys
from unittest.mock import Mock

import pytest

from c7n_mailer import replay


@pytest.mark.parametrize(
    ("configured", "environment", "expected"),
    [
        ("ap-south-1", "eu-west-1", "ap-south-1"),
        (None, "eu-west-1", "eu-west-1"),
        (None, None, "us-east-1"),
    ],
)
def test_replay_policy_region(tmp_path, monkeypatch, capsys, configured, environment, expected):
    monkeypatch.chdir(tmp_path)
    if environment is None:
        monkeypatch.delenv("AWS_REGION", raising=False)
    else:
        monkeypatch.setenv("AWS_REGION", environment)
    config = "queue_url: local\nfrom_address: test@example.org\n"
    if configured is not None:
        config += f"region: {configured}\n"
    (tmp_path / "mailer.yml").write_text(config)
    (tmp_path / "policy.yml").write_text(
        "policies:\n"
        "  - name: example\n"
        "    resource: ec2\n"
        "    actions:\n"
        "      - type: notify\n"
        "        template: region-preview\n"
    )
    (tmp_path / "example").mkdir()
    (tmp_path / "example" / "resources.json").write_text("[]")
    (tmp_path / "region-preview.j2").write_text("{{ region }}")

    monkeypatch.setattr(replay.boto3, "Session", Mock())
    monkeypatch.setattr(
        sys, "argv", ["c7n-mailer-replay", "-T", "-c", "mailer.yml", "-f", "policy.yml", "-s", "."]
    )
    replay.main()

    assert capsys.readouterr().out.strip() == expected
