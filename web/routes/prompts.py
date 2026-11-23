"""Prompts section: versions per kind, view the text, new version, make a version active."""

from collections.abc import Sequence

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.db.models import (
    PROMPT_KINDS,
    Channel,
    Digest,
    Draft,
    Extraction,
    GoldItem,
    Post,
    Prompt,
)
from core.digest.build import DigestFailed, trial_digest
from core.digest.input import collect_input
from core.drafts import DraftFailed, StoryNotFound, generate_draft_text
from core.extraction.gold import run_gold
from core.extraction.run import ExtractionBatch, ExtractionFailed, ExtractionItem, extract_posts
from core.extraction.step import BATCH_SIZE
from core.llm_gateway import (
    BudgetExceeded,
    LLMBadResponse,
    LLMError,
    PeakHoursDeferred,
    split_on_reject,
)
from core.llm_gateway.stats import estimate_cost, version_stats
from core.profile.profile import build_profile
from core.prompts import activate, create_version, list_versions
from web.deps import LlmDep, SessionDep
from web.routes.channels import VERDICT_LABELS
from web.routes.digests import story_views
from web.routes.drafts import STATUS_LABELS as DRAFT_STATUS_LABELS
from web.routes.llm import model_choices, trial_llm
from web.routes.metrics import plural_posts
from web.templating import templates

KIND_LABELS = {
    "extraction": "Извлечение",
    "metric_only": "Только метрика",
    "digest": "Сводка",
    "channel_quick": "Быстрый анализ канала",
    "profile": "Профиль канала",
    "draft": "Черновик поста",
    "theses": "Тезисы",
    "forecast_link": "Привязка прогнозов к вопросам",
    "outcome_hint": "Подсказка исходов",
    "channel_view": "Взгляд автора",
}

router = APIRouter()


# --- Pure helpers ---
# `share_label` is registered as a template global below.


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind)


def share_label(share: float | None) -> str:
    """Quote share 0..1 -> '97%'; no extractions -> '—'."""
    return "—" if share is None else f"{share * 100:.0f}%"


templates.env.globals["share_label"] = share_label


def build_section(session: Session, kind: str, stats: dict[int, dict] | None = None) -> dict:
    """One kind for the page: all its versions (newest first) with the extraction stats."""
    if stats is None:
        stats = extraction_stats(session)
    versions = list_versions(session, kind)
    return {
        "kind": kind,
        "label": kind_label(kind),
        "versions": [{"prompt": p, "stats": stats.get(p.id)} for p in versions],
        "has_active": any(p.is_active for p in versions),
    }


def extraction_stats(session: Session) -> dict[int, dict]:
    """Quality stats of the extraction versions by prompt id (other kinds have none)."""
    return {row["prompt_id"]: row for row in version_stats(session)}


# --- Helpers with the database ---


def _check_kind(kind: str) -> str:
    if kind not in PROMPT_KINDS:
        raise HTTPException(status_code=404, detail="Тип промпта не найден")
    return kind


def _get_prompt(session: Session, prompt_id: int) -> Prompt:
    prompt = session.get(Prompt, prompt_id)
    if prompt is None:
        raise HTTPException(status_code=404, detail="Версия промпта не найдена")
    return prompt


def _active_text(session: Session, kind: str) -> str:
    for prompt in list_versions(session, kind):
        if prompt.is_active:
            return prompt.text
    return ""


def _render_form(
    request: Request,
    session: Session,
    kind: str,
    text: str,
    note: str,
    error: str | None = None,
    status_code: int = 200,
):
    context = {
        "kind": kind,
        "label": kind_label(kind),
        "form": {"text": text, "note": note},
        "error": error,
        "has_active": any(p.is_active for p in list_versions(session, kind)),
    }
    return templates.TemplateResponse(request, "prompt_form.html", context, status_code=status_code)


# --- Routes ---


@router.get("/prompts", response_class=HTMLResponse)
def prompts_page(request: Request, session: SessionDep):
    stats = extraction_stats(session)
    sections = [build_section(session, kind, stats) for kind in KIND_LABELS]
    return templates.TemplateResponse(request, "prompts.html", {"sections": sections})


