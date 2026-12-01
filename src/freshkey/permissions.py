# SPDX-License-Identifier: FSL-1.1-ALv2
"""What rotating one credential needs from the runner, value-free: each provider reports it, and an installation
can render the window's needs into its store privilege, cloud policies and bindings. `grants` are the
platform permissions a connector (store, journal, kill switch, usage source, consumer) needs, in the platform's own
terms: the one list the connector docs' policies and `freshkey doctor` read."""

from dataclasses import dataclass, field

from .model import Location
from .secret import RotationError

ENGINE_READS = (
    ("admin", "location"),
    ("admin", "refresh"),
    ("admin", "client"),
    ("replica_host",),
    ("account_sid",),
    ("management_token",),
    ("app_secret",),
    ("heroku_token",),
    ("config",),
    ("rotator",),
    ("rotator_username",),
    ("rotator_password",),
    ("verify", "subject"),
)


@dataclass(frozen=True, order=True)
class Grant:
    """One permission an identity needs: `platform` names the system that grants it (aws, gcp, vault, kubernetes,
    github, postgres), `action` is that system's name for it (an IAM action, a GCP permission, a Vault capability, a
    Kubernetes verb, a GitHub token permission, a table privilege) and `resource` what it is on. An AWS resource
    holds `{account}` where the account id goes, filled in only when doctor asks AWS, never printed."""

    platform: str
    action: str
    resource: str

    def __str__(self) -> str:
        return f"{self.platform} {self.action} on {self.resource}"


@dataclass
class Permissions:
    rotates: list[Location] = field(default_factory=list)
    reads: set[Location] = field(default_factory=set)
    writes: set[Location] = field(default_factory=set)
    clis: set[str] = field(default_factory=set)
    aws_users: set[str] = field(default_factory=set)
    cloudfront_key_groups: set[str] = field(default_factory=set)
    ssh_key_instances: set[str] = field(default_factory=set)
    gcp_service_accounts: set[str] = field(default_factory=set)
    gcp_project_roles: set[tuple[str, str]] = field(default_factory=set)
    gcp_pickup_roles: set[tuple[str, str, str]] = field(default_factory=set)
    grants: set[Grant] = field(default_factory=set)

    def only_keys(self, keys: set[str]) -> None:
        """Narrows `rotates` to the keys the module replaces; the rest of the entry's locations are read only."""
        self.rotates = [loc for loc in self.rotates if loc.key in keys]


def engine_reads(engine: dict) -> set[Location]:
    """The authority and config locations any module may name in its `provider` block, before references are followed."""
    reads = set()
    for path in ENGINE_READS:
        value = engine
        for name in path:
            value = (value or {}).get(name)
        if value:
            reads.add(Location.parse(value))
    return reads


def engine_field(credential, name: str) -> str:
    """A platform name only grants use (an IAM user, a key group, a service account), read from the registry entry."""
    value = credential.provider.get(name)
    if not value:
        raise RotationError(f"{credential.id}: no provider.{name} in registry.yaml")
    return value


def project_of(service_account: str) -> str:
    return service_account.split("@", 1)[1].split(".", 1)[0]
