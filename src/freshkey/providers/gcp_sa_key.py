# SPDX-License-Identifier: FSL-1.1-ALv2
"""User-managed GCP service-account keys, verified as the service account."""

import base64
import binascii
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from google.auth import crypt, jwt

from .. import state
from ..gate import Usage, UsageReading
from ..model import Location, SecretRecord
from ..store import is_reference, resolved_value
from ..secret import RotationError, Secret, cli_error, require_https, shown
from ..permissions import Grant, engine_field, project_of
from .base import DisableThenDelete, Minted, Provider, retry_until
from . import GCP_SA_KEY

KEY_PERMISSIONS = (
    "iam.serviceAccountKeys.create",
    "iam.serviceAccountKeys.delete",
    "iam.serviceAccountKeys.disable",
    "iam.serviceAccountKeys.list",
    "iam.serviceAccounts.get",
)

MAX_KEYS_PER_SA = 10
JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
MONITORING = "https://monitoring.googleapis.com/v3"
AUTHN_METRIC = "iam.googleapis.com/service_account/key/authn_events_count"
METRIC_RETENTION = timedelta(weeks=6)
TOKENINFO = "https://oauth2.googleapis.com/tokeninfo"
CREDENTIAL_FILE_VAR = "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"
DISABLED = "gcp-key-disabled"


