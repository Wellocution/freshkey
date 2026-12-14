# SPDX-License-Identifier: FSL-1.1-ALv2
"""The rotation window, run on the installation's schedule: every enrolled, unheld daily or weekly entry (`cadence` 1d or 7d) a module can run
headless, in two lanes from the window's start. A unit rotates at most once a rotation day (`rotation_due`), so the second
window recovers, revokes and finishes what the first left. Prod and the non-prod lane (dev then staging) run side by side and neither
waits for the other (`run_lanes`); a dev or staging unit touching a deploy or manual Secret Sync of a prod unit runs
after the prod lane instead (`Window.nonprod_beside_prod`), unless only pickups that take turns per resource share
it (`pickup.Admission`). Every pickup, in any lane, runs beside the others as far as the host's memory allows
(`pickup.Admission`). It writes and waits for pickups, never for a soak: the
hourly retirement pass (an installation's hourly job calling `revoke_pending`) revokes what a window rotated and runs a dual_key clear or trim,
each once its soak is over and its gates pass; a clear or trim whose pickups do not fit an hourly pass
(`step_time.fits_hourly`) runs in the next window instead. Each lane still revokes, at its start, what earlier windows propagated
once the gates pass, so a due rotation is not blocked. A plain prod unit mints as soon as its own retirement ended, beside
the others (`Recovery`), and is written once no running retirement shares a deploy or Secret Sync with it. Disabled GCP
keys may await deletion while a new key is minted, and a module with no key quota (`Provider.quota_free`) mints beside a
generation whose revoke is not yet allowed; AWS frees its second slot after a short disabled soak before minting. A
dual_key entry stages, waits for pickup and swaps; a clear or trim whose soak is already over at the window's start runs
in the window too.
Plain units mint at once (up to `retire_workers()`) and write in one request; their pickups run together, and in prod
before the dual-key lanes, so those never starve them. dual_key units of one env whose pickups can be shared write
each step in turn and then run that step's pickups once for all of them (`settle`); prod groups touching none of the
same deploys or manual Secret Syncs (`lanes`) write and check side by side, so one group's pickups never wait for
another's. A prod unit's recovery of an unconfirmed step runs its pickups with its lane's next wave (`RecoveryDue`), and the
manual deploys (`cutover.deploy_destinations()`) a wave owes run beside its pickups (`Window.wave_pickups`). A prod unit whose step comes due later in the window (a keep-1 stage the previous value's lifetime holds
back, a pickup still PENDING) runs again then (`run_requeued`). Dev and staging units run a second time after their
deferred pickups (`finish_nonprod`), so a stage and its swap land in one window.
A pre-write failure or a refused provider gate skips that credential, and so does a reach map (runner mode) that cannot
vouch for the step before it writes or revokes: that unit is blocked, nothing is written and the window goes on. Units
written together share one fresh reach check right before their write (`reach_blocked_each`).
A dual-key swap, clear or trim whose consumers only read PENDING before its write (not yet picked up, or a signal read
failed transiently; nothing failed) reads once, writes nothing and leaves its unit waiting for a later pass, up to
PICKUP_WAIT_LIMIT after the unit's last step; the window goes on. After a prod stage the pickup check waits only for
the soak remainder: a consumer still PENDING leaves the unit waiting and requeued (`recheck_later`), never stopped, and
the swap gate reads the same signal again before the swap writes. After a prod swap, clear or trim the pickup check
reads once: the step after it runs in a later pass, whose recovery checks again before that step. A draining cleanup
never keeps the window open for another stage; the next eligible pass checks again
(`Window._next_step_later`). A later pass's recovery of a step whose pickup still reads only PENDING after its
wait leaves the unit waiting the same way. A pickup still PENDING PICKUP_WAIT_LIMIT after its step stops that unit
(`swap_left`).
A failed deploy, pickup or prod health check after a write stops only the units it serves, and the lanes carry on: a plain
unit this window wrote goes back to its pinned previous value and its deploys rerun, once (`Window.roll_back`); a dual-key
swap goes back by a second swap (`Window.roll_back_steps`). A unit whose old value may not authenticate stays forward, both
values live (`runner.rollback_values`). The window stops, ending new work in both lanes (`stop_every_lane`) and setting the
kill switch at once, whatever the non-prod lane is still waiting on (`Window.halt`), on a half-written write, on prod health
still failing after a rollback, on prod health failing after a revoke, which has no rollback, and on an `overlap` swap
whose pickups fail again, in its window's retry or a later pass's recovery (`recovery_stops_window`). Every wait, poll and
pickup ends by the stop `stop_margin_minutes` short of `budget_minutes` and a plain unit's rotation starts only `unit_reserve()`
before it; the deadline ends the window without the switch. A dev or staging unit never stops or waits for prod
(`nonprod`). Nor do the staging destinations of a prod unit: its health and a dual-key step's pickup check cover prod
only, and its non-prod deploys and pickups run at the end of the window (`finish_nonprod`): the pickups are awaited,
the owed deploys triggered and not awaited. The revoke gate
and every step removing a previous value still read all consumers, so the old value stays live until they land; a
dual-key step only they hold back is left for a later pass (`StepResult.foreign`)."""

import datetime as dt
import re
import threading
import time
from collections.abc import Callable, Generator, Iterator
from concurrent import futures
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from typing import TypeVar
from datetime import datetime

import httpx

from . import (
    cutover,
    dual_key,
    installation,
    pickup,
    runner,
    shared_reads,
    state,
    step_time,
)
from .ambient import describe, foreign, print_frames, progress, runner_mode
from .cadence import rotation_date, window_cadences
from .events import RotationEvent
from .interfaces import KillSwitch
from .model import Location
from .providers import (
    build,
    keeps_old_value,
    module_class,
    overlapping_retirements,
    quota_free,
)
from .providers.base import Context
from .reach_map import ReachMap, ReachMapStale, rerender
from .registry import DUAL_KEY, Credential, Registry
from .secret import (
    STOPPED_FIRST,
    BrokenImage,
    BudgetStop,
    RevokeDeferred,
    RevokeHalted,
    RotationError,
    WrittenError,
)

POLL_S = 10
# Planning and waits reuse a reading younger than this; each store write and provider revoke reads afresh.
KILL_SWITCH_READ_S = 30
CLOUD_RUN_MARGIN_S = 300
REASON_CHARS = 300
AWAITING_DELETE = "awaiting delete"
REFUSED_DELETE = "delete refused"
REVOKED, GATE_REFUSED, ENDED = "revoked", "gate refused", "ended"


def env_order() -> tuple[str, ...]:
    """The configured environments in rollout order: `prod_environment` last, wherever the config lists it."""
    prod = installation.prod_environment()
    return (*(env for env in installation.settings()["environments"] if env != prod), prod)


def risk_order() -> tuple[str, ...]:
    return tuple(installation.settings()["window"]["risk_order"])


def kill_switch() -> KillSwitch:
    return installation.kill_switch()


def _window_minutes(name: str) -> dt.timedelta:
    return dt.timedelta(minutes=installation.settings()["window"][name])


def window_budget() -> dt.timedelta:
    return _window_minutes("budget_minutes")


def window_stop_margin() -> dt.timedelta:
    return _window_minutes("stop_margin_minutes")


def unit_reserve() -> dt.timedelta:
    """A plain unit starts only this long before the stop, leaving room to retire, mint and write."""
    return _window_minutes("unit_reserve_minutes")


def retire_workers() -> int:
    """How many units mint, retire or start their checks at once, and prod's manual deploys at once: a bound on vendor
    and host API calls. A recovery retirement holds its place through its own pickups; those, like every pickup,
    are admitted by memory (`pickup.Admission`)."""
    return installation.settings()["window"]["retire_workers"]


T = TypeVar("T")
# Some PENDING reads (a receipt or source mismatch) never clear on their own: past this, a waiting step stops.
PICKUP_WAIT_LIMIT = dt.timedelta(days=2)
BUDGET_EXHAUSTED = "dual-key window budget exhausted; resume pending rotation"
PAUSE_FAILED = "kill switch NOT set, rotation is not paused; set it by hand"
# Why the prod lane stopped: every lane's kill-switch read returns it, ahead of the real switch `run` sets at the end.
_prod_stop: str | None = None
# Whether this window's prod stop has reached the real switch: recovery retirements reach it before the lane ends.
_prod_paused = False
_switch_read: tuple[float, bool] | None = None


def read_kill_switch() -> bool:
    """Paused unless the switch reads clear; an unreadable switch stops the window rather than run unguarded. A
    reading under KILL_SWITCH_READ_S old is reused; a failed read is never kept."""
    global _switch_read
    if _switch_read and time.monotonic() - _switch_read[0] < KILL_SWITCH_READ_S:
        return _switch_read[1]
    started = time.monotonic()
    paused = kill_switch().paused()
    _switch_read = (started, paused)
    return paused


class PickupPending(RotationError):
    """The pickup check found consumers still PENDING after its wait, and nothing failed."""



class NextStepLater(RotationError):
    """A prod pickup check was read once, not waited on, and found consumers still PENDING: the step after it runs
    in a later pass anyway, whose recovery checks again (`Window._next_step_later`)."""


def stop_every_lane(why: str) -> None:
    global _prod_stop
    _prod_stop = _prod_stop or why


def kill_switch_stop(fresh: bool = False) -> str | None:
    """Why the window must stop, or None. `fresh` skips the KILL_SWITCH_READ_S reuse; every store write and
    provider revoke passes it, so a set switch stops the next mutation at once."""
    global _switch_read
    if _prod_stop is not None:
        return _prod_stop
    if fresh:
        _switch_read = None
    try:
        if read_kill_switch():
            return f"kill switch {kill_switch().name} is set"
    except Exception as error:
        return describe(error)
    return None


def set_kill_switch() -> None:
    """A write that fails or hangs past its timeout raises RotationError, so every caller reports the unset switch."""
    global _switch_read
    try:
        kill_switch().pause()
    except Exception as error:
        raise RotationError(f"{PAUSE_FAILED}: {describe(error)}") from error
    _switch_read = (time.monotonic(), True)


def load_config() -> dict:
    return dict(installation.settings()["deploy_checks"])


@dataclass
class Unit:
    credential: Credential
    env: str
    location: Location | None = None

    @property
    def label(self) -> str:
        return str(self.location) if self.location else self.credential.id

    def sort_key(self) -> tuple:
        order = risk_order()
        risk = self.credential.risk if self.credential.risk in order else "unknown"
        return (
            env_order().index(self.env),
            order.index(risk) if risk in order else len(order),
            self.credential.id,
            self.label,
        )


def nonprod(unit: Unit) -> bool:
    """Dev and staging never make prod wait: they run in their own lane, the pickups and deploys
    they owe run at its end (`finish_nonprod`), their revokes fall to a later pass, and their failures are notes, not
    stops."""
    return unit.env != installation.prod_environment()


@dataclass
class Outcome:
    label: str
    env: str
    status: str
    actions: list[str] = field(default_factory=list)
    reason: str = ""
    written: list[Location] = field(default_factory=list)
    stop: bool = False
    stale_map: bool = False
    # A stop sets the kill switch unless it came at the window's deadline or the switch was already set.
    pause: bool = True
    # A prod dual-key step that comes due later in this window (`run_requeued`).
    retry_at: datetime | None = None
    # The actions of generations this retirement revoked: they leave the pending list, so a re-read never repeats them.
    revoked_actions: list[str] = field(default_factory=list)
    # Some generation's revoke was blocked or waiting, whatever the generations after it did.
    revoke_held: bool = False
    # The step a waiting unit takes next, and when it comes due.
    comes_due: tuple[str, datetime] | None = None
    # The gate reason refusing a disabled key's delete once its soak is over: stuck, unlike a delete not yet due.
    refused_delete: str = ""
    # Refused only because the soak is not over: no consumer is stuck and the retirement step passes.
    soak_wait: bool = False
    # The revoke is refused because the old value was used after its soak: when that began and the usage evidence.
    usage_held: dict | None = None

    @property
    def shown(self) -> str:
        """The status a person reads: a unit the window's deadline cut is not a stop, the next window resumes it."""
        return CUT_AT_DEADLINE if self.reason.startswith(AT_DEADLINE) else self.status

    def line(self) -> str:
        text = f"{self.shown} {self.label}"
        if self.actions:
            text += f": {', '.join(self.actions)}"
        if self.reason:
            text += f" ({self.reason[:REASON_CHARS]})"
        return text


def plan_units(registry: Registry) -> tuple[list[Unit], list[Outcome]]:
    units, skipped = [], []
    for credential in registry.credentials:
        if credential.cadence_days not in window_cadences():
            continue
        if not credential.in_window:
            skipped.append(Outcome(credential.id, "-", "held", reason=str(credential.hold)))
            continue
        if not credential.window_enrolled:
            reason = (
                "rotated by its store's own rotation"
                if credential.store_native
                else "awaiting enrollment acceptance"
            )
            skipped.append(Outcome(credential.id, "-", "skipped", reason=reason))
            continue
        try:
            credential.require_valid()
            if credential.module == DUAL_KEY:
                units += [
                    Unit(credential, loc.env, loc)
                    for loc in dual_key.current_locations(credential)
                ]
            elif module_class(credential).needs_operator:
                skipped.append(
                    Outcome(
                        credential.id,
                        "-",
                        "skipped",
                        reason=f"{credential.module} needs an operator",
                    )
                )
            else:
                envs = {loc.env for loc in credential.locations}
                units.append(Unit(credential, max(envs, key=env_order().index)))
        except (RotationError, KeyError, ValueError) as error:
            skipped.append(Outcome(credential.id, "-", "skipped", reason=str(error)))
    return sorted(units, key=Unit.sort_key), skipped


def rotation_due(credential: Credential, today: dt.date) -> bool:
    """Due from the later of the registry's last_rotated and the journal's last propagate, since the runner commits
    nothing. A rolled-back propagate still spends its day, so a unit rotates at most once a rotation day, then counts
    for nothing, so a weekly unit does not wait a week on a value that never changed."""
    stamps = [
        day for day, rolled_back in propagate_days(credential) if not rolled_back or day >= today
    ]
    last = max([d for d in (credential.last_rotated, *stamps) if d], default=None)
    return last is None or last + dt.timedelta(days=credential.cadence_days) <= today


def propagate_days(credential: Credential) -> list[tuple[dt.date, bool]]:
    """Each executed propagate's rotation day, and whether it was rolled back."""
    rolled_back = state.rolled_back()
    return [
        (
            rotation_date(datetime.fromisoformat(record["propagated_at"])),
            record["ts"] in rolled_back,
        )
        for record in state.read_all()
        if record.get("credential") == credential.id
        and record.get("mode") == "execute"
        and record.get("action") == "propagate"
    ]


def last_rotation(unit: Unit) -> dt.date | None:
    """The last rotation that stuck: a dual-key unit's last stage, else the later of the registry's last_rotated
    and the last propagate not rolled back."""
    if unit.location is not None:
        return dual_key.last_stage(unit.credential, unit.location)
    days = [day for day, rolled_back in propagate_days(unit.credential) if not rolled_back]
    return max([d for d in (unit.credential.last_rotated, *days) if d], default=None)


def overdue(units: list[Unit], today: dt.date) -> list[tuple[str, dt.date, int]]:
    """Units whose last rotation is more than a day older than their cadence: (label, last rotation, cadence)."""
    late = []
    for unit in units:
        last = last_rotation(unit)
        cadence = unit.credential.cadence_days
        if last is not None and (today - last).days > cadence + 1:
            late.append((unit.label, last, cadence))
    return late


def reach_blocked(
    ctx: Context,
    unit: Unit,
    outcome: Outcome,
    locations: Callable[[], set[Location]],
    infisical_write: bool,
    plain_write: bool = False,
) -> bool:
    """Block only this unit, before anything is written, when the reach map cannot vouch for the step; the window
    goes on and the kill switch is left alone, since nothing changed yet. Outside runner mode reach is read live.
    A `plain_write` whose old value stays valid until revoke is not blocked by a sync reading an unrecorded folder."""
    if not runner_mode():
        return False
    try:
        detail = cutover.reach_stale_before(
            ctx.store,
            unit.credential.id,
            locations(),
            infisical_write,
            ctx.reach_outside,
            plain_write and keeps_old_value(unit.credential),
        )
    except Exception as error:
        outcome.status = "blocked"
        outcome.reason = f"reach map unreadable before write ({describe(error)})"
        return True
    if detail is None:
        return False
    mark_stale(outcome, detail)
    return True


def reach_blocked_each(
    ctx: Context,
    checks: list[tuple[Unit, Outcome, set[Location]]],
    plain_write: bool = False,
) -> list[bool]:
    """`reach_blocked` for units about to write together: one fresh read of the map's folders, judged per unit."""
    if not runner_mode():
        return [False] * len(checks)
    try:
        details = cutover.reach_stale_before_write(
            ctx.store,
            [(unit.credential.id, locations) for unit, _, locations in checks],
            ctx.reach_outside,
            {
                unit.credential.id
                for unit, _, _ in checks
                if plain_write and keeps_old_value(unit.credential)
            },
        )
    except Exception as error:
        for _, outcome, _ in checks:
            outcome.status = "blocked"
            outcome.reason = f"reach map unreadable before write ({describe(error)})"
        return [True] * len(checks)
    for (_, outcome, _), detail in zip(checks, details):
        if detail is not None:
            mark_stale(outcome, detail)
    return [detail is not None for detail in details]


def mark_stale(outcome: Outcome, detail: str) -> None:
    outcome.status, outcome.stale_map = "blocked", True
    outcome.reason = f"reach map stale before write ({detail}); re-render"


def unit_stop(outcome: Outcome, why: str) -> None:
    """This unit ends here and the lanes carry on."""
    outcome.status, outcome.stop, outcome.reason = "stopped", False, why


def recovered(outcome: Outcome) -> None:
    """A step whose retried deploys and pickups passed went through; its first failure stays as a note."""
    outcome.actions.append("redeployed")
    outcome.status, outcome.reason = "done", f"first deploys or pickups failed, the retry passed: {outcome.reason}"


def stopped_after_write(
    unit: Unit,
    actions: list[str],
    head: str,
    written: list[Location],
    error: Exception,
    after_step,
    *,
    stop: bool,
) -> Outcome:
    """A failure once the store took new values: the written locations still get their deploys and the prod health
    check. `stop` stops the window where nothing but an operator can say which value is live: a half-written propagate,
    and any dual-key step, whose failed read-back is not journaled.
    """
    if written:
        after_step(unit, set(written), wrote=True)
    return Outcome(
        unit.label,
        unit.env,
        "stopped",
        actions,
        f"{head} (written: {', '.join(map(str, written)) or 'none read back'}): {describe(error)}",
        written,
        stop=stop,
    )


NON_STANDARD_READER = "non-standard reader of an old credential"
NOT_PICKED_UP = "not yet picked up"
READ_ONCE = "cutover read once"


def non_standard_reader_note(ctx: Context) -> str | None:
    if not ctx.non_standard_readers:
        return None
    return (
        f"{NON_STANDARD_READER}, revoke allowed despite it by design; flag it: "
        f"{'; '.join(sorted(ctx.non_standard_readers))}"
    )


def revoke_pending(
    ctx: Context,
    unit: Unit,
    pending: dict,
    execute: bool,
    after_step,
) -> tuple[str, Outcome]:
    """Apply the revoke gates to one propagation; distinguish final retirement from a deferred delete."""
    credential = unit.credential
    outcome = Outcome(unit.label, unit.env, "done")
    unstamped_key = None
    try:
        if pending.get("rolled_back_at"):
            return finish_rollback(ctx, unit, pending, execute, outcome)
        provider = build(credential, ctx)
        phase, phase_reason = provider.revoke_phase(pending["old"])
        if phase == "wait":
            key_field = getattr(provider, "key_field", None)
            if (
                execute
                and key_field
                and provider.disabled_at(pending["old"][key_field]) is None
            ):
                unstamped_key = pending["old"][key_field]
            else:
                outcome.status = "waiting" if execute else "blocked"
                outcome.actions.append("revoke")
                outcome.reason = phase_reason
                if overlapping_retirements(credential):
                    outcome.actions = ["awaiting delete"]
                    return AWAITING_DELETE, outcome
                return ENDED, outcome
        report = runner.revoke(
            credential, ctx, execute, pending, halt=lambda: kill_switch_stop(fresh=True)
        )
        phase, phase_reason = (
            build(credential, ctx).revoke_phase(pending["old"])
            if not execute and report["gate"]["allowed"]
            else ("complete", "")
        )
    except RevokeHalted as halted:
        return ENDED, Outcome(unit.label, unit.env, "waiting", ["revoke"], str(halted))
    except RevokeDeferred as deferred:
        detail = str(deferred) + "".join(
            f"; {note}" for note in getattr(deferred, "__notes__", [])
        )
        outcome.actions.append("deactivated")
        outcome.reason = detail
        if after_step(unit, set(credential.locations), wrote=False):
            outcome.status, outcome.stop = "stopped", True
            outcome.reason = (
                f"prod health check failed after the deactivation; {detail}"
            )
            return ENDED, outcome
        if not getattr(deferred, "__notes__", []):
            if overlapping_retirements(credential):
                return AWAITING_DELETE, outcome
        if getattr(deferred, "__notes__", []):
            outcome.status = "error"
        return ENDED, outcome
    except Exception as error:
        # A manually disabled key is stamped by the gated revoke before it starts its full soak.
        if (
            unstamped_key is not None
            and isinstance(error, RotationError)
            and not getattr(error, "__notes__", [])
            and provider.disabled_at(unstamped_key) is not None
        ):
            outcome.status, outcome.reason = "waiting", str(error)
            if overlapping_retirements(credential):
                outcome.actions = ["awaiting delete"]
                return AWAITING_DELETE, outcome
            outcome.actions = ["revoke"]
            return ENDED, outcome
        return ENDED, Outcome(
            unit.label,
            unit.env,
            "error",
            ["revoke"],
            describe(error),
        )
    if not report["gate"]["allowed"]:
        if overlapping_retirements(credential) and provider.retirement_started(
            pending["old"]
        ):
            # The disabled key keeps its slot until a later pass's delete gate passes; the next key mints beside it.
            return REFUSED_DELETE, Outcome(
                unit.label,
                unit.env,
                "waiting",
                ["awaiting delete"],
                report["gate"]["reason"],
                refused_delete=report["gate"]["reason"],
            )
        return GATE_REFUSED, Outcome(
            unit.label,
            unit.env,
            "blocked",
            ["revoke"],
            report["gate"]["reason"],
            soak_wait=report["gate"].get("soak_wait", False),
            usage_held=report["gate"].get("usage_held"),
        )
    if phase == "deactivate":
        outcome.actions.append("would deactivate")
        return ENDED, outcome
    if phase == "wait":
        return ENDED, Outcome(unit.label, unit.env, "blocked", ["revoke"], phase_reason)
    outcome.actions.append("revoked" if execute else "would revoke")
    if execute and after_step(unit, set(credential.locations), wrote=False):
        outcome.status, outcome.stop = "stopped", True
        outcome.reason = "prod health check failed after the revoke"
        return ENDED, outcome
    return REVOKED, outcome


