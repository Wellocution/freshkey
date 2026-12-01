# SPDX-License-Identifier: FSL-1.1-ALv2
"""The first-party provider modules (`freshkey.providers` entry points) and the dispatch from a registry entry to its
provider class. Standard library and PyYAML only: the offline registry check reads these specs, and a provider class
is imported only when an entry is rotated."""

import datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..permissions import Permissions
from ..plugins import PROVIDERS, ProviderSpec, always, provider_spec, provider_specs
from ..registry import DUAL_KEY, STORE_NATIVE, Credential, Registry
from ..secret import RotationError

if TYPE_CHECKING:
    from .base import Context, Provider

GCP_METRIC_RETENTION_DAYS = 42
GCP_METRIC_LAG = datetime.timedelta(hours=3)
GCP_MIN_SOAK = GCP_METRIC_LAG + datetime.timedelta(hours=1)
MIN_ATTRIBUTION_SOAK = datetime.timedelta(minutes=10)


def reads_usage_source(provider: dict) -> bool:
    """Whether a postgres_ab entry counts the old role's lines in the installation's usage source: `usage_source`, or
    its older name `betterstack` (default true)."""
    return provider.get("usage_source", provider.get("betterstack", True))


def postgres_ab_blocker(credential) -> str | None:
    provider = credential.provider
    if "usage_source" in provider and "betterstack" in provider:
        return "usage_source and betterstack are one setting; set only usage_source"
    soak_only = provider.get("soak_only", False)
    if not isinstance(soak_only, bool) or (soak_only and reads_usage_source(provider) is not False):
        return "soak_only must be boolean and requires usage_source: false"
    if reads_usage_source(provider) is False and not soak_only:
        return (
            "postgres_ab with usage_source: false reads only instant pg_stat_activity samples, "
            "which never cover the soak window; ship the cluster's pgaudit logs to the installation's usage source "
            "and set usage_source: true, or explicitly select soak_only: true with the complete-inventory fallback"
        )
    return None


def gcp_sa_key_blocker(credential) -> str | None:
    provider, soak, delete_after = credential.provider, credential.soak, credential.delete_after
    # The delete reads usage from the disable minus the metric lag (or the soak, if longer), plus the delete delay.
    query = (delete_after or soak) + max(soak, GCP_SA_KEY.usage_lag)
    if query > datetime.timedelta(days=GCP_METRIC_RETENTION_DAYS):
        return (
            f"the delete's usage query spans {query}, longer than the "
            f"{GCP_METRIC_RETENTION_DAYS}-day authn metric retention"
        )
    attribution_fallback = provider.get("attribution_fallback", False)
    verify = provider.get("verify")
    if verify is None:
        verify = {}
    if not isinstance(verify, dict):
        return "provider.verify must be a mapping"
    if not isinstance(attribution_fallback, bool) or (attribution_fallback and not verify.get("subject")):
        return "attribution_fallback must be boolean and requires verify.subject for domain-wide delegation"
    if attribution_fallback and soak < MIN_ATTRIBUTION_SOAK:
        return f"attribution_fallback requires a soak of at least {int(MIN_ATTRIBUTION_SOAK.total_seconds() // 60)}m for every cadence"
    soak_only = provider.get("soak_only", False)
    if not isinstance(soak_only, bool):
        return "soak_only must be boolean"
    if (delete_after or soak) < GCP_MIN_SOAK and not attribution_fallback and not soak_only:
        return (
            f"{'delete_after' if delete_after else 'soak'} {delete_after or soak} is shorter than {GCP_MIN_SOAK}: "
            f"the authn metric lags about {GCP_METRIC_LAG}, so the delete must wait for reported usage after cutover"
        )
    return None


def soak_only(credential) -> bool:
    return credential.provider.get("soak_only", False)


def gcp_usage_unknown(credential) -> bool:
    return credential.provider.get("attribution_fallback", False) or soak_only(credential)


