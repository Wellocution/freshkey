# SPDX-License-Identifier: FSL-1.1-ALv2
import json
import subprocess

import pytest

from freshkey import journal, state
from freshkey.secret import RotationError
from freshkey.testing import FakeS3

TARGET = "s3://freshkey-tests-journal/journal.jsonl"


@pytest.fixture
def s3(monkeypatch, state_dir):
    fake = FakeS3("freshkey-tests-journal", "journal.jsonl")
    monkeypatch.setattr(journal, "aws", fake)
    monkeypatch.setenv("ROTATION_JOURNAL", TARGET)
    return fake


def lines(s3):
    return [json.loads(line) for line in s3.text().splitlines() if line != journal.SEAL.strip()]


def puts(s3):
    return [c for c in s3.calls if c[1] == "put-object"]


def flag(call, name):
    return call[call.index(name) + 1] if name in call else None


def executed(action="propagate", credential="orders-api"):
    return {
        "credential": credential,
        "mode": "execute",
        "action": action,
        "propagated_at": "2026-10-20T15:00:00+00:00",
        "prior": {},
    }


def test_the_first_write_creates_the_first_segment_only_if_absent(s3):
    state.append(executed())
    [put] = puts(s3)
    assert flag(put, "--key") == "journal.jsonl.000001" and flag(put, "--if-none-match") == "*"
    assert [r["action"] for r in state.read_journal()] == ["propagate"]


def test_a_concurrent_write_is_kept_and_ours_retried_on_top(s3):
    state.append(executed())
    other = json.dumps({"id": "other", "ts": "2026-10-20T16:00:00+00:00", "credential": "billing-api"}) + "\n"
    s3.interleave.append(other)
    state.append(executed("revoke"))
    assert [r.get("action") for r in lines(s3)] == ["propagate", None, "revoke"]


def test_a_write_that_keeps_conflicting_raises(s3):
    state.append(executed())
    s3.interleave += ["x\n"] * journal.S3_WRITE_ATTEMPTS
    with pytest.raises(RotationError, match="kept conflicting"):
        state.append(executed("revoke"))


def test_a_full_segment_rolls_over_to_the_next_and_reads_span_both(s3, monkeypatch):
    monkeypatch.setattr(journal, "SEGMENT_BYTES", 300)
    for n in range(4):
        state.append(executed(credential=f"c{n}"))
    assert sorted(s3.objects) == ["journal.jsonl.000001", "journal.jsonl.000002"]
    [created] = [c for c in puts(s3) if flag(c, "--key") == "journal.jsonl.000002" and flag(c, "--if-none-match")]
    assert [r["credential"] for r in state.read_journal()] == ["c0", "c1", "c2", "c3"]


def test_two_writers_racing_a_rollover_keep_both_records(s3, monkeypatch):
    monkeypatch.setattr(journal, "SEGMENT_BYTES", 1)
    state.append(executed(credential="first"))
    s3.interleave.append(json.dumps({"id": "racer", "ts": "2026-10-20T16:00:00+00:00"}) + "\n")
    state.append(executed(credential="ours"))
    assert sorted(s3.objects) == ["journal.jsonl.000001", "journal.jsonl.000002", "journal.jsonl.000003"]
    assert [r.get("credential", r["id"]) for r in lines(s3)] == ["first", "racer", "ours"]


def unsegmented(s3, count=3):
    s3.body = "".join(
        json.dumps({"id": f"old-{n}", "ts": f"2026-10-2{n}T15:00:00+00:00"}) + "\n" for n in range(count)
    )


def test_an_operator_keeps_appending_to_segment_0_until_the_runner_seals_it(s3, monkeypatch):
    monkeypatch.setattr(journal, "SEGMENT_BYTES", 1)
    unsegmented(s3)
    state.append(executed(credential="operator"))
    assert sorted(s3.objects) == ["journal.jsonl"]
    monkeypatch.setenv("FRESHKEY_HEADLESS", "1")
    state.append(executed(credential="runner"))
    assert s3.body.endswith(journal.SEAL)
    assert json.loads(s3.objects["journal.jsonl.000001"])["credential"] == "runner"
    with pytest.raises(json.JSONDecodeError):
        json.loads(journal.SEAL)
    ids = [r.get("credential", r.get("id")) for r in state.read_journal()]
    assert ids == ["old-0", "old-1", "old-2", "operator", "runner"]


