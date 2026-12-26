"""
app/services/fir_extractor.py
-----------------------------
Uses OpenRouter API (https://openrouter.ai) to extract structured FIR
fields from a complaint text. OpenRouter is OpenAI-API-compatible,
so we use the openai Python SDK pointed at OpenRouter's base URL.

Supports Hindi, English, and Hinglish inputs.
Returns only what is explicitly stated — never hallucinates.
"""

import json
from typing import Any

from openai import AsyncOpenAI

from app.core.config import get_settings
from app.core.logging import get_logger
from app.schemas.fir import ExtractedFIRData, LegalSection

logger = get_logger(__name__)
settings = get_settings()

_client: AsyncOpenAI | None = None


def _get_client() -> AsyncOpenAI:
    """
    Returns an AsyncOpenAI client pointed at OpenRouter.
    OpenRouter is 100% OpenAI-SDK-compatible — just swap base_url and api_key.
    """
    global _client
    if _client is None:
        _client = AsyncOpenAI(
            api_key=settings.openrouter_api_key,
            base_url=settings.openrouter_base_url,
            default_headers={
                "HTTP-Referer": "https://fir-assistant.in",
                "X-Title": "FIR Assistant India",
            },
        )
    return _client


SYSTEM_PROMPT = """You are an expert legal assistant helping Indian police and citizens file First Information Reports (FIR).
Your role is to extract structured information from a complaint statement which may be in English, Hindi, or Hinglish.

CRITICAL RULES:
1. ONLY extract information explicitly stated by the user. Do NOT infer or hallucinate any details.
2. If a field is not mentioned, set it to null - never guess.
3. Preserve exact names, places, and times as the user stated them.
4. Be sensitive and professional - treat every complaint with urgency.
5. For legal sections, map based only on the crime described.
6. Return ONLY valid JSON - no markdown, no preamble, no explanation outside the JSON.

OUTPUT FORMAT (JSON only):
{
  "complainant_name": string | null,
  "complainant_phone": string | null,
  "complainant_address": string | null,
  "incident_type": string | null,
  "incident_date": string | null,
  "incident_time": string | null,
  "incident_location": string | null,
  "incident_description": string | null,
  "suspect_description": string | null,
  "suspect_name": string | null,
  "suspect_vehicle": string | null,
  "evidence_description": string | null,
  "witnesses": [string],
  "ipc_sections": [{"section_number": string, "act": "IPC", "description": string, "relevance": string, "punishment": string | null}],
  "bns_sections": [{"section_number": string, "act": "BNS", "description": string, "relevance": string, "punishment": string | null}],
  "recommended_sections_reasoning": string | null,
  "confidence_score": float,
  "missing_fields": [string],
  "language_detected": "en" | "hi" | "hinglish" | "other"
}
"""

USER_PROMPT_TEMPLATE = """Please extract the FIR details from this complaint statement:

---
{complaint_text}
---

Remember: Only extract what is explicitly stated. Return pure JSON."""


COMMON_SECTIONS: dict[str, list[dict[str, str]]] = {
    "theft": [
        {"section_number": "379", "act": "IPC", "description": "Theft", "relevance": "Property stolen"},
        {"section_number": "303", "act": "BNS", "description": "Theft", "relevance": "BNS equivalent of IPC 379"},
    ],
    "robbery": [
        {"section_number": "392", "act": "IPC", "description": "Robbery", "relevance": "Theft with force"},
        {"section_number": "309", "act": "BNS", "description": "Robbery", "relevance": "BNS equivalent"},
    ],
    "assault": [
        {"section_number": "351", "act": "IPC", "description": "Assault", "relevance": "Physical attack"},
        {"section_number": "131", "act": "BNS", "description": "Assault", "relevance": "BNS equivalent"},
    ],
    "murder": [
        {"section_number": "302", "act": "IPC", "description": "Murder", "relevance": "Culpable homicide amounting to murder"},
        {"section_number": "101", "act": "BNS", "description": "Murder", "relevance": "BNS equivalent"},
    ],
    "fraud": [
        {"section_number": "420", "act": "IPC", "description": "Cheating and dishonestly inducing delivery of property", "relevance": "Financial fraud"},
        {"section_number": "318", "act": "BNS", "description": "Cheating", "relevance": "BNS equivalent"},
    ],
    "kidnapping": [
        {"section_number": "363", "act": "IPC", "description": "Kidnapping", "relevance": "Abduction of person"},
        {"section_number": "137", "act": "BNS", "description": "Kidnapping", "relevance": "BNS equivalent"},
    ],
    "harassment": [
        {"section_number": "354", "act": "IPC", "description": "Assault or criminal force on woman with intent to outrage modesty", "relevance": "Harassment of woman"},
        {"section_number": "74", "act": "BNS", "description": "BNS equivalent", "relevance": "BNS equivalent"},
    ],
    "cybercrime": [
        {"section_number": "66C", "act": "IT Act 2000", "description": "Identity theft", "relevance": "Digital identity fraud"},
        {"section_number": "66D", "act": "IT Act 2000", "description": "Cheating by personation using computer resource", "relevance": "Online impersonation"},
    ],
}


