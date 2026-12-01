# Writing a provider

A provider rotates one kind of credential at its vendor. Read [README.md](README.md) first, and write the research record before the code.

Entry-point group: `freshkey.providers`. Contract kit: `freshkey.testing.ProviderContract`. Reference implementations: `src/freshkey/providers/http_token.py` (a vendor key API), `src/freshkey/providers/aws_iam_access_key.py` (two-step revoke).

## Two objects

The entry point names a light `ProviderSpec`, not the class. `freshkey check` reads every spec offline with only the core installed; the class is imported only when an entry rotates.

```python
from freshkey.plugins import ProviderSpec, always

ACME_KEY = ProviderSpec(
    "acme_freshkey.provider:AcmeKey",
    window=True,
    usage_unknown=always,
)
```

| `ProviderSpec` field | Meaning |
| --- | --- |
| `provider` | `package.module:Class` of the provider class. |
| `window` | Its revoke has been shown sound with no person, so an entry may run in the daily window. |
| `usage_unknown(credential)` | It cannot show the old value unused, so revoke leans on a complete consumer list. |
| `usage_lag` | How late the vendor publishes a key's last use. A delete never runs before it. |
| `reversible_retirement` | Its first retirement step is a disable the vendor undoes at once, so `delete_after` may follow. |
| `vendor` | A registry `vendor` whose entries default to this module. |
| `config_blocker(credential)` | Why the entry is misconfigured, as a string, or None. Shown by `freshkey check`. |
| `revoke_blocker(credential)` | Why its revoke gate can never pass, or None. |

```toml
[project.entry-points."freshkey.providers"]
acme_key = "acme_freshkey.specs:ACME_KEY"
```

## The class

Subclass `freshkey.providers.base.Provider`. Handles (`old`, and the handle in `Minted`) are value-free dicts.

| Method | Contract |
| --- | --- |
| `identify(current) -> dict` | The current credential's handle from the stored records: its vendor id and `value_fps`. The base returns `{"value_fps": [...]}`. |
| `plan(old) -> list[str]` | Human-readable steps for the dry run. |
| `preflight(old) -> list[str]` | Read-only checks. A line starting `BLOCKED:` stops the run; raising does too. |
| `mint(old) -> Minted` | Create the new credential beside the old one. `Minted(values, handle)`: `values` maps a key name (default `"token"`) to a `Secret`. |
| `verify(minted) -> list[str]` | Use the new credential as a consumer would. Raise if it fails; the core then abandons it. |
| `abandon(minted) -> list[str]` | Delete the new credential. Called when verify or the write fails. Never touch the old one. |
| `health() -> list[str]` | Read-only check of the stored (new) credential; raise when unhealthy. |
| `usage(old, since) -> UsageReading` | `Usage.UNUSED`, `IN_USE`, `UNKNOWN` or `FAILED` since `since`, from `freshkey.gate`. Never claim `UNUSED` without evidence that covers the whole span. |
| `revoke(old, prior_values) -> list[str]` | Retire the old credential. Refuse if the store serves the old value again. |

Class attributes the core reads:

| Attribute | Default | Meaning |
| --- | --- | --- |
| `revoke_needs_old_value` | `True` | `revoke` needs the pinned old value, not just the handle. Set `False` when you revoke by id; only then may an unversioned store (env files, Kubernetes) use the provider. |
| `needs_operator` | `False` | A person must act (a dashboard mint). The runner refuses it. |
| `importable` | `True` | A pre-freshkey rotation can be recorded with `freshkey import`. |
| `abandon_revokes` | `False` | `abandon` gives the new credential back to the vendor. |
| `rollback_leaves_new_idle` | `False` | After a rollback the new credential needs no giving back. |
| `delete_on_usage_alone` | `False` | A disabled key cannot authenticate, so its delete needs only the usage gate. |
| `overlapping_retirements` | `False` | Old credentials may wait out retirement while newer rotations proceed. |
| `quota_free` | `False` | The vendor sets no limit on live keys. |

For a vendor that disables before it deletes, mix in `freshkey.providers.base.DisableThenDelete` as the AWS and GCP providers do.

A provider that needs a person asks through `self.ctx.operator.confirm(question)` or `wait(message)`. Without a terminal, that becomes a `needs_approval` record and exit 77; never decide for the person.

## Settings

The registry entry's `provider` block, minus `module`, is the provider's settings: `self.credential.provider`. Validate it in `config_blocker` so `freshkey check` catches mistakes offline. Store locations in it (a management token) are read with `freshkey.store.resolved_value(self.ctx.store, Location.parse(...))`.

## The contract kit

```python
from datetime import datetime, timezone
import pytest
from freshkey.testing import ProviderContract

class TestAcmeKey(ProviderContract):
    rotated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    revoke_at = datetime(2026, 1, 9, tzinfo=timezone.utc)

    @pytest.fixture
    def credential(self): ...

    @pytest.fixture
    def store(self): ...

    @pytest.fixture
    def live(self): ...

    @pytest.fixture
    def break_verify(self): ...
```

- `credential`: a registry entry for the provider, with a soak that `revoke_at` clears.
- `store`: a fresh store already serving the current credential.
- `live`: `() -> set`, the vendor's live credential ids.
- `break_verify`: `() -> None`, making the next verify fail.
- `rotated_at` and `revoke_at`: the rotation time, and a time after the soak with the old credential unused.

Each test journals to a temporary directory.

It proves: a mint overlaps the old credential; abandon deletes only the new one; a verify failure deletes the new one and writes nothing; revoke refuses an old value the store serves again.

## Research record

Write `docs/connectors/<provider>.md` before the code: every vendor call (mint, list, verify, usage, revoke), the fields read, how the vendor reports last use and how late, how many keys may live at once, and the permissions the management credential needs. See [README.md](README.md).
