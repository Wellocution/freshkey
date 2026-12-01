# SPDX-License-Identifier: FSL-1.1-ALv2
"""The connector contracts, `freshkey doctor` and `freshkey selftest` against real servers on loopback ports, which
`tests/servers.sh` starts: a Vault dev server (FRESHKEY_IT_VAULT_ADDR, FRESHKEY_IT_VAULT_TOKEN), Loki
(FRESHKEY_IT_LOKI_URL), moto for Secrets Manager, S3 and SSM (FRESHKEY_IT_AWS_ENDPOINT) and a kind cluster
(FRESHKEY_IT_KUBECONFIG); PostgreSQL comes from the `local_pg` fixture. Each test skips when its server is not set,
and the OpenTelemetry sink runs on the SDK's in-memory exporters with no server."""

import base64
import json
import math
import os
import secrets
import ssl
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import yaml

from freshkey import cli, installation, journal, kill_switch, kill_switches, log_queries, remote_journal
from freshkey.consumers import kubernetes_rollout
from freshkey.events import RotationEvent
from freshkey.model import Location
from freshkey.providers.base import Context
from freshkey.secret import RotationError, Secret
from freshkey.sinks import OtelSink
from freshkey.stores.kubernetes import KubernetesStore
from freshkey.stores.vault_kv2 import VaultKv2Store
from freshkey.testing import (
    ConsumerContract,
    FakeStore,
    JournalContract,
    KillSwitchContract,
    StoreContract,
    from_entry,
)

from .conformance import parse_cli
from .test_doctor import write_installation

A, B, OTHER = (Location.parse(text) for text in ("prod:/svc:A", "prod:/svc:B", "prod:/other:C"))
SEEDED = {A: "alpha", B: "beta", OTHER: "gamma"}


def server(variable: str) -> str:
    value = os.environ.get(variable)
    if not value:
        pytest.skip(f"set {variable} (tests/servers.sh does) to run against a real server")
    return value


def run_cli(argv: list[str], capsys) -> tuple[int, dict]:
    code = cli.main(argv)
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def vault():
    client = httpx.Client(
        base_url=server("FRESHKEY_IT_VAULT_ADDR"), headers={"X-Vault-Token": os.environ["FRESHKEY_IT_VAULT_TOKEN"]}
    )
    yield client
    client.close()


def vault_outside_write(client: httpx.Client, mount: str, path: str, key: str, value: str) -> None:
    found = client.get(f"/v1/{mount}/data/{path}")
    fields = found.json()["data"]["data"] if found.status_code == 200 else {}
    client.post(f"/v1/{mount}/data/{path}", json={"data": {**fields, key: value}}).raise_for_status()


def vault_token(client: httpx.Client, rules: str) -> str:
    name = f"freshkey-it-{secrets.token_hex(4)}"
    client.put(f"/v1/sys/policies/acl/{name}", json={"policy": rules}).raise_for_status()
    created = client.post("/v1/auth/token/create", json={"policies": [name], "ttl": "10m"})
    created.raise_for_status()
    return created.json()["auth"]["client_token"]


class TestVaultMountWithVersionLimits(StoreContract):
    """A KV v2 mount that ages versions out (`delete_version_after`) and keeps few (`max_versions`)."""

    refuses_concurrent_change = False
    max_versions = 4

    @pytest.fixture
    def mount(self, vault):
        name = f"freshkey-ttl-{secrets.token_hex(4)}"
        vault.post(f"/v1/sys/mounts/{name}", json={"type": "kv", "options": {"version": "2"}}).raise_for_status()
        vault.post(
            f"/v1/{name}/config", json={"max_versions": self.max_versions, "delete_version_after": "1h"}
        ).raise_for_status()
        for location, value in SEEDED.items():
            vault_outside_write(vault, name, f"app{location.path}", location.key, value)
        yield name
        vault.delete(f"/v1/sys/mounts/{name}")

    @pytest.fixture
    def store(self, vault, mount):
        return VaultKv2Store(vault, {"prod": (mount, "app")})

    @pytest.fixture
    def pair(self):
        return A, B

    @pytest.fixture
    def other(self):
        return OTHER

    @pytest.fixture
    def outside_write(self, vault, mount):
        return lambda location, value: vault_outside_write(vault, mount, f"app{location.path}", location.key, value)

    @pytest.fixture
    def unsupported_layout(self):
        return [{Location("dev", "/svc", "A"): Secret("x")}]

    def test_a_version_past_max_versions_is_gone_and_unlisted(self, store):
        first = store.get_secret(A)
        for index in range(self.max_versions):
            for batch in store.write_batches([{A: Secret(f"v{index}")}]):
                store.write(batch)
        with pytest.raises(RotationError, match="deleted, destroyed or missing"):
            store.get_version(A, first.version)
        listed = [record.version for record in store.list_versions(store.get_secret(A).secret_id)]
        assert first.version not in listed
        assert len(listed) == self.max_versions


