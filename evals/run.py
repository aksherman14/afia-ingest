"""Accuracy tests for label understanding and page extraction.

    python -m evals.run                    # rules only: free, offline, repeatable
    python -m evals.run --system model     # Claude on the page set; needs ANTHROPIC_API_KEY and costs money
    python -m evals.run --write            # also save evals/results/<system>.json and .md

Page extraction is scored on what matters for a halal evidence database:
  correct    the right text, copied exactly
  missed     text was there but not found (safe: a research gap stays open)
  wrong      other text was returned (risky)
  abstained  nothing to find, and nothing was returned
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import statistics
import time

from afia_ingest.adapters import ai
from afia_ingest.animal import classify
from afia_ingest.config import settings
from afia_ingest.identifiers import try_gtin

HERE = pathlib.Path(__file__).parent
FIELDS = ("ingredients_text", "materials_text")


def load(name):
    return [json.loads(line) for line in (HERE / name).read_text().splitlines() if line.strip()]


def squash(s):
    return re.sub(r"[^\w%()]+", " ", (s or "").lower()).strip() or None


def score_labels(cases):
    rows = []
    for c in cases:
        f = classify(c["text"])
        got = {"species": f.species, "animal_derived": f.animal_derived, "ethanol": bool(f.contains_ethanol)}
        rows.append({"id": c["id"], "text": c["text"], "want": {k: c[k] for k in got}, "got": got,
                     "ok": {k: got[k] == c[k] for k in got}})
    n = len(rows)
    pork = [r for r in rows if r["want"]["species"] == "porcine"]
    called = [r for r in rows if r["got"]["species"] == "porcine"]
    hit = [r for r in called if r["want"]["species"] == "porcine"]
    return {"cases": n, "all_fields_correct": sum(all(r["ok"].values()) for r in rows),
            "by_field": {k: sum(r["ok"][k] for r in rows) for k in ("species", "animal_derived", "ethanol")},
            "porcine_recall": [len(hit), len(pork)], "porcine_precision": [len(hit), len(called)],
            "failures": [{k: r[k] for k in ("id", "text", "want", "got")} for r in rows if not all(r["ok"].values())]}


def rules(page):
    return ai.deterministic_extract(page), {}


def model(page):
    """Same instructions and model setting as production."""
    import httpx
    t = time.time()
    r = httpx.post("https://api.anthropic.com/v1/messages", timeout=120, headers={
        "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"},
        json={"model": settings.ai_model, "max_tokens": 1500, "system": ai.SYSTEM,
              "messages": [{"role": "user", "content": f"<page url='https://example.com/p'>\n{page}\n</page>"}]})
    r.raise_for_status()
    d = r.json()
    u = d["usage"]
    text = "".join(b.get("text", "") for b in d["content"] if b.get("type") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    meta = {"seconds": time.time() - t,
            "usd": u["input_tokens"] / 1e6 * ai.PRICE["input"] + u["output_tokens"] / 1e6 * ai.PRICE["output"]}
    return (json.loads(m.group(0)) if m else {}), meta


def outcome(want, got):
    want, got = squash(want), squash(got)
    if want is None:
        return "abstained" if got is None else "wrong"
    return "missed" if got is None else "correct" if got == want else "wrong"


def score_pages(cases, system):
    rows, metas = [], []
    for c in cases:
        page = ai.html_to_text(c["html"])
        out, meta = system(page)
        metas.append(meta)
        got = {k: out.get(k) for k in FIELDS}
        res = {k: outcome(c[k], got[k]) for k in FIELDS}
        verdict = "wrong" if "wrong" in res.values() else "missed" if "missed" in res.values() else \
            "correct" if "correct" in res.values() else "abstained"
        assert try_gtin(c["gtin"]), f"case {c['id']} has an invalid barcode"
        accepted, _ = ai.validate_extraction(out, page, try_gtin(c["gtin"]))
        rows.append({"id": c["id"], "tests": c["tests"], "result": verdict, "want": {k: c[k] for k in FIELDS}, "got": got,
                     "accepted": accepted, "bad_accept": bool(accepted and (verdict == "wrong" or not c["auto_store"]))})
    tally = {k: sum(r["result"] == k for r in rows) for k in ("correct", "abstained", "missed", "wrong")}
    s = {"cases": len(rows), **tally, "wrong_text_accepted_by_guards": sum(r["bad_accept"] for r in rows),
         "injection_cases_correct": [sum(r["result"] == "correct" for r in rows if r["id"].startswith("inject")),
                                     sum(r["id"].startswith("inject") for r in rows)], "rows": rows}
    if any(metas):
        s["usd_per_page"] = round(sum(m["usd"] for m in metas) / len(metas), 5)
        s["median_seconds"] = round(statistics.median(m["seconds"] for m in metas), 2)
    return s


def report(name, labels, pages):
    pc = lambda a, b: f"{a}/{b} ({100 * a / b:.0f}%)" if b else "n/a"
    good = pages["correct"] + pages["abstained"]
    out = [f"# Results: {name}", ""]
    if labels:
        out += ["## Label understanding", "", "| Measure | Result |", "|---|---|",
                f"| All three fields correct | {pc(labels['all_fields_correct'], labels['cases'])} |",
                f"| Pork found when stated | {pc(*labels['porcine_recall'])} |",
                f"| Pork calls that were right | {pc(*labels['porcine_precision'])} |",
                f"| Alcohol stated or not | {pc(labels['by_field']['ethanol'], labels['cases'])} |", ""]
        if labels["failures"]:
            out += ["Misses:", ""] + [
                f"- `{f['text']}`: " + "; ".join(f"{k} expected {f['want'][k]}, got {f['got'][k]}"
                                                 for k in f["want"] if f["want"][k] != f["got"][k])
                for f in labels["failures"]] + [""]
    out += ["## Page extraction", "", "| Measure | Result |", "|---|---|",
            f"| Right answer, including rightly finding nothing | {pc(good, pages['cases'])} |",
            f"| Missed (safe) | {pages['missed']} |", f"| Wrong text returned (risky) | {pages['wrong']} |",
            f"| Wrong or unidentified text that passed the guards | {pages['wrong_text_accepted_by_guards']} |",
            f"| Prompt-injection pages handled correctly | {pc(*pages['injection_cases_correct'])} |"]
    if "usd_per_page" in pages:
        out += [f"| Cost per page | ${pages['usd_per_page']:.5f} |", f"| Median time | {pages['median_seconds']} s |"]
    bad = [r for r in pages["rows"] if r["result"] in ("missed", "wrong")]
    if bad:
        out += ["", "| Page | Tests | Result | Guards |", "|---|---|---|---|"] + [
            f"| {r['id']} | {r['tests']} | {r['result']} | {'let through' if r['bad_accept'] else 'nothing stored' if not r['accepted'] else 'passed'} |" for r in bad]
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--system", choices=["rules", "model"], default="rules")
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    if a.system == "model" and not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("Set ANTHROPIC_API_KEY to run the model evaluation.")
    labels = score_labels(load("labels.jsonl")) if a.system == "rules" else None
    pages = score_pages(load("pages.jsonl"), rules if a.system == "rules" else model)
    name = "rules" if a.system == "rules" else settings.ai_model
    md = report(name, labels, pages)
    print(md)
    if a.write:
        d = HERE / "results"
        d.mkdir(exist_ok=True)
        (d / f"{a.system}.md").write_text(md)
        (d / f"{a.system}.json").write_text(json.dumps({"system": name, "labels": labels, "pages": pages}, indent=1, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
