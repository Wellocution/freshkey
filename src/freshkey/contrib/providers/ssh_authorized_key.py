# SPDX-License-Identifier: FSL-1.1-ALv2
"""A team SSH key on an EC2 host (`provider.instance`), rotated through a fixed SSM document rather than over SSH: the
new public key joins authorized_keys beside the old one, a real login proves it, and the old key's line leaves after
the soak. People fetch the key from the store; a saved copy kept past a rotation is not waited on.

The installation writes and deploys the document (`providers.ssh_authorized_key.document`); freshkey ships none. It
runs as root on the host and takes two parameters, `action` (`list`, `authorize` or `remove`) and `keyBody` (a base64
ed25519 public key body), and prints one JSON object: `keys` (each key's `type` and SHA256 `fingerprint`, as
`ssh-keygen -l` prints it, never its comment) and `host_key` (the host's `<type> <body>`); `remove` adds `removed`,
the number of lines it took out. `authorize` appends the key unless present; `remove` drops every line with that body.

https://docs.aws.amazon.com/systems-manager/latest/userguide/documents-syntax-data-elements-parameters.html
"""

import base64
import hashlib
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ... import installation
from ...consumers.host_drain import run_document
from ...gate import Usage, UsageReading
from ...model import Location, SecretRecord
from ...permissions import Grant
from ...providers.base import Minted, Provider, sole_value
from ...secret import RotationError, Secret, cli_error
from . import argv_name, ssh_authorized_key_blocker


def fingerprint(body: str) -> str:
    """The SHA256 fingerprint `ssh-keygen -l` prints for a public key body."""
    digest = hashlib.sha256(base64.b64decode(body, validate=True)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def ssm_document() -> str:
    """The SSM document that appends and removes a public key on the host."""
    return argv_name("ssh_authorized_key: document", installation.provider_settings("ssh_authorized_key")["document"])


def login_user() -> str:
    return argv_name("ssh_authorized_key: login_user", installation.provider_settings("ssh_authorized_key")["login_user"])


def public_body(private: Secret) -> str:
    key = serialization.load_ssh_private_key(private.reveal().encode(), password=None)
    return (
        key.public_key()
        .public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        )
        .decode()
        .split()[1]
    )


