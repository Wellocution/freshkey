# slack-webhook (event sink)

Tier: documented. Entry point: `freshkey.sinks` `slack-webhook`. Extra: none. Code: `src/freshkey/events.py`.

Posts the message a run sends a person to a Slack incoming webhook. It drops per-step events; use a structured sink for those. The webhook URL is itself a secret, so it lives in the secret store and the config names only its location. The installation's sink is built only in runner mode (`FRESHKEY_HEADLESS=1`).

## Settings

Installation config, the `event_sink` block:

```yaml
event_sink:
  type: slack-webhook
  webhook: prod:/notify/slack:ROTATION_WEBHOOK_URL
```

| Key | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `slack-webhook`. |
| `webhook` | yes | Store location of the incoming webhook URL: `https://`, or plain `http://` only to a loopback address. |

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `POST {webhook URL}` with JSON body `{"text": summary}` | status code | Success is HTTP 200 with the body `ok`; errors are 400, 403, 404, 410 or 500 with a string such as `channel_not_found` or `invalid_payload` [1][2]. Any 2xx counts as posted and anything else fails, as Slack advises [2]. 30 s timeout, sent once. | code, [1], [2] |

## Minimum permissions

```text
A Slack incoming webhook bound to the one channel that should receive summaries.
Store identity: read on the `webhook` location.
```

## Known limits

- Summary text only; `event()` does nothing.
- No retry. A failed post raises after the run has finished its work.
- No length check or splitting of a long summary. Webhooks follow the same rules as Slack's other messaging APIs [1], and `chat.postMessage` truncates text past 40,000 characters [3]; that a webhook post truncates rather than refuses is [Unverified].
- The URL is read from the store at each post.
- In runner mode `window` sends a message only when something needs a person (`window.alert`); a single-credential run sends only an event, which this sink drops.

## Sources

1. Slack, [Sending messages using incoming webhooks](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks) (the request, the `ok` reply, error strings), read 2026-11-13.
2. Slack, [Changes to errors for incoming webhooks](https://docs.slack.dev/changelog/2016-05-17-changes-to-errors-for-incoming-webhooks) (HTTP status for each error string; non-200 means failure), read 2026-11-13.
3. Slack, [chat.postMessage method](https://docs.slack.dev/reference/methods/chat.postMessage) (text length and truncation), read 2026-11-13.
