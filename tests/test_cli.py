# -*- coding: utf-8 -*-
"""CLI 离线测试：用桩客户端，不连真实账号。"""
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock

sys.path.insert(0, __file__.rsplit("/tests/", 1)[0])
from qianji_cli import cli  # noqa: E402
from qianji_cli.client import QianjiError  # noqa: E402

TS_NOV = 1793462400  # 2026-11-01 00:00 +08 附近（仅用于落入 2026-11）
CARDNO = "6222021234567890"
MASKED_CARDNO = "**** **** **** 7890"
INVITE_CODE = "INVITE-SECRET-CAPABILITY"


class StubClient:
    last_include_sensitive = None
    last_import_call = None
    last_bulk_import = None

    def client_init(self):
        return {
            "userinfo": {"id": "u1", "name": "tester"},
            "userconfigs": {"mcurrency": "CNY"},
            "books": [{"bookid": "-1", "name": "主账本"},
                      {"bookid": "42", "name": "副账本"}],
        }

    def book_list(self, include_hidden=False):
        return [{"bookid": "-1", "name": "主账本"},
                {"bookid": "42", "name": "副账本"}]

    def search_bills(self, keyword, bookid="-1", date_from=None, date_to=None,
                     limit=None, offset=0):
        rows = [
            {"id": "1", "date": "2026-11-01", "money": "100.00",
             "category_name": "餐饮", "remark": "午餐"},
            {"id": "2", "date": "2026-11-02", "money": "50.00",
             "category_name": "餐饮", "remark": "晚餐"},
            {"id": "3", "date": "2026-11-03", "money": "20.00",
             "category_name": "餐饮", "remark": "早餐"},
        ]
        rows = [row for row in rows
                if keyword in row["remark"] or keyword in row["category_name"]
                or keyword in row["id"]]
        total = len(rows)
        shown = rows[offset:offset + limit] if limit is not None else rows[offset:]
        return {"keyword": keyword, "count": total, "total": total,
                "returned": len(shown), "offset": offset, "limit": limit,
                "truncated": len(shown) < total, "list": shown}

    def sync_pull_all(self, bookid="-1"):
        bills = [
            {"id": "1", "bookid": "-1", "cateid": "10", "type": 0,
             "money": "100.00", "time": TS_NOV, "desc": "午餐"},
            {"id": "2", "bookid": "42", "cateid": "10", "type": 0,
             "money": "50.00", "time": TS_NOV, "desc": "书"},
            {"id": "3", "bookid": "-1", "cateid": "11", "type": 1,
             "money": "1000.00", "time": TS_NOV, "desc": "工资"},
        ]
        cats = [
            {"id": "10", "bookid": "-1", "parentid": "-1", "name": "餐饮", "type": 0, "level": 1},
            {"id": "11", "bookid": "-1", "parentid": "-1", "name": "工资", "type": 1, "level": 1},
        ]
        return {"bills": bills, "categories": cats, "deletes": [], "cursors": {}}

    def list_categories(self, bookid="-1"):
        cats = self.sync_pull_all()["categories"]
        if bookid is None:
            return cats
        return [c for c in cats if str(c["bookid"]) in (str(bookid), "-1")]

    def export_bills_csv(self, bookid="-1", date_from=None, date_to=None):
        return {"csv": "date,type,money\n2026-11-01,支出,10.00\n",
                "count": 1}

    def budget_list(self, bookid="-1", kind="month", year=None, month=None):
        return {"list": [{"money": "3000", "used": "150", "remaining": "2850"}],
                "daystats": None}

    def list_assets(self, include_hidden=False):
        return [{"id": "a1", "name": "现金", "money": "10"}]

    def list_debts(self):
        return [{"id": "L1", "name": "已结清借贷", "money": "-80",
                 "direction": "借入", "loan_status": "1"}]

    def create_loan(self, **kwargs):
        return {"id": "L2", "name": kwargs.get("name"), "money": "-100",
                "direction": "借入", "verified": True}

    def resolve_category(self, bookid, category, bill_type):
        want_type = 1 if bill_type == 1 else 0
        for c in self.sync_pull_all()["categories"]:
            if str(c["bookid"]) in (str(bookid), "-1") \
                    and int(c["type"]) == want_type \
                    and (str(c["id"]) == str(category)
                         or c["name"] == category):
                return c
        raise QianjiError("CATEGORY", f"找不到分类「{category}」")

    def create_repeat_task(self, **kwargs):
        return {"id": "rt9", "verified": True,
                "data": {"start": kwargs.get("start_date")}}

    def create_saving_plan(self, name, **kwargs):
        return {"id": "sp9", "name": name, "verified": True}

    def delete_saving_plan(self, plan_id, delete_bills=False):
        return {"plan_id": str(plan_id), "deleted": True, "verified": True}

    def create_installment(self, **kwargs):
        return {"id": "in9", "verified": True, "bill_ids": ["b9"],
                "listed": False}

    def budget_set(self, **kwargs):
        return {"budgetid": "b9", "money": str(kwargs.get("money")),
                "verified": True}

    def budget_delete(self, **kwargs):
        return {"deleted": True, "verified": True, "remaining": 0}

    def finish_loan(self, loan_id):
        return {"id": str(loan_id), "name": "已结清借贷", "money": "-80",
                "direction": "借入", "loan_status": "1",
                "finished": True, "verified": True}

    def delete_installment(self, plan_id):
        return {"plan_id": str(plan_id), "deleted": True, "verified": False,
                "note": "无法回拉核验"}

    def prepay_installment(self, payload):
        return {"plan_id": payload.get("id"), "verified": False,
                "note": "字段口径尚未确证，请到 App 查看"}

    def create_bills(self, specs):
        type(self).last_bulk_import = list(specs)
        return [{"id": str(i + 1), "money": spec["money"],
                 "remark": spec.get("remark", "")}
                for i, spec in enumerate(specs)]

    def list_tags(self):
        return [{"id": "g1", "name": "标签组一", "tags": []}]

    def delete_asset(self, asset_id):
        return {"id": str(asset_id), "name": "已结清借贷",
                "deleted": True, "verified": True}

    def create_category(self, name, cate_type=0, bookid="-1", icon=None,
                        parent_id=None):
        return {"id": "99", "name": name, "type": cate_type, "bookid": bookid,
                "parentid": str(parent_id) if parent_id else "-1",
                "level": 2 if parent_id else 1, "verified": True}

    def create_categories(self, names, cate_type=0, bookid="-1",
                          parent_id=None):
        return [self.create_category(n, cate_type=cate_type, bookid=bookid,
                                     parent_id=parent_id) for n in names]

    def list_user_cards(self, include_sensitive=False):
        type(self).last_include_sensitive = include_sensitive
        return [{"id": "c1", "cardno": CARDNO, "type": 0,
                 "bank": "测试银行"}]

    def create_user_card(self, include_sensitive=False, **kwargs):
        type(self).last_include_sensitive = include_sensitive
        return {"id": "c1", "cardno": kwargs.get("cardno"),
                "type": kwargs.get("card_type", 0),
                "bank": kwargs.get("bank", ""), "verified": True}

    def update_user_card(self, card_id, include_sensitive=False, **kwargs):
        type(self).last_include_sensitive = include_sensitive
        return {"id": str(card_id),
                "cardno": kwargs.get("cardno") or CARDNO,
                "type": kwargs.get("card_type") or 0,
                "bank": kwargs.get("bank") or "测试银行",
                "verified": True}

    def book_invite_code(self, bookid):
        return {"v": INVITE_CODE, "name": "共享账本"}

    def book_info_by_code(self, code):
        type(self).last_invite_code = code
        return {"name": "共享账本", "code_echo": code}

    DELETE_PACK_WARNING = "警告：删除导入包会连带删除该包全部已落账账单，不可恢复"

    def download_import_template(self):
        return {"csv_text": "时间,分类,二级分类,类型,金额,账户1,账户2,备注,账单标记,手续费,优惠券,标签,账单图片\n",
                "source": "builtin",
                "url": "https://res.qianjiapp.com/Qianji_MuBan_V10.csv",
                "columns": ["时间", "分类", "二级分类", "类型", "金额", "账户1",
                            "账户2", "备注", "账单标记", "手续费", "优惠券",
                            "标签", "账单图片"]}

    def import_delete_pack(self, pack_id):
        return {"pack_id": str(pack_id), "deleted": True, "verified": True,
                "warning": self.DELETE_PACK_WARNING}

    def import_template_file(self, csv_text, **kwargs):
        type(self).last_import_call = {"csv_text": csv_text, **kwargs}
        return {"pack_id": "p1", "bill_ids": ["b1"], "verified": True,
                "format": "legacy7", "pt": 77, "platform": "模板导入"}


