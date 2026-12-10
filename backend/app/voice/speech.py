"""Murf Falcon speech, streamed as raw 16-bit mono PCM for Agora's generic_http TTS.

Agora asks for one sentence (or a few) at a time; Murf's streaming endpoint starts returning audio before the whole
sentence is synthesised. One pooled HTTP client keeps the TLS connection to Murf warm between sentences.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Iterator

import httpx

log = logging.getLogger("voice")
MURF_STREAM_URL = "https://global.api.murf.ai/v1/speech/stream"
_client: httpx.Client | None = None


def _http() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0),
                               limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=120))
    return _client


class SpeechError(RuntimeError):
    pass


def stream_pcm(settings, text: str, sample_rate: int) -> Iterator[bytes]:
    """Yield PCM audio for `text`. Raises SpeechError before the first byte if Murf refuses the request."""
    body = {"text": text, "voiceId": settings.murf_voice_id, "model": "FALCON", "format": "PCM",
            "sampleRate": sample_rate, "channelType": "MONO"}
    started = time.perf_counter()
    request = _http().build_request("POST", MURF_STREAM_URL, json=body,
                                    headers={"api-key": settings.murf_api_key, "Content-Type": "application/json"})
    response = _http().send(request, stream=True)
    if response.status_code >= 400:
        response.read()
        response.close()
        raise SpeechError(f"Murf HTTP {response.status_code}")

    def audio() -> Iterator[bytes]:
        first, total, header_checked = None, 0, False
        try:
            for chunk in response.iter_bytes(4096):
                if not header_checked:
                    header_checked = True
                    if chunk[:4] == b"RIFF":  # a WAV header is not audio: Agora wants bare PCM
                        chunk = chunk[44:]
                if not chunk:
                    continue
                if first is None:
                    first = time.perf_counter() - started
                total += len(chunk)
                yield chunk
        finally:
            response.close()
            log.info("voice speech", extra={"extra_fields": {"chars": len(text), "bytes": total,
                                                              "first_audio_ms": round(first * 1000) if first else None}})

    return audio()
