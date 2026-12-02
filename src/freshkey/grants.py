# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey grants [--config <file>] [--registry <file>] [--format text|json|aws|gcp|vault|kubernetes] [--json]`: what
the runner identity needs for the window's entries, collected from every plugin's `permissions`: each store on the
locations the entries read and write, each provider, each pickup target, the journal (the shared one when configured),
the kill switch and the usage source. Each grant names the entries or plugins that need it. `aws` prints one IAM policy,
`gcp` the permissions by resource and the role bindings, `vault` a policy, `kubernetes` a Role per namespace; `text`
lists everything, including what no format renders (a store whose plugin names no grants, GitHub token permissions,
Postgres privileges, the CLIs the host needs). The `vault-kv2`, `kubernetes`, `aws-secrets-manager` and
`gcp-secret-manager` stores give their grants from their settings, so it needs no login or cluster for them; an
Infisical store, or a third-party store whose spec names no `permissions`, is built as the operator's login does. It
reads nothing from any platform and never applies a grant: a person reviews the output and applies it. `freshkey doctor`
then checks it, but on the store it asks for read and write on every registry entry's locations, so it also reports what
entries outside the window would need."""

import argparse
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import installation, pickup, providers, registry, state, window
from .model import Location
from .permissions import Grant, Permissions
from .secret import RotationError

SCHEMA_VERSION = 1
FORMATS = ("text", "json", "aws", "gcp", "vault", "kubernetes")
SECRET_SUFFIX = re.compile(r"(:secret:.+)-x{6}$")
STORE_WRITE_ACTIONS = frozenset({"secretsmanager:PutSecretValue", "secretmanager.versions.add", "update"})


@dataclass
class Needs:
    grants: dict[Grant, set[str]] = field(default_factory=lambda: defaultdict(set))
    gcp_roles: dict[tuple[str, str, str], set[str]] = field(default_factory=lambda: defaultdict(set))
    clis: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    store_reads: dict[str, set[Location]] = field(default_factory=lambda: defaultdict(set))
    store_writes: dict[str, set[Location]] = field(default_factory=lambda: defaultdict(set))
    ungranted_stores: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)

    def add(self, source: str, granted: Permissions, default_store: str = "") -> None:
        for grant in granted.grants:
            self.grants[grant].add(source)
        for cli in granted.clis:
            self.clis[cli].add(source)
        for project, role in granted.gcp_project_roles:
            self.gcp_roles[("project", project, role)].add(source)
        for kind, name, role in granted.gcp_pickup_roles:
            self.gcp_roles[(kind, name, role)].add(source)
        for location in granted.reads | set(granted.rotates) | granted.writes:
            self.store_reads[location.store or default_store].add(location)
        for location in set(granted.rotates) | granted.writes:
            self.store_writes[location.store or default_store].add(location)


def window_credentials(reg) -> tuple[list, list[str]]:
    """The entries the window rotates, and why each other window-cadence entry is left out."""
    units, skipped = window.plan_units(reg)
    seen = {}
    for unit in units:
        seen.setdefault(unit.credential.id, unit.credential)
    return [seen[key] for key in sorted(seen)], [f"{o.label}: {o.status}, {o.reason}" for o in skipped]


def collect(reg) -> Needs:
    """Offline but for building a store whose spec cannot answer from its settings, and the journal, kill switch and
    usage source, which their plugins build without a network call."""
    needs = Needs()
    stores, default = installation.store_settings()
    kinds = pickup.consumers()
    for credential in window_credentials(reg)[0]:
        needs.add(credential.id, providers.permissions(credential, credential.module, reg), default)
        for target in pickup.targets(credential):
            needs.add(f"{credential.id} pickup {target['kind']}", kinds[target["kind"]].permissions(target), default)
    for name, config in sorted(stores.items()):
        permissions = installation.store_permissions(config)
        if permissions is None:
            if needs.store_reads.get(name):
                needs.ungranted_stores.add(name)
            continue
        writes = needs.store_writes.get(name, set())
        reads = needs.store_reads.get(name, set()) - writes
        if writes:
            needs.add(f"store {name}", permissions(sorted(writes, key=str)))
        if reads:
            read_only = permissions(sorted(reads, key=str))
            read_only.grants = {grant for grant in read_only.grants if grant.action not in STORE_WRITE_ACTIONS}
            needs.add(f"store {name}", read_only)
    state.env_journal()
    config = installation.settings()
    journal = (
        installation.shared_journal()
        if "shared" in config["journal"]
        else installation.journal(state.journal_target())
    )
    for source, plugin in (
        ("journal", journal),
        ("kill_switch", installation.kill_switch() if "kill_switch" in config else None),
    ):
        if hasattr(plugin, "permissions"):
            needs.add(source, plugin.permissions())
    if "usage_source" in config:
        try:
            source = installation.usage_source(None, installation.usage_source_tables())
        except (RotationError, ValueError) as error:
            needs.notes.append(f"usage_source: not built ({type(error).__name__}); its connector page lists its grants")
        else:
            if hasattr(source, "permissions"):
                needs.add("usage_source", source.permissions())
    return needs


def on(platform: str, needs: Needs) -> dict[Grant, set[str]]:
    return {grant: sources for grant, sources in needs.grants.items() if grant.platform == platform}


def aws_policy(needs: Needs) -> dict:
    """One statement per set of resources sharing the same actions. `{account}` becomes `*`, so the policy names no
    account id; it is attached in the account it is for."""
    by_resource: dict[str, set[str]] = defaultdict(set)
    sources: dict[str, set[str]] = defaultdict(set)
    for grant, needed_by in on("aws", needs).items():
        resource = SECRET_SUFFIX.sub(r"\1-??????", grant.resource.replace("{account}", "*"))
        by_resource[resource].add(grant.action)
        sources[resource] |= needed_by
    by_actions: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for resource, actions in by_resource.items():
        by_actions[tuple(sorted(actions))].append(resource)
    statements = []
    for index, (actions, resources) in enumerate(sorted(by_actions.items(), key=lambda item: sorted(item[1])), 1):
        resources.sort()
        statements.append({
            "Sid": f"Freshkey{index}",
            "Effect": "Allow",
            "Action": list(actions) if len(actions) > 1 else actions[0],
            "Resource": resources if len(resources) > 1 else resources[0],
        })
    return {"Version": "2012-10-17", "Statement": statements}


def gcp_document(needs: Needs) -> dict:
    by_resource: dict[str, set[str]] = defaultdict(set)
    for grant in on("gcp", needs):
        by_resource[grant.resource].add(grant.action)
    return {
        "permissions": {resource: sorted(actions) for resource, actions in sorted(by_resource.items())},
        "role_bindings": [
            {"kind": kind, "resource": resource, "role": role, "needed_by": sorted(sources)}
            for (kind, resource, role), sources in sorted(needs.gcp_roles.items())
        ],
    }


def vault_policy(needs: Needs) -> str:
    by_path: dict[str, set[str]] = defaultdict(set)
    for grant in on("vault", needs):
        by_path[grant.resource].add(grant.action)
    return "".join(
        f'path "{path}" {{\n  capabilities = [{", ".join(json.dumps(c) for c in sorted(caps))}]\n}}\n\n'
        for path, caps in sorted(by_path.items())
    ).rstrip("\n") + "\n"


def kubernetes_roles(needs: Needs) -> list[dict]:
    """A resource is `<namespace>/<resource>[.<group>][/<name>]`; a name scopes the rule to that object."""
    rules: dict[str, dict[tuple[str, str, tuple[str, ...]], set[str]]] = defaultdict(lambda: defaultdict(set))
    for grant in on("kubernetes", needs):
        namespace, _, rest = grant.resource.partition("/")
        kind, _, name = rest.partition("/")
        resource, _, group = kind.partition(".")
        rules[namespace][(group, resource, grant.action)].add(name)
    roles = []
    for namespace, wanted in sorted(rules.items()):
        merged: dict[tuple[str, str, tuple[str, ...]], set[str]] = defaultdict(set)
        for (group, resource, verb), names in wanted.items():
            merged[(group, resource, tuple(sorted(n for n in names if n)))].add(verb)
        role_rules = []
        for (group, resource, names), verbs in sorted(merged.items()):
            rule = {"apiGroups": [group], "resources": [resource], "verbs": sorted(verbs)}
            if names:
                rule["resourceNames"] = list(names)
            role_rules.append(rule)
        roles.append({
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": {"name": "freshkey-runner", "namespace": namespace},
            "rules": role_rules,
        })
    return roles


def document(needs: Needs, reg_ids: list[str], skipped: list[str]) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "entries": reg_ids,
        "left_out": skipped,
        "grants": [
            {"platform": g.platform, "action": g.action, "resource": g.resource, "needed_by": sorted(s)}
            for g, s in sorted(needs.grants.items())
        ],
        "gcp_role_bindings": gcp_document(needs)["role_bindings"],
        "clis": {cli: sorted(sources) for cli, sources in sorted(needs.clis.items())},
        "stores_without_grants": {
            name: {
                "read": sorted(str(loc) for loc in needs.store_reads[name]),
                "write": sorted(str(loc) for loc in needs.store_writes.get(name, set())),
            }
            for name in sorted(needs.ungranted_stores)
        },
    }


def text(needs: Needs, reg_ids: list[str], skipped: list[str]) -> str:
    lines = [f"window entries ({len(reg_ids)}): {', '.join(reg_ids) or 'none'}"]
    lines += [f"left out: {line}" for line in skipped]
    grouped: dict[tuple[str, str], tuple[set[str], set[str]]] = defaultdict(lambda: (set(), set()))
    for grant, sources in needs.grants.items():
        actions, needed_by = grouped[(grant.platform, grant.resource)]
        actions.add(grant.action)
        needed_by |= sources
    for (kind, resource, role), sources in needs.gcp_roles.items():
        actions, needed_by = grouped[("gcp", f"{kind} {resource}")]
        actions.add(role)
        needed_by |= sources
    for (platform, resource), (actions, needed_by) in sorted(grouped.items()):
        lines.append(f"{platform} {', '.join(sorted(actions))} on {resource}  (needed by {', '.join(sorted(needed_by))})")
    for name in sorted(needs.ungranted_stores):
        writes = needs.store_writes.get(name, set())
        lines.append(
            f"store {name}: its plugin names no grants; give the runner read on {len(needs.store_reads[name])} "
            f"locations and write on {len(writes)} in the store's own access rules (`--format json` lists them)"
        )
    lines += needs.notes
    for cli, sources in sorted(needs.clis.items()):
        lines.append(f"the host needs a signed-in {cli} CLI  (needed by {', '.join(sorted(sources))})")
    return "\n".join(lines) + "\n"


def render(needs: Needs, reg_ids: list[str], skipped: list[str], fmt: str) -> str:
    if fmt == "text":
        return text(needs, reg_ids, skipped)
    if fmt == "vault":
        return vault_policy(needs)
    body = {
        "json": lambda: document(needs, reg_ids, skipped),
        "aws": lambda: aws_policy(needs),
        "gcp": lambda: gcp_document(needs),
        "kubernetes": lambda: {"apiVersion": "v1", "kind": "List", "items": kubernetes_roles(needs)},
    }[fmt]()
    return json.dumps(body, indent=2) + "\n"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="freshkey grants", description=__doc__, parents=[installation.config_option()])
    parser.add_argument("--registry", type=Path, help="default: the installation's paths.registry")
    parser.add_argument("--format", choices=FORMATS)
    parser.add_argument("--json", action="store_true", help="the same as --format json")
    args = parser.parse_args(argv)
    if args.json and args.format not in (None, "json"):
        parser.error("--json is --format json; pass one format")
    args.format = "json" if args.json else args.format or "text"
    if args.config:
        installation.use_config(args.config)
    try:
        reg = registry.load(args.registry)
        needs = collect(reg)
    except RotationError as error:
        if args.json:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "error": str(error)}))
        print(f"freshkey grants: {error}", file=sys.stderr)
        return 1
    credentials, skipped = window_credentials(reg)
    print(render(needs, [c.id for c in credentials], skipped, args.format), end="")
    if skipped and args.format not in ("text", "json"):
        print(f"freshkey grants: {len(skipped)} window-cadence entries left out; `--format text` says why", file=sys.stderr)
    return 0
