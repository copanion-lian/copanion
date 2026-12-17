"""Ensure prompt understanding and rendering never cross provider routes."""
import base64
import json
from io import BytesIO

import httpx
import pytest
from openai import AzureOpenAI
from PIL import Image
from copanion.tools.vision.text_to_image import TextToImageTool


def png():
    output = BytesIO()
    Image.new('RGB', (16, 16), 'white').save(output, format='PNG')
    return output.getvalue()


def clients_tool(tmp_path, monkeypatch, prompt_handler, image_handler):
    prompt_client = AzureOpenAI(
        azure_endpoint='https://prompt.example.openai.azure.com',
        api_key='test', api_version='2025-04-01-preview', max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(prompt_handler)),
    )
    image_client = AzureOpenAI(
        azure_endpoint='https://image.example.openai.azure.com',
        api_key='test', api_version='2025-04-01-preview', max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(image_handler)),
    )
    tool = TextToImageTool(
        base_path=str(tmp_path), api_mode='images', model='gpt-image-2.5-sunburst',
        responses_model='gpt-5.4_2026-03-05',
        responses_endpoint='https://prompt.example.openai.azure.com',
        endpoint='https://image.example.openai.azure.com',
    )
    monkeypatch.setattr(tool, '_build_client', lambda: image_client)
    def prompt_factory(**kwargs):
        assert kwargs['endpoint'] == tool._responses_endpoint
        return prompt_client
    monkeypatch.setattr('copanion.tools.vision.client_factory.build_openai_client', prompt_factory)
    return tool


def prompt_response():
    return httpx.Response(200, json={
        'id': 'resp_prompt', 'object': 'response', 'created_at': 0,
        'model': 'gpt-5.4_2026-03-05', 'status': 'completed',
        'output': [{'type': 'message', 'id': 'msg', 'role': 'assistant',
                    'status': 'completed', 'content': [{'type': 'output_text',
                    'text': 'Draw an encoder then a decoder. Label as unevaluated.', 'annotations': []}]}],
    })


@pytest.mark.asyncio
@pytest.mark.parametrize('edit', [False, True])
async def test_split_provider_requests_and_provenance(tmp_path, monkeypatch, edit):
    import asyncio
    prompts, images, sleeps = [], [], []
    def prompt_handler(request):
        assert str(request.url).startswith('https://prompt.example.openai.azure.com/')
        assert request.url.path.endswith('/openai/responses')
        assert 'x-ms-oai-image-generation-deployment' not in request.headers
        body = json.loads(request.content)
        assert body['model'] == 'gpt-5.4_2026-03-05'
        assert 'tools' not in body
        assert any(item['type'] == 'input_file' for item in body['input'][0]['content'])
        prompts.append(body)
        if len(prompts) == 1:
            return httpx.Response(429, headers={'retry-after': '75'}, json={'message': 'slow down'})
        return prompt_response()
    def image_handler(request):
        assert request.url.host == 'image.example.openai.azure.com'
        assert 'gpt-5.4' not in str(request.url)
        images.append(request)
        if len(images) <= 4:
            return httpx.Response(429, json={'message': 'Try again in 17 seconds.'})
        if edit:
            assert request.url.path.endswith('/images/edits')
            assert b'image/png' in request.content
            assert b'encoder then a decoder' in request.content
        else:
            assert request.url.path.endswith('/images/generations')
            body = json.loads(request.content)
            assert body['model'] == 'gpt-image-2.5-sunburst'
            assert body['prompt'].startswith('Draw an encoder')
        return httpx.Response(200, json={'created': 0, 'data': [{'b64_json': base64.b64encode(png()).decode()}]})
    async def sleep(delay):
        sleeps.append(delay)
    monkeypatch.setattr(asyncio, 'sleep', sleep)
    tool = clients_tool(tmp_path, monkeypatch, prompt_handler, image_handler)
    (tmp_path / 'notes.txt').write_text('Scientific evidence: encoder then decoder.')
    inputs = {}
    if edit:
        (tmp_path / 'previous.png').write_bytes(png())
        inputs = {'reference_images': ['previous.png'], 'action': 'edit'}
    result = await tool.execute(prompt='Draw method.', attachments=['notes.txt'], output_dir='figures', **inputs)
    assert 'generated successfully' in result
    assert sleeps == [75.] + [17.] * 4
    assert len(prompts) == 2 and len(images) == 5
    manifest = json.loads((tmp_path / 'figures/output_manifest.json').read_text())
    assert manifest['api'] == 'images'
    assert manifest['prompt_endpoint'] == tool._responses_endpoint
    assert manifest['image_endpoint'] == tool._endpoint
    assert manifest['model'] == 'gpt-image-2.5-sunburst'
    assert manifest['revised_prompt'].startswith('Draw an encoder')


