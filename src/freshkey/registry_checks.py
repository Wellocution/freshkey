# SPDX-License-Identifier: FSL-1.1-ALv2
"""The core's semantic checks on a parsed registry, with each provider's own checks (`plugin_checks`). Standard library
and PyYAML only: `freshkey check` runs them offline, and an installation adds its own coverage checks on top."""

import datetime
import re

from . import plugin_checks, plugins
from .cadence import window_cadences
from .consumers import live_copies, unsignalled
from .registry import DUAL_KEY, STORE_NATIVE, Credential, Registry, module_for_vendor

MECHANISMS = {
    "store-native",
    "custom",
    "browser-manual",
    "manual",
    "eliminate",
    "never",
    "not-secret",
}
UNSCHEDULED = {"never", "not-secret", "eliminate"}
NOT_ROTATED = {"never", "not-secret"}
RISK_ORDER = ("R0", "R1", "R2", "R3", "unknown")
CADENCES = {1, 7, 30, 60, 90, 180, 365}
WINDOW_MARGIN = datetime.timedelta(hours=6)
MIN_WINDOW_SOAK = datetime.timedelta(minutes=10)
CORE_MODULES = {DUAL_KEY, STORE_NATIVE}


def engine_modules() -> set[str]:
    """Every module a `provider.module` may name: the installed providers and the core's own."""
    return set(plugins.provider_specs()) | CORE_MODULES


def window_modules() -> set[str]:
    return {name for name, spec in plugins.provider_specs().items() if spec.window} | {DUAL_KEY}


