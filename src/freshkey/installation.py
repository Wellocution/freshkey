# SPDX-License-Identifier: FSL-1.1-ALv2
"""This installation's plugins and their settings, from its config file: the one `use_config` names (the CLI's
`--config`), else `FRESHKEY_CONFIG`, else `freshkey.yaml` in the working directory. Nothing reads it before a setting
is needed. Paths in it are relative to the file. Each plugin `type` names an entry point (`plugins`)."""

import argparse
import os
from collections.abc import Callable
from functools import cache
from pathlib import Path

import yaml

from . import plugins
from .interfaces import (
    EventSink,
    InstalledStore,
    Journal,
    KillSwitch,
    SecretStore,
    UsageSource,
)
from .model import Location
from .permissions import Permissions
from .secret import RotationError

CONFIG_ENV = "FRESHKEY_CONFIG"
DEFAULT_CONFIG = "freshkey.yaml"
DEFAULT_PROD_ENVIRONMENT = "prod"
DEFAULT_RESOURCE_PREFIX = "freshkey-"
DEFAULT_WINDOW = {
    "cadence_days": [1, 7],
    "budget_minutes": 60,
    "stop_margin_minutes": 5,
    "unit_reserve_minutes": 10,
    "retire_workers": 2,
    "memory_reserve_mb": 1536,
    "risk_order": ["R3", "R2", "R1", "R0", "unknown"],
}
DEFAULT_EVENT_SINK = {"type": "stdout-json"}
REPOSITORY_URL = "https://github.com/Wellocution/freshkey"
QUICKSTART_URL = f"{REPOSITORY_URL}/blob/main/docs/quickstart/local-files.md"
EXAMPLES_URL = f"{REPOSITORY_URL}/tree/main/examples"
_chosen: Path | None = None


def config_option() -> argparse.ArgumentParser:
    """`--config`, as an argparse parent every command shares."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--config", type=Path, help=f"the installation config (default: {CONFIG_ENV}, else ./{DEFAULT_CONFIG})")
    return parser


def use_config(path: Path) -> None:
    global _chosen
    _chosen = Path(path)
    settings.cache_clear()


def config_source() -> tuple[Path, str]:
    """The config file and what chose it."""
    if _chosen is not None:
        return _chosen.resolve(), "--config"
    if os.environ.get(CONFIG_ENV):
        return Path(os.environ[CONFIG_ENV]).resolve(), CONFIG_ENV
    return Path(DEFAULT_CONFIG).resolve(), "the working directory"


def config_path() -> Path:
    return config_source()[0]


@cache
def settings() -> dict:
    path, chosen_by = config_source()
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise RotationError(
            f"no installation config at {path} (from {chosen_by}). To start one here, run `freshkey init` (the local "
            f"quickstart, {QUICKSTART_URL}) or copy a folder from {EXAMPLES_URL}; for an existing installation, pass "
            f"--config <file>, set {CONFIG_ENV}, or run where its {DEFAULT_CONFIG} is"
        ) from None
    return with_defaults(yaml.safe_load(text))


def with_defaults(config):
    """The config with the defaults of the optional sections filled in where they are absent: `window` key by key,
    `event_sink` and `deploy_checks`. A section given in the wrong shape is kept, so the schema refuses it. A missing
    `kill_switch` stays missing, so nothing reads it as clear."""
    if not isinstance(config, dict):
        return config
    window = config.get("window")
    defaults = {"event_sink": DEFAULT_EVENT_SINK, "deploy_checks": {}}
    return {
        **config,
        **{key: value for key, value in defaults.items() if config.get(key) is None},
        "window": DEFAULT_WINDOW | window if isinstance(window, dict) else window or DEFAULT_WINDOW,
    }


def prod_environment() -> str:
    """The environment whose consumers a rotation waits for and whose health gates a write: `prod_environment`,
    default `prod`."""
    return settings().get("prod_environment") or DEFAULT_PROD_ENVIRONMENT


def resource_prefix() -> str:
    """How names freshkey gives the resources it creates in a vendor account begin: `resource_prefix`, default
    `freshkey-`."""
    return settings().get("resource_prefix") or DEFAULT_RESOURCE_PREFIX


def path(name: str) -> Path:
    """A file the installation keeps beside its config (`paths`): registry, journal, reach_map or step_targets."""
    return config_path().parent / settings()["paths"][name]


def has_path(name: str) -> bool:
    return name in settings()["paths"]


def section(name: str, kind: str) -> dict:
    """The section's settings, refusing a plugin type this engine does not implement."""
    config = settings()[name]
    if config["type"] != kind:
        raise RotationError(f"{config_path().name} {name}: unknown type {config['type']!r}")
    return config


