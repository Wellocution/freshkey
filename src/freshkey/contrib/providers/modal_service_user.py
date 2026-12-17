# SPDX-License-Identifier: FSL-1.1-ALv2
"""Overlapping Modal service users through the public CLI (1.6.2).

https://modal.com/docs/cli/latest/workspace#modal-workspace-service-users
https://modal.com/docs/guide/service-users
"""

import json
import os
import re
import subprocess
from datetime import datetime
from uuid import uuid4

from ...consumers import missing_pickups
from ...gate import GateDecision, Usage, UsageReading
from ...model import Location
from ...store import resolved_value
from ...secret import RotationError, Secret, cli_error
from ...providers import mint_intent
from ...providers.base import Minted, Provider, retry_until

KEYS = ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")
NEW_USER_VISIBLE_S = 60


class UserNotVisibleYet(RotationError):
    """Modal answered a role change on a service user it had just created with "Could not find Service User"."""


def grantable(roles):
    # Modal's CLI and SDK reject names not starting alphanumeric (its hidden _internal_notebook_dont_use), so no role there is settable.
    return {env: role for env, role in roles.items() if env[:1].isalnum()}


def require_pickups(credential):
    missing = missing_pickups(credential.consumers)
    if missing:
        raise RotationError(
            "Modal requires explicit pickup signals: " + ", ".join(missing)
        )


