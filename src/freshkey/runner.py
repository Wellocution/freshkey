# SPDX-License-Identifier: FSL-1.1-ALv2
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from . import cutover, pickup, state
from .ambient import describe
from .cadence import reversible_retirement
from .gate import (
    GateDecision,
    PriorVersion,
    Usage,
    fingerprint_pin,
    select_prior_version,
    usage_gate,
)
from .model import Location, SecretRecord
from .providers import (
    build,
    keeps_old_value,
    mint_intent,
    overlapping_retirements,
    quota_free,
)
from .providers.base import Context, Minted, read_back
from .registry import Credential
from .secret import STOPPED_FIRST, RevokeHalted, RotationError, Secret, WrittenError, shown
from .store import (
    capabilities_at,
    changed_locations,
    is_reference,
    topology_locations,
    write_lines,
    write_together,
)

UNSEEN_READERS = "store has no topology: readers not listed as consumers cannot be detected"
OVERLAP_WARNINGS = {
    "none": "the old value stops working at the swap, so old and new are never both valid",
    "partial": "some keys of this entry (notes) stop working at the swap",
    "unverified": "nobody has checked whether the old value survives the mint; check before relying on overlap",
}


def read_current(
    ctx: Context, credential: Credential, keys: set[str] | None
) -> tuple[dict[Location, SecretRecord], list[str]]:
    """Literal locations to write, and `${...}` reference locations, which follow the capability and are never overwritten."""
    current, references = {}, []
    for location in credential.locations:
        if keys is not None and location.key not in keys:
            continue
        record = ctx.store.get_secret(location)
        if is_reference(ctx.store, location, record.value):
            references.append(str(location))
        else:
            current[location] = record
    if not current:
        raise RotationError(
            f"{credential.id}: no literal store location to write (references follow their capability)"
        )
    return current, references


def versioned(ctx: Context, location: Location) -> bool:
    return capabilities_at(ctx.store, location).versioned


def pin_prior(ctx: Context, record: SecretRecord) -> PriorVersion:
    """The old value's version pin; an unversioned store pins its fingerprint alone."""
    if not versioned(ctx, record.location):
        return PriorVersion.from_record(record, "")
    pinned = ctx.store.get_version(record.location, record.version)
    if pinned.version != record.version or pinned.value.fp != record.value.fp:
        raise RotationError(
            f"{record.location}: cannot pin current version {record.version} in the version history"
        )
    return PriorVersion.from_record(record, pinned.version_id)


def redeploy_list(credential: Credential) -> list[str]:
    targets = [
        f"{item.label} ({item.pickup})"
        for item in credential.consumers
        if item.pickup != "sync-redeploy"
    ]
    return targets + [
        f"copy outside the secret store: {copy}"
        for copy in credential.copies_outside_store
    ]


def sync_report(ctx: Context, written: set[Location], since: datetime) -> list[dict]:
    """The default store's syncs in the environments of the written locations it holds; none for another store's."""
    envs = {location.env for location in topology_locations(ctx.store, written)}
    if not envs:
        return []
    rows = []
    for sync in ctx.store.syncs():
        if sync["env"] not in envs:
            continue
        synced = (
            sync["last_synced_at"]
            and datetime.fromisoformat(sync["last_synced_at"].replace("Z", "+00:00"))
            >= since
        )
        rows.append({**sync, "synced_after_write": bool(synced)})
    return rows


def contained(notes: list[str], name: str, step) -> bool:
    """Run a recovery step; its failure is added to `notes` instead of masking the error that called for it."""
    try:
        notes.extend(step() or [])
    except Exception as failure:
        notes.append(f"{name} failed: {describe(failure)}")
        return False
    return True


def journal_quietly(notes: list[str], record: dict) -> None:
    def append() -> None:
        state.append(record)

    contained(notes, f"journaling {record['action']}", append)


def give_back(provider, minted) -> list[str]:
    """Abandons a minted credential nothing serves and journals its mint intent settled."""
    notes = provider.abandon(minted)
    if provider.abandon_revokes:
        mint_intent.cleaned(provider, minted)
    return notes


def recover(
    provider, minted, link: dict | None, written: list[Location], error: Exception
) -> list[str]:
    """After a failure between mint and a journaled propagate: clean up, abandon the minted credential when
    the store serves none of it, and journal the failure. The propagate closes as abandoned only when the
    provider revoked the new credential itself; otherwise it stays incomplete for the retire path to settle.
    Each step's own failure is a returned note.
    """
    notes: list[str] = []
    contained(notes, "cleanup", lambda: provider.cleanup(minted))
    abandoned = (
        not written
        and contained(notes, "abandon", lambda: give_back(provider, minted))
        and provider.abandon_revokes
    )
    if link:
        journal_quietly(
            notes,
            {
                **link,
                "action": "propagate-failed",
                "error": shown(error),
                "recovery": list(notes),
            },
        )
    if link and abandoned:
        journal_quietly(
            notes,
            {
                **link,
                "action": "propagate-abandoned",
                "note": "nothing was written; the minted credential was abandoned in the provider",
            },
        )
    return notes


