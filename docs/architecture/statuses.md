# Статусы каналов и постов

`channels.status` (`CHANNEL_STATUSES` в `core/db/models.py`): `new`, `review`, `backfill`, `active`, `paused`, `rejected`.
`posts.status` (`POST_STATUSES`): `new`, `skipped`, `done`, `error`. Оба значения защищены CHECK-ограничением.

Переходы канала:

| Из → в | Кто | Когда |
|---|---|---|
| — → `new` | `queue_channel` (`core/collector/channels.py`) через `channels_add` | канал добавлен; при «Быстром анализе» `analyze_only=true` |
| `new` → `backfill` | `resolve_step` (`core/collector/worker_tasks.py`) | канал найден в Telegram (не `analyze_only`) |
| `new` → `review` | `quick_fetch_step` (`worker_tasks.py`) | `analyze_only`: собраны счётчики и выборка текстов |
| `new` → `rejected` | `_reject` в `_fetch_info` (`worker_tasks.py`) | канал не найден, это не канал, либо `tg_id` уже есть у живого канала; причина — в `channels.error` |
| `review` → `backfill` | `approve_review` (`core/collector/channels.py`), `channel_approve` | автор выбрал период 1/3/6/12 месяцев |
| `review` → `rejected` | `reject_review`, `channel_reject` | автор отклонил после быстрого анализа |
| `backfill` → `active` | `backfill_step` (`worker_tasks.py`) | пустая пачка или самое старое сообщение старше `backfill_since`; ставятся `last_polled_at` и `last_recheck_at` |
| `backfill`/`active` → `paused` | `channel_pause` (`web/routes/channels.py`) | пауза из админки |
| `paused` → `active` / `backfill` | `channel_resume` | `active`, если история дочитана (`history_finished`: есть `last_polled_at`), иначе `backfill` |

- Ошибка в `resolve_step`/`backfill_step`/`poll_step`/`recheck_step` (сеть, FloodWait) статус не меняет: канал повторяется на следующем тике.
- `paused` не опрашивается и не догружается, но уже собранные посты продолжают извлекаться; `rejected` из извлечения исключён.

Переходы поста:

| Из → в | Кто | Когда |
|---|---|---|
| — → `new` / `skipped` | `save_posts` (`core/collector/store.py`) | пост с текстом / без текста |
| `skipped` → `new` | `save_posts` (upsert) | у пропущенного поста появился текст; `error` при upsert не сбрасывается |
| `done` → `new` | `save_posts` (`apply_text_change`, `core/collector/store.py`) | текст поста изменился (хеш нормализованного текста другой), а похожесть старого и нового ниже `TEXT_CHANGE_THRESHOLD` (95, `fuzz.ratio`); старый текст уходит в `post_versions`, `posts.text_changed_at` = момент правки. Небольшая правка (похожесть ≥ 95): версия и `text_changed_at` есть, статус `done` остаётся |
| `new` → `skipped` | `_prefilter` (`core/extraction/step.py`); `save_results` (`core/extraction/run.py`) | предфильтр отбросил пост без вызова LLM; модель вернула `skip: true` |
| `new`/`error` → `done` | `save_results` | извлечение сохранено, `posts.error` очищается |
| `new` → `done` / `skipped` | `reuse_extraction` (`core/extraction/reuse.py`), зовёт `_take_batch` до предфильтра | повтор (`origin_post_id` задан), у оригинала есть текущее извлечение: пост получает его копию без LLM (`skipped`, если у оригинала `skip`, иначе `done`) |
| `new` → `error` | `_mark_error` (`step.py`); `save_results` для `batch.failed` | API отклонило пост (`LLMRejected`); модель дважды ответила неверно; для поста нет результата после переспроса |
| `error` → `new` | `retry_errors` (`step.py`), `channel_retry_errors` | кнопка «повторить» в админке; `posts.error` очищается |

- `posts.error` ставят `_mark_error` (текст режется до `ERROR_MAX_LEN` = 1000) и `save_results` (причина из `batch.failed`); очищают `save_results` и `retry_errors`.
- Пост в `error` воркер сам не берёт, пока человек не нажмёт «повторить».
- Копия извлечения у повтора: `cost_usd = 0`, `snapshot_hash` и `model` оригинала, `data` — копия с `post_id` повтора, `quote_ok` пересчитан по тексту повтора, `data["reused_from"] = {"post_id", "extraction_id"}`; прогнозов нет; значения метрик копируются только для активных метрик, применимых к каналу повтора, и только текущей версии. Повтор, у оригинала которого статус `new` (канал оригинала не `rejected`), в выборку шага не попадает и ждёт разбора оригинала. Оригинал `skipped`, `error` или без текущего извлечения — повтор идёт обычным путём (предфильтр, LLM).
- Цитата проверяется кодом, а не моделью (`annotate_quotes`, `core/extraction/quotes.py`; подробности и пороги — `core/extraction/CLAUDE.md`): `quote_ok` = цитата найдена в тексте поста нечётко (`QUOTE_THRESHOLD` = 90); при нечётком совпадении у цитаты и найденного фрагмента должны совпасть отрицания («не», «нет», «без», `not`, `no`) и числа (`numbers_in`), у цифры (`numbers[]`) в цитате должно быть её значение. Утверждение без `quote_ok` не идёт ни в прогнозы, ни в сводку, ни в черновик.
- Отдельно `posts.digest_id` помечает посты, попавшие в сводку (`core/digest/build.py`); статус он не меняет.

