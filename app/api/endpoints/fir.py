"""
app/api/endpoints/fir.py
------------------------
REST API endpoints for FIR management:
  - Generate FIR from text (direct API call, no WhatsApp)
  - Retrieve a FIR by ID
  - List FIRs for a phone number
"""

import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, normalize_phone
from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.session import get_db
from app.models.complaint import Complaint, ComplaintStatus, MessageType
from app.models.fir import FIR
from app.schemas.fir import FIRResponse, GenerateFIRRequest
from app.services import fir_extractor, speech_to_text
from app.services import location as location_svc
from app.services.pdf_generator import generate_fir_pdf

router = APIRouter()
logger = get_logger(__name__)


async def _get_owned_fir(
    fir_id: uuid.UUID,
    current_user: str,
    db: AsyncSession,
) -> tuple[FIR, Complaint]:
    result = await db.execute(
        select(FIR, Complaint)
        .join(Complaint, FIR.complaint_id == Complaint.id)
        .where(FIR.id == fir_id)
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="FIR not found")
    fir, complaint = row
    if normalize_phone(complaint.whatsapp_number) != normalize_phone(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this FIR.",
        )
    return fir, complaint


@router.post(
    "/fir/generate",
    response_model=FIRResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Generate a structured FIR from complaint text",
)
async def generate_fir(
    body: GenerateFIRRequest,
    current_user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FIR:
    """
    Accepts a complaint text and returns a structured FIR JSON
    owned by the authenticated user.
    """
    complaint = Complaint(
        whatsapp_number=normalize_phone(current_user),
        message_sid=f"API-{uuid.uuid4().hex[:16].upper()}",
        message_type=MessageType.TEXT,
        raw_text=body.text,
        status=ComplaintStatus.PROCESSING,
        detected_language=body.language,
    )
    db.add(complaint)
    await db.flush()

    try:
        extracted = await fir_extractor.extract_fir_details(body.text)
    except Exception as e:
        complaint.status = ComplaintStatus.FAILED
        complaint.error_message = str(e)
        await db.flush()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"AI extraction failed: {e}",
        )

    station_info = None
    if body.latitude is not None and body.longitude is not None:
        station_info = await location_svc.find_nearest_police_station(
            body.latitude, body.longitude
        )

    fir = FIR(
        complaint_id=complaint.id,
        complainant_name=extracted.complainant_name,
        complainant_phone=extracted.complainant_phone or normalize_phone(current_user),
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
        language_of_complaint=extracted.language_detected or body.language,
        user_latitude=body.latitude,
        user_longitude=body.longitude,
        nearest_police_station=station_info["name"] if station_info else None,
        police_station_address=station_info["address"] if station_info else None,
        police_station_phone=station_info["phone"] if station_info else None,
        raw_extraction=extracted.model_dump(),
    )
    db.add(fir)
    complaint.status = ComplaintStatus.DRAFT_READY
    await db.flush()

    logger.info("FIR generated via API: id=%s type=%s", fir.id, fir.incident_type)
    return fir