@dataclass
class Prepared:
    """A minted, verified rotation whose values are not written yet; `rotate` writes one, `rotate_together` many."""

    credential: Credential
    provider: object
    current: dict
    minted: object
    report: dict
    values: dict[Location, Secret]
    link: dict | None = None
    started_ts: str | None = None
    recorded: dict | None = None
    written: list[Location] = field(default_factory=list)


def rotate(credential: Credential, ctx: Context, execute: bool) -> dict:
    prepared = prepare(credential, ctx, execute)
    if not execute:
        return prepared
    [outcome] = rotate_together(ctx, [prepared])
    if isinstance(outcome, Exception):
        raise outcome
    return outcome


def prepare(
    credential: Credential, ctx: Context, execute: bool, *, retired: bool = False
) -> "dict | Prepared":
    """Everything up to the write: checks, mint and verify. A failure after the mint abandons the minted credential,
    so a rotation whose mint or verify failed never reaches the store. An executed run first gives back what a killed
    run minted and never propagated, and journals its own mint before verifying it. Dry runs return the plan report."""
    if execute:
        credential.require_activation()
    pending_blocker(credential, ctx, retired=retired)
    provider = build(credential, ctx)
    current, references = read_current(ctx, credential, provider.rotated_keys())
    unversioned = sorted(str(loc) for loc in current if not versioned(ctx, loc))
    if unversioned and provider.revoke_needs_old_value:
        raise RotationError(
            f"{credential.id}: {', '.join(unversioned)} keep no versions and {credential.module} needs the old "
            "value to revoke, so the old credential could never be retired"
        )
    provider.require_one_value({loc: rec.value for loc, rec in current.items()})
    old = provider.identify(current)
    if execute and (notes := mint_intent.reconcile(provider, old)):
        for note in notes:
            ctx.out(f"{credential.id}: {note}")
        old = provider.identify(current)
    ctx.store.write_batches([{location: Secret("") for location in current}])
    report = {
        "credential": credential.id,
        "module": credential.module,
        "mode": "execute" if execute else "dry-run",
        "action": "propagate" if execute else "plan",
        "old": old,
        "locations": [
            {"location": str(loc), "version": rec.version, "fp": rec.value.fp}
            for loc, rec in sorted(current.items())
        ],
        "references": references,
        "plan": provider.plan(old),
        "redeploy": redeploy_list(credential),
        "soak": str(credential.soak),
    }
    if not all(capabilities_at(ctx.store, loc).topology for loc in current):
        report["readers"] = UNSEEN_READERS
    if credential.overlap:
        report["overlap"] = (
            f"{credential.overlap}: {OVERLAP_WARNINGS[credential.overlap]}; swap by {credential.runbook}"
        )
    try:
        report["preflight"] = provider.preflight(old)
    except RotationError as error:
        if execute:
            raise
        report["preflight"] = [f"BLOCKED: {error}"]
    if not execute:
        report["prior_versions"] = {
            str(loc): rec.version for loc, rec in sorted(current.items())
        }
        state.append(report)
        return report

    prior = {str(loc): pin_prior(ctx, rec) for loc, rec in current.items()}
    minted = provider.mint(old)
    try:
        if provider.abandon_revokes and provider.abandons_by_handle:
            mint_intent.journal(provider, minted)
        report["verify"] = provider.verify(minted)
        report["prior"] = {loc: asdict(p) for loc, p in sorted(prior.items())}
        report["new"] = mint_intent.handle_of(minted)
        values = provider.infisical_values(minted, current)
    except Exception as error:
        for note in recover(provider, minted, None, [], error):
            error.add_note(note)
        raise
    return Prepared(credential, provider, current, minted, report, values)


def abandon(prepared: Prepared) -> list[str]:
    """Gives back the minted credential of a prepared rotation that will not be written; the failures of its cleanup
    or abandon, each of which may leave the new credential live in the provider."""
    notes: list[str] = []
    contained(notes, "cleanup", lambda: prepared.provider.cleanup(prepared.minted))
    contained(notes, "abandon", lambda: give_back(prepared.provider, prepared.minted))
    return [
        note for note in notes if note.startswith(("cleanup failed", "abandon failed"))
    ]


