# SPDX-License-Identifier: FSL-1.1-ALv2
"""Which of freshkey's own plugins need an optional extra (`freshkey[aws]` and so on), and whether it is installed.
Read from package metadata alone, so `freshkey check` stays offline and imports no SDK."""

import re
from functools import cache
from importlib.metadata import PackageNotFoundError, requires, version

from . import plugins

DISTRIBUTION = "freshkey"
NEEDS = {
    plugins.STORES: {"aws-secrets-manager": "aws", "gcp-secret-manager": "gcp"},
    plugins.PROVIDERS: {
        "ssh_authorized_key": "aws",
        "gcp_sa_key": "gcp",
        "github_app_key": "gcp",
        "postgres_ab": "postgres",
        "heroku_pg_credential": "postgres",
        "huggingface": "huggingface",
    },
    plugins.CONSUMERS: {"modal-secret": "modal", "github-actions-secret": "github"},
    plugins.JOURNALS: {"gs": "gcp", "postgres": "postgres", "postgresql": "postgres"},
    plugins.KILL_SWITCHES: {"gcs-object": "gcp"},
    plugins.SINKS: {"otel": "otel"},
    plugins.USAGE_SOURCES: {"cloudwatch-logs": "aws"},
}
EXTRA_MARKER = re.compile(r"""^([A-Za-z0-9._-]+).*;\s*extra\s*==\s*["']([a-z0-9-]+)["']""")


@cache
def distributions() -> dict[str, tuple[str, ...]]:
    """Each extra's distributions, from freshkey's own metadata."""
    found: dict[str, list[str]] = {}
    try:
        lines = requires(DISTRIBUTION) or []
    except PackageNotFoundError:
        return {}
    for line in lines:
        if (match := EXTRA_MARKER.match(line)) and match.group(1) != DISTRIBUTION:
            found.setdefault(match.group(2), []).append(match.group(1))
    return {extra: tuple(names) for extra, names in found.items()}


def installed(name: str) -> bool:
    try:
        version(name)
    except PackageNotFoundError:
        return False
    return True


def missing(group: str, name: str) -> str | None:
    """The extra a built-in plugin needs and this environment lacks, or None."""
    extra = NEEDS.get(group, {}).get(name)
    if extra is None or all(installed(dist) for dist in distributions().get(extra, ())):
        return None
    return extra


def install_hint(extra: str) -> str:
    return f"install freshkey[{extra}] (`uv tool install 'freshkey[{extra}]'`)"


def for_module(module: str) -> str | None:
    """The extra whose distribution provides an importable top-level module, for a ModuleNotFoundError."""
    top = module.partition(".")[0].replace("_", "-").lower()
    aliases = {"botocore": "boto3", "nacl": "pynacl", "google": "google-auth", "opentelemetry": "opentelemetry-api"}
    wanted = aliases.get(top, top)
    for extra, names in distributions().items():
        if any(name.lower().replace("_", "-") == wanted for name in names):
            return extra
    return None
