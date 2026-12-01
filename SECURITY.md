# Security policy

freshkey mints, writes and revokes production credentials, so a flaw in it can expose or break every credential it manages. Please report one privately.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting: open https://github.com/Wellocution/freshkey/security/advisories/new and describe the issue, the version or commit, and how to reproduce it. Do not open a public issue, pull request or discussion for a suspected vulnerability.

Never send a real credential, journal or registry with your report. Fingerprints, redacted logs and a minimal synthetic registry are enough.

## What we treat as a vulnerability

- A credential value reaching output, logs, process arguments, exception text, files or an event sink.
- A path that revokes an old value while a consumer still uses it, or that skips a revoke gate or the kill switch. `--execute` and `--approve` are workflow guards, not an authorization boundary ([docs/threat-model.md](docs/threat-model.md#approvals-and---execute-are-workflow-guards)), so a caller producing its own approval step is not a vulnerability.
- Journal, registry, reach map or plugin input that makes freshkey act on a credential it was not asked to touch.
- A weakness in the release pipeline: the build, the attestations or the published package.

Behavior the documentation already lists as a limit (a reader outside the registry, a vendor without overlap, an unversioned store that cannot roll back) is not a vulnerability, but a report that the documentation understates a limit is welcome.

## Supported versions

| Version | Security fixes |
| --- | --- |
| Latest 0.x minor release | Yes |
| Older 0.x releases | No; upgrade to the latest minor |

Once 1.0 ships, the latest minor of the current major and the last minor of the previous major receive fixes.

## Response targets

| Step | Target |
| --- | --- |
| Acknowledge the report | 3 business days |
| Confirm or decline, with a severity | 10 business days |
| Fix released for a critical or high issue | 30 days from confirmation |
| Public advisory | With the fix, and no later than 90 days after the report unless we agree a different date with you |

Wellocution Inc. (BoldVoice), the licensor, maintains freshkey and owns the response. We credit reporters in the advisory unless they ask us not to.
