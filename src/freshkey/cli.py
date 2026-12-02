# SPDX-License-Identifier: FSL-1.1-ALv2
"""Rotate credentials with overlap: mint a new value beside the old one, verify it, write it to the secret store, help
each consumer pick it up, and revoke the old value only once the evidence says nothing uses it.

freshkey <credential-id> [--dry-run|--execute]       plan the rotation (read-only, the default) or run it
freshkey <credential-id> --status                    per-consumer cutover, usage, soak left and whether revoke would pass
freshkey <credential-id> --revoke [--execute]        check the revoke gates; with --execute, retire the old value
freshkey <credential-id> --pickup [--execute]        plan or run the deployment pickups of a completed rotation
freshkey <credential-id> --resolve-incomplete [--execute]
                                                     close a write that stopped part-way, from what the store serves
freshkey import <credential-id> --old-version <n> --rotated-at <iso> [--execute]
                                                     record a rotation done before freshkey, so --revoke can finish it
freshkey init                                        write the local quickstart folder here (env-files and demo-vendor)
freshkey due                                         offline reminders for credentials a person rotates
freshkey window [--execute]                          the scheduled run over every enrolled credential
freshkey window --lanes                              read-only: which units run side by side, which take turns and why
freshkey window --retire --execute                   the hourly retirement pass: revokes, clears and trims due between windows
freshkey check [--strict] [--json]                   the config and registry, offline
freshkey grants [--format F]                         what the runner needs for the window, per platform; offline
freshkey doctor [--json]                             what each configured plugin can reach and is allowed; read-only
freshkey selftest --store <name> [--yes]             the store contract, live, on a throwaway secret it deletes after
freshkey demo-vendor [--port 8765]                   a stand-in vendor key API on 127.0.0.1 for the local quickstart

--config <file> names the installation config; without it, FRESHKEY_CONFIG, else ./freshkey.yaml.
FRESHKEY_HEADLESS=1 runs freshkey as a scheduled runner: it signs in with the runner's own identity, never prompts, and
sends its events to the installation's event sink; `window` also sends a message when something needs a person.
--json prints one JSON document on stdout (schema_version 1); on `grants` it is --format json. A credential command
exits 0 when done or when there is nothing to do, 75 when a gate has not passed yet (`waiting`), 77 when a person must
approve the step named in `needs_approval` (rerun with --approve <step> only on their yes; an `interactive` step is run
by the person in a terminal), 1 on failure and 2 on bad arguments.
"""

import argparse
import contextlib
import dataclasses
import datetime
import json
import os
import sys
from enum import Enum
from pathlib import Path

from . import (
    __version__,
    check,
    demo_vendor,
    doctor,
    grants,
    due,
    extras,
    installation,
    parallel,
    quickstart,
    registry,
    retirement,
    runner,
    selftest,
    state,
    window,
)
from .ambient import foreign, print_frames, runner_mode
from .events import RotationEvent
from .interfaces import EventSink
from .model import Location
from .operator_io import TerminalOperator
from .providers.base import Context
from .secret import RevokeDeferred, RotationError

EXIT_WAITING = os.EX_TEMPFAIL
EXIT_NEEDS_APPROVAL = os.EX_NOPERM
SCHEMA_VERSION = 1
TEXT_HIDDEN = ("waiting",)


def env_time_arg(text: str) -> tuple[str, datetime.datetime]:
    try:
        env, stamp = text.split("=", 1)
        at = datetime.datetime.fromisoformat(stamp)
        if env not in window.env_order() or at.tzinfo is None:
            raise ValueError
        return env, at
    except RotationError as error:
        raise argparse.ArgumentTypeError(str(error)) from None
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected {'|'.join(window.env_order())}=ISO timestamp with timezone"
        ) from None


def print_report(report: dict) -> None:
    for key, value in report.items():
        if isinstance(value, list):
            print(f"{key}:")
            for item in value:
                print(f"  - {json.dumps(item) if isinstance(item, dict) else item}")
        elif isinstance(value, dict):
            print(f"{key}: {json.dumps(value, sort_keys=True)}")
        else:
            print(f"{key}: {value}")


