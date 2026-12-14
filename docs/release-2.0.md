# Release 2.0 — development branch

This branch contains the next version of the service. It is not a deployed or accepted production release.

## Foundation

- Channel-independent, validated identity, material, review and usage contracts.
- Deny-by-default material policies, organization boundaries and current-membership checks.
- Scoped knowledge service with classification, version and content-hash checks before delivery.
- Regression coverage for the existing catalogue and presentation builder.
- Fix for duplicate package parts and ambiguous slide layouts when merging PPTX files.
- Telegram credentials are validated at channel startup rather than on catalogue import.
- Outline import uses an environment-provided token and only runs explicitly as a CLI.

The new access layer is not yet wired into the legacy bot handlers. Identity-provider integrations, write-side APIs, budget gateway and durable jobs are separate development steps.

## PostgreSQL read-side foundation

- Explicit, transactional SQL migrations with version checksums and an advisory lock.
- Separate schema owner and restricted application login; no application writes to identities, source publication or review records.
- Persisted users, organizations, memberships, materials, immutable source versions and reviews.
- Forced row-level security on identity, metadata and content tables. Missing scope returns no protected data.
- Transaction-local scope with current membership and authorization version; scope clears on commit and rollback.
- Runtime connections reject privileged logins, privileged role membership, schema/table ownership and disabled RLS.
- Scoped read transactions use READ COMMITTED; membership revocation or reactivation invalidates old authorization versions.
- Bound PostgreSQL adapters implement the existing PrincipalDirectory and KnowledgeRepository interfaces.

RLS context settings are supplied only by trusted server code after authentication. They are not authentication credentials and do not protect against a compromised application executing arbitrary SQL. SSO and messenger identity verification remain separate requirements.

Only the current source version is exposed by this read adapter. Older versions remain stored; a user-facing history API is not implemented.

## Local checks

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.lock
.venv/bin/python -m pytest -q
.venv/bin/python -m pip check
```

The lock file records the tested development environment. The foundation was tested on Python 3.13/macOS. Tests use synthetic documents and temporary databases, without messenger or model-provider credentials.

For all checks, install PostgreSQL server tools (tested with PostgreSQL 17). Set `IDECO_PG_BIN` to their `bin` directory when they are not on PATH:

```bash
.venv/bin/python -m pytest -q --require-postgres
```

PostgreSQL tests create a new cluster under a private temporary directory, listen on a private Unix socket without TCP, and stop/remove the cluster afterwards. They ignore libpq environment defaults and do not connect to existing databases. Without server binaries, ordinary test runs skip PostgreSQL tests; `--require-postgres` makes missing binaries an error and should be used in CI.

`db.migrate.bootstrap_roles(connection)` and `apply_migrations(connection)` are explicit operator entry points for an existing dedicated database. They require a separate administrative connection and do not run on bot startup. The bootstrap does not set production passwords or change authentication rules. Operators must provision database authentication separately. `Database(dsn)` accepts only a restricted `ideco_app` login, never administrative credentials.

No production database was migrated by this branch. The legacy SQLite catalogue remains unchanged.

Removing an embedded credential from the current file does not revoke it or remove it from repository history. Credential rotation and history remediation require the credential owner's action.
