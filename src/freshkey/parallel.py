# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey window --lanes [--json]`: which of the window's units run side by side, which take turns and why, worked
out by the engine's own lane rules (`share_groups`, `Window.lanes`, `Window.holds`, `Window.nonprod_beside_prod`), and
the change in the registry or a plugin that would let each serialized unit run beside the others.

Read-only. It reads the registry and each pickup kind's `resources()`, and signs in to nothing unless a store has
topology (Infisical): then it reads the rendered reach map and the store's Secret Syncs once, so a manual sync
(auto-redeploy off) counts as the shared hold it is. It does not re-check the map against the live store (the window
does, before each write); when the store cannot sign in it leaves syncs out and says so."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations

from . import doctor, dual_key, installation, pickup, step_time
from .ambient import describe
from .providers.base import Context
from .reach_map import ReachMap, rerender
from .registry import Credential
from .secret import RotationError
from .store import topology_locations
from .window import ALONE, Unit, Window, load_config, nonprod, plan_units, retirement_resources, share_groups

# Account and resource ids (Cloudflare's are 32 hex characters) say nothing a reader needs here.
HEX_ID = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{16,}(?![0-9A-Za-z])")
SPLIT_FIX = "give each credential its own deploy target, so the two share no resource"
MERGE_FIX = (
    f"{SPLIT_FIX}; or, as both are one pickup kind, let it merge them into one deploy (`shares_runs` with one "
    "`merge_key`) so they share each step"
)
TURNS_FIX = (
    f"{SPLIT_FIX}; or, if each pickup kind's deliver returns only once its deploy took, set `deploys_in_deliver` on it "
    "so the two take turns on the resource beside prod"
)


@dataclass
class Serializing:
    unit: str
    cause: str
    detail: str
    fix: str


@dataclass
class Report:
    pickups: list[dict] = field(default_factory=list)
    prod_plain: list[str] = field(default_factory=list)
    prod_lanes: list[list[list[str]]] = field(default_factory=list)
    beside_prod: list[str] = field(default_factory=list)
    turns_with_prod: list[dict] = field(default_factory=list)
    after_prod: list[dict] = field(default_factory=list)
    serializing: list[Serializing] = field(default_factory=list)
    longest_chain: dict | None = None
    notes: list[str] = field(default_factory=list)


def redacted(text: str) -> str:
    return HEX_ID.sub("<id>", doctor.redacted(text))


def shown(resource: tuple) -> str:
    if resource[0] == "sync":
        return f"manual sync {resource[1]}"
    return f"{resource[0]} {'/'.join(str(part) for part in resource[1:] if part is not None)}"


def name(unit: Unit) -> str:
    return f"{unit.credential.id} ({unit.location})" if unit.location else unit.credential.id


def target_rows(credential: Credential) -> tuple[list[dict], str | None]:
    """Each pickup target with what it deploys to, and why the entry runs alone when a target cannot say."""
    try:
        targets = pickup.targets(credential)
    except RotationError as error:
        return [], f"its pickup config is invalid ({error}): fix the entry's pickups"
    rows, alone = [], None
    for target in targets:
        resources = doctor.named_resources(pickup.consumers()[target["kind"]], target)
        if resources is None:
            alone = alone or (
                f"the {target['kind']} pickup kind's resources() cannot name what this pickup deploys to: make it "
                "return the set of what each pickup deploys to, such as {(kind, environment, service)}"
            )
        rows.append(
            {"kind": target["kind"], "resources": None if resources is None else sorted(map(shown, resources))}
        )
    return rows, alone


def seed_reach(window: Window, units: list[Unit], reach: ReachMap | None, syncs: dict | None) -> dict[int, str]:
    """Fills the window's per-unit reach cache (`Window._reach`) from the rendered map and the live sync records, and
    returns why each unit's reach is unreadable, which makes `Window.holds` None for it as in the window."""
    unreadable = {}
    for unit in units:
        rotated = (
            {unit.location, dual_key.previous_of(unit.location)} if unit.location else set(unit.credential.locations)
        )
        topology = topology_locations(window.ctx.store, rotated) if syncs is not None else set()
        why = None
        found: list[dict] = []
        if topology:
            mapped = reach.credentials.get(unit.credential.id) if reach is not None else None
            missing = sorted(str(location) for location in topology if str(location) not in (mapped or {}))
            names = sorted({sync for location in topology for sync in (mapped or {}).get(str(location), [])})
            gone = [sync for sync in names if sync not in syncs]
            if reach is None:
                why = "no reach map could be read"
            elif missing:
                why = f"{', '.join(missing)} not in the reach map"
            elif gone:
                why = f"the map's sync {', '.join(gone)} is not among the live Secret Syncs"
            else:
                found = [syncs[sync] for sync in names]
        if why is not None:
            unreadable[id(unit)] = why
            window.reach[id(unit)] = None
        else:
            window.reach[id(unit)] = found
    return unreadable


