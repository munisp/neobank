"""Exercise screening rollback, review persistence and repeated submission."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import text
from app.schemas.kyc import KYCInitiateRequest
from app.schemas.kyc_compliance import AMLScreeningResult, PEPScreeningResult, SanctionsScreeningResult
from app.services.production_kyc_service import ProductionKYCService, KYCAlreadyCompletedError, KYCProcessingError
from database.models import User

@pytest.mark.asyncio
async def test_kyc_storage(test_db):
    now = datetime.now(timezone.utc)
    user = User(email="fixture@example.invalid",password_hash="disabled",first_name="Teste",last_name="Silva",
                date_of_birth=datetime(1991,1,1,tzinfo=timezone.utc),country="ST")
    test_db.add(user)
    await test_db.commit()
    uid = str(user.id)
    service = ProductionKYCService.__new__(ProductionKYCService)
    service.db = test_db
    service._perform_compliance_checks = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(KYCProcessingError):
        await service.initiate_kyc(uid,KYCInitiateRequest())
    assert (await test_db.scalar(text("SELECT count(*) FROM kyc_records"))) == 0
    service._perform_compliance_checks = AsyncMock(return_value={
        "aml": AMLScreeningResult(status="review_required",risk_level="medium",match_count=1,screened_at=now,provider="test"),
        "pep": PEPScreeningResult(status="pass",is_pep=False,pep_level="none",screened_at=now,provider="test"),
        "sanctions": SanctionsScreeningResult(status="pass",is_sanctioned=False,screened_at=now,provider="test"),
    })
    result = await service.initiate_kyc(uid,KYCInitiateRequest())
    assert result.manual_review_required
    test_db.expire_all()
    status = await service.get_kyc_status(result.kyc_id)
    assert status.status == "pending_review"
    assert status.compliance_data["aml_screening"]["match_count"] == 1
    assert (await test_db.scalar(text("SELECT kyc_status FROM users"))) == "pending_review"
    with pytest.raises(KYCAlreadyCompletedError):
        await service.initiate_kyc(uid,KYCInitiateRequest())
    assert (await test_db.scalar(text("SELECT count(*) FROM kyc_records"))) == 1
