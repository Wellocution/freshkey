# SPDX-License-Identifier: FSL-1.1-ALv2
"""Plain `.env` files as a secret store, for one operator's machine or a small deployment.

`env:/a/b:KEY` is the line `KEY=...` in `<root>/<dir>/a/b.env`, where `dir` is the environment's directory (`/` alone
is `<root>/<dir>/.env`). A line is `KEY=value`, optionally after `export `; blank lines, comments and every other line
are kept as they are. A value is written bare when it holds only `[A-Za-z0-9_./:@%+=,~-]`, in single quotes when it
holds no single quote or newline, and otherwise in double quotes with `\\`, `\"`, `\n`, `\\$` and `` \\` `` escaped, so a
shell that sources the file expands nothing; all read back.

The store keeps no versions, references or topology. It refuses a `.env` that is a symlink, whose target a rename would
leave behind. A write rewrites one file: it refuses when the file changed since the store planned the write, writes a
temporary file beside it with the old file's mode, syncs it and renames it over the old one. Nothing locks the file
between that check and the rename, so one writer at a time is assumed.
"""

import hashlib
import os
import re
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path

from ..model import Location, SecretRecord, Unversioned, VersionRecord
from ..secret import RotationError, Secret
from ..store import NoTopology
from . import ENV_FILES, refuse_overlapping_lanes

LINE = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)=(.*?)(\r?\n)?$", re.S)
BARE = re.compile(r"^[A-Za-z0-9_./:@%+=,~-]*$")
ESCAPES = {"\\": "\\", '"': '"', "n": "\n", "$": "$", "`": "`"}


def _decoded(raw: str, where: str) -> str:
    if raw.startswith("'"):
        if len(raw) < 2 or not raw.endswith("'") or "'" in raw[1:-1]:
            raise RotationError(f"{where}: unterminated single quote")
        return raw[1:-1]
    if not raw.startswith('"'):
        return raw
    out, index = [], 1
    while index < len(raw):
        char = raw[index]
        if char == '"':
            if index != len(raw) - 1:
                raise RotationError(f"{where}: text after the closing double quote")
            return "".join(out)
        if char == "\\" and index + 1 < len(raw) and raw[index + 1] in ESCAPES:
            out.append(ESCAPES[raw[index + 1]])
            index += 2
            continue
        out.append(char)
        index += 1
    raise RotationError(f"{where}: unterminated double quote")


def _encoded(value: str) -> str:
    if BARE.match(value):
        return value
    if "'" not in value and "\n" not in value:
        return f"'{value}'"
    escaped = "".join("\\n" if char == "\n" else f"\\{char}" if char in '\\"$`' else char for char in value)
    return f'"{escaped}"'


def _lines(text: str) -> list[str]:
    """Split on newlines alone, keeping them: `str.splitlines` also splits on characters a value may hold."""
    return [line for line in re.split(r"(?<=\n)", text) if line]


def _variables(text: str, path: Path) -> dict[str, tuple[int, str]]:
    """Each variable's line number and decoded value; a key set twice is refused."""
    found: dict[str, tuple[int, str]] = {}
    for number, line in enumerate(_lines(text)):
        match = LINE.match(line)
        if not match:
            continue
        key = match.group(2)
        if key in found:
            raise RotationError(f"{path}: {key} is set on more than one line")
        found[key] = (number, _decoded(match.group(3), f"{path} line {number + 1}"))
    return found


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class FileWrite:
    env: str
    locations: tuple[Location, ...]
    path: Path
    sha: str
    values: dict[Location, Secret] = field(repr=False)

    def __repr__(self) -> str:
        return f"FileWrite({self.path} keys={[loc.key for loc in self.locations]})"


class EnvFileStore(NoTopology):
    capabilities = ENV_FILES.capabilities

    def __init__(self, root: Path, directories: dict[str, str]):
        refuse_overlapping_lanes("env-files", {env: (None, Path(directory).parts) for env, directory in directories.items()})
        self._root = Path(root)
        self._directories = dict(directories)

    def _path(self, location: Location) -> Path:
        directory = self._directories.get(location.env)
        if directory is None:
            raise RotationError(f"{location}: no directory for environment {location.env}")
        parts = [part for part in location.path.split("/") if part]
        if any(part in (".", "..") for part in parts):
            raise RotationError(f"{location}: path may not contain . or ..")
        if not parts:
            return self._root / directory / ".env"
        return self._root.joinpath(directory, *parts[:-1], f"{parts[-1]}.env")

    @staticmethod
    def _read(path: Path) -> bytes:
        if path.is_symlink():
            raise RotationError(f"{path} is a symlink; point the store at the file itself")
        try:
            return path.read_bytes()
        except FileNotFoundError:
            raise RotationError(f"{path} does not exist") from None

    def get_secret(self, location: Location) -> SecretRecord:
        path = self._path(location)
        found = _variables(self._read(path).decode(), path).get(location.key)
        if found is None:
            raise RotationError(f"{location}: not in {path}")
        return SecretRecord(location, str(path), 0, Secret(found[1]))

    def get_version(self, location: Location, version: int) -> VersionRecord:
        raise Unversioned(f"{location}: env files keep no versions")

    def list_versions(self, secret_id: str) -> list[VersionRecord]:
        raise Unversioned(f"{secret_id}: env files keep no versions")

    def write_batches(self, groups: list[dict[Location, Secret]]) -> list[FileWrite]:
        """One write per file, holding every group's values for it."""
        merged: dict[Location, Secret] = {}
        for values in groups:
            for location, value in values.items():
                if location in merged:
                    raise RotationError(f"{location} is written by two batched steps")
                merged[location] = value
        by_path: dict[Path, dict[Location, Secret]] = {}
        for location, value in merged.items():
            by_path.setdefault(self._path(location), {})[location] = value
        return [
            FileWrite(
                next(iter(values)).env,
                tuple(sorted(values)),
                path,
                _sha(self._read(path)),
                values,
            )
            for path, values in sorted(by_path.items())
        ]

    def write(self, batch: FileWrite) -> None:
        data = self._read(batch.path)
        if _sha(data) != batch.sha:
            raise RotationError(
                f"{batch.path} changed since this write was planned; nothing written"
            )
        text = data.decode()
        lines = _lines(text)
        found = _variables(text, batch.path)
        for location, value in batch.values.items():
            if location.key not in found:
                raise RotationError(f"{location}: not in {batch.path}; a write never adds a key")
            number = found[location.key][0]
            match = LINE.match(lines[number])
            lines[number] = (
                f"{match.group(1)}{location.key}={_encoded(value.reveal())}{match.group(4) or ''}"
            )
        self._replace(batch.path, "".join(lines).encode())

    @staticmethod
    def _replace(path: Path, data: bytes) -> None:
        mode = stat.S_IMODE(os.lstat(path).st_mode)
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as file:
                os.fchmod(file.fileno(), mode)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def reference_target(self, location: Location, value: Secret) -> Location | None:
        return None

    def references_in(self, location: Location, value: Secret) -> list[Location]:
        return []


def from_settings(config: dict, base: Path) -> EnvFileStore:
    return EnvFileStore(base / config["root"], {env: entry["dir"] for env, entry in config["environments"].items()})
