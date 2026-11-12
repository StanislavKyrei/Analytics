# prompts — стартовые тексты промптов для LLM (на русском)

Что такое версии, активная версия, снимки и хеш — `docs/ARCHITECTURE.md`, «Промпты и снимки». Здесь только правила правки файлов.

## Точки входа
- Файл `prompts/<kind>_v<N>.md` — текст промпта вида `kind`, версия `N`. Имя проверяет `_FILE_RE` в `core/prompts.py`; `README.md` пропускается (`_IGNORED_FILES`), файл с другим именем или неизвестным kind пропускается с предупреждением.
- Загрузка: `sync_prompt_files` (`core/prompts.py`) при старте `web` через `sync_prompts_at_startup` (`web/app.py`). Код в образ копируется целиком (`COPY . .` в `Dockerfile`), поэтому новый файл подхватывается после `docker compose up -d --build`.
- Список kind — `PROMPT_KINDS` в `core/db/models.py`; файл есть на каждый, сейчас все `_v1.md`:
  - `extraction` — извлечение из пачки постов (`core/extraction/run.py`);
  - `metric_only` — одна метрика по пачке постов (`core/metrics/only.py`);
  - `digest` — сводка по сюжетам (`core/digest/build.py`);
  - `channel_quick` — быстрая оценка канала (`core/profile/quick.py`);
  - `profile` — профиль канала (`core/profile/profile.py`);
  - `draft` — черновик поста для канала автора (`core/drafts.py`).
- Читает текст везде `active_prompt(session, kind)`: то, что идёт в LLM, — активная версия из таблицы `prompts`, а не файл.

## Инварианты
- Файлы — только стартовые тексты: версия, которая уже есть в базе (`uq_prompts_kind_version`), не перезаписывается, активная не меняется. После первого запуска источник правды — база и админка (`/prompts`).
- Править текст в файле бессмысленно: изменение до базы не дойдёт. Новая редакция = новый файл `<kind>_v<N+1>.md` (или новая версия в админке, `create_version`); старый файл не править и не удалять.
- Новый файл не включается сам: у kind уже есть активная версия, её меняет только `activate` (админка). Автоматически активной становится лишь самая старшая версия kind, у которого активной ещё нет.
- Каждый промпт обязан содержать слово «JSON»: шлюз вызывает DeepSeek в JSON-режиме, а API его требует в тексте (`core/llm_gateway/CLAUDE.md`, «Ловушки»); шлюз это не проверяет. Все `_v1.md` содержат инструкцию «Верни только JSON …» с формой ответа.
- Плейсхолдеров нет: ни `.format`, ни `.replace` текст не трогают. В LLM он уходит как `system` как есть (у `extraction` и `metric_only` после `strip()` к нему дописываются блоки, см. ниже), данные запроса — отдельным сообщением `user`. Фигурные скобки в тексте — только примеры JSON; писать их можно свободно.
- Тексты на русском; цитаты из постов в ответе не переводятся (правило в `extraction_v1.md`).

## Ловушки
- Промпт описывает формат запроса и ответа (у большинства — раздел «Что в запросе», везде — ключи JSON). Эти ключи разбирает код: `{"posts": [...]}` — `core/extraction/schema.py`, `{"values": {...}}` — `core/metrics/only.py`, `{"stories": [...]}` — `core/digest`, `{"text": "..."}` — `core/drafts.py`. Правка формата в промпте без правки разбора (или наоборот) ломает ответ: код отвергает его как негодный.
- Запрос у kind'ов `digest`, `channel_quick`, `profile`, `draft` — один JSON-объект (`json.dumps` в `build_user` / `build_digest` / `collect_draft_input`); у `extraction` и `metric_only` — текст `=== Пост <id> | <дата> ===` с `USER_INSTRUCTION`. Менять состав полей запроса в коде нужно вместе с новой версией промпта.
- У `extraction` и `metric_only` префикс = текст промпта + блоки кода (`schema_description()`, блок метрик канала; у `metric_only` — «## Метрика»). Хеш снимка считается от всего префикса, поэтому любая правка текста промпта меняет хеш извлечений, а префикс обязан оставаться побайтово одинаковым для кэша DeepSeek (подробнее — `core/extraction/CLAUDE.md`).
- В `extraction_v1.md` длинный пример ответа — он тоже часть префикса и тратит токены; не раздувать.
- `prompts/README.md` — описание папки для людей, не промпт; в базу не попадает.

## Как проверить
- `tests/test_prompts.py` (загрузка реальных файлов, `sync_prompt_files`, версии, `activate`, снимки), `tests/test_metric_only.py` (`metric_only_v1`), `tests/test_drafts.py` (`draft_v1`); искать `grep -n "def test_"`. Команды — в корневом `CLAUDE.md`, «Команды».
- Новый файл: `docker compose up -d --build`, затем `/prompts` в админке — версия появилась неактивной; пробный прогон — там же (платный вызов с подтверждением).
- Слово «JSON» в новом тексте: `grep -c JSON prompts/<kind>_v<N>.md` не должно быть 0.

## Связи
- `core/prompts.py`: загрузка, версии, снимки; `core/db/models.py`: `Prompt`, `PromptSnapshot`, `PROMPT_KINDS`.
- `core/llm_gateway/CLAUDE.md`: JSON-режим; `core/extraction/CLAUDE.md`, `core/metrics/CLAUDE.md`, `core/digest/CLAUDE.md`, `core/profile/CLAUDE.md`: сборка запроса и разбор ответа.
- `web/CLAUDE.md`: админка; роуты версий и пробного прогона — `web/routes/prompts.py`.
