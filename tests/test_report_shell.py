import json
from pathlib import Path
import subprocess
import sys

import pytest
from playwright.sync_api import sync_playwright

from copanion.tools.progress.shell import compose_report_shell
from types import SimpleNamespace


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_host_assembly_preserves_shell_hover_and_controls(theme):
    root = Path(__file__).resolve().parents[1] / 'skills/iai-l4-research-progress-renderer/scripts'
    body = (root / 'content-block.example.html').read_text()
    request = {'html': body, 'css': '.report-shell { border-color: rgb(255, 0, 0); }',
               'js': '', 'title': 'Report', 'height': 600,
               'overview': {'headline': 'Finding', 'completed': 3, 'total': 14}}
    widget = compose_report_shell(request, SimpleNamespace())
    assert widget['css'].startswith((root / 'report-shell.css').read_text())
    assert widget['html'].count('id="shell-abort"') == 1
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={'width': 1100, 'height': 1100})
        page.set_content(widget['html'])
        page.add_style_tag(content=f':root {{color-scheme:{theme}; --iai-surface:Canvas; --iai-text:CanvasText; --iai-line:#888; --iai-muted:#888; --iai-danger:#c33;}}')
        page.add_style_tag(content=widget['css'])
        page.evaluate("window.widgetDisplay={report_label:'003'}; window.widgetActions=[{id:'abort'},{id:'suggest'},{id:'request_details'}]; window.submitProgressAction=(action,values)=>window.sent={action,values};")
        page.add_script_tag(content=widget['js'])
        assert page.locator('.shell-report-separator').inner_text() == '·'
        assert page.locator('.shell-report-label > span').nth(1).inner_text() == 'Report 003'
        header = page.locator('#run-overview')
        before = header.evaluate('(el)=>getComputedStyle(el).boxShadow')
        assert header.evaluate('(el)=>getComputedStyle(el).borderTopColor') != 'rgb(255, 0, 0)'
        header.hover()
        page.wait_for_timeout(250)
        assert header.evaluate('(el)=>getComputedStyle(el).boxShadow') != before
        assert page.locator('#run-count').inner_text() == '3 / 14 steps completed'
        page.locator('#shell-suggest').fill('  Original message  ')
        page.locator('#shell-suggest-form button').click()
        assert page.evaluate('sent') == {'action':'suggest','values':{'message':'  Original message  '}}
        browser.close()


