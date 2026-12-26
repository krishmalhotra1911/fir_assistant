"""
tests/test_features.py
----------------------
Tests for Web UI, RateLimitMiddleware, PDF export, and FIR API endpoints.
"""

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.auth import create_access_token
from app.core.rate_limiter import RateLimitMiddleware
from app.db.session import get_db
from app.main import app
from app.models.complaint import Complaint, ComplaintStatus, MessageType
from app.models.fir import FIR
from app.schemas.fir import ExtractedFIRData, LegalSection
from app.services.pdf_generator import generate_fir_pdf


def _make_sample_fir() -> FIR:
    now = datetime.now(timezone.utc)
    return FIR(
        id=uuid.uuid4(),
        complaint_id=uuid.uuid4(),
        complainant_name="Rajesh Kumar",
        complainant_phone="+919876543210",
        complainant_address="123 MG Road, New Delhi",
        incident_type="Theft",
        incident_date="15 July 2024",
        incident_time="10:30 PM",
        incident_location="Connaught Place, New Delhi",
        incident_description="Mobile phone snatched by two men on a motorcycle.",
        suspect_description="Two men on black Honda bike",
        suspect_name=None,
        suspect_vehicle="Black Honda Motorcycle",
        evidence_description="Street CCTV footage",
        witnesses=["Shopkeeper nearby"],
        ipc_sections=[
            {
                "section_number": "379",
                "act": "IPC",
                "description": "Theft",
                "relevance": "Mobile phone stolen",
            }
        ],
        bns_sections=[
            {
                "section_number": "303",
                "act": "BNS",
                "description": "Theft",
                "relevance": "BNS 2023 equivalent",
            }
        ],
        recommended_sections_reasoning="Theft of mobile phone",
        nearest_police_station="Connaught Place Police Station",
        police_station_address="Barakhamba Road, New Delhi",
        police_station_phone="011-23341234",
        confidence_score=0.9,
        missing_fields=[],
        language_of_complaint="hinglish",
        created_at=now,
        updated_at=now,
    )


def test_web_ui_served():
    with TestClient(app) as client:
        res = client.get("/")
    assert res.status_code == 200
    assert "FIR Assistant India" in res.text


def test_pdf_generation_valid_bytes():
    fir = _make_sample_fir()
    pdf_bytes = generate_fir_pdf(fir)
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 1000


def test_pdf_generation_handles_unicode_safely():
    fir = _make_sample_fir()
    fir.incident_description = "मेरा फोन चोरी हो गया था"
    pdf_bytes = generate_fir_pdf(fir)
    assert pdf_bytes.startswith(b"%PDF-")


def test_rate_limiter_enforces_limit_and_exempts_health():
    test_app = FastAPI()
    test_app.add_middleware(RateLimitMiddleware, max_requests=2, window_seconds=60)

    @test_app.get("/health")
    def health():
        return {"status": "ok"}

    @test_app.get("/ping")
    def ping():
        return {"ok": True}

    with TestClient(test_app) as client:
        assert client.get("/ping").status_code == 200
        assert client.get("/ping").status_code == 200
        blocked = client.get("/ping")
        assert blocked.status_code == 429
        assert "Retry-After" in blocked.headers
        # Health endpoint must remain exempt
        assert client.get("/health").status_code == 200


