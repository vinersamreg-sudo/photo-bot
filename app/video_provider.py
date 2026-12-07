"""Stateless, single-attempt Gemini Omni adapter for the isolated video pilot."""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol

import httpx

from app.video_profiles import DEFAULT_PROFILE, PROFILES, VideoProfile


MODEL = "gemini-omni-1.2-flash"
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
    def generate(self, source: Path, prompt: str, profile: VideoProfile) -> VideoResult: ...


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

    def generate(self, source: Path, prompt: str, profile: VideoProfile = PROFILES[DEFAULT_PROFILE]) -> VideoResult:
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
        client = self._client or httpx.Client(
            timeout=httpx.Timeout(300.0, connect=10.0), follow_redirects=False,
            transport=httpx.HTTPTransport(retries=0),
        )
        started = time.monotonic()
        try:
            with client.stream("POST", "https://generativelanguage.googleapis.com/v1beta/interactions",
                               headers={"x-goog-api-key": self._key}, json=payload,
                               follow_redirects=False) as response:
                status = response.status_code
                if status in {400, 401, 403, 404, 429}:
                    raise VideoProviderError(f"http_{status}", unknown=False)
                if status != 200:
                    raise VideoProviderError(f"http_{status}", unknown=True)
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > MAX_VIDEO_BYTES * 2:
                        raise VideoProviderError("oversized_response", unknown=True)
                    body.extend(chunk)
            import json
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
        except httpx.TimeoutException:
            raise VideoProviderError("provider_timeout", unknown=True) from None
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            raise VideoProviderError("provider_response_unknown", unknown=True) from None
        finally:
            if self._client is None:
                client.close()
