# kubernetes (store)

Tier: emulated (library CI runs it against a kind cluster, `tests/servers.sh`). Entry point: `freshkey.stores` `kubernetes`. Extra: none. Code: `src/freshkey/stores/kubernetes.py`.

Kubernetes Secrets over the API server's core v1 API. The location `env:/a/b:KEY` is `data.KEY` of the Secret `a.b` in the environment's namespace. Kubernetes keeps no past values, so the store is unversioned: a pin holds a fingerprint, rollback goes forward only, and revoke needs a provider that revokes by handle (see [../concepts.md](../concepts.md), "Capability degradation").

## Settings

```yaml
secret_store:
  type: kubernetes
  kubeconfig: kubeconfig.yaml
  environments:
    staging: {namespace: acme-staging, context: acme-staging}
    prod: {namespace: acme-prod, context: acme-prod}
```

| Key | Required | Meaning |
| --- | --- | --- |
| `kubeconfig` | no | A kubeconfig file, relative to the config file. Without it the store uses the pod's service account. |
| `environments.<env>.namespace` | yes | The namespace. |
| `environments.<env>.context` | no | The kubeconfig context, default `current-context`. |

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| In-cluster sign-in | | `KUBERNETES_SERVICE_HOST`, `KUBERNETES_SERVICE_PORT`, the CA and token under `/var/run/secrets/kubernetes.io/serviceaccount/`. The token is re-read on every request because the kubelet refreshes it. | POD, SA |
| kubeconfig sign-in | `token`, `tokenFile`, `certificate-authority` | Paths in a kubeconfig are relative to its own directory. Sent as `Authorization: Bearer`. | KC, KCV1, AUTH |
| `GET /api/v1/namespaces/{ns}/secrets/{name}` | `data`, `metadata.uid`, `metadata.resourceVersion` | `data` values are standard base64. `metadata.uid` identifies the Secret. | SEC |
| `PUT /api/v1/namespaces/{ns}/secrets/{name}` | | The whole object goes back with the `resourceVersion` read. A stale one answers 409; the store re-reads and retries once, keeping the other writer's keys. | API, SSA |

Each path segment must be a lowercase DNS-1123 label, joined with `.` into a Secret name (a DNS subdomain, NAMES), at most 253 characters in all. A label holds no dot, so two paths never name one Secret.

## Minimum permissions

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {namespace: acme-prod, name: freshkey-secrets}
rules:
- apiGroups: [""]
  resources: ["secrets"]
  resourceNames: ["billing", "acme-api"]
  verbs: ["get", "update"]
```

Bind it to the service account or user freshkey signs in as (RBAC).

## Known limits

- Unversioned: no rollback to the old value, and a provider whose revoke needs the old value is refused before it mints.
- A Secret filled by External Secrets Operator or another controller is overwritten from its source. Rotate it at that source.
- Users with client certificates or exec plugins are not supported, only bearer tokens.
- No retry on 429.
- No topology: readers that are not listed as consumers cannot be detected.

## Sources

Read on 2026-11-12.

- SEC: https://kubernetes.io/docs/reference/kubernetes-api/config-and-storage-resources/secret-v1/
- SCON: https://kubernetes.io/docs/concepts/configuration/secret/
- API: https://kubernetes.io/docs/reference/using-api/api-concepts/
- SSA: https://kubernetes.io/docs/reference/using-api/server-side-apply/
- POD: https://kubernetes.io/docs/tasks/run-application/access-api-from-pod/
- SA: https://kubernetes.io/docs/reference/access-authn-authz/service-accounts-admin/
- KC: https://kubernetes.io/docs/concepts/configuration/organize-cluster-access-kubeconfig/
- KCV1: https://kubernetes.io/docs/reference/config-api/kubeconfig.v1/
- AUTH: https://kubernetes.io/docs/reference/access-authn-authz/authentication/
- NAMES: https://kubernetes.io/docs/concepts/overview/working-with-objects/names/
- RBAC: https://kubernetes.io/docs/reference/access-authn-authz/rbac/

Emulators: envtest (API server and etcd) is exact for this store; kind runs a full cluster. Machine-readable API: `GET /openapi/v3` on any cluster.
