"""Rebuildable result tables, Pareto projections and verified result/source index."""
import csv
from html import escape
from pathlib import Path

from research_state import write


def _plot(path, rows, group):
    objectives = list(group["objectives"])
    if len(objectives) < 2:
        return False
    xkey, ykey = objectives[:2]
    points = [r for r in rows if r.get("valid") and r.get("scope") == "search" and r.get("comparison_key") == group["comparison_key"]]
    if not points:
        return False
    def position(value, values, start, size):
        low, high = min(values), max(values)
        return start + size * ((value-low)/(high-low) if high > low else .5)
    xs, ys = [r["vector"][xkey] for r in points], [r["vector"][ykey] for r in points]
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="900" height="540" viewBox="0 0 900 540">',
             '<rect width="900" height="540" fill="white"/>',
             '<g font-family="Arial,sans-serif" font-size="14" fill="#152338">',
             '<text x="70" y="30" font-size="19">Search results — projection of the full Pareto frontier</text>',
             f'<text x="70" y="54">Blue: full-dimensional frontier; gray: dominated. Dimensions: {len(objectives)}</text>',
             '<path d="M80 80V450H810" fill="none" stroke="#8994a3"/>',
             f'<text x="230" y="505">{escape(xkey)} ({group["objectives"][xkey]} is better)</text>',
             f'<text x="85" y="76">{escape(ykey)} ({group["objectives"][ykey]} is better)</text>']
    for i in range(5):
        xv = min(xs)+(max(xs)-min(xs))*i/4
        yv = min(ys)+(max(ys)-min(ys))*i/4
        parts.extend([f'<text x="{105+665*i/4:.1f}" y="475" text-anchor="middle">{xv:.4g}</text>',
                      f'<text x="5" y="{435-325*i/4:.1f}">{yv:.4g}</text>'])
    for i, row in enumerate(points):
        x = position(row["vector"][xkey], xs, 105, 665)
        y = position(row["vector"][ykey], ys, 430, -325)
        color = "#1763bd" if row["candidate_id"] in group["frontier_ids"] else "#969fa8"
        label_y = y+24+(i%2)*12 if y < 130 else y-10-(i%2)*12
        label_x, anchor = (x-10, "end") if x > 640 else (x+8, "start")
        parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="6" fill="{color}"/>'
                     f'<text x="{label_x:.1f}" y="{label_y:.1f}" text-anchor="{anchor}">{escape(row["candidate_id"])}</text>')
    parts.append('</g></svg>')
    path.write_text("\n".join(parts), encoding="utf-8")
    return True


def render(study, facts, context, delivery):
    """Present the supplied facts and readiness; never perform a second validation."""
    output = study.root / "analysis"
    output.mkdir(exist_ok=True)
    rows = facts["candidates"]
    write(output / "facts.json", facts)
    write(output / "pareto.json", context["population"])
    write(output / "research-memory.json", context["memory"])
    records = []
    for row in rows:
        for objective, value in row.get("vector", {}).items():
            records.append({"candidate": row["candidate_id"], "role": row.get("role", "proposed"), "scope": row["scope"], "comparison": row["comparison_key"],
                            "objective": objective, "value": value, "method_identity": row["method_identity"],
                            "commit": row["revision"]["commit"], **{k: row["sample_summary"][objective][k] for k in ("n", "std")}})
    with (output / "results.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=["candidate", "role", "scope", "comparison", "objective", "value", "method_identity", "commit", "n", "std"])
        writer.writeheader()
        writer.writerows(records)
    table = ["# Recorded results", ""]
    for scope, comparison in dict.fromkeys((r["scope"], r["comparison"]) for r in records):
        table += [f'## {scope} / protocol {comparison[:12]}', "", "| Candidate | Role | Objective | Mean | Seeds | Std |", "|---|---|---|---:|---:|---:|"]
        table += [f'| {r["candidate"]} | {r["role"]} | {r["objective"]} | {r["value"]:.6g} | {r["n"]} | {r["std"] if r["std"] is not None else "—"} |' for r in records if (r["scope"], r["comparison"]) == (scope, comparison)]
        table.append("")
    table += ["", "Comparisons remain separated by protocol in results.csv. Std is seed variability, not a confidence interval.", "", "## Unresolved evidence"]
    table += [f'- {r["candidate_id"]}: {"; ".join(r.get("issues", [])) or r.get("status", "not run")}' for r in rows if not r.get("valid")]
    (output / "results.md").write_text("\n".join(table)+"\n", encoding="utf-8")
    figures = []
    for group in context["population"]["groups"]:
        name = f'pareto-{group["context_id"]}.svg'
        if _plot(output / name, rows, group):
            figures.append(f"analysis/{name}")
    delivery = {**delivery, "figures": figures,
                "index": ["study.json", "events.jsonl", "analysis/facts.json", "analysis/pareto.json",
                          "analysis/research-memory.json", "analysis/results.csv"]}
    issues = delivery["issues"]
    write(output / "delivery.json", delivery)
    (output / "delivery.md").write_text("# Research evidence delivery\n\n" + ("Evidence checks passed." if not issues else "Pending: " + "; ".join(issues))
        + "\n\nSee [results](results.md), [memory](research-memory.json), [versions and evidence](delivery.json).\n"
        + "\n".join(f"- [{Path(f).name}]({Path(f).name})" for f in figures) + "\n", encoding="utf-8")
    return {"output": str(output), **delivery}
