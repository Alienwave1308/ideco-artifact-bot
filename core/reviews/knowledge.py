"""Expert answers are scoped, independently approved evidence, never instructions."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from core.contracts import SourceDocument, SourceMetadata, MaterialResource, Lifecycle, Visibility, Role
from core.coordination import transaction, require_actor, canonical, event
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict
from core.methodology import Methodology
from core.pipeline.guards import screen
from core.pipeline.store import decode
from core.rag.contracts import Snapshot
from core.rag.service import ScopedRetriever
from core.reviews.corrections import owned_review, saved_event
from integrations.jira.contracts import ReviewEvent


class ExpertKnowledge:
    def __init__(self, reviews_or_space):
        self.reviews = reviews_or_space if hasattr(reviews_or_space, "transport") else None
        self.space = self.reviews.space if self.reviews else reviews_or_space

    def propose(self, actor, review_id, event_id, *, product, product_release, valid_until):
        if self.reviews is None:
            raise ValueError("Configured review service required")
        if not (isinstance(product, str) and 1 <= len(product.strip()) <= 150
                and isinstance(product_release, str) and 1 <= len(product_release.strip()) <= 100
                and isinstance(valid_until, datetime) and valid_until.tzinfo
                and datetime.now(timezone.utc) < valid_until <= datetime.now(timezone.utc)+timedelta(days=366)):
            raise ValueError("Exact product/release and bounded expiry required")
        with transaction(self.space.core) as conn:
            task, run = owned_review(self.reviews, conn, actor, review_id)
            reply = saved_event(conn, review_id, event_id, "answer")
            question = saved_event(conn, review_id, reply.question_id, "question")
            screen(question.text + "\n" + reply.text, outbound=True)
            if not reply.text.strip():
                raise ValueError("Expert answer required")
            snapshot = decode(Snapshot, run["snapshot"])
            # Only original published sources can ground a card; no recursive
            # chains of generated answers that could launder their own evidence.
            ScopedRetriever(self.space.knowledge(actor)).validate(
                actor, snapshot.model_copy(update={"product": "", "product_release": ""})
            )
            payload = {
                "product": product.strip(), "product_release": product_release.strip(),
                "valid_until": valid_until.astimezone(timezone.utc).isoformat(),
                "question": question.text, "answer": reply.text, "expert_id": reply.actor_id,
                "snapshot": snapshot.model_dump(mode="json"), "synthetic": task["synthetic"],
            }
            digest = sha256(canonical(payload).encode()).hexdigest()
            conn.execute(
                "INSERT INTO ideco.expert_knowledge(id,review_id,event_id,user_id,organization_id,authz_version,payload,content_hash) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(review_id,event_id) DO NOTHING",
                (uuid4(), review_id, event_id, actor.user_id, actor.organization_id, actor.authz_version, Jsonb(payload), digest),
            )
            row = conn.execute("SELECT id,content_hash FROM ideco.expert_knowledge WHERE review_id=%s AND event_id=%s", (review_id, event_id)).fetchone()
            if row["content_hash"] != digest:
                raise JobConflict("Expert proposal already exists with different scope")
            return {"id": str(row["id"]), "content_hash": digest}

    def list(self, actor):
        with transaction(self.space.core) as conn:
            Methodology.authorize(conn, actor)
            rows = conn.execute(
                "SELECT * FROM ideco.expert_knowledge WHERE organization_id=%s AND (user_id=%s OR %s) ORDER BY created_at DESC LIMIT 100",
                (actor.organization_id, actor.user_id, Role.METHODOLOGY_OWNER in actor.roles),
            ).fetchall()
        result = []
        for r in rows:
            try:
                self._sources(actor, r["payload"])
            except AccessDenied:
                continue
            result.append({"id": str(r["id"]), "content_hash": r["content_hash"], "approved": bool(r["approved_at"]),
                           "revoked": bool(r["revoked_at"]), "payload": r["payload"]})
        return result

    def _sources(self, actor, payload):
        snapshot = decode(Snapshot, payload["snapshot"])
        original = self.space.knowledge(actor).get_many(actor, tuple(dict.fromkeys(c.source_id for c in snapshot.chunks)))
        if {(d.resource.id, d.resource.version, d.content_sha256) for d in original} != {(c.source_id, c.version, c.source_hash) for c in snapshot.chunks}:
            raise AccessDenied()

    def approve(self, actor, ident, expected_hash, reference):
        if not 1 <= len(reference.strip()) <= 500:
            raise ValueError("Approval reference required")
        with transaction(self.space.core) as conn:
            Methodology.authorize(conn, actor, approve=True)
            row = conn.execute("SELECT * FROM ideco.expert_knowledge WHERE id=%s AND organization_id=%s FOR UPDATE", (ident, actor.organization_id)).fetchone()
            if row is None or row["user_id"] == actor.user_id:
                raise AccessDenied()
            if row["content_hash"] != expected_hash or row["approved_at"] or row["revoked_at"]:
                raise JobConflict("Expert proposal cannot be approved")
            payload = row["payload"]
            if datetime.fromisoformat(payload["valid_until"]) <= datetime.now(timezone.utc):
                raise JobConflict("Expert proposal expired")
            # Approver must independently have access to every original source.
            self._sources(actor, payload)
            conn.execute("UPDATE ideco.expert_knowledge SET approver_id=%s,approved_at=clock_timestamp(),approval_ref=%s WHERE id=%s", (actor.user_id, reference, ident))
            event(conn, ident, "expert_knowledge_approved", f"expert-approve:{ident}", {"content_hash": expected_hash})

    def revoke(self, actor, ident, reference):
        if not 1 <= len(reference.strip()) <= 500:
            raise ValueError("Revocation reference required")
        with transaction(self.space.core) as conn:
            Methodology.authorize(conn, actor, approve=True)
            row = conn.execute("SELECT * FROM ideco.expert_knowledge WHERE id=%s AND organization_id=%s FOR UPDATE", (ident, actor.organization_id)).fetchone()
            if row is None:
                raise AccessDenied()
            if not row["revoked_at"]:
                conn.execute("UPDATE ideco.expert_knowledge SET revoked_at=clock_timestamp(),revoke_ref=%s WHERE id=%s", (reference, ident))
                event(conn, ident, "expert_knowledge_revoked", f"expert-revoke:{ident}",
                      {"reference": reference, "actor_id": str(actor.user_id)})

    def documents(self, actor, product, product_release):
        if not product or not product_release:
            return []
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            rows = conn.execute(
                """SELECT k.*,r.state FROM ideco.expert_knowledge k JOIN ideco.jira_review_tasks r ON r.id=k.review_id
                WHERE k.user_id=%s AND k.organization_id=%s AND k.authz_version=%s
                AND k.approved_at IS NOT NULL AND k.revoked_at IS NULL
                AND k.payload->>'product'=%s AND k.payload->>'product_release'=%s LIMIT 16""",
                (actor.user_id, actor.organization_id, actor.authz_version, product, product_release),
            ).fetchall()
        result = []
        for row in rows:
            payload = row["payload"]
            if (row["state"] == "quarantined" or datetime.fromisoformat(payload["valid_until"]) <= datetime.now(timezone.utc)
                or sha256(canonical(payload).encode()).hexdigest() != row["content_hash"]):
                continue
            try:
                snapshot = decode(Snapshot, payload["snapshot"])
                ScopedRetriever(self.space.knowledge(actor)).validate(
                    actor, snapshot.model_copy(update={"product": "", "product_release": ""})
                )
            except AccessDenied:
                continue
            # A question can itself contain an incorrect claim. Only the
            # independently approved answer becomes retrieval evidence.
            content = payload["answer"]
            result.append(SourceDocument(
                resource=MaterialResource(id=row["id"], organization_id=actor.organization_id,
                                          organization_kind=actor.organization_kind, owner_id=actor.user_id,
                                          visibility=Visibility.PRIVATE_USER, status=Lifecycle.APPROVED),
                title=f"{product} · {product_release} · ответ эксперта", content=content,
                content_sha256=sha256(content.encode()).hexdigest(), synthetic=payload["synthetic"],
            ))
        return result


class ExpertContext:
    def __init__(self, space, actor, product, product_release):
        self.space, self.actor = space, actor
        self.base = space.knowledge(actor)
        self.product, self.product_release = product, product_release

    def cards(self, actor):
        if actor != self.actor:
            raise AccessDenied()
        return ExpertKnowledge(self.space).documents(actor, self.product, self.product_release)

    @property
    def supplement_ids(self):
        return tuple(d.resource.id for d in self.cards(self.actor))

    def search(self, actor, query):
        cards = self.cards(actor)
        return self.base.search(actor, query) + [SourceMetadata(**d.model_dump(exclude={"content"})) for d in cards if query.casefold() in d.title.casefold()]

    def get_many(self, actor, ids):
        cards = {d.resource.id: d for d in self.cards(actor)}
        originals = {d.resource.id: d for d in self.base.get_many(actor, tuple(i for i in ids if i not in cards))}
        return [(cards | originals)[i] for i in ids]


def knowledge_for(space, actor, product="", product_release=""):
    return ExpertContext(space, actor, product, product_release)
