# SPDX-License-Identifier: FSL-1.1-ALv2
import ipaddress
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, TypeVar
from urllib.parse import urlsplit

from .. import installation, state
from ..ambient import describe, runner_mode
from ..cutover import Signals
from ..gate import GateDecision, UsageReading
from ..interfaces import InstalledStore, OperatorIO
from ..model import Location, SecretRecord
from ..operator_io import TerminalOperator
from ..permissions import Permissions, engine_reads
from ..registry import Credential, Registry
from ..secret import RevokeDeferred, RotationError, Secret
from ..store import write_lines


@dataclass
class Context:
    store: InstalledStore
    interactive: bool = field(default_factory=lambda: sys.stdin.isatty())
    now: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))
    out: Callable[[str], None] = print
    ask_input: Callable[[str], str] = input
    signals: Signals | None = None
    runner: bool = field(default_factory=runner_mode)
    registry: Registry | None = None
    reach_outside: set[str] = field(default_factory=set)
    non_standard_readers: set[str] = field(default_factory=set)
    operator: OperatorIO | None = None

    def __post_init__(self) -> None:
        if self.signals is None:
            self.signals = Signals(self.store)
        if self.runner:
            self.interactive = False
        if self.operator is None:
            self.operator = TerminalOperator(self)


@dataclass
class Minted:
    values: dict[str, Secret]
    handle: dict


@dataclass
class PropagateResult:
    written: list[str]
    new_versions: dict[str, int]


def read_back(infisical, values: dict[Location, Secret]) -> dict[str, int]:
    """Each written location's new version, once it serves the written value."""
    new_versions = {}
    for location, value in values.items():
        record = infisical.get_secret(location)
        if record.value.fp != value.fp:
            raise RotationError(
                f"{location}: read-back fingerprint {record.value.fp} != written {value.fp}"
            )
        new_versions[str(location)] = record.version
    return new_versions


T = TypeVar("T")


def retry_until(
    timeout_s: float,
    attempt: Callable[[], T],
    done: Callable[[T], bool] = lambda result: True,
    retry_on: tuple[type[Exception], ...] = (),
    interval_s: float = 5,
) -> T:
    """Repeat `attempt` until `done` holds or the deadline passes; returns the last result, or raises the last `retry_on` error."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            result = attempt()
        except retry_on:
            if time.monotonic() >= deadline:
                raise
        else:
            if done(result) or time.monotonic() >= deadline:
                return result
        time.sleep(interval_s)


def require_https(url: str, what: str) -> None:
    """A registry-configured URL that a credential travels to: https, or plain http only to a loopback address."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not host or not (parts.scheme == "https" or (parts.scheme == "http" and loopback)):
        raise RotationError(f"{what} must be an https URL (plain http only to a loopback address)")


def sole_value(values: dict[Location, Secret]) -> Secret:
    """The one credential behind locations that `require_one_value` already checked."""
    [value] = {v.fp: v for v in values.values()}.values()
    return value


