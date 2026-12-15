"""Owner-scoped review UI; mutations inherit existing session/Origin/CSRF checks."""

from datetime import datetime
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from core.contracts import Role
from core.reviews.corrections import Corrections
from core.reviews.knowledge import ExpertKnowledge


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CorrectionInput(Input):
    event_id: str = Field(min_length=1, max_length=128)


class AcceptInput(Input):
    expected_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class KnowledgeInput(CorrectionInput):
    product: str = Field(min_length=1, max_length=150)
    product_release: str = Field(min_length=1, max_length=100)
    valid_until: datetime


class Approval(Input):
    expected_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    reference: str = Field(min_length=1, max_length=500)


class Reference(Input):
    reference: str = Field(min_length=1, max_length=500)


def install(app, api, pipeline, actor, page_actor, render):
    def configured():
        reviews = pipeline.config.jira_reviews
        if reviews is None:
            raise HTTPException(409, "Сервис ревью ещё не настроен.")
        return reviews

    @api.get("/jobs/{job_id}/reviews")
    def tasks(job_id: UUID, current=Depends(actor)):
        pipeline.space.queue.get(current, job_id)
        if pipeline.config.jira_reviews is None:
            return {"reviews": []}
        return {"reviews": configured().list(current, job_id)}

    @api.get("/reviews/{review_id}")
    def detail(review_id: UUID, current=Depends(actor)):
        return configured().detail(current, review_id)

    @api.post("/reviews/{review_id}/poll")
    def poll(review_id: UUID, current=Depends(actor)):
        service = configured()
        service.detail(current, review_id)  # Internal owner + source ACL before I/O.
        return service.poll(current, review_id)

    @api.post("/reviews/{review_id}/corrections", status_code=201)
    def receive(review_id: UUID, body: CorrectionInput, current=Depends(actor)):
        return Corrections(configured()).receive(current, review_id, body.event_id)

    @api.post("/corrections/{ident}/accept")
    def accept(ident: UUID, body: AcceptInput, current=Depends(actor)):
        return Corrections(configured()).accept(current, ident, body.expected_hash)

    @api.post("/reviews/{review_id}/knowledge", status_code=201)
    def propose(review_id: UUID, body: KnowledgeInput, current=Depends(actor)):
        return ExpertKnowledge(configured()).propose(
            current, review_id, body.event_id, product=body.product,
            product_release=body.product_release, valid_until=body.valid_until,
        )

    @api.get("/expert-knowledge")
    def knowledge(current=Depends(actor)):
        return {"proposals": ExpertKnowledge(pipeline.space).list(current)}

    @api.post("/expert-knowledge/{ident}/approve")
    def approve(ident: UUID, body: Approval, current=Depends(actor)):
        ExpertKnowledge(pipeline.space).approve(current, ident, body.expected_hash, body.reference)
        return {"approved": True}

    @api.post("/expert-knowledge/{ident}/revoke")
    def revoke(ident: UUID, body: Reference, current=Depends(actor)):
        ExpertKnowledge(pipeline.space).revoke(current, ident, body.reference)
        return {"revoked": True}

    @app.get("/reviews/{review_id}")
    def page(review_id: UUID, request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        return render(request, "review.html", current,
                      review=configured().detail(current, review_id), active="workspace")

    @app.get("/expert-knowledge")
    def knowledge_page(request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        return render(request, "expert-knowledge.html", current,
                      proposals=ExpertKnowledge(pipeline.space).list(current),
                      method_owner=Role.METHODOLOGY_OWNER in current.roles, active="knowledge")
