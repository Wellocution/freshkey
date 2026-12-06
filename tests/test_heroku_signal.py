# SPDX-License-Identifier: FSL-1.1-ALv2
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from freshkey import cutover
from freshkey.consumers import heroku
from freshkey.cutover import Cutover, Deploy
from freshkey.secret import RotationError
from freshkey.testing import FakeSignals, FakeStore

WRITE = datetime(2026, 1, 15, 13, 0, tzinfo=timezone.utc)
RELEASE = WRITE + timedelta(minutes=2)


def test_a_one_off_booted_before_the_release_holds_the_revoke_until_it_exits():
    signals = FakeSignals()
    signals.heroku["acme-api"] = Deploy("succeeded", RELEASE)
    signals.heroku_dynos["acme-api"] = [
        ("scheduler.4217", WRITE - timedelta(hours=3)),
        ("run.9", RELEASE + timedelta(minutes=1)),
    ]
    status, why = heroku.app_status("acme-api", WRITE, signals, True)
    assert status is Cutover.PENDING
    assert "scheduler.4217" in why and "run.9" not in why
    assert heroku.app_status("acme-api", WRITE, signals, False)[0] is Cutover.CUT_OVER
    signals.heroku_dynos["acme-api"] = signals.heroku_dynos["acme-api"][1:]
    assert heroku.app_status("acme-api", WRITE, signals, True)[0] is Cutover.CUT_OVER


def test_one_offs_are_the_dynos_outside_the_formation_and_a_partial_page_is_refused(monkeypatch):
    monkeypatch.setattr(cutover, "deploy_signal", lambda name: "prod:/deploys/heroku:HEROKU_API_KEY")
    store = FakeStore({"prod:/deploys/heroku:HEROKU_API_KEY": "heroku-read-token"})
    pages = {
        "/apps/acme-api/formation": [{"type": "web"}, {"type": "worker"}],
        "/apps/acme-api/dynos": [
            {"name": "web.1", "type": "web", "created_at": "2026-01-15T12:00:00Z"},
            {"name": "scheduler.4217", "type": "scheduler", "created_at": "2026-01-15T10:00:00Z"},
            {"name": "run.9", "type": "run", "created_at": "2026-01-15T13:03:00Z"},
        ],
    }
    status = {"code": 200}

    def handler(request):
        assert request.headers["Authorization"] == "Bearer heroku-read-token"
        assert request.headers["Accept"] == "application/vnd.heroku+json; version=3"
        return httpx.Response(status["code"], json=pages[request.url.path])

    signals = cutover.Signals(store, http=httpx.Client(transport=httpx.MockTransport(handler), trust_env=False))
    assert signals.heroku_one_offs("acme-api") == [
        ("scheduler.4217", cutover.parse_time("2026-01-15T10:00:00Z")),
        ("run.9", cutover.parse_time("2026-01-15T13:03:00Z")),
    ]
    status["code"] = 206
    with pytest.raises(RotationError, match="returned 206"):
        signals.heroku_one_offs("acme-api")
