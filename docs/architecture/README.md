# geo-analytics architecture

Единое место для того, что не видно из кода за минуту: поток данных, статусы и переходы, тик воркера, шлюз LLM, настройки, миграции.
Читать по темам, а не целиком: оглавление ниже, затем нужный файл; какой раздел когда нужен — корневой `CLAUDE.md`, «Где что читать».
Структура репозитория, жёсткие правила и словарь — в корневом `CLAUDE.md`; чек-листы изменений через несколько модулей — `docs/RECIPES.md`; запуск и вход — в `README.md` и `docs/CHECKLIST.md`.
Имена функций и статусов взяты из кода; при расхождении прав код.

## Contents

- `docs/architecture/data-flow.md` — how posts flow from Telegram to extractions, metrics and digests
- `docs/architecture/statuses.md` — channel and post statuses and their transitions
- `docs/architecture/worker-tick.md` — worker tick: step order, limits, reactions to errors
- `docs/architecture/llm-gateway.md` — LLM gateway: parameters, budget, `purpose`, reactions to exceptions
- `docs/architecture/prompts.md` — prompt versions, active version, snapshots and hashes
- `docs/architecture/metrics.md` — metrics: versions, `applies_to`, where values come from, recompute
- `docs/architecture/settings.md` — keys of the `settings` table: meaning, default, readers and writers
- `docs/architecture/digests-forecasts-drafts.md` — digests, stories, channel profile, forecasts, questions, drafts and publishing
- `docs/architecture/telegram.md` — Telegram accounts, bots, targets, notification routes, secret encryption, collector (client, FloodWait, tick, posts, origins)
- `docs/architecture/system-state.md` — `settings.worker_status` fields and the system state page
- `docs/architecture/alerts.md` — urgent notifications and anti-spam
- `docs/architecture/admin-security.md` — admin protection: listen address, `Origin` and `Host` checks
- `docs/architecture/migrations.md` — table of Alembic migrations
