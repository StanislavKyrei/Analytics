# Migrations

Files: `core/db/migrations/versions/`, a linear chain `0001` → `0024`; each has a `downgrade`. `web` runs `alembic upgrade head` on start (`make migrate` — by hand). How to write a new one: `core/db/migrations/CLAUDE.md`.

| No. | File | What it changes |
|---|---|---|
| 0001 | `0001_empty.py` | empty base, no tables |
| 0002 | `0002_channels_posts.py` | `settings` (seed `roles`, `schools`, `poll_interval_hours`, `request_pause_seconds`), `channels` (CHECK `ck_channels_status`), `posts` (`uq_posts_channel_msg`, column `search` tsvector ru+en, GIN `ix_posts_search`) |
| 0003 | `0003_channel_queue.py` | `channels.tg_id` nullable (a channel is added by username), `channels.error`, partial unique `uq_channels_username_live` (`lower(username)`, except `rejected`) |
| 0004 | `0004_llm_usage.py` | `llm_usage`; seed `llm_prices`, `peak_hours_utc`, `monthly_limit_usd`, `reserve_usd`, `confidence_scale`, `digest_times`; `downgrade` deletes only its own keys |
| 0005 | `0005_extraction.py` | `prompts` (`uq_prompts_active_kind`, `uq_prompts_kind_version`, `ck_prompts_kind`), `prompt_snapshots`, `extractions` (`uq_extractions_current` — one current per post), `forecasts` |
| 0006 | `0006_metrics.py` | `metrics`, `metric_values` (`uq_metric_values_post_metric_version`) and 5 seed metrics in `draft` (`tone`, `argument_type`, `has_primary_source`, `country_needs`, `sanctions_vs_russia_effective`) |
| 0007 | `0007_metric_runs.py` | `metric_runs` (backfill runs; status CHECK) |
| 0008 | `0008_digests.py` | `digests` (`content` JSONB, `period_from`/`period_to`, `sent_at`, `cost_usd`) |
| 0009 | `0009_channel_review.py` | status `review` in `ck_channels_status`; `channels.analyze_only`, `quick`, `profile`, `profile_text`, `profile_updated_at`, `profile_verdict` (CHECK `ck_channels_profile_verdict`); `downgrade` turns `review` into `rejected` |
| 0010 | `0010_drafts.py` | `drafts` (FK `digest_id`, `story_key`, status CHECK) |
| 0011 | `0011_post_error.py` | `posts.error` — reason of status `error` |
| 0012 | `0012_post_digest.py` | `posts.digest_id` (FK `digests.id`, `ix_posts_digest_id`); for existing digests sets it on `done` posts not from history by `period_from`/`period_to` |
| 0013 | `0013_metric_run_cursor.py` | `metric_runs.cursor_date`, `cursor_post_id`, `values_saved` |
| 0014 | `0014_telegram_setup.py` | `tg_accounts` (CHECK `ck_tg_accounts_status`, `uq_tg_accounts_active`, `uq_tg_accounts_phone`), `tg_bots`, `drafts.target_id` (FK `tg_targets.id`, `SET NULL`); secrets in these tables are ciphertext only; |
| | | `tg_targets` (CHECK `ck_tg_targets_kind`, `ck_tg_targets_default_publish`, `uq_tg_targets_kind_chat`, `uq_tg_targets_default_publish`; FK to bot `RESTRICT`) |
| 0015 | `0015_draft_publishing.py` | `ck_drafts_status` with new status `publishing` (draft taken for publishing); `downgrade` turns `publishing` into `approved` |
| 0016 | `0016_llm_models.py` | `llm_providers` (CHECK `ck_llm_providers_kind`, `uq_llm_providers_name`; key is ciphertext `api_key_enc`), `llm_models` (`uq_llm_models_provider_model`; FK to provider `RESTRICT`; model prices and peak hours in JSONB); |
| | | `llm_usage.model_id` (FK `llm_models.id`, `SET NULL`, `ix_llm_usage_model_id`); seed: provider `DeepSeek` and model `deepseek-flash` (prices and peaks from `llm_prices`, `peak_hours_utc`, fallbacks when those are broken); |
| | | old `llm_usage` rows with `model = 'deepseek-flash'` get `model_id`; key `llm_routes` (`ON CONFLICT DO NOTHING`); `downgrade` drops the tables, the column and `llm_routes`, keeps `llm_prices` and `peak_hours_utc` |
| 0017 | `0017_gold.py` | `gold_items` (gold extraction of a post: `data` JSONB, `note`; `uq_gold_items_post` — one per post; FK to `posts`); MCP does not read the new tables; `downgrade` drops both; |
| | | `gold_runs` (prompt run over gold items: `prompt_id` FK `prompts`, `model_id` FK `llm_models` `SET NULL`, `model` — model name, `items`, `scores` JSONB, `cost_usd`) |
| 0018 | `0018_extraction_v3.py` | `forecasts.condition`, `forecasts.hedge` (Text, NULL); key `settings.topics` — six seed topics (`ON CONFLICT DO NOTHING`); `downgrade` drops the columns and the key |
| 0019 | `0019_post_recheck.py` | `posts.reply_to_msg_id`, `grouped_id` (BigInteger), `media_kind`, `reactions`, `deleted_at`, `text_changed_at`, `text_hash` (+ `ix_posts_text_hash`), all NULL; `channels.last_recheck_at`; |
| | | `post_versions` (previous post texts: `post_id` FK `posts` without cascade, `text`, `edit_date`, `saved_at`; `ix_post_versions_post_id`); MCP does not read it; `downgrade` drops everything added; |
| | | data: `text_hash` of all existing posts in batches of 500 (sha256 of `normalize`, a copy `migration_normalize` lives in the migration; empty text — NULL) |
| 0020 | `0020_post_origin.py` | `posts.origin_post_id` (FK `posts.id`, `ON DELETE SET NULL`, `ix_posts_origin_post_id`): root original of a forward or repeat, NULL — own post. Data, in SQL: |
| | | (a) forward from a channel in the DB (`fwd_from_chat_id = channels.tg_id` and `fwd_from_msg_id = posts.tg_msg_id`, both bare Telethon ids, another channel); |
| | | (b) posts without (a) and `length(btrim(text)) >= 200` — the earliest post of another channel with the same `text_hash`, at most 7 days earlier; then chains are collapsed to the root (at most 10 passes — cycle guard). No new tables; `downgrade` drops the index and the column |
| 0021 | `0021_stories_theses.py` | `channels.side_code` (side code from `settings.sides`, NULL — not set); `stories` (`uq_stories_key`, `ix_stories_last_seen_at`), `story_posts` (`uq_story_posts_story_post`, `ix_story_posts_post_id`; FK to `stories`, `posts`, `digests`); |
| | | `theses` (`ix_theses_story_id`), `thesis_claims` (`uq_thesis_claims_thesis_claim`, CHECK `ck_thesis_claims_stance`); `digests.theses_at`, `theses_attempts` (default 0), `theses_error`; `ck_prompts_kind` + `theses`; |
| | | data: digest stories of the last 14 days → `stories` (key, last title, `first_seen_at`/`last_seen_at` = `created_at` of the first and last digest) and `story_posts` (posts from `positions[].post_ids`, existing only), so `previous_stories` does not break; |
| | | MCP reads `stories`, `story_posts`, `theses`, `thesis_claims` (`READER_TABLES`); `downgrade` drops tables and columns, and `theses` prompts before re-creating the CHECK (snapshots lose `prompt_id`) |
| 0022 | `0022_questions.py` | extension `pg_trgm`; `questions` (canonical question: `text`, `criterion`, `deadline`, `outcome` with CHECK `ck_questions_outcome`, `resolved_at`, `hint` JSONB, `hint_at`, `merged_into_id` — self FK `ON DELETE SET NULL`; |
| | | `ix_questions_deadline`, GIN `ix_questions_text_trgm` on `text` for `similarity()`); `forecasts.question_id` (FK `questions.id`, `ix_forecasts_question_id`), `polarity` (CHECK `ck_forecasts_polarity`: `same`, `opposite`), `link_attempts` (default 0); |
| | | CHECK `ck_forecasts_question_polarity` (`question_id IS NULL OR polarity IS NOT NULL`); `ck_prompts_kind` + `forecast_link`. MCP reads `questions`; |
| | | `downgrade` drops the table and columns (with forecast links), `forecast_link` prompts before re-creating the CHECK; keeps `pg_trgm` |
| 0023 | `0023_question_edges.py` | `question_edges` (question graph edges: `from_id`, `to_id` — FK `questions.id`, `kind` with CHECK `ck_question_edges_kind`, `channel_id`, `post_id` — FK, NULL for logical edges; |
| | | `status` with CHECK `ck_question_edges_status` (default `suggested`), `decided_at`; CHECK `ck_question_edges_not_self`; |
| | | partial unique `uq_question_edges_author` and `uq_question_edges_logic`; `ix_question_edges_to_id`); `forecasts.condition_void` (Boolean NOT NULL, default false). MCP reads `question_edges`; `downgrade` drops the table and the column |
| 0024 | `0024_outcome_hint_kind.py` | `ck_prompts_kind` + `outcome_hint`. No tables or columns; `downgrade` deletes `outcome_hint` prompts (snapshots get `prompt_id` NULL) before re-creating the CHECK |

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
  Edge statuses: `docs/architecture/digests-forecasts-drafts.md`.
- Step bookkeeping, so a paid call is not repeated every tick: `digests.theses_at`, `theses_attempts`, `theses_error`; `forecasts.link_attempts`.
- MCP reads only `READER_TABLES` (`mcp_server/db_role.py`); not `gold_items`, `gold_runs`, `post_versions`.
