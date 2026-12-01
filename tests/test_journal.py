# SPDX-License-Identifier: FSL-1.1-ALv2
from datetime import datetime, timedelta, timezone

import pytest

from freshkey import cutover, doctor, installation, operator_io, runner, state, window
from freshkey.gate import Usage, UsageReading
from freshkey.model import Location
from freshkey.providers.base import Context
from freshkey.providers import mint_intent
from freshkey.providers.base import Minted, Provider
from freshkey.secret import RotationError, Secret, WrittenError

from freshkey.testing import FakeStore, from_entry, install_provider

NOW = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
PROPAGATED = NOW - timedelta(days=8)
DEV, PROD = (f"{env}:/vendors/vendor:VENDOR_KEY" for env in ("dev", "prod"))
OLD, NEW = "old-key-value-999", "new-key-value-123"


class SecondBatchFails(FakeStore):
    def write(self, request):
        if self.batches:
            raise RotationError("Infisical batch PATCH returned 502")
        super().write(request)


def credential():
    return from_entry(
        {
            "id": "vendor",
            "vendor": "vendor",
            "mechanism": "manual",
            "locations": [DEV, PROD],
            "consumers": [{"kind": "plain", "name": "orders-api", "pickup": "sync-redeploy"}],
            "copies_outside_store": [],
            "verify": "call the API",
            "soak": "7d",
        }
    )


def ctx(fake, *answers, now=PROPAGATED):
    queue = list(answers)
    return Context(
        store=fake,
        interactive=True,
        now=lambda: now,
        out=lambda s: None,
        ask_input=lambda prompt: queue.pop(0),
    )


def value(fake, location):
    return fake.get_secret(Location.parse(location)).value.reveal()


@pytest.fixture
def interrupted(state_dir, monkeypatch):
    """dev got the new key, then the prod batch failed."""

    def clipboard(args, **kwargs):
        out = NEW if args == ["pbpaste"] else ""
        return operator_io.subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(operator_io.subprocess, "run", clipboard)
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    fake = SecondBatchFails({DEV: OLD, PROD: OLD})
    with pytest.raises(RotationError, match="returned 502"):
        runner.rotate(credential(), ctx(fake, "", "y"), execute=True)
    assert (value(fake, DEV), value(fake, PROD)) == (NEW, OLD)
    return fake


def test_a_partial_propagate_is_journaled_as_incomplete(interrupted):
    pending = state.pending_propagation("vendor")
    assert pending["incomplete"] is True
    assert pending["writes"] == ["dev:/vendors/vendor VENDOR_KEY"]
    assert NEW not in state.state_path().read_text()


def test_revoke_and_rotate_refuse_an_incomplete_propagate(interrupted):
    with pytest.raises(RotationError, match="did not finish.*dev:/vendors/vendor"):
        runner.revoke(credential(), ctx(interrupted, "y", "y", now=NOW), execute=True)
    with pytest.raises(RotationError, match="--resolve-incomplete"):
        runner.rotate(credential(), ctx(interrupted, "", "y"), execute=True)
    with pytest.raises(RotationError, match="the propagate started"):
        runner.rotate(credential(), ctx(interrupted), execute=False)


def test_resolve_completes_once_every_location_has_the_new_value(interrupted):
    interrupted.put(Location.parse(PROD), NEW)

    dry = runner.resolve_incomplete(credential(), ctx(interrupted), execute=False)
    assert dry["action"] == "propagate"
    assert state.pending_propagation("vendor")["incomplete"] is True

    runner.resolve_incomplete(credential(), ctx(interrupted), execute=True)
    pending = state.pending_propagation("vendor")
    assert "incomplete" not in pending and pending["resolved"] is True

    report = runner.revoke(
        credential(), ctx(interrupted, "y", "y", now=NOW), execute=True
    )
    assert report["gate"]["allowed"] is True, report["gate"]
    assert state.pending_propagation("vendor") is None


def test_resolve_abandons_once_every_location_is_rolled_back_and_cut_back(interrupted):
    interrupted.put(Location.parse(DEV), OLD)
    report = runner.resolve_incomplete(credential(), ctx(interrupted), execute=True)
    assert report["action"] == "propagate-rolled-back"
    report = runner.resolve_incomplete(credential(), ctx(interrupted), execute=True)
    assert report["action"] == "propagate-abandoned"
    assert state.pending_propagation("vendor") is None


