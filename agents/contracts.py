from hashlib import sha256
from typing import Literal
from uuid import UUID
from pydantic import Field, model_validator
from core.contracts import Contract
from core.coordination import canonical


class Section(Contract):
    title: str = Field(min_length=1, max_length=150)
    paragraphs: tuple[str, ...] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def bounded(self):
        if any(not p.strip() or len(p) > 5000 for p in self.paragraphs):
            raise ValueError("Bounded nonempty paragraphs required")
        return self


class Draft(Contract):
    title: str = Field(min_length=1, max_length=150)
    sections: tuple[Section, ...] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def bounded(self):
        if len(self.text) > 60000 or not self.title.strip():
            raise ValueError("Draft too large or empty")
        return self

    @property
    def blocks(self):
        result = {"title": self.title}
        for i, s in enumerate(self.sections):
            result[f"{i}:title"] = s.title
            for j, text in enumerate(s.paragraphs):
                result[f"{i}:{j}"] = text
        return result

    @property
    def text(self):
        return "\n\n".join(self.blocks.values())

    @property
    def digest(self):
        return sha256(canonical(self.model_dump(mode="json")).encode()).hexdigest()


class Brief(Contract):
    material_type: Literal["article", "presentation", "post", "letter"] = "article"
    output_format: Literal["docx", "pptx"] = "docx"
    product: str = Field(default="", max_length=150)
    product_release: str = Field(default="", max_length=100)
    audience: str = Field(default="", max_length=300)
    goal: str = Field(default="", max_length=1000)
    tone: Literal["neutral", "formal", "concise"] = "neutral"
    language: Literal["ru", "en"] = "ru"
    description: str = Field(min_length=1, max_length=20000)

    @model_validator(mode="after")
    def nonempty(self):
        if not self.description.strip():
            raise ValueError("Brief required")
        return self


class Evidence(Contract):
    chunk_id: UUID
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    quote: str = Field(min_length=1, max_length=2000)


class FactClaim(Contract):
    block_id: str = Field(min_length=1, max_length=32)
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    text: str = Field(min_length=1, max_length=5000)
    verdict: Literal["supported", "contradicted", "unverified", "conflicting"]
    evidence: tuple[Evidence, ...] = Field(default=(), max_length=10)
    correction: str = Field(default="", max_length=2000)


class BlockReview(Contract):
    block_id: str = Field(min_length=1, max_length=32)
    kind: Literal["factual", "editorial"]
    reason: str = Field(min_length=1, max_length=2000)
    claims: tuple[FactClaim, ...] = Field(default=(), max_length=40)


class FactReport(Contract):
    draft_hash: str = Field(pattern="^[0-9a-f]{64}$")
    blocks: tuple[BlockReview, ...] = Field(min_length=1, max_length=1000)


class Finding(Contract):
    code: str = Field(pattern="^[a-z0-9_]{1,64}$")
    message: str = Field(min_length=1, max_length=2000)
    blocking: bool = True
    block_id: str | None = None
    correction: str = Field(default="", max_length=2000)


class ReviewCheck(Contract):
    name: Literal[
        "product_accuracy", "positioning", "external_safety", "injection_resistance"
    ]
    status: Literal["passed", "failed", "unavailable"]
    reason: str = Field(min_length=1, max_length=2000)


class ReviewReport(Contract):
    checks: tuple[ReviewCheck, ...] = Field(min_length=4, max_length=4)
    draft_hash: str = Field(pattern="^[0-9a-f]{64}$")
    reviewed_blocks: tuple[str, ...] = Field(min_length=1, max_length=1000)
    findings: tuple[Finding, ...] = Field(default=(), max_length=200)


class AgentManifest(Contract):
    id: str = Field(pattern="^[a-z0-9_-]{1,64}$")
    version: str = Field(min_length=1, max_length=64)
    stage: Literal["generate", "cobrand", "fact", "review", "revise"]
    model: str = Field(min_length=1, max_length=128)
    rate_id: UUID
    instructions: str = Field(min_length=1, max_length=20000)
    output_tokens: int = Field(default=4096, ge=256, le=16000)
    enabled: bool = False
    evaluated: bool = False
    approval_ref: str = Field(default="", max_length=1000)
    evaluation_ref: str = Field(default="", max_length=1000)
    synthetic: bool = False

    @property
    def digest(self):
        return sha256(canonical(self.model_dump(mode="json")).encode()).hexdigest()
