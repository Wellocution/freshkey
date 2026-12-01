# SPDX-License-Identifier: FSL-1.1-ALv2
"""Fixed SSM documents on the drain hosts `consumers.host_drain` names, and their uncached drain over a parameterless one.

The installation writes and deploys each host's drain document; freshkey ships none, because what counts as a job
that holds a credential is the host's own. It runs as root and prints one JSON object, `{"processes": [...]}`, each
item a job process with `pid`, `unit` (a label) and `started_at` (epoch seconds; the earliest start among the process
and the job it belongs to), never arguments or environment values.

https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_SendCommand.html
https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_GetCommandInvocation.html
"""

import json
from datetime import datetime, timezone

from .. import installation
from ..secret import RotationError



def drain_hosts() -> dict[str, dict]:
    return installation.consumer_settings("host_drain")["hosts"]


def run_document(instance, document, parameters=None):
    """Stdout of one fresh invocation of version 1 of an account-owned document; raises unless it exited 0."""
    from ..cutover import _cli_json
    from ..providers.base import retry_until

    base = ["aws", "ssm", "--region", installation.consumer_settings("host_drain")["region"], "--output", "json"]
    sent = _cli_json(
        base
        + [
            "send-command",
            "--instance-ids",
            instance,
            "--document-name",
            document,
            "--document-version",
            "1",
            *(["--parameters", json.dumps(parameters)] if parameters else []),
        ]
    )
    invocation = retry_until(
        30,
        lambda: _cli_json(
            base
            + [
                "get-command-invocation",
                "--command-id",
                sent["Command"]["CommandId"],
                "--instance-id",
                instance,
            ]
        ),
        done=lambda result: result["Status"]
        not in {"Pending", "InProgress", "Delayed"},
        retry_on=(RotationError,),
        interval_s=2,
    )
    if invocation["Status"] != "Success" or invocation["ResponseCode"] != 0:
        raise RotationError(f"{document} on {instance}: {invocation['Status']}")
    return invocation["StandardOutputContent"]


def status(target, propagated_at, signals, drain):
    """The `host-drain` cutover signal: no process on the host predates `propagated_at`."""
    from ..cutover import Cutover

    hosts = drain_hosts()
    if target not in hosts:
        raise RotationError(f"unknown drain host {target!r}")
    host = hosts[target]
    output = run_document(host["instance"], host["document"])
    processes = json.loads(output)["processes"]
    if not isinstance(processes, list):
        raise RotationError(f"{target} drain inventory is not a list")
    stale = []
    for process in processes:
        started = datetime.fromtimestamp(process["started_at"], timezone.utc)
        if started <= propagated_at:
            stale.append(
                f"pid {int(process['pid'])} {process['unit']} started {started.isoformat()}"
            )
    if stale:
        return Cutover.PENDING, f"{target} drain: " + "; ".join(stale)
    return (
        Cutover.CUT_OVER,
        f"{target} drain: {len(processes)} job processes, none started at or before the completed-write cutoff",
    )
