# Contributing to freshkey

## Issues, not pull requests

The maintainers decide what to build and write every change themselves, so freshkey takes issues and does not accept pull requests or other code contributions at this time; pull requests are closed without review. [Open an issue](https://github.com/Wellocution/freshkey/issues/new/choose):

- **Bug report**: what you ran, what happened and what you expected, with the freshkey version.
- **Suggestion**: the problem or the change you want (a new connector, a store, a fix to the docs) and, if you like, a prompt a coding agent could follow to make it.

Questions about setting freshkey up or fitting it to your stack go to [GitHub Discussions](https://github.com/Wellocution/freshkey/discussions).

A `freshkey doctor --json` or `freshkey selftest --json` report from your own installation is welcome in an issue as evidence about a connector.

## Your own plugins

You do not need to contribute to freshkey to add a connector. A plugin is its own package that registers entry points (see [docs/plugins/README.md](docs/plugins/README.md)), so you can write, test and publish one yourself. The rules below are the ones the maintainers' changes follow, and a good checklist for a plugin of your own.

## Run the tests and checks

You need [uv](https://docs.astral.sh/uv/) and Python 3.12 or newer.

```bash
uv sync --all-extras                      # the library, every extra and pytest
uv run pytest -q                          # the whole suite; core-only installs skip the extra-specific tests
uv run --no-project --with ruff==0.17.4 ruff check .                   # lint, configured in pyproject.toml
python scripts/spdx_headers.py --check    # every .py file starts with the SPDX line
python scripts/scrub.py                   # SPDX lines plus a gitleaks scan, if gitleaks is installed
```

Every Python file starts with `# SPDX-License-Identifier: FSL-1.1-ALv2` (after a shebang, if any); `python scripts/spdx_headers.py` adds it to new files.

`scrub.py` also takes `--deny-list FILE` (or `FRESHKEY_DENY_LIST`): the publisher's leak check, which fails when a file name or line in the tree matches a pattern the maintainers keep private, such as an internal host or account name. CI runs it from a maintainers' secret on every push to main, every pull request from a branch of this repository and the release build's sdist and wheel; a pull request from a fork skips it, and a maintainer's scan before merging covers it. Without a deny-list it skips that check and says so, and nothing in freshkey runs it for users. `scripts/deny-list.template.txt` shows the format.

## Tests never reach the network

The suite runs with the isolation plugin (`-p freshkey.pytest_isolation`, set in `pyproject.toml`). It removes cloud credentials from the environment, puts refusing stubs in front of the cloud CLIs and refuses every socket connection that is not to this machine. A test that reaches a stub or a refused connection fails, even when the code under test caught the error.

- Do not disable or weaken the plugin, and do not mark a test to bypass it.
- Talk to vendors through fakes: `httpx.MockTransport`, the fakes and contract kits in `freshkey.testing`, or a local emulator.
- Tests against a real local server run only when their `FRESHKEY_IT_*` variables are set, and skip otherwise (see "The server suite").
- Never commit a real credential, fingerprint, account id, host name or journal record. Fixtures are invented (`example.test`, `acme-*`, generated values).

## New connectors need a research record

A connector is a store, consumer, deploy signal, journal, kill switch, event sink or usage source that talks to an outside system. A new one, or a change to the calls an existing one makes, ships with a research record at `docs/connectors/<name>.md` that lists:

1. every API call or SDK method it makes, with the request and response fields it reads;
2. the semantics it relies on: versioning, compare-and-swap, consistency, pagination, retryable errors and rate limits;
3. the minimum permissions, as a policy a user can paste (IAM JSON, GCP roles, Vault HCL, a Kubernetes Role and so on);
4. a citation for each line: the vendor's official documentation or source, with the date it was read.

Its tests run the matching contract kit from `freshkey.testing` (`StoreContract`, `ProviderContract`, `ConsumerContract`, `JournalContract`, `KillSwitchContract`) against a fake of the vendor API whose requests pass API conformance, and, in the server suite, against the vendor's own local server where one exists or moto for the AWS APIs. The connector's documentation states its support tier. A connector change without the record does not ship.

A provider calls its vendor's API too. A new provider cites the vendor's documentation for each call in its module docstring, documents its settings in [docs/providers.md](docs/providers.md) or that docstring, and runs `ProviderContract`.

## API conformance

Every request a connector sends to a fake is checked against the vendor's own API description (`tests/conformance.py`): method, path template, query parameters and JSON body fields. The descriptions are trimmed subsets in `specs/`, built from pinned, sha256-checked upstream files:

```bash
uv run specs/refresh.py            # rebuild every subset from specs/SOURCES.json (starts the pinned Vault image)
uv run specs/refresh.py --check    # exit 1 when an upstream pin moved; CI runs this weekly and opens an issue
uv run specs/refresh.py --bump     # move every pin to its latest release, record the new sha256s and rebuild
```

A connector that starts calling an operation the subset lacks fails its tests until the operation is added to `KEEP` in `specs/refresh.py` and the subsets are rebuilt.

## The server suite

`tests/servers.sh` starts throwaway servers on loopback ports (a Vault dev server, Loki, moto for Secrets Manager, S3 and SSM, and a kind cluster), exports the `FRESHKEY_IT_*` variables, runs the server-backed tests and removes every server on exit. PostgreSQL comes from the `local_pg` fixture's own container. Every image is pinned by digest and kind by checksum. It needs Docker.

```bash
tests/servers.sh                                   # the server-backed tests
FRESHKEY_IT_NO_KIND=1 tests/servers.sh             # without the kind cluster
tests/servers.sh uv run pytest -q tests/x.py       # any command, with the servers up
```

Library CI runs it on every change that touches a connector, the server tests or `specs/`. A connector whose contract kit passes there is `emulated` (see [docs/connectors/README.md](docs/connectors/README.md#support-tiers)).

## Checking a real installation

Two commands check an installation against the real platforms, so a new connector can be tried on your own account:

- `freshkey doctor [--json]` signs in to every configured plugin and asks each platform whether this identity holds the grants the plugin needs. It is read-only.
- `freshkey selftest --store <name> [--env <env>] --yes` runs the store contract against throwaway secrets it creates and deletes in that store. It writes, so it needs `--yes` (or a terminal to confirm).

## Changes that need a proposal first

Changes to the registry schema, the journal record format or a plugin protocol start as a short written proposal in an issue. The journal format never changes incompatibly: journals written by earlier releases stay readable.

## Security issues

Do not open a public issue for a vulnerability. Follow [SECURITY.md](SECURITY.md).
