# SPDX-License-Identifier: FSL-1.1-ALv2
"""Bounded retries of idempotent reads (HTTP GET, CLI describe and list) on transient failures: HTTP 5xx, 429 and
dropped or timed-out connections. A write, dispatch or delete is never retried, since a failed one may have applied,
unless a precondition makes repeating it harmless (a Cloud Storage upload with `ifGenerationMatch`)."""

import math
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from email.utils import parsedate_to_datetime
from time import monotonic, sleep
from typing import TypeVar

import httpx

T = TypeVar("T")

ATTEMPTS = 4
BACKOFF_S = 5
# No backoff wait starts that would end past this. HTTP reads (30 s timeout) end within about 95 s; a CLI read's own
# timeout is unchanged and not retried, since repeating a multi-minute hang would only push past the stop margin.
BUDGET_S = 60
READ_METHODS = frozenset({"GET", "HEAD"})
TRANSIENT_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
)
READ_COMMANDS = (
    ("gcloud", "run", "services", "describe"),
    ("gcloud", "run", "revisions", "describe"),
    ("gcloud", "run", "revisions", "list"),
    ("gcloud", "secrets", "versions", "list"),
    ("gcloud", "secrets", "versions", "describe"),
    ("gcloud", "secrets", "versions", "access"),
    ("modal", "app", "history"),
    ("modal", "container", "list"),
    ("gh", "run", "list"),
)
# gcloud prints the HTTP status, Modal the gRPC status, gh the HTTP status line.
TRANSIENT_STDERR = re.compile(
    r"\b(?:429|5\d\d)\b|UNAVAILABLE|DEADLINE_EXCEEDED|RESOURCE_EXHAUSTED|Service Unavailable|Too Many Requests"
    r"|Internal Server Error|Bad Gateway|Gateway Timeout|Connection (?:reset|aborted|refused)|timed out",
)


def _retry(
    call: Callable[[], T],
    delay_for: Callable[[T, float], float | None],
    errors: tuple[type[BaseException], ...] = (),
    backoff_s: float = BACKOFF_S,
) -> T:
    started = monotonic()
    for attempt in range(ATTEMPTS):
        backoff = backoff_s * 2**attempt
        try:
            result = call()
        except errors:
            delay = backoff
            if attempt == ATTEMPTS - 1 or monotonic() - started + delay > BUDGET_S:
                raise
        else:
            delay = delay_for(result, backoff)
            if (
                delay is None
                or attempt == ATTEMPTS - 1
                or monotonic() - started + delay > BUDGET_S
            ):
                return result
        sleep(delay)
    raise AssertionError("unreachable")


def retry_after(header: str | None, fallback: float) -> float:
    """Seconds a `Retry-After` header (seconds or an HTTP date) asks for, or `fallback` without a usable one."""
    if header:
        try:
            seconds = float(header)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(header).timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                return fallback
        if math.isfinite(seconds):
            return max(0, seconds)
    return fallback


def request(
    method: str,
    send: Callable[[], httpx.Response],
    *,
    paced: bool = False,
    idempotent: bool = False,
    backoff_s: float = BACKOFF_S,
) -> httpx.Response:
    """`send()` once, or for a GET, HEAD or `idempotent` write until it is not transient or the budget is spent; returns
    the last response. `paced` callers retry their own 429s, so only 5xx and connection failures are retried here."""
    if method.upper() not in READ_METHODS and not idempotent:
        return send()

    def delay(response: httpx.Response, backoff: float) -> float | None:
        if response.status_code == 429 and not paced:
            return retry_after(response.headers.get("Retry-After"), backoff)
        return backoff if response.status_code >= 500 else None

    return _retry(send, delay, TRANSIENT_ERRORS, backoff_s)


def read_command(args: Sequence[str]) -> bool:
    return any(tuple(args[: len(prefix)]) == prefix for prefix in READ_COMMANDS)


def run(
    args: Sequence[str], run_once: Callable[[], subprocess.CompletedProcess]
) -> subprocess.CompletedProcess:
    """`run_once()` once, or for a READ_COMMANDS read until it succeeds or fails non-transiently; returns the last result."""
    if not read_command(args):
        return run_once()
    return _retry(
        run_once,
        lambda result, backoff: backoff
        if result.returncode and TRANSIENT_STDERR.search(result.stderr or "")
        else None,
    )
