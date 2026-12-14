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

The new access layer is not yet wired into the legacy bot handlers. Identity-provider integrations, publication APIs and channel integration remain separate development steps.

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

`db.migrate.bootstrap_roles(connection)` and `apply_migrations(connection)` are explicit operator entry points for an existing dedicated database. They require a separate administrative connection and do not run on bot startup. The bootstrap does not set production passwords or change authentication rules. Operators must provision database authentication separately. `Database(dsn)` accepts the restricted `ideco_app` login; trusted coordinator processes explicitly use `Database(dsn, role="ideco_core")`. Administrative credentials are rejected. The two runtime roles must not inherit one another.

No production database was migrated by this branch. The legacy SQLite catalogue remains unchanged.

Removing an embedded credential from the current file does not revoke it or remove it from repository history. Credential rotation and history remediation require the credential owner's action.

## API budget and durable jobs

`002_budget_jobs.sql` upgrades the first migration without changing its checksum. It adds persisted jobs/steps, calendar budget periods, accounts, immutable tariff versions and usage records, reservations, private provider outputs and a transactional outbox. Both migrations must be applied before connecting either runtime role.

The `ideco_core` login belongs exclusively to the trusted coordinator. It can manage queue/finance records and read current identities; it has no material-body access. Never give these credentials to an agent, a browser or a channel adapter. `ideco_app` can read only its scoped jobs and finance records and cannot modify them or read cached provider output, worker lease tokens or dispatch receipt tokens. Membership/authz version is rechecked on queue operations and outbound admission. A future authenticated service transport must enforce worker identity; the Python methods are internal service interfaces, not public endpoints.

### Queue

`JobQueue` supports request idempotency per user/organization, ordered steps, concurrent `SKIP LOCKED` leasing, fencing tokens, heartbeat, bounded retries, cancellation and expired-lease recovery. Requests and state survive coordinator restarts. A lease does not authorize completion after cancellation, expiry or membership revocation. Payloads contain source references; a source authorizer is mandatory when creating a job with sources. Consumers must reload and reauthorize actual source content at each step. Technical `succeeded` does not mean fact-check/review approval or permission to publish.

Default bounds are three step attempts, twenty API attempts per job and a sixty-second lease. The trusted caller can explicitly configure bounded alternatives. These are development safeguards, not validated production capacity values. There is no queue worker daemon or authenticated HTTP/channel transport yet.

### Ledger and dispatch

- Configure calendar periods with an explicit IANA timezone and global/user/organization concurrency caps. Missing active periods, tariffs or applicable account limits deny calls. Periods may not overlap. Late usage is charged to the original reservation period.
- Configure a global ceiling and category allocations (`ideco`, `partner`, `reserve`), then applicable user and partner-organization quotas. Category allocations cannot exceed the global ceiling; limits cannot be lowered below spent plus reserved. Only a current internal administrator may configure rates/limits or reconcile expenses. Only an administrator can create a job using a category other than its organization kind, including the testing/reserve category.
- Money uses Decimal USD with twelve decimal places. Rate cards are immutable versions in USD **per token**, with separate input/output/cache-read/cache-write buckets and an optional fixed request charge. Input usage buckets must be disjoint; input bounds cover their total. Reservation estimates use the highest input-bucket price and maximum output charge. No production tariff, quota, timezone or API key is seeded.
- Every applicable account is reserved atomically before dispatch. A transaction-scoped financial advisory lock serializes short ledger changes; job/step locks and account ordering prevent competing admission from overspending. Do not hold database transactions across provider network calls.
- `Gateway` requires an outbound data-policy callback, a configured provider adapter and bounded text inputs. It commits a single-use dispatch receipt before calling the adapter. Adapters must disable automatic paid retries, enforce bounds and reject unpriced operations. The current contract is text-only; search, tool, media and other charges require explicit pricing/adapters before enabling them.
- Actual usage settles all accounts atomically and caches the result privately. Identical repeated settlements charge once. A repeated settled attempt returns its cache after checking the live lease. Reported overruns are still recorded, emit an event and block further admission when limits are exceeded; preflight estimates cannot guarantee an external provider will honor bounds.
- A timeout, cancellation or crash after dispatch retains the reservation and concurrency capacity. Recovery marks the job for reconciliation instead of automatically repeating a possibly charged call. New attempts in that job remain blocked while a dispatched outcome is unresolved. A current administrator supplies a billing evidence reference to settle known usage or release a proven unbilled call, then explicitly resumes the job. A revoked owner causes cancellation rather than resumption. A reconciled bill without the provider reply cannot be returned as a cached generation. Cancellation blocks result delivery but does not erase real costs.
- Threshold events at 80% of spent plus reserved, overruns, job transitions, usage and reconciliation are stored transactionally. Threshold events are deduplicated per account/period. Outbox delivery and administrator notification UI are not connected yet.

Tests use a synthetic provider and real temporary PostgreSQL, including concurrency, idempotency, lease expiry, cancellation, reconciliation, calendar/DST bounds and role isolation. No paid API was called. The gateway is not yet wired into legacy direct-provider calls; those handlers must not be exposed as the new governed service before integration.
