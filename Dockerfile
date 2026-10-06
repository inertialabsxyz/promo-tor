# One image, three commands (architecture §18):
#   api      uvicorn promotor.api.app:create_app --factory --host 0.0.0.0 --port 8000   (default)
#   worker   python -m promotor.worker
#   console  uvicorn promotor.console.app:create_app --factory --host 0.0.0.0 --port 8080 --no-access-log
# Migrations run as a release step: alembic upgrade head
# The console is a client of the api: it needs only the PROMOTOR_CONSOLE_ settings, and it gets no
# database URL and no encryption key.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml alembic.ini ./
COPY src ./src
RUN pip install .

RUN useradd --system --no-create-home promotor
USER promotor

# 8000: the api. The worker serves metrics on PROMOTOR_WORKER_METRICS_PORT, if set. The console
# command listens on 8080.
EXPOSE 8000
# Requests are logged as JSON by the app itself, with a correlation ID.
CMD ["uvicorn", "promotor.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
