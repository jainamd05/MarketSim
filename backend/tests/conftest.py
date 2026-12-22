"""Shared pytest fixtures. No test performs a real SerpApi or LLM network call:
DEMO mode reads fixtures and LIVE-mode tests inject httpx.MockTransport."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Base, Database
from app.main import create_app
from app.schemas.profile import demo_profile


def fresh_database_url(tmp_path: Path) -> str:
    """A new SQLite file, or the emptied Postgres database in TEST_DATABASE_URL (it is wiped for every test)."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        return f"sqlite:///{(tmp_path / 'test.db').as_posix()}"
    db = Database(url)
    Base.metadata.drop_all(db.engine)
    db.dispose()
    return url


def make_settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(database_url=fresh_database_url(tmp_path), inline_analysis=True,
                demo_mode="true", serpapi_backoff_base_seconds=0.0, monte_carlo_iterations=1000,
                llm_provider="none", serpapi_api_key=None)
    base.update(overrides)
    return Settings(_env_file=None, **base)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def db(settings: Settings) -> Database:
    database = Database(settings.resolved_database_url)
    database.create_all()
    yield database
    database.dispose()


@pytest.fixture
def client(settings: Settings, db: Database) -> TestClient:
    app = create_app(settings, db=db)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def demo_profile_json() -> dict:
    return demo_profile().model_dump(mode="json")


def run_demo(client: TestClient, profile: dict | None = None, **body) -> str:
    profile = profile or demo_profile().model_dump(mode="json")
    pid = client.post("/api/profiles", json={"profile": profile, "status": "confirmed"}).json()["profile"]["id"]
    resp = client.post("/api/analyses", json={"profile_id": pid, **body})
    assert resp.status_code == 202, resp.text
    return resp.json()["analysis_id"]
