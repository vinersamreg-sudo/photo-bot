"""Private mTLS image boundary; the live upstream requires explicit approval."""

from __future__ import annotations

import argparse
import http.client
import base64
import hashlib
import io
import ipaddress
import json
import re
import sqlite3
import ssl
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener

from PIL import Image, ImageOps

from app.ai_diagnostics import (OBSERVED, Trace, attempt_number, fault, image_meta,
                                status_code, upstream_fields)
from app.domain import PolicyRejectedError, ProviderQuotaError, ProviderResult, ProviderTimeoutError, ProviderUnavailableError
from app.ai_refusals import safe_reason
from app.image_provider import OpenAIImageProvider, _resolve_output_size
from app.video_gateway import MAX_REQUEST as VIDEO_MAX_REQUEST
from app.video_gateway import VIDEO_GENERATE, VIDEO_METADATA, VideoGateway

PATH = "/v1/edit"
CLIENT_NAME = ("DNS", "ravuna-core.internal")
MAX_IMAGE = 15 * 1024 * 1024
MAX_BODY = 41 * 1024 * 1024
OP_TTL = 300
REQUEST_SOCKET_TIMEOUT = 5
REPLY_WRITE_TIMEOUT = 15
REPLY_MAX_SECONDS = 60
REPLY_CHUNK = 64 * 1024
FAILURES = {
    "policy": PolicyRejectedError, "quota": ProviderQuotaError,
    "timeout": ProviderTimeoutError, "unavailable": ProviderUnavailableError,
}
PRIVATE_NETWORKS = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def _private_address(address: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(address)
        return ip.is_loopback or any(ip in network for network in PRIVATE_NETWORKS)
    except ValueError:
        return False


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _usage(value):
    """Copy only numeric accounting fields, never upstream message text."""
    if not isinstance(value, dict):
        return {}
    return {
        key: _usage(item) if isinstance(item, dict) else item
        for key, item in value.items()
        if key in {"input_tokens", "output_tokens", "total_tokens", "text_tokens", "image_tokens",
                   "cached_tokens", "input_tokens_details", "output_tokens_details"}
        and (isinstance(item, dict) or type(item) is int and item >= 0)
    }


class Gateway:
    """One process, one synchronous worker; only opaque receipts persist."""

    def __init__(self, journal: Path, provider: OpenAIImageProvider):
        self.journal = journal
        self.provider = provider
        self.last = None
        with self._db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS attempted (id TEXT PRIMARY KEY, expires INTEGER NOT NULL)")

    def expire(self):
        if self.last is not None and time.monotonic() >= self.last[3]:
            self.last = None

    def _db(self):
        # Connection context manager does not close sqlite connections.
        return _Journal(self.journal)

    def edit(self, raw: bytes, attempt=None) -> tuple[int, bytes]:
        trace = Trace(None, "hetzner_gateway")
        self.expire()
        if not 0 < len(raw) <= MAX_BODY:
            trace.emit("validate", "invalid_request", attempt, http_status=413)
            return 413, _json({"error": "unavailable"})
        try:
            request = json.loads(raw)
            if not isinstance(request, dict) or set(request) != {"id", "prompt", "images"}:
                raise ValueError
            operation = request["id"]
            if not isinstance(operation, str) or not re.fullmatch(r"[0-9]{10}-[0-9a-f]{32}", operation):
                raise ValueError
            trace = Trace(operation, "hetzner_gateway", started=trace.started)
            now = int(time.time())
            issued = int(operation[:10])
            if not now - OP_TTL <= issued <= now + 15:
                trace.emit("validate", "gateway_error", attempt, http_status=409, detail="operation_expired")
                return 409, _json({"error": "unavailable"})
            prompt = request["prompt"]
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode("utf-8")) > 32 * 1024:
                raise ValueError
            images = request["images"]
            if not isinstance(images, list) or not 1 <= len(images) <= 2:
                raise ValueError
            data = tuple(base64.b64decode(item, validate=True) for item in images)
            if any(not 0 < len(item) <= MAX_IMAGE for item in data):
                trace.emit("validate", "invalid_request", attempt, http_status=413)
                return 413, _json({"error": "unavailable"})
            for item in data:
                with Image.open(io.BytesIO(item)) as image:
                    if trace.path:
                        trace.inputs.append({"bytes": len(item), "format": image.format
                            if image.format in {"JPEG", "PNG", "WEBP"} else "other",
                            "width": image.width, "height": image.height})
                    if image.format not in {"JPEG", "PNG", "WEBP"} or image.width * image.height > 32_000_000:
                        raise ValueError
                    image.verify()
        except (ValueError, TypeError, OSError, RecursionError, Image.DecompressionBombError) as exc:
            trace.emit("validate", "invalid_request", attempt, http_status=400, exception_class=type(exc).__name__)
            return 400, _json({"error": "unavailable"})
        digest = hashlib.sha256(raw).digest()
        if self.last is not None and self.last[0] == operation and self.last[1] == digest:
            trace.emit("idempotency", "replayed", attempt, http_status=self.last[2][0])
            return self.last[2]
        with self._db() as conn:
            conn.execute("DELETE FROM attempted WHERE expires<?", (now,))
            inserted = conn.execute("INSERT OR IGNORE INTO attempted VALUES(?,?)", (operation, issued + OP_TTL)).rowcount
        if not inserted:
            trace.emit("idempotency", "gateway_error", attempt, http_status=409, detail="duplicate_blocked")
            return 409, _json({"error": "unavailable"})
        self.last = None
        upstream = {}
        token = OBSERVED.set(upstream if trace.path else None)
        sent = time.monotonic()
        produced = False
        try:
            result = self.provider.edit_bytes(data, prompt)
            produced = True
            upstream.update({k: v for k, v in upstream_fields(status=result.http_status,
                            request_id=result.request_id, usage=dict(result.usage)).items() if v is not None and v != {}})
            if not 0 < len(result.image_bytes) <= MAX_IMAGE:
                raise ValueError
            reply = 200, _json({
                "image": base64.b64encode(result.image_bytes).decode("ascii"),
                "usage": _usage(dict(result.usage)), "retries": result.retries,
                "http_status": result.http_status, "duration_ms": result.provider_duration_ms,
            })
            trace.emit("openai_result", "success", attempt, sent, **upstream)
        except Exception as exc:
            error = next((key for key, cls in FAILURES.items() if isinstance(exc, cls)), "unavailable")
            failure = fault(exc, "hetzner_openai",
                            phase="response" if produced or upstream.get("http_status") == 200 else None)
            category = failure.pop("category")
            if category == "gateway_error" and isinstance(exc, RuntimeError) and str(exc) == "Provider returned no image bytes":
                category = "invalid_or_lost_response"
            trace.emit("openai_result", category, attempt, sent,
                       **(upstream | {k: v for k, v in failure.items() if v is not None and v != {}}))
            data = {"error": error}
            if isinstance(exc, PolicyRejectedError) and (reason := safe_reason(exc.reason)):
                data["reason"] = reason
            reply = 422, _json(data)
        finally:
            OBSERVED.reset(token)
        self.last = operation, digest, reply, time.monotonic() + 90
        return reply