def rotate_together(ctx: Context, group: list[Prepared]) -> list:
    """Writes every prepared rotation in the fewest store writes (`SecretStore.write_batches`), so a sync that reads
    several of their folders pushes, and its service restarts, once. Each rotation then reads back, journals and
    fails on its own: the report, or the exception `rotate` would have raised (WrittenError once anything of it was
    written).
    A lone rotation writes through its provider's own `propagate`."""
    results: list = [None] * len(group)
    live = []
    for index, prepared in enumerate(group):
        try:
            _start(ctx, prepared)
            live.append(index)
        except Exception as error:
            results[index] = _failed(ctx, prepared, error)
    if len(live) == 1:
        [index] = live
        prepared = group[index]

        def log_write(line: str) -> None:
            state.append(
                {**prepared.link, "action": "propagate-progress", "wrote": line}
            )

        try:
            result = prepared.provider.propagate(
                prepared.minted, prepared.current, log_write
            )
            outcomes = {index: (result.written, result.new_versions)}
        except Exception as error:
            outcomes = {index: error}
        written_at = ctx.now()
    else:
        outcomes = {}
        errors = write_together(ctx.store, [group[i].values for i in live])
        # Every unit's propagation time is the shared write's, not when its turn to journal came.
        written_at = ctx.now()
        for index, error in zip(live, errors):
            prepared = group[index]
            try:
                if error is not None:
                    raise error
                outcomes[index] = (
                    write_lines(prepared.values),
                    read_back(ctx.store, prepared.values),
                )
            except Exception as error:
                outcomes[index] = error
    for index, outcome in outcomes.items():
        prepared = group[index]
        if isinstance(outcome, Exception):
            results[index] = _failed(ctx, prepared, outcome)
            continue
        report = prepared.report
        report["propagated_at"] = written_at.isoformat()
        report["written"], report["new_versions"] = outcome
        prepared.written = sorted(Location.parse(loc) for loc in report["new_versions"])
        try:
            prepared.recorded = state.append(
                {**report, "started_ts": prepared.started_ts}
            )
            report["cleanup"] = prepared.provider.cleanup(prepared.minted)
        except Exception as error:
            results[index] = _after_write(prepared, error)
            continue
        results[index] = report
    synced = [i for i in live if isinstance(results[i], dict)]
    syncing = [i for i in synced if topology_locations(ctx.store, group[i].current)]
    if syncing:
        time.sleep(max(group[i].credential.sync_wait_s for i in syncing))
    for index in synced:
        prepared = group[index]
        report = prepared.report
        try:
            report["syncs"] = sync_report(
                ctx,
                set(prepared.current),
                datetime.fromisoformat(report["propagated_at"]),
            )
            state.append(
                {
                    **_followup(prepared),
                    "cleanup": report["cleanup"],
                    "syncs": report["syncs"],
                    "first_synced": _first_synced(report["syncs"]),
                }
            )
        except Exception as error:
            results[index] = _after_write(prepared, error)
    return results


def _first_synced(syncs: list[dict]) -> dict[str, str]:
    return {
        row["name"]: row["last_synced_at"]
        for row in syncs
        if row["synced_after_write"] and row.get("destination") == "render"
    }


def _start(ctx: Context, prepared: Prepared) -> None:
    report = prepared.report
    report["propagated_at"] = ctx.now().isoformat()
    expected = {str(loc): value.fp for loc, value in sorted(prepared.values.items())}
    started = state.append(
        {**report, "action": "propagate-started", "expected_fps": expected}
    )
    prepared.started_ts = started["ts"]
    prepared.link = {
        "credential": prepared.credential.id,
        "module": prepared.credential.module,
        "mode": "execute",
        "propagation_ts": started["ts"],
    }


def _failed(ctx: Context, prepared: Prepared, error: Exception) -> Exception:
    """A failure between the mint and a journaled propagate, as `rotate` raised it."""
    before = {loc: rec.value.fp for loc, rec in prepared.current.items()}
    written = changed_locations(ctx.store, before) if prepared.link else []
    for note in recover(
        prepared.provider, prepared.minted, prepared.link, written, error
    ):
        error.add_note(note)
    if written:
        return _written(error, written)
    return error


def _followup(prepared: Prepared) -> dict:
    return {
        **prepared.link,
        "action": "post-propagate",
        "propagation_ts": prepared.recorded["ts"],
    }


def _after_write(prepared: Prepared, error: Exception) -> Exception:
    """A failure once the values are live: before the propagate is journaled the minted credential is settled as
    on any failure; after it, the post-propagate records the error."""
    if prepared.recorded is None:
        for note in recover(
            prepared.provider, prepared.minted, prepared.link, prepared.written, error
        ):
            error.add_note(note)
    else:
        notes: list[str] = []
        journal_quietly(
            notes,
            {
                **_followup(prepared),
                "cleanup": prepared.report.get("cleanup"),
                "error": shown(error),
            },
        )
        for note in notes:
            error.add_note(note)
    return _written(error, prepared.written)


def _written(error: Exception, written: list[Location]) -> WrittenError:
    wrapped = WrittenError(error, written)
    wrapped.__cause__ = error
    return wrapped


def incomplete_message(credential: Credential, pending: dict) -> str:
    if pending.get("rolled_back_at"):
        rolled_back = (
            f"{credential.id}: the propagate started {pending['ts']} was rolled back at {pending['rolled_back_at']}; "
            "its new value must not be written again. "
        )
        if pending.get("revoke_by_hand"):
            return (
                rolled_back
                + "Once every consumer cut back, the window asks for a revoke by hand: "
                + revoke_by_hand(credential, pending)
            )
        return rolled_back + "The window gives the minted credential back once every consumer cut back"
    logged = (
        f" (writes logged: {', '.join(pending['writes'])})" if pending["writes"] else ""
    )
    pins = ", ".join(
        f"{loc} v{recorded['version']}"
        for loc, recorded in sorted(pending["prior"].items())
    )
    return (
        f"{credential.id}: the propagate started {pending['ts']} did not finish{logged}. "
        f"Once every location serves the new value, or each its prior version ({pins}), the next window settles it "
        f"(outside the window: `freshkey {credential.id} --resolve-incomplete --execute`)"
    )


