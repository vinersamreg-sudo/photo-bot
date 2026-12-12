import base64
import json
import ssl
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx

from app.config import Settings
from app.video_gateway import MODEL, UPSTREAM_GENERATE, UPSTREAM_METADATA, VIDEO_GENERATE, VideoGateway
from app.video_provider import RemoteGeminiOmni, VideoProviderError


OPERATION = "a" * 32
JPEG = b"\xff\xd8synthetic-data\xff\xd9"


def payload(**changes):
    return json.dumps({
        "model": MODEL, "store": False,
        "input": [{"type": "image", "mime_type": "image/jpeg", "data": base64.b64encode(JPEG).decode()},
                  {"type": "text", "text": "synthetic"}],
        "response_format": {"type": "video", "aspect_ratio": "9:16", "resolution": "720p", "duration": "6s"},
        **changes,
    }).encode()


class VideoGatewayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "video.sqlite3"
        self.seen = []

    def client(self, response):
        def handle(request):
            self.seen.append(request)
            return response(request) if callable(response) else response
        return lambda *_args, **_kwargs: httpx.Client(transport=httpx.MockTransport(handle))

    def test_metadata_only_uses_exact_google_path_and_never_opens_post(self):
        upstream = httpx.Response(200, json={"name": f"models/{MODEL}", "unneeded": "do not forward"})
        gateway = VideoGateway("synthetic.auth", client_factory=self.client(upstream))
        code, result = gateway.metadata()
        self.assertEqual((code, json.loads(result)), (200, {"name": f"models/{MODEL}"}))
        self.assertEqual(gateway.generate(OPERATION, payload())[0], 403)
        self.assertEqual([(r.method, str(r.url)) for r in self.seen], [("GET", UPSTREAM_METADATA)])
        self.assertEqual(self.seen[0].headers["x-goog-api-key"], "synthetic.auth")
        self.assertFalse(self.state.exists())

    def test_generation_pins_scope_and_journal_blocks_replay_after_failure(self):
        def interrupted(_request):
            raise httpx.ReadTimeout("upstream private body")
        factory = self.client(interrupted)
        gateway = VideoGateway("synthetic.auth", state=self.state, client_factory=factory)
        for raw in (payload(store=True), payload(model="other"), payload(input=[]), payload(url="other")):
            self.assertEqual(gateway.generate(OPERATION, raw)[0], 400)
        self.assertEqual(gateway.generate(OPERATION, payload()), (502, b"{}"))
        restarted = VideoGateway("synthetic.auth", state=self.state, client_factory=factory)
        self.assertEqual(restarted.generate(OPERATION, payload())[0], 409)
        self.assertEqual([(r.method, str(r.url)) for r in self.seen], [("POST", UPSTREAM_GENERATE)])

    def test_provider_error_body_is_not_forwarded(self):
        gateway = VideoGateway("synthetic.auth", client_factory=self.client(httpx.Response(429, text="hidden")))
        self.assertEqual(gateway.metadata(), (429, b"{}"))

    def test_paid_upstream_400_is_traced_safely_and_cannot_replay_after_restart(self):
        private = "private-user-description"
        response = httpx.Response(400, headers={"x-request-id": "fixture-request-123"}, json={
            "error": {"status": "INVALID_ARGUMENT", "message": private, "details": [
                {"reason": "PROHIBITED_CONTENT", "metadata": {"source": private}},
                {"fieldViolations": [{"field": "input[0].mime_type", "description": private},
                                     {"field": private, "description": private}]},
            ]},
        })
        factory = self.client(response)
        with patch.dict("os.environ", {"RAVUNA_AI_DIAGNOSTICS_LOG": str(self.root / "diagnostics.jsonl")}):
            gate = VideoGateway("synthetic.auth", state=self.state, client_factory=factory)
            self.assertEqual(gate.generate(OPERATION, payload()), (400, b"{}"))
            self.assertEqual(VideoGateway("synthetic.auth", state=self.state, client_factory=factory)
                             .generate(OPERATION, payload()), (409, b"{}"))
        raw = (self.root / "diagnostics.jsonl").read_text()
        self.assertNotIn(private, raw)
        self.assertNotIn("synthetic.auth", raw)
        item = json.loads(raw)
        self.assertEqual((item["gemini_operation_id"], item["http_status"], item["gemini_code"],
                          item["gemini_reason"], item["gemini_fields"], item["gemini_request_id"]),
                         (OPERATION, 400, "INVALID_ARGUMENT", "PROHIBITED_CONTENT",
                          "input.mime_type", "fixture-request-123"))
        self.assertIsInstance(item["duration_ms"], int)
        self.assertEqual(len(self.seen), 1)

    def test_live_calls_only_mtls_gateway_and_never_retries_or_redirects(self):
        settings = Settings(base_dir=self.root, app_env="production", openai_api_key="",
                            openai_image_model="fixture", video_gateway_approved=True,
                            ai_gateway_url="https://127.0.0.1:9443",
                            ai_gateway_ca="fixture-ca", ai_gateway_cert="fixture-cert", ai_gateway_key="fixture-key",
                            video_gemini_api_key="obsolete-direct-key")
        for invalid in (replace(settings, video_gateway_approved=False),
                        replace(settings, ai_gateway_url="https://generativelanguage.googleapis.com")):
            with self.assertRaises(ValueError):
                RemoteGeminiOmni(invalid)
        source = self.root / "fixture.jpg"
        source.write_bytes(JPEG)
        with patch("app.video_provider.ssl.create_default_context") as tls, patch(
                "app.video_provider.httpx.HTTPTransport", return_value=httpx.MockTransport(
                    lambda r: self.seen.append(r) or httpx.Response(307, headers={"Location": UPSTREAM_GENERATE})
                )) as transport:
            with self.assertRaises(VideoProviderError) as error:
                RemoteGeminiOmni(settings).generate(source, "synthetic", operation_id=OPERATION)
        self.assertTrue(error.exception.unknown)
        tls.assert_called_once_with(cafile="fixture-ca")
        self.assertEqual(tls.return_value.minimum_version, ssl.TLSVersion.TLSv1_2)
        tls.return_value.load_cert_chain.assert_called_once_with("fixture-cert", "fixture-key")
        self.assertEqual(transport.call_args.kwargs["retries"], 0)
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(str(self.seen[0].url), "https://127.0.0.1:9443" + VIDEO_GENERATE)
        self.assertEqual(self.seen[0].headers["X-Ravuna-Operation"], OPERATION)
        self.assertNotIn("x-goog-api-key", self.seen[0].headers)
