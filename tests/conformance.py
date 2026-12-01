# SPDX-License-Identifier: FSL-1.1-ALv2
"""Every request a connector sends to a fake is checked against the vendor's own API description, trimmed to the
operations the connectors use in `specs/` (rebuilt by `specs/refresh.py`): the method and path template, the query
parameters (none unknown, every required one present, enums held) and the JSON body (no unknown field, required ones
present). A wrong field, method or path fails the test that sent it, even when the code under test caught the error.

What is checked where:
- httpx requests through any `httpx.MockTransport` whose host `HOSTS` names, matched on the raw (still
  percent-encoded) path so a missing quote of a path segment shows;
- boto3 calls through `conforming(fake, service)`, by botocore's input shape for the operation;
- `aws` CLI argv through the shared CLI fakes (wrapped by `api_conformance`) and `conforming_cli(fake)`, by the same
  shapes under the CLI's flag names.
"""

import json
import re
from functools import cache
from pathlib import Path
from urllib.parse import parse_qsl, unquote

import httpx
import pytest

from freshkey import testing

SPECS = Path(__file__).resolve().parents[1] / "specs"
HOSTS = {
    "api.github.com": "github",
    "secretmanager.googleapis.com": "gcp-secretmanager",
    "storage.googleapis.com": "gcp-storage",
    "vault.test": "vault",
    "cluster.test": "kubernetes",
    "k8s.test": "kubernetes",
    "logs.test": "loki",
}
AWS_CLI_SERVICES = {"s3api": "s3"}
AWS_CLI_GLOBALS = {"--region", "--output", "--profile", "--endpoint-url", "--query", "--color", "--cli-read-timeout"}
AWS_CLI_SWITCHES = {"--no-cli-pager", "--debug", "--no-paginate", "--no-verify-ssl", "--no-sign-request"}

mismatches: list[str] = []


@cache
def spec(name: str) -> dict:
    return json.loads((SPECS / f"{name}.json").read_text())


@cache
def path_pattern(template: str, segment: str) -> re.Pattern:
    parts = re.split(r"(\{\+?[^}]+\})", template)
    regex = "".join(
        "(.+?)" if part.startswith("{+") else f"({segment})" if part.startswith("{") else re.escape(part)
        for part in parts
    )
    return re.compile(f"^{regex}$")


def schema_problems(value, schema: dict, where: str) -> list[str]:
    """`value` against a trimmed schema: an object with `properties` is closed unless `additionalProperties` says not."""
    if not schema:
        return []
    kind = schema.get("type")
    if "enum" in schema and value not in schema["enum"]:
        return [f"{where}: {value!r} is not one of {schema['enum']}"]
    if kind == "object":
        if not isinstance(value, dict):
            return [f"{where}: expected an object"]
        problems = [f"{where}.{name}: required field missing" for name in schema.get("required", []) if name not in value]
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", not properties)
        for name, item in value.items():
            if name in properties:
                problems += schema_problems(item, properties[name], f"{where}.{name}")
            elif isinstance(extra, dict):
                problems += schema_problems(item, extra, f"{where}.{name}")
            elif not extra:
                problems.append(f"{where}.{name}: not a field of this request")
        return problems
    if kind == "array":
        if not isinstance(value, (list, tuple)):
            return [f"{where}: expected an array"]
        return [p for index, item in enumerate(value) for p in schema_problems(item, schema.get("items", {}), f"{where}[{index}]")]
    expected = {
        "string": (str,),
        "integer": (int,),
        "number": (int, float),
        "boolean": (bool,),
    }.get(kind)
    if expected and (not isinstance(value, expected) or (kind in ("integer", "number") and isinstance(value, bool))):
        return [f"{where}: expected {kind}, got {type(value).__name__}"]
    return []


def query_problems(params: list[tuple[str, str]], query: dict) -> list[str]:
    problems = [f"query {name}: required parameter missing" for name, p in query.items() if p.get("required") and name not in dict(params)]
    for name, value in params:
        if name not in query:
            problems.append(f"query {name}: not a parameter of this operation")
        elif "enum" in query[name] and value not in query[name]["enum"]:
            problems.append(f"query {name}: {value!r} is not one of {query[name]['enum']}")
        elif query[name].get("type") == "integer" and not re.fullmatch(r"-?\d+", value):
            problems.append(f"query {name}: {value!r} is not an integer")
    return problems


def body_problems(request: httpx.Request, operation: dict) -> list[str]:
    body = operation["body"]
    content = request.content
    if body is None:
        return ["takes no request body"] if content else []
    if not content:
        return ["request body missing"] if body["required"] else []
    if body.get("media"):
        return []
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip()
    allowed = operation["content_types"]
    if allowed and content_type not in allowed and "*/*" not in allowed:
        return [f"content type {content_type!r} is not one of {allowed}"]
    if "json" not in content_type:
        return []
    return schema_problems(json.loads(content), body["schema"], "body")


def http_problems(api: str, request: httpx.Request) -> list[str] | None:
    """None when the request conforms to one operation of `api`; else why it fits none."""
    document = spec(api)
    raw_path, _, raw_query = request.url.raw_path.decode().partition("?")
    params = parse_qsl(raw_query, keep_blank_values=True)
    segment = document.get("segment", "[^/]+")
    closest: list[str] | None = None
    for operation in document["operations"]:
        if operation["method"] != request.method or not path_pattern(operation["path"], segment).match(raw_path):
            continue
        problems = query_problems(params, operation["query"]) + body_problems(request, operation)
        if not problems:
            return None
        closest = [f"{operation['id']}: {problem}" for problem in problems]
    if closest is None:
        return [f"no {api} operation is {request.method} {unquote(raw_path)}"]
    return closest


