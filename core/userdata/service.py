from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4
from pydantic import Field
from psycopg.types.json import Jsonb
from core.contracts import Contract
from core.coordination import transaction, require_actor, canonical, event
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict
from core.pipeline.guards import screen


class Preferences(Contract):
    tone: Literal["neutral", "formal", "concise"] = "neutral"
    language: Literal["ru", "en"] = "ru"
    output_format: Literal["docx", "pptx"] = "docx"
    audience: str = Field(default="", max_length=300)


class Feedback(Contract):
    rating: Literal["useful", "needs_work"]
    category: Literal["fact", "design", "style", "other"]
    comment: str = Field(default="", max_length=2000)
    version_id: UUID | None = None


class UserData:
    def __init__(self, space):
        self.space = space

    def preferences(self, actor):
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            row = conn.execute(
                "SELECT revision,settings FROM ideco.user_preferences WHERE user_id=%s AND organization_id=%s AND authz_version=%s",
                (actor.user_id, actor.organization_id, actor.authz_version),
            ).fetchone()
            return {
                "revision": row["revision"] if row else 0,
                "settings": (
                    row["settings"] if row else Preferences().model_dump(mode="json")
                ),
            }

    def save_preferences(self, actor, settings, expected_revision):
        if not isinstance(settings, Preferences) or expected_revision < 0:
            raise ValueError("Validated preferences required")
        screen(settings.audience, outbound=True)
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            row = (
                conn.execute(
                    "INSERT INTO ideco.user_preferences(user_id,organization_id,authz_version,revision,settings) SELECT %s,%s,%s,1,%s WHERE %s=0 ON CONFLICT(user_id,organization_id,authz_version) DO UPDATE SET revision=ideco.user_preferences.revision+1,settings=EXCLUDED.settings WHERE ideco.user_preferences.revision=%s RETURNING revision",
                    (
                        actor.user_id,
                        actor.organization_id,
                        actor.authz_version,
                        Jsonb(settings.model_dump(mode="json")),
                        expected_revision,
                        expected_revision,
                    ),
                ).fetchone()
                if expected_revision == 0
                else conn.execute(
                    "UPDATE ideco.user_preferences SET revision=revision+1,settings=%s WHERE user_id=%s AND organization_id=%s AND authz_version=%s AND revision=%s RETURNING revision",
                    (
                        Jsonb(settings.model_dump(mode="json")),
                        actor.user_id,
                        actor.organization_id,
                        actor.authz_version,
                        expected_revision,
                    ),
                ).fetchone()
            )
            if row is None:
                raise JobConflict("Preferences changed; reload")
            return {
                "revision": row["revision"],
                "settings": settings.model_dump(mode="json"),
            }

    def feedback(self, actor, job_id):
        self.space.queue.get(actor, job_id)
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            rows = conn.execute(
                "SELECT id,payload FROM ideco.user_feedback WHERE user_id=%s AND organization_id=%s AND authz_version=%s AND job_id=%s ORDER BY created_at DESC LIMIT 20",
                (actor.user_id, actor.organization_id, actor.authz_version, job_id),
            ).fetchall()
            return [dict(id=str(row["id"]), **row["payload"]) for row in rows]

    def save_feedback(self, actor, job_id, body, key):
        if not isinstance(body, Feedback) or not 1 <= len(key) <= 128:
            raise ValueError("Validated feedback required")
        self.space.queue.get(actor, job_id)
        payload = body.model_dump(mode="json")
        fingerprint = sha256(
            canonical({"job_id": str(job_id), "payload": payload}).encode()
        ).hexdigest()
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"feedback:{actor.organization_id}:{actor.user_id}:{key}",),
            )
            conn.execute("SELECT id FROM ideco.jobs WHERE id=%s FOR UPDATE", (job_id,))
            old = conn.execute(
                "SELECT id,fingerprint FROM ideco.user_feedback WHERE user_id=%s AND organization_id=%s AND authz_version=%s AND idempotency_key=%s",
                (actor.user_id, actor.organization_id, actor.authz_version, key),
            ).fetchone()
            if old:
                if old["fingerprint"] != fingerprint:
                    raise JobConflict("Idempotency key changed")
                return str(old["id"])
            if (
                body.version_id is not None
                and not conn.execute(
                    "SELECT 1 FROM ideco.pipeline_versions WHERE id=%s AND job_id=%s",
                    (body.version_id, job_id),
                ).fetchone()
            ):
                raise AccessDenied()
            if (
                conn.execute(
                    "SELECT count(*) AS n FROM ideco.user_feedback WHERE job_id=%s",
                    (job_id,),
                ).fetchone()["n"]
                >= 20
            ):
                raise JobConflict("Feedback limit reached")
            ident = uuid4()
            conn.execute(
                "INSERT INTO ideco.user_feedback(id,user_id,organization_id,authz_version,job_id,version_id,payload,idempotency_key,fingerprint) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    ident,
                    actor.user_id,
                    actor.organization_id,
                    actor.authz_version,
                    job_id,
                    body.version_id,
                    Jsonb(payload),
                    key,
                    fingerprint,
                ),
            )
            event(
                conn,
                job_id,
                "user_feedback_saved",
                f"feedback:{ident}",
                {"feedback_id": str(ident)},
            )
            return str(ident)
