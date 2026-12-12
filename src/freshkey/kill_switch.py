# SPDX-License-Identifier: FSL-1.1-ALv2
import json
from dataclasses import dataclass

from . import grant_checks
from .ambient import aws
from .permissions import Grant, Permissions
from .secret import RotationError, cli_error


@dataclass
class SsmParameterKillSwitch:
    name: str
    region: str

    def paused(self) -> bool:
        result = aws(
            "ssm", "get-parameter", "--name", self.name, "--region", self.region
        )
        if result.returncode != 0:
            raise RotationError(
                f"kill switch {self.name} unreadable: {cli_error(result.stderr)}"
            )
        return (
            json.loads(result.stdout)["Parameter"]["Value"].strip().lower() != "false"
        )

    def permissions(self) -> Permissions:
        arn = f"arn:aws:ssm:{self.region}:{{account}}:parameter/{self.name.lstrip('/')}"
        return Permissions(grants={Grant("aws", action, arn) for action in ("ssm:GetParameter", "ssm:PutParameter")})

    def doctor(self) -> grant_checks.Checked:
        return grant_checks.aws(*grant_checks.cli_identity(), self.permissions().grants)

    def pause(self) -> None:
        result = aws(
            "ssm",
            "put-parameter",
            "--name",
            self.name,
            "--value",
            "true",
            "--type",
            "String",
            "--overwrite",
            "--region",
            self.region,
        )
        if result.returncode != 0:
            raise RotationError(
                f"setting the kill switch {self.name} failed: {cli_error(result.stderr)}"
            )


def from_settings(config: dict) -> SsmParameterKillSwitch:
    return SsmParameterKillSwitch(config["name"], config["region"])
