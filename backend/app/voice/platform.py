"""Agora Conversational AI Engine (v2 REST) adapter. No provider credential is sent to a browser.

Agora runs the call (speech recognition, turn taking, the RTC and RTM channels). The thinking and the voice are ours:
- the LLM is `POST {voice_tool_url}/api/voice/llm/chat/completions` (OpenAI chat-completions protocol, streamed),
  where Claude answers with the employee-scoped voice tools (app/voice/brain.py);
- the speech is `POST {voice_tool_url}/api/voice/tts/audio/speech` (Agora's generic_http TTS: raw PCM, chunked),
  which streams Murf Falcon (app/voice/speech.py).
Agora's own Murf integration produced silent calls (no audio, no error), and the v3 Platform preview does not accept a
custom TTS destination, so the call runs on the v2 engine with both endpoints on this server. Both are authorised by the
session's signed, expiring credential (app/api/voice.py `_signed`), which Agora sends as `Authorization: Bearer ...`.
"""
from __future__ import annotations

import base64

import httpx
from agora_agent.agentkit.token import generate_client_token

AGENT_UID = "1002"
GREETING = "Hello. I can help with your onboarding, explain the code, and prepare follow-up work. What would you like to know?"
FAILURE = "Sorry, I could not answer that just now. Please try again, or ask in the Welcome Wave app."
TTS_SAMPLE_RATE = 16000


class AgoraError(RuntimeError):
    """Provider failure with a status code; never includes credentials or response bodies."""

    def __init__(self, method: str, status_code: int):
        self.status_code = status_code
        super().__init__(f"Agora {method}: HTTP {status_code}")


def _base(settings) -> str:
    return f"{settings.agora_api_base.rstrip('/')}/projects/{settings.agora_app_id}"


def _auth(settings) -> dict[str, str]:
    raw = f"{settings.agora_customer_id}:{settings.agora_customer_secret}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode(), "Content-Type": "application/json"}


def _request(settings, method: str, path: str, body: dict | None = None) -> dict:
    resp = httpx.request(method, _base(settings) + path, headers=_auth(settings), json=body, timeout=20.0)
    if resp.status_code >= 400:
        raise AgoraError(method, resp.status_code)
    return resp.json() if resp.content else {}


def client_token(settings, channel: str, uid: int | str) -> str:
    """An RTC + RTM token for one member of one channel."""
    return generate_client_token(settings.agora_app_id, settings.agora_app_certificate, channel, int(uid), token_expire=3600)


def join_body(settings, channel: str, employee_uid: int, credential: str, name: str) -> dict:
    """The v2 join request. `credential` is the session's signed token (no "Bearer " prefix): Agora sends it to both of
    our endpoints as a bearer token, and it is the only thing that lets them act for this employee."""
    origin = settings.voice_tool_url.rstrip("/")
    return {
        "name": name,
        "properties": {
            "channel": channel,
            "token": client_token(settings, channel, AGENT_UID),
            "agent_rtc_uid": AGENT_UID,
            "remote_rtc_uids": [str(employee_uid)],
            "idle_timeout": 180,
            "advanced_features": {"enable_rtm": True},  # transcripts reach the browser over RTM (Voice.tsx onMessage)
            "parameters": {"data_channel": "rtm"},
            "asr": {"language": settings.murf_locale},
            "llm": {
                "url": f"{origin}/api/voice/llm/chat/completions",
                "api_key": credential,
                "system_messages": [],  # the system prompt is ours, added server-side (app/voice/brain.py)
                "greeting_message": GREETING,
                "failure_message": FAILURE,
                "max_history": 20,
                "params": {"model": "welcome-wave-voice"},
            },
            "tts": {
                "vendor": "generic_http",
                "url": f"{origin}/api/voice/tts/audio/speech",
                "params": {"api_key": credential, "voice": settings.murf_voice_id,
                           "sample_rate": TTS_SAMPLE_RATE, "response_format": "pcm"},
            },
        },
    }


def start(settings, channel: str, employee_uid: int, credential: str, idempotency_key: str) -> str:
    body = join_body(settings, channel, employee_uid, credential, name="ww-" + idempotency_key)
    result = _request(settings, "POST", "/join", body)
    agent_id = result.get("agent_id")
    if not agent_id:
        raise RuntimeError("Agora join returned no agent id")
    return str(agent_id)


def status(settings, agent_id: str) -> str:
    """RUNNING while the call is live; STOPPED or FAILED once it has ended (anything else: still starting)."""
    try:
        state = str(_request(settings, "GET", f"/agents/{agent_id}").get("status", "unknown")).upper()
    except AgoraError as exc:
        if exc.status_code == 404:
            return "STOPPED"  # Agora removes agents once they have exited.
        raise
    return {"STOPPING": "RUNNING", "RECOVERING": "RUNNING"}.get(state, state)


def stop(settings, agent_id: str) -> None:
    try:
        _request(settings, "POST", f"/agents/{agent_id}/leave", {})
    except AgoraError as exc:
        if exc.status_code != 404:
            raise
        # A repeated leave, or an agent that exited while the request was in flight,
        # has already reached the requested state.
