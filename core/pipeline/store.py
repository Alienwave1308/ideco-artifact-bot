from contextlib import nullcontext
from uuid import uuid4, UUID
from psycopg.types.json import Jsonb
from core.contracts import JobRequest, TaskKind, OrganizationKind
from core.coordination import transaction, require_actor, canonical, event
from core.jobs.runtime import lock_lease, JobConflict
from core.errors import AccessDenied
from agents.contracts import Brief, Draft
from core.rag.contracts import Snapshot

STEPS = (
    ("retrieve", "generate")
    + tuple(
        f"{stage}_{i}"
        for i in range(3)
        for stage in ("fact", "review", "render", "design", "revise")
    )
    + ("gate",)
)


def decode(cls, value):
    return cls.model_validate_json(canonical(value))


class PipelineStore:
    def __init__(self, space):
        self.space, self.db = space, space.core

    def _document(self, conn, actor, document_id, *, lock=False):
        require_actor(conn, actor)
        row = conn.execute(
            "SELECT * FROM ideco.pipeline_documents WHERE id=%s"
            + (" FOR UPDATE" if lock else ""),
            (document_id,),
        ).fetchone()
        if row is None or (
            row["user_id"],
            row["organization_id"],
            row["authz_version"],
        ) != (actor.user_id, actor.organization_id, actor.authz_version):
            raise AccessDenied()
        return row

    def create(
        self,
        actor,
        brief,
        source_ids,
        key,
        *,
        seed=None,
        document_id=None,
        expected_version=0,
        task_kind=TaskKind.GENERATE,
        input_reference=None,
        jira_review=False,
        _connection=None,
    ):
        if type(jira_review) is not bool:
            raise ValueError("Explicit Jira review selection required")
        if not isinstance(brief, Brief) or (
            seed is not None and not isinstance(seed, Draft)
        ):
            raise ValueError("Validated material input required")
        from core.pipeline.guards import screen

        screen(brief.description, outbound=True)
        if seed:
            screen(seed.text, outbound=True)
        brief_payload = brief.model_dump(mode="json")
        if not brief.product_release:
            brief_payload.pop("product_release")
        extra = {
            "brief": brief_payload,
            "seed": seed.model_dump(mode="json") if seed else None,
            "document_id": str(document_id) if document_id else None,
            "expected_version": expected_version,
        }
        if input_reference is not None:
            from uuid import UUID
            import re

            if set(input_reference) != {"upload_id", "sha256"} or not re.fullmatch(
                "[0-9a-f]{64}", input_reference["sha256"]
            ):
                raise ValueError("Bounded upload provenance required")
            UUID(input_reference["upload_id"])
            extra["input_reference"] = input_reference
        with (
            transaction(self.db) if _connection is None else nullcontext(_connection)
        ) as conn:
            require_actor(conn, actor)
            if document_id:
                # Editing cannot remove a review requirement already selected
                # for this document. Resolve it before computing idempotency.
                self._document(conn, actor, document_id, lock=True)
                inherited = conn.execute(
                    "SELECT EXISTS(SELECT FROM ideco.pipeline_runs WHERE document_id=%s AND jira_review) AS required",
                    (document_id,),
                ).fetchone()["required"]
                jira_review = jira_review or inherited
            if jira_review:
                # Preserve published idempotency hashes for the old workflow.
                extra["jira_review"] = jira_review
            job = self.space.queue.create(
                actor,
                JobRequest(
                    task_kind=task_kind,
                    brief=brief.description,
                    source_ids=tuple(source_ids),
                ),
                key,
                steps=STEPS,
                max_api_calls=30,
                _connection=conn,
                _fingerprint_extra=extra,
            )
            old = conn.execute(
                "SELECT document_id FROM ideco.pipeline_runs WHERE job_id=%s", (job.id,)
            ).fetchone()
            if old:
                return job, old["document_id"]
            if document_id:
                document = self._document(conn, actor, document_id, lock=True)
                if document["current_version"] != expected_version:
                    raise JobConflict("Material changed; reload before editing")
            else:
                document_id = uuid4()
                conn.execute(
                    "INSERT INTO ideco.pipeline_documents(id,user_id,organization_id,authz_version) VALUES (%s,%s,%s,%s)",
                    (
                        document_id,
                        actor.user_id,
                        actor.organization_id,
                        actor.authz_version,
                    ),
                )
            conn.execute(
                "INSERT INTO ideco.pipeline_runs(job_id,document_id,brief,base_version,seed,jira_review) VALUES (%s,%s,%s,%s,%s,%s)",
                (
                    job.id,
                    document_id,
                    Jsonb(brief.model_dump(mode="json")),
                    expected_version,
                    Jsonb(seed.model_dump(mode="json")) if seed else None,
                    jira_review,
                ),
            )
            if input_reference is not None:
                event(
                    conn,
                    job.id,
                    "upload_attached_to_job",
                    f"job-input:{job.id}",
                    input_reference,
                )
            if seed is not None:
                ident = uuid4()
                number = expected_version + 1
                conn.execute(
                    "INSERT INTO ideco.pipeline_versions(id,document_id,number,job_id,draft,body_hash) VALUES (%s,%s,%s,%s,%s,%s)",
                    (
                        ident,
                        document_id,
                        number,
                        job.id,
                        Jsonb(seed.model_dump(mode="json")),
                        seed.digest,
                    ),
                )
                conn.execute(
                    "UPDATE ideco.pipeline_documents SET current_version=%s WHERE id=%s",
                    (number, document_id),
                )
                conn.execute(
                    "UPDATE ideco.pipeline_runs SET candidate_id=%s WHERE job_id=%s",
                    (ident, job.id),
                )
                event(
                    conn,
                    document_id,
                    "material_edited",
                    f"edit:{ident}",
                    {"version": number, "job_id": str(job.id)},
                )
            return job, document_id

    def run(self, lease):
        with transaction(self.db) as conn:
            lock_lease(conn, lease)
            return conn.execute(
                "SELECT * FROM ideco.pipeline_runs WHERE job_id=%s", (lease.job_id,)
            ).fetchone()

    def snapshot(self, lease, snapshot):
        with transaction(self.db) as conn:
            lock_lease(conn, lease)
            conn.execute(
                "UPDATE ideco.pipeline_runs SET snapshot=%s WHERE job_id=%s",
                (Jsonb(snapshot.model_dump(mode="json")), lease.job_id),
            )

    def candidate(self, run):
        if not run["candidate_id"]:
            return None
        with transaction(self.db) as conn:
            row = conn.execute(
                "SELECT * FROM ideco.pipeline_versions WHERE id=%s",
                (run["candidate_id"],),
            ).fetchone()
            if row is None:
                raise JobConflict("Version unavailable")
            draft = decode(Draft, row["draft"])
            if draft.digest != row["body_hash"]:
                raise JobConflict("Version integrity mismatch")
            return row, draft

    def save_version(self, lease, draft, *, parent=None, _connection=None):
        with (
            transaction(self.db) if _connection is None else nullcontext(_connection)
        ) as conn:
            lock_lease(conn, lease)
            run = conn.execute(
                "SELECT * FROM ideco.pipeline_runs WHERE job_id=%s FOR UPDATE",
                (lease.job_id,),
            ).fetchone()
            document = self._document(
                conn, lease.principal, run["document_id"], lock=True
            )
            expected = run["base_version"]
            if parent:
                expected = conn.execute(
                    "SELECT number FROM ideco.pipeline_versions WHERE id=%s AND document_id=%s",
                    (parent, document["id"]),
                ).fetchone()["number"]
            if document["current_version"] != expected:
                raise JobConflict("A newer material version exists")
            ident = uuid4()
            number = expected + 1
            conn.execute(
                "INSERT INTO ideco.pipeline_versions(id,document_id,number,job_id,draft,body_hash) VALUES (%s,%s,%s,%s,%s,%s)",
                (
                    ident,
                    document["id"],
                    number,
                    lease.job_id,
                    Jsonb(draft.model_dump(mode="json")),
                    draft.digest,
                ),
            )
            conn.execute(
                "UPDATE ideco.pipeline_documents SET current_version=%s WHERE id=%s",
                (number, document["id"]),
            )
            conn.execute(
                "UPDATE ideco.pipeline_runs SET candidate_id=%s,ready_round=NULL WHERE job_id=%s",
                (ident, lease.job_id),
            )
            event(
                conn,
                document["id"],
                "material_version_created",
                f"version:{ident}",
                {
                    "job_id": str(lease.job_id),
                    "version": number,
                    "body_hash": draft.digest,
                },
            )
            return ident

    def receipt(self, lease):
        with transaction(self.db) as conn:
            lock_lease(conn, lease)
            return conn.execute(
                "SELECT * FROM ideco.pipeline_stages WHERE job_id=%s AND step_key=%s",
                (lease.job_id, lease.step_key),
            ).fetchone()

    def record(
        self,
        lease,
        *,
        version_id=None,
        agent_id="core",
        agent_version="1",
        manifest_hash="core-v1",
        synthetic=False,
        passed=True,
        payload=None,
        _connection=None,
    ):
        with (
            transaction(self.db) if _connection is None else nullcontext(_connection)
        ) as conn:
            lock_lease(conn, lease)
            conn.execute(
                """INSERT INTO ideco.pipeline_stages(job_id,step_key,version_id,agent_id,agent_version,manifest_hash,synthetic,passed,payload)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(job_id,step_key) DO NOTHING""",
                (
                    lease.job_id,
                    lease.step_key,
                    version_id,
                    agent_id,
                    agent_version,
                    manifest_hash,
                    synthetic,
                    passed,
                    Jsonb(payload or {}),
                ),
            )

    def stages(self, job_id):
        with transaction(self.db) as conn:
            return conn.execute(
                "SELECT * FROM ideco.pipeline_stages WHERE job_id=%s ORDER BY created_at",
                (job_id,),
            ).fetchall()

    def artifact(self, version_id):
        with transaction(self.db) as conn:
            return conn.execute(
                "SELECT * FROM ideco.pipeline_artifacts WHERE version_id=%s",
                (version_id,),
            ).fetchone()

    def save_artifact(self, lease, version_id, format, data, pdf, report):
        from hashlib import sha256

        with transaction(self.db) as conn:
            lock_lease(conn, lease)
            conn.execute(
                """INSERT INTO ideco.pipeline_artifacts(version_id,format,data,pdf,artifact_hash,design)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(version_id) DO NOTHING""",
                (
                    version_id,
                    format,
                    data,
                    pdf,
                    sha256(data).hexdigest(),
                    Jsonb(report),
                ),
            )

    def ready(self, lease, round_number):
        with transaction(self.db) as conn:
            lock_lease(conn, lease)
            conn.execute(
                "UPDATE ideco.pipeline_runs SET ready_round=%s WHERE job_id=%s",
                (round_number, lease.job_id),
            )

    def view(self, actor, job_id):
        job = self.space.queue.get(actor, job_id)
        with transaction(self.db) as conn:
            require_actor(conn, actor)
            run = conn.execute(
                "SELECT * FROM ideco.pipeline_runs WHERE job_id=%s", (job_id,)
            ).fetchone()
            if run is None:
                return None
            document = self._document(conn, actor, run["document_id"])
            versions = conn.execute(
                "SELECT id,number,job_id,body_hash,created_at FROM ideco.pipeline_versions WHERE document_id=%s ORDER BY number DESC",
                (document["id"],),
            ).fetchall()
        from core.rag.service import ScopedRetriever

        sources_valid = True
        if run["snapshot"]:
            try:
                from core.reviews.knowledge import knowledge_for
                snapshot = decode(Snapshot, run["snapshot"])
                ScopedRetriever(knowledge_for(self.space, actor, snapshot.product, snapshot.product_release)).validate(actor, snapshot)
            except AccessDenied:
                sources_valid = False
        records = self.stages(job_id)
        # Never return manifest prompts, retrieval body, raw generator output or receipts.
        report = []
        for r in records:
            payload = (
                r["payload"]
                if sources_valid
                and actor.organization_kind is OrganizationKind.IDECO
                and r["step_key"].startswith(("fact", "review", "design"))
                else {}
            )
            report.append(
                {
                    "step": r["step_key"],
                    "version_id": str(r["version_id"]) if r["version_id"] else None,
                    "agent": r["agent_id"],
                    "agent_version": r["agent_version"],
                    "passed": r["passed"],
                    "synthetic": r["synthetic"],
                    "report": payload,
                    "skipped": bool(r["payload"].get("skipped")),
                    "issues": len(r["payload"].get("findings", []))
                    + sum(
                        c["verdict"] != "supported"
                        for b in r["payload"].get("blocks", [])
                        for c in b.get("claims", [])
                    ),
                }
            )
        return {
            "job_id": str(job_id),
            "document_id": str(document["id"]),
            "current_version": document["current_version"],
            "brief": run["brief"],
            "versions": [
                {
                    "id": str(v["id"]),
                    "number": v["number"],
                    "job_id": str(v["job_id"]),
                    "hash": v["body_hash"],
                }
                for v in versions
            ],
            "stages": report,
            "candidate_id": str(run["candidate_id"]) if run["candidate_id"] else None,
        }

    def version(self, actor, document_id, number):
        with transaction(self.db) as conn:
            self._document(conn, actor, document_id)
            row = conn.execute(
                "SELECT * FROM ideco.pipeline_versions WHERE document_id=%s AND number=%s",
                (document_id, number),
            ).fetchone()
            if row is None:
                raise AccessDenied()
            run = conn.execute(
                "SELECT * FROM ideco.pipeline_runs WHERE job_id=%s", (row["job_id"],)
            ).fetchone()
        self.space.queue.get(actor, row["job_id"])
        if run["snapshot"]:
            from core.rag.service import ScopedRetriever

            from core.reviews.knowledge import knowledge_for
            snapshot = decode(Snapshot, run["snapshot"])
            ScopedRetriever(knowledge_for(self.space, actor, snapshot.product, snapshot.product_release)).validate(actor, snapshot)
        return row, decode(Draft, row["draft"])
