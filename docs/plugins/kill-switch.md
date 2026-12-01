# Writing a kill switch

The kill switch lets a person stop every scheduled rotation at once. `freshkey window` reads it before starting, again at most every 30 seconds, and fresh before every store write and every revoke. Read [README.md](README.md) first, and write the research record before the code.

Entry-point group: `freshkey.kill_switches`. Contract kit: `freshkey.testing.KillSwitchContract`. Reference implementations: `src/freshkey/kill_switches.py` (file, S3 object, Cloud Storage object, environment variable, GitHub variable).

## Where it appears

```yaml
kill_switch:
  type: acme-flag
  flag: rotation-paused
```

The factory is `from_settings(config)`, where `config` is this block, `type` included.

```toml
[project.entry-points."freshkey.kill_switches"]
acme-flag = "acme_freshkey.switch:from_settings"
```

## The protocol

```python
from freshkey.kill_switches import says_paused
from freshkey.secret import RotationError


class AcmeFlagSwitch:
    name = "acme flag rotation-paused"

    def paused(self) -> bool:
        ...
        return says_paused(text)

    def pause(self) -> None:
        ...


def from_settings(config):
    return AcmeFlagSwitch()
```

| Member | Contract |
| --- | --- |
| `name` | How reports name the switch. No secret in it. |
| `paused()` | False only when the switch says run. Use `freshkey.kill_switches.says_paused(text)`: only the text `false` (any case, surrounding space ignored) runs. Raise `RotationError` when the switch cannot be read; freshkey stops as if paused. |
| `pause()` | Set the switch to paused (`"true"`). Must work even when the last read failed. A switch that cannot be written from freshkey (an environment variable) raises `RotationError` with how to set it instead, and changes nothing. |
| `read_only` | Optional, default False. True for a switch that is set only outside freshkey, as the `env` type is. |

The switch fails closed: missing, empty, unreadable or any text other than `false` all stop the window. Never return False from an error path.

## The contract kit

```python
import pytest
from freshkey.testing import KillSwitchContract


class TestAcmeFlag(KillSwitchContract):
    @pytest.fixture
    def switch(self): ...

    @pytest.fixture
    def make_unreadable(self): ...
```

- `switch`: a switch set to run.
- `make_unreadable`: `() -> None`, making the next read fail.

It proves: a running switch reads unpaused; `pause` sets it; an unreadable switch raises instead of reading unpaused; pausing an unreadable switch still sets it. For a switch with `read_only = True` the two `pause` tests are skipped and it proves instead that `pause` raises and the switch still reads unpaused.

## Known gaps in this release

- Only `freshkey window` reads the switch. Single-credential commands (`--execute`, `--revoke --execute`, `--pickup`) do not.

## Research record

Write `docs/connectors/<type>.md` before the code: the read and write calls, how a missing switch reads, the error the backend returns when unreachable, and the least permissions (read for the runner, write for whoever pauses). See [README.md](README.md).