def test_resolve_refuses_a_mix(interrupted):
    with pytest.raises(
        RotationError,
        match="dev:/vendors/vendor:VENDOR_KEY: new; prod:/vendors/vendor:VENDOR_KEY: prior",
    ):
        runner.resolve_incomplete(credential(), ctx(interrupted), execute=True)
    assert state.pending_propagation("vendor")["incomplete"] is True


class RecordingVendor(Provider):
    """A headless vendor that records what is abandoned and cleaned up; `fail` makes those steps raise."""

    abandoned: list[str] = []
    cleaned: list[str] = []
    fail: set[str] = set()
    abandon_revokes = True

    def mint(self, old):
        return Minted({"token": Secret(NEW)}, {})

    def verify(self, minted):
        return ["vendor ok"]

    def abandon(self, minted):
        if "abandon" in self.fail:
            raise RotationError("vendor DELETE returned 500")
        self.abandoned.append(minted.values["token"].fp)
        return ["deleted the minted key"]

    def cleanup(self, minted):
        if "cleanup" in self.fail:
            raise OSError("pbcopy missing")
        self.cleaned.append(minted.values["token"].fp)
        return ["cleaned"]


class RejectsWrites(FakeStore):
    def write(self, request):
        raise RotationError("Infisical batch write returned 403")


@pytest.fixture
def vendor(state_dir, monkeypatch):
    install_provider(monkeypatch, "recording_vendor", RecordingVendor)
    monkeypatch.setattr(RecordingVendor, "abandoned", [])
    monkeypatch.setattr(RecordingVendor, "cleaned", [])
    monkeypatch.setattr(RecordingVendor, "fail", set())
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    return from_entry(
        {
            "id": "vendor",
            "vendor": "vendor",
            "mechanism": "custom",
            "locations": [DEV, PROD],
            "consumers": [{"kind": "plain", "name": "orders-api", "pickup": "sync-redeploy"}],
            "copies_outside_store": [],
            "provider": {"module": "recording_vendor", "sync_wait_s": 0},
        }
    )


def actions():
    return [r["action"] for r in state.read_all() if r.get("mode") == "execute"]


def test_a_rejected_first_write_abandons_the_minted_key_and_closes_the_propagate(
    vendor,
):
    fake = RejectsWrites({DEV: OLD, PROD: OLD})
    with pytest.raises(RotationError, match="returned 403") as error:
        runner.rotate(vendor, ctx(fake), execute=True)
    assert not isinstance(error.value, WrittenError)
    assert RecordingVendor.abandoned == [Secret(NEW).fp]
    assert RecordingVendor.cleaned == [Secret(NEW).fp]
    assert actions() == [
        "mint-intent",
        "propagate-started",
        "mint-cleaned",
        "propagate-failed",
        "propagate-abandoned",
    ]
    assert state.pending_propagation("vendor") is None


def test_a_provider_that_cannot_revoke_keeps_the_propagate_open(
    vendor, monkeypatch
):
    monkeypatch.setattr(RecordingVendor, "abandon_revokes", False)
    fake = RejectsWrites({DEV: OLD, PROD: OLD})
    with pytest.raises(RotationError, match="returned 403"):
        runner.rotate(vendor, ctx(fake), execute=True)
    assert actions() == ["propagate-started", "propagate-failed"]
    assert state.pending_propagation("vendor")["incomplete"] is True
    with pytest.raises(RotationError, match="did not finish"):
        runner.rotate(vendor, ctx(fake), execute=True)


def test_a_partial_write_keeps_the_minted_key_and_names_what_was_written(vendor):
    fake = SecondBatchFails({DEV: OLD, PROD: OLD})
    with pytest.raises(WrittenError, match="returned 502") as error:
        runner.rotate(vendor, ctx(fake), execute=True)
    assert error.value.written == [Location.parse(DEV)]
    assert "cleaned" in error.value.__notes__
    assert RecordingVendor.abandoned == []
    assert RecordingVendor.cleaned == [Secret(NEW).fp]
    assert state.pending_propagation("vendor")["incomplete"] is True


