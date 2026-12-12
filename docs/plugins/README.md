# Writing a plugin

Every store, provider, consumer, journal, kill switch, event sink and usage source is a plugin found through a Python entry point, so your own package can add one without changing freshkey. The cutover and window code also knows a few deploy platforms directly (Render, Heroku, Modal, Cloud Run, GitHub); none of that runs unless your registry names those platforms.

These guides are written so that a person or a coding agent with only the docs, the protocol in `src/freshkey/interfaces.py` and the contract kit in `freshkey.testing` can build a working plugin.

| Plugin | Guide | Entry-point group | Contract kit |
| --- | --- | --- | --- |
| Provider | [provider.md](provider.md) | `freshkey.providers` | `ProviderContract` |
| Consumer (pickup) | [consumer.md](consumer.md) | `freshkey.consumers` | `ConsumerContract` |
| Store | [store.md](store.md) | `freshkey.stores` | `StoreContract` |
| Journal | [journal.md](journal.md) | `freshkey.journals` | `JournalContract` |
| Kill switch | [kill-switch.md](kill-switch.md) | `freshkey.kill_switches` | `KillSwitchContract` |
| Event sink | [event-sink.md](event-sink.md) | `freshkey.sinks` | none yet |
| Usage source | [usage-source.md](usage-source.md) | `freshkey.usage_sources` | none yet |

Deploy signals (`freshkey.signals`) and sync destinations (`freshkey.destinations`) are also groups; their protocols are `DeploySignal` and `SyncDestination` in `interfaces.py`. They have no guide yet. The Infisical store's request pacing (`freshkey.pacing`) is one more; its setting is described in [the Infisical record](../connectors/infisical.md#settings).

## The steps, in order

### 1. Write the research record first

Before any code, write the record from the [template](../connectors/README.md#the-record-template), in your package's own docs (freshkey's built-in plugins keep theirs in `docs/connectors/<name>.md`). It lists:

- every API call or SDK method the plugin will make,
- the request and response fields it reads,
- the behavior it relies on: versioning, compare-and-swap, consistency, pagination, retryable errors, rate limits,
- the least permissions, as a policy a user can paste (IAM JSON, GCP roles, Vault HCL, a Kubernetes Role),
- each claim's source in the vendor's official documentation or source code, with the date read.

A claim with no source is marked `[Unverified]`. A plugin does not ship without its record. Reading first catches bugs that would break real runs before any run.

### 2. Implement the protocol

Each guide gives the protocol and the rules the core relies on. In every plugin:

- Never print, log, return or raise a value. Wrap values in `freshkey.secret.Secret`, which prints only an 8-character fingerprint. Reveal a value only at the call that sends it.
- Never put a value in a subprocess's argv. Pass it through stdin, an environment variable of that one process, or a request body.
- Raise `freshkey.secret.RotationError` with a short reason. Error text must hold no value. Include the HTTP status, not the response body.
- Fail closed: when a read fails, raise. Never treat an unreadable state as the safe one.

### 3. Run the contract kit

The kit imports pytest, so your package's test dependencies need `freshkey[test]`. The kit also reads an installation config, so give your tests one: a `tests/freshkey.yaml` as small as

```yaml
paths:
  registry: registry.yaml
secret_store:
  type: env-files
  root: secrets
  environments:
    prod: {dir: prod}
journal:
  state_dir: state
timezone: UTC
environments: [prod]
```

beside a `tests/registry.yaml` holding `version: 2` and `credentials: []`. Point freshkey at it and load the kit's fixtures in `tests/conftest.py`, before anything else imports freshkey:

```python
import os
from pathlib import Path

os.environ["FRESHKEY_CONFIG"] = str(Path(__file__).parent / "freshkey.yaml")

from freshkey.testing import journal_file, state_dir, transient_waits  # noqa: E402,F401
```

`state_dir` sends local state to a temporary folder, `journal_file` keeps every test off a real journal, and `transient_waits` turns retry sleeps into records.

Then subclass the kit and provide its fixtures. The kit's tests are the invariants the core relies on.

```python
import pytest
from freshkey.registry import parse
from freshkey.testing import FakeStore, ProviderContract


class TestAcmeKey(ProviderContract):
    @pytest.fixture
    def credential(self):
        entry = {
            "id": "acme-key",
            "locations": ["prod:/billing:ACME_KEY"],
            "vendor": "acme",
            "provider": {"module": "acme_key", "sync_wait_s": 0},
            ...  # the other required registry fields, as in registry.yaml
        }
        return parse({"version": 2, "credentials": [entry]}).credentials[0]

    @pytest.fixture
    def store(self):
        return FakeStore({"prod:/billing:ACME_KEY": "current-test-value"})
```

`FakeStore` is an in-memory store that reports topology, so keep `sync_wait_s: 0` in the test entry or each rotation waits for syncs that do not exist. Each guide lists the other fixtures its kit needs.

Run your tests with the isolation plugin, which stubs the cloud CLIs, strips cloud credentials from the environment and refuses any connection off this machine:

```bash
pytest -p freshkey.pytest_isolation
```

Run the kit against the vendor's official local server or emulator when one exists. When none exists, run it against a fake that follows your research record, and say so in the record.

### 4. Register the entry point

In your package's `pyproject.toml`:

```toml
[project.entry-points."freshkey.journals"]
acme = "acme_freshkey.journal:acme_journal"
```

The name is what users write in their config (`type: acme`), registry (`provider.module`, a pickup `kind`) or journal URL scheme (`acme://`). Two packages registering one name with different objects is an error at load.

A `uv tool install` keeps freshkey in its own environment, so install your plugin into that environment with it:

```bash
uv tool install --with ./acme-freshkey freshkey
```

(`pipx inject freshkey ./acme-freshkey` does the same for pipx.) Then check the result:

```bash
freshkey check --json
```

On a scheduled runner, install your plugin package and freshkey together from your package's lock: [deploy/README.md](../../deploy/README.md#your-own-plugins).

### 5. Pick the tier

The record states the tier the plugin has earned: `documented`, `emulated` or `verified` (see [../connectors/README.md](../connectors/README.md#support-tiers)).

## What every plugin may import

`freshkey.secret` (`Secret`, `RotationError`), `freshkey.model` (`Location`, `SecretRecord`, `VersionRecord`), `freshkey.interfaces` (the protocols), `freshkey.store` (`resolved_value`, `NoTopology`), `freshkey.plugins` (`ProviderSpec`, `always`, `never`), `freshkey.providers.base` (`Provider`, `Minted`, `DisableThenDelete`), `freshkey.gate` (`Usage`, `UsageReading`) and `freshkey.testing` in tests. The rest of the package is internal and may change between minor versions.