@pytest.fixture
def vault_installation(vault, tmp_path, chosen_config):
    """An installation whose one store is the Vault dev server's `secret` mount under a prefix of its own; the token
    comes from FRESHKEY_IT_DOCTOR_TOKEN."""
    prefix = f"freshkey-it-{secrets.token_hex(4)}"
    vault_outside_write(vault, "secret", f"{prefix}/svc", "API_KEY", "seeded")
    path = write_installation(
        tmp_path,
        {
            "type": "vault-kv2",
            "address": os.environ["FRESHKEY_IT_VAULT_ADDR"],
            "auth": {"method": "token", "token_env": "FRESHKEY_IT_DOCTOR_TOKEN"},
            "environments": {"prod": {"mount": "secret", "prefix": prefix}},
        },
    )
    yield path, prefix
    for name in vault.request("LIST", f"/v1/secret/metadata/{prefix}").json()["data"]["keys"]:
        vault.delete(f"/v1/secret/metadata/{prefix}/{name}")


def kv_secrets(vault: httpx.Client, prefix: str) -> list[str]:
    return sorted(vault.request("LIST", f"/v1/secret/metadata/{prefix}").json()["data"]["keys"])


def test_doctor_passes_when_the_token_holds_every_grant(vault, vault_installation, monkeypatch, capsys):
    path, prefix = vault_installation
    token = vault_token(
        vault,
        f'path "secret/data/{prefix}/*" {{ capabilities = ["read", "update"] }}\n'
        f'path "secret/metadata/{prefix}/*" {{ capabilities = ["read"] }}\n',
    )
    monkeypatch.setenv("FRESHKEY_IT_DOCTOR_TOKEN", token)
    code, report = run_cli(["doctor", "--config", str(path), "--json"], capsys)
    assert code == 0, report["checks"]
    assert {check["plugin"]: check["status"] for check in report["checks"]}["store vault-kv2"] == "ok"
    assert report["missing"] == []


def test_doctor_names_the_vault_capability_the_token_lacks(vault, vault_installation, monkeypatch, capsys):
    path, prefix = vault_installation
    token = vault_token(
        vault,
        f'path "secret/data/{prefix}/*" {{ capabilities = ["read"] }}\n'
        f'path "secret/metadata/{prefix}/*" {{ capabilities = ["read"] }}\n',
    )
    monkeypatch.setenv("FRESHKEY_IT_DOCTOR_TOKEN", token)
    code, report = run_cli(["doctor", "--config", str(path), "--json"], capsys)
    assert code == 1
    assert report["missing"] == [f"vault update on secret/data/{prefix}/svc"]
    assert token not in json.dumps(report)


def test_selftest_runs_the_store_contract_and_leaves_only_what_was_there(vault, vault_installation, monkeypatch, capsys):
    path, prefix = vault_installation
    token = vault_token(
        vault,
        f'path "secret/data/{prefix}/freshkey-selftest-*" {{ capabilities = ["create", "read", "update"] }}\n'
        f'path "secret/metadata/{prefix}/freshkey-selftest-*" {{ capabilities = ["read", "delete"] }}\n',
    )
    monkeypatch.setenv("FRESHKEY_IT_DOCTOR_TOKEN", token)
    code, report = run_cli(["selftest", "--store", "vault-kv2", "--yes", "--config", str(path), "--json"], capsys)
    assert code == 0, report["checks"]
    statuses = {check["check"]: check["status"] for check in report["checks"]}
    assert set(statuses.values()) == {"passed"}
    assert {"create_throwaway", "values_stay_out_of_every_text", "delete_throwaway"} <= set(statuses)
    assert kv_secrets(vault, prefix) == ["svc"]


