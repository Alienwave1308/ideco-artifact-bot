# Release 2.0 — development branch

This branch contains the next version of the service. It is not a deployed or accepted production release.

## Review correction and knowledge workflow

Migration 008 adds correction provenance, independently approved expert knowledge and persisted polling leases/schedules. Internal owners can quarantine a reviewer-bound attachment, explicitly adopt its approved extracted text as a new immutable version and repeat the complete checking pipeline. Expert answers require separate methodology-owner approval and are scoped by employee/product/release/expiry; synthetic knowledge blocks model dispatch. Review and knowledge screens inherit the local session/Origin/CSRF and source boundaries. An opt-in background loop accepts only the configured synthetic transport. Images/incomplete extraction remain quarantined, incoming layouts are not preserved, and no live service or legacy runtime is switched. See [review-followup.md](review-followup.md).

## Offline two-phase Jira review

An opt-in, persisted review workflow now requests content review before rendering and final product review of the exact Office/PDF files before delivery. The coordinator handles questions, separate human approval, idempotent submission, waiting without a worker lease, version/hash binding and immutable event history. Migration 007 extends forced RLS; older migrations are unchanged. Only a synthetic transport is provided, and synthetic evidence cannot authorize delivery. Live Jira, service-account permissions, event protocol acceptance, polling daemon, external reviewer usage accounting and revised-file ingestion remain integration work. Existing web/channel creation paths and legacy runtime are not switched. See [jira-review-protocol.md](jira-review-protocol.md) for composition, limits and tests.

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

## Local web demonstrator

Run from this checkout:

```bash
.venv/bin/python -m pip install -r requirements-dev.lock
.venv/bin/python -m web.demo
```

Open <http://127.0.0.1:8765>. Choose one of the synthetic employee, partner or administrator profiles. The browser workspace supports creating a job with scoped source selection, status/result/cancellation, personal/organization budget views, administrator limits/tariff versions and explicit billing reconciliation/resumption. The UI uses server-rendered Jinja templates and local CSS/JavaScript with no external assets or frontend build.

The launcher requires PostgreSQL server tools (`IDECO_PG_BIN` can select their bin directory). It provisions **only** its own private cluster/database, seeds synthetic identities/documents/pricing, and binds HTTP to `127.0.0.1`. PostgreSQL listens on a private Unix socket with TCP disabled. It does not read the legacy bot configuration, provider keys or existing DSNs; the dedicated CLI clears inherited libpq defaults. Persistent demo state is stored in `.local-web/` **beside** the repository, outside the Git checkout. On shutdown it stops its PostgreSQL process and retains data; relaunching preserves jobs, settled usage, results and sessions. It refuses to use an unmarked existing directory or an already-running cluster. Stop with Ctrl+C. There is no system service or autostart.

The synthetic worker exercises the real PostgreSQL queue/ledger and privately saves a clearly marked, unreviewed **test** result. It echoes the brief and selected source titles, without model inference. Demo token counts and rates are synthetic. Saved result delivery rechecks current owner membership, source ACLs and original source version/hash; reclassification blocks delivery. It is not a publication API or a substitute for the supplied agents.

`003_local_web.sql` adds server-side sessions and immutable demo result snapshots with forced RLS. The application role cannot read either table. Session cookies contain an opaque high-entropy identifier; only its hash is stored for lookup. Cookies are HttpOnly/SameSite Strict with a one-hour server expiry and server-side logout/revocation. HTTP cookies intentionally lack Secure **only for this loopback HTTP demonstration**. Mutations require the exact configured Origin, JSON and a synchronizer CSRF token (login uses exact Origin). Host and actual client address are checked; proxy identity headers are not trusted. Requests are bounded to 64 KiB, user text is HTML-escaped, and protected responses use no-store/CSP. API responses omit worker/dispatch tokens. The app factory defaults to refusing startup; enabling this demo requires explicit local configuration and an isolated `ideco_demo_` database (`ideco_test_` is reserved for tests).

Main API routes: `/api/session`, `/api/sources`, `/api/jobs`, `/api/jobs/{id}`, `/api/jobs/{id}/cancel`, `/api/jobs/{id}/result`, `/api/budget`; administrator-only routes under `/api/admin` handle limits, tariff registration, reconciliation and separate job resume. Session identity, organization and role are always resolved on the server. Creation accepts only task kind, brief and source IDs, plus an `Idempotency-Key` header. The list shows the latest fifty own jobs. No worker credential/lease endpoints are exposed.

This executable is a **local demonstrator**, not production authentication. It deliberately permits switching synthetic profiles on the same computer. Do not tunnel it, expose it through a proxy or point it at real data. Production requires SSO/partner identity integration, HTTPS cookies, edge/rate controls, real worker/provider integration and review/publication gates. File uploads, notifications and the supplied real agents remain unimplemented; the durable pipeline runtime and provider transport are described below.

## Shared Ideco design profile

