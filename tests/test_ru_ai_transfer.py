"""Response framing, bounded slow writes and replay without a second upstream call."""
import base64
import io
import random
import shutil
import socket
import subprocess
import threading
import time
import unittest
from email.message import Message
from socketserver import TCPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image

from app import ai_gateway as g
from app.config import Settings
from app.domain import ProviderResult, ProviderUnavailableError


class TransferTests(unittest.TestCase):
    def response(self, body=b"x", length="1"):
        r = io.BytesIO(body)
        r.headers = Message()
        if length is not None:
            r.headers["Content-Length"] = length
        return r

    def test_bad_framing_fails_without_retry(self):
        for length in [None, "0", "-1", str(g.MAX_BODY + 1), "1, 1"]:
            with self.subTest(length=length), self.assertRaises(ValueError):
                g._read_reply_body(self.response(length=length))
        r = self.response()
        r.headers["Content-Length"] = "1"
        with self.assertRaises(ValueError):
            g._read_reply_body(r)
        r = self.response()
        r.headers["Transfer-Encoding"] = "chunked"
        with self.assertRaises(ValueError):
            g._read_reply_body(r)
        with self.assertRaises(g.IncompleteGatewayBody) as raised:
            g._read_reply_body(self.response(b'{"image":', "5000"))
        self.assertEqual((raised.exception.expected, raised.exception.received), (5000, 9))

    def test_write_deadline_holds_even_when_each_chunk_completes(self):
        connection, writer = Mock(), Mock()
        data = b"x" * (g.REPLY_CHUNK * 3)
        with patch.object(g.time, "monotonic", side_effect=[0, 0.5, 1.0]), self.assertRaises(TimeoutError):
            g._write_reply_body(connection, writer, data, 1.0)
        self.assertEqual(writer.write.call_count, 2)
        self.assertEqual([x.args[0] for x in connection.settimeout.call_args_list], [1, 0.5])

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI required")
    def test_large_mtls_slow_and_interrupted_response(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp)
            def openssl(*args):
                subprocess.run(["openssl", *args], cwd=p, check=True, capture_output=True)
            openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=test-ca", "-keyout", "ca.key", "-out", "ca.pem")
            for name, extension in [("server", "IP:127.0.0.1"), ("client", "DNS:ravuna-core.internal")]:
                (p / "ext").write_text(f"subjectAltName={extension}\n", encoding="ascii")
                openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=test",
                        "-keyout", f"{name}.key", "-out", f"{name}.csr")
                openssl("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                        "-CAcreateserial", "-extfile", "ext", "-days", "1", "-out", f"{name}.pem")
            # An actual synthetic PNG (~12 MiB), serialized to ~16 MiB of base64 JSON.
            image = Image.frombytes("RGB", (2048, 2048), random.Random(42).randbytes(2048 * 2048 * 3))
            raw = io.BytesIO()
            image.save(raw, "PNG", compress_level=0)
            result = raw.getvalue()
            self.assertTrue(12 * 1024**2 <= len(result) <= g.MAX_IMAGE)
            provider = Mock()
            provider.edit_bytes.return_value = ProviderResult(image_bytes=result, http_status=200)
            gateway = g.Gateway(p / "receipts.sqlite", provider)
            cert = str(p / "server.pem")
            key = str(p / "server.key")
            ca = str(p / "ca.pem")
            with g.serve(gateway, "127.0.0.1", 0, ca=ca, cert=cert, key=key) as server:
                # Force backpressure even for loopback. Separate from the production code.
                parent_accept = TCPServer.get_request
                def accept(instance):
                    conn, addr = parent_accept(instance)
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
                    return conn, addr
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                socket_patch = patch.object(TCPServer, 'get_request', accept)
                socket_patch.start()
                worker.start()
                try:
                    settings = Settings(base_dir=p, openai_api_key="", openai_image_model="fixture", app_env="test",
                                        ai_gateway_url=f"https://127.0.0.1:{server.server_port}",
                                        ai_gateway_ca=ca, ai_gateway_cert=str(p / "client.pem"),
                                        ai_gateway_key=str(p / "client.key"))
                    source = p / "input.png"
                    Image.new("RGB", (16, 16)).save(source)
                    client = g.RemoteImageProvider(settings)
                    real_open = client.opener.open
                    frames = []
                    class SlowReader:
                        def __init__(self, resp):
                            self.resp = resp
                            self.status = resp.status
                            self.headers = resp.headers
                        def __enter__(self):
                            return self
                        def __exit__(self, *_):
                            self.resp.close()
                        def read(self, n):
                            time.sleep(0.4)
                            data = io.BytesIO()
                            while n:
                                buf = self.resp.read(min(n, 65536))
                                if not buf:
                                    break
                                data.write(buf)
                                n -= len(buf)
                                time.sleep(0.003)
                            return data.getvalue()
                    def slow(req, **kw):
                        frames.append((req.data,req.get_header("X-ravuna-attempt")))
                        return SlowReader(real_open(req, **kw))
                    with patch.object(client.opener, "open", side_effect=slow):
                        # A single sendall with the old inherited limit, time-scaled for CI.
                        def legacy(connection, output, data, _deadline):
                            connection.settimeout(.12)
                            output.write(data)
                        with patch.object(g, "_write_reply_body", side_effect=legacy):
                            with self.assertRaisesRegex(ProviderUnavailableError, "Incomplete"):
                                client.edit(source, "synthetic")
                        self.assertEqual(provider.edit_bytes.call_count, 1)
                        self.assertEqual(len(frames), 2)
                        self.assertEqual(frames[0][0], frames[1][0])
                        self.assertEqual([x[1] for x in frames], ["1","2"])
                        frames.clear()
                        self.assertEqual(client.edit(source, "synthetic").image_bytes, result)
                        self.assertEqual(provider.edit_bytes.call_count, 2)
                        self.assertEqual(len(frames),1)
                    interrupted = False
                    writer = g._write_reply_body
                    def break_first(connection, output, data, deadline):
                        nonlocal interrupted
                        if not interrupted:
                            interrupted = True
                            output.write(data[:32768])
                            raise TimeoutError("synthetic short write")
                        return writer(connection, output, data, deadline)
                    with patch.object(g, "_write_reply_body", side_effect=break_first):
                        self.assertEqual(client.edit(source, "synthetic").image_bytes, result)
                    self.assertEqual(provider.edit_bytes.call_count, 3)
                    # Cache is RAM-only; a process restart will not repeat the upstream.
                    first_body = frames[0][0]
                    self.assertEqual(g.Gateway(p/"receipts.sqlite", provider).edit(first_body)[0],409)
                    self.assertEqual(provider.edit_bytes.call_count, 3)
                    self.assertNotIn(base64.b64encode(result)[:256], (p/"receipts.sqlite").read_bytes())
                finally:
                    server.shutdown()
                    worker.join(3)
                    socket_patch.stop()
