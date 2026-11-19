"""Question graph: edges, cycle check, neighbourhood, cause edges from `because`.

Every function only flushes; the caller commits. Errors for a human are `ValueError` with
Russian text. This module does not import `store.py` (`store.merge_questions` calls `move_edges`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from core.db.models import (
    QUESTION_EDGE_KINDS,
    Extraction,
    Forecast,
    Post,
    Question,
    QuestionEdge,
)

log = logging.getLogger(__name__)

AUTHOR_KINDS = ("condition", "cause")
LOGIC_KINDS = ("implies", "excludes", "refines")
NEIGHBORHOOD_DEPTH = 2
# Author consistency: confirmed `excludes` with the sum of adjusted probabilities above
# EXCLUDES_SUM_MAX, confirmed `implies` A -> B with p(A) above p(B) + IMPLIES_GAP.
EXCLUDES_SUM_MAX = 1.2
IMPLIES_GAP = 0.2


@dataclass(frozen=True)
class Neighborhood:
    """Questions around a centre (id -> distance from it) and the edges between them."""

    depths: dict[int, int]
    edges: list[QuestionEdge]


def add_edge(
    session: Session,
    from_id: int,
    to_id: int,
    kind: str,
    channel_id: int | None = None,
    post_id: int | None = None,
    now: datetime | None = None,
) -> QuestionEdge | None:
    """Insert an edge; returns it, or None if the same edge already exists (any status).

    `condition` and `cause` are the author's: they need `channel_id` and `post_id` and are
    `confirmed` at once. `implies`, `excludes`, `refines` are logical: no post, `suggested`.
    `ON CONFLICT DO NOTHING`: a rejected edge is not brought back. Unknown kind, a loop, a missing
    or merged question, wrong post fields -> ValueError. Flushes; the caller commits.
    """
    if kind not in QUESTION_EDGE_KINDS:
        raise ValueError(
            "Вид ребра: одно из " + ", ".join(QUESTION_EDGE_KINDS) + f", получено {kind!r}"
        )
    if from_id == to_id:
        raise ValueError("Ребро не может вести из вопроса в него же")
    for question_id in (from_id, to_id):
        question = session.get(Question, question_id)
        if question is None:
            raise ValueError(f"Вопрос {question_id} не найден")
        if question.merged_into_id is not None:
            raise ValueError(f"Вопрос {question_id} слит с вопросом {question.merged_into_id}")
    values: dict = {"from_id": from_id, "to_id": to_id, "kind": kind}
    if kind in AUTHOR_KINDS:
        if channel_id is None or post_id is None:
            raise ValueError("У авторского ребра должны быть канал и пост")
        values.update(
            channel_id=channel_id,
            post_id=post_id,
            status="confirmed",
            decided_at=now or datetime.now(UTC),
        )
    else:
        if post_id is not None:
            raise ValueError("У логического ребра не бывает поста")
        values.update(channel_id=channel_id, status="suggested")
    edge_id = session.execute(
        insert(QuestionEdge).values(**values).on_conflict_do_nothing().returning(QuestionEdge.id)
    ).scalar()
    if edge_id is None:
        return None
    return session.get(QuestionEdge, edge_id)


_CYCLE_SQL = text(
    """
    WITH RECURSIVE reach(id) AS (
        SELECT CAST(:start AS integer)
        UNION
        SELECT e.to_id FROM question_edges e JOIN reach r ON e.from_id = r.id
        WHERE e.kind = 'implies' AND e.status = 'confirmed'
    )
    SELECT 1 FROM reach WHERE id = :goal LIMIT 1
    """
)


def implies_cycle(session: Session, from_id: int, to_id: int) -> bool:
    """True if a confirmed `implies` edge `from_id -> to_id` would close a cycle: a path of
    confirmed `implies` edges leads from `to_id` to `from_id` (or the edge is a loop)."""
    session.flush()
    return session.execute(_CYCLE_SQL, {"start": to_id, "goal": from_id}).first() is not None


def _decide(session: Session, edge: QuestionEdge, status: str, now: datetime | None) -> None:
    if edge.status != "suggested":
        raise ValueError("Ребро уже обработано")
    edge.status = status
    edge.decided_at = now or datetime.now(UTC)
    session.flush()


def confirm_edge(session: Session, edge: QuestionEdge, now: datetime | None = None) -> QuestionEdge:
    """Confirm a suggested edge. `implies` that would close a cycle of confirmed `implies`
    edges -> ValueError, nothing changes. An edge that is not `suggested` -> ValueError.
    Flushes; the caller commits."""
    if edge.status != "suggested":
        raise ValueError("Ребро уже обработано")
    if edge.kind == "implies" and implies_cycle(session, edge.from_id, edge.to_id):
        raise ValueError(
            "Подтверждение создаст цикл в цепочке «следует из»: "
            f"вопрос {edge.to_id} уже ведёт к вопросу {edge.from_id}"
        )
    _decide(session, edge, "confirmed", now)
    return edge


def reject_edge(session: Session, edge: QuestionEdge, now: datetime | None = None) -> QuestionEdge:
    """Reject a suggested edge (it stays in the table and is not suggested again). An edge that
    is not `suggested` -> ValueError. Flushes; the caller commits."""
    _decide(session, edge, "rejected", now)
    return edge


_NEIGHBORHOOD_SQL = text(
    """
    WITH RECURSIVE around(id, depth) AS (
        SELECT CAST(:start AS integer), 0
        UNION
        SELECT CASE WHEN e.from_id = a.id THEN e.to_id ELSE e.from_id END, a.depth + 1
        FROM around a
        JOIN question_edges e ON (e.from_id = a.id OR e.to_id = a.id)
        WHERE e.status <> 'rejected' AND a.depth < :depth
    )
    SELECT id, MIN(depth) AS depth FROM around GROUP BY id
    """
)


def neighborhood(
    session: Session, question_id: int, depth: int = NEIGHBORHOOD_DEPTH
) -> Neighborhood:
    """Questions within `depth` steps of `question_id` in both directions over edges that are
    not `rejected`, with the distance of each, and all non-rejected edges between them."""
    if depth < 0:
        raise ValueError("Глубина не может быть отрицательной")
    session.flush()
    depths = {
        row.id: row.depth
        for row in session.execute(_NEIGHBORHOOD_SQL, {"start": question_id, "depth": depth})
    }
    edges = list(
        session.scalars(
            select(QuestionEdge)
            .where(
                QuestionEdge.status != "rejected",
                QuestionEdge.from_id.in_(depths),
                QuestionEdge.to_id.in_(depths),
            )
            .order_by(QuestionEdge.id)
        )
    )
    return Neighborhood(depths=depths, edges=edges)


def cause_edges(session: Session, post_ids: Iterable[int]) -> list[QuestionEdge]:
    """`cause` edges from `because` of the current extractions of the posts.

    `claims[].because` lists ids of other claims of the same post that the claim relies on. Claim
    A relies on claim B, both are forecasts linked to questions -> edge question(B) -> question(A),
    `confirmed`, with the channel and the post. No question on either side or the same question
    on both -> no edge; an edge that already exists is not made again. Returns the new edges.
    Flushes; the caller commits. No LLM.
    """
    ids = list(post_ids)
    if not ids:
        return []
    session.flush()
    rows = session.execute(
        select(Extraction.id, Extraction.data, Post.id, Post.channel_id)
        .join(Post, Post.id == Extraction.post_id)
        .where(Extraction.post_id.in_(ids), Extraction.is_current.is_(True))
        .order_by(Post.id)
    ).all()
    extraction_ids = [row[0] for row in rows]
    questions: dict[tuple[int, str], int] = {}
    if extraction_ids:
        for extraction_id, claim_id, question_id in session.execute(
            select(Forecast.extraction_id, Forecast.claim_local_id, Forecast.question_id).where(
                Forecast.extraction_id.in_(extraction_ids), Forecast.question_id.is_not(None)
            )
        ):
            questions[(extraction_id, claim_id)] = question_id
    created: list[QuestionEdge] = []
    seen: set[tuple[int, int, int]] = set()
    for extraction_id, data, post_id, channel_id in rows:
        for claim in (data or {}).get("claims") or []:
            if not isinstance(claim, dict):
                continue
            because = claim.get("because")
            to_question = questions.get((extraction_id, str(claim.get("id"))))
            if to_question is None or not isinstance(because, list):
                continue
            for cause_id in because:
                from_question = questions.get((extraction_id, str(cause_id)))
                if from_question is None or from_question == to_question:
                    continue
                key = (from_question, to_question, post_id)
                if key in seen:
                    continue
                seen.add(key)
                edge = add_edge(
                    session,
                    from_question,
                    to_question,
                    "cause",
                    channel_id=channel_id,
                    post_id=post_id,
                )
                if edge is not None:
                    created.append(edge)
    return created


def move_edges(session: Session, source_id: int, target_id: int) -> None:
    """Edges of `source` (either end) go to `target`, for `merge_questions`.

    Edges between the two become loops and are deleted; an edge that would duplicate an existing
    one of `target` (same ends, kind and post) is deleted, the existing one stays whatever its
    status. Flushes; the caller commits.
    """
    session.flush()
    edges = list(
        session.scalars(
            select(QuestionEdge)
            .where(or_(QuestionEdge.from_id == source_id, QuestionEdge.to_id == source_id))
            .order_by(QuestionEdge.id)
        )
    )
    for edge in edges:
        new_from = target_id if edge.from_id == source_id else edge.from_id
        new_to = target_id if edge.to_id == source_id else edge.to_id
        if new_from == new_to:
            session.delete(edge)
            session.flush()
            continue
        post_cond = (
            QuestionEdge.post_id.is_(None)
            if edge.post_id is None
            else QuestionEdge.post_id == edge.post_id
        )
        duplicate = session.scalar(
            select(QuestionEdge.id)
            .where(
                QuestionEdge.from_id == new_from,
                QuestionEdge.to_id == new_to,
                QuestionEdge.kind == edge.kind,
                post_cond,
                QuestionEdge.id != edge.id,
            )
            .limit(1)
        )
        if duplicate is not None:
            session.delete(edge)
        else:
            edge.from_id, edge.to_id = new_from, new_to
        session.flush()


@dataclass(frozen=True)
class Consequence:
    """A suggested follow-up of an outcome. Either `question` gets `outcome` (`forecast` is None)
    or `forecast` is voided because its condition failed (`outcome` is `void`). `edge` is the
    confirmed edge the suggestion comes from; `reason` is a sentence for the author."""

    edge: QuestionEdge
    outcome: str
    reason: str
    question: Question | None = None
    forecast: Forecast | None = None


def _voidable_forecasts(session: Session, edge: QuestionEdge) -> list[Forecast]:
    """Forecasts of the edge's channel on `to_id` with a condition that are not yet voided for it
    and not yet resolved as yes/no; visible ones only (current extraction or with an outcome)."""
    if edge.channel_id is None:
        return []
    return list(
        session.scalars(
            select(Forecast)
            .join(Extraction, Extraction.id == Forecast.extraction_id)
            .join(Post, Post.id == Forecast.post_id)
            .where(
                Forecast.question_id == edge.to_id,
                Post.channel_id == edge.channel_id,
                func.length(func.btrim(Forecast.condition)) > 0,
                Forecast.condition_void.is_(False),
                or_(Forecast.outcome.is_(None), Forecast.outcome == "void"),
                or_(Extraction.is_current.is_(True), Forecast.outcome.is_not(None)),
            )
            .order_by(Forecast.id)
        )
    )


def consequences(session: Session, question: Question) -> list[Consequence]:
    """What the outcome of `question` suggests, from confirmed edges only. Nothing is applied.

    `implies` A -> B: A = yes -> B yes; B = no -> A no. `excludes` (either direction): one side
    yes -> the other no. Condition question = no -> for each `condition` edge from it, forecasts of
    the edge's channel on `to_id` that have a condition and no `condition_void` -> `void`.
    A target question that already has an outcome (the same one: already applied; another one:
    a conflict we do not force) gets no suggestion; a forecast already `condition_void` or
    resolved yes/no gets none either. The same target and outcome are suggested once; opposite
    suggestions for one target both stay, the author chooses. Question without a yes/no outcome
    or merged -> []. Reads only.
    """
    if question.outcome not in ("yes", "no") or question.merged_into_id is not None:
        return []
    session.flush()
    qid = question.id
    edges = session.scalars(
        select(QuestionEdge)
        .where(
            QuestionEdge.status == "confirmed",
            QuestionEdge.kind.in_(("implies", "excludes", "condition")),
            or_(QuestionEdge.from_id == qid, QuestionEdge.to_id == qid),
        )
        .order_by(QuestionEdge.id)
    )
    result: list[Consequence] = []
    seen: set[tuple] = set()
    for edge in edges:
        target_id: int | None = None
        outcome = ""
        reason = ""
        if edge.kind == "implies":
            if edge.from_id == qid and question.outcome == "yes":
                target_id, outcome = edge.to_id, "yes"
                reason = f"Вопрос №{qid} сбылся, а из него следует вопрос №{target_id}"
            elif edge.to_id == qid and question.outcome == "no":
                target_id, outcome = edge.from_id, "no"
                reason = f"Вопрос №{qid} не сбылся, а он следует из вопроса №{target_id}"
        elif edge.kind == "excludes":
            if question.outcome == "yes":
                target_id = edge.to_id if edge.from_id == qid else edge.from_id
                outcome = "no"
                reason = f"Вопросы №{qid} и №{target_id} исключают друг друга, а №{qid} сбылся"
        elif edge.from_id == qid and question.outcome == "no":
            for forecast in _voidable_forecasts(session, edge):
                key = ("forecast", forecast.id)
                if key in seen:
                    continue
                seen.add(key)
                result.append(
                    Consequence(
                        edge=edge,
                        outcome="void",
                        reason=f"Условие — вопрос №{qid} — не сбылось",
                        forecast=forecast,
                    )
                )
            continue
        if target_id is None:
            continue
        target = session.get(Question, target_id)
        if target is None or target.merged_into_id is not None or target.outcome is not None:
            continue
        key = ("question", target_id, outcome)
        if key in seen:
            continue
        seen.add(key)
        result.append(Consequence(edge=edge, outcome=outcome, reason=reason, question=target))
    return result


def void_offer(session: Session, forecast: Forecast) -> Consequence | None:
    """The suggestion to void `forecast` because its condition failed, if there is one now:
    a confirmed `condition` edge of the forecast's channel into its question from a question
    with outcome `no` (see `consequences`)."""
    if forecast.question_id is None:
        return None
    sources = session.scalars(
        select(Question)
        .join(QuestionEdge, QuestionEdge.from_id == Question.id)
        .where(
            QuestionEdge.to_id == forecast.question_id,
            QuestionEdge.kind == "condition",
            QuestionEdge.status == "confirmed",
            Question.outcome == "no",
        )
        .order_by(Question.id)
    )
    for source in sources:
        for item in consequences(session, source):
            if item.forecast is not None and item.forecast.id == forecast.id:
                return item
    return None


def apply_condition_void(
    session: Session, forecast: Forecast, now: datetime | None = None
) -> Forecast:
    """Void the forecast because its condition failed: `condition_void = True`, `outcome = void`,
    `resolved_at`. Allowed only while `void_offer` still suggests it, otherwise ValueError and
    nothing changes. The outcome of its question does not touch it afterwards. Flushes; the
    caller commits."""
    if void_offer(session, forecast) is None:
        raise ValueError("Для прогноза нет предложения аннулировать его по условию")
    forecast.condition_void = True
    forecast.outcome = "void"
    forecast.resolved_at = now or datetime.now(UTC)
    session.flush()
    return forecast


@dataclass(frozen=True)
class Inconsistency:
    """A pair of a channel's positions that contradicts a confirmed edge.

    `kind` is `excludes` (`value` is the sum of the adjusted probabilities, `limit` is
    `EXCLUDES_SUM_MAX`) or `implies` (`value` is p(first) - p(second), `limit` is `IMPLIES_GAP`;
    `first` implies `second`). `excess` = `value - limit`, always positive.
    """

    kind: str
    first: Question
    second: Question
    first_p: float
    second_p: float
    value: float
    limit: float
    excess: float


def author_consistency(session: Session, channel_id: int) -> list[Inconsistency]:
    """Contradictions in a channel's forecasts: positions (the latest forecast per question, see
    `stats.channel_positions`) against confirmed `excludes` and `implies` edges. Only pairs where
    the channel has a position on both questions count; `excludes` is symmetric, so a pair is
    reported once. Comparison is strict (`>`) on values rounded to 6 digits, so 0.6 + 0.6 is not
    above 1.2. Most excessive first. Read only."""
    # Lazy import: stats -> store -> graph.
    from core.questions.stats import channel_positions

    positions = channel_positions(session, channel_id)
    if len(positions) < 2:
        return []
    edges = session.scalars(
        select(QuestionEdge)
        .where(
            QuestionEdge.kind.in_(("excludes", "implies")),
            QuestionEdge.status == "confirmed",
            QuestionEdge.from_id.in_(positions),
            QuestionEdge.to_id.in_(positions),
        )
        .order_by(QuestionEdge.id)
    ).all()
    if not edges:
        return []
    questions = {
        q.id: q for q in session.scalars(select(Question).where(Question.id.in_(positions)))
    }
    found: list[Inconsistency] = []
    seen_excludes: set[frozenset[int]] = set()
    for edge in edges:
        first_p, second_p = positions[edge.from_id], positions[edge.to_id]
        if edge.kind == "excludes":
            pair = frozenset((edge.from_id, edge.to_id))
            if pair in seen_excludes:
                continue
            seen_excludes.add(pair)
            value, limit = round(first_p + second_p, 6), EXCLUDES_SUM_MAX
        else:
            value, limit = round(first_p - second_p, 6), IMPLIES_GAP
        if value > limit:
            found.append(
                Inconsistency(
                    kind=edge.kind,
                    first=questions[edge.from_id],
                    second=questions[edge.to_id],
                    first_p=first_p,
                    second_p=second_p,
                    value=value,
                    limit=limit,
                    excess=round(value - limit, 6),
                )
            )
    found.sort(key=lambda item: (-item.excess, item.first.id, item.second.id))
    return found
