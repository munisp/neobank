"""Request and response contracts for the canonical KYCRecord table."""
from datetime import datetime
from typing import Any
from pydantic import BaseModel, ConfigDict, Field


class KYCInitiateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verification_level: str = Field(default="basic", pattern=r"^(basic|enhanced)$")


class KYCResponse(BaseModel):
    kyc_id: str
    status: str
    verification_level: str
    manual_review_required: bool
    next_steps: list[str]


class KYCStatusResponse(BaseModel):
    kyc_id: str
    status: str
    verification_level: str
    submitted_at: datetime | None
    expires_at: datetime | None
    compliance_data: dict[str, Any] | None
    verification_data: dict[str, Any] | None
