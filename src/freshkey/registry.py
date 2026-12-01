# SPDX-License-Identifier: FSL-1.1-ALv2
"""The registry model the core reads, parsed from a version 2 document. Standard library and PyYAML only: `freshkey
check` reads it offline."""

import datetime
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from . import installation, plugins
from .cadence import DEFAULT_SOAK, delete_after_problem, window_cadences
from .consumers import live_copies
from .due import MANUAL_MECHANISMS
from .kinds import CONSUMER_KINDS, PICKUP_MODES, PICKUPS, item_problems, own_fields
from .model import Location
from .secret import RegistryInvalid, RotationError

DUAL_KEY = "dual_key"
STORE_NATIVE = "store_native"
UNKNOWN = "unknown"
DEFAULT_SYNC_WAIT_S = 30
REQUIRED = (
    "id",
    "locations",
    "vendor",
    "risk",
    "mechanism",
    "cadence",
    "last_rotated",
    "copies_outside_store",
    "consumers",
    "usage_signal",
    "verify",
    "runbook",
    "notes",
)
OVERLAPS = {"none", "partial", "unverified"}
DURATION = re.compile(r"^(\d+)(m|h|d)$")
UNITS = {"m": "minutes", "h": "hours", "d": "days"}
EXTENSION = re.compile(r"^x-[a-z0-9-]+$")


def module_for_vendor(vendor: str) -> str | None:
    """The provider module whose spec claims the vendor, for an entry whose provider block names no module."""
    return next((name for name, spec in plugins.provider_specs().items() if spec.vendor == vendor), None)


def duration(text: str) -> datetime.timedelta:
    match = DURATION.match(str(text))
    if not match:
        raise RegistryInvalid([f"duration {text!r} is not a whole number of m, h or d"])
    return datetime.timedelta(**{UNITS[match.group(2)]: int(match.group(1))})


def cadence_days(text) -> int | None:
    if text is None:
        return None
    match = DURATION.match(str(text))
    if not match or match.group(2) != "d":
        raise RegistryInvalid([f"cadence {text!r} is not a whole number of days (Nd) or null"])
    return int(match.group(1))


@dataclass
class ConsumerItem:
    """One reader of the credential and how it picks up a change. Its `spec` is what proves it moved: the signals and
    pickups it lists, or else its own platform's signal."""

    kind: str
    pickup: str
    fields: dict = field(default_factory=dict)
    name: str | None = None
    signals: list[dict] | None = None
    pickups: list[dict] | None = None
    notes: str | None = None

    @property
    def label(self) -> str:
        return self.name or CONSUMER_KINDS[self.kind].label(self.fields)

    @property
    def scope(self) -> Location | None:
        """The store folder a `store-scope` item reads, `[store:]env:/path`, as a location without a key."""
        if self.kind != "store-scope":
            return None
        folder = Location.parse(f"{self.fields['scope']}:_").folder
        return replace(folder, path=folder.path.rstrip("/") or "/")

    @property
    def folder(self) -> tuple[str, str] | None:
        """The (env, path) of `scope`."""
        return None if (scope := self.scope) is None else (scope.env, scope.path)

    @property
    def spec(self) -> dict[str, list]:
        """Targets by signal kind, plus `pickups`."""
        if self.signals is None and self.pickups is None:
            kind = CONSUMER_KINDS[self.kind]
            return {kind.name: [kind.target(self.fields)]} if kind.signal else {}
        spec = {}
        for signal in self.signals or []:
            kind = CONSUMER_KINDS[signal["kind"]]
            spec.setdefault(kind.name, []).append(kind.target(own_fields(signal)))
        if self.pickups is not None:
            spec[PICKUPS] = self.pickups
        return spec


UNKNOWN_CONSUMERS = [ConsumerItem("plain", UNKNOWN, name="consumers not established")]


