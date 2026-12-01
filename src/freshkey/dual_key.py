# SPDX-License-Identifier: FSL-1.1-ALv2
"""Rotation for secrets we generate and verify ourselves, where code accepts `<KEY>` or a `<KEY>_PREVIOUS` value.
Each step's values land in the store's batch writes (`SecretStore.write_batches`).
These are locally minted values, not provider-issued API credentials.

    uv run python -m freshkey.dual_key stage env:/path:KEY [--execute]
    uv run python -m freshkey.dual_key swap  env:/path:KEY [--execute]
    uv run python -m freshkey.dual_key trim  env:/path:KEY [--execute]
    uv run python -m freshkey.dual_key clear env:/path:KEY [--execute]

stage puts a new random value at the front of `<KEY>_PREVIOUS`; verifiers then accept it while signers keep
using `<KEY>`. swap makes the staged value `<KEY>` and puts the old `<KEY>` at the front of the rest of
`<KEY>_PREVIOUS`, once every consumer of the registry entry that lists the location has cut over to the stage
(`cutover.py`; a `restart` or `next-run` reader with no signal counts once the soak since the stage has passed); a second swap, the rollback, runs at once. clear empties `<KEY>_PREVIOUS` once the entry's soak
has passed since the swap and every consumer has cut over to it, and only while both locations still hold what
that swap wrote.

With `keep_previous: 1`, stage replaces PREVIOUS, retiring the old previous key before
the candidate is deployed. Swap leaves exactly one old key. Stage replacement requires
the prior swap pickup, soak and minimum_previous_hours elapsed retention, and never accepts a third generation.

An entry with `keep_previous` greater than one is in list mode: `<KEY>_PREVIOUS` holds several values, comma-separated with no
spaces, newest first, and every verifier accepts each of them. stage may then add to a non-empty list, and trim
drops the demoted values beyond `keep_previous` (a staged value awaiting swap is not counted) once the soak has
passed since the swap that demoted each of them. Without `keep_previous`, `<KEY>_PREVIOUS` holds one value at
most and stage needs it empty. Each executed step is journaled; without --execute a step reports what it would
write and whether its gate passes. Values never leave this process except in the request body.
"""

import argparse
import datetime as dt
import secrets
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import cutover, installation, registry, state
from .ambient import foreign, print_frames
from .cadence import rotation_date
from .gate import GateDecision
from .model import Location
from .providers.base import Context
from .registry import Credential
from .secret import RotationError, Secret, WrittenError
from .store import changed_locations, is_reference, write_together

NEW_VALUE_BYTES = 48
SEPARATOR = ","
COMMANDS = ("stage", "swap", "trim", "clear")
PREDECESSOR = {"swap": "dual-key-stage"}
SOAKED = {"clear", "trim"}


def previous_of(location: Location) -> Location:
    return location.with_key(f"{location.key}_PREVIOUS")


def written_locations(command: str, location: Location) -> set[str]:
    """The locations a step on `location` writes, as pickup sources name them: a swap both, any other step PREVIOUS."""
    previous = str(previous_of(location))
    return {str(location), previous} if command == "swap" else {previous}


def step_wrote(step: dict | None) -> set[Location] | None:
    """The locations a journaled step wrote (its `fps`); None for a record without them, judged over both."""
    fps = (step or {}).get("fps")
    return {Location.parse(loc) for loc in fps} if fps else None


# Journaled before a step's write, so a run stopped between the write and its record can be finished from it.
PLANNED = "planned-dual-key-step"


def split_list(value: Secret) -> list[Secret]:
    return [Secret(part) for part in value.reveal().split(SEPARATOR) if part]


def join_list(values: list[Secret]) -> Secret:
    return Secret(SEPARATOR.join(value.reveal() for value in values))


def _literal(client, location: Location) -> Secret:
    value = client.get_secret(location).value
    if is_reference(client, location, value):
        raise RotationError(
            f"{location} is a reference; rotate the location it points at"
        )
    return value


