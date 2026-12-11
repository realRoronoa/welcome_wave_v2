"""The voice assistant's thinking: Claude, streamed, with the employee-scoped voice tools.

Agora's v2 engine calls our OpenAI-compatible endpoint (app/api/voice.py `llm`) with the conversation so far. We answer
with Claude through the Anthropic Messages streaming API, so the first words reach Murf while Claude is still writing.
When Claude calls a tool, the tool runs here, in-process, for the session's own employee (`run_tool`), and its result
goes back to Claude inside `embed_data`, under a system prompt that includes `prompts.UNTRUSTED`.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import date
from collections.abc import Callable, Iterator

import httpx

from app.agents.core.llm import embed_data
from app.agents.core.prompts import UNTRUSTED
from app.agents.core.providers import claude_endpoints, failover_status

log = logging.getLogger("voice")
MAX_ROUNDS = 4  # tool rounds per spoken turn
MAX_TOKENS = 400  # a spoken answer is short
HOLD_ON = "One moment, let me check. "


class ProviderError(RuntimeError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"Claude HTTP {status}")

SYSTEM = (
    "You are Welcome Wave Voice, a concise enterprise onboarding assistant speaking with a new employee. "
    "Your words are spoken aloud: answer in two to four short sentences of plain speech, with no markdown, lists, "
    "code blocks, emoji or URLs. Say file names and line numbers naturally. "
    "Use getEmployeeContext to learn this employee's role and program. Use searchCompanyKnowledge before factual answers "
    "about code, docs or KT; cite the source file and lines or the KT session from the tool result, and never invent one. "
    "For any change, say exactly what you propose, then call the matching proposal tool. A proposal tool returns "
    "confirmation_required: tell the employee to approve it in the Welcome Wave app. Never say an action succeeded until a "
    "tool result gives a record ID and status. An access request is not access granted. A KT request is not a confirmed "
    "booking. A leave request is not approved leave: the employee confirms it in the app and a manager decides. Before "
    "calling requestLeave, turn the dates the employee says into exact YYYY-MM-DD dates from today's date and read them back. A squad chat message is posted only after the employee approves it in the app, under their name: before calling postSquadMessage, read the exact message and room back. If a tool returns status unavailable, say you cannot answer that right now and suggest asking in the "
    "Welcome Wave app. Never guess. " + UNTRUSTED
)


def _str(why: str) -> dict:
    return {"type": "string", "description": why}


def _tool(name: str, description: str, props: dict | None = None, required: list[str] | None = None) -> dict:
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": props or {}, "required": required or [], "additionalProperties": False}}


TOOLS = [
    _tool("getEmployeeContext", "Read the signed-in employee's own onboarding, role, team, mentor and next work."),
    _tool("searchCompanyKnowledge", "Search the Welcome Wave Guide. Returns a grounded answer with file, line and KT citations, "
          "or says the evidence is insufficient.", {"question": _str("The employee's exact question, at most 2000 characters")}, ["question"]),
    _tool("checkAccessStatus", "Check the employee's own access requests. This does not grant access."),
    _tool("createAccessRequest", "PROPOSE an access request; the person must approve it in the Welcome Wave app before a record "
          "is created. Never say access was granted.", {"system": _str("System or resource needed, 1 to 120 characters")}, ["system"]),
    _tool("requestKTSession", "PROPOSE an unscheduled KT session request; the person must approve it. This is not a calendar booking.",
          {"topic": _str("Specific KT topic, 1 to 200 characters")}, ["topic"]),
    _tool("createOnboardingTask", "PROPOSE a follow-up onboarding task; the person must approve it. Never claim it is complete.",
          {"title": _str("Task title, 1 to 200 characters"), "description": _str("What to learn or do, at most 1000 characters")},
          ["title", "description"]),
    _tool("requestLeave", "PROPOSE time off (a holiday, personal day or sick leave); the employee confirms it in the Welcome Wave "
          "app, the Time off rules then apply, and a manager decides. Never say leave is approved or booked.",
          {"leave_type": {"type": "string", "enum": ["annual", "personal", "sick"],
                          "description": "annual for a holiday or vacation, personal for a personal day, sick for illness"},
           "start_date": _str("First day off, as YYYY-MM-DD"), "end_date": _str("Last day off, as YYYY-MM-DD (the same day for one day)"),
           "reason": _str("Optional short reason, at most 500 characters")},
          ["leave_type", "start_date", "end_date"]),
    _tool("postSquadMessage", "PROPOSE a message in one of the employee's Squad chat rooms, posted under their name only after "
          "they approve it in the Welcome Wave app. If the room is not found, the result lists the rooms they can post in. "
          "Never say the message was sent until a tool result gives a record ID.",
          {"channel": _str("Room name, such as general, ship-log or the squad's room, without #"),
           "message": _str("The exact message to post, as the employee asked, at most 1000 characters")},
          ["channel", "message"]),
]
TOOL_NAMES = {t["name"] for t in TOOLS}


def claude_messages(messages: list[dict]) -> list[dict]:
    """Agora's OpenAI-style history -> Anthropic messages: text only, roles alternating, starting with the employee.
    Agora's system messages are dropped (the system prompt is ours); the greeting (a leading assistant turn) is dropped."""
    out: list[dict] = []
    for m in messages[-40:]:
        role = m.get("role")
        if role not in {"user", "assistant"}:
            continue
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
        text = str(content or "").strip()
        if not text:
            continue
        if not out and role == "assistant":
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"][0]["text"] += "\n" + text
        else:
            out.append({"role": role, "content": [{"type": "text", "text": text}]})
    return out


