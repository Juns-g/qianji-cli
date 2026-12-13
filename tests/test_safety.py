# -*- coding: utf-8 -*-
"""qianji-cli 新增高风险行为的定向离线测试：凭证链、dry-run、资产余额核验、
改账关联资产、审计日志、写前去重、只读模式、增量缓存。不连网络。"""
import base64
import io
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from qianji_cli import cli, credentials  # noqa: E402
from qianji_cli.client import QianjiClient, QianjiError  # noqa: E402
from test_write import FakeServer, PLAIN_BILL, _seed_global_category  # noqa: E402

TOKEN = "tok-SECRET-0123456789abcdef0123"


def _client(server, **kw):
    return QianjiClient(
        session={"uid": "u-test", "utoken": TOKEN, "devid": "d"},
        fetcher=server, sleeper=lambda s: None, **kw)


def _asset(server, aid, money="100.00", atype="1", currency="CNY", name=None):
    server.assets[aid] = {"id": aid, "name": name or f"资产{aid}", "money": money,
                          "type": atype, "status": "0", "currency": currency}


def _run(argv, server, env=None):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env or {}), \
            mock.patch.object(cli.sys.stdin, "isatty", return_value=False), \
            redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv, client_factory=lambda: _client(server))
    return code, out.getvalue(), err.getvalue()


# ------------------------------------------------------------ 凭证链
class CredentialChainTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td)
        self.plist = os.path.join(self.td, "prefs.plist")

    def _write_plist(self, uid="uid-123", token="t" * 32, devid="DEV-UUID",
                     account_value=None):
        prefs = {
            "flutter.u_account_datav2": account_value or
            credentials.encrypt_plist_value(json.dumps({"id": uid, "name": "x"})),
            f"flutter.u_actok2_{uid}": credentials.encrypt_plist_value(token),
            "flutter.local_device_id": devid,
        }
        with open(self.plist, "wb") as fh:
            plistlib.dump(prefs, fh)

    def _never_session(self):
        raise AssertionError("session.json 不应被读取")

    def test_env_wins_over_plist(self):
        self._write_plist()
        env = {"QIANJI_UID": "envuid", "QIANJI_TOKEN": "envtok", "QIANJI_DEVID": "envdev"}
        session, source = credentials.resolve_credentials(
            env=env, plist_path=self.plist, platform="darwin",
            session_loader=self._never_session)
        self.assertEqual(source, "env")
        self.assertEqual(session, {"uid": "envuid", "utoken": "envtok", "devid": "envdev"})

    def test_partial_env_is_explicit_error(self):
        with self.assertRaises(QianjiError) as ctx:
            credentials.resolve_credentials(
                env={"QIANJI_UID": "only"}, plist_path=self.plist,
                platform="darwin", session_loader=self._never_session)
        self.assertEqual(ctx.exception.code, "CREDENTIAL_ENV")

    def test_plist_decrypts_and_writes_nothing(self):
        self._write_plist(uid="uid-123", token="T" * 32, devid="DEV-UUID")
        config_dir = os.path.join(self.td, "config")
        with mock.patch.dict(os.environ, {"QIANJI_CONFIG_DIR": config_dir}):
            session, source = credentials.resolve_credentials(
                env={}, plist_path=self.plist, platform="darwin",
                session_loader=self._never_session)
        self.assertEqual(source, "plist")
        self.assertEqual(session, {"uid": "uid-123", "utoken": "T" * 32,
                                   "devid": "DEV-UUID"})
        self.assertFalse(os.path.exists(config_dir))
        self.assertEqual(os.listdir(self.td), ["prefs.plist"])

    def test_plist_bad_padding_fails_loudly(self):
        # 用错误密钥加密 → 用正确密钥解出的填充几乎必然无效
        wrong = credentials.encrypt_plist_value(
            json.dumps({"id": "u"}), key=b"\x01" * 32)
        raw = credentials.aes256_ctr(
            credentials.PLIST_KEY, credentials.PLIST_IV, base64.b64decode(wrong))
        if 1 <= raw[-1] <= 16 and raw[-raw[-1]:] == bytes([raw[-1]]) * raw[-1]:
            self.skipTest("随机填充恰好合法")
        self._write_plist(account_value=wrong)
        with self.assertRaises(QianjiError) as ctx:
            credentials.resolve_credentials(
                env={}, plist_path=self.plist, platform="darwin",
                session_loader=self._never_session)
        self.assertEqual(ctx.exception.code, "CREDENTIAL_PLIST")
        self.assertIn("填充", ctx.exception.message)

    def test_non_darwin_falls_back_to_session(self):
        self._write_plist()
        session, source = credentials.resolve_credentials(
            env={}, plist_path=self.plist, platform="linux",
            session_loader=lambda: {"uid": "s", "utoken": "st", "devid": "sd"})
        self.assertEqual(source, "session")
        self.assertEqual(session["uid"], "s")

    def test_aes_ctr_matches_openssl(self):
        if shutil.which("openssl") is None:
            self.skipTest("openssl 不可用")
        data = os.urandom(45)
        ref = subprocess.run(
            ["openssl", "enc", "-aes-256-ctr", "-K", credentials.PLIST_KEY.hex(),
             "-iv", credentials.PLIST_IV.hex()],
            input=data, capture_output=True, check=True).stdout
        self.assertEqual(
            credentials.aes256_ctr(credentials.PLIST_KEY, credentials.PLIST_IV, data), ref)