class _Journal:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, timeout=2)

    def __enter__(self):
        return self.conn

    def __exit__(self, *args):
        try:
            return self.conn.__exit__(*args)
        finally:
            self.conn.close()


class IncompleteGatewayBody(OSError):
    def __init__(self, expected, received):
        super().__init__("Incomplete AI gateway response")
        self.expected, self.received = expected, received


def _write_reply_body(connection, output, data, deadline):
    for offset in range(0, len(data), REPLY_CHUNK):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("AI gateway response write deadline")
        connection.settimeout(min(REPLY_WRITE_TIMEOUT, remaining))
        output.write(memoryview(data)[offset:offset + REPLY_CHUNK])


def _read_reply_body(response):
    lengths = response.headers.get_all("Content-Length", [])
    if (response.headers.get("Transfer-Encoding") or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,9}", lengths[0])):
        raise ValueError("Invalid AI gateway response framing")
    expected = int(lengths[0])
    if not 0 < expected <= MAX_BODY:
        raise ValueError("Invalid AI gateway response size")
    try:
        raw = response.read(expected)
    except http.client.IncompleteRead as exc:
        raise IncompleteGatewayBody(expected, len(exc.partial)) from None
    if len(raw) != expected:
        raise IncompleteGatewayBody(expected, len(raw))
    return raw


