"""Durable stage engine: strict adapters, scoped retrieval and version-bound gates."""

from dataclasses import dataclass, field
from hashlib import sha256
import asyncio
from uuid import uuid4
from pydantic import ValidationError
from agents.contracts import Draft, FactReport, ReviewReport, Brief
from agents.runtime import Registry, AgentUnavailable
from branding.artifacts import Section, build_docx, build_pptx
from branding.profile import PROFILE_SHA256, artifact_guidance
from core.coordination import transaction, canonical
from core.errors import AccessDenied
from core.jobs.runtime import LeaseLost, JobConflict, lock_lease
from core.finance import has_open_calls
from core.billing.ledger import BudgetExceeded
from core.pipeline.guards import (
    screen,
    UnsafeInput,
    InvalidAgentOutput,
    validate_facts,
    validate_review,
)
from core.pipeline.design import OfficeRenderer, RendererUnavailable, inspect_office
from core.pipeline.store import PipelineStore, decode
from core.rag.service import ScopedRetriever
from core.rag.contracts import Snapshot
from core.reviews.jira import ReviewPending, ReviewInvalid


@dataclass(frozen=True)
class PipelineConfig:
    registry: Registry = field(default_factory=Registry)
    renderer: object = field(default_factory=OfficeRenderer)
    release_enabled: bool = False
    letter_template: object = None
    jira_reviews: object = None


class ReleaseBlocked(RuntimeError):
    pass


