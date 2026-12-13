# -*- coding: utf-8 -*-
"""写入（新建账单）离线测试：假传输层捕获载荷，不连真实账号。"""
import json
import sys
import threading
import time
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, __file__.rsplit("/tests/", 1)[0])
from qianji_cli.client import (
    IMPORT_MAX_BYTES,
    IMPORT_MAX_LINES,
    UPLOAD_MAX_RESPONSE_BYTES,
    QianjiClient,
    QianjiError,
)  # noqa: E402


def make_client(behavior):
    captured = {}

    def fetcher(url, headers, body_str):
        path = url.replace("https://api.qianjiapp.com", "")
        form = urllib.parse.parse_qs(body_str)
        if path == "/bill/syncall":
            captured["v"] = form["v"][0]
            payload = json.loads(form["v"][0], parse_int=str, parse_float=str)
            bill = payload["bills"]["changelist"][0]
            captured["bill"] = bill
            return json.dumps(behavior["syncall"](bill))
        if path == "/syncv2/pull":
            return json.dumps(behavior["pull"](captured.get("bill")))
        raise AssertionError(f"unexpected path {path}")

    client = QianjiClient(
        session={"uid": "u-test", "utoken": "t", "devid": "d"}, fetcher=fetcher,
        sleeper=lambda s: None,  # 离线测试不真睡（9002 退避/限速）
    )
    return client, captured


def ok_syncall(bill):
    return {"ec": 200, "data": {"sync_result": {"bill": {
        "new_ids": [bill["id"]], "conf_ids": [], "has_failed": 0}}}}


def pull_with(bill):
    def _pull(sent):
        changes = []
        if bill is not None:
            changes = [{
                "id": sent["id"], "bookid": sent["bookid"],
                "cateid": sent["cateid"], "type": int(sent["type"]),
                "money": sent["money"], "time": int(sent["time"]),
                "remark": sent.get("remark", ""),
            }]
        return {"ec": 200, "data": {
            "hasmore": 0, "bookid": "-1", "pageoffset": 0, "pagesign": "",
            "changes": changes, "deletes": [], "categories": [],
            "lasttimes": {"-1": "1"}}}
    return _pull


class CreateBillTest(unittest.TestCase):
    def test_payload_shape_and_numbers(self):
        client, captured = make_client(
            {"syncall": ok_syncall, "pull": pull_with(True)})
        created = client.create_bill("-1", "10", "12.50", 0, "午餐")
        self.assertTrue(created["verified"])
        v = captured["v"]
        # 金额与长 ID 必须是 JSON 数字 token，不能带引号、不能丢精度
        self.assertIn('"money":12.50', v)
        bill = captured["bill"]
        self.assertEqual(bill["money"], "12.50")
        self.assertEqual(len(bill["id"]), 19)
        self.assertEqual(bill["status"], "2")
        self.assertEqual(bill["assetid"], "-1")
        self.assertEqual(bill["userid"], "u-test")
        self.assertEqual(bill["images"], [])

    def test_rejected_when_new_ids_missing(self):
        def bad_syncall(bill):
            return {"ec": 200, "data": {"sync_result": {"bill": {
                "new_ids": [], "conf_ids": [], "has_failed": 0}}}}
        client, _ = make_client({"syncall": bad_syncall, "pull": pull_with(True)})
        with self.assertRaises(QianjiError) as ctx:
            client.create_bill("-1", "10", "1.00", 0)
        self.assertEqual(ctx.exception.code, "WRITE_REJECTED")

    def test_unconfirmed_when_pull_missing(self):
        client, _ = make_client(
            {"syncall": ok_syncall, "pull": pull_with(None)})
        with self.assertRaises(QianjiError) as ctx:
            client.create_bill("-1", "10", "1.00", 0)
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")

    def test_post_accept_pull_failure_is_not_retryable_upstream_error(self):
        client, _ = make_client(
            {"syncall": ok_syncall, "pull": pull_with(True)})
        failure = QianjiError("UPSTREAM_UNCERTAIN", "pull timed out")
        # 写后核验先走增量窗口、缺失再全量：两条回拉路径都失败
        with mock.patch.object(client, "sync_pull_all", side_effect=failure), \
                mock.patch.object(client, "sync_pull_since", side_effect=failure):
            with self.assertRaises(QianjiError) as ctx:
                client.create_bill("-1", "10", "1.00", 0)
        exc = ctx.exception
        self.assertEqual(exc.code, "WRITE_UNCONFIRMED")
        self.assertFalse(exc.details["retryable"])
        self.assertEqual(len(exc.details["accepted_ids"]), 1)

    def test_pull_verification_covers_bookid_remark_and_time(self):
        for field in ("bookid", "remark", "time"):
            with self.subTest(field=field):
                client, captured = make_client(
                    {"syncall": ok_syncall, "pull": pull_with(True)})

                def bad_pull(_bookid, captured=captured, field=field):
                    sent = captured["bill"]
                    row = {
                        "id": sent["id"], "bookid": sent["bookid"],
                        "cateid": sent["cateid"], "type": int(sent["type"]),
                        "money": sent["money"], "time": int(sent["time"]),
                        "remark": sent.get("remark", ""),
                    }
                    if field == "bookid":
                        row["bookid"] = "999"
                    elif field == "remark":
                        row["remark"] = "错误备注"
                    else:
                        row["time"] += 1
                    return {"bills": [row], "categories": [], "deletes": []}

                def bad_window(_lasttimes, _bookid="-1", bad_pull=bad_pull):
                    return {"changes": bad_pull(None)["bills"], "deletes": [],
                            "categories": [], "lasttimes": {"-1": "1"}}

                with mock.patch.object(client, "sync_pull_all",
                                       side_effect=bad_pull), \
                        mock.patch.object(client, "sync_pull_since",
                                          side_effect=bad_window):
                    with self.assertRaises(QianjiError) as ctx:
                        client.create_bill("-1", "10", "1.00", 0, "正确备注")
                self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
                self.assertIn(field, ctx.exception.message)

    def test_partial_batch_never_reports_whole_batch_rejected(self):
        client, server = server_client([])
        server.syncall_accept_limit = 1
        with self.assertRaises(QianjiError) as ctx:
            client.create_bills([
                {"bookid": "-1", "cateid": "10", "money": "1.00",
                 "remark": "甲"},
                {"bookid": "-1", "cateid": "10", "money": "2.00",
                 "remark": "乙"},
            ])
        exc = ctx.exception
        self.assertEqual(exc.code, "WRITE_PARTIAL_UNCONFIRMED")
        self.assertFalse(exc.details["retryable"])
        self.assertEqual(len(exc.details["accepted_ids"]), 1)
        self.assertEqual(len(exc.details["missing_ids"]), 1)
        self.assertEqual(exc.details["verified_accepted_ids"],
                         exc.details["accepted_ids"])
        self.assertEqual(len(server.store), 1)

    def test_money_validation(self):
        client, _ = make_client({"syncall": ok_syncall, "pull": pull_with(True)})
        for bad in ("0", "-1", "1.005", "abc", "1000000000"):
            with self.assertRaises(QianjiError):
                client.create_bill("-1", "10", bad, 0)

    def test_bill_id_format(self):
        bid = QianjiClient.new_bill_id(1700000000000)
        self.assertTrue(bid.startswith("1700000000000"))
        self.assertEqual(len(bid), 19)
        self.assertTrue(100000 <= int(bid[-6:]) < 200000)


