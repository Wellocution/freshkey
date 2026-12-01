# SPDX-License-Identifier: FSL-1.1-ALv2
"""The cutover reach the installation renders (`reach_render.py`), which runner mode reads instead of following
references on every check; when it is missing or stale the runner renders it live, once per process (`cutover.judged`).

The map is trusted only while the live Secret Syncs match its sync set and every folder it recorded (each sync's
folder and imports, reference traversal folders and known receiving folders) could not have started carrying a
rotated value unseen. The runner's describe masks every value, so it cannot tell a new reference from a new literal
(Infisical's list response has no reference field, and both reference trees are user-auth only).
A folder is therefore stale when its imports changed, it was deleted, a mapped location or recorded dependent is gone,
or it gained a key before the rotated value was last written. A reference created after that write resolves to
the value the rotation already wrote, which is what cutover waits for, so it is not drift; neither is removing a key
no reach depends on. A literal created then cannot be told apart: an old value pasted back by hand is outside the
gate, and costs that consumer an outage at revoke rather than keeping the old credential alive. Before a write (`verify(..., before_write=True)`, and `stale_before_write` right before it) every added key counts,
since the write will postdate it. Either way an added key never counts in a folder where it can reach no reader the map
lacks (`_covered`): one already receiving the value or a reaching sync's own folder, read only by syncs that already
reach the credential. In a folder that already receives a credential's value, a rendered key that
changed version is stale only if it is that credential's location or recorded dependent, so editing a key outside what we
rotate there never blocks a rotation: a new reference in such a folder reaches consumers the map already has. In any
other folder of its reach (an import source, a sync source) every version change still counts (`written` keys,
which the window or Infisical's own Secret Rotation bumps, and `volatile` keys, the registry's `volatile_keys` config
state a tool rewrites, are never compared). Each credential maps every location it lists or writes, so a revoke's health
check and a dual_key pair both find theirs.

Drift blocks only the credentials it can reach. A credential's reach is its locations' folders, their recorded dependents'
folders, every folder importing those, the folders of the syncs reaching its locations, and whatever all of these import,
with the imports read live as well as recorded, so a folder that starts importing a receiving folder is in reach. A
removed or changed sync blocks the credentials using it; an added or changed sync also blocks those whose reach holds the
folder it now reads, and every credential when the map never recorded that folder, since the runner may not read it and
nothing says what it holds. The one exception is a plain write whose old value stays valid until revoke (no `overlap`, and
a module that gives the new value back or leaves it idle: `providers.keeps_old_value`), with that write's own deploys,
pickups and health and its rollback: whatever the unrecorded folder serves still authenticates on either value, so that sync only warns.
Its revoke, recovery and every dual_key step and its rollback stay blocked, since there an unseen consumer could be left on a
dead value. Drift outside a credential's reach, and a version change to a key that is not the credential's in a folder already receiving
its value, is handed back for the window summary and does not block, so a new reference to a rotated value in a recorded folder outside that reach is, like
the gaps below, left to the installation's own audit of its render.

The map also holds each such location's reference dependents and every import edge in the project, from which the
folders receiving a rotated value follow (`dependents.py`). Runner mode uses these recorded dependents and
re-describes every folder that held an import at the render.

A new reference in an unrecorded folder, an unrecorded folder's first import (a recorded folder's shows as `imports changed` in the stale check, though
`receiving_folders` still walks only the holders recorded with imports), a key added and removed again between checks, or an
existing key in a receiving folder that is no credential's location or dependent rewritten as a reference to another
credential that folder does not receive is not detected by the runner: the map does not go stale for it, so nothing
renders it again. An installation audits its render on its own to catch these missed changes.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from . import dependents, installation
from .interfaces import InstalledStore, Topology
from .model import FolderDescription, FolderMissing, Location
from .secret import RotationError

DESTINATION_IDS = ("serviceId", "appName")
Folder = tuple[str, str]
WRITTEN = "written"
VOLATILE = "volatile"


_live: "ReachMap | None" = None
_parsed: tuple[tuple[Path, int, int], "ReachMap"] | None = None


def default_path() -> Path | None:
    """`paths.reach_map`, or None when the installation sets none (only a store with topology needs one)."""
    return installation.path("reach_map") if installation.has_path("reach_map") else None


def use(reach: "ReachMap | None") -> None:
    """Make `ReachMap.load()` return this map (a live render) for the rest of the process; None restores the file."""
    global _live
    _live = reach


def live() -> "ReachMap | None":
    return _live


def rerender() -> str:
    """The installation's command that re-renders the reach map (`reach_map_rerender`)."""
    return installation.settings().get("reach_map_rerender") or "the installation's reach map render command"


