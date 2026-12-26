"""
tests/test_whatsapp_bot.py
--------------------------
Unit tests for the upgraded WhatsApp chatbot flow:
directions URLs, guided follow-up clues, location pin updates,
and online e-FIR registration guide.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.complaint import Complaint, ComplaintStatus, MessageType
from app.models.conversation import Conversation, ConversationState
from app.models.fir import FIR
from app.schemas.webhook import TwilioWebhookPayload
from app.services import fir_service, location, whatsapp


def test_build_directions_url_with_coords():
    url = location.build_directions_url(latitude=28.6315, longitude=77.2167)
    assert "google.com/maps/dir" in url
    assert "28.6315,77.2167" in url


@pytest.mark.asyncio
async def test_find_nearest_police_station_fallback_returns_directions():
    with patch.object(location.settings, "google_maps_api_key", "placeholder"):
        res = await location.find_nearest_police_station(28.6315, 77.2167)
    assert res is not None
    assert "directions_url" in res
    assert "google.com/maps" in res["directions_url"]


def test_format_fir_summary_includes_directions_and_sections():
    fir = FIR(
        id=uuid.uuid4(),
        complaint_id=uuid.uuid4(),
        complainant_name="Rajesh Kumar",
        complainant_phone="+919876543210",
        incident_type="Theft",
        incident_date="15 July 2024",
        incident_time="10:30 PM",
        incident_location="Connaught Place",
        incident_description="Phone snatched",
        ipc_sections=[{"section_number": "379", "act": "IPC", "description": "Theft"}],
        bns_sections=[{"section_number": "303", "act": "BNS", "description": "Theft"}],
        nearest_police_station="Connaught Place PS",
        police_station_address="Barakhamba Road",
        confidence_score=0.85,
        missing_fields=["complainant_address"],
    )
    summary = whatsapp._format_fir_summary(
        fir, directions_url="https://www.google.com/maps/dir/?api=1&destination=28.63,77.21"
    )
    assert "IPC 379" in summary
    assert "BNS 303" in summary
    assert "Connaught Place PS" in summary
    assert "Directions:" in summary
    assert "85%" in summary


@pytest.mark.asyncio
async def test_online_guide_command_sends_portals():
    convo = Conversation(
        whatsapp_number="+919876543210",
        state=ConversationState.COLLECTING_DETAILS,
        turn_count=1,
        context={},
    )
    payload = TwilioWebhookPayload(
        MessageSid="SM100",
        From="whatsapp:+919876543210",
        To="whatsapp:+14155238886",
        Body="ONLINE",
    )
    mock_db = AsyncMock()

    with (
        patch("app.services.fir_service.get_or_create_conversation", AsyncMock(return_value=convo)),
        patch("app.services.whatsapp.send_message", new_callable=AsyncMock) as mock_send,
        patch("app.services.whatsapp.send_action_buttons", new_callable=AsyncMock) as mock_btns,
    ):
        await fir_service.handle_incoming_message(payload, mock_db)

    mock_send.assert_awaited_once()
    mock_btns.assert_awaited_once()
    sent_text = mock_send.call_args.args[1]
    assert "digitalpolice.gov.in" in sent_text
    assert "cybercrime.gov.in" in sent_text


@pytest.mark.asyncio
async def test_confirm_marks_submitted_and_sends_online_guide():
    fir_id = uuid.uuid4()
    comp_id = uuid.uuid4()
    fir = FIR(id=fir_id, complaint_id=comp_id, incident_type="Cybercrime")
    complaint = Complaint(
        id=comp_id,
        whatsapp_number="+919876543210",
        message_sid="SM1",
        message_type=MessageType.TEXT,
        status=ComplaintStatus.DRAFT_READY,
    )
    convo = Conversation(
        whatsapp_number="+919876543210",
        state=ConversationState.DRAFT_PRESENTED,
        turn_count=2,
        context={"fir_id": str(fir_id)},
    )
    payload = TwilioWebhookPayload(
        MessageSid="SM101",
        From="whatsapp:+919876543210",
        To="whatsapp:+14155238886",
        Body="CONFIRM",
    )

    fir_res = MagicMock()
    fir_res.scalar_one_or_none.return_value = fir
    comp_res = MagicMock()
    comp_res.scalar_one_or_none.return_value = complaint

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(side_effect=[fir_res, comp_res])

    with (
        patch("app.services.fir_service.get_or_create_conversation", AsyncMock(return_value=convo)),
        patch("app.services.whatsapp.send_message", new_callable=AsyncMock) as mock_send,
        patch("app.services.whatsapp.send_action_buttons", new_callable=AsyncMock) as mock_btns,
    ):
        await fir_service.handle_incoming_message(payload, mock_db)

    assert complaint.status == ComplaintStatus.SUBMITTED
    assert convo.state == ConversationState.CONFIRMED
    assert mock_send.await_count == 2
    mock_btns.assert_awaited_once()
    assert any(bid == "RESTART" for bid, _ in mock_btns.call_args.args[2])
    guide_text = mock_send.call_args_list[1].args[1]
    assert "cybercrime.gov.in" in guide_text
    assert "1930" in guide_text


@pytest.mark.asyncio
async def test_location_pin_updates_existing_fir_with_directions():
    fir_id = uuid.uuid4()
    fir = FIR(id=fir_id, complaint_id=uuid.uuid4(), incident_type="Theft")
    convo = Conversation(
        whatsapp_number="+919876543210",
        state=ConversationState.DRAFT_PRESENTED,
        turn_count=2,
        context={"fir_id": str(fir_id)},
    )
    payload = TwilioWebhookPayload(
        MessageSid="SM102",
        From="whatsapp:+919876543210",
        To="whatsapp:+14155238886",
        Body="",
        Latitude="28.6315",
        Longitude="77.2167",
    )
    fir_res = MagicMock()
    fir_res.scalar_one_or_none.return_value = fir
    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=fir_res)

    station = {
        "name": "Connaught Place PS",
        "address": "Barakhamba Road",
        "phone": "011-23341234",
        "directions_url": "https://www.google.com/maps/dir/?api=1&destination=28.6315,77.2167",
    }

    with (
        patch("app.services.fir_service.get_or_create_conversation", AsyncMock(return_value=convo)),
        patch("app.services.location.find_nearest_police_station", AsyncMock(return_value=station)),
        patch("app.services.whatsapp.send_message", new_callable=AsyncMock) as mock_send,
    ):
        await fir_service.handle_incoming_message(payload, mock_db)

    assert fir.nearest_police_station == "Connaught Place PS"
    sent_text = mock_send.call_args.args[1]
    assert "Connaught Place PS" in sent_text
    assert "Directions:" in sent_text


def test_chat_bridge_webhook_returns_captured_replies():
    from fastapi.testclient import TestClient

    from app.db.session import get_db
    from app.main import app

    convo = Conversation(
        whatsapp_number="+919876543210",
        state=ConversationState.GREETING,
        turn_count=0,
        context={},
    )
    mock_db = AsyncMock()

    async def override_get_db():
        yield mock_db

    app.dependency_overrides[get_db] = override_get_db
    try:
        with patch(
            "app.services.fir_service.get_or_create_conversation",
            AsyncMock(return_value=convo),
        ):
            with TestClient(app) as client:
                res = client.post(
                    "/webhook/chat",
                    json={"phone": "+919876543210", "body": "Hi"},
                )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "ok"
        assert len(data["replies"]) == 1
        assert "FIR Assistant India" in data["replies"][0]
    finally:
        app.dependency_overrides.clear()


def test_local_fallback_detects_multi_crime_and_location():
    from app.services.fir_extractor import _local_fallback_extract

    res = _local_fallback_extract(
        "Mera naam Rajesh Kumar hai. Kal raat 10:30 baje Connaught Place, New Delhi ke paas phone chura liya.\nmeromaara bhi h"
    )
    assert res.incident_type == "Robbery & Assault"
    ipc_nums = {s.section_number for s in res.ipc_sections}
    bns_nums = {s.section_number for s in res.bns_sections}
    assert {"379", "351", "323"}.issubset(ipc_nums)
    assert {"303", "131", "115"}.issubset(bns_nums)
    assert all(s.punishment for s in res.ipc_sections)
    assert all(s.punishment for s in res.bns_sections)
    assert res.incident_location == "Connaught Place, New Delhi"
    assert "10:30 baje" in (res.incident_time or "")
    assert res.incident_date == "kal"


def test_local_fallback_extracts_spoken_whisper_date_time_place():
    from app.services.fir_extractor import _local_fallback_extract

    res = _local_fallback_extract(
        "My name is Krish Malhotra. On 25th December 2026 at 10:30 p.m. near sector 14 Sonipat someone stole my phone."
    )
    assert res.complainant_name == "Krish Malhotra"
    assert res.incident_date == "25th december 2026"
    assert res.incident_time == "10:30 p.m."
    assert res.incident_location == "sector 14 Sonipat"
    assert res.incident_type == "Theft"


@pytest.mark.asyncio
async def test_station_query_replies_with_name_and_directions():
    fir_id = uuid.uuid4()
    fir = FIR(
        id=fir_id,
        complaint_id=uuid.uuid4(),
        incident_type="Robbery & Assault",
        incident_location="Connaught Place, New Delhi",
    )
    convo = Conversation(
        whatsapp_number="+919876543210",
        state=ConversationState.DRAFT_PRESENTED,
        turn_count=3,
        context={"fir_id": str(fir_id)},
    )
    payload = TwilioWebhookPayload(
        MessageSid="SM200",
        From="whatsapp:+919876543210",
        To="whatsapp:local-bridge",
        Body="location de nearby police station ki",
    )
    fir_res = MagicMock()
    fir_res.scalar_one_or_none.return_value = fir
    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=fir_res)

    station = {
        "name": "Connaught Place Police Station",
        "address": "Baba Kharak Singh Marg, New Delhi",
        "phone": "011-23341234",
        "directions_url": "https://www.google.com/maps/dir/?api=1&destination=28.6315,77.2167",
    }

    with (
        patch("app.services.fir_service.get_or_create_conversation", AsyncMock(return_value=convo)),
        patch("app.services.location.find_police_station_by_text", AsyncMock(return_value=station)),
        patch("app.services.whatsapp.send_message", new_callable=AsyncMock) as mock_send,
    ):
        await fir_service.handle_incoming_message(payload, mock_db)

    sent_text = mock_send.call_args.args[1]
    assert "Connaught Place Police Station" in sent_text
    assert "Baba Kharak Singh Marg" in sent_text
    assert "Google Maps Directions" in sent_text


def test_meta_webhook_verification():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        ok = client.get(
            "/webhook/meta",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "fir-assistant-verify-token",
                "hub.challenge": "123456789",
            },
        )
        assert ok.status_code == 200
        assert ok.text == "123456789"

        bad = client.get(
            "/webhook/meta",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong-token",
                "hub.challenge": "123456789",
            },
        )
        assert bad.status_code == 403


def test_meta_webhook_receives_text_and_location():
    from fastapi.testclient import TestClient

    from app.db.session import get_db
    from app.main import app

    mock_db = AsyncMock()

    async def override_get_db():
        yield mock_db

    meta_payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "100200300"},
                            "messages": [
                                {
                                    "id": "wamid.123",
                                    "from": "919876543210",
                                    "type": "text",
                                    "text": {"body": "Hi"},
                                },
                                {
                                    "id": "wamid.124",
                                    "from": "919876543210",
                                    "type": "location",
                                    "location": {"latitude": 28.6315, "longitude": 77.2167},
                                },
                            ],
                        }
                    }
                ]
            }
        ]
    }

    app.dependency_overrides[get_db] = override_get_db
    try:
        with patch(
            "app.api.endpoints.webhook.handle_incoming_message",
            new_callable=AsyncMock,
        ) as mock_handler:
            with TestClient(app) as client:
                res = client.post("/webhook/meta", json=meta_payload)
        assert res.status_code == 200
        assert mock_handler.await_count == 2
        first_payload = mock_handler.call_args_list[0].args[0]
        second_payload = mock_handler.call_args_list[1].args[0]
        assert first_payload.phone_number == "+919876543210"
        assert first_payload.Body == "Hi"
        assert second_payload.has_location
        assert second_payload.Latitude == "28.6315"
    finally:
        app.dependency_overrides.clear()
