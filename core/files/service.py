from hashlib import sha256
from uuid import uuid4
from psycopg.types.json import Jsonb
from core.coordination import transaction, require_actor, event
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict
from core.pipeline.guards import screen, UnsafeInput
from core.files.validation import validate, UploadRejected
from core.files.extraction import extract


class Uploads:
    def __init__(self, space, *, retention_seconds=86400):
        if not 60 <= retention_seconds <= 2592000:
            raise ValueError("Explicit bounded retention required")
        self.space, self.ttl = space, retention_seconds

    def _owned(self, conn, actor, upload_id):
        require_actor(conn, actor)
        row = conn.execute(
            "SELECT * FROM ideco.user_uploads WHERE id=%s AND user_id=%s AND organization_id=%s AND authz_version=%s AND expires_at>clock_timestamp() FOR UPDATE",
            (upload_id, actor.user_id, actor.organization_id, actor.authz_version),
        ).fetchone()
        if row is None:
            raise AccessDenied()
        return row

    @staticmethod
    def view(row):
        from zoneinfo import ZoneInfo

        result = {
            key: row[key] for key in ["filename", "mime", "sha256", "state", "reasons"]
        }
        result["id"] = str(row["id"])
        for key in ["created_at", "expires_at"]:
            result[key] = row[key].astimezone(ZoneInfo("Asia/Novosibirsk")).isoformat()
        return result

    def create(self, actor, filename, mime, data, *, _upload_id=None):
        # Reserve one of ten private slots before expensive parsing; a crash
        # leaves a visible quarantined record, never an approved input.
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"uploads:{actor.organization_id}:{actor.user_id}",),
            )
            old = None
            if _upload_id is not None:
                old = conn.execute(
                    "SELECT id FROM ideco.user_uploads WHERE id=%s", (_upload_id,)
                ).fetchone()
                if old:
                    old = self._owned(conn, actor, _upload_id)
                    if (old["filename"], old["mime"], old["sha256"]) != (
                        filename, mime, sha256(data).hexdigest()
                    ):
                        raise JobConflict("Upload idempotency mismatch")
                    if old["reasons"] != ["extraction_pending"]:
                        return self.view(old)
            count = conn.execute(
                "SELECT count(*) AS n FROM ideco.user_uploads WHERE user_id=%s AND organization_id=%s AND data IS NOT NULL",
                (actor.user_id, actor.organization_id),
            ).fetchone()["n"]
            if count >= 10 and old is None:
                raise JobConflict("Upload quota exceeded")
            kind = validate(filename, mime, data)
            ident = _upload_id or uuid4()
            conn.execute(
                "INSERT INTO ideco.user_uploads(id,user_id,organization_id,authz_version,filename,mime,sha256,data,state,reasons,expires_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'quarantined',%s,clock_timestamp()+make_interval(secs=>%s)) ON CONFLICT(id) DO NOTHING",
                (
                    ident,
                    actor.user_id,
                    actor.organization_id,
                    actor.authz_version,
                    filename,
                    mime,
                    sha256(data).hexdigest(),
                    data,
                    Jsonb(["extraction_pending"]),
                    self.ttl,
                ),
            )
        try:
            result = extract(kind, data)
            reasons = list(result["warnings"])
            try:
                screen(result["text"], outbound=True)
            except UnsafeInput:
                reasons.append("content_requires_security_review")
            text = result["text"]
            state = "quarantined" if reasons else "ready"
        except UploadRejected:
            state, reasons, text = "rejected", ["extraction_failed"], None
        with transaction(self.space.core) as conn:
            row = self._owned(conn, actor, ident)
            if row["state"] != "quarantined" or row["reasons"] != ["extraction_pending"]:
                # Another extractor may already have completed, and an admin
                # may have approved it. Never overwrite that later decision.
                return self.view(row)
            row = conn.execute(
                "UPDATE ideco.user_uploads SET state=%s,reasons=%s,extracted_text=%s WHERE id=%s RETURNING *",
                (state, Jsonb(reasons), text, ident),
            ).fetchone()
            event(
                conn,
                ident,
                "upload_checked",
                f"upload:{ident}",
                {"state": state, "sha256": row["sha256"]},
            )
            return self.view(row)

    def list(self, actor):
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            rows = conn.execute(
                "SELECT id,filename,mime,sha256,state,reasons,created_at,expires_at FROM ideco.user_uploads WHERE user_id=%s AND organization_id=%s AND authz_version=%s AND expires_at>clock_timestamp() ORDER BY created_at DESC LIMIT 10",
                (actor.user_id, actor.organization_id, actor.authz_version),
            ).fetchall()
            return [self.view(row) for row in rows]

    def get(self, actor, upload_id):
        with transaction(self.space.core) as conn:
            row = self._owned(conn, actor, upload_id)
            return self.view(row) | {"text": row["extracted_text"]}

    def approve(self, actor, upload_id, expected_hash, reference):
        if not 1 <= len(reference.strip()) <= 500:
            raise ValueError("Approval reference required")
        with transaction(self.space.core) as conn:
            require_actor(conn, actor, admin=True)
            row = conn.execute(
                "SELECT id,state,sha256,reasons FROM ideco.user_uploads WHERE id=%s AND expires_at>clock_timestamp() FOR UPDATE",
                (upload_id,),
            ).fetchone()
            if row is None:
                raise AccessDenied()
            # Classification approval does not grant administrator access to text.
            if (
                row["state"] != "ready"
                or row["sha256"] != expected_hash
                or row["reasons"]
            ):
                raise JobConflict("Upload cannot be approved")
            conn.execute(
                "UPDATE ideco.user_uploads SET state='approved',approval_ref=%s WHERE id=%s",
                (reference, upload_id),
            )
            event(
                conn,
                upload_id,
                "upload_product_data_approved",
                f"upload-approval:{upload_id}",
                {
                    "sha256": expected_hash,
                    "reference": reference,
                    "approver": str(actor.user_id),
                },
            )

    def for_processing(self, actor, upload_id):
        with transaction(self.space.core) as conn:
            row = self._owned(conn, actor, upload_id)
            if (
                row["state"] != "approved"
                or not row["approval_ref"]
                or row["sha256"] != sha256(bytes(row["data"])).hexdigest()
            ):
                raise JobConflict("Upload requires product-data approval")
            screen(row["extracted_text"], outbound=True)
            return row["extracted_text"], row["sha256"]
