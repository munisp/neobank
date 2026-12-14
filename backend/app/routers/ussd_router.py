"""
USSD Router for NeoBank

Handles USSD gateway callbacks from Africa's Talking, Infobip, and other providers.
Provides endpoints for USSD session management.
"""

from app.services.channel_backend import verified_callback, config
from fastapi import Depends, APIRouter, Form, Request, HTTPException
from fastapi.responses import PlainTextResponse
from typing import Optional
import structlog

from app.services.ussd_service import ussd_service, USSDResponse

logger = structlog.get_logger()

router = APIRouter(prefix="/ussd", tags=["USSD Banking"])


@router.post("/callback", response_class=PlainTextResponse, dependencies=[Depends(verified_callback)])
async def ussd_callback(
    sessionId: str = Form(...),
    phoneNumber: str = Form(...),
    text: str = Form(default=""),
    serviceCode: str = Form(default=""),
    networkCode: Optional[str] = Form(default=None),
):
    """
    Africa's Talking USSD callback endpoint
    
    This endpoint receives USSD requests from Africa's Talking gateway
    and returns menu responses.
    
    Args:
        sessionId: Unique session identifier
        phoneNumber: User's phone number (MSISDN)
        text: User input (accumulated, separated by *)
        serviceCode: USSD short code dialed
        networkCode: Mobile network code (optional)
    
    Returns:
        USSD response in Africa's Talking format (CON/END prefix)
    """
    logger.info("Verified callback")
    
    try:
        response = await ussd_service.handle_request(
            session_id=sessionId,
            phone_number=phoneNumber,
            text=text,
            service_code=serviceCode
        )
        
        return response.to_africas_talking()
        
    except Exception:
        logger.error("USSD callback error")
        return "END An error occurred. Please try again."


@router.post("/infobip/callback", response_class=PlainTextResponse, dependencies=[Depends(verified_callback)])
async def infobip_ussd_callback(request: Request):
    """
    Infobip USSD callback endpoint
    
    Handles USSD requests from Infobip gateway.
    """
    try:
        data = await request.json()
        
        session_id = data.get("sessionId", "")
        phone_number = data.get("msisdn", "")
        text = data.get("text", "")
        service_code = data.get("shortCode", "")
        
        response = await ussd_service.handle_request(
            session_id=session_id,
            phone_number=phone_number,
            text=text,
            service_code=service_code
        )
        
        return response.message
        
    except Exception:
        logger.error("Infobip USSD callback error")
        return "An error occurred. Please try again."


@router.get("/health")
async def ussd_health():
    """Health check for USSD service"""
    try:
        config()
    except ValueError:
        raise HTTPException(503, "Channel unavailable") from None
    return {
        "status": "configured",
        "service": "ussd",
        "active_sessions": len(ussd_service.sessions)
    }


@router.get("/short-codes")
async def get_short_codes():
    """Get USSD short codes by country"""
    return {
        "short_codes": ussd_service.SHORT_CODES,
        "instructions": {
            "NG": "Dial *347*123# to access NeoBank USSD",
            "KE": "Dial *483*123# to access NeoBank USSD",
            "ZA": "Dial *120*123# to access NeoBank USSD",
            "GH": "Dial *713*123# to access NeoBank USSD",
        }
    }
