"""Questions section: the list of canonical questions with channel positions and the page of one
question. The author sets the outcome of a question, re-links or detaches a forecast, merges two
questions (`core/questions/store.py`) and decides the graph edges the model suggested or adds a
logical one by hand (`core/questions/graph.py`); the route commits, an error rolls back and
answers 400.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from core.db.models import Channel, Extraction, Forecast, Post, Question, QuestionEdge
from core.forecasts import forecast_status, local_today
from core.questions.graph import (
    LOGIC_KINDS,
    Consequence,
    add_edge,
    apply_condition_void,
    confirm_edge,
    consequences,
    neighborhood,
    reject_edge,
    void_offer,
)
from core.questions.stats import (
    EMPTY_STATS,
    QUESTION_STATUSES,
    QUESTIONS_PAGE_SIZE,
    check_question_sort,
    check_question_status,
    question_rows,
    question_stats,
)
from core.questions.store import (
    adjusted,
    link_forecast,
    merge_questions,
    set_question_outcome,
    unlink_forecast,
)
from web.deps import SessionDep
from web.templating import templates

STATUS_LABELS = {"open": "ждёт срока", "due": "к проверке", "resolved": "проверен"}
OUTCOME_LABELS = {"yes": "сбылся", "no": "не сбылся", "void": "аннулирован"}
POLARITY_LABELS = {"same": "совпадает", "opposite": "противоположна"}
EDGE_KIND_LABELS = {"implies": "влечёт", "excludes": "исключает", "refines": "уточняет"}
GRAPH_KIND_LABELS = {
    "condition": "условие для",
    "cause": "причина для",
    **EDGE_KIND_LABELS,
}
EDGE_STATUS_LABELS = {"suggested": "предложено", "confirmed": "подтверждено"}
NODE_NAME_MAX = 40
EDGES_PAGE_SIZE = 50
CLEAR = "none"

router = APIRouter()


@dataclass(frozen=True)
class PositionRow:
    """One forecast of a question: who wrote it, when, and its probability for the question."""

    forecast: Forecast
    post: Post
    channel_id: int
    channel_label: str
    adjusted: float | None


def _fail(request: Request, session: Session, text: str) -> Response:
    """Roll back and answer 400: a fragment for HTMX, an error page for a plain form."""
    session.rollback()
    if request.headers.get("hx-request") == "true":
        return HTMLResponse(f'<p class="status fail">{escape(text)}</p>', status_code=400)
    raise HTTPException(400, text)


def _done(request: Request, url: str) -> Response:
    if request.headers.get("hx-request") == "true":
        return Response(status_code=200, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _get_question(session: Session, question_id: int) -> Question:
    question = session.get(Question, question_id)
    if question is None:
        raise HTTPException(404, "Вопрос не найден")
    return question


def hint_state(question: Question) -> str | None:
    """State of the outcome hint of a question: None (no hint), "error" (the model failed),
    "unclear" (no outcome to accept) or "ready" (yes/no, the author may accept it)."""
    hint = question.hint
    if not isinstance(hint, dict) or not hint:
        return None
    if hint.get("error"):
        return "error"
    if hint.get("outcome") in ("yes", "no"):
        return "ready"
    return "unclear"


def _hint_posts(session: Session, hint: dict | None) -> list[tuple[int, str | None]]:
    """(post id, url) of the posts the hint cites, in the order of the hint; one query. A post that
    is gone keeps its id without a link. Ids come from the model's answer: only integers count."""
    ids = [i for i in (hint or {}).get("post_ids") or [] if isinstance(i, int) and i > 0]
    if not ids:
        return []
    urls = {
        post_id: url
        for post_id, url in session.execute(select(Post.id, Post.url).where(Post.id.in_(ids)))
    }
    return [(i, urls.get(i) or None) for i in dict.fromkeys(ids)]


def _get_forecast(session: Session, forecast_id: int) -> Forecast:
    forecast = session.get(Forecast, forecast_id)
    if forecast is None:
        raise HTTPException(404, "Прогноз не найден")
    return forecast


def _channel_label(channel: Channel) -> str:
    if channel.username:
        return "@" + channel.username
    return channel.title or f"канал {channel.id}"


