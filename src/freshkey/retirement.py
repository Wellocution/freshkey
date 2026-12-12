# SPDX-License-Identifier: FSL-1.1-ALv2
"""The hourly retirement pass (`freshkey window --retire --execute`): revokes window rotations whose soak has ended,
and clears or trims prod `dual_key` entries, between windows, so an old value is retired soon after its soak rather
than at the next window. It shares the window's lock (`window_lock`): a busy pass skips, and a window waits for a
running pass."""

import fcntl
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import cutover, dual_key, installation, pickup, runner, state, step_time, window
from .cadence import rotation_date
from .providers.base import Context
from .secret import RotationError

PASS = "hourly retirement"
MUTATING = {"revoked", "deactivated"}
WINDOW_LOCK_WAIT = timedelta(minutes=45)


class Busy(RotationError):
    """Another window or retirement pass holds the lock."""


def lock_path():
    return state.state_path().parent / "window.lock"


@contextmanager
def window_lock(wait: timedelta | None):
    """One window or retirement pass at a time per state directory. `wait` None fails at once with `Busy`; a
    window waits out a running pass (`WINDOW_LOCK_WAIT`), since a pass's pickups end well within that."""
    path = lock_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = None if wait is None else time.monotonic() + wait.total_seconds()
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if deadline is None or time.monotonic() >= deadline:
                    raise Busy(f"another window or retirement pass holds {path}") from None
                time.sleep(5)
        yield
    finally:
        os.close(fd)


def cleanup_kinds(credential) -> bool:
    return any(credential.module in kind.revoke_cleanup for kind in pickup.consumers().values())


def retry_cleanups(ctx, credential) -> None:
    """Removes what each journaled revoke left at a `revoke_cleanup` consumer's target (`Consumer.after_revoke`), once
    per revoke and target; a removal that fails is retried by the next pass."""
    records = [r for r in state.read_all() if r.get("credential") == credential.id and r.get("mode") == "execute"]
    done = [(r["propagation_ts"], r["pickup_target"]) for r in records if r.get("action") == "revoke-cleanup"]
    errors = []
    for revoked in records:
        if revoked.get("action") != "revoke":
            continue
        for target in revoked.get("cleanup_targets", []):
            key = (revoked["propagation_ts"], target)
            if key in done:
                continue
            try:
                pickup.consumers()[target["kind"]].after_revoke(ctx, target, revoked["old"])
                state.append({
                    "credential": credential.id, "module": credential.module, "mode": "execute",
                    "action": "revoke-cleanup", "propagation_ts": revoked["propagation_ts"], "pickup_target": target,
                })
                done.append(key)
            except Exception as error:
                errors.append(f"{target['kind']}: {window.describe(error)}")
    if errors:
        raise RotationError("revoke cleanup pending: " + "; ".join(errors))


def sweep(ctx, unit, after_step, start_until=None, mutated=None):
    """Revokes each of the unit's pending generations in turn; none starts at or after `start_until`, which leaves
    it to the next pass. Adds the unit's label to `mutated` when a revoke or deactivation changed the provider."""
    credential = unit.credential
    if stop := window.kill_switch_stop():
        raise RotationError(stop)
    outcomes = []
    try:
        pendings = state.pending_propagations(credential.id)
        if incomplete := next((p for p in pendings if p.get("incomplete")), None):
            raise RotationError(runner.incomplete_message(credential, incomplete))
        for pending in pendings:
            if start_until is not None and ctx.now() >= start_until:
                break
            if stop := window.kill_switch_stop(fresh=True):
                raise RotationError(stop)
            result, outcome = window.revoke_pending(ctx, unit, pending, True, after_step)
            if mutated is not None and MUTATING & set(outcome.actions):
                mutated.add(unit.label)
            failed = outcome.status in ("error", "stopped")
            if failed or result == window.REVOKED or outcome.refused_delete:
                outcomes.append(outcome)
            if failed:
                break
    finally:
        if cleanup_kinds(credential):
            try:
                retry_cleanups(ctx, credential)
            except RotationError as error:
                outcomes.append(window.Outcome(unit.label, unit.env, "error", reason=window.describe(error)))
    return outcomes


