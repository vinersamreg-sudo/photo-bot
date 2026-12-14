"""Restricted Gemini Omni egress behind the existing private mTLS listener."""

import base64
import binascii
import json
import re
import sqlite3
import time
from contextlib import closing

import httpx

from app.ai_diagnostics import Trace
from app.ai_refusals import VIDEO_BLOCKS, gemini_block, refusal_reason
from app.video_profiles import PROFILES

MODEL = "gemini-omni-1.2-flash"
VIDEO_METADATA = f"/v1/video/models/{MODEL}"
VIDEO_GENERATE = "/v1/video/interactions"
UPSTREAM_ORIGIN = "https://generativelanguage.googleapis.com"
UPSTREAM_METADATA = f"{UPSTREAM_ORIGIN}/v1beta/models/{MODEL}"
UPSTREAM_GENERATE = f"{UPSTREAM_ORIGIN}/v1beta/interactions"
OPERATION_ID = re.compile(r"[a-f0-9]{32}")
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_REQUEST = 12 * 1024 * 1024
MAX_RESPONSE = 48 * 1024 * 1024
MAX_METADATA = 64 * 1024
MAX_ERROR = 16 * 1024
PROVIDER_TIMEOUT = 300.0
REJECTIONS = {400, 401, 402, 403, 404, 429}
# Closed wire vocabulary including the original generic response.
BLOCKED_REPLIES = {code: ('{"code":"' + code + '"}').encode("ascii") for code in VIDEO_BLOCKS}
BLOCKED_CODES = {wire: code for code, wire in BLOCKED_REPLIES.items()}
MACHINE_CODE = re.compile(r"(?=.{1,63}\Z)(?:[A-Z][A-Z0-9_]*|[a-z][a-z0-9]*_[a-z0-9_]+)")
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
RPC_TYPE = re.compile(r"type\.googleapis\.com/google\.rpc\.[A-Z][A-Za-z]{1,39}")
SAFE_FIELDS = {"model", "input", "input.type", "input.mime_type", "input.data", "input.text",
               "response_format", "response_format.type", "response_format.aspect_ratio",
               "response_format.resolution", "response_format.duration", "store", "generation_config",
               "generation_config.max_output_tokens", "generation_config.thinking_level"}
SAFE_DOMAINS = {"googleapis.com", "generativelanguage.googleapis.com", "google.ai.generativelanguage"}
# Google's diagnostic prose can interpolate user data. Preserve technical wording
# only; unrecognized text is not safe even when it contains no email or number.
DIAGNOSTIC_WORDS = frozenset("""
    a about accepts access adult allowed an api argument arguments aspect audio authentication
    available base64 be billing block blocked body by bytes can cannot capability client
    configuration contains content convert could credentials data decode decoded dimension dimensions
    age child children depicting containing detect detected generate generating minor minors people
    person persons recognizable real regional restrictions country countries eea
    disabled does duration empty enabled endpoint error exceed exceeded expected field fields
    file for format found from generation given greater has have height image images in
    gemini incompatible input inputs invalid is jpeg jpg json key less limit location malformed
    match media mime mime_type missing model models must name no not of on only omni operation options
    or order out output parameter parameters payload permission pixel pixels png policy
    precondition prohibited provided quota range ratio reached region rejected request required
    resolution resource response response_format restricted restrictive safety seconds service shape size
    store submit support supported text than the this to token tokens too triggers type
    unauthorized unexpected unknown unrecognized unsupported use value values video was
    webp were width with without you your aspect_ratio generation_config max_output_tokens
    thinking_level invalid_argument failed_precondition permission_denied resource_exhausted
""".split())
PRIVATE_TEXT = re.compile(
    r"(?i)\b(?:https?://|data:|gs://|s3://|file:|bearer\s+|basic\s+)\S+"
    r"|[^\s,;]+@[^\s,;]+|[\"\x60][^\"\x60\n]*[\"\x60]|(?<!\w)'[^'\n]*'"
    r"|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b|\S*[A-Za-z0-9+/=_-]{24,}\S*"
)
PROSE_TOKEN = re.compile(r"[A-Za-z_][A-Za-z_0-9]*|\s+|[.,:;!?()]|[^\s.,:;!?()]+")
REDACTED = "[redacted]"
FORMATS = tuple({"type": "video", "aspect_ratio": p.request_ratio,
                 "resolution": p.request_resolution, "duration": f"{p.seconds}s"}
                for p in PROFILES.values())


def _client(timeout):
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
                        follow_redirects=False, trust_env=False,
                        transport=httpx.HTTPTransport(retries=0, trust_env=False))


def bounded_body(response, limit, *, deadline=None):
    body = bytearray()
    for chunk in response.iter_bytes():
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError
        if len(body) + len(chunk) > limit:
            raise ValueError("video response too large")
        body.extend(chunk)
    return bytes(body)


