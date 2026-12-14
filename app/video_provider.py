"""Stateless, single-attempt Gemini Omni adapter for the isolated video pilot."""

from __future__ import annotations

import base64
import json
import ssl
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from app.video_profiles import DEFAULT_PROFILE, PROFILES, VideoProfile
from app.video_gateway import (BLOCKED_CODES, MAX_RESPONSE, MODEL, OPERATION_ID, PROVIDER_TIMEOUT,
                               UPSTREAM_GENERATE, VIDEO_GENERATE, bounded_body)


MAX_VIDEO_BYTES = 24 * 1024 * 1024


class VideoProviderError(RuntimeError):
    """Fixed diagnostic codes only; never leak prompts or provider bodies."""

    def __init__(self, code: str, *, unknown: bool):
        super().__init__(code)
        self.unknown = unknown


@dataclass(frozen=True)
class VideoResult:
    mp4: bytes
    usage: dict[str, int]
    cost_micros: int | None
    elapsed_ms: int


class VideoProvider(Protocol):
    def generate(self, source: Path, prompt: str, profile: VideoProfile,
                 *, operation_id: str = "") -> VideoResult: ...


def metered_cost(usage: dict[str, int]) -> int | None:
    fields = ("total_input_tokens", "total_output_tokens", "total_thought_tokens")
    if not all(name in usage for name in fields):
        return None
    inputs, video, thought = (usage[name] for name in fields)
    if video < 1:
        return None
    # Native audio arrived in the video output, with no separate charge in
    # Omni pricing. Do not separately estimate or discount the soundtrack.
    return int((Decimal(inputs) * Decimal("1.5") + video * 12 + thought * 9)
               .to_integral_value(rounding="ROUND_UP"))


class GeminiOmni:
    def __init__(self, key: str, client: httpx.Client | None = None):
        if not key:
            raise ValueError("Video provider key is required")
        self._key = key
        self._client = client

    def _target(self, operation_id):
        return UPSTREAM_GENERATE, {"x-goog-api-key": self._key}, True, PROVIDER_TIMEOUT

    def generate(self, source: Path, prompt: str, profile: VideoProfile = PROFILES[DEFAULT_PROFILE],
                 *, operation_id: str = "") -> VideoResult:
        try:
            image = base64.b64encode(source.read_bytes()).decode("ascii")
        except OSError:
            raise VideoProviderError("source_unavailable", unknown=False) from None
        payload = {
            "model": MODEL, "store": False,
            "input": [{"type": "image", "mime_type": "image/jpeg", "data": image},
                      {"type": "text", "text": prompt}],
            "response_format": {"type": "video", "aspect_ratio": profile.request_ratio,
                                "resolution": profile.request_resolution, "duration": f"{profile.seconds}s"},
        }
        client = self._client
        started = time.monotonic()
        try:
            url, headers, tls, timeout = self._target(operation_id)
            if client is None:
                client = httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0),
                                      follow_redirects=False, trust_env=False,
                                      transport=httpx.HTTPTransport(verify=tls, retries=0, trust_env=False))
            with client.stream("POST", url, headers=headers, json=payload,
                               follow_redirects=False) as response:
                status = response.status_code
                if status == 400 and isinstance(self, RemoteGeminiOmni):
                    try:
                        reason = bounded_body(response, max(map(len, BLOCKED_CODES)), deadline=started + timeout)
                    except (httpx.HTTPError, ValueError, TimeoutError):
                        reason = None  # An unreadable error is not proof of a content block.
                    if reason in BLOCKED_CODES:
                        raise VideoProviderError(BLOCKED_CODES[reason], unknown=False)
                if status in {400, 401, 402, 403, 404, 429}:
                    raise VideoProviderError(f"http_{status}", unknown=False)
                if status != 200:
                    raise VideoProviderError(f"http_{status}", unknown=True)
                body = bounded_body(response, MAX_RESPONSE, deadline=started + timeout)
            result = json.loads(body)
            if result.get("status") != "completed":
                raise VideoProviderError("interaction_not_completed", unknown=True)
            video_parts = [
                part for step in result.get("steps", []) if step.get("type") == "model_output"
                for part in step.get("content", [])
                if part.get("type") == "video" and part.get("mime_type") == "video/mp4"
            ]
            if len(video_parts) != 1:
                raise VideoProviderError("missing_video", unknown=True)
            mp4 = base64.b64decode(video_parts[0]["data"], validate=True)
            if not (16 <= len(mp4) <= MAX_VIDEO_BYTES and mp4[4:8] == b"ftyp"):
                raise VideoProviderError("invalid_video", unknown=True)
            reported = result.get("usage") or {}
            usage = {
                name: tokens for name, tokens in reported.items()
                if name in {"total_input_tokens", "total_output_tokens", "total_thought_tokens"}
                and type(tokens) is int and tokens >= 0
            }
            breakdown = reported.get("output_tokens_by_modality", [])
            video_only = (isinstance(breakdown, list) and all(
                isinstance(item, dict) and str(item.get("modality", "")).lower() == "video"
                for item in breakdown))
            return VideoResult(mp4, usage, metered_cost(usage) if video_only else None,
                               round((time.monotonic() - started)*1000))
        except (httpx.TimeoutException, TimeoutError):
            raise VideoProviderError("provider_timeout", unknown=True) from None
        except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise VideoProviderError("provider_response_unknown", unknown=True) from None
        finally:
            if self._client is None and client is not None:
                client.close()


def video_gateway_configured(settings):
    from app.ai_gateway import _private_address

    if not (settings.video_gateway_approved and settings.ai_gateway_ca
            and settings.ai_gateway_cert and settings.ai_gateway_key):
        return False
    try:
        url = urlsplit(settings.ai_gateway_url)
        return (url.scheme == "https" and _private_address(url.hostname or "")
                and url.username is None and url.password is None
                and url.path in {"", "/"} and not url.query and not url.fragment
                and (url.port is None or url.port > 0))
    except ValueError:
        return False


class RemoteGeminiOmni(GeminiOmni):
    """Production transport: the caller holds no Google credential."""

    def __init__(self, settings):
        if not video_gateway_configured(settings):
            raise ValueError("Private Gemini Video gateway is not approved/configured")
        self._settings = settings
        self._client = None

    def _target(self, operation_id):
        if not OPERATION_ID.fullmatch(operation_id):
            raise VideoProviderError("invalid_video_operation", unknown=False)
        settings = self._settings
        tls = ssl.create_default_context(cafile=settings.ai_gateway_ca)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(settings.ai_gateway_cert, settings.ai_gateway_key)
        return (settings.ai_gateway_url.rstrip("/") + VIDEO_GENERATE,
                {"X-Ravuna-Operation": operation_id}, tls, PROVIDER_TIMEOUT + 75.0)
