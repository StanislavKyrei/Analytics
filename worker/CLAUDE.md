# worker — цикл воркера: один тик в минуту

Порядок тика, лимиты и реакции на ошибки шлюза — `docs/ARCHITECTURE.md`, «Тик воркера». Здесь — правила правки `worker/main.py`.

## Инварианты
- `tick()` никогда не бросает: сбор, шаги LLM, запись статуса, уведомления и пинг монитора — каждый в своём `try`; ошибка логируется, следующий тик идёт как обычно.
- Порядок: `run_tick` (сбор) → `run_llm_steps` (`LLM_STEPS`) → `record_status` → `_send_alerts` → `ping_healthcheck`. Уведомления и пинг смотрят на только что записанный статус.
- Каждый шаг LLM — в своей сессии и своём `try`: упавший шаг не останавливает следующие. Исключение — `LLMAuthError`: остальные шаги тика пропускаются.
- Шаг с неготовой моделью пропускается до вызова (`_skipped_steps`, маршрут шага — `STEP_ROUTES`), предупреждение — один раз за процесс.
- `touch_heartbeat` зовётся после сбора, после каждого шага (и упавшего) и после `record_status`: по нему работает healthcheck контейнера.
- Логгеры `httpx` и `httpcore` — WARNING (`configure_logging`): их INFO-строки содержат URL Bot API с токеном. URL внешнего монитора тоже секрет: в лог — только имя класса исключения.
- `SessionLocal` импортируется внутри `tick` и `main`: импорт модуля не создаёт движок, тесты передают свою фабрику сессий.

## Ловушки
- Новый шаг LLM — это не только строка в `LLM_STEPS`: `docs/RECIPES.md`, п. 4.
- Настоящий тик (`python -m worker.main --once`) ходит в Telegram и делает платные вызовы LLM. Запускать только по просьбе автора.
- Код запечён в образ: после правки — `docker compose up -d --build`, иначе работает старый воркер.

## Как проверить
- `tests/test_worker_health.py` (пульс, пинг монитора), `tests/test_worker_status.py` (`record_status`), `tests/test_extraction_step.py` (`run_llm_steps`: пропуск шагов, ошибки шлюза), порядок шагов — `tests/test_profile_quick.py`, шаги сводки, тезисов, `forecast_link` и `outcome_hint` — `tests/test_digest_schedule.py`. Команды — корневой `CLAUDE.md`, «Команды».
- Логи: `docker compose logs worker --since 10m`.
