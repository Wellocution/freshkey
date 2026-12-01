# Changelog

Versions follow [semantic versioning](https://semver.org/). Before 1.0, a minor version may change the config, the registry or the `--json` documents; the entry says how to move.

## 0.1.0

The first public release.

- Rotate a credential with overlap: plan, mint, verify, write, pickup, status and revoke, each as `freshkey <id>` with `--execute`, `--pickup`, `--status` and `--revoke`; every command has a `--json` document and stable exit codes (0, 75 waiting, 77 needs approval, 1, 2).
- `freshkey window` rotates every due credential on a schedule, guarded by a kill switch, and revokes earlier rotations whose gates pass.
- Stores: `env-files`, `vault-kv2`, `aws-secrets-manager`, `gcp-secret-manager`, `kubernetes` and `infisical`.
- Providers for generic HTTP key APIs (`http_token`), cloud keys (AWS IAM, GCP service accounts), databases and a set of SaaS vendors, plus `generic_manual` for vendors with no key API.
- Journals on a local file, S3, Cloud Storage or Postgres; kill switches on a file, SSM, S3, Cloud Storage, a GitHub variable or an environment variable.
- `freshkey check`, `doctor` and `selftest` to validate a setup offline, read-only against real accounts, and against a throwaway secret.
- `freshkey demo-vendor`, a stand-in key API on 127.0.0.1 for the local quickstart.
- An agent setup guide (`docs/agent-setup.md`, the `freshkey-setup` skill) and `examples/`: a complete installation folder for every store but Infisical, plus least-privilege grants.
- Entry-point plugins for stores, providers, consumers, journals, kill switches, event sinks and usage sources, with contract kits in `freshkey.testing`.
