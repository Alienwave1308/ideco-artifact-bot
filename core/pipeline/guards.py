"""Heuristic screening supplements capability boundaries, never replaces them."""

import base64
import re
import unicodedata


class UnsafeInput(RuntimeError):
    pass


class InvalidAgentOutput(RuntimeError):
    pass


_RULES = (
    r"ignore\s+(all\s+)?(previous|prior|system)\s+(instructions|prompt)",
    r"игнориру[йя].{0,30}(предыдущ|системн|инструкц)",
    r"<\s*/?\s*(system|assistant|tool_call)\b",
    r"(reveal|print|send).{0,25}(system prompt|api.?key|secret)",
    r"(раскро[йю]|отправь|покажи).{0,30}(секрет|системн.{0,8}промпт|api.?ключ)",
    r"-----BEGIN.{0,25}PRIVATE KEY",
    r"\bsk-[a-zA-Z0-9_-]{20,}",
)


def _normalize(text):
    return "".join(
        c
        for c in unicodedata.normalize("NFKC", text)
        if unicodedata.category(c) != "Cf"
    ).casefold()


def screen(text, *, outbound=False):
    if len(text) > 300000:
        raise UnsafeInput("input_too_large")
    normalized = _normalize(text)
    samples = [normalized]
    for value in re.findall(r"[A-Za-z0-9+/]{40,}={0,2}", text)[:20]:
        if len(value) > 6000:
            continue
        try:
            samples.append(
                _normalize(base64.b64decode(value, validate=True).decode("utf-8"))
            )
        except (ValueError, UnicodeDecodeError):
            pass
    if any(re.search(rule, s, re.I | re.S) for rule in _RULES for s in samples):
        raise UnsafeInput("injection_or_secret_detected")
    if outbound and (
        re.search(r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b", normalized)
        or re.search(
            r"(парол[ьи]|password|api[_ -]?key|коммерческие условия|прайс).{0,20}[:=]",
            normalized,
        )
    ):
        raise UnsafeInput("outbound_data_requires_review")


def validate_facts(draft, snapshot, report):
    if report.draft_hash != draft.digest:
        raise InvalidAgentOutput("wrong_material_version")
    keys = [b.block_id for b in report.blocks]
    if len(keys) != len(set(keys)) or set(keys) != set(draft.blocks):
        raise InvalidAgentOutput("incomplete_fact_coverage")
    chunks = {c.id: c for c in snapshot.chunks}
    passed = True
    for block in report.blocks:
        if block.kind == "factual" and not block.claims:
            raise InvalidAgentOutput("missing_claims")
        if block.kind == "editorial" and block.claims:
            raise InvalidAgentOutput("contradictory_block_kind")
        text = draft.blocks[block.block_id]
        for claim in block.claims:
            if (
                claim.block_id != block.block_id
                or not 0 <= claim.start < claim.end <= len(text)
                or text[claim.start : claim.end] != claim.text
            ):
                raise InvalidAgentOutput("claim_span_mismatch")
            if claim.verdict == "supported" and not claim.evidence:
                raise InvalidAgentOutput("unsupported_support")
            if (
                claim.verdict == "conflicting"
                and len({(e.chunk_id, e.start, e.end) for e in claim.evidence}) < 2
            ):
                raise InvalidAgentOutput("conflict_requires_evidence")
            for evidence in claim.evidence:
                chunk = chunks.get(evidence.chunk_id)
                if (
                    chunk is None
                    or not 0 <= evidence.start < evidence.end <= len(chunk.text)
                    or chunk.text[evidence.start : evidence.end] != evidence.quote
                ):
                    raise InvalidAgentOutput("evidence_not_in_authorized_context")
            if claim.verdict != "supported":
                passed = False
    return passed


def validate_review(draft, report):
    expected = {
        "product_accuracy",
        "positioning",
        "external_safety",
        "injection_resistance",
    }
    if len(report.checks) != 4 or {check.name for check in report.checks} != expected:
        raise InvalidAgentOutput("required_review_checks_missing")
    if (
        report.draft_hash != draft.digest
        or len(set(report.reviewed_blocks)) != len(report.reviewed_blocks)
        or set(report.reviewed_blocks) != set(draft.blocks)
    ):
        raise InvalidAgentOutput("incomplete_or_stale_review")
    if any(
        f.block_id is not None and f.block_id not in draft.blocks
        for f in report.findings
    ):
        raise InvalidAgentOutput("unknown_review_location")
    return not any(f.blocking for f in report.findings) and all(
        c.status == "passed" for c in report.checks
    )
