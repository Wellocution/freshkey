# SPDX-License-Identifier: FSL-1.1-ALv2
"""Validation against the published JSON Schemas in this package (draft 2020-12). `freshkey check` and the test suite
run this step; the runtime loader relies on `registry.parse` alone."""

import json
from pathlib import Path

from jsonschema import Draft202012Validator

SCHEMAS = Path(__file__).resolve().parent
REGISTRY = "registry-v2"
INSTALLATION = "installation"


def as_json(document):
    """The document as JSON would carry it: YAML dates become ISO strings, which `format: date` then checks."""
    return json.loads(json.dumps(document, default=lambda value: value.isoformat()))


def problems(document, name: str) -> list[str]:
    schema = json.loads((SCHEMAS / f"{name}.schema.json").read_text())
    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    errors = sorted(validator.iter_errors(as_json(document)), key=lambda error: list(error.absolute_path))
    return [f"{error.json_path}: {error.message}" for error in errors]