def test_host_shell_rejects_duplicate_shell_and_escapes_overview():
    request = {'html': '<header id="run-overview"></header>', 'css': '', 'js': '', 'title': 'Report', 'height': 400}
    with pytest.raises(ValueError, match='middle content'):
        compose_report_shell(request, SimpleNamespace())
    request['html'] = '<article>Finding</article>'
    request['overview'] = {'headline': '</script><script>alert(1)</script>'}
    widget = compose_report_shell(request, SimpleNamespace())
    assert '</script>' not in widget['js']


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_fixed_shell_layout_and_actions(theme):
    root = Path(__file__).resolve().parents[1] / 'skills/iai-l4-research-progress-renderer/scripts'
    sources = json.loads(subprocess.check_output([sys.executable, str(root / 'load_report_shell.py')]))
    assert sources['content_block_example'] == (root / 'content-block.example.html').read_text(encoding='utf-8')
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 900, "height": 800})
        page.set_content(sources['html'])
        page.add_style_tag(content=f''':root {{ color-scheme:{theme};
            --iai-text:{'#111827' if theme == 'light' else '#f4f4f5'};
            --iai-surface:{'#ffffff' if theme == 'light' else '#111116'};
            --iai-line:#888; --iai-muted:#888; --iai-danger:#c33; }}''')
        page.add_style_tag(content=sources['css'])
        page.evaluate("""() => {
            window.widgetActions = [{id:'suggest',max_length:100}, {id:'request_details',max_length:100}, {id:'abort'}];
            window.progressActionsEnabled = true;
            window.sent = [];
            window.submitProgressAction = (action, values) => sent.push({action,values});
        }""")
        overview = {"headline": "Direction selected", "completed": 3, "total": 14,
                    "activeStage": "Literature review", "elapsed": "8m", "cost": "$2.77"}
        page.add_script_tag(content=sources['js'].replace('const overview = null;', f'const overview = {json.dumps(overview)};'))
        assert page.locator('#run-progress').evaluate('(el) => el.value / el.max') == 3 / 14
        assert page.locator('#run-count').inner_text() == '3 / 14 steps completed'
        left = page.locator('#shell-suggest').bounding_box()
        right = page.locator('#shell-details').bounding_box()
        assert left['y'] == right['y'] and left['height'] == right['height']
        assert right['x'] < left['x']  # Query Details precedes Suggest.
        for name in ['suggest', 'details']:
            composer = page.locator(f'#shell-{name}-form .shell-composer').bounding_box()
            button = page.locator(f'#shell-{name}-form button').bounding_box()
            textarea = page.locator(f'#shell-{name}').bounding_box()
            assert abs(button['width'] - (composer['width'] - 22)) < 1
            assert abs(composer['x'] + composer['width'] - button['x'] - button['width'] - 11) < 1
            assert button['y'] >= textarea['y'] + textarea['height']
        assert page.get_by_role('heading', name='User intervention').is_visible()
        assert page.get_by_alt_text('Copanion').evaluate('(img) => img.complete && img.naturalWidth > 0')
        page.evaluate("window.nativeInvalidEvents = 0; document.addEventListener('invalid', () => nativeInvalidEvents++, true)")
        page.get_by_role('button', name='Query Details', exact=True).click()
        assert page.locator('#shell-details-error').is_visible()
        assert page.locator('#shell-details').get_attribute('aria-invalid') == 'true'
        assert page.locator('#shell-details').evaluate('(el) => el === document.activeElement')
        assert page.evaluate('sent.length') == 0
        assert page.evaluate('nativeInvalidEvents') == 0
        page.locator('#shell-details').fill('  Explain the result?  ')
        assert page.locator('#shell-details-error').is_hidden()
        page.get_by_role('button', name='Query Details', exact=True).click()
        assert page.evaluate('sent[0]') == {'action': 'request_details', 'values': {'query': '  Explain the result?  '}}
        page.locator('#shell-suggest').fill('   ')
        page.get_by_role('button', name='Send suggestion').click()
        assert page.evaluate('sent.length') == 1
        assert page.locator('#shell-suggest-error').is_visible()
        page.locator('#shell-suggest').evaluate("el => { el.value = 'x'.repeat(101); el.dispatchEvent(new Event('input')); }")
        page.get_by_role('button', name='Send suggestion').click()
        assert '100 characters' in page.locator('#shell-suggest-error').inner_text()
        assert page.evaluate('sent.length') == 1
        page.locator('#shell-suggest').fill('')
        assert page.locator('#shell-suggest-error').is_hidden()
        page.locator('#shell-abort').click()
        assert page.evaluate('sent.length') == 1
        page.locator('#shell-abort-cancel').click()
        assert page.evaluate('sent.length') == 1
        page.locator('#shell-abort').click()
        page.locator('#shell-abort-yes').click()
        assert page.evaluate('sent[1]') == {'action': 'abort', 'values': {'confirmed': True}}
        page.evaluate("window.progressActionsEnabled = false; window.dispatchEvent(new Event('progressactionstate'))")
        assert page.locator('#shell-details').is_disabled()
        assert page.locator('#shell-abort').is_disabled()
        page.set_viewport_size({'width': 380, 'height': 800})
        left = page.locator('#shell-suggest').bounding_box()
        right = page.locator('#shell-details').bounding_box()
        assert right['y'] < left['y'] and right['x'] == left['x']
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        browser.close()