@dataclass
class Credential:
    id: str
    vendor: str
    mechanism: str
    locations: list[Location]
    consumers: list[ConsumerItem]
    copies_outside_store: list
    verify: object
    runbook: str | None
    cadence_days: int | None
    last_rotated: datetime.date | None
    provider: dict = field(default_factory=dict)
    soak: datetime.timedelta = DEFAULT_SOAK
    delete_after: datetime.timedelta | None = None
    overlap: str | None = None
    risk: str = UNKNOWN
    keep_previous: int | None = None
    hold: str | None = None
    listed: list[Location] = field(default_factory=list)
    usage_signal: str | None = None
    notes: str | None = None
    window_enrolled: bool = True
    planned_previous: bool = False
    extensions: dict = field(default_factory=dict)
    refusal: str | None = None

    def require_valid(self) -> "Credential":
        """The credential, or RotationError when the engine refuses to rotate it as configured."""
        if self.refusal:
            raise RotationError(self.refusal)
        return self

    def require_activation(self) -> None:
        if self.hold is not None:
            guidance = (
                "remove the entry's hold to enroll it"
                if self.cadence_days in window_cadences()
                else f"engine execution disabled; follow {self.runbook}"
            )
            raise RotationError(f"{self.id}: held: {self.hold}; {guidance}")

    @property
    def module(self) -> str:
        if self.provider.get("module"):
            return self.provider["module"]
        if module := module_for_vendor(self.vendor):
            return module
        if self.mechanism in MANUAL_MECHANISMS:
            return "generic_manual"
        raise RotationError(
            f"{self.id}: no provider module for vendor {self.vendor!r}, mechanism {self.mechanism!r}"
        )

    @property
    def in_window(self) -> bool:
        """A window cadence and no `hold`: a held entry keeps its cadence but stays out of the window, by operator
        decision, until its hold is removed."""
        return self.cadence_days in window_cadences() and self.hold is None

    @property
    def store_native(self) -> bool:
        return self.provider.get("module") == STORE_NATIVE

    @property
    def sync_wait_s(self) -> float:
        return float(self.provider.get("sync_wait_s", DEFAULT_SYNC_WAIT_S))

    @property
    def delete_delay(self) -> datetime.timedelta:
        """How long a disabled key waits before its delete."""
        return self.delete_after or self.soak

    @property
    def consumers_complete(self) -> bool:
        return (
            bool(self.consumers)
            and all(item.pickup != UNKNOWN for item in self.consumers)
            and UNKNOWN not in self.copies_outside_store
        )

    @property
    def live_copies(self) -> list[str]:
        return live_copies(self.copies_outside_store)


@dataclass(frozen=True)
class VolatileKey:
    location: Location
    reason: str


@dataclass
class Registry:
    credentials: list[Credential]
    planned: list[Credential] = field(default_factory=list)
    not_secret_keys: list[str] = field(default_factory=list)
    volatile_keys: list[VolatileKey] = field(default_factory=list)
    extensions: dict = field(default_factory=dict)

    @property
    def natively_rotated(self) -> set[Location]:
        """Locations a store's own rotation writes; the engine never rotates them."""
        return {
            Location.parse(text)
            for credential in self.credentials
            if credential.store_native
            for text in credential.provider.get("rotated") or []
        }

    @property
    def volatile_locations(self) -> set[Location]:
        """Config keys a tool rewrites as state (counters, cursors); an installation's coverage check may hold them to
        its own records."""
        return {item.location for item in self.volatile_keys}


def consumer_item(item: dict) -> ConsumerItem:
    if item.get("kind") not in CONSUMER_KINDS:
        raise RegistryInvalid([f"consumer kind {item.get('kind')!r} is not one of {sorted(CONSUMER_KINDS)}"])
    return ConsumerItem(
        kind=item["kind"],
        pickup=item.get("pickup"),
        fields=own_fields(item),
        name=item.get("name"),
        signals=item.get("signals"),
        pickups=item.get(PICKUPS),
        notes=item.get("notes"),
    )


def rotated_locations(entry_id: str, listed: list[Location], provider: dict) -> tuple[list[Location], str | None]:
    """`provider.keys` narrows a multi-key entry to the keys one rotation replaces (the API key, not the account id)."""
    keys = provider.get("keys")
    if keys is None:
        return listed, None
    missing = sorted(set(keys) - {loc.key for loc in listed})
    problem = f"{entry_id}: provider.keys {missing} match no location" if missing else None
    return [loc for loc in listed if loc.key in keys], problem


def hold_of(entry: dict) -> str | None:
    if "hold" not in entry:
        return None
    value = entry["hold"]
    if not isinstance(value, str) or not value.strip():
        raise RegistryInvalid([f"{entry.get('id')}: hold must state why the entry waits outside the window"])
    return value


