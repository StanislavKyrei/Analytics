FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first, so the layer is cached until pyproject.toml changes.
COPY pyproject.toml ./
RUN pip install ".[dev]"

COPY . .

CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000"]