def last_step(location: Location) -> dict | None:
    steps = state.dual_key_steps(str(location))
    return steps[-1] if steps else None


def pickup_completed_at(step: dict) -> datetime | None:
    """When the step's pickup was last confirmed, from the shared journal; None while it is not."""
    # Local-only records cannot prove completion survived a journal write failure.
    return max(
        (
            datetime.fromisoformat(record["ts"])
            for record in state.read_journal()
            if record.get("action") == "post-dual-key"
            and record.get("mode") == "execute"
            and record.get("step_id") == state.record_id(step)
        ),
        default=None,
    )


def pickup_complete(step: dict) -> bool:
    return pickup_completed_at(step) is not None


def rotation_pending(credential: Credential, step: dict | None) -> bool:
    if step is None:
        return False
    return (
        not pickup_complete(step)
        or step.get("action") == "dual-key-stage"
        or (step.get("action") == "dual-key-swap" and credential.keep_previous != 1)
    )


def _fps(values: list[Secret]) -> str:
    return ",".join(value.fp for value in values)


class NothingToTrim(RotationError):
    """PREVIOUS holds no demoted value beyond keep_previous."""


class UnjournaledDemotion(RotationError):
    """A PREVIOUS value no journaled swap demoted: trim can never drop it, so PREVIOUS would grow every day."""


def _demoted_at(location: Location, fp: str) -> datetime:
    swaps = [
        step
        for step in state.dual_key_steps(str(location))
        if step["action"] == "dual-key-swap" and step.get("demoted") == fp
    ]
    if not swaps:
        raise UnjournaledDemotion(
            f"{previous_of(location)} value {fp} has no journaled dual-key-swap record that demoted it, so trim "
            "cannot drop it; settle it with the operator"
        )
    return datetime.fromisoformat(swaps[-1]["ts"])


def swap_behind_previous(location: Location, last: dict | None) -> dict | None:
    """The swap that produced PREVIOUS. An entry that left list mode can end on the trim that followed that swap."""
    if last is None or last["action"] not in ("dual-key-swap", "dual-key-trim"):
        return None
    return next(
        (
            step
            for step in reversed(state.dual_key_steps(str(location)))
            if step["action"] == "dual-key-swap"
        ),
        None,
    )


@dataclass
class StepPlan:
    values: dict[Location, Secret]
    record: dict = field(default_factory=dict)
    since: datetime | None = None


def _require_sole_copy(
    client, credential: Credential, location: Location, value: Secret
) -> None:
    """A value copied into other literal locations would be split by a swap: verifiers there keep only the old one."""
    pair = {location, previous_of(location)}
    copies = [
        str(other)
        for other in credential.locations
        if other not in pair
        and not other.key.endswith("_PREVIOUS")
        and client.get_secret(other).value.fp == value.fp
    ]
    if copies:
        raise RotationError(
            f"{location} shares its value with {', '.join(copies)}; "
            "keep the value in one location and make the others references to it before rotating"
        )