@pytest.mark.asyncio
async def test_understanding_failure_never_draws(tmp_path, monkeypatch):
    tool = clients_tool(tmp_path, monkeypatch,
        lambda request: httpx.Response(404, json={'error': {'code': 'DeploymentNotFound'}}),
        lambda request: pytest.fail('must not draw after prompt understanding fails'))
    result = await tool.execute(prompt='Draw.', output_dir='figures')
    assert 'Error' in result
    assert not list((tmp_path / 'figures').glob('*.png'))


@pytest.mark.asyncio
async def test_trapi_chat_pdf_to_images(tmp_path, monkeypatch):
    import fitz
    seen = []
    def prompt_handler(request):
        assert request.url.path.endswith('/deployments/gpt-5.4_2026-03-05/chat/completions')
        body = json.loads(request.content)
        text = str(body['messages'])
        assert 'Observed graph' in text and 'paper.pdf' in text
        seen.append('prompt')
        return httpx.Response(200, json={
            'id': 'chat_test', 'object': 'chat.completion', 'created': 0,
            'model': 'gpt-5.4_2026-03-05',
            'choices': [{'index': 0, 'finish_reason': 'stop',
                         'message': {'role': 'assistant', 'content': 'Draw observed graph then encoder.'}}],
        })
    def image_handler(request):
        assert request.url.host == 'trapi.research.microsoft.com'
        assert request.url.path.endswith('/deployments/gpt-image-1/images/generations')
        assert json.loads(request.content)['prompt'] == 'Draw observed graph then encoder.'
        seen.append('image')
        return httpx.Response(200, json={'created': 0, 'data': [{'b64_json': base64.b64encode(png()).decode()}]})
    tool = clients_tool(tmp_path, monkeypatch, prompt_handler, image_handler)
    endpoint = 'https://trapi.research.microsoft.com/gcr/shared'
    tool._responses_endpoint = tool._endpoint = endpoint
    tool._model = tool._azure_image_deployment = 'gpt-image-1'
    image_client = AzureOpenAI(azure_endpoint=endpoint, api_key='test', api_version='2025-04-01-preview',
                             http_client=httpx.Client(transport=httpx.MockTransport(image_handler)))
    monkeypatch.setattr(tool, '_build_client', lambda: image_client)
    with fitz.open() as doc:
        doc.new_page().insert_text((30, 30), 'Observed graph -> encoder; no experimental results.')
        doc.save(tmp_path / 'paper.pdf')
    result = await tool.execute(prompt='Generate a method overview figure based on the attached paper.',
                                attachments=['paper.pdf'], action='generate',
                                output_dir='paper/figures', filename='method_overview')
    assert 'generated successfully' in result
    assert seen == ['prompt', 'image']
    assert (tmp_path / 'paper/figures/method_overview.png').is_file()
    assert (tmp_path / 'paper/figures/method_overview.pdf').is_file()
    manifest = json.loads((tmp_path / 'paper/figures/method_overview_manifest.json').read_text())
    assert manifest['prompt_api'] == 'chat_completions'
    assert manifest['prompt_endpoint'] == manifest['image_endpoint'] == endpoint
