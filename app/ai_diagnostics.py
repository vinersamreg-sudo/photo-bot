"""Bounded, private AI operation diagnostics; never serialize raw exceptions or payloads."""
from __future__ import annotations

import http.client
import io
import json
import os
import re
import ssl
import stat
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from urllib.error import URLError

try:
    import fcntl
except ImportError:
    fcntl = None

from PIL import Image
from openai import OpenAIError

from app.domain import PolicyRejectedError, ProviderTimeoutError

OP_RE = re.compile(r"[0-9]{10}-[a-f0-9]{32}\Z")
REQUEST_RE = re.compile(r"req_[A-Za-z0-9]{8,96}\Z")
CODES = frozenset({
    "insufficient_quota", "rate_limit_exceeded", "server_error", "internal_error",
    "invalid_request_error", "invalid_image", "invalid_image_format", "image_too_large",
    "invalid_value", "unsupported_value", "unsupported_parameter", "missing_required_parameter",
    "content_policy_violation", "moderation_blocked", "model_not_found", "billing_hard_limit_reached",
})
USAGE = frozenset({"input_tokens", "output_tokens", "total_tokens", "text_tokens", "image_tokens",
                   "cached_tokens", "input_tokens_details", "output_tokens_details"})
MAX_LOG_BYTES = 2 * 1024**2
OBSERVED = ContextVar("ravuna_ai_observed", default=None)


def usage_fields(value, depth=0):
    if not isinstance(value, dict) or depth > 2:
        return {}
    return {k: usage_fields(v, depth + 1) if isinstance(v, dict) else v
            for k, v in value.items() if k in USAGE
            and (isinstance(v, dict) or type(v) is int and 0 <= v <= 10**9)}


def status_code(value):
    return value if type(value) is int and 100 <= value <= 599 else None


def upstream_fields(*, status=None, request_id=None, usage=None, code=None):
    return dict(http_status=status_code(status),
                openai_request_id=request_id if isinstance(request_id, str) and REQUEST_RE.fullmatch(request_id) else None,
                openai_code=(code if code in CODES else "other") if isinstance(code, str) and code else None,
                usage=usage_fields(usage))


def note_upstream(**fields):
    record = OBSERVED.get()
    if record is not None:
        try:
            record.update({k: v for k, v in upstream_fields(**fields).items() if v is not None and v != {}})
        except Exception:
            pass


def image_meta(content):
    result = {"bytes": len(content)}
    try:
        with Image.open(io.BytesIO(content)) as image:
            fmt = image.format
            if fmt in {"JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF", "HEIF", "AVIF"}:
                result.update(format=fmt, width=image.width, height=image.height)
    except Exception:
        pass  # The original decoder and validation still decide the request outcome.
    return result


def causes(exc):
    result = []
    while isinstance(exc, BaseException) and len(result) < 8 and all(exc is not x for x in result):
        result.append(exc)
        exc = exc.__cause__ or (exc.reason if isinstance(exc, URLError) else None) or exc.__context__
    return result


def fault(exc, hop, *, received=False, phase=None):
    chain = causes(exc)
    upstream = next((x for x in chain if isinstance(x, OpenAIError)), None)
    status = status_code(getattr(upstream, "status_code", None))
    code = getattr(upstream, "code", None)
    if not isinstance(code, str):
        code = None
    upstream_names = {type(x).__name__ for x in chain}
    evidence = upstream_fields(status=status, request_id=getattr(upstream, "request_id", None), code=code)
    evidence["exception_class"] = type(upstream or exc).__name__
    evidence["cause_class"] = type(chain[-1]).__name__
    if isinstance(exc, PolicyRejectedError):
        category = "policy"
    elif status == 429:
        category = "http_429"
    elif status and status >= 500:
        category = "http_5xx"
    elif status in (400, 413, 415, 422):
        category = "invalid_request"
    elif any(isinstance(x, ssl.SSLError) for x in chain):
        category = "tls_mtls" if hop != "hetzner_openai" else "upstream_connection"
    elif any(isinstance(x, (TimeoutError, ProviderTimeoutError)) for x in chain) or (
            upstream_names & {"APITimeoutError", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout"}):
        category = "timeout"
    elif phase == "response" or any(isinstance(x, (http.client.IncompleteRead, http.client.RemoteDisconnected)) for x in chain):
        category = "invalid_or_lost_response"
    elif hop == "vdsina_hetzner":
        category = "invalid_or_lost_response" if received else "gateway_connection"
    elif upstream_names & {"APIResponseValidationError", "JSONDecodeError", "RemoteProtocolError"}:
        category = "invalid_or_lost_response"
    elif upstream_names & {"APIConnectionError", "ConnectError", "NetworkError"}:
        category = "upstream_connection"
    elif upstream is not None or status is not None:
        category = "upstream_error"
    else:
        category = "gateway_error"
    return dict(category=category, **evidence)


def attempt_number(value):
    return int(value) if value in ("1", "2") else None


class Trace:
    def __init__(self, operation, hop, inputs=(), started=None):
        self.path = os.environ.get("RAVUNA_AI_DIAGNOSTICS_LOG")
        self.operation = operation if isinstance(operation, str) and OP_RE.fullmatch(operation) else None
        self.hop = hop
        self.inputs = list(inputs)
        self.started = time.monotonic() if started is None else started

    def emit(self, stage, category, attempt=None, attempt_started=None, **fields):
        if not self.path:
            return
        try:
            end = time.monotonic()
            record = dict(at=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                          operation_id=self.operation, hop=self.hop, stage=stage, category=category,
                          attempt=attempt, duration_ms=int((end - self.started) * 1000),
                          inputs=self.inputs, **fields)
            for key in ("http_status", "openai_request_id", "openai_code", "exception_class"):
                record.setdefault(key, None)
            if attempt_started is not None:
                record["attempt_duration_ms"] = int((end - attempt_started) * 1000)
            data = (json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n").encode()
            if len(data) > 4096:
                return
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT |
                         getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                info = os.fstat(fd)
                private = os.name != "posix" or not info.st_mode & 0o077
                if stat.S_ISREG(info.st_mode) and private and info.st_size + len(data) <= MAX_LOG_BYTES:
                    os.write(fd, data)
            finally:
                os.close(fd)
        except Exception:
            # Telemetry is observational: it must never interrupt processing or retries.
            pass
