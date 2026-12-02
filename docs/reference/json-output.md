# JSON output and exit codes

Every command takes `--json`. It prints one JSON document on stdout and nothing else there; progress lines go to stderr. Scripts and agents read the document and decide by the exit code.

## The document

Every document carries `"schema_version": 1`. A change that removes or renames a field raises the version.

| Command | Document |
| --- | --- |
| `freshkey <id>` (plan), `--execute`, `--revoke`, `--pickup`, `--resolve-incomplete`, `import` | The credential's report: `credential`, `module`, `mode` (`dry-run` or `execute`), `action`, and the fields of that action (for a plan: `old`, `locations`, `references`, `plan`, `redeploy`, `soak`, `readers`, `preflight`, `prior_versions`). Plus `waiting` or `needs_approval` when they apply. |
| `freshkey <id> --status` | The status report, with `revoke_allowed`, plus `waiting` or `needs_approval`. |
| `freshkey <id> --status` or `--revoke` with nothing awaiting revoke | `credential`, `action`, `mode`, `"pending": null` and a `note` naming the journals it read; exit 0. |
| `freshkey due` | `date`, `zone`, `count`, `due_soon_days`, `overdue`, `due_soon`, `last_rotation_unknown`. |
| `freshkey window` | The window result, including `outcomes`, `deploys` and `stopped`. |
| `freshkey check` | `{"ok": true, "warnings": [...], "credentials": <n>}` or `{"ok": false, "problems": [...]}`. |
| `freshkey init` | `{"ok": true, "folder": "...", "written": [...], "next": [...], "guide": "<url>"}` or `{"ok": false, "error": "<text>"}` when a file it would write exists. |
| `freshkey grants --json` | The same document as `--format json`: `entries`, `left_out`, `grants`, `gcp_role_bindings`, `clis`, `stores_without_grants`; `{"error": "<text>"}` when the config or registry cannot be read. |
| Any error before a report | `{"credential": "<id>", "error": "<text>"}` or `{"error": "<text>"}`. |

In runner mode a run reports to the installation's event sink before it prints. When the sink refuses, the document adds `sink_error` (its text) and the command exits 1, or keeps 75 or 77 when the run itself ended there.

No document holds a secret value. Values appear only as 8-character fingerprints (`fp`, `fps`, `value_fps`).

Example: the plan for a credential whose vendor API is unreachable.

```json
{
  "schema_version": 1,
  "credential": "acme-api-token",
  "module": "http_token",
  "mode": "dry-run",
  "action": "plan",
  "old": {"value_fps": ["1a2b3c4d"], "key_id": null},
  "locations": [{"location": "prod:/billing:ACME_API_TOKEN", "version": 0, "fp": "1a2b3c4d"}],
  "references": [],
  "plan": ["POST /v1/keys for a new key", "GET /v1/me with the new key", "DELETE /v1/keys/{id} for key (unknown id) once the gates pass"],
  "redeploy": ["billing worker (restart)"],
  "soak": "1 day, 0:00:00",
  "readers": "store has no topology: readers not listed as consumers cannot be detected",
  "preflight": ["BLOCKED: acme-api-token: GET /v1/keys failed: ConnectError: [Errno 61] Connection refused"],
  "prior_versions": {"prod:/billing:ACME_API_TOKEN": 0}
}
```

## Exit codes

A credential command (plan, execute, status, revoke, pickup, resolve-incomplete, import):

| Code | Meaning | Next step |
| --- | --- | --- |
| 0 | Done, or nothing to do. | Go on. |
| 75 | Nothing is wrong; a gate has not passed yet. The document has `waiting`. | Rerun at `waiting.earliest`, or later when it is null. |
| 77 | A person must approve a step. The document has `needs_approval`. | Ask the person. Rerun with `--approve <step>` only on their yes. |
| 1 | Failure: an error, a `BLOCKED` preflight, or a gate no wait will pass. | Read `error`, `preflight` or the gate reason. |
| 2 | Bad arguments (argparse). | Fix the command. |

75 is `EX_TEMPFAIL` and 77 is `EX_NOPERM` from `sysexits.h`. When both apply, waiting wins: no approval could be used before the wait clears.

`freshkey window`, `due`, `init`, `check`, `grants` and `doctor` use only 0 and 1. `window` exits 1 when it stopped before its deadline or a credential failed.

`freshkey selftest` exits 0 when every check passes, 1 when one fails or cleanup failed, 77 without a yes and no terminal, and 2 on a usage error: an unknown store or environment, or a store whose plugin cannot make throwaway secrets (such as `env-files`), which selftest does not support and where it creates nothing. `freshkey doctor` checks such a store read-only.

## `waiting`

```json
{"waiting": {"condition": "soak", "earliest": "2026-01-05T12:00:00+00:00"}}
```

| Field | Meaning |
| --- | --- |
| `condition` | `soak` (the soak has not elapsed), `usage` (the usage reading does not clear the old value yet) or `cutover` (a consumer has not cut over yet). |
| `earliest` | The earliest time the condition can clear, as an ISO time, or `null` when freshkey cannot name one. |

## `needs_approval`

```json
{
  "needs_approval": {
    "credential": "acme-partner-key",
    "environment": "prod",
    "step": "revoke:9f86d081",
    "action": "Deleted the old key (fp 1a2b3c4d) in the dashboard?"
  }
}
```

This is the question the `generic_manual` provider asks before it records a revoke a person did in a vendor dashboard. The step value is illustrative; the real one is computed from the credential and the question.

| Field | Meaning |
| --- | --- |
| `credential` | The credential id. |
| `environment` | The environments of the credential's locations, comma-joined. |
| `step` | The approval token: `<command>:<8 hex>`. `<command>` is `rotate`, `revoke`, `status`, `pickup`, `resolve-incomplete` or `import`. The hex is the first 8 characters of `sha256("<credential>\n<question>")`, so it names one exact question for one credential. |
| `action` | The exact question a person must answer. Show it word for word. |
| `interactive` | Present and `true` for a manual step (for example a dashboard mint). `--approve` does not apply: the person runs the command at a terminal. |

To approve, rerun the same command with `--approve <step>`. The flag repeats when a run asks several questions. An approval answers only the question it was issued for; a different question produces a different step. Only a person's yes is an approval (see [../agents.md](../agents.md)).

## `check`

```json
{"schema_version": 1, "ok": true, "warnings": ["store env-files has no topology: ..."], "credentials": 1}
```

```json
{"schema_version": 1, "ok": false, "problems": ["registry.yaml: acme-api-token: ..."]}
```
