"""Compose model-authored report bodies with the host-owned interface shell."""

import json
from html.parser import HTMLParser
from pathlib import Path


class _BodyParser(HTMLParser):
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        identifier = attrs.get('id', '')
        if tag in {'html', 'head', 'body'} or identifier == 'report-body' or identifier.startswith(('run-', 'shell-')):
            raise ValueError('Submit only middle content modules in html; the host supplies the overview and action shell.')


def shell_directory(agent):
    executor = getattr(agent, 'skill_executor', None)
    skill = executor.get_active_skill() if executor else None
    if skill and skill.name in {
        'iai-l4-research-progress-renderer', 'iai-l3-progress-renderer',
    }:
        root = Path(skill.path)
        return (root.parent if root.is_file() else root) / 'scripts'
    # Source-tree fallback used by standalone publication tools and tests.
    return Path(__file__).resolve().parents[4] / 'skills/iai-l4-research-progress-renderer/scripts'


def compose_report_shell(request, agent):
    _BodyParser().feed(request['html'])
    root = shell_directory(agent)
    html = (root / 'report-shell.html').read_text(encoding='utf-8')
    css = (root / 'report-shell.css').read_text(encoding='utf-8')
    js = (root / 'report-shell.js').read_text(encoding='utf-8')
    overview = json.dumps(request.get('overview'), ensure_ascii=False).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    js = js.replace('const overview = null;', f'const overview = {overview};')
    html = html.replace('<main id="report-body"></main>', '<main id="report-body">' + request['html'] + '</main>')
    return {
        'render_mode': 'generated', 'title': request['title'], 'height': request['height'],
        'html': html,
        # Body styling cannot select the header/action modules outside this scope.
        'css': css + '\n@scope (#report-body) {\n' + request['css'] + '\n}',
        'js': js + '\n;(() => {\n' + request['js'] + '\n})();',
    }