The website uses the supplied `ideco-brand-style` 1.0 palette, original logo assets and local Manrope fonts. `web/static/brand/tokens.json` is the shared profile; `tokens.css` exposes its colors to CSS. The full incoming archive, skill and corporate letter template remain outside the public checkout. Selected runtime logos and font files include their notices/OFL licenses. No global skill/font installation or CDN font requests are required.

`branding.profile.artifact_guidance()` provides the versioned profile and SHA-256 to future artifact/agent adapters, covering HTML, PDF, DOCX, PPTX and graphics. `branding.artifacts.build_docx()` and `build_pptx()` create new branded **drafts** from structured `Section` text. They apply the supplied logo, Open Sans/Manrope, palette, alignment and profile metadata; they do not generate or verify product claims. DOCX overrides Office theme font substitutions; PPTX measures glyph widths and paginates long content instead of truncating it. Formal letters require a trusted server-selected template path, preserving its headers/footers. Never accept arbitrary client template paths.

The existing presentation merge preserves source layouts/masters. The supplied package contains no official PPTX master: the new draft layout does not replace that dependency. Artifact builders are also called by the gated pipeline; Office/PDF downloads require current successful checks. Design compliance never grants publication approval. Editable Office files reference font names; configure the renderer with the supplied local fonts and verify PDF/rendered output before delivery. PDF rendering is implemented by the pipeline; graphics generation remains a separate integration.

## Durable material pipeline

The local CLI now uses a durable stage engine instead of demo echo for new jobs. Scoped BM25 RAG, separate generation/fact/review/revision bindings, immutable drafts and check receipts, bounded correction passes, real Office/PDF design inspection and a version-bound delivery gate are implemented. The web UI adds structured briefs, block editing, version history, check reports and guarded downloads. Migration 004 adds pipeline storage with forced RLS and coordinator-only raw payload access; migrations 001–003 are unchanged.

Defaults block missing agents, unapproved outbound data and final release. The Anthropic transport and explicit operator composition are implemented, but no corporate key or real supplied agents were used. Tests use synthetic provider answers and corpus; one integration path renders real DOCX/PDF locally. Prompt-injection screening supplements capability and permission boundaries; it is not a universal detector. The official presentation master, positioning, supplied agents/evaluations, SSO and production isolation remain outstanding. See [pipeline-runtime.md](pipeline-runtime.md) for the architecture, setup contract and acceptance limits.

Validation for this pipeline block: **295 tests passed**, including **128 PostgreSQL tests**, on the final local tree. JavaScript syntax, staged whitespace and installed dependency consistency were also checked. No paid provider request or production migration/deployment was performed.

## Acceptance and isolation preparation

`evaluation/fixtures/content-v1.json` adds a versioned synthetic gold set, with an offline scorer that binds dataset/manifest hashes, rejects ambiguous submissions, reports coverage/provenance/leakage and never grants release approval. Expanded tests exercise benign text, injection entry points, strict agent capabilities, malicious review findings and real Cyrillic/long-content Office/PDF rendering. These tests are not a benchmark of supplied agents.

`ContainerRenderer` and `deploy/renderer/` prepare a digest-pinned, non-root/no-network/read-only renderer with bounded resources, input/output/time and daemon-side cleanup. Docker is unavailable locally: command/protocol/native checks do not claim a container run. The adapter is opt-in and blocks unbundled private templates. `deploy/ci/verify.yml` prepares offline PostgreSQL/native-renderer CI. GitHub rejected activation because the current OAuth connection lacks workflow scope; no CI run occurred. An authorized repository owner can install this reviewed template into .github/workflows. No secrets or private source briefs are included in build context. See [integration-readiness.md](integration-readiness.md) for handover/activation criteria and remaining external dependencies.

Validation for acceptance preparation: **360 tests passed**, including **132 PostgreSQL tests**. Native Office/PDF checks executed; container image execution and remote CI are separate checks. No real model benchmark, paid call or production change was performed.

## Uploads, feedback, migration and operations

Migration 005 adds private upload quarantine, user preferences/feedback, staging import receipts and worker heartbeats with forced RLS. The web provides bounded file upload/preview and explicit processing approval, whitelisted personal settings, private idempotent feedback, liveness/readiness and admin operational aggregates. Review jobs can use explicitly approved owned uploads without adding them to RAG. SQLite dry-run/staging import and a real disposable PostgreSQL backup/restore rehearsal are implemented; runtime source-write privileges are unchanged. See [uploads-userdata-operations.md](uploads-userdata-operations.md) for limits and remaining production requirements. Legacy bots remain outside this block.

Validation for this block: **391 tests passed**, including **148 PostgreSQL tests**. Real synthetic dump/restore, source-hash comparison and TXT/DOCX/PPTX/PDF extraction executed. Browser checks confirmed preference/feedback persistence and the upload page; the native file chooser continuation failed, so browser upload completion is not claimed (HTTP upload tests passed). Production, paid APIs and legacy channel paths were not changed.

## Offline channel and integration preparation