def left_for_next_pass(cut, mutated):
    """Only the pass's stop cutting work short (BudgetStop) before it wrote, revoked or deactivated anything passes
    silently to the next pass; any other failure, and any cut after a mutation, keeps its alert."""
    return cut and not mutated


def budget_cut(checks, outcome):
    return outcome.label in checks.budget_cut or outcome.reason.endswith(window.BUDGET_EXHAUSTED)


def retire(ctx, units, checks):
    """The plain revokes first: each takes under a minute and needs no deploy, so the slower dual-key phase never
    leaves one behind. Every wait, poll and pickup in the pass ends by `step_time.HOURLY_STOP`, no revoke starts after
    `step_time.HOURLY_REVOKE_START_LIMIT` and no dual-key step after `step_time.HOURLY_START_LIMIT`; all count from
    the pass's start. The swap pickup reads (`confirm_swaps`) write nothing, so they come last and start until the
    longest read timeout (`cutover.CLI_TIMEOUT_S`) before the stop."""
    started = ctx.now()
    checks.stop_at = started + step_time.HOURLY_STOP
    start_until = started + step_time.HOURLY_START_LIMIT
    revoke_until = started + step_time.HOURLY_REVOKE_START_LIMIT
    checks.step_reach = cutover.step_reach(ctx.store)
    duals = [unit for unit in units if unit.location is not None]
    plain = [unit for unit in units if unit.location is None]
    outcomes = retire_plain(ctx, plain, checks, revoke_until)
    if any(outcome.stop for outcome in outcomes):
        return outcomes
    outcomes += retire_dual_keys(ctx, duals, checks, start_until)
    if any(outcome.stop for outcome in outcomes):
        return outcomes
    read_until = checks.stop_at - timedelta(seconds=cutover.CLI_TIMEOUT_S)
    return outcomes + confirm_swaps(ctx, checks, duals, read_until)


def retire_plain(ctx, units, checks, revoke_until):
    """Each env's plain revokes in turn, prod health failing after a revoke stopping the next; a unit whose deploy
    recovery failed sits this pass out and the others go on. None starts at `revoke_until`."""
    outcomes = []
    mutated = set()
    for env in window.env_order():
        env_units = []
        for unit in (unit for unit in units if unit.env == env):
            try:
                checks.recover_deploys(unit)
                env_units.append(unit)
            except window.BudgetStop as error:
                if left_for_next_pass(True, mutated):
                    return outcomes
                outcomes.append(recovery_failed(unit, error))
                return outcomes
            except Exception as error:
                outcomes.append(recovery_failed(unit, error))
        if not flush(checks, outcomes, mutated):
            return outcomes
        env_units, sat_out = checks.sit_out(env_units)
        outcomes += sat_out
        for index, unit in enumerate(env_units):
            if ctx.now() >= revoke_until:
                later = [u for u in units if window.env_order().index(u.env) > window.env_order().index(env)]
                return outcomes + not_started(ctx, env_units[index:] + later)
            if stop := window.kill_switch_stop():
                raise RotationError(stop)
            checks.step_start = ctx.now()
            try:
                retired = sweep(ctx, unit, checks.after_step, revoke_until, mutated)
            except Exception as error:
                retired = [window.Outcome(unit.label, unit.env, "error", reason=window.describe(error))]
            outcomes += retired
            stops = [outcome for outcome in retired if outcome.stop]
            if stops:
                # An unreadable health check alerts and ends this pass without pausing the runner.
                if any(outcome.label not in checks.unread for outcome in stops):
                    pause_runner(checks)
                return outcomes
        if not flush(checks, outcomes, mutated):
            return outcomes
    return outcomes