def pending_blocker(
    credential: Credential, ctx: Context | None = None, *, retired: bool = False
) -> None:
    pending = state.pending_propagation(credential.id)
    minting = ctx is not None
    if (
        retired
        and pending is not None
        and not pending.get("incomplete")
        and quota_free(credential)
    ):
        return
    if minting and overlapping_retirements(credential):
        provider = build(credential, ctx)
        waiting = state.pending_propagations(credential.id)
        if waiting and all(
            not p.get("incomplete")
            and provider.retirement_started(p["old"])
            and provider.revoke_phase(p["old"])[0] != "deactivate"
            for p in waiting
        ):
            return
    if pending is None:
        return
    if pending.get("incomplete"):
        raise RotationError(incomplete_message(credential, pending))
    raise RotationError(
        f"{credential.id}: the propagate of {pending['propagated_at']} still awaits revoke; revoke it first"
    )


def resolve_incomplete(credential: Credential, ctx: Context, execute: bool) -> dict:
    pending = state.pending_propagation(credential.id)
    if pending is None or not pending.get("incomplete"):
        raise RotationError(f"{credential.id}: no incomplete propagate to resolve")
    if not pending.get("rolled_back_at"):
        return settle_incomplete(credential, ctx, pending, execute, revoked_by_hand=True)
    report = {
        "credential": credential.id,
        "module": credential.module,
        "mode": "execute" if execute else "dry-run",
        "action": "propagate-abandoned",
        "propagation_ts": pending["ts"],
    }
    if execute:
        decision = give_back_new(credential, ctx, pending, revoked_by_hand=True)
        if not decision.allowed:
            raise RotationError(f"{credential.id}: rolled back, not closed: {decision.reason}")
    return report


def settle_incomplete(
    credential: Credential,
    ctx: Context,
    pending: dict,
    execute: bool,
    revoked_by_hand: bool = False,
) -> dict:
    """Closes a propagate a killed run left unfinished, from what the store serves: every location on the new value
    completes it; every location on its prior value gives the minted credential back and abandons it, or, once a
    location held the new value in between, rolls it back so the give-back waits for every consumer to cut back; a
    module that cannot give it back from the journaled handle refuses until the operator revoked it by hand, after
    that cutover where there is one; a mix refuses."""
    expected = pending["expected_fps"]
    prior_fps = {loc: recorded["fp"] for loc, recorded in pending["prior"].items()}
    records = {
        loc: ctx.store.get_secret(Location.parse(loc)) for loc in sorted(expected)
    }
    serves_new = [loc for loc, rec in records.items() if rec.value.fp == expected[loc]]
    serves_prior = [
        loc for loc, rec in records.items() if rec.value.fp == prior_fps.get(loc)
    ]
    link = {
        "credential": credential.id,
        "module": credential.module,
        "mode": "execute" if execute else "dry-run",
        "propagation_ts": pending["ts"],
    }
    if len(serves_new) == len(records):
        report = {
            key: pending[key]
            for key in ("old", "prior", "new", "propagated_at", "references")
            if key in pending
        }
        report.update(
            link,
            action="propagate",
            started_ts=pending["ts"],
            resolved=True,
            propagated_at=ctx.now().isoformat(),
            new_versions={loc: rec.version for loc, rec in records.items()},
        )
        del report["propagation_ts"]
    elif len(serves_prior) == len(records):
        provider = build(credential, ctx)
        rewritten = [
            loc
            for loc, rec in records.items()
            if not versioned(ctx, rec.location)
            or rec.version != pending["prior"][loc]["version"]
        ]
        if rewritten:
            report = {
                **link,
                "action": "propagate-rolled-back",
                "rolled_back_at": ctx.now().isoformat(),
                **(
                    {}
                    if provider.abandon_revokes and provider.abandons_by_handle
                    else {"revoke_by_hand": True}
                ),
                "note": f"{', '.join(rewritten)} went back to the prior value after a write; the minted credential is "
                "given back once every consumer cut back",
            }
        else:
            report = {
                **link,
                "action": "propagate-abandoned",
                "orphaned_new": pending["new"],
                "note": _give_back_unwritten(
                    credential, provider, pending, execute, revoked_by_hand
                ),
            }
    else:
        mixed = [
            f"{loc}: {'new' if loc in serves_new else 'prior' if loc in serves_prior else 'neither'}"
            for loc in records
        ]
        raise RotationError(
            f"{credential.id}: locations serve a mix ({'; '.join(mixed)}); "
            + incomplete_message(credential, pending)
        )
    if execute:
        state.append(report)
    return report