def plan(client, credential: Credential, command: str, location: Location) -> StepPlan:
    previous = previous_of(location)
    current = _literal(client, location)
    held = _literal(client, previous)
    listed = split_list(held)
    if not current.reveal():
        raise RotationError(f"{location} is empty")
    if command in ("stage", "swap"):
        _require_sole_copy(client, credential, location, current)
    last = last_step(location)
    staged = last is not None and last["action"] == "dual-key-stage"
    list_mode = credential.keep_previous is not None
    if command == "stage":
        if staged:
            raise RotationError(
                f"{previous} holds staged {last.get('staged')}, which awaits swap: a rotation is in progress"
            )
        if listed and (last is None or not list_mode):
            raise RotationError(
                f"{previous} already holds {_fps(listed)}: a rotation is in progress"
            )
        if credential.keep_previous == 1:
            swap = None
            if listed:
                swap = swap_behind_previous(location, last)
                if swap is None:
                    raise RotationError("replacing previous needs a journaled swap")
                wrote = {**(swap.get("fps") or {}), **(last.get("fps") or {})}
                if any(
                    wrote.get(str(loc)) != value.fp
                    for loc, value in ((location, current), (previous, held))
                ):
                    raise RotationError("signing pair changed since the journaled swap")
            new = Secret(secrets.token_urlsafe(NEW_VALUE_BYTES))
            return StepPlan(
                {previous: new},
                {
                    "staged": new.fp,
                    "current": current.fp,
                    "removed": [v.fp for v in listed],
                },
                datetime.fromisoformat(swap["ts"]) if swap else None,
            )
        new = Secret(secrets.token_urlsafe(NEW_VALUE_BYTES))
        return StepPlan({previous: join_list([new, *listed])}, {"staged": new.fp})
    if command == "swap":
        if not listed:
            raise RotationError(f"{previous} is empty: run stage first")
        promoted = listed[0]
        if promoted.reveal() == current.reveal():
            raise RotationError(f"{location} and {previous} hold the same value")
        if SEPARATOR in current.reveal():
            raise RotationError(
                f"{location} holds a comma, which would split it in {previous}"
            )
        rollback = last is not None and last["action"] == "dual-key-swap"
        if credential.keep_previous == 1:
            if len(listed) != 1:
                raise RotationError(
                    "one-previous swap requires exactly one staged value"
                )
            if not staged and not rollback:
                raise RotationError(
                    "one-previous swap requires a journaled stage or swap"
                )
            expected_current = (
                last.get("current")
                if staged
                else (last.get("fps") or {}).get(str(location))
            )
            if current.fp != expected_current:
                raise RotationError("current changed since the journaled stage or swap")
        expected = (
            last.get("staged") if staged else last.get("demoted") if rollback else None
        )
        if (staged or rollback) and promoted.fp != expected:
            raise RotationError(
                f"the first value of {previous} is {promoted.fp}, not the journaled {expected}"
            )
        return StepPlan(
            {location: promoted, previous: join_list([current, *listed[1:]])},
            {"staged": promoted.fp, "demoted": current.fp},
        )
    if command == "clear":
        if list_mode:
            raise RotationError(
                f"{credential.id} keeps keep_previous={credential.keep_previous} old values; use trim, not clear"
            )
        if not listed:
            raise RotationError(f"{previous} is already empty")
        if last is None or last["action"] != "dual-key-swap":
            found = last["action"] if last else "none"
            raise RotationError(
                f"clear needs a journaled dual-key-swap of {location} as the last step (found {found})"
            )
        wrote = last.get("fps") or {}
        serving = {str(location): current.fp, str(previous): held.fp}
        if serving != {key: wrote.get(key) for key in serving}:
            raise RotationError(
                f"{location} and {previous} hold {current.fp}, {held.fp}, not what the journaled swap wrote "
                f"({wrote.get(str(location))}, {wrote.get(str(previous))}): changed by hand since; settle it with the operator"
            )
        return StepPlan(
            {previous: Secret("")},
            {"removed": [v.fp for v in listed]},
            datetime.fromisoformat(last["ts"]),
        )
    if command == "trim":
        if not list_mode:
            raise RotationError(
                f"{credential.id} sets no keep_previous, so {previous} holds one value; use clear"
            )
        if staged:
            raise RotationError(
                f"{previous} holds staged {last.get('staged')}, which awaits swap: swap first, then trim"
            )
        keep = int(credential.keep_previous)
        demoted = listed
        dropped = demoted[keep:]
        if not dropped:
            raise NothingToTrim(
                f"{previous} holds {len(demoted)} demoted value(s), within keep_previous {keep}: nothing to trim"
            )
        return StepPlan(
            {previous: join_list(demoted[:keep])},
            {"removed": [v.fp for v in dropped]},
            max(_demoted_at(location, v.fp) for v in dropped),
        )
    raise RotationError(f"unknown command {command!r}")


def minimum_previous(credential: Credential) -> timedelta:
    """How long a demoted value stays accepted after the swap that demoted it: the longest life of what it signed."""
    return timedelta(hours=credential.provider.get("minimum_previous_hours", 0))