def folder_text(folder: tuple[str, str]) -> str:
    return f"{folder[0]}:{folder[1]}"


def parse_folder(text: str) -> tuple[str, str]:
    env, path = text.split(":", 1)
    return env, path


def sync_identity(sync: dict) -> dict:
    """What a map entry pins about a sync: where it reads, and the destination ids cutover and the window use."""
    config = sync.get("destination_config") or {}
    return {
        "env": sync["env"],
        "folder": sync["folder"],
        **({"subfolders": True} if sync.get("subfolders") else {}),
        "destination": sync["destination"],
        "destination_config": {k: config[k] for k in DESTINATION_IDS if k in config},
    }


def folder_record(
    folder: tuple[str, str],
    description: FolderDescription,
    written: set[Location],
    volatile: set[Location] = frozenset(),
) -> dict:
    """Key names with their versions and the folder's imports; never a value."""
    env, path = folder

    def mark(key: str, version):
        location = Location(env, path, key)
        if location in written:
            return WRITTEN
        return VOLATILE if location in volatile else version

    return {
        "keys": {key: mark(key, version) for key, version in description.versions},
        "imports": [folder_text(i) for i in sorted(description.imports)],
    }


class ReachMapStale(RotationError):
    def __init__(self, detail: str):
        super().__init__(f"reach map stale: re-render with `{rerender()}`: {detail}")
        self.detail = detail


def stale(detail: str) -> ReachMapStale:
    return ReachMapStale(detail)


def imported(folders: set[Folder], edges: dict[Folder, set[Folder]]) -> set[Folder]:
    """The folders and every folder they import, transitively."""
    found, queue = set(folders), sorted(folders)
    while queue:
        for target in edges.get(queue.pop(), ()):
            if target not in found:
                found.add(target)
                queue.append(target)
    return found


def _names(names) -> str:
    return ", ".join(sorted(names)) or "none"


@dataclass
class SyncDrift:
    added: set[str]
    removed: set[str]
    changed: set[str]
    reads: set[str]

    def __bool__(self) -> bool:
        return bool(self.added or self.removed or self.changed)

    def __str__(self) -> str:
        return f"Secret Syncs added: {_names(self.added)}; removed: {_names(self.removed)}; changed: {_names(self.changed)}"


@dataclass
class Drift:
    """One read of the live syncs and every recorded folder, judged per credential by `ReachMap._judge`. Each changed
    folder lists its changes; a version change carries its key, since it blocks only the credentials that key belongs to."""

    live: dict[str, dict]
    syncs: SyncDrift
    changed: dict[str, list[tuple[str, Location | None]]]
    added: list[tuple[str, str, str | None]]
    edges: dict[Folder, set[Folder]]


