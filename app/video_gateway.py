"""Restricted Gemini Omni egress behind the existing private mTLS listener."""

import base64
import binascii
import json
import re
import sqlite3
import time
from contextlib import closing

import httpx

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
PROVIDER_TIMEOUT = 300.0
REJECTIONS = {400, 401, 403, 404, 429}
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

    def _fetch(self, method, url, timeout, limit, **kwargs):
        deadline = time.monotonic() + timeout
        with self._client(timeout) as client:
            with client.stream(method, url, headers={"x-goog-api-key": self._key,
                                                     "Accept-Encoding": "identity"}, **kwargs) as reply:
                if reply.status_code != 200:
                    return reply.status_code if reply.status_code in REJECTIONS else 502, b"{}"
                return 200, bounded_body(reply, limit, deadline=deadline)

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
            return self._fetch("POST", UPSTREAM_GENERATE, PROVIDER_TIMEOUT, MAX_RESPONSE, json=payload)
        except (httpx.HTTPError, OSError, ValueError, sqlite3.Error):
            return 502, b"{}"