def test_selftest_with_a_read_only_token_fails_cleanly_and_leaves_nothing(vault, vault_installation, monkeypatch, capsys):
    path, prefix = vault_installation
    token = vault_token(
        vault,
        f'path "secret/data/{prefix}/*" {{ capabilities = ["read"] }}\n'
        f'path "secret/metadata/{prefix}/*" {{ capabilities = ["read", "list"] }}\n',
    )
    monkeypatch.setenv("FRESHKEY_IT_DOCTOR_TOKEN", token)
    code, report = run_cli(["selftest", "--store", "vault-kv2", "--yes", "--config", str(path), "--json"], capsys)
    assert code == 1
    assert report["checks"] == [
        {"check": "create_throwaway", "status": "failed", "detail": report["checks"][0]["detail"]}
    ]
    assert "403" in report["checks"][0]["detail"]
    assert kv_secrets(vault, prefix) == ["svc"]


class TestPostgresJournal(JournalContract):
    @pytest.fixture
    def url(self, local_pg, monkeypatch):
        import psycopg

        monkeypatch.setattr(remote_journal, "_pg_kept", {})
        with psycopg.connect(local_pg["admin_uri"], autocommit=True) as connection:
            connection.execute(f"DROP TABLE IF EXISTS {remote_journal.TABLE}")
            connection.execute(remote_journal.SCHEMA)
        return local_pg["admin_uri"].replace("postgresql://", "postgres://")

    @pytest.fixture
    def journal(self, url):
        return installation.journal(url)

    @pytest.fixture
    def second_writer(self, url):
        return installation.journal(url)

    @pytest.fixture
    def interleave(self, second_writer):
        return second_writer.append


def test_postgres_journal_doctor_names_the_privilege_a_role_lacks(local_pg, monkeypatch):
    import psycopg

    with psycopg.connect(local_pg["admin_uri"], autocommit=True) as connection:
        connection.execute(f"CREATE TABLE IF NOT EXISTS {remote_journal.TABLE} (seq bigserial, record jsonb)")
        connection.execute("DROP ROLE IF EXISTS journal_reader")
        connection.execute("CREATE ROLE journal_reader LOGIN PASSWORD 'synthetic-reader-password'")
        connection.execute(f"GRANT SELECT ON {remote_journal.TABLE} TO journal_reader")
    monkeypatch.setenv("PGPASSWORD", "synthetic-reader-password")
    reader = installation.journal(f"postgres://journal_reader@127.0.0.1:{local_pg['port']}/postgres")
    assert [str(grant) for grant in reader.doctor().missing] == [f"postgres INSERT on {remote_journal.TABLE}"]
    monkeypatch.delenv("PGPASSWORD")
    admin = installation.journal(local_pg["admin_uri"].replace("postgresql://", "postgres://"))
    assert admin.doctor().missing == []


def test_loki_counts_lines_it_ingested_and_doctor_reaches_it():
    url = server("FRESHKEY_IT_LOKI_URL")
    app = f"freshkey-it-{secrets.token_hex(4)}"
    stamp = time.time_ns()
    lines = ["connection authorized: user=app_b", "connection authorized: user=app_b", "user=app_a"]
    httpx.post(
        f"{url}/loki/api/v1/push",
        json={"streams": [{"stream": {"app": app}, "values": [[str(stamp + i), line] for i, line in enumerate(lines)]}]},
    ).raise_for_status()
    source = log_queries.loki(
        FakeStore({}), {"url": url, "query": f'sum(count_over_time({{app="{app}"}} |= "${{text}}" [${{range}}]))'}, ()
    )
    since = datetime.now(timezone.utc) - timedelta(minutes=5)
    deadline = time.monotonic() + 30
    while (counted := source.count("user=app_b", since)) < 2 and time.monotonic() < deadline:
        time.sleep(0.5)
    assert counted == 2
    assert source.count("user=nobody", since) == 0
    assert source.doctor().note == "reachable; permissions not checkable"