def finish_rollback(
    ctx: Context, unit: Unit, pending: dict, execute: bool, outcome: Outcome
) -> tuple[str, Outcome]:
    """A rolled-back generation gives its new credential back, in the pass that finds every consumer cut back."""
    if not execute:
        outcome.actions.append("would give back the rolled-back credential")
        return ENDED, outcome
    decision = runner.give_back_new(unit.credential, ctx, pending)
    if not decision.allowed:
        outcome.status = "waiting"
        outcome.actions.append("give back")
        outcome.reason = f"rolled back, new credential kept: {decision.reason}"
        return ENDED, outcome
    outcome.actions.append("gave back")
    return REVOKED, outcome


MINT_HELD_BACK = "not minting another beside"


def retire_credential(
    ctx: Context,
    unit: Unit,
    execute: bool,
    today: dt.date,
    after_step,
    *,
    deadline: datetime | None = None,
    turns: "Turns | None" = None,
) -> tuple[bool, Outcome]:
    credential = unit.credential
    outcome = Outcome(unit.label, unit.env, "done")
    pending = state.pending_propagation(credential.id)
    if pending and pending.get("incomplete") and not pending.get("rolled_back_at"):
        with turns.turn() if turns else nullcontext() as held:
            if held:
                return False, Outcome(
                    unit.label,
                    unit.env,
                    "waiting",
                    ["settle"],
                    f"not settled, {STOPPED_FIRST}: {held}",
                )
            try:
                settled = runner.settle_incomplete(credential, ctx, pending, execute)
            except Exception as error:
                return False, Outcome(
                    unit.label, unit.env, "blocked", reason=describe(error)
                )
        outcome.actions.append(
            f"{'settled' if execute else 'would settle'} the unfinished propagate as {settled['action']}"
        )
        if not execute:
            return False, outcome
    pendings = state.pending_propagations(credential.id)
    if pendings and reach_blocked(
        ctx,
        unit,
        outcome,
        lambda: set().union(*(runner.rotated_set(credential, p) for p in pendings)),
        infisical_write=False,
    ):
        outcome.actions.append("revoke")
        return False, outcome
    refused: list[tuple[dict, str]] = []
    for pending in pendings:
        if execute:
            try:
                if prod_pickups := recovery_pickups(ctx, unit, pending):
                    progress(f"{unit.label}: recovery pickups")
                    pickup.perform(
                        ctx,
                        prod_pickups,
                        since=cutover.parse_time(pending["propagated_at"]),
                        deadline=deadline,
                    )
            except BudgetStop as error:
                stopped = Outcome(unit.label, unit.env, "stopped", outcome.actions)
                at_deadline(stopped, error)
                if turns:
                    turns.halt(f"{unit.label}: {stopped.reason}")
                return False, stopped
            except Exception as error:
                reason = f"pickup recovery failed: {describe(error)}"
                return False, Outcome(unit.label, unit.env, "stopped", reason=reason)
        with (
            turns.turn()
            if turns
            else nullcontext(kill_switch_stop(fresh=True) if execute else None)
        ) as held:
            if held:
                return False, Outcome(
                    unit.label,
                    unit.env,
                    "waiting",
                    outcome.actions + ["revoke"],
                    f"not revoked, {STOPPED_FIRST}: {held}",
                )
            result, revoked = revoke_pending(ctx, unit, pending, execute, after_step)
            if turns and revoked.stop:
                turns.halt(f"{unit.label}: {revoked.reason}")
        outcome.actions += revoked.actions
        outcome.status = revoked.status
        outcome.reason, outcome.stop = revoked.reason, revoked.stop
        outcome.soak_wait = revoked.soak_wait
        outcome.usage_held = revoked.usage_held
        outcome.refused_delete = outcome.refused_delete or revoked.refused_delete
        if revoked.status in ("blocked", "waiting"):
            outcome.revoke_held = True
        if result == REFUSED_DELETE:
            refused.append((pending, revoked.reason))
            continue
        if result not in {REVOKED, AWAITING_DELETE}:
            if (
                execute
                and revoked.status != "error"
                and not revoked.stop
                and quota_free(credential)
            ):
                refused.append((pending, revoked.reason))
                continue
            return False, outcome
        if result == AWAITING_DELETE:
            continue
        outcome.revoked_actions += revoked.actions
        if not execute:
            if rotation_due(credential, today):
                outcome.actions.append("would rotate after the revoke")
            return False, outcome
    if (
        execute
        and refused
        and rotation_due(credential, today)
        and minted_beside_before(credential, [pending for pending, _ in refused])
    ):
        outcome.status = "error"
        outcome.reason = (
            f"{MINT_HELD_BACK} {len(refused)} generation(s) whose revoke gate still refuses: "
            + "; ".join(
                f"generation propagated {pending['propagated_at']}: {why}"
                for pending, why in refused
            )
        )
        return False, outcome
    return True, outcome


def recovery_pickups(ctx: Context, unit: Unit, pending: dict) -> Credential | None:
    """The prod pickups a pending generation's retirement runs before its revoke, or None: a dev or staging unit's run
    at the end of the window, and the delete of a disabled key waits on none."""
    if nonprod(unit):
        return None
    prod_pickups = pickup.prod_part(unit.credential)
    if not pickup.targets(prod_pickups) or runner.delete_on_usage_alone(
        build(unit.credential, ctx), pending
    ):
        return None
    return prod_pickups


def minted_beside_before(credential: Credential, refused: list[dict]) -> bool:
    """A refused revoke lets one rotation mint beside its generation, the latest propagated; a refused generation that
    a later propagate already minted beside would grow live credentials every day."""
    latest = max(
        record["ts"]
        for record in state.read_all()
        if record.get("credential") == credential.id
        and record.get("mode") == "execute"
        and record.get("action") == "propagate"
    )
    return any(pending["ts"] != latest for pending in refused)


class Turns:
    """The recovery pass's retirements run at once, up to `retire_workers()` doing their own work (reach check, pickups)
    at a time; revokes, each with its gate and the health check after it, take turns alone and in unit order: a
    unit's turn waits until every earlier unit has finished. Once a retirement stops the window, or the kill switch
    is set, no later turn revokes."""

    def __init__(self) -> None:
        # Reentrant: a revoke that stops the window halts the rest from inside its own turn.
        self._changed = threading.Condition(threading.RLock())
        self._halted: str | None = None
        self._finished: set[int] = set()
        self._slots = threading.Semaphore(retire_workers())
        self._mine = threading.local()

    def halt(self, why: str) -> None:
        with self._changed:
            if self._halted is None:
                self._halted = why
            self._changed.notify_all()

    def halted(self) -> str | None:
        with self._changed:
            return self._halted

    def finish(self, index: int) -> None:
        with self._changed:
            self._finished.add(index)
            self._changed.notify_all()

    def work(self, index: int, retire: Callable[[], T]) -> T:
        """Run one unit's retirement in a worker slot, marking it finished however it ends."""
        self._mine.index = index
        self._slots.acquire()
        try:
            return retire()
        finally:
            self._slots.release()
            self.finish(index)

    @contextmanager
    def turn(self) -> Iterator[str | None]:
        """Yields why this turn may not revoke, or None; the caller revokes and health-checks inside it. The slot is
        given up while waiting, so earlier units can finish their pickups."""
        index = self._mine.index
        self._slots.release()
        try:
            with self._changed:
                self._changed.wait_for(
                    lambda: (
                        self._halted is not None or self._finished >= set(range(index))
                    )
                )
                if self._halted is None and (stop := kill_switch_stop(fresh=True)):
                    self._halted = stop
                    self._changed.notify_all()
                yield self._halted
        finally:
            self._slots.acquire()


ALONE = None


def retirement_resources(
    credential: Credential, turns: bool = True
) -> set[tuple] | None:
    """What a retirement deploys (its pickups) or reads the deploy state of (its cutover); two retirements sharing
    any of these never run at once, so neither reads the other's deploy half done. Without `turns`, less what only
    pickups that take turns per resource deploy (`pickup.takes_turns`). ALONE when the entry cannot say: that
    retirement runs with no other, and its own failure is reported as it would be serially."""
    try:
        return _retirement_resources(credential, turns)
    except Exception:
        return ALONE


def _retirement_resources(credential: Credential, turns: bool) -> set[tuple]:
    found = set()
    for target in pickup.targets(credential):
        if turns or not pickup.takes_turns(target):
            found |= pickup.resources(target)
    for item in credential.consumers:
        spec = item.spec
        for app in spec.get("modal") or []:
            environment, separator, name = app.partition("/")
            found.add(
                ("modal-app", environment, name)
                if separator
                else ("modal-app", cutover.deploy_signal("modal_environment"), app)
            )
        for target in spec.get("cloud_run") or []:
            target = target if isinstance(target, dict) else {"service": target}
            found.add(
                (
                    "cloud-run-revision",
                    target.get("project", cutover.deploy_signal("gcp_project")),
                    target.get("region", cutover.deploy_signal("gcp_region")),
                    target["service"],
                )
            )
    return found


def retire_recovered(
    ctx: Context,
    window: "Window",
    units: list[Unit],
    today: dt.date,
    retirements: dict[str, tuple[bool, Outcome]],
    turns: Turns | None = None,
    settled: Callable[[Unit], None] = lambda unit: None,
) -> tuple[str | None, bool]:
    """A lane's recovery retirements, up to `retire_workers()` at once and in unit order among those sharing a
    resource, their deploy-state reads shared (`shared_reads`); revokes take turns (`Turns`). A stop or the kill
    switch starts nothing more. `settled` hears of each unit as it ends. Returns (stopped, pause) like the main loop."""
    turns = turns or Turns()
    queue = [
        (index, unit, retirement_resources(unit.credential))
        for index, unit in enumerate(units)
    ]
    running: dict = {}
    stopped, pause = None, False
    window.step_start = ctx.now()
    # A thread per unit: a unit waiting for its turn gives up its slot (`Turns.work`) but keeps its thread.
    workers = max(len(units), 1)
    with shared_reads.round_(), futures.ThreadPoolExecutor(workers) as pool:
        while queue or running:
            alone = any(held is ALONE for _, _, held in running.values())
            busy = set().union(
                *(held for _, _, held in running.values() if held is not ALONE)
            )
            for item in list(queue):
                if stopped or turns.halted():
                    for index, _, _ in queue:
                        turns.finish(index)
                    queue.clear()
                    break
                index, unit, held = item
                if alone:
                    break
                if held is ALONE and running:
                    break
                if held is not ALONE and held & busy:
                    # A later unit never overtakes an earlier one it shares a resource with.
                    busy |= held
                    continue
                if stopped := kill_switch_stop():
                    turns.halt(stopped)
                    break
                queue.remove(item)
                alone = held is ALONE
                busy |= held or set()
                future = pool.submit(
                    turns.work,
                    index,
                    partial(
                        retire_credential,
                        ctx,
                        unit,
                        True,
                        today,
                        window.after_step,
                        deadline=window.stop_at,
                        turns=turns,
                    ),
                )
                running[future] = (index, unit, held)
            if not running:
                break
            done, _ = futures.wait(running, return_when=futures.FIRST_COMPLETED)
            for future in done:
                _, unit, _ = running.pop(future)
                try:
                    retirement = future.result()
                except BaseException as error:
                    turns.halt(f"{unit.label}: {describe(error)}")
                    raise
                retirements[unit.label] = retirement
                if retirement[1].stop:
                    turns.halt(f"{unit.label}: {retirement[1].reason}")
                    if stopped is None:
                        stopped, pause = stop_of(window, retirement[1])
                        if pause and not nonprod(unit):
                            stop_every_lane(stopped)
                            pause_prod(stopped)
                settled(unit)
    # A kill switch first read in a worker's turn stops the window here too, without pausing it.
    return stopped or turns.halted(), pause


def prepare_credential(
    ctx: Context,
    unit: Unit,
    execute: bool,
    today: dt.date,
    after_step,
    *,
    retirement: tuple[bool, Outcome] | None = None,
    deadline: datetime | None = None,
) -> tuple[Outcome, "runner.Prepared | None"]:
    """A plain unit's retirement and, when due, its mint: the outcome so far and the rotation ready to write, or no
    rotation when it is finished (dry run included), blocked or failed before anything was written."""
    ready, outcome = (
        retirement
        if retirement is not None
        else retire_credential(ctx, unit, execute, today, after_step, deadline=deadline)
    )
    if not ready:
        return outcome, None
    credential = unit.credential
    if not rotation_due(credential, today):
        if not outcome.actions:
            outcome.status = "not-due"
        return outcome, None
    if write_blocked(ctx, unit, outcome):
        return outcome, None
    try:
        prepared = runner.prepare(credential, ctx, execute, retired=True)
    except Exception as error:
        return rotation_failed(unit, outcome, error, execute, after_step), None
    if not execute:
        return rotated_outcome(unit, outcome, prepared, execute), None
    return outcome, prepared


def write_blocked(ctx: Context, unit: Unit, outcome: Outcome) -> bool:
    if reach_blocked(
        ctx,
        unit,
        outcome,
        lambda: set(unit.credential.locations),
        infisical_write=True,
        plain_write=True,
    ):
        outcome.actions.append("rotate")
        return True
    return False


def rotation_failed(
    unit: Unit, outcome: Outcome, error: Exception, execute: bool, after_step
) -> Outcome:
    actions = outcome.actions + ["rotate"]
    if foreign(error):
        print_frames(error)
    written = error.written if isinstance(error, WrittenError) else []
    try:
        left = state.pending_propagation(unit.credential.id)
    except RotationError as unreadable:
        error.add_note(f"journal unreadable after the failure: {unreadable}")
        left = {"incomplete": True}
    incomplete = execute and left and left.get("incomplete")
    if not (written or incomplete):
        return Outcome(unit.label, unit.env, "error", actions, describe(error))
    head = "propagate-incomplete" if incomplete else "failed after the write"
    return stopped_after_write(
        unit,
        actions,
        head,
        written,
        error,
        after_step,
        stop=bool(incomplete) or nonprod(unit),
    )


def rotated_outcome(
    unit: Unit, outcome: Outcome, report: dict, execute: bool
) -> Outcome:
    blocked = [
        line for line in report.get("preflight", []) if str(line).startswith("BLOCKED")
    ]
    if blocked:
        return Outcome(
            unit.label,
            unit.env,
            "blocked",
            outcome.actions + ["rotate"],
            "; ".join(blocked),
        )
    outcome.status = "done"
    outcome.actions.append("rotated" if execute else "would rotate")
    outcome.written = [Location.parse(loc) for loc in report.get("new_versions", {})]
    return outcome


def rotated_outcomes(
    pending: list[tuple[Unit, Outcome]], results: list
) -> list[Outcome]:
    """Each written rotation's outcome; a failed one stops as `stopped_after_write` would, its written locations
    left for the shared health check its caller runs (`after_step` here only records nothing)."""
    outcomes = []
    for (unit, outcome), result in zip(pending, results):
        if isinstance(result, Exception):
            outcomes.append(
                rotation_failed(unit, outcome, result, True, lambda *a, **k: False)
            )
        else:
            outcomes.append(rotated_outcome(unit, outcome, result, True))
    return outcomes


def health_stop(outcome: Outcome) -> None:
    if not outcome.stop:
        outcome.status, outcome.stop = "stopped", True
        outcome.reason = "prod health check failed after the propagate"


def went_on(window: "Window", outcomes: list[Outcome], why: str) -> bool:
    """A dev or staging stop is a note and the window goes on, unless the kill switch is set or unreadable or the
    window ran out of time."""
    if window.deadline_stop is not None or kill_switch_stop():
        return False
    for outcome in outcomes:
        if outcome.stop:
            outcome.stop = False
            if outcome.status == "stopped":
                outcome.status = "error"
    window.notes.append(f"non-prod stop, the window went on: {why}")
    return True


def went_on_past(window: "Window", unit: Unit, outcome: Outcome) -> bool:
    """A dev or staging unit's failing stop (not a deadline stop) leaves the window running."""
    return (
        nonprod(unit) and outcome.pause and went_on(window, [outcome], outcome.line())
    )


def budget_refusal(
    ctx: Context,
    unit: Unit,
    stop_at: datetime | None,
    today: dt.date,
    retirement: tuple[bool, Outcome] | None,
) -> Outcome | None:
    """A plain unit that would rotate, too close to the window's stop to finish, is not started; the next window
    runs it. Its retirement already ran in the recovery pass, so only a due rotation behind a ready one is work."""
    if stop_at is None or ctx.now() + unit_reserve() < stop_at:
        return None
    ready, retired = retirement if retirement is not None else (True, None)
    if not ready or not rotation_due(unit.credential, today):
        return None
    outcome = Outcome(
        unit.label, unit.env, "stopped", list(retired.actions) if retired else []
    )
    at_deadline(
        outcome, BudgetStop("rotation not started, too close to the window's stop")
    )
    return outcome


def stop_of(window: "Window", outcome: Outcome) -> tuple[str, bool]:
    """(stopped, pause) for a plain unit's stop; a check that ran out of window reports the deadline, not a failure."""
    if (
        window.deadline_stop is not None
        and outcome.label in window.budget_cut
        and outcome.pause
    ):
        at_deadline(outcome, window.deadline_stop)
    window.timed_out = window.timed_out or not outcome.pause
    return f"{outcome.label}: {outcome.reason}", outcome.pause


AT_DEADLINE = "stopped at the window deadline"
CUT_AT_DEADLINE = "cut at deadline"


def at_deadline(outcome: Outcome, error: BudgetStop) -> None:
    """The old value is never revoked without a pickup receipt, so the next window's recovery finishes the unit."""
    outcome.status, outcome.stop, outcome.pause = "stopped", True, False
    running = " (redeploy still running)" if error.running else ""
    outcome.reason = f"{AT_DEADLINE}{running}: {error}"


def pickup_left(unit: Unit, step: str, error: Exception | None = None) -> Outcome:
    """A non-prod dual-key unit whose last write is not yet picked up advances in a later pass instead of waiting:
    the window's next nonprod pass runs after `finish_nonprod` has run the pickups."""
    reason = f"{step} pickup not yet seen; next step left for a later pass"
    if error is not None:
        reason += f" ({describe(error)})"
    return Outcome(unit.label, unit.env, "waiting", [f"{step} pickup"], reason)


def swap_left(
    ctx: Context, unit: Unit, outcome: Outcome, step: str, error: NextStepLater
) -> Outcome:
    """Both values stay valid and no post-dual-key record is written, so a later pass's recovery checks again, up to
    PICKUP_WAIT_LIMIT after the step: past it the pickup is not coming, and the unit stops for an operator."""
    waited = ctx.now() - datetime.fromisoformat(dual_key.last_step(unit.location)["ts"])
    if waited > PICKUP_WAIT_LIMIT:
        unit_stop(outcome, f"{step} still waits for pickup {waited} after it: {error}")
        return outcome
    outcome.status, outcome.stop = "waiting", False
    outcome.reason = f"{step} pickup check left for a later pass: {error}"
    return outcome


def recovery_stops_window(credential: Credential, step: dict) -> bool:
    """Whether a prod dual-key step whose pickup recovery failed stops the window, kill switch set, or only its unit.
    After a stage, a clear, a trim or a swap both values still verify everywhere, and the unit writes nothing more
    until a later pass's recovery passes, so only the unit stops. An `overlap` entry loses some keys at the swap:
    signers may hold a key some verifiers dropped, as when its retry fails in the swap's own window
    (`Window._retry_swap`)."""
    return step["action"] == "dual-key-swap" and bool(credential.overlap)


class PickupFailed(RotationError):
    """A dual-key step's pickup or health check failed; its check already noted why."""


def complete_dual_key_pickup(ctx: Context, unit: Unit, after_step, step: dict) -> None:
    failed = after_step(
        unit, {unit.location, dual_key.previous_of(unit.location)}, wrote=True
    )
    if failed:
        raise PickupFailed(f"pickup or health check failed after {step['action']}")
    record_pickup(ctx, unit, step)


def record_pickup(ctx: Context, unit: Unit, step: dict) -> None:
    state.append(
        {
            "ts": ctx.now().isoformat(),
            "credential": unit.credential.id,
            "module": DUAL_KEY,
            "mode": "execute",
            "action": "post-dual-key",
            "location": str(unit.location),
            "step_id": state.record_id(step),
        }
    )


@dataclass
class WriteDue:
    """A dual-key unit whose step passed its gate; the driver writes it with the other units' (`flush_writes`) and
    sends back the written locations, or throws the step's failure into the unit."""

    unit: Unit
    outcome: Outcome
    command: str
    pending: dual_key.Pending


@dataclass
class RecoveryDue:
    """A prod dual-key unit whose last step, written by an earlier pass, may still owe its pickups: they run with its
    lane's next wave (`settle`), and the driver then sends back why they failed, if they did, for its own check."""

    unit: Unit
    outcome: Outcome
    step: dict

    @property
    def command(self) -> str:
        return f"{self.step['action']} recovery"


