# kubernetes-rollout (consumer and deploy signal)

Tier: emulated (library CI runs it against a kind cluster, `tests/servers.sh`). Entry points: `freshkey.consumers` `kubernetes-rollout` and `freshkey.signals` `kubernetes-rollout`. Extra: none. Code: `src/freshkey/consumers/kubernetes_rollout.py`.

A Deployment or StatefulSet that reads a rotated value when its containers start. The pickup restarts it the way `kubectl rollout restart` does and waits for the rollout. The signal checks the same thing without restarting, for a workload something else restarts (such as Reloader). It has cut over once the rollout is complete and every ready pod the workload selects started after the secret changed; an older pod still terminating counts as draining.

## Settings

Installation config (optional):

```yaml
consumers:
  kubernetes:
    kubeconfig: kubeconfig.yaml
```

Without `consumers.kubernetes.kubeconfig`, freshkey signs in with the pod's service account, as the Kubernetes store does. Only bearer-token users are supported.

Registry, a consumer item with a pickup:

```yaml
consumers:
  - kind: plain
    name: acme-api
    pickup: restart
    pickups:
      - kind: kubernetes-rollout
        sources: [prod:/acme-api:API_TOKEN]
        workload: deployment/acme-api
        namespace: acme-prod
        context: acme-prod
```

| Field | Required | Meaning |
| --- | --- | --- |
| `sources` | yes | The locations whose new values the workload reads. |
| `workload` | yes | `deployment/<name>` or `statefulset/<name>`. |
| `namespace` | yes | The namespace. |
| `context` | no | The kubeconfig context. |

## API calls

| Call | Fields read | Behavior relied on | Source |
| --- | --- | --- | --- |
| `PATCH /apis/apps/v1/namespaces/{ns}/{deployments,statefulsets}/{name}`, `Content-Type: application/strategic-merge-patch+json`, setting `spec.template.metadata.annotations["kubectl.kubernetes.io/restartedAt"]` | `metadata.generation` | The same patch `kubectl rollout restart` sends. | OR, RR, API |
| `GET` the workload, polled every 5 seconds | `metadata.generation`, `status.observedGeneration`, `status.conditions`, `spec.replicas`, `status.updatedReplicas`, `status.availableReplicas`, `status.replicas` | Complete when the observed generation caught up, every replica is updated and available, and no extra old replica remains. `Progressing` with reason `ProgressDeadlineExceeded` raises. `spec.replicas` defaults to 1. | RS, DEP, DEPC |
| `GET /api/v1/namespaces/{ns}/pods?labelSelector=...` from `spec.selector.matchLabels` | `status.startTime`, `metadata.deletionTimestamp` | A pod started before the secret changed blocks cutover; one with a deletion timestamp is draining. | PODV1, API |

Before restarting, the pickup refuses a paused Deployment, a StatefulSet whose `updateStrategy.type` is not `RollingUpdate`, and a StatefulSet with a non-zero `rollingUpdate.partition`, because none of those ever completes a restart rollout (OR, DEPC, RS).

Completion checks `availableReplicas`, as Kubernetes and kubectl do; `readyReplicas` would report completion early by up to `minReadySeconds`. The three cases above fail at once instead of waiting until the window stops.

## Minimum permissions

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {namespace: acme-prod, name: freshkey-rollout}
rules:
- apiGroups: ["apps"]
  resources: ["deployments", "statefulsets"]
  resourceNames: ["acme-api"]
  verbs: ["get", "patch"]
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["list"]
```

`list` on pods cannot be scoped by name.

## Known limits

- The wait ends when the window must stop. A rollout slower than the window's budget resumes at the next window.
- No retry on 429.

## Sources

Read on 2026-11-12.

- DEP: https://kubernetes.io/docs/reference/kubernetes-api/workload-resources/deployment-v1/
- DEPC: https://kubernetes.io/docs/concepts/workloads/controllers/deployment/
- STS: https://kubernetes.io/docs/reference/kubernetes-api/workload-resources/stateful-set-v1/
- RS: https://raw.githubusercontent.com/kubernetes/kubectl/master/pkg/polymorphichelpers/rollout_status.go
- OR: https://raw.githubusercontent.com/kubernetes/kubectl/master/pkg/polymorphichelpers/objectrestarter.go
- RR: https://raw.githubusercontent.com/kubernetes/kubectl/master/pkg/cmd/rollout/rollout_restart.go
- PODV1: https://kubernetes.io/docs/reference/kubernetes-api/workload-resources/pod-v1/
- API: https://kubernetes.io/docs/reference/using-api/api-concepts/

Emulator: kind runs real controllers, so rollouts happen. envtest has no controllers and cannot test this consumer.
