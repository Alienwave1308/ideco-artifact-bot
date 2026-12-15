"""Reviewer attachments enter the same private quarantine as other uploads."""

from hashlib import sha256
from datetime import datetime, timezone
from uuid import UUID, uuid4

from agents.contracts import Draft, Section, Brief
from core.coordination import transaction, require_actor, event
from core.contracts import OrganizationKind
from core.errors import AccessDenied
from core.files.service import Uploads
from core.jobs.runtime import JobConflict, lock_job
from core.pipeline.store import PipelineStore, decode
from core.pipeline.guards import screen
from integrations.jira.contracts import ReviewEvent


def owned_review(reviews, conn, actor, review_id, *, current=True):
    require_actor(conn, actor)
    if actor.organization_kind is not OrganizationKind.IDECO:
        raise AccessDenied()
    task = conn.execute("SELECT * FROM ideco.jira_review_tasks WHERE id=%s", (review_id,)).fetchone()
    if task is None:
        raise AccessDenied()
    reviews.space.queue.get(actor, task["job_id"])
    if current:
        job, run = reviews._current(conn, actor, task["job_id"], task["version_id"])
        if (
            job["cancel_requested"]
            or task["state"] in {"quarantined", "cancelled", "expired"}
            or task["deadline"] <= datetime.now(timezone.utc)
            or task["policy_hash"] != reviews.policy.digest
            or task["synthetic"] != reviews.transport.synthetic
        ):
            raise JobConflict("Review is no longer available")
    else:
        run = conn.execute("SELECT * FROM ideco.pipeline_runs WHERE job_id=%s", (task["job_id"],)).fetchone()
    return task, run


def saved_event(conn, review_id, event_id, kind):
    row = conn.execute("SELECT payload FROM ideco.jira_review_events WHERE review_id=%s AND event_id=%s", (review_id, event_id)).fetchone()
    if row is None:
        raise AccessDenied()
    item = decode(ReviewEvent, row["payload"])
    if item.kind != kind:
        raise JobConflict("Wrong review event kind")
    return item


class Corrections:
    def __init__(self, reviews):
        self.reviews, self.space = reviews, reviews.space
        self.uploads = Uploads(self.space)

    def receive(self, actor, review_id, event_id):
        review_id = UUID(str(review_id))
        with transaction(self.space.core) as conn:
            owned_review(self.reviews, conn, actor, review_id)
        self.reviews.poll(actor, review_id)
        with transaction(self.space.core) as conn:
            task, run = owned_review(self.reviews, conn, actor, review_id)
            item = saved_event(conn, review_id, event_id, "changes")
            if not all((item.attachment_id, item.artifact_hash, item.filename, item.mime)):
                raise JobConflict("Correction requires a bound attachment")
            if task["state"] != "needs_revision":
                raise JobConflict("Revision was not requested")
            conn.execute(
                "INSERT INTO ideco.jira_corrections(id,review_id,event_id,upload_id) VALUES(%s,%s,%s,%s) ON CONFLICT(review_id,event_id) DO NOTHING",
                (uuid4(), review_id, event_id, uuid4()),
            )
            record = conn.execute("SELECT * FROM ideco.jira_corrections WHERE review_id=%s AND event_id=%s", (review_id, event_id)).fetchone()
        data = self.reviews.transport.attachment(task["issue_id"], item.attachment_id)
        if len(data) > 5000000 or sha256(data).hexdigest() != item.artifact_hash:
            raise JobConflict("Correction attachment changed")
        with transaction(self.space.core) as conn:
            owned_review(self.reviews, conn, actor, review_id)
        upload = self.uploads.create(actor, item.filename, item.mime, data, _upload_id=record["upload_id"])
        return {"id": str(record["id"]), "upload": upload}

    def accept(self, actor, ident, expected_hash):
        ident = UUID(str(ident))
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            correction = conn.execute("SELECT * FROM ideco.jira_corrections WHERE id=%s", (ident,)).fetchone()
            if correction is None:
                raise AccessDenied()
            task, run = owned_review(self.reviews, conn, actor, correction["review_id"], current=False)
            # Match poll/receive lock order: job before correction/upload.
            lock_job(conn, task["job_id"])
            correction = conn.execute("SELECT * FROM ideco.jira_corrections WHERE id=%s FOR UPDATE", (ident,)).fetchone()
            upload = self.uploads._owned(conn, actor, correction["upload_id"])
            if upload["sha256"] != expected_hash:
                raise JobConflict("Correction hash changed")
            if correction["job_id"]:
                return {"job_id": str(correction["job_id"])}
            task, run = owned_review(self.reviews, conn, actor, correction["review_id"])
            if (
                upload["state"] != "approved"
                or not upload["approval_ref"]
                or sha256(bytes(upload["data"])).hexdigest() != upload["sha256"]
            ):
                raise JobConflict("Correction requires product-data approval")
            text, digest = upload["extracted_text"], upload["sha256"]
            screen(text, outbound=True)
            if len(text) > 30000:
                raise JobConflict("Correction text exceeds material input bound")
            # Rebuild from extracted text; never publish the incoming Office/PDF.
            lines = tuple(text[i:i+4000] for i in range(0, len(text), 4000))
            draft = Draft(title="Материал после ревью", sections=(Section(title="Исправленный текст", paragraphs=lines),))
            previous = self.space.queue.get(actor, task["job_id"])
            version = conn.execute("SELECT number FROM ideco.pipeline_versions WHERE id=%s", (task["version_id"],)).fetchone()
            job, _ = PipelineStore(self.space).create(
                actor, decode(Brief, run["brief"]), previous.request.source_ids,
                f"jira-correction:{ident}", seed=draft, document_id=run["document_id"],
                expected_version=version["number"], jira_review=True,
                input_reference={"upload_id": str(correction["upload_id"]), "sha256": digest},
                _connection=conn,
            )
            conn.execute("UPDATE ideco.jira_corrections SET job_id=%s WHERE id=%s", (job.id, ident))
            event(conn, job.id, "review_correction_accepted", f"correction:{ident}",
                  {"review_id": str(task["id"]), "event_id": correction["event_id"], "sha256": digest})
            return {"job_id": str(job.id)}
