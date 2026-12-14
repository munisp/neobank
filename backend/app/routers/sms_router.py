"""
SMS Router for NeoBank

Handles SMS gateway callbacks and provides SMS banking endpoints.
Supports Africa's Talking, Twilio, Infobip, and Termii.
"""

from app.services.channel_backend import verified_callback, config
from fastapi import Depends, APIRouter, Form, Request, HTTPException
from fastapi.responses import PlainTextResponse
from typing import Optional
from datetime import datetime
import structlog
from xml.sax.saxutils import escape

from app.services.sms_banking_service import (
    sms_banking_service,
    SMSMessage,
    SMSProvider
)

logger = structlog.get_logger()

router = APIRouter(prefix="/sms", tags=["SMS Banking"])


@router.post("/callback/africas-talking", response_class=PlainTextResponse, dependencies=[Depends(verified_callback)])
async def africas_talking_callback(
    from_: str = Form(..., alias="from"),
    to: str = Form(...),
    text: str = Form(...),
    date: str = Form(...),
    id: str = Form(...),
    linkId: Optional[str] = Form(default=None),
):
    """
    Africa's Talking SMS callback endpoint
    
    Receives incoming SMS from Africa's Talking gateway.
    """
    logger.info("Verified callback")
    
    try:
        message = SMSMessage(
            message_id=id,
            sender=from_,
            recipient=to,
            content=text,
            provider=SMSProvider.AFRICAS_TALKING
        )
        
        response = await sms_banking_service.handle_incoming_sms(message)
        
        if not await sms_banking_service._send_sms(response.recipient, response.content):
            raise ValueError("Delivery unconfirmed")
        return ""
        
    except Exception:
        logger.error("SMS callback error")
        raise HTTPException(503, "Callback unconfirmed") from None


@router.post("/callback/twilio", dependencies=[Depends(verified_callback)])
async def twilio_callback(
    From: str = Form(...),
    To: str = Form(...),
    Body: str = Form(...),
    MessageSid: str = Form(...),
    AccountSid: Optional[str] = Form(default=None),
):
    """
    Twilio SMS callback endpoint
    
    Receives incoming SMS from Twilio gateway.
    Returns TwiML response.
    """
    logger.info("Verified callback")
    
    try:
        message = SMSMessage(
            message_id=MessageSid,
            sender=From,
            recipient=To,
            content=Body,
            provider=SMSProvider.TWILIO
        )
        
        response = await sms_banking_service.handle_incoming_sms(message)
        
        # Return TwiML response
        twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Message>{escape(response.content)}</Message>
</Response>"""
        
        return PlainTextResponse(content=twiml, media_type="application/xml")
        
    except Exception:
        logger.error("Twilio SMS callback error")
        raise HTTPException(503, "Callback unconfirmed") from None


@router.post("/callback/infobip", dependencies=[Depends(verified_callback)])
async def infobip_callback(request: Request):
    """
    Infobip SMS callback endpoint
    
    Receives incoming SMS from Infobip gateway.
    """
    try:
        data = await request.json()
        
        results = data.get("results", [])
        
        if len(results) != 1:
            raise ValueError("Relay must split callback batches")
        for result in results:
            message = SMSMessage(
                message_id=result.get("messageId", ""),
                sender=result.get("from", ""),
                recipient=result.get("to", ""),
                content=result.get("text", ""),
                provider=SMSProvider.INFOBIP
            )
            
            response = await sms_banking_service.handle_incoming_sms(message)
            if not await sms_banking_service._send_sms(response.recipient, response.content):
                raise ValueError("Delivery unconfirmed")
        
        return {"status": "ok"}
        
    except Exception:
        logger.error("Infobip SMS callback error")
        raise HTTPException(503, "Callback unconfirmed") from None


@router.post("/callback/termii", dependencies=[Depends(verified_callback)])
async def termii_callback(request: Request):
    """
    Termii SMS callback endpoint (popular in Nigeria)
    
    Receives incoming SMS from Termii gateway.
    """
    try:
        data = await request.json()
        
        message = SMSMessage(
            message_id=data.get("message_id", ""),
            sender=data.get("from", ""),
            recipient=data.get("to", ""),
            content=data.get("sms", ""),
            provider=SMSProvider.TERMII
        )
        
        response = await sms_banking_service.handle_incoming_sms(message)
        
        return {"status": "success", "response": response.content}
        
    except Exception:
        logger.error("Termii SMS callback error")
        raise HTTPException(503, "Callback unconfirmed") from None


@router.get("/health")
async def sms_health():
    """Health check for SMS service"""
    try:
        config()
    except ValueError:
        raise HTTPException(503, "Channel unavailable") from None
    return {
        "status": "configured",
        "service": "sms_banking",
        "providers": ["africas_talking", "twilio", "infobip", "termii"]
    }


@router.get("/commands")
async def get_sms_commands():
    """Get available SMS banking commands"""
    return {
        "commands": {
            "BAL <PIN>": "Check account balance",
            "SEND <PHONE> <AMOUNT> <PIN>": "Send money to another number",
            "AIR <PHONE> <AMOUNT> <PIN>": "Buy airtime for a number",
            "AIR <AMOUNT> <PIN>": "Buy airtime for yourself",
            "STMT <PIN>": "Get mini statement (last 3 transactions)",
            "PIN <OLD> <NEW> <CONFIRM>": "Change your PIN",
            "BLOCK": "Emergency block your account",
            "HELP": "Get list of commands"
        },
        "short_codes": {
            "NG": "32123",
            "KE": "22123",
            "ZA": "32123",
            "GH": "1234"
        },
        "examples": [
            "BAL 1234",
            "SEND 08012345678 5000 1234",
            "AIR 500 1234",
            "STMT 1234"
        ]
    }
