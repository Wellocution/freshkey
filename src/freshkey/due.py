# SPDX-License-Identifier: FSL-1.1-ALv2
"""Offline reminders for credentials that still require a person to rotate."""

import datetime

from .cadence import rotation_zone
from .secret import RotationError

MANUAL_MECHANISMS = {"manual", "browser-manual"}
DUE_SOON_DAYS = 14
ALERT_BULLETS = 15
GROUPS = {
    "overdue": "OVERDUE",
    "due_soon": f"DUE WITHIN {DUE_SOON_DAYS} DAYS",
    "last_rotation_unknown": "LAST ROTATION UNKNOWN",
}


def line(row: dict) -> str:
    return (
        f"  {row['id']} ({row['risk']}): due {row['due'] or 'unknown'}, "
        f"last rotated {row['last_rotated'] or 'unknown'}, cadence {row['cadence_days']}d; "
        f"runbook: {row['runbook'] or 'unknown'}"
    )


def entries(registry, today: datetime.date | None = None) -> dict:
    today = today or datetime.datetime.now(rotation_zone()).date()
    groups = {group: [] for group in GROUPS}
    count = 0
    for credential in registry.credentials:
        if credential.mechanism not in MANUAL_MECHANISMS:
            continue
        count += 1
        cadence, last = credential.cadence_days, credential.last_rotated
        if not cadence:
            raise RotationError(f"{credential.id}: manual reminder needs a positive cadence")
        if last is not None and (type(last) is not datetime.date or last > today):
            raise RotationError(
                f"{credential.id}: last_rotated must be a date no later than today"
            )
        deadline = last + datetime.timedelta(days=cadence) if last else None
        if deadline is None:
            group = "last_rotation_unknown"
        elif deadline <= today:
            group = "overdue"
        elif deadline <= today + datetime.timedelta(days=DUE_SOON_DAYS):
            group = "due_soon"
        else:
            continue
        groups[group].append(
            {
                "id": credential.id,
                "risk": credential.risk,
                "due": deadline,
                "last_rotated": last,
                "cadence_days": cadence,
                "runbook": credential.runbook,
            }
        )
    for rows in groups.values():
        rows.sort(key=lambda row: (row["risk"], row["due"] or today, row["id"], line(row)))
    return {
        "date": today,
        "zone": rotation_zone().key,
        "count": count,
        "due_soon_days": DUE_SOON_DAYS,
        **groups,
    }


def report(registry, today: datetime.date | None = None) -> list[str]:
    data = entries(registry, today)
    lines = [
        f"Manual secret rotation due report for {data['date']} ({data['zone']}); {data['count']} credentials"
    ]
    for group, title in GROUPS.items():
        lines.append(f"{title} ({len(data[group])})")
        lines.extend(line(row) for row in data[group])
    lines.append(
        "Unknown dates need evidence or an initial rotation; reminders do not authorize a swap or revoke."
    )
    return lines


def due_alert(registry, today: datetime.date | None = None) -> str | None:
    """The reminder for a person: one line per manual credential overdue or due within DUE_SOON_DAYS, or None."""
    data = entries(registry, today)
    rows = data["overdue"] + data["due_soon"]
    if not rows:
        return None
    lines = [f":key: *Manual secret rotations due* ({len(rows)} on {data['date']})"]
    lines += [
        f"• `{row['id']}` {when(row['due'], data['date'])}: `{row['runbook'] or 'unknown'}`"
        for row in rows[:ALERT_BULLETS]
    ]
    if len(rows) > ALERT_BULLETS:
        lines.append(f"+{len(rows) - ALERT_BULLETS} more")
    return "\n".join(lines)


def when(deadline: datetime.date, today: datetime.date) -> str:
    days = (deadline - today).days
    return f"due in {days}d" if days > 0 else f"{-days}d overdue"
