# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey doctor [--config <file>] [--registry <file>] [--json]`: signs in to every configured plugin (each store,
the journal (the shared one when configured), the kill switch, the event sink, the usage source and every pickup target whose kind can check)
and asks the platform itself whether this identity holds the grants the plugin's `permissions` names. A plugin whose
platform has no such check gets one harmless read and is reported "reachable; permissions not checkable". Each
provider module the runner rotates with is listed as unchecked: doctor does not ask any vendor what a provider may mint
or revoke. A pickup kind whose `resources()` cannot name what a pickup deploys to is a warning: its entries run alone in
the window. Read-only: it never writes, posts or deploys. Exits 0 when every check passes and 1 when a grant is missing or a plugin cannot
be reached; `--json` prints one document (`schema_version` 1) with `ok`, `checks` and `missing`."""

import argparse
import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import installation, pickup, providers, registry, state
from .grant_checks import UNCHECKABLE, Checked
from .model import Location
from .providers.base import Context
from .secret import RotationError

SCHEMA_VERSION = 1
ACCOUNT_ID = re.compile(r"(?<!\d)\d{12}(?!\d)")


@dataclass
class Check:
    """`status` is ok, missing (the identity lacks `missing`), unchecked (reachable, nothing more to ask), warning
    (works, but needs a change; never fails the run) or error."""

    plugin: str
    status: str
    missing: list[str] = field(default_factory=list)
    note: str = ""


def redacted(text: str) -> str:
    return ACCOUNT_ID.sub("<account>", text)


def outcome(plugin: str, run: Callable[[], Checked]) -> Check:
    try:
        checked = run()
    except RotationError as error:
        return Check(plugin, "error", note=redacted(str(error)))
    except Exception as error:
        return Check(plugin, "error", note=f"{type(error).__name__} (details withheld: they may name an account)")
    if checked.missing:
        return Check(plugin, "missing", [str(grant) for grant in checked.missing], redacted(checked.note))
    if checked.note.startswith(UNCHECKABLE):
        return Check(plugin, "unchecked", note=redacted(checked.note))
    return Check(plugin, "ok", note=redacted(checked.note))


def reachable(read: Callable[[], object]) -> Checked:
    read()
    return Checked([], UNCHECKABLE)


def store_check(store, locations: list[Location]) -> Checked:
    if hasattr(store, "doctor"):
        return store.doctor(locations)
    if not locations:
        return Checked([], f"{UNCHECKABLE}; signed in, and no registry entry names this store")
    if store.capabilities.topology:
        return reachable(lambda: store.secret_metadata(locations[0]))
    return reachable(lambda: store.get_secret(locations[0]))


def store_checks(reg) -> list[Check]:
    stores, default = installation.store_settings()
    located: dict[str, set[Location]] = {name: set() for name in stores}
    for credential in reg.credentials:
        for location in credential.locations:
            located.setdefault(location.store or default, set()).add(location)
    checks = []
    for name, config in stores.items():
        mine = sorted(located[name], key=str)

        def run(config=config, mine=mine) -> Checked:
            return store_check(installation.built_store(config), mine)

        checks.append(outcome(f"store {name}", run))
    checks += [
        Check(f"store {name}", "error", note="registry locations name a store that is not configured")
        for name in sorted(set(located) - set(stores))
    ]
    return checks


def journal_check() -> Checked:
    """The shared journal when configured, else the one executed steps go to (ROTATION_JOURNAL or paths.journal)."""
    state.env_journal()
    if "shared" in installation.settings()["journal"]:
        journal = installation.shared_journal()
    else:
        journal = installation.journal(state.journal_target())
    if hasattr(journal, "doctor"):
        return journal.doctor()
    return reachable(journal.read)


def kill_switch_check() -> Checked:
    switch = installation.kill_switch()
    if hasattr(switch, "doctor"):
        return switch.doctor()
    return reachable(switch.paused)


def sink_check(store) -> Callable[[], Checked]:
    def run() -> Checked:
        sink = installation.event_sink(store)
        if hasattr(sink, "doctor"):
            return sink.doctor()
        return Checked([], f"{UNCHECKABLE}: its only calls post an event")

    return run


def usage_check(store) -> Callable[[], Checked]:
    def run() -> Checked:
        source = installation.usage_source(store, installation.usage_source_tables())
        if hasattr(source, "doctor"):
            return source.doctor()
        return reachable(lambda: source.count("freshkey-doctor", datetime.now(timezone.utc) - timedelta(minutes=1)))

    return run


def consumer_checks(reg, ctx) -> list[Check]:
    kinds = pickup.consumers()
    seen: set = set()
    checks = []
    unchecked: set[str] = set()
    for credential in reg.credentials:
        for target in pickup.targets(credential):
            consumer = kinds[target["kind"]]
            if not hasattr(consumer, "doctor"):
                unchecked.add(target["kind"])
                continue
            resources = named_resources(consumer, target)
            if resources is not None:
                if resources in seen:
                    continue
                seen.add(resources)
            label = "/".join(str(part) for part in sorted(resources)[0][1:] if part) if resources else ""

            def run(consumer=consumer, target=target) -> Checked:
                return consumer.doctor(ctx, target)

            checks.append(outcome(f"consumer {target['kind']} {label}", run))
    checks += [
        Check(f"consumer {kind}", "unchecked", note="this pickup kind has no doctor check")
        for kind in sorted(unchecked)
    ]
    return checks


def named_resources(consumer, target) -> frozenset | None:
    """What a pickup says it deploys to, or None when it cannot say (raises, or returns nothing)."""
    try:
        resources = consumer.resources(target)
    except Exception:
        return None
    return frozenset(resources) if isinstance(resources, (set, frozenset)) and resources else None


def resource_warnings(reg) -> list[Check]:
    """A pickup kind that cannot name what a pickup deploys makes its entry run alone (`window.retirement_resources`):
    nothing else runs beside it, and its deploys are not kept apart from another's. Offline, so it needs no login."""
    kinds = pickup.consumers()
    warned: dict[str, str] = {}
    for credential in reg.credentials:
        try:
            targets = pickup.targets(credential)
        except RotationError:
            continue
        for target in targets:
            kind = target["kind"]
            if kind not in warned and named_resources(kinds[kind], target) is None:
                warned[kind] = credential.id
    return [
        Check(
            f"consumer {kind}",
            "warning",
            note=f"resources() cannot name what {credential_id}'s pickup deploys to, so every entry with this pickup kind runs "
            "alone in the window and its pickups fail; fix: return the set of what each pickup deploys to from the plugin's resources(), "
            "such as {(kind, environment, service)} (`freshkey window --lanes` shows the effect)",
        )
        for kind, credential_id in sorted(warned.items())
    ]


