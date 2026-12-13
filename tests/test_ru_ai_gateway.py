import base64
import io
import json
import shutil
import ssl
import subprocess
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from PIL import Image

from app.ai_gateway import Gateway, RemoteImageProvider, mock_openai, serve
from app.config import Settings, load_settings
from app.domain import PolicyRejectedError
from app.image_provider import OpenAIImageProvider
from app.openai_client import OpenAIConfigurationError
from app.provider_router import select_image_provider


def png():
    out = io.BytesIO()
    Image.new("RGB", (320, 480), "blue").save(out, "PNG")
    return out.getvalue()


class RuAiGatewayTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.journal = self.root / "receipts.sqlite"
        self.mock = mock_openai()
        self.mock.images.edit = Mock(wraps=self.mock.images.edit)
        self.provider = OpenAIImageProvider(self.mock, "fixture-model", quality="medium")

    def request(self):
        return json.dumps({"id": f"{int(time.time())}-{uuid.uuid4().hex}",
                           "prompt": "Точный тестовый запрос 😀", "images": [
                               base64.b64encode(png()).decode("ascii")]}).encode()

    def test_identical_retry_different_body_and_restart(self):
        gateway = Gateway(self.journal, self.provider)
        raw = self.request()
        first = gateway.edit(raw)
        self.assertEqual(first[0], 200)
        self.assertEqual(first, gateway.edit(raw))
        self.assertEqual(gateway.edit(raw + b" ")[0], 409)
        self.assertEqual(Gateway(self.journal, self.provider).edit(raw)[0], 409)
        self.assertEqual(self.mock.images.edit.call_count, 1)
        args = self.mock.images.edit.call_args.kwargs
        self.assertEqual(args["prompt"], "Точный тестовый запрос 😀")
        self.assertEqual((args["quality"], args["size"], args["output_format"]), ("medium", "1024x1536", "png"))
        self.assertNotIn(base64.b64encode(png()), self.journal.read_bytes())

    def test_policy_error_is_typed_and_no_provider_message_is_returned(self):
        provider = Mock()
        provider.edit_bytes.side_effect = PolicyRejectedError("sensitive original")
        gateway = Gateway(self.journal, provider)
        self.assertEqual(gateway.edit(self.request()), (422, b'{"error":"policy"}'))

    def test_mock_is_never_selected_in_public_or_paid_mode(self):
        settings = Settings(base_dir=self.root, image_provider="openai", openai_image_model="fixture",
                            openai_api_key="", app_env="test",
                            ai_gateway_url="https://127.0.0.1", max_public_access_enabled=True)
        with self.assertRaises(OpenAIConfigurationError):
            select_image_provider(settings)
        with self.assertRaises(OpenAIConfigurationError):
            select_image_provider(replace(settings, max_public_access_enabled=False, payments_enabled=True))

    def test_vdsina_production_photo_route_with_video_off(self):
        # Observed production flag shape; every credential, URL and path here is a fixture.
        env = {"BASE_DIR": str(self.root), "APP_ENV": "production", "IMAGE_PROVIDER": "openai",
               "OPENAI_IMAGE_MODEL": "gpt-image-2", "MAX_PUBLIC_ACCESS_ENABLED": "true",
               "MAX_TRANSPORT_MODE": "polling", "MAX_POLL_OBSERVE_ONLY": "false",
               "PAYMENTS_ENABLED": "true", "PAYMENT_PROVIDER": "robokassa",
               "PAYMENT_WEBHOOK_ENABLED": "true", "PAYMENT_WEBHOOK_LISTENER_ENABLED": "true",
               "ROBOKASSA_MODE": "production", "ROBOKASSA_PRODUCTION_APPROVED": "true",
               "ROBOKASSA_MERCHANT_LOGIN": "fixture", "ROBOKASSA_PASSWORD1": "fixture-1",
               "ROBOKASSA_PASSWORD2": "fixture-2", "PAYMENT_RESULT_URL": "https://example.test/result",
               "AI_GATEWAY_URL": "https://127.0.0.1", "AI_GATEWAY_PRODUCTION_APPROVED": "true"}
        settings = load_settings(environ=env)
        self.assertFalse(settings.video_enabled or settings.video_provider_enabled or settings.video_public_access
                         or settings.video_allowed_user_ids)
        with patch("app.ai_gateway.RemoteImageProvider") as gateway:
            self.assertIs(select_image_provider(settings).provider, gateway.return_value)
            gateway.assert_called_once_with(settings)
        for unsafe in (replace(settings, ai_gateway_production_approved=False),
                       replace(settings, openai_api_key="fixture-not-allowed"),
                       replace(settings, openai_responses_image_enabled=True)):
            with self.assertRaises(OpenAIConfigurationError):
                select_image_provider(unsafe)

    @skipUnless(shutil.which("openssl"), "OpenSSL CLI required")
    def test_mtls_real_transport_with_mock_upstream(self):
        def run(*args):
            return subprocess.run(["openssl", *args], cwd=self.root, check=True, capture_output=True)

        run("req", "-new", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
            "-subj", "/CN=synthetic-root", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-out", "ca.pem", "-keyout", "ca.key")
        for name, ext in (("server", "subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth"),
                          ("client", "subjectAltName=DNS:ravuna-core.internal\nextendedKeyUsage=clientAuth"),
                          ("wrong", "subjectAltName=DNS:wrong.internal\nextendedKeyUsage=clientAuth")):
            run("req", "-new", "-nodes", "-newkey", "rsa:2048", "-subj", f"/CN={name}",
                "-out", f"{name}.csr", "-keyout", f"{name}.key")
            (self.root / "ext").write_text(ext, encoding="ascii")
            run("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                "-CAcreateserial", "-out", f"{name}.pem", "-days", "1", "-extfile", "ext")
        from app.video_gateway import MODEL, VIDEO_GENERATE, VIDEO_METADATA

        pending, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def metadata():
            pending.set()
            if not release.wait(5):
                return 504, b"{}"
            return 200, json.dumps({"name": f"models/{MODEL}"}).encode()

        video = SimpleNamespace(metadata=metadata, generation_enabled=False)
        server = serve(Gateway(self.journal, self.provider), "127.0.0.1", 0,
                       ca=str(self.root / "ca.pem"), cert=str(self.root / "server.pem"),
                       key=str(self.root / "server.key"), video=video)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        settings = Settings(base_dir=self.root, openai_image_model="fixture-model", openai_api_key="",
                            app_env="test", image_provider="openai", demo_min_request_interval_seconds=0,
                            ai_gateway_url=f"https://127.0.0.1:{server.server_port}",
                            ai_gateway_ca=str(self.root / "ca.pem"),
                            ai_gateway_cert=str(self.root / "client.pem"), ai_gateway_key=str(self.root / "client.key"))
        source = self.root / "synthetic.png"
        source.write_bytes(png())
        trusted = ssl.create_default_context(cafile=settings.ai_gateway_ca)
        trusted.load_cert_chain(settings.ai_gateway_cert, settings.ai_gateway_key)
        video_opener = build_opener(ProxyHandler({}), HTTPSHandler(context=trusted))
        from concurrent.futures import ThreadPoolExecutor
        from urllib.error import HTTPError

        def get_metadata():
            with video_opener.open(settings.ai_gateway_url + VIDEO_METADATA, timeout=7) as reply:
                return json.load(reply)

        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(get_metadata)
            try:
                if not pending.wait(4):
                    response.result(timeout=0)
                    self.fail("Video request did not reach the handler")
                self.assertTrue(RemoteImageProvider(settings).edit(source, "Пример").image_bytes.startswith(b"\x89PNG"))
            finally:
                release.set()
            self.assertEqual(response.result(), {"name": f"models/{MODEL}"})
        with self.assertRaises(HTTPError) as error:
            video_opener.open(Request(settings.ai_gateway_url + VIDEO_GENERATE, data=b""), timeout=2)
        self.assertEqual(error.exception.code, 403)
        from app.video_provider import RemoteGeminiOmni

        fake_mp4 = b"\x00\x00\x00\x18ftypisomsynthetic"
        fixture = {"status": "completed", "steps": [{"type": "model_output", "content": [
            {"type": "video", "mime_type": "video/mp4", "data": base64.b64encode(fake_mp4).decode()}]}]}
        video.generate = Mock(return_value=(200, json.dumps(fixture).encode()))
        video.generation_enabled = True
        edited = RemoteGeminiOmni(replace(settings, video_gateway_approved=True))
        self.assertEqual(edited.generate(source, "synthetic", operation_id="a" * 32).mp4, fake_mp4)
        self.assertEqual(video.generate.call_args.args[0], "a" * 32)
        self.assertEqual(json.loads(video.generate.call_args.args[1])["model"], MODEL)
        from app.domain import ProviderUnavailableError
        wrong = replace(settings, ai_gateway_cert=str(self.root / "wrong.pem"), ai_gateway_key=str(self.root / "wrong.key"))
        with self.assertRaises(ProviderUnavailableError):
            RemoteImageProvider(wrong).edit(source, "Пример")
        # TLS 1.3 may reject the missing certificate after connect, while
        # urllib is reading the response, without wrapping the SSL exception.
        no_identity = build_opener(ProxyHandler({}), HTTPSHandler(
            context=ssl.create_default_context(cafile=settings.ai_gateway_ca)))
        for request in (Request(settings.ai_gateway_url + "/v1/edit", data=self.request()),
                        settings.ai_gateway_url + VIDEO_METADATA):
            with self.assertRaises((URLError, ssl.SSLError, ConnectionResetError)):
                no_identity.open(request, timeout=2)
        self.assertEqual(self.mock.images.edit.call_count, 1)

        from app.database import Database
        from app.demo_service import DemoService
        from app.storage import PrivateStorage
        from app.watermark import WatermarkService

        remote = RemoteImageProvider(settings)
        demo = DemoService(settings, Database(settings.database_path), PrivateStorage(settings.users_dir, 1024**2),
                           WatermarkService("ОБРАЗЕЦ", 1024, "JPEG", 82), remote)
        session = demo.start_session("max", "fixture-owner", source)
        initial = demo.commerce.balance(session.user_id).available
        with patch.object(self.provider, "edit_bytes", side_effect=PolicyRejectedError("not logged", reason="characters")):
            with self.assertRaises(PolicyRejectedError) as rejected:
                demo.generate(session.session_id, "Первый запрос", "fixture-policy")
        self.assertEqual(rejected.exception.reason, "characters")
        self.assertNotIn("not logged", str(rejected.exception))
        self.assertEqual(demo.commerce.balance(session.user_id).available, initial)
        first = demo.generate(session.session_id, "Второй запрос", "fixture-success")
        replay = demo.generate(session.session_id, "Второй запрос", "fixture-success")
        self.assertEqual(first.attempt_id, replay.attempt_id)
        self.assertTrue(replay.idempotent_replay)
        self.assertEqual(demo.commerce.balance(session.user_id).available, initial - 1)
        self.assertEqual(self.mock.images.edit.call_count, 2)