@router.get("/prompts/{kind}/new", response_class=HTMLResponse)
def new_version_form(request: Request, session: SessionDep, kind: str):
    _check_kind(kind)
    return _render_form(request, session, kind, _active_text(session, kind), "")


@router.post("/prompts/{kind}", response_class=HTMLResponse)
def create_prompt_version(
    request: Request,
    session: SessionDep,
    kind: str,
    text: str = Form(""),
    note: str = Form(""),
):
    _check_kind(kind)
    if not text.strip():
        return _render_form(request, session, kind, text, note, "Введите текст промпта.", 400)
    try:
        prompt = create_version(session, kind, text, note)
        session.commit()
    except IntegrityError:
        session.rollback()
        error = "Версия с таким номером уже создана одновременно. Попробуйте ещё раз."
        return _render_form(request, session, kind, text, note, error, 400)
    except ValueError as e:
        session.rollback()
        return _render_form(request, session, kind, text, note, str(e), 400)
    return RedirectResponse(f"/prompts/{prompt.id}", status_code=303)


@router.get("/prompts/{prompt_id:int}", response_class=HTMLResponse)
def prompt_page(request: Request, session: SessionDep, prompt_id: int):
    prompt = _get_prompt(session, prompt_id)
    stats = extraction_stats(session).get(prompt.id) if prompt.kind == "extraction" else None
    context = {"prompt": prompt, "label": kind_label(prompt.kind), "stats": stats}
    if prompt.kind == "extraction":
        context.update(_trial_context(session, prompt, None, "last", view="form"))
        context.update(_gold_context(session))
    elif prompt.kind == "digest":
        context.update(_digest_trial_context(session, view="form"))
    elif prompt.kind == "profile":
        context.update(_profile_trial_context(session, view="form"))
    elif prompt.kind == "draft":
        context.update(_draft_trial_context(session, view="form"))
    return templates.TemplateResponse(request, "prompt.html", context)


@router.post("/prompts/{prompt_id:int}/activate", response_class=HTMLResponse)
def activate_prompt(request: Request, session: SessionDep, prompt_id: int):
    _get_prompt(session, prompt_id)
    prompt = activate(session, prompt_id)
    session.commit()
    if request.headers.get("hx-request") == "true":
        section = build_section(session, prompt.kind)
        return templates.TemplateResponse(request, "_prompt_versions.html", {"s": section})
    return RedirectResponse("/prompts", status_code=303)


# --- Trial run of an extraction version (nothing is saved: no extractions, forecasts, metrics) ---

TRIAL_MODES = {
    "last": "последние посты канала (до 20)",
    "review": "посты с отметкой review (до 20)",
}
TRIAL_LIMIT = 20
POST_PREVIEW = 80


