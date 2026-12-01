# SPDX-License-Identifier: FSL-1.1-ALv2
"""Cloudflare Turnstile widget secret through rotate_secret with invalidate_immediately false: Cloudflare keeps the old
secret valid for two hours, refuses another rotation meanwhile, and then retires it on its own. A failed write cannot
stop that expiry, so mint first adopts a widget secret that the store does not serve yet instead of rotating again.

https://developers.cloudflare.com/api/resources/turnstile/subresources/widgets/methods/rotate_secret/
https://developers.cloudflare.com/api/resources/turnstile/subresources/widgets/methods/get/
https://developers.cloudflare.com/turnstile/get-started/server-side-validation/
"""

from datetime import datetime
from functools import cached_property

import httpx

from ...gate import Usage, UsageReading
from ...model import Location
from ...providers.base import Minted, Provider, retry_until, sole_value
from ...secret import RotationError, Secret
from ...store import resolved_value

API = "https://api.cloudflare.com/client/v4"
SITEVERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
REJECTED_SECRET = {"invalid-input-secret", "missing-input-secret"}
LIVE_SECRET = {"invalid-input-response"}


class TurnstileWidgetSecret(Provider):
    importable = False

    @classmethod
    def permissions(cls, credential, reg):
        granted = super().permissions(credential, reg)
        if credential.provider.get("account_id"):
            granted.reads.add(Location.parse(credential.provider["account_id"]))
        return granted

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        engine = credential.provider
        if not engine.get("sitekey"):
            raise RotationError(f"{credential.id}: provider.sitekey is required")
        self.sitekey = engine["sitekey"]
        self.timeout_s = float(engine.get("verify_timeout_s", 60))
        self.http = httpx.Client(timeout=30)

    def _read(self, text: str) -> Secret:
        return resolved_value(self.ctx.store, Location.parse(text))

    def _current(self) -> Secret:
        return resolved_value(self.ctx.store, self.credential.locations[0])

    @cached_property
    def _admin(self) -> tuple[str, Secret]:
        return (
            self._read(self.credential.provider["account_id"]).reveal(),
            self._read(self.credential.provider["admin"]["location"]),
        )

    def _widget(self, method: str, suffix: str = "", body: dict | None = None) -> dict:
        account, token = self._admin
        response = self.http.request(
            method,
            f"{API}/accounts/{account}/challenges/widgets/{self.sitekey}{suffix}",
            headers={"Authorization": f"Bearer {token.reveal()}"},
            **({"json": body} if body is not None else {}),
        )
        if response.status_code != 200 or not response.json().get("success"):
            raise RotationError(
                f"Turnstile {method} widgets/{self.sitekey}{suffix} returned {response.status_code}"
            )
        return response.json()["result"]

    def _accepted(self, secret: Secret) -> bool:
        """Siteverify with a dummy token proves the secret's form only: a retired or deleted widget's secret also fails
        only on the token, so this can never show that a secret is retired."""
        response = self.http.post(
            SITEVERIFY,
            data={"secret": secret.reveal(), "response": f"{self.resource_prefix}rotation-probe"},
        )
        if response.status_code != 200:
            raise RotationError(f"siteverify returned {response.status_code}")
        codes = set(response.json().get("error-codes") or [])
        if codes & REJECTED_SECRET:
            return False
        if codes == LIVE_SECRET:
            return True
        raise RotationError(
            f"siteverify answered {sorted(codes)}, neither a secret nor a token rejection"
        )

    def plan(self, old: dict) -> list[str]:
        return [
            f"mint: POST widgets/{self.sitekey}/rotate_secret invalidate_immediately=false (old fp {', '.join(old['value_fps'])}); "
            "a widget secret the store does not serve yet is adopted instead",
            "verify: the widget reports the new secret and siteverify accepts it",
            "revoke after the soak: Cloudflare retires the old secret two hours after rotation; the widget must serve the store's secret",
        ]

    def preflight(self, old: dict) -> list[str]:
        widget = self._widget("GET")
        current = self._current()
        if Secret(widget["secret"]).fp != current.fp:
            return [
                f"widget serves fp {Secret(widget['secret']).fp}, store fp {current.fp}: mint adopts the widget secret"
            ]
        if not self._accepted(current):
            raise RotationError(
                f"siteverify rejects the current secret fp {current.fp}"
            )
        return [
            f"widget {self.sitekey} serves the store's secret, and siteverify accepts it"
        ]

    def mint(self, old: dict) -> Minted:
        served = Secret(self._widget("GET")["secret"])
        if served.fp != self._current().fp:
            return Minted({"token": served}, {"adopted": True})
        result = self._widget(
            "POST", "/rotate_secret", {"invalidate_immediately": False}
        )
        token = Secret(result["secret"])
        if token.fp == served.fp:
            raise RotationError("rotate_secret returned the old secret")
        return Minted({"token": token}, {"rotated_at": self.ctx.now().isoformat()})

    def verify(self, minted: Minted) -> list[str]:
        token = minted.values["token"]
        if Secret(self._widget("GET")["secret"]).fp != token.fp:
            raise RotationError(f"the widget no longer serves fp {token.fp}")
        if not retry_until(self.timeout_s, lambda: self._accepted(token), done=bool):
            raise RotationError(f"siteverify rejects the new secret fp {token.fp}")
        return [f"widget {self.sitekey} serves fp {token.fp}; siteverify accepts it"]

    def abandon(self, minted: Minted) -> list[str]:
        return [
            f"Cloudflare keeps fp {minted.values['token'].fp} as the widget secret and retires the old one two hours "
            "after rotation; rerun the rotation now, which adopts the widget secret (runbook)"
        ]

    def usage(self, old: dict, since: datetime) -> UsageReading:
        return UsageReading(
            Usage.UNKNOWN,
            since,
            [
                "Turnstile has no per-secret usage signal; Cloudflare retires the old secret two hours after rotation"
            ],
        )

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        old_secret = sole_value(prior_values)
        new = self._current()
        if new.fp == old_secret.fp:
            raise RotationError(
                "the store serves the old Turnstile secret; nothing has replaced it"
            )
        if Secret(self._widget("GET")["secret"]).fp != new.fp:
            raise RotationError(
                f"the widget does not serve the store's fp {new.fp}; settle it before revoke"
            )
        if not self._accepted(new):
            raise RotationError(f"siteverify rejects the new secret fp {new.fp}")
        return [
            f"the two-hour grace for old fp {old_secret.fp} is over, so Cloudflare has retired it; widget serves fp {new.fp}"
        ]
