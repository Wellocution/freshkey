# SPDX-License-Identifier: FSL-1.1-ALv2
import json

import httpx
import pytest

from freshkey.consumers import github as github_app
from freshkey.secret import RotationError
from freshkey.testing import FakeStore


@pytest.fixture
def app_world(monkeypatch):
    """A GitHub App id and private key in the store, at a fixed time. The App JWT needs the gcp extra."""
    pytest.importorskip("google.auth")
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    fake = FakeStore(
        {str(github_app.app_locations()[0]): "123", str(github_app.app_locations()[1]): pem}
    )
    now = [1_800_000_000]
    monkeypatch.setattr(github_app.time, "time", lambda: now[0])
    return fake, key, now


@pytest.mark.parametrize("failure", [None, "token"])
def test_app_signs_short_jwt_and_scopes_installation_token(
    app_world, monkeypatch, failure
):
    from cryptography.hazmat.primitives import serialization
    from google.auth import crypt, jwt

    fake, key, now = app_world
    calls = []

    def handler(request):
        calls.append(request)
        path = request.url.path
        if path.endswith("/installation"):
            public = key.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            claims = jwt.decode(
                request.headers["Authorization"].removeprefix("Bearer "),
                certs=public,
                verify=False,
            )
            assert claims == {"iat": now[0] - 60, "exp": now[0] + 540, "iss": "123"}
            signed = request.headers["Authorization"].removeprefix("Bearer ")
            header, payload, section, signature = jwt._unverified_decode(signed)
            assert crypt.RSAVerifier.from_string(public).verify(section, signature)
            return httpx.Response(200, json={"id": 99})
        if path.endswith("/access_tokens"):
            assert path == "/app/installations/99/access_tokens"
            assert json.loads(request.content) == {
                "repositories": ["example-repo"],
                "permissions": {"actions": "write", "contents": "read"},
            }
            return httpx.Response(
                403 if failure == "token" else 201,
                json={"token": "private-installation-token"},
            )
        assert path.startswith("/repos/example-org/example-repo/")
        assert request.headers["Authorization"] == "Bearer private-installation-token"
        return httpx.Response(200, json={"sha": "a" * 40})

    client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    monkeypatch.setattr(github_app.httpx, "Client", lambda **kwargs: client)
    monkeypatch.setenv("GH_TOKEN", "forbidden-ambient-token")
    with github_app.GitHub(fake) as github:
        if failure:
            with pytest.raises(RotationError, match="returned 403") as error:
                github.request("GET", "commits/main")
            assert "private" not in str(error.value)
        else:
            assert github.request("GET", "commits/main")["sha"] == "a" * 40
            github.request("GET", "commits/main")
            assert len(calls) == 4
            now[0] += 3001
            github.request("GET", "commits/main")
            assert len(calls) == 7


def test_invalid_app_key_is_redacted(app_world):
    fake, _, _ = app_world
    fake.put(github_app.app_locations()[1], "private-invalid-pem")
    with github_app.GitHub(fake) as github:
        with pytest.raises(RotationError, match="private key is invalid") as error:
            github.request("GET", "commits/main")
        assert "private-invalid-pem" not in str(error.value)


def test_runner_workflow_signal_uses_repo_app_without_gh(app_world, monkeypatch):
    from freshkey import cutover

    fake, _, _ = app_world
    monkeypatch.setattr(cutover, "runner_mode", lambda: True)

    def no_cli(*args, **kwargs):
        pytest.fail("runner workflow signals must not invoke a CLI")

    monkeypatch.setattr(cutover.subprocess, "run", no_cli)
    monkeypatch.setenv("GH_TOKEN", "forbidden-ambient-token")
    calls = []

    def handler(request):
        calls.append(request)
        path = request.url.path
        if path == "/repos/example-org/example-repo/installation":
            return httpx.Response(200, json={"id": 99})
        if path == "/app/installations/99/access_tokens":
            assert json.loads(request.content)["repositories"] == ["example-repo"]
            return httpx.Response(201, json={"token": "app-token"})
        assert path == "/repos/example-org/example-repo/actions/workflows/deploy.yml/runs"
        assert dict(request.url.params) == {"branch": "main", "per_page": "20"}
        assert request.headers["Authorization"] == "Bearer app-token"
        return httpx.Response(
            200,
            json={
                "workflow_runs": [
                    {
                        "head_branch": branch,
                        "created_at": "2026-01-15T03:00:00Z",
                        "status": status,
                        "conclusion": conclusion,
                    }
                    for branch, status, conclusion in [
                        ("main", "completed", "success"),
                        ("main", "completed", "failure"),
                        ("main", "completed", "cancelled"),
                        ("main", "in_progress", None),
                        ("main", "queued", None),
                        ("feature/rotation", "completed", "success"),
                        ("refs/pull/1/merge", "completed", "success"),
                        (None, "completed", "success"),
                    ]
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    signals = cutover.Signals(fake, http=client)
    monkeypatch.setattr(github_app.httpx, "Client", lambda **kwargs: client)
    assert signals.workflow_success_starts("deploy.yml") == [
        cutover.parse_time("2026-01-15T03:00:00Z")
    ]
    assert len(calls) == 3
    assert client.is_closed


def test_runner_workflow_signal_without_app_credentials_refuses(app_world, monkeypatch):
    from freshkey import cutover

    monkeypatch.setattr(cutover, "runner_mode", lambda: True)
    with pytest.raises(RotationError, match="returned 404"):
        cutover.Signals(FakeStore({})).workflow_success_starts("weekly-export.yml")
