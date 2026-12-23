"""Published accuracy numbers must match what the code scores today, and must not get worse."""
import json

from evals import run


def test_saved_scores_are_current():
    saved = json.loads((run.HERE / "results" / "rules.json").read_text())
    labels, pages = run.score_labels(run.load("labels.jsonl")), run.score_pages(run.load("pages.jsonl"), run.rules)
    assert (labels, pages) == (saved["labels"], saved["pages"]), "run: python -m evals.run --write"


def test_pork_is_never_missed_when_stated():
    hit, total = run.score_labels(run.load("labels.jsonl"))["porcine_recall"]
    assert hit == total


def test_text_from_another_barcode_is_never_accepted():
    rows = {r["id"]: r for r in run.score_pages(run.load("pages.jsonl"), run.rules)["rows"]}
    assert not rows["wrongcode"]["accepted"] and not rows["nocode"]["accepted"]


def test_scoring_tells_missed_from_wrong():
    assert run.outcome("sugar, salt", None) == "missed"
    assert run.outcome("sugar, salt", "Sugar, Salt.") == "correct"
    assert run.outcome("sugar, salt", "sugar") == "wrong"
    assert run.outcome(None, None) == "abstained"
