# Container image

[`Dockerfile`](Dockerfile) builds freshkey from this repository's lock file into a non-root image. Build from the repository root:

```bash
docker build -f deploy/container/Dockerfile -t freshkey .
docker build -f deploy/container/Dockerfile --build-arg FRESHKEY_EXTRAS=aws,gcp,postgres -t freshkey .
```

| Build argument | Default | Meaning |
| --- | --- | --- |
| `FRESHKEY_EXTRAS` | `aws` | Comma-separated extras from `pyproject.toml` (`aws`, `gcp`, `postgres`, `modal`, `huggingface`, `github`, `otel`, `all`) |
| `WITH_AWS_CLI` | `1` | Installs AWS CLI v2, which the `aws-ssm-parameter` and `s3-object` kill switches and the `s3://` journal call. Set `0` when you use none of them |
| `AWS_CLI_VERSION` | `2.38.5` | The AWS CLI v2 release, checked against AWS's signing key (`AWS_CLI_KEY_FINGERPRINT`). The `s3://` journal's conditional writes need a release with `s3api put-object --if-match`; Debian's own `awscli` package is too old |

The base image is `python:3.13-slim-bookworm`, pinned by digest in the `Dockerfile`. The image runs as user 10001 with `FRESHKEY_HEADLESS=1`, `FRESHKEY_CONFIG=/etc/freshkey/freshkey.yaml` and `ROTATION_STATE_DIR=/var/lib/freshkey/state`. Its entry point is `freshkey`, so the command is the arguments:

```bash
docker run --rm \
  -v "$PWD/rotation:/etc/freshkey:ro" \
  -v freshkey-state:/var/lib/freshkey \
  -e ROTATION_JOURNAL=s3://acme-freshkey-journal/journal.jsonl \
  freshkey window --execute
```

## Minimum identity

None is baked in: no credential, token or config is copied into the image. The runtime supplies the identity (an instance profile, a pod's workload identity, an OIDC-assumed role), with the permissions in [the recipe overview](../README.md#least-privilege).

## Kill switch and journal

Both are read from the mounted `freshkey.yaml` (see [the overview](../README.md#the-kill-switch)). Set `ROTATION_JOURNAL` to `journal.shared`. Mount `/var/lib/freshkey` on a persistent volume so the local state survives between runs.

The `infisical` store calls the Infisical CLI; extend the image with it if you use that store.
