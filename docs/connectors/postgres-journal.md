# postgres (journal)

Tier: emulated (library CI runs it against a PostgreSQL container, `tests/servers.sh`). Entry point: `freshkey.journals` `postgres`. Extra: `freshkey[postgres]` (psycopg). Code: `src/freshkey/remote_journal.py` (`PostgresJournal`).

A Postgres table that only takes inserts. Each record is one row keyed by its `id`, so a record journaled twice is refused and no write can overwrite another.

## Settings

```bash
export ROTATION_JOURNAL=postgres://freshkey@db.acme.example:5432/ops
export PGPASSFILE=~/.pgpass
```

The journal is chosen by `ROTATION_JOURNAL` (`postgres://` or `postgresql://`). The URL must not hold a password: give it through libpq's environment (`PGPASSWORD`, `PGPASSFILE`, `PGSSLCERT` and the rest). There are no config keys of its own.

The table's owner creates it once:

```sql
CREATE TABLE freshkey_journal (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id text NOT NULL UNIQUE,
    record jsonb NOT NULL,
    written_at timestamptz NOT NULL DEFAULT now()
);
```

The statement freshkey ships is `remote_journal.SCHEMA`; use that one if it differs from this page.

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `psycopg.connect(url, connect_timeout=30)`, then one transaction per call: `BEGIN` (`READ ONLY` for reads and the grant check), `SET LOCAL statement_timeout = '30s'`, the statement, `COMMIT` | | Unset connection parameters fall back to libpq environment variables. `SET LOCAL` lasts only to the end of the transaction, so nothing carries over on a pooled connection, and a locked table fails the run at 30 s instead of hanging it. | LIBPQ, ENV, PSY, SETL |
| `SELECT record FROM freshkey_journal ORDER BY seq` | `record` | Insert order. | code |
| `INSERT INTO freshkey_journal (id, record) VALUES (%s, %s)` | | A duplicate `id` raises `UniqueViolation` (SQLSTATE 23505), reported as "already holds record". | PSYE, PSYJ |

`seq` is an identity column. An identity column draws its next value without a sequence privilege check (EXEC), so SELECT and INSERT on the table are the whole grant. A `bigserial` column would not do: its default calls `nextval()`, which needs USAGE on the sequence (SEQF, GRANT).

## Minimum permissions

```sql
GRANT SELECT, INSERT ON freshkey_journal TO freshkey;
```

A table created earlier with `seq bigserial` also needs:

```sql
GRANT USAGE ON SEQUENCE freshkey_journal_seq_seq TO freshkey;
```

## Known limits

- A read is reused for up to 30 seconds.
- Every read returns the whole table.

## Sources

Read on 2026-11-12.

- GRANT: https://www.postgresql.org/docs/current/sql-grant.html
- SERIAL: https://www.postgresql.org/docs/current/datatype-numeric.html#DATATYPE-SERIAL
- SEQF: https://www.postgresql.org/docs/current/functions-sequence.html
- SEQC: https://raw.githubusercontent.com/postgres/postgres/master/src/backend/commands/sequence.c
- EXEC: https://raw.githubusercontent.com/postgres/postgres/master/src/backend/executor/execExprInterp.c
- LIBPQ: https://www.postgresql.org/docs/current/libpq-connect.html
- ENV: https://www.postgresql.org/docs/current/libpq-envars.html
- PSY: https://www.psycopg.org/psycopg3/docs/api/connections.html (`read_only`, and the connection block that commits on success and rolls back on an error)
- SETL: https://www.postgresql.org/docs/current/sql-set.html (SET LOCAL lasts until the end of the current transaction), read 2026-11-13
- PSYE: https://www.psycopg.org/psycopg3/docs/api/errors.html
- PSYJ: https://www.psycopg.org/psycopg3/docs/basic/adapt.html#json-adaptation
