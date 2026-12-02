# SPDX-License-Identifier: FSL-1.1-ALv2
"""AWS Secrets Manager as a secret store, through boto3 (the `aws` extra).

`env:/a/b:KEY` is the field `KEY` of the JSON object in the `SecretString` of the secret `<prefix>a/b`, in the
environment's region and profile. AWS names versions only by UUID and staging label, so a version's integer is its
`CreatedDate` in epoch milliseconds (stable, ordered, read from AWS alone) and its `VersionId` is the version id;
a pin matches both. The secret id is the environment, the ARN (whose random suffix changes when a secret is deleted
and recreated) and the key.

A write replaces its keys in one secret's JSON and puts a new version, which AWS labels `AWSCURRENT`, moving
`AWSPREVIOUS` to the version it replaced. AWS has no conditional put, so the store then checks that `AWSPREVIOUS` is
the version it read; if not, another client wrote in between and was overwritten, and the store raises naming that
version. AWS may remove a version once it has no staging label, so that version, and the pin after a second write to
the same secret before revoke, may no longer be readable; revoke or rollback needing the old value then refuses.
Keep one credential per secret where that matters.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import grant_checks
from ..model import Location, SecretRecord, VersionRecord
from ..permissions import Grant, Permissions
from ..secret import RotationError, Secret
from ..store import NoTopology
from .batching import NativeWrite, planned_writes, require_unchanged, text_field
from . import AWS_SECRETS_MANAGER, refuse_overlapping_lanes

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
ACTIONS = (
    "secretsmanager:GetSecretValue",
    "secretsmanager:PutSecretValue",
    "secretsmanager:DescribeSecret",
    "secretsmanager:ListSecretVersionIds",
)


def version_number(created: datetime) -> int:
    return (created - EPOCH) // timedelta(milliseconds=1)


def _secret_name(prefix: str, location: Location) -> str:
    name = prefix + "/".join(part for part in location.path.split("/") if part)
    if not name or name.endswith("/"):
        raise RotationError(f"{location}: names no secret")
    return name


def _permissions(lanes: dict[str, tuple[str, str]], locations: list[Location]) -> Permissions:
    """The four Secrets Manager actions on each secret, from each environment's region and prefix. A customer managed
    key's kms:Decrypt and kms:GenerateDataKey are not listed or checked: the secret's metadata alone does not name the
    key."""
    grants = set()
    for location in locations:
        lane = lanes.get(location.env)
        if lane is None:
            raise RotationError(f"{location}: no Secrets Manager settings for environment {location.env}")
        region, prefix = lane
        # An ARN ends in "-" and six random characters; this stand-in matches both `name-*` and `name-??????`.
        arn = f"arn:aws:secretsmanager:{region}:{{account}}:secret:{_secret_name(prefix, location)}-xxxxxx"
        grants |= {Grant("aws", action, arn) for action in ACTIONS}
    return Permissions(grants=grants)


def settings_permissions(config: dict, locations: list[Location]) -> Permissions:
    return _permissions(
        {env: (entry["region"], entry.get("prefix", "")) for env, entry in config["environments"].items()}, locations
    )


class AwsSecretsManagerStore(NoTopology):
    capabilities = AWS_SECRETS_MANAGER.capabilities

    def __init__(self, environments: dict[str, tuple[object, str]], clients=None):
        """`environments` maps each environment to a boto3 `secretsmanager` client and the secret name prefix;
        `clients(env, service)` gives that environment's identity another service's client (doctor's STS and IAM)."""
        self._environments = dict(environments)
        self._clients = clients

    def _lane(self, location: Location) -> tuple[object, str]:
        lane = self._environments.get(location.env)
        if lane is None:
            raise RotationError(f"{location}: no Secrets Manager settings for environment {location.env}")
        client, prefix = lane
        return client, _secret_name(prefix, location)

    @staticmethod
    def _call(client, operation: str, name: str, **arguments) -> dict:
        try:
            return getattr(client, operation)(**arguments)
        except client.exceptions.ClientError as error:
            code = error.response.get("Error", {}).get("Code", "error")
            raise RotationError(f"Secrets Manager {operation} {name}: {code}") from None

    @staticmethod
    def _fields(response: dict, where: str) -> dict:
        try:
            fields = json.loads(response.get("SecretString") or "")
        except ValueError:
            fields = None
        if not isinstance(fields, dict):
            raise RotationError(f"{where}: SecretString is not a JSON object")
        return fields

    def _current(self, location: Location) -> tuple[dict, dict]:
        client, name = self._lane(location)
        response = self._call(
            client, "get_secret_value", name, SecretId=name, VersionStage="AWSCURRENT"
        )
        return response, self._fields(response, f"{location} (Secrets Manager {name})")

    def _value(self, location: Location) -> Secret:
        _, fields = self._current(location)
        return text_field(fields, location.key, f"{location} (Secrets Manager {self._lane(location)[1]})")

    def get_secret(self, location: Location) -> SecretRecord:
        response, fields = self._current(location)
        where = f"{location} (Secrets Manager {response['Name']})"
        return SecretRecord(
            location,
            f"{location.env}#{response['ARN']}#{location.key}",
            version_number(response["CreatedDate"]),
            text_field(fields, location.key, where),
        )

    @classmethod
    def _versions(cls, client, secret: str) -> list[dict]:
        listed, token = [], None
        while True:
            page = cls._call(
                client,
                "list_secret_version_ids",
                secret,
                SecretId=secret,
                IncludeDeprecated=True,
                **({"NextToken": token} if token else {}),
            )
            listed += page["Versions"]
            token = page.get("NextToken")
            if not token:
                return listed

    def _record(self, client, secret: str, key: str, entry: dict) -> VersionRecord:
        response = self._call(
            client, "get_secret_value", secret, SecretId=secret, VersionId=entry["VersionId"]
        )
        where = f"Secrets Manager {response['Name']} version {entry['VersionId']}"
        value = text_field(self._fields(response, where), key, where)
        return VersionRecord(
            entry["VersionId"], version_number(entry["CreatedDate"]), value, entry["CreatedDate"]
        )

    def get_version(self, location: Location, version: int) -> VersionRecord:
        client, name = self._lane(location)
        matches = [
            entry
            for entry in self._versions(client, name)
            if version_number(entry["CreatedDate"]) == version
        ]
        if len(matches) != 1:
            raise RotationError(
                f"{location}: Secrets Manager {name} has {len(matches)} versions created at {version}, not one"
            )
        return self._record(client, name, location.key, matches[0])

    def list_versions(self, secret_id: str) -> list[VersionRecord]:
        env, _, rest = secret_id.partition("#")
        arn, _, key = rest.rpartition("#")
        if env not in self._environments:
            raise RotationError(f"{arn}: no Secrets Manager settings for environment {env}")
        client = self._environments[env][0]
        return [
            self._record(client, arn, key, entry)
            for entry in self._versions(client, arn)
        ]

    def write_batches(self, groups: list[dict[Location, Secret]]) -> list[NativeWrite]:
        """One write per secret, holding every group's values for it."""
        return planned_writes(groups, lambda loc: self._lane(loc)[1], self._value)

    def write(self, batch: NativeWrite) -> None:
        client, name = self._lane(batch.locations[0])
        response, fields = self._current(batch.locations[0])
        require_unchanged(
            batch,
            {key: text_field(fields, key, f"Secrets Manager {name}") for key in batch.planned},
        )
        replaced = {loc.key: value.reveal() for loc, value in batch.values.items()}
        put = self._call(
            client,
            "put_secret_value",
            name,
            SecretId=name,
            SecretString=json.dumps({**fields, **replaced}),
            ClientRequestToken=str(uuid.uuid4()),
        )
        stages = self._call(client, "describe_secret", name, SecretId=name)["VersionIdsToStages"]
        previous = [version for version, labels in stages.items() if "AWSPREVIOUS" in labels]
        current = [version for version, labels in stages.items() if "AWSCURRENT" in labels]
        if previous != [response["VersionId"]] or current != [put["VersionId"]]:
            raise RotationError(
                f"{batch}: another client wrote Secrets Manager {name} around this write, which read version "
                f"{response['VersionId']} and put {put['VersionId']}; AWS now labels {previous} AWSPREVIOUS and "
                f"{current} AWSCURRENT, so a write may have been overwritten"
            )

    def reference_target(self, location: Location, value: Secret) -> Location | None:
        return None

    def references_in(self, location: Location, value: Secret) -> list[Location]:
        return []

    def permissions(self, locations: list[Location]) -> Permissions:
        return _permissions(
            {env: (client.meta.region_name, prefix) for env, (client, prefix) in self._environments.items()}, locations
        )

    def doctor(self, locations: list[Location]) -> grant_checks.Checked:
        """Each environment's identity, checked with IAM's own simulation of its policies."""
        if self._clients is None:
            return grant_checks.Checked([], "no AWS session to check the identity with")
        missing = []
        for env in sorted({location.env for location in locations}):
            caller, simulate = grant_checks.boto3_identity(lambda service: self._clients(env, service))
            mine = [location for location in locations if location.env == env]
            checked = grant_checks.aws(caller, simulate, self.permissions(mine).grants)
            if checked.note:
                return checked
            missing += checked.missing
        return grant_checks.Checked(missing)

    def create_throwaway(self, values: dict[Location, str]) -> None:
        """Creates one secret holding `values` as its JSON; AWS refuses a name that exists."""
        [(client, name)] = {self._lane(location) for location in values}
        fields = {location.key: value for location, value in values.items()}
        self._call(client, "create_secret", name, Name=name, SecretString=json.dumps(fields))

    def delete_throwaway(self, locations: list[Location]) -> None:
        for client, name in {self._lane(location) for location in locations}:
            self._call(client, "delete_secret", name, SecretId=name, ForceDeleteWithoutRecovery=True)


def from_settings(config: dict, base: Path) -> AwsSecretsManagerStore:
    """`environments` ({env: {region, prefix, profile}}) and an optional `endpoint_url` (LocalStack)."""
    import boto3

    environments = config["environments"]
    refuse_overlapping_lanes(
        "aws-secrets-manager",
        {env: ((entry.get("profile"), entry["region"]), entry.get("prefix", "")) for env, entry in environments.items()},
    )
    sessions = {env: boto3.session.Session(profile_name=entry.get("profile")) for env, entry in environments.items()}

    def client(env: str, service: str):
        return sessions[env].client(
            service, region_name=environments[env]["region"], endpoint_url=config.get("endpoint_url")
        )

    return AwsSecretsManagerStore(
        {env: (client(env, "secretsmanager"), entry.get("prefix", "")) for env, entry in environments.items()},
        client,
    )
