# slack-bot (event sink)

Tier: documented. Entry point: `freshkey.sinks` `slack-bot`. Extra: none. Code: `src/freshkey/events.py`.

Posts the message a run sends a person to one Slack channel as a Slack app's bot user, through `chat.postMessage`. It drops per-step events; use a structured sink for those. The bot token is a secret, so it lives in the secret store and the config names only its location. The installation's sink is built only in runner mode (`FRESHKEY_HEADLESS=1`), and `window` sends a message only when something needs a person (`window.alert`).

## Settings

Installation config, the `event_sink` block:

```yaml
event_sink:
  type: slack-bot
  token: prod:/notify/slack:SLACK_BOT_TOKEN
  channel: C0123456789
```

| Key | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `slack-bot`. |
| `token` | yes | Store location of the bot token (`xoxb-`). |
| `channel` | yes | The channel id to post in; the bot must be a member of it. |

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `POST https://slack.com/api/chat.postMessage`, `Authorization: Bearer <token>`, JSON body `{"channel", "text", "unfurl_links": false}` | `ok`, `error` | The answer is JSON with `ok`; callers must check `ok` rather than the HTTP status. A refusal names its reason in `error` (`channel_not_found`, `not_in_channel`, `ratelimited` and others); it fails the post without naming the token. 30 s timeout, sent once. | [1] |

## Minimum permissions

```text
A Slack app whose bot token holds the chat:write scope, added to the target channel.
Store identity: read on the `token` location.
```

## Known limits

- Message text only; `event()` does nothing.
- No retry. A failed post, `ratelimited` included, raises after the run has finished its work. `chat.postMessage` has special rate limits [1]; one message per run is far below them.
- No length check or splitting; `window.alert` caps its own lines. `chat.postMessage` truncates text past 40,000 characters [1].
- The token is read from the store at each post.

## Sources

1. Slack, [chat.postMessage method](https://docs.slack.dev/reference/methods/chat.postMessage) (scopes, content types, arguments, the `ok` check, the error table and text truncation), read 2026-11-13.
