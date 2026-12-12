# SPDX-License-Identifier: FSL-1.1-ALv2
"""Create beside the old token, never roll its value.

https://developers.cloudflare.com/fundamentals/api/how-to/create-via-api/
https://developers.cloudflare.com/api/resources/accounts/subresources/tokens/methods/get/
https://developers.cloudflare.com/api/resources/accounts/subresources/tokens/subresources/permission_groups/methods/list/
https://developers.cloudflare.com/fundamentals/api/get-started/account-owned-tokens/
https://developers.cloudflare.com/api/resources/accounts/subresources/tokens/methods/delete/
https://developers.cloudflare.com/r2/api/tokens/
https://developers.cloudflare.com/api/resources/accounts/methods/list/
https://developers.cloudflare.com/api/resources/zones/methods/list/
"""

import hashlib
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta

import httpx

from ..gate import Usage, UsageReading
from ..model import Location
from ..secret import RotationError, Secret
from ..store import resolved_value
from .base import Minted, Provider, retry_until, sole_value

API = "https://api.cloudflare.com/client/v4"
# S3 error codes for a key the R2 endpoint no longer accepts.
R2_REJECTED = ("InvalidAccessKeyId", "AccessDenied", "Unauthorized")


class CloudflareApiToken(Provider):
    importable = False
    quota_free = True
    abandon_revokes = True

    @classmethod
    def permissions(cls, credential, reg):
        granted = super().permissions(credential, reg)
        if credential.provider.get("account_id"):
            granted.reads.add(Location.parse(credential.provider["account_id"]))
        return granted

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        self.r2 = credential.provider.get("r2", False)
        if credential.provider["owner"] != "account":
            raise RotationError("Cloudflare owner must be account")
        self.timeout_s = float(credential.provider.get("verify_timeout_s", 60))
        self.http = httpx.Client(timeout=30)

    def _read(self, text):
        return resolved_value(self.ctx.store, Location.parse(text))

    def _account(self):
        return self._read(self.credential.provider["account_id"]).reveal()

    def _base(self):
        return f"{API}/accounts/{self._account()}/tokens"

    def _admin(self):
        location = self.credential.provider["admin"]["location"]
        try:
            token = self._read(location)
        except RotationError as error:
            raise RotationError(
                f"Cloudflare admin token at {location} missing or unreadable"
            ) from error
        if not token.reveal().strip() or "placeholder" in token.reveal().lower():
            raise RotationError(
                f"Cloudflare admin token at {location} missing or placeholder"
            )
        return token

    def _request(
        self,
        method,
        suffix="",
        *,
        token=None,
        body=None,
        allow_missing=False,
        params=None,
    ):
        response = self.http.request(
            method,
            self._base() + suffix,
            headers={"Authorization": f"Bearer {(token or self._admin()).reveal()}"},
            params=params,
            **({"json": body} if body is not None else {}),
        )
        if response.status_code == 404 and allow_missing:
            return None
        if response.status_code not in {200, 201}:
            permission = (
                " Account API Tokens Write required."
                if response.status_code in {401, 403}
                else ""
            )
            raise RotationError(
                f"Cloudflare {method} tokens{suffix}: HTTP {response.status_code}.{permission}"
            )
        payload = response.json()
        if payload.get("success") is not True:
            raise RotationError(
                f"Cloudflare {method} tokens{suffix}: success is not true"
            )
        return payload["result"]

    def _active(self, token, expected=None):
        result = self._request("GET", "/verify", token=token)
        if (
            result.get("status") != "active"
            or not result.get("id")
            or (expected and result["id"] != expected)
        ):
            raise RotationError(
                "Cloudflare verify did not return the expected active token"
            )
        return result["id"]

    def _values(self):
        return {
            loc.key: resolved_value(self.ctx.store, loc)
            for loc in self.credential.locations
        }

    def require_one_value(self, values):
        if self.r2:
            self.require_one_value_per_key(values)
        else:
            super().require_one_value(values)

    def rotated_keys(self):
        return {"R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"} if self.r2 else None

    def identify(self, current):
        values = {loc.key: record.value for loc, record in current.items()}
        token = (
            None
            if self.r2
            else sole_value({loc: r.value for loc, r in current.items()})
        )
        key_id = values["R2_ACCESS_KEY_ID"].reveal() if self.r2 else self._active(token)
        details = self._request("GET", f"/{key_id}")
        if details.get("id") != key_id or details.get("status") != "active":
            raise RotationError("Cloudflare current account token is not active")
        return {
            "token_id": key_id,
            "value_fps": sorted({r.value.fp for r in current.values()}),
        }

    def plan(self, old):
        return [
            f"mint: POST {self._base()} with the old token's policies; old stays valid",
            "verify: new account token returns matching active id; R2 also lists one object through isolated S3 credentials",
            "propagate: store batch per environment; every consumer re-reads or redeploys",
            "automatic DELETE old account token after pickup and usage gates",
        ]

    def _mint_name_prefix(self):
        return f"{self.resource_prefix}{self.credential.id.rsplit('/', 1)[-1]}-"

    def _template(self, old):
        details = self._request("GET", f"/{old['token_id']}")
        if (
            details.get("id") != old["token_id"]
            or details.get("status") != "active"
            or not details.get("policies")
        ):
            raise RotationError("Cloudflare old token has no active policy template")
        body = {
            "name": f"{self._mint_name_prefix()}{self.ctx.now():%Y%m%d%H%M%S}",
            "policies": [
                {
                    "effect": p["effect"],
                    "resources": p["resources"],
                    "permission_groups": [
                        {"id": g["id"]} for g in p["permission_groups"]
                    ],
                }
                for p in details["policies"]
            ],
        }
        for key in ("condition", "not_before", "expires_on"):
            if details.get(key) is not None:
                body[key] = details[key]
        return body

    def preflight(self, old):
        self._template(old)
        if self._active(self._admin()) == old["token_id"]:
            raise RotationError(
                "Cloudflare rotator must be separate from the token being rotated"
            )
        return [
            "separate account rotator verified; current account policies checked"
        ]

    def mint(self, old):
        result = self._request("POST", body=self._template(old))
        token = Secret(result["value"])
        values = {"token": token}
        if self.r2:
            values.update(
                R2_ACCESS_KEY_ID=Secret(result["id"]),
                R2_SECRET_ACCESS_KEY=Secret(
                    hashlib.sha256(token.reveal().encode()).hexdigest()
                ),
            )
        return Minted(values, {"token_id": result["id"]})

    def _s3_list(self, values):
        with tempfile.TemporaryDirectory() as home:
            return subprocess.run(
                [
                    "aws",
                    "s3api",
                    "list-objects-v2",
                    "--bucket",
                    self.credential.provider["verify_bucket"],
                    "--max-keys",
                    "1",
                    "--endpoint-url",
                    f"https://{self._account()}.r2.cloudflarestorage.com",
                    "--region",
                    "auto",
                ],
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": home,
                    "AWS_CONFIG_FILE": os.devnull,
                    "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
                    "AWS_EC2_METADATA_DISABLED": "true",
                    "AWS_ACCESS_KEY_ID": values["R2_ACCESS_KEY_ID"].reveal(),
                    "AWS_SECRET_ACCESS_KEY": values["R2_SECRET_ACCESS_KEY"].reveal(),
                },
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=60,
            )

    def _s3(self, values):
        # The token API sees a new token before the R2 S3 endpoint accepts its derived pair.
        result = retry_until(
            self.timeout_s, lambda: self._s3_list(values), lambda r: not r.returncode
        )
        if result.returncode:
            code = re.search(r"An error occurred \((\w+)\)", result.stderr or "")
            raise RotationError(
                "Cloudflare new R2 pair failed isolated S3 list-objects-v2"
                + (f" ({code[1]})" if code else "")
                + f" for {self.timeout_s:.0f}s"
            )

    def _old_r2_rejected(self, prior):
        result = self._s3_list(prior)
        if not result.returncode:
            return False
        if any(f"({code})" in (result.stderr or "") for code in R2_REJECTED):
            return True
        raise RotationError(
            "Cloudflare old R2 pair S3 probe failed without an auth rejection; retirement not proven"
        )

    def verify(self, minted):
        retry_until(
            self.timeout_s,
            lambda: self._active(minted.values["token"], minted.handle["token_id"]),
            retry_on=(RotationError,),
        )
        if self.r2:
            self._s3(minted.values)
        self._consumer_probe(minted.values["token"])
        return [
            "new token verified active with matching id"
            + ("; isolated R2 S3 list succeeded" if self.r2 else "")
        ]

    def _consumer_probe(self, token):
        kind = self.credential.provider.get("verify_consumer")
        if not kind:
            return
        headers = {"Authorization": f"Bearer {token.reveal()}"}
        if kind == "account-members":
            for suffix in ("members", "iam/permission_groups", "iam/resource_groups"):
                response = self.http.get(
                    f"{API}/accounts/{self._account()}/{suffix}", headers=headers
                )
                if (
                    response.status_code != 200
                    or response.json().get("success") is not True
                ):
                    raise RotationError(
                        f"Cloudflare new ops token cannot read {suffix}"
                    )
        elif kind == "zone-settings":
            zone = self.credential.provider["zone_id"]
            response = self.http.get(
                f"{API}/zones/{zone}/settings/ipv6", headers=headers
            )
            if (
                response.status_code != 200
                or response.json().get("success") is not True
            ):
                raise RotationError(
                    "Cloudflare new settings token cannot read zone IPv6 setting"
                )
        elif kind == "zone-analytics":
            zone = self.credential.provider["zone_id"]
            day = (self.ctx.now() - timedelta(days=1)).date().isoformat()
            query = """{ viewer { zones(filter: {zoneTag: "%s"}) {
              httpRequests1dGroups(limit: 1, filter: {date: "%s"}) {
                dimensions { date } sum { requests cachedRequests responseStatusMap { edgeResponseStatus requests } }
              }
            } } }""" % (zone, day)
            response = self.http.post(
                f"{API}/graphql", headers=headers, json={"query": query}
            )
            if response.status_code != 200:
                raise RotationError(
                    "Cloudflare new analytics token GraphQL HTTP failure"
                )
            payload = response.json()
            zones = ((payload.get("data") or {}).get("viewer") or {}).get("zones")
            if (
                payload.get("errors")
                or not zones
                or "httpRequests1dGroups" not in zones[0]
            ):
                raise RotationError(
                    "Cloudflare new analytics token cannot query CDN dataset"
                )
        else:
            raise RotationError("Cloudflare unsupported consumer verification")

    def infisical_values(self, minted, current):
        if self.r2:
            return {loc: minted.values[loc.key] for loc in current}
        return super().infisical_values(minted, current)

    def _delete(self, token_id):
        self._request("DELETE", f"/{token_id}")

    def foreign_mint(self, handle, served):
        token_id = handle.get("token_id")
        if token_id == served["token_id"]:
            return f"token {token_id} is the one the store serves"
        details = self._request("GET", f"/{token_id}", allow_missing=True)
        if details is not None and not str(details.get("name", "")).startswith(self._mint_name_prefix()):
            return f"token {token_id} is not named {self._mint_name_prefix()}*, as this entry's mints are"
        return None

    def _require_pinned_old(self, old, prior):
        """The journaled token id must be the pinned old value's own: its R2 key id, or the id Cloudflare verifies."""
        if self.r2:
            pinned_id = prior["R2_ACCESS_KEY_ID"].reveal() if "R2_ACCESS_KEY_ID" in prior else None
        else:
            response = self.http.get(
                self._base() + "/verify",
                headers={"Authorization": f"Bearer {sole_value(prior).reveal()}"},
            )
            payload = response.json() if response.status_code == 200 else {}
            pinned_id = (payload.get("result") or {}).get("id") if payload.get("success") is True else None
        if pinned_id != old["token_id"]:
            raise RotationError(
                f"Cloudflare token {old['token_id']} is not the pinned old token; not deleting it"
            )

    def abandon(self, minted):
        self._delete(minted.handle["token_id"])
        return ["deleted unverified Cloudflare token " + minted.handle["token_id"]]

    def usage(self, old, since: datetime):
        details = self._request("GET", f"/{old['token_id']}", allow_missing=True)
        if details is None:
            return UsageReading(Usage.UNUSED, since, ["old token already deleted"])
        used = details.get("last_used_on")
        if used and datetime.fromisoformat(used.replace("Z", "+00:00")) > since:
            return UsageReading(
                Usage.IN_USE, since, ["old token last_used_on advanced after cutover"]
            )
        # Cloudflare documents last_used_on, but no freshness bound, so it cannot prove disuse.
        return UsageReading(
            Usage.UNKNOWN,
            since,
            [
                "Cloudflare last_used_on has no documented freshness SLA; require complete consumers, pickups and no unmanaged copies"
            ],
        )

    def _old_rejected(self, old, prior_values):
        response = self.http.get(
            self._base() + "/verify",
            headers={"Authorization": f"Bearer {sole_value(prior_values).reveal()}"},
        )
        if response.status_code == 401:
            return True
        if response.status_code != 200:
            raise RotationError(
                f"Cloudflare old-token verification HTTP {response.status_code}; retirement not proven"
            )
        payload = response.json()
        result = payload.get("result") or {}
        if payload.get("success") is not True:
            raise RotationError(
                "Cloudflare old-token verification failed; retirement not proven"
            )
        if result.get("id") != old["token_id"]:
            raise RotationError("Cloudflare pinned old token identity mismatch")
        return result.get("status") in {"disabled", "expired"}

    def revoke(self, old, prior_values):
        values = self._values()
        prior = {loc.key: value for loc, value in prior_values.items()}
        if self.r2:
            new_id = values["R2_ACCESS_KEY_ID"].reveal()
            if new_id == old["token_id"]:
                raise RotationError("the store still serves the old Cloudflare token")
            self._s3(values)
        else:
            new_id = self._active(next(iter(values.values())))
            if new_id == old["token_id"]:
                raise RotationError("the store still serves the old Cloudflare token")
            self._consumer_probe(next(iter(values.values())))
        if self._active(self._admin()) in {old["token_id"], new_id}:
            raise RotationError(
                "Cloudflare rotator must be separate from rotated tokens"
            )
        if self._request("GET", f"/{old['token_id']}", allow_missing=True) is not None:
            self._require_pinned_old(old, prior)
            self._delete(old["token_id"])
        gone = retry_until(
            self.timeout_s,
            lambda: self._request("GET", f"/{old['token_id']}", allow_missing=True),
            lambda result: result is None,
        )
        if gone is not None:
            raise RotationError("Cloudflare old token still listed after DELETE")
        if self.r2:
            if not self.rotated_keys() <= prior.keys():
                raise RotationError("Cloudflare R2 revoke needs the pinned old pair")
            # Deletion from the token API alone does not prove the S3 endpoint rejects the old pair.
            if not retry_until(
                self.timeout_s, lambda: self._old_r2_rejected(prior), bool
            ):
                raise RotationError(
                    "Cloudflare old R2 pair still authenticates after DELETE"
                )
        elif not retry_until(
            self.timeout_s, lambda: self._old_rejected(old, prior_values), bool
        ):
            raise RotationError("Cloudflare old token still authenticates after DELETE")
        return [f"deleted old Cloudflare token {old['token_id']}"]
