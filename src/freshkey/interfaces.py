# SPDX-License-Identifier: FSL-1.1-ALv2
"""The seams between the rotation core and the systems an installation plugs in; `installation` builds them."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple, Protocol

from .model import (
    FolderDescription,
    FolderListing,
    Location,
    SecretRecord,
    VersionRecord,
)
from .secret import RotationError, Secret

if TYPE_CHECKING:
    from .cutover import Cutover
    from .events import RotationEvent
    from .permissions import Permissions


@dataclass(frozen=True)
class StoreCapabilities:
    """What the core may rely on: `versioned` (past values readable for pinning and rollback), `references` (a value
    can point at another location) and `topology` (the store fans values out through syncs, references or imports;
    a store without one has `store.NoTopology`'s, so only the listed consumers read its values)."""

    versioned: bool
    references: bool
    topology: bool


class WriteBatch(Protocol):
    """One store write the store planned. Its repr names the environment and locations, never a value."""

    env: str
    locations: tuple[Location, ...]


class SecretStore(Protocol):
    """Versioned reads, planned batch writes and references of the values the engine rotates."""

    capabilities: StoreCapabilities

    def get_secret(self, location: Location) -> SecretRecord: ...

    def get_version(self, location: Location, version: int) -> VersionRecord: ...

    def list_versions(self, secret_id: str) -> list[VersionRecord]:
        """`secret_id` is the store's own handle from `SecretRecord.secret_id`."""

    def write_batches(
        self, groups: list[dict[Location, Secret]]
    ) -> list[WriteBatch]:
        """The writes that land these groups' values together, as few as the store allows; raises RotationError for a
        layout it cannot write together."""

    def write(self, batch: WriteBatch) -> None: ...

    def reference_target(self, location: Location, value: Secret) -> Location | None:
        """Where a whole-value reference held at `location` points, or None for a literal."""

    def references_in(self, location: Location, value: Secret) -> list[Location]:
        """Every location a value interpolates, whole-value or embedded."""


class Topology(Protocol):
    """Where a written value can travel beyond its own location: syncs, references and imports."""

    def syncs(self) -> list[dict]: ...

    def secret_metadata(self, location: Location) -> dict:
        """A key's version and update time, without its value; the reach map dates the last write by it."""

    def trigger_sync(self, sync: dict) -> None: ...

    def list_folder(self, env: str, path: str) -> FolderListing: ...

    def describe_folder(
        self, env: str, path: str, *, fresh: bool = False
    ) -> FolderDescription: ...

    def reference_dependents(self, location: Location) -> set[Location]: ...

    def import_edges(self) -> dict[tuple[str, str], list[tuple[str, str]]]: ...

    def folder_paths(self, env: str) -> set[str]: ...


class InstalledStore(SecretStore, Topology, Protocol):
    """One object serves both: Infisical's client, a store built on `store.NoTopology`, or `store.StoreRouter`."""


class Observed(NamedTuple):
    """What a consumer saw of its live deployment against a pickup receipt."""

    pending: str | None = None
    draining: str | None = None
    receipt: dict | None = None


class Consumer(Protocol):
    """One kind of deployment pickup (`consumers[].pickups[].kind`), the target dict its registry entry names.
    A kind subclasses this for the defaults below: an emptied `_PREVIOUS` source may be delivered
    (`may_clear_previous`), and the core re-reads the sources after `deliver` and refuses a change (`rechecks_sources`).
    A kind that `shares_runs` lets the writes of several credentials (or, with `merges_own_targets`, several targets of
    one) whose targets have one `merge_key` share one deploy of their `merged` target. `drain`: how long old instances
    keep serving after a delivery. `revoke_cleanup`: the provider modules whose revoke leaves a copy at this kind's
    target, checked by `before_revoke` and removed by `after_revoke` in the retirement pass (the revoke record's
    `cleanup_targets`, `retirement.retry_cleanups`).
    `deploys_in_deliver`: `deliver` returns only once the deploy took, and `verify` accepts a later deploy of the same
    `resources` that carries the current source values; such pickups take turns per resource across the window's lanes
    (`pickup.Admission`) instead of holding a dev or staging unit back until prod's lane ends. `memory_mb`: the most
    one pickup of this kind adds to the host's memory use, its child processes included; pickups run side by side as
    far as the host's memory allows (`pickup.Admission`), so an estimate too low risks running out and one too high
    only runs fewer at once. `deliver_memory_mb` (None: `memory_mb`): what `deliver` alone adds; a receipt re-check is
    charged the rest of `memory_mb` while it runs. `old_instances_serve`: old instances keep taking requests after
    `deliver` returns, with no signal of when they stop, so a step that writes one of the target's sources keeps the
    soak before the next step for every soak-covered store reader (`cutover._soak_exempt`)."""

    required: tuple[str, ...]
    deploys_in_deliver: bool = False
    memory_mb: int = 512
    deliver_memory_mb: int | None = None
    old_instances_serve: bool = False
    may_clear_previous: bool = True
    rechecks_sources: bool = True
    shares_runs: bool = False
    merges_own_targets: bool = True
    drain: timedelta | None = None
    revoke_cleanup: frozenset[str] = frozenset()

    def merge_key(self, target: dict):
        """Targets with one key are delivered by one shared deploy."""

    def merged(self, merged: dict, group: list[dict]) -> dict:
        """The shared target, from the first one's fields and every grouped target's sources; raises RotationError
        when the group cannot be delivered together."""

    def delivers(self, shared: dict, target: dict) -> bool:
        """Whether the shared deploy delivered the target's sources the way the target would (sources it has)."""

    def validate(self, target: dict) -> None:
        """Raises RotationError for a target this kind cannot deploy; the shared fields are checked before."""

    def resources(self, target: dict) -> set[tuple]:
        """What the pickup deploys to; two pickups sharing any of these never run at once."""

    def permissions(self, target: dict) -> "Permissions":
        """What the runner needs to perform the pickup, beyond reading its sources."""

    def deliver(self, ctx, credential, target: dict, values: dict, guard) -> dict:
        """Deploys `values` and returns the receipt's `pickup_result`; `guard()` raises once the window must stop."""

    def verify(
        self, target: dict, since, receipt: dict, infisical, signals, drain: bool
    ) -> Observed:
        """The live deployment against `receipt`; the caller then checks the sources still match it."""

    def before_revoke(self, ctx, target: dict, old: dict) -> None:
        """Raises RotationError while the target still uses `old`, which a `revoke_cleanup` provider is retiring."""

    def after_revoke(self, ctx, target: dict, old: dict) -> None:
        """Removes the copy of `old` a `revoke_cleanup` provider's revoke left at the target; raises RotationError to
        have the next retirement pass try again."""

    def receipt_holds(self, ctx, target: dict, receipt: dict, since) -> bool:
        """Whether a journaled receipt still stands, so the pickup is not redeployed."""
        return True

    def duration_class(self, target: dict) -> str | None:
        """How plans name the pickup's duration: a `step_time.pickup_minutes()` row, or None."""
        return None

    def expected_minutes(self, target: dict) -> int:
        """The pickup's typical (p90) minutes, which decide whether a write fits before a stop: the
        `step_time.pickup_minutes()` row its `duration_class` names, else `step_time.DEFAULT_PICKUP_MINUTES`. A
        pickup that is an API call of seconds returns 0."""
        from .step_time import DEFAULT_PICKUP_MINUTES, pickup_minutes

        kind = self.duration_class(target)
        if kind is None:
            return DEFAULT_PICKUP_MINUTES
        minutes = pickup_minutes()
        if kind not in minutes:
            raise RotationError(f"pickup duration class {kind!r} is neither built in nor in window.pickup_minutes")
        return minutes[kind]


class DeploySignal(Protocol):
    """One cutover signal kind (`consumers[].signals[].kind`): has the named deploy picked up a value written at
    `propagated_at`? Only `pickups` reads `drain`: False (a stage's pickup) lets old Cloud Run revisions finish."""

    def __call__(
        self, target, propagated_at: datetime, signals, drain: bool
    ) -> "tuple[Cutover, str]": ...


class SyncDestination(Protocol):
    """A store sync destination that runs the synced value only after a deploy or release, which its sync performs
    itself (`follows_writes`) or the window owes and performs. A target is the destination's id in the sync's
    `destination_config[config_key]`; a cutover spec names targets under the destination's `name`. `write_releases`:
    the sync's write is itself the release, so a failed one has nothing to `redeploy`."""

    name: str
    title: str
    config_key: str
    write_releases: bool

    def follows_writes(self, sync: dict) -> bool:
        """The sync deploys or releases what it writes, so nothing is owed."""

    def debt_key(self, target: str) -> str: ...

    def display_name(self, signals, target: str) -> str:
        """The target's name in reports and in `deploy_checks.health.<name>`."""

    def label(self, signals, target: str) -> str:
        return f"{self.title} {self.display_name(signals, target)}"

    def named_target(self, signals, name: str) -> str:
        """The target a cutover spec names by `name`."""

    def sync_status(
        self,
        sync: dict,
        label: str,
        synced: datetime,
        propagated_at: datetime,
        first_synced: datetime | None,
        signals,
    ) -> "tuple[Cutover, str]":
        """Whether the target runs the value a sync that succeeded after `propagated_at` delivered at `synced`."""

    def fresh_failure(self, window, target: str, since: datetime, label: str) -> tuple:
        """Why the latest deploy or release of `target` falls short, None once one created at or after `since`
        succeeded; and that deploy or release."""

    def image_broken(self, window, target: str, deploy, syncs: set[str], written: datetime) -> bool:
        """Whether a deploy the `syncs` started after the write at `written` failed on its own new code rather than
        the credential, so it does not roll the credential back."""
        return False

    def redeploy(self, signals, target: str) -> str:
        """Starts a deploy without waiting and returns its id; only where not `write_releases`."""

    def start(self, window, owed, since: datetime, delivered: dict) -> tuple:
        """Anything the window does before waiting for the owed syncs; returns the deploy floor and the sync floors."""

    def trigger(self, signals, target: str, label: str) -> str:
        """Starts a non-prod deploy without waiting; returns the report line."""

    def deploy(self, window, owed, since: datetime, label: str, synced: datetime) -> str:
        """Deploys and waits until it ran, for syncs that completed at `synced`; returns the report line or raises
        RotationError (BrokenImage when the deploy's own code is at fault)."""


class UsageSource(Protocol):
    """Usage evidence a provider can combine with its own: log lines naming a credential."""

    def count(self, text: str, since: datetime) -> int:
        """Lines containing `text` written since `since`; raises RotationError when the backend cannot answer."""


class Journal(Protocol):
    def read(self) -> list[dict]: ...

    def append(self, record: dict) -> None:
        """A shared backend must be compare-and-swap or serialized: a lost record is a correctness bug."""


class EventSink(Protocol):
    def event(self, event: "RotationEvent") -> None:
        """One value-free outcome of a window unit, a whole window or a lifecycle command."""

    def summary(self, text: str) -> None:
        """A value-free message for a person, sent only when something needs one."""


class KillSwitch(Protocol):
    """`read_only` (optional, default False): the switch is set outside freshkey, so `pause` raises RotationError
    and the window reports that it could not pause."""

    name: str

    def paused(self) -> bool:
        """True unless the switch says run; raises RotationError when unreadable, which stops like paused."""

    def pause(self) -> None: ...


class OperatorIO(Protocol):
    def confirm(self, question: str) -> bool | None:
        """None when nobody can answer, kept as a pending approval; raises RotationError where asking is refused
        (headless)."""

    def wait(self, message: str) -> None: ...

    def read_clipboard(self) -> Secret: ...

    def clear_clipboard(self) -> None: ...