def record(where: str, problems: list[str] | None) -> None:
    if problems:
        mismatches.append(f"{where}: {'; '.join(problems)}")


def check_http(request: httpx.Request) -> None:
    api = HOSTS.get(request.url.host)
    if api:
        record(f"{request.method} {request.url}", http_problems(api, request))


def aws_operation(service: str, name: str, by: str) -> dict | None:
    return next((op for op in spec(f"aws-{service}")["operations"].values() if op[by] == name), None)


def check_aws(service: str, method: str, params: dict) -> None:
    operation = aws_operation(service, method, "python")
    if operation is None:
        record(f"{service}.{method}", [f"no {service} operation is {method}"])
        return
    record(f"{service}.{method}", schema_problems(params, operation["input"], "params"))


def parse_cli(argv) -> tuple[str, str, dict, list[str], list[str]]:
    """`aws <service> <command> ...` as (service, operation, members, positionals, problems), values as strings."""
    args = [str(arg) for arg in argv]
    if args and args[0] == "aws":
        args = args[1:]
    cli_service, command, rest = args[0], args[1], args[2:]
    service = AWS_CLI_SERVICES.get(cli_service, cli_service)
    operation = aws_operation(service, command, "cli")
    if operation is None:
        return service, command, {}, [], [f"no {service} operation is {command}"]
    flags, schema = operation["cli_flags"], operation["input"]
    members: dict = {}
    positionals: list[str] = []
    problems: list[str] = []
    index = 0
    while index < len(rest):
        token = rest[index]
        index += 1
        if token in AWS_CLI_SWITCHES:
            continue
        if token in AWS_CLI_GLOBALS:
            index += 1
            continue
        if not token.startswith("--"):
            positionals.append(token)
            continue
        negated = token.startswith("--no-") and token not in flags and f"--{token[5:]}" in flags
        name = flags.get(f"--{token[5:]}" if negated else token)
        if name is None:
            problems.append(f"{token}: not a flag of {cli_service} {command}")
            continue
        kind = schema["properties"][name].get("type")
        if kind == "boolean":
            members[name] = not negated
        elif kind == "array":
            values = []
            while index < len(rest) and not rest[index].startswith("--"):
                values.append(rest[index])
                index += 1
            members[name] = values
        else:
            members[name] = rest[index] if index < len(rest) else None
            index += 1
    allowed_positionals = 1 if operation["cli_outfile"] else 0
    if len(positionals) != allowed_positionals:
        problems.append(f"takes {allowed_positionals} positional argument(s), got {positionals}")
    flag_of = {member: flag for flag, member in flags.items()}
    problems += [f"{flag_of.get(name, name)}: required flag missing" for name in schema.get("required", []) if name not in members]
    for name, value in members.items():
        member = schema["properties"][name]
        if "enum" in member and value not in member["enum"]:
            problems.append(f"{name}: {value!r} is not one of {member['enum']}")
        if member.get("type") == "integer" and not re.fullmatch(r"-?\d+", str(value)):
            problems.append(f"{name}: {value!r} is not an integer")
    return service, operation["python"], members, positionals, problems


def check_cli(argv) -> None:
    service, method, _, _, problems = parse_cli(argv)
    record(f"aws {' '.join(str(a) for a in list(argv)[:3])}", problems)


class Conforming:
    """A boto3-shaped fake whose every operation call is checked against the service's input shapes first."""

    def __init__(self, fake, service: str):
        object.__setattr__(self, "_fake", fake)
        object.__setattr__(self, "_service", service)

    def __getattr__(self, name):
        found = getattr(self._fake, name)
        if not callable(found) or aws_operation(self._service, name, "python") is None:
            return found

        def call(**params):
            check_aws(self._service, name, params)
            return found(**params)

        return call

    def __setattr__(self, name, value):
        setattr(self._fake, name, value)


def conforming(fake, service: str) -> Conforming:
    return Conforming(fake, service)


def conforming_cli(fake):
    """A fake of `ambient.aws` (argv without the leading `aws`) whose argv is checked first."""

    def call(*args, **kwargs):
        check_cli(args)
        return fake(*args, **kwargs)

    return call


@pytest.fixture(autouse=True)
def api_conformance(monkeypatch):
    start = len(mismatches)
    handle = httpx.MockTransport.handle_request

    def checked(self, request):
        check_http(request)
        return handle(self, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_request", checked)
    for fake in (testing.FakeS3, testing.FakeSsm):
        monkeypatch.setattr(fake, "__call__", _checked_cli(fake.__call__, lambda args, kwargs: args))
    monkeypatch.setattr(testing.FakeAws, "__call__", _checked_cli(testing.FakeAws.__call__, lambda args, kwargs: args[0]))
    yield
    found = mismatches[start:]
    if found:
        pytest.fail("requests that do not match the vendor API description:\n" + "\n".join(found), pytrace=False)


def _checked_cli(method, argv_of):
    def checked(self, *args, **kwargs):
        check_cli(argv_of(args, kwargs))
        return method(self, *args, **kwargs)

    return checked
