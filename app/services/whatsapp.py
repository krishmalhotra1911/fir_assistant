"""
app/services/whatsapp.py
------------------------
Sends messages back to users via Twilio WhatsApp API.
Handles message formatting, chunking for long messages,
guided follow-up clues, police station directions, and online filing guides.
"""

from contextvars import ContextVar

import httpx
from twilio.rest import Client

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models.fir import FIR
from app.services.location import build_directions_url, build_station_search_url

logger = get_logger(__name__)
settings = get_settings()

_twilio_client: Client | None = None
MAX_WA_MESSAGE_LENGTH = 1600  # WhatsApp hard limit

_reply_collector: ContextVar[list[str] | None] = ContextVar(
    "wa_reply_collector", default=None
)


def start_reply_capture() -> list[str]:
    """Begin capturing outgoing WhatsApp messages for the current async context."""
    buf: list[str] = []
    _reply_collector.set(buf)
    return buf


def stop_reply_capture() -> None:
    """Clear the outgoing WhatsApp message collector."""
    _reply_collector.set(None)


def _get_client() -> Client:
    global _twilio_client
    if _twilio_client is None:
        _twilio_client = Client(
            settings.twilio_account_sid, settings.twilio_auth_token
        )
    return _twilio_client


# ── Message Templates ─────────────────────────────────────────

GREETING_EN = (
    "🚔 *FIR Assistant India — WhatsApp Bot*\n\n"
    "Namaste! Main aapka AI FIR Draft Assistant hoon.\n\n"
    "Aap *text ya voice note* mein (English, Hindi, ya Hinglish) apni complaint bhej sakte hain.\n\n"
    "💡 *Behtar report ke liye yeh details include karein:*\n"
    "1️⃣ Apna poora naam\n"
    "2️⃣ Incident kya hua (theft, cyber fraud, assault, etc.)\n"
    "3️⃣ Date aur approximate Time (e.g. *15 July, raat 10:30 baje*)\n"
    "4️⃣ Exact Location (ya WhatsApp *+* se *Location* share karein)\n"
    "5️⃣ Suspect / Vehicle / Witness details (agar pata ho)\n\n"
    "📌 Commands: *ONLINE* (e-FIR portal guide) | *RESTART*"
)

GREETING_HI = (
    "🚔 *FIR सहायक — WhatsApp बॉट*\n\n"
    "नमस्ते! मैं आपकी FIR ड्राफ्ट तैयार करने में मदद करूंगा।\n\n"
    "कृपया *टेक्स्ट या वॉइस नोट* में बताएं:\n"
    "1️⃣ आपका पूरा नाम\n"
    "2️⃣ क्या घटना हुई\n"
    "3️⃣ तारीख और समय (जैसे: *15 जुलाई, रात 10:30 बजे*)\n"
    "4️⃣ जगह का नाम (या WhatsApp *+* से *Location* भेजें)\n"
    "5️⃣ आरोपी / वाहन / गवाह की जानकारी\n\n"
    "📌 कमांड: *ONLINE* (ऑनलाइन शिकायत गाइड) | *RESTART*"
)

PROCESSING_MSG = "⏳ Aapki complaint analyze ho rahi hai (AI + IPC/BNS mapping)... please wait."

ERROR_MSG = (
    "❌ Sorry, complaint process karne mein error aaya.\n"
    "Kripya dobara try karein ya emergency ke liye *112* / *100* par call karein."
)

FOLLOW_UP_TEMPLATE = (
    "🧩 *Report poori karne ke liye kuch clues/details chahiye:*\n\n"
    "{questions}\n\n"
    "✍️ Bas yeh details reply mein bhej dein (ya WhatsApp *Location* share karein) — main draft update kar dunga.\n"
    "Agar abhi nahi pata toh *CONFIRM* likh kar current draft submit kar sakte hain."
)

CONFIRMATION_PROMPT = (
    "✅ *Structured FIR Draft Ready*\n\n"
    "{fir_summary}\n\n"
    "👉 Reply *CONFIRM* to submit & get Online Registration Guide\n"
    "👉 Reply *EDIT* or send more details to update\n"
    "👉 Reply *ONLINE* for e-FIR / Cyber Crime portals"
)