class FakeServer:
    """模拟钱迹同步语义的最小假服务端：changelist 新增/更新、dellist 删除、pull 回拉。"""

    def __init__(self, bills=()):
        self.store = {str(b["id"]): dict(b) for b in bills}
        self.assets = {}
        self.categories = []
        self.tag_groups = []
        self.books = [
            {"bookid": "-1", "name": "默认账本", "visible": True},
            {"bookid": "100", "name": "第二账本", "visible": True},
        ]
        self.saving_plans = []
        self.repeat_tasks = []
        self.list_ignores_page = False
        self.installments = []
        self.budgets = {}
        self.budget_reads = 0
        self.budget_read_mutation = None
        self.deposits = {}
        self.cards = []
        self.user_name = "测试用户"
        self.import_packs = []
        self.import_pack_count = 2
        self.import_pack_billlist = []
        self.confirm_import_count = 2
        self.submitfile_poll_distractor = False
        self.submitfile_extra_matching_packs = 0
        self.import_packs_bad = False
        self.import_delete_keep_pack = False
        self.import_delete_keep_bills = False
        self.import_delete_extra_ids = set()
        self.syncall_accept_limit = None
        self.saving_deposit_omit_transactions = False
        self.saving_cancel_noop = False
        self.saving_plan_drop_rule_field = None
        self.installment_bills_override = None
        self.repeat_toggle_noop = False
        self.repeat_submit_ignore = set()
        self.asset_update_ignore = set()
        self.card_update_ignore = set()
        self.card_create_ignore = set()
        self.tag_update_ignore = set()
        self.tag_archive_noop = False
        self.category_submitmultiple_skip = set()
        self.tagon = "0"
        # 账号档位：缺省按会员账号造数（viptype 为会员类型、vipend 远期），
        # 既有功能测试在会员口径下跑；权限边界测试自行改成普通用户。
        self.viptype = "1"
        self.vipstart = "1700000000"
        self.vipend = "4999999999"
        self.calls = []
        # 普通收支账单的资产余额联动（作者账号观察的服务端语义）：
        # 新增/更新时旧影响回滚、新影响生效；删除时回滚。balance_skew 用于
        # 模拟余额异常（每次生效时额外加上该值）。
        self.link_bill_assets = False
        self.balance_skew = "0"
        # 退款后在父账 extra.rfds 记录子账单（可选，模拟生产父子关系）
        self.link_refund_rfds = False
        self.clean_rfds_on_delete = False
        self.refund_edits = []

    def _unlink_refund(self, child):
        """删除退款行：退款到账资产回滚；clean_rfds_on_delete 时清理父账 rfds。"""
        from decimal import Decimal
        if self.link_bill_assets:
            asset = self.assets.get(str(child.get("assetid", "-1")))
            if asset is not None:
                asset["money"] = str(Decimal(str(asset["money"])) - Decimal(str(child["money"])))
        if self.clean_rfds_on_delete:
            parent = self.store.get(str((child.get("extra") or {}).get("refundsid")))
            if parent is not None:
                pextra = dict(parent.get("extra") or {})
                rfds = dict(pextra.get("rfds") or {})
                rfds.pop(str(child["id"]), None)
                pextra["rfds"] = rfds
                parent["extra"] = pextra

    def _edit_refund(self, src, spec):
        from decimal import Decimal
        rid = str(spec["billid"])
        child = self.store[rid]
        if self.link_bill_assets:
            old = self.assets.get(str(child.get("assetid", "-1")))
            if old is not None:
                old["money"] = str(Decimal(str(old["money"])) - Decimal(str(child["money"])))
        child["money"] = spec["money"]
        child["time"] = spec["time"]
        child["remark"] = spec.get("remark", "")
        if spec.get("assetid") is not None:
            child["assetid"] = str(spec["assetid"])
        extra = dict(child.get("extra") or {})
        if spec.get("currency"):
            extra["curr"] = dict(spec["currency"])
        child["extra"] = extra
        if self.link_bill_assets:
            new = self.assets.get(str(child.get("assetid", "-1")))
            if new is not None:
                new["money"] = str(Decimal(str(new["money"])) + Decimal(str(spec["money"])))
        if self.link_refund_rfds:
            pextra = dict(src.get("extra") or {})
            rfds = dict(pextra.get("rfds") or {})
            rfds[rid] = spec["money"]
            pextra["rfds"] = rfds
            src["extra"] = pextra
        self.refund_edits.append(spec)
        return json.dumps({"ec": 200, "data": {"list": []}})

    def _link_bill_asset(self, bill, sign):
        from decimal import Decimal
        if not self.link_bill_assets or bill is None:
            return
        btype = str(bill.get("type"))
        asset = self.assets.get(str(bill.get("assetid", "-1")))
        if btype not in ("0", "1", "5") or asset is None:
            return
        effect = Decimal(str(bill["money"])) * (1 if btype == "1" else -1) * sign
        if sign > 0:
            effect += Decimal(self.balance_skew)
        asset["money"] = str(Decimal(str(asset["money"])) + effect)

    def __call__(self, url, headers, body_str):
        path = url.replace("https://api.qianjiapp.com", "")
        form = urllib.parse.parse_qs(body_str)
        self.calls.append(path)
        if path == "/bill/syncall":
            payload = json.loads(form["v"][0], parse_int=str, parse_float=str)
            bills = payload.get("bills", {})
            result = {"new_ids": [], "update_ids": [], "del_ids": [],
                      "conf_ids": [], "has_failed": 0}
            for bill in bills.get("changelist", []):
                bid = str(bill["id"])
                if self.syncall_accept_limit is not None and \
                        len(result["new_ids"]) + len(result["update_ids"]) >= \
                        self.syncall_accept_limit:
                    continue
                result["update_ids" if bid in self.store else "new_ids"].append(bid)
                self._link_bill_asset(self.store.get(bid), -1)
                self.store[bid] = dict(bill)
                self._link_bill_asset(self.store[bid], 1)
                if str(bill.get("type")) in ("2", "3"):
                    from decimal import Decimal
                    adj = Decimal(str((bill.get("extra") or {}).get("transfee", 0)))
                    stored_amt = Decimal(str(bill["money"]))
                    src = self.assets.get(str(bill.get("fromid")))
                    dst = self.assets.get(str(bill.get("targetid")))
                    # 观察口径：手续费由转出方多付、优惠由转入方多收
                    if src is not None:
                        src["money"] = str(Decimal(str(src["money"])) - stored_amt - max(adj, Decimal("0")))
                    curr = (bill.get("extra") or {}).get("curr") or {}
                    if dst is not None:
                        # 跨币种转账：转入资产按 tv 入账（生产观察）
                        credit = Decimal(str(curr["tv"])) if curr.get("ts") and \
                            curr.get("ts") != curr.get("ss") else stored_amt + max(-adj, Decimal("0"))
                        dst["money"] = str(Decimal(str(dst["money"])) + credit)
            for bid in bills.get("dellist", []):
                gone = self.store.get(str(bid))
                self._link_bill_asset(gone, -1)
                if gone is not None and str(gone.get("type")) == "20":
                    self._unlink_refund(gone)
                self.store.pop(str(bid), None)
                result["del_ids"].append(str(bid))
            return json.dumps({"ec": 200, "data": {"sync_result": {"bill": result}}})
        if path == "/bill/refund2":
            src = self.store[form["did"][0]]
            spec = json.loads(form["v"][0], parse_int=str, parse_float=str)
            if spec.get("billid") is not None:
                return self._edit_refund(src, spec)
            rid = str(int(src["id"]) + 7 + len(self.store))
            child_extra = {"refundsid": src["id"], "flag": 0, "tags": [], "transfee": 0}
            if spec.get("currency"):
                child_extra["curr"] = dict(spec["currency"])
            # 真实服务端：v 不带 assetid 时退款不入任何资产（assetid=-1），不会回落到原账资产
            dest = str(spec.get("assetid", "-1"))
            self.store[rid] = {
                "id": rid, "userid": src["userid"], "bookid": src["bookid"],
                "cateid": src["cateid"], "type": "20", "money": spec["money"],
                "time": spec["time"], "remark": spec.get("remark", ""),
                "status": "1", "assetid": dest, "fromid": "-1", "targetid": "-1",
                "createtime": spec["time"], "updatetime": spec["time"],
                "platform": "0", "images": [],
                "extra": child_extra,
            }
            if self.link_refund_rfds:
                pextra = dict(src.get("extra") or {})
                rfds = dict(pextra.get("rfds") or {})
                rfds[rid] = spec["money"]
                pextra["rfds"] = rfds
                src["extra"] = pextra
            if self.link_bill_assets and dest in self.assets:
                from decimal import Decimal
                a = self.assets[dest]
                a["money"] = str(Decimal(str(a["money"])) + Decimal(str(spec["money"])))
            return json.dumps({"ec": 200, "data": {"list": []}})
        if path == "/baoxiao/baoxiao":
            spec = json.loads(form["v"][0], parse_int=str, parse_float=str)
            for sid, alloc in spec.items():
                src = self.store[sid]
                extra = dict(src.get("extra") or {"flag": 0, "tags": [], "transfee": 0})
                extra["bxs"] = {"bx1": {"money": alloc["money"]}}
                src["extra"] = extra
            return json.dumps({"ec": 200, "data": {}})
        if path == "/baoxiao/cancelbaoxiao":
            ids = json.loads(form["v"][0], parse_int=str)
            for sid in ids:
                extra = dict(self.store[str(sid)].get("extra") or {})
                extra.pop("bxs", None)
                self.store[str(sid)]["extra"] = extra
            return json.dumps({"ec": 200, "data": {}})
        if path == "/baoxiao/upgradev2":
            return json.dumps({"ec": 200, "data": {"v": 1}})
        if path == "/currency/listv2":
            return json.dumps({"ec": 200, "data": {"list": [
                {"symbol": "CNY", "name": "人民币", "baseprice": 1},
                {"symbol": "USD", "name": "美元", "baseprice": 6.675567},
                {"symbol": "HKD", "name": "港元", "baseprice": 0.851861},
            ]}})
        if path == "/asset/submit":
            obj = json.loads(form["v"][0], parse_int=str, parse_float=str)
            aid = str(obj.get("id") or "")
            if aid and aid in self.assets:
                stored = self.assets[aid]
                updates = {k: v for k, v in obj.items() if k != "id"}
                for key in self.asset_update_ignore:
                    updates.pop(key, None)
                stored.update(updates)
            else:
                aid = str(1790000000000 + len(self.assets) + 1)
                stored = dict(obj)
                stored["id"] = aid
                stored.setdefault("status", "0")
                stored["extra"] = {"initmoney": str(obj.get("money"))}
                self.assets[aid] = stored
            credit = stored.get("credit")
            if isinstance(credit, dict) and isinstance(credit.get("paydate"), str):
                # 实测口径（2026-12-04）：服务端落库后回读的 paydate 不带
                # d 后缀（提交 "5d"、回读 "5"），但 App 显示口径正确。
                credit = dict(credit)
                credit["paydate"] = credit["paydate"].rstrip("d")
                stored["credit"] = credit
            return json.dumps({"ec": 200, "data": {"asset": dict(stored)}})
        if path == "/asset/list":
            status = form.get("status", ["0"])[0]
            # 2026-12-06 实测行字段：list 行恒不含 remark/groupid 两键
            rows = [{k: v for k, v in a.items()
                     if k not in ("remark", "groupid")}
                    for a in self.assets.values()
                    if str(a.get("status", "0")) == status]
            return json.dumps({"ec": 200, "data": {"list": rows, "groups": []}})
        if path == "/asset/visible":
            asset = self.assets[form["did"][0]]
            asset["status"] = "0" if str(asset.get("status")) == "2" else "2"
            return json.dumps({"ec": 200, "data": {}})
        if path == "/billbatch/modify":
            ids = json.loads(form["billIds"][0])
            values = json.loads(form["values"][0])
            for bid in ids:
                bill = self.store[str(bid)]
                if "category" in values:
                    bill["cateid"] = str(values["category"])
                if "remark" in values:
                    bill["remark"] = values["remark"]
                if "time" in values:
                    bill["time"] = str(values["time"])
                if "bookid" in values:
                    bill["bookid"] = str(values["bookid"])
                if "tags" in values or "flag" in values:
                    extra = dict(bill.get("extra") or {"flag": 0, "tags": [], "transfee": 0})
                    if "tags" in values:
                        extra["tags"] = [str(t) for t in values["tags"]]
                    if "flag" in values:
                        extra["flag"] = str(values["flag"])
                    bill["extra"] = extra
            return json.dumps({"ec": 200, "data": {}})
        if path == "/billbatch/deletev2":
            for bid in json.loads(form["billIds"][0]):
                self.store.pop(str(bid), None)
            return json.dumps({"ec": 200, "data": {}})
        if path == "/saving/list":
            return json.dumps({"ec": 200, "data": {"list": self.saving_plans}})
        if path == "/saving/submit":
            # 按 2026-12-04 会员账号实测建模：rule 残缺（缺 mode /
            # startInSec 错键 / 关键字段缺失）被前置校验回 9002；
            # 修正方言后建计划成功，回存 rule 的值字符串化。
            self.last_saving_submit = dict(form)
            mode = form.get("mode", [""])[0]
            try:
                rule = json.loads(form["rule"][0])
            except (KeyError, ValueError):
                rule = None
            bad = not isinstance(rule, dict) or rule.get("mode") != mode \
                or "startInSec" in rule
            if not bad and mode == "custom":
                bad = rule.get("total") is None or rule.get("start") is None
            if not bad and mode == "fixedAmount":
                bad = any(rule.get(k) is None for k in
                          ("amount", "frequency", "period", "start"))
            if bad:
                return json.dumps({"ec": 9002, "em": "请求错误"})
            stored_rule = {k: (v if k in ("mode", "frequency") else str(v))
                           for k, v in rule.items()}
            if self.saving_plan_drop_rule_field:
                stored_rule.pop(self.saving_plan_drop_rule_field, None)
            planid = f"2612046b1250dc9502656{len(self.saving_plans):02d}"
            plan = {"planid": planid, "userid": "u-test",
                    "name": form["name"][0],
                    "rule": json.dumps(stored_rule, ensure_ascii=False),
                    "status": "1", "transactions": [],
                    "currency": form.get("currency", ["CNY"])[0],
                    "remark": form.get("remark", [""])[0]}
            self.saving_plans.append(plan)
            return json.dumps({"ec": 200, "data": {
                "planid": planid, "name": plan["name"],
                "rule": plan["rule"]}})
        if path == "/saving/deposit":
            dep_id = f"dep{len(self.deposits) + 1}"
            self.deposits[dep_id] = {"plan": form["did"][0],
                                     "amount": form["amount"][0]}
            for p in self.saving_plans:
                if str(p.get("planid") or p.get("id")) == form["did"][0] \
                        and isinstance(p.get("transactions"), list) \
                        and not self.saving_deposit_omit_transactions:
                    p["transactions"].append({
                        "transid": dep_id, "planid": form["did"][0],
                        "amount": form["amount"][0],
                        "time": form["time"][0],
                        "remark": form.get("remark", [""])[0],
                        "billid": None})
            return json.dumps({"ec": 200, "data": {"id": dep_id}})
        if path == "/saving/canceldeposit":
            self.deposits.pop(form["did"][0], None)
            if not self.saving_cancel_noop:
                did = form["did"][0]
                for p in self.saving_plans:
                    trans = p.get("transactions")
                    if isinstance(trans, list):
                        p["transactions"] = [
                            t for t in trans
                            if not (isinstance(t, dict) and str(
                                t.get("transid") or t.get("id")) == did)]
            return json.dumps({"ec": 200, "data": {}})
        if path == "/saving/delete":
            did = form["did"][0]
            plan = next((p for p in self.saving_plans
                         if str(p.get("planid") or p.get("id")) == did), None)
            trans = len((plan or {}).get("transactions") or [])
            self.saving_plans = [p for p in self.saving_plans
                                 if str(p.get("planid") or p.get("id")) != did]
            return json.dumps({"ec": 200, "data": {
                "result": {"trans": str(trans), "bills": "0"}}})
        if path == "/repeat_task/list":
            page = form.get("page", ["1"])[0]
            rows = self.repeat_tasks if (page == "1"
                                         or self.list_ignores_page) else []
            return json.dumps({"ec": 200, "data": {"list": rows}})
        if path == "/repeat_task/toggle":
            if not self.repeat_toggle_noop:
                for t in self.repeat_tasks:
                    if str(t["id"]) == form["did"][0]:
                        t["status"] = "0" if str(t.get("status")) == "1" else "1"
            return json.dumps({"ec": 200, "data": {}})
        if path == "/repeat_task/delete":
            self.repeat_tasks = [t for t in self.repeat_tasks
                                 if str(t["id"]) != form["did"][0]]
            return json.dumps({"ec": 200, "data": {}})
        if path == "/repeat_task/resetcount":
            for t in self.repeat_tasks:
                if str(t["id"]) == form["did"][0]:
                    t["count"] = "0"
            return json.dumps({"ec": 200, "data": {}})
        if path == "/repeat_task/submit":
            # 按 2026-12-04 会员账号实测的服务端校验顺序与文案建模：
            # 处理器读 @SerializedName 方言键（data.start / repeat.value /
            # fromid / targetid），校验顺序为账本 → 分类（须与账本同
            # bookid 范围）→ 开始日期 → 周期；缺失回对应 8888 文案。
            self.last_repeat_submit_v = form["v"][0]
            task = json.loads(form["v"][0])
            data = task.get("data") or {}
            if data.get("bookid") is None:
                return json.dumps({"ec": 8888, "em": "请选择账本"})
            cat = next((c for c in self.categories
                        if str(c.get("id")) == str(data.get("cateid"))), None)
            if cat is None or str(cat.get("bookid")) != str(data.get("bookid")):
                return json.dumps({"ec": 8888, "em":
                                   f"参数错误：此分类不存在3- {data.get('cateid')}"})
            if not data.get("start"):
                return json.dumps({"ec": 8888, "em": "请设置开始执行日期"})
            rep = data.get("repeat") or {}
            if not rep.get("type") or not rep.get("value"):
                return json.dumps({"ec": 8888, "em": "参数错误：请设置周期"})
            new_id = str(17963610312844264 + len(self.repeat_tasks))
            row_data = dict(data)
            for key in ("bookid", "cateid", "money", "fee", "fromid",
                        "targetid", "billflag"):
                if key in row_data:
                    row_data[key] = str(row_data[key])
            row_data["repeat"] = {
                "type": str(rep.get("type")),
                "value": [str(v) for v in rep.get("value") or []]}
            row_data.setdefault("time", "12:0")
            for key in self.repeat_submit_ignore:
                row_data.pop(key, None)
            self.repeat_tasks.append({
                "id": new_id, "status": "1", "count": "0",
                "type": str(task.get("type", 0)),
                "createtime": str(task.get("createtime", 0)),
                "updatetime": str(task.get("updatetime", 0)),
                "packid": "1796361031", "data": row_data})
            return json.dumps({"ec": 200, "data": {}})
        if path == "/installment/list":
            # 2026-12-06 受控实测：该端点带 page 参数直接回空（不是
            # 忽略 page），故只在请求不带 page 时返回计划。
            rows = [] if "page" in form else self.installments
            did = form.get("did", [None])[0]
            if did not in (None, "-1"):
                # 服务端按资产 id 返回计划；无 assetid 的手造计划视为通用
                rows = [p for p in rows
                        if str(p.get("assetid", did)) == str(did)]
            return json.dumps({"ec": 200, "data": {"list": rows}})
        if path == "/installment/delete":
            self.installments = [p for p in self.installments
                                 if str(p["id"]) != form["did"][0]]
            return json.dumps({"ec": 200, "data": {}})
        if path == "/installment/prepay":
            return json.dumps({"ec": 200, "data": {"prepaid": True}})
        if path == "/installment/submit":
            # 按 2026-12-04 会员账号实测建模：处理器读 @SerializedName
            # 方言键——缺 starttime 回 8888「请设置首期消费时间」；
            # 成功响应 {install, bills}，首期账单即时生成进默认账本；
            # 单期计划 count 满额、status=-1、不进 list；回执
            # install.money 恒为 0（免费账号实测的回执口径）。
            self.last_installment_submit_v = form["v"][0]
            entity = json.loads(form["v"][0])
            if entity.get("starttime") is None:
                return json.dumps({"ec": 8888, "em": "请设置首期消费时间"})
            idata = entity.get("data") or {}
            if idata.get("feetype") not in ("ave", "first", "last"):
                return json.dumps({"ec": 8888, "em": "参数错误：费率类型不正确"})
            from decimal import Decimal, ROUND_HALF_UP
            total = Decimal(str(entity["totalmoney"])) \
                + Decimal(str(entity.get("totalfee", 0)))
            count = int(entity["totalcount"])
            per = (total / count).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
            install_id = str(17963625074325552 + len(self.store)
                             + len(self.installments))
            bill_id = str(int(install_id) + 77)
            bill = {"id": bill_id, "userid": "u-test", "bookid": "-1",
                    "cateid": str(idata.get("cateid")), "type": "0",
                    "money": str(per), "time": str(entity["starttime"]),
                    "remark": entity.get("name", ""), "status": "2",
                    "assetid": str(entity["assetid"]), "fromid": "-1",
                    "targetid": "-1", "createtime": str(entity["starttime"]),
                    "updatetime": str(entity["starttime"]), "platform": "0",
                    "images": [],
                    "extra": {"flag": 0, "tags": [], "transfee": 0}}
            self.store[bill_id] = bill
            done = count <= 1
            install = {"id": install_id,
                       "assetid": str(entity["assetid"]),
                       "count": str(count if done else 1),
                       "status": "-1" if done else "1",
                       "packid": "1796362507",
                       "money": str(entity["money"]),
                       "totalmoney": str(entity["totalmoney"]),
                       "totalcount": str(count),
                       "starttime": str(entity["starttime"]),
                       "name": entity.get("name", ""), "type": "1",
                       "data": idata}
            if not done:
                self.installments.append(install)
            # 回执口径（2026-12-04 免费账号实测）：submit 响应里的
            # install.money 恒为 0、不回带提交金额（totalmoney 正常
            # 回带）；list 行是另一通道，保留提交值不混。
            receipt = dict(install, money="0")
            bills = [bill] if self.installment_bills_override is None \
                else self.installment_bills_override
            return json.dumps({"ec": 200, "data": {
                "install": receipt, "bills": bills}})
        if path == "/budget/list":
            key = (form["bookid"][0], form["flts"][0])
            self.budget_reads += 1
            if self.budget_reads == 2 and self.budget_read_mutation is not None:
                self.budget_read_mutation(self, key)
            return json.dumps({"ec": 200, "data": {
                "list": [dict(r) for r in self.budgets.get(key, [])],
                "daystats": None}})
        if path == "/budget/submitv2":
            # 按 2026-12-04 会员账号实测建模：changelist 是 (bookid,
            # flts) 范围的全量替换集；含 money=0 的行回 8888 参数错误。
            key = (form["bookid"][0], form["flts"][0])
            changelist = json.loads(form["changelist"][0])
            self.last_budget_changelist = changelist
            for row in changelist:
                if str(row.get("money")) in ("0", "0.0", "0.00"):
                    return json.dumps({"ec": 8888,
                                       "em": "保存预算失败，参数错误"})
            stored = []
            for row in changelist:
                row = dict(row)
                if not row.get("budgetid"):
                    row["budgetid"] = str(
                        17963626513087600 + len(self.budgets) * 100
                        + len(stored))
                stored.append(row)
            self.budgets[key] = stored
            return json.dumps({"ec": 200, "data": {"list": stored}})
        if path == "/category/submitmultiple":
            self.last_submitmultiple_v = form["v"][0]
            items = json.loads(form["v"][0])
            made = []
            for item in items:
                name = item["name"] if isinstance(item, dict) else item
                if name in self.category_submitmultiple_skip:
                    continue
                cat = {
                    "id": str(177000000 + len(self.categories) + 1),
                    "name": name, "type": form.get("t", ["0"])[0],
                    "bookid": form.get("bookid", ["-1"])[0],
                    "icon": None,
                    "parentid": form.get("parentid", ["-1"])[0],
                    "level": "2" if form.get("parentid", ["-1"])[0] != "-1" else "1",
                    "sort": "500", "userid": "u-test", "editable": "1",
                }
                self.categories.append(cat)
                made.append(cat)
            return json.dumps({"ec": 200, "data": {"list": made}})
        if path == "/category/movesubcate":
            cat = next(c for c in self.categories if c["id"] == form["did"][0])
            cat["parentid"] = form["parentid"][0]
            return json.dumps({"ec": 200, "data": dict(cat)})
        if path == "/category/changelevel":
            # 2026-12-07 受控实测口径：did 为一级分类且带 parentid
            # 时降级；其余情形（did 已是子分类、或不带 parentid）
            # 一律按升为一级处理、parentid 被忽略
            cat = next(c for c in self.categories if c["id"] == form["did"][0])
            pid = form.get("parentid", [None])[0]
            if pid and str(cat.get("parentid")) in ("-1", "None", None):
                cat["parentid"] = pid
                cat["level"] = "2"
            else:
                cat["parentid"] = "-1"
                cat["level"] = "1"
            return json.dumps({"ec": 200, "data": dict(cat)})
        if path == "/category/deletecheckv2":
            return json.dumps({"ec": 200, "data": {"did": form["did"][0], "billcount": "0"}})
        if path == "/category/iconlist":
            return json.dumps({"ec": 200, "data": {"list": [
                {"name": "餐饮", "icons": ["cateic_canyin.png"]}]}})
        if path == "/asset/deletecheck":
            return json.dumps({"ec": 200, "data": {"did": form["did"][0], "billcount": "0"}})
        if path == "/asset/info":
            return json.dumps({"ec": 200, "data": dict(self.assets[form["did"][0]])})
        if path == "/asset/reorder":
            order = json.loads(form["v"][0])
            for idx, aid in enumerate(order):
                self.assets[str(aid)]["sort"] = str(idx * 10)
            return json.dumps({"ec": 200, "data": {}})
        if path == "/asset/typelist":
            return json.dumps({"ec": 200, "data": {"list": [
                {"type": "1", "name": "现金"}]}})
        if path == "/asset/banklist":
            return json.dumps({"ec": 200, "data": {"list": [
                {"name": "示例银行", "code": "EX"}]}})
        if path == "/tag/reordergroup":
            # 真实服务端口径（2026-12-04 全量实测 P5）：/tag/list 末尾恒有
            # 一个默认组（id=''、sort=1000），服务端将其固定置尾、不参与排
            # 序；提交的顺序只改写用户组的 sort（按提交位置 1/2/3…）。
            order = [str(x) for x in json.loads(form["v"][0]) if str(x) != ""]
            self.tag_groups.sort(
                key=lambda g: order.index(g["id"]) if g["id"] in order else 999)
            for idx, g in enumerate(self.tag_groups):
                g["sort"] = str(idx + 1)
            return json.dumps({"ec": 200, "data": {}})
        if path == "/tag/reordertag":
            order = json.loads(form["v"][0])
            for g in self.tag_groups:
                g["tags"].sort(key=lambda t: order.index(t["id"])
                               if t["id"] in order else 999)
            return json.dumps({"ec": 200, "data": {}})
        if path == "/book/list":
            t = form.get("t", ["1"])[0]
            rows = [dict(b) for b in self.books if t == "-1" or b["visible"]]
            for r in rows:
                r.pop("visible")
            return json.dumps({"ec": 200, "data": {"list": rows}})
        if path == "/book/visible":
            for b in self.books:
                if b["bookid"] == form["bookid"][0]:
                    b["visible"] = not b["visible"]
            return json.dumps({"ec": 200, "data": {}})
        if path == "/book/reorder":
            order = [str(x) for x in json.loads(form["v"][0])]
            self.books.sort(key=lambda b: order.index(b["bookid"]))
            return json.dumps({"ec": 200, "data": {}})
        if path == "/book/members":
            return json.dumps({"ec": 200, "data": {"list": [
                {"id": "u-test", "name": "测试用户"}]}})
        if path == "/book/invitecode":
            return json.dumps({"ec": 200, "data": {"v": "INVITE123"}})
        if path == "/book/infobycode":
            return json.dumps({"ec": 200, "data": {"name": "共享账本示例"}})
        if path == "/book/typelist":
            return json.dumps({"ec": 200, "data": {"list": [{"type": "1", "name": "日常"}]}})
        if path == "/usercard/listv2":
            return json.dumps({"ec": 200, "data": {"list": [dict(c) for c in self.cards]}})
        if path == "/usercard/submit":
            obj = json.loads(form["v"][0])
            cid = str(obj.get("id") or "")
            if cid and cid != "0":
                card = next(c for c in self.cards if c["id"] == cid)
                updates = {k: v for k, v in obj.items() if k != "id"}
                for key in self.card_update_ignore:
                    updates.pop(key, None)
                card.update(updates)
                return json.dumps({"ec": 200, "data": dict(card)})
            card = dict(obj)
            card["id"] = str(194000 + len(self.cards) + 1)
            card["cardno"] = " ".join(
                card["cardno"][i:i + 4] for i in range(0, len(card["cardno"]), 4))
            for key in self.card_create_ignore:
                card[key] = "WRONG"
            self.cards.append(card)
            return json.dumps({"ec": 200, "data": dict(card)})
        if path == "/usercard/delete":
            self.cards = [c for c in self.cards if c["id"] != form["did"][0]]
            return json.dumps({"ec": 200, "data": {}})
        if path == "/usercard/reorder":
            order = [str(x) for x in json.loads(form["v"][0])]
            self.cards.sort(key=lambda c: order.index(c["id"]))
            return json.dumps({"ec": 200, "data": {}})
        if path == "/category/reorder3":
            groups = json.loads(form["v"][0])
            self.last_reorder3_v = form["v"][0]
            by_id = {c["id"]: c for c in self.categories}
            for group in groups:
                for idx, cid in enumerate(group):
                    by_id[str(cid)]["sort"] = str(idx)
            ordered = []
            for group in groups:
                ordered += [by_id[str(cid)] for cid in group]
            rest = [c for c in self.categories if c not in ordered]
            self.categories = ordered + rest
            return json.dumps({"ec": 200, "data": {}})
        if path == "/common/uploadtoken":
            return json.dumps({"ec": 200, "data": {"v": "fake-qiniu-token", "expireAt": 9999999999}})
        if path == "/import/submitfile":
            self.last_submitfile_form = form
            if getattr(self, "submitfile_repeat", False):
                # 实测（2026-12-04）：已确认落账的文件按内容判重，回
                # ec=8888 + 文案，而不是客户端协议常量里的 8001
                return json.dumps({"ec": 8888, "em": "此文件已经导入过，请勿重复导入"})
            pack = {"id": "p1", "count": self.import_pack_count,
                    "billlist": list(self.import_pack_billlist),
                    "v": form["v"][0],
                    "pt": form["pt"][0], "bookid": form["bookid"][0],
                    "assetid": form["assetid"][0],
                    "filename": form["filename"][0]}
            if self.submitfile_poll_distractor:
                self.import_packs.append(dict(
                    pack, id="p0", v="importfile/other.csv",
                    filename="other.csv"))
            self.import_packs.append(pack)
            for index in range(self.submitfile_extra_matching_packs):
                self.import_packs.append(
                    dict(pack, id=f"p-extra-{index + 1}"))
            if getattr(self, "submitfile_silent", False):
                # 模拟实测到的异步生成：响应不带包，包稍后出现在列表里
                return json.dumps({"ec": 200, "data": {}})
            if getattr(self, "submitfile_nested", False):
                # 实测真实形状：包嵌在 pack 键下（v0.8.0 复验确证）
                return json.dumps({"ec": 200, "data": {"pack": dict(pack)}})
            return json.dumps({"ec": 200, "data": dict(pack)})
        if path == "/import/confirmresult":
            if form["v"][0] == "1":
                for i in range(self.confirm_import_count):
                    bid = f"179000000000000000{i}"
                    self.store[bid] = dict(
                        PLAIN_BILL, id=bid, money="1.00", remark=f"导入账单{i}",
                        packid=form["did"][0],
                        extra={"flag": 0, "tags": [], "transfee": 0})
            return json.dumps({"ec": 200, "data": {}})
        if path == "/import/deletepack":
            did = form["did"][0]
            if not self.import_delete_keep_pack:
                self.import_packs = [
                    p for p in self.import_packs if p["id"] != did]
            if not self.import_delete_keep_bills:
                self.store = {
                    bid: bill for bid, bill in self.store.items()
                    if str(bill.get("packid")) != did}
            for bid in self.import_delete_extra_ids:
                self.store.pop(str(bid), None)
            if self.import_packs_bad:
                self.import_packs_bad_after_delete = True
            return json.dumps({"ec": 200, "data": {}})
        if path == "/asset/statend":
            asset = self.assets[form["did"][0]]
            extra = dict(asset.get("extra") or {})
            extra["emonth"] = form["v"][0]
            asset["extra"] = extra
            return json.dumps({"ec": 200, "data": {"extra": extra}})
        if path == "/user/update":
            changes = json.loads(form["v"][0])
            if "name" in changes:
                self.user_name = changes["name"]
            return json.dumps({"ec": 200, "data": {}})
        if path == "/import/platforms":
            # 实测真实形状（2026-12-04）：码在 id 字段、name 为全名
            return json.dumps({"ec": 200, "data": {"list": [
                {"id": "77", "name": "模板导入", "icon": "", "guide": ""},
                {"id": "66", "name": "支付宝账单", "icon": "", "guide": ""},
                {"id": "102", "name": "微信账单", "icon": "", "guide": ""},
                {"id": "1", "name": "钱迹", "icon": "", "guide": ""}]}})
        if path == "/import/packs":
            if getattr(self, "import_packs_bad_after_delete", False):
                return json.dumps({"ec": 200, "data": {"list": "bad"}})
            return json.dumps({"ec": 200, "data": {"list": [dict(p) for p in self.import_packs]}})
        if path == "/import/packbills":
            return json.dumps({"ec": 200, "data": {"list": []}})
        if path == "/account/loginrecords2":
            return json.dumps({"ec": 200, "data": {"list": []}})
        if path == "/user/updateconfig":
            changes = json.loads(form["v"][0])
            if "tagon" in changes:
                self.tagon = str(changes["tagon"])
            return json.dumps({"ec": 200, "data": {"tagon": self.tagon}})
        if path == "/client/init":
            return json.dumps({"ec": 200, "data": {
                "userinfo": {"id": "u-test", "name": self.user_name,
                             "viptype": self.viptype,
                             "vipstart": self.vipstart,
                             "vipend": self.vipend},
                "userconfigs": {"mcurrency": "CNY", "tagon": self.tagon},
                "books": []}})
        if path == "/category/submitv2":
            did = form.get("did", [None])[0]
            if did:
                cat = next(c for c in self.categories if c["id"] == did)
                cat["name"] = form["v"][0]
                if form.get("icon"):
                    cat["icon"] = form["icon"][0]
                # 2026-12-07 实测：编辑提交忽略 parentid，不在此应用
                return json.dumps({"ec": 200, "data": dict(cat)})
            parentid = form.get("parentid", ["-1"])[0]
            cat = {
                "id": str(177000000 + len(self.categories) + 1),
                "name": form["v"][0], "type": form.get("t", ["0"])[0],
                "bookid": form.get("bookid", ["-1"])[0],
                "icon": form.get("icon", [None])[0],
                "parentid": parentid,
                "level": "2" if parentid != "-1" else "1",
                "sort": "500", "userid": "u-test", "editable": "1",
            }
            self.categories.append(cat)
            return json.dumps({"ec": 200, "data": dict(cat)})
        if path == "/category/deletev2":
            did = form["did"][0]
            self.categories = [c for c in self.categories if c["id"] != did]
            return json.dumps({"ec": 200, "data": {}})
        if path == "/asset/delete":
            self.assets.pop(form["did"][0], None)
            return json.dumps({"ec": 200, "data": {
                "list": [dict(a) for a in self.assets.values()]}})
        if path == "/tag/list":
            # 真实服务端口径：列表末尾恒有一个默认组（id=''、name=None、
            # sort=1000），固定置尾、不参与排序。
            rows = [dict(g, tags=[dict(t) for t in g["tags"]])
                    for g in self.tag_groups]
            rows.append({"id": "", "name": None, "sort": "1000",
                         "userid": "u-test", "tags": []})
            return json.dumps({"ec": 200, "data": {"list": rows}})
        if path == "/tag/submitgroup":
            # 2026-12-06 实测：服务端把组名截断到 10 个字符存储
            did = form.get("did", [None])[0]
            if did:
                group = next(g for g in self.tag_groups if g["id"] == did)
                group["name"] = form["v"][0][:10]
                return json.dumps({"ec": 200, "data": dict(group)})
            group = {"id": f"g{len(self.tag_groups) + 1}", "name": form["v"][0][:10],
                     "sort": "500", "userid": "u-test", "tags": []}
            self.tag_groups.append(group)
            return json.dumps({"ec": 200, "data": {k: v for k, v in group.items() if k != "tags"}})
        if path == "/tag/submittag":
            spec = json.loads(form["v"][0])
            did = form.get("did", [None])[0]
            if did:
                for g in self.tag_groups:
                    for t in g["tags"]:
                        if t["id"] == did:
                            updates = {"name": spec["name"],
                                       "color": spec["color"]}
                            for key in self.tag_update_ignore:
                                updates.pop(key, None)
                            t.update(updates)
                            return json.dumps({"ec": 200, "data": dict(t)})
                raise AssertionError("tag not found")
            group = next(g for g in self.tag_groups if g["id"] == str(spec["groupid"]))
            tag = {"id": f"t{sum(len(g['tags']) for g in self.tag_groups) + 1}",
                   "name": spec["name"], "color": spec["color"],
                   "groupid": group["id"], "sort": "1000", "userid": "u-test"}
            group["tags"].append(tag)
            return json.dumps({"ec": 200, "data": dict(tag)})
        if path == "/tag/deletetag":
            did = form["did"][0]
            for g in self.tag_groups:
                g["tags"] = [t for t in g["tags"] if t["id"] != did]
            return json.dumps({"ec": 200, "data": {}})
        if path == "/tag/deletegroup":
            did = form["did"][0]
            self.tag_groups = [g for g in self.tag_groups if g["id"] != did]
            return json.dumps({"ec": 200, "data": {}})
        if path == "/tag/archivetag":
            did = form["did"][0]
            if not self.tag_archive_noop:
                for g in self.tag_groups:
                    for t in g["tags"]:
                        if t["id"] == did:
                            t["status"] = "1" if t.get("status") == "2" else "2"
            return json.dumps({"ec": 200, "data": {}})
        if path == "/category/listv2":
            # 2026-12-04 会员账号实测：listv2 恒只回全局（bookid=-1）分类，
            # 账本专属分类落库后也查不到（create_category 因此改以提交
            # 响应行核验）。假服务按真实口径只回全局分类。
            return json.dumps({"ec": 200, "data": {
                "list": [dict(c) for c in self.categories
                         if str(c.get("bookid")) == "-1"]}})
        if path == "/asset/listloan":
            t = form.get("t", ["51"])[0]
            status = form.get("status", ["0"])[0]
            rows = [dict(a) for a in self.assets.values()
                    if str(a.get("type")) == "5"
                    and str(a.get("stype")) == t
                    and str(a.get("status", "0")) == status]
            return json.dumps({"ec": 200, "data": {"list": rows}})
        if path == "/asset/finish":
            asset = self.assets[form["did"][0]]
            asset["status"] = "1"
            extra = dict(asset.get("extra") or {})
            extra["ftime"] = "1796300000"
            asset["extra"] = extra
            return json.dumps({"ec": 200, "data": {}})
        if path == "/syncv2/pull":
            changes = []
            for b in self.store.values():
                row = dict(b)
                row["type"] = int(row["type"])
                row["time"] = int(row["time"])
                changes.append(row)
            return json.dumps({"ec": 200, "data": {
                "hasmore": 0, "bookid": "-1", "pageoffset": 0, "pagesign": "",
                "changes": changes, "deletes": [], "categories": [],
                "lasttimes": {"-1": "1"}}})
        raise AssertionError(f"unexpected path {path}")