def _positions(session: Session, question_id: int) -> list[PositionRow]:
    """Visible forecasts of the question (current extraction or with an outcome), by channel and
    post date: the revisions of each channel in order."""
    stmt = (
        select(Forecast, Post, Channel)
        .join(Extraction, Extraction.id == Forecast.extraction_id)
        .join(Post, Post.id == Forecast.post_id)
        .join(Channel, Channel.id == Post.channel_id)
        .where(
            Forecast.question_id == question_id,
            or_(Extraction.is_current, Forecast.outcome.is_not(None)),
        )
        .order_by(Channel.id, Post.date, Forecast.id)
    )
    return [
        PositionRow(
            forecast=forecast,
            post=post,
            channel_id=channel.id,
            channel_label=_channel_label(channel),
            adjusted=adjusted(forecast.probability, forecast.polarity),
        )
        for forecast, post, channel in session.execute(stmt)
    ]


@dataclass(frozen=True)
class ConsequenceRow:
    """A suggested consequence for the page: the item and the channel label of a forecast."""

    item: Consequence
    channel_label: str | None


def _consequence_rows(session: Session, question: Question) -> list[ConsequenceRow]:
    rows = []
    for item in consequences(session, question):
        label = None
        if item.forecast is not None:
            channel = session.get(Channel, item.edge.channel_id)
            label = _channel_label(channel) if channel else None
        rows.append(ConsequenceRow(item=item, channel_label=label))
    return rows


def _page_url(status: str | None, sort: str, page: int) -> str:
    params: dict[str, str | int] = {}
    if status:
        params["status"] = status
    if sort != "deadline":
        params["sort"] = sort
    if page > 1:
        params["page"] = page
    return "/questions" + (("?" + urlencode(params)) if params else "")


@router.get("/questions", response_class=HTMLResponse)
def questions_index(
    request: Request,
    session: SessionDep,
    status: str | None = None,
    sort: str = "deadline",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
):
    try:
        status = check_question_status(status)
        sort = check_question_sort(sort)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    rows, total = question_rows(session, status, sort, page, datetime.now(UTC))
    context = {
        "rows": rows,
        "hinted": {
            r.question.id
            for r in rows
            if r.question.outcome is None and hint_state(r.question) in ("ready", "unclear")
        },
        "total": total,
        "status": status,
        "sort": sort,
        "status_labels": STATUS_LABELS,
        "outcome_labels": OUTCOME_LABELS,
        "status_tabs": [(None, "Все", _page_url(None, sort, 1))]
        + [(s, STATUS_LABELS[s].capitalize(), _page_url(s, sort, 1)) for s in QUESTION_STATUSES],
        "sort_urls": {
            "deadline": _page_url(status, "deadline", 1),
            "disputed": _page_url(status, "disputed", 1),
        },
        "page": page,
        "prev_url": _page_url(status, sort, page - 1) if page > 1 else None,
        "next_url": (
            _page_url(status, sort, page + 1) if page * QUESTIONS_PAGE_SIZE < total else None
        ),
    }
    return templates.TemplateResponse(request, "questions.html", context)


@dataclass(frozen=True)
class EdgeRow:
    """A suggested edge with the questions at both ends."""

    edge: QuestionEdge
    source: Question
    target: Question


def _edges_url(page: int) -> str:
    return "/questions/edges" + (f"?page={page}" if page > 1 else "")


@router.get("/questions/edges", response_class=HTMLResponse)
def edges_page(
    request: Request,
    session: SessionDep,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
):
    """Suggested edges of the graph (by 50): the author confirms or rejects each one, or adds a
    logical edge by hand. Read-only; the actions are the POST routes below."""
    source, target = aliased(Question), aliased(Question)
    stmt = (
        select(QuestionEdge, source, target)
        .join(source, source.id == QuestionEdge.from_id)
        .join(target, target.id == QuestionEdge.to_id)
        .where(QuestionEdge.status == "suggested")
        .order_by(QuestionEdge.id.desc())
        .limit(EDGES_PAGE_SIZE)
        .offset((page - 1) * EDGES_PAGE_SIZE)
    )
    total = session.scalar(
        select(func.count()).select_from(QuestionEdge).where(QuestionEdge.status == "suggested")
    )
    context = {
        "rows": [EdgeRow(*row) for row in session.execute(stmt)],
        "total": total or 0,
        "page": page,
        "kind_labels": EDGE_KIND_LABELS,
        "logic_kinds": LOGIC_KINDS,
        "prev_url": _edges_url(page - 1) if page > 1 else None,
        "next_url": _edges_url(page + 1) if page * EDGES_PAGE_SIZE < (total or 0) else None,
    }
    return templates.TemplateResponse(request, "question_edges.html", context)


def _decide_edge(
    request: Request, session: Session, edge_id: int, page: int, decide: Callable
) -> Response:
    edge = session.get(QuestionEdge, edge_id)
    if edge is None:
        raise HTTPException(404, "Ребро не найдено")
    try:
        decide(session, edge)
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, _edges_url(page))


