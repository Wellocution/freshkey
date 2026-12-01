# SPDX-License-Identifier: FSL-1.1-ALv2
"""Scrub a source tree before it is published.

    python scripts/scrub.py [--deny-list FILE] [--require-gitleaks] [ROOT]

Three checks, each failing the run on any finding:

- every Python file carries the SPDX license line (scripts/spdx_headers.py);
- gitleaks finds no secret (skipped with a notice when gitleaks is not installed, unless --require-gitleaks);
- no file path or line matches a deny-list pattern, when a deny-list is given by --deny-list or FRESHKEY_DENY_LIST.

A deny-list line is `<category><TAB><pattern>`. A pattern is a literal matched case-insensitively where no letter or
digit touches either end, or `re:<regex>`, matched case-insensitively anywhere. The category `allow` is the exception:
a match of any other category that lies wholly inside an `allow` match on the same line is not a finding, which lets
an intended attribution through. Blank lines and lines starting with `#` are ignored. scripts/deny-list.template.txt
shows the format. Findings name the file, line, column and category, never the matched text, so the report is safe
to share."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import spdx_headers

DENY_LIST_ENV = "FRESHKEY_DENY_LIST"
ALLOW = "allow"
SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache"}


def tree_files(root: Path) -> list[Path]:
    return sorted(
        p for p in root.rglob("*") if p.is_file() and not SKIP_DIRS & set(p.relative_to(root).parts[:-1])
    )


def load_deny_list(path: Path) -> dict[str, re.Pattern]:
    patterns: dict[str, list[str]] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        category, separator, pattern = line.partition("\t")
        if not separator or not pattern:
            raise SystemExit(f"{path}:{number}: expected <category><TAB><pattern>")
        if pattern.startswith("re:"):
            source = pattern[3:]
        else:
            source = rf"(?<![A-Za-z0-9]){re.escape(pattern)}(?![A-Za-z0-9])"
        patterns.setdefault(category.strip(), []).append(source)
    return {category: re.compile("|".join(sources), re.IGNORECASE) for category, sources in patterns.items()}


def denied(text: str, deny: dict[str, re.Pattern]) -> list[tuple[int, str]]:
    allow = deny.get(ALLOW)
    allowed = [match.span() for match in allow.finditer(text)] if allow else []
    return [
        (match.start(), category)
        for category, pattern in deny.items()
        if category != ALLOW
        for match in pattern.finditer(text)
        if not any(start <= match.start() and match.end() <= end for start, end in allowed)
    ]


def deny_list_findings(root: Path, deny: dict[str, re.Pattern]) -> list[str]:
    findings = []
    for path in tree_files(root):
        relative = path.relative_to(root).as_posix()
        findings += [f"{relative}: file name: deny-list {category}" for _, category in denied(relative, deny)]
        text = path.read_bytes().decode("utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            for column, category in denied(line, deny):
                findings.append(f"{relative}:{number}:{column + 1}: deny-list {category}")
    return findings


def header_findings(root: Path) -> list[str]:
    files = [p for p in tree_files(root) if p.suffix == ".py"]
    return [f"{p.relative_to(root).as_posix()}: no SPDX license line" for p in spdx_headers.missing(files)]


def gitleaks_findings(root: Path, required: bool) -> list[str]:
    gitleaks = shutil.which("gitleaks")
    if not gitleaks:
        if required:
            return ["gitleaks is not installed"]
        print("scrub: gitleaks is not installed; the secret scan was skipped", file=sys.stderr)
        return []
    with tempfile.TemporaryDirectory() as scratch:
        report = Path(scratch) / "gitleaks.json"
        command = [gitleaks, "dir", str(root), "--no-banner", "--redact", "--exit-code", "0", "--log-level", "error"]
        command += ["--report-format", "json", "--report-path", str(report)]
        config = root / ".gitleaks.toml"
        if config.is_file():
            command += ["--config", str(config)]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0 or not report.is_file():
            return [f"gitleaks failed with exit code {result.returncode}: {result.stderr.strip()[:300]}"]
        leaks = json.loads(report.read_text() or "[]")
    return [
        f"{Path(leak['File']).resolve().relative_to(root.resolve()).as_posix()}:{leak['StartLine']}: gitleaks {leak['RuleID']}"
        for leak in leaks
    ]


def scrub(root: Path, deny_list: Path | None, require_gitleaks: bool) -> list[str]:
    findings = header_findings(root)
    findings += gitleaks_findings(root, require_gitleaks)
    if deny_list:
        findings += deny_list_findings(root, load_deny_list(deny_list))
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", nargs="?", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--deny-list", type=Path, default=os.environ.get(DENY_LIST_ENV) or None)
    parser.add_argument("--require-gitleaks", action="store_true")
    args = parser.parse_args()
    if args.deny_list and not args.deny_list.is_file():
        print(f"scrub: deny-list {args.deny_list} not found", file=sys.stderr)
        return 2
    if not args.deny_list:
        print("scrub: no deny-list given; the deny-list check was skipped", file=sys.stderr)
    findings = scrub(args.root, args.deny_list, args.require_gitleaks)
    for finding in findings:
        print(finding)
    print(f"scrub: {len(findings)} findings in {args.root}", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
