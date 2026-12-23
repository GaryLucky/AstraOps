"""BudgetEstimator strategies for character-based and token-approximated context governance."""
from __future__ import annotations

from collections.abc import Sequence

from langchain_core.messages import BaseMessage

from backend.app.infra.text import render_message_for_transcript


class CharBudgetEstimator:
    """Default estimator matching AstraOps's character + framing overhead metric."""

    def __init__(self, *, per_message_overhead: int = 16) -> None:
        self.per_message_overhead = per_message_overhead

    def estimate_message(self, message: BaseMessage) -> int:
        return len(render_message_for_transcript(message)) + self.per_message_overhead

    def estimate_messages(self, messages: Sequence[BaseMessage]) -> int:
        total = 0
        for msg in messages:
            total += self.estimate_message(msg)
        return total


class WeightedTokenEstimator:
    """Language-aware token approximation (CJK ~1.5 chars/token, ASCII/code ~3.8 chars/token)
    projected onto character-equivalent units or raw token units depending on `scale`.
    """

    def __init__(self, *, per_message_tokens: int = 6, scale: float = 1.0) -> None:
        self.per_message_tokens = per_message_tokens
        self.scale = scale

    def estimate_message(self, message: BaseMessage) -> int:
        rendered = render_message_for_transcript(message)
        cjk = sum(1 for ch in rendered if "\u4e00" <= ch <= "\u9fff")
        other = len(rendered) - cjk
        approx_tokens = (cjk / 1.5) + (other / 3.8) + self.per_message_tokens
        return max(1, int(round(approx_tokens * self.scale)))

    def estimate_messages(self, messages: Sequence[BaseMessage]) -> int:
        return sum(self.estimate_message(m) for m in messages)
