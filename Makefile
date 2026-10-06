.PHONY: check lint typecheck test test-unit test-integration test-invariants test-eval fix \
	install db-up migrate run worker console

# CI gate: must pass before every commit.
check: lint typecheck test

lint:
	ruff format --check .
	ruff check .

typecheck:
	mypy src/promotor

# All tests except the agent evals. Integration and invariant tests need Postgres (make db-up).
test:
	pytest tests/unit tests/integration tests/invariants tests/console

test-unit:
	pytest tests/unit

test-integration:
	pytest tests/integration

test-invariants:
	pytest tests/invariants

# Agent golden set (Phase A.7): calls the real model, so it is never part of `make check`.
test-eval:
	pytest tests/eval

fix:
	ruff format .
	ruff check --fix .

# One-time local setup: install the package with its dev tooling.
install:
	pip install -e ".[dev]"

# Start the local Postgres (docker-compose.yml) and wait until it accepts connections.
db-up:
	docker compose up -d --wait db

# Apply migrations to PROMOTOR_DATABASE_URL_DIRECT (or PROMOTOR_DATABASE_URL).
migrate:
	alembic upgrade head

run:
	uvicorn promotor.api.app:create_app --factory --host 0.0.0.0 --port 8000 --no-access-log

worker:
	python -m promotor.worker

# The review console (architecture §18, §20). It needs only the PROMOTOR_CONSOLE_ settings.
console:
	uvicorn promotor.console.app:create_app --factory --host 0.0.0.0 --port 8080 --no-access-log