def parse_entry(entry: dict) -> Credential:
    provider = entry.get("provider") or {}
    module = provider.get("module")
    soak = duration(entry["soak"]) if entry.get("soak") is not None else DEFAULT_SOAK
    delete_after = duration(entry["delete_after"]) if entry.get("delete_after") is not None else None
    listed = [Location.parse(text) for text in entry.get("locations") or []]
    locations, keys_problem = rotated_locations(entry["id"], listed, provider)
    keep = entry.get("keep_previous")
    minimum = provider.get("minimum_previous_hours")
    keep_problem = (
        f"{entry['id']}: keep_previous 1 requires positive provider.minimum_previous_hours"
        if keep == 1 and (isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 1)
        else None
    )
    refusal = delete_after_problem(entry["id"], module, soak, delete_after) or keep_problem or keys_problem
    consumers = entry.get("consumers") or []
    copies = entry.get("copies_outside_store") or []
    enrolled_by_default = module != DUAL_KEY
    return Credential(
        id=entry["id"],
        vendor=entry.get("vendor", ""),
        mechanism=entry.get("mechanism", ""),
        locations=locations,
        consumers=UNKNOWN_CONSUMERS if consumers == UNKNOWN else [consumer_item(item) for item in consumers],
        copies_outside_store=[UNKNOWN] if copies == UNKNOWN else list(copies),
        verify=entry.get("verify"),
        runbook=entry.get("runbook"),
        cadence_days=cadence_days(entry.get("cadence")),
        last_rotated=entry.get("last_rotated"),
        provider=provider,
        soak=soak,
        delete_after=delete_after,
        overlap=entry.get("overlap"),
        risk=entry.get("risk") or UNKNOWN,
        keep_previous=keep,
        hold=hold_of(entry),
        listed=listed,
        usage_signal=entry.get("usage_signal"),
        notes=entry.get("notes"),
        window_enrolled=module != STORE_NATIVE and entry.get("window_enrolled", enrolled_by_default) is True,
        planned_previous=entry.get("planned_previous") is True,
        extensions={key: value for key, value in entry.items() if EXTENSION.match(key)},
        refusal=refusal,
    )


def version_2(document) -> dict:
    """The document, refused unless it is version 2."""
    version = document.get("version") if isinstance(document, dict) else None
    if version != 2:
        raise RegistryInvalid([f"registry version must be 2, got {version!r}"])
    return document


def parse(document) -> Registry:
    document = version_2(document)
    return Registry(
        credentials=[parse_entry(entry) for entry in document.get("credentials") or []],
        planned=[parse_entry(entry) for entry in document.get("planned_credentials") or []],
        not_secret_keys=list((document.get("not_secret") or {}).get("keys") or []),
        volatile_keys=[
            VolatileKey(Location.parse(item["location"]), item["reason"])
            for item in document.get("volatile_keys") or []
        ],
        extensions={key: value for key, value in document.items() if EXTENSION.match(key)},
    )


def default_registry() -> Path:
    return installation.path("registry")


def load(path: Path | None = None) -> Registry:
    path = path or default_registry()
    if not path.exists():
        raise RotationError(f"registry not found at {path}")
    return parse(yaml.safe_load(path.read_text()) or {})


def credential(reg: Registry, credential_id: str) -> Credential:
    for found in reg.credentials:
        if found.id == credential_id:
            return found.require_valid()
    raise RotationError(f"no registry entry with id {credential_id!r}")


def credential_for_location(reg: Registry, location: Location) -> Credential:
    """The entry that lists this location, for tools that start from a location."""
    matches = [found for found in reg.credentials if location in found.listed]
    if len(matches) != 1:
        raise RotationError(
            f"{len(matches)} registry entries list {location}; the cutover gate needs exactly one, with its consumers"
        )
    return matches[0].require_valid()


def location_problem(text) -> str | None:
    """Why a location names no configured environment and store, or None."""
    try:
        location = Location.parse(text)
    except RotationError:
        return f"location {text!r} is not [store:]env:/path:KEY"
    stores, default = installation.store_settings()
    if location.env not in installation.settings()["environments"] or location.store not in ("", *stores):
        return f"location {text} names an environment or store this installation does not configure"
    if location.store == default:
        return f"location {text} names the default store; leave its store off"
    return None


def document_problems(document: dict) -> list[str]:
    """What a version 2 document needs before the model can be built from it: the required fields and their types.
    The JSON Schema (`schema/registry-v2.schema.json`) states the same for editors and `freshkey check`."""
    errors = []
    not_secret = document.get("not_secret") or {}
    if not isinstance(not_secret, dict) or not isinstance(not_secret.get("keys", []), list):
        errors.append("not_secret must be a mapping with a keys list")
    volatile = document.get("volatile_keys")
    if volatile is not None and not isinstance(volatile, list):
        errors.append("volatile_keys must be a list of {location, reason}")
    for index, item in enumerate(volatile if isinstance(volatile, list) else []):
        if not isinstance(item, dict) or set(item) != {"location", "reason"} or not isinstance(item["location"], str):
            errors.append(f"volatile_keys[{index}]: must have exactly location and reason")
            continue
        if not isinstance(item["reason"], str) or not item["reason"].strip():
            errors.append(f"volatile_keys[{index}]: reason must be a nonblank string")
        if problem := location_problem(item["location"]):
            errors.append(f"volatile_keys[{index}]: {problem}")
    for section in ("credentials", "planned_credentials"):
        for index, entry in enumerate(document.get(section) or []):
            errors += entry_problems(entry, f"{section}[{index}]")
    return errors


