# SPDX-License-Identifier: FSL-1.1-ALv2
"""Repository-scoped installation tokens, never an ambient gh login or PAT, and the `github-workflow` cutover signal.
The App JWT needs google-auth (`freshkey[gcp]`)."""

import time

import httpx

from .. import installation, transient
from ..model import Location
from ..secret import RotationError
from ..store import resolved_value


def repository() -> str:
    return installation.consumer_settings("github")["repository"]


def branch() -> str:
    """The branch whose successful workflow runs count as deploys (`consumers.github.branch`)."""
    found = installation.consumer_settings("github").get("branch")
    if not found:
        raise RotationError("consumers.github.branch must name the branch deploy workflows run on")
    return found


def app_locations() -> list[Location]:
    github = installation.consumer_settings("github")
    return [Location.parse(github["app_id"]), Location.parse(github["app_private_key"])]


class GitHubNotFound(RotationError):
    pass


def app_jwt(client_id, key, now):
    from google.auth import crypt, jwt

    try:
        return jwt.encode(
            crypt.RSASigner.from_string(key),
            {"iat": now - 60, "exp": now + 540, "iss": client_id},
        ).decode()
    except (ValueError, TypeError):
        raise RotationError("GitHub App private key is invalid") from None


class GitHub:
    def __init__(self, infisical):
        self.infisical = infisical
        self.http = httpx.Client(timeout=30)
        self.token = None
        self.refresh_at = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.http.close()

    def _request(self, method, path, token, body=None):
        response = transient.request(
            method,
            lambda: self.http.request(
                method,
                f"https://api.github.com/{path}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                json=body,
            ),
        )
        if not response.is_success:
            error = GitHubNotFound if response.status_code == 404 else RotationError
            raise error(f"GitHub pickup {method} returned {response.status_code}")
        return response.json()

    def request(self, method, path, body=None):
        if time.time() >= self.refresh_at:
            app_id, key = [
                resolved_value(self.infisical, loc).reveal() for loc in app_locations()
            ]
            now = int(time.time())
            signed = app_jwt(app_id, key, now)
            installation = self._request("GET", f"repos/{repository()}/installation", signed)
            result = self._request(
                "POST",
                f"app/installations/{installation['id']}/access_tokens",
                signed,
                {
                    "repositories": [repository().split("/", 1)[1]],
                    "permissions": {"actions": "write", "contents": "read"},
                },
            )
            self.token = result["token"]
            self.refresh_at = now + 3000
        return self._request(method, f"repos/{repository()}/{path}", self.token, body)


def workflow_status(target, propagated_at, signals, drain: bool):
    from ..cutover import Cutover

    starts = [s for s in signals.workflow_success_starts(target) if s > propagated_at]
    if starts:
        return (
            Cutover.CUT_OVER,
            f"workflow {target} run started {min(starts).isoformat()} and succeeded",
        )
    return (
        Cutover.PENDING,
        f"workflow {target}: no run started after propagate has succeeded",
    )
