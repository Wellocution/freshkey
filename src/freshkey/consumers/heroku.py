# SPDX-License-Identifier: FSL-1.1-ALv2
"""Heroku: a Secret Sync destination whose config change is itself a release (`freshkey.destinations`), and the
`heroku` cutover signal (`freshkey.signals`)."""

from datetime import datetime

import httpx

from ..ambient import describe, progress
from ..cutover import Cutover, Deploy, Signals, transient_failure
from ..interfaces import SyncDestination
from ..secret import RotationError

HEROKU_RELEASE_PENDING = {"pending"}
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def release_status(label: str, release: Deploy | None, floor: datetime):
    """A config change is itself a release, so a succeeded release after the write runs the new value."""
    if release and release.status == "succeeded" and release.created_at > floor:
        return (
            Cutover.CUT_OVER,
            f"{label}: Heroku release {release.created_at.isoformat()}",
        )
    shown = (
        f"{release.status} at {release.created_at.isoformat()}" if release else "none"
    )
    return (
        Cutover.PENDING,
        f"{label}: latest Heroku release {shown} is not after propagate",
    )


class HerokuReleases(SyncDestination):
    """A Heroku app, released by its sync's config change; with auto-sync off the window triggers that sync."""

    name = "heroku"
    title = "Heroku"
    config_key = "appName"
    write_releases = True

    def follows_writes(self, sync):
        return sync.get("auto_sync_enabled", True)

    def debt_key(self, target):
        return f"heroku:{target}"

    def display_name(self, signals, target):
        return target

    def named_target(self, signals, name):
        return name

    def sync_status(self, sync, label, synced, propagated_at, first_synced, signals):
        config = sync.get("destination_config") or {}
        return release_status(
            label, signals.heroku_latest_release(config[self.config_key]), propagated_at
        )

    def fresh_failure(self, window, target, since, label):
        return window._fresh_failure(
            label,
            lambda: window.ctx.signals.heroku_latest_release(target),
            since,
            HEROKU_RELEASE_PENDING,
            "succeeded",
        )

    def start(self, window, owed, since, delivered):
        syncs = [
            s
            for s in window.ctx.store.syncs()
            if s.get("destination") == self.name
            and s["destination_config"][self.config_key] == owed.target
        ]
        if len(syncs) != 1 or syncs[0]["name"] not in owed.syncs:
            raise RotationError("one Heroku sync per app is required for one release")
        since = window.ctx.now()
        try:
            window.ctx.store.trigger_sync(syncs[0])
        except Exception as error:
            # A request never sent or a 429 never ran the trigger; only a read timeout or 5xx may have.
            if (
                not transient_failure(error)
                or isinstance(error, NOT_SENT)
                or "returned 429" in str(error)
            ):
                raise
            progress(
                f"{self.label(window.ctx.signals, owed.target)}: sync trigger may have applied, reading its sync: "
                f"{describe(error)}"
            )
        with window._debts:
            owed.syncs[syncs[0]["name"]] = since
        return since, window._floors(owed)

    def trigger(self, signals, target, label):
        return f"triggered {label} (config release), not awaited"

    def deploy(self, window, owed, since, label, synced):
        failure, _ = self.fresh_failure(window, owed.target, since, label)
        if failure:
            raise RotationError(failure)
        return f"deployed {label} (config release)"


HEROKU_RELEASES = HerokuReleases()


def app_status(target, propagated_at: datetime, signals: Signals, drain: bool):
    """Cut over once a release after the write is out and, while draining, no one-off dyno booted before it."""
    label = f"Heroku {target}"
    release = signals.heroku_latest_release(target)
    status, why = release_status(label, release, propagated_at)
    if status is not Cutover.CUT_OVER or not drain:
        return status, why
    stale = [
        f"{name} up since {booted.isoformat()}"
        for name, booted in signals.heroku_one_offs(target)
        if booted <= release.created_at
    ]
    if stale:
        return (
            Cutover.PENDING,
            f"{label}: one-off dynos booted before release {release.created_at.isoformat()}: " + "; ".join(stale),
        )
    return status, why
