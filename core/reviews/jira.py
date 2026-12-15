"""Durable review coordinator. Transport controls are distinct from comment text.

No live transport is shipped. Remote calls are outside DB transactions; a stable,
persisted correlation ID must be reconciled by any future live implementation.
"""

from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4

from psycopg.types.json import Jsonb
from pydantic import ValidationError

from core.coordination import transaction, require_actor, event, job_principal
from core.errors import AccessDenied
from core.finance import has_open_calls
from core.jobs.runtime import lock_lease, lock_job, LeaseLost
from core.pipeline.guards import screen, UnsafeInput
from core.pipeline.store import decode
from core.rag.contracts import Snapshot
from core.rag.service import ScopedRetriever
from integrations.jira.contracts import ReviewRequest, ReviewPolicy, IssueSnapshot


class ReviewPending(RuntimeError):
    pass


class ReviewInvalid(RuntimeError):
    pass


def _view(row):
    keys = ("id", "job_id", "version_id", "phase", "issue_id", "state", "deadline")
    return {key: row[key] for key in keys}


class JiraReviews:
    def __init__(self, space, transport, policy):
        self.space, self.transport = space, transport
        self.policy = ReviewPolicy.model_validate(policy.model_dump())

    def _current(self, conn, actor, job_id, version_id=None):
        require_actor(conn, actor)
        job = lock_job(conn, job_id)
        if job_principal(conn, job) != actor:
            raise AccessDenied()
        row = conn.execute(
            """SELECT r.*,d.current_version,v.number,v.body_hash FROM ideco.pipeline_runs r
            JOIN ideco.pipeline_documents d ON d.id=r.document_id
            JOIN ideco.pipeline_versions v ON v.id=r.candidate_id
            WHERE r.job_id=%s""",
            (job_id,),
        ).fetchone()
        if row is None:
            raise AccessDenied()
        if version_id is not None and row["candidate_id"] != version_id:
            raise ReviewInvalid("review_version_changed")
        if row["number"] != row["current_version"]:
            raise ReviewInvalid("review_version_changed")
        return job, row

    def list(self, actor, job_id):
        self.space.queue.get(actor, job_id)
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            rows = conn.execute(
                "SELECT * FROM ideco.jira_review_tasks WHERE job_id=%s ORDER BY created_at,id",
                (job_id,),
            ).fetchall()
            return [_view(row) for row in rows]

    def detail(self, actor, review_id):
        from core.reviews.corrections import owned_review
        from core.reviews.knowledge import knowledge_for
        from core.files.service import Uploads

        with transaction(self.space.core) as conn:
            task, run = owned_review(self, conn, actor, review_id, current=False)
            records = conn.execute(
                "SELECT payload FROM ideco.jira_review_events WHERE review_id=%s ORDER BY sequence",
                (review_id,),
            ).fetchall()
            corrections = conn.execute(
                "SELECT id,upload_id,job_id FROM ideco.jira_corrections WHERE review_id=%s",
                (review_id,),
            ).fetchall()
            version = conn.execute(
                "SELECT number FROM ideco.pipeline_versions WHERE id=%s", (task["version_id"],)
            ).fetchone()
        snapshot = decode(Snapshot, run["snapshot"])
        ScopedRetriever(knowledge_for(self.space, actor, snapshot.product, snapshot.product_release)).validate(actor, snapshot)
        files = []
        for correction in corrections:
            try:
                upload = Uploads(self.space).get(actor, correction["upload_id"])
            except AccessDenied:
                continue
            files.append({"id": str(correction["id"]), "upload": {k: v for k, v in upload.items() if k != "text"},
                          "job_id": str(correction["job_id"]) if correction["job_id"] else None})
        return _view(task) | {"events": [r["payload"] for r in records], "corrections": files,
                              "version_number": version["number"],
                              "product": run["brief"].get("product", ""),
                              "product_release": run["brief"].get("product_release", "")}

    def ensure(self, lease, phase, data, pdf=None):
        if len(data) > 10000000 or (pdf is not None and len(pdf) > 20000000):
            raise ReviewInvalid("review_file_too_large")
        with transaction(self.space.core) as conn:
            job, _ = lock_lease(conn, lease)
            if has_open_calls(conn, job["id"]):
                raise ReviewInvalid("review_unsettled_calls")
            _, run = self._current(conn, lease.principal, lease.job_id)
            if not run["jira_review"]:
                raise ReviewInvalid("review_not_requested")
            req = ReviewRequest(
                correlation_id=uuid4(),
                job_id=lease.job_id,
                version_id=run["candidate_id"],
                phase=phase,
                body_hash=run["body_hash"],
                artifact_hash=sha256(data).hexdigest(),
                pdf_hash=sha256(pdf).hexdigest() if pdf is not None else None,
            )
            row = conn.execute(
                "SELECT * FROM ideco.jira_review_tasks WHERE job_id=%s AND version_id=%s AND phase=%s",
                (lease.job_id, run["candidate_id"], phase),
            ).fetchone()
            if row is None:
                conn.execute(
                    """INSERT INTO ideco.jira_review_tasks(id,job_id,version_id,phase,request,policy_hash,data,pdf,synthetic,deadline)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+make_interval(secs=>%s))""",
                    (
                        req.correlation_id, lease.job_id, req.version_id, phase,
                        Jsonb(req.model_dump(mode="json")), self.policy.digest,
                        data, pdf, self.transport.synthetic, self.policy.timeout_seconds,
                    ),
                )
                ident = req.correlation_id
                event(
                    conn, lease.job_id, "jira_review_requested", f"jira-request:{ident}",
                    {"review_id": str(ident), "phase": phase, "version_id": str(req.version_id)},
                )
            else:
                original = decode(ReviewRequest, row["request"])
                if original.model_copy(update={"correlation_id": req.correlation_id}) != req:
                    raise ReviewInvalid("review_file_changed")
                ident = row["id"]
        result = self.poll(lease.principal, ident)
        if result["state"] != "approved":
            if result["state"] in {"quarantined", "expired", "cancelled", "rejected", "needs_revision"}:
                raise ReviewInvalid("jira_review_" + result["state"])
            raise ReviewPending("jira_review_pending")
        return ident

    def _fetch(self, row):
        req = decode(ReviewRequest, row["request"])
        issue_id = row["issue_id"] or self.transport.submit(
            req, self.policy, bytes(row["data"]),
            bytes(row["pdf"]) if row["pdf"] is not None else None,
        )
        snapshot = IssueSnapshot.model_validate(self.transport.snapshot(issue_id).model_dump())
        if (
            snapshot.issue_id, snapshot.project_key, snapshot.label, snapshot.request
        ) != (issue_id, self.policy.project_key, self.policy.label, req):
            raise ReviewInvalid("review_issue_mismatch")
        state = self._reduce(snapshot, req)
        return snapshot, state

    def _reduce(self, snapshot, req):
        questions, seen = set(), set()
        passed, approved = None, False
        terminal = None
        for sequence, item in enumerate(snapshot.events, 1):
            if item.sequence != sequence or item.id in seen or item.request != req:
                raise ReviewInvalid("review_event_binding")
            seen.add(item.id)
            screen(item.text)
            reviewer = item.actor_id in self.policy.reviewer_ids
            human = item.actor_id in self.policy.approver_ids
            if item.kind in {"question", "changes", "review_pass"} and not reviewer:
                raise ReviewInvalid("review_actor_not_allowed")
            if item.kind in {"answer", "approve"} and not human:
                raise ReviewInvalid("review_actor_not_allowed")
            if item.kind == "reject" and not (human or reviewer):
                raise ReviewInvalid("review_actor_not_allowed")
            if terminal:
                raise ReviewInvalid("review_after_terminal_decision")
            if item.kind == "question":
                questions.add(item.id)
                passed, approved = None, False
            elif item.kind == "answer":
                if item.question_id not in questions:
                    raise ReviewInvalid("review_unknown_question")
                questions.remove(item.question_id)
            elif item.kind in {"changes", "reject"}:
                terminal = "needs_revision" if item.kind == "changes" else "rejected"
                passed, approved = None, False
            elif item.kind in {"review_pass", "approve"}:
                if (
                    questions
                    or item.artifact_hash != req.artifact_hash
                    or item.pdf_hash != req.pdf_hash
                    or not item.attachment_id
                ):
                    raise ReviewInvalid("review_unbound_result")
                if (req.phase == "final") != bool(item.pdf_attachment_id):
                    raise ReviewInvalid("review_pdf_missing")
                binding = (item.attachment_id, item.pdf_attachment_id)
                if item.kind == "review_pass":
                    passed, approved = binding, False
                elif passed != binding:
                    raise ReviewInvalid("review_not_passed")
                else:
                    approved = True
        if terminal:
            return terminal
        if approved:
            # Hash actual bytes fetched from this exact issue, never filename metadata.
            content = self.transport.attachment(snapshot.issue_id, passed[0])
            if len(content) > 10000000 or sha256(content).hexdigest() != req.artifact_hash:
                raise ReviewInvalid("review_attachment_changed")
            if req.pdf_hash:
                pdf = self.transport.attachment(snapshot.issue_id, passed[1])
                if len(pdf) > 20000000 or sha256(pdf).hexdigest() != req.pdf_hash:
                    raise ReviewInvalid("review_pdf_changed")
            if snapshot.status_id == self.policy.done_status:
                return "approved"
        return "needs_input" if questions else "pending"

    def poll(self, actor, review_id, *, _poll_token=None):
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            row = conn.execute(
                "SELECT * FROM ideco.jira_review_tasks WHERE id=%s", (review_id,)
            ).fetchone()
            if row is None:
                raise AccessDenied()
            if _poll_token is not None and (
                row["poll_token"] != _poll_token
                or row["poll_until"] <= datetime.now(timezone.utc)
            ):
                raise LeaseLost("Review polling lease lost")
            self.space.queue.get(actor, row["job_id"])
            try:
                job, run = self._current(conn, actor, row["job_id"], row["version_id"])
                invalid = job["cancel_requested"] or job["status"] == "cancelled"
            except ReviewInvalid:
                invalid, run = True, None
            state = "cancelled" if invalid else None
            if state is None and row["deadline"] <= datetime.now(timezone.utc):
                state = "expired"
            if state is None and (
                row["policy_hash"] != self.policy.digest
                or row["synthetic"] != self.transport.synthetic
            ):
                state = "quarantined"
            if state is None and row["state"] in {"quarantined", "expired", "cancelled"}:
                state = row["state"]
            if state is not None:
                conn.execute(
                    "UPDATE ideco.jira_review_tasks SET state=%s,checked_at=NULL WHERE id=%s",
                    (state, review_id),
                )
                return _view(row | {"state": state})
        # Revalidate approved source ACL/hash before even a synthetic upload.
        from core.reviews.knowledge import knowledge_for

        source_snapshot = decode(Snapshot, run["snapshot"])
        ScopedRetriever(knowledge_for(
            self.space, actor, source_snapshot.product, source_snapshot.product_release
        )).validate(actor, source_snapshot)
        snapshot = None
        transport_error = False
        try:
            snapshot, state = self._fetch(row)
        except (ReviewInvalid, UnsafeInput, ValidationError, KeyError, ValueError):
            state = "quarantined"
        except (OSError, TimeoutError):
            # No automatic retry and no old approval after an uncertain observation.
            state = "pending"
            transport_error = True
        with transaction(self.space.core) as conn:
            job, _ = self._current(conn, actor, row["job_id"], row["version_id"])
            current = conn.execute(
                "SELECT * FROM ideco.jira_review_tasks WHERE id=%s FOR UPDATE", (review_id,)
            ).fetchone()
            if _poll_token is not None and (
                current["poll_token"] != _poll_token
                or current["poll_until"] <= datetime.now(timezone.utc)
            ):
                raise LeaseLost("Review polling lease lost")
            if current["checked_at"] != row["checked_at"]:
                return _view(current)  # A newer observation already committed.
            if job["cancel_requested"]:
                state = "cancelled"
            if current["state"] in {"quarantined", "expired", "cancelled"}:
                state = current["state"]
            if snapshot:
                old = conn.execute(
                    "SELECT payload FROM ideco.jira_review_events WHERE review_id=%s ORDER BY sequence",
                    (review_id,),
                ).fetchall()
                payloads = [e.model_dump(mode="json") for e in snapshot.events]
                if len(old) > len(payloads) or any(
                    r["payload"] != payloads[i] for i, r in enumerate(old)
                ):
                    state = "quarantined"
                elif state != "quarantined":
                    for item in snapshot.events[len(old):]:
                        conn.execute(
                            "INSERT INTO ideco.jira_review_events(review_id,sequence,event_id,payload) VALUES(%s,%s,%s,%s)",
                            (review_id, item.sequence, item.id, Jsonb(item.model_dump(mode="json"))),
                        )
                if current["issue_id"] is not None and current["issue_id"] != snapshot.issue_id:
                    state = "quarantined"
            conn.execute(
                "UPDATE ideco.jira_review_tasks SET issue_id=COALESCE(issue_id,%s),state=%s,checked_at=clock_timestamp(),transport_error=%s WHERE id=%s",
                (snapshot.issue_id if snapshot else None, state, transport_error, review_id),
            )
            if state != current["state"]:
                event(
                    conn, row["job_id"], "jira_review_state", f"jira-state:{uuid4()}",
                    {"review_id": str(review_id), "state": state},
                )
            result = _view(current | {
                "issue_id": snapshot.issue_id if snapshot else current["issue_id"],
                "state": state,
            })
        if state == "approved":
            # Only unblock this particular waiting phase, never unrelated failures.
            job = self.space.queue.get(actor, row["job_id"])
            expected = "render_" if row["phase"] == "content" else "gate"
            if job.status.value == "blocked" and any(
                s.status.value == "blocked"
                and s.error_code == "jira_review_pending"
                and s.step_key.startswith(expected)
                for s in job.steps
            ):
                self.space.queue.retry_blocked(actor, row["job_id"])
        return result

    def validate_release(self, actor, job_id, version_id, body_hash, data, pdf):
        with transaction(self.space.core) as conn:
            self._current(conn, actor, job_id, version_id)
            rows = conn.execute(
                "SELECT *,checked_at>clock_timestamp()-make_interval(secs=>%s) AS fresh FROM ideco.jira_review_tasks WHERE job_id=%s AND version_id=%s",
                (self.policy.freshness_seconds, job_id, version_id),
            ).fetchall()
            by_phase = {r["phase"]: r for r in rows}
            if set(by_phase) != {"content", "final"}:
                raise ReviewInvalid("jira_review_incomplete")
            for phase, row in by_phase.items():
                req = decode(ReviewRequest, row["request"])
                if row["deadline"] <= datetime.now(timezone.utc):
                    raise ReviewInvalid("jira_review_expired")
                if (
                    row["state"] != "approved"
                    or not row["fresh"]
                    or row["synthetic"]
                    or self.transport.synthetic
                    or row["policy_hash"] != self.policy.digest
                    or req.body_hash != body_hash
                ):
                    raise ReviewInvalid("jira_review_not_releasable")
                if phase == "final" and (
                    req.artifact_hash != sha256(data).hexdigest()
                    or req.pdf_hash != sha256(pdf).hexdigest()
                ):
                    raise ReviewInvalid("jira_review_file_changed")
