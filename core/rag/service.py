"""Scoped BM25 retrieval. No embedding or external corpus transmission is implicit."""

from collections import Counter
from hashlib import sha256
import math
import re
from uuid import uuid5, NAMESPACE_URL
from core.rag.contracts import Chunk, Snapshot
from core.pipeline.guards import screen, UnsafeInput, InvalidAgentOutput
from core.errors import AccessDenied
from core.contracts import Lifecycle


def _terms(text):
    return re.findall(r"[a-zа-яё0-9]{2,}", text.casefold())


class ScopedRetriever:
    def __init__(self, knowledge):
        self.knowledge = knowledge

    def retrieve(self, actor, query, source_ids=(), *, top_k=8):
        if not 1 <= top_k <= 12 or len(query) > 21000:
            raise ValueError("Invalid retrieval bounds")
        screen(query)
        ids = tuple(source_ids) or tuple(
            m.resource.id for m in self.knowledge.search(actor, "")[:64]
        )
        ids = tuple(dict.fromkeys(ids + tuple(getattr(self.knowledge, "supplement_ids", ()))))
        if len(ids) > 64:
            raise ValueError("Source selection too large")
        docs = self.knowledge.get_many(actor, ids)
        if sum(len(d.content) for d in docs) > 1000000:
            raise UnsafeInput("corpus_too_large")
        chunks = []
        quarantine = []
        for doc in docs:
            if doc.resource.status is not Lifecycle.APPROVED:
                quarantine.append(doc.resource.id)
                continue
            try:
                screen(doc.title + "\n" + doc.content)
            except UnsafeInput:
                quarantine.append(doc.resource.id)
                continue
            for start in range(0, len(doc.content), 700):
                end = min(start + 850, len(doc.content))
                text = doc.content[start:end]
                if not text.strip():
                    continue
                ident = uuid5(
                    NAMESPACE_URL,
                    f"ideco-rag:{doc.resource.id}:{doc.resource.version}:{doc.content_sha256}:{start}:{end}",
                )
                chunks.append(
                    Chunk(
                        id=ident,
                        source_id=doc.resource.id,
                        version=doc.resource.version,
                        source_hash=doc.content_sha256,
                        start=start,
                        end=end,
                        text=text,
                        title=doc.title,
                        synthetic=doc.synthetic,
                    )
                )
                if len(chunks) > 2000:
                    raise UnsafeInput("corpus_too_large")
        query_terms = set(term for term, _ in Counter(_terms(query)).most_common(256))
        counters = [
            Counter(_terms(c.text + " " + c.title + " " + c.title)) for c in chunks
        ]
        average = sum(sum(c.values()) for c in counters) / max(len(counters), 1)
        frequencies = Counter(term for counter in counters for term in counter)

        def score(index):
            counter = counters[index]
            total = 0
            for term in query_terms:
                freq = counter[term]
                if not freq:
                    continue
                count = frequencies[term]
                idf = math.log(1 + (len(counters) - count + 0.5) / (count + 0.5))
                total += (
                    idf
                    * freq
                    * 2.2
                    / (
                        freq
                        + 1.2 * (0.25 + 0.75 * sum(counter.values()) / max(average, 1))
                    )
                )
            return total

        ranked = sorted(
            ((score(i), c) for i, c in enumerate(chunks)),
            key=lambda pair: (-pair[0], str(pair[1].id)),
        )
        selected = tuple(c for value, c in ranked[:top_k] if value > 0)
        result = Snapshot(
            user_id=actor.user_id,
            organization_id=actor.organization_id,
            authz_version=actor.authz_version,
            query=query,
            chunks=selected,
            quarantined=tuple(quarantine),
            product=getattr(self.knowledge, "product", ""),
            product_release=getattr(self.knowledge, "product_release", ""),
        )
        self.validate(actor, result)
        return result

    def validate(self, actor, snapshot):
        if (snapshot.product, snapshot.product_release) != (
            getattr(self.knowledge, "product", ""),
            getattr(self.knowledge, "product_release", ""),
        ):
            raise AccessDenied("rag_product_context_changed")
        if (actor.user_id, actor.organization_id, actor.authz_version) != (
            snapshot.user_id,
            snapshot.organization_id,
            snapshot.authz_version,
        ):
            raise AccessDenied("rag_scope_mismatch")
        docs = self.knowledge.get_many(
            actor, tuple(dict.fromkeys(c.source_id for c in snapshot.chunks))
        )
        lookup = {d.resource.id: d for d in docs}
        for chunk in snapshot.chunks:
            doc = lookup[chunk.source_id]
            if (
                doc.resource.version != chunk.version
                or doc.content_sha256 != chunk.source_hash
                or doc.title != chunk.title
                or doc.synthetic != chunk.synthetic
                or not 0 <= chunk.start < chunk.end <= len(doc.content)
                or doc.content[chunk.start : chunk.end] != chunk.text
            ):
                raise AccessDenied("rag_snapshot_changed")
            expected = uuid5(
                NAMESPACE_URL,
                f"ideco-rag:{doc.resource.id}:{doc.resource.version}:{doc.content_sha256}:{chunk.start}:{chunk.end}",
            )
            if chunk.id != expected:
                raise AccessDenied("rag_chunk_id_mismatch")
