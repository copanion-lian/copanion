"""Terminal provider errors retain their identity for infrastructure recovery."""

import asyncio

import httpx
import pytest

from copanion.core.exceptions import LLMError
from copanion.llm.openai_client import OpenAIClient


@pytest.mark.parametrize("error", [httpx.ReadTimeout(""), httpx.ConnectError(""), RuntimeError("invalid configuration")])
def test_terminal_call_preserves_exception_type_and_cause(error):
    client = object.__new__(OpenAIClient)
    client.use_responses_api = True

    async def fail(*args, **kwargs):
        raise error

    client._call_responses_api = fail
    with pytest.raises(LLMError) as caught:
        asyncio.run(client.call("system", [{"role": "user", "content": "task"}]))

    assert type(error).__name__ in str(caught.value)
    assert caught.value.__cause__ is error
    if str(error):
        assert str(error) in str(caught.value)
