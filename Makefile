.PHONY: up down logs test lint migrate revision

WEB = docker compose exec -T web

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f --tail=100

test:
	$(WEB) pytest

lint:
	$(WEB) sh -c "ruff check . && ruff format --check ."

migrate:
	$(WEB) alembic upgrade head

# Usage: make revision m="add channels"
revision:
	docker compose exec -T --user $$(id -u):$$(id -g) web alembic revision -m "$(m)"
