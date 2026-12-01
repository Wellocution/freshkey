# SPDX-License-Identifier: FSL-1.1-ALv2
from datetime import datetime, timedelta, timezone

import pytest

from freshkey import cutover, operator_io, runner, state
from freshkey.gate import Usage, UsageReading, combine, usage_gate
from freshkey.interfaces import StoreCapabilities
from freshkey.model import Location
from freshkey.providers.base import Context
from freshkey.secret import RotationError, WrittenError
from freshkey.store import StoreRouter

from freshkey.testing import FakeStore, from_entry

NOW = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
SOAK = timedelta(days=7)
PROPAGATED = NOW - timedelta(days=8)


def reading(signal: Usage, since: datetime = NOW - SOAK) -> UsageReading:
    return UsageReading(signal, since, [])


WORKER = "Cloudflare Worker secret API_KEY (worker-a)"
GIT = "git history of src/app.ts"


@pytest.mark.parametrize(
    ("signal", "propagated_at", "since", "complete", "copies", "allowed"),
    [
        (Usage.UNUSED, PROPAGATED, NOW - SOAK, False, [WORKER], True),
        (Usage.IN_USE, PROPAGATED, NOW - SOAK, True, [], False),
        (
            Usage.UNUSED,
            NOW - timedelta(days=6),
            NOW - timedelta(days=6),
            True,
            [],
            False,
        ),
        (Usage.UNUSED, PROPAGATED, NOW - timedelta(days=2), True, [], False),
        (Usage.UNKNOWN, PROPAGATED, NOW - SOAK, False, [], False),
        (Usage.UNKNOWN, PROPAGATED, NOW - SOAK, True, [], True),
        (Usage.UNKNOWN, PROPAGATED, NOW - SOAK, True, [WORKER], False),
        (
            Usage.UNKNOWN,
            NOW - timedelta(days=1),
            NOW - timedelta(days=1),
            True,
            [],
            False,
        ),
        (Usage.FAILED, PROPAGATED, NOW - SOAK, True, [], False),
    ],
    ids=[
        "unused-after-soak",
        "in-use",
        "soak-not-over",
        "signal-window-too-short",
        "unknown-incomplete-consumers",
        "unknown-complete-consumers",
        "unknown-copy-that-can-authenticate",
        "unknown-in-soak",
        "source-failed-complete-consumers",
    ],
)
def test_usage_gate(signal, propagated_at, since, complete, copies, allowed):
    decision = usage_gate(
        reading(signal, since), propagated_at, NOW, SOAK, complete, copies
    )
    assert decision.allowed is allowed, decision.reason


@pytest.mark.parametrize(
    ("complete", "cut_over", "copies", "allowed"),
    [
        (True, True, [], True),
        (True, False, [], False),
        (False, True, [], False),
        (True, True, [WORKER], False),
    ],
    ids=["registry-cut-over", "before-cutover", "incomplete-consumers", "live-copy"],
)
def test_in_use_after_every_registered_consumer_cut_over_is_a_non_standard_reader_revoke_breaks(
    complete, cut_over, copies, allowed
):
    decision = usage_gate(
        reading(Usage.IN_USE), PROPAGATED, NOW, SOAK, complete, copies, cut_over
    )
    assert decision.allowed is allowed, decision.reason
    assert ("standard reader" in decision.reason) is allowed


def test_git_history_is_the_only_copy_that_cannot_block_an_unknown_usage_revoke():
    credential = from_entry(
        {
            "id": "vendor",
            "locations": [],
            "copies_outside_store": [GIT, WORKER, "unknown"],
        }
    )
    assert credential.live_copies == [WORKER]


def test_combine_in_use_wins_and_any_gap_is_unknown():
    assert (
        combine([("a", Usage.UNUSED), ("b", Usage.IN_USE), ("c", Usage.UNKNOWN)])
        is Usage.IN_USE
    )
    assert combine([("a", Usage.UNUSED), ("b", Usage.UNKNOWN)]) is Usage.UNKNOWN
    assert combine([("a", Usage.UNUSED), ("b", Usage.UNUSED)]) is Usage.UNUSED
    assert combine([]) is Usage.UNKNOWN
    assert combine([("a", Usage.UNUSED), ("b", Usage.FAILED)]) is Usage.FAILED
    assert (
        combine([("a", Usage.UNKNOWN), ("b", Usage.FAILED), ("c", Usage.IN_USE)])
        is Usage.IN_USE
    )


class Answers:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []

    def __call__(self, prompt):
        self.asked.append(prompt)
        return self.answers.pop(0)


