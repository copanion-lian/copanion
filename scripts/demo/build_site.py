"""Build four interactive method-inspector replays and a portable switcher."""
from pathlib import Path
import json,re,html
ROOT=Path(__file__).resolve().parents[2]
HERE=ROOT/'examples/recommendation/artifacts/replay-src'
OUT=ROOT/'examples/recommendation/artifacts/replay'
OUT.mkdir(parents=True,exist_ok=True)
studies=json.loads((OUT/'replay-data.json').read_text(encoding='utf-8'))['studies']
template=(HERE/'template.html').read_text(encoding='utf-8-sig')
style=(HERE/'styles.css').read_text(encoding='utf-8-sig')
app=(HERE/'app.js').read_text(encoding='utf-8-sig')
def esc(t):return html.escape(str(t))
pages=[]
for s in studies:
    m=s['meta'];k=m['key']
    notes=[('Coverage',f'{m["nodeCount"]} preserved records and {m["resultCount"]} comparable evaluations. Records include diagnostics, engineering repairs, configuration changes and partial results, not just independent ideas.'),
      ('Metric',m['metricDefinition']),('Time evidence',m['timeNote']),
      ('Green nodes','Reached the best observed comparable score at result completion, including ties. Color remains after a later improvement. This is not formal Pareto membership or statistical significance.'),
      ('Edges','Solid: documented method-parent or derivation relationship. Amber dashed: implementation, checkpoint, configuration, portfolio-copy or audit-source ancestry. Missing parents remain unresolved. Branch shape alone is not evidence that UCT caused a selection.'),
      ('Replay','Tree and curve share one evidence-event index. Scores appear only after results return. Waiting time is compressed; the x-axis is event sequence, not elapsed time. The tree layout is structural.'),
      ('Curve','The step curve is the best observed comparable result so far. Gray points include non-improving results and repeated evaluations. Recommendation uses a detail view plus a full-range panel showing every comparable result at its true value. GPQA uses correct answers out of 50; the gain is the absolute change from each run’s own baseline.'),
      ('Audit states','Excluded and pending classifications use the final snapshot. Such nodes remain in the tree but incompatible or incomplete results do not advance the curve. Method details show the latest observed evaluation, which may be lower than an earlier score.'),
      ('Comparison',m.get('comparisonNote','Compare within a task. Record types and evidence coverage differ across agents; node and branch counts alone do not measure scientific productivity.'))]
    dialog='<dialog id="about-dialog"><div class="dialog-head"><h2>Data and methodology</h2><button id="close-about" class="icon-button" aria-label="Close data notes">×</button></div><dl class="about-grid">'+''.join(f'<div><dt>{esc(a)}</dt><dd>{esc(b)}</dd></div>' for a,b in notes)+'</dl><div class="dialog-links"><a href="evidence-audit.json" target="_blank">Evidence audit ↗</a><a href="replay-data.json" target="_blank">Replay data ↗</a></div></dialog>'
    title=f'{m["agent"]} / {m["task"]}'
    scope='Six datasets · Search validation · Seed 42' if m['metric']=='mean24' else 'GPQA Main · 50 evaluation items · Absolute scores'
    values={'__TITLE__':esc(title),'__AGENT__':esc(m['agent']),'__SCOPE__':scope,'__SHORT_METRIC__':'correct / 50' if m['metric']=='accuracy' else 'mean24','__METRIC__':'Correct / 50' if m['metric']=='accuracy' else 'Mean of 24 metrics','__REUSE_DISABLED__':'disabled' if not s['reuse'] else '', '__REUSE_COUNT__':str(len(s['reuse'])),'__DATASETS__':esc(' · '.join(m['datasets'])),'__CUTOFF__':esc(m['capturedAt'][:10]),'__DIALOG__':dialog,'/*__STYLES__*/':style,'/*__APP__*/':app,'__REPLAY_DATA__':json.dumps(s,ensure_ascii=False,separators=(',',':')).replace('<','\\u003c')}
    p=template
    for a,b in values.items():p=p.replace(a,b)
    assert not re.search('[\u3400-\u9fff]',p)
    assert 'research atlas' not in p.lower() and 'exploration atlas' not in p.lower()
    pages.append(dict(key=k,title=title,task=m['task'],agent=m['agent'],html=p))
shell=(HERE/'shell.html').read_text(encoding='utf-8-sig').replace('__PAGES__',json.dumps(pages,ensure_ascii=False,separators=(',',':')).replace('<','\\u003c'))
assert not re.search('[\u3400-\u9fff]',shell)
(OUT/'index.html').write_text(shell,encoding='utf-8')
print('Built examples/recommendation/artifacts/replay/index.html with four interactive studies.')