def test_otel_exports_spans_and_metrics_through_the_sdk():
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    spans, reader = InMemorySpanExporter(), InMemoryMetricReader()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    sink = OtelSink(tracer_provider.get_tracer("freshkey"), MeterProvider(metric_readers=[reader]).get_meter("freshkey"))
    sink.event(RotationEvent("acme/api", "propagate", "done", "execute", env="prod", fingerprints={"ACME_KEY": "fp-1"}))
    sink.event(RotationEvent(None, "window", "done", "execute", seconds=12.5))
    sink.summary("prose is not exported")

    [propagate, window] = spans.get_finished_spans()
    assert propagate.name == "freshkey propagate"
    assert propagate.attributes["freshkey.credential"] == "acme/api"
    assert propagate.attributes["freshkey.fp.ACME_KEY"] == "fp-1"
    assert window.end_time - window.start_time == pytest.approx(12.5e9, rel=1e-3)
    metrics = {
        metric.name: metric
        for resource in reader.get_metrics_data().resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    assert sum(point.value for point in metrics["freshkey.events"].data.data_points) == 2
    [duration] = metrics["freshkey.window.duration"].data.data_points
    assert duration.sum == 12.5


class MotoCli:
    """`ambient.aws` in front of moto: the argv parsed by the vendor's CLI description and sent through boto3, with
    each answer as the CLI prints it. `before_put` runs once before the next put-object, as another writer would."""

    def __init__(self, endpoint: str):
        import boto3

        self.clients = {
            service: boto3.client(
                service,
                region_name="us-east-1",
                endpoint_url=endpoint,
                aws_access_key_id="test",
                aws_secret_access_key="test",
            )
            for service in ("s3", "ssm")
        }
        self.before_put: list = []

    def __call__(self, *args, timeout=60):
        from botocore.exceptions import ClientError

        service, operation, members, positionals, problems = parse_cli(args)
        assert not problems, problems
        if operation == "put_object":
            while self.before_put:
                self.before_put.pop(0)()
            members["Body"] = Path(members["Body"]).read_bytes()
        try:
            answer = getattr(self.clients[service], operation)(**members)
        except ClientError as error:
            return subprocess.CompletedProcess(args, 254, "", f"An error occurred ({error.response['Error']['Code']})")
        if positionals:
            Path(positionals[0]).write_bytes(answer.pop("Body").read())
        answer.pop("ResponseMetadata", None)
        return subprocess.CompletedProcess(args, 0, json.dumps(answer, default=str), "")


@pytest.fixture
def moto(monkeypatch):
    cli_ = MotoCli(server("FRESHKEY_IT_AWS_ENDPOINT"))
    for module in (journal, kill_switch, kill_switches):
        monkeypatch.setattr(module, "aws", cli_)
    return cli_


@pytest.fixture
def bucket(moto):
    name = f"freshkey-it-{secrets.token_hex(4)}"
    moto.clients["s3"].create_bucket(Bucket=name)
    return name


class TestS3JournalOnMoto(JournalContract):
    @pytest.fixture
    def journal(self, bucket, tmp_path):
        return journal.S3Journal(f"s3://{bucket}/journal.jsonl", "us-east-1", tmp_path / "ours")

    @pytest.fixture
    def second_writer(self, bucket, tmp_path):
        return journal.S3Journal(f"s3://{bucket}/journal.jsonl", "us-east-1", tmp_path / "theirs")

    @pytest.fixture
    def interleave(self, moto, second_writer):
        return lambda record: moto.before_put.append(lambda: second_writer.append(record))


class TestS3KillSwitchOnMoto(KillSwitchContract):
    @pytest.fixture
    def switch(self, moto, bucket):
        moto.clients["s3"].put_object(Bucket=bucket, Key="paused", Body=b"false")
        return kill_switches.S3ObjectKillSwitch(f"s3://{bucket}/paused", "us-east-1")

    @pytest.fixture
    def make_unreadable(self, moto, bucket):
        return lambda: moto.clients["s3"].delete_object(Bucket=bucket, Key="paused")


class TestSsmKillSwitchOnMoto(KillSwitchContract):
    @pytest.fixture
    def name(self, moto):
        name = f"/freshkey-it-{secrets.token_hex(4)}/paused"
        moto.clients["ssm"].put_parameter(Name=name, Value="false", Type="String")
        return name

    @pytest.fixture
    def switch(self, name):
        return kill_switch.SsmParameterKillSwitch(name, "us-east-1")

    @pytest.fixture
    def make_unreadable(self, moto, name):
        return lambda: moto.clients["ssm"].delete_parameter(Name=name)


class Kind:
    """A namespace of its own on the kind cluster, an admin client (the kubeconfig's client certificate) and service
    account tokens with only the rules a test grants."""

    def __init__(self, kubeconfig: Path, workdir: Path):
        config = yaml.safe_load(kubeconfig.read_text())
        cluster, user = config["clusters"][0]["cluster"], config["users"][0]["user"]
        self.server = cluster["server"]
        self.ca = workdir / "ca.crt"
        self.ca.write_bytes(base64.b64decode(cluster["certificate-authority-data"]))
        certificate, key = workdir / "admin.crt", workdir / "admin.key"
        certificate.write_bytes(base64.b64decode(user["client-certificate-data"]))
        key.write_bytes(base64.b64decode(user["client-key-data"]))
        admin = ssl.create_default_context(cafile=self.ca)
        admin.load_cert_chain(certificate, key)
        self.admin = httpx.Client(base_url=self.server, verify=admin)
        self.namespace = f"freshkey-it-{secrets.token_hex(4)}"
        self.post("/api/v1/namespaces", {"metadata": {"name": self.namespace}})

    def post(self, path: str, body: dict) -> dict:
        response = self.admin.post(path, json=body)
        response.raise_for_status()
        return response.json()

    def client(self, rules: list[dict]) -> httpx.Client:
        name = f"sa-{secrets.token_hex(4)}"
        namespaced = f"/apis/rbac.authorization.k8s.io/v1/namespaces/{self.namespace}"
        self.post(f"/api/v1/namespaces/{self.namespace}/serviceaccounts", {"metadata": {"name": name}})
        self.post(f"{namespaced}/roles", {"metadata": {"name": name}, "rules": rules})
        self.post(
            f"{namespaced}/rolebindings",
            {
                "metadata": {"name": name},
                "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": name},
                "subjects": [{"kind": "ServiceAccount", "name": name, "namespace": self.namespace}],
            },
        )
        token = self.post(
            f"/api/v1/namespaces/{self.namespace}/serviceaccounts/{name}/token", {"spec": {"expirationSeconds": 900}}
        )["status"]["token"]
        return httpx.Client(
            base_url=self.server,
            verify=ssl.create_default_context(cafile=self.ca),
            headers={"Authorization": f"Bearer {token}"},
        )

    def outside_write(self, location: Location, value: str) -> None:
        path = f"/api/v1/namespaces/{self.namespace}/secrets/{location.path.strip('/')}"
        found = self.admin.get(path)
        encoded = base64.b64encode(value.encode()).decode()
        if found.status_code == 404:
            self.post(
                f"/api/v1/namespaces/{self.namespace}/secrets",
                {"metadata": {"name": location.path.strip("/")}, "data": {location.key: encoded}},
            )
            return
        secret = found.json()
        secret["data"] = {**(secret.get("data") or {}), location.key: encoded}
        self.admin.put(path, json=secret).raise_for_status()

    def close(self) -> None:
        self.admin.delete(f"/api/v1/namespaces/{self.namespace}")
        self.admin.close()