class ReachMap:
    def __init__(self, data: dict):
        self.syncs: dict[str, dict] = data.get("syncs") or {}
        self.folders: dict[str, dict] = data.get("folders") or {}
        self.credentials: dict[str, dict[str, list[str]]] = (
            data.get("credentials") or {}
        )
        self.written = {Location.parse(text) for text in data.get("written") or []}
        self.dependents: dict[str, list[str]] = data.get("dependents") or {}
        self.imports: dict[str, list[str]] = data.get("imports") or {}
        self.pinned = self.written | {
            Location.parse(text)
            for texts in [*self.credentials.values(), *self.dependents.values()]
            for text in texts
        }

    @classmethod
    def load(cls, path: Path | None = None) -> "ReachMap":
        if path is None and _live is not None:
            return _live
        path = path or default_path()
        if path is None:
            if installation.topology_stores():
                raise stale("no paths.reach_map in the installation config")
            return cls({})
        if not path.exists():
            raise stale(f"no reach map at {path}")
        global _parsed
        stat = path.stat()
        key = (path, stat.st_mtime_ns, stat.st_size)
        if _parsed is None or _parsed[0] != key:
            _parsed = (key, cls(yaml.safe_load(path.read_text()) or {}))
        return _parsed[1]

    def _sync_drift(self, live: list[dict]) -> tuple[dict[str, dict], SyncDrift]:
        mapped = {
            name: {k: v for k, v in entry.items() if k != "folders_seen"}
            for name, entry in self.syncs.items()
        }
        by_name = {sync["name"]: sync for sync in live}
        if len(by_name) != len(live):
            raise stale("the live Secret Syncs repeat a name")
        added = by_name.keys() - mapped.keys()
        changed = {
            name
            for name in by_name.keys() & mapped.keys()
            if sync_identity(by_name[name]) != mapped[name]
        }
        reads = {
            folder_text((by_name[name]["env"], by_name[name]["folder"]))
            for name in added | changed
        }
        return by_name, SyncDrift(
            set(added), set(mapped.keys() - by_name.keys()), changed, reads
        )

    def _drift(
        self, text: str, recorded: dict, live: FolderDescription
    ) -> list[tuple[str, Location | None]]:
        """What changed in a recorded folder that could route a rotated value; added keys are judged by the caller."""
        env, path = parse_folder(text)
        versions = dict(live.versions)
        changes = (
            [("imports changed", None)]
            if sorted(folder_text(i) for i in live.imports) != recorded["imports"]
            else []
        )
        for key, version in sorted(recorded["keys"].items()):
            location = Location(env, path, key)
            if key not in versions:
                if location in self.pinned:
                    changes.append((f"{key} removed", None))
            elif version not in (WRITTEN, VOLATILE) and versions[key] != version:
                changes.append((f"{key} changed", location))
        return changes

    def _written_at(self, store: InstalledStore, rotated: set[Location]) -> datetime:
        """When the rotated value was last written: the latest update of any rotated location, on Infisical's clock."""
        try:
            return max(
                datetime.fromisoformat(store.secret_metadata(loc)["updatedAt"])
                for loc in rotated
            )
        except (RotationError, KeyError, TypeError, ValueError) as error:
            raise stale(f"cannot read when the rotated value was written: {error}")

    def _recorded_edges(self) -> dict[Folder, set[Folder]]:
        edges = defaultdict(set)
        for text, targets in self.imports.items():
            edges[parse_folder(text)] |= {parse_folder(t) for t in targets}
        return edges

    def _read_drift(self, topology: Topology, fresh: bool = False) -> Drift:
        """Reads the syncs and each recorded folder once. Only `fresh` skips reads the client still holds: the check
        right before the write itself."""
        live, syncs = self._sync_drift(topology.syncs())
        changed, added, edges = {}, [], self._recorded_edges()
        for text, recorded in sorted(self.folders.items()):
            if not isinstance(recorded, dict):
                raise stale(f"{text} was recorded by an older reach map render")
            folder = parse_folder(text)
            try:
                described = topology.describe_folder(*folder, fresh=fresh)
            except FolderMissing:
                changed[text] = [("deleted", None)]
                continue
            if changes := self._drift(text, recorded, described):
                changed[text] = changes
            added += [
                (text, key, described.created.get(key))
                for key, _ in described.versions
                if key not in recorded["keys"]
            ]
            edges[folder] |= set(described.imports)
        return Drift(live, syncs, changed, added, edges)

    def _owned(self, credential_id: str) -> set[Location]:
        """The credential's locations and their recorded dependents: the keys whose version change blocks it even in a
        folder that already receives its value."""
        mapped = self.credentials[credential_id]
        return {
            Location.parse(text)
            for location in mapped
            for text in [location, *self.dependents.get(location, [])]
        }

    def _changed_lines(
        self, drift: Drift, credential_id: str, reach: set[str]
    ) -> tuple[list[str], list[str]]:
        """The changed folders' lines split into what blocks this credential and what only goes to the summary."""
        owned = self._owned(credential_id)
        receiving = {
            folder_text(folder) for folder in self._receiving(credential_id, drift.edges)
        }
        blocking, noted = [], []
        for text, changes in drift.changed.items():
            # Outside the receiving folders a rewritten key could be a new reference, i.e. a consumer the map lacks.
            blocks = [
                phrase
                for phrase, key in changes
                if text in reach
                and (key is None or key in owned or text not in receiving)
            ]
            rest = [phrase for phrase, _ in changes if phrase not in blocks]
            blocking += [f"{text} ({', '.join(blocks)})"] if blocks else []
            noted += [f"{text} ({', '.join(rest)})"] if rest else []
        return blocking, noted

    def _receiving(
        self, credential_id: str, edges: dict[Folder, set[Folder]]
    ) -> set[Folder]:
        """The folders already handing out this credential's value: its locations', its dependents' and their importers'."""
        mapped = self.credentials[credential_id]
        return dependents.receiving_folders(
            {
                Location.parse(text)
                for location in mapped
                for text in self.dependents.get(location, [])
            },
            {Location.parse(text) for text in mapped},
            edges,
        )

    def _reach(self, credential_id: str, edges: dict[Folder, set[Folder]]) -> set[str]:
        """Every folder that can hand out this credential's value or feed the syncs carrying it."""
        mapped = self.credentials[credential_id]
        reach = self._receiving(credential_id, edges) | {
            parse_folder(text)
            for names in mapped.values()
            for name in names
            for text in self.syncs[name]["folders_seen"]
        }
        return {folder_text(folder) for folder in imported(reach, edges)}

    def _covered(self, credential_id: str, drift: Drift) -> set[str]:
        """Folders where a new key cannot hand this credential's value to a reader the map lacks: the folder already
        receives the value or is a reaching sync's own folder, and every live sync reading it already reaches the credential."""
        used = {name for names in self.credentials[credential_id].values() for name in names}
        readers: dict[str, set[str]] = defaultdict(set)
        for name, sync in drift.live.items():
            recorded = self.syncs.get(name, {}).get("folders_seen", [])
            start = {(sync["env"], sync["folder"])} | {parse_folder(text) for text in recorded}
            for folder in imported(start, drift.edges):
                readers[folder_text(folder)].add(name)
        candidates = {folder_text(folder) for folder in self._receiving(credential_id, drift.edges)} | {
            folder_text((drift.live[name]["env"], drift.live[name]["folder"])) for name in used if name in drift.live
        }
        return {text for text in candidates if readers[text] <= used}

    def _sync_blocks(
        self,
        syncs: SyncDrift,
        credential_id: str,
        reach: set[str],
        old_stays_valid: bool,
    ) -> bool:
        used = {
            name for names in self.credentials[credential_id].values() for name in names
        }
        return bool(
            (syncs.removed | syncs.changed) & used
            or syncs.reads & reach
            or (syncs.reads - self.folders.keys() and not old_stays_valid)
        )

    def _judge(
        self,
        store: InstalledStore,
        drift: Drift,
        credential_id: str,
        rotated: set[Location],
        before_write: bool,
        outside: set[str] | None,
        old_stays_valid: bool = False,
    ) -> None:
        """Raise ReachMapStale for drift this credential can reach; add the rest to `outside`. In a folder already
        receiving its value a version change blocks only when its key is one of the credential's locations or their
        dependents; in any other reach folder every version change blocks. Before a write every key added since
        the render counts, since the write will postdate it; an added key in a `_covered` folder never counts. With `old_stays_valid` (a plain write whose
        old value lives until revoke, and that write's own deploys, pickups and health) a sync reading an unrecorded
        folder only warns."""
        reach = self._reach(credential_id, drift.edges)
        sync_blocks = self._sync_blocks(
            drift.syncs, credential_id, reach, old_stays_valid
        )
        covered = self._covered(credential_id, drift) if drift.added else set()
        added = [entry for entry in drift.added if entry[0] in reach and entry[0] not in covered]
        drifted, noted = self._changed_lines(drift, credential_id, reach)
        if outside is not None:
            outside.update(noted)
            outside.update(
                f"{text}:{key} added"
                for text, key, _ in drift.added
                if text not in reach or text in covered
            )
            if drift.syncs and not sync_blocks:
                outside.add(str(drift.syncs))
        if sync_blocks:
            raise stale(str(drift.syncs))
        if drifted:
            raise stale(f"folders changed since the render: {'; '.join(drifted)}")
        if before_write:
            if added:
                raise stale(
                    f"keys added since the render: {', '.join(f'{t}:{k}' for t, k, _ in added)}"
                )
            return
        written_at = (
            self._written_at(store, rotated)
            if any(created is not None for _, _, created in added)
            else None
        )
        early = [
            f"{text}:{key}"
            for text, key, created in added
            if created is None or datetime.fromisoformat(created) <= written_at
        ]
        if early:
            raise stale(f"keys added before the last write: {', '.join(early)}")

    def verify(
        self,
        store: InstalledStore,
        credential_id: str,
        rotated: set[Location],
        *,
        before_write: bool = False,
        outside: set[str] | None = None,
        old_stays_valid: bool = False,
    ) -> dict[str, dict]:
        """Raise ReachMapStale unless the map still answers for these locations; return the live syncs by name."""
        self._check_mapped(credential_id, rotated)
        drift = self._read_drift(store)
        self._judge(
            store,
            drift,
            credential_id,
            rotated,
            before_write,
            outside,
            old_stays_valid,
        )
        return drift.live

    def _check_mapped(self, credential_id: str, rotated: set[Location]) -> None:
        mapped = self.credentials.get(credential_id)
        if mapped is None:
            raise stale(f"{credential_id} is not in the map")
        unmapped = sorted(str(loc) for loc in rotated if str(loc) not in mapped)
        if unmapped:
            raise stale(f"{credential_id}: {', '.join(unmapped)} not in the map")

    def stale_before_write(
        self,
        store: InstalledStore,
        steps: list[tuple[str, set[Location]]],
        outside: set[str] | None = None,
        old_stays_valid: set[str] = frozenset(),
    ) -> list[str | None]:
        """Why the map cannot vouch for each credential about to write, or None. The syncs and folders are read once
        for all of them, then judged against each credential's reach; `old_stays_valid` names the credentials judged
        as `_judge`'s flag says."""
        try:
            drift = self._read_drift(store, fresh=True)
        except ReachMapStale as error:
            return [error.detail] * len(steps)
        details: list[str | None] = []
        for credential_id, rotated in steps:
            try:
                self._check_mapped(credential_id, rotated)
                self._judge(
                    store,
                    drift,
                    credential_id,
                    rotated,
                    True,
                    outside,
                    credential_id in old_stays_valid,
                )
                details.append(None)
            except ReachMapStale as error:
                details.append(error.detail)
        return details

    def reaching_syncs(
        self,
        store: InstalledStore,
        credential_id: str,
        rotated: set[Location],
        old_stays_valid: bool = False,
    ) -> list[tuple[dict, set[tuple[str, str]]]]:
        """The mapped syncs reaching any rotated location, each with its live status and every folder it reads."""
        live = self.verify(
            store, credential_id, rotated, old_stays_valid=old_stays_valid
        )
        return self._reaching(live, credential_id, rotated)

    def reaching_syncs_each(
        self, store: InstalledStore, steps: list[tuple[str, set[Location]]]
    ) -> list["list[tuple[dict, set[tuple[str, str]]]] | ReachMapStale"]:
        """`reaching_syncs` for each credential, or why the map cannot vouch for it. The syncs and folders are read
        once for all of them, then judged against each credential's reach."""
        try:
            drift = self._read_drift(store)
        except ReachMapStale as error:
            return [error] * len(steps)
        found: list = []
        for credential_id, rotated in steps:
            try:
                self._check_mapped(credential_id, rotated)
                self._judge(store, drift, credential_id, rotated, False, None)
                found.append(self._reaching(drift.live, credential_id, rotated))
            except ReachMapStale as error:
                found.append(error)
        return found

    def _reaching(
        self, live: dict[str, dict], credential_id: str, rotated: set[Location]
    ) -> list[tuple[dict, set[tuple[str, str]]]]:
        mapped = self.credentials[credential_id]
        names = sorted({name for loc in rotated for name in mapped[str(loc)]})
        return [
            (
                live[name],
                {parse_folder(text) for text in self.syncs[name]["folders_seen"]},
            )
            for name in names
        ]

    def _mapped_dependents(self, rotated: set[Location]) -> set[Location]:
        found = set()
        for location in sorted(rotated):
            mapped = self.dependents.get(str(location))
            if mapped is None:
                raise stale(f"{location} has no reference dependents in the map")
            found |= {Location.parse(text) for text in mapped}
        return found

    def receiving_folders(
        self, topology: Topology, rotated: set[Location]
    ) -> set[tuple[str, str]]:
        """Every folder handing out a rotated value, using recorded dependents and live-checked import holders; a
        holder's changed imports are stale only when it receives these locations."""
        found = self._mapped_dependents(rotated)
        edges = self._recorded_edges()
        changed = set()
        for holder, targets in sorted(edges.items()):
            try:
                imports = set(topology.describe_folder(*holder).imports)
            except FolderMissing:
                imports = set()
            if imports != targets:
                changed.add(holder)
            edges[holder] = targets | imports
        receiving = dependents.receiving_folders(found, rotated, edges)
        drifted = sorted(folder_text(folder) for folder in changed & receiving)
        if drifted:
            raise stale(f"imports changed since the render: {', '.join(drifted)}")
        return receiving
