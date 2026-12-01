# GCP roles for the example installation

For [../gcp-secret-manager/](../gcp-secret-manager/): project `acme-prod`, secret `acme-ci-GCP_SA_KEY`, bucket `acme-freshkey`, service account `ci-deployer@acme-prod.iam.gserviceaccount.com`. Bind each role on the narrowest resource shown, to the runner's service account (through workload identity, never a key file) and to the operator's own login.

## Runner

| Role | On | Needed by | Source |
| --- | --- | --- | --- |
| `roles/secretmanager.secretAccessor` | the secret `acme-ci-GCP_SA_KEY` | the store: read the current and pinned versions | [gcp-secret-manager.md](../../docs/connectors/gcp-secret-manager.md) |
| `roles/secretmanager.secretVersionAdder` | the same secret | the store: add the new version | same |
| `roles/secretmanager.viewer` | the same secret | the store: read the secret and list its versions | same |
| `roles/storage.objectUser` | the bucket `acme-freshkey` | the `gs://` journal and the `gcs-object` kill switch: overwriting an object needs delete as well as create, so `roles/storage.objectCreator` is not enough | [gs-journal.md](../../docs/connectors/gs-journal.md), [gcs-object.md](../../docs/connectors/gcs-object.md) |
| `roles/iam.serviceAccountKeyAdmin` | the service account `ci-deployer@...` | the `gcp_sa_key` provider: list, create, disable and delete that account's keys | [the GCP quickstart](../../docs/quickstart/gcp-secret-manager.md#permissions) [Unverified: inferred from the `gcloud` calls] |
| `roles/monitoring.viewer` | the project `acme-prod` | the provider's usage reading | same; it is what the provider's permission rendering grants |

One custom role with exactly `secretmanager.versions.access`, `secretmanager.versions.add`, `secretmanager.versions.list` and `secretmanager.secrets.get` can replace the three Secret Manager roles.

## Operator

The same Secret Manager and provider roles, for the credentials the operator rotates by hand. On the bucket:

| Role | On | Why |
| --- | --- | --- |
| `roles/storage.objectViewer` | the bucket `acme-freshkey` | reads the runner's journal (`journal.shared`) and checks the kill switch. The operator's own commands write their journal to the local `paths.journal`. |
| `roles/storage.objectUser` | the bucket `acme-freshkey` | only for a person allowed to pause and resume the window by writing the switch object |

The example keeps the journal and the kill switch in one bucket, so a role on the bucket covers both. To let people write the switch without being able to write the journal, put them in two buckets.

## Not covered

- `gcloud` must be signed in as the operator or as the runner's federated identity, never as the service account being rotated; the provider refuses otherwise.
- After a person binds the roles, run `freshkey doctor --json` as that identity. It asks each secret and the bucket (`testIamPermissions`) and lists what is missing. It does not check what the provider may do.
