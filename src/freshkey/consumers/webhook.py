# SPDX-License-Identifier: FSL-1.1-ALv2
"""A service that reloads on request: the `webhook` pickup POSTs `pickup_url`, then polls `status_url` until the
service reports the new values' fingerprints or a deploy after the POST; the same status read proves cutover later.

The POST carries `{"credential": id, "fingerprints": {KEY: fp}}`, never a value: KEY is each source's key name and
fp its value's freshkey fingerprint, the first 8 hex characters of its SHA-256 (as plans and the journal show it).
`status_url` answers JSON with either `fingerprints` in that shape (every source key must match) or `deployed_at` (an
ISO time). An optional `token` names the store location of a bearer
token both requests send; it must hold a literal, never a reference. The poll ends when the window must stop.
"""

import time
from datetime import datetime

import httpx

from ..ambient import progress
from ..interfaces import Consumer, Observed
from ..model import Location
from ..permissions import Permissions
from ..secret import RotationError
from ..store import literal_value

POLL_S = 5
# The service's reload is unknown to freshkey; usually a restart, so it is planned like a Kubernetes rollout.
EXPECTED_MINUTES = 10


def http() -> httpx.Client:
    return httpx.Client(timeout=30)


def validate(target: dict) -> None:
    for field in ("pickup_url", "status_url"):
        if not target[field].startswith("https://"):
            raise RotationError(f"webhook {field} must be an https URL")
    keys = [Location.parse(source).key for source in target["sources"]]
    if len(set(keys)) != len(keys):
        raise RotationError("webhook sources must have distinct key names")
    if "token" in target:
        Location.parse(target["token"])


def expected(values: dict) -> dict[str, str]:
    return {
        Location.parse(source).key: value.fp
        for source, value in values.items()
    }


def request(store, target: dict, method: str, field: str, body: dict | None = None) -> dict:
    headers = (
        {"Authorization": f"Bearer {literal_value(store, Location.parse(target['token'])).reveal()}"}
        if "token" in target
        else {}
    )
    try:
        with http() as client:
            response = client.request(method, target[field], headers=headers, json=body)
    except httpx.HTTPError as error:
        raise RotationError(f"webhook {field}: {method} failed: {type(error).__name__}") from None
    if not response.is_success:
        raise RotationError(f"webhook {field}: {method} returned {response.status_code}")
    try:
        return response.json() if response.content else {}
    except ValueError:
        raise RotationError(f"webhook {field}: {method} returned no JSON") from None


def confirmed(status: dict, wanted: dict[str, str], after: datetime) -> str | None:
    """How the status shows the service runs the values, or None while it does not yet."""
    from ..cutover import parse_time

    reported = status.get("fingerprints")
    if isinstance(reported, dict):
        return "fingerprints" if all(reported.get(key) == fp for key, fp in wanted.items()) else None
    deployed = status.get("deployed_at")
    if isinstance(deployed, str):
        try:
            return "deployed_at" if parse_time(deployed) > after else None
        except ValueError:
            raise RotationError("webhook status_url reported a deployed_at that is not an ISO time") from None
    raise RotationError("webhook status_url reported neither fingerprints nor deployed_at")


class Webhook(Consumer):
    required = ("pickup_url", "status_url")
    # In-process HTTP calls, no child process (assumed).
    memory_mb = 64
    deploys_in_deliver = True

    def validate(self, target):
        validate(target)

    def resources(self, target):
        return {("webhook", target["pickup_url"])}

    def permissions(self, target):
        return Permissions(reads={Location.parse(target["token"])} if "token" in target else set())

    def deliver(self, ctx, credential, target, values, guard):
        wanted = expected(values)
        posted = ctx.now()
        request(
            ctx.store,
            target,
            "POST",
            "pickup_url",
            {"credential": credential.id if credential else None, "fingerprints": wanted},
        )
        progress(f"webhook: waiting for {target['status_url']} to report the new fingerprints or a later deploy")
        while not (how := confirmed(request(ctx.store, target, "GET", "status_url"), wanted, posted)):
            try:
                guard()
            except RotationError as stop:
                stop.add_note(f"{target['status_url']} never reported the new fingerprints or a later deploy")
                raise
            time.sleep(POLL_S)
        return {"posted_at": posted.isoformat(), "confirmed": how}

    def verify(self, target, since, receipt, infisical, signals, drain):
        from ..pickup import _values

        wanted = expected(_values(infisical, target))
        if confirmed(request(infisical, target, "GET", "status_url"), wanted, since):
            return Observed()
        return Observed(f"{target['status_url']} reports neither the current fingerprints nor a deploy after the propagate")

    def duration_class(self, target):
        return "webhook"

    def expected_minutes(self, target):
        return EXPECTED_MINUTES


WEBHOOK = Webhook()