def entry_problems(entry, fallback: str) -> list[str]:
    if not isinstance(entry, dict):
        return [f"{fallback}: must be a mapping"]
    label = entry.get("id") or fallback
    missing = [name for name in REQUIRED if name not in entry]
    if missing:
        return [f"{label}: missing required field(s) {', '.join(missing)}"]
    errors = [f"{label}: {key} is not a version 2 field" for key in entry if key not in FIELDS and not EXTENSION.match(key)]
    if not isinstance(entry["id"], str) or not re.match(r"^[a-z0-9][a-z0-9/_.-]*$", entry["id"]):
        errors.append(f"{label}: id must be lowercase letters, digits and / _ . -")
    for name, wanted in (("window_enrolled", bool), ("planned_previous", bool), ("provider", dict)):
        if name in entry and not isinstance(entry[name], wanted):
            errors.append(f"{label}: {name} must be a {'mapping' if wanted is dict else 'boolean'}")
    if isinstance(entry.get("provider"), dict) and not isinstance(entry["provider"].get("module", ""), str):
        errors.append(f"{label}: provider.module must be a string")
    last = entry["last_rotated"]
    if last is not None and not isinstance(last, datetime.date):
        errors.append(f"{label}: last_rotated {last!r} must be null or a YYYY-MM-DD date")
    keep = entry.get("keep_previous")
    if keep is not None and (isinstance(keep, bool) or not isinstance(keep, int) or keep < 1):
        errors.append(f"{label}: keep_previous {keep!r} must be a whole number of at least 1")
    if "overlap" in entry and entry["overlap"] not in OVERLAPS:
        errors.append(f"{label}: overlap {entry['overlap']!r} is not one of {sorted(OVERLAPS)}")
    for name in ("soak", "delete_after", "cadence"):
        value = entry.get(name)
        try:
            cadence_days(value) if name == "cadence" else value is None or duration(value)
        except RegistryInvalid as error:
            errors.append(f"{label}: {name}: {error}")
    if "hold" in entry and (not isinstance(entry["hold"], str) or not entry["hold"].strip()):
        errors.append(f"{label}: hold must state why the entry waits outside the window")
    copies = entry["copies_outside_store"]
    if not isinstance(copies, list) and copies != UNKNOWN:
        errors.append(f"{label}: copies_outside_store must be a list or unknown")
    errors += consumer_problems(label, entry["consumers"])
    locations = entry["locations"]
    if not isinstance(locations, list):
        return errors + [f"{label}: locations must be a list of [store:]env:/path:KEY"]
    errors += [f"{label}: {problem}" for problem in map(location_problem, locations) if problem]
    return errors


def consumer_problems(label: str, consumers) -> list[str]:
    if consumers == UNKNOWN:
        return []
    if not isinstance(consumers, list):
        return [f"{label}: consumers must be a list of consumer items, or unknown"]
    errors = []
    for index, item in enumerate(consumers):
        if not isinstance(item, dict) or item.get("kind") not in CONSUMER_KINDS:
            errors.append(f"{label}: consumers[{index}] kind must be one of {sorted(CONSUMER_KINDS)}")
            continue
        try:
            name = item.get("name") or CONSUMER_KINDS[item["kind"]].label(own_fields(item)) or f"consumers[{index}]"
        except KeyError:
            name = f"consumers[{index}]"
        if item.get("pickup") not in PICKUP_MODES:
            errors.append(f"{label}: consumer {name} pickup {item.get('pickup')!r} is not one of {sorted(PICKUP_MODES)}")
        errors += [f"{label}: consumer {name}: {problem}" for problem in item_problems(item)]
        if item["kind"] == "store-scope" and isinstance(item.get("scope"), str) and location_problem(f"{item['scope']}:_"):
            errors.append(f"{label}: consumer {name}: scope is not [store:]env:/path in a configured environment and a non-default store, or none")
    return errors


FIELDS = {
    *REQUIRED,
    "provider",
    "soak",
    "delete_after",
    "overlap",
    "hold",
    "window_enrolled",
    "keep_previous",
    "planned_previous",
}