# 增量窗口里查不到 → 走全量回拉（这些测试只替换全量回拉的结果）
EMPTY_WINDOW = {"changes": [], "deletes": [], "categories": [], "lasttimes": {"-1": "1"}}


PLAIN_BILL = {
    "id": "1700000000000100001", "userid": "u-test", "bookid": "-1",
    "cateid": "10", "type": "0", "money": "20.00", "time": "1700000000",
    "remark": "原备注", "status": "2", "assetid": "-1", "fromid": "-1",
    "targetid": "-1", "createtime": "1700000000", "updatetime": "1700000000",
    "platform": "0", "images": [],
}


def server_client(bills=()):
    server = FakeServer(bills)
    client = QianjiClient(
        session={"uid": "u-test", "utoken": "t", "devid": "d"}, fetcher=server,
        sleeper=lambda s: None,  # 离线测试不真睡（9002 退避/限速）
    )
    return client, server


class EditDeleteTest(unittest.TestCase):
    def test_delete_bill(self):
        client, server = server_client([PLAIN_BILL])
        out = client.delete_bill(PLAIN_BILL["id"])
        self.assertTrue(out["verified"])
        self.assertEqual(out["money"], "20.00")
        self.assertNotIn(PLAIN_BILL["id"], server.store)

    def test_delete_missing_bill(self):
        client, _ = server_client([])
        with self.assertRaises(QianjiError) as ctx:
            client.delete_bill("123")
        self.assertEqual(ctx.exception.code, "BILL_NOT_FOUND")

    def test_delete_related_bill_refused(self):
        bill = dict(PLAIN_BILL, extra={"rfds": {"1": {}}, "flag": 0, "tags": [], "transfee": 0})
        client, server = server_client([bill])
        with self.assertRaises(QianjiError) as ctx:
            client.delete_bill(bill["id"])
        self.assertEqual(ctx.exception.code, "RELATED_BILL")
        self.assertIn(bill["id"], server.store)

    def test_update_money_and_remark(self):
        client, server = server_client([PLAIN_BILL])
        out = client.update_bill(PLAIN_BILL["id"], money="25.50", remark="新备注")
        self.assertTrue(out["verified"])
        self.assertEqual(server.store[PLAIN_BILL["id"]]["money"], "25.50")
        self.assertEqual(server.store[PLAIN_BILL["id"]]["remark"], "新备注")
        # 未改字段原样保留
        self.assertEqual(server.store[PLAIN_BILL["id"]]["cateid"], "10")

    def test_update_type_requires_category(self):
        client, _ = server_client([PLAIN_BILL])
        with self.assertRaises(QianjiError) as ctx:
            client.update_bill(PLAIN_BILL["id"], bill_type=1)
        self.assertEqual(ctx.exception.code, "PARAM")

    def test_update_post_accept_pull_failure_is_unconfirmed(self):
        client, _server = server_client([PLAIN_BILL])
        with mock.patch.object(client, "sync_pull_since",
                               return_value=EMPTY_WINDOW), \
                mock.patch.object(
                client, "sync_pull_all",
                side_effect=QianjiError("UPSTREAM_UNCERTAIN", "pull timed out")):
            with self.assertRaises(QianjiError) as ctx:
                client.update_bill(PLAIN_BILL["id"], remark="新备注")
        exc = ctx.exception
        self.assertEqual(exc.code, "WRITE_UNCONFIRMED")
        self.assertFalse(exc.details["retryable"])
        self.assertEqual(exc.details["accepted_ids"], [PLAIN_BILL["id"]])

    def test_update_verifies_submitted_time(self):
        client, _server = server_client([PLAIN_BILL])
        returned = dict(PLAIN_BILL, remark="只改备注",
                        time=str(int(PLAIN_BILL["time"]) + 1))
        with mock.patch.object(client, "sync_pull_since",
                               return_value=EMPTY_WINDOW), \
                mock.patch.object(client, "sync_pull_all", return_value={
                "bills": [returned], "categories": [], "deletes": []}):
            with self.assertRaises(QianjiError) as ctx:
                client.update_bill(PLAIN_BILL["id"], remark="只改备注")
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("时间", ctx.exception.message)


class RefundReimburseTest(unittest.TestCase):
    def test_refund_partial_and_limit(self):
        client, server = server_client([PLAIN_BILL])
        out = client.create_refund(PLAIN_BILL["id"], "5.00")
        self.assertTrue(out["verified"])
        self.assertEqual(out["type"], 20)
        with self.assertRaises(QianjiError) as ctx:
            client.create_refund(PLAIN_BILL["id"], "15.01")
        self.assertEqual(ctx.exception.code, "REFUND_AMOUNT")
        out2 = client.create_refund(PLAIN_BILL["id"], "15.00")
        self.assertTrue(out2["verified"])

    def test_refund_income_refused(self):
        bill = dict(PLAIN_BILL, type="1")
        client, _ = server_client([bill])
        with self.assertRaises(QianjiError) as ctx:
            client.create_refund(bill["id"], "1.00")
        self.assertEqual(ctx.exception.code, "REFUND_TYPE")

    def test_reimburse_and_cancel(self):
        bill = dict(PLAIN_BILL, type="5")
        client, server = server_client([bill])
        out = client.reimburse(bill["id"], "20.00")
        self.assertTrue(out["verified"])
        with self.assertRaises(QianjiError) as ctx:
            client.reimburse(bill["id"], "1.00")
        self.assertEqual(ctx.exception.code, "REIMBURSE_RELATION")
        out2 = client.cancel_reimburse(bill["id"])
        self.assertTrue(out2["verified"])

    def test_upgrade_reimbursement(self):
        client, _ = server_client([])
        self.assertEqual(client.upgrade_reimbursement(), {"upgraded": True})

    def test_assets_debts_empty_ok(self):
        client, _ = server_client([])
        self.assertEqual(client.list_assets(), [])
        self.assertEqual(client.list_debts(), [])


class SubmitCreateTest(unittest.TestCase):
    def test_create_asset_verified(self):
        client, server = server_client([])
        out = client.submit_asset(name="现金钱包", money="100")
        self.assertTrue(out["verified"])
        self.assertEqual(out["name"], "现金钱包")
        self.assertEqual(out["money"], "100")
        self.assertEqual(len(server.assets), 1)

    def test_edit_asset_money(self):
        client, _ = server_client([])
        created = client.submit_asset(name="卡", money="10")
        updated = client.submit_asset(asset_id=created["id"], money="250.5")
        self.assertTrue(updated["verified"])
        self.assertEqual(updated["money"], "250.5")
        self.assertEqual(updated["name"], "卡")

    def test_asset_negative_money_refused(self):
        client, _ = server_client([])
        with self.assertRaises(QianjiError):
            client.submit_asset(name="坏资产", money="-5")

    def test_create_category(self):
        client, _ = server_client([])
        out = client.create_category("探针分类", cate_type=0)
        self.assertTrue(out["verified"])
        self.assertEqual(out["type"], "0")
        inc = client.create_category("工资外", cate_type=1)
        self.assertEqual(inc["type"], "1")

    def test_create_book_scoped_category_verifies_from_response(self):
        # 2026-12-04 会员账号实测：账本专属分类落库成功但 listv2 查不到，
        # 核验须以提交响应行（服务端回显的创建行）为准，不能报
        # WRITE_UNCONFIRMED。
        client, _ = server_client([])
        out = client.create_category("周期探针分类B", cate_type=0,
                                     bookid="17963578477635380")
        self.assertTrue(out["verified"])
        self.assertEqual(out["bookid"], "17963578477635380")
        self.assertEqual(out["name"], "周期探针分类B")

    def test_resolve_category_falls_back_to_listv2(self):
        # 同步拉取的分类快照为空时，仍能从全量目录解析到刚建的分类
        client, _ = server_client([])
        created = client.create_category("目录分类", cate_type=0)
        found = client.resolve_category("-1", "目录分类", 0)
        self.assertEqual(str(found["id"]), str(created["id"]))

    def test_resolve_category_prefers_id_over_same_name(self):
        client, server = server_client([])
        server.categories = [
            {"id": "101", "name": "目标分类", "type": "0", "bookid": "-1"},
            {"id": "202", "name": "101", "type": "0", "bookid": "-1"},
        ]
        found = client.resolve_category("-1", "101", 0)
        self.assertEqual(found["id"], "101")

    def test_resolve_category_rejects_ambiguous_name(self):
        client, server = server_client([])
        server.categories = [
            {"id": "301", "name": "重名分类", "type": "0", "bookid": "-1"},
            {"id": "302", "name": "重名分类", "type": "0", "bookid": "-1"},
        ]
        with self.assertRaises(QianjiError) as ctx:
            client.resolve_category("-1", "重名分类", 0)
        self.assertEqual(ctx.exception.code, "CATEGORY_AMBIGUOUS")
        self.assertIn("id=301", ctx.exception.message)
        self.assertIn("id=302", ctx.exception.message)
        self.assertIn("name=重名分类", ctx.exception.message)


class LoanTest(unittest.TestCase):
    def test_create_borrow_and_lend(self):
        from decimal import Decimal
        client, server = server_client([])
        b = client.create_loan(name="向张三借", money="100", direction="borrow",
                               start_date="2026-12-01", end_date="2027-03-01")
        self.assertTrue(b["verified"])
        self.assertEqual(b["direction"], "借入")
        self.assertEqual(Decimal(str(b["money"])), Decimal("-100"))
        l = client.create_loan(name="借给李四", money="50.5", direction="lend",
                               start_date="2026-12-02")
        self.assertTrue(l["verified"])
        self.assertEqual(l["direction"], "借出")
        self.assertEqual(Decimal(str(l["money"])), Decimal("50.5"))
        self.assertEqual(len(client.list_debts()), 2)
        # 提交载荷口径：type=5、stype 51、loanInfo 混淆键与带符号金额
        stored = next(a for a in server.assets.values() if a["id"] == b["id"])
        self.assertEqual(str(stored["type"]), "5")
        self.assertEqual(str(stored["stype"]), "51")
        info = stored["loanInfo"]
        self.assertEqual(info["b"], "2026-12-01")
        self.assertEqual(info["c"], "2027-03-01")
        self.assertEqual(Decimal(str(info["e"])), Decimal("-100"))

    def test_create_loan_validation(self):
        client, _ = server_client([])
        with self.assertRaises(QianjiError):
            client.create_loan(name="x", money="10", direction="sideways")
        with self.assertRaises(QianjiError):
            client.create_loan(name="x", money="0")
        with self.assertRaises(QianjiError):
            client.create_loan(name="x", money="10", start_date="2026/12/01")
        with self.assertRaises(QianjiError):
            client.create_loan(name="", money="10")

    def test_finish_loan_and_delete_finished(self):
        client, _ = server_client([])
        loan = client.create_loan(name="待结清", money="80", direction="borrow",
                                  start_date="2026-12-01")
        out = client.finish_loan(loan["id"])
        self.assertTrue(out["finished"])
        self.assertTrue(out["verified"])
        self.assertEqual(out["loan_status"], "1")
        # 幂等：已结清再调直接返回
        again = client.finish_loan(loan["id"])
        self.assertTrue(again["finished"])
        # 已结清借贷不在普通资产列表里，但仍可按 id 删除并核验
        self.assertNotIn(loan["id"],
                         [a["id"] for a in client.list_assets(include_hidden=True)])
        deleted = client.delete_asset(loan["id"])
        self.assertTrue(deleted["verified"])
        self.assertEqual(client.list_debts(), [])

    def test_finish_missing_loan(self):
        client, _ = server_client([])
        with self.assertRaises(QianjiError) as ctx:
            client.finish_loan("999")
        self.assertEqual(ctx.exception.code, "LOAN_NOT_FOUND")


