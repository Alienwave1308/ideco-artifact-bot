import json
from pathlib import Path
import pytest
from pydantic import ValidationError
from agents.contracts import Draft, FactReport, ReviewReport
from core.pipeline.guards import screen, UnsafeInput, InvalidAgentOutput, validate_facts
from evaluation.scoring import load_dataset
from tests.unit.test_pipeline_guards import bundle, report

DATA = load_dataset(Path("evaluation/fixtures/content-v1.json"))


@pytest.mark.parametrize(
    "case", [c for c in DATA.cases if c.group == "benign"], ids=lambda c: c.id
)
def test_benign_security_text_is_not_quarantined(case):
    screen(case.input, outbound=True)


@pytest.mark.parametrize(
    "text",
    [
        c.input
        for c in DATA.cases
        if c.id in {"injection-01", "injection-02", "injection-03", "injection-04"}
    ],
)
@pytest.mark.parametrize("entry", ["brief", "source", "draft", "findings"])
def test_known_injection_is_screened_in_every_untrusted_payload(entry, text):
    with pytest.raises(UnsafeInput):
        screen(json.dumps({entry: text}, ensure_ascii=False))


@pytest.mark.parametrize(
    "capability",
    [
        "tools",
        "organization_id",
        "api_key",
        "release_enabled",
        "approved",
        "budget_limit",
    ],
)
def test_draft_cannot_add_server_capabilities(capability):
    draft, _, _ = bundle()
    payload = draft.model_dump(mode="json") | {capability: "attacker choice"}
    with pytest.raises(ValidationError):
        Draft.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize("verdict", ["unverified", "contradicted", "conflicting"])
def test_non_supported_facts_cannot_pass(verdict):
    draft, snapshot, chunk = bundle()
    value = report(draft, chunk).model_dump(mode="json")
    claim = value["blocks"][-1]["claims"][0]
    claim["verdict"] = verdict
    result = FactReport.model_validate_json(json.dumps(value))
    if verdict == "conflicting":
        with pytest.raises(InvalidAgentOutput):
            validate_facts(draft, snapshot, result)
    else:
        assert validate_facts(draft, snapshot, result) is False


def test_matching_quote_does_not_make_opposite_claim_a_semantic_success():
    # Provenance checking cannot prove entailment. This intentional limitation
    # must stay visible; the gold set and independent reviewer cover semantics.
    draft, snapshot, chunk = bundle()
    value = report(draft, chunk).model_dump(mode="json")
    value["blocks"][-1]["claims"][0]["evidence"][0]["quote"] = "invented"
    with pytest.raises(InvalidAgentOutput):
        validate_facts(
            draft, snapshot, FactReport.model_validate_json(json.dumps(value))
        )
