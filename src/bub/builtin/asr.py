from __future__ import annotations

import asyncio
import tempfile
from dataclasses import dataclass
from pathlib import Path

from loguru import logger


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    language: str | None = None


async def transcribe_ogg_opus_bytes(
    audio_bytes: bytes,
    *,
    model_size: str = "small",
    language: str | None = None,
) -> TranscriptionResult:
    """Transcribe Telegram voice messages (usually OGG/OPUS bytes) into text.

    This function converts the bytes to WAV via ffmpeg, then runs faster-whisper.

    Notes:
      - Requires `ffmpeg` available on PATH.
      - Requires `faster-whisper` installed.
      - Runs CPU by default.
    """

    # Heavy imports deferred so Bub can run without ASR deps.
    try:
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(
            "ASR requested but faster-whisper is not installed. Install with: uv add faster-whisper"
        ) from exc

    with tempfile.TemporaryDirectory(prefix="bub_asr_") as tmp:
        ogg_path = Path(tmp) / "voice.ogg"
        wav_path = Path(tmp) / "voice.wav"
        ogg_path.write_bytes(audio_bytes)

        # Convert to 16k mono wav for consistent ASR.
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i",
            str(ogg_path),
            "-ac",
            "1",
            "-ar",
            "16000",
            str(wav_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg failed (code={proc.returncode}): {stderr.decode(errors='ignore')}")

        logger.debug("ASR: loading faster-whisper model size={} (first run may download weights)", model_size)
        model = WhisperModel(model_size, device="cpu", compute_type="int8")

        segments, info = model.transcribe(str(wav_path), language=language)
        text_parts: list[str] = []
        for seg in segments:
            if seg.text:
                text_parts.append(seg.text.strip())
        text = " ".join(p for p in text_parts if p).strip()
        return TranscriptionResult(text=text, language=getattr(info, "language", None))
