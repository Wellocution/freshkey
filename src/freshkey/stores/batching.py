# SPDX-License-Identifier: FSL-1.1-ALv2
"""What the network stores share: one write per native secret, planned with the fingerprints of its own keys, and
refused when one of those keys changed before it landed, as the core's "changed by hand since" rules expect. A write
whose precondition fails because another client wrote the same native secret re-reads and tries once more
(`CONFLICT_ATTEMPTS`), keeping that client's other keys."""

from collections.abc import Callable
from dataclasses import dataclass, field

from ..model import Location
from ..secret import RotationError, Secret

CONFLICT_ATTEMPTS = 2


@dataclass(frozen=True)
class NativeWrite:
    env: str
    locations: tuple[Location, ...]
    native: str
    planned: dict[str, str] = field(repr=False)
    values: dict[Location, Secret] = field(repr=False)

    def __repr__(self) -> str:
        return f"NativeWrite({self.env}:{self.native} keys={[loc.key for loc in self.locations]})"

    __str__ = __repr__


def planned_writes(
    groups: list[dict[Location, Secret]],
    native_of: Callable[[Location], str],
    current: Callable[[Location], Secret],
) -> list[NativeWrite]:
    """One write per native secret holding every group's values for it, each key's current fingerprint recorded."""
    merged: dict[Location, Secret] = {}
    for values in groups:
        for location, value in values.items():
            if location in merged:
                raise RotationError(f"{location} is written by two batched steps")
            merged[location] = value
    by_native: dict[tuple[str, str], dict[Location, Secret]] = {}
    for location, value in merged.items():
        by_native.setdefault((location.env, native_of(location)), {})[location] = value
    return [
        NativeWrite(
            env,
            tuple(sorted(values)),
            native,
            {location.key: current(location).fp for location in values},
            values,
        )
        for (env, native), values in sorted(by_native.items())
    ]


def require_unchanged(batch: NativeWrite, current: dict[str, Secret]) -> None:
    changed = sorted(
        key for key, fp in batch.planned.items() if current[key].fp != fp
    )
    if changed:
        raise RotationError(
            f"{batch.env}:{batch.native}: {changed} changed since this write was planned; nothing written"
        )


def text_field(fields: dict, key: str, where: str) -> Secret:
    """A key of a native secret holding several, which must already exist as a string: a write never adds a key."""
    if key not in fields:
        raise RotationError(f"{where} has no key {key}")
    value = fields[key]
    if not isinstance(value, str):
        raise RotationError(f"{where} holds a non-string value at {key}")
    return Secret(value)
