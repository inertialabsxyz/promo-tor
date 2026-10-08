"""The console in the package and in the Makefile (architecture §18, §20.6)."""

import tomllib
from pathlib import Path

import promotor
from promotor.console import app, pages

ROOT = Path(__file__).parent.parent.parent
CONSOLE = Path(promotor.__file__).parent / "console"


def _pyproject() -> dict[str, object]:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_the_static_files_and_the_templates_are_package_data() -> None:
    # The image installs the package with `pip install .`, which copies only package data.
    patterns = _pyproject()["tool"]["setuptools"]["package-data"]["promotor"]  # type: ignore[index]  # a TOML table
    assert "console/static/*" in patterns and "**/*.html" in patterns
    # The font file and its licence are in a directory of their own.
    assert "console/static/fonts/*" in patterns
    assert {path.name for path in app.STATIC.iterdir()} == {
        "styles.css",
        "progress.js",
        "tokens.css",
        "fonts",
    }
    assert {path.name for path in pages.TEMPLATES.glob("*.html")} == {
        "base.html",
        "_parts.html",
        "login.html",
        "error.html",
    }
    # The frame is directly in `templates/`; a page module adds a sub-directory of its own.
    assert app.STATIC.parent == CONSOLE and pages.TEMPLATES.parent == CONSOLE


def test_fastapi_can_read_the_forms() -> None:
    dependencies = _pyproject()["project"]["dependencies"]  # type: ignore[index]  # a TOML table
    assert any(dependency.startswith("python-multipart") for dependency in dependencies)


def test_make_test_runs_the_console_tests_and_make_console_runs_the_console() -> None:
    makefile = (ROOT / "Makefile").read_text()
    assert "\tpytest tests/unit tests/integration tests/invariants tests/console\n" in makefile
    command = f"uvicorn {app.create_app.__module__}:{app.create_app.__name__} --factory"
    assert f"console:\n\t{command} " in makefile
    assert "console" in makefile.split(".PHONY:")[1].split("\n\n")[0]


def test_the_frame_has_the_blocks_of_a_page_and_the_style_sheet_has_the_general_parts() -> None:
    base = (pages.TEMPLATES / "base.html").read_text()
    # The blocks of the page header (where the page is, the title, the status, the actions)
    # and of the content.
    for block in (
        "{% block title %}",
        "{% block crumbs %}",
        "{% block heading %}",
        "{% block meta %}",
        "{% block page_actions %}",
        "{% block content %}",
    ):
        assert block in base
    # There is no block for the styles of one page: a template has no `style` element and no
    # `style` attribute, and no script of its own. All styles are in the style sheet.
    assert "{% block styles %}" not in base
    for template in pages.TEMPLATES.rglob("*.html"):
        source = template.read_text()
        assert "<style" not in source and " style=" not in source, template.name
        assert "<script" not in source or template.name == "base.html", template.name
    sheet = (app.STATIC / "styles.css").read_text()
    # The general parts that a page needs (table, form, button, status label, message).
    for selector in ("table {", "form .field {", "button,", ".status {", ".notice {", ".alert {"):
        assert selector in sheet, selector