def step_gate(
    ctx: Context,
    credential: Credential,
    command: str,
    location: Location,
    step: StepPlan,
) -> GateDecision:
    """swap waits for its env's consumers to pick up the stage; a step removing the previous value (clear, trim, a
    replacing stage) waits for every env's and the soak after the swap, and only a dev or staging consumer holding it
    back is `foreign`: the step is left for a later pass, never a stop."""
    if command == "stage" and not step.record.get("removed"):
        return GateDecision(True, "stage adds the new value only to the verifiers' set")
    if not credential.consumers_complete or credential.live_copies:
        return GateDecision(
            False,
            "consumer inventory incomplete or unmanaged copies remain: "
            + "; ".join(credential.live_copies),
        )
    previous_step = last_step(location)
    if (
        command == "swap"
        and previous_step
        and previous_step["action"] == "dual-key-swap"
    ):
        return GateDecision(
            True,
            "re-swap (rollback): the journaled swap already proved every consumer holds both values",
        )
    if command in PREDECESSOR and (
        previous_step is None or previous_step["action"] != PREDECESSOR[command]
    ):
        found = previous_step["action"] if previous_step else "none"
        return GateDecision(
            False,
            f"{command} needs a journaled {PREDECESSOR[command]} of {location} as the last step (found {found}); "
            "steps run before the journal existed cannot be gated",
        )
    since = step.since or datetime.fromisoformat(previous_step["ts"])
    soak = credential.soak
    elapsed = ctx.now() - since

    def consumers(skip_prod: bool = False) -> list:
        # A swap removes no value: an old revision still finishing what it accepted before the stage verifies nothing new.
        return cutover.evaluate(
            credential,
            ctx.store,
            ctx.signals,
            max(since, datetime.fromisoformat(previous_step["ts"])),
            {location, previous_of(location)},
            drain=command != "swap",
            skip_prod=skip_prod,
            written=step_wrote(previous_step),
        )

    if command in ("stage", "trim") and step.record.get("removed"):
        minimum = minimum_previous(credential)
        if elapsed < minimum:
            return GateDecision(
                False,
                f"previous lifetime not over: {elapsed} of {minimum} since the swap",
            )
    if (
        command == "stage"
        and step.record.get("removed")
        and previous_step["action"] == "dual-key-swap"
        and pickup_complete(previous_step)
    ):
        # The journaled pickup already proved every consumer holds the swap; a later out-of-band deploy (a stale pickup
        # receipt) or a draining container must not hold back the value only that swap demoted.
        if elapsed < soak:
            return GateDecision(
                False, f"soak not over: {elapsed} of {soak} since the swap"
            )
        if location.env == installation.prod_environment():
            # A prod swap's journaled pickup speaks for prod's consumers, so only dev and staging are read.
            statuses = consumers(skip_prod=True)
            kept = cutover.prod_only(statuses)
            others = [status for status in statuses if status not in kept]
            refused = cutover.gate(others, True) if others else None
            if refused and not refused.allowed:
                return GateDecision(False, refused.reason, foreign=True)
        return GateDecision(
            True,
            "the swap's pickup is journaled complete; soak and previous lifetime are over",
        )
    statuses = consumers()
    # A restart or next-run reader of the previous step's writes has the soak since it to re-read; the old value stays
    # accepted as PREVIOUS until clear, so only a removing step (clear, trim, a replacing stage) also waits out the soak.
    everyone = cutover.gate(statuses, elapsed >= soak)
    own = statuses if location.env != installation.prod_environment() else cutover.prod_only(statuses)
    decision = cutover.gate(own, elapsed >= soak)
    lines = "; ".join(status.line() for status in statuses)
    removing = command in SOAKED or step.record.get("removed")
    if removing and elapsed < soak:
        return GateDecision(
            False,
            f"soak not over: {elapsed} of {soak} since the swap; cutover: {lines}",
        )
    if removing and decision.allowed and not everyone.allowed:
        return GateDecision(False, f"{everyone.reason}; cutover: {lines}", foreign=True)
    return GateDecision(
        decision.allowed, f"{decision.reason}; cutover: {lines}", decision.waiting
    )


