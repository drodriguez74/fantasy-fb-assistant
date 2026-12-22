"""init_db seeds a superuser, so it must never run against a hosted database."""
import pytest

from app.db.init_db import require_local_database


@pytest.mark.parametrize("url", [
    "sqlite:///./dev.db",
    "postgresql://fantasy_user:pw@localhost:5432/fantasy_football_db",
    "postgresql://fantasy_user:pw@127.0.0.1/fantasy_football_db",
    "postgresql://fantasy_user:pw@db:5432/fantasy_football_db",
    "postgresql:///fantasy_football_db",
])
def test_local_databases_are_allowed(url):
    require_local_database(url)


@pytest.mark.parametrize("url", [
    "postgresql://postgres.abc:pw@aws-0-us-east-1.pooler.supabase.com:5432/postgres",
    "postgresql://u:pw@db.example.com/app",
    "postgresql://u:pw@localhost/app?host=db.example.com",
])
def test_remote_databases_are_refused(url):
    with pytest.raises(RuntimeError):
        require_local_database(url)
