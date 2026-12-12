# SPDX-License-Identifier: FSL-1.1-ALv2
"""A vendor API token, rotated through the vendor's own key API described declaratively in the entry's provider block:

    module: http_token
    base_url: https://api.vendor.example
    management_token: prod:/vendor/admin:API_TOKEN    # the store location of a token that may manage keys
    header: Authorization                             # optional; how both tokens are sent
    prefix: "Bearer "                                 # optional
    mint: {path: /v1/keys, body: {name: freshkey, scopes: [billing:write]}, value: data.secret, id: data.id}   # POST; the body asks for the replaced key's scopes
    verify: {path: /v1/me}                            # GET with the new token; any 2xx passes
    list: {path: /v1/keys, items: data, id: id}       # GET; every key in one response
    revoke: {path: "/v1/keys/{id}"}                   # DELETE
    legacy_id: key_123                                # optional: the id of the token in the store before the first
    legacy_fp: 1a2b3c4d                               # rotation, with that token's fingerprint

Each `path` starts with one `/` and is joined to `base_url`, so neither token reaches another origin. `value` and `id`
are dotted paths into the JSON (`data.items.0.id`; `items: ""` is the whole document). Revoke goes by
id alone, so the old value is never needed and an unversioned store can retire it. A key the vendor does not list
is never deleted: revoke refuses it rather than claim a retirement nobody can see.
"""

import re
from datetime import datetime

import httpx

from .. import state
from ..gate import Usage, UsageReading
from ..model import Location, SecretRecord
from ..secret import RotationError, Secret, shown
from ..store import resolved_value
from . import http_token_blocker
from .base import Minted, Provider

KEY_ID = re.compile(r"(?!\.\.?$)[A-Za-z0-9._:-]{1,200}")


def dig(document, path: str):
    """The value at a dotted path; list steps are indices."""
    value = document
    for step in [part for part in path.split(".") if part]:
        if isinstance(value, list) and step.isdigit() and int(step) < len(value):
            value = value[int(step)]
        elif isinstance(value, dict) and step in value:
            value = value[step]
        else:
            raise RotationError(f"response has nothing at {path}")
    return value


def key_id(value) -> str:
    text = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    if not KEY_ID.fullmatch(text):
        raise RotationError("vendor key id is missing or not a plain id")
    return text