PUNISHMENT_LOOKUP: dict[tuple[str, str], str] = {
    ("IPC", "379"): "Up to 3 years imprisonment, or fine, or both (Cognizable, Non-bailable)",
    ("BNS", "303"): "Up to 3 years imprisonment, or fine, or both (Up to 5 yrs on repeat offence)",
    ("IPC", "356"): "Up to 2 years imprisonment, or fine, or both",
    ("IPC", "392"): "Rigorous imprisonment up to 10 years + fine (up to 14 yrs on highway at night)",
    ("BNS", "309"): "Rigorous imprisonment up to 10 years + fine",
    ("IPC", "351"): "Up to 3 months imprisonment, or fine up to Rs 500, or both",
    ("BNS", "131"): "Up to 3 months imprisonment, or fine up to Rs 1,000, or both",
    ("IPC", "323"): "Up to 1 year imprisonment, or fine up to Rs 1,000, or both",
    ("BNS", "115"): "Up to 1 year imprisonment, or fine up to Rs 10,000, or both",
    ("IPC", "302"): "Death or imprisonment for life, and fine",
    ("BNS", "101"): "Death or imprisonment for life, and fine (murder)",
    ("BNS", "103"): "Death or imprisonment for life, and fine",
    ("IPC", "420"): "Up to 7 years imprisonment + fine",
    ("BNS", "318"): "Up to 3-7 years imprisonment + fine (depending on category)",
    ("IPC", "363"): "Up to 7 years imprisonment + fine",
    ("BNS", "137"): "Up to 7 years imprisonment + fine",
    ("IPC", "354"): "1 to 5 years imprisonment + fine",
    ("BNS", "74"): "1 to 5 years imprisonment + fine",
    ("IT Act 2000", "66C"): "Up to 3 years imprisonment + fine up to Rs 1,00,000",
    ("IT Act 2000", "66D"): "Up to 3 years imprisonment + fine up to Rs 1,00,000",
}


def _enrich_punishments(sections: list[dict]) -> list[LegalSection]:
    enriched: list[LegalSection] = []
    for s in sections:
        if not isinstance(s, dict):
            continue
        item = dict(s)
        if not item.get("punishment"):
            key = (str(item.get("act", "")).strip(), str(item.get("section_number", "")).strip())
            item["punishment"] = PUNISHMENT_LOOKUP.get(key)
        enriched.append(LegalSection(**item))
    return enriched


def _apply_rule_based_sections(incident_type: str | None) -> tuple[list[dict], list[dict]]:
    if not incident_type:
        return [], []
    key = incident_type.lower()
    for keyword, sections in COMMON_SECTIONS.items():
        if keyword in key:
            ipc = [s for s in sections if s["act"] == "IPC"]
            bns = [s for s in sections if s["act"] == "BNS"]
            return ipc, bns
    return [], []


