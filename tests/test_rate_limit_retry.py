"""Provider cooldown regression tests; no network calls or real sleeps."""
from datetime import datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import RateLimitError

from copanion.llm import openai_client as module


def limited(message='Token limit is exceeded.', headers=None):
    response = httpx.Response(429, headers=headers,
                              request=httpx.Request('POST', 'https://example.test'))
    return RateLimitError(message, response=response, body={'message': message})


@pytest.mark.parametrize('headers,message,expected', [
    ({'Retry-After': '34'}, 'Try again in 2 seconds.', 34),
    ({'retry-after-ms': '34500'}, '', 34.5),
    ({'x-ms-retry-after-ms': '32000'}, '', 32),
    ({'retry-after-ms': '1000', 'Retry-After': '34'}, '', 34),
    ({}, 'Token limit is exceeded. Try again in 34 seconds.', 34),
    ({'Retry-After': 'broken'}, 'Try again in 0.5 seconds.', 0.5),
    ({'Retry-After': 'NaN'}, '', None),
    ({'Retry-After': 'inf'}, '', None),
    ({'Retry-After': '-5'}, '', None),
    ({}, 'No cooldown provided.', None),
])
def test_cooldown_formats(headers, message, expected):
    assert module._provider_retry_after(limited(message, headers)) == expected


def test_http_date(monkeypatch):
    monkeypatch.setattr(module.time, 'time', lambda: 1700000000)
    date = format_datetime(datetime.fromtimestamp(1700000034, timezone.utc), usegmt=True)
    assert module._provider_retry_after(limited(headers={'Retry-After': date})) == 34


@pytest.fixture
def retry_client(monkeypatch):
    clock = SimpleNamespace(now=0., sleeps=[])
    # Patch only the module's clock, not asyncio's process-wide monotonic clock.
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: clock.now,
                                                       time=lambda: 1700000000))
    monkeypatch.setattr(module.random, 'random', lambda: 0.5)

    async def sleep(seconds):
        clock.sleeps.append(seconds)
        clock.now += seconds
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    client = object.__new__(module.OpenAIClient)
    client.max_retries = 5
    client._ensure_auth_ready_async = AsyncMock()
    client._hard_deadline_seconds = lambda: 1800
    client._hard_deadline_attempt_limit = lambda: 2
    return client, clock


@pytest.mark.asyncio
@pytest.mark.parametrize('headers,message,cooldown', [
    ({}, 'Token limit is exceeded. Try again in 34 seconds.', 34),
    ({'Retry-After': '120'}, 'Token limit is exceeded.', 120),
])
async def test_waits_until_server_reset_before_next_request(retry_client, headers, message, cooldown):
    client, clock = retry_client
    calls = []

    async def request():
        calls.append(clock.now)
        if clock.now < cooldown:
            raise limited(message, headers)
        return 'ok'

    assert await client._call_with_retry(request) == 'ok'
    assert len(calls) == 2
    assert calls[1] >= cooldown
    assert clock.sleeps == [cooldown + 1.5]


@pytest.mark.asyncio
async def test_cooldown_exceeding_budget_never_retries_early(retry_client):
    client, clock = retry_client
    client._hard_deadline_seconds = lambda: 30
    request = AsyncMock(side_effect=limited('Try again in 34 seconds.'))
    with pytest.raises(RateLimitError):
        await client._call_with_retry(request)
    assert request.await_count == 1
    assert clock.sleeps == []


@pytest.mark.asyncio
async def test_limits_can_recover_after_more_than_five_attempts(retry_client):
    client, clock = retry_client
    request = AsyncMock(side_effect=[limited()] * 8 + ['ok'])
    assert await client._call_with_retry(request) == 'ok'
    assert request.await_count == 9
    assert max(clock.sleeps) == 60


@pytest.mark.asyncio
async def test_persistent_limits_are_bounded_by_wall_deadline(retry_client):
    client, clock = retry_client
    request = AsyncMock(side_effect=limited('Try again in 34 seconds.'))
    with pytest.raises((RateLimitError, httpx.ReadTimeout)):
        await client._call_with_retry(request)
    assert request.await_count > 5
    assert clock.now <= 1800
    assert 1800 - clock.now < 60


@pytest.mark.asyncio
async def test_limits_do_not_consume_network_error_attempts(retry_client):
    client, clock = retry_client
    network_error = httpx.ReadError('connection lost')
    request = AsyncMock(side_effect=[limited()] * 6 + [network_error] * 5)
    with pytest.raises(httpx.ReadError):
        await client._call_with_retry(request)
    assert request.await_count == 11


@pytest.mark.asyncio
async def test_cancellation_during_cooldown_propagates(retry_client, monkeypatch):
    client, clock = retry_client
    monkeypatch.setattr(module.asyncio, 'sleep', AsyncMock(
        side_effect=module.asyncio.CancelledError()))
    request = AsyncMock(side_effect=limited())
    with pytest.raises(module.asyncio.CancelledError):
        await client._call_with_retry(request)
    assert request.await_count == 1


@pytest.mark.asyncio
async def test_missing_cooldown_uses_existing_backoff(retry_client):
    client, clock = retry_client
    request = AsyncMock(side_effect=[limited(), 'ok'])
    assert await client._call_with_retry(request) == 'ok'
    assert clock.sleeps == [2.5]


@pytest.mark.asyncio
async def test_nonretryable_errors_still_fail_immediately(retry_client):
    client, clock = retry_client
    request = AsyncMock(side_effect=ValueError('invalid input'))
    with pytest.raises(ValueError):
        await client._call_with_retry(request)
    assert request.await_count == 1
    assert clock.sleeps == []


def stream_error(message, body=None):
    from openai import APIError
    return APIError(message, request=httpx.Request('POST', 'https://example.test/responses'), body=body)


@pytest.mark.parametrize('message,body,expected', [
    ('Your requests to gpt-5.6-sol in swedencentral have exceeded token rate limit.', None, True),
    ('Token limit is exceeded. Try again in 34 seconds.', None, True),
    ('throttled', {'code': 'rate_limit_exceeded'}, True),
    ('throttled', {'error': {'code': '429'}}, True),
    ('invalid input', {'code': 'invalid_request_error'}, False),
    ('Rate limit exceeded', {'code': 'insufficient_quota'}, False),
    ('content blocked', {'code': 'content_filter'}, False),
])
def test_sdk_stream_rate_limit_classification(message, body, expected):
    exc = stream_error(message, body)
    assert module._is_provider_rate_limit(exc) is expected
    assert module.OpenAIClient._is_retryable(exc) is expected


@pytest.mark.asyncio
async def test_sdk_stream_limit_recovers_without_consuming_attempts(retry_client):
    client, clock = retry_client
    exc = stream_error('Token limit is exceeded. Try again in 34 seconds.')
    request = AsyncMock(side_effect=[exc] * 6 + ['ok'])
    assert await client._call_with_retry(request) == 'ok'
    assert request.await_count == 7
    assert all(delay >= 34 for delay in clock.sleeps)


@pytest.mark.asyncio
async def test_sdk_stream_limits_remain_deadline_bounded(retry_client):
    client, clock = retry_client
    client._hard_deadline_seconds = lambda: 30
    exc = stream_error('Token limit is exceeded. Try again in 34 seconds.')
    request = AsyncMock(side_effect=exc)
    with pytest.raises(type(exc)):
        await client._call_with_retry(request)
    assert request.await_count == 1
    assert not clock.sleeps
