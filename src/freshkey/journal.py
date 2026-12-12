# SPDX-License-Identifier: FSL-1.1-ALv2
"""Where executed state changes are journaled: a JSONL file, or S3 segments appended with conditional writes."""

import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from . import grant_checks
from .ambient import aws, runner_mode
from .permissions import Grant, Permissions
from .secret import RotationError, cli_error

S3_SCHEME = "s3://"
S3_WRITE_ATTEMPTS = 5
S3_CONFLICTS = ("PreconditionFailed", "ConditionalRequestConflict")
# Segment 0, the object from before segments, downloads once per machine and can take minutes on a slow link, far past
# `aws`'s 60 s default.
S3_TRANSFER_TIMEOUT_S = 1800
SEGMENT_BYTES = 1_000_000
# Not JSON, so an engine from before segments fails its read of a sealed segment 0 instead of acting on part of the journal.
SEAL = "SEALED: later records are in the numbered segments beside this object\n"
# Concurrent pickups read and append from worker threads; the S3 journal is a read-modify-write.
LOCK = threading.RLock()
# Bounded because operators also append to a shared journal; theirs show up at the next listing.
JOURNAL_REUSE_S = 30
_listed: dict[str, tuple[float, tuple[tuple[str, str], ...], list[dict]]] = {}
_segments: dict[str, tuple[str, list[dict]]] = {}
_files: dict[Path, tuple[tuple[int, int, int] | None, list[dict]]] = {}


def parse(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _stat(path: Path) -> tuple[int, int, int] | None:
    try:
        found = path.stat()
    except FileNotFoundError:
        return None
    return found.st_ino, found.st_size, found.st_mtime_ns


def read_records(path: Path) -> list[dict]:
    """The file's records, parsed again only once its inode, size or mtime moves. Shared: never mutate it."""
    with LOCK:
        stamp = _stat(path)
        kept = _files.get(path)
        if kept is None or kept[0] != stamp:
            kept = _files[path] = (stamp, parse(path.read_text()) if stamp else [])
        return kept[1]


def write_record(path: Path, record: dict) -> None:
    """Appends the record, extending the kept parse of `path` with it when only this line grew the file."""
    line = json.dumps(record, sort_keys=True) + "\n"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    before = _stat(path)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())
    kept = _files.get(path)
    after = _stat(path)
    if (
        kept is None
        or kept[0] != before
        or after is None
        or after[1] != (before[1] if before else 0) + len(line.encode())
    ):
        return
    _files[path] = (after, [*kept[1], json.loads(line)])


@dataclass
class FileJournal:
    path: Path

    def __str__(self) -> str:
        return str(self.path)

    def read(self) -> list[dict]:
        return read_records(self.path)

    def append(self, record: dict) -> None:
        write_record(self.path, record)


@dataclass(frozen=True)
class Segment:
    key: str
    etag: str


