# SPDX-License-Identifier: FSL-1.1-ALv2
"""Usage evidence from a log backend rather than the vendor: how many log lines name a credential since a time."""

import re
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from .interfaces import SecretStore
from .model import Location
from .secret import RotationError
from .store import resolved_value

TABLE = re.compile(r"^t[0-9]+_[a-z0-9_]+$")


def like_literal(text: str) -> str:
    """The text as a ClickHouse LIKE pattern's body inside a single-quoted string: a backslash matches itself and a
    quote cannot end the string. `%` and `_` stay wildcards, which can only count more lines, never fewer."""
    pattern = text.replace("\\", "\\\\")
    return pattern.replace("\\", "\\\\").replace("'", "\\'")


@dataclass
class BetterStackLogs:
    """One Better Stack log source in ClickHouse, its hot table and its S3 archive counted together."""

    store: SecretStore
    endpoint: str
    username: Location
    password: Location
    hot: str
    cold: str

    def count(self, text: str, since: datetime) -> int:
        user = resolved_value(self.store, self.username)
        password = resolved_value(self.store, self.password)
        start = since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        needle = f"%{like_literal(text)}%"
        query = (
            f"SELECT count() AS n FROM ("
            f" SELECT dt FROM remote({self.hot}) WHERE dt >= toDateTime('{start}', 'UTC') AND raw LIKE '{needle}'"
            f" UNION ALL"
            f" SELECT dt FROM s3Cluster(primary, {self.cold}) WHERE _row_type = 1 AND dt >= toDateTime('{start}', 'UTC') AND raw LIKE '{needle}'"
            f") FORMAT JSONEachRow"
        )
        response = httpx.post(
            self.endpoint,
            auth=(user.reveal(), password.reveal()),
            content=query,
            headers={"Content-Type": "plain/text"},
            timeout=120,
        )
        if response.status_code != 200:
            raise RotationError(f"BetterStack returned {response.status_code}")
        return int(response.json()["n"])


def from_settings(store: SecretStore, config: dict, tables: tuple[str, str]) -> BetterStackLogs:
    hot, cold = tables
    if not all(TABLE.match(table) for table in tables):
        raise RotationError("betterstack tables must each look like t<team>_<source>")
    return BetterStackLogs(
        store,
        config["endpoint"],
        Location.parse(config["username"]),
        Location.parse(config["password"]),
        hot,
        cold,
    )
