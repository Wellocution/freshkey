# SPDX-License-Identifier: FSL-1.1-ALv2
import hashlib
import sys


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