class CurrencyBatchTest(unittest.TestCase):
    def test_base_currency(self):
        client, _ = server_client([])
        self.assertEqual(client.base_currency(), "CNY")

    def test_currency_conversion(self):
        client, server = server_client([])
        out = client.create_bill(bookid="-1", cateid="10", money="100",
                                 currency="USD")
        self.assertTrue(out["verified"])
        self.assertEqual(out["money"], "667.56")
        self.assertEqual(out["currency"], "USD")
        self.assertEqual(out["source_money"], "100")
        stored = server.store[out["id"]]
        self.assertEqual(str(stored["extra"]["curr"]["sv"]), "100")
        self.assertEqual(str(stored["extra"]["curr"]["bv"]), "667.56")

    def test_currency_base_money_override(self):
        client, _ = server_client([])
        out = client.create_bill(bookid="-1", cateid="10", money="100",
                                 currency="USD", base_money="660")
        self.assertEqual(out["money"], "660")

    def test_batch_create(self):
        client, server = server_client([])
        created = client.create_bills([
            {"bookid": "-1", "cateid": "10", "money": "12.50"},
            {"bookid": "-1", "cateid": "10", "money": "100", "currency": "HKD"},
        ])
        self.assertEqual(len(created), 2)
        self.assertTrue(all(b["verified"] for b in created))
        self.assertEqual(created[1]["money"], "85.19")
        self.assertEqual(len(server.store), 2)

    def _two_assets(self, client):
        a = client.submit_asset(name="甲账户", money="200")
        b = client.submit_asset(name="乙账户", money="50")
        return a, b

    def test_transfer_moves_balances(self):
        client, server = server_client([])
        a, b = self._two_assets(client)
        out = client.create_transfer("-1", a["id"], b["id"], "30")
        self.assertTrue(out["verified"])
        self.assertEqual(out["stored_money"], "30")
        assets = {x["id"]: x for x in client.list_assets()}
        self.assertEqual(assets[a["id"]]["money"], "170")
        self.assertEqual(assets[b["id"]]["money"], "80")

    def test_transfer_with_fee(self):
        client, server = server_client([])
        a, b = self._two_assets(client)
        out = client.create_transfer("-1", a["id"], b["id"], "100", fee="2.5")
        self.assertEqual(out["stored_money"], "97.5")
        self.assertEqual(out["transfee"], "2.5")
        from decimal import Decimal
        assets = {x["id"]: x for x in client.list_assets()}
        self.assertEqual(Decimal(assets[a["id"]]["money"]), Decimal("100"))
        self.assertEqual(Decimal(assets[b["id"]]["money"]), Decimal("147.5"))

    def test_transfer_post_accept_pull_failure_is_unconfirmed(self):
        client, _server = server_client([])
        a, b = self._two_assets(client)
        original_call_once = client._call_once

        def call_once(path, body=None):
            if path == "/syncv2/pull":
                raise QianjiError("UPSTREAM_UNCERTAIN", "pull timed out")
            return original_call_once(path, body)

        with mock.patch.object(client, "_call_once", side_effect=call_once):
            with self.assertRaises(QianjiError) as ctx:
                client.create_transfer("-1", a["id"], b["id"], "30")
        exc = ctx.exception
        self.assertEqual(exc.code, "WRITE_UNCONFIRMED")
        self.assertEqual(exc.details["write_path"], "/bill/syncall")
        self.assertEqual(exc.details["read_path"], "/syncv2/pull")
        self.assertFalse(exc.details["retryable"])

    def test_transfer_fee_and_discount_conflict(self):
        client, _ = server_client([])
        a, b = self._two_assets(client)
        with self.assertRaises(QianjiError):
            client.create_transfer("-1", a["id"], b["id"], "10",
                                   fee="1", discount="1")

    def test_repayment_type(self):
        client, server = server_client([])
        a, b = self._two_assets(client)
        out = client.create_transfer("-1", a["id"], b["id"], "10", credit=True)
        self.assertEqual(out["type"], 3)

    def test_delete_asset(self):
        client, server = server_client([])
        a, _b = self._two_assets(client)
        out = client.delete_asset(a["id"])
        self.assertTrue(out["verified"])
        self.assertNotIn(a["id"], [x["id"] for x in client.list_assets(include_hidden=True)])

    def test_subcategory_and_category_edit_delete(self):
        client, _ = server_client([])
        parent = client.create_category(name="父类目")
        sub = client.create_category(name="子类目", parent_id=parent["id"])
        self.assertEqual(str(sub["parentid"]), str(parent["id"]))
        self.assertEqual(str(sub["level"]), "2")
        renamed = client.update_category(sub["id"], name="子类目改")
        self.assertEqual(renamed["name"], "子类目改")
        gone = client.delete_category(sub["id"])
        self.assertTrue(gone["verified"])

    def test_batch_modify_and_delete(self):
        client, server = server_client([dict(PLAIN_BILL),
                                        dict(PLAIN_BILL, id="1700000000000100002")])
        out = client.batch_modify_bills(
            ["1700000000000100001", "1700000000000100002"],
            category_id="99", remark="批量备注")
        self.assertTrue(out["verified"])
        self.assertEqual(server.store["1700000000000100001"]["cateid"], "99")
        self.assertEqual(server.store["1700000000000100002"]["remark"], "批量备注")
        out = client.batch_delete_bills(["1700000000000100001", "1700000000000100002"])
        self.assertTrue(out["verified"])
        self.assertEqual(len(server.store), 0)

    def test_batch_modify_related_refused(self):
        bill = dict(PLAIN_BILL, extra={"rfds": {"1": {}}, "flag": 0,
                                       "tags": [], "transfee": 0})
        client, _ = server_client([bill])
        with self.assertRaises(QianjiError):
            client.batch_modify_bills([bill["id"]], remark="x")

    def test_batch_modify_refuses_other_users_bill_locally(self):
        bill = dict(PLAIN_BILL, userid="other-user")
        client, server = server_client([bill])
        with self.assertRaises(QianjiError) as ctx:
            client.batch_modify_bills([bill["id"]], remark="越权修改")
        self.assertEqual(ctx.exception.code, "OWNERSHIP")
        self.assertEqual(server.calls, ["/syncv2/pull"])
        self.assertNotIn("/billbatch/modify", server.calls)
        self.assertEqual(server.store[bill["id"]]["remark"], "原备注")

    def test_batch_delete_refuses_other_users_bill_locally(self):
        bill = dict(PLAIN_BILL, userid="other-user")
        client, server = server_client([bill])
        with self.assertRaises(QianjiError) as ctx:
            client.batch_delete_bills([bill["id"]])
        self.assertEqual(ctx.exception.code, "OWNERSHIP")
        self.assertEqual(server.calls, ["/syncv2/pull"])
        self.assertNotIn("/billbatch/deletev2", server.calls)
        self.assertIn(bill["id"], server.store)

    def test_asset_hide_show(self):
        client, _ = server_client([])
        a, _b = self._two_assets(client)
        out = client.set_asset_hidden(a["id"], True)
        self.assertTrue(out["hidden"])
        self.assertNotIn(a["id"], [x["id"] for x in client.list_assets()])
        out = client.set_asset_hidden(a["id"], True)
        self.assertTrue(out["hidden"])
        out = client.set_asset_hidden(a["id"], False)
        self.assertFalse(out["hidden"])
        self.assertIn(a["id"], [x["id"] for x in client.list_assets()])

    def test_empty_plan_lists(self):
        client, _ = server_client([])
        self.assertEqual(client.list_saving_plans(), [])
        self.assertEqual(client.list_repeat_tasks(), [])
        self.assertEqual(client.list_installments(), [])

    def test_tags_full_cycle(self):
        client, _ = server_client([])
        group = client.create_tag_group("场景")
        self.assertTrue(group["verified"])
        tag = client.create_tag("出差", group["id"], color="#FF0000")
        self.assertEqual(tag["name"], "出差")
        renamed = client.update_tag(tag["id"], name="差旅")
        self.assertEqual(renamed["name"], "差旅")
        group2 = client.update_tag_group(group["id"], "场景改")
        self.assertEqual(group2["name"], "场景改")
        archived = client.archive_tag(tag["id"])
        self.assertTrue(archived["verified"])
        tag2 = client.create_tag("临时", group["id"])
        self.assertTrue(client.delete_tag(tag2["id"])["verified"])
        self.assertTrue(client.delete_tag_group(group["id"])["verified"])


class LocalToolsTest(unittest.TestCase):
    BILLS = [
        dict(PLAIN_BILL, id="1700000000000100001", remark="午餐拉面"),
        dict(PLAIN_BILL, id="1700000000000100002", remark="午餐拉面"),
        dict(PLAIN_BILL, id="1700000000000100003", remark="地铁",
             money="5.00", cateid="11"),
    ]

    def test_search_local(self):
        client, _ = server_client(self.BILLS)
        out = client.search_bills("拉面")
        self.assertEqual(out["count"], 2)
        out2 = client.search_bills("不存在的词")
        self.assertEqual(out2["count"], 0)
        with self.assertRaises(QianjiError):
            client.search_bills("  ")

    def test_export_csv(self):
        client, _ = server_client(self.BILLS)
        out = client.export_bills_csv()
        self.assertEqual(out["count"], 3)
        lines = out["csv"].strip().split("\n")
        self.assertEqual(len(lines), 4)
        self.assertIn("午餐拉面", lines[1])

    def test_duplicates(self):
        client, _ = server_client(self.BILLS)
        out = client.find_duplicate_bills()
        self.assertEqual(out["group_count"], 1)
        self.assertEqual(out["groups"][0]["count"], 2)


class CategoryAdvancedTest(unittest.TestCase):
    def test_create_categories_batch(self):
        client, server = server_client([])
        out = client.create_categories(["批量甲", "批量乙"], cate_type=0)
        self.assertTrue(out["verified"])
        self.assertEqual(out["missing"], [])
        made = out["created"]
        self.assertEqual(len(made), 2)
        self.assertTrue(all(m["verified"] for m in made))
        # v 必须是 JSON 对象数组 [{"name": ...}]（真实账号实测确证的契约，
        # 字符串数组会被服务端回 Transaction aborted）
        sent_v = json.loads(server.last_submitmultiple_v)
        self.assertEqual(sent_v, [{"name": "批量甲"}, {"name": "批量乙"}])

    def test_create_categories_rejects_duplicate_request_names(self):
        client, server = server_client([])
        with self.assertRaises(QianjiError) as ctx:
            client.create_categories(["重复", "重复"])
        self.assertEqual(ctx.exception.code, "PARAM")
        self.assertNotIn("/category/submitmultiple", server.calls)

    def test_create_categories_does_not_claim_existing_same_name(self):
        client, server = server_client([])
        server.categories.append({
            "id": "old", "name": "旧分类", "type": "0", "bookid": "-1",
            "parentid": "-1", "level": "1", "sort": "500",
            "userid": "u-test",
        })
        original_call = client.call

        def empty_receipt(path, body=None):
            if path == "/category/submitmultiple":
                return {"list": []}
            return original_call(path, body)

        client.call = empty_receipt
        out = client.create_categories(["旧分类"])
        self.assertFalse(out["verified"])
        self.assertEqual(out["created"], [])
        self.assertEqual(out["missing"][0]["name"], "旧分类")

    def test_create_categories_rejects_duplicate_returned_ids_by_name(self):
        client, _server = server_client([])
        original_call = client.call

        def duplicate_receipt(path, body=None):
            if path == "/category/submitmultiple":
                return {"list": [
                    {"id": "new-1", "name": "同名", "type": "0",
                     "bookid": "-1", "parentid": "-1"},
                    {"id": "new-2", "name": "同名", "type": "0",
                     "bookid": "-1", "parentid": "-1"},
                ]}
            return original_call(path, body)

        client.call = duplicate_receipt
        out = client.create_categories(["同名"])
        self.assertFalse(out["verified"])
        self.assertEqual(out["created"], [])
        self.assertIn("多个同名", out["missing"][0]["reason"])

    def test_move_and_change_level(self):
        client, _ = server_client([])
        p1 = client.create_category(name="父一")
        p2 = client.create_category(name="父二")
        sub = client.create_category(name="子一", parent_id=p1["id"])
        moved = client.move_subcategory(sub["id"], p2["id"])
        self.assertEqual(str(moved["parentid"]), str(p2["id"]))
        up = client.change_category_level(sub["id"])
        self.assertEqual(str(up["parentid"]), "-1")
        down = client.change_category_level(sub["id"], parent_id=p1["id"])
        self.assertEqual(str(down["parentid"]), str(p1["id"]))

    def test_change_level_reparents_sub_via_move(self):
        # 子分类换父必须走 movesubcate：changelevel 对子分类会误升
        # 一级、submitv2 编辑忽略 parentid（2026-12-07 实测口径）
        client, _ = server_client([])
        p1 = client.create_category(name="换父父一")
        p2 = client.create_category(name="换父父二")
        sub = client.create_category(name="换父子", parent_id=p1["id"])
        row = client.change_category_level(sub["id"], parent_id=p2["id"])
        self.assertTrue(row["verified"])
        self.assertEqual(str(row["parentid"]), str(p2["id"]))
        # 已挂在目标父级下时重复调用是无操作成功
        again = client.change_category_level(sub["id"], parent_id=p2["id"])
        self.assertTrue(again["verified"])
        self.assertEqual(str(again["parentid"]), str(p2["id"]))

    def test_delete_check_and_icons(self):
        client, _ = server_client([])
        cat = client.create_category(name="待查分类")
        chk = client.category_delete_check(cat["id"])
        self.assertEqual(str(chk["did"]), str(cat["id"]))
        icons = client.category_icons()
        self.assertIn("list", icons)


class AssetBookAdvancedTest(unittest.TestCase):
    def test_asset_check_info_types_banks(self):
        client, _ = server_client([])
        a = client.submit_asset(name="详情资产", money="10")
        self.assertEqual(str(client.asset_delete_check(a["id"])["did"]), a["id"])
        self.assertEqual(client.asset_info(a["id"])["name"], "详情资产")
        self.assertIn("list", client.asset_types())
        self.assertIn("list", client.bank_list())

    def test_create_asset_verified_when_list_row_lacks_remark_groupid(self):
        # 2026-12-06 实测回归：/asset/list 行恒不含 remark/groupid，
        # 核验只比对行里实际提供的键，否则任何新建资产都误报
        # WRITE_UNCONFIRMED（FakeServer 的 list 行已按实测剥离两键）
        client, _ = server_client([])
        out = client.submit_asset(name="新资产", money="12.34", remark="备注")
        self.assertTrue(out["verified"])
        self.assertEqual(out["name"], "新资产")

    def test_tag_group_long_name_truncated_by_server(self):
        # 2026-12-06 实测回归：服务端把标签组名截断到 10 字存储，
        # 核验按截断口径比对、返回行标注 name_truncated
        client, _ = server_client([])
        out = client.create_tag_group("这是一个超过十个字的标签组名")
        self.assertTrue(out["verified"])
        self.assertTrue(out["name_truncated"])
        self.assertEqual(out["name"], "这是一个超过十个字的")
        renamed = client.update_tag_group(out["id"], "改名后依然超过十个字啦")
        self.assertTrue(renamed["verified"])
        self.assertTrue(renamed["name_truncated"])

    def test_asset_reorder(self):
        client, _ = server_client([])
        a = client.submit_asset(name="甲", money="1")
        b = client.submit_asset(name="乙", money="2")
        out = client.reorder_assets([b["id"], a["id"]])
        self.assertTrue(out["verified"])

    def test_tag_reorder(self):
        client, _ = server_client([])
        g1 = client.create_tag_group("组一")
        g2 = client.create_tag_group("组二")
        out = client.reorder_tag_groups([g2["id"], g1["id"]])
        self.assertTrue(out["verified"])
        t1 = client.create_tag("标一", g1["id"])
        t2 = client.create_tag("标二", g1["id"])
        out = client.reorder_tags([t2["id"], t1["id"]])
        self.assertTrue(out["verified"])

    def test_book_hide_show_reorder_members(self):
        client, _ = server_client([])
        out = client.set_book_hidden("100", True)
        self.assertTrue(out["hidden"])
        out = client.set_book_hidden("100", True)
        self.assertTrue(out["hidden"])
        out = client.set_book_hidden("100", False)
        self.assertFalse(out["hidden"])
        out = client.reorder_books(["100", "-1"])
        self.assertTrue(out["verified"])
        members = client.book_members("-1")
        self.assertEqual(len(members), 1)
        self.assertEqual(client.book_invite_code("-1")["v"], "INVITE123")
        self.assertIn("name", client.book_info_by_code("INVITE123"))


class PlanOpsTest(unittest.TestCase):
    def test_saving_deposit_cancel_delete(self):
        client, server = server_client([])
        server.saving_plans = [{"id": "sp1", "name": "计划一",
                                "transactions": []}]
        out = client.saving_deposit("sp1", "10.00")
        self.assertTrue(out["verified"])
        dep_id = next(iter(server.deposits))
        client.saving_cancel_deposit(dep_id)
        self.assertEqual(server.deposits, {})
        out = client.delete_saving_plan("sp1")
        self.assertTrue(out["deleted"])
        with self.assertRaises(QianjiError):
            client.saving_deposit("sp1", "1.00")

    def test_repeat_toggle_delete_reset(self):
        client, server = server_client([])
        server.repeat_tasks = [{"id": "rt1", "status": "1", "count": "3"}]
        out = client.toggle_repeat_task("rt1")
        self.assertEqual(str(out["after"]["status"]), "0")
        # 重置计数：服务端未注册 resetcount action（2026-12-05 实测），
        # 客户端按已知限制直接抛 UNSUPPORTED、不发请求
        calls_before = list(server.calls)
        with self.assertRaises(QianjiError) as ctx:
            client.reset_repeat_count("rt1")
        self.assertEqual(ctx.exception.code, "UNSUPPORTED")
        self.assertEqual(server.calls, calls_before)
        out = client.delete_repeat_task("rt1")
        self.assertTrue(out["deleted"])

    def test_paged_list_dedupes_when_server_ignores_page(self):
        # 2026-12-05 实测回归：服务端忽略 page、每页回同一批数据时，
        # 列表须按 id 去重且整页无新 id 即停（否则 1 个任务变 50 份、
        # 还白打 50 次请求）
        client, server = server_client([])
        server.repeat_tasks = [{"id": "rt1", "status": "1"},
                               {"id": "rt2", "status": "1"}]
        server.list_ignores_page = True
        out = client.list_repeat_tasks()
        self.assertEqual([t["id"] for t in out], ["rt1", "rt2"])
        self.assertEqual(server.calls.count("/repeat_task/list"), 2)

    def test_list_installments_queries_per_credit_asset(self):
        # 2026-12-05 实测回归：/installment/list 按资产 id 返回计划，
        # did="-1" 恒空；须遍历信用卡资产逐个查并合并
        client, server = server_client([])
        _seed_credit_asset(server, asset_id="3001")
        _seed_credit_asset(server, asset_id="3002")
        _seed_credit_asset(server, asset_id="3003", asset_type="1")
        server.installments = [
            {"id": "in-a", "assetid": "3001"},
            {"id": "in-b", "assetid": "3002"},
            {"id": "in-c", "assetid": "3003"},
        ]
        out = client.list_installments()
        self.assertEqual(sorted(p["id"] for p in out), ["in-a", "in-b"])

    def test_installment_delete_prepay(self):
        client, server = server_client([])
        server.installments = [{"id": "in1", "name": "分期一"}]
        out = client.prepay_installment({"id": "in1", "money": "100"})
        self.assertFalse(out["verified"])
        self.assertIn("尚未确证", out["note"])
        out = client.delete_installment("in1")
        self.assertTrue(out["deleted"])