class ModalServiceUser(Provider):
    importable = False
    abandon_revokes = True

    @classmethod
    def permissions(cls, credential, reg):
        granted = super().permissions(credential, reg)
        granted.clis.add("modal")
        return granted

    def config(self):
        config = json.loads(
            resolved_value(
                self.ctx.store, Location.parse(self.credential.provider["config"])
            ).reveal()
        )
        if not isinstance(config, dict):
            raise RotationError("Modal config must be a JSON object with explicit environment roles")
        roles = config.get("roles")
        if (
            not isinstance(config.get("workspace"), str)
            or not config["workspace"]
            or not isinstance(roles, dict)
            or not roles
            or any(
                not isinstance(role, str) or role not in {"viewer", "contributor"}
                for role in roles.values()
            )
        ):
            raise RotationError(
                "Modal config needs a workspace and explicit environment roles"
            )
        if not grantable(roles):
            raise RotationError("Modal config grants no settable environment role")
        return {**config, "roles": grantable(roles)}

    def manager(self):
        pair = json.loads(
            resolved_value(
                self.ctx.store,
                Location.parse(self.credential.provider["admin"]["location"]),
            ).reveal()
        )
        if (
            not isinstance(pair, dict)
            or set(pair) != set(KEYS)
            or any(not isinstance(value, str) or not value for value in pair.values())
        ):
            raise RotationError("Modal Manager credential needs exactly a nonempty ID/secret pair")
        return {key: Secret(pair[key]) for key in KEYS}

    def current(self):
        return self.pair(
            {
                loc: resolved_value(self.ctx.store, loc)
                for loc in self.credential.locations
            }
        )

    def pair(self, values):
        self.require_one_value_per_key(values)
        if any(
            folder.with_key(key) not in values
            for folder in {loc.folder for loc in values}
            for key in KEYS
        ):
            raise RotationError(
                "Modal requires both literal keys in every rotated folder"
            )
        result = {loc.key: value for loc, value in values.items()}
        if set(result) != set(KEYS) or any(
            not value.reveal() for value in result.values()
        ):
            raise RotationError("Modal needs exactly one nonempty ID/secret pair")
        return result

    def require_one_value(self, values):
        self.pair(values)

    def command(self, pair, *args):
        # Empty credentials make the CLI fall back to a local profile.
        if set(pair) != set(KEYS) or any(not value.reveal() for value in pair.values()):
            raise RotationError(
                "Modal CLI requires an explicit nonempty credential pair"
            )
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("MODAL_")
        }
        env.update({key: value.reveal() for key, value in pair.items()})
        self.reveals(pair.values())
        env.update(NO_COLOR="1", TERM="dumb", COLUMNS="240")
        try:
            return subprocess.run(
                ["modal", *args],
                env=env,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=90,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise RotationError(
                "Modal CLI unavailable or timed out; output suppressed"
            ) from None

    def reveals(self, values):
        self.revealed = getattr(self, "revealed", set()) | {value.reveal() for value in values}

    def error_text(self, stderr):
        return cli_error(stderr, getattr(self, "revealed", ())) or "no error text"

    def checked(self, pair, *args):
        result = self.command(pair, *args)
        if result.returncode:
            raise RotationError(
                f"Modal {' '.join(arg for arg in args[:3] if not arg.startswith('-'))} failed ({result.returncode}): {self.error_text(result.stderr)}"
            )
        return result.stdout

    def set_role(self, name, environment, role):
        args = ("workspace", "service-users", "set-role", name, environment, role)
        result = self.command(self.manager(), *args)
        if result.returncode:
            kind = UserNotVisibleYet if "Could not find Service User" in result.stderr else RotationError
            raise kind(
                f"Modal workspace service-users set-role failed ({result.returncode}): {self.error_text(result.stderr)}"
            )

    def authenticates(self, pair):
        result = self.command(pair, "token", "info")
        if result.returncode:
            if "Token not found" in result.stderr:
                return False
            raise RotationError(
                "Modal authentication check failed; rejection not established"
            )
        match = re.search(r"^Workspace:\s+(\S+)\s+\(", result.stdout, re.MULTILINE)
        if not match or match[1] != self.config()["workspace"]:
            raise RotationError("Modal token belongs to an unexpected workspace")
        return True

    def users(self):
        manager = self.manager()
        if not self.authenticates(manager):
            raise RotationError("Modal Manager token is rejected")
        return json.loads(
            self.checked(manager, "workspace", "service-users", "list", "--json")
        )

    @staticmethod
    def user_for(users, pair):
        matches = [user for user in users if user["token_id"] == pair[KEYS[0]].reveal()]
        if len(matches) != 1:
            raise RotationError(
                "Modal token must map to exactly one service user; migrate personal tokens first"
            )
        return matches[0]

    def check_pair(self, pair, users):
        if not self.authenticates(pair):
            raise RotationError("Modal workload token is rejected")
        user = self.user_for(users, pair)
        roles = grantable(
            {
                env: role
                for env, role in user["environment_roles"].items()
                if role != "no-access"
            }
        )
        if roles != self.config()["roles"]:
            raise RotationError(
                "Modal service user environment roles differ from the approved config"
            )
        for environment in roles:
            self.checked(pair, "app", "list", "--env", environment, "--json")
        return user

    def identify(self, current):
        pair = self.pair({loc: record.value for loc, record in current.items()})
        user = self.check_pair(pair, self.users())
        return {key: user[key] for key in ("name", "service_user_id", "token_id")}

    def plan(self, old):
        return [
            "create a second Modal service user; preserve its roles in settable environments (names starting alphanumeric; others such as _internal_notebook_dont_use are skipped)",
            "verify new and old authentication before the store pair write",
            "delete only the pinned old service user after soak, usage and all pickup gates",
        ]

    def preflight(self, old):
        require_pickups(self.credential)
        if self.manager()[KEYS[0]].fp == self.current()[KEYS[0]].fp:
            raise RotationError(
                "Modal Manager must be separate from the workload token"
            )
        self.check_pair(self.current(), self.users())
        return ["workspace, service user mapping and roles in settable environments verified"]

    def delete(self, name):
        self.checked(
            self.manager(),
            "workspace",
            "service-users",
            "delete",
            name,
            "--yes",
            "--allow-missing",
        )

    def clean_mint(self, name):
        self.delete(name)
        if any(user["name"] == name for user in self.users()):
            raise RotationError("Modal unfinished mint still exists after deletion")

    def give_back_intent(self, handle):
        if handle["workspace"] != self.config()["workspace"]:
            raise RotationError("Modal unfinished mint belongs to a different workspace")
        matches = [user for user in self.users() if user["name"] == handle["name"]]
        if not matches:
            if "token_id" not in handle:
                return False
            self.clean_mint(handle["name"])
            return True
        if (
            len(matches) != 1
            or matches[0]["token_id"] == self.current()[KEYS[0]].reveal()
            or any(
                matches[0][key] != handle[key]
                for key in ("service_user_id", "token_id")
                if key in handle
            )
        ):
            raise RotationError("Modal unfinished mint identity is ambiguous or in use")
        self.clean_mint(handle["name"])
        return True

    def mint(self, old):
        name = f"{self.resource_prefix}rot-{self.ctx.now():%Y%m%d}-{uuid4().hex}"
        handle = {"name": name, "workspace": self.config()["workspace"]}
        mint_intent.record(self, mint_intent.INTENT, handle)
        try:
            raw = self.checked(
                self.manager(), "workspace", "service-users", "create", name, "--json"
            )
            data = json.loads(raw)
            pair = {
                KEYS[0]: Secret(data["token_id"]),
                KEYS[1]: Secret(data["token_secret"]),
            }
            self.reveals(pair.values())
            for environment, role in self.config()["roles"].items():
                retry_until(
                    NEW_USER_VISIBLE_S,
                    lambda environment=environment, role=role: self.set_role(name, environment, role),
                    retry_on=(UserNotVisibleYet,),
                )
            user = self.user_for(self.users(), pair)
            if user["name"] != name or pair[KEYS[0]].reveal() == old["token_id"]:
                raise RotationError("Modal create returned an unexpected service user")
            return Minted(
                pair,
                {
                    **handle,
                    **{key: user[key] for key in ("service_user_id", "token_id")},
                },
            )
        except Exception as error:
            mint_intent.settle_failed(self, handle, error, old)
            raise

    def verify(self, minted):
        self.check_pair(minted.values, self.users())
        self.check_pair(self.current(), self.users())
        return [
            "new and old Modal pairs authenticate; new roles and environment app reads verified"
        ]

    def infisical_values(self, minted, current):
        return {loc: minted.values[loc.key] for loc in current}

    def abandon(self, minted):
        user = self.user_for(self.users(), minted.values)
        if any(
            user[key] != minted.handle[key]
            for key in ("name", "service_user_id", "token_id")
        ):
            raise RotationError("Modal abandon identity changed")
        self.clean_mint(minted.handle["name"])
        return ["deleted unwritten Modal service user"]

    def usage(self, old, since: datetime):
        return UsageReading(
            Usage.UNKNOWN,
            since,
            [
                "Modal last-used metadata is not a bounded usage log; require complete consumers and no live copies"
            ],
        )

    def revoke_gate(self, old, prior_values):
        require_pickups(self.credential)
        prior = self.pair(prior_values)
        current = self.current()
        users = self.users()
        self.check_pair(current, users)
        if (
            prior[KEYS[0]].reveal() != old["token_id"]
            or prior[KEYS[0]].fp == current[KEYS[0]].fp
        ):
            return GateDecision(
                False, "Modal old identity does not match the pinned prior pair"
            )
        matches = [user for user in users if user["name"] == old["name"]]
        if matches and (
            len(matches) != 1
            or any(
                matches[0][key] != old[key] for key in ("service_user_id", "token_id")
            )
        ):
            return GateDecision(False, "Modal old service user identity changed")
        if not matches and self.authenticates(prior):
            return GateDecision(
                False, "Modal old token authenticates without its pinned service user"
            )
        return GateDecision(
            True, "replacement healthy and old service user pinned by ID and token"
        )

    def revoke(self, old, prior_values):
        decision = self.revoke_gate(old, prior_values)
        if not decision.allowed:
            raise RotationError(decision.reason)
        self.delete(old["name"])
        timeout = float(self.credential.provider.get("verify_timeout_s", 60))
        if retry_until(
            timeout,
            lambda: self.authenticates(self.pair(prior_values)),
            lambda valid: not valid,
        ):
            raise RotationError("Modal old token still authenticates after deletion")
        self.check_pair(self.current(), self.users())
        return [
            "deleted pinned Modal service user; old token rejected and replacement healthy"
        ]