# ------------------------------------------------------------ dry-run / 只读
class DryRunTest(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state)
        self.env = {"QIANJI_STATE_DIR": self.state}

    def test_add_without_confirm_sends_no_write_and_shows_assetid(self):
        server = _seed_global_category(FakeServer())
        _asset(server, "777", name="测试卡")
        code, out, err = _run(["add", "--money", "0.01", "--category", "三餐",
                               "--asset", "测试卡", "--remark", "DRYRUN"], server, self.env)
        self.assertEqual(code, 0, err)
        self.assertNotIn("/bill/syncall", server.calls)
        self.assertIn("DRY-RUN", out)
        self.assertIn('"assetid":777', out)
        self.assertEqual(server.assets["777"]["money"], "100.00")
        self.assertFalse(os.path.exists(os.path.join(self.state, "audit.jsonl")))

    def test_add_dry_run_never_pulls_full_ledger(self):
        server = _seed_global_category(FakeServer())
        client = _client(server)
        with mock.patch.object(client, "sync_pull_all",
                               side_effect=AssertionError("不应全量拉账单")), \
                mock.patch.object(client, "sync_pull_raw",
                                  side_effect=AssertionError("不应全量拉账单")), \
                mock.patch.dict(os.environ, self.env), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(["add", "--money", "1.00", "--category", "三餐",
                             "--remark", "x"], client_factory=lambda: client)
        self.assertEqual(code, 0)

    def test_dangerous_delete_dry_run_needs_no_yes_and_sends_nothing(self):
        server = FakeServer([PLAIN_BILL])
        code, out, err = _run(["delete", "--id", PLAIN_BILL["id"]], server, self.env)
        self.assertEqual(code, 0, err)
        self.assertNotIn("/bill/syncall", server.calls)
        self.assertIn(PLAIN_BILL["id"], server.store)
        self.assertIn("删除账单", out)

    def test_dangerous_delete_with_confirm_still_requires_yes(self):
        server = FakeServer([PLAIN_BILL])
        code, _out, err = _run(["delete", "--id", PLAIN_BILL["id"], "--confirm"],
                               server, self.env)
        self.assertEqual(code, 1)
        self.assertIn("CONFIRM_REQUIRED", err)
        self.assertNotIn("/bill/syncall", server.calls)

    def test_card_add_dry_run_masks_card_number(self):
        server = FakeServer()
        cardno = "6222021234567890"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(cli.sys, "stdin", io.StringIO(cardno + "\n")), \
                redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["card-add", "--cardno-stdin", "--bank", "测试行"],
                            client_factory=lambda: _client(server))
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("DRY-RUN", out.getvalue())
        self.assertNotIn(cardno, out.getvalue() + err.getvalue())
        self.assertNotIn("/usercard/submit", server.calls)

    def test_read_only_client_blocks_writes_before_transport(self):
        server = FakeServer([PLAIN_BILL])
        client = _client(server, read_only=True)
        with self.assertRaises(QianjiError) as ctx:
            client.delete_bill(PLAIN_BILL["id"])
        self.assertEqual(ctx.exception.code, "READ_ONLY")
        self.assertNotIn("/bill/syncall", server.calls)


