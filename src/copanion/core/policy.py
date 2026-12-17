"""Generic policy-signal primitives for agent runtime decisions.

The agent core should not inspect domain conventions such as numbered
workflow stages or validator message prefixes. Components that know about a
domain can expose their findings as typed policy signals, and the generic
loop/completion controller can reason only about severity and suggested
actions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Iterable, Mapping, Optional, Protocol, Sequence


class PolicySeverity(IntEnum):
    """Ordered severity for deterministic runtime policy signals."""

    INFO = 0
    SUGGEST = 1
    WARN = 2
    BLOCK = 3

    @classmethod
    def coerce(cls, value: "PolicySeverity | str") -> "PolicySeverity":
        if isinstance(value, PolicySeverity):
            return value
        normalized = str(value or "").strip().lower()
        aliases = {
            "mandatory": cls.BLOCK,
            "strong": cls.WARN,
            "soft": cls.SUGGEST,
            "warning": cls.WARN,
            "error": cls.BLOCK,
        }
        if normalized in aliases:
            return aliases[normalized]
        try:
            return cls[normalized.upper()]
        except KeyError:
            return cls.INFO


@dataclass(frozen=True)
class PolicySignal:
    """A typed deterministic finding from a policy provider."""

    code: str
    severity: PolicySeverity | str
    message: str
    source: str = "core"
    suggested_action: Optional[str] = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def normalized_severity(self) -> PolicySeverity:
        return PolicySeverity.coerce(self.severity)

    @property
    def blocks_completion(self) -> bool:
        return self.normalized_severity >= PolicySeverity.BLOCK

    def to_prompt_bullet(self) -> str:
        severity = self.normalized_severity.name.lower()
        text = f"- [{severity}] {self.code} ({self.source}): {self.message}"
        if self.suggested_action:
            text += f"\n  suggested_action: {self.suggested_action}"
        return text

    def to_legacy_dict(self) -> dict[str, Any]:
        """Return the dict shape expected by the legacy reflection judge."""
        severity_map = {
            PolicySeverity.BLOCK: "mandatory",
            PolicySeverity.WARN: "strong",
            PolicySeverity.SUGGEST: "soft",
            PolicySeverity.INFO: "info",
        }
        data: dict[str, Any] = {
            "check": self.code,
            "severity": severity_map[self.normalized_severity],
            "message": self.message,
        }
        if self.suggested_action:
            data["suggested_action"] = self.suggested_action
        if self.metadata:
            data["metadata"] = dict(self.metadata)
        return data


@dataclass(frozen=True)
class PolicyContext:
    """Generic snapshot passed to policy providers."""

    task: str
    response: str = ""
    step: int = 0
    reflection_count: int = 0
    tool_call_count: int = 0
    state: Mapping[str, Any] = field(default_factory=dict)


class PolicyProvider(Protocol):
    """Protocol implemented by deterministic runtime policy providers."""

    name: str

    def collect(self, context: PolicyContext) -> Sequence[PolicySignal]:
        """Return policy signals for the current runtime context."""


class PolicyAggregator:
    """Collect and format policy signals from registered providers."""

    def __init__(self, providers: Iterable[PolicyProvider] | None = None):
        self.providers: list[PolicyProvider] = list(providers or [])

    def add_provider(self, provider: PolicyProvider) -> None:
        self.providers.append(provider)

    def collect(self, context: PolicyContext) -> list[PolicySignal]:
        signals: list[PolicySignal] = []
        for provider in self.providers:
            for signal in provider.collect(context) or []:
                signals.append(signal)
        return signals

    @staticmethod
    def blocking(signals: Iterable[PolicySignal]) -> list[PolicySignal]:
        return [signal for signal in signals if signal.blocks_completion]

    @staticmethod
    def strongest(signals: Iterable[PolicySignal]) -> Optional[PolicySignal]:
        ordered = sorted(
            signals,
            key=lambda signal: signal.normalized_severity,
            reverse=True,
        )
        return ordered[0] if ordered else None

    @staticmethod
    def format_for_prompt(signals: Iterable[PolicySignal]) -> str:
        material = list(signals)
        if not material:
            return ""
        return "## Deterministic Policy Signals\n" + "\n".join(
            signal.to_prompt_bullet() for signal in material
        )
