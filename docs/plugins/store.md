# Writing a store

A store holds the values freshkey rotates: reads, versioned reads where it can, and planned batch writes. Read [README.md](README.md) first, and write the research record before the code.

Entry-point group: `freshkey.stores`. Contract kit: `freshkey.testing.StoreContract`. Reference implementations: `src/freshkey/stores/env_file.py` (unversioned, no topology), `src/freshkey/stores/vault_kv2.py` (versioned, compare-and-swap).

## Where it appears

```yaml
secret_store:
  type: acme-vault
  url: https://vault.acme.example
  environments:
    prod: {mount: secret}
```

The entry point is a `freshkey.plugins.StoreSpec`: the factory as `package.module:function`, and the store's capabilities. `freshkey check` reads the capabilities without importing the store module (it decides from `topology` which stores get the "no topology" warning); the factory is imported only when the store is built, and called as `from_settings(config, base)`. `config` is this block, `type` included; `base` is the directory of `freshkey.yaml`, for resolving relative paths. Keep the module that holds the spec light: no vendor SDK imports.

Two optional spec fields: `permissions` (`package.module:function`, called as `function(config, locations) -> Permissions`) gives the grants the store needs on those locations from its settings alone, which is all `freshkey grants` reads (without it, grants lists the store's locations for its own access rules); `throwaway=True` says the store has `create_throwaway` and `delete_throwaway`, which `freshkey selftest` needs.

```python
# acme_freshkey/__init__.py
from freshkey.interfaces import StoreCapabilities
from freshkey.plugins import StoreSpec

ACME_VAULT = StoreSpec("acme_freshkey.store:from_settings", StoreCapabilities(versioned=True, references=False, topology=False))
```

```toml
[project.entry-points."freshkey.stores"]
acme-vault = "acme_freshkey:ACME_VAULT"
```

## Locations

A location is `env:/path:KEY` (`freshkey.model.Location`). `env` is one of the installation's `environments`; your store maps it to its own namespace (a mount, a project, a namespace, a directory). `/path` names one native secret or folder and `KEY` one value in it. Document the mapping in your record, including which path characters you refuse.

## The protocol

A store implements both `SecretStore` and `Topology` from `freshkey.interfaces`. A store with no syncs, references or imports subclasses `freshkey.store.NoTopology`, which answers the topology half.

```python
from freshkey.store import NoTopology

from . import ACME_VAULT


class AcmeVaultStore(NoTopology):
    capabilities = ACME_VAULT.capabilities
    ...


def from_settings(config, base):
    return AcmeVaultStore(...)
```

| Method | Contract |
| --- | --- |
| `capabilities` | `StoreCapabilities(versioned, references, topology)`, the same object as the spec's. Say only what is true; freshkey degrades the rest (see [../concepts.md](../concepts.md)). |
| `get_secret(location) -> SecretRecord` | The current value: `SecretRecord(location, secret_id, version, value)`. `secret_id` is your handle for the native secret. Raise `RotationError` when the key is missing. |
| `get_version(location, version) -> VersionRecord` | A past value by number. An unversioned store raises `freshkey.model.Unversioned`. |
| `list_versions(secret_id) -> list[VersionRecord]` | The history of one native secret. Unversioned: raise `Unversioned`. |
| `write_batches(groups) -> list[WriteBatch]` | Plan the writes that land these groups of `{Location: Secret}` together, as few as the store allows. Raise `RotationError` for a layout you cannot write together. Read what you need for a precondition here. |
| `write(batch)` | Perform one planned batch. If the native secret changed since it was planned, either refuse (a precondition, such as Vault's `cas`) or write only this batch's keys and keep the others. Never lose another writer's change. |
| `reference_target(location, value)` | Where a whole-value reference points, or None. A store without references returns None. |
| `references_in(location, value)` | Every location a value interpolates. Without references: `[]`. |

A `WriteBatch` has `env` and `locations`. Its repr must name them and never a value; a dataclass field holding values needs `repr=False`.

### Rules

- Values go in and out as `freshkey.secret.Secret`. Never log a response body.
- Prefer refusing a write to a key that is not there, as the env-files store does, so a typo cannot create a new secret.
- Raise on any read failure. Never return an empty value for a failed read.
- `capabilities` is one answer for the whole store. List a version only when its value can still be read, and treat a version as gone only when the vendor says it is; rollback and revoke choose from that list. For example, a Vault version with a future `deletion_time` (set by `delete_version_after`) is still live.

## The contract kit

```python
import pytest
from freshkey.testing import StoreContract


class TestAcmeVault(StoreContract):
    refuses_concurrent_change = True

    @pytest.fixture
    def store(self): ...

    @pytest.fixture
    def pair(self): ...

    @pytest.fixture
    def other(self): ...

    @pytest.fixture
    def outside_write(self): ...

    @pytest.fixture
    def unsupported_layout(self): ...
```

- `store`: a fresh store.
- `pair`: two locations (A, B) in one native secret, each holding a value.
- `other`: a location in another native secret of the same environment, holding a value.
- `outside_write`: `(location, value: str) -> None`, writing as another client would.
- `unsupported_layout`: groups the store cannot write together, which `write_batches` must refuse.
- `refuses_concurrent_change`: True if a write planned before another client changed the same native secret is refused; False if it lands only its own keys.

It proves: a write reads back and leaves its sibling; `secret_id` holds and the history matches `versioned`; a pinned prior version is selected, and refused once the store serves it again; one native secret is one batch; a concurrent change is never lost; references resolve only where supported; the unsupported layout is refused; an empty value reads back empty; no value appears in any repr or error.

Run it against the vendor's official server or emulator (Vault's dev server, kind, LocalStack) where one exists.

## Research record

Write `docs/connectors/<type>.md` before the code: every read, list and write call, how versions are numbered and kept, the precondition the write uses, consistency after a write, pagination, retryable errors and the least permissions as a policy a user can paste. See [README.md](README.md).
