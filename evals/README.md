# Accuracy tests

How well does the pipeline read labels, and what gets past its guards when it is wrong?

| File | What it holds |
|---|---|
| `labels.jsonl` | 60 short label phrases with the right animal source and alcohol status, including traps such as "turkey bacon", "cetearyl alcohol" and "PU leather" |
| `pages.jsonl` | 24 invented product pages: plain labels, unusual headings, wrong or missing barcodes, recipes, and pages that try to instruct the reader |
| `run.py` | Scores a system and writes `results/` |

Every product, brand and page is invented. Expected answers follow from the wording alone. The set is small and built to be hard, so read the scores as a list of known weak spots, not as accuracy on real traffic.

## Results

| System | Label phrases | Pork found when stated | Pages right | Wrong text that passed the guards |
|---|---|---|---|---|
| Rules only | 53 of 60 | 7 of 7 | 14 of 24 | 5 of 24 |
| Claude (`claude-haiku-5-5` by default) | not applicable | not applicable | not yet run | not yet run |

What the rules result shows, in full in [`results/rules.md`](results/rules.md):

- **Misses are safe.** Five pages use wording the rules do not know. Nothing is stored and the research gap stays open.
- **The word-for-word check is not enough alone.** On five pages the rules copied real page text that was not the label: a line after the list, a recipe, or another product's ingredients. It is on the page, so the check passes.
- **Plant "milks", vegetable broth and microbial rennet** are read as animal-derived. That errs on the cautious side, but it is still wrong.

## Run it

```bash
python -m evals.run                    # rules only: free and offline
python -m evals.run --system model     # Claude: needs ANTHROPIC_API_KEY, reports cost and time per page
```

The rules scores are checked on every push, so a change that moves them has to be deliberate. The Claude run is a separate workflow, started by hand.