@dataclass
class S3Journal:
    """Segment 0 is the object at `uri`; later segments are `<key>.000001` onward. A write appends to the last segment
    and starts the next one past SEGMENT_BYTES, so it moves at most one segment; a read downloads only the segments
    whose ETag `cache` (a local directory) does not hold. Only the runner moves past segment 0, sealing it first with
    SEAL, so an engine from before segments stops at its next read."""

    uri: str
    region: str
    cache: Path

    def __str__(self) -> str:
        return self.uri

    def bucket_and_key(self) -> tuple[str, str]:
        bucket, _, key = self.uri.removeprefix(S3_SCHEME).partition("/")
        if not bucket or not key:
            raise RotationError(f"ROTATION_JOURNAL {self.uri} is not s3://bucket/key")
        return bucket, key

    def permissions(self) -> Permissions:
        """One wildcard covers segment 0 and every numbered segment; ListBucket lists the segments."""
        bucket, key = self.bucket_and_key()
        return Permissions(
            grants={
                Grant("aws", "s3:GetObject", f"arn:aws:s3:::{bucket}/{key}*"),
                Grant("aws", "s3:PutObject", f"arn:aws:s3:::{bucket}/{key}*"),
                Grant("aws", "s3:ListBucket", f"arn:aws:s3:::{bucket}"),
            }
        )

    def doctor(self) -> grant_checks.Checked:
        return grant_checks.aws(*grant_checks.cli_identity(), self.permissions().grants)

    def segments(self) -> list[Segment]:
        bucket, key = self.bucket_and_key()
        result = aws(
            "s3api", "list-objects-v2", "--bucket", bucket, "--prefix", key, "--region", self.region, "--output", "json"
        )
        if result.returncode != 0:
            raise RotationError(f"journal listing of {self.uri} failed: {cli_error(result.stderr)}")
        named = re.compile(re.escape(key) + r"(\.\d{6})?")
        listed = json.loads(result.stdout or "{}").get("Contents") or []
        return sorted(
            (Segment(item["Key"], item["ETag"]) for item in listed if named.fullmatch(item["Key"])),
            key=lambda segment: segment.key,
        )

    def _cached(self, key: str) -> Path:
        return self.cache / key.replace("/", "%2F")

    def _store(self, key: str, etag: str, text: str) -> None:
        """Keeps the segment's text under its ETag, replacing an older one by rename so a reader never sees half."""
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=self.cache, delete=False) as f:
            f.write(etag + "\n" + text)
        os.replace(f.name, self._cached(key))

    def text(self, segment: Segment) -> tuple[Segment, str]:
        """The segment's text, from the cache when it holds this ETag, and the segment as downloaded."""
        try:
            etag, _, text = self._cached(segment.key).read_text().partition("\n")
        except FileNotFoundError:
            etag = text = ""
        if etag == segment.etag:
            return segment, text
        bucket, _ = self.bucket_and_key()
        with tempfile.TemporaryDirectory() as workdir:
            body = Path(workdir) / "segment"
            result = aws(
                "s3api",
                "get-object",
                "--bucket",
                bucket,
                "--key",
                segment.key,
                "--region",
                self.region,
                str(body),
                timeout=S3_TRANSFER_TIMEOUT_S,
            )
            if result.returncode != 0:
                raise RotationError(f"journal read of {segment.key} in {self.uri} failed: {cli_error(result.stderr)}")
            downloaded, text = Segment(segment.key, json.loads(result.stdout)["ETag"]), body.read_text()
        self._store(downloaded.key, downloaded.etag, text)
        return downloaded, text

    def records(self, segment: Segment) -> tuple[Segment, list[dict]]:
        """The segment's records, parsed once per ETag. Shared: never mutate them."""
        name = f"{self.uri}#{segment.key}"
        kept = _segments.get(name)
        if kept and kept[0] == segment.etag:
            return segment, kept[1]
        segment, text = self.text(segment)
        records = parse(text.replace(SEAL, ""))
        _segments[name] = (segment.etag, records)
        return segment, records

    def read(self) -> list[dict]:
        """Every segment's records in segment order; the same list while no segment changed. Shared: never mutate it."""
        with LOCK:
            kept = _listed.get(self.uri)
            if kept and monotonic() - kept[0] < JOURNAL_REUSE_S:
                return kept[2]
            started = monotonic()
            parts = [self.records(segment) for segment in self.segments()]
            signature = tuple((segment.key, segment.etag) for segment, _ in parts)
            records = kept[2] if kept and kept[1] == signature else [r for _, part in parts for r in part]
            _listed[self.uri] = (started, signature, records)
            return records

    def _put(self, key: str, body: str, etag: str | None) -> bool:
        """Writes `body` only if the object still has `etag` (or is absent, for None); False when another writer
        got there first."""
        bucket, _ = self.bucket_and_key()
        condition = ["--if-match", etag] if etag else ["--if-none-match", "*"]
        with tempfile.TemporaryDirectory() as workdir:
            path = Path(workdir) / "segment"
            path.write_text(body)
            result = aws(
                "s3api",
                "put-object",
                "--bucket",
                bucket,
                "--key",
                key,
                "--region",
                self.region,
                "--body",
                str(path),
                *condition,
                timeout=S3_TRANSFER_TIMEOUT_S,
            )
        if result.returncode == 0:
            self._store(key, json.loads(result.stdout)["ETag"], body)
            return True
        if any(code in result.stderr for code in S3_CONFLICTS):
            return False
        raise RotationError(f"journal write to {key} in {self.uri} failed: {cli_error(result.stderr)}")

    def _write(self, line: str) -> bool:
        _, key = self.bucket_and_key()
        segments = self.segments()
        if not segments:
            return self._put(segment_key(key, 1), line, None)
        last, text = self.text(segments[-1])
        legacy = last.key == key
        if legacy and SEAL in text:
            return self._put(segment_key(key, 1), line, None)
        if len(text.encode()) < SEGMENT_BYTES or (legacy and not runner_mode()):
            return self._put(last.key, text + line, last.etag)
        if legacy:
            self._put(key, text + SEAL, last.etag)
            return False
        return self._put(segment_key(key, int(last.key.rsplit(".", 1)[1]) + 1), line, None)

    def append(self, record: dict) -> None:
        line = json.dumps(record, sort_keys=True) + "\n"
        with LOCK:
            try:
                for _ in range(S3_WRITE_ATTEMPTS):
                    if self._write(line):
                        return
            finally:
                _listed.pop(self.uri, None)
        raise RotationError(f"journal write to {self.uri} kept conflicting after {S3_WRITE_ATTEMPTS} attempts")


def segment_key(key: str, number: int) -> str:
    return f"{key}.{number:06d}"


def file_journal(target: str, config: dict) -> FileJournal:
    return FileJournal(Path(target))


def s3_journal(target: str, config: dict) -> S3Journal:
    if not config.get("region"):
        raise RotationError(f"journal {target} needs journal.region in the installation config")
    state_dir = os.environ.get("ROTATION_STATE_DIR") or config["state_dir"]
    return S3Journal(target, config["region"], Path(state_dir).expanduser() / "journal-segments")
