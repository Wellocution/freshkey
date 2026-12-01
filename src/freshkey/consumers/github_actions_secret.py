# SPDX-License-Identifier: FSL-1.1-ALv2
"""A GitHub Actions repository or environment secret as a consumer (`freshkey[github]`): the pickup writes the one
source value with GitHub's sealed-box encrypted API, and the secret has cut over while its `updated_at` is still the
pickup's, which follows the propagate. GitHub never returns a secret's value, so a later write by anyone else leaves
the receipt unproven and the pickup writes again.

A target names `repository` (owner/name), `name`, optionally `environment`, and `token`: the store location of a
token that may write the repository's (or environment's) Actions secrets.
"""

import base64
import re
from urllib.parse import quote

import httpx

from .. import grant_checks
from ..interfaces import Consumer, Observed
from ..model import Location
from ..permissions import Grant, Permissions
from ..secret import RotationError, Secret
from ..store import resolved_value

API = "https://api.github.com/"
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# GitHub stores secret names uppercased, so `github_x` is the reserved GITHUB_X.
SECRET_NAME = re.compile(r"(?!(?i:github_))[A-Za-z_][A-Za-z0-9_]*")


def http() -> httpx.Client:
    return httpx.Client(base_url=API, timeout=30)


def validate(target: dict) -> None:
    if not REPOSITORY.fullmatch(target["repository"]) or not SECRET_NAME.fullmatch(target["name"]):
        raise RotationError("github-actions-secret needs repository owner/name and a GitHub secret name")
    if "environment" in target and (not isinstance(target["environment"], str) or not target["environment"]):
        raise RotationError("github-actions-secret environment must be a name")
    if len(target["sources"]) != 1:
        raise RotationError("github-actions-secret writes exactly one source")
    Location.parse(target["token"])


def secrets_path(target: dict) -> str:
    if "environment" in target:
        return f"repos/{target['repository']}/environments/{quote(target['environment'], safe='')}/secrets"
    return f"repos/{target['repository']}/actions/secrets"


def label(target: dict) -> str:
    where = f" environment {target['environment']}" if "environment" in target else ""
    return f"GitHub {target['repository']}{where} secret {target['name']}"


def headers(token: Secret) -> dict:
    return {
        "Authorization": f"Bearer {token.reveal()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def request(store, target: dict, method: str, path: str, body: dict | None = None) -> dict | None:
    token = resolved_value(store, Location.parse(target["token"]))
    try:
        with http() as client:
            response = client.request(method, path, headers=headers(token), json=body)
    except httpx.HTTPError as error:
        raise RotationError(f"{label(target)}: {method} failed: {type(error).__name__}") from None
    if not response.is_success:
        raise RotationError(f"{label(target)}: {method} {path.rsplit('/', 1)[-1]} returned {response.status_code}")
    return response.json() if response.content else None


def sealed(public_key: str, value: Secret) -> str:
    from nacl.public import PublicKey, SealedBox

    box = SealedBox(PublicKey(base64.b64decode(public_key)))
    return base64.b64encode(box.encrypt(value.reveal().encode())).decode()


def updated_at(store, target: dict) -> str:
    return request(store, target, "GET", f"{secrets_path(target)}/{target['name']}")["updated_at"]


class GitHubActionsSecret(Consumer):
    required = ("repository", "name", "token")
    # In-process HTTP calls, no child process (assumed).
    memory_mb = 64
    may_clear_previous = False

    def validate(self, target):
        validate(target)

    def resources(self, target):
        return {("github-actions-secret", target["repository"], target.get("environment"), target["name"])}

    def permissions(self, target):
        """The token's "Secrets: read and write" on the repository, or "Environments: read and write" for an
        environment's secrets (classic tokens: `repo`)."""
        needs = "environments=write" if "environment" in target else "secrets=write"
        return Permissions(
            reads={Location.parse(target["token"])},
            grants={Grant("github", needs, secrets_path(target).removeprefix("repos/"))},
        )

    def doctor(self, ctx, target):
        token = resolved_value(ctx.store, Location.parse(target["token"]))

        def get(path: str) -> httpx.Response:
            with http() as client:
                return client.get(path, headers=headers(token))

        return grant_checks.github(get, self.permissions(target).grants)

    def deliver(self, ctx, credential, target, values, guard):
        [value] = values.values()
        key = request(ctx.store, target, "GET", f"{secrets_path(target)}/public-key")
        request(
            ctx.store,
            target,
            "PUT",
            f"{secrets_path(target)}/{target['name']}",
            {"encrypted_value": sealed(key["key"], value), "key_id": key["key_id"]},
        )
        return {"updated_at": updated_at(ctx.store, target)}

    def receipt_holds(self, ctx, target, receipt, since):
        return updated_at(ctx.store, target) == receipt["pickup_result"]["updated_at"]

    def verify(self, target, since, receipt, infisical, signals, drain):
        from ..cutover import parse_time

        written = receipt["pickup_result"]["updated_at"]
        live = updated_at(infisical, target)
        if live != written:
            return Observed(f"{label(target)} was written at {live}, after its pickup at {written}")
        # GitHub keeps whole seconds; the receipt already ties `live` to this pickup's own PUT.
        if parse_time(live) < since.replace(microsecond=0):
            return Observed(f"{label(target)} was last written at {live}, not after the propagate")
        return Observed()

    def expected_minutes(self, target):
        return 0


GITHUB_ACTIONS_SECRET = GitHubActionsSecret()
