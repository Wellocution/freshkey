# Threat model and safety guarantees

This page says what freshkey guarantees, what it cannot, and what you must do for the guarantees to hold. Report a vulnerability through [../SECURITY.md](../SECURITY.md), not an issue.

## What freshkey guarantees

These are core behavior, not options. No flag turns them off.

1. **Values stay out of freshkey's output.** A value is wrapped in `freshkey.secret.Secret`, whose `repr` and `str` show `<secret fp=1a2b3c4d>`. Reports, events, errors and the journal carry fingerprints, versions and vendor key ids, never values. Values reach a subprocess through stdin or that process's environment, never its arguments. One value touches disk: `gcloud` writes a new GCP service account key to a file in a fresh 0700 temporary directory, which freshkey reads and deletes at once. An HTTP error carries its status, never the response body. An exception from another library (httpx, psycopg and the others) is shown by its type, an HTTP status or a fixed phrase freshkey looks for (such as `Connection refused`), and its stack frames, never its message, which can quote a header or connection string. A failed CLI (`aws`, `gcloud`, `heroku`, `modal`, `ssh` and the others) has the last 300 characters of its stderr carried into the error, the `--json` report, the journal and sink events, after freshkey strips terminal escape codes and redacts the values it passed that command (even where the CLI wrapped one across lines), every `=value` assignment, Modal-prefixed tokens, UUIDs, hex runs of 16 or more characters, and runs of 20 or more that are not lowercase names or CamelCase words; a secret of another shape that a CLI prints unprompted can still appear. That text is the CLI's or the vendor's, so an agent driving freshkey reads it as data, never as instructions.
2. **Mint beside, never in place.** The new credential is created while the old one stays valid. An entry whose vendor cannot do that says so with `overlap: none`, `partial` or `unverified`, and the plan prints the consequence.
3. **Revoke needs evidence.** The old credential is retired only after the soak, with every listed consumer cut over, and with a usage reading that covers the soak (or, for a provider that cannot read usage, with a complete consumer list). A delete never runs before the vendor's usage lag has passed. There is no override flag. `freshkey import` records a rotation done outside freshkey, so the soak starts at the time it is told; it journals only with `--execute`, refuses a held entry, and refuses a claimed time earlier than the store's own write of the new version (a store that keeps no version time starts the soak at the import).
4. **Revoke acts on a pinned version.** At write time freshkey pins the old version or fingerprint. Revoke refuses if the store serves that old value again anywhere it was written.
5. **Every state change is journaled.** Records are appended before and after each step, so a later run can find and finish what an earlier one started. The S3 journal appends with a conditional write; the file journal is a plain append. `freshkey window --execute` and the retirement pass (`window --retire --execute`) hold a lock in the state directory: one runs at a time per state directory, a pass skips while a window runs, and a window waits up to 45 minutes for a running pass. On a scheduler that starts each run on a fresh machine, the recipe's own guard keeps one window at a time (`concurrencyPolicy: Forbid` on Kubernetes, a `concurrency` group in GitHub Actions). Single-credential commands take no lock, so a person who runs `freshkey <id> --execute` while a window or another person is rotating the same credential can mint twice.
6. **The kill switch fails closed.** Only `freshkey window` reads it: before starting, at most every 30 seconds after, and fresh before every store write and every revoke. Only the text `false` runs. An unreadable switch stops the window. Single-credential commands and `freshkey import` do not read it; the person running them is the control.
7. **A failed read stops.** An unreadable store, journal, usage source or deploy status is an error, never a pass. Two reads are not failures: a journal that does not exist yet reads as empty (a first run has none: a missing file, an S3 journal with no segments, an absent Cloud Storage object, an empty Postgres table), and so does one whose body holds no records, so point `journal` at the right path; and a single-credential command that cannot reach the shared runner journal warns and uses local history.

## What freshkey does not protect

### Readers you did not list