def _seed_global_category(server, cid="10", bookid="-1"):
    server.categories = [{
        "id": cid, "name": "三餐", "type": "0", "bookid": bookid,
        "parentid": "-1", "level": "1", "icon": None, "sort": "500",
        "userid": "u-test", "editable": "1"}]
    return server


class RepeatCreateTest(unittest.TestCase):
    """周期记账创建（2026-12-04 方言规格落地）：载荷键名、回拉核验、
    本地参数校验、服务端校验文案透传。"""

    def test_create_success_and_dialect_payload(self):
        client, server = server_client([])
        _seed_global_category(server)
        out = client.create_repeat_task(
            "-1", "10", "0.01", "month", [1], "2027-01-01",
            remark="周期探针")
        self.assertTrue(out["verified"])
        self.assertEqual(out["data"]["start"], "2027-01-01")
        self.assertEqual(out["data"]["repeat"],
                         {"type": "month", "value": ["1"]})
        self.assertEqual(len(server.repeat_tasks), 1)
        # 提交载荷必须是 @SerializedName 方言，不是 Java 字段名/猜测键
        task = json.loads(server.last_repeat_submit_v)
        self.assertEqual(task["createtime"], 0)
        self.assertEqual(task["updatetime"], 0)
        self.assertNotIn("createtimeInSec", task)
        data = task["data"]
        self.assertEqual(data["start"], "2027-01-01")
        self.assertNotIn("startDate", data)
        self.assertNotIn("startdate", data)
        self.assertEqual(data["repeat"], {"type": "month", "value": [1]})
        self.assertNotIn("values", data["repeat"])
        self.assertEqual(data["fromid"], -1)
        self.assertEqual(data["targetid"], -1)
        self.assertNotIn("fromAssetId", data)
        self.assertEqual(data["bookid"], -1)
        self.assertEqual(data["cateid"], 10)
        self.assertEqual(data["money"], 0.01)
        self.assertEqual(data["category"]["id"], 10)
        self.assertEqual(data["category"]["bookid"], -1)
        self.assertEqual(data["category"]["sublist"], [])

    def test_create_defaults_missing_in_row_are_equivalent(self):
        # 2026-12-06 实测回归：服务端对取缺省值的 targetid/fee 不回
        # 字段（回拉 None），核验须按 None 与 -1/0 等价处理，否则
        # 任务已建成却误报 WRITE_UNCONFIRMED
        client, server = server_client([])
        _seed_global_category(server)
        server.repeat_submit_ignore = {"targetid", "fee"}
        out = client.create_repeat_task(
            "-1", "10", "0.01", "month", [1], "2027-01-01")
        self.assertTrue(out["verified"])
        self.assertEqual(len(server.repeat_tasks), 1)

    def test_create_param_validation_zero_submit(self):
        client, server = server_client([])
        _seed_global_category(server)
        bad_calls = [
            lambda: client.create_repeat_task(
                "-1", "10", "0", "month", [1], "2027-01-01"),
            lambda: client.create_repeat_task(
                "-1", "10", "1.005", "month", [1], "2027-01-01"),
            lambda: client.create_repeat_task(
                "-1", "10", "1.00", "daily", [1], "2027-01-01"),
            lambda: client.create_repeat_task(
                "-1", "10", "1.00", "month", [], "2027-01-01"),
            lambda: client.create_repeat_task(
                "-1", "10", "1.00", "month", [1.5], "2027-01-01"),
            lambda: client.create_repeat_task(
                "-1", "10", "1.00", "month", [1], "2027/01/01"),
            lambda: client.create_repeat_task(
                "-1", "10", "1.00", "month", [1], "2027-1-1"),
            lambda: client.create_repeat_task(
                "-1", "10", "1.00", "month", [1], "2027-01-01", bill_type=2),
            lambda: client.create_repeat_task(
                "-1", "10", "1.00", "month", [1], "2027-01-01", fee="-1"),
        ]
        for call in bad_calls:
            with self.assertRaises(QianjiError):
                call()
        self.assertNotIn("/repeat_task/submit", server.calls)
        self.assertEqual(server.repeat_tasks, [])

    def test_create_verifies_all_submitted_optional_fields(self):
        client, server = server_client([])
        _seed_global_category(server)
        fields = {"fromid", "targetid", "fee", "end", "time", "tags"}
        server.repeat_submit_ignore = set(fields)
        with self.assertRaises(QianjiError) as ctx:
            client.create_repeat_task(
                "-1", "10", "10.00", "month", [1], "2027-01-01",
                from_asset_id="1001", target_asset_id="1002", fee="1.50",
                end_date="2027-12-31", end_count=12, time="08:30",
                tag_ids=["t1"])
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        for field in fields:
            self.assertIn(field, ctx.exception.message)

    def test_create_unknown_category_zero_submit(self):
        client, server = server_client([])
        _seed_global_category(server)
        with self.assertRaises(QianjiError) as ctx:
            client.create_repeat_task(
                "-1", "99999", "1.00", "month", [1], "2027-01-01")
        self.assertEqual(ctx.exception.code, "CATEGORY")
        self.assertNotIn("/repeat_task/submit", server.calls)

    def test_create_category_scope_mismatch_surfaces_upstream(self):
        # 分类是全局（bookid=-1）却提交到账本 100：服务端按账本范围查
        # 分类未命中，回 8888「此分类不存在」，客户端原样透传不误标。
        client, server = server_client([])
        _seed_global_category(server)
        with self.assertRaises(QianjiError) as ctx:
            client.create_repeat_task(
                "100", "10", "1.00", "month", [1], "2027-01-01")
        self.assertEqual(ctx.exception.code, "QIANJI_8888")
        self.assertIn("此分类不存在", ctx.exception.message)
        self.assertEqual(server.repeat_tasks, [])


class SavingCreateTest(unittest.TestCase):
    """存钱计划创建（2026-12-04 方言规格落地）：rule 方言、回拉核验、
    本地参数校验；9002 真因是旧载荷残缺 rule，FakeServer 按实测建模。"""

    def test_create_custom_success_full_cycle(self):
        client, server = server_client([])
        out = client.create_saving_plan(
            "旅行基金", mode="custom", total="3000", start=1798761600)
        self.assertTrue(out["verified"])
        self.assertEqual(out["name"], "旅行基金")
        form = server.last_saving_submit
        self.assertEqual(form["mode"][0], "custom")
        self.assertNotIn("did", form)
        rule = json.loads(form["rule"][0])
        self.assertEqual(rule, {"mode": "custom", "total": 3000.0,
                                "start": 1798761600})
        dep = client.saving_deposit(out["id"], "10.00")
        self.assertTrue(dep["verified"])
        self.assertIn("trans_id", dep)
        out_del = client.delete_saving_plan(out["id"])
        self.assertTrue(out_del["deleted"])
        # delete 回执带删除计数（实测口径 {"trans": n, "bills": "0"}）
        self.assertEqual(out_del["result"]["result"]["trans"], "1")
        self.assertEqual(out_del["result"]["result"]["bills"], "0")
        self.assertEqual(client.list_saving_plans(), [])

    def test_create_fixed_amount_dialect(self):
        client, server = server_client([])
        out = client.create_saving_plan(
            "月存", mode="fixedAmount", amount="100", frequency="month",
            period=12, start=1798761600)
        self.assertTrue(out["verified"])
        rule = json.loads(server.last_saving_submit["rule"][0])
        self.assertEqual(rule["mode"], "fixedAmount")
        self.assertEqual(rule["start"], 1798761600)
        self.assertNotIn("startInSec", rule)
        self.assertEqual(rule["frequency"], "month")
        self.assertEqual(rule["period"], 12)
        self.assertEqual(rule["amount"], 100.0)

    def test_create_with_raw_rule_escape_hatch(self):
        client, server = server_client([])
        out = client.create_saving_plan(
            "递增计划", mode="daily365",
            rule={"mode": "daily365", "initialAmount": 1, "increment": 1,
                  "start": 1798761600, "period": 365})
        self.assertTrue(out["verified"])
        self.assertEqual(out["name"], "递增计划")

    def test_create_param_validation_zero_submit(self):
        client, server = server_client([])
        bad_calls = [
            lambda: client.create_saving_plan("", mode="custom", total="1"),
            lambda: client.create_saving_plan("x", mode="nope", total="1"),
            lambda: client.create_saving_plan("x", mode="custom"),
            lambda: client.create_saving_plan("x", mode="custom", total="0"),
            lambda: client.create_saving_plan("x", mode="custom",
                                              total="1.005"),
            lambda: client.create_saving_plan("x", mode="custom", total="1",
                                              start="abc"),
            lambda: client.create_saving_plan("x", mode="fixedAmount",
                                              amount="100"),
            lambda: client.create_saving_plan("x", mode="fixedAmount",
                                              amount="100",
                                              frequency="daily", period=3),
            lambda: client.create_saving_plan("x", mode="fixedAmount",
                                              amount="100",
                                              frequency="month", period=0),
            lambda: client.create_saving_plan("x", mode="weekly52"),
            lambda: client.create_saving_plan(
                "x", mode="custom", total="1",
                rule={"mode": "fixedAmount"}),
        ]
        for call in bad_calls:
            with self.assertRaises(QianjiError):
                call()
        self.assertNotIn("/saving/submit", server.calls)
        self.assertEqual(server.saving_plans, [])


def _seed_credit_asset(server, asset_id="1711207576673", asset_type="2"):
    server.assets[asset_id] = {
        "id": asset_id, "name": "民生银行信用卡", "type": asset_type,
        "money": "-0.15", "status": "0"}
    return server


class InstallmentCreateTest(unittest.TestCase):
    """分期创建（2026-12-04 方言规格落地）：starttime/feetype 方言、
    响应 {install, bills} 核验、单期不进 list 的删除口径。"""

    def test_create_single_period_success_and_cleanup(self):
        client, server = server_client([])
        _seed_global_category(server)
        _seed_credit_asset(server)
        out = client.create_installment(
            "1711207576673", "10", "0.01", 1, 1796400000, name="探针分期")
        self.assertTrue(out["verified"])
        # 单期计划创建即完结、不进活跃列表（如实标注）
        self.assertFalse(out["listed"])
        self.assertEqual(client.list_installments(), [])
        self.assertEqual(len(out["bill_ids"]), 1)
        bill = server.store[out["bill_ids"][0]]
        self.assertEqual(bill["assetid"], "1711207576673")
        self.assertEqual(bill["cateid"], "10")
        self.assertEqual(bill["money"], "0.01")
        entity = json.loads(server.last_installment_submit_v)
        self.assertEqual(entity["starttime"], 1796400000)
        self.assertNotIn("startTimeInSec", entity)
        self.assertEqual(entity["totalcount"], 1)
        self.assertEqual(entity["type"], 1)
        self.assertEqual(entity["data"]["feetype"], "ave")
        self.assertNotIn("feeType", entity["data"])
        self.assertEqual(entity["data"]["cateid"], 10)
        # 已完结计划不在 list：delete 不再误判不存在，返回未核验口径
        out_del = client.delete_installment(out["id"])
        self.assertTrue(out_del["deleted"])
        self.assertFalse(out_del["verified"])
        self.assertIn("不在活跃列表", out_del["note"])
        out_bill = client.delete_bill(out["bill_ids"][0])
        self.assertTrue(out_bill["deleted"])

    def test_create_receipt_money_zero_still_verified(self):
        # 回归（2026-12-04 免费账号实测）：submit 回执 install.money
        # 恒为 0，旧核验拿它比对提交金额误报 WRITE_UNCONFIRMED 且
        # 在返回前抛异常、丢失计划 id。FakeServer 已按实测建模
        # 回执 money=0：本例断言创建仍 verified、返回带计划 id、
        # 金额判据落在 totalmoney 与账单每期分摊上。
        client, server = server_client([])
        _seed_global_category(server)
        _seed_credit_asset(server)
        out = client.create_installment(
            "1711207576673", "10", "0.01", 1, 1796400000, name="回执口径回归")
        self.assertTrue(out["verified"])
        self.assertTrue(out["id"])
        self.assertEqual(out["install"]["money"], "0")
        self.assertEqual(out["install"]["totalmoney"], "0.01")
        bill = server.store[out["bill_ids"][0]]
        self.assertEqual(bill["money"], "0.01")

    def test_create_multi_period_listed_then_delete_verified(self):
        client, server = server_client([])
        _seed_global_category(server)
        _seed_credit_asset(server)
        out = client.create_installment(
            "1711207576673", "10", "120.00", 12, 1796400000,
            fee="12", name="一年分期")
        self.assertTrue(out["verified"])
        self.assertTrue(out["listed"])
        # 首期账单金额 = (总额 + 总手续费) / 期数 = 132 / 12 = 11.00
        bill = server.store[out["bill_ids"][0]]
        self.assertEqual(bill["money"], "11.00")
        out_del = client.delete_installment(out["id"])
        self.assertTrue(out_del["deleted"])
        self.assertTrue(out_del["verified"])
        self.assertEqual(client.list_installments(), [])

    def test_hidden_credit_card_installments_are_listed_and_verified(self):
        client, server = server_client([])
        _seed_credit_asset(server)
        server.assets["1711207576673"]["status"] = "2"
        server.installments.append({
            "id": "hidden-plan", "assetid": "1711207576673",
            "status": "1", "money": "10.00", "totalmoney": "20.00",
            "totalcount": "2", "count": "1",
        })
        self.assertEqual(
            [p["id"] for p in client.list_installments()], ["hidden-plan"])
        out = client.delete_installment("hidden-plan")
        self.assertTrue(out["verified"])

    def test_create_param_validation_zero_submit(self):
        client, server = server_client([])
        _seed_global_category(server)
        _seed_credit_asset(server)
        _seed_credit_asset(server, asset_id="2001", asset_type="1")
        bad_calls = [
            lambda: client.create_installment(
                "1711207576673", "10", "0", 1, 1796400000),
            lambda: client.create_installment(
                "1711207576673", "10", "10.00", 0, 1796400000),
            lambda: client.create_installment(
                "1711207576673", "10", "10.00", 3, 1796400000, fee="-1"),
            lambda: client.create_installment(
                "1711207576673", "10", "10.00", 3, 1796400000,
                fee_type="average"),
            lambda: client.create_installment(
                "1711207576673", "10", "10.00", 3, "abc"),
            lambda: client.create_installment(
                "999999", "10", "10.00", 3, 1796400000),
            lambda: client.create_installment(
                "2001", "10", "10.00", 3, 1796400000),
            lambda: client.create_installment(
                "1711207576673", "99999", "10.00", 3, 1796400000),
        ]
        for call in bad_calls:
            with self.assertRaises(QianjiError):
                call()
        self.assertNotIn("/installment/submit", server.calls)
        self.assertEqual(server.installments, [])


class BudgetWriteTest(unittest.TestCase):
    """预算写入（2026-12-04 实测口径）：changelist 全量替换——设置/
    删除都必须先拉全量集合、合并后整集提交，提交集合含未改项。"""

    FLTS = json.dumps({"month": "2027,1"})

    def _seed(self, server):
        server.budgets[("-1", self.FLTS)] = [
            {"budgetid": "b1", "bookid": "-1", "cateid": "-1", "flag": "1",
             "type": "1", "typeinfo": "2027,1", "money": "2740",
             "used": "100", "count": "0", "userid": "u-test",
             "notbudget": "0"},
            {"budgetid": "b2", "bookid": "-1", "cateid": "10", "flag": "2",
             "type": "1", "typeinfo": "2027,1", "money": "1000",
             "used": "50", "count": "0", "userid": "u-test",
             "notbudget": "0", "category": {"id": "10", "name": "三餐"},
             "createtime": "1700000000"},
        ]
        return server

    def test_set_existing_category_merges_full_set(self):
        client, server = server_client([])
        self._seed(server)
        out = client.budget_set(bookid="-1", money="1200", cateid="10",
                                kind="month", year=2027, month=1)
        self.assertTrue(out["verified"])
        self.assertEqual(out["budgetid"], "b2")
        # 提交的 changelist 必须含未改的总预算行（全量替换防误清）
        submitted = {str(r.get("budgetid")): r
                     for r in server.last_budget_changelist}
        self.assertEqual(set(submitted), {"b1", "b2"})
        self.assertEqual(str(submitted["b1"]["money"]), "2740")
        self.assertEqual(float(submitted["b2"]["money"]), 1200.0)
        # toAPIJson 口径：category / createtime 两键被去掉
        self.assertNotIn("category", submitted["b2"])
        self.assertNotIn("createtime", submitted["b2"])
        rows = client.budget_list(bookid="-1", kind="month",
                                  year=2027, month=1)["list"]
        self.assertEqual(len(rows), 2)

    def test_set_new_category_and_total(self):
        client, server = server_client([])
        self._seed(server)
        out = client.budget_set(bookid="-1", money="300", cateid="20",
                                kind="month", year=2027, month=1)
        self.assertTrue(out["verified"])
        self.assertEqual(out["rows"], 3)
        out = client.budget_set(bookid="-1", money="3000",
                                kind="month", year=2027, month=1)
        self.assertTrue(out["verified"])
        self.assertEqual(out["budgetid"], "b1")
        self.assertEqual(out["rows"], 3)

    def test_set_into_empty_scope_creates_total(self):
        client, server = server_client([])
        out = client.budget_set(bookid="-1", money="500",
                                kind="month", year=2027, month=3)
        self.assertTrue(out["verified"])
        self.assertEqual(out["rows"], 1)

    def test_delete_removes_only_target(self):
        client, server = server_client([])
        self._seed(server)
        out = client.budget_delete(bookid="-1", cateid="10",
                                   kind="month", year=2027, month=1)
        self.assertTrue(out["deleted"])
        self.assertEqual(out["remaining"], 1)
        submitted = server.last_budget_changelist
        self.assertEqual([str(r.get("budgetid")) for r in submitted],
                         ["b1"])
        out = client.budget_delete(bookid="-1",
                                   kind="month", year=2027, month=1)
        self.assertTrue(out["deleted"])
        self.assertEqual(out["remaining"], 0)
        # 集合清空时 changelist 为 []
        self.assertEqual(server.last_budget_changelist, [])

    def test_delete_missing_raises(self):
        client, server = server_client([])
        self._seed(server)
        with self.assertRaises(QianjiError) as ctx:
            client.budget_delete(bookid="-1", cateid="999",
                                 kind="month", year=2027, month=1)
        self.assertEqual(ctx.exception.code, "BUDGET_NOT_FOUND")
        self.assertNotIn("/budget/submitv2", server.calls)

    def test_set_param_validation_zero_submit(self):
        client, server = server_client([])
        self._seed(server)
        for call in (
                lambda: client.budget_set(bookid="-1", money="0",
                                          kind="month", year=2027, month=1),
                lambda: client.budget_set(bookid="-1", money="-5",
                                          kind="month", year=2027, month=1),
                lambda: client.budget_set(bookid="-1", money="1.005",
                                          kind="month", year=2027, month=1),
                lambda: client.budget_set(bookid="-1", money="100",
                                          kind="quarter", year=2027),
        ):
            with self.assertRaises(QianjiError):
                call()
        self.assertNotIn("/budget/submitv2", server.calls)

    def test_set_aborts_when_budget_is_added_before_submit(self):
        client, server = server_client([])
        self._seed(server)

        def add_concurrent(_server, key):
            _server.budgets[key].append({
                "budgetid": "b3", "bookid": "-1", "cateid": "20",
                "flag": "2", "type": "1", "typeinfo": "2027,1",
                "money": "200", "used": "0", "count": "0",
                "userid": "u-test", "notbudget": "0",
            })

        server.budget_read_mutation = add_concurrent
        with self.assertRaises(QianjiError) as ctx:
            client.budget_set(bookid="-1", money="1200", cateid="10",
                              kind="month", year=2027, month=1)
        self.assertEqual(ctx.exception.code, "BUDGET_CONCURRENT_MODIFICATION")
        self.assertTrue(ctx.exception.details["retryable"])
        self.assertNotIn("/budget/submitv2", server.calls)

    def test_delete_aborts_when_budget_is_removed_before_submit(self):
        client, server = server_client([])
        self._seed(server)

        def remove_concurrent(_server, key):
            _server.budgets[key] = [
                row for row in _server.budgets[key]
                if row["budgetid"] != "b2"]

        server.budget_read_mutation = remove_concurrent
        with self.assertRaises(QianjiError) as ctx:
            client.budget_delete(bookid="-1", cateid="10",
                                 kind="month", year=2027, month=1)
        self.assertEqual(ctx.exception.code, "BUDGET_CONCURRENT_MODIFICATION")
        self.assertNotIn("/budget/submitv2", server.calls)

    def test_budget_scope_lock_is_shared_across_client_instances(self):
        first, _ = server_client([])
        second, _ = server_client([])
        entered = threading.Event()
        release = threading.Event()
        acquired = threading.Event()

        def hold_first():
            with first._budget_scope_lock("-1", self.FLTS):
                entered.set()
                release.wait(2)

        def acquire_second():
            with second._budget_scope_lock("-1", self.FLTS):
                acquired.set()

        holder = threading.Thread(target=hold_first)
        waiter = threading.Thread(target=acquire_second)
        holder.start()
        self.assertTrue(entered.wait(1))
        waiter.start()
        time.sleep(0.05)
        self.assertFalse(acquired.is_set())
        release.set()
        holder.join(2)
        waiter.join(2)
        self.assertTrue(acquired.is_set())


