# Interactive exploration replay

This is a local, downloadable artifact. No website deployment or model service
is required.

## Open the replay

Clone or download this repository, then open [index.html](index.html) in a
browser. Keep the whole replay directory together for GIF downloads and audit
links. GitHub displays HTML as source; download it before opening it.

If your browser restricts local files, run this from the repository root:

```bash
python -m http.server 8765 --bind 127.0.0.1 --directory examples/recommendation/artifacts/replay
```

Open **http://127.0.0.1:8765/**. The replay has four switchable views:
Recommendation / Copanion, Recommendation / Codex, PostTrainBench / Copanion,
and PostTrainBench / Codex. Select a node for its hypothesis, implementation,
parent evidence and result. Playback, scrubbing, search and GIF downloads are
preserved. The interface is entirely in English.

## Files and source

- [index.html](index.html): prebuilt self-contained viewer with embedded data.
- [../replay-src/](../replay-src/): templates, CSS and interaction JavaScript.
- [../../../../scripts/demo/build_site.py](../../../../scripts/demo/build_site.py):
  rebuild script using only the Python standard library.
- [replay-data.json](replay-data.json): normalized evidence for all four views.
- [evidence-audit.json](evidence-audit.json): evidence counts and original hashes.
- [publication-audit.json](publication-audit.json): source export notes.
- [gifs/](gifs/): tree-and-curve animations used in the main README.

Rebuild from the repository root with:

```bash
python scripts/demo/build_site.py
```

For fresh recommendation experiments, see the [reproduction guide](../../README.md).
The GPQA views are preserved visualization artifacts; this example does not
provide a GPQA training reproduction.

## Study scope

| Study | Preserved records | Comparable evaluations | Baseline | Best observed |
| --- | ---: | ---: | ---: | ---: |
| Recommendation / Copanion | 268 | 143 | 0.1234904210 | 0.1327635367 |
| Recommendation / Codex | 757 | 125 | 0.1234904210 | 0.1316689766 |
| GPQA / Copanion | 52 | 25 | 9 / 50 | 25 / 50 |
| GPQA / Codex | 25 | 21 | 7 / 50 | 20 / 50 |

**Recommendation.** Equal-weight mean of 24 raw Search validation metrics:
NDCG@10, HR@10, NDCG@20, and HR@20 across Beauty, Sports, Toys, Games, Yelp, and
ML-1M, seed 42. The preserved snapshot is from October 23, 2026. The tree keeps
excluded and partial records; only comparable complete results update the curve.

**PostTrainBench / GPQA.** The first 50 official GPQA Main development records,
starting from Qwen3-4B-Base, with `max_tokens=16000`. The original study was
preserved on October 19, 2026. Displayed scores and gains are absolute counts out
of 50, not a score across the entire PostTrainBench suite. The original arms used
different option permutations and API environments. The Codex trajectory combines
C01–C14 with a research skill and C15–C24 without the skill but with inherited
history. It is not a fresh no-skill control. Copanion V16 and its descendant V22
both reached 25/50; these are not independent replications.

**Reading the replay.** Green nodes reached the best observed comparable score
at result completion. That color persists after a later improvement. The step
curve is the best observed scalar result, not Pareto hypervolume or a claim of
statistical significance. Other comparable results remain as gray points. Solid
edges indicate documented method-parent or derivation relationships; dashed edges
indicate recorded source ancestry. Missing parents remain unresolved.

The x-axis follows evidence-event sequence. Waiting is compressed, so it does
not measure elapsed time or compute efficiency. Records include diagnostics,
repairs, configurations, and partial results, not just independent hypotheses.
Tree shape alone does not establish a causal Memory or UCT advantage.

The November 9, 2026 display export supplies the existing layout and animations.
The export makes machine-specific paths portable and clarifies the GPQA Codex
protocol note. Scientific IDs, parent relationships, scores, timestamps, and
event ordering are preserved. Original source hashes identify archived evidence;
the full raw training artifacts are not part of the website.
