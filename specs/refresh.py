# SPDX-License-Identifier: FSL-1.1-ALv2
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""The trimmed vendor API descriptions the connector tests validate every request against (`tests/conformance.py`).

uv run specs/refresh.py           rebuild every subset from the pins in SOURCES.json, each download sha256-checked
uv run specs/refresh.py --check   exit 1 when an upstream pin moved: botocore in uv.lock, a Kubernetes, Vault
                                  or Loki release, or a pinned file changed at the head of its GitHub repository
uv run specs/refresh.py --bump    move every pin to its latest upstream, record the new sha256s and rebuild

Only the operations, paths, methods, parameters and request-body fields the connectors use are kept (`KEEP`); a
connector that starts calling another operation fails its tests until it is added here and the subsets rebuilt.

Network: public, unauthenticated downloads only (raw.githubusercontent.com, dl.k8s.io, `git ls-remote` of public
repositories). Botocore's models are the files of the botocore that freshkey's uv.lock installs, read from its own
locked environment. Vault publishes its OpenAPI only from a running server, so a refresh starts the pinned
`hashicorp/vault` image as a dev server on loopback (Docker), enables AppRole, reads `sys/internal/specs/openapi` and
removes the container.
"""

import argparse
import gzip
import hashlib
import json
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
FRESHKEY = HERE.parent
SOURCES = HERE / "SOURCES.json"

KEEP_AWS = {
    "secretsmanager": [
        "GetSecretValue",
        "PutSecretValue",
        "DescribeSecret",
        "ListSecretVersionIds",
        "CreateSecret",
        "DeleteSecret",
    ],
    "s3": ["GetObject", "ListObjectsV2", "PutObject"],
    "logs": ["StartQuery", "GetQueryResults", "StopQuery"],
    "iam": [
        "ListAccessKeys",
        "GetAccessKeyLastUsed",
        "CreateAccessKey",
        "UpdateAccessKey",
        "DeleteAccessKey",
        "SimulatePrincipalPolicy",
    ],
    "ssm": ["GetParameter", "PutParameter"],
    "sts": ["GetCallerIdentity"],
}
AWS_CLI_NAMES = {"s3": "s3api"}
KEEP_VAULT = [
    ("GET", "/{secret_mount_path}/data/{path}"),
    ("POST", "/{secret_mount_path}/data/{path}"),
    ("GET", "/{secret_mount_path}/metadata/{path}"),
    ("DELETE", "/{secret_mount_path}/metadata/{path}"),
    ("POST", "/sys/capabilities-self"),
    ("POST", "/auth/{approle_mount_path}/login"),
]
KEEP_KUBERNETES = {
    "core": [
        ("GET", "/api/v1/namespaces/{namespace}/secrets/{name}"),
        ("PUT", "/api/v1/namespaces/{namespace}/secrets/{name}"),
        ("DELETE", "/api/v1/namespaces/{namespace}/secrets/{name}"),
        ("POST", "/api/v1/namespaces/{namespace}/secrets"),
        ("GET", "/api/v1/namespaces/{namespace}/pods"),
    ],
    "apps": [
        ("GET", "/apis/apps/v1/namespaces/{namespace}/deployments/{name}"),
        ("PATCH", "/apis/apps/v1/namespaces/{namespace}/deployments/{name}"),
        ("GET", "/apis/apps/v1/namespaces/{namespace}/statefulsets/{name}"),
        ("PATCH", "/apis/apps/v1/namespaces/{namespace}/statefulsets/{name}"),
    ],
    "authorization": [("POST", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews")],
}
KEEP_GITHUB = [
    ("GET", "/repos/{owner}/{repo}"),
    ("GET", "/repos/{owner}/{repo}/actions/secrets/public-key"),
    ("GET", "/repos/{owner}/{repo}/actions/secrets/{secret_name}"),
    ("PUT", "/repos/{owner}/{repo}/actions/secrets/{secret_name}"),
    ("GET", "/repos/{owner}/{repo}/environments/{environment_name}/secrets/public-key"),
    ("GET", "/repos/{owner}/{repo}/environments/{environment_name}/secrets/{secret_name}"),
    ("PUT", "/repos/{owner}/{repo}/environments/{environment_name}/secrets/{secret_name}"),
    ("GET", "/repos/{owner}/{repo}/actions/variables/{name}"),
    ("PATCH", "/repos/{owner}/{repo}/actions/variables/{name}"),
    ("GET", "/repos/{owner}/{repo}/installation"),
    ("POST", "/app/installations/{installation_id}/access_tokens"),
    ("GET", "/repos/{owner}/{repo}/actions/runs/{run_id}"),
    ("GET", "/repos/{owner}/{repo}/actions/workflows/{workflow_id}/runs"),
    ("POST", "/repos/{owner}/{repo}/actions/workflows/{workflow_id}/dispatches"),
    ("GET", "/repos/{owner}/{repo}/commits/{ref}"),
]
KEEP_GOOGLE = {
    "secretmanager": [
        "secretmanager.projects.secrets.get",
        "secretmanager.projects.secrets.create",
        "secretmanager.projects.secrets.delete",
        "secretmanager.projects.secrets.addVersion",
        "secretmanager.projects.secrets.testIamPermissions",
        "secretmanager.projects.secrets.versions.access",
        "secretmanager.projects.secrets.versions.list",
    ],
    "storage": ["storage.objects.get", "storage.objects.insert", "storage.buckets.testIamPermissions"],
}
KEEP_LOKI = [("GET", "/loki/api/v1/query", ["query"])]

UPSTREAM = {
    "kubernetes": {
        "core": "https://raw.githubusercontent.com/kubernetes/kubernetes/{version}/api/openapi-spec/v3/api__v1_openapi.json",
        "apps": "https://raw.githubusercontent.com/kubernetes/kubernetes/{version}/api/openapi-spec/v3/apis__apps__v1_openapi.json",
        "authorization": "https://raw.githubusercontent.com/kubernetes/kubernetes/{version}/api/openapi-spec/v3/apis__authorization.k8s.io__v1_openapi.json",
    },
    "github": {
        "rest": "https://raw.githubusercontent.com/github/rest-api-description/{version}/descriptions/api.github.com/api.github.com.json",
    },
    "google": {
        "secretmanager": "https://raw.githubusercontent.com/googleapis/discovery-artifact-manager/{version}/discoveries/secretmanager.v1.json",
        "storage": "https://raw.githubusercontent.com/googleapis/discovery-artifact-manager/{version}/discoveries/storage.v1.json",
    },
    "loki": {
        "http-api": "https://raw.githubusercontent.com/grafana/loki/{version}/docs/sources/reference/loki-http-api.md",
    },
}
HEADS = {
    "github": ("https://github.com/github/rest-api-description", "refs/heads/main"),
    "google": ("https://github.com/googleapis/discovery-artifact-manager", "refs/heads/master"),
}
RELEASES = {
    "vault": "https://github.com/hashicorp/vault",
    "loki": "https://github.com/grafana/loki",
}
VAULT_SPEC = "/v1/sys/internal/specs/openapi?generic_mount_paths=true"
MAX_DEPTH = 4


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as response:
        return response.read()


def pinned_bytes(name: str, file: str, entry: dict) -> bytes:
    data = download(entry["url"])
    if sha256(data) != entry["sha256"]:
        sys.exit(f"{name}/{file}: {entry['url']} no longer has the pinned sha256; run --bump to review the change")
    return data


def git_ls_remote(repository: str, pattern: str) -> list[tuple[str, str]]:
    found = subprocess.run(["git", "ls-remote", repository, pattern], check=True, capture_output=True, text=True)
    return [tuple(line.split("\t")) for line in found.stdout.splitlines()]


def latest_release(repository: str) -> str:
    tags = [ref.removeprefix("refs/tags/") for _, ref in git_ls_remote(repository, "refs/tags/v*")]
    stable = [tag for tag in tags if re.fullmatch(r"v\d+\.\d+\.\d+", tag)]
    return max(stable, key=lambda tag: tuple(int(part) for part in tag[1:].split(".")))


def locked_botocore() -> str:
    lock = (FRESHKEY / "uv.lock").read_text()
    return re.search(r'name = "botocore"\nversion = "([^"]+)"', lock).group(1)


def deref(document: dict, node):
    """An OpenAPI `$ref` followed (repeatedly) to its target."""
    while isinstance(node, dict) and "$ref" in node:
        target = document
        for part in node["$ref"].removeprefix("#/").split("/"):
            target = target[part.replace("~1", "/").replace("~0", "~")]
        node = target
    return node


def reduced(lookup, schema, depth: int = 0) -> dict:
    """A JSON Schema cut to what request validation reads: type, enum, properties (closed unless the schema allows
    more), required, items and additionalProperties, `lookup` following references, and anything deeper than
    MAX_DEPTH accepted as is."""
    schema = lookup(schema)
    if depth > MAX_DEPTH or not isinstance(schema, dict):
        return {}
    merged: dict = {}
    for part in schema.get("allOf", []):
        for key, value in reduced(lookup, part, depth).items():
            if key == "properties":
                merged.setdefault("properties", {}).update(value)
            elif key == "required":
                merged["required"] = sorted({*merged.get("required", []), *value})
            else:
                merged[key] = value
    if "oneOf" in schema or "anyOf" in schema:
        return merged
    out = dict(merged)
    if "type" in schema:
        out["type"] = schema["type"]
    if "enum" in schema:
        out["enum"] = schema["enum"]
    if schema.get("properties"):
        out["properties"] = {
            name: reduced(lookup, value, depth + 1) for name, value in sorted(schema["properties"].items())
        }
    if schema.get("required"):
        out["required"] = sorted({*out.get("required", []), *schema["required"]})
    if "items" in schema:
        out["items"] = reduced(lookup, schema["items"], depth + 1)
    extra = schema.get("additionalProperties")
    if isinstance(extra, bool):
        out["additionalProperties"] = extra
    elif isinstance(extra, dict):
        out["additionalProperties"] = reduced(lookup, extra, depth + 1) or True
    return out


def openapi_operations(document: dict, keep, base: str = "", greedy=frozenset(), get_takes_fields=False) -> list[dict]:
    lookup = lambda node: deref(document, node)  # noqa: E731
    operations = []
    for method, path in keep:
        item = document["paths"][path]
        operation = item[method.lower()]
        params = {}
        for param in [*item.get("parameters", []), *operation.get("parameters", [])]:
            param = lookup(param)
            params[(param["name"], param["in"])] = param
        query = {
            name: {"required": bool(param.get("required")), **reduced(lookup, param.get("schema", {}))}
            for (name, where), param in sorted(params.items())
            if where == "query"
        }
        body = None
        content_types = None
        if "requestBody" in operation:
            request = lookup(operation["requestBody"])
            content_types = sorted(request.get("content", {}))
            json_type = next(
                (t for t in ("application/json", "*/*", *content_types) if t in content_types and ("json" in t or t == "*/*")),
                None,
            )
            schema = request["content"].get(json_type, {}).get("schema", {})
            body = {"required": bool(request.get("required")), "schema": reduced(lookup, schema)}
        if get_takes_fields and method == "GET":
            # Vault's generator lists a path's fields once, in its write schema; a read takes them as query parameters.
            writes = item.get("post", {}).get("requestBody")
            fields = reduced(lookup, lookup(writes)["content"]["application/json"]["schema"]) if writes else {}
            for name, schema in fields.get("properties", {}).items():
                query.setdefault(name, {"required": False, **schema})
        template = base + re.sub(
            r"\{([^}]+)\}", lambda m: "{+" + m.group(1) + "}" if m.group(1) in greedy else m.group(0), path
        )
        operations.append(
            {
                "id": operation.get("operationId", f"{method} {path}"),
                "method": method,
                "path": template,
                "query": query,
                "body": body,
                "content_types": content_types,
            }
        )
    return operations


def discovery_method(document: dict, method_id: str) -> dict:
    stack = [document]
    while stack:
        node = stack.pop()
        for method in node.get("methods", {}).values():
            if method["id"] == method_id:
                return method
        stack.extend(node.get("resources", {}).values())
    raise KeyError(method_id)


def discovery_operations(document: dict, keep: list[str]) -> list[dict]:
    lookup = lambda node: document["schemas"][node["$ref"]] if isinstance(node, dict) and "$ref" in node else node  # noqa: E731
    globals_ = document.get("parameters", {})
    operations = []
    for method_id in keep:
        method = discovery_method(document, method_id)
        media = method.get("mediaUpload")
        if media:
            path = media["protocols"]["simple"]["path"]
        else:
            path = "/" + document.get("servicePath", "") + method.get("flatPath", method["path"])
        params = {**globals_, **method.get("parameters", {})}
        query = {
            name: {
                "required": bool(param.get("required")),
                "type": "string" if param.get("format") in ("int64", "uint64") else param.get("type", "string"),
                **({"enum": param["enum"]} if "enum" in param else {}),
            }
            for name, param in sorted(params.items())
            if param.get("location") == "query"
        }
        body = None
        if media:
            body = {"required": False, "media": True}
        elif "request" in method:
            body = {"required": True, "schema": reduced(lookup, method["request"])}
        operations.append(
            {
                "id": method_id,
                "method": method["httpMethod"],
                "path": path,
                "query": query,
                "body": body,
                "content_types": None,
            }
        )
    return operations


def loki_operations(document: str, keep) -> list[dict]:
    operations = []
    for method, path, required in keep:
        section = document.split(f"```bash\n{method} {path}\n```", 1)[1].split("\n## ", 1)[0]
        names = re.findall(r"^- `([a-z_]+)`:", section, flags=re.M)
        if not names:
            sys.exit(f"loki: no query parameters found under {method} {path}")
        operations.append(
            {
                "id": f"{method} {path}",
                "method": method,
                "path": path,
                "query": {name: {"required": name in required, "type": "string"} for name in names},
                "body": None,
                "content_types": None,
            }
        )
    return operations


def botocore_subsets(files: dict) -> dict:
    """Runs this file inside freshkey's locked environment, where botocore is installed, for the AWS subsets."""
    found = subprocess.run(
        ["uv", "run", "--project", str(FRESHKEY), "--frozen", "--all-extras", "python", "-I", __file__, "--emit-aws"],
        input=json.dumps(files),
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(found.stdout)


def emit_aws() -> None:
    import botocore

    files = json.loads(sys.stdin.read())
    data = Path(botocore.__file__).parent / "data"
    out = {"version": botocore.__version__, "services": {}}
    for service, entry in files.items():
        raw = (data / entry["path"]).read_bytes()
        out["services"][service] = {"sha256": sha256(raw), "subset": aws_subset(service, json.loads(gzip.decompress(raw)))}
    print(json.dumps(out))


def aws_subset(service: str, model: dict) -> dict:
    from botocore import xform_name

    shapes = model["shapes"]

    def shape(name: str, depth: int) -> dict:
        found = shapes[name]
        kind = found["type"]
        if depth > MAX_DEPTH:
            return {}
        if kind == "structure":
            return {
                "type": "object",
                "properties": {
                    member: shape(spec["shape"], depth + 1) for member, spec in sorted(found.get("members", {}).items())
                },
                **({"required": sorted(found["required"])} if found.get("required") else {}),
            }
        if kind == "list":
            return {"type": "array", "items": shape(found["member"]["shape"], depth + 1)}
        if kind == "map":
            return {"type": "object", "additionalProperties": shape(found["value"]["shape"], depth + 1) or True}
        if kind in ("integer", "long"):
            return {"type": "integer"}
        if kind in ("double", "float"):
            return {"type": "number"}
        if kind == "string" and "enum" in found:
            return {"type": "string", "enum": found["enum"]}
        return {"type": kind}

    operations = {}
    for name in KEEP_AWS[service]:
        operation = model["operations"][name]
        schema = shape(operation["input"]["shape"], 0) if "input" in operation else {"type": "object", "properties": {}}
        output = shapes[operation["output"]["shape"]] if "output" in operation else {}
        payload = output.get("payload")
        member = output["members"][payload] if payload else {}
        streams = bool(member.get("streaming") or (member and shapes[member["shape"]].get("streaming")))
        operations[name] = {
            "python": xform_name(name),
            "cli": xform_name(name, "-"),
            "cli_flags": {f"--{xform_name(member, '-')}": member for member in schema.get("properties", {})},
            "cli_outfile": streams,
            "input": schema,
        }
    return {
        "api": f"aws-{service}",
        "service": service,
        "cli_service": AWS_CLI_NAMES.get(service, service),
        "api_version": model["metadata"]["apiVersion"],
        "operations": operations,
    }


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def vault_openapi(image: str) -> bytes:
    docker = shutil.which("docker")
    if docker is None:
        sys.exit("vault: refreshing its OpenAPI needs Docker")
    port = free_port()
    name = f"freshkey-spec-vault-{port}"
    subprocess.run(
        [docker, "run", "--rm", "--detach", "--name", name, "--publish", f"127.0.0.1:{port}:8200", image,
         "server", "-dev", "-dev-root-token-id=root"],
        check=True,
        capture_output=True,
    )
    try:
        address = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60
        while True:
            try:
                download(f"{address}/v1/sys/health")
                break
            except OSError:
                if time.monotonic() > deadline:
                    sys.exit("vault: the dev server did not start")
                time.sleep(0.5)
        enable = urllib.request.Request(
            f"{address}/v1/sys/auth/approle",
            data=b'{"type": "approle"}',
            headers={"X-Vault-Token": "root"},
            method="POST",
        )
        urllib.request.urlopen(enable, timeout=30).close()
        read = urllib.request.Request(f"{address}{VAULT_SPEC}", headers={"X-Vault-Token": "root"})
        with urllib.request.urlopen(read, timeout=30) as response:
            return response.read()
    finally:
        subprocess.run([docker, "rm", "--force", name], capture_output=True)


def write(name: str, document: dict) -> None:
    (HERE / f"{name}.json").write_text(json.dumps(document, indent=1, sort_keys=True) + "\n")


def http_subset(api: str, operations: list[dict], **extra) -> dict:
    return {"api": api, **extra, "operations": operations}


def build(sources: dict) -> None:
    aws = botocore_subsets(sources["botocore"]["files"])
    if aws["version"] != sources["botocore"]["version"]:
        sys.exit(f"botocore: the locked environment has {aws['version']}, SOURCES.json pins {sources['botocore']['version']}")
    for service, found in aws["services"].items():
        if found["sha256"] != sources["botocore"]["files"][service]["sha256"]:
            sys.exit(f"botocore {service}: the installed model does not match its pinned sha256")
        write(f"aws-{service}", found["subset"])

    vault = sources["vault"]["files"]["openapi"]
    raw = vault_openapi(sources["vault"]["image"])
    if sha256(raw) != vault["sha256"]:
        sys.exit("vault: the dev server's OpenAPI does not match its pinned sha256; run --bump to review the change")
    document = json.loads(raw)
    write(
        "vault",
        http_subset(
            "vault",
            openapi_operations(document, KEEP_VAULT, "/v1", {"path", "secret_mount_path"}, get_takes_fields=True),
            version=document["info"]["version"],
        ),
    )

    kubernetes = []
    for group, keep in KEEP_KUBERNETES.items():
        document = json.loads(pinned_bytes("kubernetes", group, sources["kubernetes"]["files"][group]))
        kubernetes += openapi_operations(document, keep)
    write("kubernetes", http_subset("kubernetes", kubernetes, version=sources["kubernetes"]["version"]))

    document = json.loads(pinned_bytes("github", "rest", sources["github"]["files"]["rest"]))
    write("github", http_subset("github", openapi_operations(document, KEEP_GITHUB), version=document["info"]["version"]))

    for name, keep in KEEP_GOOGLE.items():
        document = json.loads(pinned_bytes("google", name, sources["google"]["files"][name]))
        write(
            f"gcp-{name}",
            http_subset(f"gcp-{name}", discovery_operations(document, keep), revision=document["revision"], segment="[^/:]+"),
        )

    document = pinned_bytes("loki", "http-api", sources["loki"]["files"]["http-api"]).decode()
    write("loki", http_subset("loki", loki_operations(document, KEEP_LOKI), version=sources["loki"]["version"]))


def latest_versions() -> dict[str, str]:
    return {
        "botocore": locked_botocore(),
        "kubernetes": download("https://dl.k8s.io/release/stable.txt").decode().strip(),
        "vault": latest_release(RELEASES["vault"]).removeprefix("v"),
        "loki": latest_release(RELEASES["loki"]),
        **{name: git_ls_remote(repository, ref)[0][0] for name, (repository, ref) in HEADS.items()},
    }


def moved(sources: dict, latest: dict[str, str]) -> list[str]:
    found = []
    for name, version in latest.items():
        pinned = sources[name]["version"]
        if version == pinned:
            continue
        if name in HEADS:
            changed = [
                file
                for file, template in UPSTREAM[name].items()
                if sha256(download(template.format(version=version))) != sources[name]["files"][file]["sha256"]
            ]
            if not changed:
                continue
            found.append(f"{name}: {', '.join(changed)} changed at {version} (pinned {pinned})")
        else:
            found.append(f"{name}: {version} (pinned {pinned})")
    return found


def bump(sources: dict, latest: dict[str, str]) -> dict:
    bumped = json.loads(json.dumps(sources))
    for name, templates in UPSTREAM.items():
        bumped[name] = {
            "version": latest[name],
            "files": {
                file: {"url": (url := template.format(version=latest[name])), "sha256": sha256(download(url))}
                for file, template in templates.items()
            },
        }
    bumped["botocore"]["version"] = latest["botocore"]
    aws = botocore_subsets(sources["botocore"]["files"])
    for service, found in aws["services"].items():
        bumped["botocore"]["files"][service]["sha256"] = found["sha256"]
    tag = latest["vault"]
    digest = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", f"hashicorp/vault:{tag}", "--format", "{{json .Manifest.Digest}}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip().strip('"')
    image = f"hashicorp/vault:{tag}@{digest}"
    bumped["vault"] = {
        "version": tag,
        "image": image,
        "files": {"openapi": {"url": f"docker {image} GET {VAULT_SPEC}", "sha256": sha256(vault_openapi(image))}},
    }
    return bumped


def main() -> int:
    if sys.argv[1:] == ["--emit-aws"]:
        emit_aws()
        return 0
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit 1 when an upstream pin moved")
    mode.add_argument("--bump", action="store_true", help="move every pin to its latest upstream and rebuild")
    args = parser.parse_args()
    sources = json.loads(SOURCES.read_text())
    if args.check:
        found = moved(sources, latest_versions())
        for line in found:
            print(f"moved: {line}")
        print("every pin is current" if not found else "rerun with --bump, review the subset diff and commit it")
        return 1 if found else 0
    if args.bump:
        sources = bump(sources, latest_versions())
        SOURCES.write_text(json.dumps(sources, indent=1, sort_keys=True) + "\n")
    build(sources)
    print(f"rebuilt {len(list(HERE.glob('*.json'))) - 1} subsets from {SOURCES.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
