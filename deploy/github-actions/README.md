# GitHub Actions scheduled workflow

[`rotation-window.yml`](rotation-window.yml) runs the window twice a day in a private repository that holds the installation: `rotation/freshkey.yaml`, the registry and the files its `paths` name. Copy it to that repository's `.github/workflows/`.

## Setup

1. Create an AWS IAM role that trusts GitHub's OIDC provider, limited to this repository's `rotation` environment: the trust policy's `token.actions.githubusercontent.com:sub` condition is `repo:<owner>/<repo>:environment:rotation` and `aud` is `sts.amazonaws.com`.
2. Create the `rotation` environment, restricted to the default branch.
3. Set the repository variables `FRESHKEY_ROLE_ARN`, `FRESHKEY_AWS_REGION` and `FRESHKEY_JOURNAL` (the `journal.shared` URL).
4. Commit the release's hash-pinned `requirements-<extra>.txt` for the extras your store, journal and providers need (`requirements-all.txt` when unsure; `postgres_ab` needs `postgres`) as `rotation/requirements-aws.txt`, or rename it in the workflow (see [installing](../README.md#installing) and the extras table in the [main README](../../README.md)). The workflow installs only what that file pins, so an upgrade is a reviewed commit of the next release's file.

With the `infisical` store, the workflow as written fails at sign-in: add `INFISICAL_ROTATOR_IDENTITY_ID` (the machine identity, with AWS IAM auth trusting the role; a hosted runner has no GCP metadata server, so `gcp-id-token` does not work here) to the job's `env`, and a step before the window that installs a pinned `infisical` CLI on the `PATH` ([deploy/README.md](../README.md), [connectors/infisical.md](../../docs/connectors/infisical.md)).

No secret is stored in GitHub: the role is assumed per run through the OIDC token. Hosted runners stop a job at 6 hours, so keep `window.budget_minutes` under about 240, with `timeout-minutes` a few minutes above it. `concurrency` keeps two windows from overlapping. GitHub disables scheduled workflows in a public repository after 60 days with no activity; keep the installation in a private one.

## Minimum identity

The assumed role, and only for jobs in the `rotation` environment. It needs:

- read and write on the kill switch and on the one journal object;
- read and write on the secret store locations of the enrolled credentials;
- each enrolled provider's mint, list and revoke permissions.

The workflow's `GITHUB_TOKEN` gets `contents: read` and `id-token: write` only.

## Kill switch and journal

Both come from `freshkey.yaml`; see [the overview](../README.md#the-kill-switch). Use `aws-ssm-parameter` or `s3-object` so the assumed role can set it when the window stops; the `env` switch is read-only and cannot record a stop. The local state directory lives for one run only: every gate a later run applies reads the shared journal, so nothing is carried between runs outside it. One thing does not carry over: freshkey posts each stuck state once and records that in local state, so on this recipe every run posts the states still open and fails again until they clear.