def test_a_record_landing_after_the_seal_is_read_and_the_next_write_goes_to_segment_1(s3, monkeypatch):
    unsegmented(s3, 1)
    s3.body += journal.SEAL + json.dumps({"id": "late", "ts": "2026-10-28T15:00:00+00:00"}) + "\n"
    state.append(executed(credential="next"))
    assert sorted(s3.objects) == ["journal.jsonl", "journal.jsonl.000001"]
    assert [r.get("credential", r.get("id")) for r in state.read_journal()] == ["old-0", "late", "next"]


def test_a_denied_segment_create_fails_the_write_loudly(s3, monkeypatch):
    monkeypatch.setattr(journal, "SEGMENT_BYTES", 1)
    unsegmented(s3)
    monkeypatch.setenv("FRESHKEY_HEADLESS", "1")
    real = s3.__call__

    def denied(*args, timeout=60):
        if args[:2] == ("s3api", "put-object") and "journal.jsonl.000001" in args:
            return subprocess.CompletedProcess(list(args), 254, "", "An error occurred (AccessDenied)")
        return real(*args, timeout=timeout)

    monkeypatch.setattr(journal, "aws", denied)
    with pytest.raises(RotationError, match="AccessDenied"):
        state.append(executed(credential="runner"))


def test_a_failed_read_raises_rather_than_reading_an_empty_journal(s3, monkeypatch):
    s3.body = ""

    def denied(*args, timeout=60):
        return subprocess.CompletedProcess(
            list(args), 254, "", "An error occurred (AccessDenied)"
        )

    monkeypatch.setattr(journal, "aws", denied)
    with pytest.raises(RotationError, match="AccessDenied"):
        state.read_all()


def test_the_runner_also_reads_what_operators_committed(s3):
    committed = state.default_journal()
    committed.parent.mkdir(parents=True, exist_ok=True)
    operator_run = {
        **executed(credential="db/orders"),
        "id": "operator-1",
        "ts": "2026-10-24T16:30:00+00:00",
    }
    committed.write_text(json.dumps(operator_run) + "\n")
    assert state.pending_propagation("db/orders")["id"] == "operator-1"
    state.append(
        {
            **executed("revoke", credential="db/orders"),
            "propagation_ts": operator_run["ts"],
        }
    )
    assert state.pending_propagation("db/orders") is None
    assert committed.read_text().count("\n") == 1


def test_shared_records_are_ordered_across_committed_and_s3_journals(s3):
    committed = state.default_journal()
    committed.parent.mkdir(parents=True, exist_ok=True)
    later = {"id": "later", "ts": "2026-10-24T16:00:00+00:00"}
    earlier = {"id": "earlier", "ts": "2026-10-24T15:00:00+00:00"}
    committed.write_text(json.dumps(later) + "\n")
    s3.body = json.dumps(earlier) + "\n"
    assert state.read_journal() == [earlier, later]


@pytest.mark.parametrize(
    "failure",
    [
        None,
        subprocess.TimeoutExpired("aws", 60),
    ],
)
def test_default_readonly_history_merges_runner_and_repo(s3, monkeypatch, failure):
    local = executed(credential="local") | {
        "id": "local",
        "ts": "2026-10-21T15:00:00+00:00",
    }
    remote = executed(credential="remote") | {
        "id": "remote",
        "ts": "2026-10-22T15:00:00+00:00",
    }
    state.default_journal().parent.mkdir(parents=True, exist_ok=True)
    state.default_journal().write_text(json.dumps(local) + "\n")
    s3.body = json.dumps(remote) + "\n"
    monkeypatch.delenv("ROTATION_JOURNAL")
    monkeypatch.setattr(state, "RUNNER_HISTORY", [])
    state.load_runner_history()
    assert [r["credential"] for r in state.read_all()] == ["local", "remote"]
    if failure:

        def fail(*args, timeout=60):
            raise failure

        monkeypatch.setattr(journal, "aws", fail)
        monkeypatch.setattr(journal, "_listed", {})
        with pytest.warns(UserWarning, match="runner journal unavailable"):
            state.load_runner_history()
        assert [r["credential"] for r in state.read_all()] == ["local"]