def json_value(value):
    """Times as ISO, dataclasses as their fields, and everything else (a Secret, a Location) as it prints."""
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    if dataclasses.is_dataclass(value) and not isinstance(value, (type, Location)):
        return {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
    return str(value)


def print_json(document: dict, out) -> None:
    print(
        json.dumps({"schema_version": SCHEMA_VERSION, **document}, default=json_value),
        file=out,
    )


def step_of(args: argparse.Namespace) -> str:
    for flag in ("revoke", "status", "pickup", "resolve_incomplete"):
        if getattr(args, flag):
            return flag.replace("_", "-")
    return "import" if args.target == "import" else "rotate"


def credential_exit(
    report: dict, failed: bool, credential, operator: TerminalOperator
) -> tuple[int, dict]:
    """The per-credential exit code and the record JSON adds for it: a wait outranks an approval, which no rerun
    before the wait clears could use."""
    if not failed:
        return 0, {}
    if report.get("waiting"):
        return EXIT_WAITING, {}
    if operator.unanswered:
        envs = sorted({location.env for location in credential.locations})
        return EXIT_NEEDS_APPROVAL, {
            "needs_approval": {
                "credential": credential.id,
                "environment": ",".join(envs),
                **operator.unanswered[0],
            }
        }
    return 1, {}


def lifecycle_event(report: dict, failed: bool) -> RotationEvent:
    return RotationEvent(
        report["credential"],
        report["action"],
        "blocked" if failed else "done",
        report["mode"],
        report.get("gate", {}).get("reason", ""),
        fingerprints=report.get("new", {}).get("fps", {}),
    )


def run_sink(client) -> EventSink | None:
    """Where a run reports: the installation's sink, in runner mode only."""
    return installation.event_sink(client) if runner_mode() else None


def error_text(error: RotationError) -> str:
    return "; ".join([str(error), *getattr(error, "__notes__", [])])


def report_to_sink(client, send) -> str | None:
    """Delivers to the run's sink before the result prints, so a sink failure joins that one result."""
    if not (sink := run_sink(client)):
        return None
    try:
        send(sink)
    except RotationError as error:
        print(f"freshkey: event sink: {error}", file=sys.stderr)
        return str(error)
    return None


def unexpected(error: Exception, out) -> int:
    """Any failure but a RotationError: frames and types on stderr, never its message; one document when `out` is set.
    A missing optional extra is one line naming the extra to install, with no frames."""
    if isinstance(error, ModuleNotFoundError) and (extra := extras.for_module(error.name or "")):
        message = f"module {error.name} is not installed: {extras.install_hint(extra)}"
    else:
        print_frames(error)
        message = f"unexpected {type(error).__name__}; the traceback is on stderr"
    if out is None:
        print(f"freshkey: {message}", file=sys.stderr)
    else:
        print_json({"error": message}, out)
    return 1


SUBCOMMANDS = {
    "init": quickstart.main,
    "check": check.main,
    "doctor": doctor.main,
    "grants": grants.main,
    "selftest": selftest.main,
    "demo-vendor": demo_vendor.main,
}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] and argv[0] in SUBCOMMANDS:
        try:
            return SUBCOMMANDS[argv[0]](argv[1:])
        except Exception as error:
            return unexpected(error, sys.stdout if "--json" in argv else None)
    # Read first: parsing `--env-rotated-at` needs the installation.
    config, _ = installation.config_option().parse_known_args(argv)
    if config.config:
        installation.use_config(config.config)
    parser = argparse.ArgumentParser(
        prog="freshkey",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[installation.config_option()],
    )
    parser.add_argument("--version", action="version", version=f"freshkey {__version__}")
    parser.add_argument(
        "target",
        help="registry credential id, `import`, `window`, `due`, `init`, `check`, `grants`, `doctor`, `selftest` or "
        "`demo-vendor`",
    )
    parser.add_argument("credential", nargs="?", help="credential id after `import`")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="read-only plan (default)")
    mode.add_argument(
        "--execute", action="store_true", help="perform the rotation or revoke"
    )
    parser.add_argument(
        "--revoke",
        action="store_true",
        help="revoke the prior credential if the usage and cutover gates pass",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="read-only: per-consumer cutover, usage reading, soak remaining, and whether revoke would be allowed",
    )
    parser.add_argument(
        "--pickup",
        action="store_true",
        help="plan or execute deployment pickups for a completed pending rotation",
    )
    parser.add_argument(
        "--resolve-incomplete",
        action="store_true",
        help="record an interrupted write as completed or abandoned, from what the store serves now",
    )
    parser.add_argument(
        "--old-version",
        type=int,
        help="import: the store version that held the old value",
    )
    parser.add_argument(
        "--rotated-at",
        type=datetime.datetime.fromisoformat,
        help="import: when the new value was written (ISO, with timezone)",
    )
    parser.add_argument(
        "--env-rotated-at",
        type=env_time_arg,
        action="append",
        default=[],
        help="import: override --rotated-at for one environment (ENV=ISO, repeatable)",
    )
    parser.add_argument(
        "--old-authorization-id", help="import: the old Heroku authorization id"
    )
    parser.add_argument(
        "--supersede-import",
        help="import: replace only the pending completed import with this journal id",
    )
    parser.add_argument(
        "--lanes",
        action="store_true",
        help="window: read-only report of which units run side by side, which take turns, why, and what to change",
    )
    parser.add_argument(
        "--retire",
        action="store_true",
        help="window: the retirement pass between windows (needs --execute; skips when a window or pass holds the lock)",
    )
    parser.add_argument("--registry", type=Path, help="default: the installation's paths.registry")
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the report as one JSON document on stdout (schema_version 1)",
    )
    parser.add_argument(
        "--approve",
        action="append",
        default=[],
        metavar="STEP",
        help="a person's yes to the exact step a needs_approval record named (repeatable); never an agent's own",
    )
    args = parser.parse_args(argv)
    if sum([args.revoke, args.resolve_incomplete, args.status, args.pickup]) > 1:
        parser.error("--revoke, --resolve-incomplete, --status and --pickup are separate runs")
    if args.pickup and (args.target in {"import", "window", "due"} or args.credential):
        parser.error("--pickup requires one credential id")
    if args.status and args.execute:
        parser.error("--status is read-only")
    if args.target == "due" and any(
        value
        for name, value in vars(args).items()
        if name not in {"target", "registry", "config", "dry_run", "json"}
    ):
        parser.error("due is offline and takes only --registry, --config, --json or --dry-run")
    if args.target == "window" and (
        args.revoke
        or args.resolve_incomplete
        or args.status
        or args.credential
        or args.approve
    ):
        parser.error("window takes only --execute, --lanes, --retire, --json, --registry and --config")
    if args.lanes and (args.target != "window" or args.execute or args.retire):
        parser.error("--lanes is a read-only report of `window`")
    if args.retire and (args.target != "window" or not args.execute):
        parser.error("--retire is `window --retire --execute`; `window --json` shows what awaits retirement read-only")
    if args.target == "import" and (
        not args.credential or args.old_version is None or args.rotated_at is None
    ):
        parser.error(
            "import needs <credential-id> --old-version <n> --rotated-at <iso>"
        )

    if args.target == "import" and (args.revoke or args.resolve_incomplete or args.status):
        parser.error("import takes no --revoke, --resolve-incomplete or --status")
    if args.supersede_import is not None and args.target != "import":
        parser.error("--supersede-import is only for import")
    if args.env_rotated_at and args.target != "import":
        parser.error("--env-rotated-at is only for import")
    if len(dict(args.env_rotated_at)) != len(args.env_rotated_at):
        parser.error("--env-rotated-at repeats an environment")

    out = sys.stdout
    with contextlib.redirect_stdout(sys.stderr) if args.json else contextlib.nullcontext():
        return run(args, out)