class ReadonlyResearchTest(unittest.TestCase):
    def test_user_cards_and_import_and_account(self):
        client, server = server_client([])
        self.assertEqual(client.list_user_cards(), [])
        self.assertIn("list", client.import_platforms())
        self.assertEqual(client.import_packs()["list"], [])
        # import_pack_bills 是已知限制：客户端侧直接抛 UNSUPPORTED，且不发请求
        calls_before = len(server.calls)
        with self.assertRaises(QianjiError) as ctx:
            client.import_pack_bills("1")
        self.assertEqual(ctx.exception.code, "UNSUPPORTED")
        self.assertIn("已知限制", str(ctx.exception))
        # 依据口径（2026-12-04 接口行为分析）：官方 App 零调用的死代码、服务端未注册
        self.assertIn("死代码", str(ctx.exception))
        self.assertIn("未注册", str(ctx.exception))
        self.assertNotIn("/import/packbills", server.calls)
        self.assertEqual(len(server.calls), calls_before)
        self.assertEqual(client.login_records()["list"], [])
        profile = client.user_profile()
        self.assertEqual(profile["user"]["name"], "测试用户")
        self.assertIn("list", client.book_types())


class V080Test(unittest.TestCase):
    """v0.8.0：分类排序 / 账单标签 / 信用卡资产 / 卡包写入 / 导入链路 / 小件。"""

    def test_create_bill_with_tags(self):
        client, server = server_client([])
        created = client.create_bill("-1", "10", "5.00", 0, "带标签账单", tags=["t1"])
        self.assertTrue(created["verified"])
        stored = server.store[created["id"]]
        self.assertEqual(stored["extra"]["tags"], ["t1"])

    def test_multi_tag_rejected_before_submit(self):
        # 权限边界（普通用户每笔限 1 个标签）+ 实测确证：2 个以上标签
        # 提交后服务端会丢弃整段 extra（改账还会清掉原有标签），客户端
        # 必须在提交前拒绝、账单保持原样。本用例在普通用户档位下跑。
        bill = dict(PLAIN_BILL, extra={"flag": 0, "tags": ["t5"], "transfee": 0})
        client, server = server_client([bill])
        server.viptype, server.vipend = "-1", "-1"
        with self.assertRaises(QianjiError) as ctx:
            client.create_bill("-1", "10", "5.00", 0, "多标签", tags=["t1", "t2"])
        self.assertEqual(ctx.exception.code, "UNSUPPORTED")
        with self.assertRaises(QianjiError) as ctx:
            client.update_bill(bill["id"], tags=["t1", "t2"])
        self.assertEqual(ctx.exception.code, "UNSUPPORTED")
        with self.assertRaises(QianjiError) as ctx:
            client.batch_modify_bills([bill["id"]], tags=["t1", "t2"])
        self.assertEqual(ctx.exception.code, "UNSUPPORTED")
        self.assertEqual(server.store[bill["id"]]["extra"]["tags"], ["t5"])
        self.assertEqual(len(server.store), 1)

    def test_update_bill_tags_iron_rule(self):
        bill = dict(PLAIN_BILL, extra={"flag": 0, "tags": [], "transfee": 0})
        client, server = server_client([bill])
        out = client.update_bill(bill["id"], tags=["t9"], flag=3)
        self.assertTrue(out["verified"])
        stored = server.store[bill["id"]]
        # 铁律：顶层 tags 与 extra.tags 必须同时出现
        self.assertEqual(stored["tags"], ["t9"])
        self.assertEqual(stored["extra"]["tags"], ["t9"])
        self.assertEqual(str(stored["extra"]["flag"]), "3")

    def test_update_bill_preserves_tags_when_not_given(self):
        bill = dict(PLAIN_BILL, extra={"flag": 0, "tags": ["t5"], "transfee": 0})
        client, server = server_client([bill])
        client.update_bill(bill["id"], money="21.00")
        self.assertEqual(server.store[bill["id"]]["extra"]["tags"], ["t5"])
        self.assertEqual(server.store[bill["id"]]["tags"], ["t5"])

    def test_update_inherited_multi_tags_rejected_for_free_user(self):
        bill = dict(PLAIN_BILL, extra={
            "flag": 3, "tags": ["t1", "t2"], "transfee": 0})
        client, server = server_client([bill])
        server.viptype, server.vipend = "-1", "-1"
        with self.assertRaises(QianjiError) as ctx:
            client.update_bill(bill["id"], remark="只改备注")
        self.assertEqual(ctx.exception.code, "UNSUPPORTED")
        self.assertNotIn("/bill/syncall", server.calls)
        self.assertEqual(server.store[bill["id"]]["extra"]["tags"], ["t1", "t2"])

    def test_update_verifies_inherited_tags(self):
        bill = dict(PLAIN_BILL, extra={
            "flag": 0, "tags": ["t5"], "transfee": 0})
        client, _server = server_client([bill])
        returned = dict(bill, money="21.00", extra={})
        with mock.patch.object(client, "sync_pull_since",
                               return_value=EMPTY_WINDOW), \
                mock.patch.object(client, "sync_pull_all", return_value={
                "bills": [returned], "categories": [], "deletes": []}):
            with self.assertRaises(QianjiError) as ctx:
                client.update_bill(bill["id"], money="21.00")
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("标签", ctx.exception.message)

    def test_update_verifies_inherited_flag(self):
        bill = dict(PLAIN_BILL, extra={
            "flag": 3, "tags": [], "transfee": 0})
        client, _server = server_client([bill])
        returned = dict(bill, remark="只改备注", extra={"tags": []})
        with mock.patch.object(client, "sync_pull_since",
                               return_value=EMPTY_WINDOW), \
                mock.patch.object(client, "sync_pull_all", return_value={
                "bills": [returned], "categories": [], "deletes": []}):
            with self.assertRaises(QianjiError) as ctx:
                client.update_bill(bill["id"], remark="只改备注")
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("flag", ctx.exception.message)

    def test_batch_modify_tags_and_flag(self):
        b1 = dict(PLAIN_BILL, id="1700000000000100001")
        b2 = dict(PLAIN_BILL, id="1700000000000100002")
        client, server = server_client([b1, b2])
        out = client.batch_modify_bills(
            [b1["id"], b2["id"]], tags=["t1"], flag=1)
        self.assertTrue(out["verified"])
        for bid in (b1["id"], b2["id"]):
            self.assertEqual(server.store[bid]["extra"]["tags"], ["t1"])
            self.assertEqual(str(server.store[bid]["extra"]["flag"]), "1")
        out = client.batch_modify_bills([b1["id"]], tags=[])
        self.assertEqual(server.store[b1["id"]]["extra"]["tags"], [])

    def test_reorder_categories_nested_groups(self):
        client, server = server_client([])
        server.categories = [
            {"id": "101", "name": "甲", "type": 0, "bookid": "-1", "parentid": "-1",
             "level": 1, "sort": "0"},
            {"id": "102", "name": "乙", "type": 0, "bookid": "-1", "parentid": "-1",
             "level": 1, "sort": "1"},
            {"id": "103", "name": "丙", "type": 0, "bookid": "-1", "parentid": "-1",
             "level": 1, "sort": "2"},
            {"id": "201", "name": "子一", "type": 0, "bookid": "-1", "parentid": "101",
             "level": 2, "sort": "0"},
            {"id": "202", "name": "子二", "type": 0, "bookid": "-1", "parentid": "101",
             "level": 2, "sort": "1"},
        ]
        out = client.reorder_categories([["103", "101", "102"], ["202", "201"]])
        self.assertTrue(out["verified"])
        self.assertEqual(json.loads(server.last_reorder3_v), [[103, 101, 102], [202, 201]])

    def test_create_credit_asset(self):
        client, server = server_client([])
        out = client.create_credit_asset("测试信用卡", "0.00", statedate=1,
                                         paydate="10", statein=0, limit=10000)
        self.assertTrue(out["verified"])
        stored = server.assets[out["id"]]
        self.assertEqual(str(stored["type"]), "2")
        self.assertEqual(str(stored["stype"]), "21")
        self.assertEqual(float(stored["credit"]["limit"]), 10000.0)
        self.assertEqual(str(stored["credit"]["statedate"]), "1")

    def test_create_credit_asset_limit_numeric_format(self):
        # 实测：服务端把 limit 10000.0 回成整数 10000，核验须按数值比，
        # 不能按字符串判不一致（v0.8.0 修复的核验误报）。
        client, server = server_client([])
        orig_info = client.asset_info
        def patched(asset_id):
            info = dict(orig_info(asset_id))
            credit = dict(info.get("credit") or {})
            credit["limit"] = 10000  # 整数格式回拉
            info["credit"] = credit
            return info
        client.asset_info = patched
        out = client.create_credit_asset("测试信用卡", "0.00", statedate=1,
                                         paydate="10", statein=0, limit=10000)
        self.assertTrue(out["verified"])

    def test_create_credit_asset_statein_is_switch_not_days(self):
        # 2026-12-04 实际请求字段实证纠正：statein 是「出账日账单
        # 归属」开关（字段 e stateDateInLastCycle），只能 0/1；旧版误标
        # 「免息期天数」，传天数（如 19）必须在提交前被拦下、零写入。
        client, server = server_client([])
        with self.assertRaises(QianjiError) as ctx:
            client.create_credit_asset("测试信用卡", "0.00", statedate=17,
                                       paydate="5d", statein=19, limit=10000)
        self.assertEqual(ctx.exception.code, "PARAM")
        self.assertIn("不是免息期天数", str(ctx.exception))
        self.assertEqual(len(server.assets), 0)

    def test_create_credit_asset_statein_one_and_next_month_paydate(self):
        # statein=1（出账日算上一期）须原样落库；paydate="5d"（次月 5 号）
        # 提交后服务端回读为 "5"（2026-12-04 实测，FakeServer 已按此
        # 建模），客户端核验须按去 d 后缀的日号比对、不误报不一致。
        client, server = server_client([])
        out = client.create_credit_asset("测试信用卡", "0.00", statedate=17,
                                         paydate="5d", statein=1, limit=206000)
        self.assertTrue(out["verified"])
        stored = server.assets[out["id"]]
        self.assertEqual(str(stored["credit"]["statein"]), "1")
        self.assertEqual(str(stored["credit"]["paydate"]), "5")
        self.assertEqual(str(stored["credit"]["statedate"]), "17")

    def test_create_credit_asset_negative_money(self):
        # 2026-12-04 测试账号实测：信用卡资产 money=-123.45 原样落库、
        # 回拉一致——欠款用负数记。普通资产 money 仍须 >= 0。
        client, server = server_client([])
        out = client.create_credit_asset("测试信用卡", "-5000", statedate=17,
                                         paydate="5d", statein=0, limit=206000)
        self.assertTrue(out["verified"])
        stored = server.assets[out["id"]]
        self.assertEqual(str(stored["type"]), "2")
        self.assertEqual(float(stored["money"]), -5000.0)
        self.assertEqual(str(stored["credit"]["paydate"]), "5")
        with self.assertRaises(QianjiError) as ctx:
            client.submit_asset(name="普通资产", money="-1", asset_type=1)
        self.assertEqual(ctx.exception.code, "MONEY")
        self.assertEqual(len(server.assets), 1)

    def test_create_credit_asset_bad_paydate_rejected(self):
        client, server = server_client([])
        for bad in ("5x", "0", "32", "d5", ""):
            with self.assertRaises(QianjiError) as ctx:
                client.create_credit_asset("测试信用卡", "0.00", statedate=17,
                                           paydate=bad, statein=0, limit=10000)
            self.assertEqual(ctx.exception.code, "PARAM", bad)
        self.assertEqual(len(server.assets), 0)

    def test_usercard_full_cycle(self):
        client, server = server_client([])
        c1 = client.create_user_card("6222020200112233", card_type=0, bank="测试银行")
        self.assertTrue(c1["verified"])
        self.assertEqual(c1["cardno"], "**** **** **** 2233")
        c2 = client.create_user_card("6222020200112244", card_type=1, bank="测试银行")
        out = client.reorder_user_cards([c2["id"], c1["id"]])
        self.assertTrue(out["verified"])
        self.assertEqual([c["id"] for c in server.cards], [c2["id"], c1["id"]])
        edited = client.update_user_card(c1["id"], remark="改备注")
        self.assertTrue(edited["verified"])
        self.assertEqual(edited["cardno"], "**** **** **** 2233")
        self.assertEqual(edited["remark"], "改备注")
        # 修改只传备注时，内部回填必须使用完整卡号而不是掩码。
        self.assertEqual(server.cards[1]["cardno"], "6222 0202 0011 2233")
        out = client.delete_user_card(c1["id"])
        self.assertTrue(out["deleted"])
        self.assertEqual([c["id"] for c in client.list_user_cards()], [c2["id"]])

    def test_usercard_create_verifies_bank_owner_remark_and_images(self):
        client, server = server_client([])
        server.card_create_ignore = {"bank", "owner", "remark", "images"}
        with self.assertRaises(QianjiError) as ctx:
            client.create_user_card(
                "6222020200112277", bank="测试银行", owner="张三",
                remark="新卡", images=["card.png"])
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertFalse(ctx.exception.details["retryable"])
        self.assertIn("bank", ctx.exception.message)

    def test_usercard_update_verifies_bank_owner_remark_and_images(self):
        client, server = server_client([])
        card = client.create_user_card("6222020200112288", bank="原银行")
        cases = {
            "bank": {"bank": "新银行"},
            "owner": {"owner": "新持有人"},
            "remark": {"remark": "新备注"},
            "images": {"images": ["card.png"]},
        }
        for field, kwargs in cases.items():
            with self.subTest(field=field):
                server.card_update_ignore = {field}
                with self.assertRaises(QianjiError) as ctx:
                    client.update_user_card(card["id"], **kwargs)
                self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
                self.assertIn(field, ctx.exception.message)

    def test_usercard_masking_handles_dict_envelope(self):
        client, _server = server_client([])
        client._list_user_cards_raw = lambda: {
            "list": [{"id": "c1", "cardno": "6222 0202 0011 2299"}],
            "count": "1",
        }
        out = client.list_user_cards()
        self.assertEqual(out["count"], "1")
        self.assertEqual(out["list"][0]["cardno"], "**** **** **** 2299")

    def test_usercard_masking_is_opt_out(self):
        client, server = server_client([])
        created = client.create_user_card(
            "6222020200112255", include_sensitive=True)
        self.assertEqual(created["cardno"], "6222 0202 0011 2255")
        self.assertEqual(
            client.list_user_cards()[0]["cardno"], "**** **** **** 2255")
        self.assertEqual(
            client.list_user_cards(include_sensitive=True)[0]["cardno"],
            "6222 0202 0011 2255")
        edited = client.update_user_card(
            created["id"], remark="保留完整卡号", include_sensitive=True)
        self.assertEqual(edited["cardno"], "6222 0202 0011 2255")
        self.assertEqual(server.cards[0]["cardno"], "6222 0202 0011 2255")

    def test_asset_statend_hidden_only(self):
        client, server = server_client([])
        server.assets["a1"] = {"id": "a1", "name": "隐藏资产", "money": "0",
                               "status": "2", "type": 1, "stype": 0,
                               "extra": {}}
        out = client.set_asset_statend("a1", "202612")
        self.assertTrue(out["verified"])
        self.assertEqual(server.assets["a1"]["extra"]["emonth"], "202612")
        with self.assertRaises(QianjiError) as ctx:
            client.set_asset_statend("a1", "2026-12")
        self.assertEqual(ctx.exception.code, "PARAM")

    def test_update_user_profile_roundtrip(self):
        client, server = server_client([])
        out = client.update_user_profile(name="新名字")
        self.assertTrue(out["verified"])
        self.assertEqual(server.user_name, "新名字")
        client.update_user_profile(name="测试用户")
        self.assertEqual(server.user_name, "测试用户")

    def test_import_template_file_chain(self):
        client, server = server_client([])
        client._qiniu_upload = lambda token, key, data, filename="import.csv": {"key": key}
        csv_text = ("日期,类型,金额,分类,子分类,账户,备注\n"
                    "2026-12-03 10:00:00,支出,1.00,三餐,,现金,导入探针一\n")
        out = client.import_template_file(csv_text, bookid="-1", assetid="-1")
        self.assertTrue(out["verified"])
        self.assertEqual(out["pack_id"], "p1")
        self.assertEqual(len(out["bill_ids"]), 2)
        deleted = client.import_delete_pack("p1")
        self.assertTrue(deleted["deleted"])

    def test_import_submit_nested_pack(self):
        # 实测真实响应：包嵌在 data.pack 下、顶层无 id（v0.8.0 复验确证），
        # 客户端须解包而不是误报「未返回导入包」。
        client, server = server_client([])
        server.submitfile_nested = True
        client._qiniu_upload = lambda token, key, data, filename="import.csv": {"key": key}
        csv_text = ("日期,类型,金额,分类,子分类,账户,备注\n"
                    "2026-12-03 10:00:00,支出,1.00,三餐,,现金,导入探针一\n")
        out = client.import_template_file(csv_text, bookid="-1", assetid="-1")
        self.assertTrue(out["verified"])
        self.assertEqual(out["pack_id"], "p1")
        self.assertEqual(len(out["bill_ids"]), 2)
        deleted = client.import_delete_pack("p1")
        self.assertTrue(deleted["deleted"])

    def test_import_submit_silent_then_poll(self):
        # 实测：submitfile 响应可能不带包（异步生成），客户端须轮询
        # /import/packs 等新包出现后再确认（v0.8.0 修复）。
        client, server = server_client([])
        server.submitfile_silent = True
        client._qiniu_upload = lambda token, key, data, filename="import.csv": {"key": key}
        csv_text = ("日期,类型,金额,分类,子分类,账户,备注\n"
                    "2026-12-03 10:00:00,支出,1.00,三餐,,现金,导入探针一\n")
        out = client.import_template_file(csv_text, bookid="-1", assetid="-1")
        self.assertTrue(out["verified"])
        self.assertEqual(out["pack_id"], "p1")
        self.assertEqual(len(out["bill_ids"]), 2)
        deleted = client.import_delete_pack("p1")
        self.assertTrue(deleted["deleted"])