def test_failing_cleanup_and_abandon_never_mask_the_error_that_called_for_them(
    vendor,
):
    RecordingVendor.fail = {"cleanup", "abandon"}
    fake = RejectsWrites({DEV: OLD, PROD: OLD})
    with pytest.raises(RotationError, match="returned 403") as error:
        runner.rotate(vendor, ctx(fake), execute=True)
    notes = " ".join(error.value.__notes__)
    assert "cleanup failed: OSError" in notes
    assert "abandon failed: RotationError: vendor DELETE returned 500" in notes
    assert state.pending_propagation("vendor")["incomplete"] is True


def test_multiple_pending_rotations_close_only_the_linked_one(state_dir):
    first = state.append({"credential": "gcp", "mode": "execute", "action": "propagate", "ts": "2026-10-20T00:00:00+00:00"})
    second = state.append({"credential": "gcp", "mode": "execute", "action": "propagate", "ts": "2026-10-21T00:00:00+00:00"})
    assert len(state.pending_propagations("gcp")) == 2
    state.append({"credential": "gcp", "mode": "execute", "action": "revoke", "propagation_ts": first["ts"], "ts": "2026-10-22T00:00:00+00:00"})
    assert state.pending_propagations("gcp") == [second]


def test_a_rollback_marks_the_pending_propagation_without_changing_the_kept_records(state_dir):
    propagated = state.append({"credential": "gcp", "mode": "execute", "action": "propagate", "ts": "2026-10-20T00:00:00+00:00"})
    state.append({"credential": "gcp", "mode": "execute", "action": "propagate-rolled-back", "propagation_ts": propagated["ts"], "rolled_back_at": "2026-10-20T01:00:00+00:00"})
    assert state.pending_propagation("gcp")["rolled_back_at"] == "2026-10-20T01:00:00+00:00"
    assert "rolled_back_at" not in next(r for r in state.read_all() if r["id"] == propagated["id"])


def test_incomplete_propagation_is_not_hidden_behind_a_disabled_predecessor(state_dir):
    state.append({"credential": "gcp", "mode": "execute", "action": "propagate", "ts": "2026-10-20T00:00:00+00:00"})
    state.append({"credential": "gcp", "mode": "execute", "action": "propagate-started", "ts": "2026-10-21T00:00:00+00:00"})
    assert state.pending_propagation("gcp")["incomplete"]


def drained_host():
    """A job host the credential's next run reads, whose drain signal names the processes still running."""
    return from_entry(
        {
            "id": "drained",
            "consumers": [
                {"kind": "host-drain", "host": "host-1", "pickup": "next-run", "signals": [{"kind": "host-drain", "host": "host-1"}]},
            ],
        }
    ).consumers


@pytest.mark.real_cutover
def test_job_started_between_batches_blocks_until_finished(vendor, monkeypatch):
    import json
    from freshkey import cutover

    monkeypatch.setattr(RecordingVendor, "usage",
                        lambda self, old, since: UsageReading(Usage.UNUSED, since))
    clock = [PROPAGATED]

    class TimedBatches(FakeStore):
        def write(self, request):
            clock[0] += timedelta(seconds=10)
            super().write(request)

    fake = TimedBatches({DEV: OLD, PROD: OLD})
    context = ctx(fake)
    context.now = lambda: clock[0]
    vendor.consumers = drained_host()
    report = runner.rotate(vendor, context, execute=True)
    assert len(fake.batches) == 2
    assert report["propagated_at"] == (PROPAGATED + timedelta(seconds=20)).isoformat()
    started = next(r for r in state.read_all() if r["action"] == "propagate-started")
    assert started["propagated_at"] == PROPAGATED.isoformat()
    processes = [{"pid": 42, "unit": "job", "started_at":
                  (PROPAGATED + timedelta(seconds=15)).timestamp()}]

    def cli(args):
        if "send-command" in args:
            return {"Command": {"CommandId": "drain"}}
        return {"Status": "Success", "ResponseCode": 0,
                "StandardOutputContent": json.dumps({"processes": processes})}

    monkeypatch.setattr(cutover, "_cli_json", cli)
    pending = state.pending_propagation(vendor.id)
    context.now = lambda: NOW
    blocked, _, _ = runner.evaluate_revoke(vendor, context, pending, False)
    assert not blocked["gate"]["allowed"]
    assert "pid 42" in str(blocked)
    processes.clear()
    cleared, _, _ = runner.evaluate_revoke(vendor, context, pending, False)
    assert cleared["gate"]["allowed"], cleared