def _give_back_unwritten(
    credential: Credential,
    provider,
    pending: dict,
    execute: bool,
    revoked_by_hand: bool,
) -> str:
    if not (provider.abandon_revokes and provider.abandons_by_handle):
        if revoked_by_hand:
            return "no location took the new value; the operator revoked the minted credential by hand"
        raise RotationError(
            f"{credential.id}: no location took the new value, and {revoke_by_hand(credential, pending)}"
        )
    if not execute:
        return "no location took the new value; would give the minted credential back"
    if not mint_intent.given_back(provider, pending["new"]):
        if not provider.abandon_intent(pending["new"], served_identity(credential, provider)):
            raise RotationError(
                f"{credential.id}: the credential minted for the propagate started {pending['ts']} is not visible "
                "in the provider yet; a later run gives it back"
            )
        mint_intent.record(provider, mint_intent.CLEANED, pending["new"])
    return "no location took the new value; the minted credential was given back"


def served_identity(credential: Credential, provider) -> dict:
    """What the store serves now, as `identify` names it, read fresh rather than from the journal."""
    current, _ = read_current(provider.ctx, credential, provider.rotated_keys())
    return provider.identify(current)


def revoke_by_hand(credential: Credential, pending: dict) -> str:
    return (
        f"{credential.module} cannot give back the credential minted as "
        f"{mint_intent.describe(pending['new']) or 'this propagate'} from its handle; revoke it in the provider, "
        f"then run `freshkey {credential.id} --resolve-incomplete --execute`"
    )


def rotated_set(credential: Credential, pending: dict) -> set[Location]:
    """Every location the propagate wrote; for records without new_versions, the pinned literals and the entry's references."""
    written = pending.get("new_versions")
    if written is not None:
        return {Location.parse(loc) for loc in written}
    return {Location.parse(loc) for loc in pending["prior"]} | set(credential.locations)


def pinned_values(
    ctx: Context, credential: Credential, pending: dict
) -> tuple[dict[Location, Secret], list[str]]:
    """Each location's value before this propagate, by the version it pinned; raises when a pin no longer holds or
    names a location outside the entry. An unversioned store has no old value to give: its pin only refuses a location
    serving the old value again."""
    values: dict[Location, Secret] = {}
    pins = []
    written = pending.get("new_versions")
    for location_text, recorded in sorted(pending["prior"].items()):
        if written is not None and location_text not in written:
            continue
        location = Location.parse(location_text)
        if location not in credential.locations:
            raise RotationError(
                f"{credential.id}: the journaled propagate pins {location}, which is not one of the entry's locations"
            )
        prior = PriorVersion(**recorded)
        if not versioned(ctx, location):
            fingerprint_pin(prior, ctx.store.get_secret(location))
            pins.append(f"{location}: unversioned store, fingerprint pin only (fp {prior.fp})")
            continue
        chosen = select_prior_version(
            prior,
            [ctx.store.get_version(location, prior.version)],
            ctx.store.get_secret(location),
        )
        values[location] = chosen.value
        pins.append(f"{location}: version {chosen.version} (fp {chosen.value.fp})")
    return values, pins


class ForwardOnly(RotationError):
    """A rollback refused because the old value may no longer authenticate: the unit can only go forward."""


def rollback_values(
    credential: Credential, ctx: Context, pending: dict
) -> dict[Location, Secret]:
    """What a rollback writes. Refuses unless the mint left the old credential valid: an `overlap` entry's old value
    may have died at the mint, and a module that can neither give the new one back (`abandon_revokes`) nor leave it
    idle (`rollback_leaves_new_idle`) replaced the old one in place, as Mailgun's signing key does at once and
    Turnstile two hours later."""
    if credential.overlap:
        raise ForwardOnly(
            f"overlap {credential.overlap}: the old value may no longer authenticate"
        )
    provider = build(credential, ctx)
    if not keeps_old_value(credential):
        raise ForwardOnly(
            f"{credential.module} replaces the old credential at the mint"
        )
    if not all(versioned(ctx, Location.parse(loc)) for loc in pending["prior"]):
        raise ForwardOnly("store keeps no version history")
    values, _ = pinned_values(ctx, credential, pending)
    provider.require_one_value(values)
    return values


def roll_back(
    ctx: Context, rollbacks: list[tuple[Credential, dict, dict[Location, Secret]]]
) -> list[Exception | None]:
    """Writes each pinned value back, in one request per environment like the write it undoes, and journals it; per
    rollback None, or the failure (WrittenError once any location changed). The new credential stays live and the
    propagate pending until `give_back_new`: a consumer may still run on it."""
    before = [
        {location: ctx.store.get_secret(location).value.fp for location in values}
        for _, _, values in rollbacks
    ]
    errors = write_together(ctx.store, [values for _, _, values in rollbacks])
    written_at = ctx.now()
    results: list[Exception | None] = []
    for (credential, pending, values), fps, error in zip(rollbacks, before, errors):
        try:
            if error is not None:
                raise error
            read_back(ctx.store, values)
            state.append(
                {
                    "credential": credential.id,
                    "module": credential.module,
                    "mode": "execute",
                    "action": "propagate-rolled-back",
                    "propagation_ts": pending["ts"],
                    "rolled_back_at": written_at.isoformat(),
                }
            )
            results.append(None)
        except Exception as failure:
            written = changed_locations(ctx.store, fps)
            results.append(_written(failure, written) if written else failure)
    return results


