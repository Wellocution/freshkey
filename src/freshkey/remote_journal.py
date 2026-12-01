# SPDX-License-Identifier: FSL-1.1-ALv2
"""Journals another machine can recover from (`freshkey.journals`, named by URL scheme): one Cloud Storage object
appended with `ifGenerationMatch` (`gs://bucket/object`, `freshkey[gcp]`), and a Postgres table that only ever takes
inserts (`postgres://host/db`, `freshkey[postgres]`). The Postgres journal needs the table `SCHEMA` creates, made
once by its owner: the rotator's role needs only `GRANT SELECT, INSERT ON freshkey_journal`, since an identity column,
unlike `bigserial`, takes its next value without a privilege on its sequence.
"""

import contextlib
import json
from dataclasses import dataclass
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from . import gcs, grant_checks
from .journal import JOURNAL_REUSE_S, LOCK, parse
from .permissions import Grant, Permissions
from .secret import RotationError

GCS_WRITE_ATTEMPTS = 5
TABLE = "freshkey_journal"
SCHEMA = f"""CREATE TABLE {TABLE} (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id text NOT NULL UNIQUE,
    record jsonb NOT NULL,
    written_at timestamptz NOT NULL DEFAULT now()
)"""
_gcs_kept: dict[str, tuple[float, str, int, list[dict]]] = {}
_pg_kept: dict[str, tuple[float, list[dict]]] = {}


@dataclass
class GcsJournal:
    """Records are JSON lines in one object; a reading under JOURNAL_REUSE_S old is reused, as for the S3 journal."""

    object: gcs.GcsObject

    def __str__(self) -> str:
        return self.object.uri

    def permissions(self) -> Permissions:
        return self.object.permissions()

    def doctor(self) -> grant_checks.Checked:
        return self.object.doctor()

    def _download(self) -> tuple[str, int]:
        found = self.object.read()
        return found if found is not None else ("", 0)

    def read(self) -> list[dict]:
        """Shared: never mutate it."""
        with LOCK:
            kept = _gcs_kept.get(self.object.uri)
            if kept and monotonic() - kept[0] < JOURNAL_REUSE_S:
                return kept[3]
            started = monotonic()
            text, generation = self._download()
            records = kept[3] if kept and kept[1] == text else parse(text)
            _gcs_kept[self.object.uri] = (started, text, generation, records)
            return records

    def append(self, record: dict) -> None:
        """Read, append, write only over the generation read; a writer in between makes it read again, and finding
        the record already there means a retried upload had applied."""
        line = json.dumps(record, sort_keys=True) + "\n"
        with LOCK:
            _gcs_kept.pop(self.object.uri, None)
            for _ in range(GCS_WRITE_ATTEMPTS):
                text, generation = self._download()
                if line in text or self.object.write(text + line, generation):
                    return
        raise RotationError(
            f"journal write to {self} kept conflicting after {GCS_WRITE_ATTEMPTS} attempts"
        )


@dataclass
class PostgresJournal:
    """One row per record, keyed by the record's `id`: an insert never overwrites, so a lost write cannot happen and
    a record journaled twice is refused. Credentials come from libpq's own environment (PGPASSWORD, PGPASSFILE,
    PGSSLCERT), never from the URL."""

    url: str

    def __post_init__(self):
        parts = urlsplit(self.url)
        if parts.password is not None or "password" in parse_qs(parts.query):
            raise RotationError(
                "the postgres journal URL must not hold a password; give it through PGPASSFILE or PGPASSWORD"
            )
        self.label = f"postgres://{parts.hostname or 'localhost'}{parts.path}"

    def __str__(self) -> str:
        return self.label

    def permissions(self) -> Permissions:
        return Permissions(grants={Grant("postgres", privilege, TABLE) for privilege in ("SELECT", "INSERT")})

    def doctor(self) -> grant_checks.Checked:
        import psycopg

        try:
            with self._transaction(read_only=True) as connection:
                return grant_checks.postgres(connection, self.permissions().grants)
        except psycopg.Error as error:
            raise RotationError(f"journal {self}: privilege check failed: {type(error).__name__}") from None

    @contextlib.contextmanager
    def _transaction(self, *, read_only: bool):
        """One transaction per call with its own statement timeout, so nothing outlives it on a pooled connection."""
        import psycopg

        try:
            connection = psycopg.connect(self.url, connect_timeout=30)
        except psycopg.Error as error:
            raise RotationError(f"journal {self} unreachable: {type(error).__name__}") from None
        with connection:
            connection.read_only = read_only
            connection.execute("SET LOCAL statement_timeout = '30s'")
            yield connection

    def read(self) -> list[dict]:
        """Every record in insert order; a reading under JOURNAL_REUSE_S old is reused. Shared: never mutate it."""
        import psycopg

        with LOCK:
            kept = _pg_kept.get(self.url)
            if kept and monotonic() - kept[0] < JOURNAL_REUSE_S:
                return kept[1]
            started = monotonic()
            try:
                with self._transaction(read_only=True) as connection:
                    rows = connection.execute(f"SELECT record FROM {TABLE} ORDER BY seq").fetchall()
            except psycopg.Error as error:
                raise RotationError(f"journal read from {self} failed: {type(error).__name__}") from None
            records = [row[0] for row in rows]
            _pg_kept[self.url] = (started, records)
            return records

    def append(self, record: dict) -> None:
        import psycopg
        from psycopg.types.json import Jsonb

        record_id = record.get("id")
        if not isinstance(record_id, str) or not record_id:
            raise RotationError(f"journal {self}: a record needs a string id")
        with LOCK:
            _pg_kept.pop(self.url, None)
            try:
                with self._transaction(read_only=False) as connection:
                    connection.execute(
                        f"INSERT INTO {TABLE} (id, record) VALUES (%s, %s)", (record_id, Jsonb(record))
                    )
            except psycopg.errors.UniqueViolation:
                raise RotationError(f"journal {self} already holds record {record_id}") from None
            except psycopg.Error as error:
                raise RotationError(f"journal write to {self} failed: {type(error).__name__}") from None


def gcs_journal(target: str, config: dict) -> GcsJournal:
    return GcsJournal(gcs.GcsObject(target, gcs.client()))


def postgres_journal(target: str, config: dict) -> PostgresJournal:
    return PostgresJournal(target)
