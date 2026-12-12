# SPDX-License-Identifier: FSL-1.1-ALv2
"""Kill switches beyond the SSM parameter (`freshkey.kill_switches`): a local file, an S3 or Cloud Storage object, an
environment variable and a GitHub repository variable. Each reads like the SSM switch: only the text `false` lets a
window run, anything else pauses it, and a switch that cannot be read raises, which stops the window like paused."""

import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import gcs, grant_checks
from .ambient import aws
from .permissions import Grant, Permissions
from .secret import RotationError, Secret, cli_error

PAUSED = "true"


def says_paused(text: str) -> bool:
    return text.strip().lower() != "false"


@dataclass
class FileKillSwitch:
    path: Path

    @property
    def name(self) -> str:
        return str(self.path)

    def paused(self) -> bool:
        try:
            return says_paused(self.path.read_text())
        except (OSError, UnicodeDecodeError) as error:
            raise RotationError(f"kill switch {self.name} unreadable: {type(error).__name__}") from None

    def pause(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False) as staged:
                if self.path.exists():
                    os.fchmod(staged.fileno(), stat.S_IMODE(self.path.stat().st_mode))
                staged.write(PAUSED)
            os.replace(staged.name, self.path)
        except OSError as error:
            raise RotationError(f"setting the kill switch {self.name} failed: {type(error).__name__}") from None


@dataclass
class S3ObjectKillSwitch:
    name: str
    region: str

    def _bucket_and_key(self) -> tuple[str, str]:
        bucket, _, key = self.name.removeprefix("s3://").partition("/")
        if not self.name.startswith("s3://") or not bucket or not key:
            raise RotationError(f"kill switch {self.name} is not s3://bucket/key")
        return bucket, key

    def permissions(self) -> Permissions:
        bucket, key = self._bucket_and_key()
        arn = f"arn:aws:s3:::{bucket}/{key}"
        return Permissions(grants={Grant("aws", action, arn) for action in ("s3:GetObject", "s3:PutObject")})

    def doctor(self) -> grant_checks.Checked:
        return grant_checks.aws(*grant_checks.cli_identity(), self.permissions().grants)

    def paused(self) -> bool:
        bucket, key = self._bucket_and_key()
        with tempfile.TemporaryDirectory() as workdir:
            body = Path(workdir) / "switch"
            result = aws(
                "s3api", "get-object", "--bucket", bucket, "--key", key, "--region", self.region, str(body)
            )
            if result.returncode != 0:
                raise RotationError(f"kill switch {self.name} unreadable: {cli_error(result.stderr)}")
            return says_paused(body.read_text())

    def pause(self) -> None:
        bucket, key = self._bucket_and_key()
        with tempfile.TemporaryDirectory() as workdir:
            body = Path(workdir) / "switch"
            body.write_text(PAUSED)
            result = aws(
                "s3api", "put-object", "--bucket", bucket, "--key", key, "--region", self.region, "--body", str(body)
            )
        if result.returncode != 0:
            raise RotationError(f"setting the kill switch {self.name} failed: {cli_error(result.stderr)}")


@dataclass
class GcsObjectKillSwitch:
    object: gcs.GcsObject

    @property
    def name(self) -> str:
        return self.object.uri

    def permissions(self) -> Permissions:
        return self.object.permissions()

    def doctor(self) -> grant_checks.Checked:
        return self.object.doctor()

    def paused(self) -> bool:
        found = self.object.read()
        if found is None:
            raise RotationError(f"kill switch {self.name} unreadable: no such object")
        return says_paused(found[0])

    def pause(self) -> None:
        self.object.write(PAUSED, None)


@dataclass
class EnvKillSwitch:
    """Read-only, for CI: the pipeline's own configuration sets the variable, so `pause` can only refuse."""

    name: str
    read_only = True

    def paused(self) -> bool:
        if self.name not in os.environ:
            raise RotationError(f"kill switch {self.name} unreadable: the variable is not set")
        return says_paused(os.environ[self.name])

    def pause(self) -> None:
        raise RotationError(f"kill switch {self.name} is an environment variable; set it to true in the CI settings")


@dataclass
class GitHubVariableKillSwitch:
    """A repository Actions variable, read and set with the token in the environment variable `token_env`."""

    repository: str
    variable: str
    token: Secret
    http: httpx.Client

    @property
    def name(self) -> str:
        return f"{self.repository} variable {self.variable}"

    def _request(self, method: str, path: str | None = None, **arguments) -> httpx.Response:
        try:
            return self.http.request(
                method,
                path or f"repos/{self.repository}/actions/variables/{self.variable}",
                headers={
                    "Authorization": f"Bearer {self.token.reveal()}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                **arguments,
            )
        except httpx.HTTPError as error:
            raise RotationError(f"kill switch {self.name} unreachable: {type(error).__name__}") from None

    def permissions(self) -> Permissions:
        """A fine-grained token's "Variables: read and write" (classic: `repo`)."""
        return Permissions(
            grants={Grant("github", "variables=write", f"{self.repository}/actions/variables/{self.variable}")}
        )

    def doctor(self) -> grant_checks.Checked:
        return grant_checks.github(lambda path: self._request("GET", path), self.permissions().grants)

    def paused(self) -> bool:
        response = self._request("GET")
        if not response.is_success:
            raise RotationError(f"kill switch {self.name} unreadable: GitHub returned {response.status_code}")
        value = response.json().get("value")
        if not isinstance(value, str):
            raise RotationError(f"kill switch {self.name} unreadable: GitHub returned no value")
        return says_paused(value)

    def pause(self) -> None:
        response = self._request("PATCH", json={"name": self.variable, "value": PAUSED})
        if not response.is_success:
            raise RotationError(f"setting the kill switch {self.name} failed: GitHub returned {response.status_code}")


def file(config: dict) -> FileKillSwitch:
    """`path`: the switch file; absent reads as unreadable, so create it holding `false`."""
    return FileKillSwitch(Path(config["path"]).expanduser())


def s3_object(config: dict) -> S3ObjectKillSwitch:
    """`uri` (s3://bucket/key) and `region`, with the ambient AWS login."""
    return S3ObjectKillSwitch(config["uri"], config["region"])


def gcs_object(config: dict) -> GcsObjectKillSwitch:
    """`uri` (gs://bucket/object), with Application Default Credentials (`freshkey[gcp]`)."""
    return GcsObjectKillSwitch(gcs.GcsObject(config["uri"], gcs.client()))


def env(config: dict) -> EnvKillSwitch:
    """`variable`: the environment variable's name."""
    return EnvKillSwitch(config["variable"])


def github_variable(config: dict) -> GitHubVariableKillSwitch:
    """`repository` (owner/name), `variable` and `token_env`, the environment variable holding a token that may read
    and write the repository's Actions variables."""
    token = os.environ.get(config["token_env"])
    if not token:
        raise RotationError(f"kill switch: {config['token_env']} holds no GitHub token")
    return GitHubVariableKillSwitch(
        config["repository"],
        config["variable"],
        Secret(token),
        httpx.Client(base_url="https://api.github.com/", timeout=30),
    )
