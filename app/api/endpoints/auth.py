"""
app/api/endpoints/auth.py
-------------------------
Phone + OTP authentication endpoints for per-user privacy.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.core.auth import (
    create_access_token,
    generate_otp,
    get_current_user,
    normalize_phone,
    verify_otp_code,
)
from app.core.config import get_settings
from app.core.logging import get_logger
from app.services import whatsapp

router = APIRouter()
logger = get_logger(__name__)
settings = get_settings()


class RequestOTPBody(BaseModel):
    phone: str = Field(min_length=10, max_length=20)


class VerifyOTPBody(BaseModel):
    phone: str = Field(min_length=10, max_length=20)
    otp: str = Field(min_length=6, max_length=6)


@router.post("/auth/request-otp", summary="Send a 6-digit login OTP to a phone number")
async def request_otp(body: RequestOTPBody) -> dict:
    phone = normalize_phone(body.phone)
    otp = generate_otp(phone)

    delivered_via = "demo"
    try:
        if (
            settings.meta_access_token
            and settings.meta_access_token != "placeholder"
            and settings.meta_phone_number_id
            and settings.meta_phone_number_id != "placeholder"
        ):
            await whatsapp.send_message(
                phone,
                f"🔐 Your Citizen FIR Portal login OTP is *{otp}*. Valid for 5 minutes. Do not share it with anyone.",
            )
            delivered_via = "whatsapp"
    except Exception as e:
        logger.warning("WhatsApp OTP delivery skipped/failed for %s: %s", phone, e)

    resp: dict = {
        "status": "otp_sent",
        "phone": phone,
        "delivered_via": delivered_via,
    }
    if not settings.is_production:
        resp["demo_otp"] = otp
    return resp


@router.post("/auth/verify-otp", summary="Verify OTP and issue a session token")
async def verify_otp(body: VerifyOTPBody) -> dict:
    phone = normalize_phone(body.phone)
    if not verify_otp_code(phone, body.otp):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired OTP.",
        )

    token = create_access_token(phone)
    return {
        "access_token": token,
        "token_type": "bearer",
        "phone": phone,
    }


@router.get("/auth/me", summary="Return current authenticated user's phone")
async def me(current_user: str = Depends(get_current_user)) -> dict:
    return {"phone": current_user}
