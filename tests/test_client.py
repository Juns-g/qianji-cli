#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线测试：假传输层，不连真实钱迹、不碰真实账号。
运行：python3 -m unittest discover -s tests -v"""
import csv
import io
import json
import sys
import os
import stat
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from qianji_cli import client as client_mod  # noqa: E402
from qianji_cli.client import QianjiClient, QianjiError, signature, md5  # noqa: E402
from qianji_cli.client import membership_from_userinfo  # noqa: E402
from qianji_cli import session_store  # noqa: E402
from qianji_cli.stats import (  # noqa: E402
    bills_to_csv, compute_stats, search_bills_local)


def envelope(data, ec=200):
    return json.dumps({"ec": ec, "em": "", "data": data})


class FakeTransport:
    """按 path 路由的假上游；记录每次请求的 headers/body 供断言。"""

    def __init__(self):
        self.calls = []
        self.routes = {}

    def add(self, path, fn):
        self.routes[path] = fn

    def __call__(self, url, headers, body_str):
        path = url.replace("https://api.qianjiapp.com", "")
        from urllib.parse import parse_qs

        body = {k: v[0] for k, v in parse_qs(body_str).items()}
        self.calls.append({"path": path, "headers": dict(headers), "body": body})
        fn = self.routes.get(path)
        if fn is None:
            return envelope(None, ec=5)
        return fn(headers, body)


def make_client(fake):
    return QianjiClient(
        session={"uid": "", "utoken": "", "devid": "mac-0123456789abcdef"},
        fetcher=fake,
        now_ms=lambda: 1700000000000,
        sleeper=lambda s: None,  # 离线测试不真睡（9002 退避/限速）
    )


class SignatureTest(unittest.TestCase):
    def test_default_profile_signature_matches_legacy_verified_formula(self):
        # legacy 自用脚本在真实服务端验证过的公式（vivo/4.5.4 画像，vs=1234）。
        ms = 1700000000000
        reqid = md5("com.mutangtech.qianji" + str(ms + 1234 + 9015591)
                    + "syncv2" + "pull" + "free20170908&x_*1127")
        tok = md5(reqid + "1172020" + "syncv2"
                  + md5(reqid + "michaeljackson") + "pull")
        sig = signature("/syncv2/pull", ms)
        self.assertEqual(sig["reqidv2"], reqid)
        self.assertEqual(sig["tok"], tok)

    def test_default_headers_lowercase_with_htoken_and_vivo_profile(self):
        fake = FakeTransport()
        fake.add("/book/list", lambda h, b: envelope({"list": []}))
        client = make_client(fake)
        client.session = {"uid": "u1", "utoken": "tok-abc", "devid": "dev-1"}
        with mock.patch.dict(os.environ, {}, clear=False):
            client.book_list()
        headers = fake.calls[0]["headers"]
        self.assertTrue(all(k == k.lower() for k in headers))
        self.assertEqual(headers["htoken"], "1")
        self.assertEqual(headers["devbrand"], "vivo")
        self.assertEqual(headers["vsn"], "4.5.4")
        self.assertEqual(headers["vs"], "1234")
        self.assertEqual(headers["mk"], "guanwang")

    def test_profile_env_fallback_and_field_override(self):
        prof = client_mod.resolve_profile(
            env={"QIANJI_PROFILE": "berbai", "QIANJI_PROFILE_VSN": "9.9.9"})
        fields = dict(prof["fields"])
        self.assertEqual(fields["vs"], "1207")
        self.assertEqual(fields["vsn"], "9.9.9")
        with self.assertRaises(QianjiError):
            client_mod.resolve_profile(env={"QIANJI_PROFILE": "nope"})

    def test_signature_matches_stable_interop_vectors(self):
        # 上游 BerBai 画像的既有向量保持不变。
        sig = signature("/syncv2/pull", 1700000000000, profile="berbai")
        self.assertEqual(sig["ctrl"], "syncv2")
        self.assertEqual(sig["act"], "pull")
        self.assertEqual(
            sig["reqidv2"], "7d9ef4b48c8171f290241d26bb634cec")
        self.assertEqual(
            sig["tok"], "456801914e8a3a2d9757ee1c3f3d8bda")

    def test_bad_path_rejected(self):
        with self.assertRaises(ValueError):
            signature("/a/b/c", 1)


class LoginTest(unittest.TestCase):
    def test_login_success_and_password_md5_only(self):
        fake = FakeTransport()
        seen = {}

        def login_fn(headers, body):
            seen.update(body)
            seen["headers"] = headers
            return envelope({"user": {"id": 12345, "name": "测试"}, "token": "tok-abc"})

        fake.add("/account/login", login_fn)
        client = make_client(fake)
        info = client.login("a@b.com", "plain-password", "mac-0123456789abcdef")
        self.assertEqual(info["uid"], "12345")
        self.assertEqual(seen["pwd"], md5("plain-password"))
        self.assertNotIn("plain-password", json.dumps(seen))
        self.assertEqual(client.session["utoken"], "tok-abc")
        self.assertNotIn("utoken", seen["headers"])  # 登录请求不带 utoken

    def test_login_failure_ec8888(self):
        fake = FakeTransport()
        fake.add("/account/login", lambda h, b: envelope(None, ec=8888))
        client = make_client(fake)
        with self.assertRaises(QianjiError) as ctx:
            client.login("a@b.com", "x", "mac-0")
        self.assertEqual(ctx.exception.code, "QIANJI_8888")


class SyncTest(unittest.TestCase):
    def _client_with_sync(self):
        fake = FakeTransport()
        pages = {
            0: {
                "hasmore": 1, "bookid": "-1", "pageoffset": 1, "pagesign": "s1",
                "deletes": [],
                "changes": [
                    {"id": 8100000000000000001, "bookid": -1, "cateid": 101,
                     "type": 0, "time": 1767225600, "money": "12.50", "remark": "午餐"},
                ],
                "categories": [
                    {"id": 101, "name": "餐饮", "bookid": -1, "parentid": -1, "type": 0, "level": 1},
                ],
            },
            1: {
                "hasmore": 0, "bookid": "-1", "pageoffset": 2, "pagesign": "s2",
                "deletes": [],
                "changes": [
                    {"id": 8100000000000000002, "bookid": -1, "cateid": 101,
                     "type": 1, "time": 1767312000, "money": "100.00", "remark": "工资"},
                    {"id": 8100000000000000003, "bookid": -1, "cateid": 101,
                     "type": 20, "time": 1767398400, "money": "2.50", "remark": "退款",
                     "extra": {"refundsid": "8100000000000000001"}},
                ],
                "lasttimes": {"-1": 1767398400},
            },
        }

        def pull(headers, body):
            # syncv2/pull 必须带 htoken 与 utoken
            assert headers.get("htoken") == "1", "pull 缺 htoken"
            assert headers.get("utoken") == "tok-abc", "pull 缺 utoken"
            return envelope(pages[int(body["pageoffset"])])

        fake.add("/syncv2/pull", pull)
        client = make_client(fake)
        client.session = {"uid": "12345", "utoken": "tok-abc", "devid": "mac-0"}
        return client

    def test_sync_pagination_and_big_id_lossless(self):
        client = self._client_with_sync()
        result = client.sync_pull_all("-1")
        self.assertEqual(len(result["bills"]), 3)
        ids = {b["id"] for b in result["bills"]}
        self.assertIn("8100000000000000001", ids)  # 大整数 ID 无损
        self.assertEqual(result["cursors"], {"-1": "1767398400"})

    def test_stats_with_refund_offset(self):
        client = self._client_with_sync()
        result = client.sync_pull_all("-1")
        stats = compute_stats(result["bills"], result["categories"], bookid="-1")
        self.assertEqual(stats["totals"]["expense"], "12.50")
        self.assertEqual(stats["totals"]["income"], "100.00")
        self.assertEqual(stats["totals"]["refund_offset"], "2.50")
        self.assertEqual(stats["totals"]["net_expense"], "10.00")
        cat = stats["by_category"][0]
        self.assertEqual(cat["name"], "餐饮")
        self.assertEqual(cat["expense"], "10.00")  # 12.50 - 退款 2.50


class SyncBudgetTest(unittest.TestCase):
    def _client(self, pages):
        from urllib.parse import parse_qs

        def fetcher(url, headers, body_str):
            path = url.replace("https://api.qianjiapp.com", "")
            if path != "/syncv2/pull":
                raise AssertionError(path)
            form = parse_qs(body_str)
            offset = int(form["pageoffset"][0])
            return envelope(pages[offset])

        return QianjiClient(
            session={"uid": "", "utoken": "", "devid": "mac-0123456789abcdef"},
            fetcher=fetcher, now_ms=lambda: 1700000000000,
            sleeper=lambda s: None)

    @staticmethod
    def _page(hasmore, offset, changes=None):
        return {
            "hasmore": hasmore, "bookid": "-1", "pageoffset": offset,
            "pagesign": f"s{offset}", "deletes": [], "categories": [],
            "changes": changes or [],
        }

    def test_sync_rejects_page_record_and_byte_budgets(self):
        pages = {
            0: self._page(1, 1),
            1: self._page(1, 2),
        }
        client = self._client(pages)
        with mock.patch.object(client_mod, "SYNC_MAX_PAGES", 2):
            with self.assertRaises(QianjiError) as ctx:
                client.sync_pull_all("-1")
        self.assertEqual(ctx.exception.code, "PAGINATION_LIMIT")

        one = {0: self._page(0, 1, [
            {"id": "1", "bookid": "-1", "cateid": "10", "type": 0,
             "time": "1700000000", "money": "1"},
            {"id": "2", "bookid": "-1", "cateid": "10", "type": 0,
             "time": "1700000001", "money": "2"},
        ])}
        client = self._client(one)
        with mock.patch.object(client_mod, "SYNC_MAX_RECORDS", 1):
            with self.assertRaises(QianjiError) as ctx:
                client.sync_pull_all("-1")
        self.assertEqual(ctx.exception.code, "PAGINATION_LIMIT")

        client = self._client(one)
        with mock.patch.object(client_mod, "SYNC_MAX_BYTES", 1):
            with self.assertRaises(QianjiError) as ctx:
                client.sync_pull_raw("-1")
        self.assertEqual(ctx.exception.code, "PAGINATION_LIMIT")

    def test_search_and_duplicate_client_limits_return_metadata(self):
        client = make_client(FakeTransport())
        bills = [
            {"id": "1", "bookid": "-1", "cateid": "10", "type": 0,
             "money": "1", "time": 1700000000, "remark": "午餐"},
            {"id": "2", "bookid": "-1", "cateid": "10", "type": 0,
             "money": "1", "time": 1700000000, "remark": "午餐"},
        ]
        client.sync_pull_all = lambda bookid="-1": {
            "bills": bills, "categories": [], "deletes": [], "cursors": {}}
        client._merged_categories = lambda categories: []
        out = client.search_bills("午餐", limit=1)
        self.assertEqual(out["total"], 2)
        self.assertEqual(out["returned"], 1)
        self.assertTrue(out["truncated"])
        out = client.find_duplicate_bills(limit=1)
        self.assertEqual(out["group_count"], 1)
        self.assertEqual(out["returned_group_count"], 1)
        self.assertFalse(out["truncated"])


class BudgetTest(unittest.TestCase):
    def test_budget_flts_and_remaining(self):
        fake = FakeTransport()
        seen = {}

        def budget(headers, body):
            seen.update(body)
            return envelope({"list": [{"budgetid": "1", "money": "1000", "used": "125.50", "flag": 1}]})

        fake.add("/budget/list", budget)
        # 预算是会员功能、budget_list 前端先查档位：给会员档位的 init
        fake.add("/client/init", lambda h, b: envelope({
            "userinfo": {"id": "1", "name": "t", "viptype": "1",
                         "vipstart": "1700000000", "vipend": "4999999999"},
            "userconfigs": {}, "books": []}))
        client = make_client(fake)
        client.session = {"uid": "1", "utoken": "t", "devid": "mac-0"}
        out = client.budget_list(bookid="-1", kind="month", year=2026, month=1)
        self.assertEqual(json.loads(seen["flts"]), {"month": "2026,1"})
        self.assertEqual(out["list"][0]["remaining"], "874.50")

    def test_budget_row_without_used_defaults_to_zero(self):
        # 2026-12-04 会员账号实测：个别预算行不带 used 字段，此前缺 used
        # 即报 BUDGET_STRUCTURE 是客户端校验过严；缺失按 0 计。
        fake = FakeTransport()

        def budget(headers, body):
            return envelope({"list": [
                {"budgetid": "1", "money": "1000", "used": "125.50", "flag": 1},
                {"budgetid": "2", "money": "500", "flag": 1},
            ]})

        fake.add("/budget/list", budget)
        fake.add("/client/init", lambda h, b: envelope({
            "userinfo": {"id": "1", "name": "t", "viptype": "1",
                         "vipstart": "1700000000", "vipend": "4999999999"},
            "userconfigs": {}, "books": []}))
        client = make_client(fake)
        client.session = {"uid": "1", "utoken": "t", "devid": "mac-0"}
        out = client.budget_list(bookid="-1", kind="month", year=2026, month=12)
        self.assertEqual(out["list"][1]["used"], "0")
        self.assertEqual(out["list"][1]["remaining"], "500")

    def test_empty_structure_is_error_not_empty(self):
        fake = FakeTransport()
        fake.add("/book/list", lambda h, b: envelope({"unexpected": []}))
        client = make_client(fake)
        client.session = {"uid": "1", "utoken": "t", "devid": "mac-0"}
        with self.assertRaises(QianjiError):
            client.book_list()


class MembershipTierTest(unittest.TestCase):
    """档位判定（userinfo.vip*）：实测普通账号三字段均为 -1。"""

    def test_free_account_shape(self):
        m = membership_from_userinfo(
            {"viptype": "-1", "vipstart": "-1", "vipend": "-1"})
        self.assertEqual(m["tier"], "free")

    def test_missing_fields_unknown(self):
        self.assertEqual(membership_from_userinfo({})["tier"], "unknown")
        self.assertEqual(membership_from_userinfo(None)["tier"], "unknown")

    def test_member_active(self):
        m = membership_from_userinfo(
            {"viptype": "2", "vipstart": "1700000000", "vipend": "4999999999"},
            now_ts=1700000000)
        self.assertEqual(m["tier"], "member")

    def test_member_no_end_value(self):
        m = membership_from_userinfo({"viptype": "2", "vipend": "-1"},
                                     now_ts=1700000000)
        self.assertEqual(m["tier"], "member")

    def test_expired_member_is_free(self):
        m = membership_from_userinfo(
            {"viptype": "2", "vipstart": "1600000000", "vipend": "1650000000"},
            now_ts=1700000000)
        self.assertEqual(m["tier"], "free")


def _env_em(ec, em):
    return json.dumps({"ec": ec, "em": em, "data": None})


class MembershipTranslationTest(unittest.TestCase):
    """服务端码翻译（兜底层）：会员门槛的 8888 翻成 MEMBERSHIP，
    其余情形（版本门槛、9002、登录失败）保持原有报错口径。"""

    def _client(self, path, ec, em):
        fake = FakeTransport()
        fake.add(path, lambda h, b: _env_em(ec, em))
        client = make_client(fake)
        client.session = {"uid": "1", "utoken": "t", "devid": "mac-0"}
        return client

    def test_8888_member_wording_translated(self):
        client = self._client("/book/submit", 8888, "请升级会员后再使用此功能")
        with self.assertRaises(QianjiError) as ctx:
            client.call("/book/submit", {})
        self.assertEqual(ctx.exception.code, "MEMBERSHIP")
        self.assertIn("多账本", ctx.exception.message)

    def test_8888_on_gated_path_translated_without_em(self):
        client = self._client("/budget/list", 8888, "")
        with self.assertRaises(QianjiError) as ctx:
            client.call("/budget/list", {})
        self.assertEqual(ctx.exception.code, "MEMBERSHIP")
        self.assertIn("预算", ctx.exception.message)

    def test_8888_version_wording_not_translated(self):
        client = self._client("/budget/list", 8888, "当前版本太旧，请从应用市场更新")
        with self.assertRaises(QianjiError) as ctx:
            client.call("/budget/list", {})
        self.assertEqual(ctx.exception.code, "QIANJI_8888")

    def test_8888_validation_wording_on_gated_path_not_translated(self):
        # 2026-12-04 会员账号实测：门控路径上的 8888 也可能是纯参数校验
        # （请选择账本 / 此分类不存在 / 请设置开始执行日期），仅凭路径
        # 翻成「会员未开通」是误标；上游文案应原样抛出。
        for em in ("请选择账本", "参数错误：此分类不存在3- 308125",
                   "请设置开始执行日期"):
            client = self._client("/repeat_task/submit", 8888, em)
            with self.assertRaises(QianjiError) as ctx:
                client.call("/repeat_task/submit", {})
            self.assertEqual(ctx.exception.code, "QIANJI_8888")
            self.assertIn(em, ctx.exception.message)

    def test_9002_saving_family_not_translated(self):
        # 2026-12-04 结案：存钱写家族当年的 9002 真因是旧载荷方言
        # 错误（rule 缺 mode 键、startInSec 应为 start），修正载荷后
        # 会员账号全链路通过；9002 不再按「疑似会员门槛」翻译，
        # 与通用路径一样原样抛出 QIANJI_9002。
        client = self._client("/saving/deposit", 9002, "")
        with self.assertRaises(QianjiError) as ctx:
            client.call("/saving/deposit", {})
        self.assertEqual(ctx.exception.code, "QIANJI_9002")

    def test_9002_generic_path_not_translated(self):
        client = self._client("/asset/statend", 9002, "参数错误")
        with self.assertRaises(QianjiError) as ctx:
            client.call("/asset/statend", {})
        self.assertEqual(ctx.exception.code, "QIANJI_9002")


class ErrorFallbackTest(unittest.TestCase):
    def test_9002_empty_em_uses_project_guidance(self):
        fake = FakeTransport()
        fake.add("/book/submit", lambda h, b: _env_em(9002, ""))
        client = make_client(fake)
        client.session = {"uid": "1", "utoken": "t", "devid": "mac-0"}
        with self.assertRaises(QianjiError) as ctx:
            client.call("/book/submit", {})
        self.assertEqual(ctx.exception.code, "QIANJI_9002")
        self.assertIn("上游未完成请求", ctx.exception.message)

    def test_error_fallbacks_are_project_owned(self):
        from qianji_cli.client import _ERROR_TEXT
        self.assertEqual(set(_ERROR_TEXT), {5, 8888, 9002, 400404})
        self.assertIn("请求签名未通过", _ERROR_TEXT[400404])
        self.assertNotIn("ERROR_CODE_DEFS", client_mod.__dict__)


class PacingAndThrottleRetryTest(unittest.TestCase):
    """请求频率优化（2026-12-04）：相邻请求最小间隔 + 纯读路径在
    ec=9002 时退避重试、写路径绝不自动重试。"""

    def _client(self, fake, **kw):
        kw.setdefault("now_ms", lambda: 1700000000000)
        kw.setdefault("pace_key", ("test", id(self)))
        return QianjiClient(
            session={"uid": "", "utoken": "", "devid": "mac-0123456789abcdef"},
            fetcher=fake, **kw)

    def test_pacing_sleeps_deficit_between_calls(self):
        fake = FakeTransport()
        fake.add("/asset/list", lambda h, b: envelope({"list": [], "groups": []}))
        sleeps = []
        ticks = iter([100.0, 100.25, 102.0])
        client = self._client(fake, min_interval=1.0,
                              sleeper=sleeps.append,
                              clock=lambda: next(ticks))
        client.call("/asset/list")
        client.call("/asset/list")
        client.call("/asset/list")
        # 第 2 次调用时只过了 0.25s，须补 0.75s；第 3 次已过 1.25s，不睡。
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.75)

    def test_pacing_is_shared_across_client_instances(self):
        fake = FakeTransport()
        fake.add("/asset/list", lambda h, b: envelope({"list": [], "groups": []}))
        sleeps = []
        ticks = iter([200.0, 200.25])
        key = ("test", id(self), "shared")
        client_mod._PROCESS_PACE_LAST.pop(key, None)
        try:
            c1 = self._client(fake, min_interval=1.0,
                              sleeper=sleeps.append,
                              clock=lambda: next(ticks), pace_key=key)
            c2 = self._client(fake, min_interval=1.0,
                              sleeper=sleeps.append,
                              clock=lambda: next(ticks), pace_key=key)
            c1.call("/asset/list")
            c2.call("/asset/list")
        finally:
            client_mod._PROCESS_PACE_LAST.pop(key, None)
        self.assertEqual(sleeps, [0.75])

    def test_pacing_disabled_with_zero_interval(self):
        fake = FakeTransport()
        fake.add("/asset/list", lambda h, b: envelope({"list": [], "groups": []}))
        sleeps = []
        client = self._client(fake, min_interval=0, sleeper=sleeps.append,
                              clock=lambda: 0.0)
        client.call("/asset/list")
        client.call("/asset/list")
        self.assertEqual(sleeps, [])

    def test_read_path_retries_on_9002_with_backoff(self):
        fake = FakeTransport()
        state = {"n": 0}

        def flaky(h, b):
            state["n"] += 1
            if state["n"] < 3:
                return envelope(None, ec=9002)
            return envelope({"list": [], "groups": []})

        fake.add("/asset/list", flaky)
        sleeps = []
        client = self._client(fake, min_interval=0, sleeper=sleeps.append,
                              clock=lambda: 0.0)
        out = client.call("/asset/list")
        self.assertEqual(out, {"list": [], "groups": []})
        self.assertEqual(state["n"], 3)
        self.assertEqual(sleeps, [8, 20])

    def test_read_path_gives_up_after_two_retries(self):
        fake = FakeTransport()
        fake.add("/asset/list", lambda h, b: envelope(None, ec=9002))
        client = self._client(fake, min_interval=0, sleeper=lambda s: None,
                              clock=lambda: 0.0)
        with self.assertRaises(QianjiError) as ctx:
            client.call("/asset/list")
        self.assertEqual(ctx.exception.code, "QIANJI_9002")
        self.assertEqual(len(fake.calls), 3)

    def test_core_list_read_paths_retry_on_9002(self):
        for path in ("/syncv2/pull", "/repeat_task/list",
                     "/installment/list"):
            with self.subTest(path=path):
                fake = FakeTransport()
                state = {"n": 0}

                def flaky(_h, _b, state=state):
                    state["n"] += 1
                    if state["n"] == 1:
                        return envelope(None, ec=9002)
                    return envelope({"list": []})

                fake.add(path, flaky)
                client = self._client(
                    fake, min_interval=0, sleeper=lambda _s: None,
                    clock=lambda: 0.0)
                self.assertEqual(client.call(path), {"list": []})
                self.assertEqual(state["n"], 2)

    def test_asset_statend_is_write_path_and_not_retried(self):
        fake = FakeTransport()
        fake.add("/asset/statend", lambda h, b: envelope(None, ec=9002))
        client = self._client(fake, min_interval=0, sleeper=lambda s: None,
                              clock=lambda: 0.0)
        with self.assertRaises(QianjiError) as ctx:
            client.call("/asset/statend", {"did": "a1", "month": "202612"})
        self.assertEqual(ctx.exception.code, "QIANJI_9002")
        self.assertEqual(len(fake.calls), 1)

    def test_write_path_never_retries_on_9002(self):
        fake = FakeTransport()
        fake.add("/asset/submit", lambda h, b: envelope(None, ec=9002))
        client = self._client(fake, min_interval=0, sleeper=lambda s: None,
                              clock=lambda: 0.0)
        with self.assertRaises(QianjiError) as ctx:
            client.call("/asset/submit", {"v": "{}"})
        self.assertEqual(ctx.exception.code, "QIANJI_9002")
        self.assertEqual(len(fake.calls), 1)

    def test_paged_list_fails_closed_after_fifty_full_pages(self):
        calls = {"n": 0}

        def fetcher(_url, _headers, _body):
            calls["n"] += 1
            return envelope({"list": [{"id": str(calls["n"])}]})

        client = QianjiClient(
            session={"uid": "u", "utoken": "t", "devid": "d"},
            fetcher=fetcher, sleeper=lambda _s: None)
        with self.assertRaises(QianjiError) as ctx:
            client._paged_list("/repeat_task/list")
        self.assertEqual(ctx.exception.code, "PAGINATION_LIMIT")
        self.assertEqual(calls["n"], 50)


class SessionStoreSecurityTest(unittest.TestCase):
    def test_write_json_secures_directory_and_file(self):
        with tempfile.TemporaryDirectory() as parent:
            directory = os.path.join(parent, "cfg")
            os.makedirs(directory, mode=0o755)
            path = os.path.join(directory, "session.json")
            session_store._write_json(path, {"uid": "u1"})
            self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_write_json_fails_closed_when_directory_chmod_fails(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "session.json")
            with mock.patch.object(session_store.os, "chmod",
                                   side_effect=OSError("denied")):
                with self.assertWarns(RuntimeWarning):
                    with self.assertRaises(OSError):
                        session_store._write_json(path, {"uid": "u1"})
            self.assertFalse(os.path.exists(path))

    def test_write_json_fails_closed_when_temp_chmod_fails(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "session.json")
            real_chmod = os.chmod

            def chmod(target, mode):
                if target == td:
                    return real_chmod(target, mode)
                raise OSError("denied")

            with mock.patch.object(session_store.os, "chmod",
                                   side_effect=chmod):
                with self.assertWarns(RuntimeWarning):
                    with self.assertRaises(OSError):
                        session_store._write_json(path, {"uid": "u1",
                                                         "utoken": "secret"})
            self.assertFalse(os.path.exists(path))
            self.assertEqual(
                [name for name in os.listdir(td) if name.startswith("session")],
                [])

    def test_write_json_removes_file_when_final_mode_is_not_0600(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "session.json")
            real_chmod = os.chmod

            def insecure_chmod(target, mode):
                if target == td:
                    real_chmod(target, 0o700)
                else:
                    real_chmod(target, 0o644)

            with mock.patch.object(session_store.os, "chmod",
                                   side_effect=insecure_chmod):
                with self.assertRaises(OSError):
                    session_store._write_json(path, {"uid": "u1"})
            self.assertFalse(os.path.exists(path))
            self.assertEqual(os.listdir(td), [])

    def test_write_json_keyboard_interrupt_removes_real_temp_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "session.json")
            with mock.patch.object(session_store.os, "replace",
                                   side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    session_store._write_json(path, {"uid": "u1"})
            self.assertFalse(os.path.exists(path))
            self.assertEqual(os.listdir(td), [])

    def test_write_json_cleanup_failure_reports_residual_path(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "session.json")
            real_chmod = os.chmod
            real_unlink = os.unlink

            def insecure_chmod(target, mode):
                if target == td:
                    real_chmod(target, 0o700)
                else:
                    real_chmod(target, 0o644)

            def deny_final_unlink(target):
                if target == path:
                    raise PermissionError("denied")
                return real_unlink(target)

            with mock.patch.object(session_store.os, "chmod",
                                   side_effect=insecure_chmod), \
                    mock.patch.object(session_store.os, "unlink",
                                      side_effect=deny_final_unlink):
                with self.assertRaises(OSError) as ctx:
                    session_store._write_json(path, {"uid": "u1"})
            self.assertIn(path, str(ctx.exception))
            self.assertIsInstance(ctx.exception.__cause__, OSError)
            self.assertTrue(os.path.exists(path))
            self.assertEqual(
                [name for name in os.listdir(td)
                 if name.startswith("session.json.") and name.endswith(".tmp")],
                [])

    def test_read_json_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "target.json")
            link = os.path.join(td, "session.json")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write('{"uid":"u1"}')
            os.symlink(target, link)
            with self.assertWarns(RuntimeWarning):
                self.assertIsNone(session_store._read_json(link))

    def test_legacy_session_with_wide_permissions_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            legacy = os.path.join(td, "session.json")
            with open(legacy, "w", encoding="utf-8") as fh:
                fh.write('{"uid":"u1","utoken":"t","devid":"d"}')
            os.chmod(legacy, 0o644)
            missing = os.path.join(td, "missing.json")
            with mock.patch.object(session_store, "_legacy_path",
                                   return_value=legacy):
                with self.assertWarns(RuntimeWarning):
                    self.assertIsNone(session_store.load_session(path=missing))

    def test_current_session_0640_and_0644_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            session = os.path.join(td, "session.json")
            missing = os.path.join(td, "missing.json")
            with open(session, "w", encoding="utf-8") as fh:
                fh.write('{"uid":"u1","utoken":"t","devid":"d"}')
            with mock.patch.object(session_store, "SESSION_PATH", session), \
                    mock.patch.object(session_store, "_legacy_path",
                                      return_value=missing):
                for mode in (0o640, 0o644):
                    os.chmod(session, mode)
                    with self.assertWarns(RuntimeWarning):
                        self.assertIsNone(session_store.load_session())

    def test_current_session_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "target.json")
            link = os.path.join(td, "session.json")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write('{"uid":"u1","utoken":"t","devid":"d"}')
            os.symlink(target, link)
            with mock.patch.object(session_store, "SESSION_PATH", link), \
                    mock.patch.object(session_store, "_legacy_path",
                                      return_value=os.path.join(td, "missing.json")):
                with self.assertWarns(RuntimeWarning):
                    self.assertIsNone(session_store.load_session())

    def test_current_session_0600_loads(self):
        with tempfile.TemporaryDirectory() as td:
            session = os.path.join(td, "session.json")
            missing = os.path.join(td, "missing.json")
            with open(session, "w", encoding="utf-8") as fh:
                fh.write('{"uid":"u1","utoken":"t","devid":"d"}')
            os.chmod(session, 0o600)
            with mock.patch.object(session_store, "SESSION_PATH", session), \
                    mock.patch.object(session_store, "_legacy_path",
                                      return_value=missing):
                self.assertEqual(session_store.load_session()["uid"], "u1")

    def test_device_with_wide_permissions_is_not_loaded(self):
        with tempfile.TemporaryDirectory() as td:
            device = os.path.join(td, "device.json")
            missing = os.path.join(td, "missing.json")
            with open(device, "w", encoding="utf-8") as fh:
                fh.write('{"devid":"old"}')
            os.chmod(device, 0o644)
            with mock.patch.object(session_store, "DEVICE_PATH", device), \
                    mock.patch.object(session_store, "_legacy_path",
                                      return_value=missing):
                with self.assertWarns(RuntimeWarning):
                    self.assertEqual(
                        session_store.load_or_create_devid(lambda: "new"), "new")
            self.assertEqual(stat.S_IMODE(os.stat(device).st_mode), 0o600)

    def test_device_symlink_is_not_loaded(self):
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "target.json")
            link = os.path.join(td, "device.json")
            missing = os.path.join(td, "missing.json")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write('{"devid":"old"}')
            os.symlink(target, link)
            with mock.patch.object(session_store, "DEVICE_PATH", link), \
                    mock.patch.object(session_store, "_legacy_path",
                                      return_value=missing):
                with self.assertWarns(RuntimeWarning):
                    self.assertEqual(
                        session_store.load_or_create_devid(lambda: "new"), "new")

    def test_invalid_utf8_session_and_device_are_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            session = os.path.join(td, "session.json")
            device = os.path.join(td, "device.json")
            missing = os.path.join(td, "missing.json")
            for path in (session, device):
                with open(path, "wb") as fh:
                    fh.write(b"\xff\xfe")
                os.chmod(path, 0o600)
            with mock.patch.object(session_store, "SESSION_PATH", session), \
                    mock.patch.object(session_store, "DEVICE_PATH", device), \
                    mock.patch.object(session_store, "_legacy_path",
                                      return_value=missing):
                with self.assertWarns(RuntimeWarning):
                    self.assertIsNone(session_store.load_session())
                with self.assertWarns(RuntimeWarning):
                    self.assertEqual(
                        session_store.load_or_create_devid(lambda: "new"), "new")

    def test_delete_session_cleans_tmp_files(self):
        with tempfile.TemporaryDirectory() as td:
            legacy = os.path.join(td, "legacy")
            os.makedirs(legacy)
            session = os.path.join(td, "session.json")
            device = os.path.join(td, "device.json")
            paths = [
                session, device,
                os.path.join(td, "session.json.abc.tmp"),
                os.path.join(td, "device.json.abc.tmp"),
                os.path.join(legacy, "session.json"),
                os.path.join(legacy, "device.json"),
                os.path.join(legacy, "session.json.abc.tmp"),
                os.path.join(legacy, "device.json.abc.tmp"),
            ]
            for path in paths:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("{}")
            with mock.patch.object(session_store, "SESSION_PATH", session), \
                    mock.patch.object(session_store, "DEVICE_PATH", device), \
                    mock.patch.object(session_store, "_LEGACY_DIR", legacy):
                self.assertTrue(session_store.delete_session())
            self.assertFalse(os.path.exists(session))
            self.assertFalse(os.path.exists(device))
            self.assertFalse(os.path.exists(paths[1]))
            self.assertFalse(os.path.exists(paths[2]))
            self.assertFalse(os.path.exists(paths[3]))
            self.assertFalse(os.path.exists(paths[4]))
            self.assertFalse(os.path.exists(paths[5]))
            self.assertFalse(os.path.exists(paths[6]))
            self.assertFalse(os.path.exists(paths[7]))

    def test_delete_session_cleans_real_mkstemp_name(self):
        with tempfile.TemporaryDirectory() as td:
            legacy = os.path.join(td, "legacy")
            os.makedirs(legacy)
            session = os.path.join(td, "session.json")
            device = os.path.join(td, "device.json")
            fd, tmp = tempfile.mkstemp(
                prefix=os.path.basename(session) + ".", suffix=".tmp", dir=td)
            os.close(fd)
            with mock.patch.object(session_store, "SESSION_PATH", session), \
                    mock.patch.object(session_store, "DEVICE_PATH", device), \
                    mock.patch.object(session_store, "_LEGACY_DIR", legacy):
                self.assertTrue(session_store.delete_session())
            self.assertFalse(os.path.exists(tmp))

    def test_delete_session_partial_failure_raises_with_residual_path(self):
        with tempfile.TemporaryDirectory() as td:
            legacy = os.path.join(td, "legacy")
            os.makedirs(legacy)
            session = os.path.join(td, "session.json")
            device = os.path.join(td, "device.json")
            for path in (session, device):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("{}")
            real_remove = os.remove

            def deny_device(target):
                if target == device:
                    raise PermissionError("denied")
                return real_remove(target)

            with mock.patch.object(session_store, "SESSION_PATH", session), \
                    mock.patch.object(session_store, "DEVICE_PATH", device), \
                    mock.patch.object(session_store, "_LEGACY_DIR", legacy), \
                    mock.patch.object(session_store.os, "remove",
                                      side_effect=deny_device):
                with self.assertRaises(OSError) as ctx:
                    session_store.delete_session()
            self.assertIn(device, str(ctx.exception))
            self.assertFalse(os.path.exists(session))
            self.assertTrue(os.path.exists(device))

    def test_delete_session_lstat_permission_error_is_residual(self):
        with tempfile.TemporaryDirectory() as td:
            legacy = os.path.join(td, "legacy")
            os.makedirs(legacy)
            session = os.path.join(td, "session.json")
            device = os.path.join(td, "device.json")
            with open(device, "w", encoding="utf-8") as fh:
                fh.write("{}")
            real_remove = os.remove
            real_lstat = os.lstat

            def deny_device_remove(target):
                if target == device:
                    raise PermissionError("remove denied")
                return real_remove(target)

            def deny_device_lstat(target):
                if target == device:
                    raise PermissionError("lstat denied")
                return real_lstat(target)

            with mock.patch.object(session_store, "SESSION_PATH", session), \
                    mock.patch.object(session_store, "DEVICE_PATH", device), \
                    mock.patch.object(session_store, "_LEGACY_DIR", legacy), \
                    mock.patch.object(session_store.os, "remove",
                                      side_effect=deny_device_remove), \
                    mock.patch.object(session_store.os, "lstat",
                                      side_effect=deny_device_lstat):
                with self.assertRaises(OSError) as ctx:
                    session_store.delete_session()
            self.assertIn(device, str(ctx.exception))
            self.assertTrue(os.path.exists(device))

    def test_delete_session_cleans_legacy_mkstemp_names_safely(self):
        with tempfile.TemporaryDirectory() as td:
            current = os.path.join(td, "current")
            legacy = os.path.join(td, "legacy")
            os.makedirs(current)
            os.makedirs(legacy)
            session = os.path.join(current, "session.json")
            device = os.path.join(current, "device.json")
            legacy_session = os.path.join(legacy, "session.json")
            legacy_device = os.path.join(legacy, "device.json")
            targets = [
                session + ".abcdefgh",
                device + ".12345678",
                legacy_session + "._abcdefg",
                legacy_device + ".abcdefgh",
            ]
            for path in targets:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("{}")
            symlink_target = os.path.join(td, "keep-target")
            symlink = session + ".linkname"
            with open(symlink_target, "w", encoding="utf-8") as fh:
                fh.write("keep")
            os.symlink(symlink_target, symlink)
            targets.append(symlink)
            preserved_files = [
                session + ".bak",
                device + ".abcdefghi",
            ]
            for path in preserved_files:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("keep")
            preserved_dir = device + ".dirname_"
            os.makedirs(preserved_dir)
            with mock.patch.object(session_store, "SESSION_PATH", session), \
                    mock.patch.object(session_store, "DEVICE_PATH", device), \
                    mock.patch.object(session_store, "_LEGACY_DIR", legacy):
                self.assertTrue(session_store.delete_session())
            for path in targets:
                self.assertFalse(os.path.lexists(path))
            for path in preserved_files:
                self.assertTrue(os.path.exists(path))
            self.assertTrue(os.path.isdir(preserved_dir))
            self.assertTrue(os.path.exists(symlink_target))

    def test_delete_session_returns_false_when_no_files_exist(self):
        with tempfile.TemporaryDirectory() as td:
            legacy = os.path.join(td, "legacy")
            os.makedirs(legacy)
            session = os.path.join(td, "session.json")
            device = os.path.join(td, "device.json")
            with mock.patch.object(session_store, "SESSION_PATH", session), \
                    mock.patch.object(session_store, "DEVICE_PATH", device), \
                    mock.patch.object(session_store, "_LEGACY_DIR", legacy):
                self.assertFalse(session_store.delete_session())


class NormalizeBillTest(unittest.TestCase):
    def test_missing_remark_defaults_empty(self):
        from qianji_cli.client import normalize_bill

        bill = normalize_bill({"id": "1", "bookid": "-1", "money": "4",
                               "time": "1700000000", "type": "20"})
        self.assertEqual(bill["remark"], "")
        self.assertEqual(bill["money"], "4")


class CsvExportSecurityTest(unittest.TestCase):
    def test_category_names_are_scoped_by_book_with_global_fallback(self):
        categories = [
            {"id": "10", "bookid": "A", "name": "A-food"},
            {"id": "10", "bookid": "B", "name": "B-food"},
            {"id": "10", "bookid": "-1", "name": "global-food"},
        ]
        bills = [
            {"id": "1", "bookid": "A", "cateid": "10", "type": 0,
             "money": "1.00", "time": 1700000000, "remark": "a"},
            {"id": "2", "bookid": "C", "cateid": "10", "type": 0,
             "money": "2.00", "time": 1700000001, "remark": "c"},
        ]
        searched = search_bills_local(bills, categories, "food")
        self.assertEqual(
            [(b["id"], b["category_name"]) for b in searched],
            [("1", "A-food"), ("2", "global-food")])
        rows = list(csv.reader(io.StringIO(bills_to_csv(bills, categories))))
        exported = {row[0]: row[5] for row in rows[1:]}
        self.assertEqual(exported, {"1": "A-food", "2": "global-food"})
        stats = compute_stats(bills, categories)
        self.assertEqual(
            sorted((row["bookid"], row["name"], row["expense"])
                   for row in stats["by_category"]),
            [("-1", "global-food", "2.00"), ("A", "A-food", "1.00")])

    def test_merged_categories_keeps_same_id_in_different_books(self):
        client = QianjiClient(
            session={"uid": "u", "utoken": "t", "devid": "d"},
            fetcher=lambda *_args: None)
        client.list_categories = lambda bookid=None: [
            {"id": "10", "bookid": "A", "name": "A-full"},
            {"id": "10", "bookid": "B", "name": "B-full"},
        ]
        merged = client._merged_categories([
            {"id": "10", "bookid": "A", "name": "A-sync"},
        ])
        self.assertEqual(len(merged), 2)
        by_book = {row["bookid"]: row["name"] for row in merged}
        self.assertEqual(by_book, {"A": "A-full", "B": "B-full"})

    def test_formula_injection_is_escaped_without_changing_money(self):
        bills = [{
            "id": "1", "bookid": "-1", "cateid": "10", "type": 0,
            "money": "-12.34", "time": 1700000000,
            "remark": "=HYPERLINK(\"https://example.invalid\")",
            "extra": {"curr": {"ss": "+CNY", "sv": "-12.34"}},
        }]
        categories = [{"id": "10", "name": "@危险分类"}]
        rows = list(csv.reader(io.StringIO(bills_to_csv(bills, categories))))
        header, row = rows[0], rows[1]
        data = dict(zip(header, row))
        self.assertEqual(data["money"], "-12.34")
        self.assertEqual(data["base_money"], "-12.34")
        self.assertEqual(data["source_money"], "-12.34")
        self.assertEqual(data["remark"], "'=HYPERLINK(\"https://example.invalid\")")
        self.assertEqual(data["category"], "'@危险分类")
        self.assertEqual(data["currency"], "'+CNY")

    def test_formula_injection_after_leading_whitespace_and_bookid(self):
        bills = [{
            "id": "1", "bookid": "=1+1", "cateid": "10", "type": 0,
            "money": "12.34", "time": 1700000000,
            "remark": " \n=HYPERLINK(\"https://example.invalid\")",
            "extra": {"curr": {"ss": "CNY", "sv": " -12.34"}},
        }]
        categories = [{"id": "10", "name": "餐饮"}]
        rows = list(csv.reader(io.StringIO(bills_to_csv(bills, categories))))
        data = dict(zip(rows[0], rows[1]))
        self.assertEqual(data["remark"], "' \n=HYPERLINK(\"https://example.invalid\")")
        self.assertEqual(data["bookid"], "'=1+1")
        self.assertEqual(data["source_money"], "-12.34")

    def test_non_numeric_ids_and_type_are_formula_escaped(self):
        bills = [{
            "id": "001000", "bookid": "-01", "cateid": "=2+2", "type": "=3+3",
            "money": "1.2300", "time": 1700000000, "remark": "",
            "extra": {"curr": {"ss": "CNY", "sv": "1.2300"}},
        }]
        rows = list(csv.reader(io.StringIO(bills_to_csv(bills, []))))
        data = dict(zip(rows[0], rows[1]))
        self.assertEqual(data["id"], "001000")
        self.assertEqual(data["bookid"], "-01")
        self.assertEqual(data["category_id"], "'=2+2")
        self.assertEqual(data["type"], "'=3+3")
        self.assertEqual(data["money"], "1.2300")
        self.assertEqual(data["source_money"], "1.2300")

    def test_numeric_identifiers_keep_original_text(self):
        bills = [{
            "id": "001000", "bookid": "-01", "cateid": "00010", "type": 0,
            "money": "1.00", "time": 1700000000, "remark": "",
        }]
        rows = list(csv.reader(io.StringIO(bills_to_csv(bills, []))))
        data = dict(zip(rows[0], rows[1]))
        self.assertEqual(data["id"], "001000")
        self.assertEqual(data["bookid"], "-01")
        self.assertEqual(data["category_id"], "00010")

    def test_invalid_money_is_rejected_before_csv_write(self):
        bills = [{
            "id": "1", "bookid": "-1", "cateid": "10", "type": 0,
            "money": "=1+1", "time": 1700000000, "remark": "",
        }]
        with self.assertRaises(ValueError):
            bills_to_csv(bills, [])


class RawPostSecurityTest(unittest.TestCase):
    class Response:
        status = 200

        def __init__(self, payload=b"{}"):
            self.payload = payload

        def read(self, size=-1):
            return self.payload[:size] if size >= 0 else self.payload

        def getheader(self, name):
            return None

    class Connection:
        instances = []

        def __init__(self, host, port, timeout=None, context=None):
            self.host = host
            self.port = port
            self.tunnel = None
            self.closed = False
            self.response = RawPostSecurityTest.Response()
            type(self).instances.append(self)

        def set_tunnel(self, host, port, headers=None):
            self.tunnel = (host, port, headers)

        def putrequest(self, *args, **kwargs):
            pass

        def putheader(self, *args, **kwargs):
            pass

        def endheaders(self, body=None):
            pass

        def getresponse(self):
            return self.response

        def close(self):
            self.closed = True

    def test_no_proxy_bypasses_configured_proxy(self):
        self.Connection.instances = []
        with mock.patch.dict(os.environ, {
                "HTTPS_PROXY": "http://proxy.invalid:8080",
                "NO_PROXY": "api.qianjiapp.com"}, clear=False), \
                mock.patch.object(client_mod.http.client, "HTTPSConnection",
                                  self.Connection):
            self.assertEqual(client_mod._raw_post(
                "https://api.qianjiapp.com/client/init", {}, "a=1"), "{}")
        self.assertIsNone(self.Connection.instances[0].tunnel)

    def test_http_proxy_uses_connect_tunnel(self):
        self.Connection.instances = []
        with mock.patch.dict(os.environ, {
                "HTTPS_PROXY": "http://proxy.invalid:8080",
                "NO_PROXY": ""}, clear=False), \
                mock.patch.object(client_mod.http.client, "HTTPSConnection",
                                  self.Connection):
            self.assertEqual(client_mod._raw_post(
                "https://api.qianjiapp.com/client/init", {}, "a=1"), "{}")
        self.assertEqual(self.Connection.instances[0].host, "proxy.invalid")
        self.assertEqual(self.Connection.instances[0].port, 8080)
        self.assertEqual(self.Connection.instances[0].tunnel[:2],
                         ("api.qianjiapp.com", 443))

    def test_https_proxy_is_rejected_instead_of_misused(self):
        with mock.patch.dict(os.environ, {
                "HTTPS_PROXY": "https://proxy.invalid:8443",
                "NO_PROXY": ""}, clear=False):
            with self.assertRaises(QianjiError) as ctx:
                client_mod._raw_post(
                    "https://api.qianjiapp.com/client/init", {}, "a=1")
        self.assertEqual(ctx.exception.code, "PROXY_CONFIG")

    def test_api_response_size_limit(self):
        self.Connection.instances = []

        class TooLarge(self.Connection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.response = RawPostSecurityTest.Response(b"12345")

        with mock.patch.object(client_mod, "API_MAX_RESPONSE_BYTES", 4), \
                mock.patch.object(client_mod.http.client, "HTTPSConnection",
                                  TooLarge):
            with self.assertRaises(QianjiError) as ctx:
                client_mod._raw_post(
                    "https://api.qianjiapp.com/client/init", {}, "a=1")
        self.assertEqual(ctx.exception.code, "UPSTREAM_TOO_LARGE")


if __name__ == "__main__":
    unittest.main()
