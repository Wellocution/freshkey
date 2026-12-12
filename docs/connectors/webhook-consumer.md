# webhook (consumer)

Tier: documented. Entry point: `freshkey.consumers` `webhook`. Extra: none. Code: `src/freshkey/consumers/webhook.py`.

A service of your own that reloads on request. The pickup POSTs to `pickup_url`, then polls `status_url` until the service reports the new values' fingerprints or a deploy after the POST. The same status read proves cutover later. There is no vendor contract to check: this record is the contract your service implements.

## Settings

Registry, a consumer item with a pickup:

```yaml
consumers:
  - kind: plain
    name: acme-worker
    pickup: redeploy
    pickups:
      - kind: webhook
        sources: [prod:/acme-worker:PARTNER_TOKEN]
        pickup_url: https://worker.acme.example/freshkey/reload
        status_url: https://worker.acme.example/freshkey/status
        token: prod:/acme-worker:RELOAD_TOKEN
```

| Field | Required | Meaning |
| --- | --- | --- |
| `sources` | yes | The locations the service reads. Their key names must be distinct. |
| `pickup_url` | yes | An `https://` URL freshkey POSTs to. |
| `status_url` | yes | An `https://` URL freshkey GETs. |
| `token` | no | The store location of a bearer token both requests send. It must hold a literal value: a reference is refused, so whoever can write that location cannot choose which secret is sent. |

## The contract

| Call | Body | Your service answers |
| --- | --- | --- |
| `POST pickup_url` | `{"credential": "<id>", "fingerprints": {"<KEY>": "<8 hex fingerprint>"}}` | Any 2xx once it has started reloading. |
| `GET status_url`, polled every 5 seconds | none | JSON with either `fingerprints` in the same shape (every source key must match) or `deployed_at` (an ISO time after the POST). |

The POST never carries a value. It carries each new value's freshkey fingerprint, the first 8 hex characters of its SHA-256 (the same one plans and the journal show), so the service can compare it with the fingerprint of what it loaded. See [../threat-model.md](../threat-model.md) for what a fingerprint reveals about a low-entropy value.

## Minimum permissions

Whatever your service requires of the bearer token.

## Known limits

- The poll ends when the window must stop.
- Timeout 30 seconds per request; no retry.

## Sources

None needed: the receiver is the user's own service.
