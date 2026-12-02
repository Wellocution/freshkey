# Example installations

One complete, minimal installation per store. Each folder holds a `freshkey.yaml`, a `registry.yaml` with one credential, and a README that says what to replace. The env-files installation is the one `freshkey init` writes, so its folder holds only the README. Copy a folder into your own repository and edit it; do not assemble an installation from fragments of the docs.

| Folder | Store | Credential in the example | Journal and kill switch |
| --- | --- | --- | --- |
| [env-files](env-files/) | plain `.env` files | an API token at `freshkey demo-vendor` (`http_token`); runs end to end with no account | local file, `file` switch |
| [vault-kv2](vault-kv2/) | HashiCorp Vault KV version 2 | a vendor API token (`http_token`) | local file, `file` switch |
| [aws-secrets-manager](aws-secrets-manager/) | AWS Secrets Manager | an IAM user's access key (`aws_iam_access_key`) | S3 object, SSM parameter |
| [gcp-secret-manager](gcp-secret-manager/) | GCP Secret Manager | a service account key (`gcp_sa_key`) | Cloud Storage objects |
| [kubernetes](kubernetes/) | Kubernetes Secrets | a vendor API token (`http_token`), picked up by a rollout restart | local file, `file` switch |
| [grants](grants/) | | least-privilege policies for the operator and the runner | |

Every other folder passes the offline check as it stands:

```bash
cd examples/vault-kv2
freshkey check --strict --json
```

The `aws-secrets-manager` and `gcp-secret-manager` folders need their extra installed for the check to pass (`freshkey[aws]`, `freshkey[gcp]`); without it `check` names the extra.

The names in these files (`acme`, `api.vendor.example`, `vault.example.com`, the bucket and project names) are placeholders. The values a file leaves for you to replace are listed in its README. No file here holds a secret value, and none should after you edit it: the registry and the config name where values live, never the values.

An agent setting freshkey up for you follows [../docs/agent-setup.md](../docs/agent-setup.md), which starts from these folders.
