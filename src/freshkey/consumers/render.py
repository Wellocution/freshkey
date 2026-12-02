# SPDX-License-Identifier: FSL-1.1-ALv2
"""Render: a Secret Sync destination the window redeploys when its sync does not (`freshkey.destinations`), and the
`render` cutover signal (`freshkey.signals`)."""

import threading
from datetime import datetime, timezone

from ..ambient import describe, progress
from ..cutover import RENDER_CLOCK_SKEW, RENDER_SYNC_DEPLOY_LEAD, Cutover, Deploy, Signals, carries_sync
from ..interfaces import SyncDestination
from ..secret import BrokenImage, RotationError

RENDER_DEPLOY_IN_PROGRESS = {
    "created",
    "queued",
    "build_in_progress",
    "update_in_progress",
    "pre_deploy_in_progress",
}
RENDER_DEPLOY_FAILED = {"build_failed", "update_failed", "pre_deploy_failed"}


def render_status(
    label: str,
    deploy: Deploy | None,
    floor: datetime,
    after: str,
    redeployed_since: datetime | None = None,
):
    if (
        deploy
        and deploy.status == "live"
        and carries_sync(deploy.created_at, deploy.trigger, floor, redeployed_since)
    ):
        return (
            Cutover.CUT_OVER,
            f"{label}: Render deploy ({deploy.trigger}) live from {deploy.created_at.isoformat()}",
        )
    shown = (
        f"{deploy.status} ({deploy.trigger}) from {deploy.created_at.isoformat()}"
        if deploy
        else "none"
    )
    return (
        Cutover.PENDING,
        f"{label}: live Render deploy {shown} is not after {after}",
    )


class RenderDeploys(SyncDestination):
    """A Render service, redeployed by its sync (`auto_redeploy`) or, when it owes one, through the API."""

    name = "render"
    title = "Render"
    config_key = "serviceId"
    write_releases = False

    def follows_writes(self, sync):
        return bool(sync.get("auto_redeploy"))

    def debt_key(self, target):
        return target

    def display_name(self, signals, target):
        return signals.render_service_name(target)

    def named_target(self, signals, name):
        return signals.render_service_id(name)

    def sync_status(self, sync, label, synced, propagated_at, first_synced, signals):
        deploy = signals.render_live_deploy(
            (sync.get("destination_config") or {})[self.config_key]
        )
        floor = first_synced or synced
        if sync.get("auto_redeploy"):
            return render_status(
                label,
                deploy,
                floor,
                f"the sync (or an API deploy within {RENDER_SYNC_DEPLOY_LEAD.seconds}s before it)",
                redeployed_since=propagated_at,
            )
        return render_status(
            label, deploy, floor, "the sync (no auto-redeploy: deploy by hand)"
        )

    def fresh_failure(self, window, target, since, label):
        failure, deploy = window._fresh_failure(
            label,
            lambda: window.ctx.signals.render_latest_deploy(target),
            since,
            RENDER_DEPLOY_IN_PROGRESS,
            "live",
        )
        if (
            failure
            and deploy
            and deploy.id
            and deploy.created_at >= since
            and deploy.status in RENDER_DEPLOY_FAILED
            and (retried := self._pull_retry(window, target, deploy.id, label))
        ):
            retry_id, status = retried
            deploy = Deploy(status, datetime.now(timezone.utc), "api", retry_id)
            failure = None if status == "live" else f"{label}: deploy {retry_id} ended {status} after a retry"
        return failure, deploy

    def _pull_retry(self, window, target, deploy_id, label):
        """One new deploy's id and final status when the failed `deploy_id` never started because Render could not pull
        its image, so no value it carried is to blame; None otherwise, when that cannot be read, or when `deploy_id`
        is itself a retry. Lanes share the outcome: a deploy is retried once per window."""
        with window._debts:
            lock = window.pull_locks.setdefault(deploy_id, threading.Lock())
        with lock:
            if deploy_id in window.pull_retries:
                return window.pull_retries[deploy_id]
            window.pull_retries[deploy_id] = None
            signals = window.ctx.signals
            try:
                pull_failed = signals.render_pull_failed(target, deploy_id)
            except Exception as error:
                progress(f"{label}: could not tell an image pull failure from the credential: {describe(error)}")
                return None
            if not pull_failed:
                return None
            progress(f"{label}: deploy {deploy_id} could not pull its image; deploying once more")
            retry_id = self.redeploy(signals, target)
            window.pull_retries[retry_id] = None
            status = window._wait(
                lambda: signals.render_deploy_status(target, retry_id),
                lambda status: status in RENDER_DEPLOY_IN_PROGRESS,
            )
            window.pull_retries[deploy_id] = retry_id, status
            return retry_id, status

    def image_broken(self, window, target, deploy, syncs, written):
        return bool(
            deploy
            and deploy.status in RENDER_DEPLOY_FAILED
            and deploy.id
            and window._image_broken(target, deploy, syncs, written)
        )

    def redeploy(self, signals, target):
        return signals.render_trigger_deploy(target)

    def start(self, window, owed, since, delivered):
        return since, delivered

    def trigger(self, signals, target, label):
        deploy_id = self.redeploy(signals, target)
        return f"triggered {label} ({deploy_id}), not awaited"

    def deploy(self, window, owed, since, label, synced):
        signals = window.ctx.signals
        sent = datetime.now(timezone.utc)
        deploy_id = self.redeploy(signals, owed.target)
        status = window._wait(
            lambda: signals.render_deploy_status(owed.target, deploy_id),
            lambda status: status in RENDER_DEPLOY_IN_PROGRESS,
        )
        if status in RENDER_DEPLOY_FAILED and (retried := self._pull_retry(window, owed.target, deploy_id, label)):
            deploy_id, status = retried
        if status in RENDER_DEPLOY_FAILED and signals.render_image_broken(owed.target, deploy_id, synced, None):
            if unhealthy := window._url_failure(self.name, self.display_name(signals, owed.target), label):
                raise RotationError(f"deploy {deploy_id} ended {status}; {unhealthy}")
            raise BrokenImage(deploy_id, status)
        if status == "canceled":
            return self._superseding(window, owed.target, deploy_id, sent, label)
        if status != "live":
            raise RotationError(f"deploy {deploy_id} ended {status}")
        return f"deployed {label} ({deploy_id})"

    def _superseding(self, window, target, deploy_id, sent, label):
        """Render cancels a running deploy when a newer one (a push to the default branch) starts; the newer deploy reads the
        environment as it is now, so its going live is the pickup."""
        signals = window.ctx.signals
        latest = window._wait(
            lambda: signals.render_latest_deploy(target),
            lambda deploy: deploy is not None and deploy.status in RENDER_DEPLOY_IN_PROGRESS,
        )
        if latest is None or latest.id == deploy_id or latest.created_at < sent - RENDER_CLOCK_SKEW:
            raise RotationError(f"deploy {deploy_id} ended canceled with no newer deploy")
        if latest.status != "live":
            raise RotationError(f"deploy {deploy_id} ended canceled; the newer deploy {latest.id} ended {latest.status}")
        return f"deployed {label} ({latest.id}, after it superseded {deploy_id})"


RENDER_DEPLOYS = RenderDeploys()


def service_status(
    target, propagated_at: datetime, signals: Signals, drain: bool
):
    deploy = signals.render_live_deploy(signals.render_service_id(target))
    return render_status(f"Render {target}", deploy, propagated_at, "propagate")