@dataclass
class StepResult:
    command: str
    allowed: bool
    reason: str
    lines: list[str]
    written: list[Location]
    # Set by a deferred attempt that passed its gate: the planned write, for `commit` to send with others.
    pending: "Pending | None" = None
    waiting: bool = False
    foreign: bool = False


@dataclass
class Pending:
    credential: Credential
    command: str
    location: Location
    step: StepPlan
    before: dict[Location, str]


def attempt(
    ctx: Context,
    credential: Credential,
    command: str,
    location: Location,
    execute: bool,
    *,
    defer: bool = False,
) -> StepResult:
    """Plan and gate one step, and write it when executing and allowed; a refused gate is a result, not an error.
    With `defer` an allowed write is only planned (`StepResult.pending`); `commit` sends it, alone or with others."""
    if execute and (
        command == "stage" or (command == "swap" and last_step(location) is None)
    ):
        credential.require_activation()
    client = ctx.store
    step = plan(client, credential, command, location)
    decision = step_gate(ctx, credential, command, location, step)
    writing = execute and decision.allowed
    lines = [
        f"{'write' if writing else 'would write'} {loc} = {_fps(split_list(value)) or '(empty)'}"
        for loc, value in sorted(step.values.items())
    ]
    lines.append(
        f"gate: {'allowed' if decision.allowed else 'refused'}: {decision.reason}"
    )
    result = StepResult(
        command,
        decision.allowed,
        decision.reason,
        lines,
        [],
        waiting=decision.waiting,
        foreign=decision.foreign,
    )
    if not writing:
        return result
    result.pending = Pending(
        credential,
        command,
        location,
        step,
        {loc: client.get_secret(loc).value.fp for loc in step.values},
    )
    if defer:
        return result
    [outcome] = commit(ctx, [result.pending])
    if isinstance(outcome, Exception):
        raise outcome
    result.written = outcome
    result.pending = None
    return result


def step_record(
    credential: Credential, command: str, location: Location, fps: dict, record: dict
) -> dict:
    return {
        "credential": credential.id,
        "module": "dual_key",
        "mode": "execute",
        "action": f"dual-key-{command}",
        "location": str(location),
        "fps": fps,
        **record,
    }


def adopt_unjournaled(client, location: Location) -> str | None:
    """Journals, as of now, the step a stopped run wrote but never journaled: the step planned after the last journaled
    one, when every location it writes serves exactly the fingerprint it planned. Returns the step adopted; any other
    pair is left to `plan`, which refuses it."""
    journaled = [
        r
        for r in state.read_journal()
        if r.get("mode") == "execute" and r.get("location") == str(location)
    ]
    steps = [r for r in journaled if str(r.get("action", "")).startswith("dual-key-")]
    done = steps[-1]["ts"] if steps else ""
    planned = [r for r in journaled if r.get("action") == PLANNED and r["ts"] > done]
    if not planned:
        return None
    step = planned[-1]
    if any(
        _literal(client, Location.parse(loc)).fp != fp
        for loc, fp in step["fps"].items()
    ):
        return None
    record = {k: v for k, v in step.items() if k not in ("id", "ts", "action", "step")}
    state.append({**record, "action": f"dual-key-{step['step']}"})
    return step["step"]


