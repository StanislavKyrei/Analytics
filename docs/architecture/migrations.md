# Migrations

Files: `core/db/migrations/versions/`, a linear chain `0001` → `0024`; each has a `downgrade`. `web` runs `alembic upgrade head` on start (`make migrate` — by hand). How to write a new one: `core/db/migrations/CLAUDE.md`.

| No. | File | What it changes |
|---|---|---|
| 0022 | `0022_questions.py` | extension `pg_trgm`; `questions` (canonical question: `text`, `criterion`, `deadline`, `outcome` with CHECK `ck_questions_outcome`, `resolved_at`, `hint` JSONB, `hint_at`, `merged_into_id` — self FK `ON DELETE SET NULL`; |
| | | `ix_questions_deadline`, GIN `ix_questions_text_trgm` on `text` for `similarity()`); `forecasts.question_id` (FK `questions.id`, `ix_forecasts_question_id`), `polarity` (CHECK `ck_forecasts_polarity`: `same`, `opposite`), `link_attempts` (default 0); |
| | | CHECK `ck_forecasts_question_polarity` (`question_id IS NULL OR polarity IS NOT NULL`); `ck_prompts_kind` + `forecast_link`. MCP reads `questions`; |
| | | `downgrade` drops the table and columns (with forecast links), `forecast_link` prompts before re-creating the CHECK; keeps `pg_trgm` |
| 0023 | `0023_question_edges.py` | `question_edges` (question graph edges: `from_id`, `to_id` — FK `questions.id`, `kind` with CHECK `ck_question_edges_kind`, `channel_id`, `post_id` — FK, NULL for logical edges; |
| | | `status` with CHECK `ck_question_edges_status` (default `suggested`), `decided_at`; CHECK `ck_question_edges_not_self`; |
| | | partial unique `uq_question_edges_author` and `uq_question_edges_logic`; `ix_question_edges_to_id`); `forecasts.condition_void` (Boolean NOT NULL, default false). MCP reads `question_edges`; `downgrade` drops the table and the column |
| 0024 | `0024_outcome_hint_kind.py` | `ck_prompts_kind` + `outcome_hint`. No tables or columns; `downgrade` deletes `outcome_hint` prompts (snapshots get `prompt_id` NULL) before re-creating the CHECK |

Older migrations: `ls core/db/migrations/versions` and the file itself.

Tests build the schema with `alembic upgrade head` (`tests/conftest.py`, `tests/dbutil.py`), not `create_all`: partial indexes and `search` exist only in migrations.

## Idempotency indexes
Repeated writes create no duplicates because writers upsert or `ON CONFLICT DO NOTHING` on these keys.

| Key | Guarantees |
|---|---|
| `uq_posts_channel_msg` | one post per (`channel_id`, `tg_msg_id`); the collector upserts |
| `channels.tg_id` unique | one channel per Telegram id; NULL never conflicts |
| `uq_channels_username_live` | partial: `lower(username)` unique where `status <> 'rejected'`; a rejected channel can be added again |
| `uq_prompts_kind_version`, `uq_prompts_active_kind` | a version number per `kind` once; one active version per `kind` (partial, `is_active`) |
| `uq_extractions_current` | one current extraction per post (partial, `is_current`) |
| `uq_forecasts_extraction_claim` | one forecast per (`extraction_id`, `claim_local_id`) |
| `uq_metric_values_post_metric_version` | one value per (`post_id`, `metric_id`, `metric_version`) |
| `metrics.code` unique; `settings.key` primary key | `set_setting` upserts on `key` |
| `uq_tg_accounts_active`, `uq_tg_accounts_phone` | one active collector account (partial, `is_active`); phone unique, NULL never conflicts |
| `uq_tg_targets_kind_chat`, `uq_tg_targets_default_publish` | one chat per target kind; one default publish channel (partial `WHERE is_default`); `ck_tg_targets_default_publish`: `is_default` only for `publish` |
| `uq_llm_providers_name`, `uq_llm_models_provider_model` | provider name once; model name once per provider; `ck_llm_providers_kind`: `kind` in `LLM_PROVIDER_KINDS` |
| `uq_gold_items_post` | one gold item per post |
| `uq_stories_key`, `uq_story_posts_story_post` | one story per key; a post in a story once (`ON CONFLICT DO NOTHING`) |
| `uq_thesis_claims_thesis_claim` | one claim (`post_id`, `claim_local_id`) per thesis; a repeat updates `stance` and `digest_id` |
| `uq_question_edges_author`, `uq_question_edges_logic` | partial: (`from_id`, `to_id`, `kind`, `post_id`) `WHERE post_id IS NOT NULL`; (`from_id`, `to_id`, `kind`) `WHERE post_id IS NULL`; `ON CONFLICT DO NOTHING`, so a rejected edge never comes back |

## Foreign keys and checks
- No cascade (history never vanishes silently): children of `posts` (`post_versions` too), `gold_items.post_id`, `gold_runs.prompt_id`, `forecasts.question_id`;
  `story_posts` / `theses` / `thesis_claims` → `stories`, `posts`, `digests`, `channels`; all `question_edges` FKs (questions are merged, never deleted).
- `RESTRICT`: `tg_targets.bot_id` (a bot with targets), `llm_models.provider_id` (a provider with models).
- `SET NULL`: `drafts.target_id`, `llm_usage.model_id`, `gold_runs.model_id` (the name stays in `gold_runs.model`), `posts.origin_post_id`, `questions.merged_into_id`.
- Value checks beside status lists: `ck_thesis_claims_stance` (`THESIS_STANCES`), `ck_questions_outcome` (`FORECAST_OUTCOMES`), `ck_forecasts_polarity` (`FORECAST_POLARITIES`), `ck_question_edges_kind` (`QUESTION_EDGE_KINDS`), `ck_question_edges_status` (`QUESTION_EDGE_STATUSES`).
  Edge statuses: `docs/architecture/questions-forecasts.md`.
- Step bookkeeping, so a paid call is not repeated every tick: `digests.theses_at`, `theses_attempts`, `theses_error`; `forecasts.link_attempts`.
- MCP reads only `READER_TABLES` (`mcp_server/db_role.py`); not `gold_items`, `gold_runs`, `post_versions`.
