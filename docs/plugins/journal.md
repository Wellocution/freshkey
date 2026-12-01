# Writing a journal

The journal is the append-only record of every rotation: what was minted, written, pinned and revoked, by fingerprint and version. Revoke reads it to know what to retire. A lost record can leave a credential live or retire the wrong one, so the journal is a correctness component, not a log. Read [README.md](README.md) first, and write the research record before the code.

Entry-point group: `freshkey.journals`. Contract kit: `freshkey.testing.JournalContract`. Reference implementations: `src/freshkey/journal.py` (`FileJournal`, and `S3Journal` with conditional writes), `src/freshkey/remote_journal.py` (Cloud Storage with generation preconditions, Postgres with an insert per record).

## Where it appears

The entry-point name is a URL scheme. freshkey picks the journal from `ROTATION_JOURNAL`:

```bash
export ROTATION_JOURNAL=acme://journals/rotation
```

A value without `://` uses the `file` journal. The factory is `factory(target, config)`: `target` is the whole URL, and `config` is the installation's `journal` section (`shared`, `region`, `state_dir`). That section accepts no other keys, so take everything your journal needs from the URL, the environment or the ambient login.

```toml
[project.entry-points."freshkey.journals"]
acme = "acme_freshkey.journal:acme_journal"
```

## The protocol

```python
class AcmeJournal:
    def read(self) -> list[dict]: ...
    def append(self, record: dict) -> None: ...


def acme_journal(target, config):
    return AcmeJournal(target)
```

| Method | Contract |
| --- | --- |
| `read()` | Every record, in the order appended. Raise `RotationError` when the backend cannot answer; never return a partial list as complete. |
| `append(record)` | Add one JSON-safe dict. A shared backend must be compare-and-swap or serialized, so two writers on two machines both land; the built-in `file` journal is for one machine running one freshkey at a time. Raise when the write did not land. |

Records hold no values. They do hold fingerprints, versions and vendor key ids (see [../threat-model.md](../threat-model.md)), so the journal needs the same access control as an audit log: the rotation identity and the people who run freshkey may read it, and only the rotation identity may write it.

## The contract kit

```python
import pytest
from freshkey.testing import JournalContract


class TestAcmeJournal(JournalContract):
    @pytest.fixture
    def journal(self): ...

    @pytest.fixture
    def second_writer(self): ...

    @pytest.fixture
    def interleave(self): ...
```

- `journal`: a fresh, empty journal.
- `second_writer`: another client of the same journal, as another machine would hold it.
- `interleave`: `(record) -> None`, landing another writer's record just before this journal's next write.

It proves: an appended record reads back; records read in append order; a second writer never loses a record; a write that races another keeps both, in order.

## Known gaps in this release

- A URL in `paths.journal` is read as a file path. Use `ROTATION_JOURNAL` for any remote journal.

## Research record

Write `docs/connectors/<scheme>-journal.md` before the code: the read and write calls, the precondition that makes `append` safe against a second writer, what the backend returns when it fails, consistency after a write, and the least permissions. See [README.md](README.md) and [../connectors/postgres-journal.md](../connectors/postgres-journal.md) for an example.
