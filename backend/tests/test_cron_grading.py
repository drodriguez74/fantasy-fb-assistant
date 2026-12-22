"""The scheduled board build grades every tracker."""
import pytest
from fastapi.testclient import TestClient

from app.api.v1.endpoints import betting
from app.core.config import settings
from app.main import app

URL = "/api/v1/betting/cron-build"


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def trackers(monkeypatch):
    """Stub the builds and graders; records which graders ran."""
    ran = []

    async def build(force=False):
        return {"available": True}

    async def week():
        return 2026, 16

    def grader(name, count):
        async def grade(*args):
            ran.append((name, *args))
            return count
        return grade

    monkeypatch.setattr(settings, "DIGEST_CRON_SECRET", "s3cret")
    monkeypatch.setattr(betting.betting_service, "build_board", build)
    monkeypatch.setattr(betting.betting_service, "build_cfb_board", build)
    monkeypatch.setattr(betting, "_nfl_week", week)
    monkeypatch.setattr(betting, "grade_pending", grader("board", 5))
    monkeypatch.setattr(betting.tracked_entries, "grade_pending", grader("tickets", 2))
    monkeypatch.setattr(betting.analyst_picks, "grade_pending", grader("shows", 3))
    monkeypatch.setattr(betting.user_entries, "pending_user_ids", lambda: [1, 2])
    monkeypatch.setattr(betting.user_entries, "grade_pending", grader("entries", 1))
    return ran


def test_cron_build_grades_every_tracker(client, trackers):
    body = client.post(URL, headers={"X-Cron-Secret": "s3cret"}).json()
    assert body["graded"] == {"board": 5, "tickets": 2, "shows": 3, "entries": 2}
    assert body["grading_errors"] == []
    assert trackers == [("board",), ("tickets", 2026, 16), ("shows", 2026, 16),
                        ("entries", 1, 2026, 16), ("entries", 2, 2026, 16)]


def test_one_failing_grader_is_reported_and_the_rest_still_run(client, trackers, monkeypatch):
    async def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(betting, "grade_pending", broken)
    body = client.post(URL, headers={"X-Cron-Secret": "s3cret"}).json()
    assert body["grading_errors"] == ["board"]
    assert body["graded"] == {"tickets": 2, "shows": 3, "entries": 2}


def test_no_grading_without_the_secret(client, trackers):
    assert client.post(URL).status_code == 401
    assert trackers == []