@router.post("/questions/edges/{edge_id:int}/confirm")
def confirm_edge_route(
    request: Request,
    session: SessionDep,
    edge_id: int,
    page: Annotated[int, Form(ge=1, le=10_000)] = 1,
):
    """Confirm a suggested edge; a cycle of `implies` or an edge already decided -> 400."""
    return _decide_edge(request, session, edge_id, page, confirm_edge)


@router.post("/questions/edges/{edge_id:int}/reject")
def reject_edge_route(
    request: Request,
    session: SessionDep,
    edge_id: int,
    page: Annotated[int, Form(ge=1, le=10_000)] = 1,
):
    """Reject a suggested edge (it is not suggested again); an edge already decided -> 400."""
    return _decide_edge(request, session, edge_id, page, reject_edge)


@router.post("/questions/edges")
def add_manual_edge(
    request: Request,
    session: SessionDep,
    from_id: Annotated[int, Form()],
    to_id: Annotated[int, Form()],
    kind: Annotated[str, Form()],
):
    """The author adds a logical edge: it is confirmed at once (an `implies` cycle -> 400). The
    author's `condition` and `cause` edges come from posts, never by hand."""
    if kind not in LOGIC_KINDS:
        return _fail(request, session, "Вручную добавляются только виды: " + ", ".join(LOGIC_KINDS))
    try:
        edge = add_edge(session, from_id, to_id, kind)
        if edge is None:
            raise ValueError("Такое ребро уже есть")
        confirm_edge(session, edge)
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, "/questions/edges")


@router.get("/questions/{question_id:int}", response_class=HTMLResponse)
def question_page(request: Request, session: SessionDep, question_id: int):
    question = _get_question(session, question_id)
    merged_into = (
        session.get(Question, question.merged_into_id) if question.merged_into_id else None
    )
    context = {
        "q": question,
        "merged_into": merged_into,
        "status": forecast_status(question.outcome, question.deadline, local_today()),
        "stats": question_stats(session, [question.id]).get(question.id, EMPTY_STATS),
        "positions": _positions(session, question.id),
        "status_labels": STATUS_LABELS,
        "outcome_labels": OUTCOME_LABELS,
        "polarity_labels": POLARITY_LABELS,
        "consequences": _consequence_rows(session, question),
        "hint_state": hint_state(question),
        "hint_posts": _hint_posts(session, question.hint),
    }
    return templates.TemplateResponse(request, "question.html", context)


def _node_name(text: str) -> str:
    """Short label of a graph node; the full text goes to the tooltip."""
    if len(text) <= NODE_NAME_MAX:
        return text
    return text[:NODE_NAME_MAX].rstrip() + "…"


@router.get("/questions/{question_id:int}/graph", response_class=HTMLResponse)
def question_graph(request: Request, session: SessionDep, question_id: int):
    """Neighbourhood of the question (two steps, both directions, edges not `rejected`): an ECharts
    graph for the eye and a table of edges for everything else. Read-only."""
    question = _get_question(session, question_id)
    context: dict = {"q": question, "merged_into": None, "nodes": [], "edges": [], "rows": []}
    if question.merged_into_id:
        context["merged_into"] = session.get(Question, question.merged_into_id)
        return templates.TemplateResponse(request, "question_graph.html", context)
    hood = neighborhood(session, question.id)
    questions = {
        q.id: q for q in session.scalars(select(Question).where(Question.id.in_(hood.depths)))
    }
    questions.setdefault(question.id, question)
    stats = question_stats(session, list(questions))
    edges = [e for e in hood.edges if e.from_id in questions and e.to_id in questions]
    context["nodes"] = [
        {
            "name": str(q.id),
            "text": q.text,
            "short": _node_name(q.text),
            "channels": stats.get(q.id, EMPTY_STATS).channels,
            "depth": hood.depths.get(q.id, 0),
            "url": f"/questions/{q.id}",
        }
        for q in questions.values()
    ]
    context["edges"] = [
        {
            "source": str(e.from_id),
            "target": str(e.to_id),
            "kind": e.kind,
            "status": e.status,
            "title": f"№{e.from_id} {GRAPH_KIND_LABELS.get(e.kind, e.kind)} №{e.to_id}",
        }
        for e in edges
    ]
    context["rows"] = [(e, questions[e.from_id], questions[e.to_id]) for e in edges]
    context["kind_labels"] = GRAPH_KIND_LABELS
    context["edge_status_labels"] = EDGE_STATUS_LABELS
    return templates.TemplateResponse(request, "question_graph.html", context)


