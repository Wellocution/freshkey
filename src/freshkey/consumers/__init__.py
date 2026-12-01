# SPDX-License-Identifier: FSL-1.1-ALv2
"""Which consumers a cutover signal can clear, judged offline. Standard library only: `freshkey check` reads it."""

from ..kinds import SOAK_COVERED_PICKUPS


def live_copies(copies: list) -> list[str]:
    """Recorded copies that may still authenticate with the old value, which no signal shows moved: every copy but
    git history, a leak that a revoke disarms rather than a user that it breaks. `unknown` is judged separately.
    """
    return [
        str(copy)
        for copy in copies
        if copy != "unknown" and "git history" not in str(copy).lower()
    ]


def unsignalled(consumers: list) -> list[str]:
    """Consumers no cutover signal can ever clear, judged offline (store-scope consumers are judged live, by their
    syncs)."""
    problems = []
    for item in consumers:
        if item.pickup == "app-release":
            problems.append(
                f"{item.label} is app-release: shipped builds keep the old value"
            )
        elif (
            item.pickup not in SOAK_COVERED_PICKUPS
            and item.folder is None
            and not item.spec
        ):
            problems.append(
                f"{item.label} ({item.pickup}) names no deploy to check; add signals or pickups"
            )
    return problems


def missing_pickups(consumers: list) -> list[str]:
    """Consumers a deploy moves, rather than their next run or restart, that no cutover signal names."""
    return [
        item.label
        for item in consumers
        if item.pickup not in SOAK_COVERED_PICKUPS and not any(item.spec.values())
    ]