def provider_checks(reg) -> list[Check]:
    """Each module the runner rotates with, headless; an entry with no provider module has none."""
    modules = set()
    for credential in reg.credentials:
        try:
            module = credential.module
        except RotationError:
            continue
        if providers.headless(module):
            modules.add(module)
    return [
        Check(f"provider {module}", "unchecked", note="doctor does not check what a provider may mint or revoke")
        for module in sorted(modules)
    ]


def checks(registry_path: Path | None) -> list[Check]:
    config = installation.settings()
    reg = registry.load(registry_path)
    found = store_checks(reg) + provider_checks(reg) + resource_warnings(reg)
    found.append(outcome("journal", journal_check))
    if "kill_switch" in config:
        found.append(outcome("kill_switch", kill_switch_check))
    else:
        found.append(Check("kill_switch", "unchecked", note="none configured; `freshkey window` refuses to run without one"))
    try:
        store = installation.secret_store()
    except RotationError as error:
        return found + [Check("event_sink, usage_source and consumers", "error", note=f"need the store: {redacted(str(error))}")]
    found.append(outcome("event_sink", sink_check(store)))
    if "usage_source" in config:
        found.append(outcome("usage_source", usage_check(store)))
    return found + consumer_checks(reg, Context(store=store, registry=reg, interactive=False))


def report(found: list[Check]) -> dict:
    failed = [check for check in found if check.status in ("missing", "error")]
    return {
        "ok": not failed,
        "checks": [asdict(check) for check in found],
        "missing": sorted({grant for check in found for grant in check.missing}),
    }


def summary(found: list[Check], document: dict) -> str:
    """The last line: how many checks ended in each status, failures first, then the grants the identity lacks."""
    counts = Counter(check.status for check in found)
    failed = counts["missing"] + counts["error"]
    tally = ", ".join(
        [f"{failed} failed"] + [f"{counts[status]} {status}" for status in ("ok", "unchecked", "warning") if counts[status]]
    )
    if document["ok"]:
        return f"doctor: {tally}"
    missing = f"; missing grants: {', '.join(document['missing'])}" if document["missing"] else ""
    return f"doctor FAILED: {tally}{missing}"


def print_text(found: list[Check]) -> None:
    for check in found:
        detail = "; ".join(check.missing) if check.missing else check.note
        print(f"{check.status.upper():9} {check.plugin}{': ' + detail if detail else ''}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="freshkey doctor", description=__doc__, parents=[installation.config_option()])
    parser.add_argument("--registry", type=Path, help="default: the installation's paths.registry")
    parser.add_argument("--json", action="store_true", help="print one JSON document on stdout (schema_version 1)")
    args = parser.parse_args(argv)
    if args.config:
        installation.use_config(args.config)
    try:
        found = checks(args.registry)
    except RotationError as error:
        found = [Check("installation", "error", note=redacted(str(error)))]
    document = report(found)
    if args.json:
        print(json.dumps({"schema_version": SCHEMA_VERSION, **document}))
    else:
        print_text(found)
        print(summary(found, document))
    return 0 if document["ok"] else 1
