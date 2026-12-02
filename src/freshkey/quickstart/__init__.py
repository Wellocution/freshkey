# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey init [--json]`: writes the local quickstart into the working directory, the installation of
`examples/env-files`: `freshkey.yaml`, `registry.yaml` with one token at `freshkey demo-vendor`, the two `.env` files
holding the demo vendor's fixed demo strings (mode 0600) and the kill switch file `paused`. `freshkey check --strict`
passes on it at once. It refuses, writing nothing, when any of those files exists. Offline: it reads no config and
reaches no network. Exits 0 when written and 1 when refused; `--json` prints one document (`schema_version` 1)."""

import argparse
import json
import sys
from importlib.resources import files
from pathlib import Path

from .. import demo_vendor
from ..installation import QUICKSTART_URL

SCHEMA_VERSION = 1
CREDENTIAL = "acme-api-token"
PRIVATE = 0o600
NEXT = [
    ("freshkey check --strict", "the two files, offline"),
    ("freshkey demo-vendor", "in a second terminal; leave it running"),
    (f"freshkey {CREDENTIAL}", "the read-only plan"),
]


def contents() -> dict[str, tuple[str, int | None]]:
    """Each file by its path under the folder, with its text and the mode it needs, if any."""
    shipped = files(__package__)
    return {
        "freshkey.yaml": (shipped.joinpath("freshkey.yaml").read_text(), None),
        "registry.yaml": (shipped.joinpath("registry.yaml").read_text(), None),
        "secrets/prod/billing.env": (f"ACME_API_TOKEN={demo_vendor.SEED_KEY}\n", PRIVATE),
        "secrets/prod/acme-admin.env": (f"ACME_ADMIN_TOKEN={demo_vendor.ADMIN_TOKEN}\n", PRIVATE),
        "paused": ("false\n", None),
    }


def write(folder: Path) -> list[str]:
    planned = contents()
    present = [name for name in planned if (folder / name).exists()]
    if present:
        raise FileExistsError(f"{folder} already has {', '.join(present)}; nothing written. Run init in an empty folder")
    for name, (text, mode) in planned.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        if mode is not None:
            target.chmod(mode)
    return list(planned)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="freshkey init", description=__doc__)
    parser.add_argument("--json", action="store_true", help="print one JSON document on stdout (schema_version 1)")
    args = parser.parse_args(argv)
    folder = Path.cwd()
    try:
        written = write(folder)
    except FileExistsError as error:
        if args.json:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "ok": False, "error": str(error)}))
        else:
            print(f"freshkey init: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "ok": True, "folder": str(folder), "written": written,
                          "next": [command for command, _ in NEXT], "guide": QUICKSTART_URL}))
        return 0
    print(f"freshkey init: wrote the local quickstart to {folder}:")
    print("".join(f"  {name}\n" for name in written), end="")
    print("next, from this folder:")
    print("".join(f"  {command:28} {note}\n" for command, note in NEXT), end="")
    print(f"then rotate and revoke it, step by step: {QUICKSTART_URL}")
    return 0