def gcloud_env(runner: bool) -> dict[str, str]:
    """CLOUDSDK_AUTH_* (credential file, access token, impersonation) could be the key being rotated, so it is dropped;
    the runner keeps a credential file only when it is workload identity federation, which holds no key."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLOUDSDK_AUTH_")}
    path = os.environ.get(CREDENTIAL_FILE_VAR)
    if runner and path:
        try:
            kind = json.loads(Path(path).read_text()).get("type")
        except (OSError, ValueError, AttributeError):
            kind = None
        if kind != "external_account":
            raise RotationError(
                f"runner mode accepts only a workload identity federation (external_account) file in {CREDENTIAL_FILE_VAR}"
            )
        env[CREDENTIAL_FILE_VAR] = path
    return env


def gcloud(*args: str, runner: bool = False) -> str:
    """Runs as the operator's own gcloud login, or the runner's federated identity."""
    env = gcloud_env(runner)
    result = subprocess.run(
        ["gcloud", *args, "--quiet"],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        raise RotationError(
            f"gcloud {' '.join(args[:4])} failed: {cli_error(result.stderr)}"
        )
    return result.stdout


def decode_key(value: Secret) -> tuple[str, dict]:
    """(encoding, key info) for a service-account key held as raw JSON or base64 of it."""
    text = value.reveal().strip()
    try:
        if text.startswith("{"):
            encoding, info = "json", json.loads(text)
        else:
            encoding = "base64"
            info = json.loads(base64.b64decode(text, validate=True).decode())
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise RotationError(
            f"fp {value.fp} is not a service-account key (raw JSON or base64 of it)"
        ) from None
    if not isinstance(info, dict) or info.get("type") != "service_account":
        raise RotationError(f"fp {value.fp} is not a service-account key")
    for field in ("client_email", "private_key_id", "private_key", "project_id"):
        if not info.get(field):
            raise RotationError(f"fp {value.fp}: service-account key lacks {field}")
    return encoding, info


def encode_key(info: dict, encoding: str) -> Secret:
    compact = json.dumps(info, separators=(",", ":"))
    if encoding == "base64":
        return Secret(base64.b64encode(compact.encode()).decode())
    return Secret(compact)


def access_token(info: dict, scopes: list[str], subject: str | None) -> Secret:
    issued = int(time.time())
    claims = {
        "iss": info["client_email"],
        "scope": " ".join(scopes),
        "aud": info["token_uri"],
        "iat": issued,
        "exp": issued + 600,
    }
    if subject:
        claims["sub"] = subject
    assertion = jwt.encode(crypt.RSASigner.from_service_account_info(info), claims)
    try:
        response = httpx.post(
            info["token_uri"],
            data={"grant_type": JWT_BEARER, "assertion": assertion.decode()},
            timeout=30,
        )
        if response.status_code != 200:
            raise RotationError(
                f"token exchange returned {response.status_code}; response suppressed"
            )
        token = response.json()["access_token"]
        if not isinstance(token, str) or not token:
            raise RotationError(
                "token exchange returned no access token; response suppressed"
            )
        return Secret(token)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise RotationError(
            "token exchange transport or JSON failure; response suppressed"
        ) from None


def operator_access_token(runner: bool = False) -> Secret:
    return Secret(gcloud("auth", "print-access-token", runner=runner).strip())


def token_principals(token: Secret) -> set[str]:
    """Who a gcloud access token authenticates as: email, authorized party and subject (a service account's unique id)."""
    response = httpx.post(TOKENINFO, data={"access_token": token.reveal()}, timeout=30)
    if response.status_code != 200:
        raise RotationError(
            f"tokeninfo returned {response.status_code}; cannot tell who gcloud runs as"
        )
    info = response.json()
    return {str(info[k]) for k in ("email", "azp", "sub") if info.get(k)}


def _bucket(identity: str) -> tuple[datetime, datetime]:
    """Start and end of an `_authn_points` point; a point without a start is the instant at its end."""
    interval = json.loads(identity)[2]
    end = datetime.fromisoformat(interval["endTime"])
    start = interval.get("startTime")
    return (datetime.fromisoformat(start) if start else end, end)


class GcpSaKey(DisableThenDelete, Provider):
    key_field = "key_id"
    disabled_action = DISABLED
    disabled_word = "disabled"
    disable_verb = "disabled"

    importable = False
    overlapping_retirements = True
    delete_on_usage_alone = True

    @classmethod
    def permissions(cls, credential, reg):
        granted = super().permissions(credential, reg)
        email = engine_field(credential, "service_account")
        granted.gcp_service_accounts.add(email)
        granted.grants |= {
            Grant("gcp", permission, f"projects/{project_of(email)}/serviceAccounts/{email}") for permission in KEY_PERMISSIONS
        }
        granted.gcp_project_roles.add((project_of(email), "roles/monitoring.viewer"))
        return granted

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        self.check = credential.provider.get("verify")
        if self.check is None:
            self.check = {}
        if not isinstance(self.check, dict):
            raise RotationError("provider.verify must be a mapping")
        self.attribution_fallback = credential.provider.get("attribution_fallback", False)
        if not isinstance(self.attribution_fallback, bool) or (
            self.attribution_fallback and not self.check.get("subject")
        ):
            raise RotationError(
                "attribution_fallback must be boolean and requires verify.subject for domain-wide delegation"
            )
        if self.attribution_fallback and credential.soak < timedelta(minutes=10):
            raise RotationError(
                "attribution_fallback requires a soak of at least 10m for every cadence"
            )
        self.soak_only = credential.provider.get("soak_only", False)
        if not isinstance(self.soak_only, bool):
            raise RotationError("soak_only must be boolean")
        self.verify_timeout_s = float(credential.provider.get("verify_timeout_s", 120))

    def _gcloud(self, *args: str) -> str:
        return gcloud(*args, runner=self.ctx.runner)

    def _describe(self, old: dict) -> dict:
        return json.loads(
            self._gcloud(
                "iam",
                "service-accounts",
                "describe",
                old["service_account"],
                f"--project={old['project']}",
                "--format=json",
            )
        )

    def _require_caller_is_not(self, old: dict) -> None:
        """gcloud must never run as the service account whose key is rotated."""
        described = self._describe(old)
        rotated = {old["service_account"], str(described.get("uniqueId") or "")} - {""}
        principals = token_principals(operator_access_token(self.ctx.runner))
        if principals & rotated:
            raise RotationError(
                f"gcloud is authenticated as {old['service_account']}, the account being rotated; "
                "use your own login or the runner's federated identity"
            )

    def _identities(self, values: dict[Location, Secret]) -> dict[tuple, list[str]]:
        groups: dict[tuple, list[str]] = {}
        for location, value in sorted(values.items()):
            _, info = decode_key(value)
            identity = (info["client_email"], info["private_key_id"])
            groups.setdefault(identity, []).append(str(location))
        return groups

    def require_one_value(self, values: dict[Location, Secret]) -> None:
        """One key of one service account everywhere; raw and base64 copies of it count as one."""
        groups = self._identities(values)
        if len(groups) > 1:
            listed = "; ".join(
                f"{email} key {key_id[:8]}: {', '.join(locations)}"
                for (email, key_id), locations in groups.items()
            )
            raise RotationError(
                f"{self.credential.id}: literal locations hold {len(groups)} different keys ({listed}); "
                "make them one key, or split the entry, before rotating or revoking"
            )

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        _, info = decode_key(next(iter(current.values())).value)
        return {
            "service_account": info["client_email"],
            "project": info["project_id"],
            "key_id": info["private_key_id"],
            "value_fps": sorted({record.value.fp for record in current.values()}),
        }

    def _account_args(self, old: dict) -> list[str]:
        return [
            f"--iam-account={old['service_account']}",
            f"--project={old['project']}",
        ]

    def _keys(self, old: dict) -> dict[str, dict]:
        listed = json.loads(
            self._gcloud(
                "iam",
                "service-accounts",
                "keys",
                "list",
                *self._account_args(old),
                "--managed-by=user",
                "--format=json",
            )
        )
        return {key["name"].rsplit("/", 1)[-1]: key for key in listed}

    def plan(self, old: dict) -> list[str]:
        return [
            f"old key {old['key_id'][:8]} of {old['service_account']}",
            "mint: gcloud iam service-accounts keys create into a 0700 temp dir, read into memory, file deleted",
            f"verify: token as the service account ({', '.join(self.check.get('scopes') or [])}), "
            f"{self.check.get('method', 'GET')} {self.check.get('url')} expects {self.check.get('expect_status', 200)}",
            "usage: Cloud Monitoring old-key authn events; lockstep with the replacement since creation is unknown-by-attribution",
            f"revoke: gcloud iam service-accounts keys disable of the old key id, then delete it once {self.disable_soak} has passed since, in a later run",
        ]

    def preflight(self, old: dict) -> list[str]:
        if not self.check.get("url") or not self.check.get("scopes"):
            raise RotationError(
                f"{self.credential.id}: provider.verify needs url and scopes"
            )
        require_https(self.check["url"], f"{self.credential.id}: provider.verify.url")
        self._require_caller_is_not(old)
        keys = self._keys(old)
        if old["key_id"] not in keys:
            raise RotationError(
                f"key {old['key_id'][:8]} held in the store is not a user-managed key of {old['service_account']}"
            )
        if keys[old["key_id"]].get("disabled"):
            raise RotationError(
                f"key {old['key_id'][:8]} held in the store is already disabled"
            )
        active = [key_id for key_id, key in keys.items() if not key.get("disabled")]
        if len(keys) >= MAX_KEYS_PER_SA:
            raise RotationError(
                f"{old['service_account']} has {len(keys)} keys, the GCP limit is {MAX_KEYS_PER_SA}; "
                "delete disabled or unused ones first"
            )
        lines = [
            f"preflight ok: {old['key_id'][:8]} is active, {len(keys)} user-managed key(s) on the account"
        ]
        others = sorted(key_id[:8] for key_id in active if key_id != old["key_id"])
        if others:
            lines.append(
                f"other active keys not held by this entry (unknown holders): {', '.join(others)}"
            )
        return lines

    def mint(self, old: dict) -> Minted:
        workdir = Path(tempfile.mkdtemp(prefix="gcp-sa-key-"))
        path = workdir / "key.json"
        created_at = self.ctx.now()
        try:
            self._gcloud(
                "iam",
                "service-accounts",
                "keys",
                "create",
                str(path),
                *self._account_args(old),
            )
            raw = Secret(path.read_text())
        finally:
            path.unlink(missing_ok=True)
            workdir.rmdir()
        try:
            _, info = decode_key(raw)
            if info["client_email"] != old["service_account"]:
                raise RotationError(
                    f"minted key belongs to {info['client_email']}, not {old['service_account']}"
                )
            if info["private_key_id"] == old["key_id"]:
                raise RotationError("minted key has the old key id")
        except Exception as error:
            self._delete_unusable_mint(old, raw, created_at, error)
            raise
        return Minted(
            {"key": Secret(json.dumps(info, separators=(",", ":")))},
            {
                "key_id": info["private_key_id"],
                "service_account": old["service_account"],
                "project": old["project"],
            },
        )

    def _delete_unusable_mint(
        self, old: dict, raw: Secret, created_at, error: Exception
    ) -> None:
        """A key created but not usable is deleted at once, so no live key outlives a failed mint."""
        try:
            parsed = json.loads(raw.reveal())
            key_id, account = parsed["private_key_id"], parsed["client_email"]
        except (ValueError, KeyError, TypeError):
            error.add_note(
                f"the key created for {old['service_account']} at {created_at:%Y-%m-%d %H:%M} UTC could not be read; "
                "delete it with `gcloud iam service-accounts keys list` and `keys delete`"
            )
            return
        if key_id == old["key_id"]:
            return
        self._gcloud(
            "iam",
            "service-accounts",
            "keys",
            "delete",
            key_id,
            *self._account_args({**old, "service_account": account}),
        )
        error.add_note(f"deleted the unusable new key {key_id[:8]}")

    def _subject(self) -> str | None:
        location = self.check.get("subject")
        if not location:
            return None
        return resolved_value(self.ctx.store, Location.parse(location)).reveal()

    def verify(self, minted: Minted) -> list[str]:
        _, info = decode_key(minted.values["key"])
        scopes = list(self.check["scopes"])
        subject = self._subject()
        token = retry_until(
            self.verify_timeout_s,
            lambda: access_token(info, scopes, subject),
            retry_on=(RotationError,),
        )
        method = self.check.get("method", "GET")
        expected = int(self.check.get("expect_status", 200))
        response = httpx.request(
            method,
            self.check["url"],
            json=self.check.get("json"),
            headers={"Authorization": f"Bearer {token.reveal()}"},
            timeout=30,
        )
        if response.status_code != expected:
            raise RotationError(
                f"new key: {method} {self.check['url']} returned {response.status_code}, expected {expected}"
            )
        return [
            f"new key {minted.handle['key_id'][:8]}: token issued"
            + (" with subject" if subject else ""),
            f"{method} {self.check['url']}: {response.status_code}",
        ]

    abandon_revokes = True

    def foreign_mint(self, handle: dict, served: dict) -> str | None:
        owner = (handle.get("service_account"), handle.get("project"))
        if owner != (served["service_account"], served["project"]):
            return f"it names {owner[0]} in {owner[1]}, not this entry's {served['service_account']}"
        if handle.get("key_id") == served["key_id"]:
            return f"key {served['key_id'][:8]} is the one the store serves"
        return None

    def abandon(self, minted: Minted) -> list[str]:
        self._gcloud(
            "iam",
            "service-accounts",
            "keys",
            "delete",
            minted.handle["key_id"],
            *self._account_args(minted.handle),
        )
        return [
            f"deleted unverified new key {minted.handle['key_id'][:8]}; it was never written anywhere"
        ]

    def infisical_values(
        self, minted: Minted, current: dict[Location, SecretRecord]
    ) -> dict[Location, Secret]:
        _, info = decode_key(minted.values["key"])
        return {
            location: encode_key(info, decode_key(record.value)[0])
            for location, record in current.items()
        }

    def usage(self, old: dict, since: datetime) -> UsageReading:
        """Cloud Monitoring key authn events, not Policy Intelligence, which misses domain-wide delegation calls."""
        if self.soak_only:
            return UsageReading(
                Usage.UNKNOWN,
                since,
                ["soak only: every consumer fetches the key from the store per run"],
            )
        try:
            listed = self._keys(old).get(old["key_id"])
        except (RotationError, ValueError) as error:
            return UsageReading(
                Usage.FAILED,
                since,
                [f"key {old['key_id'][:8]}: key listing failed ({str(error)[:120]})"],
            )
        if listed is None:
            # Its metric history outlives the key, so a deleted key would otherwise keep its generation open forever.
            return UsageReading(
                Usage.UNUSED,
                since,
                [
                    f"key {old['key_id'][:8]} no longer exists, so it cannot authenticate"
                ],
            )
        now = self.ctx.now()
        disabled = self.disabled_at(old["key_id"]) if listed.get("disabled") else None
        delay = timedelta(minutes=self.credential.provider.get("usage_delay_minutes", 0))
        if delay:
            pending = state.pending_propagation(self.credential.id)
            since, now = since - delay, now - delay
            if pending is None or since < datetime.fromisoformat(
                pending["propagated_at"]
            ):
                return UsageReading(
                    Usage.FAILED,
                    since,
                    [
                        "waiting for a fully published post-cutover authentication metric window"
                    ],
                )
        settled = disabled is not None and now - disabled >= GCP_SA_KEY.usage_lag
        if now - since > METRIC_RETENTION:
            return UsageReading(
                Usage.FAILED,
                since,
                [
                    f"window from {since:%Y-%m-%d} is longer than the {METRIC_RETENTION.days}-day metric retention"
                ],
            )
        try:
            points = self._authn_points(
                old, f'metric.labels.key_id="{old["key_id"]}"', since, now
            )
            if settled:
                return self._usage_since_disable(
                    old, since, disabled, points.get(old["key_id"], {})
                )
            events = sum(points.get(old["key_id"], {}).values())
            dropouts = self._lockstep(old, since, now) if events else None
            if dropouts is not None:
                return UsageReading(
                    Usage.UNKNOWN,
                    since,
                    [
                        f"key {old['key_id'][:8]}: unknown-by-attribution; old and replacement authn series match point for point since replacement creation"
                        + (
                            f", apart from {dropouts} replacement dropout(s) another key of the account mirrors"
                            if dropouts
                            else ""
                        )
                    ],
                )
        except (
            RotationError,
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
        ) as error:
            return UsageReading(
                Usage.FAILED,
                since,
                [
                    f"key {old['key_id'][:8]}: authn metric query failed ({shown(error)[:120]})"
                ],
            )
        if not events and self.attribution_fallback:
            return UsageReading(
                Usage.UNKNOWN,
                since,
                [
                    f"key {old['key_id'][:8]}: no reported events; delegated attribution fallback cannot prove disuse with delayed metrics"
                ],
            )
        return UsageReading(
            Usage.IN_USE if events else Usage.UNUSED,
            since,
            [
                f"key {old['key_id'][:8]}: {events} authentication events since {since:%Y-%m-%d %H:%M} UTC"
            ],
        )

    def _usage_since_disable(
        self, old: dict, since: datetime, disabled: datetime, points: dict[str, int]
    ) -> UsageReading:
        """A disabled key cannot authenticate, and past the lag Monitoring has published every event before the
        disable, so only buckets from the disable on can show use: a re-enable."""
        after = sum(v for i, v in points.items() if _bucket(i)[0] >= disabled)
        late = sum(v for i, v in points.items() if _bucket(i)[0] < disabled)
        return UsageReading(
            Usage.IN_USE if after else Usage.UNUSED,
            since,
            [
                f"key {old['key_id'][:8]}: disabled since {disabled:%Y-%m-%d %H:%M} UTC, past the "
                f"{GCP_SA_KEY.usage_lag} authn metric lag; {after} authentication events since the disable, "
                f"{late} from before it ignored"
            ],
        )

    def _lockstep(self, old: dict, since: datetime, now: datetime) -> int | None:
        """The number of replacement dropouts filled when the old key's series mirrors its replacement's, else None."""
        values = {
            loc: resolved_value(self.ctx.store, loc)
            for loc in self.credential.locations
        }
        self.require_one_value(values)
        [(account, live_key_id)] = self._identities(values)
        if account != old["service_account"] or live_key_id == old["key_id"]:
            return None
        # A later rotation may already have replaced and deleted the key that replaced this one.
        rotation = next(
            p
            for p in state.pending_propagations(self.credential.id)
            if p["old"].get("key_id") == old["key_id"]
        )
        key_id = rotation["new"]["key_id"]
        keys = self._keys(old)
        if key_id == live_key_id or key_id in keys:
            key = keys[key_id]
            created = datetime.fromisoformat(
                key["validAfterTime"].replace("Z", "+00:00")
            )
        else:
            key, created = {}, datetime.fromisoformat(rotation["propagated_at"])
        if key.get("disabled") or created > since or now - created > METRIC_RETENTION:
            return None
        unique_id = self._describe(old)["uniqueId"]
        points = self._authn_points(
            old, f'resource.labels.unique_id="{unique_id}"', created, now
        )
        mirrored = points.pop(old["key_id"], {})
        replacement = points.pop(key_id, {})
        # Monitoring drops single points from any key's series; a key reporting most old-key points, all agreeing,
        # tracks it and fills the gap.
        witnesses = [
            other
            for other in points.values()
            if 2 * len(set(other) & set(mirrored)) > len(mirrored)
            and all(mirrored[i] == v for i, v in other.items() if i in mirrored)
        ]
        dropouts = {
            i: v
            for i, v in mirrored.items()
            if i not in replacement and any(i in other for other in witnesses)
        }
        if (
            sum(mirrored.values()) == 0
            or set(mirrored) <= set(dropouts)
            or len(dropouts) > max(1, len(mirrored) // 20)
        ):
            return None
        replacement = {**replacement, **dropouts}
        return len(dropouts) if mirrored == replacement else None

    def _authn_points(
        self, old: dict, match: str, since: datetime, now: datetime
    ) -> dict[str, dict[str, int]]:
        points: dict[str, dict[str, int]] = {}
        params = {
            "filter": f'metric.type="{AUTHN_METRIC}" AND {match}',
            "interval.startTime": since.isoformat(),
            "interval.endTime": now.isoformat(),
            "view": "FULL",
        }
        token = operator_access_token(self.ctx.runner)
        while True:
            response = httpx.get(
                f"{MONITORING}/projects/{old['project']}/timeSeries",
                params=dict(params),
                headers={"Authorization": f"Bearer {token.reveal()}"},
                timeout=30,
            )
            if response.status_code != 200:
                raise RotationError(
                    f"Monitoring timeSeries returned {response.status_code}"
                )
            body = response.json()
            for series in body.get("timeSeries", []):
                labels = dict(series["metric"]["labels"])
                key_points = points.setdefault(labels.pop("key_id"), {})
                for point in series["points"]:
                    identity = json.dumps(
                        [series.get("resource"), labels, point["interval"]],
                        sort_keys=True,
                    )
                    key_points[identity] = int(point["value"]["int64Value"])
            if not body.get("nextPageToken"):
                return points
            params["pageToken"] = body["nextPageToken"]

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        held = self._identities(prior_values)
        if set(held) != {(old["service_account"], old["key_id"])}:
            raise RotationError(
                f"pinned prior versions do not hold key {old['key_id'][:8]} of {old['service_account']}; not disabling"
            )
        current = {
            location: self.ctx.store.get_secret(location).value
            for location in self.credential.locations
        }
        literal = {
            location: value
            for location, value in current.items()
            if not is_reference(self.ctx.store, location, value)
        }
        serving = [
            locations
            for (_, key_id), locations in self._identities(literal).items()
            if key_id == old["key_id"]
        ]
        if serving:
            raise RotationError(
                f"the store still serves key {old['key_id'][:8]} at {', '.join(serving[0])}; not disabling"
            )
        keys = self._keys(old)
        if old["key_id"] not in keys:
            return [f"old key {old['key_id']} already deleted"]
        self._require_caller_is_not(old)
        self._consumers_before_revoke(old)
        lines = self.disable_then_delete(
            old["key_id"],
            not keys[old["key_id"]].get("disabled"),
            lambda: self._disable(old),
            lambda: self._gcloud(
                "iam",
                "service-accounts",
                "keys",
                "delete",
                old["key_id"],
                *self._account_args(old),
            ),
            f"gcloud iam service-accounts keys enable {old['key_id']} --iam-account={old['service_account']} --project={old['project']}",
        )

        return lines

    def _consumers_before_revoke(self, old):
        from .. import pickup

        for target in pickup.targets(self.credential):
            kind = pickup.consumers()[target["kind"]]
            if "gcp_sa_key" in kind.revoke_cleanup:
                kind.before_revoke(self.ctx, target, old)

    def _disable(self, old: dict) -> None:
        self._gcloud(
            "iam",
            "service-accounts",
            "keys",
            "disable",
            old["key_id"],
            *self._account_args(old),
        )
        # IAM key listings lag a disable by seconds to minutes.
        keys = retry_until(
            self.verify_timeout_s,
            lambda: self._keys(old),
            lambda keys: keys[old["key_id"]].get("disabled"),
        )
        if not keys[old["key_id"]].get("disabled"):
            raise RotationError(
                f"key {old['key_id'][:8]} still reads enabled after disable"
            )

    def revoke_phase(self, old: dict) -> tuple[str, str]:
        key = self._keys(old).get(old["key_id"])
        return self.disable_phase(
            old["key_id"], key is not None, key is not None and not key.get("disabled")
        )
