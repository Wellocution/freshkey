# SPDX-License-Identifier: FSL-1.1-ALv2
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum

from .model import SecretRecord, VersionRecord
from .secret import RotationError


class Usage(Enum):
    IN_USE = "in_use"
    UNUSED = "unused"
    UNKNOWN = "unknown"
    FAILED = "failed"


@dataclass(frozen=True)
class UsageReading:
    signal: Usage
    since: datetime
    evidence: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reason: str
    # Refused only because consumers have not picked up yet, a signal read failed transiently or the soak is not over.
    waiting: bool = False
    # Refused only because a dev or staging consumer still holds the value a prod step would remove.
    foreign: bool = False
    # Refused only because a next-run consumer has not run yet: nothing is wrong, and no wait in this pass brings it.
    next_run: bool = False
    # Refused because the old value was used after the soak: a reader still on it, or a copy someone else holds.
    held_by_use: bool = False


NON_STANDARD_READER = (
    "old credential used during the soak, every deployed consumer has cut over and the soak covered the signal-less "
    "ones (laptops, people, per-run jobs): any reader still on it is a non-standard reader, outside the secret "
    "store's standard retrieval or a listed restart consumer that never restarted, and revoking breaks it by design"
)


def combine(readings: list[tuple[str, Usage]]) -> Usage:
    signals = [signal for _, signal in readings]
    if Usage.IN_USE in signals:
        return Usage.IN_USE
    if Usage.FAILED in signals:
        return Usage.FAILED
    if signals and all(signal is Usage.UNUSED for signal in signals):
        return Usage.UNUSED
    return Usage.UNKNOWN


def usage_gate(
    reading: UsageReading,
    propagated_at: datetime,
    now: datetime,
    soak: timedelta,
    consumers_complete: bool,
    live_copies: list[str],
    consumers_cut_over: bool = False,
) -> GateDecision:
    elapsed = now - propagated_at
    if elapsed < soak:
        return GateDecision(
            False, f"soak not over: {elapsed} of {soak} since propagate"
        )
    if reading.since > now - soak:
        return GateDecision(
            False,
            f"usage signal covers only since {reading.since.isoformat()}, not the whole {soak} window",
        )
    if reading.signal is Usage.IN_USE:
        if consumers_complete and consumers_cut_over and not live_copies:
            return GateDecision(True, NON_STANDARD_READER)
        return GateDecision(
            False, "old credential is still in use; a consumer was missed", held_by_use=True
        )
    if reading.signal is Usage.FAILED:
        return GateDecision(
            False, "a usage source failed, so disuse is not established"
        )
    if reading.signal is Usage.UNUSED:
        return GateDecision(True, f"unused for the whole {soak} window")
    if not consumers_complete:
        return GateDecision(
            False, "usage signal unknown and the registry consumer list is incomplete"
        )
    if live_copies:
        return GateDecision(
            False,
            "usage signal unknown and copies outside the secret store may still authenticate with the old value: "
            + "; ".join(live_copies),
        )
    return GateDecision(
        True,
        f"usage signal unknown; fixed {soak} soak is over and the consumer list is complete",
    )


@dataclass(frozen=True)
class PriorVersion:
    """fp is None for a rotation done before freshkey, imported by version number, whose value is read only at revoke time."""

    location: str
    secret_id: str
    version: int
    version_id: str
    fp: str | None

    @classmethod
    def from_record(cls, record: SecretRecord, version_id: str) -> "PriorVersion":
        return cls(
            str(record.location),
            record.secret_id,
            record.version,
            version_id,
            record.value.fp,
        )


def _same_secret(prior: PriorVersion, current: SecretRecord) -> None:
    if current.secret_id != prior.secret_id:
        raise RotationError(
            f"{prior.location}: secret id changed since propagate (deleted and recreated?)"
        )


def fingerprint_pin(prior: PriorVersion, current: SecretRecord) -> None:
    """An unversioned store's pin: the same secret, and refused while it serves the recorded old value again."""
    _same_secret(prior, current)
    if current.value.fp == prior.fp:
        raise RotationError(
            f"{prior.location}: the store currently serves the old value again (rollback or re-flip); not revoking"
        )


def select_prior_version(
    prior: PriorVersion, versions: list[VersionRecord], current: SecretRecord
) -> VersionRecord:
    """Pick exactly the version recorded at propagate time, and refuse if the store serves that value again."""
    _same_secret(prior, current)
    matches = [
        v
        for v in versions
        if v.version == prior.version
        and (
            not v.version_id or not prior.version_id or v.version_id == prior.version_id
        )
    ]
    if len(matches) != 1:
        raise RotationError(
            f"{prior.location}: recorded prior version {prior.version} ({prior.version_id[:8]}) not found exactly once"
        )
    [chosen] = matches
    if prior.fp is not None and chosen.value.fp != prior.fp:
        raise RotationError(
            f"{prior.location}: version {prior.version} no longer holds the recorded fingerprint"
        )
    if current.value.fp == chosen.value.fp:
        raise RotationError(
            f"{prior.location}: the store currently serves the old value again (rollback or re-flip); not revoking"
        )
    return chosen