def held_reason(unit: Unit, unreadable: dict[int, str], alone: dict[str, str]) -> Serializing:
    if retirement_resources(unit.credential) is ALONE:
        fix = alone.get(unit.credential.id, "fix the entry's cutover signals")
        return Serializing(name(unit), "alone", "its deploys cannot be named", fix)
    why = unreadable.get(id(unit), "its Secret Sync reach is unreadable")
    fix = f"re-render the reach map (`{rerender()}`) so it maps this credential and its syncs"
    return Serializing(name(unit), "unreadable reach", why, fix)


def kinds_on(units: list[Unit], resource: tuple) -> set[str]:
    """The pickup kinds of these units' targets that deploy to `resource`."""
    kinds = set()
    for unit in units:
        try:
            targets = pickup.targets(unit.credential)
        except RotationError:
            continue
        kinds |= {
            target["kind"]
            for target in targets
            if resource in (doctor.named_resources(pickup.consumers()[target["kind"]], target) or ())
        }
    return kinds


def shared_reasons(label: str, other: str, shared: set[tuple], deploy_fix: str) -> list[Serializing]:
    found = []
    syncs = sorted(resource[1] for resource in shared if resource[0] == "sync")
    deploys = sorted(shown(resource) for resource in shared if resource[0] != "sync")
    if syncs:
        found.append(
            Serializing(
                label,
                "shared manual sync",
                f"shares {', '.join(syncs)} with {other}",
                f"turn on auto-redeploy (auto-sync) for {', '.join(syncs)}, so each sync deploys its own write",
            )
        )
    if deploys:
        found.append(
            Serializing(
                label,
                "shared deploy",
                f"deploys {', '.join(deploys)} with {other}",
                deploy_fix,
            )
        )
    return found


def lane_reasons(window: Window, lanes: list[list[list[Unit]]]) -> list[Serializing]:
    """Why groups that share a lane take turns: the holds each pair of its groups has in common."""
    found = []
    for lane in lanes:
        held = [set().union(*(window.holds(unit) or set() for unit in group)) for group in lane]
        for (first, first_held), (second, second_held) in combinations(zip(lane, held), 2):
            if shared := first_held & second_held:
                one_kind = any(kinds_on(first, resource) & kinds_on(second, resource) for resource in shared)
                label, other = (" + ".join(map(name, group)) for group in (second, first))
                found += shared_reasons(label, other, shared, MERGE_FIX if one_kind else SPLIT_FIX)
    return found


def after_reason(window: Window, unit: Unit, prod: list[Unit], unreadable, alone) -> list[Serializing]:
    held = window.holds(unit)
    if held is None:
        return [held_reason(unit, unreadable, alone)]
    blind = [other for other in prod if window.holds(other) is None]
    if blind:
        return [
            Serializing(
                name(unit),
                "prod unit unreadable",
                f"every dev and staging unit runs after prod while {', '.join(name(other) for other in blind)} "
                "cannot say what it holds",
                "fix that prod unit (see its own line)",
            )
        ]
    found = []
    for other in prod:
        if shared := window.cuts_across(unit, other):
            # Merging deploys keeps what each unit holds, so only a split or turns move this unit beside prod.
            found += shared_reasons(name(unit), name(other), shared, TURNS_FIX)
    return found


def turns_with_prod(window: Window, beside: list[Unit], prod: list[Unit]) -> list[dict]:
    """The dev and staging units beside prod that share a deploy with a prod unit and take turns on it."""
    return [
        {"unit": name(unit), "with": name(other), "on": sorted(shown(resource) for resource in shared)}
        for unit in beside
        for other in prod
        if (shared := window.holds(unit) & window.holds(other))
    ]


def nonprod_groups(window: Window, units: list[Unit]) -> list[list[Credential]]:
    """Dev then staging, as `run_nonprod` takes them: each env's dual-key groups one at a time, then its plain units."""
    groups = []
    for env in {unit.env: None for unit in units}:
        duals = [unit for unit in units if unit.env == env and unit.location]
        groups += [[unit.credential for unit in group] for group in share_groups(window, duals, True)]
        groups.append([unit.credential for unit in units if unit.env == env and not unit.location])
    return groups