def record_rollback_syncs(
    ctx: Context, credential: Credential, written: set[Location]
) -> None:
    """Journals each Render sync that delivered the rollback, read a sync wait after its write as a propagate's are
    (`state.first_synced`): the give-back's deploy floor then stays at that sync, whatever re-syncs the folder later."""
    pending = state.pending_propagations(credential.id)[-1]
    syncs = sync_report(ctx, written, cutover.parse_time(pending["rolled_back_at"]))
    state.append(
        {
            "credential": credential.id,
            "module": credential.module,
            "mode": "execute",
            "action": "post-propagate",
            "propagation_ts": pending["ts"],
            "rolled_back_at": pending["rolled_back_at"],
            "first_synced": _first_synced(syncs),
        }
    )


def _written_minted(ctx: Context, pending: dict) -> Minted:
    """The new credential as `abandon` takes it, back from the journaled handle and the versions the propagate wrote."""
    new = dict(pending["new"])
    fps = new.pop("fps", {})
    served = {
        value.fp: value
        for value in (
            ctx.store.get_version(Location.parse(location), version).value
            for location, version in pending["new_versions"].items()
        )
    }
    return Minted({name: served[fp] for name, fp in fps.items() if fp in served}, new)


def give_back_new(
    credential: Credential, ctx: Context, pending: dict, revoked_by_hand: bool = False
) -> GateDecision:
    """Retires the credential a rollback replaced once every consumer has cut back, read as a revoke reads them, and
    closes the propagate; until then both credentials stay live, so nothing sits on a dead value. An unfinished
    propagate wrote no versions to read the credential back from, so it is given back from its journaled handle, or,
    for a module that cannot, waits for the operator to revoke it by hand."""
    since = cutover.parse_time(pending["rolled_back_at"])
    consumers = cutover.evaluate(
        credential,
        ctx.store,
        ctx.signals,
        since,
        rotated_set(credential, pending),
        first_synced=state.first_synced(pending),
    )
    decision = cutover.gate(consumers, ctx.now() - since >= credential.soak)
    if decision.allowed:
        provider = build(credential, ctx)
        if not mint_intent.given_back(provider, pending["new"]):
            if pending.get("incomplete"):
                if not (provider.abandon_revokes and provider.abandons_by_handle):
                    if not revoked_by_hand:
                        return GateDecision(
                            False,
                            f"every consumer cut back; {revoke_by_hand(credential, pending)}",
                        )
                elif not provider.abandon_intent(
                    pending["new"], served_identity(credential, provider)
                ):
                    return GateDecision(
                        False,
                        "the rolled-back credential is not visible in the provider yet; a later run gives it back",
                        waiting=True,
                    )
            else:
                if provider.abandon_revokes:
                    provider.require_own_mint(
                        pending["new"], served_identity(credential, provider)
                    )
                provider.abandon(_written_minted(ctx, pending))
            if provider.abandon_revokes:
                mint_intent.record(provider, mint_intent.CLEANED, pending["new"])
        state.append(
            {
                "credential": credential.id,
                "module": credential.module,
                "mode": "execute",
                "action": "propagate-abandoned",
                "propagation_ts": pending["ts"],
                "note": "rolled back; every consumer cut back and the new credential was given back",
            }
        )
    return decision


def delete_on_usage_alone(provider, pending: dict) -> bool:
    """Whether this revoke is the delete of a disabled key, which no pickup or cutover read holds back."""
    return (
        provider.delete_on_usage_alone
        and provider.revoke_phase(pending["old"])[0] != "deactivate"
    )