class QiniuUploadSecurityTest(unittest.TestCase):
    def test_upload_is_https_multipart_and_ignores_filename_injection(self):
        captured = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size=-1):
                return json.dumps({"key": "importfile/k1"}).encode("utf-8")

            def geturl(self):
                return "https://up-z2.qiniu.com"

        def fake_open(request, timeout=None, context=None):
            captured["url"] = request.full_url
            captured["body"] = request.data
            captured["timeout"] = timeout
            return Response()

        client = QianjiClient(session={
            "uid": "", "utoken": "", "devid": "mac-0123456789abcdef"})
        with mock.patch("qianji_cli.client._open_no_redirect", fake_open):
            out = client._qiniu_upload(
                "upload-token", "importfile/k1", b"date,type,money\n",
                filename="x;headers=@/etc/hosts")
        self.assertEqual(out["key"], "importfile/k1")
        self.assertEqual(captured["url"], "https://up-z2.qiniu.com")
        self.assertEqual(captured["timeout"], 120)
        body = captured["body"]
        self.assertIn(b'filename="import.csv"', body)
        self.assertNotIn(b"/etc/hosts", body)
        self.assertNotIn(b"x;headers", body)
        self.assertIn(b"upload-token", body)
        self.assertIn(b"date,type,money", body)

    def test_upload_rejects_oversized_response(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size=-1):
                return b"x" * (UPLOAD_MAX_RESPONSE_BYTES + 1)

            def geturl(self):
                return "https://up-z2.qiniu.com"

        def fake_open(request, timeout=None, context=None):
            return Response()

        client = QianjiClient(session={
            "uid": "", "utoken": "", "devid": "mac-0123456789abcdef"})
        with mock.patch("qianji_cli.client._open_no_redirect", fake_open):
            with self.assertRaises(QianjiError) as ctx:
                client._qiniu_upload(
                    "upload-token", "importfile/k1", b"date,type,money\n")
        self.assertEqual(ctx.exception.code, "IMPORT_UPLOAD")
        self.assertIn("过长", ctx.exception.message)

    def test_upload_rejects_unexpected_final_url(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def geturl(self):
                return "https://evil.example/upload"

            def read(self, size=-1):
                return b"{}"

        client = QianjiClient(session={
            "uid": "", "utoken": "", "devid": "mac-0123456789abcdef"})
        with mock.patch("qianji_cli.client._open_no_redirect",
                        lambda request, timeout=None, context=None: Response()):
            with self.assertRaises(QianjiError) as ctx:
                client._qiniu_upload(
                    "upload-token", "importfile/k1", b"date,type,money\n")
        self.assertEqual(ctx.exception.code, "IMPORT_UPLOAD")
        self.assertIn("最终地址", ctx.exception.message)

    def test_upload_rejects_token_or_key_with_crlf_or_boundary(self):
        client = QianjiClient(session={
            "uid": "", "utoken": "", "devid": "mac-0123456789abcdef"})
        for token, key in (("bad\r\ntoken", "importfile/k1"),
                           ("upload-token", "bad\r\nkey")):
            with self.assertRaises(QianjiError) as ctx:
                client._qiniu_upload(
                    token, key, b"date,type,money\n")
            self.assertEqual(ctx.exception.code, "PARAM")


class ImportUpgradeTest(unittest.TestCase):
    """v0.9.0：导入补全——平台名解析 / 13 列识别 / 重复文件翻译 / 删包警告 / 模板获取。"""

    OFFICIAL13 = ("时间,分类,二级分类,类型,金额,账户1,账户2,备注,账单标记,手续费,优惠券,标签,账单图片\n"
                  "2026/12/3 10:00,三餐,午餐,支出,1.01,现金,,导入升级探针,不计收支,,,,\n")
    LEGACY7 = ("日期,类型,金额,分类,子分类,账户,备注\n"
               "2026-12-03 10:00:00,支出,1.00,三餐,,现金,导入探针\n")

    def _client(self):
        client, server = server_client([])
        client._qiniu_upload = lambda token, key, data, filename="import.csv": {"key": key}
        return client, server

    def test_resolve_platform_code_passthrough(self):
        client, _ = self._client()
        self.assertEqual(client.resolve_import_platform(77), 77)
        self.assertEqual(client.resolve_import_platform("102"), 102)

    def test_resolve_platform_by_name(self):
        client, _ = self._client()
        self.assertEqual(client.resolve_import_platform("模板导入"), 77)
        self.assertEqual(client.resolve_import_platform("支付宝账单"), 66)
        # 简称：去掉「账单」后缀唯一命中
        self.assertEqual(client.resolve_import_platform("支付宝"), 66)
        self.assertEqual(client.resolve_import_platform("微信"), 102)

    def test_resolve_platform_unknown(self):
        client, _ = self._client()
        with self.assertRaises(QianjiError) as ctx:
            client.resolve_import_platform("不存在的平台")
        self.assertEqual(ctx.exception.code, "PARAM")
        self.assertIn("模板导入", str(ctx.exception))  # 附全表供挑选
        with self.assertRaises(QianjiError):
            client.resolve_import_platform("")

    def test_import_file_with_platform_name(self):
        client, server = self._client()
        out = client.import_template_file(self.LEGACY7, pt="模板导入")
        self.assertTrue(out["verified"])
        self.assertEqual(server.last_submitfile_form["pt"], ["77"])
        self.assertEqual(out["pt"], 77)
        self.assertEqual(out["platform"], "模板导入")
        self.assertEqual(out["format"], "legacy7")

    def test_import_file_official13_format_detected(self):
        client, _ = self._client()
        out = client.import_template_file(self.OFFICIAL13)
        self.assertEqual(out["format"], "official13")
        self.assertEqual(out["pt"], 77)

    def test_import_file_rejects_unknown_before_token_or_upload(self):
        client, server = self._client()
        before = list(server.calls)
        with self.assertRaises(QianjiError) as ctx:
            client.import_template_file("foo,bar\n1,2\n")
        self.assertEqual(ctx.exception.code, "IMPORT_FORMAT")
        self.assertEqual(server.calls, before)
        self.assertNotIn("/common/uploadtoken", server.calls)

    def test_import_file_rejects_oversize_before_token(self):
        client, server = self._client()
        text = "日期,类型,金额,分类,子分类,账户,备注\n" + "x" * (IMPORT_MAX_BYTES + 1)
        before = list(server.calls)
        with self.assertRaises(QianjiError) as ctx:
            client.import_template_file(text)
        self.assertEqual(ctx.exception.code, "IMPORT_TOO_LARGE")
        self.assertEqual(server.calls, before)

    def test_import_file_rejects_too_many_lines_before_token(self):
        client, server = self._client()
        text = "日期,类型,金额,分类,子分类,账户,备注\n" + "x\n" * IMPORT_MAX_LINES
        before = list(server.calls)
        with self.assertRaises(QianjiError) as ctx:
            client.import_template_file(text)
        self.assertEqual(ctx.exception.code, "IMPORT_TOO_MANY_LINES")
        self.assertEqual(server.calls, before)

    def test_import_repeat_file_translation(self):
        client, server = self._client()
        server.submitfile_repeat = True
        with self.assertRaises(QianjiError) as ctx:
            client.import_submit_file("importfile/k.csv", 77, "-1", "-1", "x.csv")
        self.assertEqual(ctx.exception.code, "IMPORT_REPEAT_FILE")
        self.assertIn("重复导入", str(ctx.exception))
        self.assertIn("连带删除", str(ctx.exception))  # 指引里带删包警告

    def test_import_filename_is_basename_and_strict_allowlist(self):
        import qianji_cli.client as client_mod
        self.assertEqual(
            client_mod._validate_import_filename("../alipay-export_2026.csv"),
            "alipay-export_2026.csv")
        self.assertEqual(
            client_mod._validate_import_filename("x;headers=@/etc/hosts"),
            "hosts")
        for bad in ("账单.csv", "a b.csv", "..", "."):
            with self.assertRaises(QianjiError):
                client_mod._validate_import_filename(bad)

    def test_import_submit_file_validates_filename_internally(self):
        client, server = self._client()
        client.import_submit_file(
            "importfile/k.csv", 77, "-1", "-1", "x;headers=@/etc/hosts")
        self.assertEqual(server.last_submitfile_form["filename"], ["hosts"])

    def test_delete_pack_carries_warning(self):
        client, _ = self._client()
        client.import_template_file(self.LEGACY7)
        out = client.import_delete_pack("p1")
        self.assertTrue(out["deleted"])
        self.assertIn("连带删除", out["warning"])
        self.assertIn("不可恢复", out["warning"])

    def test_download_template_live_and_builtin(self):
        import qianji_cli.client as client_mod
        client, _ = self._client()
        orig = client_mod._download_text
        try:
            client_mod._download_text = lambda url, timeout=30: client_mod.OFFICIAL_IMPORT_TEMPLATE_CSV
            out = client.download_import_template()
            self.assertEqual(out["source"], "live")
            self.assertEqual(out["csv_text"], client_mod.OFFICIAL_IMPORT_TEMPLATE_CSV)
            self.assertEqual(out["columns"][0], "时间")
            self.assertEqual(out["columns"][-1], "账单图片")

            def boom(url, timeout=30):
                raise OSError("CDN 不可达")
            client_mod._download_text = boom
            out = client.download_import_template()
            self.assertEqual(out["source"], "builtin")
            self.assertEqual(
                client_mod.detect_import_csv_format(out["csv_text"]), "official13")
        finally:
            client_mod._download_text = orig

    def test_template_download_curl_is_https_redirect_and_size_bounded(self):
        import subprocess
        import qianji_cli.client as client_mod

        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = argv
            out_path = argv[argv.index("-o") + 1]
            with open(out_path, "wb") as fh:
                fh.write(client_mod.OFFICIAL_IMPORT_TEMPLATE_CSV.encode("utf-8"))

            class Proc:
                returncode = 0
                stdout = b""
                stderr = b""
            return Proc()

        with mock.patch.object(subprocess, "run", fake_run):
            text = client_mod._download_text(client_mod.IMPORT_TEMPLATE_URL)
        self.assertTrue(text.startswith("时间,分类"))
        self.assertIn("--max-redirs", seen["argv"])
        self.assertIn("0", seen["argv"])
        self.assertIn("--proto", seen["argv"])
        self.assertIn("=https", seen["argv"])
        self.assertIn("--max-filesize", seen["argv"])

    def test_template_download_rejects_oversized_temp_file(self):
        import subprocess
        import qianji_cli.client as client_mod

        def fake_run(argv, **kwargs):
            out_path = argv[argv.index("-o") + 1]
            with open(out_path, "wb") as fh:
                fh.write(b"x" * 11)

            class Proc:
                returncode = 0
                stdout = b""
                stderr = b""
            return Proc()

        with mock.patch.object(client_mod, "IMPORT_MAX_BYTES", 10), \
                mock.patch.object(subprocess, "run", fake_run):
            with self.assertRaises(QianjiError) as ctx:
                client_mod._download_text(client_mod.IMPORT_TEMPLATE_URL)
        self.assertEqual(ctx.exception.code, "IMPORT_TOO_LARGE")


class TagOnTest(unittest.TestCase):
    """标签开关（tagon）自动开启：写标签/挂标签前先开开关，只读不触发。"""

    def test_tag_write_enables_switch_first(self):
        client, server = server_client([])
        self.assertEqual(server.tagon, "0")
        client.create_tag_group("开关组")
        self.assertEqual(server.tagon, "1")
        # updateconfig 必须排在业务写请求之前
        self.assertLess(server.calls.index("/user/updateconfig"),
                        server.calls.index("/tag/submitgroup"))

    def test_no_updateconfig_when_already_on(self):
        client, server = server_client([])
        server.tagon = "1"
        client.create_tag_group("已开组")
        self.assertNotIn("/user/updateconfig", server.calls)

    def test_switch_state_cached_per_client(self):
        client, server = server_client([])
        client.create_tag_group("组一")
        client.create_tag_group("组二")
        self.assertEqual(server.calls.count("/user/updateconfig"), 1)

    def test_read_ops_do_not_enable(self):
        client, server = server_client([])
        client.list_tags()
        self.assertEqual(server.tagon, "0")
        self.assertNotIn("/user/updateconfig", server.calls)

    def test_bill_with_tags_enables_switch(self):
        client, server = server_client([])
        client.create_bill("-1", "10", "5.00", 0, "带标签", tags=["t1"])
        self.assertEqual(server.tagon, "1")
        self.assertLess(server.calls.index("/user/updateconfig"),
                        server.calls.index("/bill/syncall"))

    def test_bill_without_tags_does_not_enable(self):
        client, server = server_client([])
        client.create_bill("-1", "10", "5.00", 0, "无标签")
        self.assertEqual(server.tagon, "0")
        self.assertNotIn("/user/updateconfig", server.calls)


def _directory_server():
    """目录里有父子分类、sync 却一个分类都不回（复现 2026-12-03 实测：
    sync 只带子集，刚建的子分类不在 sync 里）。"""
    bill = dict(PLAIN_BILL)
    bill["cateid"] = "177228823"
    bill["remark"] = "豆浆油条"
    client, server = server_client([bill])
    server.categories = [
        {"id": "177160204", "name": "三餐", "type": "0", "bookid": "-1",
         "parentid": "-1", "level": "1", "icon": None, "sort": "500",
         "userid": "u-test", "editable": "1",
         "sublist": [
             {"id": "177228823", "name": "早餐", "type": "0", "bookid": "-1",
              "parentid": "177160204", "level": "2", "icon": None,
              "sort": "500", "userid": "u-test", "editable": "1"}]},
        {"id": "177300001", "name": "他账本分类", "type": "0", "bookid": "999",
         "parentid": "-1", "level": "1", "icon": None, "sort": "500",
         "userid": "u-test", "editable": "1"},
    ]
    return client, server


class CategoryDirectoryTest(unittest.TestCase):
    def test_sync_premise_categories_subset(self):
        client, _server = _directory_server()
        pulled = client.sync_pull_all("-1")
        self.assertEqual(pulled["categories"], [])

    def test_list_categories_includes_subcategory_with_level2(self):
        client, _server = _directory_server()
        cats = client.list_categories()
        by_name = {c["name"]: c for c in cats}
        self.assertIn("早餐", by_name)
        self.assertEqual(by_name["早餐"]["level"], 2)
        self.assertEqual(by_name["早餐"]["parentid"], "177160204")
        self.assertNotIn("sublist", by_name["三餐"])
        # 树序：父分类紧跟其子分类
        names = [c["name"] for c in cats]
        self.assertEqual(names.index("早餐"), names.index("三餐") + 1)

    def test_list_categories_bookid_filter(self):
        client, _server = _directory_server()
        default_names = {c["name"] for c in client.list_categories()}
        self.assertNotIn("他账本分类", default_names)
        # 2026-12-04 会员账号实测：listv2 恒只回全局分类，账本专属分类
        # 即使用 bookid=None 也查不到（只能靠提交响应行核验）。
        all_names = {c["name"] for c in client.list_categories(bookid=None)}
        self.assertNotIn("他账本分类", all_names)
        other = {c["name"] for c in client.list_categories(bookid="999")}
        self.assertNotIn("他账本分类", other)
        self.assertIn("三餐", other)  # 全局分类对所有账本可见

    def test_bill_on_subcategory_resolves_name_in_search(self):
        client, _server = _directory_server()
        out = client.search_bills("早餐")
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["list"][0]["category_name"], "早餐")

    def test_bill_on_subcategory_resolves_name_in_csv(self):
        client, _server = _directory_server()
        out = client.export_bills_csv()
        self.assertEqual(out["count"], 1)
        self.assertIn("早餐", out["csv"])


def _free_client(bills=()):
    """普通用户档位的 (client, server)：viptype/vipend 均为 -1。"""
    client, server = server_client(bills)
    server.viptype, server.vipstart, server.vipend = "-1", "-1", "-1"
    return client, server


def _seed_tags(server, count, group_id="g1"):
    server.tag_groups = [{
        "id": group_id, "name": "组一", "sort": "500", "userid": "u-test",
        "tags": [{"id": f"t{i}", "name": f"标签{i}", "color": "#000000",
                  "groupid": group_id, "sort": "1000", "userid": "u-test"}
                 for i in range(1, count + 1)],
    }]


