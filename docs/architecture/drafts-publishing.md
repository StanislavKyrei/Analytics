# Drafts and publishing

Details of `core/drafts.py` and `core/bot.py`; the folder `CLAUDE.md` files keep only the rules for editing code.

## Drafts (`core/drafts.py`)
- `create_draft(session, digest, story_key)` — by a button in the admin, never the worker; `purpose=draft`. Input: the story, its positions and up to `MAX_POSTS` (20) posts, quotes only with `quote_ok`.
- Answer `{"text"}` longer than `MAX_TEXT` (4000) is rejected, not cut (cutting would lose links).
- Links only from the input (`parse_text(data, allowed_urls)`): a link is `https?://…` or `t.me/…` without a scheme; trailing `.,;:!?)»"'` is cut, `t.me/…` compares as `https://t.me/…`.
  Any link not in the input `posts[].url` → `ValueError` `В тексте ссылка не из постов сюжета: …`.
- Private-channel post links (`t.me/c/…`) are kept; the draft page then shows the warning `В тексте ссылки на закрытые каналы — читателям канала они не откроются`.
- The check lives in `generate_draft_text`, so it holds for the prompt trial too. `MAX_ATTEMPTS` (2) calls, then `DraftFailed`.
- Statuses `DRAFT_STATUSES`: `draft` → `approved` → `publishing` → `published`. `update_text` on `approved` returns it to `draft` (approve again); on `publishing` and `published` → `DraftStateError`. `approve` — only from `draft` with non-empty text.

## Publishing (`core/drafts.py`, `web/routes/drafts.py`)
- `publish(session, draft, target, send=send_message)`: only from `approved`, only by `POST /drafts/{draft_id}/publish`; the worker and digests never publish. The row is locked `FOR UPDATE` and re-read: a double click never sends twice.
- Sending goes through `send_via_target`: the target is a `tg_targets` row (`kind=publish`), the token is its bot's, decrypted at send time.
- The draft page has `<select name="target_id">` from `publish_targets` (the default selected); the route takes `target_id` (missing → `default_publish_target`; not found or `kind` not `publish` → 400). No publish channel at all → no button.
- The feed and a published draft page show the channel label (`target_id` NULL → `канал удалён`).
- No target → `PublishError` `Не задан канал публикации — добавьте его в разделе «Разработчик»`; `BotError` (an unreadable token too) → `PublishError`, the status goes back to `approved`.
- Commit order (against double sending): after checks and target choice `publishing` is written and committed before the send — the only commit inside `core/drafts.py`; the caller commits the rest.
- Success → `published`, `published_msg_id`, `target_id` (`drafts.target_id`, `ON DELETE SET NULL`); `flush`, the route commits. `BotError` → `approved` (committed) and `PublishError`.
- A crash after the send or a failed final commit leaves `publishing`: a repeat `publish` raises `DraftStateError` `Публикация уже идёт или прервалась — проверьте канал` and sends nothing; `update_text` is refused too.
- A `publishing` draft page shows the banner `Статус публикации неизвестен: проверьте канал` and two buttons with `hx-confirm`: `POST /drafts/{id}/mark-published` (→ `published`, `published_msg_id` empty: the message is unknown) and `POST /drafts/{id}/back-to-approved` (→ `approved`).
- Both call `resolve_publishing(session, draft, published)`, only from `publishing` (else 400), and send nothing. The `Редакция` sidebar counter (`nav_counts`) counts `draft`, `approved` and `publishing`.

## Bot API (`core/bot.py`)
- Plain `httpx`, no bot libraries. `_call(method, token, payload, client=None)` returns the `result` object; any error → `BotError`.
- The token is in the URL: neither the URL nor the `httpx` exception text is logged or put into `BotError` (only the class name and Telegram's `description`, the token in it replaced with `***`).
- `httpx` INFO lines carry the full URL, so loggers `httpx` and `httpcore` are WARNING in the worker (`worker.main.configure_logging`) and MCP (`mcp_server.server.setup_logging`).
- `send_message(chat_id, text, *, token, client=None)` cuts the text to `MAX_TEXT_LENGTH` (4096); `token` is required, there is no fallback token from the environment. Also `get_me`, `get_chat`, `get_chat_member`.
- `check_publish_target(token, chat_id, *, api=None)`: `getMe` → `getChat` → `getChatMember` of the bot; returns a summary string and never raises `BotError`.
  `creator` or `administrator` (in channels with `can_post_messages`; groups lack the field, admin is enough) → `ок: …`; otherwise the reason (chat not found, bot not admin, no post right, not a member).
- Tests replace `send` or the transport with `httpx.MockTransport`.
