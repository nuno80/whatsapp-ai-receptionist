import io
import logging
import os

import openai

logger = logging.getLogger(__name__)

WHISPER_TIMEOUT = float(os.environ.get("WHISPER_TIMEOUT", "30"))

_client: openai.OpenAI | None = None


def _get_client() -> openai.OpenAI:
    global _client
    if _client is None:
        _client = openai.OpenAI(api_key=os.environ["OPENAI_API_KEY"], timeout=WHISPER_TIMEOUT)
    return _client


def transcribe_audio(audio_bytes: bytes, mime_type: str = "audio/ogg", lang: str | None = None) -> str:
    """Transcribe audio bytes using OpenAI Whisper (auto-detects language when lang is None)."""
    base_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    ext_map = {
        "audio/ogg": "ogg",
        "audio/mpeg": "mp3",
        "audio/mp4": "m4a",
        "audio/wav": "wav",
        "audio/webm": "webm",
        "audio/aac": "aac",
    }
    ext = ext_map.get(base_mime, "ogg")
    file = io.BytesIO(audio_bytes)
    file.name = f"audio.{ext}"

    client = _get_client()
    kwargs = {"model": "whisper-1", "file": file}
    if lang:
        kwargs["language"] = lang

    transcript = client.audio.transcriptions.create(**kwargs)
    return transcript.text
