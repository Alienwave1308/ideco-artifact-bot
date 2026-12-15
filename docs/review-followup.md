# Review corrections, governed answers and polling

This continues the offline two-phase protocol in
[jira-review-protocol.md](jira-review-protocol.md). No live Jira client,
corporate account, SSO integration or server deployment is included.
Apply migration 008 after 001–007 with the existing explicit operator
procedure. Runtime connections now require 39 protected tables with forced
RLS. Older migration checksums are unchanged.

## Corrected attachments

An authenticated transport can return a `changes` event with `attachment_id`,
`artifact_hash`, `filename` and `mime`, bound to the exact original request.
The event must first pass the existing actor/phase/version/history checks
and be stored in the immutable event journal. An arbitrary attachment name,
comment instruction or posted file URL cannot substitute for this evidence.

`Corrections(reviews).receive(actor, review_id, event_id)` downloads that
specific attachment, checks its actual hash and creates an idempotent private
upload. Only the original internal employee owner can use this workflow.
Foreign employees, administrators and partner accounts cannot read or adopt
the owner's raw review attachments through this interface. The source
review must be current, live and consistent with the configured policy.

The existing upload checks apply: five-megabyte bound, ten retained uploads,
format/signature/archive/active-content checks, extraction in a separate
bounded process, injection/secret screening and a separate product-data
processing approval. Restarting after upload creation resumes the same
upload; concurrent extraction cannot overwrite a later approval. Native
extraction is not an operating-system sandbox.

The administrator approves a ready upload using the existing upload workflow
and an exact hash/reference. This grants processing permission, not access
to the owner's raw text and not approval for publication. The owner then
calls `accept(actor, correction_id, expected_hash)` or uses **Принять текст и
перепроверить** on the review page. Acceptance atomically creates a new
immutable material version and separate job, records provenance and retains
the Jira review requirement. A repeated acceptance returns the same job.
Cancelled, expired, changed or inaccessible reviews cannot create a new
version. The previous material's delivery is invalidated immediately by the
version change.

Only extracted text enters the new draft, with the original brief, product,
release and source selection. The incoming Office/PDF is never published
or substituted for the generated artifact. Generation is seeded with the
new text; fact checking, structured review, content Jira review, branded
rendering, design checks and final Jira review run again on the new version.
The usual bounded correction passes and release conditions still apply.

Files with images, charts, missing OCR, dynamic fields or other extraction
warnings remain quarantined. No visual content is silently marked checked.
Use the upload preview to assess the extracted text. This implementation
does not preserve incoming slide layouts, images or handwritten markup;
visual-aware correction ingestion remains a later integration. It does not
remove the requirement for an official presentation master.

## Expert answers and RAG

A stored human `answer` event referencing an existing reviewer question can
be proposed with an exact product, product release and timezone-aware expiry
(at most 366 days). The proposal retains the external expert identity,
question, answer, original source snapshot and synthetic provenance.
Source versions/hashes and owner scope are checked before proposal.
Empty answers, suspicious instruction/secret text and recursive grounding
through earlier generated expert cards are refused.

A separate internal `methodology_owner` must approve the exact proposal
hash and supply an approval reference. The proposer cannot self-approve;
being an administrator alone does not grant this role. The approver must
also have current independent access to every original source. Proposals
and approvals are immutable; revocation is explicit and audited. Review
agreement, product-data classification and knowledge approval remain
separate decisions.

Approved cards are private to the original employee and organization and
match both product and product release exactly. This is intentionally not
a global corporate knowledge publication mechanism. Expiry, revocation,
membership changes, source reclassification/hash/version changes or a
quarantined originating review prevent their use. Knowledge readers and
approvers cannot use this screen to bypass source ACLs.

Only the approved **answer** becomes retrieval evidence; the question stays
in provenance and the UI because a question can itself assert an incorrect
fact. Scoped BM25 retrieval merges eligible cards with the normal sources.
The snapshot records product/release and synthetic provenance and checks
them again before execution and delivery. A test answer retains its marker
and blocks pipeline execution before model dispatch. Changing a marker in
a snapshot fails validation. Provider disclosure policy and the exact
source/version/hash allowlist continue to apply to every additional source;
knowledge approval alone does not authorize sending it to a model provider.

`Brief.product_release` is optional and appears in the local brief form.
An empty release selects no expert cards. Previously stored job request
fingerprints are preserved when the new field is empty. Source material
revision numbers and product release identifiers remain distinct.

## Polling and recovery

`ReviewPoller(reviews, interval_seconds=60).run_once()` performs one bounded
tick. It claims a due task using a PostgreSQL lease and `SKIP LOCKED`, resolves
the current job owner and calls the existing authenticated coordinator.
Polling times, fencing token and failure count survive process restarts.
Only a current token can commit an observation or finish a tick; an expired
claim can be reclaimed. An observation that started before a newer poll
committed cannot overwrite it.

The default sixty-second interval is a development value, not an agreed
reviewer SLA. Transport failures preserve pending state, clear old approval
and use exponential delay up to one hour. Work is bounded to one task per
tick. Cancellation/expired or changed memberships prevent resumption;
review deadlines are enforced even if no earlier timeout sweep ran. Waiting
does not hold a material worker lease or create paid model calls. Polling
does not submit product answers or approvals on someone's behalf.

The local application can explicitly start polling with
`WebConfig(review_polling_enabled=True, review_poll_interval_seconds=60)`
and a configured **synthetic** review transport. It refuses to enable this
local background path for a real transport. The loop stops with application
shutdown. Default configuration starts no review polling. A production
poller still requires approved account/protocol/egress/timeout/rate settings
and operational supervision; this change does not install an autostart
service or touch a server.

## Local UI and API

An explicitly configured review service now selects Jira review for new jobs
created through that local app. Existing documents that already require it
retain the requirement on edits. There is no client switch to disable it.
The unconfigured default and legacy bot runtime are unchanged.

- Job pages show the two review phases and links for internal owners.
- `/reviews/{id}` shows saved questions, answers, exact version, remarks,
  correction quarantine state and a manual poll action. It is not a public
  issue viewer. The original owner and current source access are required.
- **Проверить исправленный файл** imports a bound correction into quarantine;
  **Принять текст и перепроверить** appears only after processing approval.
- A human answer can be proposed for knowledge with product/release/expiry.
  `/expert-knowledge` separates proposals, approval and revocation. Role and
  hash checks are server-side, irrespective of button visibility.

Owner-scoped endpoints under `/api/reviews`, `/api/corrections` and
`/api/expert-knowledge` use the existing server session, exact Origin, CSRF,
bounded JSON and safe error responses. Reads have no remote side effects;
mutations require POST. Templates autoescape comments and source text;
JavaScript does not turn them into HTML. No arbitrary download URLs, worker
credentials or actor IDs are accepted from the browser.

## Checks and boundaries

```bash
.venv/bin/python -m pytest -q tests/postgres/test_review_followup.py \
  --require-postgres
.venv/bin/python -m pytest -q --require-postgres
node --check web/static/app.js
```

Checks use artificial remote events and a disposable local PostgreSQL.
They cover actual TXT/DOCX extraction, idempotent correction adoption,
hash/ownership/injection/expiry failures, new-version rechecking, expert
approval/scope/source revocation/expiry/immutability, synthetic-source
dispatch blocking, UI isolation/escaping/CSRF, schedule/backoff and lease
recovery. They do not measure real reviewer quality or prove live Jira
compatibility. External reviewer spending, real identities and account
scopes, classification policy, official templates and production isolation
remain acceptance requirements.