class FakeClipboard:
    def __init__(self, value: str):
        self.value = value
        self.copy_fails = False

    def __call__(self, args, **kwargs):
        if args == ["pbpaste"]:
            return operator_io.subprocess.CompletedProcess(args, 0, self.value, "")
        if args == ["pbcopy"]:
            if self.copy_fails:
                raise operator_io.subprocess.CalledProcessError(1, args)
            self.value = ""
            return operator_io.subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(f"unexpected subprocess {args}")


VENDOR = "prod:/vendors/vendor:VENDOR_KEY"


def vendor_credential(locations=(VENDOR,), engine=None, soak=None):
    return from_entry(
        {
            "provider": engine or {},
            "id": "vendor",
            "vendor": "vendor",
            "mechanism": "manual",
            "locations": list(locations),
            "consumers": [{"kind": "plain", "name": "orders-api", "pickup": "sync-redeploy"}],
            "copies_outside_store": [],
            "verify": "call the API",
            **(soak or {"soak": "7d"}),
        }
    )


PAIR_KEYS = {"keys": ["VENDOR_KEY_ID", "VENDOR_PRIVATE_KEY"]}


def manual_ctx(fake, *answers, now=PROPAGATED):
    return Context(
        store=fake,
        interactive=True,
        now=lambda: now,
        out=lambda s: None,
        ask_input=Answers(*answers),
    )


@pytest.fixture
def clipboard(monkeypatch):
    board = FakeClipboard("new-key-value-123")
    monkeypatch.setattr(operator_io.subprocess, "run", board)
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    return board


@pytest.fixture
def manual_rotation(state_dir, clipboard):
    """A generic_manual credential rotated 8 days ago, with a fake clipboard."""
    fake = FakeStore({VENDOR: "old-key-value-999"})
    credential = vendor_credential()
    runner.rotate(credential, manual_ctx(fake, "", "y"), execute=True)
    return credential, fake, clipboard


def test_a_sub_day_soak_is_compared_in_hours(state_dir, clipboard):
    fake = FakeStore({VENDOR: "old-key-value-999"})
    credential = vendor_credential(soak={"soak": "18h"})
    runner.rotate(credential, manual_ctx(fake, "", "y"), execute=True)

    def status_at(elapsed):
        ctx = manual_ctx(fake, "y", "y", now=PROPAGATED + elapsed)
        return runner.status(credential, ctx)

    early = status_at(timedelta(hours=17, minutes=59))
    assert early["revoke_allowed"] is False
    assert "soak not over: 17:59:00 of 18:00:00" in early["gate"]["reason"]
    assert early["soak_remaining"] == "0:01:00"
    due = status_at(timedelta(hours=18))
    assert due["revoke_allowed"] is True, due["gate"]["reason"]
    assert "unused for the whole 18:00:00 window" in due["gate"]["reason"]


def test_revoke_flags_a_reader_still_using_the_old_key_after_cutover(manual_rotation):
    credential, fake, _ = manual_rotation
    answers = Answers("n", "y")
    ctx = Context(
        store=fake,
        interactive=True,
        now=lambda: NOW,
        out=lambda s: None,
        ask_input=answers,
    )
    report = runner.revoke(credential, ctx, execute=True)
    assert report["gate"]["allowed"] is True
    assert report["non_standard_reader"] == ["operator answer: in_use"]
    assert report["revoked"]


@pytest.mark.parametrize(
    "deployed, allowed",
    [(cutover.Cutover.CUT_OVER, True), (cutover.Cutover.PENDING, False)],
)
def test_a_laptop_on_the_old_key_is_broken_once_every_deployed_consumer_cut_over(
    manual_rotation, monkeypatch, deployed, allowed
):
    credential, fake, _ = manual_rotation
    local = cutover.ConsumerStatus(
        "dev:/orders", "restart", cutover.Cutover.UNKNOWN, soak_covered=True
    )
    hosted = cutover.ConsumerStatus("staging:/orders", "sync-redeploy", deployed)
    monkeypatch.setattr(cutover, "evaluate", lambda *a, **k: [local, hosted])
    ctx = Context(
        store=fake,
        interactive=True,
        now=lambda: NOW,
        out=lambda s: None,
        ask_input=Answers("n", "y"),
    )
    report = runner.revoke(credential, ctx, execute=True)
    assert report["gate"]["allowed"] is allowed
    assert ("non_standard_reader" in report) is allowed
    assert ("revoked" in report) is allowed


