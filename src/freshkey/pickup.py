# SPDX-License-Identifier: FSL-1.1-ALv2
"""Explicit deployment pickups, with durable receipts bound to the source values."""

import json
import re
import subprocess
import sys
import threading
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from functools import cache, partial
from itertools import combinations

from . import installation, plugins, shared_reads, state, transient
from .ambient import describe, progress
from .interfaces import Consumer
from .model import Location
from .secret import BudgetStop, RotationError
from .store import resolved_value

# How often a waiting pickup re-reads the host's memory and the window's stop (`Guard`); a release wakes it at once.
ADMISSION_POLL_S = 1.0
# With the host's memory unreadable, the budget is this many pickups of the default estimate (`Consumer.memory_mb`).
FALLBACK_PICKUPS = 6
# Room after the last guard check for an in-flight Cloud Run update and the window's own stop.
STOP_MARGIN = timedelta(minutes=10)
DESCRIBE_TIMEOUT_S = 120
BUDGET_STOP = "window budget exhausted during pickups; resume pending rotation"
ABANDONED = "pickup abandoned: another pickup of this step failed"
STDERR_SUMMARY_CHARS = 200
# `run services update` passes secret names and version numbers in --update-secrets, never values.
SUMMARIZED_GCLOUD = {
    ("gcloud", "artifacts", "docker", "tags"),
    ("gcloud", "run", "services", "describe"),
    ("gcloud", "run", "services", "update-traffic"),
    ("gcloud", "run", "services", "update"),
    ("gcloud", "run", "revisions", "describe"),
    ("gcloud", "run", "revisions", "list"),
    ("gcloud", "secrets", "versions", "list"),
    ("gcloud", "secrets", "versions", "describe"),
}
_ASSIGNMENT = re.compile(r"=\S+")
_LONG_RUN = re.compile(r"[A-Za-z0-9+/_.~-]{20,}=*")
_HEX_RUN = re.compile(r"[0-9A-Fa-f]{16,}")
# Lowercase resource names (services, revisions, regions, paths) stay readable; random key material has uppercase
# letters or long unbroken segments.
_RESOURCE_NAME = re.compile(r"[a-z0-9]{1,15}(?:[-./][a-z0-9]{1,15})*")


def targets(credential):
    unique = []
    for item in credential.consumers:
        for target in item.pickups or []:
            validate(target)
            if target not in unique:
                unique.append(target)
    return unique


def nonprod(target):
    return all(Location.parse(source).env != installation.prod_environment() for source in target["sources"])


def _with_targets(credential, keep):
    targets(credential)
    consumers = [
        item
        if item.signals is None and item.pickups is None
        else replace(item, pickups=[t for t in item.pickups or [] if keep(t)])
        for item in credential.consumers
    ]
    return replace(credential, consumers=consumers)


def prod_part(credential):
    """The credential with only its prod pickups, the ones whose failure may stop prod."""
    return _with_targets(credential, lambda target: not nonprod(target))


def nonprod_part(credential):
    return _with_targets(credential, nonprod)


def consumers() -> dict[str, Consumer]:
    """The installed pickup kinds (`freshkey.consumers` entry points)."""
    return plugins.loaded(plugins.CONSUMERS)


def validate(target):
    if not isinstance(target, dict) or target.get("kind") not in consumers():
        raise RotationError("pickup requires a supported kind")
    sources = target.get("sources")
    if not isinstance(sources, list) or not sources:
        raise RotationError("pickup requires explicit store sources")
    environments = installation.settings()["environments"]
    for source in sources:
        if Location.parse(source).env not in environments:
            raise RotationError("pickup source must name a known environment")
    kind = target["kind"]
    required = consumers()[kind].required
    if any(not target.get(key) for key in required):
        raise RotationError(f"{kind} requires {', '.join(required)}")
    if any(
        not isinstance(target[key], str)
        for key in required
        if key not in {"apps", "bindings", "keys"}
    ):
        raise RotationError(f"{kind} requires string names")
    consumers()[kind].validate(target)