@pytest.mark.real_cutover
def test_legacy_propagation_uses_completion_record_for_drain(vendor, monkeypatch):
    from freshkey import cutover, plugins

    monkeypatch.setattr(RecordingVendor, "usage",
                        lambda self, old, since: UsageReading(Usage.UNUSED, since))
    fake = FakeStore({DEV: OLD, PROD: OLD})
    runner.rotate(vendor, ctx(fake), execute=True)
    pending = state.pending_propagation(vendor.id)
    pending["ts"] = (PROPAGATED + timedelta(seconds=20)).isoformat()
    vendor.consumers = drained_host()
    seen = []

    def pending_drain(target, cutoff, signals, drain):
        seen.append(cutoff)
        return cutover.Cutover.PENDING, "old job"

    monkeypatch.setitem(plugins.loaded(plugins.SIGNALS), "host-drain", pending_drain)
    report, _, _ = runner.evaluate_revoke(vendor, ctx(fake, now=NOW), pending, False)
    assert seen == [PROPAGATED + timedelta(seconds=20)]
    assert not report["gate"]["allowed"]


def test_resolve_records_cutoff_after_confirming_all_locations(interrupted):
    interrupted.put(Location.parse(PROD), NEW)
    completed = PROPAGATED + timedelta(minutes=5)
    runner.resolve_incomplete(credential(), ctx(interrupted, now=completed), execute=True)
    assert state.pending_propagation("vendor")["propagated_at"] == completed.isoformat()


class KeyedVendor(RecordingVendor):
    """Each mint is a distinct key the vendor deletes by its id alone."""

    count = 0

    def mint(self, old):
        KeyedVendor.count += 1
        return Minted(
            {"token": Secret(f"{NEW}-{self.count}")}, {"key_id": f"k{self.count}"}
        )

    def abandon(self, minted):
        self.abandoned.append(minted.handle["key_id"])
        return ["deleted the minted key"]


@pytest.fixture
def keyed(vendor, monkeypatch):
    install_provider(monkeypatch, "recording_vendor", KeyedVendor)
    monkeypatch.setattr(KeyedVendor, "count", 0)
    return vendor


def test_the_next_prepare_gives_back_a_mint_a_killed_run_never_propagated(
    keyed, monkeypatch
):
    fake = FakeStore({DEV: OLD, PROD: OLD})

    def killed(self, minted):
        raise KeyboardInterrupt

    monkeypatch.setattr(KeyedVendor, "verify", killed)
    with pytest.raises(KeyboardInterrupt):
        runner.rotate(keyed, ctx(fake), execute=True)
    assert RecordingVendor.abandoned == []
    monkeypatch.setattr(KeyedVendor, "verify", lambda self, minted: ["vendor ok"])
    runner.rotate(keyed, ctx(fake), execute=True)
    assert RecordingVendor.abandoned == ["k1"]
    assert value(fake, PROD) == f"{NEW}-2"
    assert actions()[:3] == ["mint-intent", "mint-cleaned", "mint-intent"]
    assert mint_intent.reconcile(runner.build(keyed, ctx(fake)), {}) == []
    assert RecordingVendor.abandoned == ["k1"]


class KilledBeforeTheFirstWrite(FakeStore):
    def write(self, request):
        raise KeyboardInterrupt


