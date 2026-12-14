"""
Reconciliation Router
API endpoints for reconciliation operations
"""

from typing import Optional, List
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
import structlog

from fastapi import Query
from sqlalchemy import text
from database.connection import get_db
from app.middleware.auth import get_current_user
from app.services.posted_balances import compare


def operator(user: dict = Depends(get_current_user)):
    roles = user.get("roles")
    if not isinstance(roles, list) or not any(
        role in ("admin", "super_admin") for role in roles
    ):
        raise HTTPException(403, "Admin access required")
    identity = user.get("user_id") or user.get("sub")
    if not identity:
        raise HTTPException(403, "Operator identity required")
    return identity


logger = structlog.get_logger()

router = APIRouter(prefix="/reconciliation", tags=["reconciliation"])


# ============================================================================
# REQUEST/RESPONSE MODELS
# ============================================================================


class ReconciliationRequest(BaseModel):
    """Reconciliation request model"""

    account_ids: Optional[List[UUID]] = Field(None, min_length=1, max_length=1000)
    auto_resolve: bool = False


class ReconciliationResponse(BaseModel):
    """Reconciliation response model"""

    reconciliation_id: str
    started_at: str
    completed_at: Optional[str] = None
    duration_seconds: Optional[float] = None
    accounts_checked: int
    discrepancies_found: int
    discrepancies_resolved: int
    discrepancies_remaining: int
    status: str

    class Config:
        json_schema_extra = {
            "example": {
                "reconciliation_id": "550e8400-e29b-41d4-a716-446655440000",
                "started_at": "2025-10-31T12:00:00Z",
                "completed_at": "2025-10-31T12:05:30Z",
                "duration_seconds": 330.5,
                "accounts_checked": 1000,
                "discrepancies_found": 5,
                "discrepancies_resolved": 4,
                "discrepancies_remaining": 1,
                "status": "completed",
            }
        }


class DiscrepancyResponse(BaseModel):
    """Discrepancy response model"""

    discrepancy_id: str
    reconciliation_id: str
    discrepancy_type: str
    severity: str
    account_id: str
    description: str
    details: dict
    detected_at: str
    resolved: bool
    resolution_action: Optional[str] = None

    class Config:
        json_schema_extra = {
            "example": {
                "discrepancy_id": "660e8400-e29b-41d4-a716-446655440001",
                "reconciliation_id": "550e8400-e29b-41d4-a716-446655440000",
                "discrepancy_type": "balance_mismatch",
                "severity": "medium",
                "account_id": "acc_123",
                "description": "Balance mismatch: PostgreSQL=1000.00, TigerBeetle=1005.50",
                "details": {
                    "pg_balance": "1000.00",
                    "tb_balance": "1005.50",
                    "difference": "5.50",
                },
                "detected_at": "2025-10-31T12:02:15Z",
                "resolved": True,
                "resolution_action": "Updated PostgreSQL balance to match TigerBeetle: 1005.50",
            }
        }


# ============================================================================
# ENDPOINTS
# ============================================================================

RUNS = """
SELECT r.id::text AS reconciliation_id, r.started_at, r.completed_at,
  EXTRACT(EPOCH FROM (r.completed_at-r.started_at))::float AS duration_seconds,
  r.accounts_checked, r.discrepancies_found, lower(r.status) AS status,
  (SELECT count(*) FROM discrepancies d WHERE d.reconciliation_run_id=r.id
    AND d.status IN ('RESOLVED','AUTO_FIXED')) AS discrepancies_resolved
FROM reconciliation_runs r
"""


def response(row):
    data = dict(row._mapping)
    for key in ("started_at", "completed_at"):
        if data[key]:
            data[key] = data[key].isoformat()
    data["discrepancies_remaining"] = (
        data["discrepancies_found"] - data["discrepancies_resolved"]
    )
    return ReconciliationResponse(**data)


async def by_id(db, identifier):
    row = (
        await db.execute(text(RUNS + " WHERE r.id=:run"), {"run": identifier})
    ).first()
    if row is None:
        raise HTTPException(404, "Unknown reconciliation")
    return response(row)


