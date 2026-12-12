# SPDX-License-Identifier: FSL-1.1-ALv2
"""Usage evidence from a log backend through a query template (`freshkey.usage_sources`), counted like the Better
Stack source: how many log lines name a credential since a time.

The installation's `query` is a `string.Template`: `${text}` becomes the searched text as a double-quoted string's
contents (backslashes and quotes escaped), `${range}` the span since `since` in seconds (`3600s`). The query must
yield one number named `n`:

- `cloudwatch-logs` (CloudWatch Logs Insights over `log_groups` in `region`, `freshkey[aws]`), for example
  `filter @message like "${text}" | stats count() as n`;
- `loki` (an instant query at `url`, optional `tenant` for X-Scope-OrgID and `username`/`password` store locations
  for basic auth), for example `sum(count_over_time({app="db"} |= "${text}" [${range}]))`; an empty result is 0.

The `tables` a provider passes name Better Stack log sources and are not used here.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from string import Template
from typing import TYPE_CHECKING

import httpx

from . import grant_checks
from .interfaces import SecretStore
from .model import Location
from .permissions import Grant, Permissions
from .secret import RotationError, require_https
from .store import resolved_value

if TYPE_CHECKING:
    import botocore.client

# The longest a query may run, matching the Better Stack source's request timeout.
QUERY_TIMEOUT_S = 120
CLOUDWATCH_POLL_S = 1
CLOUDWATCH_DONE = {"Complete"}
CLOUDWATCH_FAILED = {"Failed", "Cancelled", "Timeout", "Unknown"}


def quoted(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def render(template: str, text: str, since: datetime, now: datetime) -> str:
    seconds = max(1, int((now - since).total_seconds()))
    try:
        return Template(template).substitute(text=quoted(text), range=f"{seconds}s")
    except (KeyError, ValueError) as error:
        raise RotationError(f"usage query template is malformed: {type(error).__name__} {error}") from None


def number(value, backend: str) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        raise RotationError(f"{backend} usage query returned a non-numeric n") from None


@dataclass
class CloudWatchLogs:
    logs: "botocore.client.BaseClient"
    log_groups: list[str]
    query: str
    now: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))
    clients: Callable[[str], object] | None = None

    def permissions(self) -> Permissions:
        """StartQuery on each log group; the query id calls take no resource."""
        region = self.logs.meta.region_name
        grants = {
            Grant("aws", "logs:StartQuery", f"arn:aws:logs:{region}:{{account}}:log-group:{group}:*")
            for group in self.log_groups
        }
        return Permissions(grants=grants | {Grant("aws", action, "*") for action in ("logs:GetQueryResults", "logs:StopQuery")})

    def doctor(self) -> grant_checks.Checked:
        if self.clients is None:
            return grant_checks.Checked([], "no AWS session to check the identity with")
        return grant_checks.aws(*grant_checks.boto3_identity(self.clients), self.permissions().grants)

    def count(self, text: str, since: datetime) -> int:
        from botocore.exceptions import BotoCoreError, ClientError

        now = self.now()
        try:
            started = self.logs.start_query(
                logGroupNames=self.log_groups,
                startTime=int(since.timestamp()),
                endTime=int(now.timestamp()),
                queryString=render(self.query, text, since, now),
            )
            query_id = started["queryId"]
            deadline = time.monotonic() + QUERY_TIMEOUT_S
            while True:
                result = self.logs.get_query_results(queryId=query_id)
                if result["status"] in CLOUDWATCH_DONE:
                    break
                if result["status"] in CLOUDWATCH_FAILED:
                    raise RotationError(f"CloudWatch Logs Insights query ended {result['status']}")
                if time.monotonic() >= deadline:
                    self.logs.stop_query(queryId=query_id)
                    raise RotationError(f"CloudWatch Logs Insights query ran past {QUERY_TIMEOUT_S}s")
                time.sleep(CLOUDWATCH_POLL_S)
        except (BotoCoreError, ClientError) as error:
            raise RotationError(f"CloudWatch Logs Insights failed: {type(error).__name__}") from None
        rows = result["results"]
        if not rows:
            return 0
        fields = {cell["field"]: cell["value"] for cell in rows[0]}
        if len(rows) != 1 or "n" not in fields:
            raise RotationError("CloudWatch Logs Insights query must return one row with a field n")
        return number(fields["n"], "CloudWatch Logs Insights")


@dataclass
class Loki:
    store: SecretStore
    http: httpx.Client
    query: str
    tenant: str | None = None
    username: Location | None = None
    password: Location | None = None
    now: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))

    def permissions(self) -> Permissions:
        return Permissions()

    def doctor(self) -> grant_checks.Checked:
        """One count over the last minute, the read every usage check makes; Loki has no permission check."""
        self.count("freshkey-doctor", self.now() - timedelta(minutes=1))
        return grant_checks.Checked([], grant_checks.UNCHECKABLE)

    def count(self, text: str, since: datetime) -> int:
        now = self.now()
        headers = {"X-Scope-OrgID": self.tenant} if self.tenant else {}
        auth = (
            (resolved_value(self.store, self.username).reveal(), resolved_value(self.store, self.password).reveal())
            if self.username
            else None
        )
        try:
            response = self.http.get(
                "loki/api/v1/query",
                params={"query": render(self.query, text, since, now), "time": now.isoformat()},
                headers=headers,
                auth=auth,
                timeout=QUERY_TIMEOUT_S,
            )
        except httpx.HTTPError as error:
            raise RotationError(f"Loki unreachable: {type(error).__name__}") from None
        if response.status_code != 200:
            raise RotationError(f"Loki returned {response.status_code}")
        data = response.json().get("data") or {}
        if data.get("resultType") != "vector":
            raise RotationError("Loki usage query must be an instant vector query")
        series = data.get("result") or []
        if not series:
            return 0
        if len(series) != 1:
            raise RotationError("Loki usage query must sum to one series")
        return number(series[0]["value"][1], "Loki")


def cloudwatch_logs(store: SecretStore, config: dict, tables) -> CloudWatchLogs:
    import boto3

    def clients(service: str):
        return boto3.client(service, region_name=config["region"])

    return CloudWatchLogs(clients("logs"), list(config["log_groups"]), config["query"], clients=clients)


def loki(store: SecretStore, config: dict, tables) -> Loki:
    if ("username" in config) != ("password" in config):
        raise RotationError("loki usage source: username and password go together")
    require_https(config["url"], "loki usage source url")
    return Loki(
        store,
        httpx.Client(base_url=config["url"].rstrip("/") + "/", timeout=QUERY_TIMEOUT_S),
        config["query"],
        config.get("tenant"),
        Location.parse(config["username"]) if "username" in config else None,
        Location.parse(config["password"]) if "password" in config else None,
    )
