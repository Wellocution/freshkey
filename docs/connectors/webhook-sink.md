# webhook (event sink)

Tier: documented. Entry point: `freshkey.sinks` `webhook`. Extra: none. Code: `src/freshkey/sinks.py` (`WebhookSink`).

POSTs each event and each summary as JSON to a URL. The URL lives in the secret store, because a webhook URL is often its own credential. The receiver is your own service, so there is no vendor contract to check; this record describes the contract freshkey keeps.

## Settings

```yaml
event_sink:
  type: webhook
  url: prod:/freshkey:EVENTS_WEBHOOK_URL
```

| Key | Required | Meaning |
| --- | --- | --- |
| `url` | yes | The store location holding the URL: `https://`, or plain `http://` only to a loopback address. |

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `POST <url>` with `{"type": "event", "credential", "step", "outcome", "mode", "reason", "env", "actions", "fingerprints", "seconds"}` | status | Any 2xx is success. | code |
| `POST <url>` with `{"type": "summary", "text"}` | status | Any 2xx is success. | code |

Every event is value-free. `fingerprints` maps a key name to the 8-character fingerprint of a value (see [../threat-model.md](../threat-model.md)). A non-2xx answer or a connection error raises.

## Minimum permissions

Whatever the receiver requires. freshkey sends no auth header, so put any token in the URL the store holds.

## Known limits

- No retry. A failed post raises.
- Timeout 30 seconds.

## Sources

None needed: the receiver is the user's own service.
