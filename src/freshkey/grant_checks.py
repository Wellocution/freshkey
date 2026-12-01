# SPDX-License-Identifier: FSL-1.1-ALv2
"""Each platform's own answer to whether this identity holds a connector's grants, for `freshkey doctor`: Vault's
`sys/capabilities-self`, IAM `SimulatePrincipalPolicy` on the caller's ARN, GCP `testIamPermissions`, a Kubernetes
`SelfSubjectAccessReview`, Postgres `has_table_privilege` and, for GitHub, which has no such check, reads of what the
token must reach. Every check is read-only. A sign-in or reach failure raises RotationError."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

import httpx

from .permissions import Grant
from .secret import RotationError

UNCHECKABLE = "reachable; permissions not checkable"


@dataclass
class Checked:
    """The grants the identity lacks, and what doctor could not check (empty when it checked everything)."""

    missing: list[Grant] = field(default_factory=list)
    note: str = ""


class Unchecked(Exception):
    """The platform would not answer the permission question itself (its own check was denied)."""


def _by_resource(grants: Iterable[Grant]) -> dict[str, list[Grant]]:
    found: dict[str, list[Grant]] = {}
    for grant in sorted(grants):
        found.setdefault(grant.resource, []).append(grant)
    return found


def vault(client: httpx.Client, grants: set[Grant]) -> Checked:
    paths = sorted({grant.resource for grant in grants})
    try:
        response = client.post("/v1/sys/capabilities-self", json={"paths": paths})
    except httpx.HTTPError as error:
        raise RotationError(f"Vault unreachable: {type(error).__name__}") from None
    if response.status_code in (401, 403):
        raise RotationError(f"Vault refused the token ({response.status_code})")
    if not response.is_success:
        raise RotationError(f"Vault sys/capabilities-self returned {response.status_code}")
    body = response.json()
    held = body.get("data") or body
    return Checked(
        [grant for grant in sorted(grants) if not {"root", grant.action} & set(held.get(grant.resource) or [])]
    )


def principal_arn(arn: str) -> str:
    """The IAM ARN SimulatePrincipalPolicy takes for an STS caller: an assumed role's session is its role."""
    assumed = re.fullmatch(r"arn:(aws[\w-]*):sts::(\d{12}):assumed-role/([^/]+)/.+", arn)
    if assumed:
        partition, account, role = assumed.groups()
        return f"arn:{partition}:iam::{account}:role/{role}"
    return arn


def aws(
    caller: Callable[[], dict],
    simulate: Callable[[str, list[str], str], dict[str, str]],
    grants: set[Grant],
) -> Checked:
    """`caller()` is STS GetCallerIdentity; `simulate(principal, actions, resource)` maps each action to its
    EvalDecision. A role with a path is not resolved from its session ARN, and simulation then reports the role
    missing; doctor says so rather than guessing."""
    identity = caller()
    principal = principal_arn(identity["Arn"])
    missing = []
    try:
        for resource, wanted in _by_resource(grants).items():
            decisions = simulate(
                principal, [grant.action for grant in wanted], resource.replace("{account}", identity["Account"])
            )
            missing += [grant for grant in wanted if decisions.get(grant.action) != "allowed"]
    except Unchecked as denied:
        return Checked([], f"{UNCHECKABLE}: {denied}")
    return Checked(missing)


def boto3_identity(clients: Callable[[str], object]) -> tuple[Callable, Callable]:
    """`caller` and `simulate` for `aws` over boto3 clients from `clients(service)`."""
    from botocore.exceptions import BotoCoreError, ClientError

    def caller() -> dict:
        try:
            return clients("sts").get_caller_identity()
        except (BotoCoreError, ClientError) as error:
            raise RotationError(f"AWS sign-in failed: {type(error).__name__}") from None

    def simulate(principal: str, actions: list[str], resource: str) -> dict[str, str]:
        try:
            found = clients("iam").simulate_principal_policy(
                PolicySourceArn=principal, ActionNames=actions, ResourceArns=[resource]
            )
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code", "")
            if code in ("AccessDenied", "AccessDeniedException"):
                raise Unchecked("iam:SimulatePrincipalPolicy is denied to this identity") from None
            raise RotationError(f"IAM SimulatePrincipalPolicy failed: {code or type(error).__name__}") from None
        return {result["EvalActionName"]: result["EvalDecision"] for result in found["EvaluationResults"]}

    return caller, simulate