class HttpToken(Provider):
    importable = False
    abandon_revokes = True
    revoke_needs_old_value = False

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        if problem := http_token_blocker(credential):
            raise RotationError(f"{credential.id}: {problem}")
        self.engine = credential.provider
        self.management = Location.parse(self.engine["management_token"])
        self.header = self.engine.get("header", "Authorization")
        self.prefix = self.engine.get("prefix", "Bearer ")
        self.http = httpx.Client(base_url=self.engine["base_url"], timeout=30)

    def _request(self, method: str, path: str, token: Secret, **arguments) -> httpx.Response:
        try:
            return self.http.request(
                method, path, headers={self.header: f"{self.prefix}{token.reveal()}"}, **arguments
            )
        except httpx.LocalProtocolError:
            raise RotationError(f"{self.credential.id}: token fp {token.fp} is not a legal header value (trailing newline?)") from None
        except httpx.HTTPError as error:
            raise RotationError(f"{self.credential.id}: {method} {path} failed: {shown(error)}") from None

    def _admin(self, method: str, path: str, **arguments) -> httpx.Response:
        response = self._request(
            method, path, resolved_value(self.ctx.store, self.management), **arguments
        )
        if not response.is_success:
            raise RotationError(f"{self.credential.id}: {method} {path} returned {response.status_code}")
        return response

    def _json(self, response: httpx.Response, what: str):
        try:
            return response.json()
        except ValueError:
            raise RotationError(f"{self.credential.id}: {what} returned no JSON") from None

    def _listed(self) -> set[str]:
        block = self.engine["list"]
        items = dig(self._json(self._admin("GET", block["path"]), "list"), block.get("items", ""))
        if not isinstance(items, list):
            raise RotationError(f"{self.credential.id}: list.items is not a list")
        return {key_id(dig(item, block["id"])) for item in items}

    def _key_path(self, key: str) -> str:
        return self.engine["revoke"]["path"].replace("{id}", key_id(key))

    def _delete(self, key: str) -> None:
        self._admin("DELETE", self._key_path(key))
        if key in self._listed():
            raise RotationError(f"{self.credential.id}: key {key} is still listed after its DELETE")

    def _recorded_ids(self, fp: str) -> list[str]:
        ids = [
            r["new"]["key_id"]
            for r in state.read_all()
            if r.get("credential") == self.credential.id
            and r.get("action") == "propagate"
            and (r.get("new") or {}).get("fps", {}).get("token") == fp
            and r["new"].get("key_id")
        ]
        if ids:
            return ids
        return [self.engine["legacy_id"]] if self.engine.get("legacy_id") and self.engine.get("legacy_fp") == fp else []

    def _recorded_id(self, fp: str) -> str | None:
        ids = self._recorded_ids(fp)
        return ids[-1] if ids else None

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        handle = super().identify(current)
        return {**handle, "key_id": self._recorded_id(handle["value_fps"][0])}

    def plan(self, old: dict) -> list[str]:
        return [
            f"POST {self.engine['mint']['path']} for a new key",
            f"GET {self.engine['verify']['path']} with the new key",
            f"DELETE {self.engine['revoke']['path']} for key {old.get('key_id') or '(unknown id)'} once the gates pass",
        ]

    def preflight(self, old: dict) -> list[str]:
        listed = self._listed()
        if old.get("key_id") and old["key_id"] not in listed:
            return [f"BLOCKED: the vendor lists no key {old['key_id']}, the id recorded for the current token"]
        return [f"vendor lists {len(listed)} keys"]

    def mint(self, old: dict) -> Minted:
        block = self.engine["mint"]
        document = self._json(self._admin("POST", block["path"], json=block.get("body", {})), "mint")
        try:
            new_id = key_id(dig(document, block["id"]))
        except RotationError as error:
            raise RotationError(
                f"{self.credential.id}: mint {error}; the vendor may hold a key this run cannot name"
            ) from None
        if new_id == old.get("key_id"):
            raise RotationError(f"{self.credential.id}: mint returned the current key's id; nothing was deleted")
        try:
            value = dig(document, block["value"])
            if not isinstance(value, str) or not value:
                raise RotationError("mint returned no key value")
        except RotationError as error:
            refused = RotationError(f"{self.credential.id}: {error}")
            try:
                self._delete(new_id)
            except RotationError as cleanup:
                refused.add_note(f"delete the minted key {new_id} by hand ({cleanup})")
            raise refused from None
        return Minted({"token": Secret(value)}, {"key_id": new_id})

    def _verify_token(self, token: Secret) -> list[str]:
        path = self.engine["verify"]["path"]
        response = self._request("GET", path, token)
        if not response.is_success:
            raise RotationError(f"{self.credential.id}: GET {path} with the key returned {response.status_code}")
        return [f"GET {path} with the key returned {response.status_code}"]

    def verify(self, minted: Minted) -> list[str]:
        return self._verify_token(minted.values["token"])

    def health(self) -> list[str]:
        return self._verify_token(resolved_value(self.ctx.store, self.credential.locations[0]))

    def foreign_mint(self, handle: dict, served: dict) -> str | None:
        if not served.get("key_id"):
            return "the served token's key id is unknown, so a journaled id cannot be told apart from it"
        if handle.get("key_id") == served["key_id"]:
            return f"key {served['key_id']} is the one the store serves"
        return None

    def abandon(self, minted: Minted) -> list[str]:
        token = minted.values.get("token")
        if token and resolved_value(self.ctx.store, self.credential.locations[0]).fp == token.fp:
            raise RotationError(f"{self.credential.id}: the store serves the minted key; it is not abandoned")
        self._delete(minted.handle["key_id"])
        return [f"deleted unadopted key {minted.handle['key_id']}"]

    def usage(self, old: dict, since: datetime) -> UsageReading:
        return UsageReading(
            Usage.UNKNOWN, since, ["the key API reports no per-key use; revoke rests on the soak and cutover"]
        )

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        old_id = old.get("key_id") or self._recorded_id(old["value_fps"][0])
        if not old_id:
            raise RotationError(
                f"{self.credential.id}: the old key's id is unknown; set provider.legacy_id and legacy_fp"
            )
        served = resolved_value(self.ctx.store, self.credential.locations[0]).fp
        if served in old["value_fps"]:
            raise RotationError(f"{self.credential.id}: the store still serves the old key")
        # Any id a record ties to the served value counts: a forged later record must not hide the real one.
        served_ids = self._recorded_ids(served)
        if not served_ids:
            raise RotationError(
                f"{self.credential.id}: the served token's key id is unknown, so key {old_id} cannot be told apart from it"
            )
        if old_id in served_ids:
            raise RotationError(f"{self.credential.id}: key {old_id} is the one the store serves")
        self.health()
        if old_id not in self._listed():
            raise RotationError(
                f"{self.credential.id}: the vendor lists no key {old_id}; confirm it is gone before closing the revoke"
            )
        self._delete(old_id)
        return [f"deleted old key {old_id}"]