def longest_chain(
    window: Window, prod_plain: list[Unit], lanes, beside: list[Unit], after: list[Unit], reach: ReachMap
) -> dict:
    """One step's pickups along the slowest path: prod's plain units, then its slowest dual-key lane, beside dev and
    staging, then what runs after prod. Typical (p90) minutes from `step_time`, per step, not per rotation: a dual-key
    unit takes several steps across a soak."""
    untimed: list[str] = []

    def serial(groups: list[list[Credential]]) -> int:
        total = 0
        for group in filter(None, groups):
            try:
                needed, _ = step_time.write_time(group, reach)
            except Exception as error:
                untimed.append(f"{', '.join(credential.id for credential in group)}: {describe(error)}")
                continue
            total += int(needed.total_seconds() // 60)
        return total

    prod_lanes = [serial([[unit.credential for unit in group] for group in lane]) for lane in lanes]
    prod = serial([[unit.credential for unit in prod_plain]]) + max(prod_lanes, default=0)
    nonprod_beside = serial(nonprod_groups(window, beside))
    nonprod_after = serial(nonprod_groups(window, after))
    return {
        "minutes": max(prod, nonprod_beside) + nonprod_after,
        "prod_minutes": prod,
        "beside_prod_minutes": nonprod_beside,
        "after_prod_minutes": nonprod_after,
        "untimed": untimed,
    }


def live_syncs(report: Report):
    """The signed-in store and its Secret Syncs by name; (None, None) with no store that has topology, or when the
    store cannot sign in or list them."""
    if not installation.topology_stores():
        return None, None
    try:
        store = installation.secret_store()
        return store, {sync["name"]: sync for sync in store.syncs()}
    except Exception as error:
        report.notes.append(
            f"Secret Syncs not read ({describe(error)}): lanes below count deploys only, not manual syncs; sign in "
            "to the store for the full answer"
        )
        return None, None


def build(registry) -> Report:
    report = Report()
    store, syncs = live_syncs(report)
    window = Window(Context(store=store, registry=registry, interactive=False), load_config(), execute=True)
    units, skipped = plan_units(registry)
    if skipped:
        report.notes.append(
            f"not in the window ({len(skipped)}, `freshkey window` says why): {', '.join(o.label for o in skipped)}"
        )
    alone = {}
    for credential in {unit.credential.id: unit.credential for unit in units}.values():
        rows, why = target_rows(credential)
        report.pickups.append({"credential": credential.id, "targets": rows})
        if why is not None:
            alone[credential.id] = why
    try:
        reach = ReachMap({}) if not installation.topology_stores() else ReachMap.load()
    except RotationError as error:
        reach = None
        report.notes.append(f"reach map unreadable: {error}")
    unreadable = seed_reach(window, units, reach, syncs)
    prod = [unit for unit in units if not nonprod(unit)]
    plain = [unit for unit in prod if not unit.location]
    lanes = window.lanes(share_groups(window, [unit for unit in prod if unit.location], True))
    beside, after = window.nonprod_beside_prod(units)
    report.prod_plain = [name(unit) for unit in plain]
    report.prod_lanes = [[[name(unit) for unit in group] for group in lane] for lane in lanes]
    report.beside_prod = [name(unit) for unit in beside]
    report.turns_with_prod = turns_with_prod(window, beside, prod)
    for unit in prod + beside:
        if window.holds(unit) is None:
            report.serializing.append(held_reason(unit, unreadable, alone))
    report.serializing += lane_reasons(window, lanes)
    for unit in after:
        reasons = after_reason(window, unit, prod, unreadable, alone)
        report.after_prod.append({"unit": name(unit), "why": [reason.detail for reason in reasons]})
        report.serializing += [reason for reason in reasons if reason.cause != "prod unit unreadable"]
    notes, turns = plain_pickups(plain)
    report.notes += notes
    report.serializing += turns
    if reach is not None:
        report.longest_chain = longest_chain(window, plain, lanes, beside, after, reach)
    return report


def plain_pickups(plain: list[Unit]) -> tuple[list[str], list[Serializing]]:
    """Prod's plain units write together and share one pickup wave (`pickup.batches`): a deploy several credentials
    share runs once (notes), and the separate deploys holding one resource take turns (serializing)."""
    try:
        groups = pickup.batches([unit.credential for unit in plain])
        jobs = [job for group in groups for job in pickup.batch_jobs(group)]
    except Exception as error:
        return [f"prod plain units' pickups cannot be planned together: {describe(error)}"], []
    notes = []
    holders: dict[tuple, list[tuple[set[str], str]]] = defaultdict(list)
    for target, members in jobs:
        owners = {credential.id for credential, _ in members}
        resources = doctor.named_resources(pickup.consumers()[target["kind"]], target)
        if resources is None:
            continue
        if len(owners) > 1:
            notes.append(f"one {target['kind']} deploy to {shown(min(resources))} serves {', '.join(sorted(owners))}")
        for resource in resources:
            holders[resource].append((owners, target["kind"]))
    turns: dict[tuple, list[tuple]] = defaultdict(list)
    for resource, deploys in holders.items():
        if len(deploys) > 1:
            owners = tuple(sorted(set().union(*(owners for owners, _ in deploys))))
            turns[owners, len({kind for _, kind in deploys}) == 1].append(resource)
    found = []
    for (owners, one_kind), resources in sorted(turns.items()):
        detail = f"prod pickups take turns on {', '.join(sorted(shown(resource) for resource in resources))}"
        if len(owners) > 1:
            fix = MERGE_FIX if one_kind else SPLIT_FIX
        elif one_kind:
            fix = (
                "its targets deploy one resource separately: let the pickup kind merge them (`shares_runs` and "
                "`merges_own_targets` with one `merge_key`), or name narrower resources if they do not conflict"
            )
        else:
            fix = "its pickups of different kinds deploy one resource: name narrower resources if they do not conflict"
        found.append(Serializing(", ".join(owners), "shared deploy", detail, fix))
    return notes, found


def as_json(report: Report) -> dict:
    document = {
        "pickups": report.pickups,
        "prod": {"plain": report.prod_plain, "lanes": report.prod_lanes},
        "nonprod": {
            "beside_prod": report.beside_prod,
            "turns_with_prod": report.turns_with_prod,
            "after_prod": report.after_prod,
        },
        "serializing": [vars(item) for item in report.serializing],
        "longest_chain": report.longest_chain,
        "notes": report.notes,
    }
    return json.loads(redacted(json.dumps(document)))


def text(report: Report) -> str:
    lines = ["Pickup targets and what they deploy to:"]
    for row in report.pickups:
        if not row["targets"]:
            continue
        lines.append(f"  {row['credential']}")
        for target in row["targets"]:
            deploys = ", ".join(target["resources"]) if target["resources"] is not None else "UNKNOWN (runs alone)"
            lines.append(f"    {target['kind']}: {deploys}")
    plain = ", ".join(report.prod_plain) or "-"
    lines.append(f"Prod plain units, written together ({len(report.prod_plain)}): {plain}")
    lines.append(f"Prod dual-key lanes, side by side ({len(report.prod_lanes)}); a lane's groups take turns:")
    for index, lane in enumerate(report.prod_lanes, 1):
        for number, group in enumerate(lane, 1):
            lines.append(f"  lane {index} group {number}, one write and pickup wave per step: {', '.join(group)}")
    lines.append(
        f"Dev and staging beside prod, each env's groups one after another ({len(report.beside_prod)}): "
        f"{', '.join(report.beside_prod) or '-'}"
    )
    for item in report.turns_with_prod:
        lines.append(f"  {item['unit']} takes turns with {item['with']} on {', '.join(item['on'])}")
    lines.append(f"Dev and staging after prod ({len(report.after_prod)}):")
    for item in report.after_prod:
        lines.append(f"  {item['unit']}: {'; '.join(item['why'])}")
    lines.append(f"What serializes ({len(report.serializing)}):")
    for item in report.serializing:
        lines.append(f"  {item.unit} [{item.cause}]: {item.detail}\n    fix: {item.fix}")
    if report.longest_chain is not None:
        chain = report.longest_chain
        lines.append(
            f"Longest serial chain, one step's typical pickups: about {chain['minutes']}m (prod "
            f"{chain['prod_minutes']}m beside dev and staging {chain['beside_prod_minutes']}m, then "
            f"{chain['after_prod_minutes']}m after prod)"
        )
        lines += [f"  not timed: {item}" for item in chain["untimed"]]
    lines += [f"note: {note}" for note in report.notes]
    return redacted("\n".join(lines))
