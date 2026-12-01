# SPDX-License-Identifier: FSL-1.1-ALv2
"""Window cadences, the default soak and the delete-delay rule. Standard library and PyYAML only: `freshkey check` reads it offline."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import installation, plugins


def window_cadences() -> set[int]:
    return set(installation.settings()["window"]["cadence_days"])


def rotation_zone() -> ZoneInfo:
    return ZoneInfo(installation.settings()["timezone"])


def rotation_date(moment: datetime) -> date:
    """The rotation day a moment falls on: the window's own date in the installation's time zone, so a late-evening
    run counts for the day it ran, not the next UTC day."""
    return moment.astimezone(rotation_zone()).date()


DEFAULT_SOAK = timedelta(days=7)


def reversible_retirement() -> set[str]:
    """Modules whose first retirement step is a disable the vendor undoes at once (GCP keys enable, AWS keys Active);
    only these may disable after a short soak and delete after a longer, separate delay."""
    return {name for name, spec in plugins.provider_specs().items() if spec.reversible_retirement}


def delete_after_problem(
    credential_id: str, module: str | None, soak: timedelta, delete_after: timedelta | None
) -> str | None:
    """Why `delete_after`, how long a disabled key waits before its irreversible delete (None means the soak), is
    refused: only a reversible first step may be followed by a separate delete, and the delete may not run before the
    vendor has published the key's last use."""
    if delete_after is not None:
        if delete_after <= timedelta(0):
            return f"{credential_id}: delete_after {delete_after} must be positive"
        if module not in reversible_retirement():
            return (
                f"{credential_id}: delete_after is only for modules whose first retirement step is reversible "
                f"({', '.join(sorted(reversible_retirement()))}), not {module!r}"
            )
        if delete_after < soak:
            return f"{credential_id}: delete_after {delete_after} is shorter than the soak {soak}"
    spec = plugins.provider_spec(module)
    lag = spec.usage_lag if spec else None
    if lag is not None and (delete_after or soak) < lag:
        return (
            f"{credential_id}: the delete would run {delete_after or soak} after the disable, before "
            f"{module}'s {lag} usage-publishing lag; set delete_after to at least {lag.seconds // 3600}h"
        )
    return None
