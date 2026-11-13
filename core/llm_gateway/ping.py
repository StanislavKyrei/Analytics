"""Trial call: `python -m core.llm_gateway.ping [--model ID]`. One short paid call."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy.orm import Session

from core.db.session import SessionLocal
from core.llm_gateway.client import call_llm
from core.llm_gateway.errors import LLMError
from core.llm_gateway.registry import resolve_model

SYSTEM = "Ты проверка связи. Отвечай только JSON."
USER = 'Верни JSON: {"ok": true}'


def main(
    argv: Sequence[str] | None = None,
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    client: Any = None,
) -> int:
    """Make one ping call and print model, tokens and cost. Returns 1 on any LLM error."""
    parser = argparse.ArgumentParser(prog="python -m core.llm_gateway.ping", description=__doc__)
    parser.add_argument(
        "--model",
        type=int,
        default=None,
        metavar="ID",
        help="номер модели LLM (по умолчанию — модель default)",
    )
    args = parser.parse_args(argv)
    try:
        with session_factory() as session:
            # resolve first: the gateway commits, and we need the labels for the output
            model = resolve_model(session, "ping", args.model)
            result = call_llm(
                session,
                purpose="ping",
                priority="daily",
                system=SYSTEM,
                user=USER,
                json_mode=True,
                model_id=model.model_id,
                client=client,
            )
    except LLMError as exc:
        print(f"Ошибка пробного вызова: {exc}", file=sys.stderr)
        return 1
    usage = result.usage
    print(f"Модель: {model.label} ({model.model_name}), провайдер {model.provider_name}")
    print(
        "Токены: "
        f"вход {usage.get('input_tokens', 0)}, "
        f"кеш {usage.get('cached_tokens', 0)}, "
        f"выход {usage.get('output_tokens', 0)}, "
        f"рассуждение {usage.get('reasoning_tokens', 0)}"
    )
    print(f"Цена: ${result.cost_usd:.6f}" + (" (пиковый тариф)" if usage.get("is_peak") else ""))
    print(f"Ответ: {result.text.strip()[:200]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
