# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey selftest --store <name> [--env <env>] [--yes] [--config <file>] [--json]`: the store contract
(`store_checks`) run live against throwaway secrets it creates under a `freshkey-selftest-<random>` name in one
environment of the named store, deleted at the end whether the checks pass or fail. It touches no other secret. It
writes, so it runs only on `--yes`; without it a terminal asks, and a run with no terminal exits 77 with the
`needs_approval` record. Exits 0 when every check passes (or does not apply), 1 when one fails or cleanup could not
delete what it made, 2 on a usage error: an unknown store or environment, or a store whose plugin cannot make
throwaway secrets (such as `env-files`), which selftest does not support; `--json` prints one document
(`schema_version` 1)."""

import argparse
import json
import os
import secrets
import sys

from . import installation, store_checks
from .model import Location
from .secret import RotationError, Secret

SCHEMA_VERSION = 1
EXIT_NEEDS_APPROVAL = os.EX_NOPERM
PREFIX = "freshkey-selftest-"
UNCONFIGURED_ENV = "freshkey-selftest-unconfigured"


def throwaway_locations(env: str) -> tuple[Location, Location, Location]:
    name = PREFIX + secrets.token_hex(4)
    return Location(env, f"/{name}", "A"), Location(env, f"/{name}", "B"), Location(env, f"/{name}-other", "C")


def run_checks(subject: store_checks.Subject, seeded: list[dict[Location, Secret]]) -> list[dict]:
    """Each check starts from the seeded values, as each contract test starts from a fresh store."""
    results = []
    for check in store_checks.CHECKS:
        try:
            for group in seeded:
                store_checks.written(subject.store, group)
            check(subject)
        except store_checks.Skipped as skipped:
            results.append({"check": check.__name__, "status": "skipped", "detail": str(skipped)})
        except (store_checks.ContractFailure, RotationError) as failed:
            results.append({"check": check.__name__, "status": "failed", "detail": str(failed)})
        else:
            results.append({"check": check.__name__, "status": "passed", "detail": ""})
    return results


def selftest(store, config: dict, env: str, a: Location, b: Location, other: Location) -> list[dict]:
    """The checks, with the throwaway secrets made first and deleted last; creation and cleanup are checks too."""
    outsider = installation.built_store(config)
    groups = [{a: "selftest-a", b: "selftest-b"}, {other: "selftest-c"}]
    made: list[list[Location]] = []
    results = []
    try:
        for group in groups:
            store.create_throwaway(group)
            made.append(list(group))
        results.append({"check": "create_throwaway", "status": "passed", "detail": ""})
        subject = store_checks.Subject(
            store=store,
            pair=(a, b),
            other=other,
            outside_write=lambda location, value: store_checks.written(outsider, {location: Secret(value)}),
            unsupported_layout=[{Location(UNCONFIGURED_ENV, a.path, a.key): Secret("x")}],
            refuses_concurrent_change=False,
        )
        results += run_checks(subject, [{loc: Secret(value) for loc, value in group.items()} for group in groups])
    except RotationError as error:
        results.append({"check": "create_throwaway", "status": "failed", "detail": str(error)})
    finally:
        left = []
        for group in made:
            try:
                store.delete_throwaway(group)
            except Exception as error:
                left.append(f"{group[0].path}: {error if isinstance(error, RotationError) else type(error).__name__}")
        if made:
            results.append(
                {"check": "delete_throwaway", "status": "failed" if left else "passed", "detail": "; ".join(left)}
            )
    return results


def approved(args, question: str) -> bool | None:
    if args.yes:
        return True
    if sys.stdin.isatty():
        return input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}
    return None


def refused(args, error: str, code: int) -> int:
    if args.json:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "ok": False, "error": error}))
    else:
        print(f"freshkey selftest: {error}", file=sys.stderr)
    return code


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="freshkey selftest", description=__doc__, parents=[installation.config_option()])
    parser.add_argument("--store", required=True, help="the configured store to test (its type for a lone secret_store)")
    parser.add_argument("--env", help="the environment to make the throwaway secrets in (default: the store's only one)")
    parser.add_argument("--yes", action="store_true", help="a person's yes to creating and deleting the throwaway secrets")
    parser.add_argument("--json", action="store_true", help="print one JSON document on stdout (schema_version 1)")
    args = parser.parse_args(argv)
    if args.config:
        installation.use_config(args.config)
    try:
        stores, _ = installation.store_settings()
        if args.store not in stores:
            raise RotationError(f"no store named {args.store!r}; configured: {', '.join(sorted(stores))}")
        config = stores[args.store]
        environments = sorted(config.get("environments") or {})
        env = args.env or (environments[0] if len(environments) == 1 else None)
        if env not in environments:
            raise RotationError(f"--env must name one of the store's environments: {', '.join(environments)}")
    except RotationError as error:
        return refused(args, str(error), 2)
    a, b, other = throwaway_locations(env)
    question = (
        f"create throwaway secrets {a.path.lstrip('/')} and {other.path.lstrip('/')} in store {args.store} "
        f"environment {env}, write them and delete them"
    )
    answer = approved(args, question)
    if answer is None:
        record = {"store": args.store, "environment": env, "step": "selftest", "action": f"{question}; rerun with --yes"}
        if args.json:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "ok": False, "needs_approval": record}))
        else:
            print(f"freshkey selftest: needs a person's yes: {record['action']}", file=sys.stderr)
        return EXIT_NEEDS_APPROVAL
    if not answer:
        return refused(args, "not approved; nothing created", 1)
    try:
        store = installation.built_store(config)
        if not hasattr(store, "create_throwaway"):
            return refused(
                args,
                f"not supported for store {args.store} (type {config['type']}): its plugin cannot make "
                "throwaway secrets; nothing created. `freshkey doctor` checks it read-only",
                2,
            )
        results = selftest(store, config, env, a, b, other)
    except RotationError as error:
        results = [{"check": "sign_in", "status": "failed", "detail": str(error)}]
    ok = all(result["status"] != "failed" for result in results)
    if args.json:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "ok": ok, "store": args.store, "environment": env,
                          "secret": a.path.lstrip("/"), "checks": results}))
    else:
        for result in results:
            print(f"{result['status'].upper():8} {result['check']}{': ' + result['detail'] if result['detail'] else ''}")
        print(f"selftest {'passed' if ok else 'FAILED'}: store {args.store} environment {env}")
    return 0 if ok else 1
