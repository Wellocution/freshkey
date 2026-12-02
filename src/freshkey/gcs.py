# SPDX-License-Identifier: FSL-1.1-ALv2
"""One Cloud Storage object over the JSON API, signed with Application Default Credentials (`freshkey[gcp]`): the
GCS journal and kill switch read and write through it. Reads and generation-matched writes retry 429, 5xx and dropped
connections with truncated exponential backoff, as Cloud Storage's retry strategy asks; an unconditional write does
not, since it is not idempotent."""

from dataclasses import dataclass
from functools import cache
from urllib.parse import quote

import httpx

from . import grant_checks, transient
from .permissions import Grant, Permissions
from .secret import RotationError

SCHEME = "gs://"
API = "https://storage.googleapis.com/"
SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"
# Cloud Storage takes one write per second to an object, and gcloud starts its retries at 1 s.
BACKOFF_S = 1
# Overwriting an object deletes its old generation, so a writer needs delete as well as create.
PERMISSIONS = ("storage.objects.get", "storage.objects.create", "storage.objects.delete")


@cache
def client() -> httpx.Client:
    """Signs in on its first request, so building a journal or kill switch on it (as `freshkey grants` does) needs no
    credentials."""
    from .stores.gcp_secret_manager import GoogleAuth

    def credentials():
        import google.auth

        return google.auth.default(scopes=[SCOPE])[0]

    return httpx.Client(base_url=API, auth=GoogleAuth(credentials), timeout=30)


@dataclass
class GcsObject:
    """`generation` is GCS's write counter for the object; 0 stands for an absent one in `ifGenerationMatch`."""

    uri: str
    http: httpx.Client

    def __post_init__(self):
        self.bucket, _, self.name = self.uri.removeprefix(SCHEME).partition("/")
        if not self.uri.startswith(SCHEME) or not self.bucket or not self.name:
            raise RotationError(f"{self.uri} is not gs://bucket/object")

    def permissions(self) -> Permissions:
        return Permissions(grants={Grant("gcp", permission, f"b/{self.bucket}") for permission in PERMISSIONS})

    def doctor(self) -> grant_checks.Checked:
        def held(resource: str, permissions: list[str]) -> set[str]:
            try:
                response = self.http.get(
                    f"storage/v1/{resource}/iam/testPermissions", params=[("permissions", p) for p in permissions]
                )
            except httpx.HTTPError as error:
                raise RotationError(f"{self.uri} unreachable: {type(error).__name__}") from None
            if not response.is_success:
                raise RotationError(f"{self.uri} testPermissions returned {response.status_code}")
            return set(response.json().get("permissions", []))

        return grant_checks.gcp(held, self.permissions().grants)

    def read(self) -> tuple[str, int] | None:
        """The object's text and generation, or None when it does not exist."""
        try:
            response = transient.request(
                "GET",
                lambda: self.http.get(
                    f"storage/v1/b/{self.bucket}/o/{quote(self.name, safe='')}", params={"alt": "media"}
                ),
                backoff_s=BACKOFF_S,
            )
        except httpx.HTTPError as error:
            raise RotationError(f"{self.uri} unreachable: {type(error).__name__}") from None
        if response.status_code == 404:
            return None
        if not response.is_success:
            raise RotationError(f"{self.uri} read returned {response.status_code}")
        return response.text, int(response.headers["x-goog-generation"])

    def write(self, text: str, generation: int | None) -> bool:
        """Uploads `text`; with a `generation`, only over that one (0: only when absent). False when the object moved
        first: another writer's, or this upload's own when an attempt that failed had applied."""
        params = {"uploadType": "media", "name": self.name}
        if generation is not None:
            params["ifGenerationMatch"] = str(generation)
        try:
            response = transient.request(
                "POST",
                lambda: self.http.post(
                    f"upload/storage/v1/b/{self.bucket}/o",
                    params=params,
                    content=text.encode(),
                    headers={"Content-Type": "text/plain"},
                ),
                idempotent=generation is not None,
                backoff_s=BACKOFF_S,
            )
        except httpx.HTTPError as error:
            raise RotationError(f"{self.uri} unreachable: {type(error).__name__}") from None
        if response.status_code == 412:
            return False
        if not response.is_success:
            raise RotationError(f"{self.uri} write returned {response.status_code}")
        return True