def pause_runner(checks):
    """A pause write that failed is alerted with the pass's stops instead of ending the pass unreported."""
    try:
        window.set_kill_switch()
    except RotationError as error:
        checks.notes.append(str(error))


def recovery_failed(unit, error):
    return window.Outcome(unit.label, unit.env, "stopped", reason=window.describe(error))


def not_started(ctx, units):
    """Journals each unit whose revoke was due but did not start before the start limit (`window.record_deferral`);
    returns the alerts among them."""
    alerts = []
    for unit in units:
        due = [
            pending
            for pending in state.pending_propagations(unit.credential.id)
            if pending.get("propagated_at")
            and ctx.now() - datetime.fromisoformat(pending["propagated_at"]) >= unit.credential.soak
        ]
        if not due:
            continue
        deferred = window.record_deferral(
            ctx,
            unit,
            "revoke",
            f"its soak is over but it did not start within the pass's first {step_time.HOURLY_REVOKE_START_LIMIT}",
        )
        if deferred.status != "waiting":
            alerts.append(deferred)
    return alerts


def confirm_swaps(ctx, checks, units, read_until):
    """For each prod dual_key unit left to the daily window whose swap pickup the window read PENDING, the cutover
    read once and, when it is picked up, the post-dual-key record the next step needs; nothing is written to the store
    and nothing is deployed. The clear then runs in a later pass when the pickups bound to PREVIOUS fit one
    (`window.left_to_the_window`), and the next stage in the window."""
    outcomes = []
    for unit in units:
        if ctx.now() >= read_until:
            break
        last = dual_key.last_step(unit.location)
        if (
            window.nonprod(unit)
            or last is None
            or last["action"] != "dual-key-swap"
            or dual_key.pickup_complete(last)
            or not window.left_to_the_window(unit, checks.step_reach)
        ):
            continue
        try:
            decision = checks._cutover_wait(unit, datetime.fromisoformat(last["ts"]), poll=False)
        except Exception as error:
            outcomes.append(
                window.Outcome(unit.label, unit.env, "error", reason=f"swap pickup read failed: {window.describe(error)}")
            )
            continue
        if decision.allowed:
            window.record_pickup(ctx, unit, last)
            outcomes.append(window.Outcome(unit.label, unit.env, "done", ["recovered dual-key-swap pickup"]))
    return outcomes


def retire_dual_keys(ctx, units, checks, start_until):
    """The clears and trims the window left (`window.retirement_pending`), through the window's own `run_dual_keys`
    and gates; a step that cannot finish before the pass's stop waits for a later pass or the daily window."""
    pending = [
        unit
        for unit in units
        if window.retirement_pending(unit) and not window.left_to_the_window(unit, checks.step_reach)
    ]
    if not pending:
        return []
    checks.retirement_pass = True
    steps = []
    stopped, pause = window.run_dual_keys(
        ctx,
        checks,
        checks.lanes(window.share_groups(checks, pending, True)),
        True,
        rotation_date(ctx.now()),
        steps,
        checks.deploys,
        start_until=start_until,
    )
    outcomes = [outcome for _, outcome in steps if outcome.stop or outcome.status not in ("waiting", "not-due")]
    if not stopped and ctx.now() >= start_until:
        started = {id(unit) for unit, _ in steps}
        outcomes += queued_past_the_start_limit(ctx, [unit for unit in pending if id(unit) not in started])
    stops = [outcome for _, outcome in steps if outcome.stop]
    mutated = {unit.label for unit, outcome in steps if outcome.written}
    if stopped and left_for_next_pass(
        bool(stops) and all(budget_cut(checks, outcome) for outcome in stops),
        mutated,
    ):
        return []
    if stopped and not pause and not stops:
        raise RotationError(stopped)
    if stopped and pause:
        pause_runner(checks)
    return outcomes