def commit(ctx: Context, pending: list[Pending]) -> list:
    """Writes several gated steps in the batches the store plans for them together (`write_together`); each step
    then reads back and journals on its own. Per step: the written locations, or the exception `attempt` would have
    raised (WrittenError once any of its locations changed). A step whose read-back fails is never journaled, so it does
    not count as written for any later gate, whatever the others did."""
    client = ctx.store
    # The write time, not the gate time: a deploy between the two must not count as picking up these values.
    written_at = ctx.now()
    steps = [
        step_record(
            item.credential,
            item.command,
            item.location,
            {str(loc): value.fp for loc, value in sorted(item.step.values.items())},
            item.step.record,
        )
        for item in pending
    ]
    for item, step in zip(pending, steps):
        state.append(
            {
                **step,
                "ts": written_at.isoformat(),
                "action": PLANNED,
                "step": item.command,
            }
        )
    errors = write_together(client, [p.step.values for p in pending])
    results: list = []
    for item, step, error in zip(pending, steps, errors):
        try:
            if error is not None:
                raise error
            for loc, value in item.step.values.items():
                if client.get_secret(loc).value.reveal() != value.reveal():
                    raise RotationError(f"{loc} did not read back the written value")
            state.append({"ts": written_at.isoformat(), **step})
        except Exception as error:
            written = changed_locations(client, item.before)
            if written:
                wrapped = WrittenError(error, written)
                wrapped.__cause__ = error
                results.append(wrapped)
            else:
                results.append(error)
            continue
        results.append(sorted(item.step.values))
    return results


def run(
    ctx: Context,
    credential: Credential,
    command: str,
    location: Location,
    execute: bool,
) -> list[str]:
    adopted = execute and adopt_unjournaled(ctx.store, location)
    if adopted == command:
        return [f"{location}: journaled the {command} a stopped run wrote unjournaled"]
    result = attempt(ctx, credential, command, location, execute)
    if execute and not result.allowed:
        raise RotationError(f"{command} refused: {result.reason}")
    return result.lines


def current_locations(credential: Credential) -> list[Location]:
    """The `<KEY>` locations of a dual_key entry: every location whose `<KEY>_PREVIOUS` is listed beside it."""
    listed = set(credential.locations)
    keys = [
        loc
        for loc in credential.locations
        if not loc.key.endswith("_PREVIOUS") and previous_of(loc) in listed
    ]
    if not keys:
        raise RotationError(
            f"{credential.id}: no location lists its <KEY>_PREVIOUS beside it"
        )
    if "anchor" in credential.provider:
        location = Location.parse(credential.provider["anchor"])
        if location not in keys:
            raise RotationError(
                f"{credential.id}: anchor must list its current/PREVIOUS pair"
            )
        return [location]
    return sorted(keys)


def last_stage(credential: Credential, location: Location) -> dt.date | None:
    stages = [
        rotation_date(datetime.fromisoformat(step["ts"]))
        for step in state.dual_key_steps(str(location))
        if step["action"] == "dual-key-stage"
    ]
    return max(stages) if stages else credential.last_rotated


def stage_due(credential: Credential, location: Location, today: dt.date) -> bool:
    last = last_stage(credential, location)
    if last is None:
        return True
    return last + timedelta(days=credential.cadence_days or 0) <= today


def next_commands(
    client, credential: Credential, location: Location, today: dt.date
) -> list[str]:
    """The pipeline's candidates for this window, in order: swap a staged value; else trim (list mode) or
    clear (one-value mode) what the last swap demoted; else stage when due."""
    last = last_step(location)
    if last is not None and last["action"] == "dual-key-stage":
        return ["swap"]
    candidates = []
    shrink = "trim" if credential.keep_previous is not None else "clear"
    if credential.keep_previous != 1 and (
        shrink == "trim" or (last is not None and last["action"] == "dual-key-swap")
    ):
        try:
            plan(client, credential, shrink, location)
            candidates.append(shrink)
        except UnjournaledDemotion:
            raise
        except RotationError:
            pass
    if stage_due(credential, location, today):
        candidates.append("stage")
    return candidates


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dual_key",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("location", help="env:/path:KEY of the current value")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--registry", type=Path, help="default: the installation's paths.registry")
    args = parser.parse_args(argv)
    try:
        location = Location.parse(args.location)
        credential = registry.credential_for_location(
            registry.load(args.registry), location
        )
        ctx = Context(store=installation.secret_store())
        for line in run(ctx, credential, args.command, location, args.execute):
            print(line)
    except RotationError as error:
        if foreign(error):
            print_frames(error)
        print(f"refused: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print_frames(error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