def _safe_rejection(response, deadline, *, key, payload):
    """Project Google errors to bounded, redacted diagnostic data (never return it to MAX)."""
    prompt = payload["input"][1]["text"]
    sent_tokens = frozenset(re.findall(r"[A-Za-z0-9_-]+", prompt.casefold()))
    source = payload["input"][0]["data"]

    def private(value):
        return (value.casefold() in sent_tokens or value == key
                or len(key) >= 8 and key in value
                or len(value) >= 12 and value in source
                or re.match(r"(?i)(?:AIza[A-Za-z0-9_-]{20,}|sk[-_]|gh[pousr]_)", value))

    def machine(value, pattern=MACHINE_CODE):
        return value if isinstance(value, str) and pattern.fullmatch(value) and not private(value) else None

    def prose(value, limit):
        if not isinstance(value, str) or not value:
            return None
        # A copied prompt or credential must not survive even if made up of technical words.
        for sensitive in (prompt, key):
            if sensitive:
                value = re.sub(r"(?<!\w)" + re.escape(sensitive) + r"(?!\w)", "\x00",
                               value, flags=re.IGNORECASE)
        value = PRIVATE_TEXT.sub("\x00", value)
        parts = []
        for token in PROSE_TOKEN.findall(value[:2048]):
            if token.isspace():
                parts.append(" ")
            elif token.lower() in DIAGNOSTIC_WORDS or token in ".,:;!?()":
                parts.append(token)
            elif not parts or parts[-1] != REDACTED:
                parts.append(REDACTED)
        result = re.sub(r"(?:\[redacted\]\s*){2,}", REDACTED + " ", "".join(parts)).strip()
        return result if len(result) <= limit else result[:limit].rsplit(" ", 1)[0] + " ..."

    def field_path(value):
        if not isinstance(value, str) or len(value) > 80:
            return None
        return value if re.sub(r"\[\d{1,2}\]", "", value) in SAFE_FIELDS else None

    headers = ("x-goog-request-id", "x-google-request-id", "x-request-id")
    request_id = next((rid for h in headers if (rid := machine(response.headers.get(h), REQUEST_ID))), None)
    diagnostic = {
        "gemini_code": "-", "gemini_error_code": None, "gemini_reason": "-", "gemini_fields": "-",
        "gemini_message": None, "gemini_details": [], "gemini_request_id": request_id,
    }
    try:
        body = json.loads(bounded_body(response, MAX_ERROR, deadline=deadline))
        error = body.get("error")
        if not isinstance(error, dict):
            return diagnostic, None
    except (httpx.HTTPError, ValueError, TimeoutError, TypeError, AttributeError, RecursionError):
        return diagnostic, None

    code = error.get("code")
    code = code if type(code) is int and 0 <= code <= 999 else machine(code)
    diagnostic.update(gemini_code=machine(error.get("status")) or code or "-",
                      gemini_error_code=code, gemini_message=prose(error.get("message"), 512))
    fields, reasons = set(), set()
    details = error.get("details")
    for item in details[:8] if isinstance(details, list) else ():
        if not isinstance(item, dict):
            continue
        detail = {}
        kind = machine(item.get("@type"), RPC_TYPE)
        if kind:
            detail["@type"] = kind
        if kind == "type.googleapis.com/google.rpc.RequestInfo" and not diagnostic["gemini_request_id"]:
            diagnostic["gemini_request_id"] = machine(item.get("requestId"), REQUEST_ID)
        if reason := machine(item.get("reason")):
            detail["reason"] = reason
            reasons.add(reason)
        if isinstance(item.get("domain"), str) and item["domain"] in SAFE_DOMAINS:
            detail["domain"] = item["domain"]
        for label in ("message", "description"):
            if value := prose(item.get(label), 160):
                detail[label] = value
        if kind == "type.googleapis.com/google.rpc.RetryInfo":
            delay = item.get("retryDelay")
            if isinstance(delay, str) and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,9})?s", delay):
                detail["retryDelay"] = delay
        # Do not log ErrorInfo metadata, subjects, serving data, URLs or unknown
        # fields: those can contain entire prompts, identities or file payloads.
        for bucket in ("fieldViolations", "violations"):
            entries = item.get(bucket)
            if not isinstance(entries, list):
                continue
            safe_entries = []
            for entry in entries[:6]:
                if not isinstance(entry, dict):
                    continue
                safe = {}
                if field := field_path(entry.get("field")):
                    safe["field"] = field
                    fields.add(re.sub(r"\[\d+\]", "", field))
                if description := prose(entry.get("description"), 160):
                    safe["description"] = description
                if reason := machine(entry.get("reason")):
                    safe["reason"] = reason
                if safe:
                    safe_entries.append(safe)
            if safe_entries:
                detail[bucket] = safe_entries
        if detail:
            logged = diagnostic["gemini_details"]
            if len(json.dumps([*logged, detail], ensure_ascii=True)) > 1800:
                diagnostic["gemini_details_truncated"] = True
            else:
                logged.append(detail)
    diagnostic.update(gemini_reason=",".join(sorted(reasons))[:255] or "-",
                      gemini_fields=",".join(sorted(fields))[:255] or "-")
    blocked = None
    if response.status_code == 400 and (code := gemini_block(error)):
        reason = refusal_reason(error, prompt)
        blocked = BLOCKED_REPLIES[f"{code}_{reason}" if reason else code]
    return diagnostic, blocked


