# -*- coding: utf-8 -*-
"""多币种定向离线测试：普通外币、跨币消费、跨币转账、外币退款、外币改账缩放、
余额核验与只读视图。夹具采用作者账号反推出的样本形态（金额取自协调者给的例子），
不含任何真实 ID/uid。"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from qianji_cli import cli, fx  # noqa: E402
from qianji_cli.client import QianjiError  # noqa: E402
from test_safety import _asset, _client  # noqa: E402
from test_write import FakeServer, PLAIN_BILL, _seed_global_category  # noqa: E402

CNY, USD, HKD = "a-cny", "a-usd", "a-hkd"


def _server(bills=()):
    server = FakeServer(bills)
    server.link_bill_assets = True
    server.link_refund_rfds = True
    _asset(server, "100", money="1000.00", currency="CNY", name="人民币卡")
    _asset(server, "200", money="500.00", currency="USD", name="美元账户")
    _asset(server, "300", money="5000.00", currency="HKD", name="港币账户")
    return server


def _curr(bill):
    return {k: str(v) for k, v in ((bill.get("extra") or {}).get("curr") or {}).items()}


class CommonBillFxTest(unittest.TestCase):
    def test_usd_account_spending_uses_usd_money(self):
        # 样本：USD 账户花 16.62 USD → ss=USD sv=16.62, ts=CNY tv=bv=111.54, money=16.62
        server = _server()
        out = _client(server).create_bill("-1", "10", "16.62", assetid="200",
                                          base_money="111.54")
        stored = server.store[out["id"]]
        self.assertEqual(stored["money"], "16.62")
        self.assertEqual(_curr(stored), {"ss": "USD", "sv": "16.62", "bs": "CNY",
                                         "bv": "111.54", "ts": "CNY", "tv": "111.54"})
        self.assertTrue(out["balance_verified"])
        self.assertEqual(server.assets["200"]["money"], "483.38")

    def test_currency_equal_to_usd_asset_does_not_store_base_amount(self):
        # 回归：--currency USD 写到 USD 资产时旧实现把 money 存成 CNY 折算额
        server = _server()
        out = _client(server).create_bill("-1", "10", "10.00", currency="USD",
                                          assetid="200")
        self.assertEqual(server.store[out["id"]]["money"], "10.00")
        self.assertEqual(server.assets["200"]["money"], "490.00")

    def test_cny_card_swiping_usd_with_account_amount(self):
        # 样本：CNY 卡刷 USD 16.9 → ss=USD sv=16.9, ts=CNY tv=112.89, bv=112.89, money=112.89
        server = _server()
        out = _client(server).create_bill("-1", "10", "16.90", currency="USD",
                                          assetid="100", account_amount="112.89")
        stored = server.store[out["id"]]
        self.assertEqual(stored["money"], "112.89")
        self.assertEqual(_curr(stored), {"ss": "USD", "sv": "16.90", "bs": "CNY",
                                         "bv": "112.89", "ts": "CNY", "tv": "112.89"})
        self.assertNotIn("estimated", out)
        self.assertTrue(out["balance_verified"])

    def test_cross_currency_without_account_amount_is_estimated(self):
        server = _server()
        out = _client(server).create_bill("-1", "10", "10.00", currency="USD",
                                          assetid="300")
        self.assertTrue(out["estimated"])
        self.assertIn("tv", out["estimated_fields"])
        curr = _curr(server.store[out["id"]])
        self.assertEqual(curr["ts"], "HKD")
        self.assertEqual(server.store[out["id"]]["money"], curr["tv"])
        self.assertTrue(out["balance_verified"])

    def test_cny_asset_without_currency_has_no_curr(self):
        server = _server()
        out = _client(server).create_bill("-1", "10", "5.00", assetid="100")
        self.assertNotIn("curr", (server.store[out["id"]].get("extra") or {}))

    def test_add_dry_run_payload_for_cross_currency(self):
        server = _seed_global_category(_server())
        state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state_dir)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"QIANJI_STATE_DIR": state_dir}), \
                redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["add", "--money", "16.90", "--category", "三餐",
                             "--asset", "人民币卡", "--currency", "USD",
                             "--account-amount", "112.89", "--json"],
                            client_factory=lambda: _client(server))
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        bill = json.loads(payload["raw_v"])["bills"]["changelist"][0]
        self.assertEqual(str(bill["money"]), "112.89")
        self.assertEqual(bill["extra"]["curr"]["ts"], "CNY")
        self.assertNotIn("/bill/syncall", server.calls)


class TransferFxTest(unittest.TestCase):
    def test_hkd_to_usd_transfer_credits_tv_and_verifies_both(self):
        # 样本：HKD→USD ss=HKD sv=1579.66, ts=USD tv=200.3, bs=CNY bv=1351.06
        server = _server()
        out = _client(server).create_transfer(
            "-1", "300", "200", "1579.66", to_amount="200.30", base_money="1351.06")
        stored = next(b for b in server.store.values() if b["id"] == out["id"])
        self.assertEqual(_curr(stored), {"ss": "HKD", "sv": "1579.66", "bs": "CNY",
                                         "bv": "1351.06", "ts": "USD", "tv": "200.30"})
        self.assertEqual(server.assets["300"]["money"], "3420.34")
        self.assertEqual(server.assets["200"]["money"], "700.30")
        self.assertTrue(all(c["verified"] for c in out["balance_checks"]))

    def test_cross_currency_requires_to_amount_or_estimate(self):
        server = _server()
        with self.assertRaises(QianjiError) as ctx:
            _client(server).create_transfer("-1", "100", "200", "100.00")
        self.assertEqual(ctx.exception.code, "TO_AMOUNT_REQUIRED")
        self.assertNotIn("/bill/syncall", server.calls)
        out = _client(server).create_transfer("-1", "100", "200", "100.00", estimate=True)
        self.assertTrue(out["estimated"])
        self.assertEqual(out["curr"]["bv"], "100.00")  # 转出端为本位币时 bv = 转出额

    def test_discount_and_fee_balance_rule(self):
        # 账单重算验证的口径：优惠由转入方多收，手续费由转出方多付
        server = _server()
        _asset(server, "101", money="0.00", currency="CNY")
        out = _client(server).create_transfer("-1", "100", "101", "100.00", discount="2.00")
        self.assertEqual(out["stored_money"], "98.00")
        self.assertEqual(server.assets["100"]["money"], "902.00")
        self.assertEqual(server.assets["101"]["money"], "100.00")
        out = _client(server).create_transfer("-1", "100", "101", "50.00", fee="1.00")
        self.assertEqual(server.assets["100"]["money"], "852.00")
        self.assertEqual(server.assets["101"]["money"], "149.00")
        self.assertTrue(all(c["verified"] for c in out["balance_checks"]))

    def test_same_currency_transfer_has_no_curr(self):
        server = _server()
        _asset(server, "101", money="0.00", currency="CNY")
        out = _client(server).create_transfer("-1", "100", "101", "10.00")
        self.assertIsNone(out["curr"])


class RefundFxTest(unittest.TestCase):
    def _egp_bill(self):
        # 样本形态：EGP 45 消费记到 CNY 卡，ss=EGP sv=45, ts=CNY tv=6.75, money=6.75
        return dict(PLAIN_BILL, assetid="100", money="6.75", extra={"curr": {
            "ss": "EGP", "sv": "45", "bs": "CNY", "bv": "6.75", "ts": "CNY", "tv": "6.75"}})

    def test_foreign_refund_payload_cap_and_balance(self):
        bill = self._egp_bill()
        server = _server([bill])
        out = _client(server).create_refund(bill["id"], "45.00", account_amount="6.75")
        child = server.store[out["id"]]
        self.assertEqual(child["money"], "6.75")
        self.assertEqual(_curr(child), {"ss": "EGP", "sv": "45.00", "ts": "CNY",
                                        "tv": "6.75", "bs": "CNY", "bv": "6.75"})
        self.assertTrue(out["balance_verified"])
        self.assertTrue(out["parent_rfds_linked"])
        self.assertEqual(server.assets["100"]["money"], "1006.75")
        with self.assertRaises(QianjiError) as ctx:  # 按原币 sv 累计封顶
            _client(server).create_refund(bill["id"], "1.00", account_amount="0.15")
        self.assertEqual(ctx.exception.code, "REFUND_AMOUNT")

    def test_cross_currency_refund_requires_account_amount(self):
        bill = self._egp_bill()
        server = _server([bill])
        with self.assertRaises(QianjiError) as ctx:
            _client(server).create_refund(bill["id"], "10.00")
        self.assertEqual(ctx.exception.code, "ACCOUNT_AMOUNT_REQUIRED")
        self.assertNotIn("/bill/refund2", server.calls)

    def test_usd_account_refund_to_other_asset(self):
        bill = dict(PLAIN_BILL, assetid="200", money="16.62", extra={"curr": {
            "ss": "USD", "sv": "16.62", "bs": "CNY", "bv": "111.54", "ts": "CNY", "tv": "111.54"}})
        server = _server([bill])
        out = _client(server).create_refund(bill["id"], "16.62", to_asset="100",
                                            account_amount="111.50")
        self.assertEqual(out["account_currency"], "CNY")
        self.assertEqual(server.store[out["id"]]["assetid"], "100")
        self.assertEqual(server.assets["100"]["money"], "1111.50")

    def test_same_currency_refund_defaults_to_source_asset(self):
        # 回归：服务端不带 assetid 时退款不入任何资产，必须显式提交原账资产
        bill = dict(PLAIN_BILL, assetid="100", money="10.00")
        server = _server([bill])
        out = _client(server).create_refund(bill["id"], "3.00")
        self.assertEqual(server.store[out["id"]]["assetid"], "100")
        self.assertEqual(server.assets["100"]["money"], "1003.00")
        self.assertTrue(out["balance_verified"])


class EditFxTest(unittest.TestCase):
    def test_money_change_rescales_with_historical_rate(self):
        bill = dict(PLAIN_BILL, assetid="100", money="112.89", extra={"curr": {
            "ss": "USD", "sv": "16.9", "bs": "CNY", "bv": "112.89", "ts": "CNY", "tv": "112.89"}})
        server = _server([bill])
        out = _client(server).update_bill(bill["id"], money="33.80")
        stored = server.store[bill["id"]]
        self.assertEqual(stored["money"], "225.78")
        self.assertEqual(_curr(stored)["sv"], "33.80")
        self.assertEqual(_curr(stored)["tv"], "225.78")
        self.assertEqual(_curr(stored)["bv"], "225.78")
        self.assertTrue(out["balance_verified"])
        self.assertEqual(server.assets["100"]["money"], str(Decimal("1000.00") - Decimal("112.89")))

    def test_usd_account_bill_money_is_usd(self):
        bill = dict(PLAIN_BILL, assetid="200", money="16.62", extra={"curr": {
            "ss": "USD", "sv": "16.62", "bs": "CNY", "bv": "111.54", "ts": "CNY", "tv": "111.54"}})
        server = _server([bill])
        out = _client(server).update_bill(bill["id"], money="20.00", base_money="134.00")
        stored = server.store[bill["id"]]
        self.assertEqual(stored["money"], "20.00")
        self.assertEqual(_curr(stored)["bv"], "134.00")
        self.assertEqual(out["balance_checks"][0]["actual_delta"], "-3.38")

    def test_remark_only_keeps_curr_untouched(self):
        legacy = {"ss": "JPY", "sv": "1000", "bs": "CNY", "bv": "47.5"}  # 无 ts/tv 的老账单
        bill = dict(PLAIN_BILL, assetid="-1", money="47.5", extra={"curr": legacy})
        server = _server([bill])
        _client(server).update_bill(bill["id"], remark="只改备注")
        self.assertEqual(_curr(server.store[bill["id"]]), legacy)

    def test_move_to_other_currency_asset_needs_amount_or_estimate(self):
        bill = dict(PLAIN_BILL, assetid="200", money="16.62", extra={"curr": {
            "ss": "USD", "sv": "16.62", "bs": "CNY", "bv": "111.54", "ts": "CNY", "tv": "111.54"}})
        server = _server([bill])
        with self.assertRaises(QianjiError) as ctx:
            _client(server).update_bill(bill["id"], assetid="300")
        self.assertEqual(ctx.exception.code, "ACCOUNT_AMOUNT_REQUIRED")
        self.assertNotIn("/bill/syncall", server.calls)
        out = _client(server).update_bill(bill["id"], assetid="300", account_amount="130.00")
        self.assertEqual(server.store[bill["id"]]["money"], "130.00")
        self.assertEqual(_curr(server.store[bill["id"]])["ts"], "HKD")
        checks = {c["asset_id"]: c["actual_delta"] for c in out["balance_checks"]}
        self.assertEqual(checks, {"200": "16.62", "300": "-130.00"})


class FxViewsTest(unittest.TestCase):
    def test_fx_summary_converts_and_groups(self):
        assets = [
            {"id": "1", "name": "a", "money": "100", "currency": "USD", "type": "1", "incount": "1"},
            {"id": "2", "name": "b", "money": "-50", "currency": "CNY", "type": "2", "incount": "1"},
            {"id": "3", "name": "c", "money": "10", "currency": "", "type": "1", "incount": "0"},
        ]
        s = fx.fx_summary(assets, {"CNY": Decimal("1"), "USD": Decimal("7")}, "CNY")
        self.assertEqual(s["totals"], {"assets": "700.00", "liabilities": "-50.00",
                                       "net": "650.00", "not_counted": "10.00"})
        self.assertEqual([c["currency"] for c in s["by_currency"]], ["CNY", "USD"])

    def test_recompute_balances_model(self):
        assets = [{"id": "1", "money": "60", "extra": {"initmoney": "100"}},
                  {"id": "2", "money": "20.3", "extra": json.dumps({"initmoney": "0"})}]
        bills = [
            {"type": "0", "money": "30", "assetid": "1"},
            {"type": "1", "money": "10", "assetid": "1"},
            {"type": "2", "money": "20", "fromid": "1", "targetid": "2",
             "extra": {"transfee": "0", "curr": {"ss": "CNY", "sv": "20", "ts": "USD", "tv": "20.3"}}},
            {"type": "20", "money": "0", "assetid": "1"},
            {"type": "7", "money": "5", "assetid": "1"},
        ]
        bills.append({"type": "3", "money": "98", "fromid": "1", "targetid": "2",
                      "extra": {"transfee": "-2"}})  # 优惠 2：转出 −98，转入 +100
        assets[0]["money"] = "-38"
        assets[1]["money"] = "120.3"
        r = fx.recompute_balances(assets, bills)
        rows = {x["id"]: x for x in r["assets"]}
        self.assertEqual(rows["1"]["diff"], "0")
        self.assertEqual(rows["2"]["recomputed"], "120.3")
        self.assertEqual(r["unknown_types"], {"7": 1})

    def test_recompute_flags_refund_money_not_equal_tv(self):
        # 历史口径：外币退款到 CNY 账户却 money=sv（45），tv=6.75 才是到账人民币
        assets = [{"id": "1", "money": "45", "currency": "CNY", "extra": {"initmoney": "0"}}]
        bills = [{"type": "20", "money": "45", "assetid": "1",
                  "extra": {"curr": {"ss": "EGP", "sv": "45", "ts": "CNY", "tv": "6.75",
                                     "bs": "CNY", "bv": "6.75"}}}]
        row = fx.recompute_balances(assets, bills)["assets"][0]
        self.assertEqual(row["diff"], "0")
        self.assertEqual(row["tv_mismatch_bills"], 1)
        self.assertEqual(row["diff_if_tv"], "38.25")


if __name__ == "__main__":
    unittest.main()
