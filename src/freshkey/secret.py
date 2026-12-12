# SPDX-License-Identifier: FSL-1.1-ALv2
import hashlib
import ipaddress
import re
import sys
from urllib.parse import urlsplit


class RotationError(Exception):
    pass


# Fixed phrases another library's message may contain; `shown` names the ones it finds, never copying that message.
KNOWN_FAILURES = (
    "password authentication failed",
    "Connection refused",
    "Connection reset",
    "Connection aborted",
    "timed out",
    "timeout expired",
    "too many connections",
    "could not translate host name",
    "certificate verify failed",
    "wrong version number",
)


def shown(error: BaseException) -> str:
    """Only freshkey's own messages are value-free; another library's text can quote a credential (a header, a URI),
    so it shows as its type plus a status or known phrase, which `cutover.transient_failure` can still match."""
    if isinstance(error, RotationError):
        return str(error)
    # Looked up, not imported: registry tools load freshkey without httpx, and its errors exist only once it is loaded.
    httpx = sys.modules.get("httpx")
    if httpx and isinstance(error, httpx.TimeoutException):
        found = ["timed out"]
    elif httpx and isinstance(error, httpx.HTTPStatusError):
        found = [str(error.response.status_code)]
    else:
        found = [phrase for phrase in KNOWN_FAILURES if phrase in str(error)]
    return ": ".join([type(error).__name__, *found])


ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
BOX_DRAWING = re.compile("[\u2500-\u257f]")
CLI_ERROR_CHARS = 300
_ASSIGNMENT = re.compile(r"=\S+")
_PREFIXED_TOKEN = re.compile(r"(?:ak|as|wk)-[A-Za-z0-9_-]+")
_LONG_RUN = re.compile(r"[A-Za-z0-9+/_.~-]{20,}=*")
_HEX_RUN = re.compile(r"[0-9A-Fa-f]{16,}|[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
# Random key material has digits, mixed case or long unbroken segments; resource names and error codes do not.
_READABLE_RUN = re.compile(r"[a-z0-9]{1,15}(?:[-./][a-z0-9]{1,15})*|(?:[A-Z][a-z]+)+")


def _redact_run(match: re.Match) -> str:
    return match[0] if _READABLE_RUN.fullmatch(match[0]) else "[redacted]"


def cli_error(stderr: str | None, values=()) -> str:
    """The tail of a failed CLI's stderr that is safe to carry into an error, the journal and alerts: escape codes and
    box drawing removed, each of `values` redacted even where the CLI wrapped it across lines, then any assignment,
    Modal-prefixed token, long random run, hex run or UUID redacted."""
    text = BOX_DRAWING.sub(" ", ANSI_ESCAPE.sub("", stderr or ""))
    for value in sorted({value for value in values if value}, key=len, reverse=True):
        text = re.sub(r"\s*".join(map(re.escape, value)), "[redacted]", text)
    text = " ".join(text.split())
    text = _ASSIGNMENT.sub("=[redacted]", text)
    text = _PREFIXED_TOKEN.sub("[redacted]", text)
    text = _LONG_RUN.sub(_redact_run, text)
    text = _HEX_RUN.sub("[redacted]", text)
    return text[-CLI_ERROR_CHARS:]


def require_https(url: str, what: str) -> None:
    """A configured URL that a credential or event travels to: https, or plain http only to a loopback address."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not host or not (parts.scheme == "https" or (parts.scheme == "http" and loopback)):
        raise RotationError(f"{what} must be an https URL (plain http only to a loopback address)")


class RegistryInvalid(RotationError):
    """A registry the loader cannot read into its model; `problems` lists every reason."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class BudgetStop(RotationError):
    """The window reached its stop; `running` when a dispatched redeploy was still running."""

    running = False


class RevokeDeferred(RotationError):
    """A revoke that took a reversible first step and must finish in a later run; the rotation stays awaiting revoke."""


# In the reason of a step a stop or the kill switch kept from starting: nothing was read or written for it.
STOPPED_FIRST = "the window stopped first"


class RevokeHalted(RotationError):
    """A revoke a stop or the kill switch prevented right before the provider call; nothing was revoked."""


class WrittenError(RotationError):
    """A step that failed once the store already served new values; `written` names those locations."""

    def __init__(self, cause: BaseException, written: list):
        super().__init__(shown(cause))
        self.written = written
        for note in getattr(cause, "__notes__", []):
            self.add_note(note)


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:8]


class Secret:
    """A credential value that prints as its fingerprint, so a stray print or log line cannot leak it."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        if not isinstance(value, str):
            raise TypeError("Secret holds a str")
        self._value = value

    def reveal(self) -> str:
        return self._value

    @property
    def fp(self) -> str:
        return fingerprint(self._value)

    def __repr__(self) -> str:
        return f"<secret fp={self.fp}>"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return repr(self)

class BrokenImage(RotationError):
    """A deploy failed on its image after another image went live with the credential."""

    def __init__(self, deploy_id: str, status: str):
        super().__init__(
            f"deploy {deploy_id} ended {status} on a new image after a deploy of another image went live with the"
            " credential: the image is broken, not the credential"
        )
