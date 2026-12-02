# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey grants`: one rotated AWS key in Vault with a Kubernetes rollout pickup, rendered for each platform."""

import json
import shutil
from pathlib import Path

import pytest
import yaml

from freshkey import cli, grants
from freshkey.permissions import Grant, Permissions

from .test_doctor import VAULT, write_installation

ENTRY = {
    "id": "ci/deployer",
    "vendor": "aws",
    "mechanism": "custom",
    "risk": "R2",
    "cadence": "1d",
    "soak": "6h",
    "last_rotated": None,
    "window_enrolled": True,
    "locations": ["prod:/ci:AWS_ACCESS_KEY_ID", "prod:/ci:AWS_SECRET_ACCESS_KEY", "prod:/ci:AWS_DEFAULT_REGION"],
    "copies_outside_store": [],
    "consumers": [
        {
            "kind": "plain",
            "name": "api",
            "pickup": "redeploy",
            "pickups": [
                {"kind": "kubernetes-rollout", "namespace": "shop", "workload": "deployment/api", "sources": ["prod:/ci:AWS_ACCESS_KEY_ID"]}
            ],
        }
    ],
    "provider": {"module": "aws_iam_access_key", "iam_user": "deployer", "sync_wait_s": 0},
}


def run(tmp_path, capsys, fmt):
    config = write_installation(tmp_path, VAULT)
    (tmp_path / "registry.yaml").write_text(yaml.safe_dump({"version": 2, "credentials": [ENTRY]}))
    assert cli.main(["grants", "--config", str(config), "--format", fmt]) == 0
    return capsys.readouterr().out


def test_grants_name_what_each_need_is_for_and_render_per_platform(tmp_path, chosen_config, capsys):
    document = json.loads(run(tmp_path, capsys, "json"))
    assert document["entries"] == ["ci/deployer"]
    needed = {(g["platform"], g["action"], g["resource"]): g["needed_by"] for g in document["grants"]}
    assert needed[("aws", "iam:CreateAccessKey", "arn:aws:iam::{account}:user/deployer")] == ["ci/deployer"]
    assert needed[("kubernetes", "patch", "shop/deployments.apps/api")] == ["ci/deployer pickup kubernetes-rollout"]
    assert needed[("vault", "update", "secret/data/app/ci")] == ["store vault-kv2"]

    policy = json.loads(run(tmp_path, capsys, "aws"))
    [iam] = [s for s in policy["Statement"] if s["Resource"] == "arn:aws:iam::*:user/deployer"]
    assert "iam:UpdateAccessKey" in iam["Action"]

    [role] = json.loads(run(tmp_path, capsys, "kubernetes"))["items"]
    assert role["metadata"]["namespace"] == "shop"
    assert {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": ["get", "patch"], "resourceNames": ["api"]} in role["rules"]
    assert {"apiGroups": [""], "resources": ["pods"], "verbs": ["list"]} in role["rules"]

    assert 'path "secret/data/app/ci" {\n  capabilities = ["read", "update"]\n}' in run(tmp_path, capsys, "vault")


def test_a_secrets_manager_grant_matches_the_random_suffix_of_real_arns():
    needs = grants.Needs()
    secret = "arn:aws:secretsmanager:us-east-1:{account}:secret:acme/prod/api-xxxxxx"
    needs.add("store aws", Permissions(grants={Grant("aws", "secretsmanager:GetSecretValue", secret)}))
    [statement] = grants.aws_policy(needs)["Statement"]
    assert statement["Resource"] == "arn:aws:secretsmanager:us-east-1:*:secret:acme/prod/api-??????"


EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.mark.parametrize("example", sorted(folder.name for folder in EXAMPLES.glob("*") if (folder / "freshkey.yaml").exists()))
def test_grants_on_each_shipped_example_signs_in_to_nothing_and_prints_no_traceback(example, tmp_path, chosen_config, monkeypatch, capsys):
    folder = shutil.copytree(EXAMPLES / example, tmp_path / example)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(folder)
    code = cli.main(["grants", "--config", str(folder / "freshkey.yaml")])
    out, err = capsys.readouterr()
    assert "Traceback" not in err
    if code:
        assert "install freshkey[" in err and err.count("\n") == 1
    else:
        assert out.startswith("window entries (1): ")
