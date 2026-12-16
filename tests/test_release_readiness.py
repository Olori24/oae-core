"""Guard rails so release metadata cannot silently drift apart again."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_version_consistent_across_release_files() -> None:
    version = _pyproject()["project"]["version"]

    from oae.api.app import app

    assert app.version == version
    assert f"## [{version}]" in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"v{version}" in (ROOT / "docs" / "VERSION.md").read_text(encoding="utf-8")
    assert f"version: {version}" in (ROOT / "CITATION.cff").read_text(encoding="utf-8")
    assert f"v{version}" in (ROOT / "README.md").read_text(encoding="utf-8")


def test_project_metadata_complete() -> None:
    project = _pyproject()["project"]
    assert project["license"] == "Apache-2.0"
    assert project["authors"]
    assert project["keywords"]
    assert project["classifiers"]
    assert project["urls"]["Repository"].endswith("Olori24/oae-core")
    assert (ROOT / "LICENSE").is_file()


def test_console_entry_points_are_callable() -> None:
    scripts = _pyproject()["project"]["scripts"]
    assert scripts["oae-api"] == "oae.api.app:main"

    from oae.api.app import main

    assert callable(main)


def test_single_lint_and_type_config_source() -> None:
    # ruff.toml / mypy.ini shadow pyproject.toml in their respective tools;
    # keeping both let the copies drift.
    assert not (ROOT / "ruff.toml").exists()
    assert not (ROOT / "mypy.ini").exists()
    config = _pyproject()["tool"]
    assert "I" in config["ruff"]["lint"]["select"]
    assert config["mypy"]["python_version"] == "3.11"


def test_dockerfile_is_production_shaped() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "HEALTHCHECK" in dockerfile
    assert "/health" in dockerfile
    assert "${PORT:-8000}" in dockerfile
    assert "uvicorn oae.api.app:app" in dockerfile
    assert "pip install --no-deps -e" not in dockerfile  # no editable install
    assert (ROOT / ".dockerignore").is_file()


def test_ai_discoverability_files_present_and_current() -> None:
    assert (ROOT / "llms.txt").is_file()
    assert (ROOT / "CITATION.cff").is_file()

    from oae.api.app import app

    committed = json.loads((ROOT / "docs" / "openapi.json").read_text(encoding="utf-8"))
    assert committed == app.openapi()


def test_no_todo_clutter_in_repo_root() -> None:
    assert not list(ROOT.glob("*-todo.md"))
    assert list((ROOT / "docs" / "todos").glob("*-todo.md"))


@pytest.mark.xfail(reason="Prepared ci.yml matrix/packaging job cannot be pushed until the GitHub App is granted workflows permission", strict=False)
def test_ci_covers_declared_python_versions() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    requires_python = _pyproject()["project"]["requires-python"]
    assert requires_python == ">=3.11"
    for version in ("3.11", "3.12", "3.13"):
        assert f'"{version}"' in ci
    assert "docker build" in ci
    assert "python -m build" in ci


@pytest.mark.xfail(reason="Prepared security.yml dependency-review job cannot be pushed until the GitHub App is granted workflows permission", strict=False)
def test_security_policy_matches_workflow() -> None:
    security = (ROOT / ".github" / "workflows" / "security.yml").read_text(encoding="utf-8")
    policy = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    if "dependency-change review" in policy:
        assert "dependency-review-action" in security
        assert re.search(r"fail-on-severity:\s*high", security)
