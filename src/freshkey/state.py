# SPDX-License-Identifier: FSL-1.1-ALv2
import json
import os
import subprocess
import uuid
import warnings
from datetime import datetime, timezone
from pathlib import Path

from . import installation, journal
from .secret import RotationError

STATE_FILE = "state.jsonl"
RUNNER_HISTORY = []
NO_RECORDS: list[dict] = []
_journal_sorted: tuple[tuple[list[dict], list[dict]], list[dict]] | None = None
_all_merged: tuple[tuple[list[dict], list[dict]], list[dict]] | None = None
JOURNAL_ACTIONS = {
    "mint-intent",
    "mint-cleaned",
    "observability-mint-intent",
    "observability-mint-cleaned",
    "modal-mint-intent",
    "modal-mint-cleanup-started",
    "modal-mint-cleaned",
    "named-mint-intent",
    "named-mint-cleaned",
    "openai-mint-intent",
    "openai-mint-cleaned",
    "revoke-cleanup",
    "pickup",
    "propagate-started",
    "propagate-progress",
    "propagate-failed",
    "propagate",
    "post-propagate",
    "propagate-abandoned",
    "propagate-rolled-back",
    "revoke",
    "revoke-incomplete",
    "aws-key-deactivated",
    "gcp-key-disabled",
    "manual-key-disabled",
    "dual-key-stage",
    "dual-key-swap",
    "dual-key-clear",
    "dual-key-trim",
    "post-dual-key",
    "tenant-key-disabled",
    "cloudfront-key-retired",
    "planned-dual-key-step",
}
JOURNAL_FIELDS = {
    "cleanup_targets",
    "pickup_target",
    "pickup_result",
    "shared_with",
    "started_at",
    "id",
    "ts",
    "credential",
    "module",
    "mode",
    "action",
    "propagation_ts",
    "started_ts",
    "propagated_at",
    "rolled_back_at",
    "revoke_by_hand",
    "first_synced",
    "location_rotated_at",
    "imported",
    "supersedes_import",
    "resolved",
    "old",
    "new",
    "prior",
    "expected_fps",
    "new_versions",
    "references",
    "wrote",
    "written",
    "orphaned_new",
    "revoked",
    "access_key_id",
    "deactivated_at",
    "usage_since",
    "location",
    "fps",
    "staged",
    "demoted",
    "removed",
    "step_id",
    "step",
    "current",
}


def default_journal() -> Path | None:
    """The journal committed beside the registry (`paths.journal`), when the installation keeps one."""
    return installation.path("journal") if "journal" in installation.settings()["paths"] else None


def state_path() -> Path:
    base = os.environ.get("ROTATION_STATE_DIR") or installation.settings()["journal"]["state_dir"]
    return Path(base).expanduser() / STATE_FILE


def env_journal() -> str | None:
    value = os.environ.get("ROTATION_JOURNAL")
    if value == "":
        raise RotationError("ROTATION_JOURNAL is set but empty: set it to the shared journal, or unset it to use paths.journal")
    return value


def journal_target() -> str:
    target = env_journal() or default_journal()
    if not target:
        raise RotationError(
            f"no journal: set ROTATION_JOURNAL or paths.journal in {installation.config_path().name}"
        )
    return str(target)


def _write_journal(record: dict) -> None:
    installation.journal(journal_target()).append(record)


def append(record: dict) -> dict:
    """Every record goes to the local state; executed state changes also go, trimmed to value-free fields, to the committed journal."""
    stamped = {
        "ts": datetime.now(timezone.utc).isoformat(),
        **record,
        "id": uuid.uuid4().hex,
    }
    with journal.LOCK:
        journal.write_record(state_path(), stamped)
        if (
            stamped.get("mode") == "execute"
            and stamped.get("action") in JOURNAL_ACTIONS
        ):
            _write_journal({k: v for k, v in stamped.items() if k in JOURNAL_FIELDS})
    return stamped


def _ts(record: dict) -> str:
    return record.get("ts", "")


def _journal() -> list[dict]:
    global _journal_sorted
    with journal.LOCK:
        target = journal_target()
        if "://" in target:
            committed = default_journal()
            sources = (
                journal.read_records(committed) if committed else NO_RECORDS,
                installation.journal(target).read(),
            )
        else:
            sources = (journal.read_records(Path(target)), RUNNER_HISTORY)
        if _journal_sorted is None or any(
            kept is not source for kept, source in zip(_journal_sorted[0], sources)
        ):
            _journal_sorted = (sources, sorted(sources[0] + sources[1], key=_ts))
        return _journal_sorted[1]