def nothing_pending(credential, args: argparse.Namespace, out) -> int:
    """`--status` or `--revoke` with no rotation awaiting revoke: nothing to do, so exit 0."""
    report = {
        "credential": credential.id,
        "action": step_of(args),
        "mode": "execute" if args.execute else "dry-run",
        "pending": None,
        "note": f"nothing awaits revoke in {state.state_path()} or {state.journal_target()}",
    }
    if args.json:
        print_json(report, out)
    else:
        print_report(report)
    return 0


def run_window(args: argparse.Namespace, out, client, ctx, reg) -> int:
    result = window.run(ctx, reg, execute=args.execute)
    posted = []

    def send_window(sink):
        posted.append(
            window.report(sink, result, footer=installation.settings()["window"].get("alert_footer"))
        )
        for event in window.window_events(result):
            sink.event(event)

    sink_error = report_to_sink(client, send_window)
    if args.json:
        print_json({**result, "sink_error": sink_error} if sink_error else result, out)
    else:
        print(window.summary(result))
    failed = any(
        o.status == "error" or (o.status == "stopped" and not o.stop)
        for o in result["outcomes"]
    ) or any(
        line.startswith("FAILED") and not window.cut_by_deadline(line)
        for line in result["deploys"]
    )
    # A stop at the deadline is the next window's recovery, not a failure.
    stopped = result["stopped"] and not result.get("at_deadline")
    # A stuck state an earlier run already posted fails no later run: a failure notice would repeat it.
    reported = bool(posted) and window.all_reported(posted[0], result)
    return 1 if sink_error or ((stopped or failed) and not reported) else 0


