"""
app/api/endpoints/webhook.py
-----------------------------
Receives and validates incoming Twilio WhatsApp webhook POSTs.
Twilio sends form-encoded data, not JSON.
"""

import uuid

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from twilio.request_validator import RequestValidator

from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.session import get_db
from app.schemas.webhook import TwilioWebhookPayload
from app.services.fir_service import handle_incoming_message
from app.services.whatsapp import start_reply_capture, stop_reply_capture

router = APIRouter()
logger = get_logger(__name__)
settings = get_settings()


def _validate_twilio_signature(request: Request, params: dict[str, str]) -> bool:
    """
    Verify that the request genuinely came from Twilio.
    Skip validation in development for easier testing.
    """
    if settings.app_env == "development":
        return True

    validator = RequestValidator(settings.twilio_auth_token)
    signature = request.headers.get("X-Twilio-Signature", "")
    url = str(request.url)
    return validator.validate(url, params, signature)


@router.post(
    "/webhook/whatsapp",
    summary="Receive WhatsApp messages from Twilio",
    status_code=status.HTTP_200_OK,
)
async def whatsapp_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    # Twilio form fields
    MessageSid: str = Form(...),
    From: str = Form(...),
    To: str = Form(...),
    Body: str = Form(default=""),
    NumMedia: int = Form(default=0),
    MediaUrl0: str | None = Form(default=None),
    MediaContentType0: str | None = Form(default=None),
    Latitude: str | None = Form(default=None),
    Longitude: str | None = Form(default=None),
) -> dict:
    """
    Webhook endpoint for Twilio WhatsApp messages.

    Twilio POSTs form-encoded data here whenever a user
    sends a message to our WhatsApp number.
    """
    # Security: verify request origin
    form_params = {
        "MessageSid": MessageSid,
        "From": From,
        "To": To,
        "Body": Body,
        "NumMedia": str(NumMedia),
    }
    if MediaUrl0 is not None:
        form_params["MediaUrl0"] = MediaUrl0
    if MediaContentType0 is not None:
        form_params["MediaContentType0"] = MediaContentType0
    if Latitude is not None:
        form_params["Latitude"] = Latitude
    if Longitude is not None:
        form_params["Longitude"] = Longitude

    if not _validate_twilio_signature(request, form_params):
        logger.warning("Invalid Twilio signature from %s", request.client)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid Twilio signature",
        )

    payload = TwilioWebhookPayload(
        MessageSid=MessageSid,
        From=From,
        To=To,
        Body=Body,
        NumMedia=NumMedia,
        MediaUrl0=MediaUrl0,
        MediaContentType0=MediaContentType0,
        Latitude=Latitude,
        Longitude=Longitude,
    )

    logger.info(
        "Webhook received | from=%s | type=%s | sid=%s",
        payload.phone_number,
        "audio" if payload.has_audio else "text",
        MessageSid,
    )

    # Process asynchronously — respond immediately so Twilio doesn't retry
    await handle_incoming_message(payload, db)

    # Twilio expects an empty TwiML response (or 200 OK)
    return {"status": "received"}


class ChatBridgeRequest(BaseModel):
    phone: str
    body: str = ""
    latitude: float | None = None
    longitude: float | None = None


@router.post(
    "/webhook/chat",
    summary="Direct JSON webhook for WhatsApp QR-scan bridge (no Twilio)",
    status_code=status.HTTP_200_OK,
)
async def chat_bridge_webhook(
    req: ChatBridgeRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Accepts incoming messages from the local WhatsApp QR bridge (Baileys)
    and returns all bot reply messages in the JSON response.
    """
    clean_phone = req.phone.replace("whatsapp:", "").strip()
    payload = TwilioWebhookPayload(
        MessageSid=f"BRIDGE-{uuid.uuid4().hex[:12].upper()}",
        From=f"whatsapp:{clean_phone}",
        To="whatsapp:local-bridge",
        Body=req.body,
        NumMedia=0,
        Latitude=str(req.latitude) if req.latitude is not None else None,
        Longitude=str(req.longitude) if req.longitude is not None else None,
    )

    replies = start_reply_capture()
    try:
        await handle_incoming_message(payload, db)
    finally:
        stop_reply_capture()

    return {"status": "ok", "replies": replies}


@router.get(
    "/webhook/meta",
    summary="Meta WhatsApp Cloud API webhook verification",
)
async def meta_webhook_verify(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
) -> Response:
    """Respond to Meta's webhook verification challenge."""
    if hub_mode == "subscribe" and hub_verify_token == settings.meta_verify_token:
        logger.info("Meta webhook verified successfully")
        return Response(content=hub_challenge, media_type="text/plain")
    logger.warning("Meta webhook verification failed (token mismatch)")
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid verify token")


@router.post(
    "/webhook/meta",
    summary="Receive WhatsApp messages from Meta Cloud API",
    status_code=status.HTTP_200_OK,
)
async def meta_webhook_receive(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Parse Meta WhatsApp Cloud API webhook events and route to FIR bot."""
    data = await request.json()

    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            messages = value.get("messages", [])
            phone_id = (value.get("metadata") or {}).get("phone_number_id", "meta")

            for msg in messages:
                sender = msg.get("from", "")
                msg_id = msg.get("id", f"META-{uuid.uuid4().hex[:12]}")
                msg_type = msg.get("type", "")

                body_text = ""
                lat = None
                lng = None

                if msg_type == "text":
                    body_text = (msg.get("text") or {}).get("body", "")
                elif msg_type == "location":
                    loc = msg.get("location") or {}
                    lat = str(loc["latitude"]) if "latitude" in loc else None
                    lng = str(loc["longitude"]) if "longitude" in loc else None
                elif msg_type == "interactive":
                    inter = msg.get("interactive") or {}
                    btn = inter.get("button_reply") or {}
                    lst = inter.get("list_reply") or {}
                    body_text = btn.get("id") or btn.get("title") or lst.get("id") or lst.get("title") or ""
                else:
                    continue

                payload = TwilioWebhookPayload(
                    MessageSid=msg_id,
                    From=f"whatsapp:+{sender.lstrip('+')}",
                    To=f"whatsapp:{phone_id}",
                    Body=body_text,
                    NumMedia=0,
                    Latitude=lat,
                    Longitude=lng,
                )
                logger.info("Meta webhook received | from=%s | type=%s", payload.phone_number, msg_type)
                try:
                    await handle_incoming_message(payload, db)
                except Exception as e:
                    logger.error("Failed to process Meta message from %s: %s", payload.phone_number, e)

    return {"status": "received"}
