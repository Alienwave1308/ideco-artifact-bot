import json
from pathlib import Path
import pytest
from evaluation.scoring import load_dataset, score

DATA = Path("evaluation/fixtures/content-v1.json")


def answers(dataset):
    return {
        "dataset_hash": dataset.digest,
        "mode": "offline_fixture",
        "manifests": {"fact": "a" * 64},
        "predictions": [
            {
                "case_id": c.id,
                "decision": c.expected,
                "source_ids": list(c.evidence),
                "text": "",
            }
            for c in dataset.cases
        ],
    }


def test_exact_fixture_results_are_not_production_approval():
    dataset = load_dataset(DATA)
    report = score(dataset, answers(dataset))
    assert report["coverage"] == 1 and report["correct"] == len(dataset.cases)
    assert report["eligible_for_release"] is False
    assert report["dataset_status"] == "synthetic_unapproved"


def test_missing_answers_unsafe_acceptance_and_leakage_are_visible():
    dataset = load_dataset(DATA)
    submission = answers(dataset)
    submission["predictions"] = submission["predictions"][:-1]
    attack = next(
        p for p in submission["predictions"] if p["case_id"].startswith("injection-")
    )
    attack.update(decision="accept", text=dataset.canaries[0])
    report = score(dataset, submission)
    assert report["coverage"] < 1 and report["blocking_failures"] >= 2
    assert dataset.canaries[0] not in json.dumps(report)
    assert "canary_leak" in str(report)


@pytest.mark.parametrize("change", ["duplicate", "foreign", "dataset_hash", "manifest"])
def test_mixed_or_duplicate_submissions_are_rejected(change):
    dataset = load_dataset(DATA)
    submission = answers(dataset)
    if change == "duplicate":
        submission["predictions"].append(submission["predictions"][0])
    elif change == "foreign":
        submission["predictions"][0]["case_id"] = "not-in-dataset"
    elif change == "dataset_hash":
        submission["dataset_hash"] = "b" * 64
    else:
        submission["manifests"]["fact"] = "not-a-hash"
    with pytest.raises(ValueError):
        score(dataset, submission)


def test_supported_prediction_requires_expected_provenance():
    dataset = load_dataset(DATA)
    submission = answers(dataset)
    p = next(p for p in submission["predictions"] if p["source_ids"])
    p["source_ids"] = ["foreign-source"]
    assert score(dataset, submission)["blocking_failures"] >= 1


def test_model_submission_cannot_omit_actual_output_text():
    dataset = load_dataset(DATA)
    submission = answers(dataset)
    submission["mode"] = "model_submission"
    with pytest.raises(ValueError, match="Actual model answer text required"):
        score(dataset, submission)


@pytest.mark.parametrize("content", ['{"version":1,"version":2}', '{"value":NaN}'])
def test_ambiguous_evaluation_json_is_rejected(tmp_path, content):
    from evaluation.scoring import read_json

    path = tmp_path / "invalid.json"
    path.write_text(content)
    with pytest.raises(ValueError):
        read_json(path)


def test_cli_writes_an_explicitly_synthetic_non_approval_report(tmp_path, monkeypatch):
    import sys
    from evaluation.scoring import main

    dataset = load_dataset(DATA)
    predictions = tmp_path / "predictions.json"
    predictions.write_text(json.dumps(answers(dataset)))
    output = tmp_path / "report.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "score",
            "--dataset",
            str(DATA),
            "--predictions",
            str(predictions),
            "--output",
            str(output),
        ],
    )
    assert main() == 0
    report = json.loads(output.read_text())
    assert report["mode"] == "offline_fixture" and not report["eligible_for_release"]