def run(args: argparse.Namespace, out) -> int:
    """With --json only the one document reaches `out`; progress lines a run prints go to stderr."""
    try:
        if args.status:
            state.load_runner_history()
        reg = registry.load(args.registry)
        if args.target == "due":
            if args.json:
                print_json(due.entries(reg), out)
            else:
                print("\n".join(due.report(reg)))
            return 0
        if args.lanes:
            report = parallel.build(reg)
            if args.json:
                print_json(parallel.as_json(report), out)
            else:
                print(parallel.text(report))
            return 0
        if args.retire:
            code, result = retirement.run(reg)
            if args.json:
                print_json(result or {"mode": "execute", "outcomes": [], "stopped": None}, out)
            return code
        client = installation.secret_store()
        ctx = Context(store=client, registry=reg)
        if args.target == "window" and args.execute:
            with retirement.window_lock(retirement.WINDOW_LOCK_WAIT):
                return run_window(args, out, client, ctx, reg)
        if args.target == "window":
            return run_window(args, out, client, ctx, reg)
        credential = registry.credential(
            reg, args.credential if args.target == "import" else args.target
        )
        if (args.status or args.revoke) and state.pending_propagation(credential.id) is None:
            return nothing_pending(credential, args, out)
        operator = TerminalOperator(
            ctx, step_of(args), credential.id, frozenset(args.approve)
        )
        ctx.operator = operator
        try:
            if args.target == "import":
                report = runner.import_rotation(
                    credential,
                    ctx,
                    args.old_version,
                    args.rotated_at,
                    args.old_authorization_id,
                    dict(args.env_rotated_at),
                    args.supersede_import,
                    execute=args.execute,
                )
            elif args.status:
                report = runner.status(credential, ctx)
            else:
                if args.revoke:
                    action = runner.revoke
                elif args.pickup:
                    action = runner.perform_pickups
                elif args.resolve_incomplete:
                    action = runner.resolve_incomplete
                else:
                    action = runner.rotate
                report = action(credential, ctx, execute=args.execute)
        except RotationError as error:
            if foreign(error):
                print_frames(error)
            print(f"freshkey: {error_text(error)}", file=sys.stderr)
            report = {"credential": credential.id, "error": error_text(error)}
            if isinstance(error, RevokeDeferred) and not getattr(error, "__notes__", []):
                report["waiting"] = {"condition": "soak", "earliest": None}
            code, record = credential_exit(report, True, credential, operator)
            outcome = {EXIT_WAITING: "waiting", EXIT_NEEDS_APPROVAL: "blocked"}.get(code, "error")
            event = RotationEvent(
                credential.id, step_of(args), outcome, "execute" if args.execute else "dry-run", error_text(error)
            )
            if sink_error := report_to_sink(client, lambda sink: sink.event(event)):
                record = {**record, "sink_error": sink_error}
            if args.json:
                print_json({**report, **record}, out)
            return code
        if args.status:
            failed = not report["revoke_allowed"]
        else:
            failed = report.get("gate", {}).get("allowed") is False or any(
                str(line).startswith("BLOCKED") for line in report.get("preflight", [])
            )
        code, record = credential_exit(report, failed, credential, operator)
        sink_error = None if args.status else report_to_sink(client, lambda sink: sink.event(lifecycle_event(report, failed)))
        if sink_error:
            record = {**record, "sink_error": sink_error}
            code = code or 1
        if args.json:
            print_json({**report, **record}, out)
        else:
            print_report({k: v for k, v in report.items() if k not in TEXT_HIDDEN})
        if args.status:
            return code
        if not args.json:
            print(
                f"state: {state.state_path()} (executed steps also in {state.journal_target()})"
            )
        return code
    except RotationError as error:
        if foreign(error):
            print_frames(error)
        print(f"freshkey: {error_text(error)}", file=sys.stderr)
        if args.json:
            print_json({"error": error_text(error)}, out)
        return 1
    except Exception as error:
        return unexpected(error, out if args.json else None)


if __name__ == "__main__":
    sys.exit(main())
