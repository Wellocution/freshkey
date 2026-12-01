# SPDX-License-Identifier: FSL-1.1-ALv2
"""The consumer and signal kinds a registry may name, and the fields each owns; pickup kinds are the registered
`freshkey.consumers` plugins. Standard library only: `freshkey check` reads it offline."""

from dataclasses import dataclass

from . import plugins

PICKUP_MODES = ("sync-redeploy", "redeploy", "restart", "next-run", "app-release", "unknown")
SOAK_COVERED_PICKUPS = {"restart", "next-run"}
PICKUPS = "pickups"


@dataclass(frozen=True)
class ConsumerKind:
    """A consumer item's kind: its own fields, how it renders as a label, and, for a deploy platform, the signal it
    gives when its item lists no `signals` or `pickups` of its own. `whole_target`: its signal takes every field it
    has, as a mapping, rather than the first required one."""

    name: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()
    signal: bool = False
    whole_target: bool = False

    def label(self, fields: dict) -> str | None:
        return LABELS[self.name](fields) if self.name in LABELS else None

    def target(self, fields: dict):
        """What the signal checks: the platform name, or a Cloud Run mapping when it names more than the service."""
        if self.whole_target or (self.name == "cloud_run" and set(fields) - {"service"}):
            return {key: fields[key] for key in (*self.required, *self.optional) if key in fields}
        return fields[self.required[0]]

    def problems(self, fields: dict) -> list[str]:
        found = [
            f"{self.name} needs {key} as a non-empty string"
            for key in self.required
            if not isinstance(fields.get(key), str) or not fields[key].strip()
        ]
        found += [
            f"{self.name} does not take {key}"
            for key in sorted(set(fields) - set(self.required) - set(self.optional))
        ]
        for key in set(self.optional) & set(fields):
            wanted = bool if key == "scheduler" else str
            if not isinstance(fields[key], wanted):
                found.append(f"{self.name} {key} must be a {wanted.__name__}")
        if self.name == "github-workflow" and not str(fields.get("workflow", "")).endswith((".yml", ".yaml")):
            found.append("github-workflow workflow must name a .yml or .yaml file")
        return found


CONSUMER_KINDS = {
    kind.name: kind
    for kind in (
        ConsumerKind("store-scope", ("scope",)),
        ConsumerKind("render", ("service",), signal=True),
        ConsumerKind("heroku", ("app",), ("scheduler",), signal=True),
        ConsumerKind("modal", ("app",), signal=True),
        ConsumerKind("cloud_run", ("service",), ("project", "region", "secret"), signal=True),
        ConsumerKind("github-workflow", ("workflow",), signal=True),
        ConsumerKind("host-drain", ("host",), signal=True),
        ConsumerKind("kubernetes-rollout", ("workload", "namespace"), ("context",), signal=True, whole_target=True),
        ConsumerKind("plain", ()),
    )
}
SIGNAL_KINDS = tuple(name for name, kind in CONSUMER_KINDS.items() if kind.signal)
LABELS = {
    "store-scope": lambda f: f["scope"],
    "render": lambda f: f"render {f['service']}",
    "heroku": lambda f: f"heroku{'-scheduler' if f.get('scheduler') else ''} ({f['app']})",
    "modal": lambda f: f"modal {f['app']}",
    "cloud_run": lambda f: f"gcp:cloud-run/{f['service']}",
    "github-workflow": lambda f: f"github:{f['workflow']}",
    "host-drain": lambda f: f["host"],
    "kubernetes-rollout": lambda f: f"kubernetes {f['namespace']}/{f['workload']}",
}
ITEM_FIELDS = {"kind", "pickup", "name", "notes", "signals", "pickups"}



def own_fields(item: dict) -> dict:
    return {key: value for key, value in item.items() if key not in ITEM_FIELDS}


def signal_problems(signal) -> list[str]:
    if not isinstance(signal, dict) or signal.get("kind") not in SIGNAL_KINDS:
        return [f"signal {signal!r} must be a mapping whose kind is one of {list(SIGNAL_KINDS)}"]
    return CONSUMER_KINDS[signal["kind"]].problems(own_fields(signal))


def pickup_problems(target) -> list[str]:
    if (
        not isinstance(target, dict)
        or target.get("kind") not in plugins.names(plugins.CONSUMERS)
        or not isinstance(target.get("sources"), list)
        or not target["sources"]
    ):
        return [f"pickup {target!r} must name one of {sorted(plugins.names(plugins.CONSUMERS))} and a non-empty sources list"]
    return []


def item_problems(item: dict) -> list[str]:
    """The item's own fields and signals, checked by their kinds, and each pickup's shape (a registered kind and its
    sources); a pickup's own fields are checked by its consumer's `validate` when the engine reads its targets."""
    kind = CONSUMER_KINDS[item["kind"]]
    found = kind.problems(own_fields(item))
    if kind.name == "plain" and not item.get("name"):
        found.append("plain needs a name")
    for key in ("signals", PICKUPS):
        if key in item and (not isinstance(item[key], list) or not item[key]):
            found.append(f"{key} must be a non-empty list")
    for signal in item["signals"] if isinstance(item.get("signals"), list) else []:
        found += signal_problems(signal)
    for target in item[PICKUPS] if isinstance(item.get(PICKUPS), list) else []:
        found += pickup_problems(target)
    return found