def test_explicit_s3_timeout_is_an_error(s3, monkeypatch):
    def timeout(*args, timeout=60):
        raise subprocess.TimeoutExpired("aws", 60)

    monkeypatch.setattr(journal, "aws", timeout)
    monkeypatch.setattr(state, "RUNNER_HISTORY", [{"id": "stale"}])
    state.load_runner_history()
    assert state.RUNNER_HISTORY == []
    with pytest.raises(subprocess.TimeoutExpired):
        state.read_all()


def gets(s3):
    return sum(1 for c in s3.calls if c[1] == "get-object")


def lists(s3):
    return sum(1 for c in s3.calls if c[1] == "list-objects-v2")


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(journal, "monotonic", lambda: now[0])
    return now


def test_journal_reads_reuse_a_recent_listing(s3, clock):
    s3.body = json.dumps({"id": "a", "ts": "2026-10-20T15:00:00+00:00"}) + "\n"
    state.read_journal()
    clock[0] += journal.JOURNAL_REUSE_S - 1
    state.read_all()
    assert (lists(s3), gets(s3)) == (1, 1)
    clock[0] += 1
    state.read_journal()
    assert (lists(s3), gets(s3)) == (2, 1)


def test_our_own_append_is_read_back_without_a_new_download(s3, clock):
    state.read_journal()
    state.append(executed())
    before = gets(s3)
    assert [r["action"] for r in state.read_journal()] == ["propagate"]
    assert gets(s3) == before


def test_a_failed_append_drops_the_kept_journal(s3, clock):
    state.read_journal()
    s3.interleave += [
        json.dumps({"id": f"other-{n}", "ts": "2026-10-20T16:00:00+00:00"}) + "\n"
        for n in range(journal.S3_WRITE_ATTEMPTS)
    ]
    with pytest.raises(RotationError):
        state.append(executed())
    before = gets(s3)
    assert len(state.read_journal()) == journal.S3_WRITE_ATTEMPTS
    assert gets(s3) == before + 1


def test_concurrent_appends_and_reads_keep_the_kept_journal_equal_to_s3(s3, clock):
    import threading

    state.read_journal()

    def work(name):
        for _ in range(5):
            state.append(executed(credential=name))
            state.read_journal()

    threads = [threading.Thread(target=work, args=(n,)) for n in ("a", "b", "c")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    kept = [r["id"] for r in state.read_journal()]
    assert sorted(kept) == sorted(r["id"] for r in lines(s3))
    assert len(kept) == 15


def test_an_append_during_a_journal_download_is_not_lost(s3, clock, monkeypatch):
    """A pickup thread journals its receipt while the window thread re-downloads the journal."""
    import threading

    s3.body = json.dumps({"id": "seed", "ts": "2026-10-20T14:00:00+00:00"}) + "\n"
    downloading, appended = threading.Event(), threading.Event()
    real = s3.__call__
    hooked = []

    def slow_get(*args, timeout=60):
        if args[:2] == ("s3api", "get-object") and not hooked:
            hooked.append(True)
            result = real(*args, timeout=timeout)
            downloading.set()
            appended.wait(0.5)
            return result
        return real(*args, timeout=timeout)

    monkeypatch.setattr(journal, "aws", slow_get)
    writer = threading.Thread(
        target=lambda: (downloading.wait(5), state.append(executed()), appended.set())
    )
    writer.start()
    state.read_journal()
    writer.join(5)
    assert [r.get("action") for r in state.read_journal()] == [None, "propagate"]


def test_an_append_over_another_writers_record_keeps_that_record(s3, clock):
    state.append(executed())
    state.read_journal()
    segment = "journal.jsonl.000001"
    s3.objects[segment] += json.dumps({"id": "other", "ts": "2026-10-20T16:00:00+00:00"}) + "\n"
    s3.versions[segment] += 1
    s3.interleave.append(
        json.dumps({"id": "racer", "ts": "2026-10-20T16:30:00+00:00"}) + "\n"
    )
    state.append(executed("revoke"))
    before = gets(s3)
    ids = [r.get("id") for r in state.read_journal()]
    assert gets(s3) == before
    assert "other" in ids and "racer" in ids
    assert sorted(ids) == sorted(r["id"] for r in lines(s3))
