# SPDX-License-Identifier: FSL-1.1-ALv2
"""Deploy-state reads shared by the credentials of one retirement round, by a dual-key wave's checks and the gates
that follow them, and by the checks of one cutover read.

Inside `round_()`, a read keyed by its exact command (`modal app history X`, `gcloud run services describe X`, a
GitHub run) is fetched once and reused for up to SHARED_READ_TTL_S, by every thread. A round opened while another is
open joins it, from any thread, and the round ends when its last holder leaves. Outside a round every read is live. A
pickup deploy, a dual-key write and a polled cutover re-read call `invalidate()`, so no read taken before (or during)
one is served after it, and a read passed `fetched_after` returns only a fetch begun after that moment (a deploy made
outside this process). A failed read is never kept. Reads only: deploys and the reads a deploy checks its own work with
stay live."""

import copy
import threading
from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from time import monotonic, sleep
from typing import TypeVar

T = TypeVar("T")

# DESCRIBE_REUSE_S's horizon: no older than a describe the reach map already reuses.
SHARED_READ_TTL_S = 60


class _Round:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.generation = 0
        self.kept: dict[Hashable, tuple[int, float, datetime, object]] = {}
        self.fetching: dict[Hashable, threading.Lock] = {}


_active: _Round | None = None
_holders = 0
_holders_lock = threading.Lock()


@contextmanager
def round_() -> Iterator[None]:
    global _active, _holders
    with _holders_lock:
        if _active is None:
            _active = _Round()
        _holders += 1
    try:
        yield
    finally:
        with _holders_lock:
            _holders -= 1
            if not _holders:
                _active = None


def invalidate() -> None:
    current = _active
    if current is not None:
        with current.lock:
            current.generation += 1
            current.kept.clear()


def _begin_after(moment: datetime | None) -> None:
    # Waits under a second, and only when the deploy it must postdate is that recent.
    while moment is not None and (now := datetime.now(timezone.utc)) <= moment:
        sleep((moment - now).total_seconds() + 0.001)


def read(
    key: Hashable, fetch: Callable[[], T], *, fetched_after: datetime | None = None
) -> T:
    current = _active
    if current is None:
        _begin_after(fetched_after)
        return fetch()

    def fresh() -> tuple[bool, object]:
        with current.lock:
            kept = current.kept.get(key)
            if (
                kept
                and kept[0] == current.generation
                and monotonic() - kept[1] < SHARED_READ_TTL_S
                and (fetched_after is None or kept[2] > fetched_after)
            ):
                return True, kept[3]
            return False, current.fetching.setdefault(key, threading.Lock())

    hit, value = fresh()
    if hit:
        return copy.deepcopy(value)
    # One fetch per key at a time: a second thread waits for the first and takes its result.
    with value:
        hit, again = fresh()
        if hit:
            return copy.deepcopy(again)
        with current.lock:
            generation = current.generation
        _begin_after(fetched_after)
        started, wall = monotonic(), datetime.now(timezone.utc)
        result = fetch()
        with current.lock:
            # Kept under the generation it started in, so a deploy since then leaves it unread.
            current.kept[key] = (generation, started, wall, copy.deepcopy(result))
        return result