@router.post("/run", response_model=ReconciliationResponse)
async def run_reconciliation(
    request: ReconciliationRequest, actor=Depends(operator), db=Depends(get_db)
):
    """Compare posted customer balances with TigerBeetle. Never auto-post adjustments."""
    if request.auto_resolve:
        raise HTTPException(422, "Financial discrepancies require manual review")
    try:
        identifier = await compare(db, request.account_ids, actor)
        outcome = await by_id(db, identifier)
        await db.commit()
        return outcome
    except ValueError:
        await db.rollback()
        raise HTTPException(422, "Invalid account selection")
    except Exception as exc:
        await db.rollback()
        logger.warning("Reconciliation unavailable", reason=type(exc).__name__)
        raise HTTPException(503, "No complete ledger snapshot available")


@router.get("/statistics")
async def statistics(actor=Depends(operator), db=Depends(get_db)):
    result = (
        (
            await db.execute(
                text("""
      SELECT count(*) AS total_runs,
        count(*) FILTER (WHERE status='COMPLETED') AS completed_runs,
        count(*) FILTER (WHERE status='FAILED') AS failed_runs,
        coalesce(sum(accounts_checked),0) AS total_accounts_checked,
        coalesce(sum(discrepancies_found),0) AS total_discrepancies_found,
        coalesce(avg(extract(epoch from completed_at-started_at)),0) AS avg_duration_seconds,
        (SELECT count(*) FROM discrepancies WHERE status IN ('RESOLVED','AUTO_FIXED')) AS total_discrepancies_resolved,
        (SELECT count(*) FROM discrepancies WHERE status IN ('PENDING','MANUAL_REVIEW')) AS unresolved_discrepancies
      FROM reconciliation_runs
    """)
            )
        )
        .mappings()
        .one()
    )
    return {
        **result,
        "unresolved_by_severity": {"high": result["unresolved_discrepancies"]},
    }


@router.get("/")
async def list_reconciliations(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    actor=Depends(operator),
    db=Depends(get_db),
):
    rows = await db.execute(
        text(RUNS + " ORDER BY r.started_at DESC,r.id LIMIT :n OFFSET :skip"),
        {"n": limit, "skip": offset},
    )
    items = [response(r) for r in rows]
    return {
        "reconciliations": items,
        "count": len(items),
        "limit": limit,
        "offset": offset,
    }


@router.get("/{reconciliation_id}", response_model=ReconciliationResponse)
async def get_reconciliation_status(
    reconciliation_id: UUID, actor=Depends(operator), db=Depends(get_db)
):
    return await by_id(db, reconciliation_id)


@router.get(
    "/{reconciliation_id}/discrepancies", response_model=List[DiscrepancyResponse]
)
async def get_discrepancies(
    reconciliation_id: UUID,
    resolved: Optional[bool] = None,
    severity: Optional[str] = None,
    actor=Depends(operator),
    db=Depends(get_db),
):
    await by_id(db, reconciliation_id)
    if severity is not None and severity != "high":
        return []
    rows = await db.execute(
        text("""
      SELECT * FROM discrepancies WHERE reconciliation_run_id=:run ORDER BY detected_at DESC
    """),
        {"run": reconciliation_id},
    )
    output = []
    for d in rows:
        done = d.status in ("RESOLVED", "AUTO_FIXED", "IGNORED")
        if resolved is None or resolved == done:
            output.append(
                DiscrepancyResponse(
                    discrepancy_id=str(d.id),
                    reconciliation_id=str(reconciliation_id),
                    discrepancy_type="posted_balance",
                    severity="high",
                    account_id=d.account_id,
                    description="Posted balances differ",
                    detected_at=d.detected_at.isoformat(),
                    resolved=done,
                    resolution_action=d.resolution_method,
                    details={
                        "database": str(d.pg_balance),
                        "ledger": str(d.tb_balance),
                        "difference": str(d.difference),
                    },
                )
            )
    return output