def trial_posts(session: Session, channel_id: int, mode: str) -> list[Post]:
    """The sample (up to 20 posts with text): the last processed posts of the channel, or
    posts whose current extraction has a review mark."""
    has_text = Post.text.is_not(None) & (Post.text != "")
    if mode == "review":
        query = (
            select(Post)
            .join(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
            .where(Post.channel_id == channel_id, Extraction.review.is_not(None), has_text)
        )
    else:
        query = select(Post).where(Post.channel_id == channel_id, Post.status == "done", has_text)
    query = query.order_by(Post.date.desc(), Post.id.desc()).limit(TRIAL_LIMIT)
    return list(session.scalars(query))


def extraction_view(data: dict | None, share: float | None) -> dict | None:
    """An extraction dict -> what the trial table shows: summary, claims, forecasts, share."""
    if data is None:
        return None
    claims, forecasts = [], []
    for claim in data.get("claims") or []:
        row = {
            "kind": claim.get("kind"),
            "text": claim.get("text") or "",
            "quote_ok": bool(claim.get("quote_ok")),
        }
        if claim.get("kind") == "forecast":
            info = claim.get("forecast") or {}
            row["deadline"] = info.get("deadline_text") or info.get("deadline")
            row["confidence"] = claim.get("confidence")
            forecasts.append(row)
        else:
            claims.append(row)
    return {
        "skip": bool(data.get("skip")),
        "skip_reason": data.get("skip_reason"),
        "summary": data.get("summary") or "",
        "claims": claims,
        "forecasts": forecasts,
        "share": share,
    }


def average_share(shares: Sequence[float | None]) -> float | None:
    """Mean of the known quote shares; None if there is none."""
    known = [s for s in shares if s is not None]
    return sum(known) / len(known) if known else None


def _trial_channels(session: Session) -> list[Channel]:
    return list(
        session.scalars(
            select(Channel).where(Channel.status != "rejected").order_by(Channel.title, Channel.id)
        )
    )


def _trial_context(
    session: Session, prompt: Prompt, channel_id: int | None, mode: str, **extra: object
) -> dict:
    channels = _trial_channels(session)
    if channel_id is None and channels:
        channel_id = channels[0].id
    n_posts = len(trial_posts(session, channel_id, mode)) if channel_id is not None else 0
    models, assigned = model_choices(session, "extraction_trial")
    return {
        "prompt": prompt,
        "channels": channels,
        "channel_id": channel_id,
        "modes": TRIAL_MODES,
        "mode": mode,
        "n_posts": n_posts,
        "n_posts_text": plural_posts(n_posts),
        "models": models,
        "model_selected": assigned,
        # the price is for the assigned model: the select does not recalculate it (no JS)
        "estimate": estimate_cost(session, "extraction_trial", n_posts, model_id=assigned),
        **extra,
    }


def _render_trial(
    request: Request,
    session: Session,
    prompt: Prompt,
    view: str,
    channel_id: int | None,
    mode: str,
    **extra,
):
    context = _trial_context(session, prompt, channel_id, mode, view=view, **extra)
    status_code = 400 if extra.get("error") else 200
    return templates.TemplateResponse(
        request, "_prompt_trial.html", context, status_code=status_code
    )


TRIAL_KIND_ERRORS = {
    "extraction": "Этот пробный прогон есть только у извлечения",
    "digest": "Этот пробный прогон есть только у сводки",
    "profile": "Этот пробный прогон есть только у профиля канала",
    "draft": "Этот пробный прогон есть только у черновика поста",
}


def _trial_prompt(session: Session, prompt_id: int, kind: str = "extraction") -> Prompt:
    """The prompt version for a trial route; 400 when its kind does not fit the route."""
    prompt = _get_prompt(session, prompt_id)
    if prompt.kind != kind:
        raise HTTPException(status_code=400, detail=TRIAL_KIND_ERRORS.get(kind, "Неверный вид"))
    return prompt


def _check_mode(mode: str) -> str:
    if mode not in TRIAL_MODES:
        raise HTTPException(status_code=400, detail="Неизвестный режим выборки")
    return mode


def _current_extractions(session: Session, post_ids: list[int]) -> dict[int, Extraction]:
    rows = session.scalars(
        select(Extraction).where(Extraction.post_id.in_(post_ids), Extraction.is_current)
    )
    return {e.post_id: e for e in rows}


@router.get("/prompts/{prompt_id:int}/trial/estimate", response_class=HTMLResponse)
def trial_estimate(
    request: Request,
    session: SessionDep,
    prompt_id: int,
    channel_id: int | None = None,
    mode: str = "last",
):
    """The "Запустить" button with the price for the chosen sample (HTMX fragment)."""
    prompt = _trial_prompt(session, prompt_id)
    return _render_trial(request, session, prompt, "button", channel_id, _check_mode(mode))


@router.post("/prompts/{prompt_id:int}/trial", response_class=HTMLResponse)
def trial_run(
    request: Request,
    session: SessionDep,
    llm: LlmDep,
    prompt_id: int,
    channel_id: int | None = Form(None),
    mode: str = Form("last"),
    model_id: str = Form(""),
):
    """Extract the sample with this version synchronously (batches of up to 8 posts) and show
    the saved current extraction next to the new one. Nothing is written.

    A batch with an unusable answer (ExtractionFailed) gets an error in its rows, the other
    batches go on. A batch the API rejects (LLMRejected) is halved (`split_on_reject`): the
    rejected post gets a row with the API text, the others get their results.
    Budget, peak hours and gateway errors stop the run: if no batch was
    processed the answer is 400, otherwise the finished rows are shown (200) with a warning.
    Metrics are not requested (`metrics_block=""`): the trial compares the base extraction.
    """
    prompt = _trial_prompt(session, prompt_id)
    _check_mode(mode)

    def fail(text: str):
        session.rollback()
        return _render_trial(request, session, prompt, "result", channel_id, mode, error=text)

    try:
        llm, model = trial_llm(session, llm, model_id, "extraction_trial")
    except LLMError as e:
        return fail(str(e))
    channel = session.get(Channel, channel_id) if channel_id is not None else None
    if channel is None:
        return fail("Выберите канал.")
    posts = trial_posts(session, channel.id, mode)
    if not posts:
        return fail("Нет подходящих постов.")
    current = _current_extractions(session, [p.id for p in posts])

    new_items: dict[int, ExtractionItem] = {}
    failed: dict[int, str] = {}  # post id -> error text
    cost = 0.0
    warning = None
    processed: set[int] = set()  # ids of posts that have a result or an error

    def call(part: list[Post]) -> ExtractionBatch | ExtractionFailed:
        try:
            return extract_posts(
                session,
                part,
                "daily",
                "extraction_trial",
                prompt=prompt,
                llm=llm,
                metrics_block="",
            )
        except ExtractionFailed as e:
            return e

    def on_result(part: list[Post], result: ExtractionBatch | ExtractionFailed) -> None:
        nonlocal cost
        processed.update(p.id for p in part)
        if isinstance(result, ExtractionFailed):
            failed.update({p.id: f"Модель ответила неверно: {result}" for p in part})
            return
        cost += result.cost_usd
        new_items.update({item.post_id: item for item in result.items})
        failed.update(result.failed)  # posts the model did not return a result for

    def on_reject(post: Post, reason: str) -> None:
        # the API refused this post alone (the batch was halved down to it)
        processed.add(post.id)
        failed[post.id] = reason

    for start in range(0, len(posts), BATCH_SIZE):
        try:
            split_on_reject(posts[start : start + BATCH_SIZE], call, on_result, on_reject)
        except BudgetExceeded:
            warning = "Месячный лимит расходов на LLM исчерпан."
        except PeakHoursDeferred:
            warning = "Сейчас часы пик: вызов отложен, попробуйте позже."
        except LLMError as e:
            warning = f"Ошибка обращения к LLM: {e}"
        if warning:
            break
    if warning and not processed:
        return fail(warning)

    rows = []
    for post in posts:
        if post.id not in processed:
            continue
        old = current.get(post.id)
        item = new_items.get(post.id)
        rows.append(
            {
                "post": post,
                "old": extraction_view(old.data, old.quote_ok_share) if old else None,
                "new": extraction_view(item.data, item.quote_ok_share) if item else None,
                "error": failed.get(post.id),
            }
        )
    totals = {
        "old_share": average_share([r["old"]["share"] for r in rows if r["old"]]),
        "new_share": average_share([r["new"]["share"] for r in rows if r["new"]]),
    }
    return _render_trial(
        request,
        session,
        prompt,
        "result",
        channel.id,
        mode,
        rows=rows,
        cost=cost,
        totals=totals,
        warning=warning,
        not_run=len(posts) - len(processed),
        preview=POST_PREVIEW,
        model=model,
    )


# --- Gold run of an extraction version: gold posts are extracted and scored, a GoldRun is saved ---


def _gold_context(session: Session) -> dict:
    """Context of the "Прогон по эталону" block: gold post count, models, price."""
    n_gold = session.scalar(select(func.count()).select_from(GoldItem)) or 0
    models, assigned = model_choices(session, "extraction_trial")
    return {
        "n_gold": n_gold,
        "n_gold_text": plural_posts(n_gold),
        "gold_models": models,
        "gold_model_selected": assigned,
        # the price is for the assigned model: the select does not recalculate it (no JS)
        "gold_estimate": estimate_cost(session, "extraction_trial", n_gold, model_id=assigned),
    }


@router.post("/prompts/{prompt_id:int}/gold-run", response_class=HTMLResponse)
def gold_run(
    request: Request,
    session: SessionDep,
    llm: LlmDep,
    prompt_id: int,
    model_id: str = Form(""),
):
    """Extract every gold post with this version, score it and save a `GoldRun`.

    Synchronous and paid (`purpose=extraction_trial`, no metrics). Any gateway error (budget,
    peak hours, `LLMError`) and an empty gold set: rollback and 400 with the text, no run is
    saved. Success: the runs table on `/gold` (`HX-Redirect` for HTMX, otherwise 303).
    """
    prompt = _trial_prompt(session, prompt_id)

    def fail(text: str) -> Response:
        session.rollback()
        return templates.TemplateResponse(
            request, "_prompt_gold_result.html", {"error": text}, status_code=400
        )

    try:
        llm, _ = trial_llm(session, llm, model_id, "extraction_trial")
        run_gold(session, prompt, llm)
    except BudgetExceeded:
        return fail("Месячный лимит расходов на LLM исчерпан.")
    except PeakHoursDeferred:
        return fail("Сейчас часы пик: вызов отложен, попробуйте позже.")
    except LLMError as e:
        return fail(f"Ошибка обращения к LLM: {e}")
    except ValueError as e:
        return fail(str(e))
    session.commit()
    if request.headers.get("hx-request") == "true":
        return Response(status_code=200, headers={"HX-Redirect": "/gold"})
    return RedirectResponse("/gold", status_code=303)


# --- Trial run of a digest version (nothing is saved except llm_usage, written by the gateway) ---


def _last_digest(session: Session) -> Digest | None:
    return session.scalar(select(Digest).order_by(Digest.created_at.desc(), Digest.id.desc()))


def _digest_trial_context(session: Session, view: str, **extra: object) -> dict:
    """Context of the digest trial block: the latest digest, its post count and the price."""
    last = _last_digest(session)
    n_posts = 0
    if last is not None:
        n_posts = len(collect_input(session, last.created_at, digest=last)[0]["posts"])
    models, assigned = model_choices(session, "digest_trial")
    return {
        "view": view,
        "last_digest": last,
        "n_posts": n_posts,
        "n_posts_text": plural_posts(n_posts),
        "models": models,
        "model_selected": assigned,
        # the price is for the assigned model: the select does not recalculate it (no JS)
        "estimate": estimate_cost(session, "digest_trial", n_posts, model_id=assigned),
        **extra,
    }


@router.post("/prompts/{prompt_id:int}/trial/digest", response_class=HTMLResponse)
def trial_digest_run(
    request: Request,
    session: SessionDep,
    llm: LlmDep,
    prompt_id: int,
    model_id: str = Form(""),
):
    """Run this digest version over the input of the latest digest and show the stories of that
    digest next to the new ones. Only `llm_usage` is written (by the gateway); the session is
    rolled back afterwards. Errors are shown as text in the block (400)."""
    prompt = _trial_prompt(session, prompt_id, "digest")

    def render(**extra):
        context = {"prompt": prompt, **_digest_trial_context(session, "result", **extra)}
        status_code = 400 if extra.get("error") else 200
        return templates.TemplateResponse(
            request, "_prompt_trial_digest.html", context, status_code=status_code
        )

    def fail(text: str):
        session.rollback()
        return render(error=text)

    try:
        llm, model = trial_llm(session, llm, model_id, "digest_trial")
    except LLMError as e:
        return fail(str(e))
    try:
        result = trial_digest(session, prompt, llm=llm)
    except LookupError as e:
        return fail(str(e))
    except DigestFailed as e:
        return fail(str(e))
    except BudgetExceeded:
        return fail("Месячный лимит расходов на LLM исчерпан.")
    except PeakHoursDeferred:
        return fail("Сейчас часы пик: вызов отложен, попробуйте позже.")
    except LLMError as e:
        return fail(f"Ошибка обращения к LLM: {e}")
    session.rollback()
    return render(
        old=story_views(session, {"stories": result["old"]}),
        new=story_views(session, {"stories": result["new"]}),
        cost=result["cost_usd"],
        input_posts=result["input_posts"],
        model=model,
    )


# --- Trial run of a profile version (only llm_usage is written; the profile is not stored) ---


def _profile_trial_channels(session: Session) -> list[Channel]:
    """Channels that can be tried: `active` ones and those that already have a profile."""
    kind = func.jsonb_typeof(Channel.profile)  # NULL for SQL NULL, 'null' for JSON null
    has_profile = kind.is_not(None) & (kind != "null")
    return list(
        session.scalars(
            select(Channel)
            .where(or_(Channel.status == "active", has_profile))
            .order_by(Channel.title, Channel.id)
        )
    )


def profile_view(profile: dict | None) -> dict | None:
    """A `channels.profile` dict (or a fresh one) -> what the trial table shows."""
    if not profile:
        return None
    answer = profile.get("answer") or {}
    return {
        "error": profile.get("error"),
        "has_answer": bool(answer),
        "verdict_label": VERDICT_LABELS.get(answer.get("verdict") or ""),
        "actual_role": answer.get("actual_role"),
        "suggested_role": answer.get("suggested_role"),
        "text": answer.get("text"),
        "strengths": answer.get("strengths") or [],
        "weaknesses": answer.get("weaknesses") or [],
        "model": profile.get("model"),
    }


def _profile_trial_context(
    session: Session, view: str, channel_id: int | None = None, **extra: object
) -> dict:
    channels = _profile_trial_channels(session)
    if channel_id is None and channels:
        channel_id = channels[0].id
    models, assigned = model_choices(session, "profile_trial")
    return {
        "view": view,
        "channels": channels,
        "channel_id": channel_id,
        "models": models,
        "model_selected": assigned,
        # the price is for the assigned model: the select does not recalculate it (no JS)
        "estimate": estimate_cost(session, "profile_trial", 1, model_id=assigned),
        **extra,
    }


@router.post("/prompts/{prompt_id:int}/trial/profile", response_class=HTMLResponse)
def trial_profile_run(
    request: Request,
    session: SessionDep,
    llm: LlmDep,
    prompt_id: int,
    channel_id: int | None = Form(None),
    model_id: str = Form(""),
):
    """Build the profile of the channel with this version and show the saved profile next to the
    new one. `channels.profile` is not changed; only `llm_usage` is written (by the gateway) and
    the session is rolled back afterwards. Errors are shown as text in the block (400)."""
    prompt = _trial_prompt(session, prompt_id, "profile")

    def render(**extra):
        context = {
            "prompt": prompt,
            **_profile_trial_context(session, "result", channel_id, **extra),
        }
        status_code = 400 if extra.get("error") else 200
        return templates.TemplateResponse(
            request, "_prompt_trial_profile.html", context, status_code=status_code
        )

    def fail(text: str):
        session.rollback()
        return render(error=text)

    try:
        llm, model = trial_llm(session, llm, model_id, "profile_trial")
    except LLMError as e:
        return fail(str(e))
    channel = session.get(Channel, channel_id) if channel_id is not None else None
    if channel is None:
        return fail("Выберите канал." if _profile_trial_channels(session) else "Нет каналов.")
    old = profile_view(channel.profile)
    channel_name = channel.title or channel.username or f"канал {channel.id}"
    try:
        profile = build_profile(
            session, channel, llm, prompt=prompt, purpose="profile_trial", store=False
        )
    except LLMBadResponse as e:
        return fail(f"Модель ответила неверно: {e}")
    except BudgetExceeded:
        return fail("Месячный лимит расходов на LLM исчерпан.")
    except PeakHoursDeferred:
        return fail("Сейчас часы пик: вызов отложен, попробуйте позже.")
    except LLMError as e:
        return fail(f"Ошибка обращения к LLM: {e}")
    session.rollback()
    if not profile.get("answer"):
        return fail("У канала нет разобранных постов: профиль строить не из чего.")
    return render(
        old=old,
        new=profile_view(profile),
        cost=profile.get("cost_usd") or 0.0,
        channel_name=channel_name,
        model=model,
    )


# --- Trial run of a draft version (nothing is saved except llm_usage, written by the gateway) ---


def _draft_trial_context(
    session: Session, view: str, story_key: str | None = None, **extra: object
) -> dict:
    """Context of the draft trial block: the stories of the latest digest and the price."""
    last = _last_digest(session)
    stories = story_views(session, last.content) if last is not None else []
    stories = [s for s in stories if s["key"]]
    if story_key is None and stories:
        story_key = stories[0]["key"]
    models, assigned = model_choices(session, "draft_trial")
    return {
        "view": view,
        "last_digest": last,
        "stories": stories,
        "story_key": story_key,
        "models": models,
        "model_selected": assigned,
        # the price is for the assigned model: the select does not recalculate it (no JS)
        "estimate": estimate_cost(session, "draft_trial", 1, model_id=assigned),
        **extra,
    }


@router.post("/prompts/{prompt_id:int}/trial/draft", response_class=HTMLResponse)
def trial_draft_run(
    request: Request,
    session: SessionDep,
    llm: LlmDep,
    prompt_id: int,
    story_key: str = Form(""),
    model_id: str = Form(""),
):
    """Make the text of a draft for the story of the latest digest with this version and show it
    next to the latest saved draft of that story (if any). Only `llm_usage` is written (by the
    gateway); the session is rolled back afterwards. Errors are shown as text in the block (400)."""
    prompt = _trial_prompt(session, prompt_id, "draft")

    def render(**extra):
        context = {
            "prompt": prompt,
            **_draft_trial_context(session, "result", story_key or None, **extra),
        }
        status_code = 400 if extra.get("error") else 200
        return templates.TemplateResponse(
            request, "_prompt_trial_draft.html", context, status_code=status_code
        )

    def fail(text: str):
        session.rollback()
        return render(error=text)

    try:
        llm, model = trial_llm(session, llm, model_id, "draft_trial")
    except LLMError as e:
        return fail(str(e))
    digest = _last_digest(session)
    if digest is None:
        return fail("Сводок ещё нет: черновик делается из сюжета сводки.")
    if not story_key.strip():
        return fail("Выберите сюжет.")
    story = next((s for s in story_views(session, digest.content) if s["key"] == story_key), None)
    if story is None:
        return fail(f"В последней сводке нет сюжета с ключом «{story_key}».")
    last_draft = session.scalar(
        select(Draft)
        .where(Draft.digest_id == digest.id, Draft.story_key == story_key)
        .order_by(Draft.created_at.desc(), Draft.id.desc())
    )
    old = (
        {
            "text": last_draft.text,
            "status": DRAFT_STATUS_LABELS.get(last_draft.status, last_draft.status),
            "created_at": last_draft.created_at,
        }
        if last_draft
        else None
    )
    costs: list[float] = []  # generate_draft_text returns only the text: sum the calls here
    chosen_llm = llm

    def counting_llm(*args, **kwargs):
        result = chosen_llm(*args, **kwargs)
        costs.append(result.cost_usd)
        return result

    try:
        text = generate_draft_text(
            session, digest, story_key, prompt=prompt, purpose="draft_trial", llm=counting_llm
        )
    except StoryNotFound as e:
        return fail(str(e))
    except DraftFailed as e:
        return fail(str(e))
    except BudgetExceeded:
        return fail("Месячный лимит расходов на LLM исчерпан.")
    except PeakHoursDeferred:
        return fail("Сейчас часы пик: вызов отложен, попробуйте позже.")
    except LLMError as e:
        return fail(f"Ошибка обращения к LLM: {e}")
    session.rollback()
    return render(old=old, new=text, story_title=story["title"], model=model, cost=sum(costs))
