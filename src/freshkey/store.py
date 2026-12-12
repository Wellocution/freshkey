# SPDX-License-Identifier: FSL-1.1-ALv2
"""Reads and writes over any `interfaces.SecretStore`, calling only the protocol; the topology of a store that fans
nothing out; and the router that serves several stores as one."""

from dataclasses import dataclass, replace

import httpx

from .interfaces import InstalledStore, SecretStore, StoreCapabilities, WriteBatch
from .model import (
    FolderDescription,
    FolderListing,
    FolderMissing,
    Location,
    SecretRecord,
    VersionRecord,
)
from .secret import RotationError, Secret


def capabilities_at(store: SecretStore, location: Location) -> StoreCapabilities:
    """What the store serving `location` can do; a router answers for the member that serves it."""
    if isinstance(store, StoreRouter):
        return store.member(location).capabilities
    return store.capabilities


def topology_locations(store: SecretStore, locations) -> set[Location]:
    """The locations whose store has a topology: behind a router, the default store's, and only when it has one."""
    return {location for location in locations if capabilities_at(store, location).topology}


def is_reference(store: SecretStore, location: Location, value: Secret) -> bool:
    """A value the engine never overwrites because it follows another location: under a store with references, any
    value opening a reference expression, whole or not; under one without, none."""
    return capabilities_at(store, location).references and value.reveal().startswith(
        "${"
    )


def resolved_value(store: SecretStore, location: Location) -> Secret:
    """The value a consumer sees. The engine reads secrets unexpanded, so a reference is followed here."""
    seen = {location}
    value = store.get_secret(location).value
    while (target := store.reference_target(location, value)) is not None:
        if target in seen:
            raise RotationError(f"{location}: reference cycle through {target}")
        seen.add(target)
        location, value = target, store.get_secret(target).value
    return value


def literal_value(store: SecretStore, location: Location) -> Secret:
    """A value freshkey sends to a host the registry chose: never a reference, which would let whoever writes
    `location` choose which secret is sent."""
    value = store.get_secret(location).value
    if store.reference_target(location, value) is not None:
        raise RotationError(f"{location} must hold a literal value, not a reference")
    return value


def changed_locations(store: SecretStore, before: dict[Location, str]) -> list[Location]:
    """Locations no longer serving the fingerprint they held before a write; all of them when a read fails."""
    try:
        return sorted(
            loc for loc, fp in before.items() if store.get_secret(loc).value.fp != fp
        )
    except (RotationError, httpx.HTTPError):
        return sorted(before)


def write_lines(locations) -> list[str]:
    """One `env:path KEY,KEY` line per folder written, as `propagate-progress` journals it."""
    folders: dict[tuple[str, str, str], list[str]] = {}
    for loc in sorted(locations):
        folders.setdefault((loc.store, loc.env, loc.path), []).append(loc.key)
    return [
        f"{store + ':' if store else ''}{env}:{path} {','.join(keys)}"
        for (store, env, path), keys in sorted(folders.items())
    ]


def write_together(
    store: SecretStore, groups: list[dict[Location, Secret]]
) -> list[Exception | None]:
    """Writes several steps' values in the batches the store plans for them together; each group's error, or None
    once written. A layout the store cannot plan (a duplicate location, a group spanning folders) sends nothing.
    When a batch is refused, a group that now serves all of its values is written, one none of whose locations
    changed is written on its own, so one bad folder does not hold the others back, and one partly changed keeps the
    error for its caller's written-state handling."""
    before = [
        {loc: store.get_secret(loc).value.fp for loc in values} for values in groups
    ]
    try:
        batches = store.write_batches(groups)
    except Exception as error:
        return [error] * len(groups)
    try:
        for batch in batches:
            store.write(batch)
        return [None] * len(groups)
    except Exception as error:
        shared = error
    if len(groups) == 1:
        return [shared]
    results: list[Exception | None] = []
    for values, fps in zip(groups, before):
        changed = changed_locations(store, fps)
        if not changed:
            results += write_together(store, [values])
        elif changed == sorted(values) and all(
            store.get_secret(loc).value.fp == value.fp for loc, value in values.items()
        ):
            results.append(None)
        else:
            results.append(shared)
    return results


