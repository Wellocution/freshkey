# SPDX-License-Identifier: FSL-1.1-ALv2
"""OAuth authorization overlap, including read tokens managed by a separate R0 token.

https://devcenter.heroku.com/articles/oauth#scopes
https://devcenter.heroku.com/articles/platform-api-reference#oauth-authorization
Read excludes /account; verify the runner's actual GET /apps/{app} instead.
"""

import json
import os
import subprocess
from datetime import datetime

import httpx

from ...cutover import parse_time
from ...gate import Usage, UsageReading, combine
from ...model import Location, SecretRecord
from ...providers.base import Minted, Provider, retry_until
from ...secret import RotationError, Secret, cli_error, fingerprint
from ...store import resolved_value

HEROKU_API = "https://api.heroku.com"
ACCEPT = "application/vnd.heroku+json; version=3"


def heroku(*args: str, token: Secret | None = None) -> str:
    """The CLI acts as the operator, or as `token` when given, never as an injected HEROKU_API_KEY, which may be the
    token being rotated."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("HEROKU_API_KEY", "HEROKU_API_TOKEN")
    }
    if token is not None:
        env["HEROKU_API_KEY"] = token.reveal()
    result = subprocess.run(
        ["heroku", *args],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        raise RotationError(
            f"heroku {args[0]} failed: {cli_error(result.stderr, [token.reveal()] if token else ())}"
        )
    return result.stdout


def _heroku_request(
    method: str,
    path: str,
    token: Secret,
    body: dict | None = None,
    range_header: str | None = None,
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token.reveal()}", "Accept": ACCEPT}
    if range_header:
        headers["Range"] = range_header
    response = httpx.request(
        method,
        f"{HEROKU_API}{path}",
        json=body,
        timeout=30,
        headers=headers,
    )
    if not 200 <= response.status_code < 300:
        raise RotationError(f"Heroku {method} {path} returned {response.status_code}")
    return response


def heroku_api(method: str, path: str, token: Secret, body: dict | None = None):
    response = _heroku_request(method, path, token, body)
    return response.json() if response.content else {}


def heroku_authorizations(token: Secret) -> list[dict]:
    authorizations, seen_ranges = [], set()
    range_header = None
    while True:
        response = _heroku_request(
            "GET",
            "/oauth/authorizations",
            token,
            range_header=range_header,
        )
        page = response.json()
        if not isinstance(page, list):
            raise RotationError("Heroku authorization list is not an array")
        authorizations.extend(page)
        next_range = response.headers.get("Next-Range")
        if not next_range and response.status_code != 206:
            return authorizations
        if not next_range or next_range in seen_ranges:
            raise RotationError(
                "Heroku authorization pagination is incomplete or repeated"
            )
        seen_ranges.add(next_range)
        range_header = next_range


class HerokuAuthorization(Provider):
    quota_free = True
    revoke_needs_old_value = False

    @classmethod
    def permissions(cls, credential, reg):
        granted = super().permissions(credential, reg)
        granted.clis.add("heroku")
        return granted

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        self.management_location = (
            Location.parse(credential.provider["management_token"])
            if credential.provider.get("management_token")
            else None
        )
        self.verify_apps = credential.provider.get("verify_apps") or []
        if self.management_location and not self.verify_apps:
            raise RotationError("managed read authorizations need provider.verify_apps")

    @property
    def _api_mode(self) -> bool:
        return self.ctx.runner or self.management_location is not None

    def _management_token(self) -> Secret:
        if self.management_location:
            return resolved_value(self.ctx.store, self.management_location)
        return self._current_token()

    def _current_token(self) -> Secret:
        return resolved_value(self.ctx.store, self.credential.locations[0])

    def _authorizations(self) -> list[dict]:
        if self._api_mode:
            return heroku_authorizations(self._management_token())
        return json.loads(heroku("authorizations", "--json"))

    def _by_fingerprint(self) -> dict[str, dict]:
        return {
            fingerprint(a["access_token"]["token"]): a
            for a in self._authorizations()
            if (a.get("access_token") or {}).get("token")
        }

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        by_fp = self._by_fingerprint()
        matched, unmatched = {}, []
        for location, record in sorted(current.items()):
            auth = by_fp.get(record.value.fp)
            if auth is None:
                unmatched.append(str(location))
            else:
                matched[auth["id"]] = {
                    "description": auth.get("description"),
                    "updated_at": auth.get("updated_at"),
                    "scope": auth.get("scope") or ["global"],
                    "user_id": auth["user"]["id"],
                }
        return {
            "authorizations": matched,
            "unmatched_locations": unmatched,
            "value_fps": sorted({r.value.fp for r in current.values()}),
        }

    def imported_handle(self, old_authorization_id: str | None) -> dict:
        if not old_authorization_id:
            raise RotationError(
                "heroku_authorization import needs --old-authorization-id"
            )
        served = self._by_fingerprint().get(self._current_token().fp)
        if served is None or served["id"] == old_authorization_id:
            raise RotationError(
                f"--old-authorization-id {old_authorization_id} is the authorization the store serves, or no live "
                "authorization holds the served token to tell them apart"
            )
        info = json.loads(heroku("authorizations:info", old_authorization_id, "--json"))
        return {
            "authorizations": {
                old_authorization_id: {"imported": True, "user_id": info["user"]["id"]}
            }
        }

    def plan(self, old: dict) -> list[str]:
        lines = [
            f"old authorization {auth_id} ({info['description']}, scope {','.join(info['scope'])}, last used {info['updated_at']})"
            for auth_id, info in old["authorizations"].items()
        ]
        lines.append(
            "mint: POST /oauth/authorizations with the management token, same scope, token held in memory"
            if self._api_mode
            else "mint: heroku authorizations:create --short with the same scope, token captured in memory"
        )
        lines.append(
            "verify: new read token can read every configured app"
            if self.verify_apps
            else "verify: GET api.heroku.com/account with the new token returns the same user"
        )
        return lines

    def preflight(self, old: dict) -> list[str]:
        if old["unmatched_locations"]:
            raise RotationError(
                f"no live Heroku authorization matches {old['unmatched_locations']}; usage and revoke would be blind"
            )
        if len({info["user_id"] for info in old["authorizations"].values()}) != 1:
            raise RotationError("locations hold tokens of different Heroku users")
        if self.management_location:
            if any(
                info["scope"] != ["read"] for info in old["authorizations"].values()
            ):
                raise RotationError(
                    "managed authorization must have exactly read scope"
                )
            self._revoking_token(old, self._live())
        return [
            f"preflight ok: {len(old['authorizations'])} authorization(s) matched by fingerprint"
        ]

    def mint(self, old: dict) -> Minted:
        [info, *_] = old["authorizations"].values()
        location = self.credential.locations[0]
        description = f"{location.path.removeprefix('/')} {location.key} (rotated {self.ctx.now().date()})"
        if self._api_mode:
            return self._mint_with_management_token(info, description)
        token = Secret(
            heroku(
                "authorizations:create",
                "--short",
                "--description",
                description,
                "--scope",
                ",".join(info["scope"]),
            ).strip()
        )
        created = self._by_fingerprint().get(token.fp)
        if created is None:
            raise RotationError(
                "minted token is not in `heroku authorizations`; revoke it by description by hand"
            )
        return Minted(
            {"token": token},
            {
                "authorization_id": created["id"],
                "description": description,
                "user_id": info["user_id"],
            },
        )

    def _mint_with_management_token(self, info: dict, description: str) -> Minted:
        created = heroku_api(
            "POST",
            "/oauth/authorizations",
            self._management_token(),
            {"description": description, "scope": info["scope"]},
        )
        token = Secret((created.get("access_token") or {}).get("token") or "")
        if not token.reveal() or not created.get("id"):
            raise RotationError(
                "Heroku created an authorization without a token or id; revoke it by description by hand"
            )
        return Minted(
            {"token": token},
            {
                "authorization_id": created["id"],
                "description": description,
                "user_id": info["user_id"],
            },
        )

    def verify(self, minted: Minted) -> list[str]:
        if self.verify_apps:
            created = self._by_fingerprint().get(minted.values["token"].fp)
            if (
                created is None
                or created.get("scope") != ["read"]
                or created["user"]["id"] != minted.handle["user_id"]
            ):
                raise RotationError(
                    "new authorization must be read scoped and owned by the same user"
                )
            lines = []
            for app in self.verify_apps:
                info = retry_until(
                    30,
                    lambda: heroku_api("GET", f"/apps/{app}", minted.values["token"]),
                    retry_on=(RotationError,),
                )
                if info.get("name") != app or not info.get("released_at"):
                    raise RotationError(
                        f"new read token: {app} missing name or released_at"
                    )
                lines.append(
                    f"new read token: GET /apps/{app} 200, released_at present"
                )
            return lines
        response = httpx.get(
            f"{HEROKU_API}/account",
            timeout=30,
            headers={
                "Authorization": f"Bearer {minted.values['token'].reveal()}",
                "Accept": "application/vnd.heroku+json; version=3",
            },
        )
        if response.status_code != 200:
            raise RotationError(
                f"new token: GET /account returned {response.status_code}"
            )
        if response.json().get("id") != minted.handle["user_id"]:
            raise RotationError(
                "new token belongs to a different Heroku user than the old one"
            )
        return ["new token: GET /account 200, same user as the old token"]

    abandon_revokes = True

    @property
    def abandons_by_handle(self) -> bool:
        """Without a management token the API deletes the new authorization with the minted token itself."""
        return not self._api_mode or self.management_location is not None

    def abandon(self, minted: Minted) -> list[str]:
        if self._api_mode:
            heroku_api(
                "DELETE",
                f"/oauth/authorizations/{minted.handle['authorization_id']}",
                self._management_token()
                if self.management_location
                else minted.values["token"],
            )
        else:
            heroku("authorizations:revoke", minted.handle["authorization_id"])
        return [
            f"revoked unverified new authorization {minted.handle['authorization_id']}"
        ]

    def _live(self) -> dict[str, dict]:
        return {a["id"]: a for a in self._authorizations()}

    @staticmethod
    def _already_revoked(auth_id: str, info: dict, live: dict[str, dict]) -> bool:
        """Absent from the list means revoked only when the login is the old authorization's own user."""
        if auth_id in live:
            return False
        owners = {a["user"]["id"] for a in live.values()}
        if info.get("user_id") is None or owners != {info["user_id"]}:
            raise RotationError(
                f"{auth_id} is not in `heroku authorizations` and this login is not confirmed as its user; log in as that user"
            )
        return True

    def usage(self, old: dict, since: datetime) -> UsageReading:
        try:
            live = self._live()
        except (RotationError, ValueError) as error:
            return UsageReading(
                Usage.FAILED,
                since,
                [f"heroku authorizations: failed ({str(error)[:120]})"],
            )
        readings, evidence = [], []
        for auth_id, info in old["authorizations"].items():
            try:
                if self._already_revoked(auth_id, info, live):
                    readings.append((auth_id, Usage.UNUSED))
                    evidence.append(f"{auth_id}: already revoked")
                    continue
                updated_at = parse_time(live[auth_id]["updated_at"])
            except (RotationError, KeyError, TypeError, ValueError) as error:
                readings.append((auth_id, Usage.FAILED))
                evidence.append(f"{auth_id}: failed ({str(error)[:120]})")
                continue
            readings.append(
                (auth_id, Usage.IN_USE if updated_at > since else Usage.UNKNOWN)
            )
            evidence.append(f"{auth_id}: updated_at {updated_at.isoformat()}")
        return UsageReading(combine(readings), since, evidence)

    def _revoking_token(self, old: dict, live: dict[str, dict]) -> Secret:
        """The token the store serves now, which must be a live authorization other than the ones being revoked."""
        token = self._management_token()
        own = [
            a["id"]
            for a in live.values()
            if (a.get("access_token") or {}).get("token") == token.reveal()
        ]
        if len(own) != 1 or own[0] in old["authorizations"]:
            raise RotationError(
                "the token the store serves is not a live authorization distinct from the old one; not revoking with it"
            )
        if self.management_location:
            manager = live[own[0]]
            owners = {info["user_id"] for info in old["authorizations"].values()}
            if manager["user"]["id"] not in owners or manager.get("scope") != [
                "global"
            ]:
                raise RotationError(
                    "management authorization must be global and owned by the same user"
                )
        return token

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        live = self._live()
        token = self._revoking_token(old, live)
        if self.management_location:
            current = self._current_token()
            if not any(
                auth_id not in old["authorizations"]
                and (auth.get("access_token") or {}).get("token") == current.reveal()
                and auth.get("scope") == ["read"]
                for auth_id, auth in live.items()
            ):
                raise RotationError(
                    "the store must serve a distinct live read authorization before revoke"
                )
            [owner] = {info["user_id"] for info in old["authorizations"].values()}
            self.verify(Minted({"token": current}, {"user_id": owner}))
        lines = []
        for auth_id, info in old["authorizations"].items():
            if self._already_revoked(auth_id, info, live):
                lines.append(f"authorization {auth_id} already revoked")
                continue
            if self._api_mode:
                heroku_api("DELETE", f"/oauth/authorizations/{auth_id}", token)
            else:
                heroku("authorizations:revoke", auth_id)
            remaining = retry_until(30, self._live, lambda auths: auth_id not in auths)
            if auth_id in remaining:
                raise RotationError(
                    f"authorization {auth_id} still listed after revoke"
                )
            lines.append(f"revoked authorization {auth_id}")
        return lines