def test_download_fir_pdf_endpoint():
    fir = _make_sample_fir()
    complaint = Complaint(
        id=fir.complaint_id,
        whatsapp_number="+919876543210",
        message_sid="API-TEST",
        message_type=MessageType.TEXT,
        status=ComplaintStatus.DRAFT_READY,
    )
    mock_result = MagicMock()
    mock_result.first.return_value = (fir, complaint)

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=mock_result)

    async def override_get_db():
        yield mock_db

    token = create_access_token("+919876543210")
    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            res = client.get(
                f"/api/v1/fir/{fir.id}/pdf",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert res.status_code == 200
        assert res.headers["content-type"] == "application/pdf"
        assert res.content.startswith(b"%PDF-")
    finally:
        app.dependency_overrides.clear()


def test_generate_fir_endpoint():
    extracted = ExtractedFIRData(
        complainant_name="Priya Sharma",
        incident_type="Theft",
        incident_description="Laptop stolen from car",
        ipc_sections=[
            LegalSection(
                section_number="379",
                act="IPC",
                description="Theft",
                relevance="Property stolen",
            )
        ],
        bns_sections=[
            LegalSection(
                section_number="303",
                act="BNS",
                description="Theft",
                relevance="BNS equivalent",
            )
        ],
        confidence_score=0.88,
        language_detected="en",
    )

    mock_db = AsyncMock()
    mock_db.add = MagicMock()

    async def fake_flush():
        # Populate IDs and timestamps on added ORM objects
        for call in mock_db.add.call_args_list:
            obj = call.args[0]
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            if hasattr(obj, "created_at") and obj.created_at is None:
                now = datetime.now(timezone.utc)
                obj.created_at = now
                obj.updated_at = now

    mock_db.flush = AsyncMock(side_effect=fake_flush)

    async def override_get_db():
        yield mock_db

    token = create_access_token("+919876543210")
    app.dependency_overrides[get_db] = override_get_db
    try:
        with patch(
            "app.api.endpoints.fir.fir_extractor.extract_fir_details",
            new=AsyncMock(return_value=extracted),
        ):
            with TestClient(app) as client:
                res = client.post(
                    "/api/v1/fir/generate",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"text": "My laptop was stolen from my car at Indiranagar."},
                )
        assert res.status_code == 201
        data = res.json()
        assert data["incident_type"] == "Theft"
        assert data["complainant_name"] == "Priya Sharma"
        assert data["confidence_score"] == 0.88
    finally:
        app.dependency_overrides.clear()


def test_otp_login_flow_and_token():
    with patch("app.api.endpoints.auth.whatsapp.send_message", new_callable=AsyncMock):
        with TestClient(app) as client:
            req_res = client.post(
                "/api/v1/auth/request-otp",
                json={"phone": "9876543210"},
            )
            assert req_res.status_code == 200
            req_data = req_res.json()
            assert req_data["phone"] == "+919876543210"
            otp = req_data["demo_otp"]

            ver_res = client.post(
                "/api/v1/auth/verify-otp",
                json={"phone": "9876543210", "otp": otp},
            )
            assert ver_res.status_code == 200
            token = ver_res.json()["access_token"]

            me_res = client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert me_res.status_code == 200
            assert me_res.json()["phone"] == "+919876543210"


