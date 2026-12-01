# Kubernetes CronJob

[`cronjob.yaml`](cronjob.yaml) runs the window twice a day from the [container image](../container/), with the installation mounted from a ConfigMap and the local state on a small volume.

## Setup

```bash
kubectl create namespace freshkey
kubectl -n freshkey create configmap freshkey-config --from-file=rotation/freshkey.yaml --from-file=rotation/registry.yaml
kubectl apply -f cronjob.yaml
```

Add one `--from-file` for each file `freshkey.yaml`'s `paths` name. List files one by one rather than the folder, so an operator's kubeconfig (`kubeconfig: kubeconfig.yaml` in the Kubernetes example) never reaches the cluster; leave `kubeconfig` out of the runner's `freshkey.yaml`, and it signs in with the pod's service account. None of these files holds a secret value. Replace the image placeholder with the image you built, pinned by digest, the role ARN with your runner role, and `ROTATION_JOURNAL` with your `journal.shared`.

`concurrencyPolicy: Forbid` keeps two windows from overlapping, `activeDeadlineSeconds` (65 minutes) sits a few minutes above `window.budget_minutes`, and `backoffLimit: 0` leaves a failed window to the kill switch instead of retrying it.

## Minimum identity

The pod's workload identity: on EKS the `eks.amazonaws.com/role-arn` annotation (IRSA) or an EKS Pod Identity association; on GKE, Workload Identity on the service account. No key is mounted. On the `infisical` store, a GKE pod signs in with `INFISICAL_ROTATOR_LOGIN_METHOD=gcp-id-token`: give the machine identity GCP ID token auth trusting the Google service account the Kubernetes one is bound to ([connectors/infisical.md](../../docs/connectors/infisical.md)). The manifest sets neither variable; add both to its `env`. Infisical documents this method for GKE; freshkey has run it on Compute Engine, not yet on GKE. The cloud role needs:

- read and write on the kill switch and on the one journal object;
- read and write on the secret store locations of the enrolled credentials;
- each enrolled provider's mint, list and revoke permissions.

The service account mounts no Kubernetes API token. If you use the `kubernetes` store or the `kubernetes-rollout` pickup, set `automountServiceAccountToken: true` and bind a Role limited to the Secrets and Deployments those entries name.

## Kill switch and journal

Both come from `freshkey.yaml`; see [the overview](../README.md#the-kill-switch). Use a switch the workload identity can write (`aws-ssm-parameter`, `s3-object` or `gcs-object`), so a stopped window can pause the next one.
