/** Rebuild README benchmark SVGs and exact-value tables. Node.js; no dependencies. */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const data = JSON.parse(fs.readFileSync(path.join(root, 'docs/benchmarks/results.json'), 'utf8'));
const out = path.join(root, 'docs/assets/benchmarks');
fs.mkdirSync(out, { recursive: true });
const esc = s => String(s).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
const palettes = {
  light: { bg: '#ffffff', panel: '#ffffff', ink: '#1f2328', muted: '#59636e', border: '#dce3e8', grid: '#edf0f2', accent: '#087f63', accentSoft: '#e9f5ef', bar: '#b4c2cf', connector: '#9eacb9' },
  dark: { bg: '#0d1117', panel: '#0d1117', ink: '#e6edf3', muted: '#a0acb8', border: '#303b46', grid: '#202933', accent: '#52d6ab', accentSoft: '#142c27', bar: '#586b7d', connector: '#6e8193' }
};
function text(x, y, value, size = 20, color = 'ink', extra = '') {
  return `<text x="${x}" y="${y}" class="${color}" font-size="${size}" ${extra}>${esc(value)}</text>`;
}
function wrapSvg(width, height, title, description, body, p) {
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" aria-labelledby="title desc">
<title id="title">${esc(title)}</title><desc id="desc">${esc(description)}</desc>
<style>text{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif;font-variant-numeric:tabular-nums}.ink{fill:${p.ink}}.muted{fill:${p.muted}}.accent{fill:${p.accent}}</style>
<rect width="${width}" height="${height}" fill="${p.bg}"/>
${body}
</svg>\n`;
}
function validateScore(value) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0 || value > 100) throw new Error(`Invalid percentage: ${value}`);
}
for (const b of data.benchmarks) for (const r of b.rows) validateScore(r.score);
for (const r of data.reasoning.rows) { validateScore(r.disabled); validateScore(r.high); }

function wrapLabel(value, limit) {
  const lines = [];
  for (const word of value.split(' ')) {
    if (!lines.length || (lines.at(-1) + ' ' + word).length > limit) lines.push(word);
    else lines[lines.length - 1] += ' ' + word;
  }
  return lines;
}
function benchmarkPanel(b, p, x, y, width, height) {
  const rows = [...b.rows].sort((a, z) => z.score - a.score);
  const left = 56, right = width - 20, top = b.scope ? 100 : 80, bottom = height - 132;
  const step = (right - left) / rows.length, barWidth = Math.min(76, step * .57);
  const scale = score => bottom - score / 100 * (bottom - top);
  let s = `<g transform="translate(${x} ${y})"><rect x="1" y="1" width="${width - 2}" height="${height - 2}" rx="12" fill="${p.panel}" stroke="${p.border}"/>`;
  s += text(22, 37, b.name, 25, 'ink', 'font-weight="650"');
  if (b.scope) s += text(22, 64, b.scope, 17, 'muted');
  s += text(22, b.scope ? 85 : 64, 'Score (%)', 14, 'muted');
  for (const tick of [0, 25, 50, 75, 100]) {
    const ty = scale(tick);
    s += `<line x1="${left}" y1="${ty}" x2="${right}" y2="${ty}" stroke="${tick === 0 ? p.border : p.grid}"/>`;
    s += text(left - 11, ty + 5, String(tick), 15, 'muted', 'text-anchor="end"');
  }
  rows.forEach((r, i) => {
    const cx = left + step * (i + .5), ours = r.agent === 'Copanion', ty = scale(r.score);
    s += `<rect x="${cx - barWidth / 2}" y="${ty}" width="${barWidth}" height="${bottom - ty}" rx="3" fill="${ours ? p.accent : p.bar}" data-score="${r.score}"/>`;
    s += text(cx, ty - 10, r.score.toFixed(2), 21, ours ? 'accent' : 'ink', `text-anchor="middle" font-weight="${ours ? 650 : 500}"`);
    const limit = Math.max(10, Math.floor(step / 10));
    let ly = bottom + 27;
    for (const line of wrapLabel(r.agent, limit)) {
      s += text(cx, ly, line, 18, ours ? 'accent' : 'ink', `text-anchor="middle" font-weight="${ours ? 650 : 500}"`);
      ly += 21;
    }
    for (const line of wrapLabel(r.model, limit + 1)) {
      s += text(cx, ly, line, 16, 'muted', 'text-anchor="middle"');
      ly += 19;
    }
    s += text(cx, ly, r.effort, 16, 'muted', 'text-anchor="middle"');
    if (ly > height - 10) throw new Error(`Label outside panel: ${b.name}/${r.agent}`);
  });
  return s + '</g>';
}
function overview(p, mobile) {
  const [terminal, job, code, security] = data.benchmarks;
  const panels = mobile ? [[terminal, 0, 52, 720, 386], [job, 0, 458, 720, 386], [code, 0, 864, 720, 386], [security, 0, 1270, 720, 386]]
    : [[terminal, 0, 52, 760, 386], [job, 782, 52, 338, 386], [code, 0, 460, 1120, 358], [security, 0, 840, 1120, 358]];
  const width = mobile ? 720 : 1120, height = mobile ? 1676 : 1218;
  let body = `<rect x="3" y="12" width="13" height="13" rx="3" fill="${p.accent}"/>` + text(25, 24, 'Copanion', 18);
  body += `<rect x="153" y="12" width="13" height="13" rx="3" fill="${p.bar}"/>` + text(175, 24, 'Other agents', 18, 'muted');
  for (const [b, x, y, w, h] of panels) body += benchmarkPanel(b, p, x, y, w, h);
  return wrapSvg(width, height, 'Performance across agent benchmarks', 'Vertical bars compare agents on four benchmarks. Models and reasoning settings are listed under each bar. Copanion scores: TerminalBench 2.1 79.78%, JobBench 33.07%, WorkBuddy Code 78.40%, WorkBuddy Security 64.01%. Each panel has a zero-based 0–100% scale.', body, p);
}
function reasoning(p, mobile) {
  const width = mobile ? 720 : 1120, height = 548;
  const left = 62, right = width - 24, top = 146, bottom = 445;
  const step = (right - left) / data.reasoning.rows.length;
  const barWidth = Math.min(53, step * .34), gap = mobile ? 5 : 8;
  const scale = score => bottom - score / 100 * (bottom - top);
  let body = `<rect x="1" y="1" width="${width - 2}" height="${height - 2}" rx="12" fill="${p.panel}" stroke="${p.border}"/>`;
  body += text(24, 39, 'SWE-bench Verified', 25, 'ink', 'font-weight="650"');
  body += text(24, 67, 'GPT-5.4 · 500 tasks · official scorer', 18, 'muted');
  const legendX = mobile ? 220 : 641, highX = mobile ? 461 : 882;
  body += `<rect x="${legendX}" y="90" width="15" height="15" rx="2" fill="${p.bar}"/>`;
  body += text(legendX + 24, 104, 'Reasoning disabled', 18, 'muted');
  body += `<rect x="${highX}" y="90" width="15" height="15" rx="2" fill="${p.accent}"/>`;
  body += text(highX + 24, 104, 'High reasoning', 18, 'muted');
  body += text(24, 123, 'Resolve rate (%)', 16, 'muted');
  const ourIndex = data.reasoning.rows.findIndex(r => r.agent === 'Copanion');
  body += `<rect x="${left + ourIndex * step + 3}" y="${top - 14}" width="${step - 6}" height="${bottom - top + 75}" rx="7" fill="${p.accentSoft}"/>`;
  for (const tick of [0, 25, 50, 75, 100]) {
    const ty = scale(tick);
    body += `<line x1="${left}" y1="${ty}" x2="${right}" y2="${ty}" stroke="${tick === 0 ? p.border : p.grid}"/>`;
    body += text(left - 12, ty + 6, String(tick), 16, 'muted', 'text-anchor="end"');
  }
  for (const [i, r] of data.reasoning.rows.entries()) {
    const cx = left + (i + .5) * step, ours = r.agent === 'Copanion';
    for (const [field, x, color] of [['disabled', cx - gap / 2 - barWidth, p.bar], ['high', cx + gap / 2, p.accent]]) {
      const ty = scale(r[field]);
      body += `<rect x="${x}" y="${ty}" width="${barWidth}" height="${bottom - ty}" rx="3" fill="${color}" data-score="${r[field]}"/>`;
      body += text(x + barWidth / 2, ty - 11, r[field].toFixed(1), mobile ? 18 : 22, field === 'high' && ours ? 'accent' : 'ink', 'text-anchor="middle" font-weight="600"');
    }
    body += text(cx, bottom + 29, r.agent, mobile ? 19 : 22, ours ? 'accent' : 'ink', `text-anchor="middle" font-weight="${ours ? 650 : 500}"`);
    body += text(cx, bottom + 52, '+' + (r.high - r.disabled).toFixed(1) + ' pp', 16, ours ? 'accent' : 'muted', 'text-anchor="middle"');
  }
  body += text(24, height - 17, 'pp = percentage points', 16, 'muted');
  return wrapSvg(width, height, 'SWE-bench Verified', data.reasoning.rows.map(r => `${r.agent}: reasoning disabled ${r.disabled}%, high reasoning ${r.high}%`).join('; ') + '. All results use GPT-5.4 on 500 tasks. Differences are percentage points.', body, p);
}
for (const [theme, p] of Object.entries(palettes)) for (const mobile of [false, true]) {
  const suffix = `${theme}${mobile ? '-mobile' : ''}.svg`;
  fs.writeFileSync(path.join(out, 'agent-benchmarks-' + suffix), overview(p, mobile));
  fs.writeFileSync(path.join(out, 'reasoning-effort-' + suffix), reasoning(p, mobile));
}
let doc = `# Agent benchmarks

[Back to the project README](../README.md#benchmark-performance)

Copanion is evaluated on general-purpose agent benchmarks covering terminal, coding, and security tasks. The results below compare agents across these benchmarks and examine reasoning effort on SWE-bench Verified.

Each result lists the agent, model, and reasoning effort used. Scores are reported as percentages for each benchmark.

## Performance across agent benchmarks
`;
for (const b of data.benchmarks) {
  doc += `\n### ${b.name}\n`;
  doc += `\n[Official benchmark](${b.url}) · [Dataset](${b.dataset_url})\n`;
  if (b.scored !== undefined) doc += `\nWe evaluate all agents on the full dataset (**${b.total} tasks**).\n`;
  if (b.partial_timeout_scores) doc += `\nThe aggregate score includes partial and timeout scores according to the benchmark's scoring rules. Evaluation stays within the benchmark's prescribed time limits.\n`;
  doc += `\n| Agent | Model | Reasoning effort | Score (%) |\n| --- | --- | --- | ---: |\n`;
  for (const r of b.rows) doc += `| ${r.agent === 'Copanion' ? '**Copanion**' : r.agent} | ${r.model} | ${r.effort} | ${r.score.toFixed(2)} |\n`;
}
doc += `\n## Reasoning effort on SWE-bench Verified

[Official benchmark](${data.reasoning.url}) · [Dataset](${data.reasoning.dataset_url})

All six agents use **GPT-5.4** (model version **2026-03-05**) on **500 tasks**, evaluated with the **official Docker harness**. Each agent is evaluated with reasoning disabled and with high reasoning effort. Scores measure the percentage of tasks resolved; changes are expressed in percentage points.

| Agent | Reasoning disabled (%) | High reasoning (%) | Change (percentage points) |
| --- | ---: | ---: | ---: |
`;
for (const r of data.reasoning.rows) doc += `| ${r.agent === 'Copanion' ? '**Copanion**' : r.agent} | ${r.disabled.toFixed(1)} | ${r.high.toFixed(1)} | +${(r.high - r.disabled).toFixed(1)} |\n`;
fs.writeFileSync(path.join(root, 'docs/benchmarks.md'), doc);
console.log('Generated 8 SVG assets and benchmark tables.');
