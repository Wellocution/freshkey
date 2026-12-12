# SPDX-License-Identifier: FSL-1.1-ALv2
"""Mailgun account API keys through /v1/keys: the current key mints a second one, and the old one is deleted by id after the soak."""

from dataclasses import replace
from datetime import datetime

import httpx

from ... import installation, state
from ...gate import Usage, UsageReading
from ...model import Location, SecretRecord
from ...providers.base import Minted, Provider, retry_until, sole_value
from ...secret import RotationError, Secret, require_https
from ...store import resolved_value


def signing_locations(credential) -> set[Location]:
    """The webhook signing key in each environment the API key is in, which must differ from it, when the
    installation keeps it in the store (`providers.mailgun_key.signing_key_folder`, keyed by `signing_key_name`)."""
    settings = (installation.settings().get("providers") or {}).get("mailgun_key") or {}
    folder = settings.get("signing_key_folder")
    if not folder:
        return set()
    key = settings.get("signing_key_name", "MAILGUN_WEBHOOK_SIGNING_KEY")
    return {replace(loc, path=folder, key=key) for loc in credential.locations}


class MailgunKey(Provider):
    importable = False

    @classmethod
    def permissions(cls, credential, reg):
        granted = super().permissions(credential, reg)
        granted.reads |= signing_locations(credential)
        return granted

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        engine = credential.provider
        self.host = engine.get("host", "https://api.mailgun.net")
        require_https(self.host, f"{credential.id}: provider.host")
        self.role = engine.get("role", "admin")
        self.timeout_s = float(engine.get("verify_timeout_s", 60))
        self.http = httpx.Client(base_url=self.host, timeout=30)

    def _get(self, path: str, token: Secret) -> httpx.Response:
        return self.http.get(path, auth=("api", token.reveal()))

    def _current(self) -> Secret:
        return resolved_value(self.ctx.store, self.credential.locations[0])

    def _user_keys(self, token: Secret) -> list[dict]:
        response = self.http.get(
            "/v1/keys", params={"kind": "user"}, auth=("api", token.reveal())
        )
        if response.status_code != 200:
            raise RotationError(
                f"GET /v1/keys returned {response.status_code}; the key cannot manage keys"
            )
        return [k for k in response.json().get("items", []) if k.get("kind") == "user"]

    def _key_ids(self, keys: list[dict], fp: str) -> list[str]:
        """Mailgun never returns a key's secret again, so only the engine's own mint records tie a value to key ids."""
        ids = {k["id"] for k in keys}
        return [
            record["new"]["key_id"]
            for record in state.read_all()
            if record.get("credential") == self.credential.id
            and record.get("action") == "propagate"
            and (record.get("new") or {}).get("fps", {}).get("token") == fp
            and record["new"].get("key_id") in ids
        ]

    def _key_id(self, keys: list[dict], fp: str) -> str | None:
        minted = self._key_ids(keys, fp)
        return minted[-1] if minted else None

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        token = next(iter(current.values())).value
        keys = self._user_keys(token)
        return {"value_fps": [token.fp], "key_id": self._key_id(keys, token.fp)}

    def plan(self, old: dict) -> list[str]:
        fp = old["value_fps"][0]
        revoke = (
            f"revoke after the soak: DELETE /v1/keys/{old['key_id']} (fp {fp}) with the new key; the old key must then get 401"
            if old["key_id"]
            else f"revoke after the soak: no engine mint record names the key id of fp {fp}, so revoke refuses until "
            "it is deleted in the dashboard by hand"
        )
        return [
            f"mint: POST {self.host}/v1/keys role={self.role} kind=user with the current key",
            "verify: GET /v3/domains and GET /v1/keys with the new key return 200",
            revoke,
        ]

    def _check_signing_keys(self, token: Secret) -> None:
        for location in sorted(signing_locations(self.credential)):
            signing = resolved_value(self.ctx.store, location)
            if not signing.reveal() or signing.reveal() == token.reveal():
                raise RotationError(
                    f"{location}: bootstrap a separate Mailgun webhook signing key before API key rotation"
                )

    def preflight(self, old: dict) -> list[str]:
        if not signing_locations(self.credential):
            return []
        self._check_signing_keys(self._current())
        return ["Mailgun webhook signing keys are nonempty and separate from the API key"]

    def mint(self, old: dict) -> Minted:
        response = self.http.post(
            "/v1/keys",
            files={
                "role": (None, self.role),
                "kind": (None, "user"),
                "description": (None, f"{self.resource_prefix}rotation-{self.ctx.now():%Y%m%d}"),
            },
            auth=("api", self._current().reveal()),
        )
        if response.status_code != 200:
            raise RotationError(f"POST /v1/keys returned {response.status_code}")
        key = response.json()["key"]
        token = Secret(key["secret"])
        return Minted({"token": token}, {"key_id": key["id"]})

    def verify(self, minted: Minted) -> list[str]:
        token = minted.values["token"]
        lines = []
        for path in ("/v3/domains", "/v1/keys"):
            status = self._get(path, token).status_code
            if status != 200:
                raise RotationError(f"new key gets {status} on GET {path}")
            lines.append(f"new key: GET {path} 200")
        return lines

    abandon_revokes = True

    def abandon(self, minted: Minted) -> list[str]:
        key_id = minted.handle["key_id"]
        status = self.http.delete(
            f"/v1/keys/{key_id}", auth=("api", self._current().reveal())
        ).status_code
        if not 200 <= status < 300:
            raise RotationError(f"DELETE unverified key {key_id} returned {status}")
        return [f"deleted unverified key {key_id}"]

    def usage(self, old: dict, since: datetime) -> UsageReading:
        return UsageReading(
            Usage.UNKNOWN,
            since,
            [
                "Mailgun shows no per-key last use; revoke rests on the soak, a complete consumer list and no copy outside the store but git history"
            ],
        )

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        old_token = sole_value(prior_values)
        self._check_signing_keys(old_token)
        new = self._current()
        if self._get("/v3/domains", new).status_code != 200:
            raise RotationError(
                "the new key does not authenticate; not deleting the old one"
            )
        if self._get("/v3/domains", old_token).status_code == 401:
            return [f"fp {old_token.fp} already gets 401"]
        if not old.get("key_id"):
            raise RotationError(
                f"no engine mint record names the key id of old fp {old_token.fp}; delete it in the Mailgun dashboard "
                "by hand (runbook), then rerun the revoke, which closes once the old key gets 401"
            )
        # Any id a record ties to the served value counts: a forged later record must not hide the real one.
        if old["key_id"] in self._key_ids(self._user_keys(new), new.fp):
            raise RotationError(f"key {old['key_id']} is the one the store serves; not deleting it")
        response = self.http.delete(
            f"/v1/keys/{old['key_id']}", auth=("api", new.reveal())
        )
        if not 200 <= response.status_code < 300:
            raise RotationError(
                f"DELETE /v1/keys/{old['key_id']} returned {response.status_code}"
            )
        status = retry_until(
            self.timeout_s,
            lambda: self._get("/v3/domains", old_token).status_code,
            lambda status: status == 401,
        )
        if status != 401:
            raise RotationError(
                f"old fp {old_token.fp} still gets {status} after delete"
            )
        return [f"deleted key {old['key_id']}; old fp {old_token.fp} now 401"]