def evaluate_revoke(
    credential: Credential, ctx: Context, pending: dict, execute: bool
) -> tuple[dict, dict[Location, Secret], object]:
    """The usage gate, the cutover gate and the version pins, read-only; revoke and status share it."""
    provider = build(credential, ctx)
    now = ctx.now()
    soak = credential.soak
    propagated_at = datetime.fromisoformat(pending["propagated_at"])
    since = now - soak if now - propagated_at >= soak else propagated_at
    deleting_disabled_key = (
        credential.module in reversible_retirement()
        and provider.revoke_phase(pending["old"])[0] != "deactivate"
    )
    if credential.module in reversible_retirement():
        if deleting_disabled_key:
            if credential.delete_after is not None:
                soak += credential.delete_after
            since = provider.delete_usage_since(pending)
        provider.usage_since = since
    reading = provider.usage(pending["old"], since)
    if delete_on_usage_alone(provider, pending):
        consumers = []
        cutover_decision = GateDecision(
            True, "not read: a disabled key cannot authenticate"
        )
    else:
        consumers = cutover.evaluate(
            credential,
            ctx.store,
            ctx.signals,
            propagated_at,
            rotated_set(credential, pending),
            {
                Location.parse(loc): cutover.parse_time(at)
                for loc, at in pending.get("location_rotated_at", {}).items()
            },
            drain_cutoff=max(propagated_at, cutover.parse_time(pending["ts"])),
            first_synced=state.first_synced(pending),
        )
        cutover_decision = cutover.gate(consumers, now - propagated_at >= soak)
    copies = provider.live_copies(pending, consumers)
    usage_decision = usage_gate(
        reading,
        propagated_at,
        now,
        soak,
        credential.consumers_complete,
        copies,
        bool(consumers) and cutover_decision.allowed and not deleting_disabled_key,
    )
    allowed = usage_decision.allowed and cutover_decision.allowed
    report = {
        "credential": credential.id,
        "module": credential.module,
        "mode": "execute" if execute else "dry-run",
        "action": "revoke" if execute and allowed else "revoke-check",
        "propagation_ts": pending["ts"],
        "old": pending["old"],
        "usage": reading.signal.value,
        "usage_evidence": reading.evidence,
        "cutover": [status.line() for status in consumers],
        "soak_remaining": str(max(soak - (now - propagated_at), timedelta(0))),
        "gate": {
            "allowed": allowed,
            "reason": f"usage: {usage_decision.reason}; cutover: {cutover_decision.reason}",
            "soak_wait": now - propagated_at < soak
            and all(
                status.status is not cutover.Cutover.UNKNOWN
                or status.soak_covered
                or status.signal_retry
                for status in consumers
            ),
        },
    }
    if usage_decision.allowed and reading.signal is Usage.IN_USE:
        report["non_standard_reader"] = reading.evidence
    if usage_decision.held_by_use:
        report["gate"]["usage_held"] = {
            "since": (propagated_at + soak).isoformat(),
            "evidence": reading.evidence,
        }
    prior_values: dict[Location, Secret] = {}
    pins = []
    retirement_allowed = False
    try:
        prior_values, pins = pinned_values(ctx, credential, pending)
        if provider.revoke_needs_old_value and not prior_values:
            raise RotationError(f"{credential.id}: the journaled propagate pins no old value to revoke")
        provider.require_one_value(prior_values)
        retirement = provider.revoke_gate(pending["old"], prior_values)
        retirement_allowed = retirement.allowed
        report["gate"]["allowed"] &= retirement.allowed
        report["gate"]["soak_wait"] &= retirement.allowed
        report["gate"]["reason"] += f"; retirement: {retirement.reason}"
    except RotationError as error:
        report.update(
            action="revoke-check", gate={"allowed": False, "reason": str(error)}
        )
    if not report["gate"]["allowed"]:
        report["action"] = "revoke-check"
    report["pinned"] = pins
    if not allowed and retirement_allowed:
        if now - propagated_at < soak:
            report["waiting"] = {
                "condition": "soak",
                "earliest": (propagated_at + soak).isoformat(),
            }
        elif (usage_decision.allowed or reading.since > now - soak) and (
            cutover_decision.allowed or cutover_decision.waiting
        ):
            report["waiting"] = {
                "condition": "cutover" if usage_decision.allowed else "usage",
                "earliest": None,
            }
    if execute and report["gate"]["allowed"] and "non_standard_reader" in report:
        unconfirmed = sorted(
            status.consumer
            for status in consumers
            if status.pickup == "restart" and status.soak_covered
        )
        suspects = (
            f"; first suspects, restart consumers with no proof they restarted: {', '.join(unconfirmed)}"
            if unconfirmed
            else ""
        )
        ctx.non_standard_readers.add(
            f"{credential.id}: {'; '.join(reading.evidence) or 'no evidence'}{suspects}"
        )
    return report, prior_values, provider


def awaiting_revoke(credential: Credential) -> dict:
    pending = state.pending_propagation(credential.id)
    if pending is None:
        raise RotationError(
            f"{credential.id}: no executed propagate awaiting revoke in {state.state_path()} or {state.journal_target()}"
        )
    if pending.get("incomplete"):
        raise RotationError(incomplete_message(credential, pending))
    return pending


def revoke(
    credential: Credential,
    ctx: Context,
    execute: bool,
    pending: dict | None = None,
    halt=None,
) -> dict:
    pending = pending if pending is not None else awaiting_revoke(credential)
    if execute:
        for target in pickup.targets(credential):
            if target["kind"] == "modal-redeploy":
                pickup.status(
                    target,
                    cutover.parse_time(pending["propagated_at"]),
                    ctx.store,
                    ctx.signals,
                    record=True,
                )
    report, prior_values, provider = evaluate_revoke(credential, ctx, pending, execute)
    if execute and report["gate"]["allowed"]:
        if halt is not None and (reason := halt()):
            raise RevokeHalted(f"not revoked, {STOPPED_FIRST}: {reason}")
        try:
            report["revoked"] = provider.revoke(pending["old"], prior_values)
            if any(credential.module in kind.revoke_cleanup for kind in pickup.consumers().values()):
                report["cleanup_targets"] = [
                    target
                    for target in pickup.targets(credential)
                    if credential.module in pickup.consumers()[target["kind"]].revoke_cleanup
                ]
        except RotationError as error:
            try:
                state.append(
                    {**report, "action": "revoke-incomplete", "error": str(error)}
                )
            except Exception as journal_error:
                error.add_note(
                    f"journaling revoke-incomplete failed ({describe(journal_error)})"
                )
            raise
    state.append(report)
    return report


