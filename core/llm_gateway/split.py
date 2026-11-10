"""Splitting a batch in halves when the API rejects it."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from core.llm_gateway.errors import LLMRejected


def split_on_reject(
    items: Sequence[Any],
    call: Callable[[list[Any]], Any],
    on_result: Callable[[list[Any], Any], None],
    on_reject: Callable[[Any, str], None],
) -> None:
    """Call `call(items)`; when the API rejects the batch, halve it and retry each half.

    Success -> `on_result(part, result)` at once (the caller saves and commits the part).
    A rejected single item -> `on_reject(item, str(exc))`. Any other exception propagates;
    the parts handled before it have already been passed to `on_result`.
    """
    items = list(items)
    if not items:
        return
    try:
        result = call(items)
    except LLMRejected as exc:
        if len(items) == 1:
            on_reject(items[0], str(exc))
            return
        half = len(items) // 2
        split_on_reject(items[:half], call, on_result, on_reject)
        split_on_reject(items[half:], call, on_result, on_reject)
        return
    on_result(items, result)
