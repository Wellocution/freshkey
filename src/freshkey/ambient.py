# SPDX-License-Identifier: FSL-1.1-ALv2
"""Runner mode and the ambient AWS login. Standard library only, so a tool that only reads the S3 journal needs no extras."""

import json
import os
import subprocess
import sys
import traceback

from .secret import RotationError, cli_error, shown

RUNNER_ENV = "FRESHKEY_HEADLESS"
AWS_CREDENTIAL_VARS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
)


def runner_mode() -> bool:
    return os.environ.get(RUNNER_ENV) == "1"


def progress(message: str) -> None:
    """A value-free progress line; the runner's journal stamps it, so a long stretch between journal records shows
    what ran in it."""
    print(message, file=sys.stderr, flush=True)


def describe(error: BaseException) -> str:
    """One value-free line; for another library's error it also prints the frames once, the only clue its line keeps."""
    if foreign(error):
        print_frames(error)
    return _line(error)


def _line(error: BaseException) -> str:
    notes = "".join(f"; {note}" for note in getattr(error, "__notes__", []))
    text = f"{type(error).__name__}: {error}" if isinstance(error, RotationError) else shown(error)
    return f"{text}{notes}"


def foreign(error: BaseException) -> bool:
    """The error or its cause comes from another library, whose message stays hidden, so only frames diagnose it."""
    return any(e is not None and not isinstance(e, RotationError) for e in (error, error.__cause__))


def print_frames(error: BaseException) -> None:
    """A traceback without the messages of other libraries' exceptions, which can quote a credential; once per error."""
    if getattr(error, "_frames_printed", False):
        return
    error._frames_printed = True
    chain, seen = [], set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        chain.append(error)
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    for link in reversed(chain):
        frames = "".join(traceback.format_list(traceback.extract_tb(link.__traceback__)))
        print(f"Traceback (most recent call last):\n{frames}{_line(link)}", file=sys.stderr)


def env_without_aws_keys() -> dict[str, str]:
    """Injected long-term AWS_* keys may be the key being rotated, so the operator's profile or the instance role
    answers instead. Keys with a session token are temporary role credentials (an assumed role, as GitHub Actions
    OIDC provides), never a rotated IAM user key, so they stay."""
    if os.environ.get("AWS_SESSION_TOKEN"):
        return dict(os.environ)
    return {k: v for k, v in os.environ.items() if k not in AWS_CREDENTIAL_VARS}


def aws(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["aws", *args, "--output", "json"],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env_without_aws_keys(),
        stdin=subprocess.DEVNULL,
    )


def aws_json(*args: str) -> dict:
    result = aws(*args)
    if result.returncode != 0:
        raise RotationError(
            f"aws {' '.join(args[:2])} failed: {cli_error(result.stderr)}"
        )
    return json.loads(result.stdout or "{}")
