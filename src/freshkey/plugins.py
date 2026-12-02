# SPDX-License-Identifier: FSL-1.1-ALv2
"""Plugins, found through Python entry points: one group per seam, each name a type the installation config or the
registry names. Standard library only: the offline registry check lists the registered providers and pickup kinds
from metadata alone, and loads nothing but the light `ProviderSpec` and `StoreSpec` objects the provider and store
groups register.

| Group | A name is | The object is |
| --- | --- | --- |
| `freshkey.stores` | a store `type` | a `StoreSpec` |
| `freshkey.providers` | a registry `provider.module` | a `ProviderSpec` |
| `freshkey.consumers` | a pickup `kind` | an `interfaces.Consumer` |
| `freshkey.signals` | a consumer or signal `kind` | an `interfaces.DeploySignal` |
| `freshkey.destinations` | a Secret Sync destination | an `interfaces.SyncDestination` |
| `freshkey.journals` | a journal URL scheme (`file` for a path) | `factory(target, config) -> Journal` |
| `freshkey.kill_switches` | a kill switch `type` | `from_settings(config) -> KillSwitch` |
| `freshkey.sinks` | an event sink `type` | `from_settings(store, config) -> EventSink` |
| `freshkey.usage_sources` | a usage source `type` | `from_settings(store, config, tables) -> UsageSource` |
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import cache
from importlib import import_module
from importlib.metadata import EntryPoint, entry_points

from .interfaces import StoreCapabilities
from .secret import RotationError

STORES = "freshkey.stores"
PROVIDERS = "freshkey.providers"
CONSUMERS = "freshkey.consumers"
SIGNALS = "freshkey.signals"
DESTINATIONS = "freshkey.destinations"
JOURNALS = "freshkey.journals"
KILL_SWITCHES = "freshkey.kill_switches"
SINKS = "freshkey.sinks"
USAGE_SOURCES = "freshkey.usage_sources"


@cache
def registered(group: str) -> dict[str, EntryPoint]:
    """The group's entry points by name, in the order their distributions declare them."""
    found: dict[str, EntryPoint] = {}
    for point in entry_points(group=group):
        if point.name in found and found[point.name].value != point.value:
            raise RotationError(
                f"{group} {point.name!r} is registered twice: {found[point.name].value} and {point.value}"
            )
        found[point.name] = point
    return found


def names(group: str) -> tuple[str, ...]:
    return tuple(registered(group))


@cache
def load(group: str, name: str):
    try:
        point = registered(group)[name]
    except KeyError:
        raise RotationError(
            f"no {group} plugin named {name!r}; installed: {', '.join(registered(group)) or 'none'}"
        ) from None
    return point.load()


@cache
def loaded(group: str) -> dict:
    """Every plugin of the group, loaded, by name; the one dict each call returns, so a test may add to it."""
    return {name: load(group, name) for name in registered(group)}


def always(credential) -> bool:
    return True


def never(credential) -> bool:
    return False


@dataclass(frozen=True)
class ProviderSpec:
    """What the core and the offline registry check know of a provider module without importing it: the class that
    rotates (`package.module:Class`, imported on first use) and the traits the checks read.

    `window`: its revoke has been shown sound headless, so an entry may run daily or weekly. `usage_unknown(credential)`:
    it cannot show the old value unused, so its revoke leans on a complete consumer list. `usage_lag`: how late the
    vendor publishes a key's last use. `reversible_retirement`: its first retirement step is a disable the vendor
    undoes at once, so it may delete after a separate `delete_after`. `vendor`: the registry vendor whose provider
    blocks default to this module. `config_blocker` and `revoke_blocker` take (credential) and say why the entry is
    misconfigured (a registry error and the first revoke blocker) or why its revoke gate can never pass."""

    provider: str
    window: bool = False
    usage_unknown: Callable[[object], bool] = never
    usage_lag: timedelta | None = None
    reversible_retirement: bool = False
    vendor: str | None = None
    config_blocker: Callable[[object], str | None] | None = None
    revoke_blocker: Callable[[object], str | None] | None = None

    def load(self) -> type:
        module, _, name = self.provider.partition(":")
        return getattr(import_module(module), name)


@dataclass(frozen=True)
class StoreSpec:
    """What the core and the offline check know of a store type without importing it: the factory that builds it
    (`package.module:function`, called as `factory(config, base) -> InstalledStore` and imported on first use) and the
    capabilities every store it builds has. The store class reads its `capabilities` from here. An optional
    `permissions` (`package.module:function`, called as `function(config, locations) -> Permissions`) says what the store
    needs on those locations from its settings alone; `freshkey grants` reads it and never builds a store. `throwaway`
    says the store makes and deletes throwaway secrets, which `freshkey selftest` needs."""

    factory: str
    capabilities: StoreCapabilities
    permissions: str | None = None
    throwaway: bool = False

    def build(self, config: dict, base):
        return imported(self.factory)(config, base)


def imported(target: str):
    """The object a `package.module:name` string names, its module imported now."""
    module, _, name = target.partition(":")
    return getattr(import_module(module), name)


def provider_specs() -> dict[str, ProviderSpec]:
    return loaded(PROVIDERS)


def provider_spec(module: str | None) -> ProviderSpec | None:
    return provider_specs().get(module) if module else None