@router.post("/questions/{question_id:int}/outcome")
def change_question_outcome(
    request: Request,
    session: SessionDep,
    question_id: int,
    outcome: Annotated[str, Form()] = "",
):
    """Set (yes/no/void) or clear (none) the outcome of the question and all its forecasts."""
    question = _get_question(session, question_id)
    try:
        set_question_outcome(session, question, None if outcome == CLEAR else outcome)
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, f"/questions/{question_id}")


@router.post("/questions/{question_id:int}/hint/accept")
def accept_hint(request: Request, session: SessionDep, question_id: int):
    """Set the outcome the model suggested. Rechecked here: the hint is a yes/no without an error,
    the question is not merged and has no outcome yet (a hint never overwrites the author's
    outcome). The hint itself stays in the row as the record of where the outcome came from."""
    question = _get_question(session, question_id)
    if question.merged_into_id is not None:
        return _fail(request, session, "Вопрос слит с другим: подсказка к нему не применяется")
    if question.outcome is not None:
        return _fail(request, session, "У вопроса уже есть исход")
    if hint_state(question) != "ready":
        return _fail(request, session, "Подсказку нельзя принять: в ней нет исхода «да» или «нет»")
    try:
        set_question_outcome(session, question, question.hint["outcome"])
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, f"/questions/{question_id}")


@router.post("/questions/{question_id:int}/hint/reject")
def reject_hint(request: Request, session: SessionDep, question_id: int):
    """Drop the hint; `hint_at` stays, so the step asks again only after the repeat period."""
    question = _get_question(session, question_id)
    if hint_state(question) is None:
        return _fail(request, session, "У вопроса нет подсказки")
    question.hint = None
    session.commit()
    return _done(request, f"/questions/{question_id}")


@router.post("/questions/{question_id:int}/consequence")
def apply_consequence(
    request: Request,
    session: SessionDep,
    question_id: int,
    target_id: Annotated[int, Form()],
    outcome: Annotated[str, Form()],
):
    """Apply one suggested consequence of this question's outcome to another question. The
    suggestion is recomputed from the confirmed edges now; anything else -> 400."""
    question = _get_question(session, question_id)
    match = next(
        (
            c
            for c in consequences(session, question)
            if c.question is not None and c.question.id == target_id and c.outcome == outcome
        ),
        None,
    )
    if match is None or match.question is None:
        return _fail(request, session, "Такого следствия нет: граф или исходы изменились")
    try:
        set_question_outcome(session, match.question, match.outcome)
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, f"/questions/{question_id}")


@router.post("/forecasts/{forecast_id}/condition-void")
def condition_void(request: Request, session: SessionDep, forecast_id: int):
    """Void a forecast whose condition failed, only while the suggestion still holds."""
    forecast = _get_forecast(session, forecast_id)
    offer = void_offer(session, forecast)
    if offer is None:
        return _fail(request, session, "Для прогноза нет предложения аннулировать его по условию")
    try:
        apply_condition_void(session, forecast)
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, f"/questions/{offer.edge.from_id}")


@router.post("/questions/{question_id:int}/merge")
def merge_question(
    request: Request,
    session: SessionDep,
    question_id: int,
    target_id: Annotated[int, Form()],
):
    """Merge this question into another one; different outcomes -> 400, nothing changes."""
    source = _get_question(session, question_id)
    target = session.get(Question, target_id)
    if target is None:
        return _fail(request, session, f"Вопрос №{target_id} не найден")
    try:
        merge_questions(session, source, target)
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, f"/questions/{target.id}")


@router.post("/forecasts/{forecast_id}/question")
def relink_forecast(
    request: Request,
    session: SessionDep,
    forecast_id: int,
    question_id: Annotated[int, Form()],
    polarity: Annotated[str, Form()],
):
    """Link the forecast to another question (outcomes are inherited by `link_forecast`)."""
    forecast = _get_forecast(session, forecast_id)
    question = session.get(Question, question_id)
    if question is None:
        return _fail(request, session, f"Вопрос №{question_id} не найден")
    try:
        link_forecast(session, forecast, question, polarity)
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, f"/questions/{question.id}")


@router.post("/forecasts/{forecast_id}/unlink")
def unlink_forecast_route(request: Request, session: SessionDep, forecast_id: int):
    """Detach the forecast from its question; its outcome stays."""
    forecast = _get_forecast(session, forecast_id)
    question_id = forecast.question_id
    if question_id is None:
        return _fail(request, session, "Прогноз не привязан к вопросу")
    unlink_forecast(session, forecast)
    session.commit()
    return _done(request, f"/questions/{question_id}")
