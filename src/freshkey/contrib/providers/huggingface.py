# SPDX-License-Identifier: FSL-1.1-ALv2
"""Hugging Face tokens: minted in the browser (Hugging Face has no token-creation API), verified and revoked by API."""

from datetime import datetime

import httpx
from huggingface_hub import HfApi
from huggingface_hub.errors import HfHubHTTPError

from ...gate import Usage, UsageReading
from ...model import Location, SecretRecord
from ...providers.base import Minted, Provider
from ...secret import RotationError, Secret

HF = "https://huggingface.co"
REQUIRED = ("org", "probe_repo", "expected_user", "private_repo", "token_name")


def hf_get(path: str, token: Secret) -> httpx.Response:
    return httpx.get(
        f"{HF}{path}", headers={"Authorization": f"Bearer {token.reveal()}"}, timeout=30
    )


def write_probe(token: Secret, probe_repo: str, expect_write: bool = False) -> str:
    """Create and delete `probe_repo`: a read-only token must get 403, a write token must succeed."""
    api = HfApi(token=token.reveal())
    try:
        api.create_repo(probe_repo, private=True, repo_type="model")
    except HfHubHTTPError as error:
        status = error.response.status_code
        if status == 403 and not expect_write:
            return "write probe: 403"
        expected = (
            "success for a write token" if expect_write else "403 for a read-only token"
        )
        raise RotationError(
            f"write probe returned {status}, expected {expected}"
        ) from None
    try:
        api.delete_repo(probe_repo, repo_type="model")
    except HfHubHTTPError as error:
        raise RotationError(
            f"write probe created {probe_repo} and deleting it returned "
            f"{error.response.status_code}; delete that repo by hand. Not propagating."
        ) from None
    if expect_write:
        return f"write probe: created and deleted {probe_repo}"
    raise RotationError(
        f"token can WRITE: it created {probe_repo} (now deleted); a read-only token is required. Not propagating."
    )


class HuggingFace(Provider):
    needs_operator = True

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        engine = credential.provider
        if missing := [key for key in REQUIRED if not engine.get(key)]:
            raise RotationError(f"{credential.id}: huggingface needs provider.{', provider.'.join(missing)}")
        self.org_tokens = f"{HF}/organizations/{engine['org']}/settings/tokens"
        self.probe_repo = engine["probe_repo"]
        self.expected_user = engine["expected_user"]
        self.private_repo = engine["private_repo"]
        self.read_only = bool(engine.get("read_only", True))
        self.token_name = engine["token_name"]

    def _whoami(self, token: Secret) -> dict:
        response = hf_get("/api/whoami-v2", token)
        if response.status_code != 200:
            raise RotationError(f"whoami-v2 returned {response.status_code}")
        return response.json()

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        names = {}
        for record in current.values():
            if record.value.fp in names:
                continue
            try:
                token = self._whoami(record.value)["auth"]["accessToken"]
                names[record.value.fp] = token.get("displayName")
            except RotationError as error:
                names[record.value.fp] = f"unresolved ({error})"
        return {"tokens": names}

    def imported_handle(self, old_authorization_id: str | None) -> dict:
        if old_authorization_id:
            raise RotationError("huggingface takes no --old-authorization-id")
        return {"tokens": {"imported": "the token of the imported prior version"}}

    def plan(self, old: dict) -> list[str]:
        return [
            *(f"old token fp {fp}: {name}" for fp, name in old["tokens"].items()),
            f"mint in Chrome as {self.expected_user} on the org Tokens page {self.org_tokens}, named {self.token_name.format(date='<YYYYMMDD>')}; copy it to the clipboard",
            f"verify: whoami-v2 user {self.expected_user}, {self.private_repo} 200"
            + (
                ", write probe 403"
                if self.read_only
                else ", write probe creates and deletes a repo"
            ),
            "clipboard is cleared after the store write",
        ]

    def mint(self, old: dict) -> Minted:
        name = self.token_name.format(date=f"{self.ctx.now():%Y%m%d}")
        self.ctx.out(f"Mint the token on the org Tokens page, {self.org_tokens}. Name: {name}.")
        self.ctx.operator.wait(
            "Copy the new token to the clipboard (never paste it here)."
        )
        token = self.ctx.operator.read_clipboard()
        if not token.reveal().startswith("hf_"):
            raise RotationError("clipboard does not hold an hf_ token")
        return Minted({"token": token}, {"token_fp": token.fp})

    def verify(self, minted: Minted) -> list[str]:
        token = minted.values["token"]
        whoami = self._whoami(token)
        if whoami.get("name") != self.expected_user:
            raise RotationError(
                f"token belongs to {whoami.get('name')!r}, expected {self.expected_user}"
            )
        lines = [
            f"whoami-v2: {whoami['name']}, role {whoami['auth']['accessToken'].get('role')}"
        ]
        status = hf_get(f"/api/{self.private_repo}", token).status_code
        if status != 200:
            raise RotationError(f"private repo {self.private_repo} returned {status}")
        lines.append(f"private repo {self.private_repo}: 200")
        lines.append(write_probe(token, self.probe_repo, expect_write=not self.read_only))
        return lines

    def abandon(self, minted: Minted) -> list[str]:
        return ["delete the unwritten token on the Tokens page"]

    def cleanup(self, minted: Minted) -> list[str]:
        self.ctx.operator.clear_clipboard()
        return ["clipboard cleared"]

    def usage(self, old: dict, since: datetime) -> UsageReading:
        if not self.ctx.interactive:
            return UsageReading(Usage.UNKNOWN, since, ["no operator at a terminal to read the org Tokens list"])
        names = ", ".join(old["tokens"].values())
        answer = self.ctx.operator.confirm(
            f"On {self.org_tokens}, has the Last Used Date of {names} stayed before {since:%Y-%m-%d %H:%M} UTC?"
        )
        signal = Usage.UNUSED if answer else Usage.IN_USE
        return UsageReading(
            signal, since, [f"operator answer on the org Tokens list: {signal.value}"]
        )

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        lines = []
        for value in {v.fp: v for v in prior_values.values()}.values():
            if hf_get("/api/whoami-v2", value).status_code == 401:
                lines.append(f"fp {value.fp} already revoked; whoami-v2 401")
                continue
            response = httpx.post(
                f"{HF}/api/credentials/revoke",
                json={"credentials": [value.reveal()]},
                timeout=30,
            )
            if not 200 <= response.status_code < 300:
                raise RotationError(
                    f"revoke fp {value.fp} returned {response.status_code}"
                )
            after = hf_get("/api/whoami-v2", value).status_code
            if after != 401:
                raise RotationError(
                    f"fp {value.fp} still answers whoami-v2 with {after} after revoke"
                )
            lines.append(f"revoked fp {value.fp}; whoami-v2 now 401")
        return lines