def serve(gateway: Gateway, address: str, port: int, *, ca: str, cert: str, key: str,
          video: VideoGateway | None = None):
    if not _private_address(address):
        raise ValueError("AI gateway requires a loopback or private tunnel bind address")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.verify_mode = ssl.CERT_REQUIRED
    tls.load_verify_locations(cafile=ca)
    tls.load_cert_chain(cert, key)
    photo_slot, video_slot = threading.Lock(), threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def reply(self, status, data):
            started = time.monotonic()
            self.connection.settimeout(min(REPLY_WRITE_TIMEOUT, REPLY_MAX_SECONDS))
            self.send_response_only(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            _write_reply_body(self.connection, self.wfile, data, started + REPLY_MAX_SECONDS)

        def do_GET(self):
            if self.path.startswith("/v1/video/"):
                return self._video()
            return self.send_error(501, "Unsupported method ('GET')")

        def do_POST(self):
            if self.path.startswith("/v1/video/"):
                return self._video()
            # Keep the existing photo handler and in-memory replay state serialized.
            with photo_slot:
                return self._photo()

        def _video(self):
            if CLIENT_NAME not in self.connection.getpeercert().get("subjectAltName", ()):
                return self.reply(403, b"{}")
            if video is None:
                return self.reply(404, b"{}")
            metadata = self.command == "GET" and self.path == VIDEO_METADATA
            generation = self.command == "POST" and self.path == VIDEO_GENERATE
            if not (metadata or generation):
                return self.reply(404, b"{}")
            if generation and not video.generation_enabled:
                return self.reply(403, b"{}")
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get_all("Transfer-Encoding"):
                return self.reply(400, b"{}")
            if metadata and lengths not in ([], ["0"]):
                return self.reply(400, b"{}")
            if not video_slot.acquire(blocking=False):
                return self.reply(409, b"{}")
            try:
                if metadata:
                    return self.reply(*video.metadata())
                operations = self.headers.get_all("X-Ravuna-Operation", [])
                if (len(operations) != 1 or len(lengths) != 1
                        or not re.fullmatch(r"[0-9]{1,9}", lengths[0])
                        or self.headers.get_content_type() != "application/json"):
                    return self.reply(400, b"{}")
                length = int(lengths[0])
                if not 0 < length <= VIDEO_MAX_REQUEST:
                    return self.reply(413, b"{}")
                raw = bytearray()
                deadline = time.monotonic() + 25
                while len(raw) < length:
                    chunk = self.rfile.read1(min(REPLY_CHUNK, length - len(raw)))
                    if not chunk or time.monotonic() > deadline:
                        return self.reply(400, b"{}")
                    raw.extend(chunk)
                return self.reply(*video.generate(operations[0], raw))
            finally:
                video_slot.release()

        def _photo(self):
            trace = Trace(self.headers.get("X-Ravuna-Operation"), "hetzner_gateway")
            attempt = attempt_number(self.headers.get("X-Ravuna-Attempt"))
            def respond(status, body, category):
                started = time.monotonic()
                trace.emit("http_reply", "sending" if category == "sent" else category, attempt,
                           http_status=status, response_bytes=len(body))
                try:
                    self.reply(status, body)
                    trace.emit("send_reply", "sent", attempt, started,
                               http_status=status, response_bytes=len(body))
                except OSError as exc:
                    trace.emit("send_reply", "invalid_or_lost_response", attempt, started, http_status=status,
                               exception_class=type(exc).__name__, response_bytes=len(body))
                    raise
            if CLIENT_NAME not in self.connection.getpeercert().get("subjectAltName", ()):
                return respond(403, b"{}", "tls_mtls")
            if self.path != PATH:
                return respond(404, b"{}", "invalid_request")
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get("Transfer-Encoding") or len(lengths) != 1 or
                    not re.fullmatch(r"[0-9]{1,9}", lengths[0]) or
                    self.headers.get_content_type() != "application/json"):
                return respond(400, b"{}", "invalid_request")
            length = int(lengths[0])
            if not 0 < length <= MAX_BODY:
                return respond(413, b"{}", "invalid_request")
            try:
                raw = self.rfile.read(length)
            except OSError as exc:
                info = fault(exc, "vdsina_hetzner", phase="response")
                category = info.pop("category")
                trace.emit("read_request", category, attempt, **info)
                raise
            if len(raw) != length:
                return respond(400, b"{}", "invalid_or_lost_response")
            try:
                status, body = gateway.edit(raw, attempt)
            except Exception as exc:
                trace.emit("gateway", "gateway_error", attempt, exception_class=type(exc).__name__)
                raise
            return respond(status, body, "sent")

    class Server(HTTPServer):
        def service_actions(self):
            if photo_slot.acquire(blocking=False):
                try:
                    gateway.expire()
                finally:
                    photo_slot.release()

        def get_request(self):
            conn, peer = super().get_request()
            trace = Trace(None, "hetzner_gateway")
            try:
                conn.settimeout(REQUEST_SOCKET_TIMEOUT)
                return tls.wrap_socket(conn, server_side=True), peer
            except OSError as exc:
                info = fault(exc, "vdsina_hetzner")
                category = info.pop("category")
                trace.emit("tls_handshake", category, **info)
                conn.close()
                raise

        def handle_error(self, *_args):
            # Don't dump exception bodies, request contents or peer identifiers.
            pass

    class VideoServer(ThreadingMixIn, Server):
        daemon_threads = True

    return (VideoServer if video is not None else Server)((address, port), Handler)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class RemoteImageProvider:
    name = "openai"

    def __init__(self, settings):
        url = urlsplit(settings.ai_gateway_url)
        if (url.scheme != "https" or not _private_address(url.hostname or "") or url.username is not None or
                url.password is not None or url.path not in {"", "/"} or url.query or url.fragment):
            raise ValueError("AI gateway URL must be a private HTTPS origin")
        self.url = settings.ai_gateway_url.rstrip("/") + PATH
        self.model = settings.openai_image_model
        self.size = settings.image_edit_size
        self.quality = settings.image_edit_quality
        self.output_format = settings.image_edit_output_format
        self.timeout = settings.generation_timeout_seconds
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_verify_locations(cafile=settings.ai_gateway_ca)
        tls.load_cert_chain(settings.ai_gateway_cert, settings.ai_gateway_key)
        self.opener = build_opener(ProxyHandler({}), _NoRedirect(), HTTPSHandler(context=tls))

    def resolve_size(self, source_path: Path) -> str:
        return _resolve_output_size(self.size, source_path)

    def edit(self, source_path: Path, prompt: str) -> ProviderResult:
        return self.edit_many((source_path,), prompt)

    def edit_many(self, source_paths: tuple[Path, ...], prompt: str) -> ProviderResult:
        trace = Trace(f"{int(time.time())}-{uuid.uuid4().hex}", "vdsina_hetzner")
        if not 1 <= len(source_paths) <= 2:
            trace.emit("prepare_input", "invalid_request")
            raise ValueError("AI gateway accepts one or two images")
        images = []
        for path in source_paths:
            with path.open("rb") as handle:
                data = handle.read(MAX_IMAGE + 1)
            if trace.path:
                trace.inputs.append(image_meta(data))
            if len(data) > MAX_IMAGE:
                trace.emit("prepare_input", "invalid_request", detail="input_too_large")
                raise ProviderUnavailableError("AI gateway input too large")
            images.append(base64.b64encode(data).decode("ascii"))
        # Keep the original operation issuance time after input preparation.
        trace.operation = f"{int(time.time())}-{trace.operation.split('-', 1)[1]}"
        request = Request(self.url, data=_json({
            "id": trace.operation, "images": images, "prompt": prompt,
        }), headers={"Content-Type": "application/json", "X-Ravuna-Operation": trace.operation})
        deadline = time.monotonic() + self.timeout
        for attempt in range(2):
            attempt_started = time.monotonic()
            request.add_header("X-Ravuna-Attempt", str(attempt + 1))
            gateway_status = None
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                with self.opener.open(request, timeout=remaining) as response:
                    gateway_status = status_code(getattr(response, "status", None))
                    raw = _read_reply_body(response)
                value = json.loads(raw)
                result = base64.b64decode(value["image"], validate=True)
                if not 0 < len(result) <= MAX_IMAGE:
                    raise ValueError
                completed = ProviderResult(
                    image_bytes=result, usage=_usage(value.get("usage")),
                    retries=int(value.get("retries", 0)),
                    provider_name=self.name, provider_model=self.model, image_model=self.model,
                    http_status=value.get("http_status"), provider_duration_ms=value.get("duration_ms"),
                )
                trace.emit("gateway_result", "success", attempt + 1, attempt_started,
                           gateway_http_status=gateway_status, response_bytes=len(raw),
                           **upstream_fields(status=value.get("http_status"), usage=value.get("usage")))
                return completed
            except HTTPError as exc:
                with exc:
                    try:
                        error = json.loads(exc.read(1024)) if exc.code == 422 else {}
                        code = error.get("error")
                    except (ValueError, AttributeError):
                        code = None
                category = {"policy": "policy", "quota": "upstream_quota", "timeout": "timeout",
                            "unavailable": "gateway_or_upstream_error"}.get(code if isinstance(code, str) else None)
                if category is None:
                    category = ("tls_mtls" if exc.code == 403 else "http_429" if exc.code == 429 else
                                "http_5xx" if exc.code >= 500 else "invalid_request"
                                if exc.code in {400, 404, 413, 415} else "gateway_error")
                trace.emit("gateway_result", category, attempt + 1, attempt_started,
                           gateway_http_status=exc.code, exception_class=type(exc).__name__)
                if code == "policy":
                    raise PolicyRejectedError("AI gateway request rejected",
                                              reason=safe_reason(error.get("reason"))) from None
                raise FAILURES.get(code if isinstance(code, str) else "", ProviderUnavailableError)("AI gateway request rejected") from None
            except (OSError, TimeoutError) as exc:
                # Reuse the identical operation and body. Server-side receipts
                # prevent re-execution even if the first response was lost.
                retrying = attempt == 0 and time.monotonic() < deadline
                info = fault(exc, "vdsina_hetzner", received=gateway_status is not None)
                if isinstance(exc, IncompleteGatewayBody):
                    info.update(expected_bytes=exc.expected, received_bytes=exc.received)
                category = info.pop("category")
                trace.emit("gateway_exchange", category, attempt + 1, attempt_started,
                           gateway_http_status=gateway_status, retrying=retrying, **info)
                if retrying:
                    continue
                if isinstance(exc, IncompleteGatewayBody):
                    raise ProviderUnavailableError("Incomplete AI gateway response") from None
                raise ProviderTimeoutError("AI gateway outcome unavailable") from None
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                trace.emit("decode_response", "invalid_or_lost_response", attempt + 1, attempt_started,
                           gateway_http_status=gateway_status, exception_class=type(exc).__name__)
                raise ProviderUnavailableError("Invalid AI gateway response") from None
            except http.client.HTTPException as exc:
                trace.emit("read_response", "invalid_or_lost_response", attempt + 1, attempt_started,
                           gateway_http_status=gateway_status, exception_class=type(exc).__name__)
                raise
        raise AssertionError("unreachable")