def test_fir_privacy_blocks_other_user():
    fir = _make_sample_fir()
    complaint = Complaint(
        id=fir.complaint_id,
        whatsapp_number="+919876543210",
        message_sid="API-TEST",
        message_type=MessageType.TEXT,
        status=ComplaintStatus.DRAFT_READY,
    )
    mock_result = MagicMock()
    mock_result.first.return_value = (fir, complaint)

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=mock_result)

    async def override_get_db():
        yield mock_db

    other_user_token = create_access_token("+919999999999")
    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            res = client.get(
                f"/api/v1/fir/{fir.id}",
                headers={"Authorization": f"Bearer {other_user_token}"},
            )
        assert res.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_generate_fir_from_audio_with_location():
    extracted = ExtractedFIRData(
        complainant_name="Amit Verma",
        incident_type="Theft",
        incident_description="Mera phone Connaught Place ke paas chori ho gaya",
        ipc_sections=[
            LegalSection(
                section_number="379",
                act="IPC",
                description="Theft",
                relevance="Phone stolen",
                punishment="Up to 3 years imprisonment, or fine, or both",
            )
        ],
        bns_sections=[
            LegalSection(
                section_number="303",
                act="BNS",
                description="Theft",
                relevance="BNS equivalent",
                punishment="Up to 3 years imprisonment, or fine, or both",
            )
        ],
        confidence_score=0.85,
        language_detected="hinglish",
    )

    mock_db = AsyncMock()
    mock_db.add = MagicMock()

    async def fake_flush():
        for call in mock_db.add.call_args_list:
            obj = call.args[0]
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            if hasattr(obj, "created_at") and obj.created_at is None:
                now = datetime.now(timezone.utc)
                obj.created_at = now
                obj.updated_at = now

    mock_db.flush = AsyncMock(side_effect=fake_flush)

    async def override_get_db():
        yield mock_db

    token = create_access_token("+919876543210")
    station = {
        "name": "Connaught Place Police Station",
        "address": "Baba Kharak Singh Marg, New Delhi",
        "phone": "011-23341234",
        "directions_url": "https://www.google.com/maps/dir/?api=1&destination=28.6315,77.2167",
    }

    app.dependency_overrides[get_db] = override_get_db
    try:
        with (
            patch(
                "app.api.endpoints.fir.fir_extractor.extract_fir_details",
                new=AsyncMock(return_value=extracted),
            ),
            patch(
                "app.api.endpoints.fir.location_svc.find_nearest_police_station",
                new=AsyncMock(return_value=station),
            ),
        ):
            with TestClient(app) as client:
                res = client.post(
                    "/api/v1/fir/from-audio",
                    headers={"Authorization": f"Bearer {token}"},
                    files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
                    data={
                        "transcript": "Mera naam Amit Verma hai. Connaught Place ke paas mera phone chori ho gaya.",
                        "latitude": "28.6315",
                        "longitude": "77.2167",
                    },
                )
        assert res.status_code == 201
        data = res.json()
        assert data["incident_type"] == "Theft"
        assert data["nearest_police_station"] == "Connaught Place Police Station"
        assert data["user_latitude"] == 28.6315
    finally:
        app.dependency_overrides.clear()


def test_register_and_password_login():
    from app.core.auth import hash_password
    from app.models.user import User

    existing_none = MagicMock()
    existing_none.scalar_one_or_none.return_value = None

    created_user = User(
        id=uuid.uuid4(),
        phone="krish_19",
        full_name="Krish Malhotra",
        password_hash=hash_password("secret123"),
    )
    found_user = MagicMock()
    found_user.scalar_one_or_none.return_value = created_user

    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_db.flush = AsyncMock()
    mock_db.execute = AsyncMock(side_effect=[existing_none, found_user])

    async def override_get_db():
        yield mock_db

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            reg_res = client.post(
                "/api/v1/auth/register",
                json={
                    "user_id": "krish_19",
                    "password": "secret123",
                    "full_name": "Krish Malhotra",
                },
            )
            assert reg_res.status_code == 201
            assert reg_res.json()["phone"] == "krish_19"

            login_res = client.post(
                "/api/v1/auth/login",
                json={"user_id": "krish_19", "password": "secret123"},
            )
            assert login_res.status_code == 200
            token = login_res.json()["access_token"]

            me_res = client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert me_res.status_code == 200
            assert me_res.json()["phone"] == "krish_19"
    finally:
        app.dependency_overrides.clear()


def test_delete_owned_fir():
    fir = _make_sample_fir()
    complaint = Complaint(
        id=fir.complaint_id,
        whatsapp_number="+919876543210",
        message_sid="API-TEST",
        message_type=MessageType.TEXT,
        status=ComplaintStatus.DRAFT_READY,
    )
    mock_result = MagicMock()
    mock_result.first.return_value = (fir, complaint)

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=mock_result)
    mock_db.delete = AsyncMock()
    mock_db.flush = AsyncMock()

    async def override_get_db():
        yield mock_db

    owner_token = create_access_token("+919876543210")
    other_token = create_access_token("+919999999999")
    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            forbidden = client.delete(
                f"/api/v1/fir/{fir.id}",
                headers={"Authorization": f"Bearer {other_token}"},
            )
            assert forbidden.status_code == 403

            ok = client.delete(
                f"/api/v1/fir/{fir.id}",
                headers={"Authorization": f"Bearer {owner_token}"},
            )
            assert ok.status_code == 200
            assert ok.json()["status"] == "deleted"
    finally:
        app.dependency_overrides.clear()