class Provider:
    """mint, verify(new), propagate, usage(old), revoke(old). Handles (old and new) are value-free dicts."""

    @property
    def resource_prefix(self) -> str:
        """How names this provider gives what it creates in a vendor account begin (the installation's
        `resource_prefix`)."""
        return installation.resource_prefix()

    importable = True
    needs_operator = False
    # Old credentials wait out their retirement while the next rotations proceed (DisableThenDelete in "wait").
    overlapping_retirements = False
    # The vendor sets no limit on live keys: a rotation mints beside older generations still awaiting revoke.
    quota_free = False

    def __init__(self, credential: Credential, ctx: Context):
        self.credential = credential
        self.ctx = ctx

    def require_one_value(self, values: dict[Location, Secret]) -> None:
        """Every literal location holds the one credential, so rotate unifies nothing and revoke revokes only it."""
        by_fp: dict[str, list[str]] = {}
        for location, value in sorted(values.items()):
            by_fp.setdefault(value.fp, []).append(str(location))
        if len(by_fp) > 1:
            groups = "; ".join(", ".join(group) for group in by_fp.values())
            raise RotationError(
                f"{self.credential.id}: literal locations hold {len(by_fp)} distinct credentials ({groups}); "
                "make them one credential, or split the entry, before rotating or revoking"
            )

    def require_one_value_per_key(self, values: dict[Location, Secret]) -> None:
        """For credentials made of several values (key id and secret): each key name holds one value everywhere."""
        by_key: dict[str, dict[str, list[str]]] = {}
        for location, value in sorted(values.items()):
            by_key.setdefault(location.key, {}).setdefault(value.fp, []).append(
                str(location)
            )
        split = {key: fps for key, fps in by_key.items() if len(fps) > 1}
        if split:
            groups = "; ".join(
                f"{key}: " + " | ".join(", ".join(locs) for locs in fps.values())
                for key, fps in sorted(split.items())
            )
            raise RotationError(
                f"{self.credential.id}: a key holds different values across locations ({groups}); "
                "make them one credential, or split the entry, before rotating or revoking"
            )

    @classmethod
    def permissions(cls, credential: Credential, reg: Registry) -> Permissions:
        """What the runner needs to rotate `credential` headless, value-free."""
        return Permissions(list(credential.locations), engine_reads(credential.provider))

    def rotated_keys(self) -> set[str] | None:
        """Key names this module writes; None writes every location. Other keys (a region, an account id) are left alone."""
        return None

    def imported_keys(self) -> set[str] | None:
        """Key names an import pins at --old-version; None pins every literal location."""
        return self.rotated_keys()

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        return {"value_fps": sorted({record.value.fp for record in current.values()})}

    def imported_handle(self, old_authorization_id: str | None) -> dict:
        if not self.importable:
            raise RotationError(
                f"{self.credential.module} cannot import a rotation done before freshkey; rotate it with freshkey"
            )
        if old_authorization_id:
            raise RotationError(
                f"{self.credential.module} takes no --old-authorization-id"
            )
        return {"value_fps": []}

    def plan(self, old: dict) -> list[str]:
        return []

    def preflight(self, old: dict) -> list[str]:
        return []

    def mint(self, old: dict) -> Minted:
        raise NotImplementedError

    def verify(self, minted: Minted) -> list[str]:
        raise NotImplementedError

    abandon_revokes = False
    # `revoke` needs the old value (pinned by version), not only the journaled handle; refused on unversioned stores.
    revoke_needs_old_value = True
    # After a rollback the new credential needs no giving back: the old one never changed and the next mint replaces it.
    rollback_leaves_new_idle = False
    # A disabled key cannot authenticate, so its delete needs no consumer to have cut over: the usage gate alone decides.
    delete_on_usage_alone = False

    def health(self) -> list[str]:
        """Read-only check of the propagated credential; raises when unhealthy."""
        return []

    def abandon(self, minted: Minted) -> list[str]:
        return []

    # `abandon_intent` can give a mint back from its journaled handle alone, without the minted values.
    abandons_by_handle = True
    # Handle keys naming a slot every mint reuses (a Heroku credential name): a later propagate under the same values
    # supersedes an older intent. Empty means the whole handle must match.
    reused_handle_keys: tuple[str, ...] = ()

    def abandon_intent(self, handle: dict, served: dict) -> bool:
        """Gives back the mint a journaled handle names, once `require_own_mint` holds; False keeps the intent for a
        later pass. Providers override `give_back_intent`, never this, so every caller gets the check."""
        self.require_own_mint(handle, served)
        return self.give_back_intent(handle)

    def require_own_mint(self, handle: dict, served: dict) -> None:
        """Refuses a journaled handle that names the credential the store serves (`served`, as `identify` reads it now)
        or an identity this entry does not own; the journal and state files are writable outside the engine."""
        if refusal := self.foreign_mint(handle, served):
            raise RotationError(
                f"{self.credential.id}: not giving back the journaled mint: {refusal}"
            )

    def foreign_mint(self, handle: dict, served: dict) -> str | None:
        """Why `handle` may not be this entry's own unserved mint; None when the provider has no identity to check."""
        return None

    def give_back_intent(self, handle: dict) -> bool:
        self.abandon(Minted({}, {k: v for k, v in handle.items() if k != "fps"}))
        return True

    def infisical_values(
        self, minted: Minted, current: dict[Location, SecretRecord]
    ) -> dict[Location, Secret]:
        return {location: minted.values["token"] for location in current}

    def propagate(
        self,
        minted: Minted,
        current: dict[Location, SecretRecord],
        on_write: Callable[[str], None],
    ) -> PropagateResult:
        values = self.infisical_values(minted, current)
        written = []
        for batch in self.ctx.store.write_batches([values]):
            self.ctx.store.write(batch)
            for line in write_lines(batch.locations):
                on_write(line)
                written.append(line)
        return PropagateResult(written, read_back(self.ctx.store, values))

    def cleanup(self, minted: Minted) -> list[str]:
        """Clears local sensitive state the mint left behind (a clipboard), after the write or on any failure."""
        return []

    def usage(self, old: dict, since: datetime) -> UsageReading:
        raise NotImplementedError

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        raise NotImplementedError

    def revoke_gate(
        self, old: dict, prior_values: dict[Location, Secret]
    ) -> GateDecision:
        return GateDecision(True, "no provider-specific retirement step")

    def live_copies(self, pending: dict, consumers: list) -> list[str]:
        return self.credential.live_copies

    def revoke_phase(self, old: dict) -> tuple[str, str]:
        """Read-only: what the next revoke would do, "complete", "deactivate" (reversible first step) or "wait"."""
        return "complete", ""


