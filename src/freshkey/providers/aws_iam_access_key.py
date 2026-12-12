# SPDX-License-Identifier: FSL-1.1-ALv2
"""AWS IAM user access keys. IAM allows two keys per user, so the new key is minted beside the old one."""

import json
import os
import subprocess
import tempfile
from datetime import datetime

from ..ambient import aws_json
from ..cutover import parse_time
from ..gate import GateDecision, Usage, UsageReading
from ..model import Location, SecretRecord
from ..secret import RotationError, Secret, cli_error
from ..permissions import Grant, engine_field
from ..runner import read_current
from .base import DisableThenDelete, Minted, Provider, retry_until
from . import AWS_IAM_ACCESS_KEY

IAM_KEY_ACTIONS = (
    "iam:CreateAccessKey",
    "iam:DeleteAccessKey",
    "iam:GetAccessKeyLastUsed",
    "iam:ListAccessKeys",
    "iam:UpdateAccessKey",
)

DEACTIVATED = "aws-key-deactivated"


def caller_identity(key_id: Secret, secret: Secret) -> subprocess.CompletedProcess:
    """Only the given key can answer: no profile, config, credentials file, login cache or instance role is reachable."""
    with tempfile.TemporaryDirectory() as home:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": home,
            "AWS_ACCESS_KEY_ID": key_id.reveal(),
            "AWS_SECRET_ACCESS_KEY": secret.reveal(),
            "AWS_CONFIG_FILE": os.devnull,
            "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_DEFAULT_REGION": "us-east-1",
        }
        return subprocess.run(
            ["aws", "sts", "get-caller-identity", "--output", "json"],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
            stdin=subprocess.DEVNULL,
        )