def consumer_settings(name: str) -> dict:
    """The `consumers` entry a consumer class reads its platform's names and ids from."""
    return settings()["consumers"][name]


def provider_settings(name: str) -> dict:
    return settings()["providers"][name]


def github_workflows() -> Path:
    return config_path().parent / consumer_settings("github")["workflows"]


def kill_switch() -> KillSwitch:
    """The configured kill switch. Without one this refuses, so a window stops rather than run unguarded."""
    config = settings().get("kill_switch")
    if config is None:
        raise RotationError(f"{config_path().name} has no kill_switch; `freshkey window` needs one")
    return plugins.load(plugins.KILL_SWITCHES, config["type"])(config)


def journal(target: str) -> Journal:
    """The journal at `target`, a path or a URL whose scheme names its plugin."""
    scheme, separator, _ = target.partition("://")
    return plugins.load(plugins.JOURNALS, scheme if separator else "file")(target, settings()["journal"])


def shared_journal() -> Journal:
    return journal(settings()["journal"]["shared"])


def slack_bot_token() -> Location:
    return Location.parse(section("event_sink", "slack-bot")["token"])


def event_sink(store: SecretStore) -> EventSink:
    config = settings()["event_sink"]
    return plugins.load(plugins.SINKS, config["type"])(store, config)


def store_settings() -> tuple[dict[str, dict], str]:
    """Each store's settings by name, and the default store's name: the one `secret_store`, named by its type, or the
    `secret_stores` map with its `default_store` (needed only when it holds more than one)."""
    config = settings()
    if "secret_store" in config:
        if "secret_stores" in config:
            raise RotationError(f"{config_path().name}: secret_store and secret_stores are exclusive")
        store = config["secret_store"]
        return {store["type"]: store}, store["type"]
    stores = config["secret_stores"]
    default = config.get("default_store")
    if default is None and len(stores) == 1:
        [default] = stores
    if default not in stores:
        raise RotationError(f"{config_path().name}: default_store must name one of {sorted(stores)}")
    for name in stores:
        if not name or ":" in name:
            raise RotationError(f"{config_path().name}: store name {name!r} must be non-empty and free of ':'")
    return stores, default


def infisical_settings() -> dict:
    """The installation's one Infisical store, or {} when it has none."""
    found = [c for c in store_settings()[0].values() if c["type"] == "infisical"]
    if len(found) > 1:
        raise RotationError(f"{config_path().name}: one Infisical store per installation")
    return found[0] if found else {}


def stores_without_topology() -> list[str]:
    """Stores whose readers, beyond the registry's listed consumers, freshkey cannot detect."""
    return sorted(set(store_settings()[0]) - set(topology_stores()))


def topology_stores() -> list[str]:
    """Stores that can list who reads them (syncs, references), and so need the reach map settings."""
    return sorted(
        name
        for name, config in store_settings()[0].items()
        if plugins.load(plugins.STORES, config["type"]).capabilities.topology
    )


def built_store(config: dict) -> InstalledStore:
    return plugins.load(plugins.STORES, config["type"]).build(config, config_path().parent)


def store_permissions(config: dict) -> Callable[[list[Location]], Permissions] | None:
    """What the store needs on given locations: from its settings alone when its spec can say, so nothing signs in,
    else from the built store; None when its plugin names no grants."""
    spec = plugins.load(plugins.STORES, config["type"])
    if getattr(spec, "permissions", None):
        from_settings = plugins.imported(spec.permissions)
        return lambda locations: from_settings(config, locations)
    return getattr(built_store(config), "permissions", None)


def secret_store() -> InstalledStore:
    """The store, signed in as this process's identity (the rotator in runner mode, else the operator); with several
    configured, a router serving each location from the store it names."""
    stores, default = store_settings()
    built = {name: built_store(config) for name, config in stores.items()}
    if len(built) == 1:
        return built[default]
    from .store import StoreRouter

    return StoreRouter(built, default)


def usage_source_logins() -> set[Location]:
    """The store locations the usage source signs in with: its `username` and `password`, when it names them."""
    config = settings()["usage_source"]
    return {Location.parse(config[key]) for key in ("username", "password") if key in config}


def usage_source_tables() -> tuple[str, ...]:
    """The Better Stack log source a postgres_ab entry's pgaudit lines land in when its `betterstack_tables` names
    none; empty for a usage source that takes no tables."""
    return tuple(settings()["usage_source"].get("tables") or ())


def usage_source(store: SecretStore, tables: tuple[str, ...]) -> UsageSource:
    config = settings()["usage_source"]
    return plugins.load(plugins.USAGE_SOURCES, config["type"])(store, config, tables)
