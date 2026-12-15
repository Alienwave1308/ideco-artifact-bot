# Uploads, user data and operational preparation

Implemented for the isolated local/staging path in release/2.0. Legacy bot wiring is intentionally unchanged. Production identities, agent delivery, retention agreement and network/process isolation still require integration and acceptance.

## Private uploads

The web accepts raw TXT (UTF-8), DOCX, PPTX and PDF at `POST /api/uploads`, with an exact MIME/extension/signature allowlist, `X-Filename` (UTF-8 percent-encoded) and existing authenticated Origin/CSRF checks. The ASGI layer caps this path at 5,000,000 bytes; other JSON requests retain the 65,536-byte cap. Original filenames never become filesystem paths. Invalid formats are refused before storage; parser failures or suspicious/lossy input remain rejected/quarantined. No public original-file download is exposed.

ZIP validation bounds entries (500), individual parts (2 MB), total uncompressed bytes (20 MB) and compression ratio (100), and refuses duplicates, traversal, encrypted/symlink entries, macros, active/embedded objects, DTD/entities and external relationships. Text extraction runs in a separate process with an empty temporary working directory, a minimal credential-free environment, no parser network APIs, CPU/wall/output bounds and a Linux address-space limit. PDF actions/forms/attachments are refused. XML is read without extracting archive paths to disk.

DOCX body paragraphs/tables and ancillary text are preserved; PPTX follows presentation order and includes tables/notes; PDF extraction is bounded to 100 pages. Empty/scanned pages, images/charts and unresolved dynamic fields require review; failed extraction and text beyond 50,000 characters block use instead of truncating silently. This is text extraction, not OCR or a guarantee of visual/semantic fidelity for every Office/PDF feature. Native parser process limits are **not an OS sandbox**: container/egress isolation must be exercised before a real untrusted-file pilot; Docker remains unavailable locally.

Uploads are private to the exact user/org/authz version, with current membership checked on every operation. Raw bytes/text are unavailable to application SQL. At most ten unpurged blobs per identity are permitted, including expired ones, to bound accumulation until explicit retention cleanup. Local demo expiry is 24 hours; production retention/limits need owner agreement. Expired files cannot be previewed or attached. Cleanup defaults to dry-run and is not automatically scheduled or exposed as a destructive web action.

A clean extraction is `ready`, not approved. An internal administrator must attest product-only processing with the exact original SHA-256 and a recorded approval reference. The classification operation returns no private content. Quarantined/rejected files cannot be waived through this endpoint. Only then may the owner attach the file to a review job. Extracted text is copied into an immutable draft; a deduplicated upload ID/hash event is committed with job creation. The upload is never automatically added to RAG or treated as an authoritative source. Draft/job retention is separate from upload expiry; removing an expired upload does not erase the already submitted draft. The pipeline's source evidence, data policy, budget and final checks remain mandatory.

## Preferences and feedback

`GET/PUT /api/preferences` supports only typed tone, language, audience and output format. Writes use optimistic revision and current membership; a stale revision conflicts. New jobs snapshot settings in their brief, and explicit job fields override defaults. Settings do not alter global agent instructions, permissions or existing briefs.

`GET/POST /api/jobs/{id}/feedback` is owner-scoped, bounded (20 records/job), idempotent and optionally bound to a real version belonging to that job. Comments are escaped/displayed as data, and never injected into prompts or methodology automatically. A positive rating does not approve a material, release it or mutate a check receipt. Feedback and preferences have forced RLS.

## Read-only migration planning

```sh
.venv/bin/python -m operations.legacy_migration \
  --sqlite /approved/private/frozen-catalog.sqlite \
  --files-root /approved/private/files \
  --dataset-id 11111111-1111-4111-8111-111111111111 \
  --output /approved/private/migration-report.json
```

The CLI is dry-run only. Choose a stable reviewed dataset UUID, not the example UUID for real imports. It opens SQLite read-only with trusted schema disabled, refuses pending WAL or a changed source, bounds batches, verifies files inside the explicit root without symlinks, and hashes raw text/files. The report contains counts, hashes, excluded inactive counts and safe issue codes; it omits names, content, credentials and legacy channel IDs. Active artifacts and knowledge documents have different deterministic namespaces. Missing/oversized/outside-root files block applying the complete plan. Original inactive entries are counted as excluded; there is no silent claim of full history migration.

`apply_plan(operator_connection, actor, plan, expected_hash)` is an explicit staging-only library operation requiring a separate privileged migration-operator connection and a current internal admin. Runtime `ideco_core` gains **no source-write permissions**. The target database must be explicitly named ideco_test_*, ideco_demo_* or ideco_staging_*. All rows are imported in one transaction, with source versions/text, retained original file bytes/hash and per-entry idempotency records. Imported classification is always `unclassified`, lifecycle `draft`; no legacy Telegram/MAX identity or publication approval is inferred. Repeating the same entries is safe; a changed imported entry requires an explicit reviewed version-migration strategy. No production import, file rewrite or cutover was performed.

Before real migration: inventory the actual schema/files, create and verify an operator backup, freeze or reconcile legacy writes, approve identity/classification mappings, run a fresh dry-run, compare counts/hashes, and rehearse cutover/recovery in staging. The current tool does not silently remap production paths or replace a newer catalogue with an old snapshot.

## Operations and recovery

`/health/live` reports API process availability. `/health/ready` probes the restricted DB and, when this process has an enabled worker, requires a heartbeat within 120 seconds. It returns a generic 503 on failure. Infrastructure readiness is not model/SSO/product-release approval. The local worker records heartbeats around work; stale/running leases remain governed by existing fencing/recovery rules.

`GET /api/admin/operations` and the admin page show aggregate job states, expired leases, uncertain provider calls, current accounts at 80% of spending plus reservations, fresh workers and expired uploads pending cleanup. They expose no prompts, source content or provider credentials. This is an application snapshot, not an installed external alert/backup-monitoring service. Existing outbox and reconciliation preserve uncertain spending; the new checks do not blindly retry paid work.

`operations.recovery.dump/restore` rehearses pg_dump/pg_restore only over an explicit local Unix socket to disposable or named staging DBs. Backups have new private destination files and a SHA-256/size manifest. Restore requires matching integrity and an empty target, never uses `--clean`, and returns schema versions/counts for comparison. Operator credentials are separate; passwords are not passed in argv or printed. Tests execute a real dump/restore into a fresh temporary PostgreSQL database and compare source hashes. Actual staging recovery, RPO/RTO, encryption, backup placement/retention, external monitoring and production runbooks still require the infrastructure owner. No production backup or restore is implied.