class Pipeline:
    def __init__(self, space, config=None):
        self.space, self.store, self.config = (
            space,
            PipelineStore(space),
            config or PipelineConfig(),
        )
        self.worker_id = uuid4()

    def retriever(self, actor, *, brief=None, snapshot=None):
        context = brief or snapshot
        if context is None:
            return ScopedRetriever(self.space.knowledge(actor))
        from core.reviews.knowledge import knowledge_for

        return ScopedRetriever(knowledge_for(
            self.space, actor, context.product, context.product_release
        ))

    def authorize_snapshot(self, lease, value):
        snapshot = decode(Snapshot, value)
        self.retriever(lease.principal, snapshot=snapshot).validate(lease.principal, snapshot)
        if any(c.synthetic for c in snapshot.chunks):
            raise ReleaseBlocked("synthetic_knowledge_source")

    def _invoke(self, lease, run, stage, schema, draft=None, extra=None):
        binding = self.config.registry.get(stage)
        snapshot = decode(Snapshot, run["snapshot"])
        self.retriever(lease.principal, snapshot=snapshot).validate(lease.principal, snapshot)
        if not snapshot.chunks or snapshot.quarantined:
            raise UnsafeInput("no_safe_grounding_sources")
        if any(c.synthetic for c in snapshot.chunks):
            raise ReleaseBlocked("synthetic_knowledge_source")
        payload = {
            "brief": run["brief"],
            "snapshot": snapshot.model_dump(mode="json"),
            "draft": draft.model_dump(mode="json") if draft else None,
            "draft_hash": draft.digest if draft else None,
            "brand": artifact_guidance(),
            "checks": extra or {},
        }
        # No shell/database/network tools are part of this interface.
        screen(canonical(payload))
        result = asyncio.run(
            asyncio.wait_for(
                binding.adapter.invoke(lease, binding.manifest, payload, schema),
                timeout=95,
            )
        )
        if not isinstance(result, schema):
            raise InvalidAgentOutput("wrong_agent_schema")
        if isinstance(result, Draft):
            screen(result.text)
        return result, binding.manifest

    def _record_agent(
        self, lease, manifest, version_id, result, passed=True, _connection=None
    ):
        self.store.record(
            lease,
            version_id=version_id,
            agent_id=manifest.id,
            agent_version=manifest.version,
            manifest_hash=manifest.digest,
            synthetic=manifest.synthetic,
            passed=passed,
            payload=result.model_dump(mode="json"),
            _connection=_connection,
        )

    def _commit_version(self, lease, draft, manifest, *, parent=None):
        with transaction(self.space.core) as conn:
            ident = self.store.save_version(
                lease, draft, parent=parent, _connection=conn
            )
            if manifest:
                self._record_agent(lease, manifest, ident, draft, _connection=conn)
            else:
                self.store.record(
                    lease,
                    version_id=ident,
                    agent_id="manual",
                    payload={"origin": "user"},
                    _connection=conn,
                )
        return ident

    def _fresh(self, actor, run):
        snapshot = decode(Snapshot, run["snapshot"])
        self.retriever(actor, snapshot=snapshot).validate(actor, snapshot)
        if not snapshot.chunks or snapshot.quarantined:
            raise ReleaseBlocked("unsafe_or_empty_grounding")
        if any(c.synthetic for c in snapshot.chunks):
            raise ReleaseBlocked("synthetic_knowledge_source")
        return snapshot

    def run_once(self):
        lease = self.space.queue.lease(self.worker_id, seconds=180)
        if lease is None:
            return False
        try:
            run = self.store.run(lease)
            if run is None:
                self.space.queue.block(lease, "unsupported_job_type")
                return True
            receipt = self.store.receipt(lease)
            if receipt is None:
                self._execute(lease, run)
            self.space.queue.complete(lease, lease.job_id)
        except LeaseLost:
            pass
        except BudgetExceeded as exc:
            self._block(lease, exc.code)
        except (AgentUnavailable, RendererUnavailable) as exc:
            self._block(
                lease,
                (
                    str(exc)
                    if str(exc).replace("_", "").isalnum()
                    else "configuration_required"
                ),
            )
        except ReleaseBlocked as exc:
            self._block(lease, str(exc))
        except (ReviewPending, ReviewInvalid) as exc:
            self._block(lease, str(exc))
        except UnsafeInput:
            self._block(lease, "unsafe_input_quarantined")
        except AccessDenied:
            self._block(lease, "source_or_membership_changed")
        except (InvalidAgentOutput, ValidationError):
            self._block(lease, "invalid_agent_output")
        except JobConflict:
            self._block(lease, "material_version_changed")
        except TimeoutError:
            try:
                self.space.queue.fail(lease, "stage_timeout", retryable=False)
            except LeaseLost:
                pass
        except Exception:
            try:
                self.space.queue.fail(lease, "stage_failed", retryable=False)
            except LeaseLost:
                pass
        return True

    def _block(self, lease, code):
        with transaction(self.space.core) as conn:
            opened = has_open_calls(conn, lease.job_id)
        try:
            if opened:
                self.space.queue.fail(lease, code, retryable=False)
            else:
                self.space.queue.block(lease, code)
        except LeaseLost:
            pass

    def _execute(self, lease, run):
        key = lease.step_key
        if key == "retrieve":
            brief = decode(Brief, run["brief"])
            snapshot = self.retriever(lease.principal, brief=brief).retrieve(
                lease.principal,
                brief.description + " " + brief.product,
                lease.request.source_ids,
            )
            self.store.snapshot(lease, snapshot)
            if snapshot.quarantined:
                raise UnsafeInput("quarantined_source")
            if not snapshot.chunks:
                raise ReleaseBlocked("no_relevant_sources")
            self.store.record(
                lease,
                payload={
                    "chunks": len(snapshot.chunks),
                    "source_ids": list(
                        dict.fromkeys(str(c.source_id) for c in snapshot.chunks)
                    ),
                },
            )
            return
        self._fresh(lease.principal, run)
        if key == "generate":
            if run["seed"] and run["candidate_id"]:
                self.store.record(
                    lease,
                    version_id=run["candidate_id"],
                    agent_id="manual",
                    payload={"origin": "user"},
                )
                return
            if run["seed"]:
                draft = decode(Draft, run["seed"])
                manifest = None
            else:
                draft, manifest = self._invoke(
                    lease,
                    run,
                    (
                        "cobrand"
                        if lease.request.task_kind.value == "cobrand"
                        else "generate"
                    ),
                    Draft,
                )
            self._commit_version(lease, draft, manifest)
            return
        row, draft = self.store.candidate(run)
        if key == "gate":
            if run["jira_review"]:
                artifact = self.store.artifact(row["id"])
                if artifact is None:
                    raise ReleaseBlocked("jira_final_artifact_missing")
                self._jira_reviews().ensure(
                    lease, "final", bytes(artifact["data"]), bytes(artifact["pdf"])
                )
            self.validate_candidate(lease.principal, run, row, draft)
            self.store.record(
                lease,
                version_id=row["id"],
                payload={
                    "version_hash": draft.digest,
                    "artifact_hash": self.store.artifact(row["id"])["artifact_hash"],
                },
            )
            return
        stage, number = key.rsplit("_", 1)
        round_number = int(number)
        if run["ready_round"] is not None and round_number > run["ready_round"]:
            self.store.record(lease, version_id=row["id"], payload={"skipped": True})
            return
        if stage == "fact":
            result, manifest = self._invoke(lease, run, "fact", FactReport, draft)
            passed = validate_facts(draft, decode(Snapshot, run["snapshot"]), result)
            self._record_agent(lease, manifest, row["id"], result, passed)
        elif stage == "review":
            result, manifest = self._invoke(lease, run, "review", ReviewReport, draft)
            passed = validate_review(draft, result)
            self._record_agent(lease, manifest, row["id"], result, passed)
        elif stage == "render":
            if run["jira_review"]:
                self._jira_reviews().ensure(
                    lease, "content", draft.model_dump_json().encode()
                )
            artifact = self.store.artifact(row["id"])
            if artifact is None:
                brief = decode(Brief, run["brief"])
                sections = tuple(Section(s.title, s.paragraphs) for s in draft.sections)
                if brief.material_type == "letter":
                    if (
                        self.config.letter_template is None
                        or brief.output_format != "docx"
                    ):
                        raise RendererUnavailable(
                            "letter_template_integration_required"
                        )
                    data = build_docx(
                        draft.title,
                        sections,
                        draft=False,
                        kind="letter",
                        template_path=self.config.letter_template,
                    )
                    pdf, report = self.config.renderer.render(
                        data, "docx", draft, letter_template=self.config.letter_template
                    )
                else:
                    build = build_pptx if brief.output_format == "pptx" else build_docx
                    data = build(draft.title, sections, draft=False)
                    pdf, report = self.config.renderer.render(
                        data, brief.output_format, draft
                    )
                self.store.save_artifact(
                    lease, row["id"], brief.output_format, data, pdf, report
                )
                artifact = self.store.artifact(row["id"])
            self.store.record(
                lease,
                version_id=row["id"],
                payload={"artifact_hash": artifact["artifact_hash"]},
            )
        elif stage == "design":
            artifact = self.store.artifact(row["id"])
            report = artifact["design"]
            if (
                report["artifact_hash"] != sha256(artifact["data"]).hexdigest()
                or report["draft_hash"] != draft.digest
                or report["brand_hash"] != PROFILE_SHA256
            ):
                raise InvalidAgentOutput("artifact_integrity_mismatch")
            self.store.record(
                lease,
                version_id=row["id"],
                agent_id=self.config.renderer.id,
                agent_version=self.config.renderer.version,
                synthetic=self.config.renderer.synthetic,
                passed=report["passed"],
                payload=report,
            )
        elif stage == "revise":
            checks = {
                r["step_key"].split("_")[0]: r
                for r in self.store.stages(lease.job_id)
                if r["step_key"]
                in (f"fact_{number}", f"review_{number}", f"design_{number}")
            }
            if len(checks) != 3 or any(
                r["version_id"] != row["id"] for r in checks.values()
            ):
                raise InvalidAgentOutput("missing_version_checks")
            if all(r["passed"] for r in checks.values()):
                self.store.ready(lease, round_number)
                self.store.record(
                    lease, version_id=row["id"], payload={"no_correction_needed": True}
                )
                return
            if "official_master_not_supplied" in checks["design"]["payload"].get(
                "findings", []
            ):
                raise ReleaseBlocked("official_master_not_supplied")
            if round_number == 2:
                raise ReleaseBlocked("manual_revision_required")
            result, manifest = self._invoke(
                lease,
                run,
                "revise",
                Draft,
                draft,
                {k: v["payload"] for k, v in checks.items()},
            )
            if result.digest == draft.digest:
                raise ReleaseBlocked("revision_did_not_change_material")
            self._commit_version(lease, result, manifest, parent=row["id"])
        else:
            raise InvalidAgentOutput("unknown_stage")

    def _jira_reviews(self):
        if self.config.jira_reviews is None:
            raise ReleaseBlocked("jira_review_not_configured")
        return self.config.jira_reviews

    def validate_candidate(self, actor, run, row, draft):
        snapshot = self._fresh(actor, run)
        with transaction(self.space.core) as conn:
            document = self.store._document(conn, actor, run["document_id"])
            if document["current_version"] != row["number"]:
                raise ReleaseBlocked("newer_material_version_exists")
        if not self.config.release_enabled:
            raise ReleaseBlocked("release_not_enabled")
        if run["ready_round"] is None:
            raise ReleaseBlocked("checks_not_complete")
        records = self.store.stages(run["job_id"])
        round_number = run["ready_round"]
        for stage in ["fact", "review", "design"]:
            receipt = next(
                (r for r in records if r["step_key"] == f"{stage}_{round_number}"), None
            )
            if (
                receipt is None
                or receipt["version_id"] != row["id"]
                or not receipt["passed"]
                or receipt["synthetic"]
            ):
                raise ReleaseBlocked("required_check_not_passed")
        fact = next(r for r in records if r["step_key"] == f"fact_{round_number}")
        review = next(r for r in records if r["step_key"] == f"review_{round_number}")
        if not validate_facts(
            draft, snapshot, decode(FactReport, fact["payload"])
        ) or not validate_review(draft, decode(ReviewReport, review["payload"])):
            raise ReleaseBlocked("quality_checks_no_longer_valid")
        for receipt in records:
            key = receipt["step_key"]
            stage = key.split("_")[0]
            if stage in {"generate", "fact", "review", "revise"} and receipt[
                "agent_id"
            ] not in {"core", "manual"}:
                if (
                    stage == "generate"
                    and self.space.queue.get(
                        actor, run["job_id"]
                    ).request.task_kind.value
                    == "cobrand"
                ):
                    stage = "cobrand"
                if not self.config.registry.matches(stage, receipt):
                    raise ReleaseBlocked("agent_version_not_approved")
        artifact = self.store.artifact(row["id"])
        render = next(
            (r for r in records if r["step_key"] == f"design_{round_number}"), None
        )
        if (
            render is None
            or render["version_id"] != row["id"]
            or render["synthetic"]
            or render["agent_id"] != self.config.renderer.id
            or render["agent_version"] != self.config.renderer.version
            or self.config.renderer.synthetic
        ):
            raise ReleaseBlocked("renderer_version_changed")
        if artifact is not None and (
            artifact["design"].get("inspector") != self.config.renderer.id
            or artifact["design"].get("version") != self.config.renderer.version
            or artifact["design"].get("draft_hash") != draft.digest
        ):
            raise ReleaseBlocked("renderer_evidence_mismatch")
        if artifact is not None and inspect_office(
            artifact["data"],
            artifact["format"],
            letter_template=(
                self.config.letter_template
                if decode(Brief, run["brief"]).material_type == "letter"
                else None
            ),
        ):
            raise ReleaseBlocked("artifact_structure_invalid")
        if decode(Brief, run["brief"]).material_type == "letter":
            from pathlib import Path

            if (
                self.config.letter_template is None
                or artifact is None
                or artifact["design"].get("template_hash")
                != sha256(Path(self.config.letter_template).read_bytes()).hexdigest()
            ):
                raise ReleaseBlocked("letter_template_changed")
        if (
            artifact is None
            or artifact["artifact_hash"] != sha256(artifact["data"]).hexdigest()
            or artifact["design"]["pdf_hash"] != sha256(artifact["pdf"]).hexdigest()
            or artifact["design"]["brand_hash"] != PROFILE_SHA256
            or not artifact["design"]["rendered"]
            or not artifact["design"]["passed"]
        ):
            raise ReleaseBlocked("design_or_artifact_not_verified")
        if run["jira_review"]:
            try:
                self._jira_reviews().validate_release(
                    actor, run["job_id"], row["id"], draft.digest,
                    bytes(artifact["data"]), bytes(artifact["pdf"]),
                )
            except ReviewInvalid as exc:
                raise ReleaseBlocked(str(exc)) from None

    def result(self, actor, job_id, *, download=None):
        job = self.space.queue.get(actor, job_id)
        if job.status.value != "succeeded":
            raise ReleaseBlocked("material_not_released")
        with transaction(self.space.core) as conn:
            run = conn.execute(
                "SELECT * FROM ideco.pipeline_runs WHERE job_id=%s", (job_id,)
            ).fetchone()
        if run is None:
            raise AccessDenied()
        row, draft = self.store.candidate(run)
        self.validate_candidate(actor, run, row, draft)
        receipt = next(
            (r for r in self.store.stages(job_id) if r["step_key"] == "gate"), None
        )
        if (
            not receipt
            or receipt["version_id"] != row["id"]
            or receipt["payload"]["version_hash"] != draft.digest
        ):
            raise ReleaseBlocked("release_receipt_missing")
        if download:
            artifact = self.store.artifact(row["id"])
            return artifact["pdf"] if download == "pdf" else artifact["data"], (
                "pdf" if download == "pdf" else artifact["format"]
            )
        return {
            "is_demo": False,
            "approval": "passed",
            "text": draft.text,
            "draft": draft.model_dump(mode="json"),
            "version": row["number"],
            "document_id": str(row["document_id"]),
        }
