# SPDX-License-Identifier: FSL-1.1-ALv2
"""Twilio Auth Token through the secondary-token slot: both tokens authenticate until promote, which deletes the old primary."""

from datetime import datetime

import httpx

from ...gate import Usage, UsageReading
from ...model import Location
from ...providers.base import Minted, Provider, retry_until, sole_value
from ...secret import RotationError, Secret
from ...store import resolved_value

AUTH_TOKENS = "https://accounts.twilio.com/v1/AuthTokens"
ACCOUNTS = "https://api.twilio.com/2010-04-01/Accounts"


class TwilioAuthToken(Provider):
    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        if "account_sid" not in credential.provider:
            raise RotationError(
                f"{credential.id}: provider.account_sid (env:/path:KEY) is required"
            )
        self.sid_location = Location.parse(credential.provider["account_sid"])
        self.timeout_s = float(credential.provider.get("verify_timeout_s", 60))
        self.http = httpx.Client(timeout=30)

    def _sid(self) -> str:
        return resolved_value(self.ctx.store, self.sid_location).reveal()

    def _current(self) -> Secret:
        return resolved_value(self.ctx.store, self.credential.locations[0])

    def _account_status(self, sid: str, token: Secret) -> int:
        return self.http.get(
            f"{ACCOUNTS}/{sid}.json", auth=(sid, token.reveal())
        ).status_code

    def _wait_for(self, sid: str, token: Secret, expected: int) -> int:
        return retry_until(
            self.timeout_s,
            lambda: self._account_status(sid, token),
            lambda status: status == expected,
        )

    def plan(self, old: dict) -> list[str]:
        return [
            f"create the secondary Auth Token with POST {AUTH_TOKENS}/Secondary (old fp {', '.join(old['value_fps'])})",
            "verify: GET the Account with the secondary returns 200 and the primary still returns 200",
            f"revoke after the soak: POST {AUTH_TOKENS}/Promote deletes the old primary; then the old token must get 401",
        ]

    def preflight(self, old: dict) -> list[str]:
        status = self._account_status(self._sid(), self._current())
        if status != 200:
            raise RotationError(
                f"current Auth Token gets {status} on the Account resource"
            )
        return ["current Auth Token: Account 200"]

    def mint(self, old: dict) -> Minted:
        sid = self._sid()
        response = self.http.post(
            f"{AUTH_TOKENS}/Secondary", auth=(sid, self._current().reveal())
        )
        if response.status_code not in (200, 201):
            raise RotationError(
                f"creating the secondary Auth Token returned {response.status_code}; if a secondary already exists, "
                "finish or delete it in the Twilio Console (Account, API keys & tokens) first"
            )
        token = Secret(response.json()["secondary_auth_token"])
        return Minted({"token": token}, {"token_fp": token.fp})

    def verify(self, minted: Minted) -> list[str]:
        sid = self._sid()
        status = self._wait_for(sid, minted.values["token"], 200)
        if status != 200:
            raise RotationError(
                f"the secondary Auth Token gets {status} on the Account resource"
            )
        if self._account_status(sid, self._current()) != 200:
            raise RotationError(
                "the primary Auth Token stopped working before propagate"
            )
        return ["secondary Auth Token: Account 200", "primary Auth Token: still 200"]

    abandon_revokes = True

    def abandon(self, minted: Minted) -> list[str]:
        status = self.http.delete(
            f"{AUTH_TOKENS}/Secondary", auth=(self._sid(), self._current().reveal())
        ).status_code
        if not 200 <= status < 300:
            raise RotationError(f"DELETE secondary Auth Token returned {status}")
        return [
            f"deleted the unverified secondary Auth Token (fp {minted.handle['token_fp']})"
        ]

    def usage(self, old: dict, since: datetime) -> UsageReading:
        return UsageReading(
            Usage.UNKNOWN,
            since,
            [
                "Twilio has no per-token usage signal; revoke rests on the soak, a complete consumer list and no copy outside the store but git history"
            ],
        )

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        old_token = sole_value(prior_values)
        sid, new = self._sid(), self._current()
        if new.fp == old_token.fp:
            raise RotationError("the store serves the old Auth Token; not promoting")
        new_status = self._account_status(sid, new)
        if new_status != 200:
            raise RotationError(
                f"the new Auth Token gets {new_status}; promoting would leave no working token"
            )
        if self._account_status(sid, old_token) == 401:
            return [
                f"fp {old_token.fp} already gets 401; new token fp {new.fp} is the primary"
            ]
        # With the Account SID as user only the primary and secondary authenticate, so a working new token that is not the old one is the secondary.
        response = self.http.post(
            f"{AUTH_TOKENS}/Promote", auth=(sid, old_token.reveal())
        )
        if not 200 <= response.status_code < 300:
            raise RotationError(f"promote returned {response.status_code}")
        after = self._wait_for(sid, old_token, 401)
        if after != 401:
            raise RotationError(
                f"old fp {old_token.fp} still gets {after} after promote"
            )
        return [f"promoted fp {new.fp}; old fp {old_token.fp} now 401"]
