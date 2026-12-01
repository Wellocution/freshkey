# Example: Vault KV version 2

One vendor API token kept in a KV v2 secret, rotated through the vendor's key API (`http_token`). The connector's record is [../../docs/connectors/vault-kv2.md](../../docs/connectors/vault-kv2.md). KV version 1 mounts are not supported.

## What the files assume

The location `prod:/billing:ACME_API_TOKEN` is the field `ACME_API_TOKEN` of the KV secret `acme/prod/billing` in the mount `secret` (the environment's `prefix` plus the path). The vendor's management token is the field `ACME_ADMIN_TOKEN` of `acme/prod/acme-admin`. Both secrets must exist; the store never creates one.

## Replace

| In | Placeholder | With |
| --- | --- | --- |
| `freshkey.yaml` | `address` | your Vault URL |
| `freshkey.yaml` | `auth` | `token` with `token_env` or `token_file`, or `approle` with `role_id_env` and `secret_id_env`; add `namespace` for Vault Enterprise or HCP |
| `freshkey.yaml` | `mount`, `prefix` | your KV v2 mount and the path prefix of this environment |
| `registry.yaml` | `id`, `locations`, `vendor` | your credential |
| `registry.yaml` | the `provider` block | your vendor's key API ([../../docs/providers.md](../../docs/providers.md#http_token)) |
| `registry.yaml` | `consumers` | every reader of the secret, each with how it picks up a new value |
| `registry.yaml` | `risk`, `cadence`, `soak` | your choices; a soak of `1d` or more |

After the first plan and before the first `--execute`, add `legacy_id` (the vendor's id for the current key) and `legacy_fp` (from `old.value_fps`) to the end of the `provider` block. A rotation that runs without them cannot be revoked by freshkey, and adding them later does not repair it.

## Policy

For mount `secret` and prefix `acme/prod`, from the connector record:

```hcl
path "secret/data/acme/prod/*" {
  capabilities = ["read", "update"]
}
path "secret/metadata/acme/prod/*" {
  capabilities = ["read"]
}
```

`freshkey doctor --json` asks Vault (`sys/capabilities-self`) whether the token holds these and lists what is missing.

## Local trial

A dev server and the demo vendor run the whole lifecycle with no real account. Work in a copy of this folder outside the freshkey checkout. `vault server -dev` serves plain http on 127.0.0.1:8200 with KV v2 mounted at `secret/`.

```bash
docker run -d --name freshkey-vault-dev -p 127.0.0.1:8200:8200 -e VAULT_DEV_ROOT_TOKEN_ID=dev-root hashicorp/vault:1.20
docker exec -e VAULT_ADDR=http://127.0.0.1:8200 -e VAULT_TOKEN=dev-root freshkey-vault-dev vault kv put secret/acme/prod/billing ACME_API_TOKEN=demo-key-seed
docker exec -e VAULT_ADDR=http://127.0.0.1:8200 -e VAULT_TOKEN=dev-root freshkey-vault-dev vault kv put secret/acme/prod/acme-admin ACME_ADMIN_TOKEN=demo-admin-token
```

In a second terminal (or in the background), start a demo vendor on its own port and leave it running until the revoke. The command does not return. If something else already listens on 8766, choose another free port and use it in `base_url` below.

```bash
freshkey demo-vendor --port 8766
```

This trial needs a demo vendor that still holds its seed key, `key_seed`: one another trial has already rotated against no longer matches the values below (the [env-files](../env-files/) example uses the default port, 8765), which is why this one runs on its own port. Stopping a demo vendor forgets its keys.

Change three lines in the copy:

| File | Line | Local trial value |
| --- | --- | --- |
| `freshkey.yaml` | `address: https://vault.example.com:8200` | `address: http://127.0.0.1:8200` |
| `registry.yaml` | `base_url: https://api.vendor.example` | `base_url: http://127.0.0.1:8766` |
| `registry.yaml` | `soak: 1d` | `soak: 10m` |

and add, at the end of the `provider` block, at the same indent as `revoke`:

```yaml
      legacy_id: key_seed
      legacy_fp: 1de73461
```

With a real vendor you add these two after the first plan, from the vendor's console and `old.value_fps`. Here they are known in advance: the demo vendor's seed key always has this id and this fingerprint.

Then run the lifecycle from the copy. `VAULT_TOKEN` must be exported in every new shell.

```bash
export VAULT_TOKEN=dev-root
echo false > paused
freshkey check --strict --json
freshkey acme-api-token --json
freshkey acme-api-token --execute --json
freshkey acme-api-token --status --json
```

`check` prints a warning that the store has no topology, which is expected. The plan shows `"key_id": "key_seed"`. After `--execute`, Vault holds a second version of `acme/prod/billing` and `--status` exits 75 until the 10 minute soak ends (`waiting.earliest`). Then:

```bash
freshkey acme-api-token --status --json
freshkey acme-api-token --revoke --json
freshkey acme-api-token --revoke --execute --json
```

The last report ends with `"revoked": ["deleted old key key_seed"]`. `dev-root`, `demo-key-seed` and `demo-admin-token` are throwaway strings for this trial. Afterwards stop the demo vendor and remove the container: `docker rm -f freshkey-vault-dev`.

## Running on a schedule

Vault sign-in is a token or an AppRole only (no Kubernetes or cloud auth method), so a runner needs a token or a role id and secret id supplied by its scheduler's own secret mechanism, with the policy above and nothing more. Nothing in freshkey rotates that credential: tell the person who owns the installation, and give it a short TTL with a renewal you control. Replace the `file` journal and kill switch as [../../deploy/README.md](../../deploy/README.md) describes before more than one machine runs freshkey.
