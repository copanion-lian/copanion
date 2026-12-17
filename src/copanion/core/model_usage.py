"""Task-local dispatch for accounting every successful model response."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator, Mapping, Optional


UsageAccountant = Callable[[Optional[Mapping[str, Any]]], None]

_CURRENT_ACCOUNTANT: ContextVar[Optional[UsageAccountant]] = ContextVar(
    "copanion_model_usage_accountant",
    default=None,
)


@contextmanager
def bind_model_usage_accountant(accountant: UsageAccountant) -> Iterator[None]:
    """Bind one agent's accountant for calls in the current async context."""
    token = _CURRENT_ACCOUNTANT.set(accountant)
    try:
        yield
    finally:
        _CURRENT_ACCOUNTANT.reset(token)


@contextmanager
def suspend_model_usage_accounting() -> Iterator[None]:
    """Exclude maintenance calls from the foreground task's usage ledger."""
    token = _CURRENT_ACCOUNTANT.set(None)
    try:
        yield
    finally:
        _CURRENT_ACCOUNTANT.reset(token)


def dispatch_model_usage(response: Mapping[str, Any]) -> bool:
    """Charge a normalized provider response to the active task, if any."""
    accountant = _CURRENT_ACCOUNTANT.get()
    if accountant is None:
        return False
    accountant(response)
    return True


class AccountedModelClient:
    """Transparent model-client proxy that meters every ``call`` response."""

    def __init__(self, delegate: Any):
        self._delegate = delegate

    @property
    def delegate(self) -> Any:
        return self._delegate

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)

    async def call(self, *args: Any, **kwargs: Any) -> Mapping[str, Any]:
        response = await self._delegate.call(*args, **kwargs)
        if response:
            normalized = dict(response)
            normalized["_provider_callback"] = True
            accounted = dispatch_model_usage(normalized)
            if accounted and isinstance(response, dict):
                response["_usage_accounted"] = True
        return response
