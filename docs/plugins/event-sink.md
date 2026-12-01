# Writing an event sink

An event sink receives the outcomes of a headless run: one event per window unit or lifecycle command, and a prose summary of the run. Read [README.md](README.md) first, and write the research record before the code.

Entry-point group: `freshkey.sinks`. Contract kit: none yet; see "Testing" below. Reference implementations: `src/freshkey/sinks.py` (`webhook`, `stdout-json`, `otel`), `src/freshkey/events.py` (`slack-webhook`, `slack-bot`).

## Where it appears

```yaml
event_sink:
  type: acme-pager
  url: prod:/rotation:ACME_PAGER_URL
```

The factory is `from_settings(store, config)`: `store` is the installation's store, for reading a URL or token that is itself a credential; `config` is this block, `type` included.

```toml
[project.entry-points."freshkey.sinks"]
acme-pager = "acme_freshkey.sink:from_settings"
```

freshkey sends events to the sink only in runner mode (`FRESHKEY_HEADLESS=1`). An operator's run prints its report instead.

## The protocol

```python
from freshkey.events import RotationEvent
from freshkey.model import Location


class AcmePagerSink:
    def __init__(self, store, url):
        self.store, self.url = store, url

    def event(self, event: RotationEvent) -> None:
        ...

    def summary(self, text: str) -> None:
        ...


def from_settings(store, config):
    return AcmePagerSink(store, Location.parse(config["url"]))
```

| Method | Contract |
| --- | --- |
| `event(event)` | One value-free outcome. Raise `RotationError` when delivery fails. |
| `summary(text)` | The run's report for people. A structured sink may ignore it, as `otel` does. |

`RotationEvent` fields (`event.fields()` gives them as a dict):

| Field | Meaning |
| --- | --- |
| `credential` | The credential or unit id; None for the event that closes a whole window. |
| `step` | The step, such as `propagate`, `pickup` or `revoke`. |
| `outcome` | What happened. |
| `mode` | How it ran. |
| `reason` | The gate or failure reason, or empty. |
| `env` | The environment, when one applies. |
| `actions` | Steps a person must take. |
| `fingerprints` | Key name to 8-character value fingerprint. |
| `seconds` | How long the window ran, on the closing event. |

### Rules

- Read a webhook URL or token from the store when the request is sent, through `self.store.get_secret(location).value`, and reveal it only in the request.
- Error text holds the HTTP status, never the URL (it may be the credential) or the response body.
- Decide whether to export `fingerprints`. They are 8 hex characters of a SHA-256 of the value; for a low-entropy value (a short PIN or password) they narrow a guess. See [../threat-model.md](../threat-model.md).

## Testing

There is no `EventSinkContract` yet. Test your sink against a local HTTP server or your vendor's emulator, and check at least: a delivery failure raises; no value, URL or token appears in any error; an event with `credential=None` (the closing event) is accepted.

## Research record

Write `docs/connectors/<type>.md` before the code: the request, its fields and size limits, the response codes, the rate limit, and whether the URL is itself a credential. See [README.md](README.md) and [../connectors/webhook-sink.md](../connectors/webhook-sink.md).
