# Example: Kubernetes Secrets

One vendor API token kept in a Kubernetes Secret, rotated through the vendor's key API (`http_token`), with a rollout restart of the Deployment that reads it. Records: [store](../../docs/connectors/kubernetes.md), [rollout pickup](../../docs/connectors/kubernetes-rollout.md).

## Before you use this store

- A Secret that External Secrets Operator, a CSI driver or another controller fills is a copy. Writing it is undone at the next sync. Rotate the value in the store it comes from, and list the workload as a consumer there.
- The store keeps no versions: there is no rollback to the old value, and only a provider that revokes by id works (`http_token`, `aws_iam_access_key`, `postgres_ab`, `heroku_authorization`). Any other provider is refused before it mints.
- Sign-in is a bearer token: a kubeconfig user with `token` or `tokenFile`, or the pod's service account in a cluster. Kubeconfig users with an exec plugin (the default on EKS, GKE and most OIDC clusters) or a client certificate are not supported. From a laptop, make a kubeconfig for a service account bound to the Role below, or run freshkey in the cluster.

## What the files assume

The location `prod:/billing:ACME_API_TOKEN` is `data.ACME_API_TOKEN` of the Secret `billing` in the namespace `acme-prod`. The management token is `data.ACME_ADMIN_TOKEN` of the Secret `acme-admin`. Each path segment is a lowercase DNS-1123 label; `/a/b` is the Secret `a.b`. `kubeconfig: kubeconfig.yaml` is relative to `freshkey.yaml`; leave the key out to sign in with the pod's service account.

## Replace

| In | Placeholder | With |
| --- | --- | --- |
| `freshkey.yaml` | `kubeconfig` | a token-based kubeconfig, or remove the key when running in the cluster |
| `freshkey.yaml` | `namespace`, `context` | the namespace of this environment and its kubeconfig context |
| `registry.yaml` | `id`, `locations`, `vendor` | your credential |
| `registry.yaml` | the `provider` block | your vendor's key API ([../../docs/providers.md](../../docs/providers.md#http_token)) |
| `registry.yaml` | `consumers` | every workload that reads the Secret; `workload` is `deployment/<name>` or `statefulset/<name>` |
| `registry.yaml` | `risk`, `cadence`, `soak` | your choices; a soak of `1d` or more |

After the first plan and before the first `--execute`, add `legacy_id` (the vendor's id for the current key) and `legacy_fp` (from `old.value_fps`) to the end of the `provider` block. Without them the revoke refuses until you add them.

## Roles

From the two connector records, for this example's names. Bind both to the service account or user freshkey signs in as.

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {namespace: acme-prod, name: freshkey-secrets}
rules:
- apiGroups: [""]
  resources: ["secrets"]
  resourceNames: ["billing", "acme-admin"]
  verbs: ["get", "update"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {namespace: acme-prod, name: freshkey-rollout}
rules:
- apiGroups: ["apps"]
  resources: ["deployments", "statefulsets"]
  resourceNames: ["billing"]
  verbs: ["get", "patch"]
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["list"]
```

## Rotate and restart

```bash
freshkey acme-api-token --execute --json
freshkey acme-api-token --pickup --json
freshkey acme-api-token --pickup --execute --json
```

A single-credential `--execute` writes the Secret and stops; `--pickup --execute` restarts the Deployment and waits for the rollout. `freshkey window` does both in one run.

## Running in the cluster

In a CronJob, remove `kubeconfig`, set `ROTATION_JOURNAL` to a remote journal (`s3://`, `gs://` or `postgres://`) so the record survives the pod, and replace the `file` kill switch with one the pod's identity can write ([../../deploy/kubernetes/](../../deploy/kubernetes/)).