@pytest.mark.parametrize(
    "deployed, soak_wait",
    [(cutover.Cutover.PENDING, True), (cutover.Cutover.UNKNOWN, False)],
)
def test_a_soak_refusal_is_only_a_wait_when_no_consumer_is_stuck(
    manual_rotation, monkeypatch, deployed, soak_wait
):
    credential, fake, _ = manual_rotation
    local = cutover.ConsumerStatus(
        "dev:/orders", "restart", cutover.Cutover.UNKNOWN, soak_covered=True
    )
    hosted = cutover.ConsumerStatus("staging:/orders", "sync-redeploy", deployed)
    monkeypatch.setattr(cutover, "evaluate", lambda *a, **k: [local, hosted])
    ctx = manual_ctx(fake, "n", "n", now=PROPAGATED + timedelta(hours=1))
    report = runner.status(credential, ctx)
    assert "soak not over" in report["gate"]["reason"]
    assert report["gate"]["soak_wait"] is soak_wait


def test_revoke_runs_once_unused_for_the_soak(manual_rotation):
    credential, fake, clipboard = manual_rotation
    assert clipboard.value == ""
    answers = Answers("y", "y")
    ctx = Context(
        store=fake,
        interactive=True,
        now=lambda: NOW,
        out=lambda s: None,
        ask_input=answers,
    )
    report = runner.revoke(credential, ctx, execute=True)
    assert report["gate"]["allowed"] is True
    assert report["revoked"]
    assert state.pending_propagation("vendor") is None


def test_an_entry_spanning_two_folders_in_one_env_is_refused_before_minting(
    state_dir, clipboard
):
    locations = (
        "prod:/vendors/vendor:VENDOR_API_KEY",
        "prod:/orders-api:VENDOR_API_KEY",
    )
    fake = FakeStore({loc: "old-key-value-999" for loc in locations})
    with pytest.raises(RotationError, match="keys span"):
        runner.rotate(vendor_credential(locations), manual_ctx(fake), execute=False)
    assert clipboard.value == "new-key-value-123"
    assert fake.batches == []


class FailingSyncs(FakeStore):
    def syncs(self):
        raise RotationError("Infisical GET /api/v1/secret-syncs returned 500")


def test_sync_report_failure_still_leaves_the_propagate_awaiting_revoke(
    state_dir, clipboard
):
    fake = FailingSyncs({VENDOR: "old-key-value-999"})
    with pytest.raises(WrittenError, match="secret-syncs returned 500") as error:
        runner.rotate(vendor_credential(), manual_ctx(fake, "", "y"), execute=True)
    assert error.value.written == [Location.parse(VENDOR)]

    assert fake.get_secret(Location.parse(VENDOR)).value.reveal() == "new-key-value-123"
    pending = state.pending_propagation("vendor")
    assert pending is not None and pending["prior"]
    [followup] = [r for r in state.read_all() if r["action"] == "post-propagate"]
    assert followup["propagation_ts"] == pending["ts"]
    assert "secret-syncs returned 500" in followup["error"]
    assert "new-key-value-123" not in state.state_path().read_text()


class NoTopologyStore(FakeStore):
    capabilities = StoreCapabilities(versioned=True, references=False, topology=False)


def test_a_secondary_store_write_never_reads_the_default_stores_syncs():
    router = StoreRouter({"main": FailingSyncs({}), "local": NoTopologyStore({})}, "main")
    ctx = manual_ctx(router)
    assert runner.sync_report(ctx, {Location.parse("local:" + VENDOR)}, PROPAGATED) == []
    with pytest.raises(RotationError, match="secret-syncs returned 500"):
        runner.sync_report(ctx, {Location.parse(VENDOR)}, PROPAGATED)


def test_clipboard_failure_after_the_write_still_leaves_the_propagate(
    state_dir, clipboard
):
    clipboard.copy_fails = True
    fake = FakeStore({VENDOR: "old-key-value-999"})
    with pytest.raises(WrittenError) as error:
        runner.rotate(vendor_credential(), manual_ctx(fake, "", "y"), execute=True)
    assert isinstance(error.value.__cause__, operator_io.subprocess.CalledProcessError)
    assert error.value.written == [Location.parse(VENDOR)]
    assert state.pending_propagation("vendor") is not None


class RejectsWrites(FakeStore):
    def write(self, request):
        raise RotationError("Infisical batch write returned 403")


def test_a_rejected_write_still_clears_the_clipboard(state_dir, clipboard):
    fake = RejectsWrites({VENDOR: "old-key-value-999"})
    with pytest.raises(RotationError, match="returned 403"):
        runner.rotate(vendor_credential(), manual_ctx(fake, "", "y"), execute=True)
    assert clipboard.value == ""
    assert state.pending_propagation("vendor")["incomplete"] is True


