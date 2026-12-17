"""SDK-shaped asynchronous streams for offline provider tests."""
from types import SimpleNamespace


class FakeStream:
    def __init__(self, events):
        self.events = events
        self.closed = False

    async def __aiter__(self):
        for event in self.events:
            if isinstance(event, Exception):
                raise event
            yield event

    async def close(self):
        self.closed = True


def chat_stream(response):
    choices = []
    for index, choice in enumerate(response.choices):
        message = choice.message
        data = message.model_dump(exclude_none=True) if hasattr(message, "model_dump") else vars(message).copy()
        calls = data.get("tool_calls") or []
        data["tool_calls"] = []
        for i, call in enumerate(calls):
            if not isinstance(call, dict):
                call = vars(call).copy()
                call["function"] = vars(call["function"]).copy()
            data["tool_calls"].append({**call, "index": i})
        data = {k: v for k, v in data.items() if v is not None}
        choices.append(SimpleNamespace(
            index=index, finish_reason=getattr(choice, "finish_reason", None) or "stop",
            delta=SimpleNamespace(model_dump=lambda exclude_none=True, d=data: d),
        ))
    return FakeStream([SimpleNamespace(
        id=getattr(response, "id", "test"), choices=choices,
        usage=getattr(response, "usage", None),
    )])