@dataclass
class PickupDue:
    """A dual-key unit that has written `step` and is resumed only once that step's pickups and checks passed."""

    unit: Unit
    outcome: Outcome
    command: str
    step: dict


def replacing_stage_ready_at(credential: Credential, location, last: dict | None):
    """When a keep-1 stage may replace the swapped-out PREVIOUS: its gate counts the soak and the previous lifetime
    from the swap. None when the next stage replaces nothing."""
    swap = (
        dual_key.swap_behind_previous(location, last)
        if credential.keep_previous == 1
        else None
    )
    if swap is None:
        return None
    return datetime.fromisoformat(swap["ts"]) + max(
        credential.soak, dual_key.minimum_previous(credential)
    )


RETIREMENT_PASS = "the hourly retirement pass"
NEXT_WINDOW = "the next window"


def _retirement_fits_hourly(unit: Unit, reach: ReachMap, recovering_swap: bool) -> bool:
    """Whether the hourly pass's pickups for this unit fit it: every target while it would recover a swap's
    deliveries, else only those bound to PREVIOUS, all a clear or trim writes (`dual_key.written_locations`).
    Unreadable pickup configuration counts as fitting, so the pass reports it through the step's own failure path."""
    shrink = "trim" if unit.credential.keep_previous is not None else "clear"
    written = None if recovering_swap else {
        unit.credential.id: dual_key.written_locations(shrink, unit.location)
    }
    try:
        return step_time.fits_hourly([unit.credential], reach, written)
    except RotationError:
        return True


def left_to_the_window(unit: Unit, reach: ReachMap) -> bool:
    """A prod clear or trim, and a swap's pickup check, whose pickups do not fit an hourly pass (`step_time.fits_hourly`)
    run in the next window. A swap whose pickup is not yet confirmed counts every target, since the pass would recover
    its deliveries; a confirmed swap, a clear or a trim counts only the targets bound to PREVIOUS."""
    last = dual_key.last_step(unit.location)
    recovering_swap = (
        last is not None
        and last["action"] == "dual-key-swap"
        and not dual_key.pickup_complete(last)
    )
    return not _retirement_fits_hourly(unit, reach, recovering_swap)


def retirement_pass_of(unit: Unit, reach: ReachMap | None = None) -> str:
    """Where a prod clear or trim runs once its swap's pickup is confirmed: the hourly pass when its own pickups fit
    one. Wording only, so a reach map that cannot be read words it as the retirement pass rather than failing the
    step."""
    try:
        return RETIREMENT_PASS if _retirement_fits_hourly(unit, reach or ReachMap.load(), False) else NEXT_WINDOW
    except Exception as error:
        progress(f"{unit.label}: hourly fit unread, worded as {RETIREMENT_PASS}: {describe(error)}")
        return RETIREMENT_PASS


def retirement_ready_at(ctx: Context, unit: Unit, since: datetime) -> datetime:
    """When a clear or trim may write: its gate's soak since the swap, and in prod also a full soak since the swap's
    pickup was confirmed (the journaled post-dual-key; unconfirmed counts from now, so it never comes due). A trim
    also waits out the dropped values' minimum lifetime since the swap that demoted them."""
    credential = unit.credential
    lifetime = (
        since + dual_key.minimum_previous(credential)
        if credential.keep_previous is not None
        else since
    )
    if nonprod(unit):
        return max(since + credential.soak, lifetime)
    last = dual_key.last_step(unit.location)
    confirmed = dual_key.pickup_completed_at(last) if last else None
    return max(max(since, confirmed or ctx.now()) + credential.soak, lifetime)


def retirement_pending(unit: Unit) -> bool:
    """A prod dual_key unit whose last step is a swap a clear or trim follows, or a clear or trim whose pickup is not
    yet confirmed: the hourly retirement pass's work. A one-previous swap is retired by the next stage instead."""
    last = dual_key.last_step(unit.location)
    if nonprod(unit) or unit.credential.keep_previous == 1 or last is None:
        return False
    if last["action"] == "dual-key-swap":
        return True
    return last["action"] in (
        "dual-key-clear",
        "dual-key-trim",
    ) and not dual_key.pickup_complete(last)


def advance_dual_key(
    ctx: Context,
    unit: Unit,
    execute: bool,
    today: dt.date,
    after_step,
    deadline: datetime | None = None,
    retire_only: bool = False,
) -> Generator[WriteDue | PickupDue | RecoveryDue, str | None, Outcome]:
    """The unit's steps in order; yields each gated write, so the driver can send it with other units' writes
    (`flush_writes`), and after each write, so the driver can run the step's pickups (`settle`). A clear or trim
    whose soak is not over writes nothing and is left for a later pass. With `retire_only` (the hourly retirement
    pass) only a clear or trim runs."""
    credential, location = unit.credential, unit.location
    deadline = deadline or ctx.now() + window_budget() - window_stop_margin()
    if execute and (
        adopted := dual_key.adopt_unjournaled(ctx.store, location)
    ):
        ctx.out(f"{unit.label}: journaled the {adopted} a stopped run wrote unjournaled")
    try:
        commands = dual_key.next_commands(ctx.store, credential, location, today)
    except dual_key.UnjournaledDemotion as error:
        return Outcome(unit.label, unit.env, "error", reason=str(error))
    if retire_only:
        commands = [command for command in commands if command in dual_key.SOAKED]
    last = dual_key.last_step(location)
    recovery = last is not None and not dual_key.pickup_complete(last)
    if not commands and not recovery:
        return Outcome(unit.label, unit.env, "not-due")
    if execute and ctx.now() >= deadline:
        ended = Outcome(unit.label, unit.env, "stopped")
        at_deadline(ended, BudgetStop(BUDGET_EXHAUSTED))
        return ended
    pair = {location, dual_key.previous_of(location)}
    if recovery and execute:
        if stopped := kill_switch_stop():
            return Outcome(
                unit.label, unit.env, "stopped", reason=stopped, stop=True, pause=False
            )
        blocked = Outcome(unit.label, unit.env, "done", [f"{last['action']} pickup"])
        if reach_blocked(ctx, unit, blocked, lambda: pair, infisical_write=False):
            return blocked
        failure = None
        try:
            if not nonprod(unit):
                failure = yield RecoveryDue(unit, blocked, last)
            progress(f"{unit.label}: {last['action']} pickup recovery")
            if failure:
                raise RotationError(f"pickups failed after {last['action']}: {failure}")
            complete_dual_key_pickup(
                ctx, unit, partial(after_step, recovering=True), last
            )
        except (NextStepLater, PickupPending) as error:
            waiting = Outcome(unit.label, unit.env, "", [f"{last['action']} pickup"])
            left = swap_left(ctx, unit, waiting, last["action"], error)
            if isinstance(error, NextStepLater):
                return left
            return recheck_later(ctx, unit, left, retire_only)
        except BudgetStop as error:
            cut = Outcome(unit.label, unit.env, "stopped")
            at_deadline(cut, error)
            return cut
        except Exception as error:
            if nonprod(unit):
                waited = None if isinstance(error, PickupFailed) else error
                return pickup_left(unit, last["action"], waited)
            return Outcome(
                unit.label,
                unit.env,
                "stopped",
                reason=f"pickup recovery failed: {describe(error)}",
                stop=recovery_stops_window(credential, last),
            )
    outcome = Outcome(unit.label, unit.env, "done")
    if not commands:
        outcome.actions = [
            f"{'recovered' if execute else 'would recover'} {last['action']} pickup"
        ]
        return outcome
    pending = dual_key.rotation_pending(credential, last)
    shrink = "trim" if credential.keep_previous is not None else "clear"

    def stale_before(command: str) -> bool:
        """Checked before each write, not once per unit: after stage, KEY still hands out the value clear retires."""
        if reach_blocked(ctx, unit, outcome, lambda: pair, infisical_write=True):
            outcome.actions.append(command)
            return True
        return False

    for command in commands:
        if stopped := kill_switch_stop():
            outcome.status, outcome.stop, outcome.pause = "stopped", True, False
            outcome.reason = stopped
            return outcome
        if stale_before(command):
            return outcome
        try:
            if execute and ctx.now() >= deadline:
                raise BudgetStop(BUDGET_EXHAUSTED)
            if command == shrink and execute:
                held = dual_key.split_list(
                    ctx.store.get_secret(dual_key.previous_of(location)).value
                )
                if (
                    credential.keep_previous is not None
                    and len(held) <= credential.keep_previous
                ):
                    continue
                retirement = dual_key.plan(ctx.store, credential, shrink, location)
                soaked_at = retirement_ready_at(ctx, unit, retirement.since)
                if ctx.now() < soaked_at:
                    later = (
                        "a later window"
                        if nonprod(unit)
                        else retirement_pass_of(unit)
                    )
                    outcome.status = "done" if outcome.actions else "waiting"
                    outcome.reason = f"{shrink} left for {later}: its soak ends {soaked_at.isoformat()}"
                    outcome.comes_due = (f"{shrink} in {later}", soaked_at)
                    return outcome
            ready_at = (
                replacing_stage_ready_at(credential, location, last)
                if command == "stage"
                else None
            )
            if execute and ready_at is not None and ctx.now() < ready_at:
                outcome.status, outcome.retry_at = "waiting", ready_at
                outcome.comes_due = ("stage", ready_at)
                outcome.reason = (
                    f"the stage replacing the swapped-out value comes due {ready_at.isoformat()}, "
                    "after the previous value's lifetime"
                )
                return outcome
            # A store re-syncs deploy-by-hand services on unrelated writes, which then read PENDING until this flush
            # deploys them.
            if (
                command in ("swap", shrink)
                and not outcome.actions
                and execute
                and not recovery
            ):
                if after_step(
                    unit,
                    {location, dual_key.previous_of(location)},
                    wrote=True,
                    before_step=True,
                ):
                    if nonprod(unit):
                        return pickup_left(unit, last["action"] if last else command)
                    unit_stop(outcome, f"pickup or health check failed before {command}")
                    return outcome
            if execute and ctx.now() >= deadline:
                raise BudgetStop(BUDGET_EXHAUSTED)
            if command == shrink and execute and stale_before(command):
                return outcome
            progress(f"{unit.label}: {command} gate")
            result = dual_key.attempt(
                ctx, credential, command, location, execute, defer=True
            )
            if result.pending is not None:
                result.written = yield WriteDue(unit, outcome, command, result.pending)
        except WrittenError as error:
            return stopped_after_write(
                unit,
                outcome.actions + [command],
                "failed after the write",
                error.written,
                error,
                after_step,
                stop=True,
            )
        except PickupPending as error:
            return recheck_later(
                ctx,
                unit,
                wait_for_pickup(ctx, unit, outcome, command, str(error)),
                retire_only,
            )
        except Exception as error:
            if execute and (isinstance(error, BudgetStop) or ctx.now() >= deadline):
                at_deadline(outcome, BudgetStop(BUDGET_EXHAUSTED))
                return outcome
            owed = bool(outcome.written) or pending or command in ("swap", shrink)
            outcome.status = "stopped" if execute and owed else "error"
            outcome.reason = describe(error)
            return outcome
        if not execute:
            retirement = [shrink] if credential.keep_previous != 1 else []
            following = {"stage": ["swap", *retirement], "swap": retirement}.get(
                command, []
            )
            if command == shrink and "stage" in commands:
                following = ["stage", "swap", shrink]
            outcome.actions = [f"would {step}" for step in [command, *following]]
            outcome.status = "done" if result.allowed else "blocked"
            outcome.reason = (
                f"{command}: {result.reason}; later steps require pickup, health and retention gates; "
                "trim only beyond keep_previous"
            )
            return outcome
        if not result.allowed and result.foreign:
            outcome.status = "done" if outcome.actions else "waiting"
            outcome.reason = f"{command} left for a later pass: {result.reason}"
            return outcome
        if not result.allowed and result.waiting and command in ("swap", shrink):
            return recheck_later(
                ctx,
                unit,
                wait_for_pickup(ctx, unit, outcome, command, result.reason),
                retire_only,
            )
        if not result.allowed:
            owed = pending or bool(outcome.written) or command in ("swap", shrink)
            outcome.status = "stopped" if owed else "blocked"
            outcome.reason = f"{command}: {result.reason}"
            return outcome
        outcome.actions.append(command)
        outcome.written = sorted(set(outcome.written + result.written))
        if ctx.now() >= deadline:
            at_deadline(
                outcome,
                BudgetStop(
                    "dual-key window budget exhausted after write; resume pending rotation"
                ),
            )
            return outcome
        yield PickupDue(unit, outcome, command, dual_key.last_step(location))
        if retire_only:
            continue
        if command == "stage":
            commands.append("swap")
        elif command == "swap" and credential.keep_previous != 1:
            commands.append(shrink)
    return outcome


PICKUP_RECHECK = dt.timedelta(minutes=10)


def recheck_later(
    ctx: Context, unit: Unit, outcome: Outcome, retire_only: bool
) -> Outcome:
    """Retry a staged value's pickup so its swap can finish in this window.
    Pending cleanup belongs to a later pass, even when another stage is due today."""
    last = dual_key.last_step(unit.location)
    owed = last is not None and last["action"] == "dual-key-stage"
    if not outcome.stop and not retire_only and not nonprod(unit) and owed:
        outcome.retry_at = ctx.now() + PICKUP_RECHECK
    return outcome


def wait_for_pickup(
    ctx: Context, unit: Unit, outcome: Outcome, command: str, reason: str
) -> Outcome:
    """Nothing was written for `command` and both values stay valid, so a later pass retries it: later in this
    window when `recheck_later` requeues it, otherwise the next hourly pass or window."""
    waited = ctx.now() - datetime.fromisoformat(dual_key.last_step(unit.location)["ts"])
    if waited > PICKUP_WAIT_LIMIT:
        unit_stop(
            outcome,
            f"{command} still waits for pickup {waited} after the last step: {reason}",
        )
        return outcome
    outcome.status, outcome.stop = "waiting", False
    outcome.reason = f"{command} waits for pickup, a later pass retries: {reason}"
    return outcome


def resume(dual: Generator, sent=None) -> WriteDue | PickupDue | RecoveryDue | Outcome:
    try:
        if isinstance(sent, Exception):
            return dual.throw(sent)
        return dual.send(sent)
    except StopIteration as done:
        return done.value


def flush_writes(ctx: Context, live: list[list]) -> None:
    """Every unit waiting on its write is written in the fewest store writes (`dual_key.commit`), so
    a Secret Sync several of them reach pushes, and its service restarts, once per step instead of once per unit.
    The kill switch and the reach map are read again first, since the gates ran before the other units' turns; a set
    switch leaves every step unwritten and a stale map blocks that unit's. Each unit gets its own result. No fixed wait
    follows: each pickup waits for its own path's propagation (a Cloud Run Secret Manager poll, a manual sync's
    `_synced_since`, an auto-redeploy's deploy after the write)."""
    writing = [item for item in live if isinstance(item[2], WriteDue)]
    if not writing:
        return
    if stopped := kill_switch_stop(fresh=True):
        leave_for_recovery(writing, stopped)
        return
    blocked = reach_blocked_each(
        ctx,
        [
            (
                item[2].unit,
                item[2].outcome,
                {item[2].unit.location, dual_key.previous_of(item[2].unit.location)},
            )
            for item in writing
        ],
    )
    for item, stale in zip(list(writing), blocked):
        if stale:
            due = item[2]
            item[1].close()
            due.outcome.actions.append(due.command)
            item[2] = due.outcome
            writing.remove(item)
    if not writing:
        return
    results = dual_key.commit(ctx, [item[2].pending for item in writing])
    for item, result in zip(writing, results):
        item[2] = resume(item[1], result)


def follows_writes(sync: dict) -> bool:
    destination = sync.get("destination")
    if destination in cutover.deploy_destinations():
        return cutover.deploy_destinations()[destination].follows_writes(sync)
    return destination in cutover.SECRET_STORES


def outcome_of(state_: WriteDue | PickupDue | RecoveryDue | Outcome) -> Outcome:
    return state_ if isinstance(state_, Outcome) else state_.outcome


DEFERRED = "hourly-step-deferred"
STARVED_AFTER = 3


def written_by(items: list[list]) -> dict[str, set[str]]:
    """The locations each credential's pending writes change (`dual_key.written_locations`), for `step_time.write_time`."""
    written: dict[str, set[str]] = {}
    for unit, _, due, *_ in items:
        written.setdefault(unit.credential.id, set()).update(
            dual_key.written_locations(due.command, unit.location)
        )
    return written


def leave_unwritten(ctx: Context, window: "Window", item: list) -> None:
    """A unit the hourly pass leaves unwritten for its next run because its write and pickups would end past the
    pass's stop, without a stop (`record_deferral`)."""
    item[1].close()
    due, unit = item[2], item[0]
    needed, path = step_time.write_time(
        [unit.credential], window.step_reach, written_by([item])
    )
    available = window.stop_at - pickup.STOP_MARGIN - ctx.now()
    deferred = record_deferral(
        ctx,
        unit,
        due.command,
        f"its write and pickups need about {needed} ({path}), "
        f"{max(available, dt.timedelta(0))} left before the pass's stop",
    )
    due.outcome.status, due.outcome.reason = deferred.status, deferred.reason
    item[2] = due.outcome


def record_deferral(ctx: Context, unit: Unit, step: str, why: str) -> Outcome:
    """Journals that the hourly pass left this unit's step for lack of time; the `STARVED_AFTER`th time in a row
    is an alert (status starved), never a stop."""
    count = deferrals(ctx, unit, step) + 1
    state.append(
        {
            "ts": ctx.now().isoformat(),
            "action": DEFERRED,
            "mode": "execute",
            "credential": unit.credential.id,
            **({"location": str(unit.location)} if unit.location else {}),
            "step": step,
            "why": why,
            "count": count,
        }
    )
    return Outcome(
        unit.label,
        unit.env,
        "starved" if count == STARVED_AFTER else "waiting",
        reason=f"{step} left for the next pass ({count} in a row): {why}",
    )


def deferrals(ctx: Context, unit: Unit, step: str) -> int:
    """How many hourly passes in a row left this unit's step for lack of time: the last deferral counts when the
    unit wrote or revoked nothing since and it came at most an hour and a half ago, so a pass that did not defer
    ends the run."""
    last = None
    for record in state.read_all():
        action = str(record.get("action", ""))
        if unit.location is not None:
            if record.get("location") != str(unit.location):
                continue
            done = action.startswith("dual-key-")
        else:
            if record.get("credential") != unit.credential.id or record.get("location"):
                continue
            done = action in ("revoke", "propagate")
        if done:
            last = None
        elif action == DEFERRED:
            last = record
    if (
        last is None
        or last.get("step") != step
        or ctx.now() - datetime.fromisoformat(last["ts"]) > dt.timedelta(minutes=90)
    ):
        return 0
    return int(last.get("count", 0))


def leave_for_recovery(live: list[list], why: str) -> None:
    """Units that wrote but will not get their pickups in this window; the next window's recovery runs them. Units
    whose write was still waiting for the shared request write nothing, and a recovery not yet checked waits for a
    later pass. Behind a unit the deadline cut, they are cut at the deadline too."""
    cut = f"{AT_DEADLINE}: " if AT_DEADLINE in why else ""
    for item in live:
        if isinstance(item[2], RecoveryDue):
            item[1].close()
            outcome = item[2].outcome
            outcome.status = "waiting"
            outcome.reason = f"{item[2].command} left for a later pass: {why}"
            item[2] = outcome
            continue
        if isinstance(item[2], WriteDue):
            item[1].close()
            outcome = item[2].outcome
            outcome.status, outcome.stop, outcome.pause = "stopped", True, False
            outcome.reason = f"{cut}{item[2].command} not written: {why}"
            item[2] = outcome
        elif isinstance(item[2], PickupDue):
            item[1].close()
            outcome = item[2].outcome
            outcome.status, outcome.stop, outcome.pause = "stopped", True, False
            outcome.reason = (
                f"{cut}{item[2].step['action']} pickup left for the next window: {why}"
            )
            item[2] = outcome


def settle(
    ctx: Context,
    window: "Window",
    live: list[list],
    refill: Callable[[], str | None] = lambda: None,
) -> Outcome | None:
    """Advance started dual-key units ([unit, generator, last yield, lane]) until each finishes. Each round every
    pending write is sent together (`flush_writes`), then every unit in a lane that owes pickups, whatever its last
    step or a recovery, runs them as one wave, the lanes' side by side (`Window.wave_pickups`), and each unit its own
    post-step checks; none writes again until all of them passed. The checks, any rollback and the gates that follow
    share one round of deploy-state reads (`shared_reads.round_`). In the hourly pass only the writes whose shared
    pickups end before the stop are sent, shortest pickup path first, and the rest are left for the next pass
    (`Window.fitting_writes`). `refill` starts a lane's next group once its current one finished, and returns the
    window's stop, if it stopped one. Returns the outcome that stopped the window, if any."""
    while True:
        if refill() is not None:
            return None
        stop = next(
            (item[2] for item in live if isinstance(item[2], Outcome) and item[2].stop),
            None,
        )
        writing = [item for item in live if isinstance(item[2], WriteDue)]
        if stop is None and writing:
            if window.retirement_pass:
                writing = window.fitting_writes(writing)
            flush_writes(ctx, writing)
            # Another lane's thread may hold the round open across this write.
            shared_reads.invalidate()
            continue
        due = [item for item in live if isinstance(item[2], (PickupDue, RecoveryDue))]
        if stop is not None or not due:
            if stop is not None:
                at = f" ({AT_DEADLINE})" if stop.reason.startswith(AT_DEADLINE) else ""
                leave_for_recovery(live, f"{stop.label} stopped the window{at}")
            return stop
        waves = [
            [item for item in due if item[3] == lane]
            for lane in dict.fromkeys(item[3] for item in due)
        ]
        for wave in waves:
            labels = ", ".join(item[0].label for item in wave)
            commands = ", ".join(dict.fromkeys(item[2].command for item in wave))
            progress(f"pickups after {commands}: {labels}")
        failures = window.wave_pickups([[item[0] for item in wave] for wave in waves])
        with shared_reads.round_():
            checked = []
            for wave, failure in zip(waves, failures):
                for item in wave:
                    why = failure.get(item[0].credential.id)
                    if isinstance(item[2], RecoveryDue):
                        if why and item[0].label in window.budget_cut:
                            why = window.deadline_stop or BudgetStop(BUDGET_EXHAUSTED)
                        item[2] = resume(item[1], why)
                        continue
                    progress(f"{item[0].label}: pickup check after {item[2].command}")
                    check_pickup(ctx, window, item, why)
                checked += [item for item in wave if isinstance(item[2], PickupDue)]
            if window.failed_steps:
                # A rollback writes inside the round: its own checks and the gates after it must read afresh.
                shared_reads.invalidate()
            window.roll_back_steps()
            stopped = [
                item[2]
                for wave in waves
                for item in wave
                if isinstance(item[2], Outcome) and item[2].stop
            ]
            if stopped:
                hold_back(checked, stopped[0])
                continue
            for index, item in enumerate(checked):
                item[2] = resume(item[1])
                if isinstance(item[2], Outcome) and item[2].stop:
                    hold_back(checked[index + 1 :], item[2])
                    break