# ------------------------------------------------------------ 资产余额核验
class AssetBalanceTest(unittest.TestCase):
    def _server(self, **asset_kw):
        server = FakeServer()
        server.link_bill_assets = True
        _asset(server, "777", **asset_kw)
        return server

    def test_expense_with_asset_payload_and_balance_verified(self):
        server = self._server()
        out = _client(server).create_bill("-1", "10", "12.34", assetid="777")
        self.assertEqual(server.store[out["id"]]["assetid"], "777")
        self.assertTrue(out["balance_verified"])
        self.assertEqual(out["balance_check"]["expected_delta"], "-12.34")
        self.assertEqual(server.assets["777"]["money"], "87.66")

    def test_income_adds(self):
        server = self._server()
        out = _client(server).create_bill("-1", "10", "5.00", bill_type=1, assetid="777")
        self.assertTrue(out["balance_verified"])
        self.assertEqual(out["balance_check"]["actual_delta"], "5.00")

    def test_balance_mismatch_on_plain_asset_is_unconfirmed(self):
        server = self._server()
        server.balance_skew = "-1.00"
        with self.assertRaises(QianjiError) as ctx:
            _client(server).create_bill("-1", "10", "2.00", assetid="777")
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertFalse(ctx.exception.details["retryable"])

    def test_foreign_asset_reports_unverified_without_failing(self):
        server = self._server(currency="USD")
        out = _client(server).create_bill("-1", "10", "2.00", assetid="777")
        self.assertTrue(out["verified"])
        self.assertFalse(out["balance_verified"])
        self.assertIn("外币", out["balance_check"]["reason"])

    def test_credit_asset_mismatch_is_soft(self):
        server = self._server(atype="2", money="-50.00")
        server.balance_skew = "4.00"
        out = _client(server).create_bill("-1", "10", "2.00", assetid="777")
        self.assertFalse(out["balance_verified"])

    def test_unknown_asset_rejected_before_write(self):
        server = self._server()
        with self.assertRaises(QianjiError) as ctx:
            _client(server).create_bill("-1", "10", "2.00", assetid="999")
        self.assertEqual(ctx.exception.code, "ASSET_NOT_FOUND")
        self.assertNotIn("/bill/syncall", server.calls)


class EditAssetBillTest(unittest.TestCase):
    def _server(self, bill):
        server = FakeServer([bill])
        server.link_bill_assets = True
        _asset(server, "777", money="80.00", name="旧卡")
        _asset(server, "888", money="50.00", name="新卡")
        return server

    def test_move_asset_and_money_verifies_both_balances(self):
        bill = dict(PLAIN_BILL, assetid="777", fromact="旧卡", descinfo="旧卡")
        server = self._server(bill)
        out = _client(server).update_bill(bill["id"], money="25.00", assetid="888")
        stored = server.store[bill["id"]]
        self.assertEqual(str(stored["assetid"]), "888")
        self.assertEqual(stored["fromact"], "新卡")
        self.assertEqual(str(stored["status"]), "2")
        self.assertEqual(stored["id"], bill["id"])
        self.assertTrue(out["balance_verified"])
        checks = {c["asset_id"]: c for c in out["balance_checks"]}
        self.assertEqual(checks["777"]["actual_delta"], "20.00")   # 旧资产回滚
        self.assertEqual(checks["888"]["actual_delta"], "-25.00")  # 新资产扣款

    def test_remark_only_on_asset_bill_skips_balance(self):
        bill = dict(PLAIN_BILL, assetid="777")
        server = self._server(bill)
        out = _client(server).update_bill(bill["id"], remark="只改备注")
        self.assertTrue(out["verified"])
        self.assertNotIn("balance_checks", out)

    def test_foreign_and_related_bills_still_refused(self):
        # 带图片的账单在第二轮放开（见 BillImageTest）；外币与关联退款仍拒绝。
        for bill in (dict(PLAIN_BILL, assetid="777", extra={"curr": {"ss": "USD"}}),
                     dict(PLAIN_BILL, assetid="777", extra={"rfds": {"1": {}}})):
            server = self._server(bill)
            with self.assertRaises(QianjiError) as ctx:
                _client(server).update_bill(bill["id"], money="1.00")
            self.assertIn(ctx.exception.code, ("WRITE_SCENARIO", "RELATED_BILL"))
            self.assertNotIn("/bill/syncall", server.calls)