def mock_openai():
    """Synthetic PNG fixture through the real OpenAIImageProvider interface."""
    def edit(**params):
        if params.get("prompt") == "ravuna-synthetic-timeout-v1":
            time.sleep(0.8)
        if params.get("prompt") == "ravuna-synthetic-error-v1":
            raise ProviderUnavailableError("Synthetic failure")
        source = params["image"]
        if isinstance(source, (list, tuple)):
            source = source[0]
        with Image.open(source) as input_image:
            data = io.BytesIO()
            ImageOps.invert(input_image.convert("RGB").resize((32, 32))).save(data, "PNG")
        encoded = base64.b64encode(data.getvalue()).decode("ascii")
        return SimpleNamespace(data=[SimpleNamespace(b64_json=encoded)])

    return SimpleNamespace(images=SimpleNamespace(edit=edit))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--mock", action="store_true")
    mode.add_argument("--openai-env", type=Path)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9443)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--video-gemini-env", type=Path)
    parser.add_argument("--video-state", type=Path, help="Enables video POST using a private independent replay journal")
    for option in ("ca", "cert", "key", "model"):
        parser.add_argument(f"--{option}", required=True)
    args = parser.parse_args()
    if args.video_state and (not args.video_gemini_env or args.mock
                             or args.video_state.resolve() == args.state.resolve()):
        parser.error("Video generation needs a protected Gemini source, live gateway and separate journal")
    if args.mock:
        provider = OpenAIImageProvider(mock_openai(), args.model, quality="medium")
    else:
        from dotenv import dotenv_values
        from app.config import load_settings
        from app.openai_client import create_openai_client

        params = dotenv_values(args.openai_env, interpolate=False)
        cfg = load_settings(environ={k: v for k, v in params.items() if v is not None})
        if (not cfg.ai_gateway_production_approved or cfg.app_env != "production"
                or not cfg.openai_image_requests_enabled or cfg.image_provider != "openai"
                or cfg.openai_responses_image_enabled or cfg.openai_image_model != args.model
                or cfg.openai_balance_usd is not None
                and cfg.openai_balance_usd <= cfg.openai_balance_critical_usd):
            parser.error("The live image upstream is not authorized or is budget-blocked")
        provider = OpenAIImageProvider(
            create_openai_client(cfg), cfg.openai_image_model, quality=cfg.image_edit_quality,
            size=cfg.image_edit_size, input_fidelity=cfg.image_edit_input_fidelity,
            output_format=cfg.image_edit_output_format,
        )
    video = None
    if args.video_gemini_env:
        from dotenv import dotenv_values

        # This source stays on Hetzner, is not logged and is not sent to VDSina.
        values = dotenv_values(args.video_gemini_env, interpolate=False)
        video = VideoGateway(values.get("GEMINI_API_KEY"), state=args.video_state)
    with serve(Gateway(args.state, provider), args.bind, args.port, ca=args.ca, cert=args.cert,
               key=args.key, video=video) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