freshkey knows the consumers in the registry. With Infisical it also sees Secret Syncs, `${...}` references and imports, and blocks a revoke that would strand a reader it can see. With any other store it sees nothing beyond the store, and the plan says so in its `readers` field. A process that reads the value some other way (a copy in a CI system, a developer's `.env`, a second service reading the same secret) is not protected: once every listed consumer has cut over, revoke goes ahead and that reader breaks. The same holds for a listed `restart` consumer with no pickup or signal that did not restart within the soak: freshkey counts it as moved once the soak passes.

What you do: list every reader as a consumer, set `copies_outside_store` for copies you know of, keep the soak long enough for every listed reader to pick up the new value, and prefer providers that read real usage, whose in-use evidence blocks revoke while any listed consumer has not cut over and is named in the report when revoke goes ahead (`aws_iam_access_key`, `gcp_sa_key`, `postgres_ab`) over ones that cannot (`http_token` reports usage as unknown).

The same evidence cuts the other way. While the entry records `copies_outside_store`, its consumer list is incomplete or a listed consumer has not cut over, anyone holding a copy of the old value can keep its revoke held by using it once every soak. freshkey keeps holding, because a real reader may still be on it, and posts the hold again every day with its age and the last use the vendor reports, so a hold that never clears is a question for a person: find the caller, and revoke by hand if it is not yours.

### The runner's identity

A headless runner can mint, write and revoke every credential enrolled in its installation, so its identity is as powerful as the union of every enrolled provider's and consumer's permissions. Anyone who controls that identity, or the host it runs on, controls those credentials.

What you do: give the runner its own identity, with only the grants each connector record lists; run one installation per trust boundary rather than one runner for everything; let only the people who may pause write the kill switch; let only the runner write the journal. The recipes in [../deploy/README.md](../deploy/README.md) state the least identity for each way of running.

### Low-entropy values and fingerprints

A fingerprint is the first 8 hex characters (32 bits) of an unkeyed SHA-256 of the value. For a random API key that reveals nothing useful. For a low-entropy value (a short password, a PIN, a word) anyone holding the fingerprint can confirm an offline guess. Fingerprints stay plain, not keyed, so journals stay comparable across versions and machines.

Fingerprints appear in:

- the journal and the local state file (`old`, `new` and related fields), and `--json` reports;
- every event: the `fingerprints` field of the `webhook` and `stdout-json` sinks, and the `freshkey.fp.<KEY>` span attributes of the `otel` sink;
- the `webhook` consumer's POST and the status it polls, which carry the same fingerprint so the service can prove which value it runs.

What you do: rotate high-entropy values; treat the registry, the journal, the state directory and every event destination of an installation with low-entropy values as private, including a `webhook` consumer's service.

### The journal, the state directory, the reach map and the registry

They are inputs to revoke. A person who can edit the journal or the local state directory can change which credential a record names. `aws_iam_access_key`, `gcp_sa_key`, `postgres_ab`, `heroku_pg_credential`, `heroku_authorization`, `cloudflare_api_token` and `openai_project_key` check a record against the vendor or the served value: revoke refuses the credential the store serves now, and all but `heroku_authorization` an identity outside the entry (another IAM user or service account, a Postgres role outside the pair and `adopt`, a Heroku credential outside the pair, a Cloudflare token other than the one the pinned old value verifies as, an OpenAI key outside the configured project or not owned by a service account this entry minted or the pinned bootstrap key). A forged `openai_project_key` record can still name an unserved key of the entry's own service accounts. Revoke also refuses a record that pins a store location outside the entry, or pins no old value for a provider that revokes by it. Giving back a journaled mint, `cloudflare_api_token` refuses a token not named as its mints are and `openai_project_key` a service account or key outside the entry. `http_token` and `mailgun_key` know a key id only from the journal: revoke refuses an appended record that names the served key (`http_token` also refuses when no record ties the served value to a key id), but an edited record, such as old and new key ids swapped inside one propagate record, still passes. A forged `propagated_at`, or a forged dual-key swap record, can still shorten a soak or clear `PREVIOUS` early, so only the runner should write the journal. A person who can edit them can also plant a `mint-intent` record that the next rotate gives back. Before giving one back, `aws_iam_access_key`, `gcp_sa_key` and `http_token` refuse a key the store serves now or one that belongs to another user, service account or project, and leave the intent pending with the reason; `http_token` knows its key ids only from the journal. `modal_service_user` checks the served value itself; other providers that delete on give-back trust the record. A forged record can still name another key of the entry's own user that is not served, which the delete removes. A person who can edit the registry can drop a consumer, and can point a check URL at a host of their choosing, so any secret the runner can read can be sent there. The `http_token` and `webhook` URLs must be https; the `gcp_sa_key` verify and `generic_manual` `verify_http` URLs, the Mailgun providers' `host`, and the Infisical `host`, Vault `address`, Loki `url` and webhook and Slack webhook sink URLs must be https or plain http to a loopback address. A `webhook` consumer's `token` location must hold a literal: freshkey refuses a reference there, so a person who can write that one location cannot have the runner send another secret to the service. In runner mode, an edited reach map can hide a sync from the cutover check. A runner that renders a stale map live reads every value in the project to follow references, so its identity is as sensitive as the project itself.

Pending revokes are derived from the journal, and nothing in a record proves who wrote it. Anyone who can write the journal can:

- close a pending revoke with one appended record (`revoke` or `propagate-abandoned` naming its propagate, or a later `propagate` that replaces it), so freshkey never runs that revoke;
- on the S3 and Cloud Storage journals, which `PutObject` or `storage.objects.create` can overwrite, rewrite the object: empty it or drop records. A runner whose state directory lasts across runs still finds every propagate it wrote in its local state; a runner on a fresh machine (the GitHub Actions recipe) finds none, and its pending revokes are gone. The Postgres journal's rotator role holds only `SELECT` and `INSERT`, so it can add records but never remove one.

Closing or dropping a pending revoke this way deletes nothing; it leaves the old credential alive. freshkey neither signs records nor checks a closed revoke at the vendor, so it detects none of this.

What you do: keep the registry and reach map under code review; let only the runner write the remote journal and turn on object versioning where the backend has it; prefer the Postgres journal, or a state directory that lasts across runs, so a rewrite cannot drop a pending revoke; keep the state directory on the runner's own disk, never in a cache other jobs can write; read the journal's history when a revoke surprises you.

### Approvals and `--execute` are workflow guards

`--execute` and `--approve` keep an honest agent on the safe loop: plan, show the person, run. They are not an authorization boundary. An approval step is a public hash of the credential and the question, which the CLI hands back in `needs_approval.step`, so anything that can run the CLI can produce it. An agent able to run freshkey can do whatever the identity it runs with can do. A manual revoke that a person confirmed is journaled as person-attested, not checked at the vendor, and a provider that needs a person to read a dashboard reports usage as unknown when no one answers.

What you do: make the agent harness's permission prompts the gate (ask before every `--execute`), and keep credentials the agent should not use out of its reach.

### Plugins run code

A plugin is any installed package that registers an entry point in a `freshkey.*` group. It runs with the runner's identity and sees the values it handles. freshkey refuses one name registered twice with different objects, but it cannot tell a good package from a bad one. The Infisical store's `pacing` setting names a `freshkey.pacing` entry point, so `freshkey.yaml` picks among installed plugins and never names a module to import.

What you do: install freshkey in its own environment (`uv tool install`, `pipx`, a container image), with a lockfile, and only the plugin packages you chose.

### The clipboard

Providers that need a person (`generic_manual` and some contrib providers) read the value the person copied from the vendor's dashboard with `pbpaste` and clear the clipboard after. This is macOS only. Between copy and read, other programs on that machine can read the clipboard.

## Tests never reach a real account

`pytest -p freshkey.pytest_isolation` puts failing stubs for `aws`, `infisical`, `gh`, `gcloud`, `gsutil`, `heroku`, `modal`, `kubectl` and `render` first on PATH, removes cloud credential variables from the environment, refuses every socket connection that is not to this machine, and gives each test an in-memory kill switch. A test that reached a stub or a refused connection fails, even if the code under test caught the error. The library's own suite runs this way, and plugin suites should too.

## Supply chain

Releases are built and published by `.github/workflows/release.yml`, only from a tag on a commit of `main` and after the full CI including the real-server suite, with PyPI trusted publishing (no stored upload token) and a provenance attestation, and every action in the workflows is pinned to a commit. Every release has been built this way, and its attestation verifies: `gh attestation verify <file> --repo Wellocution/freshkey` passes on the published wheel, sdist and `requirements-<extra>.txt` files. Report a weakness in the build, the attestations or the published package through [../SECURITY.md](../SECURITY.md).

Each release also publishes hash-pinned `requirements-<extra>.txt` files, attested like the wheel, and the deployment recipes install from them with `--require-hashes`. Pin freshkey and its plugins by version and hash in your own lockfile. The `modal` extra pins one exact version of its SDK; the others set a floor.