def check_pickup(
    ctx: Context, window: "Window", item: list, failure: str | None
) -> None:
    """One unit's post-step checks after its wave's pickups; leaves it PickupDue when it may write again."""
    try:
        if failure:
            raise RotationError(
                f"pickups failed after {item[2].step['action']}: {failure}"
            )
        complete_dual_key_pickup(ctx, item[0], window.after_dual_key_step, item[2].step)
    except (NextStepLater, PickupPending) as error:
        item[1].close()
        action = item[2].step["action"]
        item[2] = swap_left(ctx, item[0], item[2].outcome, action, error)
        if isinstance(error, PickupPending):
            item[2] = recheck_later(ctx, item[0], item[2], window.retirement_pass)
    except Exception as error:
        item[1].close()
        outcome, step = item[2].outcome, item[2].step
        if nonprod(item[0]):
            outcome.reason = pickup_left(item[0], step["action"]).reason
        elif item[0].label in window.budget_cut:
            at_deadline(outcome, window.deadline_stop or BudgetStop(BUDGET_EXHAUSTED))
        else:
            unit_stop(outcome, describe(error))
            window.failed_steps.append((item[0], outcome, step))
        item[2] = outcome


def hold_back(items: list[list], stop: Outcome) -> None:
    """Units whose step passed its checks but which may not write again because another unit stopped the window."""
    for item in items:
        item[1].close()
        item[2] = item[2].outcome
        item[
            2
        ].reason = (
            f"next step left for the next window: {stop.label} stopped the window"
        )


@dataclass
class Reached:
    """What a step's locations feed, as (destination, target) pairs: every deploy target, and those a reaching sync
    deploys or releases itself (`followed`)."""

    targets: set[tuple[str, str]] = field(default_factory=set)
    followed: set[tuple[str, str]] = field(default_factory=set)
    following_syncs: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    def __ior__(self, other: "Reached") -> "Reached":
        self.targets |= other.targets
        self.followed |= other.followed
        for target, names in other.following_syncs.items():
            self.following_syncs.setdefault(target, set()).update(names)
        return self


@dataclass
class OwedDeploy:
    destination: str
    target: str
    syncs: dict[str, datetime] = field(default_factory=dict)
    units: set[str] = field(default_factory=set)


def _cut(mine, theirs) -> set[tuple] | None:
    """`Window.cuts_across` on each unit's (holds, holds without turns)."""
    if None in mine or None in theirs:
        return None
    return (mine[0] & theirs[1]) | (mine[1] & theirs[0])


def reach_locations(unit: Unit) -> set[Location]:
    """What a unit's Secret Sync reach is read for: a dual-key unit's pair or a plain unit's locations."""
    if unit.location:
        return {unit.location, dual_key.previous_of(unit.location)}
    return set(unit.credential.locations)