def read_journal() -> list[dict]:
    """A URL journal is the runner's; the committed journal it ships with holds what operators ran, so both count."""
    return list(_journal())


def load_runner_history() -> None:
    global RUNNER_HISTORY
    RUNNER_HISTORY = []
    if "ROTATION_JOURNAL" in os.environ or "shared" not in installation.settings()["journal"]:
        return
    try:
        RUNNER_HISTORY = installation.shared_journal().read()
    except (RotationError, OSError, subprocess.TimeoutExpired) as error:
        warnings.warn(f"runner journal unavailable; using local history: {error}")


def record_id(record: dict) -> str:
    return record.get("id") or json.dumps(record, sort_keys=True)


def read_all() -> list[dict]:
    """Local and committed records merged in time order; a record in both is read once, the local copy winning for its
    extra fields. Merged again only when a source changed; the records are shared, so never mutate them."""
    global _all_merged
    with journal.LOCK:
        sources = (_journal(), journal.read_records(state_path()))
        if _all_merged is None or any(
            kept is not source for kept, source in zip(_all_merged[0], sources)
        ):
            merged: dict[str, dict] = {}
            for record in sources[0] + sources[1]:
                merged[record_id(record)] = record
            _all_merged = (sources, sorted(merged.values(), key=_ts))
        return list(_all_merged[1])


def pending_propagations(credential_id: str) -> list[dict]:
    pending = {}
    for record in read_all():
        if record.get("credential") != credential_id or record.get("mode") != "execute":
            continue
        action = record.get("action")
        linked = pending.get(record.get("propagation_ts"))
        if action == "propagate-started":
            pending[record["ts"]] = {**record, "incomplete": True, "writes": []}
        elif action == "propagate-progress" and linked:
            linked["writes"].append(record["wrote"])
        elif action == "propagate":
            for stamp, previous in list(pending.items()):
                if previous.get("id") == record.get("supersedes_import") and record.get(
                    "supersedes_import"
                ):
                    pending.pop(stamp)
            pending.pop(record.get("started_ts"), None)
            pending[record["ts"]] = dict(record)
        elif action == "propagate-rolled-back" and linked:
            linked["rolled_back_at"] = record["rolled_back_at"]
            if record.get("revoke_by_hand"):
                linked["revoke_by_hand"] = True
        elif action in ("revoke", "propagate-abandoned"):
            pending.pop(record.get("propagation_ts"), None)
    return list(pending.values())


def pending_propagation(credential_id: str) -> dict | None:
    pending = pending_propagations(credential_id)
    return next(
        (p for p in pending if p.get("incomplete")), pending[0] if pending else None
    )


def pending_revocations() -> list[dict]:
    ids = {
        r["credential"]
        for r in read_all()
        if r.get("action") in ("propagate", "propagate-started")
    }
    return [p for i in sorted(ids) for p in pending_propagations(i)]


def rolled_back() -> set[str]:
    """The `ts` of every propagate a rollback undid: the value went back, so it rotated nothing."""
    return {
        r["propagation_ts"]
        for r in read_all()
        if r.get("mode") == "execute" and r.get("action") == "propagate-rolled-back"
    }


def first_synced(pending: dict) -> dict[str, datetime]:
    """Each Render sync's `lastSyncedAt` as the first read after the generation's last write saw it, a sync wait after
    that write: the propagate's post-propagate, or for a rolled-back generation the rollback's own
    (`runner.record_rollback_syncs`), since its forward sync delivered the value the rollback took back. Empty for a
    generation without one (imported, rolled back by `runner.settle_incomplete`, or the process died before it)."""
    return {
        name: datetime.fromisoformat(at.replace("Z", "+00:00"))
        for record in read_all()
        if record.get("action") == "post-propagate"
        and record.get("propagation_ts") == pending.get("ts")
        and record.get("rolled_back_at") == pending.get("rolled_back_at")
        for name, at in (record.get("first_synced") or {}).items()
    }


def dual_key_steps(location: str) -> list[dict]:
    """Executed dual-key steps on one location, oldest first."""
    return [
        r
        for r in read_all()
        if r.get("mode") == "execute"
        and r.get("location") == location
        and str(r.get("action", "")).startswith("dual-key-")
    ]