@router.get(
    "/fir/{fir_id}",
    response_model=FIRResponse,
    summary="Retrieve a FIR by ID",
)
async def get_fir(
    fir_id: uuid.UUID,
    current_user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FIR:
    fir, _ = await _get_owned_fir(fir_id, current_user, db)
    return fir


@router.get(
    "/fir",
    response_model=list[FIRResponse],
    summary="List FIRs belonging to the authenticated user",
)
async def list_firs(
    limit: int = Query(default=20, le=50),
    offset: int = Query(default=0, ge=0),
    current_user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[FIR]:
    norm = normalize_phone(current_user)
    stmt = (
        select(FIR)
        .join(Complaint)
        .where(Complaint.whatsapp_number == norm)
        .order_by(FIR.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.get(
    "/fir/{fir_id}/pdf",
    summary="Download structured FIR draft as a printable PDF",
)
async def download_fir_pdf(
    fir_id: uuid.UUID,
    current_user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    fir, _ = await _get_owned_fir(fir_id, current_user, db)
    pdf_bytes = generate_fir_pdf(fir)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="FIR_{fir.id}.pdf"'
        },
    )


@router.post(
    "/fir/{fir_id}/confirm",
    summary="Confirm and submit a draft FIR",
)
async def confirm_fir(
    fir_id: uuid.UUID,
    current_user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    fir, complaint = await _get_owned_fir(fir_id, current_user, db)
    complaint.status = ComplaintStatus.SUBMITTED
    await db.flush()
    return {"fir_id": str(fir.id), "status": "submitted"}


@router.get(
    "/fir/{fir_id}/legal-sections",
    summary="Get suggested IPC/BNS sections for a FIR",
)
async def get_legal_sections(
    fir_id: uuid.UUID,
    current_user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    fir, _ = await _get_owned_fir(fir_id, current_user, db)
    return {
        "fir_id": str(fir.id),
        "incident_type": fir.incident_type,
        "ipc_sections": fir.ipc_sections or [],
        "bns_sections": fir.bns_sections or [],
        "reasoning": fir.recommended_sections_reasoning,
    }


@router.post(
    "/fir/transcribe",
    summary="Transcribe an uploaded or recorded audio clip",
)
async def transcribe_audio_upload(
    file: UploadFile = File(...),
    current_user: str = Depends(get_current_user),
) -> dict:
    """Transcribe recorded browser audio or uploaded voice note via Whisper."""
    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio file")

    settings = get_settings()
    if not settings.openai_api_key or settings.openai_api_key in ("placeholder", "sk-..."):
        return {
            "transcribed": False,
            "text": "",
            "language": None,
            "detail": "Audio recorded! Set OPENAI_API_KEY in .env for automatic Whisper transcription.",
        }

    text, lang = await speech_to_text.transcribe_audio(
        audio_bytes=audio_bytes,
        content_type=file.content_type or "audio/webm",
    )
    return {
        "transcribed": True,
        "text": text,
        "language": lang,
    }


@router.post(
    "/fir/from-audio",
    response_model=FIRResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Transcribe audio (or use browser transcript), track GPS location, and file structured FIR",
)
async def generate_fir_from_audio(
    file: UploadFile = File(...),
    transcript: str = Form(default=""),
    latitude: float | None = Form(default=None),
    longitude: float | None = Form(default=None),
    language: str | None = Form(default=None),
    current_user: str = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FIR:
    """
    End-to-end voice-first FIR filing:
    1. Transcribe uploaded/recorded audio via Whisper (if OPENAI_API_KEY is set)
       or use browser speech transcript fallback.
    2. Extract structured FIR details + IPC/BNS sections + punishments.
    3. Resolve nearest police station from GPS or extracted text location.
    4. Persist Complaint + FIR owned by the authenticated user.
    """
    audio_bytes = await file.read()
    settings = get_settings()
    final_text = transcript.strip()
    detected_lang = language

    if (
        audio_bytes
        and settings.openai_api_key
        and settings.openai_api_key not in ("placeholder", "sk-...")
    ):
        try:
            whisper_text, whisper_lang = await speech_to_text.transcribe_audio(
                audio_bytes=audio_bytes,
                content_type=file.content_type or "audio/webm",
            )
            if whisper_text.strip():
                final_text = whisper_text.strip()
                detected_lang = detected_lang or whisper_lang
        except Exception as e:
            logger.warning("Whisper transcription failed, using transcript fallback: %s", e)

    if len(final_text) < 5:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Could not transcribe audio automatically. Set OPENAI_API_KEY in .env for Whisper, or speak/type in Chrome/Edge.",
        )

    norm_phone = normalize_phone(current_user)
    complaint = Complaint(
        whatsapp_number=norm_phone,
        message_sid=f"VOICE-{uuid.uuid4().hex[:16].upper()}",
        message_type=MessageType.AUDIO,
        raw_text=final_text,
        transcribed_text=final_text,
        detected_language=detected_lang,
        status=ComplaintStatus.PROCESSING,
    )
    db.add(complaint)
    await db.flush()

    extracted = await fir_extractor.extract_fir_details(final_text)

    station_info = None
    if latitude is not None and longitude is not None:
        station_info = await location_svc.find_nearest_police_station(latitude, longitude)
    elif extracted.incident_location:
        station_info = await location_svc.find_police_station_by_text(extracted.incident_location)

    fir = FIR(
        complaint_id=complaint.id,
        complainant_name=extracted.complainant_name,
        complainant_phone=extracted.complainant_phone or norm_phone,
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
        language_of_complaint=extracted.language_detected or detected_lang,
        user_latitude=latitude,
        user_longitude=longitude,
        nearest_police_station=station_info["name"] if station_info else None,
        police_station_address=station_info["address"] if station_info else None,
        police_station_phone=station_info["phone"] if station_info else None,
        raw_extraction=extracted.model_dump(),
    )
    db.add(fir)
    complaint.status = ComplaintStatus.DRAFT_READY
    await db.flush()
    return fir