class DisableThenDelete:
    """A revoke over two runs: the first disables the old key (reversible) and defers, journaling when; a run at
    least the soak later deletes it. Subclasses name the journal action and the words their vendor uses."""

    disabled_action: str
    disabled_word: str
    disable_verb: str
    key_field: str
    usage_since: datetime | None = None

    def retirement_started(self, old: dict) -> bool:
        return self.disabled_at(old[self.key_field]) is not None

    @property
    def disable_soak(self):
        return self.credential.delete_delay

    def disabled_record(self, key_id: str) -> dict | None:
        records = [
            r
            for r in state.read_all()
            if r.get("credential") == self.credential.id
            and r.get("action") == self.disabled_action
            and r.get("access_key_id") == key_id
        ]
        return (
            max(records, key=lambda r: datetime.fromisoformat(r["deactivated_at"]))
            if records
            else None
        )

    def disabled_at(self, key_id: str) -> datetime | None:
        record = self.disabled_record(key_id)
        return datetime.fromisoformat(record["deactivated_at"]) if record else None

    def delete_usage_since(self, pending: dict) -> datetime:
        """Start of the delete's usage read, however late it runs: the disable gate's own start, never before the propagate.
        Earlier use already passed that gate, and a disabled key adds no newer use, so reading earlier would block forever."""
        propagated_at = datetime.fromisoformat(pending["propagated_at"])
        record = self.disabled_record(pending["old"][self.key_field])
        if record is None:
            return propagated_at
        # Legacy disable records lack the gate's start; fall back to the propagate.
        gate_since = datetime.fromisoformat(
            record.get("usage_since", pending["propagated_at"])
        )
        return max(propagated_at, gate_since)

    def record_disabled(self, key_id: str) -> datetime:
        at = self.ctx.now()
        state.append(
            {
                "credential": self.credential.id,
                "module": self.credential.module,
                "mode": "execute",
                "action": self.disabled_action,
                "access_key_id": key_id,
                "deactivated_at": at.isoformat(),
                **(
                    {"usage_since": self.usage_since.isoformat()}
                    if self.usage_since is not None
                    else {}
                ),
            }
        )
        return at

    def _delete_due(self, since: datetime) -> str:
        return f"{(since + self.disable_soak):%Y-%m-%d %H:%M} UTC"

    def disable_phase(
        self, key_id: str, present: bool, enabled: bool
    ) -> tuple[str, str]:
        if not present:
            return "complete", ""
        if enabled:
            return "deactivate", ""
        since = self.disabled_at(key_id)
        if since is None or self.ctx.now() - since < self.disable_soak:
            due = (
                self._delete_due(since)
                if since
                else "a soak after the next run re-stamps it"
            )
            return (
                "wait",
                f"old key {key_id} is {self.disabled_word}; delete waits until {due}",
            )
        return "complete", ""

    def disable_then_delete(
        self,
        key_id: str,
        enabled: bool,
        disable: Callable[[], None],
        delete: Callable[[], None],
        rollback: str,
    ) -> list[str]:
        if enabled:
            disable()
            try:
                since, journal_error = self.record_disabled(key_id), None
            except Exception as error:
                since, journal_error = self.ctx.now(), error
            deferred = RevokeDeferred(
                f"{self.disable_verb} old key {key_id}; it is not deleted yet. If anything breaks, roll back with `{rollback}`. "
                f"Delete it with `uv run freshkey {self.credential.id} --revoke --execute` on or after {self._delete_due(since)}"
            )
            if journal_error is not None:
                deferred.add_note(
                    f"journaling {self.disabled_action} failed ({describe(journal_error)}); the next run re-stamps it"
                )
            raise deferred
        since = self.disabled_at(key_id) or self.record_disabled(key_id)
        if self.ctx.now() - since < self.disable_soak:
            raise RotationError(
                f"old key {key_id} {self.disabled_word} since {since:%Y-%m-%d %H:%M} UTC; delete on or after "
                f"{self._delete_due(since)} (roll back meanwhile with `{rollback}`)"
            )
        delete()
        return [
            f"deleted old key {key_id} ({self.disabled_word} since {since:%Y-%m-%d %H:%M} UTC)"
        ]
