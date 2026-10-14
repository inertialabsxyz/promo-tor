"""The container image, the local stack and the Fly.io configuration (architecture §18; NFR-7).

`make check` runs offline, so it cannot build the image. These tests check what the image, the
Compose file, `fly.toml` and `fly.console.toml` say against the code: one image, a migration step
first, then the api and the worker, and the console as a third command with its own settings only.
"""

import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

import yaml

from promotor import worker
from promotor.api.app import create_app
from promotor.console import urls as console_urls
from promotor.console.app import create_app as create_console_app
from promotor.console.auth import build_auth
from promotor.console.settings import ConsoleSettings

ROOT = Path(__file__).parent.parent.parent
CONSOLE_PORT = 8080
# The third command of the image (architecture §18). Without `--no-access-log`, uvicorn's access
# line holds the query of each request.
CONSOLE_COMMAND = [
    "uvicorn",
    f"{create_console_app.__module__}:{create_console_app.__name__}",
    "--factory",
    "--host",
    "0.0.0.0",
    "--port",
    str(CONSOLE_PORT),
    "--no-access-log",
]
CONSOLE_PREFIX = "PROMOTOR_CONSOLE_"


def _compose() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    return loaded


def _fly() -> dict[str, Any]:
    return tomllib.loads((ROOT / "fly.toml").read_text())


def _fly_console() -> dict[str, Any]:
    return tomllib.loads((ROOT / "fly.console.toml").read_text())


def _console_environment() -> dict[str, str]:
    """The environment of the Compose console service when no variable is set: each
    `${NAME:-default}` gives its default."""
    environment: dict[str, str] = _compose()["services"]["console"]["environment"]
    return {
        name: re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", value) for name, value in environment.items()
    }


def test_the_image_runs_the_api_by_default_as_a_user_without_privileges() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert f'"{create_app.__module__}:{create_app.__name__}", "--factory"' in dockerfile
    assert dockerfile.index("USER promotor") < dockerfile.index("CMD [")
    # The migration step needs the Alembic configuration and the migration scripts.
    assert "COPY pyproject.toml alembic.ini ./" in dockerfile
    assert "COPY src ./src" in dockerfile
    # The comment at the top names the third command.
    assert f"#   console  {' '.join(CONSOLE_COMMAND)}\n" in dockerfile


def test_the_stack_is_postgres_a_migration_step_the_api_the_worker_and_the_console() -> None:
    services = _compose()["services"]
    assert set(services) == {"db", "migrate", "api", "worker", "console"}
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


def test_the_console_service_runs_the_third_command_of_the_same_image() -> None:
    services = _compose()["services"]
    console = services["console"]
    assert console["build"] == services["api"]["build"] == "."
    assert console["command"] == CONSOLE_COMMAND
    # Port 8080 of the local machine only: the access code of this service is not a secret.
    assert console["ports"] == [f"127.0.0.1:{CONSOLE_PORT}:{CONSOLE_PORT}"]
    assert console["depends_on"] == ["api"]
    # The same command as `make console`.
    assert f"console:\n\t{' '.join(CONSOLE_COMMAND)}\n" in (ROOT / "Makefile").read_text()


def test_the_console_service_gets_only_the_console_settings() -> None:
    compose = _compose()
    console = compose["services"]["console"]
    # None of the `x-app` block: no `.env` file, no database URL and no encryption key
    # (architecture §18; NFR-9).
    assert "env_file" not in console
    names = set(console["environment"])
    assert names == {
        f"{CONSOLE_PREFIX}{field.upper()}"
        for field in ConsoleSettings.model_fields
        if field != "session_seconds"
    }
    assert not names & set(compose["x-app"]["environment"])
    # The api of the same stack, by its service name and its port.
    api_port = compose["services"]["api"]["ports"][0].split(":")[-1]
    assert console["environment"][f"{CONSOLE_PREFIX}API_BASE_URL"] == f"http://api:{api_port}"
    for name in ("migrate", "api", "worker"):
        assert not [key for key in compose["services"][name]["environment"] if "CONSOLE" in key]


def test_the_console_service_starts_with_test_values_that_are_not_for_production() -> None:
    raw = _compose()["services"]["console"]["environment"]
    # The tester and the session key are fixed test values, and they say what they are.
    for name in ("TESTERS", "SESSION_SECRET"):
        value = raw[f"{CONSOLE_PREFIX}{name}"]
        assert "$" not in value and "not-for-production" in value, name
    # The two values of the organisation come from the operator; without them the console
    # starts with a value that the api refuses.
    for name in ("API_KEY", "INBOUND_WEBHOOK_SECRET"):
        value = raw[f"{CONSOLE_PREFIX}{name}"]
        assert value == f"${{{CONSOLE_PREFIX}{name}:-not-set-make-an-organisation-first}}", name
    # The console accepts these values: it starts, and the login operates.
    environment = _console_environment()
    settings = ConsoleSettings(
        _env_file=None,  # type: ignore[call-arg]  # pydantic-settings' own argument, not a field
        **{name.removeprefix(CONSOLE_PREFIX).lower(): value for name, value in environment.items()},
    )
    auth = build_auth(
        testers=settings.testers.get_secret_value(),
        session_secret=settings.session_secret.get_secret_value(),
        session_seconds=settings.session_seconds,
    )
    assert auth.check("tester", "local-test-code-not-for-production")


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


def test_fly_runs_the_console_as_a_second_app_with_no_release_command_and_no_secret() -> None:
    fly, console = _fly(), _fly_console()
    # A second app from the same image (architecture §19 item 55).
    assert console["app"] != fly["app"]
    assert console["build"] == fly["build"]
    assert console["primary_region"] == fly["primary_region"]
    # One process: the third command of the image.
    assert console["processes"] == {"console": " ".join(CONSOLE_COMMAND)}
    # The console has no database, thus no migration step.
    assert "deploy" not in console
    # The only values in the file are the public addresses of the api app and of the console
    # app. Each other console setting is a secret, set with `fly secrets`.
    assert console["env"] == {
        f"{CONSOLE_PREFIX}API_BASE_URL": f"https://{fly['app']}.fly.dev",
        f"{CONSOLE_PREFIX}PUBLIC_BASE_URL": f"https://{console['app']}.fly.dev",
    }
    assert set(console) == {
        "app",
        "primary_region",
        "build",
        "env",
        "processes",
        "http_service",
        "vm",
    }


def test_fly_sends_traffic_to_the_console_and_checks_its_health() -> None:
    service = _fly_console()["http_service"]
    assert service["processes"] == ["console"]
    assert service["internal_port"] == CONSOLE_PORT
    # The session cookie is `Secure`, so the console is served over HTTPS only.
    assert service["force_https"] is True
    # The console keeps no state: a stopped Machine starts again for the next request.
    assert service["auto_start_machines"] is True
    assert [(check["method"], check["path"]) for check in service["checks"]] == [
        ("GET", console_urls.HEALTHZ)
    ]
    assert "services" not in _fly_console()


def test_the_api_app_on_fly_does_not_run_the_console() -> None:
    # `fly.toml` does not change for the console: it has no console process and no console value.
    assert "console" not in (ROOT / "fly.toml").read_text().lower()
