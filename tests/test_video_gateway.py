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

    def test_billing_and_quota_rejections_stay_distinct_without_paid_replay(self):
        source = self.root / "source.jpg"
        source.write_bytes(JPEG)
        for status in (402, 429):
            with self.subTest(status=status):
                operation = f"{status:032x}"
                gate = VideoGateway("synthetic.auth", state=self.state,
                                    client_factory=self.client(httpx.Response(status, text="hidden")))
                code, body = gate.generate(operation, payload())
                self.assertEqual((code, body), (status, b"{}"))
                self.assertEqual(gate.generate(operation, payload())[0], 409)
                with self.client(httpx.Response(code, content=body))() as client:
                    adapter = RemoteGeminiOmni.__new__(RemoteGeminiOmni)
                    adapter._client = client
                    with patch.object(adapter, "_target", return_value=("https://gateway.invalid", {}, True, 10)):
                        with self.assertRaises(VideoProviderError) as error:
                            adapter.generate(source, "synthetic", operation_id=operation)
                    self.assertEqual(str(error.exception), f"http_{status}")
                    self.assertFalse(error.exception.unknown)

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

    def test_only_confirmed_content_block_reaches_adapter_as_a_fixed_signal(self):
        private = "private-user-description"
        response = httpx.Response(400, json={"error": {
            "code": "content_blocked", "message": f"Input blocked: images containing minors. {private}"}})
        gate = VideoGateway("synthetic.auth", state=self.state, client_factory=self.client(response))
        journal = self.root / "diagnostics.jsonl"
        with patch.dict("os.environ", {"RAVUNA_AI_DIAGNOSTICS_LOG": str(journal)}):
            status, body = gate.generate(OPERATION, payload())
        self.assertEqual((status, body), (400, b'{"code":"content_blocked_minors"}'))
        self.assertIn("images containing minors", journal.read_text())
        self.assertNotIn(private, journal.read_text())
        self.assertEqual(gate.generate(OPERATION, payload())[0], 409)
        self.assertEqual(len(self.seen), 1)
        source = self.root / "source.jpg"
        source.write_bytes(JPEG)
        for data, reason in [(body, "content_blocked_minors"), (b"{}", "http_400"),
                             (b'{"code":"content_blocked"}', "content_blocked"),
                             (b'{"code":"content_blocked_untrusted"}', "http_400"),
                             (body + b"unexpected", "http_400")]:
            with self.client(httpx.Response(400, content=data))() as client:
                adapter = RemoteGeminiOmni.__new__(RemoteGeminiOmni)
                adapter._client = client
                with patch.object(adapter, "_target", return_value=("https://gateway.invalid", {}, True, 10)):
                    with self.assertRaises(VideoProviderError) as error:
                        adapter.generate(source, "synthetic", operation_id=OPERATION)
                self.assertEqual(str(error.exception), reason)
                self.assertFalse(error.exception.unknown)

    def test_unexplained_or_technical_rejections_do_not_blame_the_photo(self):
        prompt = "images containing minors"
        request = json.loads(payload())
        request["input"][1]["text"] = prompt + "\nRequired audio: silence"
        for index, (error, expected) in enumerate([
            ({"code": "content_blocked", "message": "Input blocked: " + prompt}, b'{"code":"content_blocked"}'),
            ({"code": "content_blocked", "message": "Input blocked: possibly copyrighted characters"},
             b'{"code":"content_blocked"}'),
            ({"code": "content_blocked", "message": "Your request mentions copyrighted characters."},
             b'{"code":"content_blocked"}'),
            ({"code": "content_blocked", "message": "Not blocked due to copyright restrictions."},
             b'{"code":"content_blocked"}'),
            ({"code": "content_blocked", "message": "I can use copyrighted characters, but not this scene."},
             b'{"code":"content_blocked"}'),
            ({"code": "content_blocked", "message": "I can't generate copyrighted characters."},
             b'{"code":"content_blocked_characters"}'),
            ({"code": "INVALID_ARGUMENT", "message": "invalid format", "input": prompt}, b"{}"),
            ({"code": "safety", "details": [{"description": "Blocked due to copyright restrictions"}]},
             b'{"code":"safety_blocked_copyright"}'),
        ]):
            reply = httpx.Response(400, json={"error": error})
            gateway = VideoGateway("synthetic.auth", state=self.state, client_factory=self.client(reply))
            self.assertEqual(gateway.generate(f"{index:032x}", json.dumps(request).encode()), (400, expected))

    def test_google_message_details_code_and_request_id_are_bounded_and_redacted(self):
        private = "Мария Alice Sample example@example.org +7-921-333-22-11"
        image = base64.b64encode(JPEG).decode()
        key = "test-key-not-for-the-log"
        secret = "credentials-from-unknown-field"
        body = json.loads(payload())
        body["input"][1]["text"] = private
        response = httpx.Response(400, headers={"x-goog-request-id": "goog-fixture-abc123",
                                               "x-request-id": "proxy-id"}, json={
            "error": {"code": 400, "status": "NEW_VIDEO_VALIDATION_ERROR",
                      "message": f"Invalid aspect ratio for image. {private} {key} {image} "
                                 "https://example.org/private?api_key=hidden-secret",
                      "details": [
                          {"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                           "reason": "NEW_ASPECT_CONSTRAINT", "domain": "generativelanguage.googleapis.com",
                           "metadata": {"source": private, "arbitrary": secret}},
                          {"@type": "type.googleapis.com/google.rpc.BadRequest", "fieldViolations": [
                              {"field": "input[0].mime_type", "description": f"Image format is not supported. {secret}",
                               "reason": "NEW_MIME_RULE"},
                              {"field": "input[12].text", "description": f"Invalid value: '{private}'"},
                              {"field": "input[0].data." + secret, "description": key},
                          ]},
                          {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                           "violations": [{"subject": private, "description": "Quota limit exceeded."}]},
                      ]},
        })
        journal = self.root / "diagnostics.jsonl"
        with patch.dict("os.environ", {"RAVUNA_AI_DIAGNOSTICS_LOG": str(journal)}):
            gate = VideoGateway(key, state=self.state, client_factory=self.client(response))
            self.assertEqual(gate.generate(OPERATION, json.dumps(body).encode()), (400, b"{}"))
        raw = journal.read_text()
        for forbidden in (private, "Alice", "Sample", "example.org", "333-22", key, image, secret,
                          "hidden-secret", "proxy-id", "metadata", "subject"):
            self.assertNotIn(forbidden, raw)
        item = json.loads(raw)
        self.assertEqual(item["gemini_error_code"], 400)
        self.assertEqual(item["gemini_code"], "NEW_VIDEO_VALIDATION_ERROR")
        self.assertEqual(item["gemini_reason"], "NEW_ASPECT_CONSTRAINT")
        self.assertEqual(item["gemini_request_id"], "goog-fixture-abc123")
        self.assertTrue(item["gemini_message"].startswith("Invalid aspect ratio for image."))
        violation = item["gemini_details"][1]["fieldViolations"][0]
        self.assertEqual(violation["field"], "input[0].mime_type")
        self.assertTrue(violation["description"].startswith("Image format is not supported."))
        self.assertEqual(violation["reason"], "NEW_MIME_RULE")
        self.assertEqual(item["gemini_details"][2]["violations"], [{"description": "Quota limit exceeded."}])

    def test_google_detail_request_id_and_truncation_keep_the_error_record(self):
        description = "Image aspect ratio is not supported. " * 7
        response = httpx.Response(400, json={"error": {"code": 400, "details": [
            {"@type": "type.googleapis.com/google.rpc.RequestInfo",
             "requestId": "fixture-from-details", "servingData": "private-serving-data"},
            *[{"@type": "type.googleapis.com/google.rpc.BadRequest",
               "fieldViolations": [{"field": "response_format.resolution", "description": description}] * 5}] * 6,
        ]}})
        journal = self.root / "diagnostics.jsonl"
        with patch.dict("os.environ", {"RAVUNA_AI_DIAGNOSTICS_LOG": str(journal)}):
            gate = VideoGateway("synthetic.auth", state=self.state, client_factory=self.client(response))
            self.assertEqual(gate.generate(OPERATION, payload()), (400, b"{}"))
        raw = journal.read_text()
        self.assertNotIn("private-serving-data", raw)
        item = json.loads(raw)
        self.assertEqual(item["gemini_request_id"], "fixture-from-details")
        self.assertEqual(item["gemini_error_code"], 400)
        self.assertTrue(item["gemini_details_truncated"])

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
