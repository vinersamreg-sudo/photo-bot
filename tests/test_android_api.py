import base64
from contextlib import closing
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import httpx
from PIL import Image

from app.android_api import AndroidAPI, PREFIX, server
from app.android_closed import ClosedAndroid
from app.admin_journal import AdminJournal
from scripts.confirm_android_link import confirm
from app.config import Settings
from app.database import Database
from app.demo_service import DemoService
from app.image_provider import FakeImageProvider
from app.payment_webhook import PaymentWebhookServer
from app.payments import build_payment_service
from app.storage import PrivateStorage
from app.video_provider import VideoResult
from app.watermark import WatermarkService


class AndroidTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        policy = json.dumps({"revision":"fixture", "document_sha256":"a"*64, "scopes":{
            k: {"name":"Fixture","geography":"global"} for k in ("openai_photo","gemini_video")
        }}).encode()
        s = Settings("", "fake", "test", base, image_provider="openai", gemini_api_key="not-used",
                     pd_consent_policy_sha256=hashlib.sha256(policy).hexdigest(),
                     payments_enabled=True, payment_provider="robokassa", robokassa_merchant_login="fixture",
                     robokassa_password1="fixture-one", robokassa_password2="fixture-two",
                     video_enabled=True, video_provider_enabled=True, video_daily_budget_cents=100)
        db = Database(s.database_path)
        (s.data_dir/"pd-consent-policy.json").write_bytes(policy)
        src = base/"synthetic.jpg"
        Image.new("RGB",(640,640),"blue").save(src)
        self.data = {"photo":base64.b64encode(src.read_bytes()).decode(), "key":"d"*32,
                     "prompt":"Тёплый свет", "kind":"general"}
        self.demo = DemoService(s,db,PrivateStorage(s.users_dir, 1024**2),
                                WatermarkService("Ravuna",512,"JPEG",90), FakeImageProvider())
        self.pay = build_payment_service(s,db)
        self.addCleanup(self.pay.provider.close)
        self.api = AndroidAPI(self.demo,self.pay,registration=True)
        srv = server(self.api)
        threading.Thread(target=srv.serve_forever, args=(.03,),daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{srv.server_port}{PREFIX}",trust_env=False)
        self.addCleanup(self.client.close)
        self.login()

    def post(self,path,body=None,code=200):
        response = self.client.post(path,json=body or {})
        self.assertEqual(response.status_code,code,response.text[:120] if code!=response.status_code else "")
        return response

    def login(self,name="test1",mode="register"):
        result = self.post(mode,{"login":name,"password":"test-only-pass"}).json()
        self.client.headers["Authorization"]="Bearer "+result["session"]

    def accept(self):
        info = self.post("account").json()
        self.post("accept",dict(offer=True,consent=True,policy=info["policy"],revision=info["revision"]))

    def test_photo_replay_and_privacy(self):
        self.post("photo",self.data,403)
        self.accept()
        count = self.post("account").json()["edits"]
        result = self.post("photo",self.data)
        self.assertEqual(result.content[:2],b"\xff\xd8")
        self.assertEqual(result.content,self.post("photo",self.data).content)
        account = self.post("account").json()
        self.assertEqual(count-1,account["edits"])
        work = {"id":account["photos"][0]["id"]}
        self.assertEqual(result.content,self.post("preview",work).content)
        self.login("test2")
        self.post("preview",work,404)
        self.post("original",work,404)
        self.login(mode="login")
        self.post("revoke")
        self.post("photo",self.data,403)
        self.post("logout")
        self.post("account",code=401)

    @patch("app.video_orders.export_available",return_value=True)
    def test_owner_only_no_external_clients(self,_):
        s = self.demo.settings
        invitation = "fixture-invitation"
        closed = ClosedAndroid(s.data_dir/"android-closed",hashlib.sha256(invitation.encode()).hexdigest(),
                               s.pd_consent_policy_sha256)
        self.addCleanup(closed.pay.provider.close)
        closed.settings.data_dir.joinpath("pd-consent-policy.json").write_bytes(
            (s.data_dir/"pd-consent-policy.json").read_bytes())
        srv = server(closed)
        threading.Thread(target=srv.serve_forever,args=(.03,),daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.client.base_url=f"http://127.0.0.1:{srv.server_port}{PREFIX}"
        signup=dict(login="owner",password="test-only-pass")
        self.post("register",signup,403)
        signup["invite"]=invitation
        token=self.post("register",signup).json()["session"]
        self.post("register",dict(signup,login="other"),403)
        self.client.headers["Authorization"]="Bearer "+token
        self.accept()
        info=self.post("account").json()
        for path,body in (("package",dict(code=info["packages"][0]["code"],key="a"*32)),("video",self.data)):
            checkout=self.post(path,body).json()
            self.assertNotIn("url",checkout)
            for _ in range(2):
                self.post("test-payment",checkout)
        self.assertEqual(self.post("account").json()["edits"],info["edits"]+2)
        self.assertIn("пакеты 1",AdminJournal(s.database_path,s.users_dir).android_counts())
        pair=self.post("pair",signup).json()["proof"]
        with closing(closed.db.connect()) as test, closing(self.demo.database.connect()) as live:
            self.assertEqual(confirm(test,live,closed.demo.clock()),0)
            live.execute("INSERT INTO users(id,platform,platform_user_id,created_at) VALUES('u','max','x','now')")
            live.execute("""INSERT INTO service_feedback(id,user_id,message,created_at,source_screen,event_key)
                           VALUES('feedback','u',?,?,'main',?)""",(pair,closed.demo.clock().isoformat(),"e"*64))
            self.assertEqual(confirm(test,live,closed.demo.clock()),1)
            self.assertEqual(confirm(test,live,closed.demo.clock()),0)

    def test_package_grant_and_original_once(self):
        self.accept()
        self.post("photo",self.data)
        info = self.post("account").json()
        work = {"id":info["photos"][0]["id"]}
        buy = dict(code=info["packages"][0]["code"],key="f"*32)
        url = self.post("package",buy).json()["url"]
        self.assertEqual(self.post("package",buy).json()["url"],url)
        token = url.split("/")[-1]
        invoice = self.pay.order_by_public_token(token).provider_invoice_id
        sig = hashlib.sha256(f"49.00:{invoice}:fixture-two:Shp_order={token}".encode()).hexdigest()
        fields = dict(InvId=str(invoice),OutSum="49.00",Shp_order=token,SignatureValue=sig)
        for _ in range(2):
            self.assertTrue(self.pay.process_webhook(fields,method="POST",path="/payments/robokassa/result").accepted)
        self.assertEqual(self.post("account").json()["edits"],info["edits"]+2)
        self.assertEqual(self.post("original",work).content,self.post("original",work).content)
        self.assertEqual(self.post("account").json()["originals"],info["originals"])

    @patch("app.video_orders.export_available",return_value=True)
    def test_video_payment_and_download(self,_):
        self.accept()
        info = self.post("video",self.data).json()
        self.assertEqual(info,self.post("video",self.data).json())
        jobs = self.pay.video
        token = info["url"].split("/")[-1]
        job = jobs.row(token=token)
        invoice = job["invoice_id"]
        self.assertEqual(job["price_minor"],19900)
        self.post("mp4",info,404)
        webhook = PaymentWebhookServer(self.pay,"127.0.0.1",0,"/result")
        webhook.start()
        self.addCleanup(webhook.stop)
        url = f"http://127.0.0.1:{webhook.bound_port}/payment/success/{token}"
        returned = self.client.get(url)
        self.assertEqual(returned.status_code,200)
        self.assertNotIn("max.ru",returned.text)
        self.assertFalse(jobs.row(token=token)["paid_at"])
        sig = hashlib.sha256(f"199.00:{invoice}:fixture-two:Shp_order={token}".encode()).hexdigest()
        fields = dict(InvId=str(invoice),OutSum="199.00",Shp_order=token,SignatureValue=sig)
        self.assertEqual(jobs.accept(dict(fields,SignatureValue="bad"))[0],400)
        for _ in range(2):
            self.assertEqual(jobs.accept(fields)[0],200)
        adapter = Mock()
        adapter.generate.return_value=VideoResult(b"fixture",{},420000,2500)
        self.assertIsNone(jobs.claim())
        for _ in range(2):
            jobs.generate_one(adapter,channel="android",exporter=lambda src,dst,*_: dst.write_bytes(src.read_bytes()))
        adapter.generate.assert_called_once()
        jobs.notify_buyer_one(lambda *_: self.fail("unexpected MAX notification"))
        jobs.deliver_one(lambda *_: self.fail("unexpected MAX delivery"))
        self.assertEqual(self.post("mp4",info).content,b"fixture")
        self.assertEqual(jobs.row(token=token)["state"],"generated")
        self.post("received",info)
        self.post("received",info)
        self.assertEqual(jobs.row(token=token)["state"],"delivered")
        self.login("test2")
        self.post("mp4",info,404)
        self.post("received",info,404)
