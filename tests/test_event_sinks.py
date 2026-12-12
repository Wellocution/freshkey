# SPDX-License-Identifier: FSL-1.1-ALv2
import json

import httpx
import pytest

from freshkey import plugins, sinks, window
from freshkey.events import RotationEvent
from freshkey.secret import RotationError

from freshkey.testing import FakeStore

HOOK = "prod:/notify/events:EVENT_WEBHOOK_URL"
EVENT = RotationEvent(
    "acme/api", "propagate", "done", "execute", "usage unknown", "prod", ("minted",), {"token": "1a2b3c4d"}
)


def result(stopped=None):
    return {
        "mode": "execute",
        "date": "2026-11-12",
        "outcomes": [
            window.Outcome("acme/api", "prod", "done", ["minted", "propagated"]),
            window.Outcome("acme/db", "prod", "blocked", reason="usage in_use"),
            window.Outcome("acme/quiet", "prod", "not-due"),
        ],
        "skipped": [window.Outcome("acme/held", "-", "held", reason="operator hold")],
        "deploys": [],
        "health_failures": [],
        "health_ok": [],
        "notes": [],
        "owed_deploys": {},
        "stopped": stopped,
        "paused": False,
        "seconds": 42.0,
    }


def test_window_events_cover_what_the_summary_reports_and_close_with_the_window():
    events = window.window_events(result(stopped="kill switch set"))
    assert [(e.credential, e.outcome) for e in events] == [
        ("acme/api", "done"),
        ("acme/db", "blocked"),
        ("acme/held", "held"),
        (None, "stopped"),
    ]
    assert events[0].actions == ("minted", "propagated")
    assert events[-1].seconds == 42.0 and events[-1].reason == "kill switch set"


def test_slack_bot_posts_its_summary_to_the_channel_and_fails_on_a_refusal(monkeypatch):
    token = "prod:/notify/slack:SLACK_BOT_TOKEN"
    calls = []

    def post(url, headers, json, timeout):
        calls.append((url, headers, json))
        return httpx.Response(200, json={"ok": len(calls) == 1, "error": "channel_not_found"})

    monkeypatch.setattr(sinks.httpx, "post", post)
    sink = plugins.load(plugins.SINKS, "slack-bot")(
        FakeStore({token: "xoxb-synthetic"}), {"token": token, "channel": "C0TEST"}
    )
    sink.event(EVENT)
    sink.summary("needs a person")
    assert calls == [
        (
            "https://slack.com/api/chat.postMessage",
            {"Authorization": "Bearer xoxb-synthetic"},
            {"channel": "C0TEST", "text": "needs a person", "unfurl_links": False},
        )
    ]
    with pytest.raises(RotationError, match="channel_not_found") as refused:
        sink.summary("again")
    assert "xoxb-synthetic" not in str(refused.value)


def test_stdout_json_writes_one_line_per_event(capsys):
    sink = plugins.load(plugins.SINKS, "stdout-json")(FakeStore({}), {})
    sink.event(EVENT)
    sink.summary("two\nlines")
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[0] == {"type": "event", **EVENT.fields()}
    assert lines[1] == {"type": "summary", "text": "two\nlines"}


def test_webhook_posts_json_and_fails_without_naming_its_url(monkeypatch):
    url = "https://events.test/hook?key=synthetic-hook-secret"
    posted = []

    def post(target, json, timeout):
        posted.append((target, json))
        return httpx.Response(200 if len(posted) == 1 else 503)

    monkeypatch.setattr(sinks.httpx, "post", post)
    sink = plugins.load(plugins.SINKS, "webhook")(FakeStore({HOOK: url}), {"url": HOOK})
    sink.event(EVENT)
    assert posted == [(url, {"type": "event", **EVENT.fields()})]
    with pytest.raises(RotationError, match="returned 503") as failed:
        sink.summary("text")
    assert "synthetic-hook-secret" not in str(failed.value)


@pytest.mark.parametrize("url", ["http://events.test/hook?key=synthetic-hook-secret", "ftp://events.test/hook"])
def test_webhook_refuses_a_url_that_is_not_https_without_posting_or_naming_it(monkeypatch, url):
    monkeypatch.setattr(sinks.httpx, "post", lambda *a, **k: pytest.fail("posted"))
    sink = plugins.load(plugins.SINKS, "webhook")(FakeStore({HOOK: url}), {"url": HOOK})
    with pytest.raises(RotationError, match="must be an https URL") as refused:
        sink.event(EVENT)
    assert "synthetic-hook-secret" not in str(refused.value)