class AwsIamAccessKey(DisableThenDelete, Provider):
    importable = False
    revoke_needs_old_value = False
    key_field = "access_key_id"
    disabled_action = DEACTIVATED
    disabled_word = "inactive"
    disable_verb = "deactivated"
    delete_on_usage_alone = True

    @classmethod
    def permissions(cls, credential, reg):
        engine = credential.provider
        granted = super().permissions(credential, reg)
        granted.only_keys(
            {
                engine.get("key_id_key", "AWS_ACCESS_KEY_ID"),
                engine.get("secret_key", "AWS_SECRET_ACCESS_KEY"),
            }
        )
        user = engine_field(credential, "iam_user")
        granted.aws_users.add(user)
        granted.grants |= {Grant("aws", action, f"arn:aws:iam::{{account}}:user/{user}") for action in IAM_KEY_ACTIONS}
        return granted

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        engine = credential.provider
        self.key_id_key = engine.get("key_id_key", "AWS_ACCESS_KEY_ID")
        self.secret_key = engine.get("secret_key", "AWS_SECRET_ACCESS_KEY")
        self.verify_timeout_s = float(engine.get("verify_timeout_s", 60))

    def rotated_keys(self) -> set[str] | None:
        return {self.key_id_key, self.secret_key}

    def require_one_value(self, values: dict[Location, Secret]) -> None:
        self.require_one_value_per_key(values)

    def _keys_of(self, user: str) -> dict[str, dict]:
        listed = aws_json("iam", "list-access-keys", "--user-name", user)
        return {k["AccessKeyId"]: k for k in listed.get("AccessKeyMetadata", [])}

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        missing = [
            str(folder.with_key(key))
            for folder in sorted({loc.folder for loc in current})
            for key in (self.key_id_key, self.secret_key)
            if folder.with_key(key) not in current
        ]
        if missing:
            raise RotationError(
                f"{self.credential.id}: {', '.join(missing)} missing or a reference; every folder needs the key id and the secret"
            )
        [key_id] = {
            record.value.reveal()
            for loc, record in current.items()
            if loc.key == self.key_id_key
        }
        last_used = aws_json(
            "iam", "get-access-key-last-used", "--access-key-id", key_id
        )
        user = last_used["UserName"]
        keys = self._keys_of(user)
        if key_id not in keys:
            raise RotationError(
                f"{key_id} is not listed for IAM user {user}; usage and revoke would be blind"
            )
        return {
            "user": user,
            "access_key_id": key_id,
            "status": keys[key_id]["Status"],
            "last_used": (last_used.get("AccessKeyLastUsed") or {}).get("LastUsedDate"),
            "other_keys": sorted(k for k in keys if k != key_id),
            "value_fps": sorted({r.value.fp for r in current.values()}),
        }

    def plan(self, old: dict) -> list[str]:
        return [
            f"old key {old['access_key_id']} of IAM user {old['user']} ({old['status']}, last used {old['last_used']})",
            f"mint: aws iam create-access-key --user-name {old['user']} (second key; IAM allows two)",
            "verify: aws sts get-caller-identity with only the new key returns the same user",
            f"propagate: {self.key_id_key} and {self.secret_key} together, one batch per env",
            f"revoke: deactivate the old key, delete it once {self.disable_soak} has passed since, in a later run",
        ]

    def preflight(self, old: dict) -> list[str]:
        if old["other_keys"]:
            raise RotationError(
                f"IAM user {old['user']} already has a second key ({', '.join(old['other_keys'])}); "
                "find its holder and delete it before rotating"
            )
        if old["status"] != "Active":
            raise RotationError(
                f"current key {old['access_key_id']} is {old['status']}"
            )
        operator = self._require_caller_is_not(old["user"])
        return [
            f"preflight ok: {old['user']} has one active key, the one in the store; operator is {operator}"
        ]

    def _require_caller_is_not(self, user: str) -> str:
        """IAM calls run as the operator's login or, on the runner, the instance role; never as the user being rotated."""
        caller = aws_json("sts", "get-caller-identity")["Arn"]
        if ":user/" in caller and caller.rsplit("/", 1)[-1] == user:
            who = (
                "the runner's AWS identity"
                if self.ctx.runner
                else "the operator's AWS login"
            )
            raise RotationError(
                f"{who} is IAM user {user}, so IAM calls would run as the key being rotated; "
                "use your own login (profile or aws sso login) or the runner's instance role"
            )
        return caller

    def mint(self, old: dict) -> Minted:
        created = aws_json("iam", "create-access-key", "--user-name", old["user"])[
            "AccessKey"
        ]
        return Minted(
            {
                self.key_id_key: Secret(created["AccessKeyId"]),
                self.secret_key: Secret(created["SecretAccessKey"]),
            },
            {"user": old["user"], "access_key_id": created["AccessKeyId"]},
        )

    def verify(self, minted: Minted) -> list[str]:
        result = retry_until(
            self.verify_timeout_s,
            lambda: caller_identity(
                minted.values[self.key_id_key], minted.values[self.secret_key]
            ),
            lambda result: result.returncode == 0,
        )
        if result.returncode != 0:
            raise RotationError(
                f"new key: sts get-caller-identity failed for {self.verify_timeout_s:.0f}s: {cli_error(result.stderr, [minted.values[self.secret_key].reveal()])}"
            )
        arn = json.loads(result.stdout)["Arn"]
        if ":user/" not in arn or arn.rsplit("/", 1)[-1] != minted.handle["user"]:
            raise RotationError(
                f"new key authenticates as {arn}, not {minted.handle['user']}"
            )
        return [
            f"new key: sts get-caller-identity returns {arn} with no other credential reachable"
        ]

    abandon_revokes = True

    def foreign_mint(self, handle: dict, served: dict) -> str | None:
        if handle.get("user") != served["user"]:
            return f"it names IAM user {handle.get('user')}, not this entry's {served['user']}"
        if handle.get("access_key_id") == served["access_key_id"]:
            return f"key {served['access_key_id']} is the one the store serves"
        return None

    def abandon(self, minted: Minted) -> list[str]:
        aws_json(
            "iam",
            "delete-access-key",
            "--user-name",
            minted.handle["user"],
            "--access-key-id",
            minted.handle["access_key_id"],
        )
        return [f"deleted unverified new key {minted.handle['access_key_id']}"]

    def infisical_values(
        self, minted: Minted, current: dict[Location, SecretRecord]
    ) -> dict[Location, Secret]:
        return {location: minted.values[location.key] for location in current}

    def usage(self, old: dict, since: datetime) -> UsageReading:
        key_id = old["access_key_id"]
        try:
            keys = self._keys_of(old["user"])
            if key_id not in keys:
                return UsageReading(Usage.UNUSED, since, [f"{key_id}: already deleted"])
            last = (
                aws_json(
                    "iam", "get-access-key-last-used", "--access-key-id", key_id
                ).get("AccessKeyLastUsed")
                or {}
            )
            used = last.get("LastUsedDate")
            used_at = parse_time(used) if used else None
        except (RotationError, KeyError, TypeError, ValueError) as error:
            return UsageReading(
                Usage.FAILED, since, [f"{key_id}: failed ({str(error)[:120]})"]
            )
        evidence = [
            f"{key_id}: last used {used or 'never'} ({last.get('ServiceName', 'n/a')}, {last.get('Region', 'n/a')})"
        ]
        signal = Usage.IN_USE if used_at and used_at > since else Usage.UNUSED
        disabled = self.disabled_at(key_id)
        if (
            signal is Usage.IN_USE
            and keys[key_id]["Status"] == "Inactive"
            and disabled is not None
            and used_at <= disabled
            and self.ctx.now() - disabled >= AWS_IAM_ACCESS_KEY.usage_lag
        ):
            # An Inactive key cannot be used, and past the lag AWS has published every use before the disable.
            signal = Usage.UNUSED
            evidence.append(
                f"{key_id}: inactive since {disabled.isoformat()}, past AWS's {AWS_IAM_ACCESS_KEY.usage_lag} "
                "last-used lag; its last use predates the disable"
            )
        return UsageReading(signal, since, evidence)

    def revoke_phase(self, old: dict) -> tuple[str, str]:
        key = self._keys_of(old["user"]).get(old["access_key_id"])
        return self.disable_phase(
            old["access_key_id"],
            key is not None,
            bool(key) and key["Status"] == "Active",
        )

    def revoke_gate(self, old: dict, prior_values: dict[Location, Secret]) -> GateDecision:
        # runner.revoke reaches `revoke` only through this gate; journal records are writable outside the engine.
        current, _ = read_current(self.ctx, self.credential, self.rotated_keys())
        served = {record.value.fp for loc, record in current.items() if loc.key == self.key_id_key}
        if len(served) > 1:
            return GateDecision(False, f"the store serves {len(served)} different access key ids; it must serve one")
        if refusal := self.foreign_mint(old, self.identify(current)):
            return GateDecision(False, f"not retiring the journaled old key: {refusal}")
        return GateDecision(True, f"old key {old['access_key_id']} is not the served key and belongs to {old['user']}")

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        key_id, user = old["access_key_id"], old["user"]
        self._require_caller_is_not(user)
        keys = self._keys_of(user)
        if key_id not in keys:
            return [f"old key {key_id} already deleted"]
        return self.disable_then_delete(
            key_id,
            keys[key_id]["Status"] == "Active",
            lambda: aws_json(
                "iam",
                "update-access-key",
                "--user-name",
                user,
                "--access-key-id",
                key_id,
                "--status",
                "Inactive",
            ),
            lambda: aws_json(
                "iam",
                "delete-access-key",
                "--user-name",
                user,
                "--access-key-id",
                key_id,
            ),
            f"aws iam update-access-key --user-name {user} --access-key-id {key_id} --status Active",
        )