class Window:
    def __init__(self, ctx: Context, config: dict, execute: bool):
        self.ctx = ctx
        self.config = config
        self.execute = execute
        self.health_failures: list[str] = []
        # Provider health probes that passed: shown apart from the notes, which are issues.
        self.health_ok: list[str] = []
        self.notes: list[str] = []
        self.deploys: list[str] = []
        self.deploy_due: dict[str, dict[str, OwedDeploy]] = {
            env: {} for env in env_order()
        }
        # What any write owes dev and staging, and non-prod units' pickups: run by `finish_nonprod`, deploys unawaited.
        self.nonprod_due: dict[str, dict[str, OwedDeploy]] = {
            env: {} for env in env_order()
        }
        self.nonprod_pickups: list[list[Credential]] = []
        # When `finish_nonprod` started each credential's pickups: a later recovery of the same write queues none.
        self.nonprod_ran: dict[str, datetime] = {}
        self.provider_health: dict[str, Credential] = {}
        self.pull_retries: dict[str, tuple[str, str] | None] = {}
        self.pull_locks: dict[str, threading.Lock] = {}
        self._steps = threading.local()
        # One flush at a time per kind of debt, held across its deploys; `_debts` guards the debts themselves, briefly.
        self._deploy_lock = threading.RLock()
        self._nonprod_deploy_lock = threading.RLock()
        self._debts = threading.Lock()
        self.step_start = ctx.now()
        # The executed window's stop: every wait, poll and pickup ends by it, short of the scheduler's hard timeout.
        self.stop_at: datetime | None = None
        self.retirement_pass = False
        self.deadline_stop: BudgetStop | None = None
        # Units and "deploys <env>" whose check or deploy the stop cut short (BudgetStop), not a failure of theirs.
        self.budget_cut: set[str] = set()
        # Units whose health could not be read: nothing says the write failed, so they stop without a rollback.
        self.unread: set[str] = set()
        # The first window stop `halt` raised: `prod_lane` sets the switch again if that write failed, and reports it.
        self.halted: str | None = None
        # By unit label, the targets whose sync's write was the release (`write_releases`) and whose release after its
        # write failed or never came.
        self.unreleased: dict[str, set[tuple[str, str]]] = {}
        # Prod plain units this window wrote, by label: what a failed deploy of theirs rolls back, once each.
        self.wrote: dict[str, tuple[Unit, Outcome]] = {}
        self.failed_debts: list[tuple[str, set[str]]] = []
        # Units an earlier window wrote whose deploy or provider health failed in this one: they sit out their revoke.
        self.sitting_out: dict[str, str] = {}
        # Render services whose deploy failed on a broken image: its line and the units it serves. No more deploys
        # to them this window.
        self.broken_images: dict[str, tuple[str, set[str]]] = {}
        self.failed_steps: list[tuple[Unit, Outcome, dict]] = []
        self.timed_out = False
        self.mint_seconds: dict[str, float] = {}
        self.reach: dict[int, list[dict] | None] = {}
        self.step_reach: ReachMap | None = None

    @property
    def step_start(self) -> datetime:
        """Per thread, so the window's lanes, and the hourly pass's, run their steps side by side."""
        return getattr(self._steps, "start", self._last_step_start)

    @step_start.setter
    def step_start(self, value: datetime) -> None:
        self._steps.start = self._last_step_start = value

    def fitting_writes(self, writing: list[list]) -> list[list]:
        """The hourly pass's pending writes whose shared write and pickups end before the pickup guard's cut
        (`step_time.fits`, the rule the plan check routes by), counting only the pickups bound to a location each
        write changes (`written_by`), taken shortest pickup path first; every other one is left unwritten for the
        next pass (`leave_unwritten`)."""
        if self.step_reach is None:
            self.step_reach = cutover.step_reach(self.ctx.store)

        def needed(items: list[list]) -> dt.timedelta:
            return step_time.write_time(
                [item[0].credential for item in items], self.step_reach, written_by(items)
            )[0]

        fit: list[list] = []
        for item in sorted(writing, key=lambda item: needed([item])):
            if step_time.fits(self.ctx.now(), self.stop_at, needed(fit + [item])):
                fit.append(item)
        for item in writing:
            if not any(item is chosen for chosen in fit):
                leave_unwritten(self.ctx, self, item)
        return [item for item in writing if any(item is chosen for chosen in fit)]

    def _check_budget(self) -> None:
        if self.stop_at and self.ctx.now() >= self.stop_at:
            raise BudgetStop("window budget exhausted; resume pending rotation")

    def _timeout(self, name: str) -> float:
        self._check_budget()
        seconds = float(self.config.get(name, 300))
        if self.stop_at:
            seconds = min(seconds, (self.stop_at - self.ctx.now()).total_seconds())
        return seconds

    def _reached(
        self,
        credential: Credential,
        rotated: set[Location],
        old_stays_valid: bool = False,
    ) -> Reached:
        """Prod destinations of the syncs reaching the rotated value, and the deploy targets prod consumers name: what
        prod's health covers."""
        reached = Reached()
        for sync, _ in cutover.reaching_syncs(
            self.ctx.store, credential.id, rotated, old_stays_valid
        ):
            if sync["env"] != installation.prod_environment():
                continue
            destination = cutover.deploy_destinations().get(sync.get("destination"))
            if destination is None:
                continue
            config = sync.get("destination_config") or {}
            target = (destination.name, config[destination.config_key])
            reached.targets.add(target)
            if destination.follows_writes(sync):
                reached.followed.add(target)
                reached.following_syncs.setdefault(target, set()).add(sync["name"])
        for item in credential.consumers:
            if item.folder and item.folder[0] != installation.prod_environment():
                continue
            spec = item.spec
            for name, destination in cutover.deploy_destinations().items():
                reached.targets |= {
                    (name, destination.named_target(self.ctx.signals, named))
                    for named in spec.get(name) or []
                }
        return reached

    def _wait(
        self,
        read,
        unsettled,
        at_least: float = 0,
        timeout: str = "deploy_timeout_s",
        settles_in=lambda value: None,
    ):
        """A read that fails transiently is polled again: the deploy, release or sync it watches goes on meanwhile.
        `settles_in(value)` is the seconds an unsettled value cannot settle within, or None; the next
        read waits that long, up to the deadline, instead of POLL_S."""
        deadline = time.monotonic() + max(self._timeout(timeout), at_least)
        while True:
            pause = POLL_S
            try:
                value = read()
            except Exception as error:
                if not cutover.transient_failure(error) or time.monotonic() >= deadline:
                    raise
            else:
                if not unsettled(value) or time.monotonic() >= deadline:
                    return value
                if (settling := settles_in(value)) is not None:
                    pause = min(settling, max(deadline - time.monotonic(), 0))
            time.sleep(min(pause, self._timeout(timeout)))
            self._check_budget()

    def _fresh_failure(
        self, label: str, latest, since: datetime, settling: set[str], success: str
    ) -> tuple[str | None, cutover.Deploy | None]:
        """Why the latest deploy or release falls short, None once it was created at or after `since` and ended
        `success`; and that deploy."""
        deploy = self._wait(
            latest,
            lambda d: d is None or d.created_at < since or d.status in settling,
        )
        if deploy is None or deploy.created_at < since:
            shown = (
                f"{deploy.status} from {deploy.created_at.isoformat()}"
                if deploy
                else "none"
            )
            return (
                f"{label}: nothing deployed since {since.isoformat()} (latest {shown})"
            ), deploy
        if deploy.status != success:
            return f"{label}: deploy from {deploy.created_at.isoformat()} ended {deploy.status}", deploy
        return None, deploy

    def _sync_landed(self, names: set[str], write: datetime) -> datetime | None:
        """The live completion of the one sync redeploying the service, once it succeeded after the write; else None.
        With several, an earlier sync's own deploy could pass for the last one's, so none counts."""
        if len(names) != 1:
            return None
        sync = next((s for s in self.ctx.store.syncs() if s["name"] in names), None)
        if not sync or sync.get("status") != "succeeded" or not sync.get("last_synced_at"):
            return None
        landed = cutover.parse_time(sync["last_synced_at"])
        return landed if landed > write else None

    def _image_broken(self, service_id: str, deploy: cutover.Deploy, names: set[str], write: datetime) -> bool:
        """Whether a redeploying sync's failed deploy is a broken image; evidence that cannot be read means no."""
        try:
            synced = self._sync_landed(names, write)
            return bool(synced) and self.ctx.signals.render_image_broken(service_id, deploy.id, synced, write)
        except Exception as error:
            progress(f"Render {service_id}: could not tell a broken image from the credential: {describe(error)}")
            return False

    def _url_failure(self, destination: str, shown: str, label: str) -> str | None:
        url = ((self.config.get("health") or {}).get(destination) or {}).get(shown)
        if url and not self._url_ok(url):
            return f"{label}: {url} did not return 200"
        return None

    def _url_ok(self, url: str) -> bool:
        deadline = time.monotonic() + self._timeout("health_timeout_s")
        while True:
            self._check_budget()
            try:
                if httpx.get(url, timeout=30).status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(POLL_S, self._timeout("health_timeout_s")))

    def _health(
        self,
        reached: Reached,
        since: datetime | None,
        unreleased: set[tuple[str, str]] | None = None,
        written: datetime | None = None,
        serving: dict[tuple[str, str], set[str]] | None = None,
    ) -> dict[tuple[str, str], str]:
        """Each failing (destination, target) with why. With `since`, one a reaching sync deploys itself must also have
        a deploy or release from then on; one whose sync's write was the release and whose release did not come is
        added to `unreleased`."""
        failures = {}
        signals = self.ctx.signals
        for name, destination in cutover.deploy_destinations().items():
            for target in sorted(t for d, t in reached.targets if d == name):
                shown = destination.display_name(signals, target)
                label = f"{destination.title} {shown}"
                if since and (name, target) in reached.followed:
                    failure, deploy = destination.fresh_failure(self, target, since, label)
                    syncs = reached.following_syncs.get((name, target), set())
                    if failure and destination.image_broken(self, target, deploy, syncs, written or since):
                        if unhealthy := self._url_failure(name, shown, label):
                            failures[name, target] = f"{failure}; {unhealthy}"
                        else:
                            line = f"{label}: {BrokenImage(deploy.id, deploy.status)}; not rolled back"
                            self.deploys.append(f"FAILED {line}")
                            self._mark_broken(
                                destination.debt_key(target), line, (serving or {}).get((name, target), set())
                            )
                        continue
                    if failure:
                        failures[name, target] = failure
                        if unreleased is not None and destination.write_releases:
                            unreleased.add((name, target))
                        continue
                if unhealthy := self._url_failure(name, shown, label):
                    failures[name, target] = unhealthy
        return failures

    def after_step(
        self, unit: Unit, rotated: set[Location], wrote: bool
    ) -> dict[str, str]:
        """Record the deploys a write owes its env, and health-check a step that touched prod; the unit and why when
        its pickups failed, prod is unhealthy or its health cannot be read."""
        return self.after_steps([(unit, rotated)], wrote)

    def after_steps(
        self, steps: list[tuple[Unit, set[Location]]], wrote: bool
    ) -> dict[str, str]:
        """`after_step` for units written together: each owes its own deploys, their pickups run as one batch
        (a deploy they share runs once and journals a receipt per credential), and one health check covers what any
        of them reached. A failure counts against the units its pickup or service serves: why, by unit label."""
        prod = any(loc.env == installation.prod_environment() for _, rotated in steps for loc in rotated)
        label = ", ".join(unit.label for unit, _ in steps)
        # Dev and staging pickups wait for `finish_nonprod`; prod ones run here.
        now = [unit.credential for unit, _ in steps if not nonprod(unit)]
        later = [unit.credential for unit, _ in steps if nonprod(unit)]
        failed: dict[str, str] = {}
        try:
            deferred = set()
            written = None
            if wrote:
                for unit, rotated in steps:
                    since = self.step_start
                    for pending in state.pending_propagations(unit.credential.id):
                        if pending.get("propagated_at"):
                            since = max(
                                since, cutover.parse_time(pending["propagated_at"])
                            )
                    written = max(since, written or since)
                    if self._owe_deploys(
                        unit,
                        rotated,
                        since,
                        old_stays_valid=keeps_old_value(unit.credential),
                    ):
                        deferred.add(unit.label)
                if later:
                    self.defer_pickups(later)
                if now:
                    found = self._pickup_failures([pickup.prod_part(c) for c in now])
                    for unit, _ in steps:
                        if unit.credential.id in found:
                            why = describe(found[unit.credential.id])
                            failed[unit.label] = f"pickups failed: {why}"
            if prod:
                reaches = {
                    unit.label: self._reached(
                        unit.credential,
                        rotated,
                        wrote and keeps_old_value(unit.credential),
                    )
                    for unit, rotated in steps
                }
                reached = Reached()
                for one in reaches.values():
                    reached |= one
                unreleased: set[tuple[str, str]] = set()
                serving = {
                    target: {label for label, one in reaches.items() if target in one.targets}
                    for target in reached.targets
                }
                broken = self._health(reached, self.step_start if wrote else None, unreleased, written, serving)
                for unit, _ in steps:
                    if released := reaches[unit.label].followed & unreleased:
                        self.unreleased[unit.label] = released
                    hits = [
                        line
                        for target, line in broken.items()
                        if target in reaches[unit.label].targets
                    ]
                    if hits:
                        failed.setdefault(unit.label, "; ".join(hits))
                    elif unit.label in failed or unit.credential.module == DUAL_KEY:
                        continue
                    elif unit.label in deferred:
                        self.provider_health[unit.label] = unit.credential
                    else:
                        try:
                            self.health_ok += build(unit.credential, self.ctx).health()
                        except RotationError as error:
                            failed[unit.label] = describe(error)
        except BudgetStop as error:
            self.deadline_stop = error
            self.budget_cut.update(unit.label for unit, _ in steps)
            failed = {unit.label: describe(error) for unit, _ in steps}
        except Exception as error:
            reason = describe(error)[:200]
            if prod or (wrote and any(pickup.targets(c) for c in now)):
                self.unread.update(unit.label for unit, _ in steps)
                failed = {
                    unit.label: f"health check could not run: {reason}"
                    for unit, _ in steps
                }
            else:
                self.notes.append(
                    f"{label}: deploys owed by the write unknown: {reason}"
                )
        if not wrote:
            # A revoke writes nothing; the rotation that may follow it in the same step writes after this.
            self.step_start = self.ctx.now()
        self.health_failures += [f"{name}: {why}" for name, why in failed.items()]
        return failed

    def _pickup_failures(self, credentials: list[Credential]) -> dict[str, Exception]:
        """The prod pickups of a write, each credential's failure apart (`pickup.perform_each`)."""
        if len(credentials) > 1:
            return pickup.perform_each(self.ctx, credentials, deadline=self.stop_at)
        try:
            pickup.perform(self.ctx, credentials[0], deadline=self.stop_at)
        except BudgetStop:
            raise
        except Exception as error:
            return {credentials[0].id: error}
        return {}

    def settle_writes(self, written: list[tuple[Unit, Outcome]]) -> None:
        """A plain write's deploys, pickups and health: whatever failed rolls back the units it serves and no others,
        a unit whose step after the propagate failed included. A unit cut by the window's stop keeps its value for the
        next window's recovery."""
        failed = self.after_steps(
            [(unit, set(outcome.written)) for unit, outcome in written], wrote=True
        )
        undo = []
        for unit, outcome in written:
            journaled = bool(outcome.written) and not outcome.stop and not nonprod(unit)
            if journaled:
                self.wrote[unit.label] = (unit, outcome)
            why = failed.get(unit.label)
            if why is None:
                continue
            if nonprod(unit) or unit.label in self.budget_cut:
                health_stop(outcome)
            elif unit.label in self.unread:
                unit_stop(outcome, why)
            elif journaled:
                undo.append((unit, outcome))
        self.roll_back(undo, failed)

    def roll_back_failed_deploys(self) -> None:
        with self._debts:
            failed, self.failed_debts = self.failed_debts, []
        why: dict[str, str] = {}
        for line, labels in failed:
            why.update(dict.fromkeys(labels, line))
        self.sitting_out.update(
            (label, line) for label, line in why.items() if label not in self.wrote
        )
        self.roll_back(
            [self.wrote[label] for label in why if label in self.wrote], why
        )

    def sit_out(self, units: list[Unit]) -> tuple[list[Unit], list[Outcome]]:
        """The units free to retire, and a stopped outcome for each whose deploy or provider health failed here."""
        free = [unit for unit in units if unit.label not in self.sitting_out]
        stopped = [
            Outcome(unit.label, unit.env, "stopped", ["revoke"], self.sitting_out[unit.label])
            for unit in units
            if unit.label in self.sitting_out
        ]
        return free, stopped

    def roll_back(
        self, failed: list[tuple[Unit, Outcome]], why: dict[str, str]
    ) -> None:
        """Stops these prod plain units and writes their pinned previous values back in one request, then reruns what
        they deploy. One round per unit: what the rerun fails rolls back nothing further. The new credential is given
        back once its consumers have cut back, here or in a later pass (`finish_rollback`). A unit whose old value may
        no longer authenticate (`runner.ForwardOnly`) reruns its forward deploys and pickups once instead, and stops the
        window when they fail again: its consumers may be on a dead value."""
        if not failed:
            return
        ready, forward = [], []
        for unit, outcome in failed:
            self.wrote.pop(unit.label, None)
            self.provider_health.pop(unit.label, None)
            earlier = outcome.reason if outcome.status != "done" else ""
            unit_stop(outcome, "; ".join(filter(None, [earlier, why[unit.label]])))
            try:
                self._check_budget()
                if stop := kill_switch_stop(fresh=True):
                    raise RotationError(stop)
                pending = state.pending_propagations(unit.credential.id)[-1]
                values = runner.rollback_values(unit.credential, self.ctx, pending)
                ready.append((unit, outcome, pending, values))
            except runner.ForwardOnly as error:
                outcome.reason += f"; not rolled back: {describe(error)}"
                forward.append((unit, outcome, pending))
            except Exception as error:
                outcome.reason += f"; not rolled back: {describe(error)}"
        checks = [
            (unit, Outcome(unit.label, unit.env, "stopped"), set(values))
            for unit, _, _, values in ready
        ]
        fresh = []
        for item, blocked, check in zip(
            ready,
            reach_blocked_each(self.ctx, checks, plain_write=True) if checks else [],
            checks,
        ):
            if blocked:
                item[1].reason += f"; not rolled back: {check[1].reason}"
            else:
                fresh.append(item)
        if forward:
            self._retry_forward(forward)
        self.step_start = self.ctx.now()
        results = runner.roll_back(
            self.ctx, [(unit.credential, p, v) for unit, _, p, v in fresh]
        ) if fresh else []
        done = []
        for (unit, outcome, _, values), result in zip(fresh, results):
            if result is None:
                outcome.actions.append("rolled back")
                done.append((unit, set(values)))
                continue
            outcome.reason += f"; rollback failed: {describe(result)}"
            if isinstance(result, WrittenError):
                self.halt(f"{unit.label}: rollback half-written: {describe(result)}")
        if done:
            outcomes = {unit.label: o for unit, o, _, _ in fresh}
            time.sleep(max(unit.credential.sync_wait_s for unit, _ in done))
            for unit, written in done:
                try:
                    runner.record_rollback_syncs(self.ctx, unit.credential, written)
                except Exception as error:
                    outcomes[unit.label].reason += f"; rollback sync not recorded: {describe(error)}"
            self._give_back(done, outcomes, self._rerun(done, synced=True))
        self._require_health([(u, set(o.written)) for u, o in failed], plain=True)

    def _retry_forward(self, forward: list[tuple[Unit, Outcome, dict]]) -> None:
        """One more round of the forward write's deploys and pickups, counted from that write; nothing was written
        since, so no sync wait. A target whose sync landed and deployed it itself gets a deploy first
        (`_redeploy_landed`), so the health check after it reads the retry, not the failed deploy. Where the sync's write
        was the release (`write_releases`), a unit whose release failed or never came has nothing to retry and stops the
        window at once. A retry the
        window's deadline cut is a plain stop for the next window's recovery, as in `settle_writes`."""
        retried = []
        for unit, outcome, pending in forward:
            if self.unreleased.get(unit.label):
                self.halt(
                    f"{unit.label}: its old value may no longer authenticate and its "
                    f"{self._release_titles(unit)} release failed"
                )
            else:
                retried.append((unit, outcome, pending))
        if not retried:
            return
        forward = retried
        self.step_start = min(cutover.parse_time(p["propagated_at"]) for _, _, p in forward)
        self._redeploy_landed(
            [
                (u, set(o.written), cutover.parse_time(p["propagated_at"]))
                for u, o, p in forward
            ]
        )
        again = self._rerun([(u, set(o.written)) for u, o, _ in forward], synced=True)
        for unit, outcome, _ in forward:
            if unit.label in self.budget_cut:
                health_stop(outcome)
            elif unit.label in again:
                self.halt(
                    f"{unit.label}: its old value may no longer authenticate and the forward deploy failed again"
                )
            else:
                recovered(outcome)

    def _release_titles(self, unit: Unit) -> str:
        return " and ".join(
            sorted({cutover.deploy_destinations()[d].title for d, _ in self.unreleased[unit.label]})
        )

    def _redeploy_landed(self, writes: list[tuple[Unit, set[Location], datetime]]) -> None:
        """Deploy each target whose sync delivered one of these writes and deployed it itself, so a check after it reads
        a retry, not the failed deploy the sync started. A target whose sync's write was the release has none to retry."""
        landed = set()
        for unit, written, since in writes:
            for sync, _ in cutover.reaching_syncs(
                self.ctx.store, unit.credential.id, written
            ):
                destination = cutover.deploy_destinations().get(sync.get("destination"))
                if (
                    sync["env"] == installation.prod_environment()
                    and destination is not None
                    and not destination.write_releases
                    and destination.follows_writes(sync)
                    and sync.get("status") == "succeeded"
                    and sync.get("last_synced_at")
                    and cutover.parse_time(sync["last_synced_at"]) > since
                ):
                    landed.add(
                        (destination.name, sync["destination_config"][destination.config_key])
                    )
        for name, target in sorted(landed):
            destination = cutover.deploy_destinations()[name]
            label = destination.label(self.ctx.signals, target)
            try:
                deploy_id = destination.redeploy(self.ctx.signals, target)
                self.deploys.append(f"redeployed {label} ({deploy_id})")
            except Exception as error:
                self.deploys.append(f"FAILED {label}: {describe(error)}")

    def _rerun(
        self, steps: list[tuple[Unit, set[Location]]], synced: bool = False
    ) -> set[str]:
        """The deploys and pickups of a write, after its syncs' wait unless they `synced` already; the units they failed.
        Those are notes, not another rollback: `_require_health` reads prod after this."""
        if not synced:
            time.sleep(max(u.credential.sync_wait_s for u, _ in steps))
        failed = set(self.after_steps(steps, wrote=True))
        done, failures = self.deploy_env(installation.prod_environment())
        self.deploys += done + [f"FAILED {line}" for line in failures]
        with self._debts:
            again, self.failed_debts = self.failed_debts, []
        for line, labels in again:
            failed |= labels
            self.notes.append(f"rerun deploy failed: {line}")
        return failed

    def _give_back(
        self,
        steps: list[tuple[Unit, set[Location]]],
        outcomes: dict[str, Outcome],
        rerun_failed: set[str],
    ) -> None:
        for unit, _ in steps:
            outcome = outcomes[unit.label]
            if unit.label in rerun_failed:
                outcome.reason += "; new credential kept: the rollback's deploys failed"
                continue
            try:
                pending = state.pending_propagations(unit.credential.id)[-1]
                decision = runner.give_back_new(unit.credential, self.ctx, pending)
            except Exception as error:
                outcome.reason += f"; new credential kept: {describe(error)}"
                continue
            if decision.allowed:
                outcome.actions.append("gave back")
            else:
                outcome.reason += f"; new credential kept: {decision.reason}"

    def roll_back_steps(self) -> None:
        """Failed prod dual-key steps of this round. Only a swap goes back, and by a second swap of the pair: writing
        KEY's pinned version alone would drop the new value from PREVIOUS while signers still hold it. Every verifier
        took both values before the swap (its gate), so each signer authenticates on either throughout. A stage changed
        no signer and a clear or trim removed a value nobody signs with; neither has anything to undo, and the unit's
        recovery repeats the pickups."""
        failed, self.failed_steps = self.failed_steps, []
        if not failed:
            return
        swaps = []
        for unit, outcome, step in failed:
            if step["action"] != "dual-key-swap":
                outcome.reason += f"; {step['action']} leaves nothing to roll back"
                continue
            if unit.credential.overlap:
                outcome.reason += f"; not rolled back: overlap {unit.credential.overlap}: some keys die at the swap"
                self._retry_swap(unit, outcome, step)
                continue
            try:
                self._check_budget()
                if stop := kill_switch_stop(fresh=True):
                    raise RotationError(stop)
                pair = {unit.location, dual_key.previous_of(unit.location)}
                if reach_blocked(
                    self.ctx,
                    unit,
                    check := Outcome(unit.label, unit.env, "stopped"),
                    lambda pair=pair: pair,
                    infisical_write=True,
                ):
                    raise RotationError(check.reason)
                result = dual_key.attempt(
                    self.ctx,
                    unit.credential,
                    "swap",
                    unit.location,
                    True,
                    defer=True,
                )
                if result.pending is None:
                    raise RotationError(result.reason)
                swaps.append((unit, outcome, result.pending))
            except Exception as error:
                outcome.reason += f"; not rolled back: {describe(error)}"
        results = (
            dual_key.commit(self.ctx, [pending for _, _, pending in swaps])
            if swaps
            else []
        )
        for (unit, outcome, _), result in zip(swaps, results):
            if isinstance(result, Exception):
                outcome.reason += f"; rollback failed: {describe(result)}"
                if isinstance(result, WrittenError):
                    self.halt(f"{unit.label}: rollback half-written: {describe(result)}")
                continue
            outcome.actions.append("rolled back")
            time.sleep(unit.credential.sync_wait_s)
            self._confirm_swap_back(unit, outcome)
        self._require_health(
            [
                (u, {u.location, dual_key.previous_of(u.location)})
                for u, _, _ in failed
            ]
        )

    def _retry_swap(self, unit: Unit, outcome: Outcome, step: dict) -> None:
        """A failed swap that cannot go back, as `_retry_forward` for a plain write: one more round of its deploys and
        pickups, and the kill switch when that fails too, since signers may hold a key some verifiers dropped."""
        if self.unreleased.get(unit.label):
            self.halt(
                f"{unit.label}: the swap cannot go back and its {self._release_titles(unit)} release failed"
            )
            return
        pair = {unit.location, dual_key.previous_of(unit.location)}
        self._redeploy_landed([(unit, pair, datetime.fromisoformat(step["ts"]))])
        try:
            failed = self.after_dual_key_step(unit, pair, wrote=True)
        except (NextStepLater, PickupPending) as error:
            outcome.reason += f"; retry left for a later pass: {describe(error)}"
            return
        except BudgetStop as error:
            at_deadline(outcome, error)
            return
        if failed:
            self.halt(f"{unit.label}: the swap cannot go back and its deploys or pickups failed again")
        else:
            record_pickup(self.ctx, unit, step)
            recovered(outcome)

    def _confirm_swap_back(self, unit: Unit, outcome: Outcome) -> None:
        last = dual_key.last_step(unit.location)
        pair = {unit.location, dual_key.previous_of(unit.location)}
        try:
            if self.after_dual_key_step(unit, pair, wrote=True):
                outcome.reason += "; the rollback's pickups failed too, recovery retries"
            else:
                record_pickup(self.ctx, unit, last)
        except (NextStepLater, PickupPending, BudgetStop) as error:
            outcome.reason += f"; rollback pickup left for a later pass: {error}"

    def _require_health(
        self, steps: list[tuple[Unit, set[Location]]], plain: bool = False
    ) -> None:
        """Prod's health URLs once a rollback is over. Only a URL still failing stops the window: a rerun deploy that
        failed on a healthy service leaves it running the value it already had."""
        try:
            reached = Reached()
            for unit, rotated in steps:
                reached |= self._reached(
                    unit.credential, rotated, plain and keeps_old_value(unit.credential)
                )
            broken = self._health(reached, None)
        except BudgetStop:
            return
        except Exception as error:
            self.notes.append(f"prod health unread after the rollback: {describe(error)}")
            return
        if broken:
            why = f"prod health still failing after the rollback: {'; '.join(broken.values())}"
            self.health_failures.append(why)
            self.halt(why)

    def halt(self, why: str) -> None:
        """The window's stops (a half-written write, prod still unhealthy after a rollback, a forward-only unit whose
        retry failed too) reach every lane at once."""
        self.halted = self.halted or why
        stop_every_lane(why)
        pause_prod(why)

    def _pickups(self, credentials: list[Credential]) -> None:
        """One credential's pickups, or several credentials' in shared groups
        (`pickup.batches`), so a deploy any of them can share runs once."""
        if len(credentials) > 1:
            pickup.perform_groups(
                self.ctx, pickup.batches(credentials), deadline=self.stop_at
            )
        else:
            pickup.perform(self.ctx, credentials[0], deadline=self.stop_at)

    def after_dual_key_step(
        self,
        unit: Unit,
        rotated: set[Location],
        wrote: bool,
        before_step: bool = False,
        recovering: bool = False,
    ) -> bool:
        """A signer may advance only after every verifier has picked up the preceding write. With `before_step` the
        cutover is read once, not polled: nothing was written for the step yet, its deploys and pickups just ran, and
        consumers only PENDING then raise PickupPending, leaving the step for a later pass instead of failing it. With
        `recovering` (a step an earlier pass wrote) the cutover is checked as usual, and consumers still only PENDING
        after the wait raise PickupPending too. After a prod stage that wait is only the soak remainder (`_cutover_wait`),
        and consumers still only PENDING raise PickupPending whether or not the stage was this pass's."""
        later = None
        try:
            self._check_budget()
            last = dual_key.last_step(unit.location)
            self.step_start = (
                datetime.fromisoformat(last["ts"]) if last else self.ctx.now()
            )
            failed = bool(self.after_step(unit, rotated, wrote))
            for env in () if nonprod(unit) else env_order():
                done, failures = self.deploy_env(env)
                self.deploys += done + [f"FAILED {line}" for line in failures]
            failed |= self._deploy_failed(unit.label)
            self.roll_back_failed_deploys()
            if failed:
                return True
            self._check_budget()
            if not before_step and not nonprod(unit):
                later = self._next_step_later(unit, last)
            once = bool(later) or before_step
            drain = last is None or last["action"] != "dual-key-stage"
            decision = self._cutover_wait(
                unit, self.step_start, poll=not once, drain=drain
            )
            if once and not decision.allowed and not decision.waiting:
                # An UNKNOWN consumer the soak does not cover is not a pickup in progress: take the full check and its failure path.
                later = None
                decision = self._cutover_wait(unit, self.step_start, drain=drain)
            if decision.allowed:
                return False
            if decision.next_run and not before_step and not nonprod(unit):
                later = "a next-run consumer has not run yet"
            if later:
                self.notes.append(
                    f"{unit.label}: {later}; {READ_ONCE}: {decision.reason}"
                )
            elif nonprod(unit):
                self.notes.append(f"{unit.label}: {NOT_PICKED_UP}: {decision.reason}")
                return True
            elif not ((before_step or recovering or not drain) and decision.waiting):
                self.notes.append(f"{unit.label}: pickup failed: {decision.reason}")
                return True
        except Exception as error:
            if isinstance(error, BudgetStop):
                self.budget_cut.add(unit.label)
                if not nonprod(unit):
                    raise
            line = f"{unit.label}: dual-key pickup check failed: {describe(error)}"
            (self.notes if nonprod(unit) else self.health_failures).append(line)
            return True
        if later:
            raise NextStepLater(later)
        raise PickupPending(decision.reason)

    def _next_step_later(self, unit: Unit, last: dict | None) -> str | None:
        """A bounded prod pass leaves post-swap pickup checks to the next eligible pass before any further write.
        A stage must finish its verifier pickup before the signer may swap."""
        if last is None or last["action"] == "dual-key-stage":
            return None
        if self.retirement_pass:
            return f"its pickup is checked again in the next run of {RETIREMENT_PASS}"
        if self.stop_at is None:
            return None
        later = retirement_pass_of(unit, self.step_reach)
        if last["action"] != "dual-key-swap":
            if later == NEXT_WINDOW:
                return "its pickup is checked again before the next stage"
            return f"its pickup is checked again in {RETIREMENT_PASS} and before the next stage"
        if unit.credential.keep_previous == 1:
            return "the stage replacing the swapped-out value runs once the previous value's lifetime is over"
        return f"the step after the swap runs in {later}"

    def _cutover_wait(
        self, unit: Unit, since: datetime, poll: bool = True, drain: bool = True
    ):
        """Polls up to deploy_timeout_s, or past the step's pickup drain when that ends before the window's stop;
        without `poll`, or for a dev or staging unit whose pickup comes only after the pass (`_picked_up_later`), one
        read. Without `drain` (after a stage) old instances may still be finishing (`pickup.status`), and a prod unit
        waits only for the soak remainder: any other reading that does not open the gate returns at once. While only
        the soak holds the gate, the next read waits for the soak to end (`cutover.soak_left`). The first read may reuse
        the round's deploy-state reads (`shared_reads`); every later one is live. Store readers that receive none of
        the last step's writes read cut over (`cutover.evaluate`)."""

        written = dual_key.step_wrote(dual_key.last_step(unit.location))

        def soaked() -> bool:
            return self.ctx.now() - since >= unit.credential.soak

        reads = 0

        def read():
            nonlocal reads
            if reads:
                shared_reads.invalidate()
            reads += 1
            statuses = cutover.evaluate(
                unit.credential,
                self.ctx.store,
                self.ctx.signals,
                since,
                {unit.location, dual_key.previous_of(unit.location)},
                drain=drain,
                written=written,
            )
            return statuses if nonprod(unit) else cutover.prod_only(statuses)

        if not poll or (nonprod(unit) and self._picked_up_later(unit)):
            return cutover.gate(read(), soaked())
        drain_s = 0.0
        drained_at = drain and pickup.drained_at(unit.credential, since)
        if drained_at and (not self.stop_at or drained_at < self.stop_at):
            drain_s = (drained_at - self.ctx.now()).total_seconds() + CLOUD_RUN_MARGIN_S
            if self.stop_at:
                drain_s = min(drain_s, (self.stop_at - self.ctx.now()).total_seconds())

        def soak_left(statuses) -> float | None:
            return cutover.soak_left(
                statuses, since + unit.credential.soak, self.ctx.now()
            )

        def in_progress(statuses) -> bool:
            decision = cutover.gate(statuses, soaked())
            if decision.allowed or decision.next_run:
                return False
            return drain or nonprod(unit) or soak_left(statuses) is not None

        statuses = self._wait(read, in_progress, drain_s, settles_in=soak_left)
        self._check_budget()
        return cutover.gate(statuses, soaked())

    def _picked_up_later(self, unit: Unit) -> bool:
        """Whether a dev or staging unit waits on a pickup or a manual-sync deploy, which run only in `finish_nonprod`."""
        with self._debts:
            owed = any(
                unit.label in debt.units
                for due in self.nonprod_due.values()
                for debt in due.values()
            )
        return owed or bool(pickup.targets(unit.credential))

    def can_share(self, units: list[Unit]) -> bool:
        """Whether dual-key units may share each step's write and pickups: their pickups merge and their reach reads.
        A manual sync they share is no obstacle: one request writes them all, so the first unit's check
        deploys what every one of them owes (`_owe_deploys`)."""
        return pickup.batchable([unit.credential for unit in units]) and all(
            self._reach(unit) is not None for unit in units
        )

    def _reach(self, unit: Unit) -> list[dict] | None:
        """The Secret Syncs reaching a dual-key unit's pair or a plain unit's locations, read once per window; None
        when unreadable."""
        if id(unit) not in self.reach:
            try:
                self._keep_reach(
                    unit,
                    cutover.reaching_syncs(
                        self.ctx.store, unit.credential.id, reach_locations(unit)
                    ),
                )
            except Exception as error:
                self._keep_reach(unit, error)
        return self.reach[id(unit)]

    def _keep_reach(self, unit: Unit, found: list[tuple[dict, set]] | Exception) -> None:
        if isinstance(found, Exception):
            self.notes.append(
                f"{unit.label}: pickups not shared, Secret Sync reach unreadable: {describe(found)}"
            )
            self.reach[id(unit)] = None
        else:
            self.reach[id(unit)] = [sync for sync, _ in found]

    def _read_reach(self, units: list[Unit]) -> None:
        """Every unit's `_reach` not read yet, from one read of the syncs and the reach map's folders; when that read
        fails outright each unit is left to `_reach`."""
        unread = [unit for unit in units if id(unit) not in self.reach]
        if not unread:
            return
        started = time.monotonic()
        try:
            found = cutover.reaching_syncs_each(
                self.ctx.store,
                [(unit.credential.id, reach_locations(unit)) for unit in unread],
            )
        except Exception as error:
            progress(f"reach for {len(unread)} units not read at once, each unit reads its own: {describe(error)}")
            return
        for unit, reached in zip(unread, found):
            self._keep_reach(unit, reached)
        progress(f"reach read for {len(unread)} units in {time.monotonic() - started:.1f}s")

    def holds(
        self, unit: Unit, every_sync: bool = False, turns: bool = True
    ) -> set[tuple] | None:
        """What must not run beside this unit: its deploys and deploy-state reads (`retirement_resources`, without
        `turns` less what takes turns per resource) and its manual Secret Syncs, or with `every_sync` all of them.
        None when it cannot be read."""
        resources = retirement_resources(unit.credential, turns)
        reach = self._reach(unit)
        if resources is ALONE or reach is None:
            return None
        return resources | {
            ("sync", sync["name"])
            for sync in reach
            if every_sync or not follows_writes(sync)
        }

    def nonprod_beside_prod(self, units: list[Unit]) -> tuple[list[Unit], list[Unit]]:
        """Dev and staging units free to run beside the prod lane, and those to run after it: a unit sharing a deploy
        or manual Secret Sync with a prod unit (two credentials whose staging values deploy one staging service)
        would cut across prod's pickup, and one whose reach cannot be read might. A deploy that only pickups taking
        turns per resource (`pickup.Admission`) share is no obstacle: each deliver and verify read waits its turn."""
        self._read_reach(units)
        prod = [self._both_holds(unit) for unit in units if not nonprod(unit)]
        beside, after = [], []
        for unit in filter(nonprod, units):
            mine = self._both_holds(unit)
            free = None not in mine and not any(
                cut is None or cut for cut in (_cut(mine, theirs) for theirs in prod)
            )
            (beside if free else after).append(unit)
        return beside, after

    def _both_holds(self, unit: Unit) -> tuple[set[tuple] | None, set[tuple] | None]:
        return self.holds(unit), self.holds(unit, turns=False)

    def cuts_across(self, unit: Unit, other: Unit) -> set[tuple] | None:
        """What `unit` shares with `other` that keeps it from running beside it: a deploy or manual Secret Sync, unless
        both take turns on it (`pickup.Admission`); None when either cannot be read."""
        return _cut(self._both_holds(unit), self._both_holds(other))

    def lanes(self, groups: list[list[Unit]]) -> list[list[list[Unit]]]:
        """Dual-key groups that may run side by side, a lane each. Groups touching a common deploy or deploy-state
        read (`retirement_resources`) or a common manual Secret Sync share a lane and run one after another, in order;
        a group whose resources or reach cannot be read puts every group in one lane."""
        held = []
        for group in groups:
            found: set[tuple] = set()
            for unit in group:
                unit_holds = self.holds(unit)
                if unit_holds is None:
                    return [groups] if groups else []
                found |= unit_holds
            held.append(found)
        lanes: list[tuple[set[tuple], list[list[Unit]]]] = []
        for group, found in zip(groups, held):
            merged: tuple[set[tuple], list[list[Unit]]] = (set(found), [group])
            for lane in [lane for lane in lanes if lane[0] & found]:
                merged[0].update(lane[0])
                merged[1].extend(lane[1])
                lanes.remove(lane)
            merged[1].sort(key=lambda member: groups.index(member))
            lanes.append(merged)
        lanes.sort(key=lambda lane: groups.index(lane[1][0]))
        return [lane[1] for lane in lanes]

    def wave_pickups(self, waves: list[list[Unit]]) -> list[dict[str, str]]:
        """Each wave's pickups ahead of its units' own checks, and why each credential's failed: a wave of several
        credentials runs each deploy they share once (`pickup.perform_each`), and when several prod lanes have a wave,
        every wave's pickups run side by side so one lane's deploys never wait for another's. The manual deploys
        prod owes run beside them (`deploy_env`), so the units' checks find them done. A lone
        single-credential wave owing no such deploy runs its pickups in its own check; dev and staging pickups wait for
        `finish_nonprod`."""
        failures: list[dict[str, str]] = [{} for _ in waves]
        prod = []
        for index, units in enumerate(waves):
            credentials = list(
                {unit.credential.id: unit.credential for unit in units}.values()
            )
            if nonprod(units[0]):
                if len(credentials) > 1:
                    self.defer_pickups(credentials)
                continue
            prod.append((index, credentials))
        self._owe_wave_deploys([unit for index, _ in prod for unit in waves[index]])
        deploying = bool(prod) and self.execute and self.has_deploys()
        running = [
            (index, credentials)
            for index, credentials in prod
            if len(credentials) > 1 or len(prod) > 1 or deploying
        ]
        if not running:
            return failures

        def perform(credentials: list[Credential]) -> dict[str, Exception]:
            return self._pickup_failures(
                [pickup.prod_part(credential) for credential in credentials]
            )

        flush = None
        try:
            self._check_budget()
            workers = len(running) + deploying
            with futures.ThreadPoolExecutor(workers) as pool:
                if deploying:
                    flush = pool.submit(self.deploy_env, installation.prod_environment())
                jobs = [
                    (index, credentials, pool.submit(perform, credentials))
                    for index, credentials in running
                ]
            results = [
                (index, credentials, job.exception() or job.result())
                for index, credentials, job in jobs
            ]
        except BudgetStop as error:
            results = [(index, credentials, error) for index, credentials in running]
        undeployed: dict[str, str] = {}
        if flush is not None:
            done, failed = flush.result()
            self.deploys += done + [f"FAILED {line}" for line in failed]
            with self._debts:
                for line, labels in self.failed_debts:
                    undeployed.update(dict.fromkeys(labels, line))
            self.roll_back_failed_deploys()
        for index, credentials, result in results:
            if isinstance(result, BudgetStop):
                self.budget_cut.update(unit.label for unit in waves[index])
            found = (
                dict.fromkeys((credential.id for credential in credentials), result)
                if isinstance(result, Exception)
                else result
            )
            failures[index] = {name: describe(error) for name, error in found.items()}
            kind = "shared pickups" if len(credentials) > 1 else "pickups"
            self.health_failures += [
                f"{unit.label}: {kind} failed: {failures[index][unit.credential.id]}"
                for unit in waves[index]
                if unit.credential.id in failures[index]
            ]
            for unit in waves[index]:
                if unit.label in undeployed:
                    failures[index].setdefault(
                        unit.credential.id, f"deploy failed: {undeployed[unit.label]}"
                    )
        return failures

    def _owe_wave_deploys(self, units: list[Unit]) -> None:
        """The manual-sync deploys these prod dual-key units' last steps owe, recorded before their checks so the wave
        can run them; each check owes again only what no live deploy has delivered since (`_owe_deploys`)."""
        for unit in units:
            last = dual_key.last_step(unit.location)
            if last is None:
                continue
            try:
                self._owe_deploys(
                    unit,
                    {unit.location, dual_key.previous_of(unit.location)},
                    datetime.fromisoformat(last["ts"]),
                    old_stays_valid=keeps_old_value(unit.credential),
                )
            except Exception as error:
                progress(f"{unit.label}: deploys left to its check: {describe(error)}")

    def _owe_deploys(
        self,
        unit: Unit,
        rotated: set[Location],
        since: datetime,
        *,
        recover: bool = False,
        first_synced: dict[str, datetime] | None = None,
        old_stays_valid: bool = False,
    ) -> bool:
        """A debt to a dev or staging service waits for `finish_nonprod`, whichever unit owes it; prod debts never do.
        Recovery and a dual-key step owe nothing a live deploy already delivered: a step's units share one write, so
        the first one's deploy serves the rest."""
        deferred = False
        for sync, _ in cutover.reaching_syncs(
            self.ctx.store, unit.credential.id, rotated, old_stays_valid
        ):
            destination = cutover.deploy_destinations().get(sync.get("destination"))
            if destination is None or destination.follows_writes(sync):
                continue
            target = sync["destination_config"][destination.config_key]
            key = destination.debt_key(target)
            deferred = True
            if (
                (recover or unit.location is not None)
                and cutover.sync_status(
                    sync,
                    since,
                    self.ctx.signals,
                    first_synced=(first_synced or {}).get(sync["name"]),
                )[0]
                == cutover.Cutover.CUT_OVER
            ):
                continue
            env = sync["env"]
            due = self.nonprod_due if env != installation.prod_environment() else self.deploy_due
            with self._debts:
                owed = due[env].setdefault(key, OwedDeploy(destination.name, target))
                owed.syncs[sync["name"]] = max(
                    since, owed.syncs.get(sync["name"], since)
                )
                owed.units.add(unit.label)
        return deferred

    def has_deploys(self) -> bool:
        return any(self.deploy_due.values())

    def recover_deploys(self, unit: Unit) -> None:
        """Rebuild unfulfilled pickup debts from durable propagations after a runner restart."""
        for pending in state.pending_propagations(unit.credential.id):
            if pending.get("incomplete"):
                continue
            since = cutover.parse_time(
                pending.get("rolled_back_at") or pending["propagated_at"]
            )
            rotated = runner.rotated_set(unit.credential, pending)
            self._owe_deploys(
                unit,
                rotated,
                since,
                recover=True,
                first_synced=state.first_synced(pending),
            )
            if any(loc.env == installation.prod_environment() for loc in rotated):
                reached = self._reached(unit.credential, rotated)
                failures = self._health(
                    reached, since, serving={target: {unit.label} for target in reached.targets}
                )
                if failures:
                    raise RotationError("; ".join(failures.values()))
                self.provider_health[unit.label] = unit.credential

    def _floors(self, owed: OwedDeploy) -> dict[str, datetime]:
        with self._debts:
            return dict(owed.syncs)

    def _deploy_failed(self, label: str) -> bool:
        """Whether a deploy the unit is owed failed or waits on a broken image this window."""
        with self._debts:
            return any(
                label in served
                for _, served in [*self.failed_debts, *self.broken_images.values()]
            )

    def _mark_broken(self, key: str, line: str, units: set[str]) -> None:
        """The units of a broken image's debt fail their checks and, unless written this window, sit out their revoke."""
        with self._debts:
            self.broken_images.setdefault(key, (line, set()))[1].update(units)
            self.sitting_out.update(
                (unit, line) for unit in units if unit not in self.wrote
            )

    def _failed_deploy(self, due: dict[str, OwedDeploy], key: str, line: str) -> None:
        """One service's deploy failed: the units it serves answer for it (`roll_back_failed_deploys`), and the debts
        of other services still flush. The next window's recovery re-owes it."""
        with self._debts:
            self.failed_debts.append((line, due.pop(key).units))

    def _settle_debt(
        self, due: dict[str, OwedDeploy], key: str, delivered: dict[str, datetime]
    ) -> None:
        """A write that landed during the deploy keeps its debt for the next flush."""
        with self._debts:
            if due[key].syncs == delivered:
                del due[key]

    def _synced_since(self, owed: OwedDeploy) -> datetime | None:
        """When the debt's last sync completed, once every one of its syncs succeeded after its write; else None."""
        destination = cutover.deploy_destinations()[owed.destination]
        floors = self._floors(owed)

        def synced(syncs: dict[str, dict]) -> bool:
            return bool(floors) and all(
                (s := syncs.get(name))
                and s.get("destination") == owed.destination
                and (s.get("destination_config") or {}).get(destination.config_key)
                == owed.target
                and not destination.follows_writes(s)
                and s.get("status") == "succeeded"
                and s.get("last_synced_at")
                and cutover.parse_time(s["last_synced_at"]) > floor
                for name, floor in floors.items()
            )

        syncs = self._wait(
            lambda: {s["name"]: s for s in self.ctx.store.syncs()},
            lambda syncs: not synced(syncs),
            timeout="sync_timeout_s",
        )
        if not synced(syncs):
            return None
        return max(cutover.parse_time(syncs[name]["last_synced_at"]) for name in floors)

    def deploy_env(
        self, env: str, *, nonprod_writes: bool = False
    ) -> tuple[list[str], list[str]]:
        """Flush the environment's writes once per destination; a failed one is answered for by the units it serves
        (`failed_debts`), unless its image is broken (`broken_images`), which stays owed. A non-prod write's
        deploy is triggered once its sync landed and not awaited; the next window re-owes it unless it went live. One flush at a time, since prod lanes checking side by side share the debts;
        dev and staging writes' debts flush on their own lock, so neither waits for the other's deploys."""
        with self._nonprod_deploy_lock if nonprod_writes else self._deploy_lock:
            return self._deploy_env(env, nonprod_writes)

    def _deploy_env(
        self, env: str, nonprod_writes: bool
    ) -> tuple[list[str], list[str]]:
        """Prod's owed deploys of different services run side by side; dev and staging deploys are only triggered."""
        due = self.nonprod_due if nonprod_writes else self.deploy_due
        done, failures = [], []
        with self._debts:
            flushing = sorted(due[env].items())
        if nonprod_writes or len(flushing) < 2:
            results = []
            for key, owed in flushing:
                results.append(self._deploy_owed(env, due, key, owed, nonprod_writes))
                if results[-1][2]:
                    break
        else:
            with futures.ThreadPoolExecutor(min(len(flushing), retire_workers())) as pool:
                results = list(
                    pool.map(
                        lambda item: self._deploy_owed(env, due, *item, False), flushing
                    )
                )
        for deployed, failed, _ in results:
            done += deployed
            failures += failed
        if self.execute and not nonprod_writes:
            with self._debts:
                owing = {
                    unit
                    for env_due in self.deploy_due.values()
                    for owed in env_due.values()
                    for unit in owed.units
                }
            for label, credential in list(self.provider_health.items()):
                if label in owing:
                    continue
                del self.provider_health[label]
                try:
                    self.health_ok += build(credential, self.ctx).health()
                except Exception as error:
                    line = f"{label}: {describe(error)}"
                    failures.append(line)
                    with self._debts:
                        self.failed_debts.append((line, {label}))
        return done, failures

    def _deploy_owed(
        self,
        env: str,
        due: dict[str, dict[str, OwedDeploy]],
        key: str,
        owed: OwedDeploy,
        nonprod_writes: bool,
    ) -> tuple[list[str], list[str], bool]:
        """One owed deploy: (done lines, failure lines, whether the flush ends here)."""
        done: list[str] = []
        failures: list[str] = []
        signals = self.ctx.signals
        destination = cutover.deploy_destinations()[owed.destination]
        label = f"{owed.destination} {owed.target} ({', '.join(sorted(self._floors(owed)))})"
        if key in self.broken_images:
            self._mark_broken(key, self.broken_images[key][0], set(owed.units))
            return done, failures, False
        if stop := kill_switch_stop():
            done.append(f"stopped before deploying {label}, still owed: {stop}")
            return done, failures, True
        try:
            self._check_budget()
            delivered = self._floors(owed)
            since = max(delivered.values())
            label = destination.label(signals, owed.target)
            if not self.execute:
                done.append(f"would deploy {label}")
                return done, failures, False
            since, delivered = destination.start(self, owed, since, delivered)
            synced_at = self._synced_since(owed)
            if synced_at is None:
                line = f"{label}: its syncs did not succeed after the write; not deployed"
                failures.append(line)
                if not nonprod_writes:
                    self._failed_deploy(due[env], key, line)
                return done, failures, False
            self._check_budget()
            if nonprod_writes:
                done.append(destination.trigger(signals, owed.target, label))
                self._settle_debt(due[env], key, delivered)
                return done, failures, False
            progress(f"deploying {label}")
            done.append(destination.deploy(self, owed, since, label, synced_at))
            if env == installation.prod_environment():
                broken = self._health(
                    Reached({(owed.destination, owed.target)}), None
                )
                if broken:
                    line = "; ".join(broken.values())
                    failures.append(line)
                    self._failed_deploy(due[env], key, line)
                    return done, failures, False
            self._settle_debt(self.deploy_due[env], key, delivered)
        except BrokenImage as error:
            line = f"{label}: {error}; still owed, no more deploys to it this window"
            failures.append(line)
            self._mark_broken(key, line, set(owed.units))
        except BudgetStop as error:
            self.budget_cut.add(f"deploys {env}")
            self.deadline_stop = self.deadline_stop or error
            failures.append(f"{label}: {type(error).__name__}: {str(error)[:200]}")
            return done, failures, not nonprod_writes
        except Exception as error:
            line = f"{label}: {describe(error)[:200]}"
            failures.append(line)
            if not nonprod_writes:
                self._failed_deploy(due[env], key, line)
        return done, failures, False

    def defer_pickups(self, credentials: list[Credential]) -> None:
        """Each credential's pickups run once, in the first group (a shared batch) that queued it, and not again in
        this window unless it wrote after they started."""
        queued = {c.id for group in self.nonprod_pickups for c in group}
        fresh = [
            c for c in credentials if c.id not in queued and not self._ran_since_write(c)
        ]
        if any(pickup.targets(c) for c in fresh):
            self.nonprod_pickups.append(fresh)

    def _ran_since_write(self, credential: Credential) -> bool:
        ran = self.nonprod_ran.get(credential.id)
        if ran is None:
            return False
        written = pickup._since(credential)
        return written is None or written <= ran

    def finish_nonprod(self) -> str | None:
        """Dev and staging deploys and pickups, in their own lane; a failure is a note, and the next window re-owes
        the deploy and reruns the pickup while no receipt or live deploy lets the revoke gate pass. A set or unreadable
        kill switch ends the phase and is returned as the lane's stop."""
        pickups, self.nonprod_pickups = self.nonprod_pickups, []
        if not pickups and not any(self.nonprod_due.values()):
            return None
        for env in env_order():
            if not self.nonprod_due[env]:
                continue
            if stop := kill_switch_stop():
                return stop
            done, failures = self.deploy_env(env, nonprod_writes=True)
            self.deploys += done
            self.notes += [f"non-prod deploy left owed: {line}" for line in failures]
        for credentials in pickups:
            if stop := kill_switch_stop():
                return stop
            names = ", ".join(credential.id for credential in credentials)
            try:
                self._check_budget()
                progress(f"dev and staging pickups: {names}")
                started = self.ctx.now()
                self.nonprod_ran.update((c.id, started) for c in credentials)
                self._pickups(credentials)
                self.deploys.append(f"ran pickups for {names}")
            except Exception as error:
                self.notes.append(
                    f"{names}: non-prod pickups left for the next window: {describe(error)}"
                )
        return kill_switch_stop()

    def flush_deploys(self) -> str | None:
        """A deadline cut ends the window without the kill switch, leaving the debt owed for the next window."""
        cut = None
        for env in env_order():
            done, failures = self.deploy_env(env)
            self.deploys += done + [f"FAILED {line}" for line in failures]
            if f"deploys {env}" in self.budget_cut:
                cut = f"{AT_DEADLINE}: deploys {env} still owed"
                break
        self.roll_back_failed_deploys()
        if cut:
            self.timed_out = True
        return cut