@pytest.fixture
def kind(tmp_path):
    cluster = Kind(Path(server("FRESHKEY_IT_KUBECONFIG")), tmp_path)
    yield cluster
    cluster.close()


SECRET_RULES = [{"apiGroups": [""], "resources": ["secrets"], "verbs": ["get", "update"]}]


class TestKubernetesStoreOnKind(StoreContract):
    refuses_concurrent_change = False

    @pytest.fixture
    def store(self, kind):
        for location, value in SEEDED.items():
            kind.outside_write(location, value)
        return KubernetesStore({"prod": (kind.client(SECRET_RULES), kind.namespace)})

    @pytest.fixture
    def pair(self):
        return A, B

    @pytest.fixture
    def other(self):
        return OTHER

    @pytest.fixture
    def outside_write(self, kind):
        return kind.outside_write

    @pytest.fixture
    def unsupported_layout(self):
        return [{Location("dev", "/svc", "A"): Secret("x")}]


def test_kubernetes_doctor_names_the_verb_a_service_account_lacks(kind):
    kind.outside_write(A, "alpha")
    full = KubernetesStore({"prod": (kind.client(SECRET_RULES), kind.namespace)})
    assert full.doctor([A]).missing == []
    reader = KubernetesStore(
        {"prod": (kind.client([{"apiGroups": [""], "resources": ["secrets"], "verbs": ["get"]}]), kind.namespace)}
    )
    assert [str(grant) for grant in reader.doctor([A]).missing] == [f"kubernetes update on {kind.namespace}/secrets/svc"]


