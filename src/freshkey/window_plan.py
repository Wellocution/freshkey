# SPDX-License-Identifier: FSL-1.1-ALv2
"""Plan-time check that every window entry's steps can finish where they run, from typical pickup durations.

The daily window writes each dual-key stage and waits for its pickups and soak, then writes the swap and waits for
its pickups; a clear or trim carried from the day before runs first, so a dual-key unit is budgeted three steps
unless it keeps one previous value, which the next stage retires. Each step counts every pickup, though a stage,
clear or trim redeploys only those bound to PREVIOUS, so the budget is an upper bound. A plain rotation waits for
one step's pickups. A clear or trim runs in the hourly pass when those pickups fit there (`step_time.fits_hourly`,
the rule the pass's write gate applies) and in the daily window otherwise."""

import re
from datetime import timedelta

import yaml

from . import installation, pickup
from .reach_map import ReachMap
from .registry import DUAL_KEY, Credential, Registry
from .step_time import HOURLY_TIME, fits_hourly, write_time
from .window import window_budget, window_stop_margin


def window_time() -> timedelta:
    return window_budget() - window_stop_margin()


def _minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


def lane_problems(credential) -> list[str]:
    """A dispatched workflow's resource lane (`pickup.resources`, keyed by its `consumers.modal` concurrency inputs) must
    be keyed by no input its GitHub concurrency group ignores, or two dispatches GitHub queues in one group could run
    side by side and cancel a pending run."""
    problems = []
    for target in pickup.targets(credential):
        if target["kind"] != "modal-redeploy":
            continue
        consumer = pickup.consumers()["modal-redeploy"]
        workflow = consumer.workflow(target)
        spec = yaml.safe_load((installation.github_workflows() / workflow).read_text())
        blocks = [spec.get("concurrency")] + [
            job.get("concurrency") for job in (spec.get("jobs") or {}).values()
        ]
        groups = [
            block["group"] if isinstance(block, dict) else block
            for block in blocks
            if block is not None
        ]
        read = {
            name
            for group in groups
            for name in re.findall(r"inputs\.(\w+)", str(group))
        }
        if missing := set(consumer.workflows[workflow]["concurrency"]) - read:
            problems.append(
                f"{credential.id}: {workflow}'s concurrency group ignores {', '.join(sorted(missing))}, "
                "which its resource lane is keyed by"
            )
    return problems


def entry_plan(credential: Credential, reach: ReachMap) -> tuple[list[str], list[str]]:
    """(problems, flags) for one registry entry; an entry outside the window, or with no prod location, has none."""
    if not (credential.in_window and credential.window_enrolled):
        return [], []
    credential.require_valid()
    if not any(location.env == installation.prod_environment() for location in credential.locations):
        return [], []
    if problems := lane_problems(credential):
        return problems, []
    step, path = write_time([credential], reach)
    minutes = _minutes(step)
    flags, budget = [], window_time()
    if credential.module != DUAL_KEY:
        if step >= budget:
            problems.append(
                f"{credential.id}: its write and pickups take about {minutes}m ({path}), past the window's "
                f"{_minutes(budget)}m"
            )
        return problems, flags
    steps = 2 if credential.keep_previous == 1 else 3
    window_cost = credential.soak + steps * step
    if window_cost >= budget:
        problems.append(
            f"{credential.id}: stage soak {_minutes(credential.soak)}m plus {steps} steps of about {minutes}m "
            f"({path}) is {_minutes(window_cost)}m, past the window's {_minutes(budget)}m"
        )
    if (
        credential.keep_previous == 1
        and credential.cadence_days == 1
        and not fits_hourly([credential], reach)
    ):
        flags.append(
            f"{credential.id}: keep_previous 1 stages and swaps every day through steps of about {minutes}m "
            f"({path}), past the hourly pass's {_minutes(HOURLY_TIME)}m, about {_minutes(window_cost)}m of "
            "window time"
        )
    return problems, flags


def plan(registry: Registry, reach: ReachMap | None = None) -> tuple[list[str], list[str]]:
    """(problems, flags) over every active registry entry; a default store with no topology has no syncs to time."""
    if reach is None:
        _, default = installation.store_settings()
        reach = (
            ReachMap({})
            if default in installation.stores_without_topology()
            else ReachMap.load()
        )
    problems, flags = [], []
    for credential in registry.credentials:
        found, flagged = entry_plan(credential, reach)
        problems += found
        flags += flagged
    return problems, flags
