"""Exercise PostgreSQL URL parsing without opening any database connection."""

import runpy
import secrets
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured

pytestmark = pytest.mark.unit

SETTINGS = Path(__file__).resolve().parents[2] / "config" / "settings.py"


def parse_options(monkeypatch: pytest.MonkeyPatch, query: str) -> dict:
    """Use a reserved hostname and a fresh key, independent of the process database."""
    monkeypatch.setenv("APP_ENV", "demo")
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    monkeypatch.setenv("DATABASE_URL", f"postgresql://db.invalid/test?{query}")
    return runpy.run_path(str(SETTINGS))["DATABASES"]["default"]["OPTIONS"]


def test_database_keeps_tls_options(monkeypatch: pytest.MonkeyPatch) -> None:
    options = parse_options(
        monkeypatch,
        "sslmode=verify-full&sslrootcert=certs%2Ftest-ca.pem&channel_binding=require",
    )
    assert options["sslmode"] == "verify-full"
    assert options["sslrootcert"] == "certs/test-ca.pem"
    assert options["channel_binding"] == "require"


@pytest.mark.parametrize(
    "query",
    ["sslmode=require&sslmode=disable", "host=other.invalid", "sslmode=invalid", "sslmode"],
)
def test_invalid_or_ambiguous_options_are_rejected(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    with pytest.raises(ImproperlyConfigured):
        parse_options(monkeypatch, query)