ROLLOUT_RULES = [
    {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": ["get", "patch"]},
    {"apiGroups": [""], "resources": ["pods"], "verbs": ["list"]},
]
SOURCE = "prod:/svc:A"


def ready(kind: Kind, name: str) -> dict:
    deadline = time.monotonic() + 120
    path = f"/apis/apps/v1/namespaces/{kind.namespace}/deployments/{name}"
    while True:
        workload = kind.admin.get(path).json()
        if kubernetes_rollout.rollout_waiting(workload, workload["metadata"]["generation"], name) is None:
            return workload
        assert time.monotonic() < deadline, f"deployment {name} did not become ready"
        time.sleep(1)


class TestKubernetesRolloutOnKind(ConsumerContract):
    @pytest.fixture
    def consumer(self, kind, monkeypatch):
        rollout = kind.client(ROLLOUT_RULES)
        monkeypatch.setattr(kubernetes_rollout, "client", lambda context: rollout)
        monkeypatch.setattr(kubernetes_rollout, "POLL_S", 1)
        return kubernetes_rollout.KUBERNETES_ROLLOUT

    @pytest.fixture
    def target(self, kind):
        labels = {"app": "pause"}
        kind.post(
            f"/apis/apps/v1/namespaces/{kind.namespace}/deployments",
            {
                "metadata": {"name": "pause"},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": labels},
                    "template": {
                        "metadata": {"labels": labels},
                        "spec": {"containers": [{"name": "pause", "image": "registry.k8s.io/pause:3.10"}]},
                    },
                },
            },
        )
        ready(kind, "pause")
        return {"kind": "kubernetes-rollout", "namespace": kind.namespace, "workload": "deployment/pause", "sources": [SOURCE]}

    @pytest.fixture
    def invalid_target(self, target):
        return {**target, "workload": "daemonset/pause"}

    @pytest.fixture
    def pickup_ctx(self, target):
        since = datetime.fromtimestamp(math.ceil(time.time()), timezone.utc)
        while datetime.now(timezone.utc) < since + timedelta(seconds=1):
            time.sleep(0.1)
        return Context(store=FakeStore({SOURCE: "value"}), interactive=False, now=lambda: since, out=lambda line: None)

    @pytest.fixture
    def credential(self):
        return from_entry({"id": "svc/api", "locations": [SOURCE], "consumers": [{"kind": "plain", "name": "svc", "pickup": "redeploy"}]})

    def test_a_drifted_deployment_is_pending_and_its_receipt_no_longer_holds(self):
        pytest.skip("every restart starts pods after the receipt, so no outside change brings back a pod from before it")
