"""
app/services/speech_to_text.py
-------------------------------
Converts WhatsApp voice notes to text using OpenAI Whisper.
Handles download → transcription → language detection.
"""

import asyncio
import tempfile
from pathlib import Path

import httpx
from openai import AsyncOpenAI

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)
settings = get_settings()

_client: AsyncOpenAI | None = None
_local_model = None


def _get_openai_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=settings.openai_api_key)
    return _client


def _get_local_whisper():
    global _local_model
    if _local_model is None:
        from faster_whisper import WhisperModel

        model_size = "tiny" if settings.is_production else "small"
        logger.info("Loading local faster-whisper '%s' model...", model_size)
        _local_model = WhisperModel(model_size, device="cpu", compute_type="int8")
    return _local_model


def _decode_audio_to_16k_mono(file_path: str):
    """Decode any audio container (.webm/.ogg/.mp3/.wav) to 16kHz mono float32 numpy array via PyAV."""
    import av
    import numpy as np

    resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
    chunks: list[np.ndarray] = []
    with av.open(file_path) as container:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            return np.zeros(0, dtype=np.float32)
        for frame in container.decode(stream):
            for resampled in resampler.resample(frame):
                arr = resampled.to_ndarray()
                chunks.append(arr.reshape(-1))
        for resampled in resampler.resample(None):
            arr = resampled.to_ndarray()
            chunks.append(arr.reshape(-1))

    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32)


def _transcribe_local_sync(file_path: str, hint_language: str | None = None) -> tuple[str, str]:
    model = _get_local_whisper()
    audio_np = _decode_audio_to_16k_mono(file_path)
    if audio_np.size == 0:
        return "", "unknown"
    kwargs: dict = {
        "beam_size": 5,
        "vad_filter": True,
        "condition_on_previous_text": False,
        "initial_prompt": (
            "Indian citizen filing an FIR police complaint in English, Hindi, or Hinglish. "
            "Locations, dates, times, phone, bike, theft, robbery, assault, chori, maara, kal raat, baje, AM, PM."
        ),
    }
    if hint_language and hint_language in ("en", "hi"):
        kwargs["language"] = hint_language
    segments, info = model.transcribe(audio_np, **kwargs)
    text = " ".join(seg.text.strip() for seg in segments).strip()
    return text, getattr(info, "language", "unknown") or "unknown"


async def download_audio(url: str, twilio_sid: str, twilio_token: str) -> bytes:
    """
    Download an audio file from Twilio's media URL.
    Twilio requires HTTP Basic Auth even for media URLs.
    """
    async with httpx.AsyncClient(
        auth=(twilio_sid, twilio_token),
        timeout=30.0,
        follow_redirects=True,
    ) as client:
        response = await client.get(url)
        response.raise_for_status()

    size_mb = len(response.content) / (1024 * 1024)
    if size_mb > settings.max_audio_size_mb:
        raise ValueError(
            f"Audio file too large: {size_mb:.1f} MB "
            f"(max {settings.max_audio_size_mb} MB)"
        )

    logger.info("Downloaded audio: %.2f MB from %s", size_mb, url)
    return response.content


async def transcribe_audio(
    audio_bytes: bytes,
    content_type: str = "audio/ogg",
    hint_language: str | None = None,
) -> tuple[str, str]:
    """
    Transcribe audio bytes using OpenAI Whisper.

    Returns:
        (transcribed_text, detected_language_code)
    """
    # Map MIME types to file extensions Whisper accepts
    ext_map = {
        "audio/ogg": "ogg",
        "audio/mpeg": "mp3",
        "audio/mp4": "mp4",
        "audio/wav": "wav",
        "audio/webm": "webm",
        "audio/amr": "amr",
    }
    ext = ext_map.get(content_type.split(";")[0].strip(), "ogg")

    with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=True) as tmp:
        tmp.write(audio_bytes)
        tmp.flush()

        use_openai = (
            settings.openai_api_key
            and settings.openai_api_key not in ("placeholder", "sk-...")
        )
        if use_openai:
            with open(tmp.name, "rb") as audio_file:
                client = _get_openai_client()
                kwargs: dict = {
                    "model": settings.openai_whisper_model,
                    "file": audio_file,
                    "response_format": "verbose_json",
                }
                if hint_language:
                    kwargs["language"] = hint_language
                transcript = await client.audio.transcriptions.create(**kwargs)
            text = transcript.text.strip()
            language = getattr(transcript, "language", "unknown")
        else:
            text, language = await asyncio.to_thread(
                _transcribe_local_sync, tmp.name, hint_language
            )

    logger.info(
        "Transcription complete: %d chars, language=%s", len(text), language
    )
    return text, language


async def process_voice_message(
    audio_url: str,
    content_type: str,
) -> tuple[str, str]:
    """
    Full pipeline: download audio from Twilio → transcribe with Whisper.

    Returns:
        (transcribed_text, detected_language)
    """
    audio_bytes = await download_audio(
        url=audio_url,
        twilio_sid=settings.twilio_account_sid,
        twilio_token=settings.twilio_auth_token,
    )
    return await transcribe_audio(audio_bytes, content_type)
