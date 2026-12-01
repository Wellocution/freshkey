# Example: `.env` files with the demo vendor

A complete installation that runs on one machine with no account: the store is a folder of `.env` files and the vendor is `freshkey demo-vendor`, a stand-in key API on 127.0.0.1. Use it to see a whole rotation and revoke before touching anything real.

## Run it

Copy this folder somewhere outside the freshkey checkout, then, in a second terminal (or in the background), start the vendor and leave it running until the revoke. It keeps its keys in memory, so restarting it forgets every key it minted and brings back only the seed key. It listens on port 8765; `--port <n>` starts one elsewhere (then change `base_url` to match), which is how two trials run side by side.

```bash
freshkey demo-vendor
```

In the copied folder, create the two value files and the kill switch. They are not shipped with the example because a repository should never hold `.env` files.

```bash
mkdir -p secrets/prod
printf 'ACME_API_TOKEN=demo-key-seed\n' > secrets/prod/billing.env
printf 'ACME_ADMIN_TOKEN=demo-admin-token\n' > secrets/prod/acme-admin.env
chmod 600 secrets/prod/*.env
echo false > paused
freshkey check --strict --json
```

`demo-key-seed` and `demo-admin-token` are fixed demo strings the demo vendor accepts; they grant nothing anywhere else. The vendor starts with one key, id `key_seed`, whose value is `demo-key-seed`; the registry names it in `legacy_id` and `legacy_fp`.

Then the lifecycle, one command at a time, from this folder:

```bash
freshkey acme-api-token --json
freshkey acme-api-token --execute --json
freshkey acme-api-token --status --json
freshkey acme-api-token --revoke --json
freshkey acme-api-token --revoke --execute --json
```

`--status` exits 75 with `waiting.earliest` until the 10 minute soak ends; rerun it then. The revoke report ends with `"revoked": ["deleted old key key_seed"]`. The entry has no `pickups`, so there is no `--pickup` step: the one reader is `restart`, which the soak covers. Do not shorten `soak` once the rotation has run.

## What is shortened for the demo

| Setting | Here | In production |
| --- | --- | --- |
| `soak` | `10m`, the shortest a window cadence allows | `1d` or more: long enough for the slowest reader to restart or run |
| `base_url` | `http://127.0.0.1:8765` | an `https` URL; plain `http` is accepted only for 127.0.0.1, `::1` and localhost |
| `risk` | `R3` | your own reading of the scale in [../../docs/concepts.md](../../docs/concepts.md#risk) |
| journal | `journal.jsonl` beside the config | the same for one machine; an object store URL once a runner exists |
| kill switch | the file `paused` | a value the runner can write and a person can flip without a deploy |

## Paths

`paths.*` and the store's `root` are relative to `freshkey.yaml`. `journal.state_dir` and the `file` kill switch's `path` are relative to the working directory, so run every command from this folder, or make both absolute before a scheduler runs it.

## Use a real vendor

Replace the `provider` block with your vendor's key API ([../../docs/providers.md](../../docs/providers.md#http_token)), put the real tokens in the two files with an editor, remove `legacy_id` and `legacy_fp`, run the plan, and fill them in from the vendor's console and `old.value_fps` before the first `--execute`. Without them the revoke refuses until you add them.
