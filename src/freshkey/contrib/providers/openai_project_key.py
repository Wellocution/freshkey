# SPDX-License-Identifier: FSL-1.1-ALv2
"""OpenAI Admin API: create a service account with api_key, delete its project key.

https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/projects/subresources/service_accounts/methods/create
https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/projects/subresources/api_keys/methods/delete
https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/projects/subresources/api_keys/methods/retrieve
https://developers.openai.com/api/reference/resources/models/methods/list
"""

import json
from datetime import datetime
from functools import cached_property
from typing import Callable
from uuid import uuid4

import httpx

from ... import state
from ...gate import Usage, UsageReading
from ...model import Location, SecretRecord
from ...store import is_reference, resolved_value
from ...secret import RotationError, Secret
from ...providers import mint_intent
from ...providers.base import Minted, Provider, retry_until, sole_value


def transient(status: int) -> bool:
    return status == 429 or status >= 500


class OpenAIProjectKey(Provider):
    importable = False
    quota_free = True
    abandon_revokes = True
    host = "https://api.openai.com"
    scheme = "Bearer"
    probe_path = "/v1/models"

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        self.http = httpx.Client(base_url=self.host, timeout=30)
        self.timeout_s = float(credential.provider.get("verify_timeout_s", 60))

    def config(self) -> dict:
        location = Location.parse(self.credential.provider["config"])
        return json.loads(resolved_value(self.ctx.store, location).reveal())

    @cached_property
    def admin(self) -> Secret:
        location = Location.parse(self.credential.provider["admin"]["location"])
        return resolved_value(self.ctx.store, location)

    def current(self) -> Secret:
        return resolved_value(self.ctx.store, self.credential.locations[0])

    def headers(self, token: Secret) -> dict:
        return {"Authorization": f"{self.scheme} {token.reveal()}"}

    def api(self, method: str, path: str, **kwargs) -> httpx.Response:
        return self.http.request(
            method, path, headers=self.headers(self.admin), **kwargs
        )

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        token = sole_value(
            {
                loc: resolved_value(self.ctx.store, loc)
                if is_reference(self.ctx.store, loc, record.value)
                else record.value
                for loc, record in current.items()
            }
        )
        config = self.config()
        handles = [
            record["new"]
            for record in state.read_all()
            if record.get("credential") == self.credential.id
            and record.get("action") == "propagate"
            and (record.get("new") or {}).get("fps", {}).get("token") == token.fp
            and record["new"].get("project_id") == config["project_id"]
        ]
        if handles:
            handle = handles[-1]
        elif config.get("bootstrap_fp") == token.fp and config.get("bootstrap_key_id"):
            handle = {
                "project_id": config["project_id"],
                "key_id": config["bootstrap_key_id"],
            }
        else:
            raise RotationError(
                "no journal or fingerprint-pinned bootstrap key id; set `bootstrap_fp` and `bootstrap_key_id`"
            )
        response = self.api("GET", self.key_path(handle))
        if response.status_code != 200:
            raise RotationError(f"identify project key returned {response.status_code}")
        return {**handle, "value_fps": [token.fp]}

    def plan(self, old: dict) -> list[str]:
        return [
            f"mint a second {self.credential.module} in project {old['project_id']} with the separate rotator",
            f"verify: GET {self.host}{self.probe_path} with only the new key; propagate through the store",
            f"revoke: DELETE {self.key_path(old)} after usage, cutover and {self.credential.soak} soak gates; require old key 401",
        ]

    def probe(self, token: Secret) -> httpx.Response:
        return self.http.get(self.probe_path, headers=self.headers(token))

    def settle(
        self,
        request: Callable[[], httpx.Response],
        done: Callable[[int], bool] = lambda status: not transient(status),
    ) -> httpx.Response:
        """Retry 429, 5xx and transport errors within the timeout; a status that stays transient is an outage, never an answer."""
        try:
            response = retry_until(
                self.timeout_s,
                request,
                lambda r: done(r.status_code),
                retry_on=(httpx.TransportError,),
            )
        except httpx.TransportError as error:
            raise RotationError(
                f"OpenAI unavailable ({type(error).__name__})"
            ) from error
        if transient(response.status_code):
            raise RotationError(f"OpenAI unavailable (status {response.status_code})")
        return response

    def preflight(self, old: dict) -> list[str]:
        if self.admin.fp == self.current().fp:
            raise RotationError(
                "rotator credential must be separate from the application key"
            )
        status = self.settle(lambda: self.probe(self.current())).status_code
        if status in (401, 403):
            raise RotationError("current application key does not authenticate")
        if status != 200:
            raise RotationError(f"current application key probe returned {status}")
        return ["separate rotator credential; current application key authenticates"]

    def verify(self, minted: Minted) -> list[str]:
        status = self.settle(
            lambda: self.probe(minted.values["token"]), lambda s: s == 200
        ).status_code
        if status != 200:
            raise RotationError(f"new project key verification returned {status}")
        return [f"new key: GET {self.probe_path} 200"]

    def abandon(self, minted: Minted) -> list[str]:
        self.delete(minted.handle)
        return [f"deleted unverified project key {minted.handle['key_id']}"]

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        prior = sole_value(prior_values)
        new = self.current()
        if (
            new.fp == prior.fp
            or self.settle(lambda: self.probe(new)).status_code != 200
        ):
            raise RotationError(
                "replacement key must differ and authenticate before deleting the old key"
            )
        current = self.identify(
            {
                loc: self.ctx.store.get_secret(loc)
                for loc in self.credential.locations
            }
        )
        if (
            current["project_id"] != old["project_id"]
            or current["key_id"] == old["key_id"]
        ):
            raise RotationError(
                "replacement key identity conflicts with old project key"
            )
        self.delete(old)
        status = self.settle(lambda: self.probe(prior), lambda s: s == 401).status_code
        if status != 401:
            raise RotationError(f"old project key still returns {status} after delete")
        return [f"deleted old project key {old['key_id']}; old fp {prior.fp} now 401"]

    def key_path(self, handle: dict) -> str:
        return f"/v1/organization/projects/{handle['project_id']}/api_keys/{handle['key_id']}"

    def list_resource(self, project: str, resource: str) -> list[dict]:
        rows, cursors = [], set()
        params = {"limit": 100}
        while True:
            response = self.api(
                "GET", f"/v1/organization/projects/{project}/{resource}", params=params
            )
            if response.status_code != 200:
                raise RotationError(
                    f"list OpenAI {resource} returned {response.status_code}"
                )
            page = response.json()
            rows.extend(page["data"])
            if not page["has_more"]:
                return rows
            cursor = page["last_id"]
            if not cursor or cursor in cursors:
                raise RotationError(
                    f"list OpenAI {resource} pagination did not advance"
                )
            cursors.add(cursor)
            params["after"] = cursor

    def give_back_intent(self, handle: dict) -> bool:
        project = handle["project_id"]
        accounts = self.list_resource(project, "service_accounts")
        matches = [a for a in accounts if a["name"] == handle["account_name"]]
        if not matches:
            if "key_id" not in handle:
                return False
            self.delete(handle)
            return True
        keys = self.list_resource(project, "api_keys")
        for account in matches:
            for key in keys:
                if (key.get("owner", {}).get("service_account") or {}).get(
                    "id"
                ) == account["id"]:
                    self.delete({"project_id": project, "key_id": key["id"]})
            self.delete_account(project, account["id"])
        return True

    def mint(self, old: dict) -> Minted:
        handle = {
            "project_id": old["project_id"],
            "account_name": f"{self.resource_prefix}rotation-{self.credential.id.replace('/', '-')}-{uuid4().hex}",
        }
        mint_intent.record(self, mint_intent.INTENT, handle)
        response = None
        try:
            response = self.api(
                "POST",
                f"/v1/organization/projects/{old['project_id']}/service_accounts",
                json={"name": handle["account_name"]},
            )
            if response.status_code not in (200, 201):
                raise RotationError(
                    f"create OpenAI service account returned {response.status_code}"
                )
            account = response.json()
            key = account["api_key"]
            return Minted(
                {"token": Secret(key["value"])},
                {**handle, "key_id": key["id"], "service_account_id": account["id"]},
            )
        except Exception as error:
            if response is not None and response.status_code in mint_intent.NOTHING_CREATED:
                mint_intent.record(self, mint_intent.CLEANED, handle)
            else:
                mint_intent.settle_failed(self, handle, error, old)
            raise

    def delete_account(self, project: str, account: str) -> None:
        response = self.api(
            "DELETE", f"/v1/organization/projects/{project}/service_accounts/{account}"
        )
        if response.status_code not in (200, 204, 404):
            raise RotationError(
                f"delete OpenAI service account returned {response.status_code}: {account}"
            )

    def delete(self, handle: dict) -> None:
        response = self.api("DELETE", self.key_path(handle))
        if response.status_code not in (200, 204, 404):
            raise RotationError(
                f"delete project key returned {response.status_code}: {self.key_path(handle)}"
            )
        # Only engine-created dedicated accounts are removed; bootstrap owners may hold other keys.
        if handle.get("service_account_id"):
            self.delete_account(handle["project_id"], handle["service_account_id"])

    def usage(self, old: dict, since: datetime) -> UsageReading:
        try:
            response = self.settle(lambda: self.api("GET", self.key_path(old)))
            if response.status_code == 404:
                return UsageReading(Usage.UNUSED, since, ["old key already deleted"])
            if response.status_code != 200:
                return UsageReading(
                    Usage.FAILED,
                    since,
                    [f"OpenAI key usage lookup failed: HTTP {response.status_code}"],
                )
            last = response.json()["last_used_at"]
            signal = (
                Usage.IN_USE
                if last is not None and float(last) >= since.timestamp()
                else Usage.UNKNOWN
            )
            return UsageReading(
                signal,
                since,
                [
                    "last_used_at checked; absence has no documented freshness guarantee, so complete pickup inventory is required"
                ],
            )
        except RotationError as error:
            return UsageReading(
                Usage.FAILED, since, [f"OpenAI key usage lookup failed: {error}"]
            )
        except (
            httpx.HTTPError,
            KeyError,
            TypeError,
            ValueError,
        ) as error:
            return UsageReading(
                Usage.FAILED,
                since,
                [f"OpenAI key usage lookup failed: {type(error).__name__}"],
            )
