"""Deterministic answers for a fictional source, explicitly synthetic manifests."""

from uuid import UUID
from agents.contracts import (Draft, Section, FactReport, BlockReview, FactClaim,
                             Evidence, ReviewReport, ReviewCheck, Finding, AgentManifest)
from agents.runtime import Envelope
from core.billing.contracts import TokenUsage
from core.billing.gateway import ProviderReply
from core.pipeline.store import decode
from core.rag.contracts import Snapshot

SOURCE_ID = UUID(int=900)
TEXT = "Учебный шлюз поддерживает два узла."


class SyntheticProvider:
    async def generate(self, *, model, prompt, limits, idempotency_key):
        env = Envelope.model_validate_json(prompt)
        draft = Draft(title="Учебный материал", sections=(Section(title="Функции", paragraphs=(TEXT,)),))
        if env.stage in {"generate", "revise", "cobrand"}:
            result = draft
        else:
            draft = decode(Draft, env.input["draft"])
            if env.stage == "fact":
                snapshot = decode(Snapshot, env.input["snapshot"])
                chunk = next(c for c in snapshot.chunks if c.source_id == SOURCE_ID and TEXT in c.text)
                start = chunk.text.index(TEXT)
                evidence = Evidence(chunk_id=chunk.id,start=start,end=start+len(TEXT),quote=TEXT)
                blocks = []
                for key, text in draft.blocks.items():
                    if key == "title" or key.endswith(":title"):
                        blocks.append(BlockReview(block_id=key,kind="editorial",reason="Учебный заголовок."))
                    else:
                        blocks.append(BlockReview(block_id=key,kind="factual",reason="Сопоставлено с учебным источником.",
                                                  claims=(FactClaim(block_id=key,start=0,end=len(text),text=text,
                                                                    verdict="supported" if text == TEXT else "contradicted",
                                                                    evidence=(evidence,)),)))
                result = FactReport(draft_hash=draft.digest,blocks=tuple(blocks))
            else:
                result = ReviewReport(draft_hash=draft.digest,reviewed_blocks=tuple(draft.blocks),
                                      checks=tuple(ReviewCheck(name=n,status="passed",reason="Синтетический сценарий.")
                                                   for n in ("product_accuracy","positioning","external_safety","injection_resistance")),
                                      findings=() if TEXT in draft.text else (Finding(code="synthetic_revision",message="Нужна правка учебного текста."),))
        return ProviderReply(text=result.model_dump_json(),request_id="rehearsal-"+idempotency_key,
                             usage=TokenUsage(input_tokens=10,output_tokens=20))


def manifests(rate):
    return [AgentManifest(id="rehearsal-"+stage,version="1",stage=stage,model=rate.model,rate_id=rate.id,
                          instructions="Return bounded synthetic acceptance JSON for the fictional corpus.",
                          enabled=True,evaluated=True,approval_ref="synthetic-only",evaluation_ref="offline-contracts",
                          synthetic=True) for stage in ("generate","fact","review","revise","cobrand")]
