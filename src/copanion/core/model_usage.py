"""Task-local dispatch for accounting every successful model response."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator, Mapping, Optional

from copanion.llm.model_selection import current_context_window, current_model_override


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
    """Transparent model-client proxy that meters every ``call`` response.

    Every holder of the model client shares this proxy, so it is also where a
    per-run model choice (``bind_model_selection``) takes effect: the delegate
    is resolved per access, and a run that selected another model reaches a
    per-model view of the same client instead.
    """

    def __init__(self, delegate: Any):
        self._delegate = delegate
        self._model_views: dict[str, Any] = {}

    @property
    def delegate(self) -> Any:
        return self._delegate

    def _active_delegate(self) -> Any:
        """Return the client for the model selected in the current context."""
        delegate = self._delegate
        model = current_model_override()
        if not model or model == getattr(delegate, "model", None):
            return delegate
        view = self._model_views.get(model)
        if view is None:
            for_model = getattr(delegate, "for_model", None)
            if not callable(for_model):
                return delegate
            view = self._model_views[model] = for_model(model)
        return view

    @property
    def max_context_tokens(self) -> int:
        """The window of the active model, as this run sees it."""
        delegate = self._active_delegate()
        picked = current_context_window(str(getattr(delegate, "model", "") or ""))
        return picked or delegate.max_context_tokens

    def use_model(self, model: str) -> bool:
        """Make ``model`` the default for every holder of this client.

        A lasting switch (CLI ``/model``), unlike the per-run selection.
        Returns ``False`` when the client cannot target another model.
        """
        previous = self._delegate
        previous_model = getattr(previous, "model", None)
        if model == previous_model:
            return True
        for_model = getattr(previous, "for_model", None)
        if not callable(for_model):
            return False
        self._delegate = self._model_views.pop(model, None) or for_model(model)
        if isinstance(previous_model, str) and previous_model:
            # Keep the configured client reachable under its own model id.
            self._model_views[previous_model] = previous
        return True

    def set_auxiliary_usage_callback(self, callback: Any) -> None:
        """Bind tool-side accounting on the client and every model view."""
        for client in (self._delegate, *self._model_views.values()):
            bind = getattr(client, "set_auxiliary_usage_callback", None)
            if callable(bind):
                bind(callback)

    def __getattr__(self, name: str) -> Any:
        if name in ("_delegate", "_model_views"):
            raise AttributeError(name)
        return getattr(self._active_delegate(), name)

    async def call(self, *args: Any, **kwargs: Any) -> Mapping[str, Any]:
        delegate = self._active_delegate()
        response = await delegate.call(*args, **kwargs)
        if response:
            # Price the response by the model that produced it, not by
            # whichever model is selected when the accountant runs.
            model = getattr(delegate, "model", None)
            stamp = isinstance(model, str) and bool(model)
            normalized = dict(response)
            normalized["_provider_callback"] = True
            if stamp:
                normalized["_model"] = model
            accounted = dispatch_model_usage(normalized)
            if isinstance(response, dict):
                if stamp:
                    response["_model"] = model
                if accounted:
                    response["_usage_accounted"] = True
        return response