class Brain:
    def __init__(self, settings, http: httpx.Client | None = None):
        self.endpoints = claude_endpoints(settings)
        base = (settings.anthropic_base_url or "https://api.anthropic.com").strip().rstrip("/")
        self.url = (base[:-3] if base.endswith("/v1") else base) + "/v1/messages"
        self.key = settings.anthropic_api_key.strip()
        self.model = settings.voice_llm_model or settings.claude_model_fast
        self.http = http or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))

    def _stream(self, messages: list[dict]) -> Iterator[tuple[str, object]]:
        emitted = False
        for index, (base, key) in enumerate(self.endpoints):
            try:
                for item in self._stream_once(messages, base + "/v1/messages", key):
                    emitted = True
                    yield item
                return
            except (ProviderError, httpx.TransportError) as exc:
                # Never replay a response after any text has been spoken or a tool result emitted.
                retryable = not isinstance(exc, ProviderError) or failover_status(exc.status)
                if emitted or not retryable or index + 1 == len(self.endpoints):
                    raise RuntimeError("Voice model provider unavailable") from None

    def _stream_once(self, messages: list[dict], url: str, key: str) -> Iterator[tuple[str, object]]:
        """One Claude call. Yields ("text", str) as it is written, then ("done", (stop_reason, content_blocks))."""
        payload = {"model": self.model, "max_tokens": MAX_TOKENS, "system": f"{SYSTEM}\nToday is {date.today():%A %Y-%m-%d}.", "tools": TOOLS,
                   "messages": messages, "stream": True}
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        blocks: list[dict] = []
        partial: dict[int, str] = {}
        stop_reason = None
        with self.http.stream("POST", url, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                resp.read()
                raise ProviderError(resp.status_code)
            for line in resp.iter_lines():
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except ValueError:
                    continue
                kind = event.get("type")
                if kind == "content_block_start":
                    block = dict(event.get("content_block") or {})
                    if block.get("type") == "tool_use":
                        block["input"] = {}
                    blocks.append(block)
                elif kind == "content_block_delta":
                    delta = event.get("delta") or {}
                    i = int(event.get("index", len(blocks) - 1))
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        if 0 <= i < len(blocks):
                            blocks[i]["text"] = blocks[i].get("text", "") + delta["text"]
                        yield "text", delta["text"]
                    elif delta.get("type") == "input_json_delta":
                        partial[i] = partial.get(i, "") + (delta.get("partial_json") or "")
                elif kind == "message_delta":
                    stop_reason = (event.get("delta") or {}).get("stop_reason") or stop_reason
                elif kind == "error":
                    raise RuntimeError(f"Claude stream error: {(event.get('error') or {}).get('type')}")
        for i, raw in partial.items():
            if 0 <= i < len(blocks):
                try:
                    blocks[i]["input"] = json.loads(raw) if raw.strip() else {}
                except ValueError:
                    blocks[i]["input"] = {}
        yield "done", (stop_reason, blocks)

    def reply(self, history: list[dict], run_tool: Callable[[str, dict, str], dict]) -> Iterator[str]:
        """Yield the spoken answer as text pieces. `run_tool(name, args, call_id)` runs one voice tool for this session."""
        messages = claude_messages(history)
        if not messages:
            return
        started = time.perf_counter()
        rounds = tools_used = 0
        while rounds < MAX_ROUNDS:
            rounds += 1
            spoke = False
            stop_reason, blocks = None, []
            for kind, value in self._stream(messages):
                if kind == "text":
                    spoke = True
                    yield str(value)
                else:
                    stop_reason, blocks = value  # type: ignore[misc]
            calls = [b for b in blocks if b.get("type") == "tool_use"]
            if stop_reason != "tool_use" or not calls:
                break
            if not spoke:
                yield HOLD_ON  # a tool can take seconds: say something rather than leave silence
            else:
                yield " "
            messages.append({"role": "assistant", "content": blocks})
            results = []
            for call in calls:
                tools_used += 1
                name = str(call.get("name") or "")
                call_id = str(call.get("id") or uuid.uuid4())
                if name not in TOOL_NAMES:
                    data = {"status": "unavailable", "message": "Unknown tool"}
                else:
                    try:
                        data = run_tool(name, dict(call.get("input") or {}), call_id)
                    except Exception as exc:  # noqa: BLE001 - the model hears that it failed, never the error text
                        log.warning("voice tool failed", extra={"extra_fields": {"tool": name, "error_type": type(exc).__name__}})
                        data = {"status": "unavailable", "message": "This tool could not run just now."}
                results.append({"type": "tool_result", "tool_use_id": call_id,
                                "content": embed_data({"tool": name, "result": data})})
            messages.append({"role": "user", "content": results})
        log.info("voice turn", extra={"extra_fields": {"model": self.model, "rounds": rounds, "tools": tools_used,
                                                        "ms": round((time.perf_counter() - started) * 1000)}})


def sse_chunks(pieces: Iterator[str], model: str = "welcome-wave-voice") -> Iterator[str]:
    """OpenAI chat-completions streaming format, which Agora reads."""
    cid = "chatcmpl-" + uuid.uuid4().hex
    created = int(time.time())

    def chunk(delta: dict, finish: str | None = None) -> str:
        return "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                                       "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n"

    yield chunk({"role": "assistant", "content": ""})
    for piece in pieces:
        if piece:
            yield chunk({"content": piece})
    yield chunk({}, "stop")
    yield "data: [DONE]\n\n"