def _cli(args, value=None, *, expect_json=True, capture_value=False, env=None):
    stdin = {"input": value} if value is not None else {"stdin": subprocess.DEVNULL}
    # A describe is a read on a cutover check's critical path; only deploys and updates may run long.
    timeout = (
        DESCRIBE_TIMEOUT_S
        if args[:2] == ["gcloud", "run"] and args[3:4] == ["describe"]
        else 1800
    )
    result = transient.run(
        args,
        lambda: subprocess.run(
            args, **stdin, capture_output=True, text=True, timeout=timeout, env=env
        ),
    )
    if result.returncode:
        message = f"pickup {args[0]} command failed ({result.returncode})"
        # Provider stderr can echo stdin or a request containing a credential, so only gcloud commands that never
        # carry a value get a summary, and only of their sanitized ERROR lines.
        if tuple(args[:4]) in SUMMARIZED_GCLOUD and (
            summary := _gcloud_error_summary(result.stderr)
        ):
            message += f": {summary}"
        raise RotationError(message)
    if capture_value:
        return result.stdout
    return json.loads(result.stdout or "null") if expect_json else None


def _redact_run(match):
    run = match.group(0)
    return run if _RESOURCE_NAME.fullmatch(run) else "[redacted]"


def _gcloud_error_summary(stderr):
    text = " ".join(
        line.strip()
        for line in (stderr or "").splitlines()
        if line.startswith("ERROR:")
    )
    text = _ASSIGNMENT.sub("=[redacted]", text)
    text = _LONG_RUN.sub(_redact_run, text)
    text = _HEX_RUN.sub("[redacted]", text)
    return text[:STDERR_SUMMARY_CHARS]


def _values(infisical, target):
    return {
        source: resolved_value(infisical, Location.parse(source))
        for source in target["sources"]
    }


def _fps(values):
    return {source: value.fp for source, value in values.items()}


def _receipt_matches(receipt, values) -> bool:
    """Receipts journaled before fingerprints were cut to 8 hex hold the full SHA-256, which starts with the same 8."""
    return {source: fp[:8] for source, fp in receipt["fps"].items()} == _fps(values)


class Guard:
    """Checked before a pickup starts, while it waits, and before a Cloud Run mutation."""

    def __init__(self, now, deadline):
        self.now, self.deadline = now, deadline
        self.failed = threading.Event()

    def __call__(self):
        if self.failed.is_set():
            raise RotationError(ABANDONED)
        if self.deadline is not None and self.now() >= self.deadline - STOP_MARGIN:
            raise BudgetStop(BUDGET_STOP)


def resources(target):
    """What a pickup deploys to; two pickups sharing any of these never run at once. A kind naming nothing would run
    beside every other deploy, so it fails here, and its entry runs alone (`window.retirement_resources`)."""
    found = consumers()[target["kind"]].resources(target)
    if not found:
        raise RotationError(
            f"{target['kind']}: resources() names nothing this pickup deploys to; return each service it deploys"
        )
    return found


def takes_turns(target) -> bool:
    return consumers()[target["kind"]].deploys_in_deliver


def memory_mb(target) -> int:
    return consumers()[target["kind"]].memory_mb


def deliver_memory_mb(target) -> int:
    consumer = consumers()[target["kind"]]
    return consumer.memory_mb if consumer.deliver_memory_mb is None else consumer.deliver_memory_mb


def available_memory_mb() -> int | None:
    """What the host can still give without swapping: Linux MemAvailable, or macOS free, inactive and speculative
    pages; None on another system or when unreadable."""
    try:
        if sys.platform == "linux":
            with open("/proc/meminfo") as meminfo:
                return next(
                    int(line.split()[1]) // 1024
                    for line in meminfo
                    if line.startswith("MemAvailable:")
                )
        if sys.platform == "darwin":
            stat = subprocess.run(
                ["vm_stat"], capture_output=True, text=True, timeout=5, check=True
            ).stdout
            page = int(re.search(r"page size of (\d+) bytes", stat)[1])
            pages = sum(
                int(re.search(rf"Pages {kind}:\s+(\d+)", stat)[1])
                for kind in ("free", "inactive", "speculative")
            )
            return pages * page // 2**20
    except (OSError, StopIteration, subprocess.SubprocessError, TypeError, ValueError) as error:
        _memory_unreadable(describe(error))
    return None


@cache
def _memory_unreadable(why: str) -> None:
    progress(
        f"host memory unreadable ({why}); pickups get {FALLBACK_PICKUPS * Consumer.memory_mb} MB, "
        f"{FALLBACK_PICKUPS} of the default estimate"
    )


def memory_budget_mb() -> int:
    """The memory pickups may use: what the host can still give less `window.memory_reserve_mb`, which covers what
    runs unadmitted (the runner itself, cutover checks' verify reads, manual deploys); unreadable, FALLBACK_PICKUPS
    pickups of the default estimate. A pickup's receipt re-check is admitted, not covered (`Admission.checking`)."""
    available = available_memory_mb()
    if available is None:
        return FALLBACK_PICKUPS * Consumer.memory_mb
    return available - installation.settings()["window"]["memory_reserve_mb"]


