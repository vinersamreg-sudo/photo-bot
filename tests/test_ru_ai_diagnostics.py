import base64
import io
import json
import os
import ssl
import time
import unittest
import uuid
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import httpx
import openai
from PIL import Image

from app.ai_diagnostics import Trace, fault
from app.ai_gateway import Gateway, RemoteImageProvider, mock_openai
from app.domain import ProviderUnavailableError
from app.image_provider import OpenAIImageProvider


class AiDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.log = self.dir / "ai.jsonl"
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"RAVUNA_AI_DIAGNOSTICS_LOG": str(self.log)}).start()
        self.png = self.dir / "not-logged.png"
        Image.new("RGB", (7, 9)).save(self.png)
        self.operation = f"{int(time.time())}-{uuid.uuid4().hex}"
        self.request = httpx.Request("POST", "https://example.test")
        self.private = "PRIVATE_PROMPT_18e0"

    def rows(self):
        if not self.log.exists():
            return []
        value = self.log.read_text()
        self.assertNotIn(self.private, value)
        self.assertNotIn(str(self.png.name), value)
        self.assertNotIn(base64.b64encode(self.png.read_bytes()).decode(), value)
        return [json.loads(row) for row in value.splitlines()]

    def error(self, cls, status, code):
        response = httpx.Response(status, request=self.request, headers={"x-request-id":"req_abc0123456789"})
        return cls(self.private, response=response, body={"code": code, "message":self.private})

    def payload(self):
        return json.dumps({"id":self.operation, "images":[base64.b64encode(self.png.read_bytes()).decode()],
                           "prompt":self.private}).encode()

    def test_upstream_categories_idempotency_and_safe_fields(self):
        scenarios = [
            (self.error(openai.RateLimitError, 429, "rate_limit_exceeded"), "http_429", 429),
            (self.error(openai.RateLimitError, 429, "insufficient_quota"), "http_429", 429),
            (self.error(openai.InternalServerError, 503, "server_error"), "http_5xx", 503),
            (self.error(openai.BadRequestError, 400, "invalid_image"), "invalid_request", 400),
            (self.error(openai.BadRequestError, 400, "moderation_blocked"), "policy", 400),
            (self.error(openai.BadRequestError, 400, self.private), "invalid_request", 400),
            (openai.APIConnectionError(request=self.request, message=self.private), "upstream_connection", None),
            (openai.APITimeoutError(request=self.request), "timeout", None),
            (RuntimeError(self.private), "gateway_error", None),
        ]
        for i, (e, category, status) in enumerate(scenarios):
            with self.subTest(category=category, status=status):
                g = Gateway(self.dir / f"journal{i}.sqlite",
                            OpenAIImageProvider(SimpleNamespace(images=SimpleNamespace(edit=Mock(side_effect=e))), "model"))
                self.assertEqual(g.edit(self.payload(), 1)[0], 422)
                self.assertEqual(g.edit(self.payload(), 2)[0], 422)
                first, second = self.rows()[-2:]
                self.assertEqual(first["operation_id"], second["operation_id"])
                self.assertEqual(first["category"], category)
                self.assertEqual(first["http_status"], status)
                self.assertEqual(first["inputs"], [{"bytes":self.png.stat().st_size,
                                                       "format":"PNG", "width":7, "height":9}])
                self.assertEqual(second["category"], "replayed")
                self.assertEqual((first["attempt"], second["attempt"]), (1, 2))
                if status:
                    self.assertEqual(first["openai_request_id"], "req_abc0123456789")
                g.provider.client.images.edit.assert_called_once()

    def client(self, actions):
        obj = RemoteImageProvider.__new__(RemoteImageProvider)
        obj.url, obj.model, obj.timeout = "https://example.test/v1/edit", "model", 30
        obj.opener = SimpleNamespace(open=Mock(side_effect=actions))
        return obj

    def test_client_transport_timeout_tls_and_correlated_attempts(self):
        obj = self.client([URLError(ConnectionRefusedError(self.private)), URLError(ssl.SSLError(self.private))])
        with self.assertRaises(Exception):
            obj.edit(self.png, self.private)
        a,b = self.rows()
        self.assertEqual((a["category"], b["category"]), ("gateway_connection", "tls_mtls"))
        self.assertEqual((a["retrying"],b["retrying"]), (True,False))
        self.assertEqual((a["attempt"],b["attempt"]), (1,2))
        self.assertEqual(a["operation_id"],b["operation_id"])
        self.assertEqual(fault(URLError(TimeoutError()), "vdsina_hetzner")["category"], "timeout")

    def test_client_and_gateway_share_id_and_no_new_retry_for_bad_response(self):
        provider = mock_openai()
        g = Gateway(self.dir / "journal.sqlite", OpenAIImageProvider(provider, "model"))
        def handle(req, **_):
            st,data = g.edit(req.data, int(req.get_header("X-ravuna-attempt")))
            self.assertEqual(st, 200)
            response = io.BytesIO(b'not a response')
            response.status = 200
            response.headers = Message()
            response.headers["Content-Length"] = str(len(response.getvalue()))
            return response
        obj = self.client([])
        obj.opener.open.side_effect = handle
        with self.assertRaises(ProviderUnavailableError):
            obj.edit(self.png, self.private)
        first,second = self.rows()
        self.assertEqual(first["operation_id"],second["operation_id"])
        self.assertEqual((first["category"],second["category"]), ("success","invalid_or_lost_response"))
        obj.opener.open.assert_called_once()

    def test_usage_allowlist_and_log_cap_do_not_affect_requests(self):
        api = mock_openai()
        response = api.images.edit(image=io.BytesIO(self.png.read_bytes()), prompt="x")
        response.usage = {"input_tokens":27, "output_tokens_details":{"image_tokens":8},
                          "sensitive":self.private}
        response._request_id = "req_abc0123456789"
        api.images.edit = Mock(return_value=response)
        g = Gateway(self.dir/"journal.sqlite", OpenAIImageProvider(api, "model"))
        self.assertEqual(g.edit(self.payload(),1)[0],200)
        self.assertEqual(self.rows()[0]["usage"], {"input_tokens":27, "output_tokens_details":{"image_tokens":8}})
        before = self.log.stat().st_size
        with patch("app.ai_diagnostics.MAX_LOG_BYTES", before):
            Trace(self.operation,"vdsina_hetzner").emit("gateway_result","success",1)
        self.assertEqual(self.log.stat().st_size,before)