def _format_fir_summary(fir: FIR, directions_url: str | None = None) -> str:
    """Build a detailed, WhatsApp-friendly FIR report summary."""
    lines = [f"📄 *FIR DRAFT* (`{str(fir.id)[:8]}`)\n"]

    if fir.complainant_name or fir.complainant_phone:
        comp = " | ".join(filter(None, [fir.complainant_name, fir.complainant_phone]))
        lines.append(f"👤 *Complainant:* {comp}")
    if fir.incident_type:
        lines.append(f"🔴 *Incident Type:* {fir.incident_type}")
    if fir.incident_date or fir.incident_time:
        dt = " | ".join(filter(None, [fir.incident_date, fir.incident_time]))
        lines.append(f"🕐 *Date / Time:* {dt}")
    if fir.incident_location:
        lines.append(f"📍 *Location:* {fir.incident_location}")
    if fir.incident_description:
        desc = fir.incident_description[:350]
        if len(fir.incident_description) > 350:
            desc += "..."
        lines.append(f"📝 *Description:* {desc}")
    if fir.suspect_name or fir.suspect_description:
        suspect = " - ".join(filter(None, [fir.suspect_name, fir.suspect_description]))
        lines.append(f"🕵️ *Suspect:* {suspect}")
    if fir.suspect_vehicle:
        lines.append(f"🚗 *Vehicle:* {fir.suspect_vehicle}")
    if fir.witnesses:
        lines.append(f"👁️ *Witnesses:* {', '.join(fir.witnesses)}")

    # Legal sections + possible punishments
    if fir.ipc_sections:
        lines.append("⚖️ *IPC Sections & Punishments:*")
        for s in fir.ipc_sections:
            line = f"  • *IPC {s['section_number']}* ({s.get('description', '')})"
            if s.get("punishment"):
                line += f"\n    ↳ _Punishment:_ {s['punishment']}"
            lines.append(line)
    if fir.bns_sections:
        lines.append("⚖️ *BNS 2023 Sections & Punishments:*")
        for s in fir.bns_sections:
            line = f"  • *BNS {s['section_number']}* ({s.get('description', '')})"
            if s.get("punishment"):
                line += f"\n    ↳ _Punishment:_ {s['punishment']}"
            lines.append(line)

    # Nearest police station + Directions link
    if fir.nearest_police_station:
        lines.append(f"\n🏢 *Nearest Police Station:* {fir.nearest_police_station}")
        if fir.police_station_address:
            lines.append(f"   📌 {fir.police_station_address}")
        if fir.police_station_phone:
            lines.append(f"   📞 {fir.police_station_phone}")
        nav_url = directions_url
        if not nav_url and fir.user_latitude is not None and fir.user_longitude is not None:
            nav_url = build_directions_url(
                destination_query=f"{fir.nearest_police_station} {fir.police_station_address or ''}".strip()
            )
        if nav_url:
            lines.append(f"   🗺️ *Directions:* {nav_url}")
    elif fir.incident_location:
        search_url = build_station_search_url(fir.incident_location)
        lines.append(f"\n🗺️ *Find Nearest Police Station:* {search_url}")

    if fir.confidence_score is not None:
        lines.append(f"\n📊 *Draft Completeness:* {round(fir.confidence_score * 100)}%")
    if fir.missing_fields:
        missing = ", ".join(fir.missing_fields)
        lines.append(f"⚠️ *Missing Info:* {missing}")

    return "\n".join(lines)


def _chunk_message(text: str) -> list[str]:
    """Split long messages into chunks WhatsApp can handle."""
    if len(text) <= MAX_WA_MESSAGE_LENGTH:
        return [text]

    chunks = []
    while len(text) > MAX_WA_MESSAGE_LENGTH:
        split_at = text.rfind("\n", 0, MAX_WA_MESSAGE_LENGTH)
        if split_at == -1:
            split_at = MAX_WA_MESSAGE_LENGTH
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip()
    if text:
        chunks.append(text)
    return chunks


async def _send_via_meta(to: str, body: str) -> list[str]:
    """Send WhatsApp text message(s) via Meta WhatsApp Cloud API."""
    recipient = to.replace("whatsapp:", "").lstrip("+").strip()
    url = (
        f"https://graph.facebook.com/{settings.meta_api_version}/"
        f"{settings.meta_phone_number_id}/messages"
    )
    headers = {
        "Authorization": f"Bearer {settings.meta_access_token}",
        "Content-Type": "application/json",
    }
    msg_ids: list[str] = []

    async with httpx.AsyncClient(timeout=15.0) as client:
        for chunk in _chunk_message(body):
            payload = {
                "messaging_product": "whatsapp",
                "to": recipient,
                "type": "text",
                "text": {"body": chunk},
            }
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                logger.error(
                    "Meta API error (%s) for to=%s: %s",
                    resp.status_code,
                    recipient,
                    resp.text,
                )
            resp.raise_for_status()
            data = resp.json()
            mid = (data.get("messages") or [{}])[0].get("id", "META_SENT")
            msg_ids.append(mid)
            logger.info("Sent Meta WhatsApp message id=%s to=%s", mid, recipient)

    return msg_ids