# ------------------------------------------------------------ 审计 / 去重
class AuditAndDuplicateTest(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state)
        self.env = {"QIANJI_STATE_DIR": self.state}

    def test_confirmed_delete_appends_audit_without_token(self):
        server = FakeServer([PLAIN_BILL])
        code, _out, err = _run(["--yes", "delete", "--id", PLAIN_BILL["id"],
                                "--confirm"], server, self.env)
        self.assertEqual(code, 0, err)
        path = os.path.join(self.state, "audit.jsonl")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn(TOKEN, text)
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["command"], "delete")
        self.assertEqual(row["uid"], "u-test")
        self.assertEqual(row["before"][0]["id"], PLAIN_BILL["id"])
        self.assertEqual(row["writes"][0]["path"], "/bill/syncall")
        self.assertEqual(row["writes"][0]["result"]["del_ids"], [PLAIN_BILL["id"]])
        self.assertTrue(row["verified"])
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        code, out, _ = _run(["audit", "--json"], server, self.env)
        self.assertEqual(json.loads(out)["count"], 1)

    def _dup_server(self):
        server = _seed_global_category(FakeServer())
        today = int(time.time())
        server.store["1700000000000100009"] = dict(
            PLAIN_BILL, id="1700000000000100009", money="9.90", remark="咖啡",
            time=str(today))
        return server

    def test_duplicate_blocks_confirmed_add(self):
        server = self._dup_server()
        code, _out, err = _run(["add", "--money", "9.90", "--category", "三餐",
                                "--remark", "咖啡", "--confirm"], server, self.env)
        self.assertEqual(code, 1)
        self.assertIn("DUPLICATE_SUSPECT", err)
        self.assertNotIn("/bill/syncall", server.calls)

    def test_duplicate_only_warns_in_dry_run(self):
        server = self._dup_server()
        code, _out, err = _run(["add", "--money", "9.90", "--category", "三餐",
                                "--remark", "咖啡"], server, self.env)
        self.assertEqual(code, 0)
        self.assertIn("DUPLICATE_WARNING", err)
        self.assertNotIn("/bill/syncall", server.calls)

    def test_allow_duplicate_writes(self):
        server = self._dup_server()
        code, _out, err = _run(["add", "--money", "9.90", "--category", "三餐",
                                "--remark", "咖啡", "--allow-duplicate", "--confirm"],
                               server, self.env)
        self.assertEqual(code, 0, err)
        self.assertIn("/bill/syncall", server.calls)


# ------------------------------------------------------------ 增量缓存
class BillCacheTest(unittest.TestCase):
    def test_second_run_sends_server_watermark_back(self):
        state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state_dir)
        server = FakeServer([PLAIN_BILL])
        bodies = []

        def fetcher(url, headers, body):
            if url.endswith("/syncv2/pull"):
                bodies.append(body)
            return server(url, headers, body)

        def factory():
            return QianjiClient(session={"uid": "u-test", "utoken": TOKEN, "devid": "d"},
                                fetcher=fetcher, sleeper=lambda s: None)

        for _ in range(2):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"QIANJI_STATE_DIR": state_dir}), \
                    redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(cli.main(["bills", "--cache", "--limit", "0"],
                                          client_factory=factory), 0)
            self.assertIn("共 1 笔", out.getvalue())
        from urllib.parse import parse_qs
        self.assertEqual(parse_qs(bodies[0])["lasttimes"], ["0"])
        self.assertEqual(json.loads(parse_qs(bodies[-1])["lasttimes"][0]), {"-1": "1"})


# ------------------------------------------------------------ 账单图片
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 16


class BillImageTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td)

    def _file(self, name, content):
        path = os.path.join(self.td, name)
        with open(path, "wb") as fh:
            fh.write(content)
        return path

    def _client(self, server, events, fail_on=None):
        def fetcher(url, headers, body):
            path = url.replace("https://api.qianjiapp.com", "")
            events.append(path)
            if path == "/common/uploadtoken":
                self.assertIn("dt=1", body)
                return json.dumps({"ec": 200, "data": {"v": "up-token"}})
            return server(url, headers, body)

        client = QianjiClient(session={"uid": "u-test", "utoken": TOKEN, "devid": "d"},
                              fetcher=fetcher, sleeper=lambda s: None)

        def fake_post(url, token, key, content, upload_name, mime, code):
            if fail_on is not None and len([e for e in events if e == "qiniu"]) == fail_on:
                raise QianjiError(code, "boom")
            events.append("qiniu")
            self.assertEqual(token, "up-token")
            self.assertRegex(key, r"^[0-9a-f]{32}$")
            return {"key": key}

        client._qiniu_post = fake_post
        return client

    def test_magic_number_and_limits(self):
        from qianji_cli import images
        self.assertEqual(images.load_image(self._file("a.bin", PNG)).mime, "image/png")
        self.assertEqual(images.load_image(self._file("b", JPEG)).kind, "jpeg")
        self.assertEqual(images.load_image(self._file("c.webp", WEBP)).kind, "webp")
        for name, content in (("fake.jpg", b"GIF89a" + b"\x00" * 20), ("empty.png", b"")):
            with self.assertRaises(images.ImageError):
                images.load_image(self._file(name, content))
        with self.assertRaises(images.ImageError) as ctx:
            images.load_images([self._file(f"{i}.png", PNG) for i in range(7)])
        self.assertEqual(ctx.exception.code, "IMAGE_COUNT")
        big = self._file("big.png", PNG)
        with mock.patch.object(images, "MAX_IMAGE_BYTES", 10):
            with self.assertRaises(images.ImageError):
                images.load_image(big)

    def test_dry_run_add_does_not_request_token_or_upload(self):
        server = _seed_global_category(FakeServer())
        events = []
        state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state_dir)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"QIANJI_STATE_DIR": state_dir}), \
                redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["add", "--money", "1.00", "--category", "三餐",
                             "--image", self._file("receipt.png", PNG)],
                            client_factory=lambda: self._client(server, events))
        self.assertEqual(code, 0, err.getvalue())
        self.assertNotIn("/common/uploadtoken", events)
        self.assertNotIn("qiniu", events)
        self.assertNotIn("/bill/syncall", events)
        text = out.getvalue()
        self.assertIn("receipt.png", text)
        self.assertIn(f"{len(PNG)} 字节", text)
        self.assertIn("image/png", text)

    def test_confirm_uploads_first_then_submits_keys_and_verifies(self):
        from qianji_cli import images
        server = FakeServer()
        events = []
        client = self._client(server, events)
        imgs = images.load_images([self._file("a.png", PNG), self._file("b.jpg", JPEG)])
        out = client.create_bill("-1", "10", "3.00", images=imgs)
        self.assertEqual(events[:4], ["/common/uploadtoken", "qiniu", "qiniu", "/bill/syncall"])
        self.assertEqual(server.store[out["id"]]["images"], out["images"])
        self.assertEqual(len(out["images"]), 2)
        self.assertTrue(out["verified"])

    def test_upload_failure_lists_uploaded_keys_and_skips_bill(self):
        from qianji_cli import images
        server = FakeServer()
        events = []
        client = self._client(server, events, fail_on=1)
        imgs = images.load_images([self._file("a.png", PNG), self._file("b.png", PNG)])
        with self.assertRaises(QianjiError) as ctx:
            client.create_bill("-1", "10", "3.00", images=imgs)
        self.assertEqual(ctx.exception.code, "IMAGE_UPLOAD")
        self.assertEqual(len(ctx.exception.details["uploaded_keys"]), 1)
        self.assertNotIn("/bill/syncall", events)

    def test_bill_rejected_after_upload_reports_keys(self):
        from qianji_cli import images
        server = FakeServer()
        server.syncall_accept_limit = 0
        events = []
        client = self._client(server, events)
        imgs = images.load_images([self._file("a.png", PNG)])
        with self.assertRaises(QianjiError) as ctx:
            client.create_bill("-1", "10", "3.00", images=imgs)
        self.assertEqual(len(ctx.exception.details["uploaded_keys"]), 1)
        self.assertIn(ctx.exception.details["uploaded_keys"][0], ctx.exception.message)

    def test_edit_keeps_appends_and_clears_images(self):
        from qianji_cli import images
        bill = dict(PLAIN_BILL, images=["0123456789abcdef0123456789abcdef"])
        server = FakeServer([bill])
        events = []
        client = self._client(server, events)
        out = client.update_bill(bill["id"], remark="只改备注")
        self.assertEqual(out["images"], bill["images"])           # 保留
        self.assertEqual(server.store[bill["id"]]["images"], bill["images"])
        client = self._client(server, events)
        out = client.update_bill(
            bill["id"], add_images=images.load_images([self._file("n.png", PNG)]))
        self.assertEqual(out["images"][0], bill["images"][0])     # 追加在后
        self.assertEqual(len(out["images"]), 2)
        client = self._client(server, events)
        out = client.update_bill(bill["id"], clear_images=True)
        self.assertEqual(out["images"], [])                       # 清空
        self.assertEqual(server.store[bill["id"]]["images"], [])
        full = dict(PLAIN_BILL, images=[f"{i:032x}" for i in range(6)])
        client = self._client(FakeServer([full]), [])
        with self.assertRaises(QianjiError) as ctx:
            client.update_bill(full["id"], add_images=images.load_images(
                [self._file("x.png", PNG)]))
        self.assertEqual(ctx.exception.code, "IMAGE_COUNT")


if __name__ == "__main__":
    unittest.main()