AWS_IAM_ACCESS_KEY = ProviderSpec(
    "freshkey.providers.aws_iam_access_key:AwsIamAccessKey",
    window=True,
    usage_lag=datetime.timedelta(hours=4),
    reversible_retirement=True,
)
GCP_SA_KEY = ProviderSpec(
    "freshkey.providers.gcp_sa_key:GcpSaKey",
    window=True,
    usage_unknown=gcp_usage_unknown,
    usage_lag=GCP_METRIC_LAG,
    reversible_retirement=True,
    revoke_blocker=gcp_sa_key_blocker,
)
POSTGRES_AB = ProviderSpec(
    "freshkey.providers.postgres_ab:PostgresAB",
    window=True,
    usage_unknown=soak_only,
    revoke_blocker=postgres_ab_blocker,
)
CLOUDFLARE_API_TOKEN = ProviderSpec(
    "freshkey.providers.cloudflare_api_token:CloudflareApiToken", window=True, usage_unknown=always
)
GENERIC_MANUAL = ProviderSpec("freshkey.providers.generic_manual:GenericManual")


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
HTTP_TOKEN_REQUESTS = {
    "mint": ("path", "value", "id"),
    "verify": ("path",),
    "list": ("path", "id"),
    "revoke": ("path",),
}


def http_token_blocker(credential) -> str | None:
    """Why an `http_token` provider block cannot rotate, read offline."""
    engine = credential.provider
    base = urlsplit(str(engine.get("base_url", "")))
    loopback = base.scheme == "http" and base.hostname in LOOPBACK_HOSTS and not (base.username or base.password)
    if not (base.scheme == "https" and base.hostname) and not loopback:
        return "http_token: base_url must be an https URL, or http on 127.0.0.1, ::1 or localhost"
    if not engine.get("management_token"):
        return "http_token: management_token must name the store location of the admin token"
    for name, fields in HTTP_TOKEN_REQUESTS.items():
        block = engine.get(name)
        if not isinstance(block, dict) or any(
            not isinstance(block.get(field), str) or not block[field] for field in fields
        ):
            return f"http_token: {name} needs {', '.join(fields)}"
        if not block["path"].startswith("/") or block["path"].startswith("//"):
            return f"http_token: {name}.path must start with one / so the tokens only go to base_url"
    if not isinstance(engine["list"].get("items", ""), str):
        return "http_token: list.items must be a dotted path"
    if "{id}" not in engine["revoke"]["path"]:
        return "http_token: revoke.path must name the key by {id}"
    if bool(engine.get("legacy_id")) != bool(engine.get("legacy_fp")):
        return "http_token: legacy_id and legacy_fp go together"
    return None


HTTP_TOKEN = ProviderSpec(
    "freshkey.providers.http_token:HttpToken",
    window=True,
    usage_unknown=always,
    config_blocker=http_token_blocker,
)


def _provider(module: str) -> "type[Provider]":
    spec = provider_spec(module)
    if spec is None:
        raise RotationError(f"no {PROVIDERS} plugin named {module!r}; installed: {', '.join(provider_specs())}")
    return spec.load()


def module_class(credential: Credential) -> "type[Provider]":
    if credential.module == DUAL_KEY:
        raise RotationError(
            f"{credential.id}: dual_key entries step through `freshkey window` or `python -m freshkey.dual_key`"
        )
    if credential.module == STORE_NATIVE:
        raise RotationError(
            f"{credential.id}: rotated by store {credential.provider.get('store')}'s own rotation "
            f"({credential.provider.get('rotation')}); the engine never rotates it"
        )
    return _provider(credential.module)


def _loaded(module: str | None) -> "type[Provider] | None":
    spec = provider_spec(module)
    return spec.load() if spec else None


def headless(module: str) -> bool:
    """Whether a rotation through `module` needs no person, so the runner may be granted it."""
    cls = _loaded(module)
    return module == DUAL_KEY or bool(cls and not cls.needs_operator)


def permissions(credential: Credential, module: str, reg: Registry) -> Permissions:
    """What the runner needs to rotate a headless entry; dual_key needs only the generic engine reads."""
    from .base import Provider

    cls = Provider if module == DUAL_KEY else _provider(module)
    return cls.permissions(credential, reg)


def overlapping_retirements(credential: Credential) -> bool:
    cls = _loaded(credential.module)
    return bool(cls and cls.overlapping_retirements)


def quota_free(credential: Credential) -> bool:
    cls = _loaded(credential.module)
    return bool(cls and cls.quota_free)


def keeps_old_value(credential: Credential) -> bool:
    """Whether the old credential stays valid after the write: no `overlap`, and a module that can give the new one
    back (`abandon_revokes`) or leave it idle (`rollback_leaves_new_idle`)."""
    cls = _loaded(credential.module)
    return not credential.overlap and bool(cls and (cls.abandon_revokes or cls.rollback_leaves_new_idle))


def build(credential: Credential, ctx: "Context") -> "Provider":
    cls = module_class(credential)
    if ctx.runner and cls.needs_operator:
        raise RotationError(f"{credential.id}: {credential.module} needs an operator, refused in runner mode")
    return cls(credential, ctx)
