FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first, so the layer is cached until pyproject.toml or constraints.txt changes.
# Versions are pinned in constraints.txt (update them as a separate task).
COPY pyproject.toml constraints.txt ./
RUN pip install -c constraints.txt ".[dev]"

# Run as a non-root user. /app itself is chowned too, so pytest and ruff can create their caches there.
RUN useradd --create-home --uid 1000 app && chown app:app /app

COPY --chown=app:app . .

USER app

CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000"]
