# Glossary

The words freshkey's docs, reports and errors use, in plain terms. [concepts.md](concepts.md) explains how they fit together.

| Word | Meaning |
| --- | --- |
| consumer | Anything that reads a credential: a service, a scheduled job, a CI workflow, a person's laptop. The registry lists them per credential. |
| cutover | The evidence that a consumer now runs the new value: a pickup's receipt, a deploy later than the write, or, for a consumer that reads at restart or next run, the soak. Each consumer is `CUT_OVER`, `PENDING` or `UNKNOWN`. |
| dual key | Rotating a secret you generate yourself (a signing key, an internal token) with no vendor: code accepts both `<KEY>` and `<KEY>_PREVIOUS`, and freshkey steps through stage, swap and clear. |
| fingerprint | The first 8 hex characters of a value's SHA-256. Reports, the journal and events carry only these, never values. |
| give back | Deleting a key freshkey minted but never wrote to the store (verify failed, or the write stopped), so nothing uses it and it does not count against the vendor's key limit. |
| journal | The append-only record of every executed step, shared between machines, from which a later run recovers or revokes. Holds ids, times, fingerprints and versions, never values. |
| kill switch | One value outside freshkey (a file, an SSM parameter, an object) that `freshkey window` reads before every step. Only the text `false` lets it run. |
| lane | The window runs production and the other environments as two lanes side by side, so neither waits for the other. |
| location | One value in one store: `[store:]env:/path:KEY`. |
| mint | Create a new credential at the vendor while the old one stays valid. |
| pickup | An action that makes a consumer start reading the new value: restart a Kubernetes Deployment, write a GitHub Actions secret, call a reload webhook. Run by `--pickup` or the window. |
| pin | At the write, freshkey records exactly which old version (or, on a store without versions, which fingerprint) it replaced. Revoke retires that one and refuses if the store serves it again. |
| propagate | Write the new value to every location of the credential in the store. Reports and the journal name this step `propagate`. |
| provider | The plugin that rotates one kind of credential at its vendor: identify, mint, verify, read usage, revoke. |
| reach map | Which folders, syncs and references of a store with topology reach each credential: a file the installation keeps, or a render a headless run makes in process when that file is missing or stale. Cutover checks compare the live store against it and stop when it is stale. Only stores with topology use one. |
| registry | `registry.yaml`: every credential, where it lives, who reads it and how it rotates. |
| revoke | Retire the old credential at the vendor (delete or disable it), only once every gate passes. |
| soak | How long freshkey waits after the write before it may revoke, so every reader has restarted or run again. For a `restart` reader with no pickup or signal, freshkey assumes the restart happened; it does not check. |
| topology | A store's ability to say who reads it beyond the registry: syncs to platforms, references and imports between folders. Of the built-in stores only `infisical` has it; on every other store, only the consumers you list count. |
| unit | One credential in one environment, as the window schedules it. |
| usage | Whether the vendor shows the old credential still being used: `unused`, `in_use`, `unknown` (no signal) or `failed` (the read failed, which blocks). |
| window | The scheduled run (`freshkey window`): it rotates every enrolled credential whose cadence it covers and revokes earlier rotations whose gates now pass. |
