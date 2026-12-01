# SPDX-License-Identifier: FSL-1.1-ALv2
"""The registry checks of the core's own modules, dual_key and store_native; a provider module's checks are its
`plugins.ProviderSpec` blockers. Standard library and PyYAML only: `freshkey check` runs them offline. Consumer and
signal fields are checked by their kinds (`kinds.item_problems`)."""

from . import installation
from .model import Location
from .secret import RotationError


def dual_key_problems(credential) -> list[str]:
    problems = []
    listed = {str(location) for location in credential.listed}
    if "anchor" in credential.provider:
        anchor = credential.provider["anchor"]
        if (
            not isinstance(anchor, str)
            or anchor.endswith("_PREVIOUS")
            or anchor not in listed
            or f"{anchor}_PREVIOUS" not in listed
        ):
            problems.append(f"{credential.id}: provider.anchor must name a listed current/PREVIOUS pair")
    for item in credential.consumers:
        for signal in item.signals or []:
            secret = signal.get("secret")
            if signal["kind"] == "cloud_run" and secret and not secret.endswith("_PREVIOUS"):
                problems.append(
                    f"{credential.id}: consumer {item.label} cloud_run signal waits for a new {secret} version, which "
                    "a dual_key stage never writes (it writes only *_PREVIOUS), so swap deadlocks; gate on pickups"
                )
    return problems


def store_native_problems(credential) -> list[str]:
    """A store's own rotation writes `provider.rotated`; the window never selects the entry."""
    provider, problems = credential.provider, []
    if credential.mechanism != "store-native":
        problems.append(f"{credential.id}: module store_native needs mechanism store-native")
    if provider.get("store") not in installation.store_settings()[0]:
        problems.append(f"{credential.id}: store_native needs provider.store, a configured store")
    if not isinstance(provider.get("rotation"), str) or not provider["rotation"].strip():
        problems.append(f"{credential.id}: store_native needs provider.rotation, the store rotation's name")
    rotated = provider.get("rotated")
    try:
        inside = isinstance(rotated, list) and {Location.parse(text) for text in rotated} <= set(credential.listed)
    except RotationError:
        inside = False
    if not rotated or not inside:
        problems.append(f"{credential.id}: store_native provider.rotated must list some of the entry's locations")
    return problems


CHECKS = {"dual_key": dual_key_problems, "store_native": store_native_problems}


def problems(credential) -> list[str]:
    check = CHECKS.get(credential.provider.get("module"))
    return check(credential) if check else []