async def send_message(to: str, body: str) -> list[str]:
    """
    Send one or more WhatsApp messages to a number.
    Supports:
      1. Active reply collector (QR bridge / tests)
      2. Meta WhatsApp Cloud API (when META_ACCESS_TOKEN is configured)
      3. Twilio WhatsApp API (when TWILIO_ACCOUNT_SID is configured)
      4. Dry-run logging fallback in local dev
    """
    collector = _reply_collector.get()
    if collector is not None:
        collector.append(body)
        return ["CAPTURED"]

    if (
        settings.meta_access_token
        and settings.meta_access_token != "placeholder"
        and settings.meta_phone_number_id
        and settings.meta_phone_number_id != "placeholder"
    ):
        return await _send_via_meta(to, body)

    if not to.startswith("whatsapp:"):
        to = f"whatsapp:{to}"

    if (
        not settings.twilio_account_sid
        or settings.twilio_account_sid.startswith("AC_placeholder")
        or settings.twilio_auth_token == "placeholder"
    ):
        logger.info("[WHATSAPP-DRYRUN] to=%s\n%s", to, body)
        return ["DRYRUN"]

    client = _get_client()
    sids = []

    for chunk in _chunk_message(body):
        try:
            msg = client.messages.create(
                from_=settings.twilio_whatsapp_number,
                to=to,
                body=chunk,
            )
            sids.append(msg.sid)
            logger.info("Sent WhatsApp message SID=%s to=%s", msg.sid, to)
        except Exception as e:
            logger.error("Failed to send WhatsApp message to %s: %s", to, e)
            raise

    return sids


async def send_location_request(to: str, prompt_text: str | None = None) -> list[str]:
    """
    Send a 1-tap 'Send Location' interactive button via Meta Cloud API,
    or fall back to a text instruction for Twilio / local bridge.
    """
    text = prompt_text or (
        "📍 Nearest police station aur exact directions bhejne ke liye "
        "neeche *Send Location* button par tap karein:"
    )

    collector = _reply_collector.get()
    if collector is not None:
        collector.append(text)
        return ["CAPTURED"]

    if (
        settings.meta_access_token
        and settings.meta_access_token != "placeholder"
        and settings.meta_phone_number_id
        and settings.meta_phone_number_id != "placeholder"
    ):
        recipient = to.replace("whatsapp:", "").lstrip("+").strip()
        url = (
            f"https://graph.facebook.com/{settings.meta_api_version}/"
            f"{settings.meta_phone_number_id}/messages"
        )
        headers = {
            "Authorization": f"Bearer {settings.meta_access_token}",
            "Content-Type": "application/json",
        }
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": recipient,
            "type": "interactive",
            "interactive": {
                "type": "location_request_message",
                "body": {"text": text},
                "action": {"name": "send_location"},
            },
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                logger.error("Meta location_request error (%s): %s", resp.status_code, resp.text)
                return await send_message(to, text)
            data = resp.json()
            mid = (data.get("messages") or [{}])[0].get("id", "META_LOC_REQ")
            logger.info("Sent Meta location_request id=%s to=%s", mid, recipient)
            return [mid]

    return await send_message(to, text)


async def send_action_buttons(
    to: str,
    body_text: str,
    buttons: list[tuple[str, str]],
) -> list[str]:
    """
    Send up to 3 native WhatsApp Quick-Reply buttons via Meta Cloud API,
    or fall back to plain text options for Twilio / local bridge.
    `buttons` is a list of (button_id, button_title) tuples (title <= 20 chars).
    """
    fallback_lines = [body_text, ""] + [f"👉 *{title}* (reply `{bid}`)" for bid, title in buttons]
    fallback_text = "\n".join(fallback_lines)

    collector = _reply_collector.get()
    if collector is not None:
        collector.append(fallback_text)
        return ["CAPTURED"]

    if (
        settings.meta_access_token
        and settings.meta_access_token != "placeholder"
        and settings.meta_phone_number_id
        and settings.meta_phone_number_id != "placeholder"
    ):
        recipient = to.replace("whatsapp:", "").lstrip("+").strip()
        url = (
            f"https://graph.facebook.com/{settings.meta_api_version}/"
            f"{settings.meta_phone_number_id}/messages"
        )
        headers = {
            "Authorization": f"Bearer {settings.meta_access_token}",
            "Content-Type": "application/json",
        }
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": recipient,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body_text[:1024]},
                "action": {
                    "buttons": [
                        {
                            "type": "reply",
                            "reply": {"id": bid, "title": title[:20]},
                        }
                        for bid, title in buttons[:3]
                    ]
                },
            },
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                logger.error("Meta action_buttons error (%s): %s", resp.status_code, resp.text)
                return await send_message(to, fallback_text)
            data = resp.json()
            mid = (data.get("messages") or [{}])[0].get("id", "META_BTN")
            logger.info("Sent Meta action buttons id=%s to=%s", mid, recipient)
            return [mid]

    return await send_message(to, fallback_text)