def login(address: str, host_key: str, private: Secret) -> subprocess.CompletedProcess:
    """`ssh <login_user()>@<address> true` offering only this key, held by a throwaway agent so it never touches disk, against
    the host key SSM read from the host itself."""
    with tempfile.TemporaryDirectory() as home:
        known_hosts = Path(home, "known_hosts")
        known_hosts.write_text(f"{address} {host_key}\n")
        socket = Path(home, "agent")
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": home,
            "SSH_AUTH_SOCK": str(socket),
        }
        agent = subprocess.Popen(
            ["ssh-agent", "-D", "-a", str(socket)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        try:
            deadline = time.monotonic() + 10
            while not socket.exists():
                if agent.poll() is not None or time.monotonic() > deadline:
                    raise RotationError("ssh-agent did not start")
                time.sleep(0.05)
            added = subprocess.run(
                ["ssh-add", "-q", "-"],
                input=private.reveal(),
                text=True,
                capture_output=True,
                env=env,
                timeout=30,
            )
            if added.returncode != 0:
                raise RotationError(
                    f"ssh-add refused the new key: {cli_error(added.stderr, [private.reveal()])}"
                )
            return subprocess.run(
                [
                    "ssh",
                    "-F",
                    os.devnull,
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "IdentityFile=none",
                    "-o",
                    f"IdentityAgent={socket}",
                    "-o",
                    f"UserKnownHostsFile={known_hosts}",
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    "ConnectTimeout=15",
                    "--",
                    f"{login_user()}@{address}",
                    "true",
                ],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                timeout=60,
            )
        finally:
            agent.kill()
            agent.wait()


class SshAuthorizedKey(Provider):
    importable = False

    @classmethod
    def permissions(cls, credential, reg):
        granted = super().permissions(credential, reg)
        instance = credential.provider["instance"]
        granted.ssh_key_instances.add(instance)
        granted.grants |= {
            Grant("aws", "ssm:SendCommand", f"arn:aws:ec2:*:{{account}}:instance/{instance}"),
            Grant("aws", "ssm:SendCommand", f"arn:aws:ssm:*:{{account}}:document/{ssm_document()}"),
            Grant("aws", "ssm:GetCommandInvocation", "*"),
        }
        granted.clis |= {"aws", "ssh"}
        return granted

    def __init__(self, credential, ctx):
        super().__init__(credential, ctx)
        if problem := ssh_authorized_key_blocker(credential):
            raise RotationError(f"{credential.id}: {problem}")
        self.instance = str(credential.provider["instance"])
        self.address = str(credential.provider["address"])

    def _host(self, action: str, **parameters: str) -> dict:
        """One run of the document; keyBody keeps its default when not given."""
        return json.loads(
            run_document(
                self.instance,
                ssm_document(),
                {
                    "action": [action],
                    **{name: [value] for name, value in parameters.items()},
                },
            )
        )

    def _authorized(self) -> set[str]:
        return {key["fingerprint"] for key in self._host("list")["keys"]}

    def identify(self, current: dict[Location, SecretRecord]) -> dict:
        value = sole_value({loc: record.value for loc, record in current.items()})
        old = fingerprint(public_body(value))
        if old not in self._authorized():
            raise RotationError(
                f"the served key {old} is not in authorized_keys on {self.instance}; revoke could not find it"
            )
        return {"fingerprint": old, "value_fps": [value.fp]}

    def plan(self, old: dict) -> list[str]:
        return [
            f"old key {old['fingerprint']} in {login_user()}'s authorized_keys on {self.instance}",
            f"mint: ed25519 in memory; {ssm_document()} appends its public key beside the old one",
            f"verify: ssh {login_user()}@{self.address} true with only the new key, host key read through SSM",
            "propagate: the OpenSSH private key, one batch",
            f"revoke: after the {self.credential.soak} soak, {ssm_document()} removes the old key's line",
        ]

    def mint(self, old: dict) -> Minted:
        key = Ed25519PrivateKey.generate()
        private = Secret(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.OpenSSH,
                serialization.NoEncryption(),
            ).decode()
        )
        body = public_body(private)
        authorized = self._host("authorize", keyBody=body)
        new = fingerprint(body)
        if new not in {key["fingerprint"] for key in authorized["keys"]}:
            raise RotationError(f"{new} is not in authorized_keys after authorize")
        return Minted(
            {"token": private}, {"fingerprint": new, "host_key": authorized["host_key"]}
        )

    def verify(self, minted: Minted) -> list[str]:
        result = login(self.address, minted.handle["host_key"], minted.values["token"])
        if result.returncode != 0:
            raise RotationError(
                f"ssh {login_user()}@{self.address} with the new key exited {result.returncode}: {cli_error(result.stderr, [minted.values['token'].reveal()])}"
            )
        return [
            f"new key {minted.handle['fingerprint']}: ssh {login_user()}@{self.address} true succeeded"
        ]

    abandon_revokes = True
    # The host removes a key by its public body, derived from the minted private key.
    abandons_by_handle = False

    def abandon(self, minted: Minted) -> list[str]:
        removed = self._host("remove", keyBody=public_body(minted.values["token"]))[
            "removed"
        ]
        return [
            f"removed {removed} authorized_keys line(s) of unverified new key {minted.handle['fingerprint']}"
        ]

    def usage(self, old: dict, since: datetime) -> UsageReading:
        return UsageReading(
            Usage.UNKNOWN,
            since,
            ["people re-fetch the key from the store; saved copies are not waited on"],
        )

    def revoke(self, old: dict, prior_values: dict[Location, Secret]) -> list[str]:
        body = public_body(sole_value(prior_values))
        if fingerprint(body) != old["fingerprint"]:
            raise RotationError(
                f"pinned prior versions do not hold key {old['fingerprint']}; not removing it"
            )
        served = fingerprint(
            public_body(
                sole_value(
                    {
                        loc: self.ctx.store.get_secret(loc).value
                        for loc in self.credential.locations
                    }
                )
            )
        )
        if served not in self._authorized():
            raise RotationError(
                f"the served key {served} is not in authorized_keys; removing {old['fingerprint']} would lock everyone out"
            )
        removed = self._host("remove", keyBody=body)["removed"]
        if not removed:
            return [f"old key {old['fingerprint']} already removed"]
        return [f"removed the authorized_keys line of old key {old['fingerprint']}"]
