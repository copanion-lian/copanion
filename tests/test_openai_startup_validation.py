from types import SimpleNamespace
from unittest.mock import Mock
import httpx
import pytest
from openai import RateLimitError
from copanion.llm import openai_client as module


def client(monkeypatch, responses=True):
    monkeypatch.setattr(module, 'get_settings', lambda: SimpleNamespace(agent_reasoning_effort='high'))
    obj = object.__new__(module.OpenAIClient)
    obj.model = 'gpt-5.6-sol_2026-07-09'
    obj.use_responses_api = responses
    obj.max_retries = 1
    obj._ensure_auth_ready_sync = Mock()
    obj.client = Mock()
    obj.client.responses.create.return_value = SimpleNamespace(status='completed')
    return obj


def test_responses_validation_does_not_list_models(monkeypatch):
    obj = client(monkeypatch)
    obj.client.models.list.side_effect = RuntimeError('404 DEPLOYMENT_NOT_FOUND')
    assert obj.validate_config()
    obj.client.models.list.assert_not_called()
    assert obj.client.responses.create.call_args.kwargs['reasoning'] == {'effort': 'high'}
    assert obj.client.responses.create.call_args.kwargs['model'] == obj.model


def test_chat_validation_uses_chat_interface(monkeypatch):
    obj = client(monkeypatch, False)
    assert obj.validate_config()
    obj.client.chat.completions.create.assert_called_once()
    obj.client.responses.create.assert_not_called()
    assert obj.client.chat.completions.create.call_args.kwargs['reasoning_effort'] == 'high'


@pytest.mark.parametrize('responses', [True, False])
@pytest.mark.parametrize('effort', ['disabled', 'off', 'none', '', None, 'adaptive', 'bogus'])
def test_validation_omits_non_api_reasoning_values(monkeypatch, responses, effort):
    obj = client(monkeypatch, responses)
    monkeypatch.setattr(module, 'get_settings', lambda: SimpleNamespace(agent_reasoning_effort=effort))

    def validate_request(**kwargs):
        assert 'reasoning' not in kwargs
        assert 'reasoning_effort' not in kwargs
        return SimpleNamespace(status='completed')

    request = obj.client.responses.create if responses else obj.client.chat.completions.create
    request.side_effect = validate_request
    assert obj.validate_config()
    request.assert_called_once()


@pytest.mark.parametrize('responses', [True, False])
@pytest.mark.parametrize('effort', ['low', 'medium', 'high', 'xhigh', 'extra high'])
def test_validation_normalizes_enabled_reasoning(monkeypatch, responses, effort):
    obj = client(monkeypatch, responses)
    monkeypatch.setattr(module, 'get_settings', lambda: SimpleNamespace(agent_reasoning_effort=effort))
    assert obj.validate_config()
    expected = 'xhigh' if effort == 'extra high' else effort
    if responses:
        assert obj.client.responses.create.call_args.kwargs['reasoning'] == {'effort': expected}
    else:
        assert obj.client.chat.completions.create.call_args.kwargs['reasoning_effort'] == expected


@pytest.mark.parametrize('responses', [True, False])
def test_validation_respects_reasoning_support_override(monkeypatch, responses):
    obj = client(monkeypatch, responses)
    monkeypatch.setattr(module, 'get_settings', lambda: SimpleNamespace(
        agent_reasoning_effort='high', agent_reasoning_effort_supported='false',
    ))
    assert obj.validate_config()
    request = obj.client.responses.create if responses else obj.client.chat.completions.create
    assert 'reasoning' not in request.call_args.kwargs
    assert 'reasoning_effort' not in request.call_args.kwargs


def test_chat_validation_uses_openrouter_reasoning_shape(monkeypatch):
    obj = client(monkeypatch, False)
    obj.base_url = 'https://openrouter.ai/api/v1'
    assert obj.validate_config()
    kwargs = obj.client.chat.completions.create.call_args.kwargs
    assert kwargs['extra_body'] == {'reasoning': {'effort': 'high'}}
    assert 'reasoning_effort' not in kwargs


def test_inference_error_blocks_startup(monkeypatch):
    obj = client(monkeypatch)
    obj.client.responses.create.side_effect = RuntimeError('404 invalid deployment')
    assert not obj.validate_config()


def test_rate_limit_retries_with_server_delay(monkeypatch):
    obj = client(monkeypatch)
    response = httpx.Response(429, headers={'retry-after': '3'}, request=httpx.Request('POST', 'https://example.test/responses'))
    obj.client.responses.create.side_effect = [RateLimitError('rate limited', response=response, body=None), SimpleNamespace(status='completed')]
    sleep = Mock()
    monkeypatch.setattr(module.time, 'sleep', sleep)
    assert obj.validate_config()
    sleep.assert_called_once_with(3.0)
    assert obj.client.responses.create.call_count == 2