def run_cli(argv, tty=None):
    def invoke():
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv, client_factory=lambda: StubClient())
        return code, out.getvalue(), err.getvalue()

    if tty is None:
        return invoke()
    with mock.patch.object(cli.sys.stdin, "isatty", return_value=tty):
        return invoke()


def run_cli_stdin(argv, value):
    with mock.patch.object(cli.sys, "stdin", io.StringIO(value)):
        return run_cli(argv)


def run_cli_parse_error(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            cli.main(argv, client_factory=lambda: StubClient())
        except SystemExit as exc:
            code = exc.code
        else:
            raise AssertionError("SystemExit not raised")
    return code, out.getvalue(), err.getvalue()


class CliTest(unittest.TestCase):
    def test_status(self):
        code, out, _ = run_cli(["status"])
        self.assertEqual(code, 0)
        self.assertIn("主账本", out)

    def test_advanced_help_and_alias(self):
        code, out, _ = run_cli(["advanced", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("card-delete", out)
        code, out, _ = run_cli([
            "advanced", "asset-delete", "--id", "L1", "--json", "--yes"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["id"], "L1")
        code, _, err = run_cli(["advanced", "status"])
        self.assertEqual(code, 2)
        self.assertIn("ADVANCED", err)

    def test_advanced_unknown_command_is_sanitized(self):
        command = "\x1b]52;c;ZXhpbA==\x07\x9b31m\x00bad"
        code, out, err = run_cli(["advanced", command])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        for control in ("\x1b", "\x07", "\x9b", "\x00"):
            self.assertNotIn(control, err)
        self.assertIn("bad", err)

    def test_login_existing_session_uid_is_sanitized(self):
        with mock.patch.object(
                cli, "load_session",
                return_value={"uid": "u\x1b[31m\x9b1m\x00id",
                              "utoken": "t", "devid": "d"}):
            code, out, err = run_cli(["login"])
        self.assertEqual(code, 0, err)
        for control in ("\x1b", "\x9b", "\x00"):
            self.assertNotIn(control, out)
        self.assertIn("uid=u1mid", out)

    def test_login_requires_tty_without_reading_input(self):
        with mock.patch.object(cli, "load_session", return_value=None), \
                mock.patch.object(cli.sys.stdin, "isatty", return_value=False), \
                mock.patch("builtins.input") as input_mock:
            code, out, err = run_cli(["login"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("LOGIN_REQUIRES_TTY", err)
        input_mock.assert_not_called()

    def test_login_input_eof_and_interrupt_are_controlled(self):
        for failure in (EOFError(), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__):
                with mock.patch.object(cli, "load_session", return_value=None), \
                        mock.patch("builtins.input", side_effect=failure):
                    code, out, err = run_cli(["login"], tty=True)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn("登录已取消", err)

    def test_login_empty_email_and_password_go_to_stderr(self):
        with mock.patch.object(cli, "load_session", return_value=None), \
                mock.patch("builtins.input", return_value="   "):
            code, out, err = run_cli(["login"], tty=True)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("邮箱为空", err)

        with mock.patch.object(cli, "load_session", return_value=None), \
                mock.patch("builtins.input", return_value="a@example.com"), \
                mock.patch.object(cli.getpass, "getpass", return_value=""):
            code, out, err = run_cli(["login"], tty=True)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("密码为空", err)

    def test_login_and_self_check_failures_use_stderr(self):
        class LoginFailure:
            new_devid = staticmethod(lambda: "new-dev")

            def __init__(self):
                self.session = {"uid": "u", "utoken": "t", "devid": "d"}

            def login(self, email, password, devid):
                raise QianjiError("LOGIN", "bad credentials")

        with mock.patch.object(cli, "load_session", return_value=None), \
                mock.patch.object(cli, "load_or_create_devid", return_value="d"), \
                mock.patch.object(cli, "QianjiClient", LoginFailure), \
                mock.patch("builtins.input", return_value="a@example.com"), \
                mock.patch.object(cli.getpass, "getpass", return_value="pw"):
            code, out, err = run_cli(["login"], tty=True)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("登录失败", err)

        class SelfCheckFailure(LoginFailure):
            def login(self, email, password, devid):
                return {"uid": "u"}

            def client_init(self):
                raise QianjiError("SELF_CHECK", "cannot init")

        with mock.patch.object(cli, "load_session", return_value=None), \
                mock.patch.object(cli, "load_or_create_devid", return_value="d"), \
                mock.patch.object(cli, "QianjiClient", SelfCheckFailure), \
                mock.patch.object(cli, "save_session"), \
                mock.patch("builtins.input", return_value="a@example.com"), \
                mock.patch.object(cli.getpass, "getpass", return_value="pw"):
            code, out, err = run_cli(["login"], tty=True)
        self.assertEqual(code, 1)
        self.assertIn("登录成功", out)
        self.assertIn("自检失败", err)

    def test_logout_explains_it_does_not_revoke_upstream_token(self):
        with mock.patch.object(cli, "delete_session", return_value=True):
            code, out, _ = run_cli(["logout"])
        self.assertEqual(code, 0)
        self.assertIn("仅清理本地文件", out)
        self.assertIn("不会撤销上游", out)

    def test_logout_delete_failure_is_reported_without_success_message(self):
        with mock.patch.object(
                cli, "delete_session", side_effect=OSError("permission denied")):
            code, out, err = run_cli(["logout"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("LOGOUT_CLEANUP_FAILED", err)
        self.assertIn("permission denied", err)
        self.assertNotIn("已删除本机会话文件", out + err)

    def test_dangerous_command_requires_confirmation_without_yes(self):
        with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
            code, out, err = run_cli(["--confirm", "asset-delete", "--id", "L1", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("CONFIRM_REQUIRED", err)

    def test_export_file_is_private(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bills.csv")
            code, out, _ = run_cli(["export", "--month", "2026-11",
                                    "--file", path])
            self.assertEqual(code, 0)
            self.assertIn("已导出", out)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_export_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "target.csv")
            link = os.path.join(d, "bills.csv")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("unchanged")
            os.symlink(target, link)
            code, _, err = run_cli(["export", "--month", "2026-11",
                                    "--file", link])
            with open(target, encoding="utf-8") as fh:
                unchanged = fh.read()
        self.assertEqual(code, 1)
        self.assertIn("OUTPUT_SYMLINK", err)
        self.assertEqual(unchanged, "unchanged")

    def test_export_chmod_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bills.csv")
            with mock.patch.object(cli.os, "chmod",
                                   side_effect=OSError("denied")):
                code, _, err = run_cli(["export", "--month", "2026-11",
                                        "--file", path])
            exists = os.path.exists(path)
        self.assertEqual(code, 1)
        self.assertIn("OUTPUT_PERMISSION", err)
        self.assertFalse(exists)

    def test_atomic_write_primary_failure_not_masked_by_close_failure(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bills.csv")
            write_error = OSError("write failed")
            real_close = os.close

            def close_then_fail(fd):
                real_close(fd)
                raise OSError("close failed")

            with mock.patch.object(cli.os, "fdopen", side_effect=write_error), \
                    mock.patch.object(cli.os, "close",
                                      side_effect=close_then_fail):
                with self.assertRaises(QianjiError) as ctx:
                    cli._atomic_write_private(path, "sensitive")
        self.assertEqual(ctx.exception.code, "OUTPUT_WRITE")
        self.assertIn("write failed", ctx.exception.message)
        self.assertNotIn("close failed", ctx.exception.message)
        self.assertIs(ctx.exception.__cause__, write_error)

    def test_atomic_write_reports_residual_temp_when_cleanup_fails(self):
        created_temps = []
        real_mkstemp = tempfile.mkstemp

        def record_mkstemp(*args, **kwargs):
            fd, tmp = real_mkstemp(*args, **kwargs)
            created_temps.append(tmp)
            return fd, tmp

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bills.csv")
            replace_error = OSError("replace failed")
            with mock.patch.object(
                    cli.tempfile, "mkstemp", side_effect=record_mkstemp), \
                    mock.patch.object(
                        cli.os, "replace", side_effect=replace_error), \
                    mock.patch.object(
                        cli.os, "unlink", side_effect=OSError("unlink failed")):
                with self.assertRaises(QianjiError) as ctx:
                    cli._atomic_write_private(path, "sensitive")
            residual = created_temps[0]
            self.assertTrue(os.path.exists(residual))
            os.unlink(residual)
        self.assertEqual(ctx.exception.code, "OUTPUT_CLEANUP_FAILED")
        self.assertIn(residual, ctx.exception.message)
        self.assertEqual(ctx.exception.__cause__.code, "OUTPUT_WRITE")
        self.assertIs(ctx.exception.__cause__.__cause__, replace_error)

    def test_atomic_write_cleans_temp_when_replace_is_interrupted(self):
        created_temps = []
        real_mkstemp = tempfile.mkstemp

        def record_mkstemp(*args, **kwargs):
            fd, tmp = real_mkstemp(*args, **kwargs)
            created_temps.append(tmp)
            return fd, tmp

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bills.csv")
            with mock.patch.object(
                    cli.tempfile, "mkstemp", side_effect=record_mkstemp), \
                    mock.patch.object(
                        cli.os, "replace", side_effect=KeyboardInterrupt()):
                with self.assertRaises(KeyboardInterrupt):
                    cli._atomic_write_private(path, "sensitive")
            self.assertFalse(os.path.exists(created_temps[0]))
            self.assertFalse(os.path.exists(path))

    def test_atomic_write_replace_then_interrupt_keeps_completed_file(self):
        created_temps = []
        real_mkstemp = tempfile.mkstemp
        real_replace = os.replace

        def record_mkstemp(*args, **kwargs):
            fd, tmp = real_mkstemp(*args, **kwargs)
            created_temps.append(tmp)
            return fd, tmp

        def replace_then_interrupt(src, dst):
            real_replace(src, dst)
            raise KeyboardInterrupt()

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bills.csv")
            with mock.patch.object(
                    cli.tempfile, "mkstemp", side_effect=record_mkstemp), \
                    mock.patch.object(
                        cli.os, "replace", side_effect=replace_then_interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    cli._atomic_write_private(path, "sensitive")
            self.assertTrue(os.path.exists(path))
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertFalse(os.path.exists(created_temps[0]))

    def test_export_stdout_requires_raw(self):
        code, out, err = run_cli(["export", "--month", "2026-11"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("EXPORT_OUTPUT_REQUIRED", err)

    def test_export_json_is_real_json(self):
        code, out, err = run_cli(
            ["export", "--month", "2026-11", "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["count"], 1)
        self.assertIn("date,type,money", payload["csv"])

    def test_export_raw_strips_terminal_controls(self):
        class UnsafeExport(StubClient):
            def export_bills_csv(self, bookid="-1", date_from=None,
                                 date_to=None):
                return {"count": 1,
                        "csv": "header\n\x1b]52;c;ZXhpbA==\x07\x9b31m"
                               "bad\x00\x0dvalue\n"}

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(
                ["export", "--month", "2026-11", "--raw"],
                client_factory=lambda: UnsafeExport())
        rendered = out.getvalue()
        self.assertEqual(code, 0, err.getvalue())
        for control in ("\x1b", "\x07", "\x9b", "\x00", "\r"):
            self.assertNotIn(control, rendered)
        self.assertIn("header\n", rendered)
        self.assertIn("bad", rendered)

    def test_clean_for_terminal_strips_c1_and_surrogates(self):
        cleaned = cli._clean_for_terminal(
            "a\x9b31mred\x9b0m\x00\r\nb\ud800c")
        self.assertNotIn("\x9b", cleaned)
        self.assertNotIn("\x00", cleaned)
        self.assertNotIn("\r", cleaned)
        self.assertNotIn("\ud800", cleaned)
        self.assertEqual(cleaned, "a31mred0m b\ufffdc")

    def test_unicode_format_controls_are_removed_from_terminal_and_json(self):
        raw = "a\u202eb\u200bc\u2066d\u2028e\u2029f"
        cleaned = cli._clean_for_terminal(raw)
        self.assertEqual(cleaned, "abcd e f")

        stream = cli._clean_stream_text("a,b\nc," + raw)
        self.assertEqual(stream, "a,b\nc,abcd\ne\nf")
        self.assertIn("\n", stream)

        payload = json.loads(cli._safe_json_dumps({"text": raw}))
        self.assertEqual(payload["text"], "abcd\ne\nf")

    def test_stats_all_books_default(self):
        code, out, _ = run_cli(["stats", "--month", "2026-11", "--json"])
        self.assertEqual(code, 0)
        s = json.loads(out)
        # 全部账本：支出 100+50，收入 1000
        self.assertEqual(s["totals"]["expense"], "150.00")
        self.assertEqual(s["totals"]["income"], "1000.00")
        self.assertEqual(s["count"], 3)

    def test_stats_single_book_by_name(self):
        code, out, _ = run_cli(["stats", "--month", "2026-11",
                                "--book", "副账本", "--json"])
        self.assertEqual(code, 0)
        s = json.loads(out)
        self.assertEqual(s["totals"]["expense"], "50.00")
        self.assertEqual(s["count"], 1)

    def test_bills_human(self):
        code, out, _ = run_cli(["bills", "--month", "2026-11"])
        self.assertEqual(code, 0)
        self.assertIn("共 3 笔", out)
        self.assertIn("午餐", out)

    def test_bills_rejects_invalid_date_range(self):
        for argv in (
                ["bills", "--from", "not-a-date", "--json"],
                ["bills", "--from", "2026-12-02", "--to", "2026-12-01", "--json"],
        ):
            with self.subTest(argv=argv):
                code, out, err = run_cli(argv)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn("PERIOD", err)

    def test_bills_rejects_negative_limit(self):
        code, out, err = run_cli(["bills", "--limit", "-1", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--limit", err)

    def test_human_output_strips_ansi_and_folds_newlines(self):
        class UnsafeClient(StubClient):
            def sync_pull_all(self, bookid="-1"):
                result = super().sync_pull_all(bookid)
                result["bills"][0]["desc"] = "\x1b[31m危险\n注入\x1b[0m"
                return result

            def list_assets(self, include_hidden=False):
                return [{"id": "a1", "name": "资产\x1b[2J名",
                         "groupname": "组\n名", "money": "1"}]

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["bills", "--month", "2026-11"],
                            client_factory=lambda: UnsafeClient())
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", out.getvalue())
        self.assertIn("危险 注入", out.getvalue())

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["assets"], client_factory=lambda: UnsafeClient())
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", out.getvalue())
        self.assertIn("资产名", out.getvalue())

    def test_book_not_found(self):
        code, _out, err = run_cli(["stats", "--book", "不存在"])
        self.assertEqual(code, 1)
        self.assertIn("BOOK_NOT_FOUND", err)

    def test_book_name_ambiguous(self):
        class AmbiguousBooks(StubClient):
            def book_list(self, include_hidden=False):
                return [{"bookid": "1", "name": "重名账本"},
                        {"bookid": "2", "name": "重名账本"}]

        with self.assertRaises(QianjiError) as ctx:
            cli.resolve_book(AmbiguousBooks(), "重名账本")
        self.assertEqual(ctx.exception.code, "BOOK_AMBIGUOUS")
        self.assertIn("id=1", ctx.exception.message)
        self.assertIn("id=2", ctx.exception.message)

    def test_asset_name_ambiguous(self):
        class AmbiguousAssets(StubClient):
            def list_assets(self, include_hidden=False):
                return [{"id": "a1", "name": "重名资产"},
                        {"id": "a2", "name": "重名资产"}]

        client = AmbiguousAssets()
        with self.assertRaises(QianjiError) as ctx:
            cli._resolve_asset(client, "重名资产")
        self.assertEqual(ctx.exception.code, "ASSET_AMBIGUOUS")
        self.assertIn("id=a1", ctx.exception.message)
        self.assertIn("id=a2", ctx.exception.message)

        with self.assertRaises(QianjiError) as ctx:
            cli._resolve_asset_id(client, "重名资产")
        self.assertEqual(ctx.exception.code, "ASSET_AMBIGUOUS")

    def test_loan_name_ambiguous(self):
        class AmbiguousLoans(StubClient):
            def list_debts(self):
                return [{"id": "L1", "name": "重名借贷", "loan_status": "0"},
                        {"id": "L2", "name": "重名借贷", "loan_status": "0"}]

        with self.assertRaises(QianjiError) as ctx:
            cli._resolve_loan(AmbiguousLoans(), "重名借贷")
        self.assertEqual(ctx.exception.code, "LOAN_AMBIGUOUS")
        self.assertIn("id=L1", ctx.exception.message)
        self.assertIn("id=L2", ctx.exception.message)

    def test_id_match_wins_over_duplicate_name(self):
        class IdNameCollision(StubClient):
            def book_list(self, include_hidden=False):
                return [{"bookid": "cash", "name": "现金"},
                        {"bookid": "b2", "name": "cash"}]

            def list_assets(self, include_hidden=False):
                return [{"id": "cash", "name": "现金"},
                        {"id": "a2", "name": "cash"}]

            def list_debts(self):
                return [{"id": "cash", "name": "现金", "loan_status": "0"},
                        {"id": "L2", "name": "cash", "loan_status": "0"}]

        client = IdNameCollision()
        self.assertEqual(cli.resolve_book(client, "cash"), ("cash", "cash"))
        self.assertEqual(cli._resolve_asset(client, "cash")["id"], "cash")
        self.assertEqual(cli._resolve_asset_id(client, "cash"), "cash")
        self.assertEqual(cli._resolve_loan(client, "cash")["id"], "cash")

    def test_repeat_create(self):
        code, out, _ = run_cli(["repeat-create", "--money", "9.99",
                                "--category", "餐饮", "--type", "month",
                                "--values", "1", "--start", "2027-01-01",
                                "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["id"], "rt9")
        self.assertTrue(payload["verified"])

    def test_search_limit_truncates_json_and_preserves_total(self):
        code, out, err = run_cli([
            "search", "--keyword", "餐", "--limit", "2", "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["count"], 3)
        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["limit"], 2)
        self.assertEqual(payload["returned"], 2)
        self.assertIs(payload["truncated"], True)
        self.assertEqual([b["id"] for b in payload["list"]], ["1", "2"])

    def test_search_limit_above_total_returns_all(self):
        code, out, err = run_cli([
            "search", "--keyword", "餐", "--limit", "5", "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["count"], 3)
        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["limit"], 5)
        self.assertEqual(payload["returned"], 3)
        self.assertIs(payload["truncated"], False)
        self.assertEqual(len(payload["list"]), 3)

    def test_search_limit_zero_returns_all(self):
        code, out, err = run_cli([
            "search", "--keyword", "餐", "--limit", "0", "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["count"], 3)
        self.assertEqual(payload["total"], 3)
        self.assertIsNone(payload["limit"])
        self.assertEqual(payload["returned"], 3)
        self.assertIs(payload["truncated"], False)
        self.assertEqual(len(payload["list"]), 3)

    def test_search_no_matches_returns_empty_metadata(self):
        code, out, err = run_cli([
            "search", "--keyword", "不存在", "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["count"], 0)
        self.assertEqual(payload["total"], 0)
        self.assertEqual(payload["returned"], 0)
        self.assertIs(payload["truncated"], False)
        self.assertEqual(payload["list"], [])

    def test_search_limit_human_output_reports_display_count(self):
        code, out, err = run_cli([
            "search", "--keyword", "餐", "--limit", "2"])
        self.assertEqual(code, 0, err)
        self.assertIn("命中 3 笔（显示前 2 笔）：", out)
        self.assertEqual(out.count("ID "), 2)

    def test_search_limit_rejects_invalid_values(self):
        for value in ("-1", "not-a-number"):
            with self.subTest(value=value):
                code, out, err = run_cli_parse_error([
                    "search", "--keyword", "餐", "--limit", value])
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("必须是非负整数", err)

    def test_saving_create(self):
        code, out, _ = run_cli(["saving-create", "--name", "旅行基金",
                                "--total", "3000", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["id"], "sp9")
        self.assertTrue(payload["verified"])

    def test_saving_create_fixed_amount(self):
        code, out, _ = run_cli(["saving-create", "--name", "月存",
                                "--mode", "fixedAmount", "--amount", "100",
                                "--frequency", "month", "--period", "12",
                                "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["id"], "sp9")

    def test_saving_deposit_unverified_message(self):
        result = {"plan_id": "sp1", "amount": "100.00", "verified": False,
                  "confirmed": True, "error": "回拉缺少 transactions"}
        with mock.patch.object(StubClient, "saving_deposit", return_value=result, create=True):
            code, out, _ = run_cli([
                "--yes", "saving-deposit", "--id", "sp1", "--money", "100"])
        self.assertEqual(code, 0)
        self.assertNotIn("核验通过", out)
        self.assertIn("未能核验", out)
        self.assertIn("勿直接重试", out)

    def test_saving_cancel_deposit_unverified_message(self):
        result = {"deposit_id": "d1", "verified": False,
                  "confirmed": True, "error": "回拉仍存在记录"}
        with mock.patch.object(StubClient, "saving_cancel_deposit",
                               return_value=result, create=True):
            code, out, _ = run_cli([
                "--yes", "saving-cancel-deposit", "--id", "d1"])
        self.assertEqual(code, 0)
        self.assertNotIn("核验通过", out)
        self.assertIn("未能核验", out)

    def test_saving_delete_verified_message(self):
        code, out, _ = run_cli(["--yes", "saving-delete", "--id", "sp1"])
        self.assertEqual(code, 0)
        self.assertIn("已删除存钱计划并核验通过：sp1", out)

    def test_saving_delete_unverified_message(self):
        result = {"plan_id": "sp1", "deleted": True, "verified": False,
                  "status": "delete_accepted_unverified",
                  "error": "回拉仍能查到计划"}
        with mock.patch.object(StubClient, "delete_saving_plan",
                               return_value=result):
            code, out, _ = run_cli(["--yes", "saving-delete", "--id", "sp1"])
        self.assertEqual(code, 0)
        self.assertIn("删除已提交但未确认：计划 sp1", out)
        self.assertIn("状态 delete_accepted_unverified", out)
        self.assertIn("请先核查，勿直接重试", out)
        self.assertIn("回拉仍能查到计划", out)
        self.assertNotIn("核验通过", out)

    def test_saving_delete_missing_or_none_verified_is_unverified(self):
        for marker in ("missing", None):
            with self.subTest(verified=marker):
                result = {"plan_id": "sp1", "deleted": True,
                          "status": "delete_accepted_unverified"}
                if marker != "missing":
                    result["verified"] = marker
                with mock.patch.object(StubClient, "delete_saving_plan",
                                       return_value=result):
                    code, out, _ = run_cli([
                        "--yes", "saving-delete", "--id", "sp1"])
                self.assertEqual(code, 0)
                self.assertIn("删除已提交但未确认：计划 sp1", out)
                self.assertIn("状态 delete_accepted_unverified", out)
                self.assertNotIn("核验通过", out)

    def test_saving_delete_confirmation_shows_delete_bills_scope(self):
        with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
            code, out, err = run_cli(["--confirm", 
                "saving-delete", "--id", "sp1", "--delete-bills", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("delete_bills", err)
        self.assertIn("关联账单", err)
        self.assertIn("不可恢复", err)

    def test_savings_human_output_uses_planid_priority(self):
        plans = [{"planid": "sp-planid", "id": "sp-id", "planId": "sp-camel",
                  "name": "旅行"}]
        with mock.patch.object(
                StubClient, "list_saving_plans", return_value=plans, create=True):
            code, out, err = run_cli(["savings"])
        self.assertEqual(code, 0, err)
        self.assertIn("旅行｜sp-planid", out)

    def test_installment_create(self):
        code, out, _ = run_cli(["installment-create", "--asset", "a1",
                                "--money", "120", "--category", "餐饮",
                                "--count", "12", "--start", "2027-01-01",
                                "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["id"], "in9")
        self.assertTrue(payload["verified"])

    def test_installment_prepay_unverified_message(self):
        code, out, _ = run_cli([
            "--yes", "installment-prepay", "--payload", '{"id":"in1","money":"100"}'])
        self.assertEqual(code, 0)
        self.assertIn("无法回拉核验", out)
        self.assertIn("App", out)

    def test_installment_prepay_confirmation_shows_payload(self):
        with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
            code, out, err = run_cli(["--confirm", 
                "installment-prepay", "--payload",
                '{"id":"in1","money":"100"}'])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn('\\"id\\":\\"in1\\"', err)

    def test_legacy_import_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bills.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("date,type,money,category,remark,currency,base_money,book\n"
                         "2026-11-01,支出,1.00,餐饮,导入,,,\n")
            with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
                code, out, err = run_cli(["--confirm", "import", "--file", path])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("CONFIRM_REQUIRED", err)

    def test_legacy_import_streams_rows_with_safe_reader(self):
        StubClient.last_bulk_import = None
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bills.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("date,type,money,category,remark,currency,base_money,book\n"
                         "2026-11-01,支出,1.00,餐饮,第一笔,,,\n"
                         "2026-11-02,收入,2.00,工资,第二笔,,,\n")
            code, out, err = run_cli(["--yes", "import", "--file", path, "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["count"], 2)
        self.assertEqual([r["money"] for r in StubClient.last_bulk_import],
                         ["1.00", "2.00"])

    def test_limited_text_reader_rejects_growth_past_budget(self):
        reader = cli._LimitedTextReader(io.StringIO("abcdef\n"), 3)
        with self.assertRaises(QianjiError) as ctx:
            reader.readline()
        self.assertEqual(ctx.exception.code, "IMPORT_TOO_LARGE")

    def test_legacy_import_rejects_symlink(self):
        StubClient.last_bulk_import = None
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "target.csv")
            link = os.path.join(td, "link.csv")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("date,type,money,category,remark,currency,base_money,book\n"
                         "2026-11-01,支出,1.00,餐饮,导入,,,\n")
            os.symlink(target, link)
            code, out, err = run_cli(["--yes", "import", "--file", link])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("IMPORT_FILE_SYMLINK", err)
        self.assertIsNone(StubClient.last_bulk_import)

    def test_budget_set_and_delete(self):
        code, out, _ = run_cli(["budget-set", "--money", "500",
                                "--category", "餐饮", "--month", "2026-11",
                                "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["budgetid"], "b9")
        code, out, _ = run_cli(["--yes", "budget-delete", "--month", "2026-11",
                                "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["deleted"])

    def test_repeat_create_bad_values(self):
        code, _out, err = run_cli(["repeat-create", "--money", "9.99",
                                   "--category", "餐饮", "--type", "month",
                                   "--values", "a,b", "--start", "2027-01-01"])
        self.assertEqual(code, 1)
        self.assertIn("PARAM", err)

    def test_loan_add(self):
        code, out, _ = run_cli(["loan-add", "--name", "张三", "--money", "100",
                                "--direction", "borrow", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["id"], "L2")

    def test_loan_finish(self):
        code, out, _ = run_cli(["--yes", "loan-finish", "--id", "L1", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["finished"])
        self.assertEqual(payload["loan_status"], "1")

    def test_loan_finish_requires_confirmation(self):
        with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
            code, out, err = run_cli(["--confirm", "loan-finish", "--id", "L1", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("CONFIRM_REQUIRED", err)

    def test_installment_delete_unverified_message(self):
        code, out, _ = run_cli(["--yes", "installment-delete", "--id", "in1"])
        self.assertEqual(code, 0)
        self.assertIn("无法回拉核验", out)
        self.assertNotIn("核验通过", out)

    def test_tag_group_id_wins_and_ambiguous_name_rejected(self):
        class TagClient(StubClient):
            def list_tags(self):
                return [{"id": "same", "name": "重名组", "tags": []},
                        {"id": "g2", "name": "重名组", "tags": []}]

        client = TagClient()
        self.assertEqual(cli._resolve_tag_group(client, "same")["id"], "same")
        with self.assertRaises(QianjiError) as ctx:
            cli._resolve_tag_group(client, "重名组")
        self.assertEqual(ctx.exception.code, "TAG_GROUP_AMBIGUOUS")
        self.assertIn("id=same", ctx.exception.message)
        self.assertIn("id=g2", ctx.exception.message)

    def test_asset_delete_finished_loan_fallback(self):
        # 已结清借贷不在资产列表里，asset-delete 应回退借贷列表解析
        code, out, _ = run_cli(["--yes", "asset-delete", "--id", "L1", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["id"], "L1")

    def test_asset_delete_fails_closed_for_resolution_errors(self):
        for error, code_name in (
                (QianjiError("ASSET_AMBIGUOUS", "资产名称不唯一"), "ASSET_AMBIGUOUS"),
                (QianjiError("UPSTREAM_TIMEOUT", "连接超时"), "UPSTREAM_TIMEOUT"),
        ):
            with self.subTest(code=code_name):
                with mock.patch.object(
                        StubClient, "list_assets",
                        side_effect=error), \
                        mock.patch.object(StubClient, "delete_asset") as delete:
                    code, out, err = run_cli([
                        "--yes", "asset-delete", "--id", "同名资产", "--json"])
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn(code_name, err)
                delete.assert_not_called()

    def test_add_and_edit_reject_conflicting_type_flags_before_write(self):
        for argv, method in (
                (["add", "--money", "1", "--category", "餐饮",
                  "--income", "--reimbursable"], "create_bill"),
                (["edit", "--id", "1", "--category", "餐饮",
                  "--income", "--expense"], "update_bill"),
        ):
            with self.subTest(argv=argv):
                with mock.patch.object(
                        StubClient, method, create=True) as write:
                    code, out, err = run_cli_parse_error(argv)
                self.assertEqual(code, 2)
                self.assertNotIn("核验通过", out)
                self.assertNotIn("Traceback", err)
                write.assert_not_called()

    def test_add_and_edit_function_guards_conflicting_flags(self):
        client = StubClient()
        with self.assertRaises(QianjiError) as add_error:
            cli.cmd_add(client, mock.Mock(income=True, reimbursable=True))
        self.assertEqual(add_error.exception.code, "PARAM")
        with self.assertRaises(QianjiError) as edit_error:
            cli.cmd_edit(client, mock.Mock(income=True, expense=True))
        self.assertEqual(edit_error.exception.code, "PARAM")

    def test_json_errors_include_machine_readable_details(self):
        error = QianjiError(
            "WRITE_PARTIAL_UNCONFIRMED", "部分写入",
            accepted_ids=["b1"], missing_ids=["b2"], retryable=False)
        with mock.patch.object(StubClient, "create_bill", side_effect=error, create=True):
            code, out, err = run_cli([
                "add", "--money", "1", "--category", "餐饮", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        payload = json.loads(err)
        self.assertEqual(payload["error"]["code"], "WRITE_PARTIAL_UNCONFIRMED")
        self.assertEqual(payload["error"]["accepted_ids"], ["b1"])
        self.assertFalse(payload["error"]["retryable"])

    def test_month_range(self):
        self.assertEqual(cli.month_range("2026-11"), ("2026-11-01", "2026-11-30"))
        self.assertEqual(cli.month_range("2024-02"), ("2024-02-01", "2024-02-29"))
        with self.assertRaises(QianjiError):
            cli.month_range("2026-13")

    def test_category_add_mentions_app_sync_delay(self):
        # 建分类成功后要提示 App 侧的 30 分钟节流，避免用户以为没建上
        code, out, _ = run_cli(["category-add", "--name", "下午茶"])
        self.assertEqual(code, 0)
        self.assertIn("已创建支出分类", out)
        self.assertIn("30 分钟", out)
        self.assertIn("分类管理页下拉刷新", out)

    def test_card_add_default_type(self):
        # 2026-12-04 全量实测：card-add 缺省 --type 时旧版传字符串 "0"，
        # client 只认 int 或命名类型，必报 PARAM。修复后缺省应为 int 0。
        code, out, _ = run_cli_stdin(
            ["card-add", "--cardno-stdin", "--json"], CARDNO + "\n")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["type"], 0)

    def test_card_add_numeric_string_type(self):
        code, out, _ = run_cli_stdin(
            ["card-add", "--cardno-stdin", "--type", "2", "--json"],
            CARDNO + "\n")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["type"], 2)

    def test_card_add_named_type_passthrough(self):
        code, out, _ = run_cli_stdin(
            ["card-add", "--cardno-stdin", "--type", "credit", "--json"],
            CARDNO + "\n")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["type"], "credit")

    def test_card_client_errors_redact_full_card_number(self):
        for method, argv in (
                ("create_user_card",
                 ["card-add", "--cardno-stdin", "--json"]),
                ("update_user_card",
                 ["card-edit", "--id", "c1", "--cardno-stdin", "--json"]),
        ):
            with self.subTest(method=method):
                error = QianjiError(
                    "CARD_INVALID", f"卡号无效: {CARDNO}")
                with mock.patch.object(StubClient, method, side_effect=error):
                    code, out, err = run_cli_stdin(argv, CARDNO + "\n")
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertNotIn(CARDNO, err)
                self.assertIn(MASKED_CARDNO, err)

        error = QianjiError("CARD_INVALID", f"已有卡号无效: {CARDNO}")
        with mock.patch.object(StubClient, "update_user_card", side_effect=error):
            code, out, err = run_cli(["card-edit", "--id", "c1", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertNotIn(CARDNO, err)
        self.assertIn(MASKED_CARDNO, err)

    def test_card_number_argv_is_rejected(self):
        for argv in (
                ["card-add", "--cardno", CARDNO, "--json"],
                ["card-add", "--cardno=" + CARDNO, "--json"],
                ["card-add", "--cardno-stdin=" + CARDNO, "--json"],
                ["card-add", "--cardno-stdin", CARDNO, "--json"],
        ):
            with self.subTest(argv=argv):
                code, out, err = run_cli_parse_error(argv)
                self.assertEqual(code, 2)
                self.assertNotIn(CARDNO, out + err)
                self.assertIn("--cardno-stdin", err)

    def test_card_edit_number_argv_is_rejected(self):
        code, out, err = run_cli_parse_error(
            ["card-edit", "--id", "c1", "--cardno", CARDNO, "--json"])
        self.assertEqual(code, 2)
        self.assertNotIn(CARDNO, out + err)

    def test_parser_errors_redact_card_shaped_unknown_values(self):
        code, out, err = run_cli_parse_error(
            ["card-add", "--cardn", CARDNO, "--json"])
        self.assertEqual(code, 2)
        self.assertNotIn(CARDNO, out + err)
        self.assertIn(MASKED_CARDNO, err)

    def test_card_add_requires_stdin_or_tty(self):
        with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
            code, out, err = run_cli(["card-add", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--cardno-stdin", err)

    def test_card_add_show_sensitive_rejects_non_tty_json(self):
        with mock.patch.object(cli, "_is_interactive", return_value=False):
            code, out, err = run_cli_stdin(
                ["card-add", "--cardno-stdin", "--json", "--show-sensitive"],
                CARDNO + "\n")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("SENSITIVE_TTY_REQUIRED", err)
        self.assertNotIn(CARDNO, err)

    def test_cards_mask_cardno_by_default(self):
        code, out, _ = run_cli(["cards", "--json"])
        self.assertEqual(code, 0)
        card = json.loads(out)["cards"][0]
        self.assertEqual(card["cardno"], MASKED_CARDNO)
        self.assertNotIn(CARDNO, out)
        self.assertFalse(StubClient.last_include_sensitive)

    def test_cards_show_sensitive(self):
        with mock.patch.object(cli, "_is_interactive", return_value=True), \
                mock.patch("builtins.input", return_value="y"):
            code, out, _ = run_cli(["cards", "--json", "--show-sensitive"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["cards"][0]["cardno"], CARDNO)
        self.assertTrue(StubClient.last_include_sensitive)

    def test_cards_show_sensitive_rejects_non_tty(self):
        with mock.patch.object(cli, "_is_interactive", return_value=False):
            code, out, err = run_cli(["cards", "--json", "--show-sensitive"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("SENSITIVE_TTY_REQUIRED", err)
        self.assertNotIn(CARDNO, err)

    def test_cards_show_sensitive_requires_confirmation(self):
        with mock.patch.object(cli, "_is_interactive", return_value=True), \
                mock.patch("builtins.input", return_value="n"):
            code, out, err = run_cli(["cards", "--json", "--show-sensitive"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("SENSITIVE_DECLINED", err)
        self.assertNotIn(CARDNO, err)

    def test_cards_mask_dict_response_shape(self):
        rows = {"list": [{"id": "c1", "cardno": CARDNO}]}
        masked = cli._cards_for_output(rows, False)
        self.assertEqual(masked["list"][0]["cardno"], MASKED_CARDNO)
        self.assertNotIn(CARDNO, json.dumps(masked))

    def test_card_add_masks_cardno_by_default(self):
        code, out, _ = run_cli_stdin(
            ["card-add", "--cardno-stdin", "--json"], CARDNO + "\n")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["cardno"], MASKED_CARDNO)
        self.assertNotIn(CARDNO, out)
        self.assertFalse(StubClient.last_include_sensitive)

    def test_card_add_show_sensitive(self):
        with mock.patch.object(cli, "_is_interactive", return_value=True), \
                mock.patch("builtins.input", return_value="y"):
            code, out, _ = run_cli_stdin(
                ["card-add", "--cardno-stdin", "--json", "--show-sensitive"],
                CARDNO + "\n")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["cardno"], CARDNO)
        self.assertTrue(StubClient.last_include_sensitive)

    def test_card_edit_masks_cardno_by_default(self):
        code, out, _ = run_cli_stdin(
            ["card-edit", "--id", "c1", "--cardno-stdin", "--json"],
            CARDNO + "\n")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["cardno"], MASKED_CARDNO)
        self.assertNotIn(CARDNO, out)
        self.assertFalse(StubClient.last_include_sensitive)

    def test_card_edit_show_sensitive(self):
        with mock.patch.object(cli, "_is_interactive", return_value=True), \
                mock.patch("builtins.input", return_value="y"):
            code, out, _ = run_cli_stdin(
                ["card-edit", "--id", "c1", "--cardno-stdin", "--json",
                 "--show-sensitive"], CARDNO + "\n")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["cardno"], CARDNO)
        self.assertTrue(StubClient.last_include_sensitive)

    def test_book_invite_code_is_masked_by_default(self):
        code, out, err = run_cli(
            ["--yes", "book-invite-code", "--book", "主账本", "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertNotIn(INVITE_CODE, out)
        self.assertIn("*", payload["v"])

    def test_book_invite_code_show_sensitive_requires_tty(self):
        with mock.patch.object(cli, "_is_interactive", return_value=False):
            code, out, err = run_cli(
                ["--yes", "book-invite-code", "--book", "主账本", "--json",
                 "--show-sensitive"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("SENSITIVE_TTY_REQUIRED", err)
        self.assertNotIn(INVITE_CODE, err)

    def test_book_invite_code_can_reveal_after_confirmation(self):
        with mock.patch.object(cli, "_is_interactive", return_value=True), \
                mock.patch("builtins.input", return_value="y"):
            code, out, err = run_cli(
                ["--yes", "book-invite-code", "--book", "主账本", "--json",
                 "--show-sensitive"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["v"], INVITE_CODE)

    def test_abbreviated_code_option_does_not_echo_invite(self):
        code, out, err = run_cli_parse_error(
            ["book-info-by-code", "--co", INVITE_CODE, "--json"])
        self.assertEqual(code, 2)
        self.assertNotIn(INVITE_CODE, out + err)
        self.assertIn("--code-stdin", err)

    def test_book_info_code_argv_is_rejected(self):
        for argv in (
                ["book-info-by-code", "--code", INVITE_CODE, "--json"],
                ["book-info-by-code", "--code=" + INVITE_CODE, "--json"],
                ["book-info-by-code", "--code-stdin=" + INVITE_CODE, "--json"],
                ["book-info-by-code", "--code-stdin", INVITE_CODE, "--json"],
                ["book-info-by-code", "--cod", INVITE_CODE, "--json"],
        ):
            with self.subTest(argv=argv):
                code, out, err = run_cli_parse_error(argv)
                self.assertEqual(code, 2)
                self.assertNotIn(INVITE_CODE, out + err)
                self.assertIn("--code-stdin", err)

    def test_book_info_code_requires_stdin_flag_without_tty(self):
        with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
            code, out, err = run_cli(
                ["--yes", "book-info-by-code", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("CODE_INPUT_REQUIRED", err)

    def test_short_invite_codes_are_fully_masked(self):
        masked = cli._mask_secret("ABC123")
        self.assertNotIn("A", masked)
        self.assertNotIn("1", masked)
        self.assertEqual(masked, "******")

    def test_book_info_code_stdin_redacts_echo(self):
        code, out, err = run_cli_stdin(
            ["--yes", "book-info-by-code", "--code-stdin", "--json"],
            INVITE_CODE + "\n")
        self.assertEqual(code, 0, err)
        self.assertNotIn(INVITE_CODE, out)
        self.assertEqual(json.loads(out)["code_echo"], cli._mask_secret(INVITE_CODE))
        self.assertEqual(StubClient.last_invite_code, INVITE_CODE)

    def test_invite_commands_require_confirmation_without_yes(self):
        with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
            code, out, err = run_cli(
                ["--confirm", "book-invite-code", "--book", "主账本", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("CONFIRM_REQUIRED", err)

    def test_category_add_multiple_mentions_app_sync_delay(self):
        code, out, _ = run_cli(["category-add-multiple",
                                "--names", "下午茶,夜宵"])
        self.assertEqual(code, 0)
        self.assertIn("已批量创建", out)
        self.assertIn("30 分钟", out)

    def test_category_add_multiple_structured_partial_result(self):
        result = {
            "created": [{"id": "99", "name": "下午茶", "verified": True}],
            "missing": [{"name": "夜宵", "reason": "未回拉"}],
            "requested": 2,
            "verified": False,
            "status": "batch_partial",
        }
        with mock.patch.object(StubClient, "create_categories", return_value=result):
            code, out, _ = run_cli(["category-add-multiple",
                                    "--names", "下午茶,夜宵", "--json"])
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "batch_partial")
        self.assertFalse(payload["verified"])
        self.assertEqual(payload["created"][0]["name"], "下午茶")
        self.assertEqual(payload["missing"][0]["name"], "夜宵")


class SubcatStubClient(StubClient):
    """sync 只回父分类，全量目录里才有子分类「早餐」，且有一笔账挂在它下面。"""

    SUBCAT = {"id": "12", "bookid": "-1", "parentid": "10", "name": "早餐",
              "type": 0, "level": 2}

    def sync_pull_all(self, bookid="-1"):
        result = super().sync_pull_all(bookid)
        result["bills"] = result["bills"] + [
            {"id": "9", "bookid": "-1", "cateid": "12", "type": 0,
             "money": "8.00", "time": TS_NOV, "desc": "豆浆"}]
        return result

    def list_categories(self, bookid="-1"):
        cats = super().list_categories(bookid=None)
        cats = [cats[0], dict(self.SUBCAT), cats[1]]  # 树序：父后紧跟子
        if bookid is None:
            return cats
        return [c for c in cats if str(c["bookid"]) in (str(bookid), "-1")]


def run_cli_sub(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv, client_factory=lambda: SubcatStubClient())
    return code, out.getvalue(), err.getvalue()


class SubcategoryListingTest(unittest.TestCase):
    def test_categories_shows_subcategory_from_directory(self):
        code, out, _ = run_cli_sub(["categories"])
        self.assertEqual(code, 0)
        self.assertIn("分类 3 个", out)
        self.assertIn("  早餐（id=12）", out)  # 二级缩进
        self.assertLess(out.index("餐饮"), out.index("早餐"))
        self.assertLess(out.index("早餐"), out.index("工资"))

    def test_categories_json_level2(self):
        code, out, _ = run_cli_sub(["categories", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["count"], 3)
        sub = next(c for c in payload["list"] if c["name"] == "早餐")
        self.assertEqual(sub["level"], 2)
        self.assertEqual(sub["parentid"], "10")

    def test_bills_resolve_subcategory_name(self):
        code, out, _ = run_cli_sub(["bills", "--month", "2026-11", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        item = next(b for b in payload["list"] if b["id"] == "9")
        self.assertEqual(item["category_name"], "早餐")


class CliImportUpgradeTest(unittest.TestCase):
    """v0.9.0：import-template / import-delete-pack 的 CLI 表面。"""

    def test_import_template_to_file(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tpl.csv")
            code, out, _ = run_cli(["import-template", "--out", path])
            self.assertEqual(code, 0)
            self.assertIn("官方导入模板已保存到", out)
            with open(path, encoding="utf-8-sig") as fh:
                text = fh.read()
            self.assertTrue(text.startswith("时间,分类,二级分类"))
            self.assertIn("账单图片", text)

    def test_import_template_stdout(self):
        code, out, err = run_cli(["import-template", "--raw"])
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("时间,分类,二级分类"))

    def test_import_template_stdout_requires_raw(self):
        code, out, err = run_cli(["import-template"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("IMPORT_TEMPLATE_OUTPUT_REQUIRED", err)

    def test_import_template_raw_strips_terminal_controls(self):
        class UnsafeTemplate(StubClient):
            def download_import_template(self):
                out = super().download_import_template()
                out["csv_text"] = (
                    "时间,分类\n\x1b]52;c;ZXhpbA==\x07\x9b31m"
                    "bad\x00\rvalue\n")
                return out

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["import-template", "--raw"],
                            client_factory=lambda: UnsafeTemplate())
        rendered = out.getvalue()
        self.assertEqual(code, 0, err.getvalue())
        for control in ("\x1b", "\x07", "\x9b", "\x00", "\r"):
            self.assertNotIn(control, rendered)
        self.assertIn("bad", rendered)

    def test_import_template_json_is_safe_json(self):
        code, out, err = run_cli(["import-template", "--json"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertIn("csv_text", payload)

    def test_import_file_unverified_message(self):
        result = {"pack_id": "p1", "bill_ids": ["b1"], "verified": False,
                  "confirmed": True, "status": "confirmed_unverified",
                  "error": "回拉数量不一致", "format": "legacy7", "pt": 77,
                  "platform": "模板导入"}
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bills.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("日期,类型,金额,分类,子分类,账户,备注\n"
                         "2026-11-01,支出,1.00,餐饮,,,导入\n")
            with mock.patch.object(StubClient, "import_template_file",
                                   return_value=result):
                code, out, _ = run_cli([
                    "--yes", "import-file", "--file", path, "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertFalse(payload["verified"])
        self.assertEqual(payload["status"], "confirmed_unverified")

    def test_import_delete_pack_unverified_message(self):
        result = {"pack_id": "p1", "deleted": False, "verified": False,
                  "status": "delete_accepted_unverified",
                  "error": "删包后仍能查到关联账单",
                  "warning": StubClient.DELETE_PACK_WARNING}
        with mock.patch.object(StubClient, "import_delete_pack",
                               return_value=result):
            code, out, _ = run_cli([
                "--yes", "import-delete-pack", "--id", "p1"])
        self.assertEqual(code, 0)
        self.assertNotIn("核验通过", out)
        self.assertIn("未能核验", out)
        self.assertIn("勿直接重试", out)

    def test_import_delete_pack_warns(self):
        code, out, err = run_cli(["--yes", "import-delete-pack", "--id", "p9", "--json"])
        self.assertEqual(code, 0)
        # 执行前警告走 stderr，不污染 --json 的 stdout
        self.assertIn("连带删除", err)
        payload = json.loads(out)
        self.assertTrue(payload["deleted"])
        self.assertIn("连带删除", payload["warning"])

    def test_import_file_accepts_known_csv_with_arbitrary_name(self):
        StubClient.last_import_call = None
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "alipay-export-2026.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("日期,类型,金额,分类,子分类,账户,备注\n"
                         "2026-12-03 10:00:00,支出,1.00,三餐,,现金,导入\n")
            code, out, _ = run_cli(["--yes", "import-file", "--file", path,
                                    "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["pack_id"], "p1")
        self.assertEqual(StubClient.last_import_call["filename"],
                         "alipay-export-2026.txt")

    def test_import_file_rejects_unknown_before_upload(self):
        StubClient.last_import_call = None
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "unknown.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("foo,bar\n1,2\n")
            code, out, err = run_cli(["--yes", "import-file", "--file", path])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("IMPORT_FORMAT", err)
        self.assertIsNone(StubClient.last_import_call)

    def test_import_file_rejects_symlink(self):
        StubClient.last_import_call = None
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "target.csv")
            link = os.path.join(td, "link.csv")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("日期,类型,金额,分类,子分类,账户,备注\n"
                         "2026-12-03 10:00:00,支出,1.00,三餐,,现金,导入\n")
            os.symlink(target, link)
            code, _, err = run_cli(["--yes", "import-file", "--file", link])
        self.assertEqual(code, 1)
        self.assertIn("IMPORT_FILE_SYMLINK", err)
        self.assertIsNone(StubClient.last_import_call)

    def test_import_file_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bill.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("日期,类型,金额,分类,子分类,账户,备注\n"
                         "2026-12-03 10:00:00,支出,1.00,三餐,,现金,导入\n")
            with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
                code, out, err = run_cli(["--confirm", "import-file", "--file", path])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("CONFIRM_REQUIRED", err)

    def test_import_file_confirmation_shows_target_and_upload_warning(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "alipay-export-2026.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("日期,类型,金额,分类,子分类,账户,备注\n"
                         "2026-12-03 10:00:00,支出,1.00,三餐,,现金,导入\n")
            with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
                code, out, err = run_cli(["--confirm", 
                    "import-file", "--file", path, "--asset", "现金",
                    "--pt", "支付宝"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("alipay-export-2026.txt", err)
        self.assertIn("现金", err)
        self.assertIn("支付宝", err)
        self.assertIn("七牛", err)

    def test_import_confirmation_shows_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bills.csv")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("date,type,money,category\n"
                         "2026-11-01,支出,1.00,餐饮\n")
            with mock.patch.object(cli.sys.stdin, "isatty", return_value=False):
                code, _, err = run_cli(["--confirm", "import", "--file", path])
        self.assertEqual(code, 1)
        self.assertIn("bills.csv", err)

    def test_import_template_rejects_symlink_output(self):
        with tempfile.TemporaryDirectory() as td:
            target = os.path.join(td, "target.csv")
            link = os.path.join(td, "link.csv")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("unchanged")
            os.symlink(target, link)
            code, _, err = run_cli(["import-template", "--out", link])
            with open(target, encoding="utf-8") as fh:
                unchanged = fh.read()
        self.assertEqual(code, 1)
        self.assertIn("OUTPUT_SYMLINK", err)
        self.assertEqual(unchanged, "unchanged")


if __name__ == "__main__":
    unittest.main()
