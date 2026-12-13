#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地统计（无独立统计 API）：按账单类型、退款关联与分类层级确定口径。
- type 0 支出 / 1 收入计入普通收支
- type 20 退款：按退款发生期间抵扣原账单分类支出（找不到原单时单列为未关联退款）
- type 2 转账 / 3 信用卡还款 / 5 报销 / 其他：单列，不计入普通收支
- 分类汇总跟随父分类归并到一级分类
金额用 Decimal，字符串进出，绝不用 float。
"""
from decimal import Decimal
import datetime
import re

TZ = datetime.timezone(datetime.timedelta(hours=8))  # Asia/Shanghai

TYPE_LABELS = {0: "支出", 1: "收入", 2: "转账", 3: "信用卡还款", 5: "报销相关", 20: "退款"}


def bill_date(ts_seconds: int) -> str:
    return datetime.datetime.fromtimestamp(int(ts_seconds), tz=TZ).strftime("%Y-%m-%d")


def validate_date_range(date_from=None, date_to=None):
    """Validate strict YYYY-MM-DD bounds and return their canonical forms."""
    parsed = []
    for label, value in (("from", date_from), ("to", date_to)):
        if value is None:
            parsed.append(None)
            continue
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(f"{label} 必须是 YYYY-MM-DD 格式的真实日期")
        try:
            normalized = datetime.date.fromisoformat(value).isoformat()
        except ValueError as exc:
            raise ValueError(
                f"{label} 必须是 YYYY-MM-DD 格式的真实日期") from exc
        parsed.append(normalized)
    if parsed[0] is not None and parsed[1] is not None and parsed[0] > parsed[1]:
        raise ValueError("from 不能晚于 to")
    return parsed[0], parsed[1]


def _root_category(bill, categories_by_key, bills_by_id):
    source = bill
    if bill.get("type") == 20:
        ref = (bill.get("extra") or {}).get("refundsid") if isinstance(bill.get("extra"), dict) else None
        if ref is not None and str(ref) in bills_by_id:
            source = bills_by_id[str(ref)]
    cate = categories_by_key.get((str(source.get("bookid")), str(source.get("cateid")))) \
        or categories_by_key.get(("*", str(source.get("cateid"))))
    visited = set()
    while cate and str(cate.get("parentid")) != "-1" and cate["id"] not in visited:
        visited.add(cate["id"])
        parent = categories_by_key.get((str(cate.get("bookid")), str(cate.get("parentid")))) \
            or categories_by_key.get(("*", str(cate.get("parentid"))))
        if not parent:
            break
        cate = parent
    if cate:
        return {
            "bookid": str(cate.get("bookid", source.get("bookid", "-1"))),
            "id": str(cate["id"]),
            "name": cate.get("name", "未分类"),
        }
    return {
        "bookid": str(source.get("bookid", "-1")),
        "id": str(source.get("cateid", "-1")),
        "name": "未分类",
    }


def _category_names(categories):
    """分类名索引：以 (bookid, id) 为键，禁止跨账本同 ID 互相覆盖。"""
    return {
        (str(c.get("bookid", "-1")), str(c.get("id"))): c.get("name", "")
        for c in categories
    }


def _category_name(names, bookid, cateid):
    key = (str(bookid), str(cateid))
    return names.get(key, names.get(("-1", str(cateid)), ""))


def search_bills_local(bills, categories, keyword, bookid=None,
                       date_from=None, date_to=None):
    """纯本地关键词搜索：不区分大小写，匹配备注、账单描述与分类名。

    返回按时间升序的账单列表（每项带 date 与 category_name）。
    """
    if not keyword or not str(keyword).strip():
        raise ValueError("关键词不能为空")
    kw = str(keyword).strip().lower()
    names = _category_names(categories)
    out = []
    for b in bills:
        if bookid is not None and str(b.get("bookid")) != str(bookid):
            continue
        d = bill_date(b["time"])
        if date_from and d < date_from:
            continue
        if date_to and d > date_to:
            continue
        cate_name = _category_name(
            names, b.get("bookid"), b.get("cateid"))
        haystack = " ".join(
            str(b.get(k) or "") for k in ("remark", "desc", "descinfo")
        ).lower()
        if kw in haystack or kw in cate_name.lower():
            item = dict(b)
            item["date"] = d
            item["category_name"] = cate_name
            out.append(item)
    out.sort(key=lambda x: (x["time"], x["id"]))
    return out


def _csv_safe_text(value):
    """防 CSV 公式注入：危险前缀即使前面有空白/换行也转义。"""
    text = "" if value is None else str(value)
    probe = text.lstrip()
    if probe.startswith(("=", "+", "-", "@")) or text.startswith(
            ("\t", "\r", "\n")):
        return "'" + text
    return text


def _csv_decimal_text(value, field):
    """金额列必须先通过 Decimal 校验，再写规范化十进制文本。"""
    try:
        number = Decimal(str(value))
    except Exception as exc:
        raise ValueError(f"{field} 不是有效金额：{value!r}") from exc
    if not number.is_finite():
        raise ValueError(f"{field} 不是有限金额：{value!r}")
    return format(number, "f")


def _csv_numeric_or_safe_text(value):
    """ID/账本键等结构化文本：数值原样规范化，非数值走公式防护。"""
    text = "" if value is None else str(value)
    try:
        number = Decimal(text.strip())
        if number.is_finite():
            return text
    except Exception:
        pass
    return _csv_safe_text(text)


def bills_to_csv(bills, categories):
    """纯本地 CSV 导出：返回 CSV 文本（UTF-8 友好，首行表头）。

    列与 `qianji import` 的导入格式对齐（date/type/money/category/remark/
    currency/book），另带 id 与本位币金额列，便于核对与再导入。
    用户可控文本列做公式注入转义；金额/ID 等结构化列不改变原值。
    """
    import csv
    import io

    names = _category_names(categories)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["id", "date", "type", "money", "base_money",
                     "category", "category_id", "remark", "currency",
                     "source_money", "bookid"])
    type_words = {0: "支出", 1: "收入", 5: "待报销"}
    rows = sorted(bills, key=lambda x: (x["time"], x["id"]))
    for b in rows:
        extra = b.get("extra") if isinstance(b.get("extra"), dict) else {}
        curr = extra.get("curr") if isinstance(extra, dict) else None
        writer.writerow([
            _csv_numeric_or_safe_text(b["id"]), bill_date(b["time"]),
            _csv_numeric_or_safe_text(
                type_words.get(b.get("type"), str(b.get("type")))),
            _csv_decimal_text(b["money"], "money"),
            _csv_decimal_text(b["money"], "base_money"),
            _csv_safe_text(_category_name(
                names, b.get("bookid"), b.get("cateid"))),
            _csv_numeric_or_safe_text(b.get("cateid", "")),
            _csv_safe_text(b.get("remark", "")),
            _csv_safe_text((curr or {}).get("ss", "") if curr else ""),
            (_csv_decimal_text(curr.get("sv"), "source_money")
             if curr and curr.get("sv") not in (None, "") else ""),
            _csv_numeric_or_safe_text(b.get("bookid", "")),
        ])
    return buf.getvalue()


def find_duplicates_local(bills, bookid=None):
    """纯本地重复账单检测：同账本、同日、同类型、同金额、同分类、同备注
    视为一组重复候选。返回组列表（每组含 count 与 bills 明细）。"""
    groups = {}
    for b in bills:
        if bookid is not None and str(b.get("bookid")) != str(bookid):
            continue
        key = (
            str(b.get("bookid")), bill_date(b["time"]), b.get("type"),
            str(b["money"]), str(b.get("cateid")),
            str(b.get("remark") or "").strip(),
        )
        groups.setdefault(key, []).append(b)
    out = []
    for key, members in groups.items():
        if len(members) < 2:
            continue
        members = sorted(members, key=lambda x: (x["time"], x["id"]))
        out.append({
            "bookid": key[0], "date": key[1], "type": key[2],
            "money": key[3], "cateid": key[4], "remark": key[5],
            "count": len(members),
            "ids": [m["id"] for m in members],
            "bills": members,
        })
    out.sort(key=lambda g: (g["date"], g["money"]))
    return out


def compute_stats(bills, categories, date_from=None, date_to=None, bookid=None):
    """date_from/date_to 为 YYYY-MM-DD（含两端），按账单发生日期过滤。"""
    date_from, date_to = validate_date_range(date_from, date_to)
    cats_by_key = {}
    for c in categories:
        cats_by_key[(str(c.get("bookid")), str(c.get("id")))] = c
        if str(c.get("bookid")) == "-1":
            cats_by_key.setdefault(("*", str(c.get("id"))), c)
    bills_by_id = {str(b["id"]): b for b in bills}

    total_expense = Decimal("0")
    total_income = Decimal("0")
    refund_offset = Decimal("0")
    by_category = {}
    by_month = {}
    other = {}  # type -> {"count": int, "money": Decimal}

    selected = []
    for b in bills:
        if bookid is not None and str(b.get("bookid")) != str(bookid):
            continue
        d = bill_date(b["time"])
        if date_from and d < date_from:
            continue
        if date_to and d > date_to:
            continue
        selected.append(b)

    for b in selected:
        money = Decimal(str(b["money"]))
        t = b.get("type")
        month = bill_date(b["time"])[:7]
        m = by_month.setdefault(month, {"expense": Decimal("0"), "income": Decimal("0"), "refund_offset": Decimal("0")})
        if t == 0:
            total_expense += money
            m["expense"] += money
            root = _root_category(b, cats_by_key, bills_by_id)
            category_key = (root["bookid"], root["id"])
            c = by_category.setdefault(category_key, {
                "bookid": root["bookid"], "id": root["id"],
                "name": root["name"], "expense": Decimal("0"),
                "income": Decimal("0")})
            c["expense"] += money
        elif t == 1:
            total_income += money
            m["income"] += money
            root = _root_category(b, cats_by_key, bills_by_id)
            category_key = (root["bookid"], root["id"])
            c = by_category.setdefault(category_key, {
                "bookid": root["bookid"], "id": root["id"],
                "name": root["name"], "expense": Decimal("0"),
                "income": Decimal("0")})
            c["income"] += money
        elif t == 20:
            refund_offset += money
            m["refund_offset"] += money
            root = _root_category(b, cats_by_key, bills_by_id)
            category_key = (root["bookid"], root["id"])
            c = by_category.setdefault(category_key, {
                "bookid": root["bookid"], "id": root["id"],
                "name": root["name"], "expense": Decimal("0"),
                "income": Decimal("0")})
            c["expense"] -= money
        else:
            o = other.setdefault(str(t), {"type": t, "label": TYPE_LABELS.get(t, "未确认类型"), "count": 0, "money": Decimal("0")})
            o["count"] += 1
            o["money"] += money

    def dec(x):
        return format(x, "f")

    return {
        "count": len(selected),
        "totals": {
            "expense": dec(total_expense),
            "income": dec(total_income),
            "refund_offset": dec(refund_offset),
            "net_expense": dec(total_expense - refund_offset),
            "balance": dec(total_income - (total_expense - refund_offset)),
        },
        "by_month": [
            {"month": k, "expense": dec(v["expense"]), "income": dec(v["income"]), "refund_offset": dec(v["refund_offset"])}
            for k, v in sorted(by_month.items())
        ],
        "by_category": [
            {"bookid": v["bookid"], "id": v["id"], "name": v["name"],
             "expense": dec(v["expense"]), "income": dec(v["income"])}
            for v in sorted(by_category.values(), key=lambda x: -x["expense"])
        ],
        "other_types": [
            {"type": v["type"], "label": v["label"], "count": v["count"], "money": dec(v["money"])}
            for v in other.values()
        ],
        "range": {"from": date_from, "to": date_to, "bookid": bookid},
    }
