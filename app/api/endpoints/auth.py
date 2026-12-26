"""
app/api/endpoints/auth.py
-------------------------
Phone + OTP authentication endpoints for per-user privacy.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import (
    create_access_token,
    generate_otp,
    get_current_user,
    hash_password,
    normalize_phone,
    verify_otp_code,
    verify_password,
)
from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.session import get_db
from app.models.user import User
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


class RegisterBody(BaseModel):
    user_id: str = Field(min_length=3, max_length=40)
    password: str = Field(min_length=6, max_length=128)
    full_name: str | None = Field(default=None, max_length=120)


class LoginBody(BaseModel):
    user_id: str = Field(min_length=3, max_length=40)
    password: str = Field(min_length=6, max_length=128)


@router.post("/auth/register", status_code=status.HTTP_201_CREATED, summary="Create a new user account")
async def register_user(
    body: RegisterBody,
    db: AsyncSession = Depends(get_db),
) -> dict:
    norm_id = normalize_phone(body.user_id)
    existing = await db.execute(select(User).where(User.phone == norm_id))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Account already exists for this User ID / Mobile. Please sign in.",
        )

    user = User(
        phone=norm_id,
        full_name=body.full_name.strip() if body.full_name else None,
        password_hash=hash_password(body.password),
    )
    db.add(user)
    await db.flush()

    token = create_access_token(norm_id)
    return {
        "access_token": token,
        "token_type": "bearer",
        "phone": norm_id,
        "full_name": user.full_name,
    }


@router.post("/auth/login", summary="Sign in with User ID / Mobile and password")
async def login_user(
    body: LoginBody,
    db: AsyncSession = Depends(get_db),
) -> dict:
    norm_id = normalize_phone(body.user_id)
    res = await db.execute(select(User).where(User.phone == norm_id))
    user = res.scalar_one_or_none()
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid User ID / Mobile or password.",
        )

    token = create_access_token(norm_id)
    return {
        "access_token": token,
        "token_type": "bearer",
        "phone": norm_id,
        "full_name": user.full_name,
    }


@router.get("/auth/me", summary="Return current authenticated user's ID/phone")
async def me(current_user: str = Depends(get_current_user)) -> dict:
    return {"phone": current_user}
