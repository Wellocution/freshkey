# SPDX-License-Identifier: FSL-1.1-ALv2
"""The store-neutral values the core passes between stores, providers and the journal."""

from dataclasses import dataclass, field, replace
from datetime import datetime

from .secret import RotationError, Secret


@dataclass(frozen=True, order=True)
class Location:
    """One key in a store. `env` is the window's environment name, which each store maps to its own namespace;
    `store` names the store, and "" is the installation's only (default) store. Field order keeps the sort of
    unqualified locations as it was before `store` existed."""

    env: str
    path: str
    key: str
    store: str = ""

    @classmethod
    def parse(cls, text: str) -> "Location":
        """`env:/path:KEY`, or `store:env:/path:KEY` (the path always starts with "/", so the two never collide)."""
        parts = str(text).split(":", 2)
        if len(parts) == 3 and parts[1].startswith("/") and parts[2]:
            return cls(*parts)
        qualified = str(text).split(":", 3)
        if (
            len(qualified) == 4
            and qualified[0]
            and qualified[2].startswith("/")
            and qualified[3]
        ):
            store, env, path, key = qualified
            return cls(env, path, key, store)
        raise RotationError(f"location {text!r} is not env:/path:KEY")

    def with_key(self, key: str) -> "Location":
        return replace(self, key=key)

    @property
    def folder(self) -> "Location":
        """This location without its key, shared by every key in one folder of one store; prints as `[store:]env:/path`."""
        return replace(self, key="")

    def __str__(self) -> str:
        bare = f"{self.env}:{self.path}:{self.key}" if self.key else f"{self.env}:{self.path}"
        return f"{self.store}:{bare}" if self.store else bare


@dataclass(frozen=True)
class SecretRecord:
    location: Location
    secret_id: str
    version: int
    value: Secret


@dataclass(frozen=True)
class VersionRecord:
    """`created_at` is when the store wrote the version, where its version list says; None where it does not."""

    version_id: str
    version: int
    value: Secret
    created_at: datetime | None = None


@dataclass(frozen=True)
class FolderDescription:
    versions: list[tuple[str, int]]
    imports: list[tuple[str, str]]
    created: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FolderListing:
    """`description` is the folder's description when the same read returned it, so a render need not read it again."""

    secrets: dict[Location, Secret]
    imports: list[tuple[str, str]]
    description: FolderDescription | None = None


class FolderMissing(RotationError):
    pass


class Unversioned(RotationError):
    """The store keeps no past values: it has no version to read."""
