# -*- coding: utf-8 -*-
"""第四轮定向离线测试：平账 balance-set（bill/silent/外币/flag）、add --flag、
已关联退款账单改非资金字段（关系字段原样保留）、refund-edit / refund-delete、
apply 计划（dry-run、危险操作需 --yes、断点续跑、停止）。不连网络、不含真实 ID。"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from qianji_cli import cli  # noqa: E402
from qianji_cli.client import QianjiClient, QianjiError  # noqa: E402
from test_safety import TOKEN, _asset  # noqa: E402
from test_write import FakeServer, PLAIN_BILL, _seed_global_category  # noqa: E402


def _server(bills=()):
    server = _seed_global_category(FakeServer(bills))
    server.link_bill_assets = True
    server.link_refund_rfds = True
    _asset(server, "100", money="1000.00", currency="CNY", name="人民币卡")
    _asset(server, "200", money="500.00", currency="USD", name="美元账户")
    return server


def _client(server, sent=None):
    def fetcher(url, headers, body):
        if sent is not None:
            sent.append((url.replace("https://api.qianjiapp.com", ""), body))
        return server(url, headers, body)
    return QianjiClient(session={"uid": "u-test", "utoken": TOKEN, "devid": "d"},
                        fetcher=fetcher, sleeper=lambda s: None)


def _run(argv, server, state_dir):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, {"QIANJI_STATE_DIR": state_dir}), \
            mock.patch.object(cli.sys.stdin, "isatty", return_value=False), \
            redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv, client_factory=lambda: _client(server))
    return code, out.getvalue(), err.getvalue()


def _v(sent, path):
    from urllib.parse import parse_qs
    return [parse_qs(body)["v"][0] for p, body in sent if p == path]


class BalanceSetTest(unittest.TestCase):
    def test_bill_mode_income_with_flag_and_remark(self):
        server = _server()
        out = _client(server).balance_set("100", "1012.50", remark="对账")
        bill = server.store[out["bill_id"]]
        self.assertEqual(str(bill["type"]), "1")
        self.assertEqual(bill["money"], "12.50")
        self.assertEqual(str(bill["extra"]["flag"]), "1")
        self.assertEqual(bill["remark"], "平账(1000.00 ~ 1012.50) 对账")
        self.assertEqual(server.assets["100"]["money"], "1012.50")
        self.assertTrue(out["verified"])

    def test_bill_mode_negative_diff_on_usd_asset_writes_usd(self):
        server = _server()
        out = _client(server).balance_set("200", "480.00")
        bill = server.store[out["bill_id"]]
        self.assertEqual(str(bill["type"]), "0")
        self.assertEqual(bill["money"], "20.00")
        self.assertEqual(bill["extra"]["curr"]["ss"], "USD")
        self.assertEqual(server.assets["200"]["money"], "480.00")
        self.assertTrue(out["balance_verified"])

    def test_zero_diff_does_nothing(self):
        server = _server()
        out = _client(server).balance_set("100", "1000")
        self.assertFalse(out["changed"])
        self.assertNotIn("/bill/syncall", server.calls)
        self.assertNotIn("/asset/submit", server.calls)

    def test_silent_mode_submits_asset_and_reports_initmoney(self):
        server = _server()
        server.assets["100"]["extra"] = {"initmoney": "900"}
        out = _client(server).balance_set("100", "1234.56", mode="silent")
        self.assertNotIn("/bill/syncall", server.calls)
        self.assertIn("/asset/submit", server.calls)
        self.assertEqual(server.assets["100"]["money"], "1234.56")
        self.assertEqual(out["initmoney_before"], "900")
        self.assertIs(out["initmoney_changed"], False)

    def test_dry_run_shows_old_target_diff_and_sends_nothing(self):
        server = _server()
        state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state_dir)
        code, out, err = _run(["balance-set", "--asset", "美元账户", "--to", "510"],
                              server, state_dir)
        self.assertEqual(code, 0, err)
        self.assertIn("500.00 → 510.00 USD", out)
        self.assertIn("差额 10.00", out)
        self.assertIn('"flag":1', out)
        self.assertNotIn("/bill/syncall", server.calls)

    def test_add_flag_payload(self):
        server = _server()
        out = _client(server).create_bill("-1", "10", "3.00", assetid="100", flag=1)
        self.assertEqual(str(server.store[out["id"]]["extra"]["flag"]), "1")


class RelatedBillEditTest(unittest.TestCase):
    def _bill(self):
        # 父账带退款关系：rfds 值是 JSON 数字（类型必须原样保留）
        return dict(PLAIN_BILL, assetid="100", extra={"rfds": {"1700000000000100099": 6.75},
                                                     "flag": 0, "tags": []})

    def test_remark_edit_preserves_relations_and_balances(self):
        server = _server([self._bill()])
        sent = []
        out = _client(server, sent).update_bill(PLAIN_BILL["id"], remark="新备注", flag=2)
        v = _v(sent, "/bill/syncall")[0]
        self.assertIn('"rfds":{"1700000000000100099":6.75}', v)   # 数字原样
        self.assertIn('"status":2', v)
        self.assertTrue(out["relations_preserved"])
        self.assertEqual(server.store[PLAIN_BILL["id"]]["remark"], "新备注")
        self.assertEqual(server.assets["100"]["money"], "1000.00")

    def test_money_asset_type_changes_still_refused(self):
        server = _server([self._bill()])
        for kwargs in ({"money": "1.00"}, {"assetid": "200"}, {"bill_type": 1}):
            with self.assertRaises(QianjiError) as ctx:
                _client(server).update_bill(PLAIN_BILL["id"], **kwargs)
            self.assertEqual(ctx.exception.code, "RELATED_BILL")
        self.assertNotIn("/bill/syncall", server.calls)

    def test_relation_change_detected_after_submit(self):
        server = _server([self._bill()])
        client = _client(server)
        real = server.__call__

        def tamper(url, headers, body):
            resp = real(url, headers, body)
            if url.endswith("/bill/syncall"):
                server.store[PLAIN_BILL["id"]]["extra"]["rfds"] = {}
            return resp
        client._fetcher = tamper
        with self.assertRaises(QianjiError) as ctx:
            client.update_bill(PLAIN_BILL["id"], remark="x")
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("rfds", ctx.exception.message)


class RefundEditDeleteTest(unittest.TestCase):
    def _source(self):
        return dict(PLAIN_BILL, assetid="100", money="6.75", extra={"curr": {
            "ss": "EGP", "sv": "45", "bs": "CNY", "bv": "6.75", "ts": "CNY", "tv": "6.75"}})

    def test_refund_edit_payload_and_cap_excludes_self(self):
        server = _server([self._source()])
        first = _client(server).create_refund(PLAIN_BILL["id"], "30.00", account_amount="4.50")
        second = _client(server).create_refund(PLAIN_BILL["id"], "10.00", account_amount="1.50")
        # 把第一笔从 30 改到 35：其他已退 10，35+10=45 刚好不超
        sent = []
        out = _client(server, sent).refund_edit(first["id"], money="35.00")
        v = json.loads(_v(sent, "/bill/refund2")[0])
        self.assertEqual(str(v["billid"]), first["id"])
        self.assertEqual(v["currency"]["sv"], 35.00)
        self.assertEqual(str(v["money"]), "5.25")       # 按原退款比例 4.50/30 缩放
        self.assertEqual(server.store[first["id"]]["money"], "5.25")
        self.assertEqual(server.assets["100"]["money"], "1006.75")
        self.assertTrue(out["balance_verified"])
        with self.assertRaises(QianjiError) as ctx:     # 35 + 其他 10 已满，改 36 超限
            _client(server).refund_edit(first["id"], money="36.00")
        self.assertEqual(ctx.exception.code, "REFUND_AMOUNT")
        self.assertTrue(second["verified"])

    def test_refund_edit_rejects_non_refund(self):
        server = _server([self._source()])
        with self.assertRaises(QianjiError) as ctx:
            _client(server).refund_edit(PLAIN_BILL["id"], money="1.00")
        self.assertEqual(ctx.exception.code, "REFUND_TYPE")

    def test_refund_delete_reports_rfds_cleanup(self):
        for clean in (True, False):
            server = _server([self._source()])
            server.clean_rfds_on_delete = clean
            r = _client(server).create_refund(PLAIN_BILL["id"], "45.00", account_amount="6.75")
            out = _client(server).refund_delete(r["id"])
            self.assertNotIn(r["id"], server.store)
            self.assertIs(out["parent_rfds_cleaned"], clean)
            self.assertEqual("warning" in out, not clean)
            self.assertEqual(server.assets["100"]["money"], "1000.00")
            self.assertTrue(out["balance_verified"])


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td)
        self.state = os.path.join(self.td, "state")

    def _plan(self, rows):
        path = os.path.join(self.td, "plan.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return path

    def test_dry_run_whole_plan_sends_nothing_and_sums_deltas(self):
        server = _server([dict(PLAIN_BILL, assetid="100")])
        plan = self._plan([
            {"op": "add", "key": "a1", "money": "12.00", "category": "三餐", "asset": "人民币卡"},
            {"op": "balance-set", "key": "b1", "asset": "美元账户", "to": "490"},
            {"op": "delete", "key": "d1", "id": PLAIN_BILL["id"]},
        ])
        code, out, err = _run(["apply", plan, "--json"], server, self.state)
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        self.assertEqual([r["status"] for r in summary["results"]], ["dry-run"] * 3)
        net = {x["asset_id"]: x["delta"] for x in summary["expected_net_by_asset"]}
        self.assertEqual(net, {"100": "8.00", "200": "-10.00"})   # -12 + 20（删 20 元支出）
        self.assertNotIn("/bill/syncall", server.calls)

    def test_confirm_requires_yes_for_delete(self):
        server = _server([dict(PLAIN_BILL, assetid="100")])
        plan = self._plan([{"op": "delete", "key": "d1", "id": PLAIN_BILL["id"]}])
        code, _out, err = _run(["apply", plan, "--confirm"], server, self.state)
        self.assertEqual(code, 1)
        self.assertIn("CONFIRM_REQUIRED", err)
        self.assertNotIn("/bill/syncall", server.calls)

    def test_stop_on_failure_then_resume_skips_done_keys(self):
        server = _server()
        plan = self._plan([
            {"op": "add", "key": "k1", "money": "1.00", "category": "三餐", "asset": "人民币卡",
             "remark": "甲"},
            {"op": "add", "key": "k2", "money": "2.00", "category": "不存在的分类"},
            {"op": "add", "key": "k3", "money": "3.00", "category": "三餐"},
        ])
        code, out, err = _run(["apply", plan, "--confirm", "--json"], server, self.state)
        self.assertEqual(code, 1, err)
        summary = json.loads(out)
        self.assertEqual([r["status"] for r in summary["results"]], ["ok", "failed_no_write"])
        self.assertEqual(summary["not_run"], ["k3"])
        self.assertEqual(server.calls.count("/bill/syncall"), 1)
        # 修好计划后重跑：k1 跳过（不重复记账），k2/k3 执行
        plan = self._plan([
            {"op": "add", "key": "k1", "money": "1.00", "category": "三餐", "asset": "人民币卡",
             "remark": "甲"},
            {"op": "add", "key": "k2", "money": "2.00", "category": "三餐"},
            {"op": "add", "key": "k3", "money": "3.00", "category": "三餐"},
        ])
        code, out, err = _run(["apply", plan, "--confirm", "--json"], server, self.state)
        self.assertEqual(code, 0, err)
        statuses = [r["status"] for r in json.loads(out)["results"]]
        self.assertEqual(statuses, ["skipped", "ok", "ok"])
        self.assertEqual(server.calls.count("/bill/syncall"), 3)
        self.assertEqual(server.assets["100"]["money"], "999.00")

    def test_unconfirmed_key_blocks_rerun(self):
        server = _server()
        plan = self._plan([{"op": "add", "key": "k1", "money": "1.00", "category": "三餐"}])
        journal = os.path.join(self.state, "apply-plan.journal.jsonl")
        os.makedirs(self.state)
        with open(journal, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"key": "k1", "status": "unconfirmed", "message": "x"}) + "\n")
        code, out, _err = _run(["apply", plan, "--confirm", "--json"], server, self.state)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["results"][0]["status"], "blocked")
        self.assertNotIn("/bill/syncall", server.calls)


if __name__ == "__main__":
    unittest.main()