class EntitlementGateTest(unittest.TestCase):
    """权限边界（2026-12-04）：普通用户的越权操作在前端拦截、
    被拦操作自身零业务请求；会员档位放行（上限按未验处理、保留核验）。"""

    def _warmed_free_client(self, bills=()):
        client, server = _free_client(bills)
        self.assertEqual(client.account_membership()["tier"], "free")
        server.calls.clear()  # 档位识别的一次 init 只读不计入被拦操作
        return client, server

    def test_tag_total_limit_blocks_before_submit(self):
        client, server = _free_client()
        _seed_tags(server, 6)
        client.account_membership()
        server.calls.clear()
        with self.assertRaises(QianjiError) as ctx:
            client.create_tag("第七个", "g1")
        self.assertEqual(ctx.exception.code, "TAG_LIMIT")
        self.assertIn("上限 6 个", ctx.exception.message)
        # 只发了计数用的一次 /tag/list 只读，写请求 /tag/submittag 零发出
        self.assertEqual(server.calls, ["/tag/list"])
        self.assertEqual(client.tag_count(), 6)

    def test_tag_total_limit_allows_below_limit(self):
        client, _server = _free_client()
        _seed_tags(_server, 5)
        out = client.create_tag("第六个", "g1")
        self.assertTrue(out["verified"])
        self.assertEqual(client.tag_count(), 6)

    def test_multi_tag_blocked_with_zero_requests(self):
        client, server = self._warmed_free_client()
        with self.assertRaises(QianjiError) as ctx:
            client.create_bill("-1", "10", "5.00", 0, "多标签", tags=["t1", "t2"])
        self.assertEqual(ctx.exception.code, "UNSUPPORTED")
        self.assertIn("普通用户每笔账单只能挂 1 个标签", ctx.exception.message)
        self.assertEqual(server.calls, [])
        with self.assertRaises(QianjiError) as ctx:
            client.batch_modify_bills(["1"], tags=["t1", "t2"])
        self.assertEqual(ctx.exception.code, "UNSUPPORTED")
        self.assertEqual(server.calls, [])

    def test_member_gated_ops_blocked_with_zero_requests(self):
        ops = [
            ("预算", lambda c: c.budget_list("-1", "month", 2026, 1)),
            ("预算", lambda c: c.budget_set("-1", "100.00", None,
                                            "month", 2026, 1)),
            ("预算", lambda c: c.budget_delete("-1", None,
                                               "month", 2026, 1)),
            ("周期记账", lambda c: c.create_repeat_task(
                "-1", "10", "1.00", "month", [1], "2027-01-01")),
            ("周期记账", lambda c: c.toggle_repeat_task("rt1")),
            ("周期记账", lambda c: c.delete_repeat_task("rt1")),
            ("多账本", lambda c: c.set_book_hidden("100", True)),
            ("多账本", lambda c: c.reorder_books(["100", "-1"])),
            ("共享账本", lambda c: c.book_members("-1")),
            ("共享账本", lambda c: c.book_invite_code("-1")),
        ]
        for feature, op in ops:
            with self.subTest(feature=feature):
                client, server = self._warmed_free_client()
                with self.assertRaises(QianjiError) as ctx:
                    op(client)
                self.assertEqual(ctx.exception.code, "MEMBERSHIP")
                self.assertIn(feature, ctx.exception.message)
                self.assertIn("未向服务端发出请求", ctx.exception.message)
                self.assertEqual(server.calls, [])

    def test_unknown_tier_treated_as_free(self):
        client, server = server_client([])
        server.viptype = ""  # userinfo 无有效 viptype → unknown → 保守口径
        self.assertEqual(client.account_membership()["tier"], "unknown")
        server.calls.clear()
        with self.assertRaises(QianjiError) as ctx:
            client.toggle_repeat_task("rt1")
        self.assertEqual(ctx.exception.code, "MEMBERSHIP")
        self.assertEqual(server.calls, [])

    def test_member_multi_tag_passes_front_check(self):
        client, _server = server_client([])  # 缺省会员档位
        self.assertEqual(client.account_membership()["tier"], "member")
        created = client.create_bill("-1", "10", "5.00", 0, "会员多标签",
                                     tags=["t1", "t2"])
        self.assertTrue(created["verified"])
        stored = _server.store[created["id"]]
        self.assertEqual(stored["extra"]["tags"], ["t1", "t2"])

    def test_member_tag_limit_not_applied(self):
        client, server = server_client([])
        _seed_tags(server, 6)
        out = client.create_tag("会员第七个", "g1")
        self.assertTrue(out["verified"])
        self.assertEqual(client.tag_count(), 7)

    def test_member_gated_op_reaches_server(self):
        client, server = server_client([])
        server.saving_plans = [{"id": "sp1", "name": "计划一",
                                "transactions": []}]
        out = client.saving_deposit("sp1", "10.00")
        self.assertTrue(out["verified"])
        self.assertIn("/saving/deposit", server.calls)

    def test_saving_delete_bills_requires_scope_verification(self):
        client, server = server_client([])
        server.saving_plans = [{
            "id": "sp1", "name": "计划一", "transactions": [
                {"transid": "d1", "billid": "b1"}]}]
        server.store["b1"] = dict(PLAIN_BILL, id="b1")
        out = client.delete_saving_plan("sp1", delete_bills=True)
        self.assertFalse(out["verified"])
        self.assertEqual(out["status"], "delete_accepted_unverified")
        self.assertEqual(out["remaining_bill_ids"], ["b1"])

    def test_free_saving_and_installment_reach_server(self):
        # 2026-12-04 免费测试账号实测坐实：存钱/分期无会员门槛，
        # v0.11.1 摘除前端拦截——免费档位下两族操作应直达服务端。
        client, server = self._warmed_free_client()
        out = client.create_saving_plan("免费计划", mode="custom",
                                        total="100")
        self.assertTrue(out["verified"])
        self.assertIn("/saving/submit", server.calls)
        dep = client.saving_deposit(out["id"], "1.00")
        self.assertTrue(dep["verified"])
        out_del = client.delete_saving_plan(out["id"])
        self.assertTrue(out_del["deleted"])
        _seed_global_category(server)
        _seed_credit_asset(server)
        inst = client.create_installment(
            "1711207576673", "10", "0.01", 1, 1796400000, name="免费分期")
        self.assertTrue(inst["verified"])
        self.assertIn("/installment/submit", server.calls)

    def test_free_installment_receipt_money_zero_verified(self):
        # 免费档回归（误报的原始场景）：回执 install.money=0 口径下
        # create_installment 仍应 verified 并带回计划 id，不再抛
        # WRITE_UNCONFIRMED。
        client, server = self._warmed_free_client()
        _seed_global_category(server)
        _seed_credit_asset(server)
        inst = client.create_installment(
            "1711207576673", "10", "0.01", 1, 1796400000, name="免费分期回归")
        self.assertTrue(inst["verified"])
        self.assertTrue(inst["id"])
        self.assertEqual(inst["install"]["money"], "0")
        self.assertEqual(inst["install"]["totalmoney"], "0.01")

    def test_profile_carries_membership(self):
        client, _server = _free_client()
        profile = client.user_profile()
        self.assertEqual(profile["membership"]["tier"], "free")
        self.assertEqual(profile["membership"]["viptype"], "-1")
        table = client.entitlements()
        self.assertEqual(table["membership"]["tier"], "free")
        self.assertTrue(any(row["feature"] == "标签总数"
                            for row in table["limits"]))


class ClientIntegrityHardeningTest(unittest.TestCase):
    """数据完整性回归：导入确认/删包/轮询、储蓄/分期、标签/资产/批量分类。"""

    CSV = ("日期,类型,金额,分类,子分类,账户,备注\n"
           "2026-12-03 10:00:00,支出,1.00,三餐,,现金,完整性回归\n")

    def _import_client(self):
        client, server = server_client([])
        client._qiniu_upload = (
            lambda token, key, data, filename="import.csv": {"key": key})
        return client, server

    def test_import_confirm_then_sync_failure_is_not_overall_failure(self):
        client, _server = self._import_client()
        with mock.patch.object(
                client, "sync_pull_all",
                side_effect=QianjiError("SYNC_DOWN", "同步暂不可用")):
            out = client.import_template_file(self.CSV)
        self.assertTrue(out["confirmed"])
        self.assertFalse(out["verified"])
        self.assertEqual(out["status"], "confirmed_unverified")
        self.assertFalse(out["retryable"])
        self.assertIn("回拉账单失败", out["error"])

    def test_import_platform_display_failure_after_confirm_is_best_effort(self):
        client, _server = self._import_client()
        calls = {"n": 0}

        def flaky_platforms():
            calls["n"] += 1
            if calls["n"] == 1:
                return [{"code": "77", "name": "模板导入",
                         "icon": "", "guide": ""}]
            raise QianjiError("PLATFORM_DOWN", "平台表暂不可用")

        with mock.patch.object(
                client, "_import_platform_rows", side_effect=flaky_platforms):
            out = client.import_template_file(self.CSV, pt="模板导入")
        self.assertTrue(out["verified"])
        self.assertIsNone(out["platform"])
        self.assertIn("platform_error", out)

    def test_import_partial_count_reports_unverified(self):
        client, server = self._import_client()
        server.import_pack_count = 3
        server.confirm_import_count = 2
        out = client.import_template_file(self.CSV)
        self.assertTrue(out["confirmed"])
        self.assertFalse(out["verified"])
        self.assertEqual(out["expected_count"], 3)
        self.assertEqual(out["actual_count"], 2)
        self.assertIn("数量", out["error"])

    def test_import_billlist_id_mismatch_reports_unverified(self):
        client, server = self._import_client()
        server.import_pack_billlist = ["expected-a", "expected-b"]
        out = client.import_template_file(self.CSV)
        self.assertFalse(out["verified"])
        self.assertEqual(out["expected_count"], 2)
        self.assertIn("ID", out["error"])

    def test_import_polling_skips_unrelated_new_pack(self):
        client, server = self._import_client()
        server.submitfile_silent = True
        server.submitfile_poll_distractor = True
        out = client.import_template_file(self.CSV)
        self.assertTrue(out["verified"])
        self.assertEqual(out["pack_id"], "p1")

    def test_import_polling_multiple_matching_packs_fails_closed(self):
        client, server = self._import_client()
        server.submitfile_silent = True
        server.submitfile_extra_matching_packs = 1
        with self.assertRaises(QianjiError) as ctx:
            client.import_template_file(self.CSV)
        self.assertEqual(ctx.exception.code, "IMPORT_SUBMIT_AMBIGUOUS")
        self.assertNotIn("/import/confirmresult", server.calls)

    def test_import_poll_failure_after_submit_is_unconfirmed(self):
        client, server = self._import_client()
        server.submitfile_silent = True
        calls = {"n": 0}

        def pack_ids():
            calls["n"] += 1
            if calls["n"] == 1:
                return {}
            raise QianjiError("UPSTREAM_UNCERTAIN", "packs timed out")

        with mock.patch.object(client, "_pack_ids", side_effect=pack_ids):
            with self.assertRaises(QianjiError) as ctx:
                client.import_submit_file(
                    "importfile/key.csv", 77, "-1", "-1", "x.csv")
        exc = ctx.exception
        self.assertEqual(exc.code, "IMPORT_SUBMIT_UNCONFIRMED")
        self.assertFalse(exc.details["retryable"])
        self.assertEqual(exc.details["key"], "importfile/key.csv")

    def test_import_direct_response_without_key_fails_closed(self):
        client, _server = self._import_client()
        original_call = client.call

        def call(path, body=None):
            if path == "/import/submitfile":
                return {"id": "p-other"}
            return original_call(path, body)

        with mock.patch.object(client, "call", side_effect=call):
            with self.assertRaises(QianjiError) as ctx:
                client.import_submit_file(
                    "importfile/key.csv", 77, "-1", "-1", "x.csv")
        exc = ctx.exception
        self.assertEqual(exc.code, "IMPORT_SUBMIT_UNCONFIRMED")
        self.assertEqual(exc.details["candidate_pack_ids"], ["p-other"])
        self.assertFalse(exc.details["retryable"])

    def test_import_async_candidate_without_key_fails_closed(self):
        client, server = self._import_client()
        server.submitfile_silent = True
        calls = {"n": 0}

        def pack_ids():
            calls["n"] += 1
            if calls["n"] == 1:
                return {}
            return {"p-other": {
                "id": "p-other", "filename": "x.csv", "pt": "77",
                "bookid": "-1", "assetid": "-1",
            }}

        with mock.patch.object(client, "_pack_ids", side_effect=pack_ids):
            with self.assertRaises(QianjiError) as ctx:
                client.import_submit_file(
                    "importfile/key.csv", 77, "-1", "-1", "x.csv")
        exc = ctx.exception
        self.assertEqual(exc.code, "IMPORT_SUBMIT_UNCONFIRMED")
        self.assertEqual(exc.details["candidate_pack_ids"], ["p-other"])
        self.assertFalse(exc.details["retryable"])

    def test_import_async_candidate_requires_exact_key(self):
        client, server = self._import_client()
        server.submitfile_silent = True
        calls = {"n": 0}

        def pack_ids():
            calls["n"] += 1
            if calls["n"] == 1:
                return {}
            common = {"filename": "x.csv", "pt": "77",
                      "bookid": "-1", "assetid": "-1"}
            return {
                "p-other": dict(common, id="p-other",
                                v="importfile/other.csv"),
                "p-expected": dict(common, id="p-expected",
                                   v="importfile/key.csv"),
            }

        with mock.patch.object(client, "_pack_ids", side_effect=pack_ids):
            pack = client.import_submit_file(
                "importfile/key.csv", 77, "-1", "-1", "x.csv")
        self.assertEqual(pack["id"], "p-expected")

    def test_import_delete_residual_data_is_unverified(self):
        client, server = self._import_client()
        client.import_template_file(self.CSV)
        server.import_delete_keep_pack = True
        server.import_delete_keep_bills = True
        out = client.import_delete_pack("p1")
        self.assertFalse(out["deleted"])
        self.assertFalse(out["verified"])
        self.assertEqual(out["status"], "delete_accepted_unverified")
        self.assertIn("p1", out["remaining_pack_ids"])
        self.assertTrue(out["remaining_bill_ids"])

    def test_import_delete_detects_unrelated_bill_loss(self):
        client, server = self._import_client()
        server.store["unrelated"] = dict(
            PLAIN_BILL, id="unrelated", packid=None)
        client.import_template_file(self.CSV)
        server.import_delete_extra_ids = {"unrelated"}
        out = client.import_delete_pack("p1")
        self.assertTrue(out["delete_accepted"])
        self.assertFalse(out["verified"])
        self.assertEqual(out["unexpected_missing_bill_ids"], ["unrelated"])
        self.assertIn("无关账单", out["error"])

    def test_import_delete_post_structure_error_is_unverified(self):
        client, server = self._import_client()
        client.import_template_file(self.CSV)
        server.import_packs_bad = True
        out = client.import_delete_pack("p1")
        self.assertFalse(out["deleted"])
        self.assertFalse(out["verified"])
        self.assertIn("结构异常", out["error"])

    def test_import_delete_precheck_structure_error_blocks_delete(self):
        client, server = self._import_client()
        client.import_template_file(self.CSV)
        server.import_packs_bad_after_delete = True
        before = list(server.calls)
        with self.assertRaises(QianjiError) as ctx:
            client.import_delete_pack("p1")
        self.assertEqual(ctx.exception.code, "IMPORT_PACKS_FORMAT")
        self.assertNotIn("/import/deletepack", server.calls[len(before):])

    def test_saving_deposit_missing_transactions_is_unverified(self):
        client, server = server_client([])
        server.saving_plans = [{"id": "sp1", "transactions": []}]
        server.saving_deposit_omit_transactions = True
        out = client.saving_deposit("sp1", "10.00")
        self.assertFalse(out["verified"])
        self.assertIn("transactions", out["error"])

    def test_saving_cancel_deposit_pulls_back_and_detects_residue(self):
        client, server = server_client([])
        server.saving_plans = [{"id": "sp1", "transactions": [{
            "transid": "dep1", "amount": "10.00"}]}]
        server.saving_cancel_noop = True
        out = client.saving_cancel_deposit("dep1")
        self.assertFalse(out["verified"])
        self.assertIn("仍存在", out["error"])

    def test_saving_cancel_only_verifies_target_plan_transactions(self):
        client, server = server_client([])
        before = [
            {"planid": "target", "transactions": [
                {"transid": "dep1", "amount": "10"}]},
            {"planid": "other", "transactions": [
                {"transid": "dep2", "amount": "20"}]},
        ]
        after = [
            {"planid": "target"},
            {"planid": "other", "transactions": [
                {"transid": "dep2", "amount": "20"}]},
        ]
        with mock.patch.object(
                client, "list_saving_plans", side_effect=[before, after]):
            out = client.saving_cancel_deposit("dep1")
        self.assertTrue(out["confirmed"])
        self.assertFalse(out["verified"])
        self.assertEqual(out["error_code"], "WRITE_UNCONFIRMED")
        self.assertIn("原目标计划", out["error"])

    def test_saving_rule_missing_critical_field_rejected_before_submit(self):
        client, server = server_client([])
        with self.assertRaises(QianjiError) as ctx:
            client.create_saving_plan(
                "残缺计划", mode="custom",
                rule={"mode": "custom", "total": 100})
        self.assertEqual(ctx.exception.code, "PARAM")
        self.assertNotIn("/saving/submit", server.calls)

    def test_saving_rule_missing_after_pull_is_unverified(self):
        client, server = server_client([])
        server.saving_plan_drop_rule_field = "total"
        with self.assertRaises(QianjiError) as ctx:
            client.create_saving_plan("回拉残缺", mode="custom", total="100")
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("rule.total", ctx.exception.message)

    def test_installment_missing_bills_is_unverified(self):
        client, server = server_client([])
        _seed_global_category(server)
        _seed_credit_asset(server)
        server.installment_bills_override = []
        with self.assertRaises(QianjiError) as ctx:
            client.create_installment(
                "1711207576673", "10", "10.00", 2, 1796400000)
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("bills 必须是非空数组", ctx.exception.message)

    def test_installment_future_first_period_empty_bills_verified(self):
        # 2026-12-06 实测回归：首期开始日在未来时回执 bills 为空是
        # 服务端正常形态，改以 list 回拉核验计划本体，不再误报
        import time
        client, server = server_client([])
        _seed_global_category(server)
        _seed_credit_asset(server)
        server.installment_bills_override = []
        future = int(time.time()) + 30 * 86400
        out = client.create_installment(
            "1711207576673", "10", "30.00", 3, future)
        self.assertTrue(out["verified"])
        self.assertEqual(out["bill_ids"], [])
        self.assertTrue(out["listed"])

    def test_installment_bill_missing_id_is_unverified(self):
        client, server = server_client([])
        _seed_global_category(server)
        _seed_credit_asset(server)
        server.installment_bills_override = [{
            "id": "", "assetid": "1711207576673", "cateid": "10",
            "money": "5.00"}]
        with self.assertRaises(QianjiError) as ctx:
            client.create_installment(
                "1711207576673", "10", "10.00", 2, 1796400000)
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("缺少账单 id", ctx.exception.message)

    def test_repeat_toggle_without_status_change_is_unverified(self):
        client, server = server_client([])
        server.repeat_tasks = [{"id": "rt1", "status": "1", "count": "3"}]
        server.repeat_toggle_noop = True
        with self.assertRaises(QianjiError) as ctx:
            client.toggle_repeat_task("rt1")
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("status", ctx.exception.message)

    def test_tag_update_and_archive_verify_all_submitted_fields(self):
        client, server = server_client([])
        group = client.create_tag_group("组")
        tag = client.create_tag("标签", group["id"], color="#111111")
        server.tag_update_ignore = {"color"}
        with self.assertRaises(QianjiError) as ctx:
            client.update_tag(tag["id"], color="#222222")
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("color", ctx.exception.message)

        server.tag_archive_noop = True
        with self.assertRaises(QianjiError) as ctx:
            client.archive_tag(tag["id"])
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("归档", ctx.exception.message)

    def test_asset_update_verifies_all_submitted_fields(self):
        client, server = server_client([])
        asset = client.submit_asset(
            name="完整性资产", money="10", color="#111111")
        server.asset_update_ignore = {"color"}
        with self.assertRaises(QianjiError) as ctx:
            client.submit_asset(asset_id=asset["id"], color="#222222")
        self.assertEqual(ctx.exception.code, "WRITE_UNCONFIRMED")
        self.assertIn("color", ctx.exception.message)

    def test_batch_categories_partial_result_is_structured(self):
        client, server = server_client([])
        server.category_submitmultiple_skip = {"批量乙"}
        out = client.create_categories(["批量甲", "批量乙"])
        self.assertFalse(out["verified"])
        self.assertEqual(out["status"], "batch_partial")
        self.assertEqual([row["name"] for row in out["created"]], ["批量甲"])
        self.assertEqual([row["name"] for row in out["missing"]], ["批量乙"])


if __name__ == "__main__":
    unittest.main()