def queued_past_the_start_limit(ctx, units):
    """Journals each unit whose clear or trim was due but whose group did not start before the start limit
    (`window.record_deferral`); returns the alerts among them."""
    alerts = []
    for unit in units:
        last = dual_key.last_step(unit.location)
        if last["action"] != "dual-key-swap":
            continue
        since = datetime.fromisoformat(last["ts"])
        if unit.credential.keep_previous is not None:
            try:
                since = dual_key.plan(ctx.store, unit.credential, "trim", unit.location).since
            except dual_key.NothingToTrim:
                continue
            except RotationError as error:
                alerts.append(
                    window.Outcome(unit.label, unit.env, "error", reason=f"trim not planned: {window.describe(error)}")
                )
                continue
        if ctx.now() < window.retirement_ready_at(ctx, unit, since):
            continue
        deferred = window.record_deferral(
            ctx,
            unit,
            "trim" if unit.credential.keep_previous is not None else "clear",
            f"its soak is over but its group did not start within the pass's first {step_time.HOURLY_START_LIMIT}",
        )
        if deferred.status != "waiting":
            alerts.append(deferred)
    return alerts


def flush(checks, outcomes, mutated):
    """A failed deploy is an alert, and the units behind it sit this pass out (`Window.sit_out`). False when the
    pass's stop cut the deploys short."""
    for env in window.env_order():
        done, failures = checks.deploy_env(env)
        checks.deploys += done
        checks.roll_back_failed_deploys()
        cut = f"deploys {env}" in checks.budget_cut
        if failures and left_for_next_pass(cut, mutated):
            return False
        if failures:
            outcomes.append(window.Outcome("deploys", env, "stopped", reason="; ".join(failures)))
        if cut:
            return False
    return True


def result_of(now, stopped, outcomes=(), checks=None, readers=()):
    return {
        "date": rotation_date(now).isoformat(),
        "mode": "execute",
        "outcomes": list(outcomes),
        "deploys": checks.deploys if checks else [],
        "health_failures": checks.health_failures if checks else [],
        "notes": checks.notes if checks else [],
        "owed_deploys": {},
        "non_standard_readers": sorted(readers),
        "stopped": stopped,
    }


def footer() -> str | None:
    settings = installation.settings()["window"]
    return settings.get("retirement_alert_footer") or settings.get("alert_footer")


def run(reg) -> tuple[int, dict | None]:
    """One pass and its result (None when busy or with nothing enrolled); the code is 0 when the pass is clean, busy, or
    its only failures were already posted. A stuck unit is posted, and fails the pass, once: every hour's failure
    notice would repeat it (`window.report`). A set kill switch is posted and fails the pass again once a day while it
    stays set; a set switch already reported that day ends the pass before any store session."""
    try:
        with window_lock(None):
            return _run(reg)
    except Busy as busy:
        print(f"{busy}; the retirement pass tries again next hour")
        return 0, None


def _run(reg) -> tuple[int, dict | None]:
    units, _ = window.plan_units(reg)
    if not units:
        return 0, None
    stopped = window.kill_switch_stop()
    if stopped:
        print(f"stopped: {stopped}")
        paused = result_of(datetime.now(timezone.utc), stopped)
        if window.alert(paused, PASS, reported=window.reported_alerts(PASS)) is None:
            return 0, paused
    ctx = Context(installation.secret_store(), registry=reg, interactive=False)
    checks = window.Window(ctx, window.load_config(), True)
    outcomes = [] if stopped else retire(ctx, units, checks)
    for line in [o.line() for o in outcomes] + checks.deploys + checks.health_failures:
        print(line)
    result = result_of(ctx.now(), stopped, outcomes, checks, ctx.non_standard_readers)
    text = window.report(installation.event_sink(ctx.store), result, PASS, footer())
    if text:
        print(text)
    failed = stopped or any(outcome.status in ("error", "stopped") for outcome in outcomes)
    return int(bool(failed and not window.all_reported(text, result, PASS))), result