Migration 006 prepares namespaced channel links, single-use sender-bound challenges, idempotent/rate-limited channel jobs, methodology governance and private Outline snapshots. New Telegram/MAX handlers use the common kernel and delivery gates, with explicit verified bot identities and injected clients. Outline is read-only and snapshots remain quarantined. Local web adds channel linking and methodology proposal/approval/selection. No real service was connected, no webhook was registered and no existing bot runtime was switched. Legacy main/handlers remain unchanged and retain their prior paths until a separately reviewed cutover. See [prepared-integrations.md](prepared-integrations.md) for scope, commands, boundaries and activation prerequisites; deploy/integrations.example.json contains no credentials and is disabled.

Validation for prepared integrations: **425 tests passed**, including **161 PostgreSQL tests**; fake SDK/HTTP contracts, shared-scope delivery and revocation, linking replay/namespace/rate checks, governance and snapshot quarantine passed. JavaScript syntax, whitespace and installed dependencies checked. No credentials were obtained, no real messaging/Outline call occurred and no server/cutover was performed.

## Reproducible browser acceptance stand

[deploy/rehearsal/](../deploy/rehearsal/README.md) provides an explicit loopback-only
synthetic launcher with private PostgreSQL, separate controllable worker and
persistent fictional Jira events/attachments. It accepts no corporate keys or
foreign DSN. A recovery command restores into a new disposable database and
compares every application table and remote file; it never overwrites its source.

Browser acceptance exercised reviewer questions/answers, correction quarantine,
exact-hash administrative processing approval, adoption as version 2, both review
phases, actual native Office/PDF inspection and final release refusal. Worker and
whole-stand restarts preserved the workflow. Cancellation survived restart;
revocation rejected both the existing session and repeat login, while the admin
profile remained usable after restart. A regression test covers composition after
revocation. The stand uses fictional data and deterministic synthetic agents;
these results establish workflow behavior, not real-agent quality or SSO.

The native backup/restore rehearsal matched all 40 tables, including artifact and
upload bytes, review history and billing records, plus the synthetic Jira store.
The digest-pinned renderer is opt-in. Docker/Podman are absent locally, so OCI
build/execution and production isolation remain unverified. No production service,
paid model, corporate Jira, Outline or messenger was accessed.

Validation for this stand: **483 tests passed**, including **214 PostgreSQL
tests**, with PostgreSQL required and no skips. JavaScript and shell syntax,
staged whitespace and installed dependency consistency were checked. Browser
and real process/recovery checks described above are separate from pytest.

## Understandable job states and bounded failure drills

Web job cards and the workspace now distinguish reviewer waiting/questions,
corrections, configuration, quarantine, budget/capacity pauses, reconciliation and
technical errors, with a specific next action. Sequential polling notices stage
and review changes while the queue status stays unchanged, and preserves unsaved
form input. Technical queue enums, access control and release gates are retained.
Budget refusals now pause before dispatch instead of becoming generic failed jobs.

Local drills cover duplicate submissions, six workers/two owners, contention for
the last budget reservation, three separate-process worker termination points,
a truly killed hung renderer process and concurrent review-event replay.
See [job-status-resilience.md](job-status-resilience.md) for reproduction and limits.
These synthetic checks do not establish production capacity or real-agent quality.

Validation for this block: **506 tests passed**, including **223 PostgreSQL tests**,
with PostgreSQL required and no skips. The bounded 12-job/6-worker local drill
finished in 6.723 seconds on this run; that number includes synthetic stage work
and is not a production capacity estimate. JavaScript syntax, staged whitespace
and installed dependency consistency were checked. Browser checks separately
confirmed automatic review-state updates and preservation of unsaved input.

## Existing-user administration, mobile use and service notifications

Migration 009 adds immutable access audit, a narrow administrator-only membership
mutation function and coordinator-only notification delivery state. Runtime core
has no direct identity-write grant. Existing membership role changes/block/revoke
use optimistic versions, invalidate old sessions/links/jobs and preserve unresolved
API charges. Self-change and partner elevation are denied. No identities are
provisioned, no corporate permissions changed and no SSO integration is implied.

The new access/delivery pages and mobile/keyboard changes were inspected at 320,
390, 768 and 1280px in browser viewports. A table-label positioning defect causing
page overflow was reproduced and fixed. Synthetic notification delivery uses only
a persistent private local inbox with stable keys, leases, bounded retry/redrive
and fixed content; no live sender or automatic notification loop is enabled.
See [access-notifications-mobile.md](access-notifications-mobile.md) for boundaries,
commands and remaining corporate acceptance requirements.

Validation: **530 tests passed**, including **247 PostgreSQL tests**, no skips.
Migration upgrade/checksum/restore, access/CSRF/revocation/audit, worker termination,
notification deduplication/backoff and app-role denial passed. JS syntax, staged
whitespace and installed dependencies checked. Browser checks separately confirmed
mobile creation/cancellation, input preservation, partner denial, keyboard
skip-to-main/Enter submission and access audit. Physical devices, production,
SSO/real agents/channels and OCI isolation remain outside this local result.