class Admission:
    """The one door every pickup's deliver passes, across every lane and pool of the run. A deliver is admitted with
    its memory (`Consumer.deliver_memory_mb`) and, for a kind whose `deliver` returns once the deploy took
    (`takes_turns`), all its resources, in one step, or waits holding neither; a receipt re-check that runs more than
    its deliver is admitted the same way with the difference (`checking`). Memory: its estimate fits in the budget
    (`memory_budget_mb`) beside every admitted estimate; the budget is read live, so it already counts what running
    pickups use and their estimates count twice, a bias toward fewer at once. A zero estimate always fits, and one
    charge is always admitted when none is held. Resources: a deliver with its receipt, a re-check, or one verify read
    (`reading`), holds all its target's resources, so no deliver overlaps another on a resource and no read sees
    another's deploy half done. Prod first: a dev or staging pickup waits while a prod one waits for memory (if it
    needs memory itself) or for any of its resources, so prod waits for at most one round of running non-prod
    pickups. Nothing admitted waits for anything more, and a thread already admitted counts its own resources as free
    and its memory as charged, so admission never deadlocks. A round's peak counts delivers whatever their charge."""

    def __init__(self):
        self._changed = threading.Condition()
        self._held: dict[tuple, int] = {}
        self._prod_waiting: Counter = Counter()
        self._prod_short = 0
        self._admitted: dict[int, int] = {}
        self._delivering: set[int] = set()
        self._rounds: list[dict] = []

    def _fits(self, mb: int, prod: bool) -> bool:
        if not mb or not self._admitted:
            return True
        if not prod and self._prod_short:
            return False
        return sum(self._admitted.values()) + mb <= memory_budget_mb()

    def _blocked(self, wanted, me, prod) -> bool:
        return any(
            self._held.get(resource, me) != me
            or (not prod and resource not in self._held and self._prod_waiting[resource])
            for resource in wanted
        )

    def admitted(self, target, guard=None):
        """One deliver's turn."""
        return self._door(target, guard, deliver_memory_mb(target), delivering=True)

    def checking(self, target, guard=None):
        """One receipt re-check's turn, charged what the kind's `memory_mb` exceeds its deliver's charge by; a kind
        whose re-check runs no more than its deliver re-checks without a turn."""
        mb = memory_mb(target) - deliver_memory_mb(target)
        return self._door(target, guard, mb, delivering=False) if mb > 0 else nullcontext()

    @contextmanager
    def _door(self, target, guard, mb, delivering):
        me = threading.get_ident()
        wanted = resources(target) if takes_turns(target) else set()
        mb = 0 if me in self._admitted else mb
        prod = not nonprod(target)
        short = False
        with self._changed:
            if prod:
                self._prod_waiting.update(wanted)
            try:
                while True:
                    fits = self._fits(mb, prod)
                    if prod and short == fits:
                        short = not fits
                        self._prod_short += 1 if short else -1
                    if fits and not self._blocked(wanted, me, prod):
                        break
                    if guard is not None:
                        guard()
                    self._changed.wait(ADMISSION_POLL_S)
            finally:
                if prod:
                    self._prod_waiting.subtract(wanted)
                    self._prod_short -= short
                    self._changed.notify_all()
            mine = [resource for resource in wanted if resource not in self._held]
            self._held.update(dict.fromkeys(mine, me))
            if mb:
                self._admitted[me] = mb
            if delivering:
                self._delivering.add(me)
                for seen in self._rounds:
                    seen["peak"] = max(seen["peak"], len(self._delivering))
        try:
            yield
        finally:
            with self._changed:
                for resource in mine:
                    del self._held[resource]
                if mb:
                    del self._admitted[me]
                self._delivering.discard(me)
                self._changed.notify_all()

    def reading(self, target):
        """One verify read's turn on its target's resources; a read takes no memory budget (the reserve covers it)."""
        return self._door(target, None, 0, delivering=False)

    @contextmanager
    def round_(self):
        """Yields {"peak": the most delivers admitted at once, across every lane, while the round is open}."""
        seen = {"peak": 0}
        with self._changed:
            self._rounds.append(seen)
        try:
            yield seen
        finally:
            with self._changed:
                self._rounds = [other for other in self._rounds if other is not seen]


ADMISSION = Admission()


