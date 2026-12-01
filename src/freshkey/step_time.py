# SPDX-License-Identifier: FSL-1.1-ALv2
"""How long a prod write waits for its pickups, from typical durations, and whether it fits before a stop.

The plan check (`window_plan`) and the hourly pass's write gate (`Window.fitting_writes`) both decide with `fits`, so
they cannot disagree: after the Secret Sync wait, a step's pickups run as `pickup` schedules them, beside its automatic
Render and Heroku deploys and the manual ones it owes, each service's at once (`Window.wave_pickups`), then a reserve.
"""

from datetime import datetime, timedelta
from functools import cache

import yaml

from . import installation, pickup
from .reach_map import ReachMap

# Roughly p90 pickup durations from a runner's state log; an installation adds or overrides rows in window.pickup_minutes.
PICKUP_MINUTES = {
    "cloud-run-revision": 6,
    "modal satellite": 5,
    "render": 10,
    "heroku": 5,
}
# A pickup whose consumer names no duration class: about a restart or a rollout.
DEFAULT_PICKUP_MINUTES = 10
# Pickups a write is planned to run at once; the run admits as many as the host's memory allows (`pickup.Admission`).
PLANNED_PICKUPS = 6
WRITE_RESERVE = timedelta(minutes=2)
HOURLY_START_LIMIT = timedelta(minutes=10)
# A revoke owes no pickups; its slowest failing case, a provider's two 300s retries, still ends before the stop.
HOURLY_REVOKE_START_LIMIT = timedelta(minutes=20)
# An hourly pass ends every wait by its stop, so a window starting on the hour does not wait on window.lock for it.
HOURLY_STOP = timedelta(minutes=35)
HOURLY_TIME = HOURLY_STOP - HOURLY_START_LIMIT - pickup.STOP_MARGIN


def pickup_minutes() -> dict[str, int]:
    """PICKUP_MINUTES with the installation's own duration classes (`window.pickup_minutes`) over it."""
    return PICKUP_MINUTES | (installation.settings()["window"].get("pickup_minutes") or {})


@cache
def manual_syncs() -> dict[str, set[str]]:
    """The syncs `paths.step_targets` lists as triggered by hand, by destination; none when it is not set."""
    targets = {}
    if installation.has_path("step_targets"):
        targets = yaml.safe_load(installation.path("step_targets").read_text()) or {}
    return {
        "render": set(targets.get("manual_render_syncs") or []),
        "heroku": set(targets.get("manual_heroku_syncs") or []),
    }


def _schedule_minutes(jobs: list[tuple[set, int]]) -> int:
    """`pickup._schedule` run in order on typical durations: up to PLANNED_PICKUPS at once, never two holding one
    resource, and no job overtaking an earlier one it shares a resource with."""
    queue, running, now = list(jobs), [], 0
    while queue:
        busy = set().union(*(held for _, held in running))
        for job in list(queue):
            if len(running) == PLANNED_PICKUPS:
                break
            held, minutes = job
            if held & busy:
                busy |= held
                continue
            queue.remove(job)
            busy |= held
            running.append((now + minutes, held))
        now = min(end for end, _ in running)
        running = [(end, held) for end, held in running if end > now]
    return max([now] + [end for end, _ in running])


def _delivers(members: list, written: dict[str, set[str]]) -> bool:
    """Whether a pickup redeploys for this write: `pickup.perform` keeps the receipt of a target none of whose sources
    the write changed while it holds (a later run of the pickup's own deploy stands in for it), and a shared run
    deploys once any member's does not hold."""
    return any(
        credential.id not in written or written[credential.id] & set(target["sources"])
        for credential, target in members
    )


def write_time(
    credentials: list, reach: ReachMap, written: dict[str, set[str]] | None = None
) -> tuple[timedelta, str]:
    """The time from writing these credentials together until their pickups are done, and how it adds up. Each
    pickup takes its consumer's `expected_minutes`. With `written`, the locations each credential's write changes
    (`dual_key.written_locations`), only pickups bound to one of them count; a credential it omits counts every one."""
    jobs = []
    kinds = []
    durations = {}
    for target, members in pickup.batch_jobs(credentials):
        if written is not None and not _delivers(members, written):
            continue
        consumer = pickup.consumers()[target["kind"]]
        kind, minutes = consumer.duration_class(target), consumer.expected_minutes(target)
        jobs.append((pickup.resources(target), minutes))
        if kind:
            kinds.append(kind)
            durations[kind] = max(durations.get(kind, 0), minutes)
    automatic = set()
    manual = {}
    sync_wait_s = 0.0
    for credential in credentials:
        sync_wait_s = max(sync_wait_s, credential.sync_wait_s)
        for location, syncs in (reach.credentials.get(credential.id) or {}).items():
            if not location.startswith(f"{installation.prod_environment()}:"):
                continue
            for name in syncs:
                destination = (reach.syncs.get(name) or {}).get("destination")
                if destination not in manual_syncs():
                    continue
                if name in manual_syncs()[destination]:
                    manual[name] = destination
                else:
                    automatic.add(destination)
    durations |= {destination: pickup_minutes()[destination] for destination in automatic | set(manual.values())}
    scheduled = _schedule_minutes(jobs)
    slowest = max(set(kinds) | automatic, key=durations.__getitem__, default=None)
    beside = []
    if slowest and scheduled > durations[slowest]:
        beside.append(f"{len(kinds)} pickups {scheduled}m, shared deploys in turn")
    elif slowest:
        beside.append(f"{slowest} {durations[slowest]}m")
    beside += [
        f"manual {name} {durations[kind]}m"
        for name, kind in sorted(manual.items())
    ]
    parts = [f"sync wait {sync_wait_s:g}s"]
    parts += [" beside ".join(beside)] if beside else []
    parts.append(f"reserve {WRITE_RESERVE.seconds // 60}m")
    minutes = max(
        [scheduled]
        + [durations[kind] for kind in automatic]
        + [durations[kind] for kind in manual.values()]
    )
    needed = timedelta(seconds=sync_wait_s, minutes=minutes) + WRITE_RESERVE
    return needed, " + ".join(parts)


def fits(now: datetime, stop_at: datetime, needed: timedelta) -> bool:
    """Whether a write at `now` has its pickups done strictly before the pickup guard's cut (`pickup.Guard`)."""
    return now + needed < stop_at - pickup.STOP_MARGIN


def fits_hourly(
    credentials: list, reach: ReachMap, written: dict[str, set[str]] | None = None
) -> bool:
    """Whether a step the hourly pass starts at its start limit, the latest it starts one, fits before its stop."""
    needed, _ = write_time(credentials, reach, written)
    start = datetime.min
    return fits(start + HOURLY_START_LIMIT, start + HOURLY_STOP, needed)
