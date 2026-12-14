from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace
import pytest
from app.services.production_kyc_service import (
    AMLScreeningService, PEPScreeningService, SanctionsScreeningService,
    ProductionKYCService, ComplianceCheckError,
)

@pytest.mark.asyncio
@pytest.mark.parametrize("provider,env,body", [
    (AMLScreeningService,"COMPLYADVANTAGE_API_KEY",{}),
    (AMLScreeningService,"COMPLYADVANTAGE_API_KEY",{"data":{"hits":[{}]}}),
    (PEPScreeningService,"PEP_SCREENING_API_KEY",{"is_pep":"false"}),
    (SanctionsScreeningService,"SANCTIONS_SCREENING_API_KEY",{}),
])
async def test_missing_or_malformed_evidence_cannot_clear_a_check(monkeypatch, provider, env, body):
    monkeypatch.setenv(env, "fixture")
    service = provider()
    with patch("httpx.AsyncClient") as http:
        response = Mock(status_code=200)
        response.json.return_value = body
        http.return_value.__aenter__.return_value.post = AsyncMock(return_value=response)
        with pytest.raises(ComplianceCheckError):
            await service.screen_customer("Test Subject", "1999-01-01", "ST")

def test_unresolved_screening_needs_review():
    screening = dict(aml=SimpleNamespace(status="pass", risk_level="low", match_count=0),
                     pep=SimpleNamespace(status="pass", is_pep=False),
                     sanctions=SimpleNamespace(status="pass", is_sanctioned=False))
    service = ProductionKYCService.__new__(ProductionKYCService)
    assert not service._requires_manual_review(screening)
    for item in screening.values():
        item.status = "unknown"
        assert service._requires_manual_review(screening)
        item.status = "pass"