def _local_fallback_extract(complaint_text: str) -> ExtractedFIRData:
    """
    Lightweight rule-based extractor used when OPENROUTER_API_KEY is not configured.
    Detects multiple crime categories across accumulated turns (e.g. theft + assault),
    extracts date, time, phone, name, and location from English/Hindi/Hinglish text.
    """
    import re

    lower = complaint_text.lower()
    matched_types: list[str] = []
    keyword_map = [
        ("theft", ["theft", "stole", "stolen", "snatch", "cheen", "chori", "chura", "चोरी", "छीन"]),
        ("robbery", ["robbery", "robbed", "loot", "gunpoint", "knife", "लूट"]),
        ("cybercrime", ["otp", "upi", "cyber", "scam", "hack", "phishing", "bank manager"]),
        ("fraud", ["fraud", "cheat", "dhokha", "पैसा ठग"]),
        (
            "assault",
            [
                "assault", "beat", "hit", "attack", "maarpeet", "मारपीट",
                "hamla", "maara", "mara", "peeta", "pitai", "chot", "hurt",
                "slap", "punch", "injured",
            ],
        ),
        ("kidnapping", ["kidnap", "abduct", "apharan", "अपहरण"]),
        ("harassment", ["harass", "molest", "stalk", "threat", "dhamki"]),
        ("murder", ["murder", "kill", "homicide", "hatya", "हत्या"]),
    ]
    for ctype, words in keyword_map:
        if any(w in lower for w in words):
            matched_types.append(ctype)

    if not matched_types:
        incident_type = "General Complaint"
    elif "theft" in matched_types and "assault" in matched_types:
        incident_type = "Robbery & Assault"
    else:
        incident_type = " & ".join(t.capitalize() for t in matched_types)

    ipc_raw: list[dict] = []
    bns_raw: list[dict] = []
    seen_ipc: set[str] = set()
    seen_bns: set[str] = set()

    for ctype in matched_types:
        ipc_part, bns_part = _apply_rule_based_sections(ctype)
        for s in ipc_part:
            if s["section_number"] not in seen_ipc:
                seen_ipc.add(s["section_number"])
                ipc_raw.append(s)
        for s in bns_part:
            if s["section_number"] not in seen_bns:
                seen_bns.add(s["section_number"])
                bns_raw.append(s)

    # Extra hurt section if physical assault/hitting is mentioned
    if "assault" in matched_types and "323" not in seen_ipc:
        ipc_raw.append(
            {
                "section_number": "323",
                "act": "IPC",
                "description": "Voluntarily causing hurt",
                "relevance": "Physical hurt / beating reported",
            }
        )
        bns_raw.append(
            {
                "section_number": "115",
                "act": "BNS",
                "description": "Voluntarily causing hurt",
                "relevance": "BNS 2023 equivalent of IPC 323",
            }
        )

    phone_match = re.search(r"(\+?\d{10,13})", complaint_text)

    # Spoken & written time: "10:30 p.m.", "10.30 pm", "10 p.m.", "10 30 baje", "raat 10 baje"
    time_match = re.search(
        r"\b(\d{1,2}(?:[:.\s]\d{2})?\s*(?:a\.?m\.?|p\.?m\.?|baje))(?=\s|$|[,;.])"
        r"|(?:(?:raat|subah|shaam|dopahar)\s+(?:ko\s+)?\d{1,2}(?::\d{2})?(?:\s*baje)?)",
        lower,
    )
    if not time_match:
        time_match = re.search(r"\b(?:at\s+(\d{1,2}:\d{2}))\b", lower)
    extracted_time = None
    if time_match:
        extracted_time = (time_match.group(1) or time_match.group(0)).strip()

    # Spoken & written dates: "25th December 2026", "December 25", "25/12/2026", "kal", "yesterday"
    months = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    date_match = re.search(
        rf"\b(\d{{1,2}}(?:st|nd|rd|th)?\s+{months}(?:\s*,?\s*\d{{2,4}})?|"
        rf"{months}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:\s*,?\s*\d{{2,4}})?|"
        rf"\d{{1,2}}[/-]\d{{1,2}}[/-]\d{{2,4}}|"
        rf"kal|aaj|parso|yesterday|today|last night)\b",
        lower,
    )
    extracted_date = date_match.group(1).strip() if date_match else None

    name_match = re.search(
        r"(?:mera naam|my name is|i am|this is)\s+([A-Za-z]+(?:\s+[A-Za-z]+)?)",
        complaint_text,
        re.I,
    )

    # Spoken & written locations (case-insensitive for Whisper output)
    loc_match = re.search(
        r"(?:([A-Za-z][A-Za-z0-9\s,.-]{2,45}?)\s+ke\s+paas|"
        r"(?:near|at|in|outside|location(?:\s+is)?|place(?:\s+is)?)\s+([A-Za-z0-9\s,.-]{3,50}))",
        complaint_text,
        re.I,
    )
    extracted_location = None
    if loc_match:
        raw_loc = (loc_match.group(1) or loc_match.group(2) or "").strip(" ,.")
        raw_loc = re.sub(r"^(?:baje|am|pm|a\.m\.|p\.m\.)\s+", "", raw_loc, flags=re.I)
        # Stop before time/date/verb clauses
        extracted_location = re.split(
            r"\b(?:by|do|two|someone|my|mera|around|at\s+\d|on\s+\d|yesterday|today|kal|aaj|and\s+someone|where)\b",
            raw_loc,
            maxsplit=1,
            flags=re.I,
        )[0].strip(" ,.")
        if len(extracted_location) < 3:
            extracted_location = None

    lang = (
        "hinglish"
        if any(w in lower for w in ["mera", "mero", "kal", "raat", "baje", "ke paas", "ladko", "maara", "bhi"])
        else "en"
    )
    if any("\u0900" <= ch <= "\u097f" for ch in complaint_text):
        lang = "hi"

    missing = []
    if not name_match:
        missing.append("complainant_name")
    if not date_match:
        missing.append("incident_date")
    if not extracted_time:
        missing.append("incident_time")
    if not extracted_location:
        missing.append("incident_location")

    return ExtractedFIRData(
        complainant_name=name_match.group(1).strip() if name_match else None,
        complainant_phone=phone_match.group(1) if phone_match else None,
        incident_type=incident_type,
        incident_date=extracted_date,
        incident_time=extracted_time,
        incident_location=extracted_location or None,
        incident_description=complaint_text.strip(),
        ipc_sections=_enrich_punishments(ipc_raw),
        bns_sections=_enrich_punishments(bns_raw),
        recommended_sections_reasoning=(
            "Rule-based local extraction used (set OPENROUTER_API_KEY in .env for full AI extraction)."
        ),
        confidence_score=0.75 if (ipc_raw and extracted_location) else (0.65 if ipc_raw else 0.4),
        missing_fields=missing,
        language_detected=lang,
    )


