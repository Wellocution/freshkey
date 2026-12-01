# SPDX-License-Identifier: FSL-1.1-ALv2
"""Hyperdrive origin pickup. Passwords are write-only; PATCH validates a DB connection."""

import hashlib
import json
import re

import httpx

from .. import state, transient
from ..gate import PriorVersion, select_prior_version
from ..interfaces import Consumer, Observed
from ..model import Location
from ..permissions import Permissions
from ..secret import RotationError
from ..store import resolved_value

KEYS = {"DB_USER", "DB_PASSWORD", "DB_HOST", "DB_DATABASE", "DB_PORT"}


def validate(target):
    for key in ("account", "config"):
        if not re.fullmatch(r"[0-9a-f]{32}", target[key]):
            raise RotationError("Hyperdrive requires account and config IDs")
    locations = [Location.parse(source) for source in target["sources"]]
    if (
        len(locations) != len(KEYS)
        or {loc.key for loc in locations} != KEYS
        or len({loc.folder for loc in locations}) != 1
    ):
        raise RotationError(
            "Hyperdrive requires DB_USER, DB_PASSWORD, DB_HOST, DB_DATABASE, DB_PORT in one folder"
        )
    Location.parse(target["token"])


def request(infisical, target, method, body=None):
    try:
        token = resolved_value(infisical, Location.parse(target["token"]))
        if not token.reveal():
            raise RotationError("Hyperdrive token is empty")
        with httpx.Client(timeout=30) as client:
            response = transient.request(
                method,
                lambda: client.request(
                    method,
                    f"https://api.cloudflare.com/client/v4/accounts/{target['account']}/hyperdrive/configs/{target['config']}",
                    headers={"Authorization": f"Bearer {token.reveal()}"},
                    json=body,
                ),
            )
        if not response.is_success:
            raise RotationError(f"Hyperdrive {method} returned {response.status_code}")
        payload = response.json()
        if (
            not isinstance(payload, dict)
            or payload.get("success") is not True
            or not isinstance(payload.get("result"), dict)
        ):
            raise RotationError("Hyperdrive API did not report a config")
        return payload["result"]
    except (httpx.HTTPError, ValueError):
        raise RotationError(f"Hyperdrive {method} transport or JSON failure") from None


def keyed(values):
    return {
        Location.parse(source).key: value.reveal() for source, value in values.items()
    }


def check(config, target, values, users):
    port = values["DB_PORT"]
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise RotationError("Hyperdrive requires DB_PORT between 1 and 65535")
    origin = config.get("origin")
    if (
        not isinstance(origin, dict)
        or not isinstance(config.get("caching"), dict)
        or config.get("id") != target["config"]
        or config.get("name") != target["name"]
        or origin.get("host") != values["DB_HOST"]
        or origin.get("database") != values["DB_DATABASE"]
        or type(origin.get("port")) is not int
        or origin.get("port") != int(port)
        or origin.get("scheme") not in {"postgres", "postgresql"}
        or origin.get("user") not in users
        or not config.get("modified_on")
        or config.get("caching", {}).get("disabled") is not True
    ):
        raise RotationError("Hyperdrive identity, origin, caching or revision differs")


def revision(config):
    # Hash the readback, never journal an origin or any provider-returned secret.
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def prior_values(ctx, credential, target):
    pending = state.pending_propagation(credential.id)
    if not pending or pending.get("incomplete"):
        raise RotationError(
            "Hyperdrive requires a complete pending propagation for rollback pins"
        )
    values = {}
    for source in target["sources"]:
        if Location.parse(source).key not in {"DB_USER", "DB_PASSWORD"}:
            continue
        pin = pending["prior"].get(source)
        if not pin:
            raise RotationError("Hyperdrive rollback pin is missing")
        location = Location.parse(source)
        value = select_prior_version(
            PriorVersion(**pin),
            [ctx.store.get_version(location, pin["version"])],
            ctx.store.get_secret(location),
        ).value
        if not pin["fp"] or not value.reveal():
            raise RotationError("Hyperdrive rollback pin differs or is empty")
        values[Location.parse(source).key] = value.reveal()
    return values


def patch(infisical, target, values):
    return request(
        infisical,
        target,
        "PATCH",
        {"origin": {"user": values["DB_USER"], "password": values["DB_PASSWORD"]}},
    )


def _restore(infisical, target, current, prior):
    restored = patch(infisical, target, prior)
    check(restored, target, current, {prior["DB_USER"]})
    if revision(request(infisical, target, "GET")) != revision(restored):
        raise RotationError("Hyperdrive rollback readback differs")
    return {"revision": revision(restored)}


def perform(ctx, credential, target, values):
    current = keyed(values)
    prior = prior_values(ctx, credential, target)
    before = request(ctx.store, target, "GET")
    check(before, target, current, {prior["DB_USER"], current["DB_USER"]})
    try:
        updated = patch(ctx.store, target, current)
        check(updated, target, current, {current["DB_USER"]})
        live = request(ctx.store, target, "GET")
        if revision(live) != revision(updated):
            raise RotationError("Hyperdrive readback differs from PATCH")
        from ..pickup import _fps, _values

        if _fps(values) != _fps(_values(ctx.store, target)):
            raise RotationError("Hyperdrive source changed during pickup")
    except (RotationError, httpx.HTTPError):
        try:
            _restore(ctx.store, target, current, prior)
        except (RotationError, httpx.HTTPError):
            raise RotationError(
                "Hyperdrive pickup failed; rollback failed; keep old role and repair manually"
            ) from None
        raise RotationError(
            "Hyperdrive pickup failed; prior origin credentials restored; revoke remains blocked"
        ) from None
    return {"revision": revision(live)}


def rollback(ctx, credential, target):
    """Operator recovery before revoke; leaves the store's values and pending rotation intact."""
    from ..pickup import _values, validate as validate_pickup

    validate_pickup(target)
    current = keyed(_values(ctx.store, target))
    prior = prior_values(ctx, credential, target)
    check(
        request(ctx.store, target, "GET"),
        target,
        current,
        {prior["DB_USER"], current["DB_USER"]},
    )
    return _restore(ctx.store, target, current, prior)


def matches(infisical, target, result):
    config = request(infisical, target, "GET")
    from ..pickup import _values

    values = keyed(_values(infisical, target))
    try:
        check(config, target, values, {values["DB_USER"]})
    except RotationError:
        return False
    return revision(config) == result["revision"]


class HyperdriveOrigin(Consumer):
    """A Cloudflare Hyperdrive config's origin credentials."""

    required = ("account", "config", "name", "token")
    # In-process HTTP calls, no child process (assumed).
    memory_mb = 64
    may_clear_previous = False
    # Hyperdrive checks sources inside its post-write rollback boundary.
    rechecks_sources = False

    def validate(self, target):
        validate(target)

    def resources(self, target):
        return {("hyperdrive-origin", target["account"], target["config"])}

    def permissions(self, target):
        return Permissions(reads={Location.parse(target["token"])})

    def deliver(self, ctx, credential, target, values, guard):
        return perform(ctx, credential, target, values)

    def receipt_holds(self, ctx, target, receipt, since):
        return matches(ctx.store, target, receipt["pickup_result"])

    def verify(self, target, since, receipt, infisical, signals, drain):
        if not matches(infisical, target, receipt["pickup_result"]):
            return Observed("Hyperdrive config differs from pickup receipt")
        return Observed()

    def expected_minutes(self, target):
        return 0


HYPERDRIVE_ORIGIN = HyperdriveOrigin()
