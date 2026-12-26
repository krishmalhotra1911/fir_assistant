"""
app/services/fir_service.py
---------------------------
Orchestrates the end-to-end WhatsApp FIR chatbot pipeline:
  1. Manage multi-turn conversation state & commands (RESTART, ONLINE, CONFIRM, EDIT)
  2. Transcribe audio (if voice note)
  3. Extract FIR details via LLM / fallback
  4. Map IPC & BNS 2023 legal sections
  5. Look up nearest police station + Google Maps directions
  6. Persist FIR to database
  7. Send structured draft, guided follow-up clues, and online registration guide
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.complaint import Complaint, ComplaintStatus, MessageType
from app.models.conversation import Conversation, ConversationState
from app.models.fir import FIR
from app.schemas.webhook import TwilioWebhookPayload
from app.services import (
    fir_extractor,
    location as location_svc,
    speech_to_text,
    whatsapp,
)

logger = get_logger(__name__)


# ── Conversation State Management ────────────────────────────

async def get_or_create_conversation(
    db: AsyncSession, phone: str
) -> Conversation:
    result = await db.execute(
        select(Conversation).where(Conversation.whatsapp_number == phone)
    )
    convo = result.scalar_one_or_none()
    if convo is None:
        convo = Conversation(whatsapp_number=phone)
        db.add(convo)
        await db.flush()
        logger.info("New conversation created for %s", phone)
    return convo


async def _get_context_fir(db: AsyncSession, convo: Conversation) -> FIR | None:
    fir_id = (convo.context or {}).get("fir_id")
    if not fir_id:
        return None
    result = await db.execute(select(FIR).where(FIR.id == uuid.UUID(fir_id)))
    return result.scalar_one_or_none()


# ── Main Message Handler ──────────────────────────────────────

async def handle_incoming_message(
    payload: TwilioWebhookPayload,
    db: AsyncSession,
) -> None:
    """
    Entry point for all incoming WhatsApp messages.
    Handles text, voice, location pins, and guided multi-turn commands.
    """
    phone = payload.phone_number
    convo = await get_or_create_conversation(db, phone)
    convo.turn_count += 1
    body_text = (payload.Body or "").strip()

    # ── Handle ONLINE / PORTAL guide command anytime ─────────
    if _is_online_guide_request(body_text):
        fir = await _get_context_fir(db, convo)
        await whatsapp.send_online_registration_guide(phone, fir)
        await whatsapp.send_action_buttons(
            phone,
            "Nayi complaint file karni ho toh neeche button tap karein:",
            [("RESTART", "🔄 New FIR")],
        )
        return

    # ── Handle RESTART / GREETING ────────────────────────────
    if _is_restart(body_text):
        convo.state = ConversationState.COLLECTING_DETAILS
        convo.context = {}
        await db.flush()
        await whatsapp.send_greeting(phone)
        return

    if convo.state == ConversationState.GREETING or (
        _is_greeting(body_text) and not payload.has_audio and not payload.has_location
    ):
        convo.state = ConversationState.COLLECTING_DETAILS
        await db.flush()
        await whatsapp.send_greeting(phone)
        return

    # ── Handle standalone WhatsApp Location pin ───────────────
    if payload.has_location and not body_text and not payload.has_audio:
        await _handle_location_pin(payload, convo, db)
        return

    # ── Handle standalone Police Station / Location request ──
    if _is_station_query(body_text) and not payload.has_location:
        await _handle_station_query(body_text, convo, db, phone)
        return

    # ── Handle CONFIRM / EDIT / follow-up details ────────────
    if convo.state == ConversationState.DRAFT_PRESENTED:
        upper = body_text.upper()
        if "CONFIRM" in upper or "EDIT" in upper:
            await _handle_confirmation(payload, convo, db)
            return
        # Otherwise treat reply as additional clues/details to enrich the draft

    # ── Process incoming complaint ────────────────────────────
    await _process_complaint(payload, convo, db)


async def _handle_location_pin(
    payload: TwilioWebhookPayload,
    convo: Conversation,
    db: AsyncSession,
) -> None:
    """Handle a WhatsApp location share (with or without an existing FIR draft)."""
    phone = payload.phone_number
    lat = float(payload.Latitude)
    lng = float(payload.Longitude)
    station_info = await location_svc.find_nearest_police_station(lat, lng)

    fir = await _get_context_fir(db, convo)
    if fir and station_info:
        fir.user_latitude = lat
        fir.user_longitude = lng
        fir.nearest_police_station = station_info["name"]
        fir.police_station_address = station_info["address"]
        fir.police_station_phone = station_info["phone"]
        await db.flush()

        msg = (
            f"📍 *Location Updated!* Nearest Police Station:\n"
            f"🏢 *{station_info['name']}*\n"
            f"📌 {station_info['address']}\n"
        )
        if station_info.get("phone"):
            msg += f"📞 {station_info['phone']}\n"
        if station_info.get("directions_url"):
            msg += f"🗺️ *Directions:* {station_info['directions_url']}\n"
        msg += "\n👉 Reply *CONFIRM* to submit your FIR, or send any more details."
        await whatsapp.send_message(phone, msg)
        return

    # Save GPS coordinates in conversation context for the upcoming complaint
    ctx = dict(convo.context or {})
    ctx["pending_lat"] = lat
    ctx["pending_lng"] = lng
    convo.context = ctx
    convo.state = ConversationState.COLLECTING_DETAILS
    await db.flush()

    reply = "📍 Location saved!"
    if station_info and station_info.get("directions_url"):
        reply += (
            f"\n🏢 Nearest Station: *{station_info['name']}*\n"
            f"🗺️ Directions: {station_info['directions_url']}\n"
        )
    reply += "\nAb kripya apni complaint text ya voice note mein bhejein."
    await whatsapp.send_message(phone, reply)


async def _process_complaint(
    payload: TwilioWebhookPayload,
    convo: Conversation,
    db: AsyncSession,
) -> None:
    """Process a new or follow-up complaint message (text or voice)."""
    phone = payload.phone_number

    complaint = Complaint(
        whatsapp_number=phone,
        message_sid=payload.MessageSid,
        message_type=MessageType.AUDIO if payload.has_audio else MessageType.TEXT,
        raw_text=payload.Body or None,
        audio_url=payload.MediaUrl0,
        status=ComplaintStatus.PROCESSING,
    )
    db.add(complaint)
    await db.flush()

    convo.current_complaint_id = str(complaint.id)
    await db.flush()

    await whatsapp.send_message(phone, whatsapp.PROCESSING_MSG)

    try:
        complaint_text = payload.Body or ""
        detected_language = None

        if payload.has_audio and payload.MediaUrl0:
            logger.info("Processing voice note for %s", phone)
            complaint_text, detected_language = await speech_to_text.process_voice_message(
                audio_url=payload.MediaUrl0,
                content_type=payload.MediaContentType0 or "audio/ogg",
            )
            complaint.transcribed_text = complaint_text
            complaint.detected_language = detected_language
            await db.flush()

        if not complaint_text.strip():
            await whatsapp.send_message(
                phone,
                "⚠️ Main aapka message samajh nahi paaya. Kripya thodi aur details ke saath dobara bhejein.",
            )
            complaint.status = ComplaintStatus.FAILED
            await db.flush()
            return

        # Merge context from previous turns if available
        ctx = dict(convo.context or {})
        prev_context = ctx.get("accumulated_text", "")
        if prev_context:
            complaint_text = f"{prev_context}\n{complaint_text}"

        # Extract FIR details via LLM / fallback
        extracted = await fir_extractor.extract_fir_details(complaint_text)

        # Location lookup (GPS pin first, then text location fallback via OSM/Google)
        station_info = None
        lat = float(payload.Latitude) if payload.Latitude else ctx.get("pending_lat")
        lng = float(payload.Longitude) if payload.Longitude else ctx.get("pending_lng")

        if lat is not None and lng is not None:
            station_info = await location_svc.find_nearest_police_station(lat, lng)
        elif extracted.incident_location:
            station_info = await location_svc.find_police_station_by_text(
                extracted.incident_location
            )

        fir = FIR(
            complaint_id=complaint.id,
            complainant_name=extracted.complainant_name,
            complainant_phone=extracted.complainant_phone or phone,
            complainant_address=extracted.complainant_address,
            incident_type=extracted.incident_type,
            incident_date=extracted.incident_date,
            incident_time=extracted.incident_time,
            incident_location=extracted.incident_location,
            incident_description=extracted.incident_description,
            suspect_description=extracted.suspect_description,
            suspect_name=extracted.suspect_name,
            suspect_vehicle=extracted.suspect_vehicle,
            evidence_description=extracted.evidence_description,
            witnesses=extracted.witnesses,
            ipc_sections=[s.model_dump() for s in extracted.ipc_sections],
            bns_sections=[s.model_dump() for s in extracted.bns_sections],
            recommended_sections_reasoning=extracted.recommended_sections_reasoning,
            confidence_score=extracted.confidence_score,
            missing_fields=extracted.missing_fields,
            language_of_complaint=extracted.language_detected or detected_language,
            user_latitude=lat,
            user_longitude=lng,
            nearest_police_station=station_info["name"] if station_info else None,
            police_station_address=station_info["address"] if station_info else None,
            police_station_phone=station_info["phone"] if station_info else None,
            raw_extraction=extracted.model_dump(),
        )
        db.add(fir)
        complaint.status = ComplaintStatus.DRAFT_READY
        await db.flush()

        convo.state = ConversationState.DRAFT_PRESENTED
        convo.context = {
            "fir_id": str(fir.id),
            "accumulated_text": complaint_text,
            "pending_lat": lat,
            "pending_lng": lng,
        }
        await db.flush()

        directions_url = station_info.get("directions_url") if station_info else None
        await whatsapp.send_fir_draft(phone, fir, directions_url=directions_url)

        # Send guided follow-up clues if key fields are still missing
        important_missing = [
            f for f in (extracted.missing_fields or [])
            if f in ("incident_date", "incident_time", "incident_location", "complainant_name")
        ]
        if important_missing:
            await whatsapp.send_follow_up_questions(phone, important_missing)

        if not station_info:
            await whatsapp.send_location_request(
                phone,
                "📍 Nearest police station aur Google Maps directions ke liye apni *Location* share karein (tap *Send Location*):",
            )

    except Exception as e:
        logger.exception("FIR processing failed for %s: %s", phone, e)
        complaint.status = ComplaintStatus.FAILED
        complaint.error_message = str(e)
        await db.flush()
        await whatsapp.send_message(phone, whatsapp.ERROR_MSG)


async def _handle_confirmation(
    payload: TwilioWebhookPayload,
    convo: Conversation,
    db: AsyncSession,
) -> None:
    """Handle user CONFIRM or EDIT reply after draft is presented."""
    phone = payload.phone_number
    text = payload.Body.strip().upper()

    if "CONFIRM" in text:
        fir = await _get_context_fir(db, convo)
        fir_id = str(fir.id) if fir else (convo.context or {}).get("fir_id")
        if fir:
            comp_res = await db.execute(
                select(Complaint).where(Complaint.id == fir.complaint_id)
            )
            comp = comp_res.scalar_one_or_none()
            if comp:
                comp.status = ComplaintStatus.SUBMITTED

        convo.state = ConversationState.CONFIRMED
        await db.flush()
        await whatsapp.send_message(
            phone,
            "✅ *FIR Draft Confirmed!*\n\n"
            f"Aapka FIR Draft ID: `{fir_id}`\n"
            "Neeche online complaint register karne ke official portals aur steps diye gaye hain 👇",
        )
        await whatsapp.send_online_registration_guide(phone, fir)
        await whatsapp.send_action_buttons(
            phone,
            "Nayi complaint file karni ho toh neeche button tap karein:",
            [("RESTART", "🔄 New FIR")],
        )
    elif "EDIT" in text:
        convo.state = ConversationState.COLLECTING_DETAILS
        await db.flush()
        await whatsapp.send_message(
            phone,
            "📝 Kripya updated details (date, time, location, suspect, etc.) bhejein — main FIR draft update kar dunga.",
        )


def _is_greeting(text: str) -> bool:
    greetings = {
        "hi", "hello", "namaste", "hlo", "hey",
        "start", "help", "shuru", "शुरू", "नमस्ते",
    }
    return text.lower().strip() in greetings


def _is_restart(text: str) -> bool:
    return text.lower().strip() in {"restart", "reset", "new", "new fir"}


def _is_online_guide_request(text: str) -> bool:
    return text.lower().strip() in {"online", "portal", "website", "efir", "e-fir", "guide"}


def _is_station_query(text: str) -> bool:
    lower = text.lower().strip()
    if len(lower) > 80:
        return False
    return any(
        kw in lower
        for kw in ("police station", "nearby station", "nearest station", "thana", "station location")
    )


async def _handle_station_query(
    text: str,
    convo: Conversation,
    db: AsyncSession,
    phone: str,
) -> None:
    """Reply with nearest police station name, address, and Google Maps directions."""
    fir = await _get_context_fir(db, convo)
    station_info = None

    if fir and fir.user_latitude is not None and fir.user_longitude is not None:
        station_info = await location_svc.find_nearest_police_station(
            fir.user_latitude, fir.user_longitude
        )
    elif fir and fir.incident_location:
        station_info = await location_svc.find_police_station_by_text(
            fir.incident_location
        )

    if not station_info:
        await whatsapp.send_location_request(
            phone,
            "📍 Nearest police station dhoondhne ke liye neeche *Send Location* par tap karein (ya area/city ka naam likhein):",
        )
        return

    if fir:
        fir.nearest_police_station = station_info["name"]
        fir.police_station_address = station_info["address"]
        fir.police_station_phone = station_info.get("phone")
        await db.flush()

    msg = (
        f"🏢 *Nearest Police Station:*\n"
        f"*{station_info['name']}*\n"
        f"📌 {station_info['address']}\n"
    )
    if station_info.get("phone"):
        msg += f"📞 {station_info['phone']}\n"
    if station_info.get("directions_url"):
        msg += f"🗺️ *Google Maps Directions:* {station_info['directions_url']}"
    await whatsapp.send_message(phone, msg)