def minutes(delta: datetime.timedelta) -> int:
    return int(delta.total_seconds() // 60)


def engine_module(credential: Credential) -> str | None:
    """The module an entry with a provider block rotates through; None for an entry without one."""
    if not credential.provider:
        return None
    return credential.provider.get("module") or module_for_vendor(credential.vendor)


def config_blocker(credential: Credential) -> str | None:
    spec = plugins.provider_spec(engine_module(credential))
    return spec.config_blocker(credential) if spec and spec.config_blocker else None


def owners(reg: Registry) -> dict:
    """Each listed location's first owning entry, active then planned."""
    found = {}
    for credential in reg.credentials + reg.planned:
        for location in credential.listed:
            found.setdefault(location, credential.id)
    return found


def problems(reg: Registry) -> list[str]:
    errors, seen, owner_of = [], set(), {}
    for credential in reg.credentials + reg.planned:
        label = credential.id
        if label in seen:
            errors.append(f"{label}: duplicate id")
        seen.add(label)
        if credential.hold is None and (reason := config_blocker(credential)):
            errors.append(f"{label}: {reason}")
        if credential.risk not in RISK_ORDER:
            errors.append(f"{label}: risk {credential.risk!r} is not one of {list(RISK_ORDER)}")
        errors += cadence_problems(credential)
        if credential.refusal:
            errors.append(credential.refusal)
        if not credential.store_native:
            errors += soak_problems(credential) + window_module_problems(credential)
        module = credential.provider.get("module")
        if module is not None and module not in engine_modules():
            errors.append(f"{label}: provider.module {module!r} is not one of {sorted(engine_modules())}")
        minimum = credential.provider.get("minimum_previous_hours")
        if minimum is not None and (isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 1):
            errors.append(f"{label}: minimum_previous_hours must be a positive whole number")
        if credential.overlap is not None and credential.runbook in (None, "unknown"):
            errors.append(f"{label}: overlap: {credential.overlap} needs a runbook with the swap procedure")
        errors += plugin_checks.problems(credential)
        for location in credential.listed:
            if location in owner_of:
                errors.append(f"{label}: location {location} is also claimed by {owner_of[location]}")
            owner_of[location] = label
    seen_volatile = set()
    for item in reg.volatile_keys:
        if item.location in seen_volatile:
            errors.append(f"volatile_keys: {item.location} is listed twice")
        seen_volatile.add(item.location)
        if item.location in owner_of:
            errors.append(f"volatile_keys: {item.location} is a location of {owner_of[item.location]}")
    return errors


def cadence_problems(credential: Credential) -> list[str]:
    label, mechanism, cadence = credential.id, credential.mechanism, credential.cadence_days
    if mechanism not in MECHANISMS:
        return [f"{label}: mechanism {mechanism!r} is not one of {sorted(MECHANISMS)}"]
    if mechanism in UNSCHEDULED and cadence is not None:
        return [f"{label}: mechanism {mechanism} needs cadence: null, got {cadence}d"]
    if mechanism not in UNSCHEDULED and cadence not in CADENCES:
        shown = "null" if cadence is None else f"{cadence}d"
        return [f"{label}: cadence {shown} is not one of {[f'{days}d' for days in sorted(CADENCES)]}"]
    return []


def soak_problems(credential: Credential) -> list[str]:
    """For a window cadence, a soak of at least MIN_WINDOW_SOAK (a sync redeploy finishes in minutes) that still ends
    WINDOW_MARGIN before the next window, so each revoke lands there."""
    cadence = credential.cadence_days
    if credential.refusal or cadence not in window_cadences():
        return []
    soak, delete_after = credential.soak, credential.delete_after
    longest = datetime.timedelta(days=cadence) - WINDOW_MARGIN
    if delete_after and soak + delete_after > longest:
        return [
            f"{credential.id}: cadence {cadence}d needs soak plus delete_after of at most {minutes(longest)}m, "
            f"got {minutes(soak + delete_after)}m, or each delete misses the next window"
        ]
    if soak > longest:
        return [
            f"{credential.id}: cadence {cadence}d needs a soak of at most {minutes(longest)}m, got {minutes(soak)}m, "
            "or each revoke misses the next window"
        ]
    if soak < MIN_WINDOW_SOAK:
        return [
            f"{credential.id}: cadence {cadence}d needs a soak of at least {minutes(MIN_WINDOW_SOAK)}m, "
            f"got {minutes(soak)}m"
        ]
    return []


def window_module_problems(credential: Credential) -> list[str]:
    """Modules the runner rotates headless whose revoke has been shown sound in the window: cutover names every folder
    that receives the value through a reference or an import (cutover.unnamed_receivers), and AWS and GCP keys are
    disabled for one window before they are deleted. Another module joins once its own revoke is."""
    module = credential.provider.get("module")
    # A browser-manual GitHub App key may sit on a window cadence: GitHub has no key-management API to rotate it headless.
    operator_app_key = module == "github_app_key" and credential.mechanism == "browser-manual"
    if credential.cadence_days in window_cadences() and module not in window_modules() and not operator_app_key:
        return [
            f"{credential.id}: module {module} may not be a window entry yet: only {', '.join(sorted(window_modules()))} "
            "may run daily or weekly"
        ]
    return []


def revoke_blocker(credential: Credential) -> str | None:
    """Why the engine can rotate this entry but its revoke gate can never pass as configured, or None."""
    module = engine_module(credential)
    spec = plugins.provider_spec(module)
    if reason := config_blocker(credential):
        return reason
    if credential.refusal:
        return f"the engine refuses the entry: {credential.refusal}"
    if spec and spec.revoke_blocker and (reason := spec.revoke_blocker(credential)):
        return reason
    live = live_copies(credential.copies_outside_store)
    if spec and spec.usage_unknown(credential) and (not credential.consumers_complete or live):
        found = []
        if not credential.consumers_complete:
            found.append("resolve the unknown consumers or copies")
        if live:
            found.append("copies outside the secret store may still authenticate with the old value: " + "; ".join(live))
        return (
            f"{module} cannot show the old value unused, so revoke needs a complete consumer list "
            "and no copy outside the secret store but git history; " + "; ".join(found)
        )
    never_clear = unsignalled(credential.consumers)
    if module and never_clear:
        return "the cutover gate can never pass: " + "; ".join(never_clear)
    return None


def heading_anchor(heading: str) -> str:
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def runbook_problem(runbook, repo) -> str | None:
    """Why `path` or `path#anchor` does not resolve to a file and markdown heading, or None."""
    path, _, anchor = str(runbook).partition("#")
    target = repo / path
    if not target.is_file():
        return f"runbook {runbook}: {path} does not exist"
    if anchor:
        headings = {
            heading_anchor(line.lstrip("#"))
            for line in target.read_text().splitlines()
            if line.startswith("#")
        }
        if anchor not in headings:
            return f"runbook {runbook}: no heading with anchor #{anchor} in {path}"
    return None


def runbook_warnings(reg: Registry, repo) -> list[str]:
    return [
        f"{credential.id}: {problem}"
        for credential in reg.credentials
        if credential.runbook not in (None, "unknown")
        and (problem := runbook_problem(credential.runbook, repo))
    ]


def engine_covers(credential: Credential) -> bool:
    module = engine_module(credential)
    if module not in engine_modules() or revoke_blocker(credential):
        return False
    if module == "generic_manual":
        return bool((credential.provider.get("steps") or {}).get("mint"))
    return True


def strict_problems(reg: Registry, repo, covers=engine_covers) -> list[str]:
    """Entries that rotate but have neither a resolvable runbook nor an engine module that can do it; `covers` is
    the installation's engine_covers when it knows more modules' readiness."""
    found = []
    for credential in reg.credentials:
        if credential.mechanism in NOT_ROTATED:
            continue
        runbook = credential.runbook
        runbook_ok = runbook not in (None, "unknown") and not runbook_problem(runbook, repo)
        if not runbook_ok and not covers(credential):
            found.append(
                f"{credential.id}: needs a runbook that resolves (path or path#heading-anchor) "
                "or a provider block whose module can rotate and revoke it (generic_manual needs steps.mint)"
            )
    return found
