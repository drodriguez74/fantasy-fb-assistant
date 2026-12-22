"""Server errors must reach the logs, and secrets must not."""
import logging

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.logging_config import RedactingFormatter, redact
from app.main import create_app


@pytest.fixture
def client():
    app = create_app()

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    @app.get("/handled")
    def handled():
        try:
            raise KeyError("missing-field")
        except KeyError as e:
            raise HTTPException(status_code=500, detail=f"Failed: {e}")

    @app.get("/not-found")
    def not_found():
        raise HTTPException(status_code=404, detail="nope")

    return TestClient(app)


def test_unhandled_error_is_logged_and_hidden_from_the_client(client, caplog):
    r = client.get("/boom?token=abcdef123456", headers={"Origin": "http://localhost:3001"})
    assert r.status_code == 500
    assert r.json() == {"detail": "Internal server error"}
    assert r.headers["x-request-id"]
    assert r.headers["access-control-allow-origin"] == "http://localhost:3001"
    assert "Unhandled error on GET /boom" in caplog.text
    assert "kaboom" in caplog.text
    assert "abcdef123456" not in caplog.text


def test_handled_500_is_logged_with_the_original_traceback(client, caplog):
    r = client.get("/handled")
    assert r.status_code == 500
    assert "500 on GET /handled" in caplog.text
    assert "KeyError" in caplog.text


def test_client_errors_are_not_logged(client, caplog):
    assert client.get("/not-found").status_code == 404
    assert "/not-found" not in caplog.text


@pytest.mark.parametrize("line, secret", [
    ("GET https://api.the-odds-api.com/v4/odds?apiKey=0123456789abcdef&regions=us", "0123456789abcdef"),
    ("reset link: https://site/reset-password?token=eyJhbGci.eyJzdWIi.sig", "eyJhbGci"),
    ("cookies {'espn_s2': 'AEBxxxxxxxxxxxx', 'swid': '{1234-5678-ABCD}'}", "AEBxxxxxxxxxxxx"),
    ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "eyJhbGciOiJIUzI1NiJ9"),
    ("could not connect to postgresql://postgres.abc:hunter2pass@host:5432/db", "hunter2pass"),
])
def test_secrets_are_redacted(line, secret):
    assert secret not in redact(line)


def test_tracebacks_are_redacted_too():
    try:
        raise ValueError("bad url https://x.test/?apiKey=0123456789abcdef")
    except ValueError:
        import sys
        record = logging.LogRecord("app", logging.ERROR, "f", 1, "failed", None, sys.exc_info())
    assert "0123456789abcdef" not in RedactingFormatter("%(message)s").format(record)


def test_third_party_info_logs_stay_off(client):
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    assert logging.getLogger("app.services.betting_service").isEnabledFor(logging.INFO)