def _source_cutoff(target, since, journal=None):
    """The last dual-key step at or before `since` that wrote one of the target's sources, else `since`: a stage or
    clear writes only PREVIOUS, so a target bound to the current key alone keeps its receipt from the swap."""
    from .cutover import parse_time

    sources = set(target["sources"])
    return max(
        (
            stamp
            for r in (state.read_journal() if journal is None else journal)
            if r.get("mode") == "execute"
            and str(r.get("action", "")).startswith("dual-key-")
            and sources & set(r.get("fps") or {})
            and (stamp := parse_time(r["ts"])) <= since
        ),
        default=since,
    )


def _receipt(target, since, infisical):
    from .cutover import parse_time

    journal = state.read_journal()
    cutoff = _source_cutoff(target, since, journal)
    receipts = [
        r
        for r in journal
        if r.get("action") == "pickup"
        and r.get("mode") == "execute"
        and r.get("pickup_target") == target
        and parse_time(r["started_at"]) > cutoff
    ]
    if not receipts:
        return None
    latest = receipts[-1]
    return latest if _receipt_matches(latest, _values(infisical, target)) else None


def drained_at(credential, since):
    """When the last receipt of `credential` started after `since`, of a kind that drains old instances, passes that
    drain, or None without one."""
    from .cutover import parse_time

    draining = [(t, drain) for t in targets(credential) if (drain := consumers()[t["kind"]].drain)]
    stamps = [
        parse_time(r["ts"]) + drain
        for r in state.read_journal()
        if r.get("action") == "pickup"
        and r.get("mode") == "execute"
        for target, drain in draining
        if r.get("pickup_target") == target and parse_time(r["started_at"]) > since
    ]
    return max(stamps) if stamps else None


def _since(credential):
    from .cutover import parse_time

    pending = state.pending_propagation(credential.id)
    if pending:
        return parse_time(pending["propagated_at"])
    steps = [
        step
        for location in credential.locations
        for step in state.dual_key_steps(str(location))
    ]
    return max((parse_time(step["ts"]) for step in steps), default=None)


def perform(ctx, credential, since=None, deadline=None):
    """Every target at once, as far as memory allows and one per deployed resource, a Modal workflow's targets after a
    write as one merged run; each journals its own receipt. On the first failure nothing new starts, waiting pickups give up,
    and that failure is raised once the rest stop."""
    if since is None:
        since = _since(credential)
    guard = Guard(ctx.now, deadline)
    if since is None:
        # A shared run covers only a journaled write, so with none each target deploys on its own.
        jobs = [
            (target, partial(_perform_one, ctx, credential, target, since, guard))
            for target in targets(credential)
        ]
    else:
        jobs = [
            job[:2] for job in _jobs(ctx, [[credential]], {credential.id: since}, guard)
        ]
    _schedule(jobs, guard)


def _merged(group):
    """One deploy that delivers every grouped target's sources, as the kind merges them (`Consumer.merged`)."""
    merged = {
        **group[0],
        "sources": list(
            dict.fromkeys(source for target in group for source in target["sources"])
        ),
    }
    merged = consumers()[merged["kind"]].merged(merged, group)
    validate(merged)
    return merged


def batch_jobs(credentials):
    """The pickups of several credentials' writes as (target, [(credential, own target)]): a Modal target identical
    apart from its sources, a Cloud Run service several credentials list, or any targets of one Modal workflow, environment
    and ref (as its merged run when their services differ) become one shared deploy. Raises
    when the credentials cannot share a step: a conflicting binding, or two deploys for different credentials on one
    resource, where the later deploy would replace what the earlier credential's receipt proves."""
    members = list({credential.id: credential for credential in credentials}.values())
    groups = {}
    for credential in members:
        for target in targets(credential):
            consumer = consumers()[target["kind"]]
            key = (
                consumer.merge_key(target)
                if consumer.shares_runs
                else (credential.id, json.dumps(target, sort_keys=True))
            )
            groups.setdefault(key, []).append((credential, target))
    jobs = []
    for group in groups.values():
        one_owner = len({credential.id for credential, _ in group}) == 1
        if len(group) == 1 or (
            one_owner and not consumers()[group[0][1]["kind"]].merges_own_targets
        ):
            jobs += [(target, [(credential, target)]) for credential, target in group]
        else:
            jobs.append((_merged([target for _, target in group]), group))
    for (one, first), (other, second) in combinations(jobs, 2):
        owners = {credential.id for credential, _ in first + second}
        if len(owners) > 1 and resources(one) & resources(other):
            raise RotationError(
                f"pickups of {', '.join(sorted(owners))} deploy one resource separately"
            )
    return jobs


