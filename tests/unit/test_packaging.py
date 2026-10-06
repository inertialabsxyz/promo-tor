"""The container image, the local stack and the Fly.io configuration (architecture §18; NFR-7).

`make check` runs offline, so it cannot build the image. These tests check what the image, the
Compose file and `fly.toml` say against the code: one image, two commands, and a migration step
first.
"""

import shlex
import tomllib
from pathlib import Path
from typing import Any

import yaml

from promotor import worker
from promotor.api.app import create_app

ROOT = Path(__file__).parent.parent.parent


def _compose() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    return loaded


def _fly() -> dict[str, Any]:
    return tomllib.loads((ROOT / "fly.toml").read_text())


def test_the_image_runs_the_api_by_default_as_a_user_without_privileges() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert f'"{create_app.__module__}:{create_app.__name__}", "--factory"' in dockerfile
    assert dockerfile.index("USER promotor") < dockerfile.index("CMD [")
    # The migration step needs the Alembic configuration and the migration scripts.
    assert "COPY pyproject.toml alembic.ini ./" in dockerfile
    assert "COPY src ./src" in dockerfile


def test_the_stack_is_postgres_a_migration_step_the_api_and_the_worker() -> None:
    services = _compose()["services"]
    assert set(services) == {"db", "migrate", "api", "worker"}
    assert services["migrate"]["command"] == ["alembic", "upgrade", "head"]
    assert services["worker"]["command"] == ["python", "-m", worker.__name__]
    # The api runs the image's default command.
    assert "command" not in services["api"]
    assert services["api"]["ports"] == ["8000:8000"]
    for name in ("api", "worker"):
        assert services[name]["depends_on"] == {
            "migrate": {"condition": "service_completed_successfully"}
        }
    assert services["migrate"]["depends_on"] == {"db": {"condition": "service_healthy"}}


def test_the_stack_publishes_nowhere_unless_channels_are_set() -> None:
    for name in ("migrate", "api", "worker"):
        environment = _compose()["services"][name]["environment"]
        assert environment["PROMOTOR_ENABLED_CHANNELS"] == "${PROMOTOR_ENABLED_CHANNELS:-fake}"
        # The database is the Compose one, whatever a local `.env` says.
        assert "@db:5432/" in environment["PROMOTOR_DATABASE_URL"]


def test_fly_runs_the_api_and_the_worker_from_one_image_after_the_migration_step() -> None:
    fly = _fly()
    assert fly["build"] == {"dockerfile": "Dockerfile"}
    assert fly["deploy"]["release_command"] == "alembic upgrade head"
    assert set(fly["processes"]) == {"api", "worker"}
    assert fly["processes"]["worker"] == f"python -m {worker.__name__}"
    # The api command is the image's default command.
    dockerfile = (ROOT / "Dockerfile").read_text()
    default_command = ", ".join(f'"{word}"' for word in shlex.split(fly["processes"]["api"]))
    assert f"CMD [{default_command}]" in dockerfile


def test_fly_sends_traffic_only_to_the_api_and_never_stops_it() -> None:
    fly = _fly()
    service = fly["http_service"]
    assert service["processes"] == ["api"]
    assert service["internal_port"] == 8000
    assert service["force_https"] is True
    assert service["auto_stop_machines"] == "off"
    assert [check["path"] for check in service["checks"]] == ["/healthz"]
    # No other section gives the worker a service, so Fly does not stop it.
    assert "services" not in fly


def test_fly_always_starts_the_worker_again() -> None:
    # No request starts a stopped worker, so the restart policy must not have a limit.
    assert _fly()["restart"] == [{"policy": "always", "processes": ["worker"]}]


def test_fly_runs_in_production_mode_and_holds_no_secret() -> None:
    fly = _fly()
    # Production mode makes the fake channel unavailable; the secrets are set with `fly secrets`.
    assert fly["env"] == {"PROMOTOR_ENVIRONMENT": "production"}