def cli_identity() -> tuple[Callable, Callable]:
    """`caller` and `simulate` for `aws` through the `aws` CLI with the ambient login, as the CLI-based connectors
    sign in."""
    from .ambient import aws_json

    def caller() -> dict:
        return aws_json("sts", "get-caller-identity")

    def simulate(principal: str, actions: list[str], resource: str) -> dict[str, str]:
        try:
            found = aws_json(
                "iam",
                "simulate-principal-policy",
                "--policy-source-arn",
                principal,
                "--action-names",
                *actions,
                "--resource-arns",
                resource,
            )
        except RotationError as error:
            if "AccessDenied" in str(error):
                raise Unchecked("iam:SimulatePrincipalPolicy is denied to this identity") from None
            raise
        return {result["EvalActionName"]: result["EvalDecision"] for result in found["EvaluationResults"]}

    return caller, simulate


def gcp(held: Callable[[str, list[str]], set[str]], grants: set[Grant]) -> Checked:
    """`held(resource, permissions)` is the resource's testIamPermissions answer."""
    missing = []
    for resource, wanted in _by_resource(grants).items():
        answered = held(resource, [grant.action for grant in wanted])
        missing += [grant for grant in wanted if grant.action not in answered]
    return Checked(missing)


def kubernetes(client: httpx.Client, grants: set[Grant]) -> Checked:
    """A grant's resource is `namespace/resource[.group][/name]`, its action the verb."""
    missing = []
    for grant in sorted(grants):
        namespace, kind, *name = grant.resource.split("/", 2)
        resource, _, group = kind.partition(".")
        attributes = {"namespace": namespace, "verb": grant.action, "group": group, "resource": resource}
        if name:
            attributes["name"] = name[0]
        try:
            response = client.post(
                "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
                json={
                    "apiVersion": "authorization.k8s.io/v1",
                    "kind": "SelfSubjectAccessReview",
                    "spec": {"resourceAttributes": attributes},
                },
            )
        except httpx.HTTPError as error:
            raise RotationError(f"Kubernetes unreachable: {type(error).__name__}") from None
        if response.status_code in (401, 403):
            raise RotationError(f"Kubernetes refused the credentials ({response.status_code})")
        if not response.is_success:
            raise RotationError(f"Kubernetes SelfSubjectAccessReview returned {response.status_code}")
        if not (response.json().get("status") or {}).get("allowed"):
            missing.append(grant)
    return Checked(missing)


def github(request: Callable[[str], httpx.Response], grants: set[Grant]) -> Checked:
    """GitHub has no permission check for a token, so each grant's resource is read: `<repo path>` for the
    repository, a secrets collection by its public key, a variable itself. A refusal names the permission GitHub
    says the endpoint needs (`X-Accepted-GitHub-Permissions`). Write access cannot be shown without writing."""
    missing = []
    for grant in sorted(grants):
        path = f"repos/{grant.resource}/public-key" if grant.resource.endswith("/secrets") else f"repos/{grant.resource}"
        try:
            response = request(path)
        except httpx.HTTPError as error:
            raise RotationError(f"GitHub unreachable: {type(error).__name__}") from None
        if response.status_code == 401:
            raise RotationError("GitHub refused the token (401)")
        if not response.is_success:
            needs = response.headers.get("x-accepted-github-permissions")
            missing.append(Grant(grant.platform, needs or grant.action, grant.resource))
    return Checked(missing, "" if missing else "read access shown; write access is not checkable without writing")


def postgres(connection, grants: set[Grant]) -> Checked:
    missing = []
    for grant in sorted(grants):
        held = connection.execute(
            "SELECT has_table_privilege(current_user, %s, %s)", (grant.resource, grant.action)
        ).fetchone()[0]
        if not held:
            missing.append(grant)
    return Checked(missing)
