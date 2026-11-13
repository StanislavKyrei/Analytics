"""Prompts stored in the database: loading from files, the active version, snapshots.

Files `prompts/<kind>_v<N>.md` are only the starting texts: a version that already exists in the
database is never overwritten, and the active version is never changed by loading.
"""

import hashlib
import logging
import re
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from core.db.models import PROMPT_KINDS, Prompt, PromptSnapshot

log = logging.getLogger(__name__)

# Upper bound of one prompt version text (characters); longer text is refused by `create_version`.
PROMPT_TEXT_MAX = 50_000

# `prompts/` in the application root (`/app/prompts` in the image).
DEFAULT_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

_FILE_RE = re.compile(r"^(?P<kind>[a-z_]+)_v(?P<version>\d+)\.md$")
# Not a prompt: the directory description.
_IGNORED_FILES = {"README.md"}


def sync_prompt_files(
    session: Session, directory: Path | str | None = None
) -> list[tuple[str, int]]:
    """Insert prompt versions from files that are missing in the database.

    A kind without an active version gets the highest inserted version as active; an existing
    active version stays. A missing directory is not an error. Files with a wrong name or an
    unknown kind are skipped with a warning. Returns the inserted (kind, version) pairs.
    The caller commits.
    """
    path = Path(directory) if directory is not None else DEFAULT_PROMPTS_DIR
    if not path.is_dir():
        return []

    inserted: list[tuple[str, int]] = []
    for file in sorted(path.iterdir()):
        if not file.is_file() or file.name in _IGNORED_FILES:
            continue
        match = _FILE_RE.match(file.name)
        if match is None or match["kind"] not in PROMPT_KINDS:
            log.warning("prompt file %s skipped: name does not match <kind>_v<N>.md", file.name)
            continue
        kind, version = match["kind"], int(match["version"])
        stmt = (
            insert(Prompt)
            .values(kind=kind, version=version, text=file.read_text(encoding="utf-8"))
            .on_conflict_do_nothing(constraint="uq_prompts_kind_version")
            .returning(Prompt.id)
        )
        if session.execute(stmt).first() is not None:
            inserted.append((kind, version))

    for kind in {kind for kind, _ in inserted}:
        has_active = session.scalar(
            select(Prompt.id).where(Prompt.kind == kind, Prompt.is_active).limit(1)
        )
        if has_active is None:
            top = max(version for k, version in inserted if k == kind)
            session.execute(
                update(Prompt)
                .where(Prompt.kind == kind, Prompt.version == top)
                .values(is_active=True)
            )
    session.flush()
    for kind, version in inserted:
        log.info("prompt loaded: %s v%s", kind, version)
    return inserted


def active_prompt(session: Session, kind: str) -> Prompt:
    """The active version of the prompt; `LookupError` if the kind has none."""
    prompt = session.scalar(select(Prompt).where(Prompt.kind == kind, Prompt.is_active))
    if prompt is None:
        raise LookupError(f"no active prompt of kind {kind!r}")
    return prompt


def list_versions(session: Session, kind: str) -> list[Prompt]:
    """All versions of the prompt kind, the newest first."""
    return list(
        session.scalars(select(Prompt).where(Prompt.kind == kind).order_by(Prompt.version.desc()))
    )


def create_version(session: Session, kind: str, text: str, note: str | None = None) -> Prompt:
    """Add a new inactive version (max version of the kind + 1, or 1) and return it.

    `ValueError` for an unknown kind, an empty text or a text longer than `PROMPT_TEXT_MAX`
    (Russian message for the last one). A concurrent insert of the same number is
    rejected by the `(kind, version)` unique constraint. The caller commits.
    """
    if kind not in PROMPT_KINDS:
        raise ValueError(f"unknown prompt kind {kind!r}")
    if not text or not text.strip():
        raise ValueError("prompt text is empty")
    if len(text) > PROMPT_TEXT_MAX:
        raise ValueError(f"Текст промпта не длиннее {PROMPT_TEXT_MAX} символов.")
    top = session.scalar(select(func.max(Prompt.version)).where(Prompt.kind == kind))
    prompt = Prompt(
        kind=kind,
        version=(top or 0) + 1,
        text=text,
        note=(note.strip() or None) if note else None,
        is_active=False,
    )
    session.add(prompt)
    session.flush()
    return prompt


def activate(session: Session, prompt_id: int) -> Prompt:
    """Make the version the only active one of its kind; `LookupError` if it does not exist.

    The previous active version is switched off first (the partial unique index allows only one
    active row per kind). Old versions are never deleted. The caller commits.
    """
    prompt = session.get(Prompt, prompt_id)
    if prompt is None:
        raise LookupError(f"prompt {prompt_id} not found")
    if prompt.is_active:
        return prompt
    session.execute(
        update(Prompt)
        .where(Prompt.kind == prompt.kind, Prompt.is_active, Prompt.id != prompt.id)
        .values(is_active=False)
        .execution_options(synchronize_session="fetch")
    )
    prompt.is_active = True
    session.flush()
    return prompt


def save_snapshot(session: Session, text: str, prompt_id: int | None) -> str:
    """Store the assembled prompt text once under its sha256 hash and return the hash.

    An existing snapshot is left as is. The caller commits.
    """
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    stmt = (
        insert(PromptSnapshot)
        .values(hash=digest, text=text, prompt_id=prompt_id)
        .on_conflict_do_nothing(index_elements=[PromptSnapshot.hash])
    )
    session.execute(stmt)
    return digest


def sync_prompts_at_startup(
    session_factory: Callable[[], Session], directory: Path | str | None = None
) -> None:
    """`sync_prompt_files` in its own session; never raises (the table may not exist yet)."""
    try:
        with session_factory() as session:
            sync_prompt_files(session, directory)
            session.commit()
    except Exception:
        log.exception("prompt sync failed")
