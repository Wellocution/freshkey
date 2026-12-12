# SPDX-License-Identifier: FSL-1.1-ALv2
"""Mailgun's account HTTP webhook signing key. Mailgun holds one key and signs with a regenerated one at once, so the
overlap is ours: propagate writes the new key to `<KEY>` and the replaced one to `<KEY>_PREVIOUS`, which the server
also accepts, and revoke empties `<KEY>_PREVIOUS` after the soak. A key Mailgun serves that the store does not yet
hold (a failed write) is adopted by the next mint instead of regenerating again. An account's signing key can equal its
API key until the first regenerate separates them, so verify proves the API key still works.

https://documentation.mailgun.com/docs/mailgun/api-reference/send/mailgun/account-management/post-v5-accounts-http_signing_key
https://documentation.mailgun.com/docs/mailgun/api-reference/send/mailgun/account-management/get-v5-accounts-http_signing_key
https://documentation.mailgun.com/docs/mailgun/user-manual/webhooks/webhook-retries
"""

from datetime import datetime

import httpx

from ...gate import Usage, UsageReading
from ...model import Location, SecretRecord
from ...providers.base import Minted, Provider, sole_value
from ...secret import RotationError, Secret, require_https
from ...store import resolved_value

PATH = "/v5/accounts/http_signing_key"


def previous_of(location: Location) -> Location:
    return location.with_key(f"{location.key}_PREVIOUS")


class MailgunSigningKey(Provider):
    importable = False

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        host = credential.provider.get("host", "https://api.mailgun.net")
        require_https(host, f"{credential.id}: provider.host")
        self.http = httpx.Client(base_url=host, timeout=30)
        self.keys = [
            loc for loc in credential.locations if not loc.key.endswith("_PREVIOUS")
        ]
        if not self.keys or any(
            previous_of(loc) not in credential.locations for loc in self.keys
        ):
            raise RotationError(
                f"{credential.id}: every signing key location needs its <KEY>_PREVIOUS beside it"
            )

    def require_one_value(self, values: dict[Location, Secret]) -> None:
        self.require_one_value_per_key(values)

    def _api_key(self) -> Secret:
        return resolved_value(
            self.ctx.store, Location.parse(self.credential.provider["admin"]["location"])
        )

    def _request(self, method: str) -> Secret:
        response = self.http.request(method, PATH, auth=("api", self._api_key().reveal()))
        if response.status_code != 200:
            raise RotationError(f"{method} {PATH} returned {response.status_code}")
        return Secret(response.json()["http_signing_key"])

    def _infisical(self) -> Secret:
        return sole_value(
            {loc: self.ctx.store.get_secret(loc).value for loc in self.keys}
        )

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        return {"value_fps": [self._infisical().fp]}

    def plan(self, old: dict) -> list[str]:
        return [
            f"mint: POST {PATH} regenerates the account signing key (old fp {old['value_fps'][0]}); Mailgun signs with "
            "the new key at once. A key Mailgun serves that the store lacks is adopted instead",
            "propagate: each env writes the new key to <KEY> and the old one to <KEY>_PREVIOUS; the server accepts both",
            "revoke after the soak: empty every <KEY>_PREVIOUS once the store serves Mailgun's key",
        ]

    def preflight(self, old: dict) -> list[str]:
        current = self._infisical()
        held = [
            str(previous_of(loc))
            for loc in self.keys
            if self.ctx.store.get_secret(previous_of(loc)).value.reveal()
        ]
        if held:
            raise RotationError(
                f"{', '.join(held)} still hold an old key; revoke the last rotation first"
            )
        served = self._request("GET")
        if served.fp != current.fp:
            return [f"Mailgun serves fp {served.fp}, store fp {current.fp}: mint adopts Mailgun's key"]
        return [f"Mailgun serves the store's signing key fp {current.fp}; every PREVIOUS is empty"]

    def mint(self, old: dict) -> Minted:
        served, current = self._request("GET"), self._infisical()
        if served.fp != current.fp:
            return Minted({"token": served}, {"adopted": True})
        token = self._request("POST")
        if token.fp == current.fp:
            raise RotationError(f"{PATH} returned the old signing key")
        return Minted({"token": token}, {"regenerated_at": self.ctx.now().isoformat()})

    def verify(self, minted: Minted) -> list[str]:
        token = minted.values["token"]
        if self._request("GET").fp != token.fp:
            raise RotationError(f"Mailgun no longer serves signing key fp {token.fp}")
        return [f"Mailgun serves signing key fp {token.fp} to the API key, which still authenticates"]

    def infisical_values(
        self, minted: Minted, current: dict[Location, SecretRecord]
    ) -> dict[Location, Secret]:
        values = {}
        for loc in self.keys:
            values[loc] = minted.values["token"]
            values[previous_of(loc)] = current[loc].value
        return values

    def abandon(self, minted: Minted) -> list[str]:
        return [
            f"Mailgun already signs with fp {minted.values['token'].fp}; rerun the rotation now, which adopts it (runbook)"
        ]

    def usage(self, old: dict, since: datetime) -> UsageReading:
        return UsageReading(
            Usage.UNKNOWN,
            since,
            ["Mailgun stopped signing with the old key at mint; PREVIOUS only covers webhooks signed before it"],
        )

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        old_key = sole_value({loc: v for loc, v in prior_values.items() if loc in self.keys})
        new = self._infisical()
        if new.fp == old_key.fp:
            raise RotationError("the store serves the old signing key; nothing has replaced it")
        if self._request("GET").fp != new.fp:
            raise RotationError(
                f"Mailgun does not sign with the store's fp {new.fp}; settle it before clearing PREVIOUS"
            )
        previous = {previous_of(loc): self.ctx.store.get_secret(previous_of(loc)).value for loc in self.keys}
        stray = [str(loc) for loc, value in previous.items() if value.reveal() and value.fp != old_key.fp]
        if stray:
            raise RotationError(
                f"{', '.join(stray)} hold a key other than old fp {old_key.fp}; settle it with the operator"
            )
        clearing = {loc: Secret("") for loc, value in previous.items() if value.reveal()}
        if not clearing:
            return [f"every PREVIOUS is already empty; old fp {old_key.fp} is retired"]
        for batch in self.ctx.store.write_batches([clearing]):
            self.ctx.store.write(batch)
        if any(self.ctx.store.get_secret(loc).value.reveal() for loc in clearing):
            raise RotationError("a cleared PREVIOUS did not read back empty")
        return [f"emptied {', '.join(sorted(map(str, clearing)))}; old fp {old_key.fp} is retired"]