def _payload(raw):
    data = json.loads(raw)
    if (not isinstance(data, dict) or set(data) != {"model", "store", "input", "response_format"}
            or data["model"] != MODEL or data["store"] is not False
            or data["response_format"] not in FORMATS):
        raise ValueError
    inputs = data["input"]
    if not isinstance(inputs, list) or len(inputs) != 2:
        raise ValueError
    source, prompt = inputs
    if (not isinstance(source, dict) or set(source) != {"type", "mime_type", "data"}
            or source["type"] != "image" or source["mime_type"] != "image/jpeg"
            or not isinstance(source["data"], str)
            or len(source["data"]) > 4 * ((MAX_IMAGE_BYTES + 2) // 3)
            or not isinstance(prompt, dict) or set(prompt) != {"type", "text"}
            or prompt["type"] != "text" or not isinstance(prompt["text"], str)
            or not 0 < len(prompt["text"]) <= 4096):
        raise ValueError
    image = base64.b64decode(source["data"], validate=True)
    if not (4 <= len(image) <= MAX_IMAGE_BYTES and image[:2] == b"\xff\xd8" and image[-2:] == b"\xff\xd9"):
        raise ValueError
    return data


class VideoGateway:
    def __init__(self, key, *, state=None, client_factory=_client):
        # Includes authorization keys containing a period; don't permit control characters.
        if not key or not all(0x21 <= ord(ch) <= 0x7e for ch in key):
            raise ValueError("Missing or invalid Gemini Video credential")
        self._key = key
        self._state = state
        self._client = client_factory
        if state is not None:
            with closing(sqlite3.connect(state, timeout=2)) as conn, conn:
                conn.execute("CREATE TABLE IF NOT EXISTS gemini_video_operation (id TEXT PRIMARY KEY)")

    @property
    def generation_enabled(self):
        return self._state is not None

    def _fetch(self, method, url, timeout, limit, *, operation=None, **kwargs):
        started = time.monotonic()
        deadline = started + timeout
        trace = Trace(None, "hetzner_gateway", started=started) if operation else None
        with self._client(timeout) as client:
            with client.stream(method, url, headers={"x-goog-api-key": self._key,
                                                     "Accept-Encoding": "identity"}, **kwargs) as reply:
                if reply.status_code != 200:
                    if trace:
                        error_fields, blocked = _safe_rejection(reply, deadline, key=self._key, payload=kwargs["json"])
                        trace.emit("gemini_video_upstream", "rejected", http_status=reply.status_code,
                                   gemini_operation_id=operation, **error_fields)
                        if blocked is not None:
                            return 400, blocked
                    return reply.status_code if reply.status_code in REJECTIONS else 502, b"{}"
                raw = bounded_body(reply, limit, deadline=deadline)
                if trace:
                    trace.emit("gemini_video_upstream", "received", http_status=200, gemini_operation_id=operation)
                return 200, raw

    def metadata(self):
        try:
            status, body = self._fetch("GET", UPSTREAM_METADATA, 10.0, MAX_METADATA)
            if status != 200:
                return status, b"{}"
            if json.loads(body)["name"] != f"models/{MODEL}":
                return 502, b"{}"
            return 200, json.dumps({"name": f"models/{MODEL}"}).encode("ascii")
        except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, RecursionError):
            return 502, b"{}"

    def generate(self, operation, raw):
        if not self.generation_enabled:
            return 403, b"{}"
        if not OPERATION_ID.fullmatch(operation):
            return 400, b"{}"
        try:
            payload = _payload(raw)
        except (ValueError, RecursionError, binascii.Error):
            return 400, b"{}"
        try:
            # Commit before the call; replay after a crash or lost response may not call Google.
            with closing(sqlite3.connect(self._state, timeout=2)) as conn, conn:
                if not conn.execute("INSERT OR IGNORE INTO gemini_video_operation VALUES (?)",
                                    (operation,)).rowcount:
                    return 409, b"{}"
            return self._fetch("POST", UPSTREAM_GENERATE, PROVIDER_TIMEOUT, MAX_RESPONSE, operation=operation, json=payload)
        except (httpx.HTTPError, OSError, ValueError, sqlite3.Error) as error:
            Trace(None, "hetzner_gateway").emit("gemini_video", "internal_or_transport",
                                               gemini_operation_id=operation, exception_class=type(error).__name__)
            return 502, b"{}"