def batchable(credentials):
    try:
        batch_jobs(credentials)
    except RotationError:
        return False
    return True


def batches(credentials):
    """Credentials that have each written, in groups that can each share a step (`batch_jobs`): each joins the first
    group it can share with, so every deploy those credentials can share runs once."""
    groups = []
    for credential in credentials:
        group = next(
            (group for group in groups if batchable(group + [credential])), None
        )
        if group is None:
            groups.append([credential])
        else:
            group.append(credential)
    return groups


def perform_groups(ctx, groups, deadline=None):
    """One wave's pickups for groups of credentials that have each written (`batches`): a deploy a group shares runs
    once and journals a receipt for each member, and a resource two groups deploy separately is deployed for each in
    their order, never both at once; failure, deadline and concurrency handling are perform's."""
    since = {
        credential.id: _since(credential) for group in groups for credential in group
    }
    guard = Guard(ctx.now, deadline)
    _schedule(
        [job[:2] for job in _jobs(ctx, groups, since, guard)], guard, in_order=True
    )


def perform_each(ctx, credentials, deadline=None):
    """`perform_groups` on `batches`, except that a failed deploy fails only the credentials it serves and the other
    pickups still run: each failure by credential id. The deadline still raises."""
    since = {credential.id: _since(credential) for credential in credentials}
    guard = Guard(ctx.now, deadline)
    failures = {}

    def owned(run, owners):
        def job():
            try:
                run()
            except BudgetStop:
                raise
            except Exception as error:
                failures.update(dict.fromkeys(owners, error))

        return job

    jobs = _jobs(ctx, batches(credentials), since, guard)
    _schedule(
        [(target, owned(run, owners)) for target, run, owners in jobs],
        guard,
        in_order=True,
    )
    return failures


def _jobs(ctx, groups, since, guard):
    """Each pickup as (target, run, ids of the credentials it serves)."""
    jobs = []
    for group in groups:
        for target, entries in batch_jobs(group):
            if len(entries) == 1:
                [(credential, own)] = entries
                run = partial(
                    _perform_one, ctx, credential, own, since[credential.id], guard
                )
            else:
                run = partial(_perform_shared, ctx, target, entries, since, guard)
            owners = {credential.id for credential, _ in entries}
            jobs.append((target, run, owners))
    return jobs


def covers(shared, target, since, started):
    """A shared deploy stands for a credential's own target only when it started after that credential's write
    and delivered every one of the target's sources the same way."""
    if since is None or started <= since:
        return False
    if not set(target["sources"]) <= set(shared["sources"]):
        return False
    return consumers()[target["kind"]].delivers(shared, target)


def _receipt_holds(ctx, target, since, guard):
    if since is None or (receipt := _receipt(target, since, ctx.store)) is None:
        return False
    with ADMISSION.checking(target, guard):
        return consumers()[target["kind"]].receipt_holds(ctx, target, receipt, since)


def _perform_shared(ctx, shared, entries, since, guard):
    if all(
        _receipt_holds(ctx, target, since[credential.id], guard)
        for credential, target in entries
    ):
        return
    with ADMISSION.admitted(shared, guard):
        _deliver_shared(ctx, shared, entries, since, guard)


def _deliver_shared(ctx, shared, entries, since, guard):
    guard()
    started = ctx.now()
    values = _values(ctx.store, shared)
    consumer = consumers()[shared["kind"]]
    _require_deliverable(values, consumer)
    for credential, target in entries:
        if not covers(shared, target, since[credential.id], started):
            raise RotationError(
                f"shared {shared['kind']} pickup does not cover {credential.id}'s write"
            )
    shared_reads.invalidate()
    try:
        result = consumer.deliver(ctx, None, shared, values, guard)
    finally:
        shared_reads.invalidate()
    if _fps(values) != _fps(_values(ctx.store, shared)):
        raise RotationError("pickup source changed during deployment")
    owners = sorted({credential.id for credential, _ in entries})
    for credential, target in entries:
        state.append(
            {
                "credential": credential.id,
                "mode": "execute",
                "action": "pickup",
                "pickup_target": target,
                "fps": _fps({source: values[source] for source in target["sources"]}),
                "pickup_result": result,
                "shared_with": owners,
                "started_at": started.isoformat(),
                "ts": ctx.now().isoformat(),
            }
        )


