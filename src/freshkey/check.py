# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey check [--registry <file>] [--config <file>] [--strict] [--json]`: the installation config and the registry
offline, with no login. The config against its JSON Schema; the registry against the loader's field checks and its JSON
Schema, then the core's semantic checks and each plugin's own (`registry_checks`), and every built-in plugin the two
files name has its optional extra installed.
`--strict` also fails an entry that rotates with neither a runbook that resolves, from `paths.runbooks` or else the
registry's folder, nor a provider that can do it. Exits 0 when clean and 1 on any problem; `--json` prints one document
(`schema_version` 1) with `ok`, `problems` or `warnings`."""

import argparse
import json
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from . import extras, installation, plugins, registry, registry_checks, schema
from .registry import Registry
from .secret import RegistryInvalid, RotationError


def config_problems() -> list[str]:
    name = installation.config_path().name
    config = installation.settings()
    problems = schema.problems(config, schema.INSTALLATION)
    if not problems and installation.prod_environment() not in config["environments"]:
        problems.append(f"prod_environment {installation.prod_environment()!r} must be one of environments")
    if not problems:
        problems += plugin_problems(config)
    return [f"{name} {problem}" for problem in problems]


def plugin_problems(config: dict) -> list[str]:
    """Each plugin the config names must be registered with its extra installed, from metadata alone, a store with
    topology must have the reach map settings, and the timezone must be an IANA one: a live window reads them only
    when it reaches them, some after a rotation wrote."""
    named = [(plugins.STORES, store["type"]) for store in installation.store_settings()[0].values()]
    named += [
        (group, config[key]["type"])
        for group, key in ((plugins.SINKS, "event_sink"), (plugins.KILL_SWITCHES, "kill_switch"), (plugins.USAGE_SOURCES, "usage_source"))
        if key in config
    ]
    scheme, separator, _ = config["journal"].get("shared", "").partition("://")
    named.append((plugins.JOURNALS, scheme if separator else "file"))
    problems = [
        f"no {group} plugin named {kind!r}; installed: {', '.join(plugins.names(group)) or 'none'}"
        for group, kind in named
        if kind not in plugins.registered(group)
    ]
    problems += extra_problems(named) + ([] if problems else topology_problems(config))
    try:
        ZoneInfo(config["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        problems.append(f"timezone {config['timezone']!r} is not an IANA time zone")
    return problems


def extra_problems(named: list[tuple[str, str]]) -> list[str]:
    """Each built-in plugin in use whose optional extra is not installed, so a run does not fail on the import."""
    found = {(group, kind): extra for group, kind in named if (extra := extras.missing(group, kind))}
    return [f"{group} {kind!r} needs {extras.install_hint(extra)}" for (group, kind), extra in sorted(found.items())]


def registry_extra_problems(reg: Registry) -> list[str]:
    named = [
        (plugins.PROVIDERS, module)
        for credential in reg.credentials
        if (module := credential.provider.get("module") or registry.module_for_vendor(credential.vendor))
    ]
    named += [
        (plugins.CONSUMERS, pickup["kind"])
        for credential in reg.credentials
        for consumer in credential.consumers
        for pickup in consumer.pickups or []
        if isinstance(pickup, dict) and pickup.get("kind")
    ]
    return extra_problems(named)


def topology_problems(config: dict) -> list[str]:
    """A store with topology (Infisical) checks cutover against the recorded reach map, so it needs its settings."""
    if not installation.topology_stores():
        return []
    absent = [f"paths.{name}" for name in ("reach_map", "step_targets") if name not in config["paths"]]
    absent += [] if config.get("reach_map_rerender") else ["reach_map_rerender"]
    if not absent:
        return []
    return [f"store {', '.join(installation.topology_stores())} has topology and needs {', '.join(absent)}"]


def registry_problems(document) -> tuple[Registry | None, list[str]]:
    """The parsed registry with its core, plugin and JSON Schema problems, or None and the refusals that kept it from
    loading."""
    try:
        upgraded = registry.version_2(document)
        refused = registry.document_problems(upgraded)
        if refused:
            return None, refused
        reg = registry.parse(upgraded)
    except RegistryInvalid as error:
        return None, error.problems
    return reg, registry_checks.problems(reg) + schema.problems(upgraded, schema.REGISTRY)


def warnings(reg: Registry, runbooks: Path) -> list[str]:
    return registry_checks.runbook_warnings(reg, runbooks) + [
        f"store {name} has no topology: readers not listed as consumers cannot be detected"
        for name in installation.stores_without_topology()
    ]


def runbook_root(registry_path: Path) -> Path:
    return installation.path("runbooks") if "runbooks" in installation.settings()["paths"] else registry_path.parent


def result(path: Path | None, strict: bool) -> tuple[str, dict]:
    """The document, and the file whose problems it holds: the installation config's, else the registry's."""
    try:
        problems = config_problems()
    except RotationError as error:
        problems = [str(error)]
    if problems:
        return installation.config_path().name, {"ok": False, "problems": problems}
    path = path or registry.default_registry()
    return path.name, registry_result(path, strict)


def registry_result(path: Path, strict: bool) -> dict:
    reg, problems = registry_problems(yaml.safe_load(path.read_text()))
    if reg is not None:
        problems += registry_extra_problems(reg)
    if reg is not None and strict:
        problems += registry_checks.strict_problems(reg, runbook_root(path))
    if problems:
        return {"ok": False, "problems": problems}
    return {"ok": True, "warnings": warnings(reg, runbook_root(path)), "credentials": len(reg.credentials)}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="freshkey check", description=__doc__, parents=[installation.config_option()])
    parser.add_argument("--registry", type=Path, help="default: the installation's paths.registry")
    parser.add_argument("--strict", action="store_true", help="also fail a rotating entry nothing can rotate")
    parser.add_argument("--json", action="store_true", help="print one JSON document on stdout (schema_version 1)")
    args = parser.parse_args(argv)
    if args.config:
        installation.use_config(args.config)
    try:
        checked, found = result(args.registry, args.strict)
    except RotationError as error:
        checked, found = "registry", {"ok": False, "problems": [str(error)]}
    if args.json:
        print(json.dumps({"schema_version": 1, **found}))
    elif found["ok"]:
        for warning in found["warnings"]:
            print(f"warning: {warning}")
        print(f"registry OK: {found['credentials']} credentials")
    else:
        print(f"{checked} check FAILED ({len(found['problems'])} problem(s)):")
        for problem in found["problems"]:
            print(f"  - {problem}")
    return 0 if found["ok"] else 1