def pickup_config_refusal(
    unit: Unit, execute: bool, deploys: list[str]
) -> Outcome | None:
    """An invalid pickup configuration blocks the unit before it writes, and stops its pending dual-key rotation."""
    try:
        planned = pickup.targets(unit.credential)
    except RotationError as error:
        last = dual_key.last_step(unit.location) if unit.location else None
        pending = execute and dual_key.rotation_pending(unit.credential, last)
        return Outcome(
            unit.label,
            unit.env,
            "stopped" if pending else "blocked",
            reason=str(error),
        )
    if not execute:
        deploys += [
            f"would run {target['kind']} after a write for {unit.label}"
            for target in planned
        ]
    return None


def share_groups(window: Window, duals: list[Unit], execute: bool) -> list[list[Unit]]:
    """An env's dual-key units in groups that can share pickups (`Window.can_share`); a dry run keeps each alone."""
    groups: list[list[Unit]] = []
    taken: set[int] = set()
    for unit in duals:
        if id(unit) in taken:
            continue
        group = [unit]
        for other in duals if execute else []:
            if (
                id(other) not in taken
                and other is not unit
                and window.can_share(group + [other])
            ):
                group.append(other)
        taken |= {id(member) for member in group}
        groups.append(group)
    return groups


@shared_reads.round_()
def start_dual_keys(
    ctx: Context,
    window: Window,
    group: list[Unit],
    lane: int,
    execute: bool,
    today: dt.date,
    steps: list[tuple[Unit, Outcome]],
    deploys: list[str],
    live: list[list],
) -> tuple[str | None, bool]:
    """Starts a group's units, each up to its first write or its outcome, only clears and trims in the retirement
    pass, their checks before a step and first gates sharing one round of deploy-state reads (`shared_reads.round_`);
    (stopped, pause) when the kill switch stops the window."""
    for unit in group:
        if stopped := kill_switch_stop():
            leave_for_recovery(live, stopped)
            return stopped, False
        window.step_start = ctx.now()
        refusal = pickup_config_refusal(unit, execute, deploys)
        if refusal is not None:
            steps.append((unit, refusal))
            continue
        dual = advance_dual_key(
            ctx,
            unit,
            execute,
            today,
            window.after_dual_key_step,
            window.stop_at,
            retire_only=window.retirement_pass,
        )
        item = [unit, dual, None, lane]
        item[2] = resume(item[1])
        live.append(item)
        if isinstance(item[2], Outcome) and item[2].stop:
            break
    return None, False


def run_dual_keys(
    ctx: Context,
    window: Window,
    lanes: list[list[list[Unit]]],
    execute: bool,
    today: dt.date,
    steps: list[tuple[Unit, Outcome]],
    deploys: list[str],
    start_until: datetime | None = None,
) -> tuple[str | None, bool]:
    """Groups of dual-key units that can share pickups, a lane's groups one after another and the lanes side by side
    (`Window.lanes`): `settle` sends every pending write together and runs each group's step pickups once for all of
    its units, and no group starts at or after `start_until`. In the retirement pass the lanes' groups start side by
    side, so their checks before writing overlap. Returns (stopped, pause) like the main loop."""
    queued = [list(lane) for lane in lanes]
    live: list[list] = []
    stopped, pause = None, False

    def start_lane(
        lane: int, started: list[list], refused: list
    ) -> tuple[str | None, bool]:
        result: tuple[str | None, bool] = (None, False)
        groups = queued[lane]
        while (
            not result[0]
            and groups
            and (start_until is None or ctx.now() < start_until)
            and all(
                isinstance(item[2], Outcome)
                for item in live + started
                if item[3] == lane
            )
        ):
            result = start_dual_keys(
                ctx,
                window,
                groups.pop(0),
                lane,
                execute,
                today,
                refused,
                deploys,
                started,
            )
        return result

    def refill() -> str | None:
        nonlocal stopped, pause
        if any(isinstance(item[2], Outcome) and item[2].stop for item in live):
            return stopped
        lanes_due = [
            lane
            for lane, groups in enumerate(queued)
            if groups
            and all(isinstance(item[2], Outcome) for item in live if item[3] == lane)
        ]
        if not window.retirement_pass or len(lanes_due) < 2:
            for lane in lanes_due:
                if stopped:
                    break
                stopped, pause = start_lane(lane, live, steps)
            return stopped
        # The hourly pass's lanes share no deploy, so their checks before writing run side by side.
        starts = [(lane, [], []) for lane in lanes_due]
        with futures.ThreadPoolExecutor(min(len(starts), retire_workers())) as pool:
            results = list(pool.map(lambda start: start_lane(*start), starts))
        for (_, started, refused), result in zip(starts, results):
            live.extend(started)
            steps.extend(refused)
            if result[0] and not stopped:
                stopped, pause = result
        if stopped:
            leave_for_recovery(live, stopped)
        return stopped

    stop = settle(ctx, window, live, refill)
    steps.extend((item[0], outcome_of(item[2])) for item in live)
    if stop is not None and not stopped:
        stopped, pause = f"{stop.label}: {stop.reason}", stop.pause
        window.timed_out = window.timed_out or stop.reason.startswith(AT_DEADLINE)
    return stopped, pause


def run_group_by_group(
    ctx: Context,
    window: Window,
    duals: list[Unit],
    execute: bool,
    today: dt.date,
    steps: list[tuple[Unit, Outcome]],
    deploys: list[str],
) -> tuple[str | None, bool]:
    """Dev and staging dual-key groups one at a time (a dry run's prod too): a failing one is a note and the next
    still runs."""
    stopped, pause = None, False
    taken: set[int] = set()
    for group in share_groups(window, duals, execute):
        taken |= {id(member) for member in group}
        stopped, pause = run_dual_keys(
            ctx, window, [[group]], execute, today, steps, deploys
        )
        if (
            stopped
            and pause
            and nonprod(group[0])
            and went_on(window, [o for u, o in steps if id(u) in taken], stopped)
        ):
            stopped, pause = None, False
        if stopped:
            break
    return stopped, pause


