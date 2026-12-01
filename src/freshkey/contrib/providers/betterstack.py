# SPDX-License-Identifier: FSL-1.1-ALv2
"""Parallel Better Stack credentials, never reset a credential before pickup.

https://betterstack.com/docs/logs/api/connections/create/
https://betterstack.com/docs/logs/api/connections/delete/
"""

from urllib.parse import urlparse

from ...providers.base import Minted, retry_until
from ...secret import RotationError, Secret
from ...store import resolved_value
from .parallel_resource import ParallelResource


class BetterStackConnection(ParallelResource):
    host = "https://telemetry.betterstack.com"
    collection = "/api/v1/connections"
    name_field = "note"

    def rotated_keys(self):
        return set(
            self.credential.provider["username_keys"]
            + self.credential.provider["password_keys"]
        )

    @classmethod
    def permissions(cls, credential, reg):
        engine = credential.provider
        granted = super().permissions(credential, reg)
        granted.only_keys(set(engine["username_keys"] + engine["password_keys"]))
        return granted

    def role(self, key):
        for role in ("username", "password", "host"):
            if key in self.credential.provider[f"{role}_keys"]:
                return role
        raise RotationError("unclassified connection key")

    def require_one_value(self, values):
        for role in ("username", "password", "host"):
            group = {
                loc: value
                for loc, value in values.items()
                if self.role(loc.key) == role
            }
            if group:
                super().require_one_value(group)

    def values(self):
        result = {}
        for location in self.credential.locations:
            role = self.role(location.key)
            value = resolved_value(self.ctx.store, location)
            if role in result and result[role].fp != value.fp:
                raise RotationError("connection aliases differ")
            result[role] = value
        return result

    def identify(self, current):
        values = self.values()
        matches = [
            r
            for r in self.rows()
            if self.attributes(r)["username"] == values["username"].reveal()
        ]
        if len(matches) != 1:
            raise RotationError(
                "connection username must identify exactly one resource"
            )
        row = matches[0]
        attrs = self.attributes(self.get(row["id"]))
        if values.get("host") and values["host"].reveal() != attrs["host"]:
            raise RotationError("connection host differs from resource")
        return {
            "resource_id": str(row["id"]),
            "host": attrs["host"],
            "settings": {
                k: attrs[k]
                for k in (
                    "client_type",
                    "team_ids",
                    "data_region",
                    "ip_allowlist",
                    "valid_until",
                )
            },
            "value_fps": sorted(v.fp for v in values.values()),
        }

    def probes(self, values, host):
        return [
            self.probe(values, h)
            for h in [host, *self.credential.provider.get("consumer_hosts", [])]
        ]

    def probe(self, values, host):
        parsed = urlparse(f"https://{host}")
        if parsed.hostname != host or not host.endswith("-connect.betterstackdata.com"):
            raise RotationError("unexpected ClickHouse host")
        response = self.request(
            "GET",
            f"https://{host}/",
            params={"query": "SELECT 1"},
            auth=(values["username"].reveal(), values["password"].reveal()),
        )
        return (
            response.status_code
            if response.status_code != 200 or response.text.strip() == "1"
            else 502
        )

    def preflight(self, old):
        if set(self.probes(self.values(), old["host"])) != {200}:
            raise RotationError("current connection does not authenticate")
        if (
            not old["settings"]["team_ids"]
            or old["settings"]["client_type"] != "clickhouse"
        ):
            raise RotationError(
                "connection must have explicit team scope and ClickHouse type"
            )
        if old["settings"]["valid_until"] is not None:
            raise RotationError(
                "expiring connection needs an explicit replacement expiry policy"
            )
        selector = self.credential.provider.get("create_data_region")
        if not isinstance(selector, str) or not selector.strip():
            raise RotationError(
                "connection requires an explicit create-region selector"
            )
        return ["current ClickHouse connection authenticates; scope pinned"]

    def mint(self, old):
        payload = {k: v for k, v in old["settings"].items() if v is not None}
        payload["data_region"] = self.credential.provider["create_data_region"]
        row, handle = self.create(payload)
        attrs = self.attributes(row)
        return Minted(
            {k: Secret(attrs[k]) for k in ("username", "password", "host")},
            {**handle, "settings": old["settings"]},
        )

    def verify(self, minted):
        self.health()
        current = self.identify({})
        if (
            minted.handle["resource_id"] == current["resource_id"]
            or minted.values["password"].fp == self.values()["password"].fp
        ):
            raise RotationError("replacement connection must be independent")
        attrs = self.attributes(self.get(minted.handle["resource_id"]))
        if attrs["host"] != current["host"]:
            raise RotationError("replacement connection changed the consumer host")
        if any(attrs[k] != v for k, v in minted.handle["settings"].items()):
            raise RotationError("replacement connection scope differs")
        if (
            attrs["username"] != minted.values["username"].reveal()
            or attrs["host"] != minted.values["host"].reveal()
        ):
            raise RotationError("replacement connection identity differs")
        statuses = retry_until(
            self.timeout_s,
            lambda: self.probes(minted.values, attrs["host"]),
            lambda s: set(s) == {200},
        )
        if set(statuses) != {200}:
            raise RotationError(f"replacement connection query returned {statuses}")
        return ["replacement SELECT 1 returned 1; connection scope unchanged"]

    def infisical_values(self, minted, current):
        return {loc: minted.values[self.role(loc.key)] for loc in current}

    def health(self):
        current = self.identify({})
        values = self.values()
        statuses = retry_until(
            self.timeout_s,
            lambda: self.probes(values, current["host"]),
            lambda s: set(s) == {200},
        )
        if set(statuses) != {200}:
            raise RotationError(
                f"replacement connection is unhealthy: query returned {statuses}"
            )
        return ["current connection SELECT 1 healthy"]

    def revoke(self, old, prior_values):
        current = self.identify({})
        prior = {self.role(loc.key): value for loc, value in prior_values.items()}
        if (
            current["resource_id"] == old["resource_id"]
            or self.values()["password"].fp == prior["password"].fp
        ):
            raise RotationError("replacement connection must differ before revoke")
        self.health()
        row = self.prior_resource(old["resource_id"])
        if row and self.attributes(row)["username"] != prior["username"].reveal():
            raise RotationError("old resource does not match the prior connection")
        self.delete(old["resource_id"])
        statuses = retry_until(
            self.timeout_s,
            lambda: self.probes(prior, old["host"]),
            lambda s: set(s) <= {401, 403},
        )
        if not set(statuses) <= {401, 403}:
            raise RotationError(f"old connection still returns {statuses}")
        return ["old connection deleted and authentication rejected"]
