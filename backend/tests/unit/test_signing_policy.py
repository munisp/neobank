import pytest
from pydantic import ValidationError

from app.middleware.auth import JWT_SECRET, create_access_token
from config.settings import ProductionSettings, settings


def test_middleware_and_issuer_share_signing_key():
    assert JWT_SECRET == settings.JWT_SECRET_KEY


@pytest.mark.parametrize("claim", ["sub", "roles", "type", "exp", "iat", "nbf", "aud", "iss", "jti"])
def test_reserved_claims_are_not_customizable(claim):
    with pytest.raises(ValueError):
        create_access_token("user", "test@example.org", ["user"], {claim: "override"})


def test_production_cannot_start_with_generated_keys(monkeypatch):
    for name in ("SECRET_KEY", "JWT_SECRET", "JWT_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValidationError) as errors:
        ProductionSettings(_env_file=None)
    missing = {error["loc"][0] for error in errors.value.errors()}
    assert {"SECRET_KEY", "JWT_SECRET_KEY"} <= missing
