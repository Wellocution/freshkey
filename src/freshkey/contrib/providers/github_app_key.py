# SPDX-License-Identifier: FSL-1.1-ALv2
"""Operator-created overlapping App signing keys, verified before store pickup.

GitHub exposes no public REST key-generation/deletion API; the operator uses:
https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/managing-private-keys-for-github-apps
https://docs.github.com/en/rest/apps/apps#create-an-installation-access-token-for-an-app
"""

import time
from datetime import datetime

from ...consumers.github import app_jwt
from ...gate import Usage, UsageReading
from ...providers.base import Minted, retry_until, sole_value
from ...providers.generic_manual import GenericManual
from ...secret import RotationError
from ...store import resolved_value


class GitHubAppKey(GenericManual):
    def _jwt(self, key):
        location = self.credential.locations[0]
        client_id = resolved_value(
            self.ctx.store,
            location.with_key("GITHUB_APP_CLIENT_ID"),
        ).reveal()
        return app_jwt(client_id, key.reveal(), int(time.time()))

    def _request(self, method, path, token, body=None):
        response = self.http.request(
            method,
            f"https://api.github.com/{path}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json=body,
        )
        if not response.is_success:
            raise RotationError(
                f"GitHub App key verification returned {response.status_code}"
            )
        return response.json()

    def verify(self, minted: Minted) -> list[str]:
        signed = self._jwt(minted.values["token"])
        location = self.credential.locations[0]
        installation_id = resolved_value(
            self.ctx.store,
            location.with_key("GITHUB_APP_INSTALLATION_ID"),
        ).reveal()
        if not installation_id.isdecimal():
            raise RotationError("invalid GitHub App installation ID")
        repositories = self.credential.provider["repositories"]
        permissions = self.credential.provider["permissions"]
        result = self._request(
            "POST",
            f"app/installations/{installation_id}/access_tokens",
            signed,
            {"repositories": repositories, "permissions": permissions},
        )
        token = result.get("token")
        if not token:
            raise RotationError("GitHub App returned no installation token")
        try:
            for repo in repositories:
                self._request("GET", f"repos/{self.credential.provider['owner']}/{repo}", token)
        finally:
            response = self.http.delete(
                "https://api.github.com/installation/token",
                headers={"Authorization": f"Bearer {token}"},
            )
            if response.status_code != 204:
                raise RotationError("could not revoke GitHub verification token")
        return [
            "new signing key minted a repository-scoped token; repository probes passed; probe token revoked"
        ]

    def usage(self, old: dict, since: datetime) -> UsageReading:
        consumers = self.credential.consumers
        if not self.ctx.interactive or self.ctx.runner or not consumers:
            return UsageReading(
                Usage.FAILED, since, ["App key pickup requires an operator and registered consumers"]
            )
        evidence = []
        for consumer in sorted(item.label for item in consumers):
            if not self.ctx.operator.confirm(
                f"Has {consumer} minted and passed its runbook canary with the current "
                "store signing-key version for this rotation, with no old-key copies remaining?"
            ):
                return UsageReading(
                    Usage.FAILED, since, [*evidence, f"pickup not confirmed: {consumer}"]
                )
            evidence.append(f"operator confirmed current-key canary and no old-key copies: {consumer}")
        return UsageReading(Usage.UNKNOWN, since, evidence)

    def _app_status(self, key):
        signed = self._jwt(key)
        return self.http.get(
            "https://api.github.com/app",
            headers={"Authorization": f"Bearer {signed}"},
        ).status_code

    def revoke(self, old, prior_values):
        lines = super().revoke(old, prior_values)
        current = resolved_value(self.ctx.store, self.credential.locations[0])
        current_status = self._app_status(current)
        if current_status != 200:
            raise RotationError(
                f"current App key got {current_status} from GET /app, so an old-key 401 would not prove deletion"
            )
        status = retry_until(
            60,
            lambda: self._app_status(sole_value(prior_values)),
            done=lambda code: code == 401,
        )
        if status != 401:
            raise RotationError(
                f"old App key still authenticates or revoke is unverified ({status})"
            )
        return [*lines, "old signing key rejected by GET /app (401)"]