FAILED_STATUSES = ("error", "blocked", "stopped")


def merge_pass(
    steps: list[tuple[Unit, Outcome]], again: list[tuple[Unit, Outcome]]
) -> None:
    """A later pass's outcomes over the earlier ones: its steps and writes join theirs, and a unit it found with
    nothing to do (not due, or nothing written, nothing to retry and nothing failed) keeps its earlier outcome."""
    for unit, outcome in again:
        earlier = next((index for index, (u, _) in enumerate(steps) if u is unit), None)
        if earlier is None:
            steps.append((unit, outcome))
            continue
        idle = not (
            outcome.actions
            or outcome.stop
            or outcome.retry_at
            or outcome.status in FAILED_STATUSES
        )
        if outcome.status == "not-due" or idle:
            continue
        before = steps[earlier][1]
        outcome.actions = before.actions + outcome.actions
        outcome.written = list(dict.fromkeys(before.written + outcome.written))
        steps[earlier] = (unit, outcome)


def writes_left(ctx: Context, unit: Unit, today: dt.date) -> int:
    """The day's writes a requeued unit still owes: its pipeline's next commands, plus the swap a stage brings."""
    commands = dual_key.next_commands(
        ctx.store, unit.credential, unit.location, today
    )
    return len(commands) + ("stage" in commands)


def sleep_until(ctx: Context, at: datetime) -> str | None:
    """Sleeps until `at`, reading the kill switch every KILL_SWITCH_READ_S; returns its stop if it is set first."""
    while (left := (at - ctx.now()).total_seconds()) > 0:
        if stopped := kill_switch_stop():
            return stopped
        time.sleep(min(left, KILL_SWITCH_READ_S))
    return None


def run_requeued(
    ctx: Context,
    window: Window,
    today: dt.date,
    steps: list[tuple[Unit, Outcome]],
    deploys: list[str],
) -> tuple[str | None, bool]:
    """Prod dual-key units whose step comes due later in this window (`Outcome.retry_at`: a keep-1 stage held back by
    the previous value's lifetime, a pickup still PENDING) run again once it is due, while the writes they still owe
    (`writes_left`), each with its pickups (`step_time.write_time`), fit before the stop; the rest wait for the next
    window. A kill switch set while it waits ends the wait (`sleep_until`)."""
    while True:
        queued = [outcome for _, outcome in steps if outcome.retry_at]
        if not queued:
            return None, False
        try:
            if window.step_reach is None:
                window.step_reach = cutover.step_reach(window.ctx.store)
        except RotationError as error:
            for outcome in queued:
                outcome.retry_at = None
                outcome.reason += (
                    f"; not retried, reach map unreadable: {describe(error)}"
                )
            return None, False
        for unit, outcome in steps:
            if outcome.retry_at and not step_time.fits(
                max(outcome.retry_at, ctx.now()),
                window.stop_at,
                writes_left(ctx, unit, today)
                * step_time.write_time([unit.credential], window.step_reach)[0],
            ):
                outcome.retry_at = None
                outcome.reason += "; not retried, its remaining steps would end past the window's stop"
        due = [(unit, outcome) for unit, outcome in steps if outcome.retry_at]
        if not due:
            return None, False
        if stopped := sleep_until(ctx, min(outcome.retry_at for _, outcome in due)):
            return stopped, False
        ready = []
        for unit, outcome in due:
            if outcome.retry_at <= ctx.now():
                outcome.retry_at = None
                ready.append(unit)
        again: list[tuple[Unit, Outcome]] = []
        stopped, pause = run_dual_keys(
            ctx,
            window,
            window.lanes(share_groups(window, ready, True)),
            True,
            today,
            again,
            deploys,
        )
        merge_pass(steps, again)
        if stopped:
            return deadline_of(window, again, stopped, pause)


def deadline_of(
    window: Window, again: list[tuple[Unit, Outcome]], stopped: str, pause: bool
) -> tuple[str, bool]:
    """A requeued write whose pickups the stop cut short ends at the deadline, unpaused: its old value is never
    revoked without a pickup receipt, so the next window's recovery finishes it."""
    stop = next((outcome for _, outcome in again if outcome.stop), None)
    if (
        not pause
        or stop is None
        or (
            stop.label not in window.budget_cut
            and not stop.reason.endswith(BUDGET_EXHAUSTED)
        )
    ):
        return stopped, pause
    at_deadline(stop, window.deadline_stop or BudgetStop(BUDGET_EXHAUSTED))
    window.timed_out = True
    return f"{stop.label}: {stop.reason}", False


def prepare_plain(
    ctx: Context,
    window: Window,
    unit: Unit,
    execute: bool,
    today: dt.date,
    retirement: tuple[bool, Outcome] | None,
) -> tuple[Outcome | None, "runner.Prepared | None", str | None]:
    """`prepare_credential` behind its own kill-switch read and `budget_refusal`, both read when the unit starts;
    (None, None, stop) when the switch stops it first."""
    if stopped := kill_switch_stop():
        return None, None, stopped
    if refusal := budget_refusal(ctx, unit, window.stop_at, today, retirement):
        return refusal, None, None
    started = time.monotonic()
    outcome, prepared = prepare_credential(
        ctx,
        unit,
        execute,
        today,
        window.after_step,
        retirement=retirement,
        deadline=window.stop_at,
    )
    window.mint_seconds[unit.label] = time.monotonic() - started
    return outcome, prepared, None


def give_back(outcome: Outcome, prepared, reason: str | None) -> bool:
    """Abandons a minted rotation that will not be written; True when the minted credential could not be given back
    (the outcome then stops)."""
    if reason:
        outcome.status, outcome.reason = "stopped", reason
        outcome.actions.append("rotate")
    if failures := runner.abandon(prepared):
        # The minted credential may still be live in the provider and nothing records it: stop for an operator.
        outcome.status, outcome.stop = "stopped", True
        outcome.reason = (
            f"{outcome.reason}; minted credential not given back: {'; '.join(failures)}"
        )
        return True
    return False


def collected(
    unit: Unit, job: "Outcome | futures.Future"
) -> tuple[Outcome, "runner.Prepared | None", str | None]:
    """A plain unit's `prepare_plain` result; a worker that raised outside `prepare_credential`'s own handling stops
    the window and sets the kill switch: nothing says what it minted."""
    if isinstance(job, Outcome):
        return job, None, None
    try:
        return job.result()
    except Exception as error:
        reason = f"retirement or mint failed: {describe(error)}"
        return (
            Outcome(unit.label, unit.env, "stopped", ["rotate"], reason, stop=True),
            None,
            None,
        )


class Recovery:
    """The prod lane's retirements (`retire_recovered`), running beside its mints. A unit mints once its own retirement
    ended (`await_retirement`), so retire-before-mint holds per credential. A write waits only for the running
    retirements it shares a deploy, deploy-state read or Secret Sync with (`split`): it could stale their revokes."""

    def __init__(
        self,
        ctx: Context,
        window: Window,
        units: list[Unit],
        today: dt.date,
        retirements: dict[str, tuple[bool, Outcome]],
    ) -> None:
        self.window = window
        self.turns = Turns()
        self.retirements = retirements
        self._units = units
        self._ended = {unit.label: threading.Event() for unit in units}
        self._thread = futures.ThreadPoolExecutor(1)
        self._job = self._thread.submit(self._retire, ctx, today)

    def _retire(self, ctx: Context, today: dt.date) -> tuple[str | None, bool]:
        try:
            return retire_recovered(
                ctx,
                self.window,
                self._units,
                today,
                self.retirements,
                self.turns,
                lambda unit: self._ended[unit.label].set(),
            )
        finally:
            for ended in self._ended.values():
                ended.set()

    def retiring(self, unit: Unit) -> bool:
        return unit.label in self._ended

    def await_retirement(self, unit: Unit) -> str | None:
        """Why this unit may not mint: the pass stopped before its retirement ran."""
        self._ended[unit.label].wait()
        if unit.label in self.retirements:
            return None
        return self.turns.halted() or "the recovery pass stopped first"

    def split(self, jobs: list[tuple]) -> tuple[list[tuple], list[tuple]]:
        """Plain units free to write now, and those to write once the pass has ended."""
        running = [unit for unit in self._units if not self._ended[unit.label].is_set()]
        if not running:
            return jobs, []
        held = [self.window.holds(unit, every_sync=True) for unit in running]
        if None in held:
            return [], jobs
        taken = set().union(*held)
        free, later = [], []
        for job in jobs:
            found = self.window.holds(job[0], every_sync=True)
            clear = found is not None and not found & taken and job[0] not in running
            (free if clear else later).append(job)
        return free, later

    def finish(self) -> tuple[str | None, bool]:
        try:
            return self._job.result()
        finally:
            self._thread.shutdown()


def start_plain(
    pool: futures.ThreadPoolExecutor,
    ctx: Context,
    window: Window,
    units: list[Unit],
    execute: bool,
    today: dt.date,
    retirements: dict[str, tuple[bool, Outcome]],
    deploys: list[str],
    recovery: Recovery | None = None,
) -> list[tuple]:
    """Starts an env's plain units, lowest risk first: up to `retire_workers()` retire and mint at once, each after its own
    kill-switch read and, in the prod lane, its own recovery retirement. Returns each unit with its refusal or job."""
    slots = threading.Semaphore(retire_workers())

    def prepare(unit: Unit):
        if recovery is not None and recovery.retiring(unit):
            if stopped := recovery.await_retirement(unit):
                return None, None, stopped
        with slots:
            return prepare_plain(
                ctx, window, unit, execute, today, retirements.get(unit.label)
            )

    jobs: list[tuple] = []
    try:
        for unit in units:
            refusal = pickup_config_refusal(unit, execute, deploys)
            jobs.append(
                (unit, refusal if refusal is not None else pool.submit(prepare, unit))
            )
    except BaseException as error:
        abandon_jobs(jobs, error)
        raise
    return jobs


def abandon_jobs(jobs: list[tuple], error: BaseException) -> None:
    for unit, job in jobs:
        _, prepared, _ = collected(unit, job)
        for failure in runner.abandon(prepared) if prepared else []:
            error.add_note(f"{unit.label}: {failure}")


def write_plain(
    ctx: Context,
    window: Window,
    jobs: list[tuple],
    steps: list[tuple[Unit, Outcome]],
    halted: str | None = None,
) -> tuple[str | None, bool]:
    """Takes `start_plain`'s outcomes in unit order. Every minted value is written in the fewest store writes
    (`runner.rotate_together`), so a sync several of them reach pushes and restarts its service once, and one batch of
    pickups and one health check follow. A unit whose mint failed writes nothing; a unit after one that stopped the
    window or read the switch set, or any unit once `halted`, gives its minted credential back unwritten, as it would
    not have been minted one at a time. Returns (stopped, pause) like the main loop."""
    stopped, pause = None, False
    prepared_units = [(unit, collected(unit, job)) for unit, job in jobs]
    pending: list[tuple[Unit, Outcome, runner.Prepared]] = []
    later: list[tuple[Unit, Outcome, runner.Prepared]] = []
    # Minted rotations are still written after a later unit's deadline stop, not after a pausing stop or the switch.
    drop = halt = halted
    for unit, (outcome, prepared, switched) in prepared_units:
        if halt is not None:
            if prepared is not None:
                later.append((unit, outcome, prepared))
            continue
        if switched:
            stopped = drop = halt = switched
            continue
        if prepared is not None:
            pending.append((unit, outcome, prepared))
            continue
        steps.append((unit, outcome))
        if outcome.stop and went_on_past(window, unit, outcome):
            continue
        if outcome.stop:
            stopped, pause = stop_of(window, outcome)
            drop = stopped if pause else None
            halt = stopped
    for unit, outcome, prepared in later:
        failed = give_back(outcome, prepared, f"not written: {halt}")
        if failed and not drop and not went_on_past(window, unit, outcome):
            stopped, pause = stop_of(window, outcome)
            drop = stopped
        steps.append((unit, outcome))
    if not pending:
        return stopped, pause
    if not drop:
        # Minting took time, and later units ran after the earlier ones minted; the switch may have been set since.
        drop = kill_switch_stop(fresh=True)
        stopped = stopped or drop
    reach_check = time.monotonic()
    stale = (
        [False] * len(pending)
        if drop
        else reach_blocked_each(
            ctx,
            [(u, o, set(u.credential.locations)) for u, o, _ in pending],
            plain_write=True,
        )
    )
    reach_seconds = time.monotonic() - reach_check
    ready = []
    for (unit, outcome, prepared), blocked in zip(pending, stale):
        if not drop and not blocked:
            ready.append((unit, outcome, prepared))
            continue
        if blocked:
            outcome.actions.append("rotate")
        failed = give_back(outcome, prepared, f"not written: {drop}" if drop else None)
        if failed and not drop and not went_on_past(window, unit, outcome):
            stopped, pause = stop_of(window, outcome)
        steps.append((unit, outcome))
    if not ready:
        return stopped, pause
    slowest = max(
        (unit.label for unit, _, _ in ready),
        key=lambda label: window.mint_seconds.get(label, 0),
    )
    ctx.out(
        f"{ready[0][0].env} plain write of {len(ready)}: slowest mint {slowest} "
        f"{window.mint_seconds.get(slowest, 0):.0f}s, reach check {reach_seconds:.0f}s"
    )
    window.step_start = ctx.now()
    results = runner.rotate_together(ctx, [prepared for _, _, prepared in ready])
    outcomes = rotated_outcomes([(u, o) for u, o, _ in ready], results)
    written = [
        (unit, outcome)
        for (unit, _, _), outcome in zip(ready, outcomes)
        if outcome.status == "done" or outcome.written
    ]
    if written:
        window.settle_writes(written)
    for (unit, _, _), outcome in zip(ready, outcomes):
        steps.append((unit, outcome))
        if outcome.stop and not stopped and not went_on_past(window, unit, outcome):
            stopped, pause = stop_of(window, outcome)
    return stopped, pause


def run_plain(
    ctx: Context,
    window: Window,
    units: list[Unit],
    execute: bool,
    today: dt.date,
    retirements: dict[str, tuple[bool, Outcome]],
    steps: list[tuple[Unit, Outcome]],
    deploys: list[str],
) -> tuple[str | None, bool]:
    window.step_start = ctx.now()
    with futures.ThreadPoolExecutor(retire_workers()) as pool:
        jobs = start_plain(
            pool, ctx, window, units, execute, today, retirements, deploys
        )
    return write_plain(ctx, window, jobs, steps)


@dataclass
class Lane:
    steps: list[tuple[Unit, Outcome]] = field(default_factory=list)
    deploys: list[str] = field(default_factory=list)
    retirements: dict[str, tuple[bool, Outcome]] = field(default_factory=dict)
    stopped: str | None = None
    pause: bool = False
    paused: bool | None = None


def recover_units(
    window: Window, units: list[Unit], retirements: dict[str, tuple[bool, Outcome]]
) -> tuple[list[Unit], str | None, bool]:
    """Rebuilds a lane's deploy debts from its pending propagations: the units to retire and (stopped, pause)."""
    recovered: list[Unit] = []
    for unit in units:
        try:
            if unit.location is not None or not state.pending_propagations(
                unit.credential.id
            ):
                continue
            if stopped := kill_switch_stop():
                return recovered, stopped, False
            if nonprod(unit):
                window.defer_pickups([unit.credential])
            window.recover_deploys(unit)
            recovered.append(unit)
        except ReachMapStale as error:
            # A later run: the map cannot rebuild this write's debts, so its revoke waits for a re-render.
            blocked = Outcome(unit.label, unit.env, "blocked", ["revoke"])
            mark_stale(blocked, error.detail)
            retirements[unit.label] = (False, blocked)
        except BudgetStop as error:
            window.deadline_stop = window.deadline_stop or error
            window.timed_out = True
            return recovered, f"{AT_DEADLINE}: {unit.label} deploy recovery: {describe(error)}", False
        except Exception as error:
            stopped_unit = Outcome(
                unit.label,
                unit.env,
                "stopped",
                ["revoke"],
                f"deploy recovery failed: {describe(error)}",
            )
            retirements[unit.label] = (False, stopped_unit)
    return recovered, None, False


def run_nonprod(
    ctx: Context,
    window: Window,
    units: list[Unit],
    execute: bool,
    today: dt.date,
    lane: Lane,
) -> tuple[str | None, bool]:
    """Dev then staging. Each dual-key unit runs a second time after its deferred pickups (`finish_nonprod`), so a
    stage and its swap land in one window."""
    stopped, pause = None, False
    if execute:
        recovered, stopped, pause = recover_units(window, units, lane.retirements)
        if not stopped:
            stopped, pause = retire_recovered(
                ctx, window, recovered, today, lane.retirements
            )
    for env in env_order()[:-1]:
        if stopped:
            break
        stopped, pause = run_group_by_group(
            ctx,
            window,
            [u for u in units if u.env == env and u.location],
            execute,
            today,
            lane.steps,
            lane.deploys,
        )
        if stopped:
            break
        stopped, pause = run_plain(
            ctx,
            window,
            [u for u in units if u.env == env and not u.location],
            execute,
            today,
            lane.retirements,
            lane.steps,
            lane.deploys,
        )
    if stopped or not execute:
        return stopped, pause
    stopped = window.finish_nonprod()
    advancing = [unit for unit in units if unit.location]
    while advancing and not stopped:
        # Dev and staging pickups ran in `finish_nonprod`: each unit takes its next step now instead of a day later.
        again: list[tuple[Unit, Outcome]] = []
        for env in env_order()[:-1]:
            stopped, pause = run_group_by_group(
                ctx,
                window,
                [u for u in advancing if u.env == env],
                execute,
                today,
                again,
                lane.deploys,
            )
            if stopped:
                break
        advancing = [unit for unit, outcome in again if outcome.written]
        merge_pass(lane.steps, again)
        if not stopped:
            stopped = window.finish_nonprod()
    return stopped, pause


def plain_beside_recovery(
    ctx: Context,
    window: Window,
    recovered: list[Unit],
    plain: list[Unit],
    today: dt.date,
    lane: Lane,
) -> tuple[str | None, bool]:
    """Prod's plain units, minting and writing beside the recovery pass (`Recovery`): those it does not touch write
    first, the rest once it ended; a stop in either gives every unwritten mint back."""
    recovery = Recovery(ctx, window, recovered, today, lane.retirements)
    window.step_start = ctx.now()
    free: list[tuple] = []
    with futures.ThreadPoolExecutor(max(len(plain), 1)) as pool:
        jobs = start_plain(
            pool,
            ctx,
            window,
            plain,
            True,
            today,
            lane.retirements,
            lane.deploys,
            recovery,
        )
        try:
            futures.wait(
                job
                for unit, job in jobs
                if isinstance(job, futures.Future) and not recovery.retiring(unit)
            )
            free, later = recovery.split(jobs)
            stopped, pause = write_plain(ctx, window, free, lane.steps)
            if stopped:
                if pause:
                    stop_every_lane(stopped)
                    pause_prod(stopped)
                recovery.turns.halt(stopped)
            recovery_stop, recovery_pause = recovery.finish()
            left, left_pause = write_plain(
                ctx, window, later, lane.steps, stopped or recovery_stop
            )
        except BaseException as error:
            recovery.turns.halt(describe(error))
            abandon_jobs([job for job in jobs if job not in free], error)
            raise
    return stopped or recovery_stop or left, pause or recovery_pause or left_pause


def run_prod(
    ctx: Context,
    window: Window,
    units: list[Unit],
    execute: bool,
    today: dt.date,
    lane: Lane,
) -> tuple[str | None, bool]:
    duals = [u for u in units if u.location]
    plain = [u for u in units if not u.location]
    if execute:
        recovered, stopped, pause = recover_units(window, units, lane.retirements)
        if not stopped and (cut := window.flush_deploys()):
            stopped, pause = cut, False
        if not stopped:
            recovered, sat_out = window.sit_out(recovered)
            lane.retirements.update((o.label, (False, o)) for o in sat_out)
        # Plain prod first: one write and one pickup batch, so the dual-key lanes' rounds never starve it.
        if not stopped:
            progress(f"{installation.prod_environment()}: recovery and plain units")
            stopped, pause = plain_beside_recovery(
                ctx, window, recovered, plain, today, lane
            )
        if not stopped:
            progress(f"{installation.prod_environment()}: dual-key units")
            stopped, pause = run_dual_keys(
                ctx,
                window,
                window.lanes(share_groups(window, duals, execute)),
                execute,
                today,
                lane.steps,
                lane.deploys,
            )
        if not stopped:
            stopped, pause = run_requeued(ctx, window, today, lane.steps, lane.deploys)
    else:
        stopped, pause = run_group_by_group(
            ctx, window, duals, execute, today, lane.steps, lane.deploys
        )
        if not stopped:
            stopped, pause = run_plain(
                ctx,
                window,
                plain,
                execute,
                today,
                lane.retirements,
                lane.steps,
                lane.deploys,
            )
    if not stopped and (cut := window.flush_deploys()):
        stopped, pause = cut, False
    return stopped or _prod_stop, pause or _prod_paused


def pause_window(stopped: str) -> tuple[str, bool]:
    try:
        set_kill_switch()
        return stopped, True
    except RotationError as error:
        return f"{stopped}; {error}", False


def pause_prod(stopped: str) -> tuple[str, bool]:
    """Sets the switch once; `prod_lane` tries again if an earlier write failed, and reports that failure."""
    global _prod_paused
    if _prod_paused:
        return stopped, True
    stopped, _prod_paused = pause_window(stopped)
    return stopped, _prod_paused


