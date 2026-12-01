# SPDX-License-Identifier: FSL-1.1-ALv2
import socket
import uuid

import httpx
import pytest

from freshkey import gcs, installation, remote_journal, state
from freshkey.secret import RotationError

BUCKET_URI = "gs://acme-rotation/journal.jsonl"


class FakeGcs:
    """One object with a generation, honoring `ifGenerationMatch` (0: only when absent) like Cloud Storage."""

    def __init__(self):
        self.text: str | None = None
        self.generation = 0
        self.before_write: list[str] = []
        self.failures: list[tuple[int, bool]] = []
        self.writes = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/storage/v1/b/acme-rotation/o/journal.jsonl"
            if self.text is None:
                return httpx.Response(404)
            return httpx.Response(200, text=self.text, headers={"x-goog-generation": str(self.generation)})
        assert request.url.params["name"] == "journal.jsonl"
        if self.before_write:
            self.text = (self.text or "") + self.before_write.pop(0)
            self.generation += 1
        if int(request.url.params["ifGenerationMatch"]) != self.generation:
            return httpx.Response(412)
        status, applies = self.failures.pop(0) if self.failures else (200, True)
        if applies:
            self.text = request.content.decode()
            self.generation += 1
            self.writes += 1
        return httpx.Response(status, json={"generation": str(self.generation)})


@pytest.fixture
def bucket(monkeypatch):
    fake = FakeGcs()
    monkeypatch.setattr(gcs, "client", lambda: httpx.Client(base_url=gcs.API, transport=httpx.MockTransport(fake)))
    monkeypatch.setattr(remote_journal, "_gcs_kept", {})
    monkeypatch.setattr(remote_journal, "_pg_kept", {})
    return fake


def record(name: str) -> dict:
    return {"id": uuid.uuid4().hex, "credential": name, "mode": "execute", "action": "propagate"}


def test_gcs_appends_only_over_the_generation_it_read(bucket):
    target = installation.journal(BUCKET_URI)
    target.append(record("a"))
    bucket.before_write.append('{"credential": "theirs", "id": "x"}\n')
    target.append(record("b"))
    assert [r["credential"] for r in target.read()] == ["a", "theirs", "b"]


def test_gcs_append_that_keeps_conflicting_is_refused(bucket):
    target = installation.journal(BUCKET_URI)
    bucket.before_write.extend(['{"credential": "theirs", "id": "x"}\n'] * remote_journal.GCS_WRITE_ATTEMPTS)
    with pytest.raises(RotationError, match="kept conflicting"):
        target.append(record("mine"))
    assert "mine" not in bucket.text and bucket.writes == 0


@pytest.mark.parametrize("failure", [(429, False), (503, True)])
def test_gcs_append_retries_a_throttled_or_failed_upload_and_journals_the_record_once(bucket, transient_waits, failure):
    target = installation.journal(BUCKET_URI)
    bucket.failures.append(failure)
    target.append(record("a"))
    assert [r["credential"] for r in target.read()] == ["a"]
    assert transient_waits == [gcs.BACKOFF_S]


def test_the_engine_reads_back_what_it_journaled_to_gcs(bucket, state_dir, monkeypatch):
    monkeypatch.setenv("ROTATION_JOURNAL", BUCKET_URI)
    state.append({"credential": "acme/api", "mode": "execute", "action": "propagate", "propagated_at": "x"})
    assert [r["credential"] for r in state.read_journal()] == ["acme/api"]
    assert '"acme/api"' in bucket.text


def test_runner_history_reads_a_shared_journal_of_any_scheme(bucket, monkeypatch):
    bucket.text, bucket.generation = '{"credential": "theirs", "id": "x"}\n', 1
    monkeypatch.delenv("ROTATION_JOURNAL")
    monkeypatch.setattr(installation, "shared_journal", lambda: installation.journal(BUCKET_URI))
    monkeypatch.setattr(state, "RUNNER_HISTORY", [])
    state.load_runner_history()
    assert state.RUNNER_HISTORY == [{"credential": "theirs", "id": "x"}]


def test_a_postgres_url_with_a_password_is_refused_without_echoing_it():
    with pytest.raises(RotationError, match="must not hold a password") as refused:
        remote_journal.PostgresJournal("postgres://rotator:hunter2-synthetic@db.test/rotation")
    assert "hunter2" not in str(refused.value)
    with pytest.raises(RotationError, match="must not hold a password"):
        remote_journal.PostgresJournal("postgres://db.test/rotation?password=hunter2-synthetic")


@pytest.fixture
def pg_journal(local_pg, monkeypatch):
    import psycopg

    monkeypatch.setattr(remote_journal, "_pg_kept", {})
    with psycopg.connect(local_pg["admin_uri"], autocommit=True) as connection:
        connection.execute(f"DROP TABLE IF EXISTS {remote_journal.TABLE}")
        connection.execute(remote_journal.SCHEMA)
    return local_pg["admin_uri"].replace("postgresql://", "postgres://")


def test_postgres_inserts_in_order_and_refuses_a_record_journaled_twice(pg_journal):
    target = installation.journal(pg_journal)
    first, second = record("a"), record("b")
    target.append(first)
    target.append(second)
    assert target.read() == [first, second]
    with pytest.raises(RotationError, match=f"already holds record {first['id']}"):
        target.append({**first, "credential": "rewritten"})
    assert target.read() == [first, second]
    with pytest.raises(RotationError, match="needs a string id"):
        target.append({"credential": "c"})


def test_the_documented_grant_is_all_a_rotator_needs(pg_journal, local_pg, monkeypatch):
    import psycopg

    with psycopg.connect(local_pg["admin_uri"], autocommit=True) as connection:
        connection.execute("DROP ROLE IF EXISTS journal_writer")
        connection.execute("CREATE ROLE journal_writer LOGIN PASSWORD 'synthetic-journal-password'")
        connection.execute(f"GRANT SELECT, INSERT ON {remote_journal.TABLE} TO journal_writer")
    monkeypatch.setenv("PGPASSWORD", "synthetic-journal-password")
    target = installation.journal(f"postgres://journal_writer@127.0.0.1:{local_pg['port']}/postgres")
    target.append(record("a"))
    assert [r["credential"] for r in target.read()] == ["a"]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_an_unreachable_postgres_journal_fails_closed(monkeypatch):
    pytest.importorskip("psycopg")
    monkeypatch.setattr(remote_journal, "_pg_kept", {})
    target = remote_journal.PostgresJournal(f"postgres://127.0.0.1:{free_port()}/none")
    with pytest.raises(RotationError, match="unreachable: OperationalError"):
        target.read()