def perform_pickups(credential: Credential, ctx: Context, execute: bool) -> dict:
    pending = awaiting_revoke(credential)
    targets = pickup.targets(credential)
    if not targets:
        raise RotationError(f"{credential.id}: no deployment pickups configured")
    if execute:
        pickup.perform(
            ctx, credential, since=cutover.parse_time(pending["propagated_at"])
        )
    return {
        "credential": credential.id,
        "action": "pickup",
        "mode": "execute" if execute else "dry-run",
        "pickups": targets,
    }


def status(credential: Credential, ctx: Context) -> dict:
    """What `--revoke --execute` would decide now, journaling nothing."""
    pending = awaiting_revoke(credential)
    report, _, _ = evaluate_revoke(credential, ctx, pending, execute=False)
    report.update(
        action="status",
        propagated_at=pending["propagated_at"],
        revoke_allowed=report["gate"]["allowed"],
    )
    return report


def import_rotation(
    credential: Credential,
    ctx: Context,
    old_version: int,
    rotated_at: datetime,
    old_authorization_id: str | None = None,
    env_rotated_at: dict[str, datetime] | None = None,
    supersede_import: str | None = None,
    *,
    execute: bool,
) -> dict:
    """Record a rotation done before freshkey managed the credential, pinned by version number; no value is read or stored, and
    without `execute` nothing is journaled. A location's claimed time may not precede the store's own time for the
    first version after `old_version`; where the store keeps no version times, its soak starts at the import."""
    if execute:
        credential.require_activation()
    if rotated_at.tzinfo is None or rotated_at > ctx.now():
        raise RotationError("--rotated-at must be a past timestamp with a timezone")
    pending = state.pending_propagation(credential.id)
    if supersede_import is not None:
        if (
            pending is None
            or not pending.get("imported")
            or pending.get("incomplete")
            or pending.get("id") != supersede_import
        ):
            raise RotationError(
                "--supersede-import must name the pending completed import's id"
            )
    else:
        pending_blocker(credential)
    provider = build(credential, ctx)
    current, references = read_current(ctx, credential, provider.imported_keys())
    unversioned = sorted(str(loc) for loc in current if not versioned(ctx, loc))
    if unversioned:
        raise RotationError(
            f"{', '.join(unversioned)} keep no versions; a rotation done before freshkey imports by version number"
        )
    env_rotated_at = env_rotated_at or {}
    unknown = env_rotated_at.keys() - {loc.env for loc in current}
    if unknown:
        raise RotationError(
            f"--env-rotated-at names environments with no literal location: {sorted(unknown)}"
        )
    for at in env_rotated_at.values():
        if at.tzinfo is None or at > ctx.now():
            raise RotationError(
                "--env-rotated-at must be a past timestamp with a timezone"
            )
    location_times = {
        str(loc): env_rotated_at.get(loc.env, rotated_at) for loc in current
    }
    prior, untimed = {}, []
    for location, record in sorted(current.items()):
        if record.version <= old_version:
            raise RotationError(
                f"{location}: current version {record.version} is not after {old_version}; nothing was rotated there"
            )
        old_fp = ctx.store.get_version(location, old_version).value.fp
        versions = ctx.store.list_versions(record.secret_id)
        written = next(
            (
                v
                for v in sorted(versions, key=lambda v: v.version)
                if v.version > old_version and ctx.store.get_version(location, v.version).value.fp != old_fp
            ),
            None,
        )
        if written is None or written.created_at is None:
            untimed.append(str(location))
            location_times[str(location)] = ctx.now()
        elif location_times[str(location)] < written.created_at:
            raise RotationError(
                f"{location}: the claimed rotation time {location_times[str(location)].isoformat()} is before the "
                f"store wrote version {written.version} at {written.created_at.isoformat()}"
            )
        matches = [v for v in versions if v.version == old_version]
        if len(matches) != 1:
            raise RotationError(
                f"{location}: version {old_version} not found exactly once"
            )
        prior[str(location)] = asdict(
            PriorVersion(
                str(location),
                record.secret_id,
                old_version,
                matches[0].version_id,
                None,
            )
        )
    old = provider.imported_handle(old_authorization_id)
    report = {
        "credential": credential.id,
        "module": credential.module,
        "mode": "execute" if execute else "dry-run",
        "action": "propagate",
        "imported": True,
        "old": old,
        "prior": prior,
        "references": references,
        "propagated_at": max(location_times.values()).isoformat(),
        "location_rotated_at": {
            loc: at.isoformat() for loc, at in location_times.items()
        },
    }
    if untimed:
        report["note"] = (
            f"{', '.join(untimed)}: the store gives no time for the rotated version, so the soak starts at this import"
        )
    if supersede_import is not None:
        report["supersedes_import"] = supersede_import
    if execute:
        state.append(report)
    return report