async def extract_fir_details(complaint_text: str) -> ExtractedFIRData:
    """
    Send complaint text to OpenRouter LLM and return structured FIR data.
    Model is controlled by OPENROUTER_LLM_MODEL in .env.
    Falls back to rule-based section mapping if LLM omits legal sections
    or if OPENROUTER_API_KEY is not configured.
    """
    client = _get_client()
    if getattr(client, "api_key", None) in ("", "sk-or-placeholder", "sk-or-v1-..."):
        logger.warning("OPENROUTER_API_KEY not configured — using local rule-based fallback")
        return _local_fallback_extract(complaint_text)

    try:
        response = await client.chat.completions.create(
            model=settings.openrouter_llm_model,
            temperature=settings.openrouter_llm_temperature,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": USER_PROMPT_TEMPLATE.format(complaint_text=complaint_text)},
            ],
        )

        raw_content = response.choices[0].message.content or "{}"

        # Strip markdown code fences (some models wrap JSON in ```json ... ```)
        raw_content = raw_content.strip()
        if raw_content.startswith("```"):
            raw_content = raw_content.split("```")[1]
            if raw_content.startswith("json"):
                raw_content = raw_content[4:]
            raw_content = raw_content.strip()

        data: dict[str, Any] = json.loads(raw_content)

        logger.info(
            "OpenRouter extraction | model=%s | incident_type=%s | confidence=%.2f",
            settings.openrouter_llm_model,
            data.get("incident_type"),
            data.get("confidence_score", 0),
        )

    except json.JSONDecodeError as e:
        logger.error("Failed to parse OpenRouter JSON response: %s", e)
        data = {}
    except Exception as e:
        logger.error("OpenRouter extraction error: %s", e)
        raise

    ipc_raw = data.get("ipc_sections") or []
    bns_raw = data.get("bns_sections") or []

    if not ipc_raw and not bns_raw:
        ipc_raw, bns_raw = _apply_rule_based_sections(data.get("incident_type"))
        logger.info("Applied rule-based legal section fallback")

    return ExtractedFIRData(
        complainant_name=data.get("complainant_name"),
        complainant_phone=data.get("complainant_phone"),
        complainant_address=data.get("complainant_address"),
        incident_type=data.get("incident_type"),
        incident_date=data.get("incident_date"),
        incident_time=data.get("incident_time"),
        incident_location=data.get("incident_location"),
        incident_description=data.get("incident_description"),
        suspect_description=data.get("suspect_description"),
        suspect_name=data.get("suspect_name"),
        suspect_vehicle=data.get("suspect_vehicle"),
        evidence_description=data.get("evidence_description"),
        witnesses=data.get("witnesses") or [],
        ipc_sections=_enrich_punishments(ipc_raw),
        bns_sections=_enrich_punishments(bns_raw),
        recommended_sections_reasoning=data.get("recommended_sections_reasoning"),
        confidence_score=float(data.get("confidence_score") or 0.0),
        missing_fields=data.get("missing_fields") or [],
        language_detected=data.get("language_detected"),
    )