@pytest.mark.parametrize(
    "serves",
    ["new", "unwritten", "rewritten", "rewritten-interrupted", "rewritten-by-hand", "mixed"],
)
def test_the_window_settles_an_unfinished_propagate_from_what_infisical_serves(
    keyed, monkeypatch, serves
):
    killed = serves == "unwritten"
    by_hand = serves == "rewritten-by-hand"
    monkeypatch.setattr(KeyedVendor, "abandons_by_handle", not by_hand)
    fake = (KilledBeforeTheFirstWrite if killed else SecondBatchFails)(
        {DEV: OLD, PROD: OLD}
    )
    with pytest.raises(KeyboardInterrupt if killed else WrittenError):
        runner.rotate(keyed, ctx(fake), execute=True)
    if serves == "new":
        fake.put(Location.parse(PROD), f"{NEW}-1")
    if serves.startswith("rewritten"):
        fake.put(Location.parse(DEV), OLD)
    monkeypatch.setattr(window, "reach_blocked", lambda *args, **kwargs: False)
    monkeypatch.setattr(window, "read_kill_switch", lambda: False)

    def revoke_pending(ctx, unit, pending, execute, after_step):
        outcome = window.Outcome(unit.label, unit.env, "waiting")
        if pending.get("rolled_back_at"):
            return window.finish_rollback(ctx, unit, pending, execute, outcome)
        return False, outcome

    monkeypatch.setattr(window, "revoke_pending", revoke_pending)
    consumer = [cutover.Cutover.PENDING]
    monkeypatch.setattr(
        cutover,
        "evaluate",
        lambda *args, **kwargs: [cutover.ConsumerStatus("api", "sync-redeploy", consumer[0], [])],
    )

    def retire():
        unit = window.Unit(keyed, "prod")
        return window.retire_credential(ctx(fake, now=NOW), unit, True, NOW.date(), None)

    _, outcome = retire()
    pending = state.pending_propagation("vendor")
    if serves == "new":
        assert pending["resolved"] is True and "incomplete" not in pending
    if serves == "unwritten":
        assert pending is None and actions()[-1] == "propagate-abandoned"
        assert RecordingVendor.abandoned == ["k1"]
    if serves.startswith("rewritten"):
        assert pending["rolled_back_at"] == NOW.isoformat()
        assert "rolled back, new credential kept" in outcome.reason
        assert RecordingVendor.abandoned == []
        with pytest.raises(RotationError, match="was rolled back.*must not be written") as refused:
            runner.rotate(keyed, ctx(fake, now=NOW), execute=True)
        if by_hand:
            assert "asks for a revoke by hand: recording_vendor cannot give back the credential minted as key_id k1" in str(refused.value)
            assert "gives the minted credential back" not in str(refused.value)
        else:
            assert "The window gives the minted credential back" in str(refused.value)
        if by_hand:
            with pytest.raises(RotationError, match="rolled back, not closed"):
                runner.resolve_incomplete(keyed, ctx(fake, now=NOW), execute=True)
        consumer[0] = cutover.Cutover.CUT_OVER
        if serves == "rewritten-interrupted":
            real = state.append

            def stopped_before_closing(record):
                if record["action"] == "propagate-abandoned":
                    raise KeyboardInterrupt
                return real(record)

            with monkeypatch.context() as stopped:
                stopped.setattr(state, "append", stopped_before_closing)
                with pytest.raises(KeyboardInterrupt):
                    retire()
        _, outcome = retire()
        if by_hand:
            assert "k1 from its handle; revoke it in the provider" in outcome.reason
            runner.resolve_incomplete(keyed, ctx(fake, now=NOW), execute=True)
        assert state.pending_propagation("vendor") is None
        assert RecordingVendor.abandoned == ([] if by_hand else ["k1"])
    if serves == "mixed":
        assert outcome.status == "blocked" and "serve a mix" in outcome.reason
        assert pending["incomplete"] is True and RecordingVendor.abandoned == []
    given_back = list(RecordingVendor.abandoned)
    mint_intent.reconcile(runner.build(keyed, ctx(fake)), {})
    assert RecordingVendor.abandoned == given_back


def test_a_propagate_abandoned_before_give_backs_existed_is_given_back(keyed):
    fake = SecondBatchFails({DEV: OLD, PROD: OLD})
    with pytest.raises(WrittenError):
        runner.rotate(keyed, ctx(fake), execute=True)
    started = state.pending_propagation("vendor")
    state.append(
        {
            "credential": "vendor",
            "module": "recording_vendor",
            "mode": "execute",
            "action": "propagate-abandoned",
            "propagation_ts": started["ts"],
        }
    )
    mint_intent.reconcile(runner.build(keyed, ctx(fake)), {})
    assert RecordingVendor.abandoned == ["k1"]
    assert mint_intent.pending(runner.build(keyed, ctx(fake))) == []


def test_an_empty_rotation_journal_refuses_instead_of_falling_back_to_the_checkout(monkeypatch):
    monkeypatch.setenv("ROTATION_JOURNAL", "")
    monkeypatch.setattr(installation, "settings", lambda: {"paths": {"journal": "journal.jsonl"}, "journal": {"shared": "s3://bucket/journal.jsonl"}})
    with pytest.raises(RotationError, match="set but empty"):
        state.journal_target()
    with pytest.raises(RotationError, match="set but empty"):
        doctor.journal_check()
