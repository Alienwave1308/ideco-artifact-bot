# Offline Jira review protocol

This is a candidate machine contract and an offline implementation, not a
verified description of a corporate Jira installation. No live Jira client,
credentials, webhooks or account provisioning is included. The public
examples use artificial identifiers and documents. The follow-up in
[review-followup.md](review-followup.md) adds corrected-file quarantine,
governed expert answers, a local review screen and an optional synthetic
polling loop; it supersedes the corresponding preparation-only limits below.

## Composition

Apply migrations 001–008 with the existing explicit operator procedure.
Migration 007 adds coordinator-only, forced-RLS review tasks and immutable
event history; 008 adds correction provenance, expert knowledge and polling
leases. Runtime role validation now checks all 39 protected tables.
Earlier migration files are unchanged.

```python
from dataclasses import replace
from core.reviews.jira import JiraReviews
from integrations.jira.contracts import ReviewPolicy
from integrations.jira.fake import FakeJira

policy = ReviewPolicy(
    project_key="TEST",
    label="review-test",
    done_status="done-id",
    reviewer_ids=("reviewer",),
    approver_ids=("product",),
)
remote = FakeJira()
reviews = JiraReviews(space, remote, policy)
pipeline.config = replace(pipeline.config, jira_reviews=reviews)
# At trusted job creation, not from an untrusted request body:
# pipeline.store.create(actor, brief, source_ids, key, jira_review=True)
```

Existing creation paths default to the previous workflow. Selecting
`jira_review=True` opts a new document into the offline review workflow. It
is persisted, included in request idempotency, immutable for that run, and
inherited by edits to that document. Removing the configured adapter then
blocks execution/delivery rather than dropping the requirement. There is no
browser/channel switch for opting out. This block does not activate Jira in
the deployed service or migrate previously created jobs into the new policy.

## Workflow

The existing fact and structured review stages remain mandatory. A content
review is requested before each candidate version is rendered; a final
review is requested at the delivery gate after rendering, design inspection
and bounded correction passes. Separate issues are correlated with the job,
immutable material version and phase. A content submission contains the
structured draft JSON bytes. A final submission binds both the editable
Office file and the PDF bytes, as well as the draft digest.

The coordinator persists the request, exact input bytes, policy digest,
synthetic flag and deadline **before** calling the transport. `submit` must
reconcile its stable correlation ID, including an outcome lost after issue
creation. An implementation that merely retries Jira issue creation is not
compatible. All transport calls occur outside database transactions.

Waiting leaves the existing job in `blocked/jira_review_pending`, clears its
worker lease, and does not create model calls or reserve budget capacity.
Call `reviews.list(actor, job_id)` to find tasks and
`reviews.poll(actor, review_id)` to observe an artificial Jira snapshot.
An approved phase queues only its own waiting step; unrelated failures are
not resumed. Existing bounded queue resumption rules still apply. The
integrator must schedule polling and timeout sweeps; methods do not start a
daemon. Cancellation prevents resumption; obsolete material versions are
cancelled on the next poll and cannot satisfy the delivery gate.

`FakeJira.append`, `result_attachments` and `set_status` drive offline
scenarios. Recreating `JiraReviews` preserves requests and event history in
PostgreSQL; the fake remote is a separate in-memory system double, not a
persistent Jira server. End-to-end examples are in
`tests/postgres/test_jira_review.py`.

## Event and result rules

The authenticated transport supplies the issue identity, project, label,
status ID, exact request binding and a complete ordered event history.
Allowed actions are `question`, `answer`, `review_pass`, `approve`, `changes`
and `reject`. Question IDs and event IDs are stable; sequences are contiguous
and bounded to 500. Changed/deleted history, duplicate IDs, foreign bindings
and unknown fields are rejected. The coordinator stores only validated
events; invalid observations quarantine the task.

Only configured reviewers can ask questions or pass review. Only separately
configured product approvers can answer or approve. All questions must be
answered, followed by a new reviewer pass and human approval of the same
attachment IDs and exact Office/PDF hashes. New questions revoke the prior
pass and approval. `changes` requires a new material version; `reject` and
`changes` cannot be overturned by appending an approval to the same task.

A Done status and a filename containing `final` do not confer approval.
The coordinator downloads the specific result attachments and checks their
actual bytes against the submitted hashes. A reviewer-edited file is not
silently substituted: it must enter a separately validated new version and
repeat fact/review/render/design checks. Corrected-file quarantine and
governed expert answers are implemented in [review-followup.md](review-followup.md).

Freshness defaults to 300 seconds and the task deadline to 24 hours; these
are bounded development settings, not a production SLA. Missing, stale,
expired, quarantined or synthetic evidence blocks delivery. Both phases
must match the current version and configured policy. Delivery also keeps
all existing source, membership, fact, review, renderer and artifact checks.
`FakeJira.synthetic` is true: completing every fake approval never releases
an artifact to a partner.

## Trust boundary and remaining live work

Comment text is untrusted data. It is screened and never parsed into tools,
system instructions, tenant scopes, release flags or methodology changes.
Answers are stored as scoped review evidence; they do not train or modify
RAG automatically. Screening is heuristic and does not prove a text benign.
Capability separation and exact result bindings provide the primary boundary.

The coordinator DB role is trusted and must never be given to reviewers or
channel users. Raw files/comments are not readable through the app DB role.
Every poll rechecks owner membership, current candidate version and source
ACL/hash before submission. No new public HTTP endpoint is added.

A live transport still needs: approved service account and project scopes;
exact issue type/template/label/status mapping; verified reviewer and human
account IDs; authenticated control-event origin (never author fields copied
from comment text); stable create/reconcile protocol; complete paginated
history with edit/delete detection; bounded streaming attachment downloads;
network timeout/rate limits and allowed destination; outbound-data approval;
scheduled polling/reconciliation and cancellation handling. Revocations in
Jira are known only after polling; the freshness window bounds but does not
eliminate this gap. Production release needs an agreed freshness policy.

Costs of an external review service are not inferred from comments and are
not counted as this application's model usage. A separately agreed usage
receipt/budget contract is required before enabling a paid reviewer. No
external model, Jira or messaging API is called by these tests.

## Checks

```bash
.venv/bin/python -m pytest -q tests/contract/test_jira_contracts.py \
  tests/postgres/test_jira_review.py --require-postgres
.venv/bin/python -m pytest -q --require-postgres
```

Tests cover both phases, persisted waiting/restart and uncertain submission,
questions/answers, separate human approval, content/Office/PDF binding,
replay/reordering/history edits, foreign issues/projects/labels, prompt
injection, cancellation, timeouts, version edits, revoked access, policy
drift, immutable evidence and app-role isolation. They exercise synthetic
remote events, not live Jira compatibility or the quality of a product
reviewer.