def _schedule(jobs, guard, in_order=False):
    """Runs (target, run) jobs side by side, never two holding one resource; with `in_order` a job also never
    overtakes an earlier queued job it shares a resource with. Each deliver is admitted by memory (`Admission`), and
    a charged job starts only while the running jobs' estimates and its own fit the budget, or none is charged, so
    threads follow memory; a job charged nothing always starts."""
    queue = list(jobs)
    running = {}
    failures = []
    budget = memory_budget_mb()
    with ADMISSION.round_() as seen, ThreadPoolExecutor(max(len(queue), 1)) as pool:
        try:
            while queue or running:
                busy = set().union(*(held for held, _ in running.values()))
                charged = sum(mb for _, mb in running.values())
                room = memory_budget_mb()
                for job in [] if failures else list(queue):
                    target, run = job
                    held = resources(target)
                    estimate = deliver_memory_mb(target)
                    if held & busy or (estimate and charged and charged + estimate > room):
                        if in_order:
                            busy |= held
                        continue
                    queue.remove(job)
                    busy |= held
                    charged += estimate
                    running[pool.submit(run)] = held, estimate
                if not running:
                    break
                done, _ = wait(running, ADMISSION_POLL_S, FIRST_COMPLETED)
                for future in done:
                    del running[future]
                    if (error := future.exception()) is not None:
                        failures.append(error)
                        guard.failed.set()
        except BaseException:
            guard.failed.set()
            raise
    if seen["peak"]:
        progress(
            f"pickups: {len(jobs)} to run, at most {seen['peak']} delivering at once across lanes, "
            f"memory budget {budget} MB"
        )
    if failures:
        raise failures[0]


def _require_deliverable(values, consumer):
    if any(
        not value.reveal()
        and (
            not Location.parse(source).key.endswith("_PREVIOUS")
            or not consumer.may_clear_previous
        )
        for source, value in values.items()
    ):
        raise RotationError(
            "pickup source is empty; only Modal and Cloud Run PREVIOUS slots may be cleared"
        )


def _perform_one(ctx, credential, target, since, guard):
    if _receipt_holds(ctx, target, since, guard):
        return
    with ADMISSION.admitted(target, guard):
        _deliver_one(ctx, credential, target, guard)


def _deliver_one(ctx, credential, target, guard):
    consumer = consumers()[target["kind"]]
    guard()
    shared_reads.invalidate()
    try:
        started, values, result = _deploy_one(ctx, credential, target, guard)
    finally:
        shared_reads.invalidate()
    if consumer.rechecks_sources and _fps(values) != _fps(
        _values(ctx.store, target)
    ):
        raise RotationError("pickup source changed during deployment")
    state.append(
        {
            "credential": credential.id,
            "mode": "execute",
            "action": "pickup",
            "pickup_target": target,
            "fps": _fps(values),
            "pickup_result": result,
            "started_at": started.isoformat(),
            "ts": ctx.now().isoformat(),
        }
    )


def _deploy_one(ctx, credential, target, guard):
    started = ctx.now()
    values = _values(ctx.store, target)
    consumer = consumers()[target["kind"]]
    _require_deliverable(values, consumer)
    result = consumer.deliver(ctx, credential, target, values, guard)
    return started, values, result


def status(target, since, infisical, signals, *, record=False, drain=True):
    """With `drain` False old instances may still be finishing what they accepted: for a stage's pickup every verifier
    checks a token at request or handshake start and nothing is signed with the staged value before the swap, and a
    receipt re-check asks only whether to deploy again, which draining instances do not change."""
    from .cutover import Cutover

    validate(target)
    receipt = _receipt(target, since, infisical)
    if receipt is None:
        return (
            Cutover.PENDING,
            "no journaled pickup receipt after propagation matching source fingerprints",
        )
    with ADMISSION.reading(target):
        seen = consumers()[target["kind"]].verify(
            target, since, receipt, infisical, signals, drain
        )
    if seen.pending:
        return Cutover.PENDING, seen.pending
    receipt = seen.receipt or receipt
    if not _receipt_matches(receipt, _values(infisical, target)):
        return Cutover.PENDING, "pickup source changed during verification"
    if seen.draining:
        return Cutover.PENDING, seen.draining
    if record and receipt.get("replacement"):
        state.append(
            {k: v for k, v in receipt.items() if k not in {"id", "replacement"}}
        )
    return Cutover.CUT_OVER, f"{target['kind']} receipt and live deployment match"
