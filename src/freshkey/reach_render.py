# SPDX-License-Identifier: FSL-1.1-ALv2
"""Renders the cutover reach map (`reach_map.py`) from the live store: the installation's own render command may write it
to the release, and the runner renders it in process when that file is missing or stale (`refreshed`).

Rendering reads unexpanded values to follow references, so the reading identity needs value read across the project;
each value is used to find references and dropped, and the map holds names, versions and imports only.
"""

import threading

from . import cutover, dependents, providers, reach_map, registry
from .ambient import progress
from .model import Location
from .reach_map import ReachMap
from .secret import RotationError
from .store import is_reference, topology_locations

_refresh_lock = threading.Lock()


class RecordingStore:
    """Caches folder listings across credentials, records every folder the cutover reach lists, and describes a
    listed folder from its listing when the store returned one."""

    def __init__(self, inner):
        self._inner = inner
        self._listings: dict[tuple[str, str], object] = {}

    @property
    def folders(self) -> set[tuple[str, str]]:
        return set(self._listings)

    def list_folder(self, env: str, path: str):
        if (env, path) not in self._listings:
            self._listings[(env, path)] = self._inner.list_folder(env, path)
        return self._listings[(env, path)]

    def describe_folder(self, env: str, path: str):
        listing = self._listings.get((env, path))
        if listing is not None and listing.description is not None:
            return listing.description
        return self._inner.describe_folder(env, path)

    def references_in(self, location: Location, value):
        return self._inner.references_in(location, value)

    def folder_paths(self, env: str) -> set[str]:
        return self._inner.folder_paths(env)


def reaching_by_location(
    recorder: RecordingStore, syncs: list[dict], locations: set[Location]
) -> dict[Location, list[str]]:
    """The names of the syncs reaching each location, by the engine's own Reach."""
    reaching = {}
    for location in sorted(locations):
        reach = cutover.Reach(recorder, {location})
        reaching[location] = sorted(sync["name"] for sync in syncs if reach.sync_reaches(sync))
    return reaching


def render_reach(
    store,
    syncs: list[dict],
    seen: dict[str, set[tuple[str, str]]],
    reaching: dict[str, dict[Location, list[str]]],
    written: set[Location],
    referenced_by: dict[Location, set[Location]],
    edges: dict,
    folders: set[tuple[str, str]],
    volatile: set[Location] = frozenset(),
) -> dict:
    """`written` (the window's writes, Infisical's own rotations) and `volatile` (tool-written config) skip version checks."""
    records = {
        reach_map.folder_text(folder): reach_map.folder_record(
            folder, store.describe_folder(*folder), written, volatile
        )
        for folder in sorted(folders)
    }
    missing = sorted(
        str(loc)
        for loc in written
        if (text := reach_map.folder_text((loc.env, loc.path))) in records
        and loc.key not in records[text]["keys"]
    )
    if missing:
        raise RotationError(f"written locations missing from their recorded folders: {', '.join(missing)}")
    return {
        "dependents": {
            str(loc): sorted(str(d) for d in found) for loc, found in sorted(referenced_by.items())
        },
        "imports": {
            reach_map.folder_text(folder): [reach_map.folder_text(t) for t in targets]
            for folder, targets in sorted(edges.items())
        },
        "syncs": {
            sync["name"]: {
                **reach_map.sync_identity(sync),
                "folders_seen": sorted(reach_map.folder_text(f) for f in seen[sync["name"]]),
            }
            for sync in syncs
        },
        "folders": records,
        "written": sorted(str(loc) for loc in written),
        "credentials": {
            credential_id: {str(loc): names for loc, names in sorted(by_location.items())}
            for credential_id, by_location in sorted(reaching.items())
        },
    }


def render(
    store,
    credentials: dict[str, set[Location]],
    written: set[Location],
    volatile: set[Location] = frozenset(),
) -> dict:
    """The reach map for each credential's locations: the syncs reaching them, their reference dependents, every import
    edge, and the folders whose drift could change any of that."""
    syncs = store.syncs()
    names = [sync["name"] for sync in syncs]
    if len(set(names)) != len(names):
        raise RotationError("two Secret Syncs share a name; the reach map keys syncs by name")
    recorder = RecordingStore(store)
    probe = cutover.Reach(recorder, set())
    seen = {sync["name"]: probe.sync_folders(sync) for sync in syncs}
    reaching = {
        credential_id: reaching_by_location(recorder, syncs, locations)
        for credential_id, locations in credentials.items()
    }
    located = set().union(*credentials.values()) if credentials else set()
    referenced_by = {location: store.reference_dependents(location) for location in sorted(located)}
    edges = store.import_edges()
    receiving = set().union(
        set(),
        *(
            dependents.receiving_folders(
                set().union(set(), *(referenced_by[loc] for loc in locations)), locations, edges
            )
            for locations in credentials.values()
        ),
    )
    folders = set().union(set(), *seen.values()) | recorder.folders | receiving
    return render_reach(recorder, syncs, seen, reaching, written, referenced_by, edges, folders, volatile)


def registry_reach(store, reg) -> tuple[dict[str, set[Location]], set[Location]]:
    """What the runner rotates, from the registry: each window entry a module rotates headless maps its locations and
    the ones the module rotates; `written` is the literal ones of those (a reference is never overwritten), the
    module's other writes and the store's own rotations."""
    credentials, written = {}, topology_locations(store, reg.natively_rotated)
    for credential in reg.credentials:
        if not (credential.in_window and credential.window_enrolled):
            continue
        try:
            module = credential.module
        except RotationError:
            continue
        if not providers.headless(module):
            continue
        try:
            granted = providers.permissions(credential, module, reg)
        except RotationError as error:
            progress(f"reach map: {credential.id} left out, so its cutover checks refuse: {error}")
            continue
        rotates = topology_locations(store, granted.rotates)
        locations = rotates | topology_locations(store, credential.locations)
        if not locations:
            continue
        credentials[credential.id] = locations
        written |= topology_locations(store, granted.writes) | {
            location for location in rotates if not is_reference(store, location, store.get_secret(location).value)
        }
    return credentials, written


def refreshed(store) -> ReachMap:
    """The reach map rendered live, which every later `ReachMap.load()` in this process returns instead: for the
    credentials and writes of the map this process reads, or from the registry when the installation's file is missing."""
    before = reach_map.live()
    path = reach_map.default_path()
    stale = None if before is None and path is not None and not path.exists() else ReachMap.load()
    with _refresh_lock:
        if (current := reach_map.live()) is not None and current is not before:
            return current
        reg = registry.load()
        if stale is None:
            credentials, written = registry_reach(store, reg)
        else:
            credentials = {
                credential_id: {Location.parse(text) for text in locations}
                for credential_id, locations in stale.credentials.items()
            }
            written = stale.written
        fresh = ReachMap(render(store, credentials, written, reg.volatile_locations))
        reach_map.use(fresh)
        return fresh