def prod_lane(
    ctx: Context, window: Window, units: list[Unit], execute: bool, today: dt.date
) -> Lane:
    lane = Lane()
    try:
        lane.stopped, lane.pause = run_prod(ctx, window, units, execute, today, lane)
    except BaseException as error:
        stop_every_lane(describe(error))
        if execute:
            why, paused = pause_prod(describe(error))
            if not paused:
                error.add_note(why)
        raise
    # At once: the hourly pass reads the switch, and the non-prod lane can sit in a pickup for many minutes yet.
    stopped = lane.stopped or window.halted
    if stopped and (lane.pause or _prod_paused or window.halted) and execute:
        stop_every_lane(stopped)
        lane.stopped, lane.paused = pause_prod(stopped)
    return lane


def nonprod_lane(
    ctx: Context, window: Window, units: list[Unit], execute: bool, today: dt.date
) -> Lane:
    """A lane that crashes is a note: prod goes on, and the next window's recovery picks up what it left."""
    lane = Lane()
    try:
        lane.stopped, lane.pause = run_nonprod(ctx, window, units, execute, today, lane)
    except Exception as error:
        print_frames(error)
        window.notes.append(f"non-prod lane failed, prod went on: {describe(error)}")
    return lane


def unpicked(prod: list[Unit]) -> list[Credential]:
    """The non-prod pickups of prod units with a write in flight: a revoke or a removing dual-key step may wait on them."""
    written = [
        unit.credential
        for unit in prod
        if pickup_config_refusal(unit, True, []) is None
        and (
            dual_key.last_step(unit.location)
            if unit.location
            else state.pending_propagation(unit.credential.id)
        )
    ]
    return [part for part in map(pickup.nonprod_part, written) if pickup.targets(part)]


def run_lanes(
    ctx: Context, window: Window, units: list[Unit], execute: bool, today: dt.date
) -> tuple[list[Lane], str | None, bool]:
    """Prod and non-prod side by side (a dry run one after the other), then whatever non-prod could not run beside
    prod, then what prod units owe dev and staging. A prod stop is the window's, whatever the non-prod lane read after
    it; a non-prod lane stops the window only with what stops prod too (the switch, the deadline). Returns the lanes and
    (stopped, pause)."""
    global _prod_stop, _prod_paused
    _prod_stop, _prod_paused = None, False
    prod = [unit for unit in units if not nonprod(unit)]
    beside, after = (
        window.nonprod_beside_prod(units)
        if execute
        else ([unit for unit in units if nonprod(unit)], [])
    )
    try:
        with futures.ThreadPoolExecutor(2 if execute else 1) as pool:
            beside_job = pool.submit(nonprod_lane, ctx, window, beside, execute, today)
            prod_job = pool.submit(prod_lane, ctx, window, prod, execute, today)
        lanes = [beside_job.result(), prod_job.result()]
        chosen = lanes[1] if lanes[1].stopped else lanes[0]
        stopped, pause = chosen.stopped, chosen.pause
        if not stopped and after:
            stopped = window.flush_deploys()
            if not stopped:
                progress(
                    f"dev and staging after prod: {', '.join(unit.label for unit in after)}"
                )
                lanes.append(nonprod_lane(ctx, window, after, execute, today))
                stopped, pause = lanes[-1].stopped, lanes[-1].pause
        if not stopped:
            stopped = window.flush_deploys()
            stopped, pause = stopped or _prod_stop, pause or _prod_paused
        if execute and not stopped:
            window.defer_pickups(unpicked(prod))
            stopped = window.finish_nonprod()
        if execute and not stopped:
            stopped, pause = reread_refused(ctx, window, units, lanes, today)
        return lanes, stopped, pause
    finally:
        _prod_stop, _prod_paused = None, False


def fitting_rereads(ctx: Context, window: Window, units: list[Unit]) -> list[Unit]:
    """The units a re-read can finish: a retirement runs its recovery pickups again before the revoke
    (`recovery_pickups`), so a unit that owes any is re-read only while they end before the pickup guard's cut
    (`step_time.fits`), counted with those of the units taken before it."""
    fit: list[Unit] = []
    waited: list[Credential] = []
    for unit in units:
        try:
            if any(
                recovery_pickups(ctx, unit, pending)
                for pending in state.pending_propagations(unit.credential.id)
            ):
                if window.step_reach is None:
                    window.step_reach = cutover.step_reach(ctx.store)
                needed, _ = step_time.write_time(
                    [*waited, unit.credential], window.step_reach
                )
                if not step_time.fits(ctx.now(), window.stop_at, needed):
                    continue
                waited.append(unit.credential)
        except Exception as error:
            progress(f"{unit.label}: not re-read, its pickups could not be planned: {describe(error)}")
            continue
        fit.append(unit)
    return fit


def reread_refused(
    ctx: Context, window: Window, units: list[Unit], lanes: list[Lane], today: dt.date
) -> tuple[str | None, bool]:
    """Re-reads held revokes while `unit_reserve()` is left, since window.lock keeps the hourly pass out until the window
    exits; only where the lane went no further, so no later step's outcome is overwritten, and only where the unit's
    recovery pickups fit before the stop (`fitting_rereads`). A unit the re-read left out, did not reach or the
    deadline cut keeps its earlier outcome and reason."""
    if window.stop_at is None or ctx.now() + unit_reserve() >= window.stop_at:
        return None, False
    by_label = {unit.label: unit for unit in units}
    owner = {}
    for lane in lanes:
        steps = {unit.label: outcome for unit, outcome in lane.steps}
        for label, (ready, outcome) in lane.retirements.items():
            if (
                outcome.revoke_held
                and not steps.get(label, outcome).written
                and (not ready or not rotation_due(by_label[label].credential, today))
            ):
                owner[label] = lane
    refused = fitting_rereads(
        ctx, window, [unit for unit in units if unit.label in owner]
    )
    if not refused:
        return None, False
    progress(f"re-reading refused revokes: {', '.join(u.label for u in refused)}")
    again: dict[str, tuple[bool, Outcome]] = {}
    stopped, pause = retire_recovered(ctx, window, refused, today, again)
    for label, (ready, outcome) in again.items():
        if outcome.reason.startswith(AT_DEADLINE) or STOPPED_FIRST in outcome.reason:
            continue
        lane = owner[label]
        earlier = lane.retirements[label][1]
        outcome.actions = earlier.revoked_actions + outcome.actions
        outcome.revoked_actions = earlier.revoked_actions + outcome.revoked_actions
        lane.retirements[label] = (ready, outcome)
        lane.steps = [
            (unit, outcome if unit.label == label else step)
            for unit, step in lane.steps
        ]
    return stopped, pause


def run(
    ctx: Context, registry: Registry, execute: bool, config: dict | None = None
) -> dict:
    window = Window(ctx, config if config is not None else load_config(), execute)
    started = ctx.now()
    stop_at = started + window_budget() - window_stop_margin()
    if execute:
        window.stop_at = stop_at
    today = rotation_date(ctx.now())
    units, skipped = plan_units(registry)
    lanes, stopped, pause = run_lanes(ctx, window, units, execute, today)
    if ctx.reach_outside:
        window.notes.append(
            f"warning: reach map drift that blocked no checked unit: "
            f"{'; '.join(sorted(ctx.reach_outside))}; re-render with `{rerender()}`"
        )
    if note := non_standard_reader_note(ctx):
        window.notes.append(note)
    paused = next((lane.paused for lane in lanes if lane.paused is not None), None)
    if paused is None and pause and execute:
        stopped, paused = pause_window(stopped)
    if paused is False:
        window.notes.append(f"{PAUSE_FAILED} ({kill_switch().name})")
    paused = bool(paused)
    order = {id(unit): index for index, unit in enumerate(units)}
    steps = [step for lane in lanes for step in lane.steps]
    steps.sort(key=lambda step: order[id(step[0])])
    outcomes = {unit.label: outcome for unit, outcome in steps}
    for lane in lanes:
        for label, (_, outcome) in lane.retirements.items():
            outcomes.setdefault(label, outcome)
    return {
        "mode": "execute" if execute else "dry-run",
        "date": today.isoformat(),
        "outcomes": list(outcomes.values()),
        "skipped": skipped,
        "deploys": window.deploys + [d for lane in lanes for d in lane.deploys],
        "health_failures": window.health_failures,
        "health_ok": window.health_ok,
        "notes": window.notes,
        "owed_deploys": {
            env: sorted({*window.deploy_due[env], *window.nonprod_due[env]})
            for env in env_order()
            if window.deploy_due[env] or window.nonprod_due[env]
        },
        "overdue": overdue(units, today),
        "non_standard_readers": sorted(ctx.non_standard_readers),
        "stopped": stopped,
        "paused": paused,
        "at_deadline": bool(stopped) and not pause and window.timed_out,
        "seconds": (ctx.now() - started).total_seconds(),
    }


ATTENTION = ("stopped", "error", "blocked", "starved")
RESUMES = "the next window resumes it"


def took(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def waiting_line(outcome: Outcome) -> str:
    text = outcome.label
    if outcome.actions:
        text += f": {', '.join(outcome.actions)}"
    if outcome.comes_due:
        step, at = outcome.comes_due
        text += f"; {step} comes due {at.astimezone(dt.timezone.utc):%Y-%m-%d %H:%M} UTC"
    return text + (f" ({outcome.reason[:REASON_CHARS]})" if outcome.reason else "")


def tally(outcomes: list[Outcome]) -> str:
    counts: dict[str, int] = {}
    for outcome in outcomes:
        counts[outcome.shown] = counts.get(outcome.shown, 0) + 1
    return (
        ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
        or "nothing to do"
    )


def window_status(result: dict) -> str:
    if not result["stopped"]:
        return "done"
    return CUT_AT_DEADLINE if result.get("at_deadline") else "stopped"


def window_events(result: dict) -> list[RotationEvent]:
    """The units `summary` reports, one event each, then one for the whole window."""
    units = [
        RotationEvent(
            o.label,
            "window",
            o.shown,
            result["mode"],
            o.reason[:REASON_CHARS],
            o.env,
            tuple(o.actions),
        )
        for o in [*result["outcomes"], *result["skipped"]]
        if o.status != "not-due"
    ]
    return [
        *units,
        RotationEvent(
            None,
            "window",
            window_status(result),
            result["mode"],
            result["stopped"] or "",
            seconds=result.get("seconds"),
        ),
    ]


def summary(result: dict) -> str:
    """Value-free: credential ids, locations, step names, gate reasons and fingerprints only. The tally line and
    `STOPPED` lead; what needs a person comes first, each with its notes, then what went through, what the deadline
    cut and what waits, one line a unit; every other note follows. Held entries are listed by id alone."""
    outcomes = result["outcomes"]
    tally_line = tally([*outcomes, *result["skipped"]])
    if result.get("seconds") is not None:
        tally_line += f" in {took(result['seconds'])}"
    lines = [f"*Secret rotation window* {result['date']} ({result['mode']}): {tally_line}"]
    if result["stopped"] and result.get("at_deadline"):
        lines.append(f"Cut at the deadline, {RESUMES}: {result['stopped']}")
    elif result["stopped"]:
        lines.append(
            f"STOPPED: {result['stopped']}"
            + (f"; kill switch {kill_switch().name} set" if result["paused"] else "")
        )
    shown = [o for o in outcomes if o.status != "not-due"]
    cut = [o for o in shown if o.shown == CUT_AT_DEADLINE]
    shown = [o for o in shown if o.shown != CUT_AT_DEADLINE]
    labels = {o.label for o in shown if o.status in ATTENTION}

    def about(note: str) -> str | None:
        return next((label for label in labels if note.startswith(f"{label}: ")), None)

    attention = []
    for o in shown:
        if o.status in ATTENTION:
            attention.append(f"- {o.line()}")
            attention += [f"  - {note}" for note in result["notes"] if about(note) == o.label]
    attention += [f"- health: {line}" for line in result["health_failures"]]
    stale = [o.label for o in outcomes if o.stale_map]
    if stale:
        attention.append(
            f"- skipped, reach map stale before write: {', '.join(stale)}; re-render with `{rerender()}`"
        )
    if attention:
        lines += ["*Needs attention*", *attention]
    went = [f"- {o.line()}" for o in shown if o.status not in (*ATTENTION, "waiting")]
    if went:
        lines += ["*Done*", *went]
    if cut:
        lines += [f"*Cut at the deadline, {RESUMES}*", *(f"- {o.line()}" for o in cut)]
    waits = [f"- {waiting_line(o)}" for o in shown if o.status == "waiting"]
    if waits:
        lines += ["*Waiting*", *waits]
    other = [f"- {note}" for note in result["notes"] if about(note) is None]
    other += [f"- {line}" for line in result["deploys"]]
    other += [
        f"- deploy still owed in {env}: {', '.join(ids)}"
        for env, ids in result["owed_deploys"].items()
    ]
    if other:
        lines += ["*Notes and deploys*", *other]
    if result.get("health_ok"):
        lines.append(f"Health probes passed: {'; '.join(result['health_ok'])}")
    held = [o.label for o in result["skipped"] if o.status == "held"]
    if held:
        lines.append(f"Held: {', '.join(held)}")
    lines += [o.line() for o in result["skipped"] if o.status != "held"]
    return "\n".join(lines)


HAND_DEPLOY = "deploy by hand"
QUIET_NOTES = (NOT_PICKED_UP, READ_ONCE, NON_STANDARD_READER)
ALERT_BULLETS = 10
ALERT_CHARS = 200


def first_clause(reason: str) -> str:
    return re.split(r"; | \(", reason, maxsplit=1)[0].removeprefix("RotationError: ")


def bullet(text: str) -> str:
    return f"• {text if len(text) <= ALERT_CHARS else text[: ALERT_CHARS - 3] + '...'}"


def cut_by_deadline(line: str) -> bool:
    """The window's own stop wrote this line; the next window resumes what it cut."""
    return f"{BudgetStop.__name__}: " in line


STOPPED = "stopped: "
HELD_BY_USE = "revoke held by use"
# A day less a margin, so a daily window that starts a little earlier than yesterday's still re-posts.
REPOST_AFTER = dt.timedelta(hours=23)


def elapsed(delta: dt.timedelta) -> str:
    hours = max(int(delta.total_seconds() // 3600), 0)
    return f"{hours // 24}d{hours % 24:02d}h" if hours >= 24 else f"{hours}h"


def usage_held_line(o: Outcome, now: datetime) -> str:
    since = datetime.fromisoformat(o.usage_held["since"])
    last_use = first_clause("; ".join(o.usage_held["evidence"])) or "no evidence recorded"
    return (
        f"`{o.label}` {HELD_BY_USE} for {elapsed(now - since)}; a reader still on the old value, or a stolen "
        f"copy, keeps it alive; last use: {last_use}"
    )


def alert_items(result: dict, run_name: str) -> tuple[list[str], list[str]]:
    """(What needs a person, what only warns), one line each."""
    items = []
    if result["stopped"] and not result.get("at_deadline"):
        paused = "; kill switch set" if result.get("paused") else ""
        items.append(f"{run_name} {STOPPED}{first_clause(result['stopped'])}{paused}")
    now = datetime.now(dt.timezone.utc)
    for o in result["outcomes"]:
        if o.stale_map:
            items.append(f"`{o.label}` skipped: reach map stale, re-render it")
        elif o.usage_held and o.status == "blocked":
            items.append(usage_held_line(o, now))
        elif o.status in ATTENTION and not o.soak_wait and o.shown != CUT_AT_DEADLINE:
            why = first_clause(o.reason) or ", ".join(o.actions) or "no reason recorded"
            items.append(f"`{o.label}` {o.status}: {why}")
        elif o.refused_delete:
            items.append(
                f"`{o.label}`: old key's delete is due but refused: {first_clause(o.refused_delete)}"
            )
        elif o.status == "waiting" and HAND_DEPLOY in o.reason:
            items.append(f"`{o.label}` waiting: {HAND_DEPLOY} ({first_clause(o.reason)})")
    items += [f"health failed: {line}" for line in result["health_failures"] if not cut_by_deadline(line)]
    items += [
        note
        for note in result["notes"]
        if not cut_by_deadline(note) and not any(quiet in note for quiet in QUIET_NOTES)
    ]
    items += [
        f"deploy failed: {first_clause(line.removeprefix('FAILED '))}"
        for line in result["deploys"]
        if line.startswith("FAILED") and not cut_by_deadline(line)
    ]
    if not result.get("at_deadline"):
        items += [
            f"`{key}` ({env}): deploy still owed, {HAND_DEPLOY}"
            for env, keys in result["owed_deploys"].items()
            for key in keys
        ]
    items += [
        f"`{label}` overdue: last rotated {last}, cadence {cadence}d"
        for label, last, cadence in result.get("overdue", [])
    ]
    warnings = []
    for reader in result.get("non_standard_readers", []):
        credential, _, evidence = reader.partition(": ")
        warnings.append(f"`{credential}` revoked despite a non-standard reader, flag it: {evidence}")
    return items, warnings


def alert_key(item: str, run_name: str) -> str:
    """What makes an alert line the same stuck state in a later run of its kind: an elapsed time, a count or a deploy
    id in a reason changes every pass. A unit's
    label (in backticks, or a clause's head before its colon) is kept, so two units never share a key."""
    return " ".join(
        word
        if word.startswith("`") or word.endswith(":") or not re.search(r"\d", word)
        else "#"
        for word in item.removeprefix(f"{run_name} ").split()
    )


def alert(
    result: dict,
    run_name: str = "window",
    footer: str | None = None,
    reported: frozenset[str] = frozenset(),
    stop: dict | None = None,
) -> str | None:
    """What needs a person, one line each, or None when nothing does; `summary` stays the journal's full record.
    `footer` ends the message, such as the installation's `window.alert_footer`. Lines whose `alert_key` is in
    `reported` are left out and only counted. `stop`, a stop posted before, adds how long it has lasted and its
    first reason to the stop line."""
    needs, warnings = alert_items(result, run_name)
    known = [item for item in needs + warnings if alert_key(item, run_name) in reported]
    needs = [item for item in needs if item not in known]
    if stop:
        lasted = elapsed(datetime.now(dt.timezone.utc) - datetime.fromisoformat(stop["since"]))
        needs = [
            f"{item}; rotation not running for {lasted}, first stopped by: {stop['why']}"
            if is_stop(alert_key(item, run_name))
            else item
            for item in needs
        ]
    items = needs + [item for item in warnings if item not in known]
    if not items:
        return None
    header = (
        ":rotating_light: *Secret rotation needs a person*"
        if needs
        else ":warning: *Secret rotation*"
    )
    lines = [
        header,
        f"({run_name} {result['date']}, {result['mode']}: {tally(result['outcomes'])})",
        *map(bullet, items[:ALERT_BULLETS]),
    ]
    if len(items) > ALERT_BULLETS:
        lines.append(f"+{len(items) - ALERT_BULLETS} more")
    if known:
        lines.append(f"+{len(known)} reported earlier and unchanged")
    if footer:
        lines.append(footer)
    return "\n".join(lines)


ALERTED = "alerted"


def is_stop(key: str) -> bool:
    return key.startswith(STOPPED)


def standing(key: str) -> bool:
    """A line that means nothing is rotating or a revoke is held for good: posted again each day it stays open."""
    return is_stop(key) or HELD_BY_USE in key


def last_alerted(run_name: str) -> dict:
    """Only this run kind's own record: another kind's may hold a line this kind saw clear and then come back."""
    return next(
        (
            record
            for record in reversed(state.read_all())
            if record.get("action") == ALERTED and record.get("run") == run_name
        ),
        {},
    )


def reported_alerts(run_name: str) -> frozenset[str]:
    """The `alert_key` of each line still open when this run kind last reported, less a standing line last posted
    `REPOST_AFTER` ago or more."""
    record = last_alerted(run_name)
    posted = record.get("posted", {})
    now = datetime.now(dt.timezone.utc)
    return frozenset(
        key
        for key in record.get("keys", [])
        if not standing(key)
        or now - datetime.fromisoformat(posted.get(key, record["ts"])) < REPOST_AFTER
    )


def report(sink, result: dict, run_name: str = "window", footer: str | None = None) -> str | None:
    """Posts `alert` once per stuck state and run kind: a line an earlier run of the same kind posted is posted again
    only once it changed, came back after a run without it, or is a `standing` line open for another day. Each run
    kind's open lines are journaled after a delivered post, so a failed post is tried again, and a line past
    `ALERT_BULLETS` stays unreported; a dry run posts everything and journals nothing. Returns what it posted."""
    if result["mode"] != "execute":
        if text := alert(result, run_name, footer):
            sink.summary(text)
        return text
    record = last_alerted(run_name)
    reported = reported_alerts(run_name)
    needs, warnings = alert_items(result, run_name)
    current = [alert_key(item, run_name) for item in needs + warnings]
    fresh = [key for key in current if key not in reported]
    was_stopped = any(is_stop(key) for key in record.get("keys", []))
    stop = None
    if any(is_stop(key) for key in current):
        stop = (record.get("stop") if was_stopped else None) or {
            "since": record["ts"] if was_stopped else now_iso(),
            "why": first_clause(result["stopped"]),
        }
    text = alert(result, run_name, footer, reported, stop if was_stopped else None)
    if text:
        sink.summary(text)
    keys = sorted((set(current) & reported) | set(fresh[:ALERT_BULLETS]))
    sent = set(fresh[:ALERT_BULLETS]) if text else set()
    posted = {
        key: now_iso() if key in sent else record.get("posted", {}).get(key, record.get("ts"))
        for key in keys
        if standing(key)
    }
    if keys != sorted(record.get("keys", [])) or sent & set(posted):
        state.append(
            {
                "action": ALERTED,
                "mode": "execute",
                "run": run_name,
                "keys": keys,
                "posted": posted,
                **({"stop": stop} if stop else {}),
            }
        )
    return text


def now_iso() -> str:
    return datetime.now(dt.timezone.utc).isoformat()


def all_reported(posted: str | None, result: dict, run_name: str = "window") -> bool:
    """Whether a run that failed has nothing to tell anyone: `report` posted nothing, and not for want of a line.
    A failure the alert has no line for still fails its run every time."""
    return posted is None and alert(result, run_name) is not None
