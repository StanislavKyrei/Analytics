# Промпты и снимки

Версии лежат в таблице `prompts` (`kind`, `version`, `text`, `note`, `is_active`). `kind` из `PROMPT_KINDS` (CHECK `ck_prompts_kind`): `extraction`, `metric_only`, `digest`, `channel_quick`, `profile`, `draft`, `theses`, `forecast_link`, `outcome_hint`. Рабочий текст берёт `active_prompt(session, kind)` (`core/prompts.py`); у kind без активной версии — `LookupError`.

- Файлы `prompts/<kind>_v<N>.md` — только стартовые тексты. Править файл уже загруженной версии бесполезно: в базе она не перезаписывается. Новый текст — новая версия.
- `sync_prompt_files`: вставляет отсутствующие пары (`kind`, `version`) (`ON CONFLICT DO NOTHING`); существующую версию и активную не трогает. Если у kind нет активной, активной становится наибольшая вставленная. Файл с чужим именем или неизвестным kind пропускается с предупреждением; `README.md` игнорируется.
- `sync_prompts_at_startup` (своя сессия, исключения не пробрасывает: таблицы может ещё не быть) зовут `web/app.py` и `worker/main.py` при старте.
- Не больше одной активной версии на kind: частичный уникальный индекс `uq_prompts_active_kind`. `activate` (`POST /prompts/{prompt_id}/activate`) сначала снимает флаг с прежней, затем ставит новый.
- `create_version` (`POST /prompts/{kind}`): неактивная версия `max(version) + 1`; `ValueError` для неизвестного kind, пустого текста и текста длиннее `PROMPT_TEXT_MAX` = 50 000 символов (веб отвечает 400 с сообщением, форма сохраняет ввод); гонку номеров отбивает `uq_prompts_kind_version` (веб ловит `IntegrityError`). Текст существующей версии не правится.
- Старые версии не удаляются; код ничего не удаляет из `prompts`.

Снимок и хеш (только извлечение):
- `build_prefix(prompt_text, metrics_block, topics, schema_version)` (`core/extraction/build.py`) собирает префикс: текст промпта + описание схемы по версии (`schema_description(topics, version)`; версия — `prompt.version` промпта `extraction`, для версий ниже 3 текст прежний; с v3 в нём добавлены поля `claims[].origin`, `forecast.condition`, `numbers[].indicator` и темы списком «код — название: подсказка») + темы (коды из `settings.topics`, `load_topics(session)`) + блок метрик канала. Блок метрик, список тем и версия описания входят в префикс, поэтому включение метрики, правка списка тем и новая версия метрики меняют хеш; при шести стандартных темах и версии ниже 3 хеш совпадает с записанным у извлечений, сделанных при списке тем из кода.
- `save_snapshot(session, text, prompt_id)` кладёт префикс в `prompt_snapshots` под `sha256` (UTF-8) и возвращает хеш; повтор не меняет строку (`prompt_id` остаётся от первого записавшего). Зовёт `save_results` (`core/extraction/run.py`).
- У извлечения (`extractions`) хранятся `snapshot_hash` (FK на `prompt_snapshots.hash`) и `model` (из `LLMResult.model`). Версия промпта — только через `prompt_snapshots.prompt_id` (может быть `NULL`, например у пробного прогона).
- Остальные kind снимков не пишут: `metric_only`, `digest`, `channel_quick`, `profile`, `draft`, `theses`, `forecast_link`, `outcome_hint` берут активный текст без хеша.