class NoTopology:
    """The topology of a store that fans nothing out: no syncs, folders, references or imports, so only the
    registry's listed consumers read its values and a reader nobody listed cannot be detected."""

    def syncs(self) -> list[dict]:
        return []

    def secret_metadata(self, location: Location) -> dict:
        raise RotationError(f"{location}: this store has no topology to date writes by")

    def trigger_sync(self, sync: dict) -> None:
        raise RotationError("this store has no syncs")

    def list_folder(self, env: str, path: str) -> FolderListing:
        return FolderListing({}, [])

    def describe_folder(
        self, env: str, path: str, *, fresh: bool = False
    ) -> FolderDescription:
        raise FolderMissing(f"{env}:{path}: this store has no folders")

    def reference_dependents(self, location: Location) -> set[Location]:
        return set()

    def import_edges(self) -> dict[tuple[str, str], list[tuple[str, str]]]:
        return {}

    def folder_paths(self, env: str) -> set[str]:
        return set()


@dataclass(frozen=True)
class RoutedWrite:
    store: str
    batch: WriteBatch

    @property
    def env(self) -> str:
        return self.batch.env

    @property
    def locations(self) -> tuple[Location, ...]:
        return self.batch.locations


class StoreRouter:
    """Several stores served as one, each location by the store `location.store` names ("" is the default). Topology
    is the default store's: a topology names folders and references without a store, so only the default may have one.
    Secret ids carry their store's name, so `list_versions` reaches the store that issued them."""

    def __init__(self, stores: dict[str, InstalledStore], default: str):
        if default not in stores:
            raise RotationError(f"default store {default!r} is not configured")
        fanning = sorted(
            name
            for name, store in stores.items()
            if name != default and store.capabilities.topology
        )
        if fanning:
            raise RotationError(
                f"stores {fanning} have a topology but are not the default store; only the default may have one"
            )
        self._stores = stores
        self._default = default
        members = list(stores.values())
        self.capabilities = StoreCapabilities(
            versioned=all(store.capabilities.versioned for store in members),
            references=any(store.capabilities.references for store in members),
            topology=stores[default].capabilities.topology,
        )

    def _name(self, location: Location) -> str:
        name = location.store or self._default
        if name not in self._stores:
            raise RotationError(f"{location}: no store named {name!r} is configured")
        return name

    def member(self, location: Location) -> InstalledStore:
        return self._stores[self._name(location)]

    def get_secret(self, location: Location) -> SecretRecord:
        name = self._name(location)
        record = self._stores[name].get_secret(location)
        return replace(record, secret_id=f"{name}:{record.secret_id}")

    def get_version(self, location: Location, version: int) -> VersionRecord:
        return self.member(location).get_version(location, version)

    def list_versions(self, secret_id: str) -> list[VersionRecord]:
        name, _, own = secret_id.partition(":")
        if name not in self._stores:
            raise RotationError(f"secret id names no configured store ({name!r})")
        return self._stores[name].list_versions(own)

    def write_batches(self, groups: list[dict[Location, Secret]]) -> list[RoutedWrite]:
        by_store: dict[str, list[dict[Location, Secret]]] = {}
        for values in groups:
            split: dict[str, dict[Location, Secret]] = {}
            for location, value in values.items():
                split.setdefault(self._name(location), {})[location] = value
            for name, part in split.items():
                by_store.setdefault(name, []).append(part)
        return [
            RoutedWrite(name, batch)
            for name, parts in sorted(by_store.items())
            for batch in self._stores[name].write_batches(parts)
        ]

    def write(self, batch: RoutedWrite) -> None:
        self._stores[batch.store].write(batch.batch)

    def reference_target(self, location: Location, value: Secret) -> Location | None:
        return self.member(location).reference_target(location, value)

    def references_in(self, location: Location, value: Secret) -> list[Location]:
        return self.member(location).references_in(location, value)

    def secret_metadata(self, location: Location) -> dict:
        return self._stores[self._default].secret_metadata(location)

    def syncs(self) -> list[dict]:
        return self._stores[self._default].syncs()

    def trigger_sync(self, sync: dict) -> None:
        self._stores[self._default].trigger_sync(sync)

    def list_folder(self, env: str, path: str) -> FolderListing:
        return self._stores[self._default].list_folder(env, path)

    def describe_folder(
        self, env: str, path: str, *, fresh: bool = False
    ) -> FolderDescription:
        return self._stores[self._default].describe_folder(env, path, fresh=fresh)

    def reference_dependents(self, location: Location) -> set[Location]:
        return self._stores[self._default].reference_dependents(location)

    def import_edges(self) -> dict[tuple[str, str], list[tuple[str, str]]]:
        return self._stores[self._default].import_edges()

    def folder_paths(self, env: str) -> set[str]:
        return self._stores[self._default].folder_paths(env)
