# SPDX-License-Identifier: FSL-1.1-ALv2
"""Add or check the SPDX license line at the top of every Python file.

    python scripts/spdx_headers.py           # add the line where it is missing, or replace another identifier's line
    python scripts/spdx_headers.py --check   # list files without it; exit 1 if any

Without paths it covers src, tests, scripts, docs and specs next to this script's parent. The line goes first, or
right after a shebang."""

import argparse
import sys
from pathlib import Path

PREFIX = "# SPDX-License-Identifier:"
HEADER = f"{PREFIX} FSL-1.1-ALv2"
DEFAULT_DIRS = ("src", "tests", "scripts", "docs", "specs")


def python_files(roots: list[Path]) -> list[Path]:
    files = []
    for root in roots:
        if root.is_file():
            files.append(root)
        elif root.is_dir():
            files += [p for p in root.rglob("*.py") if "__pycache__" not in p.parts and ".venv" not in p.parts]
    return sorted(files)


def split_shebang(text: str) -> tuple[str, str]:
    if text.startswith("#!"):
        shebang, _, rest = text.partition("\n")
        return f"{shebang}\n", rest
    return "", text


def has_header(text: str) -> bool:
    _, body = split_shebang(text)
    return body.partition("\n")[0] == HEADER


def with_header(text: str) -> str:
    shebang, body = split_shebang(text)
    first, _, rest = body.partition("\n")
    if first.startswith(PREFIX):
        body = rest
    return f"{shebang}{HEADER}\n{body}"


def missing(roots: list[Path]) -> list[Path]:
    return [p for p in python_files(roots) if not has_header(p.read_text(encoding="utf-8"))]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="only list files without the line")
    parser.add_argument("paths", nargs="*", type=Path)
    args = parser.parse_args()
    base = Path(__file__).resolve().parent.parent
    roots = args.paths or [base / d for d in DEFAULT_DIRS]
    files = missing(roots)
    if args.check:
        for path in files:
            print(f"{path}: no '{HEADER}' line", file=sys.stderr)
        return 1 if files else 0
    for path in files:
        path.write_text(with_header(path.read_text(encoding="utf-8")), encoding="utf-8")
    print(f"wrote the SPDX line in {len(files)} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
