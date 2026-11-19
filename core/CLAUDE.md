# core — общий пакет: файлы верхнего уровня и правила для всего пакета

У подпапок (`db`, `collector`, `llm_gateway`, `extraction`, `metrics`, `digest`, `profile`, `questions`) свои `CLAUDE.md`. Здесь — карта файлов `core/*.py` и ловушки. Подробные инварианты — в `docs/architecture/` (тема в таблице), общие правила — корневой `CLAUDE.md`, «Сквозные инварианты».

## Модули
| Файл | Что делает | Тесты | Тема `docs/architecture/` |
|---|---|---|---|
| `config.py` | `Settings` из окружения; пустая переменная = не задана; секреты — `SecretStr` | `test_config.py` | — |
| `secrets_box.py`, `secrets_rekey.py` | шифрование секретов в базе (Fernet); перешифровка на `SECRETS_KEY` | `test_secrets_box.py`, `test_secrets_rekey.py` | `docs/architecture/telegram.md` |
| `telegram_setup.py`, `env_import.py` | аккаунты, боты, цели, маршруты уведомлений — без сети и Telethon; разовый импорт из `.env` при старте воркера | `test_telegram_setup.py`, `test_env_import.py` | то же |
| `bot.py` | Bot API через `httpx`; любая ошибка — `BotError` | `test_bot.py` | `docs/architecture/digests-forecasts-drafts.md` |
| `drafts.py` | черновик по сюжету, одобрение, публикация | `test_drafts.py` | то же |
| `forecasts.py` | исходы прогнозов, перенос исходов и привязки к вопросу, рейтинг каналов (запись на пару «канал, вопрос»), навык, калибровка | `test_forecasts.py` | то же |
| `questions/` (пакет) | вопросы: полярность, исходы, привязка, слияние — см. `core/questions/CLAUDE.md` | `test_questions_*.py` | то же |
| `prompts.py` | версии промптов, `active_prompt`, снимки | `test_prompts.py` | `docs/architecture/prompts.md` |
| `topics.py` | темы извлечения: `DEFAULT_TOPICS`, `load_topics(session)` (ключ `settings.topics`, битое значение — умолчание), `topic_codes` | `test_topics.py` | `docs/architecture/prompts.md`, `docs/architecture/settings.md` |
| `worker_status.py` | `settings.worker_status`, `redact` | `test_worker_status.py` | `docs/architecture/system-state.md` |
| `alerts.py` | срочные уведомления, антиспам | `test_alerts.py` | `docs/architecture/alerts.md` |

## Инварианты
- Импорты: `core` не импортирует `web` и `worker`; `mcp_server` — только лениво, в `worker_status._derived_values` (`reader_password`). `telethon` — только в `collector/telegram.py`, `openai` — в `llm_gateway/client.py`, `cryptography` — в `secrets_box.py`. `env_import.py` берёт `session_from_file` внутри функции, чтобы веб не тянул Telethon.
- Коммит: функции этих файлов делают `flush`, коммитит вызывающий. Исключения: `drafts.publish`, `sync_prompts_at_startup` и `import_at_startup` (своя сессия), `secrets_rekey.main`.
- Тексты исключений для человека (`SetupError`, `PublishError`, `DraftStateError`, `BotError`) — по-русски и без значений секретов: админка показывает их как есть.

## Ловушки
- `drafts.publish`: статус `publishing` пишется и коммитится до отправки — единственный коммит внутри `drafts.py`. Застрявший `publishing` разбирает человек (`resolve_publishing`), повторной отправки нет.
- `bot.py`: токен лежит в URL. URL и текст исключения `httpx` не логировать и не класть в `BotError` — только имя класса и `description` ответа.
- `forecasts.py`: статус прогноза не хранится, его считает `forecast_status` по `outcome` и `deadline`.
- `alerts.py`: `alerts_state` меняется только после успешной отправки. Новое событие — `docs/RECIPES.md`, п. 11.
- `worker_status.py`: поле `deepseek` — состояние LLM (имя историческое). Новый секрет должен попасть в `redact`: из окружения — в `_secret_values`, из базы — в `known_secrets` (`telegram_setup.py`) или `provider_secrets` (`llm_gateway/registry.py`).
- `secrets_rekey.py` обходит только `tg_accounts` и `tg_bots` (`_TARGETS`). `llm_providers.api_key_enc` в списке нет: после перехода на `SECRETS_KEY` ключи провайдеров вводят заново на `/llm`.