def test_failed_verify_clears_the_clipboard_and_writes_nothing(state_dir, clipboard):
    fake = FakeStore({VENDOR: "old-key-value-999"})
    with pytest.raises(RotationError, match="did not confirm"):
        runner.rotate(vendor_credential(), manual_ctx(fake, "", "n"), execute=True)
    assert clipboard.value == ""
    assert fake.batches == []
    assert state.pending_propagation("vendor") is None


TWO = ("prod:/vendors/vendor:VENDOR_KEY", "dev:/vendors/vendor:VENDOR_KEY")


def test_rotate_refuses_locations_holding_different_credentials(state_dir, clipboard):
    fake = FakeStore({TWO[0]: "prod-key-value", TWO[1]: "dev-key-value"})
    with pytest.raises(RotationError, match="2 distinct credentials") as error:
        runner.rotate(vendor_credential(TWO), manual_ctx(fake), execute=False)
    assert TWO[0] in str(error.value) and TWO[1] in str(error.value)
    assert "key-value" not in str(error.value)
    assert fake.batches == []


def test_revoke_refuses_when_the_pinned_values_differ(state_dir):
    fake = FakeStore({TWO[0]: "old-prod-value", TWO[1]: "old-dev-value"})
    for loc in TWO:
        fake.put(Location.parse(loc), "new-key-value-123", PROPAGATED)
    credential = vendor_credential(TWO)
    runner.import_rotation(credential, manual_ctx(fake, now=NOW), 1, PROPAGATED, execute=True)

    report = runner.revoke(
        credential, manual_ctx(fake, "y", "y", now=NOW), execute=True
    )

    assert report["gate"]["allowed"] is False
    assert "2 distinct credentials" in report["gate"]["reason"]
    assert "revoked" not in report
    assert state.pending_propagation("vendor") is not None


PAIR = (
    "prod:/vendors/vendor:VENDOR_KEY_ID",
    "prod:/vendors/vendor:VENDOR_PRIVATE_KEY",
    "dev:/vendors/vendor:VENDOR_KEY_ID",
    "dev:/vendors/vendor:VENDOR_PRIVATE_KEY",
)


class SequenceClipboard(FakeClipboard):
    """Hands out the next value on each paste, as an operator copying one key after another."""

    def __init__(self, *values: str):
        super().__init__(values[0])
        self.queue = list(values)

    def __call__(self, args, **kwargs):
        if args == ["pbpaste"] and self.queue:
            self.value = self.queue.pop(0)
        return super().__call__(args, **kwargs)


def test_multi_key_entry_rotates_each_key_to_its_own_new_value(state_dir, monkeypatch):
    board = SequenceClipboard("new-key-id-1", "new-private-key-1")
    monkeypatch.setattr(operator_io.subprocess, "run", board)
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    fake = FakeStore(
        {
            loc: ("old-key-id" if loc.endswith("_ID") else "old-private-key")
            for loc in PAIR
        }
    )
    runner.rotate(
        vendor_credential(PAIR, PAIR_KEYS), manual_ctx(fake, "", "", "y"), execute=True
    )

    for loc in PAIR:
        expected = "new-key-id-1" if loc.endswith("_ID") else "new-private-key-1"
        assert fake.get_secret(Location.parse(loc)).value.reveal() == expected
    assert len(fake.batches) == 2
    assert board.value == ""


def test_multi_key_entry_refuses_one_value_pasted_for_two_keys(state_dir, monkeypatch):
    board = SequenceClipboard("same-new-value", "same-new-value")
    monkeypatch.setattr(operator_io.subprocess, "run", board)
    fake = FakeStore(
        {
            loc: ("old-key-id" if loc.endswith("_ID") else "old-private-key")
            for loc in PAIR
        }
    )
    with pytest.raises(RotationError, match="value already read"):
        runner.rotate(
            vendor_credential(PAIR, PAIR_KEYS), manual_ctx(fake, "", ""), execute=True
        )
    assert fake.batches == []
    assert board.value == ""


def test_multi_key_entry_still_refuses_a_key_holding_two_credentials(
    state_dir, clipboard
):
    fake = FakeStore(
        {
            PAIR[0]: "old-key-id",
            PAIR[1]: "old-private-key",
            PAIR[2]: "other-key-id",
            PAIR[3]: "old-private-key",
        }
    )
    with pytest.raises(
        RotationError, match="a key holds different values across locations"
    ):
        runner.rotate(
            vendor_credential(PAIR, PAIR_KEYS), manual_ctx(fake), execute=False
        )
