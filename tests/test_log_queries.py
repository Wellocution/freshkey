# SPDX-License-Identifier: FSL-1.1-ALv2
import base64
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from freshkey import log_queries
from freshkey.model import Location
from freshkey.secret import RotationError

from freshkey.testing import FakeStore

from .conformance import conforming

NOW = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
SINCE = NOW - timedelta(hours=1)
TEXT = '[user=app_b,'
USER = "prod:/observability/loki:LOKI_USER"
PASSWORD = "prod:/observability/loki:LOKI_PASSWORD"


class Logs:
    def __init__(self, statuses, results):
        self.statuses, self.results = list(statuses), results
        self.started, self.stopped = [], []

    def start_query(self, **query):
        self.started.append(query)
        return {"queryId": "q-1"}

    def get_query_results(self, queryId):
        return {"status": self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0], "results": self.results}

    def stop_query(self, queryId):
        self.stopped.append(queryId)


def cloudwatch(logs):
    pytest.importorskip("botocore")
    return log_queries.CloudWatchLogs(
        conforming(logs, "logs"), ["/aws/rds/cluster/shop/postgresql"], 'filter @message like "${text}" | stats count() as n', lambda: NOW
    )


def test_cloudwatch_counts_lines_naming_the_text_since_the_time(monkeypatch):
    monkeypatch.setattr(log_queries, "CLOUDWATCH_POLL_S", 0)
    logs = Logs(["Running", "Complete"], [[{"field": "n", "value": "7"}]])
    assert cloudwatch(logs).count(TEXT, SINCE) == 7
    [query] = logs.started
    assert query["queryString"] == 'filter @message like "[user=app_b," | stats count() as n'
    assert (query["startTime"], query["endTime"]) == (int(SINCE.timestamp()), int(NOW.timestamp()))
    assert cloudwatch(Logs(["Complete"], [])).count(TEXT, SINCE) == 0


def test_cloudwatch_escapes_quotes_so_the_text_stays_one_string():
    logs = Logs(["Complete"], [])
    cloudwatch(logs).count('a"b\\c', SINCE)
    assert 'like "a\\"b\\\\c"' in logs.started[0]["queryString"]


def test_a_failed_cloudwatch_query_cannot_read_as_unused():
    with pytest.raises(RotationError, match="query ended Failed"):
        cloudwatch(Logs(["Failed"], [])).count(TEXT, SINCE)


def test_a_cloudwatch_query_that_outruns_its_bound_is_stopped(monkeypatch):
    monkeypatch.setattr(log_queries, "QUERY_TIMEOUT_S", 0)
    logs = Logs(["Running"], [])
    with pytest.raises(RotationError, match="ran past 0s"):
        cloudwatch(logs).count(TEXT, SINCE)
    assert logs.stopped == ["q-1"]


def loki(handler, **config):
    source = log_queries.loki(
        FakeStore({USER: "12345", PASSWORD: "synthetic-loki-token"}),
        {"url": "https://logs.test/", "query": 'sum(count_over_time({app="db"} |= "${text}" [${range}]))', **config},
        ("hot", "cold"),
    )
    source.http = httpx.Client(base_url="https://logs.test/", transport=httpx.MockTransport(handler))
    source.now = lambda: NOW
    return source


def test_loki_counts_with_basic_auth_and_tenant():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"data": {"resultType": "vector", "result": [{"value": [1, "3"]}]}})

    source = loki(handler, tenant="shop", username=USER, password=PASSWORD)
    assert source.count(TEXT, SINCE) == 3
    [request] = seen
    assert request.url.path == "/loki/api/v1/query"
    assert request.url.params["query"] == 'sum(count_over_time({app="db"} |= "[user=app_b," [3600s]))'
    assert request.url.params["time"] == "2026-11-12T15:00:00+00:00"
    assert request.headers["x-scope-orgid"] == "shop"
    assert request.headers["authorization"] == "Basic " + base64.b64encode(b"12345:synthetic-loki-token").decode()


def test_loki_reads_an_empty_vector_as_zero_and_refuses_anything_else():
    empty = loki(lambda request: httpx.Response(200, json={"data": {"resultType": "vector", "result": []}}))
    assert empty.count(TEXT, SINCE) == 0
    matrix = loki(lambda request: httpx.Response(200, json={"data": {"resultType": "matrix", "result": []}}))
    with pytest.raises(RotationError, match="instant vector"):
        matrix.count(TEXT, SINCE)
    down = loki(lambda request: httpx.Response(502, text="synthetic-loki-token"))
    with pytest.raises(RotationError, match="Loki returned 502") as failed:
        down.count(TEXT, SINCE)
    assert "synthetic" not in str(failed.value)


def test_a_template_naming_an_unknown_placeholder_is_refused():
    with pytest.raises(RotationError, match="template is malformed"):
        log_queries.render("${txt}", TEXT, SINCE, NOW)
    with pytest.raises(RotationError, match="go together"):
        log_queries.loki(FakeStore({}), {"url": "https://logs.test", "query": "x", "username": USER}, ())


def test_postgres_ab_counts_pgaudit_lines_through_the_configured_usage_source(monkeypatch):
    pytest.importorskip("psycopg")
    from freshkey import installation
    from freshkey.providers import postgres_ab
    from freshkey.providers.base import Context
    from freshkey.testing import from_entry

    usage = {"type": "loki", "url": "https://logs.test", "query": '{app="db"} |= "${text}" [${range}]'}
    config = {**installation.settings(), "usage_source": {**usage, "username": USER, "password": PASSWORD}}
    monkeypatch.setattr(installation, "settings", lambda: config)
    folder = "prod:/vendors/db/app"
    store = FakeStore({f"{folder}:DB_USER": "app_a", f"{folder}:DB_PASSWORD": "synthetic-db", USER: "u", PASSWORD: "p"})
    credential = from_entry(
        {
            "id": "db-app",
            "vendor": "acme-db",
            "mechanism": "custom",
            "locations": [f"{folder}:DB_USER", f"{folder}:DB_PASSWORD"],
            "provider": {
                "module": "postgres_ab",
                "roles": ["app_a", "app_b"],
                "owner": "app_owner",
                "admin": {"location": "prod:/vendors/db/rotator:DATABASE_URL"},
            },
        }
    )
    queried = []
    client = httpx.Client

    def handler(request):
        queried.append(request.url.params["query"])
        return httpx.Response(200, json={"data": {"resultType": "vector", "result": [{"value": [1, "2"]}]}})

    monkeypatch.setattr(log_queries.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    provider = postgres_ab.PostgresAB(credential, Context(store=store, interactive=False, now=lambda: NOW))
    assert provider._pgaudit_lines("app_a", SINCE) == 2
    [query] = queried
    assert query.startswith('{app="db"} |= "[user=app_a," [')
    reads = postgres_ab.PostgresAB.permissions(credential, None).reads
    assert {Location.parse(USER), Location.parse(PASSWORD)} <= reads