async def send_fir_draft(
    to: str, fir: FIR, directions_url: str | None = None
) -> None:
    """Format and send FIR draft to user with quick-reply action buttons."""
    summary = _format_fir_summary(fir, directions_url=directions_url)
    await send_message(to, f"✅ *Structured FIR Draft Ready*\n\n{summary}")
    await send_action_buttons(
        to,
        "Aage kya karna hai? Neeche button tap karein (ya edit ke liye aur details likhein):",
        [
            ("CONFIRM", "✅ Confirm FIR"),
            ("ONLINE", "🌐 Online Guide"),
            ("RESTART", "🔄 New FIR"),
        ],
    )


async def send_follow_up_questions(to: str, missing_fields: list[str]) -> None:
    """Ask user for missing FIR details with clear clues and examples."""
    field_clues = {
        "complainant_name": "👤 *Aapka Poora Naam* (e.g. *Rajesh Kumar*)",
        "incident_date": "📅 *Incident ki Date* (e.g. *15 July 2024* ya *kal*)",
        "incident_time": "🕐 *Approximate Time* (e.g. *raat 10:30 baje* ya *2:15 PM*)",
        "incident_location": "📍 *Exact Location* (area/landmark likhein ya WhatsApp *+* se *Location* pin bhejein)",
        "suspect_description": "🕵️ *Suspect Details* (kapde, chehra, gaadi ka number/color)",
        "complainant_address": "🏠 *Aapka Address* (ghar ka pata)",
    }
    questions = "\n".join(
        f"• {field_clues.get(f, f.replace('_', ' ').title())}"
        for f in missing_fields[:5]
    )
    await send_message(to, FOLLOW_UP_TEMPLATE.format(questions=questions))


async def send_online_registration_guide(to: str, fir: FIR | None = None) -> None:
    """Send step-by-step online complaint/e-FIR registration guide with official portals."""
    incident_hint = (fir.incident_type or "").lower() if fir else ""
    is_cyber = "cyber" in incident_hint or "fraud" in incident_hint

    lines = ["🌐 *Online Complaint / e-FIR Registration Guide*\n"]

    if is_cyber:
        lines.append(
            "💻 *Cyber Crime / UPI / Online Fraud ke liye:*\n"
            "• Official Portal: https://cybercrime.gov.in\n"
            "• National Cyber Helpline: *1930* (turant call karein)\n"
        )
    else:
        lines.append(
            "🏛️ *Official Government Portals:*\n"
            "• National Police Citizen Portal (CCTNS / e-FIR): https://digitalpolice.gov.in\n"
            "• Cyber Crime / Online Fraud: https://cybercrime.gov.in (Helpline *1930*)\n"
        )

    lines.append(
        "📋 *Online Register Kaise Karein (Steps):*\n"
        "1️⃣ Upar diye gaye official portal par jayein aur *Citizen Login / Report Crime* select karein.\n"
        "2️⃣ Apna mobile number OTP se verify karein.\n"
        "3️⃣ Incident details mein is bot ka banaya hua *FIR Draft* (Date, Time, Location, Description, IPC/BNS sections) enter karein.\n"
        "4️⃣ Submit karne ke baad *Acknowledgement / Complaint Number* save kar lein.\n"
    )

    if fir:
        lines.append(f"🆔 *Aapka Draft ID:* `{fir.id}`")
        if fir.nearest_police_station:
            nav_url = build_directions_url(
                destination_query=f"{fir.nearest_police_station} {fir.police_station_address or ''}".strip()
            )
            lines.append(f"🏢 *Nearest Station:* {fir.nearest_police_station}")
            lines.append(f"🗺️ *Directions:* {nav_url}")
        elif fir.incident_location:
            lines.append(
                f"🗺️ *Nearest Station Search:* {build_station_search_url(fir.incident_location)}"
            )

    lines.append(
        "\n⚠️ *Note:* Serious (cognizable) crimes ke liye nearest police station visit karke Draft ID dikhana zaroori hota hai. Emergency mein *112* ya *100* dial karein."
    )
    await send_message(to, "\n".join(lines))


async def send_greeting(to: str, language: str = "en") -> None:
    msg = GREETING_HI if language == "hi" else GREETING_EN
    await send_message(to, msg)
