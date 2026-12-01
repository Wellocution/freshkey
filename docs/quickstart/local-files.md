# Quickstart: local `.env` files

Rotate one API token kept in a plain `.env` file, from mint to revoke, on your own machine. You need no cloud account and no real vendor: freshkey ships a stand-in vendor key API (`freshkey demo-vendor`) that runs on 127.0.0.1. It takes about fifteen minutes, ten of which are the soak freshkey waits before it revokes the old token.

You need Python 3.12 or later, [uv](https://docs.astral.sh/uv/), and two terminals.

## 1. Install

```bash
uv tool install freshkey
freshkey --version
```

To install from source instead: `uv tool install 'git+https://github.com/Wellocution/freshkey'`. The core needs no extra; the other stores' extras are in the [README](../../README.md#install).

## 2. Start the demo vendor

In a second terminal:

```bash
freshkey demo-vendor
```

It listens on `http://127.0.0.1:8765` until you press Ctrl-C, and keeps its keys in memory, so leave it running until step 9. It accepts the admin token `demo-admin-token` and starts with one key, id `key_seed`, whose value is `demo-key-seed`. These are fixed demo strings that grant nothing anywhere else.

## 3. Lay out a folder

Back in the first terminal:

```bash
mkdir -p acme-secrets/secrets/prod && cd acme-secrets
printf 'ACME_API_TOKEN=demo-key-seed\n' > secrets/prod/billing.env
printf 'ACME_ADMIN_TOKEN=demo-admin-token\n' > secrets/prod/acme-admin.env
chmod 600 secrets/prod/*.env
```

With a real vendor, write real tokens into these files with an editor rather than `printf`, so they stay out of your shell history.

```text
acme-secrets/
  freshkey.yaml          the installation config (step 4)
  registry.yaml          the credentials (step 5)
  secrets/
    prod/
      billing.env        ACME_API_TOKEN, the token freshkey rotates
      acme-admin.env     ACME_ADMIN_TOKEN, a token that may create and delete keys
```

The `env-files` store maps the location `prod:/billing:ACME_API_TOKEN` to the line `ACME_API_TOKEN=...` in `secrets/prod/billing.env`. A write replaces that line and never adds a key, so the line must already exist.

## 4. freshkey.yaml

```bash
cat > freshkey.yaml <<'EOF'
paths:
  registry: registry.yaml
  journal: journal.jsonl
secret_store:
  type: env-files
  root: secrets
  environments:
    prod: {dir: prod}
journal:
  state_dir: .freshkey-state
timezone: UTC
environments: [prod]
EOF
```

`paths.*` and the store's `root` are relative to this file. `journal.state_dir` is relative to the working directory, so run every command from this folder. Everything else has a default; [reference/config.md](../reference/config.md) lists them.

## 5. registry.yaml

```bash
cat > registry.yaml <<'EOF'
version: 2
credentials:
  - id: acme-api-token
    locations: ["prod:/billing:ACME_API_TOKEN"]
    vendor: acme
    provider:
      module: http_token
      base_url: http://127.0.0.1:8765
      management_token: prod:/acme-admin:ACME_ADMIN_TOKEN
      mint: {path: /v1/keys, body: {name: freshkey, scopes: [billing:write]}, value: data.secret, id: data.id}
      verify: {path: /v1/me}
      list: {path: /v1/keys, items: data, id: id}
      revoke: {path: "/v1/keys/{id}"}
      legacy_id: key_seed
      legacy_fp: 1de73461
    risk: R2
    mechanism: custom
    cadence: 7d
    last_rotated: null
    soak: 10m
    copies_outside_store: []
    consumers:
      - {kind: plain, name: billing worker, pickup: restart}
    usage_signal: none; the key API reports no per-key use
    verify: GET /v1/me with the new key
    runbook: null
    notes: ""
EOF
```

What the entry says:

- The `provider` block tells `http_token` how to call the vendor: `mint` POSTs and reads the new value and id from the JSON at `value` and `id`; `verify` GETs with the new key; `list` GETs every key; `revoke` DELETEs by id. Every setting is in [../providers.md](../providers.md#http_token). Plain `http` is accepted only for 127.0.0.1, `::1` and localhost; any other vendor needs `https`.
- `legacy_id` and `legacy_fp` name the key freshkey starts from: the vendor's id for the current token, and that token's fingerprint (the first 8 hex characters of its SHA-256). Without them the rotation still runs, but the revoke refuses, since freshkey never deletes a key it cannot name. After the first rotation freshkey records the id itself.
- `soak: 10m` keeps this quickstart short. Use `1d` or more in production: the soak is how long freshkey waits for every reader to restart before it revokes.
- `cadence: 7d` is one the scheduled `freshkey window` runs (its default `window.cadence_days` is `[1, 7]`). `risk` (`R0` most sensitive to `R3` least) and `mechanism` are defined in [../concepts.md](../concepts.md#risk).
- The billing worker reads the token when it restarts (`pickup: restart`), so the soak covers it: once the soak has passed, freshkey counts it as restarted.

Check both files:

```bash
freshkey check --json
```

```json
{"schema_version": 1, "ok": true, "warnings": ["store env-files has no topology: readers not listed as consumers cannot be detected"], "credentials": 1}
```

## 6. Plan

```bash
freshkey acme-api-token --json
```

The plan is read-only. It shows the current token's fingerprint and vendor id, the steps, who redeploys, the soak and a preflight (abridged):

```json
{
  "schema_version": 1,
  "credential": "acme-api-token",
  "mode": "dry-run",
  "action": "plan",
  "old": {"value_fps": ["1de73461"], "key_id": "key_seed"},
  "plan": ["POST /v1/keys for a new key", "GET /v1/me with the new key", "DELETE /v1/keys/{id} for key key_seed once the gates pass"],
  "redeploy": ["billing worker (restart)"],
  "soak": "0:10:00",
  "preflight": ["vendor lists 1 keys"]
}
```

Exit 0 means the plan can run. A `BLOCKED` preflight exits 1.

## 7. Rotate

```bash
freshkey acme-api-token --execute --json
```

freshkey mints a new key, verifies it with `GET /v1/me`, and writes it to `billing.env` (a 0600 temporary file, renamed into place). The old key stays valid: the demo vendor now lists two keys. With a real reader, restart it when convenient.

## 8. Status

```bash
freshkey acme-api-token --status --json
```

Until the soak ends this exits 75 with `{"waiting": {"condition": "soak", "earliest": "..."}}`: nothing is wrong, rerun at `earliest`. Ten minutes after step 7 it exits 0 with `"revoke_allowed": true`.

## 9. Revoke

Check the gates once more without acting, then revoke:

```bash
freshkey acme-api-token --revoke --json
freshkey acme-api-token --revoke --execute --json
```

freshkey checks that the store no longer serves the old token, that the new one still works, and deletes `key_seed` by id. The report ends with `"revoked": ["deleted old key key_seed"]`, and the demo vendor lists one key again. A second `--status` exits 0 with `"pending": null`: nothing awaits revoke.

The store keeps no versions, so there is no rollback to the old value: a failed step goes forward. `http_token` revokes by id and needs no old value, so it works on this store. A provider that needs the old value to revoke is refused before it mints.

You can now stop the demo vendor.

## Use a real vendor

Replace the provider block with your vendor's key API: `base_url` (https), the paths, where the new value and id sit in the mint response, and the store location of a token that may manage keys. Put the real tokens in the two `.env` files, set `soak` to `1d` or more, then run `freshkey acme-api-token --json` and fill in `legacy_id` (from the vendor's console) and `legacy_fp` (from `old.value_fps`) before the first `--execute`. A vendor with no key API goes through [`generic_manual`](../providers.md#generic_manual), where a person follows dashboard steps.

## Run it on a schedule

`freshkey window` rotates every enrolled entry whose cadence is in `window.cadence_days` and revokes earlier rotations whose gates pass. It needs a kill switch, which it reads before every step and sets when something goes wrong; without one it refuses to run. Add one:

```bash
echo false > paused
cat >> freshkey.yaml <<'EOF'
kill_switch:
  type: file
  path: paused
EOF
freshkey window --json
```

Without `--execute` the window is a dry run, and `freshkey window --lanes` shows which entries' pickups it would run side by side. Right after the rotation above, `acme-api-token` shows `"status": "not-due"` in `outcomes`; it comes due again a cadence after that rotation. Write `true` to `paused` to stop the next window. Scheduling recipes: [../../deploy/README.md](../../deploy/README.md).

## Approvals

`http_token` never asks a person anything, and its `mint.body` must request the same scopes as the key it replaces ([providers.md](../providers.md)). A provider that needs a person stops with exit 77 and a `needs_approval` record. Show its `action` to the person; on their yes, rerun the same command with `--approve <step>`. With `"interactive": true` (a manual mint such as `generic_manual`'s), `--approve` does not apply: hand the person the exact command to run in a terminal. See [../reference/json-output.md](../reference/json-output.md).

## Where things live

| What | Where |
| --- | --- |
| Journal | `journal.jsonl` (`paths.journal`) |
| Local state | `.freshkey-state/state.jsonl` |
| Kill switch | `paused`, once you add it. Only `freshkey window` reads it. |
| Events | One JSON line per event on stdout (the default `stdout-json` sink), in runner mode (`FRESHKEY_HEADLESS=1`) only. |

Next: [../concepts.md](../concepts.md) and [../glossary.md](../glossary.md).
