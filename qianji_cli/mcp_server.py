#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
钱迹 MCP：纯 Python 标准库实现 MCP stdio（JSON-RPC），零第三方依赖。
工具清单见本文件末尾的 TOOLS。MCP 只提供只读工具：默认使用 core 工具集，
设置 QIANJI_MCP_TOOLSET=full 才暴露完整只读工具集。所有写操作、账号隐私和
低层维护类工具仅由 CLI 提供，MCP 永远不列出或执行。

凭证来源链同 CLI（环境变量 → Mac App 登录态 → session.json），客户端为 read_only。未登录时工具返回明确
错误，不会假装空数据。
"""
import json
import math
import os
import re
import sys
import datetime
import unicodedata
from copy import deepcopy

from .client import CATEGORY_SYNC_NOTE, QianjiClient, QianjiError
from .session_store import load_session
from .credentials import resolve_credentials
from .stats import compute_stats, bill_date

PROTOCOL_VERSION = "2024-11-05"
from . import __version__  # noqa: E402

SERVER_INFO = {"name": "qianji-cli-unofficial", "version": __version__, "unofficial": True}


# 兼容旧配置：保留 QIANJI_MCP_READ_ONLY 的解析，但 MCP 已不再提供写模式。
_WRITE_ENABLED_VALUES = {"0", "false", "no", "off"}


def _read_only_mode():
    value = os.environ.get("QIANJI_MCP_READ_ONLY")
    return str(value).strip().lower() not in _WRITE_ENABLED_VALUES


def _toolset_mode():
    value = os.environ.get("QIANJI_MCP_TOOLSET", "core")
    return "full" if str(value).strip().lower() in {"full", "all"} else "core"


def _tool_allowed(name):
    # MCP 永远只读：任何未列入 READ_ONLY_TOOLS 的工具都不可见、不可调用。
    if name in CLI_ONLY_TOOLS or name not in READ_ONLY_TOOLS:
        return False
    if _toolset_mode() != "full" and name not in CORE_TOOLS:
        return False
    return True


# 默认 core 只包含只读工具；完整只读集共 16 个。
CORE_TOOLS = {
    "qianji_status",
    "qianji_books",
    "qianji_bills",
    "qianji_categories",
    "qianji_budget",
    "qianji_stats",
    "qianji_assets",
    "qianji_tags",
    "qianji_currencies",
    "qianji_search_bills",
    "qianji_find_duplicates",
}


READ_ONLY_TOOLS = {
    "qianji_status",
    "qianji_books",
    "qianji_bills",
    "qianji_categories",
    "qianji_budget",
    "qianji_currencies",
    "qianji_assets",
    "qianji_debts",
    "qianji_saving_plans",
    "qianji_repeat_tasks",
    "qianji_installments",
    "qianji_tags",
    "qianji_search_bills",
    "qianji_find_duplicates",
    "qianji_asset_info",
    "qianji_stats",
}


# MCP 已不暴露破坏性工具；保留集合和 handle() 中的确认闸门作为纵深防御，
# 防止以后误把某个破坏性工具重新加入 MCP。
DESTRUCTIVE_TOOLS = set()


def get_client():
    """凭证来源链同 CLI（环境变量 → Mac App 登录态 → session.json）；
    客户端以 read_only=True 构造：任何非只读接口在发送前直接报错。"""
    session, _source = resolve_credentials(session_loader=load_session)
    if session is None:
        raise QianjiError(
            "NOT_LOGGED_IN",
            "未找到钱迹凭证：在 Mac 上登录官方钱迹 App，或设置 QIANJI_UID/QIANJI_TOKEN，"
            "或运行 qianji login（密码只在本机输入）",
        )
    return QianjiClient(session=session, read_only=True)


_UNTRUSTED_TEXT_LIMIT = 500
_ERROR_TEXT_LIMIT = 240
_MAX_RESULT_CHARS = 200_000
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_UNSAFE_UNICODE_CATEGORIES = frozenset(("Cc", "Cf", "Zl", "Zp"))
_SAFE_BILL_FIELDS = (
    "id", "bookid", "cateid", "type", "money", "time", "date",
    "category_name",
)
_SAFE_CATEGORY_FIELDS = (
    "id", "bookid", "parentid", "name", "type", "level",
)
_SAFE_ASSET_FIELDS = (
    "id", "name", "groupname", "groupid", "money", "currency", "status",
    "type", "stype", "sort", "icon", "color",
)
_SAFE_DEBT_FIELDS = (
    "id", "name", "money", "direction", "loan_status", "status",
    "bookid", "currency",
)
_SAFE_TAG_GROUP_FIELDS = ("id", "name")
_SAFE_TAG_FIELDS = ("id", "name", "groupid", "color")
_SAFE_BUDGET_FIELDS = (
    "budgetid", "bookid", "cateid", "flag", "money", "used", "remaining",
    "count", "name", "category_name", "year", "month",
)
_SAFE_SAVING_PLAN_FIELDS = (
    "id", "planid", "planId", "name", "money", "total", "amount",
    "currency", "status", "start", "end", "mode",
)
_SAFE_REPEAT_TASK_FIELDS = (
    "id", "name", "money", "type", "bookid", "cateid", "category_name",
    "start", "end", "repeat", "status", "fromid", "targetid", "count",
    "createtime", "updatetime",
)
_SAFE_CURRENCY_FIELDS = ("symbol", "name", "code", "baseprice")
_SAFE_INSTALLMENT_FIELDS = (
    "id", "name", "money", "total_money", "totalmoney", "count",
    "total_count", "totalcount", "status", "start", "starttime", "end",
    "fee", "cateid", "bookid", "assetid", "type",
)


def _clean_untrusted_text(value, limit=_UNTRUSTED_TEXT_LIMIT):
    """清洗控制/格式字符与代理项并截断用户可控文本。"""
    if value is None:
        return ""
    text = _CONTROL_CHARS.sub(" ", str(value))
    text = "".join(
        " " if unicodedata.category(char) in _UNSAFE_UNICODE_CATEGORIES else char
        for char in text
    )
    # 孤立 surrogate 在 ensure_ascii=False 输出时可能触发编码错误。
    text = text.encode("utf-8", "replace").decode("utf-8").strip()
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _safe_summary(raw, fields, text_fields=(), string_fields=()):
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key in fields:
        if key not in raw or raw[key] is None:
            continue
        value = raw[key]
        if key in text_fields:
            value = _clean_untrusted_text(value)
        elif key in string_fields:
            value = _clean_untrusted_text(value)
        else:
            value = _clean_output_value(value)
        out[key] = value
    return out


def _clean_output_value(value, depth=0):
    """递归清洗白名单值中的字符串，保留数字与布尔类型。"""
    if isinstance(value, str):
        return _clean_untrusted_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth >= 4:
        return _clean_untrusted_text(value)
    if isinstance(value, (list, tuple)):
        return [_clean_output_value(item, depth + 1) for item in value]
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            clean_key = _clean_untrusted_text(key, 80)
            out[clean_key] = _clean_output_value(item, depth + 1)
        return out
    return _clean_untrusted_text(value)


def _mark_untrusted(payload, flag=True):
    payload = dict(payload)
    payload["untrusted_data"] = bool(flag)
    return payload


def _nonnegative_int(value, default=0):
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _page_args(args, default=200):
    limit = int(args.get("limit", default))
    offset = int(args.get("offset", 0))
    # handle() 会先做 schema 校验；这里仍做防御性夹取，便于直接调用工具函数。
    return max(1, min(limit, 1000)), max(0, offset)


_DATE_ARG_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _date_range(args):
    """Validate and normalize MCP date-range arguments as ISO dates."""
    parsed = {}
    for name in ("from", "to"):
        value = args.get(name)
        if value is None:
            parsed[name] = None
            continue
        if not isinstance(value, str) or not _DATE_ARG_RE.fullmatch(value):
            raise QianjiError(
                "PARAM", f"{name} 必须是 YYYY-MM-DD 格式的真实日期")
        try:
            parsed[name] = datetime.date.fromisoformat(value).isoformat()
        except ValueError as exc:
            raise QianjiError(
                "PARAM", f"{name} 必须是 YYYY-MM-DD 格式的真实日期") from exc
    if (parsed["from"] is not None and parsed["to"] is not None
            and parsed["from"] > parsed["to"]):
        raise QianjiError("PARAM", "from 不能晚于 to")
    return parsed["from"], parsed["to"]


def _page_meta(total, returned, offset, limit):
    end = offset + returned
    truncated = end < total
    return {
        "count": total,
        "returned": returned,
        "offset": offset,
        "limit": limit,
        "truncated": truncated,
        "next_offset": end if truncated else None,
    }


def _select_page(items, args, default=200):
    limit, offset = _page_args(args, default=default)
    page = items[offset:offset + limit]
    return page, _page_meta(len(items), len(page), offset, limit)


def _safe_book_summary(book):
    return _safe_summary(
        book, ("bookid", "name", "hidden"),
        text_fields=("name",), string_fields=("bookid",))


def _safe_bill_summary(bill, category_name=None):
    out = _safe_summary(
        bill, _SAFE_BILL_FIELDS,
        string_fields=("id", "bookid", "cateid"))
    if category_name is not None:
        out["category_name"] = _clean_untrusted_text(category_name)
    return out


def _merge_categories(*category_groups):
    """Merge category rows by exact (bookid, category id), later rows win."""
    merged = {}
    for categories in category_groups:
        for category in categories or []:
            if not isinstance(category, dict) or category.get("id") is None:
                continue
            bookid = category.get("bookid")
            key = (str("-1" if bookid is None else bookid),
                   str(category["id"]))
            merged[key] = category
    return list(merged.values())


def _category_name_maps(categories):
    exact = {}
    global_names = {}
    for category in _merge_categories(categories):
        bookid = str(category.get("bookid", "-1"))
        cateid = str(category.get("id"))
        name = _clean_untrusted_text(category.get("name"), 200)
        exact[(bookid, cateid)] = name
        if bookid == "-1":
            global_names[cateid] = name
    return exact, global_names


def _category_name(exact, global_names, bookid, cateid):
    book_key = str("-1" if bookid is None else bookid)
    category_key = str(cateid)
    return exact.get((book_key, category_key),
                     global_names.get(category_key, ""))


def _safe_category_summary(raw):
    return _safe_summary(
        raw, _SAFE_CATEGORY_FIELDS, text_fields=("name",),
        string_fields=("id", "bookid", "parentid"))


def _safe_asset_summary(raw):
    return _safe_summary(
        raw, _SAFE_ASSET_FIELDS, text_fields=("name", "groupname"),
        string_fields=("id", "groupid"))


def _safe_debt_summary(raw):
    return _safe_summary(
        raw, _SAFE_DEBT_FIELDS, text_fields=("name",),
        string_fields=("id", "bookid"))


def _safe_tag_group_summary(raw):
    group = _safe_summary(
        raw, _SAFE_TAG_GROUP_FIELDS, text_fields=("name",),
        string_fields=("id",))
    tags = []
    for tag in raw.get("tags") or []:
        if not isinstance(tag, dict):
            continue
        item = _safe_summary(
            tag, _SAFE_TAG_FIELDS, text_fields=("name",),
            string_fields=("id", "groupid"))
        item.setdefault("groupid", _clean_untrusted_text(raw.get("id", "")))
        tags.append(item)
    group["tags"] = tags
    return group


def _safe_budget_summary(raw):
    return _safe_summary(
        raw, _SAFE_BUDGET_FIELDS, text_fields=("name", "category_name"),
        string_fields=("budgetid", "bookid", "cateid"))


def _safe_saving_plan_summary(raw):
    return _safe_summary(
        raw, _SAFE_SAVING_PLAN_FIELDS, text_fields=("name",),
        string_fields=("id", "planid", "planId"))


def _safe_repeat_task_summary(raw):
    out = _safe_summary(
        raw, ("id", "status", "count", "type", "createtime", "updatetime"),
        string_fields=("id",))
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    for key in _SAFE_REPEAT_TASK_FIELDS:
        if key in data and data[key] is not None:
            value = data[key]
            if key in ("name", "category_name"):
                value = _clean_untrusted_text(value)
            elif key in ("bookid", "cateid", "fromid", "targetid"):
                value = _clean_untrusted_text(value)
            else:
                value = _clean_output_value(value)
            out[key] = value
    return out


def _safe_installment_summary(raw):
    return _safe_summary(
        raw, _SAFE_INSTALLMENT_FIELDS, text_fields=("name",),
        string_fields=("id", "cateid", "bookid", "assetid"))


def _safe_currency_summary(raw):
    return _safe_summary(
        raw, _SAFE_CURRENCY_FIELDS, text_fields=("name", "symbol", "code"))


def _add_optional_raw_text(item, raw, include_raw_text):
    if include_raw_text:
        item["remark"] = _clean_untrusted_text(raw.get("remark"))
        item["desc"] = _clean_untrusted_text(raw.get("desc"))
    return item


def tool_status(_args):
    client = get_client()
    init = client.client_init()
    configs = init.get("userconfigs") or {}
    books = [_safe_book_summary(b) for b in init.get("books", [])
             if isinstance(b, dict)]
    return _mark_untrusted({
        "logged_in": True,
        "main_currency": _clean_untrusted_text(configs.get("mcurrency"), 32),
        "books": books,
        "book_count": len(books),
    }, True)


def tool_books(args):
    client = get_client()
    include_hidden = bool(args.get("include_hidden", False))
    books = [b for b in client.book_list(include_hidden=include_hidden)
             if isinstance(b, dict)]
    page, meta = _select_page(books, args)
    out = [_safe_book_summary(b) for b in page]
    return _mark_untrusted(
        {"list": out, "include_hidden": include_hidden, **meta}, True)


def _fetch_bills(client, bookid):
    return client.sync_pull_all(bookid=str(bookid))


def tool_bills(args):
    date_from, date_to = _date_range(args)
    client = get_client()
    bookid = str(args.get("bookid", "-1"))
    limit = int(args.get("limit", 200))
    offset = int(args.get("offset", 0))
    include_raw_text = args.get("include_raw_text") is True
    result = _fetch_bills(client, bookid)
    # 分类名以全量目录为准：sync 只回子集，挂在新子分类下的账单会显示空名。
    categories = _merge_categories(
        result.get("categories", []), client.list_categories(bookid=None))
    exact_names, global_names = _category_name_maps(categories)
    bills = []
    for b in result["bills"]:
        d = bill_date(b["time"])
        if date_from and d < date_from:
            continue
        if date_to and d > date_to:
            continue
        category_name = _category_name(
            exact_names, global_names, b.get("bookid"), b.get("cateid"))
        item = _safe_bill_summary(b, category_name)
        item["date"] = d
        _add_optional_raw_text(item, b, include_raw_text)
        bills.append((b, item))
    bills.sort(key=lambda pair: (pair[0]["time"], pair[0]["id"]))
    total = len(bills)
    page = [item for _raw, item in bills[offset:offset + limit]]
    truncated = offset + len(page) < total
    return _mark_untrusted({
        "total": total,
        "count": total,
        "returned": len(page),
        "offset": offset,
        "limit": limit,
        "truncated": truncated,
        "next_offset": offset + len(page) if truncated else None,
        "list": page,
        "range": {"from": date_from, "to": date_to,
                  "bookid": _clean_untrusted_text(bookid, 64)},
        "note": "total 为该范围内全量条数；truncated=true 时 list 只是分页片段，不能据此做全量统计，请用 qianji_stats",
    }, True)


def tool_categories(args):
    client = get_client()
    bookid = _clean_untrusted_text(str(args.get("bookid", "-1")), 64)
    # 全量目录（/category/listv2）：sync 只带子集，新建子分类不在里面。
    # 顺序为目录树序：父分类后紧跟其子分类，不再按 (level, id) 平铺排序。
    cats = [c for c in client.list_categories(bookid=bookid)
            if isinstance(c, dict)]
    page, meta = _select_page(cats, args)
    safe = [_safe_category_summary(c) for c in page]
    return _mark_untrusted({"list": safe, "bookid": bookid, **meta}, True)


def tool_budget(args):
    client = get_client()
    kind = args.get("kind", "month")
    result = client.budget_list(
        bookid=str(args.get("bookid", "-1")),
        kind=kind,
        year=args.get("year"),
        month=args.get("month"),
    )
    raw_rows = [r for r in result.get("list", []) if isinstance(r, dict)]
    page, meta = _select_page(raw_rows, args)
    rows = [_safe_budget_summary(r) for r in page]
    return _mark_untrusted({"list": rows, **meta}, True)


def _budget_cateid_arg(client, bookid, args):
    """预算目标分类：cateid 直传优先；category 传名/ID 时按支出分类解析。"""
    if args.get("cateid") not in (None, ""):
        return str(args["cateid"])
    if args.get("category") not in (None, ""):
        cate = client.resolve_category(bookid, str(args["category"]), 0)
        return str(cate["id"])
    return None


def tool_budget_set(args):
    client = get_client()
    if args.get("money") in (None, ""):
        raise QianjiError("PARAM", "设置预算需要 money（金额，须大于 0）")
    bookid = _resolve_book_id(client, args.get("bookid") or args.get("book"))
    cateid = _budget_cateid_arg(client, bookid, args)
    return client.budget_set(
        bookid=bookid, money=str(args["money"]), cateid=cateid,
        kind=str(args.get("kind", "month")),
        year=args.get("year"), month=args.get("month"))


def tool_budget_delete(args):
    client = get_client()
    bookid = _resolve_book_id(client, args.get("bookid") or args.get("book"))
    cateid = _budget_cateid_arg(client, bookid, args)
    return client.budget_delete(
        bookid=bookid, cateid=cateid,
        kind=str(args.get("kind", "month")),
        year=args.get("year"), month=args.get("month"))


def _resolve_book_id(client, book_arg):
    if not book_arg:
        return "-1"
    books = client.book_list(include_hidden=True)
    ref = str(book_arg)
    for b in books:
        if str(b.get("bookid")) == ref:
            return ref
    matches = [b for b in books
               if b.get("name") is not None and str(b.get("name")) == ref]
    if len(matches) > 1:
        candidates = [str(b.get("bookid")) for b in matches]
        raise QianjiError(
            "BOOK_AMBIGUOUS",
            f"账本名称「{book_arg}」匹配到多个账本：{', '.join(candidates)}；请改用 bookid",
        )
    if matches:
        return str(matches[0].get("bookid"))
    raise QianjiError("BOOK_NOT_FOUND", f"找不到账本「{book_arg}」")


def _when_from_date(date_str):
    if not date_str:
        return None
    import datetime

    tz = datetime.timezone(datetime.timedelta(hours=8))
    try:
        d = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise QianjiError("PERIOD", f"日期格式应为 YYYY-MM-DD：{date_str}")
    return int(d.replace(hour=12, tzinfo=tz).timestamp())


def tool_add_bill(args):
    client = get_client()
    money = args.get("money")
    category = args.get("category")
    if money in (None, "") or category in (None, ""):
        raise QianjiError("PARAM", "记账需要 money（金额）与 category（分类名或 ID）")
    bill_type = int(args.get("type", 0))
    bookid = _resolve_book_id(client, args.get("bookid") or args.get("book"))
    cate = client.resolve_category(bookid, str(category), bill_type)
    created = client.create_bill(
        bookid=bookid,
        cateid=str(cate["id"]),
        money=str(money),
        bill_type=bill_type,
        remark=str(args.get("remark", "")),
        when=_when_from_date(args.get("date")),
        currency=args.get("currency"),
        base_money=args.get("base_money"),
        tags=args.get("tags"),
    )
    created["category_name"] = cate.get("name")
    created["bookid"] = bookid
    return created


def tool_add_bills(args):
    client = get_client()
    items = args.get("bills")
    if not isinstance(items, list) or not items:
        raise QianjiError("PARAM", "批量记账需要 bills 数组（至少一笔）")
    specs = []
    for item in items:
        if not isinstance(item, dict):
            raise QianjiError("PARAM", "bills 的每一项必须是对象")
        money = item.get("money")
        category = item.get("category")
        if money in (None, "") or category in (None, ""):
            raise QianjiError("PARAM", "每笔需要 money 与 category")
        bill_type = int(item.get("type", 0))
        bookid = _resolve_book_id(client, item.get("bookid") or item.get("book"))
        cate = client.resolve_category(bookid, str(category), bill_type)
        specs.append({
            "bookid": bookid, "cateid": str(cate["id"]), "money": str(money),
            "bill_type": bill_type, "remark": str(item.get("remark", "")),
            "when": _when_from_date(item.get("date")),
            "currency": item.get("currency"),
            "base_money": item.get("base_money"),
            "tags": item.get("tags"),
        })
    created = client.create_bills(specs)
    return {"bills": created, "count": len(created)}


def tool_currencies(args):
    client = get_client()
    currencies = [c for c in client.currencies() if isinstance(c, dict)]
    page, meta = _select_page(currencies, args)
    safe = [_safe_currency_summary(c) for c in page]
    return _mark_untrusted({
        "base": _clean_untrusted_text(client.base_currency(), 32),
        "currencies": safe,
        **meta,
    }, True)


def tool_update_bill(args):
    client = get_client()
    bill_id = args.get("id")
    if not bill_id:
        raise QianjiError("PARAM", "改账需要账单 id")
    bill_type = args.get("type")
    bill_type = int(bill_type) if bill_type is not None else None
    cateid = None
    if args.get("category"):
        # 先定位账单所在账本与最终类型，再解析分类
        raw = client._find_raw_bill(str(bill_id))
        final_type = bill_type if bill_type is not None else int(raw.get("type", 0))
        cate = client.resolve_category(str(raw.get("bookid")), str(args["category"]), final_type)
        cateid = str(cate["id"])
    return client.update_bill(
        str(bill_id),
        money=str(args["money"]) if args.get("money") is not None else None,
        cateid=cateid,
        bill_type=bill_type,
        remark=str(args["remark"]) if args.get("remark") is not None else None,
        when=_when_from_date(args.get("date")),
        tags=args.get("tags"),
        flag=args.get("flag"),
    )


def tool_delete_bill(args):
    client = get_client()
    bill_id = args.get("id")
    if not bill_id:
        raise QianjiError("PARAM", "删账需要账单 id")
    return client.delete_bill(str(bill_id))


def tool_assets(args):
    assets = [a for a in get_client().list_assets(
        include_hidden=bool(args.get("include_hidden"))) if isinstance(a, dict)]
    page, meta = _select_page(assets, args)
    safe = [_safe_asset_summary(a) for a in page]
    return _mark_untrusted({"assets": safe, **meta}, True)


def tool_debts(args):
    debts = [d for d in get_client().list_debts() if isinstance(d, dict)]
    page, meta = _select_page(debts, args)
    safe = [_safe_debt_summary(d) for d in page]
    return _mark_untrusted({"debts": safe, **meta}, True)


def tool_create_loan(args):
    client = get_client()
    bookid = _resolve_book_id(client, args.get("book"))
    counterparty_id = None
    if args.get("counterparty_asset"):
        counterparty_id = _asset_by_ref(client, str(args["counterparty_asset"]))["id"]
    return {"loan": client.create_loan(
        name=args.get("name"), money=args.get("money"),
        direction=args.get("direction") or "borrow",
        start_date=args.get("start_date"), end_date=args.get("end_date"),
        bookid=bookid, counterparty_id=counterparty_id,
        remark=args.get("remark"))}


def tool_finish_loan(args):
    if not args.get("loan"):
        raise QianjiError("PARAM", "结清借贷需要借贷名称或 id")
    client = get_client()
    ref = str(args["loan"])
    debts = client.list_debts()
    # ID 永远优先，避免某个借贷名称恰好等于另一条借贷 ID 时误操作。
    for row in debts:
        if str(row.get("id")) == ref:
            return client.finish_loan(str(row["id"]))
    matches = [row for row in debts
               if row.get("name") is not None and str(row.get("name")) == ref]
    if len(matches) > 1:
        candidates = [str(row.get("id")) for row in matches]
        raise QianjiError(
            "LOAN_AMBIGUOUS",
            f"借贷名称「{ref}」匹配到多条记录：{', '.join(candidates)}；请改用 id",
        )
    if matches:
        return client.finish_loan(str(matches[0]["id"]))
    raise QianjiError("LOAN_NOT_FOUND", f"找不到借贷「{ref}」")


def tool_create_asset(args):
    return {"asset": get_client().submit_asset(
        name=args.get("name"), money=args.get("money"),
        asset_type=int(args.get("type", 1)), currency=args.get("currency"),
        icon=args.get("icon"), color=args.get("color"),
        remark=args.get("remark"))}


def tool_update_asset(args):
    return {"asset": get_client().submit_asset(
        asset_id=args.get("id"), name=args.get("name"),
        money=args.get("money"), currency=args.get("currency"),
        icon=args.get("icon"), color=args.get("color"),
        remark=args.get("remark"))}


def tool_create_category(args):
    client = get_client()
    bookid = _resolve_book_id(client, args.get("book"))
    cate_type = int(args.get("type", 0))
    parent_id = None
    if args.get("parent"):
        parent_id = str(client.resolve_category(bookid, str(args["parent"]), cate_type)["id"])
    return {"category": client.create_category(
        name=args.get("name"), cate_type=cate_type,
        bookid=bookid, icon=args.get("icon"), parent_id=parent_id),
        "note": CATEGORY_SYNC_NOTE}


def tool_update_category(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "改分类需要分类 id")
    return {"category": get_client().update_category(
        str(args["id"]), name=args.get("name"), icon=args.get("icon"))}


def tool_delete_category(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "删分类需要分类 id")
    return get_client().delete_category(str(args["id"]))


def _asset_by_ref(client, ref):
    target = str(ref)
    assets = client.list_assets(include_hidden=True)
    for a in assets:
        if str(a.get("id")) == target:
            return a
    matches = [a for a in assets
               if a.get("name") is not None and str(a.get("name")) == target]
    if len(matches) > 1:
        candidates = [str(a.get("id")) for a in matches]
        raise QianjiError(
            "ASSET_AMBIGUOUS",
            f"资产名称「{ref}」匹配到多个资产：{', '.join(candidates)}；请改用资产 ID",
        )
    if matches:
        return matches[0]
    raise QianjiError("ASSET_NOT_FOUND", f"找不到资产「{ref}」")


def _do_transfer_tool(args, credit):
    client = get_client()
    bookid = _resolve_book_id(client, args.get("book"))
    src = _asset_by_ref(client, args.get("from_asset"))
    dst = _asset_by_ref(client, args.get("to_asset"))
    return {"transfer": client.create_transfer(
        bookid=bookid, from_id=src["id"], target_id=dst["id"],
        money=args.get("money"), fee=args.get("fee") or 0,
        discount=args.get("discount") or 0,
        remark=args.get("remark") or "", credit=credit)}


def tool_transfer(args):
    return _do_transfer_tool(args, credit=False)


def tool_repayment(args):
    return _do_transfer_tool(args, credit=True)


def tool_delete_asset(args):
    if not args.get("asset"):
        raise QianjiError("PARAM", "删资产需要资产名称或 id")
    client = get_client()
    ref = str(args["asset"])
    try:
        asset_id = _asset_by_ref(client, ref)["id"]
    except QianjiError as e:
        if e.code != "ASSET_NOT_FOUND":
            raise
        # 已结清的借贷不在普通资产列表里，回退到借贷列表解析
        debts = client.list_debts()
        id_matches = [row for row in debts if str(row.get("id")) == ref]
        if id_matches:
            asset_id = id_matches[0]["id"]
        else:
            name_matches = [row for row in debts
                            if row.get("name") is not None
                            and str(row.get("name")) == ref]
            if len(name_matches) > 1:
                candidates = [str(row.get("id")) for row in name_matches]
                raise QianjiError(
                    "ASSET_AMBIGUOUS",
                    f"借贷名称「{ref}」匹配到多个资产：{', '.join(candidates)}；请改用资产 ID",
                )
            if not name_matches:
                raise
            asset_id = name_matches[0]["id"]
    return client.delete_asset(asset_id)


def tool_batch_modify(args):
    client = get_client()
    category_id = None
    if args.get("category"):
        bookid = _resolve_book_id(client, args.get("book"))
        cate = client.resolve_category(bookid, str(args["category"]),
                                       1 if args.get("income") else 0)
        category_id = str(cate["id"])
    bookid = None
    if args.get("book"):
        bookid = _resolve_book_id(client, args.get("book"))
    return client.batch_modify_bills(
        [str(x) for x in args.get("ids") or []],
        category_id=category_id, remark=args.get("remark"),
        when=_when_from_date(args.get("date")), bookid=bookid,
        tags=args.get("tags"), flag=args.get("flag"))


def tool_batch_delete(args):
    return get_client().batch_delete_bills([str(x) for x in args.get("ids") or []])


def tool_set_asset_hidden(args):
    if not args.get("asset"):
        raise QianjiError("PARAM", "需要资产名称或 id")
    client = get_client()
    asset = _asset_by_ref(client, str(args["asset"]))
    return client.set_asset_hidden(asset["id"], bool(args.get("hidden")))


def tool_saving_plans(args):
    plans = [p for p in get_client().list_saving_plans()
             if isinstance(p, dict)]
    page, meta = _select_page(plans, args)
    safe = [_safe_saving_plan_summary(p) for p in page]
    return _mark_untrusted({"plans": safe, **meta}, True)


def tool_repeat_tasks(args):
    tasks = [t for t in get_client().list_repeat_tasks()
             if isinstance(t, dict)]
    page, meta = _select_page(tasks, args)
    safe = [_safe_repeat_task_summary(t) for t in page]
    return _mark_untrusted({"tasks": safe, **meta}, True)


def tool_installments(args):
    plans = [p for p in get_client().list_installments()
             if isinstance(p, dict)]
    page, meta = _select_page(plans, args)
    safe = [_safe_installment_summary(p) for p in page]
    return _mark_untrusted({"plans": safe, **meta}, True)


def tool_tags(args):
    groups = [g for g in get_client().list_tags() if isinstance(g, dict)]
    page, meta = _select_page(groups, args)
    safe = [_safe_tag_group_summary(g) for g in page]
    return _mark_untrusted({"groups": safe, **meta}, True)


def tool_create_tag_group(args):
    return {"group": get_client().create_tag_group(args.get("name"))}


def tool_update_tag_group(args):
    return {"group": get_client().update_tag_group(
        str(args.get("id")), args.get("name"))}


def tool_delete_tag_group(args):
    return get_client().delete_tag_group(str(args.get("id")))


def _group_by_ref(client, ref):
    groups = client.list_tags()
    ref_text = str(ref)
    # ID 永远优先，避免某个组名恰好等于另一组的 ID。
    for group in groups:
        if str(group.get("id")) == ref_text:
            return group
    matches = [group for group in groups
               if group.get("name") is not None
               and str(group.get("name")) == ref_text]
    if len(matches) > 1:
        candidates = [str(group.get("id")) for group in matches]
        raise QianjiError(
            "TAG_GROUP_AMBIGUOUS",
            f"标签组名称「{ref}」匹配到多个组：{', '.join(candidates)}；请改用组 id",
        )
    if matches:
        return matches[0]
    raise QianjiError("TAG", f"找不到标签组「{ref}」")


def tool_create_tag(args):
    client = get_client()
    group = _group_by_ref(client, args.get("group"))
    return {"tag": client.create_tag(
        args.get("name"), group["id"], color=args.get("color") or "#3B82F6")}


def tool_update_tag(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "改标签需要标签 id")
    client = get_client()
    group_id = None
    if args.get("group"):
        group_id = _group_by_ref(client, args["group"])["id"]
    return {"tag": client.update_tag(
        str(args["id"]), name=args.get("name"), color=args.get("color"),
        group_id=group_id)}


def tool_delete_tag(args):
    return get_client().delete_tag(str(args.get("id")))


def tool_archive_tag(args):
    return get_client().archive_tag(str(args.get("id")))


def tool_create_refund(args):
    if not args.get("id") or args.get("money") in (None, ""):
        raise QianjiError("PARAM", "退款需要原账单 id 与 money")
    return get_client().create_refund(
        str(args["id"]), str(args["money"]),
        remark=str(args["remark"]) if args.get("remark") else None,
        when=_when_from_date(args.get("date")),
    )


def tool_reimburse_bill(args):
    if not args.get("id") or args.get("money") in (None, ""):
        raise QianjiError("PARAM", "报销需要账单 id 与 money")
    return get_client().reimburse(
        str(args["id"]), str(args["money"]),
        remark=str(args["remark"]) if args.get("remark") else None,
        when=_when_from_date(args.get("date")),
    )


def tool_upgrade_reimbursement(args):
    return get_client().upgrade_reimbursement()


def tool_cancel_reimbursement(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "取消报销需要账单 id")
    return get_client().cancel_reimburse(str(args["id"]))


def tool_search_bills(args):
    date_from, date_to = _date_range(args)
    client = get_client()
    if not args.get("keyword"):
        raise QianjiError("PARAM", "搜索需要 keyword")
    bookid = _resolve_book_id(client, args.get("bookid") or args.get("book"))
    include_raw_text = args.get("include_raw_text") is True
    limit = int(args.get("limit", 200))
    offset = int(args.get("offset", 0))
    keyword = _clean_untrusted_text(args["keyword"], 200)
    result = client.search_bills(str(args["keyword"]), bookid=bookid,
                                 date_from=date_from, date_to=date_to)
    categories = _merge_categories(client.list_categories(bookid=None))
    exact_names, global_names = _category_name_maps(categories)
    rows = []
    for raw in result.get("list", []):
        category_name = _category_name(
            exact_names, global_names,
            raw.get("bookid", bookid), raw.get("cateid"))
        item = _safe_bill_summary(raw, category_name)
        _add_optional_raw_text(item, raw, include_raw_text)
        rows.append(item)
    total = _nonnegative_int(result.get("count"), len(rows))
    page = rows[offset:offset + limit]
    truncated = offset + len(page) < total
    return {
        "keyword": keyword,
        "total": total,
        "returned": len(page),
        "offset": offset,
        "limit": limit,
        "truncated": truncated,
        "next_offset": offset + len(page) if truncated else None,
        "list": page,
        "range": {"from": date_from, "to": date_to},
        "untrusted_data": True,
    }


def tool_export_bills_csv(args):
    client = get_client()
    bookid = _resolve_book_id(client, args.get("bookid") or args.get("book"))
    return client.export_bills_csv(bookid=bookid, date_from=args.get("from"),
                                   date_to=args.get("to"))


def tool_find_duplicates(args):
    client = get_client()
    bookid = _resolve_book_id(client, args.get("bookid") or args.get("book"))
    include_raw_text = args.get("include_raw_text") is True
    limit, offset = _page_args(args, default=100)
    result = client.find_duplicate_bills(bookid=bookid)
    raw_groups = [g for g in result.get("groups", []) if isinstance(g, dict)]
    total = _nonnegative_int(result.get("group_count"), len(raw_groups))
    raw_page = raw_groups[offset:offset + limit]
    groups = []
    for raw_group in raw_page:
        raw_bills = raw_group.get("bills") or []
        safe_bills = []
        for raw in raw_bills:
            if not isinstance(raw, dict):
                continue
            item = _safe_bill_summary(
                raw, raw.get("category_name", raw_group.get("category_name", "")))
            if "date" not in item and raw_group.get("date") is not None:
                item["date"] = _clean_output_value(raw_group["date"])
            _add_optional_raw_text(item, raw, include_raw_text)
            safe_bills.append(item)
        group = {}
        for key in ("bookid", "date", "type", "money", "cateid", "count", "ids"):
            if key in raw_group:
                group[key] = _clean_output_value(raw_group[key])
        category_name = raw_group.get("category_name")
        if category_name is None and safe_bills:
            category_name = safe_bills[0].get("category_name")
        if category_name is not None:
            group["category_name"] = _clean_untrusted_text(category_name)
        group["bills"] = safe_bills
        _add_optional_raw_text(group, raw_group, include_raw_text)
        groups.append(group)
    truncated = offset + len(groups) < total
    full_bill_count = result.get("bill_count")
    if full_bill_count is None:
        full_bill_count = sum(
            _nonnegative_int(g.get("count"), 0) for g in raw_groups)
    returned_bill_count = 0
    for group in groups:
        count = group.get("count")
        if isinstance(count, (int, float)) and not isinstance(count, bool):
            returned_bill_count += int(count)
        else:
            returned_bill_count += len(group.get("bills", []))
    return {
        "groups": groups,
        "group_count": total,
        "returned": len(groups),
        "offset": offset,
        "limit": limit,
        "truncated": truncated,
        "next_offset": offset + len(groups) if truncated else None,
        "bill_count": _nonnegative_int(full_bill_count, 0),
        "returned_bill_count": returned_bill_count,
        "untrusted_data": True,
    }


def tool_create_categories(args):
    client = get_client()
    names = args.get("names")
    if isinstance(names, str):
        names = [s.strip() for s in names.split(",") if s.strip()]
    if not isinstance(names, list) or not names:
        raise QianjiError("PARAM", "批量建分类需要 names 数组")
    bookid = _resolve_book_id(client, args.get("book"))
    cate_type = int(args.get("type", 0))
    parent_id = None
    if args.get("parent"):
        parent_id = str(client.resolve_category(bookid, str(args["parent"]), cate_type)["id"])
    result = client.create_categories(
        names, cate_type=cate_type, bookid=bookid, parent_id=parent_id)
    if isinstance(result, dict):
        payload = dict(result)
        payload["note"] = CATEGORY_SYNC_NOTE
        return payload
    return {"categories": result, "count": len(result),
            "note": CATEGORY_SYNC_NOTE}


def tool_move_subcategory(args):
    if not args.get("id") or not args.get("parent"):
        raise QianjiError("PARAM", "迁移子分类需要 id 与 parent（目标父分类 ID）")
    return {"category": get_client().move_subcategory(str(args["id"]), str(args["parent"]))}


def tool_change_category_level(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "改层级需要分类 id")
    return {"category": get_client().change_category_level(
        str(args["id"]),
        parent_id=str(args["parent"]) if args.get("parent") else None)}


def tool_category_delete_check(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "需要分类 id")
    return get_client().category_delete_check(str(args["id"]))


def tool_category_icons(args):
    return get_client().category_icons()


def tool_asset_delete_check(args):
    if not args.get("asset"):
        raise QianjiError("PARAM", "需要资产名称或 id")
    client = get_client()
    asset = _asset_by_ref(client, str(args["asset"]))
    return client.asset_delete_check(asset["id"])


def tool_asset_info(args):
    if not args.get("asset"):
        raise QianjiError("PARAM", "需要资产名称或 id")
    client = get_client()
    asset = _asset_by_ref(client, str(args["asset"]))
    info = client.asset_info(asset["id"])
    return _mark_untrusted(_safe_asset_summary(info), True)


def tool_reorder_assets(args):
    ids = args.get("ids")
    if not isinstance(ids, list) or len(ids) < 2:
        raise QianjiError("PARAM", "排序需要至少两个资产（名称或 ID 数组）")
    client = get_client()
    resolved = [_asset_by_ref(client, str(x))["id"] for x in ids]
    return client.reorder_assets(resolved)


def tool_asset_types(args):
    return get_client().asset_types()


def tool_banks(args):
    return get_client().bank_list()


def tool_reorder_tag_groups(args):
    ids = args.get("ids")
    if not isinstance(ids, list) or len(ids) < 2:
        raise QianjiError("PARAM", "排序需要至少两个标签组")
    client = get_client()
    resolved = [str(_group_by_ref(client, str(x))["id"]) for x in ids]
    return client.reorder_tag_groups(resolved)


def tool_reorder_tags(args):
    ids = args.get("ids")
    if not isinstance(ids, list) or len(ids) < 2:
        raise QianjiError("PARAM", "排序需要至少两个标签 ID")
    return get_client().reorder_tags([str(x) for x in ids])


def tool_set_book_hidden(args):
    if not args.get("book") or args.get("hidden") is None:
        raise QianjiError("PARAM", "需要 book（账本名或 ID）与 hidden")
    client = get_client()
    bookid = _resolve_book_id(client, str(args["book"]))
    return client.set_book_hidden(bookid, bool(args["hidden"]))


def tool_reorder_books(args):
    ids = args.get("ids")
    if not isinstance(ids, list) or len(ids) < 2:
        raise QianjiError("PARAM", "排序需要至少两个账本")
    client = get_client()
    return client.reorder_books([_resolve_book_id(client, str(x)) for x in ids])


def tool_book_members(args):
    client = get_client()
    bookid = _resolve_book_id(client, args.get("book"))
    return {"members": client.book_members(bookid)}


def tool_create_saving_plan(args):
    if not args.get("name"):
        raise QianjiError("PARAM", "新建存钱计划需要 name（计划名称）")
    mode = str(args.get("mode", "custom"))
    rule = args.get("rule")
    if rule is not None and not isinstance(rule, dict):
        raise QianjiError("PARAM", "rule 须为对象（整表自备时）")
    return get_client().create_saving_plan(
        str(args["name"]), mode=mode,
        total=args.get("total"), amount=args.get("amount"),
        frequency=args.get("frequency"), period=args.get("period"),
        start=args.get("start"), end=args.get("end"),
        currency=args.get("currency"), remark=args.get("remark"),
        icon=args.get("icon"), color=args.get("color"), rule=rule)


def tool_saving_deposit(args):
    if not args.get("id") or args.get("money") in (None, ""):
        raise QianjiError("PARAM", "存入需要计划 id 与 money")
    return get_client().saving_deposit(
        str(args["id"]), str(args["money"]),
        remark=str(args.get("remark", "")),
        when=_when_from_date(args.get("date")))


def tool_saving_cancel_deposit(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "需要存入记录 id")
    return get_client().saving_cancel_deposit(str(args["id"]))


def tool_delete_saving_plan(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "需要存钱计划 id")
    return get_client().delete_saving_plan(
        str(args["id"]), delete_bills=bool(args.get("delete_bills")))


def tool_toggle_repeat_task(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "需要周期任务 id")
    return get_client().toggle_repeat_task(str(args["id"]))


def tool_create_repeat_task(args):
    client = get_client()
    money = args.get("money")
    category = args.get("category")
    if money in (None, "") or category in (None, ""):
        raise QianjiError("PARAM", "新建周期任务需要 money（金额）与 category（分类名或 ID）")
    if not args.get("repeat_type") or not args.get("start_date"):
        raise QianjiError("PARAM", "新建周期任务需要 repeat_type（周期类型）与 start_date（开始执行日期）")
    values = args.get("repeat_values")
    if not isinstance(values, list) or not values:
        raise QianjiError("PARAM", "repeat_values 须为非空整数数组（如每月 1 号为 [1]）")
    try:
        values = [int(v) for v in values]
    except (TypeError, ValueError):
        raise QianjiError("PARAM", "repeat_values 须为整数数组")
    bill_type = int(args.get("type", 0))
    bookid = _resolve_book_id(client, args.get("bookid") or args.get("book"))
    cate = client.resolve_category(bookid, str(category), bill_type)
    created = client.create_repeat_task(
        bookid=bookid, cateid=str(cate["id"]), money=str(money),
        repeat_type=str(args["repeat_type"]), repeat_values=values,
        start_date=str(args["start_date"]), bill_type=bill_type,
        remark=args.get("remark"),
        from_asset_id=args.get("from_asset_id"),
        target_asset_id=args.get("target_asset_id"),
        end_date=args.get("end_date"), end_count=args.get("end_count"))
    created["category_name"] = cate.get("name")
    return created


def tool_delete_repeat_task(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "需要周期任务 id")
    return get_client().delete_repeat_task(str(args["id"]))


def tool_reset_repeat_count(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "需要周期任务 id")
    return get_client().reset_repeat_count(str(args["id"]))


def tool_create_installment(args):
    client = get_client()
    if not args.get("asset_id") or args.get("money") in (None, ""):
        raise QianjiError("PARAM", "新建分期需要 asset_id（信用卡资产 ID）与 money（总金额）")
    if not args.get("category"):
        raise QianjiError("PARAM", "新建分期需要 category（分类名或 ID）")
    if not args.get("count") or not args.get("start_date"):
        raise QianjiError("PARAM", "新建分期需要 count（总期数）与 start_date（首期消费日期）")
    bookid = _resolve_book_id(client, args.get("bookid") or args.get("book"))
    cate = client.resolve_category(bookid, str(args["category"]), 0)
    created = client.create_installment(
        asset_id=str(args["asset_id"]), cateid=str(cate["id"]),
        total_money=str(args["money"]), total_count=args["count"],
        start_time=_when_from_date(str(args["start_date"])),
        name=args.get("name"), fee=args.get("fee", 0),
        fee_type=str(args.get("fee_type", "ave")),
        remark=args.get("remark"))
    created["category_name"] = cate.get("name")
    return created


def tool_delete_installment(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "需要分期计划 id")
    return get_client().delete_installment(str(args["id"]))


def tool_prepay_installment(args):
    return get_client().prepay_installment(args.get("payload"))


def tool_book_invite_code(args):
    client = get_client()
    bookid = _resolve_book_id(client, args.get("book"))
    return client.book_invite_code(bookid)


def tool_book_info_by_code(args):
    if not args.get("code"):
        raise QianjiError("PARAM", "需要邀请码 code")
    return get_client().book_info_by_code(str(args["code"]))


def tool_book_types(args):
    return get_client().book_types()


def tool_user_cards(args):
    return {"cards": get_client().list_user_cards(
        include_sensitive=bool(args.get("include_sensitive", False)))}


def tool_create_user_card(args):
    if not args.get("cardno"):
        raise QianjiError("PARAM", "新建卡片需要卡号 cardno")
    return {"card": get_client().create_user_card(
        cardno=str(args["cardno"]), card_type=args.get("type", 0),
        bank=str(args.get("bank", "")), owner=str(args.get("owner", "")),
        remark=str(args.get("remark", "")),
        include_sensitive=bool(args.get("include_sensitive", False)))}


def tool_update_user_card(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "改卡片需要卡片 id")
    return {"card": get_client().update_user_card(
        str(args["id"]), cardno=args.get("cardno"), card_type=args.get("type"),
        bank=args.get("bank"), owner=args.get("owner"), remark=args.get("remark"),
        include_sensitive=bool(args.get("include_sensitive", False)))}


def tool_delete_user_card(args):
    if not args.get("id"):
        raise QianjiError("PARAM", "删卡片需要卡片 id")
    return get_client().delete_user_card(str(args["id"]))


def tool_reorder_user_cards(args):
    ids = args.get("ids")
    if not isinstance(ids, list) or len(ids) < 2:
        raise QianjiError("PARAM", "排序需要至少两张卡片（ID 数组）")
    return get_client().reorder_user_cards([str(x) for x in ids])


def tool_reorder_categories(args):
    groups = args.get("groups")
    if not isinstance(groups, list) or not groups:
        raise QianjiError("PARAM", "分类排序需要 groups（数字嵌套数组，第一组为顶层分类）")
    return get_client().reorder_categories(groups)


def tool_create_credit_asset(args):
    for key in ("name", "money", "statedate", "paydate", "statein", "limit"):
        if args.get(key) in (None, ""):
            raise QianjiError("PARAM", f"信用卡资产需要 {key}")
    return {"asset": get_client().create_credit_asset(
        name=args.get("name"), money=args.get("money"),
        statedate=args.get("statedate"), paydate=args.get("paydate"),
        statein=args.get("statein"), limit=args.get("limit"),
        currency=args.get("currency") or "CNY")}


def tool_set_asset_statend(args):
    if not args.get("asset") or not args.get("month"):
        raise QianjiError("PARAM", "需要资产名称或 id 与 month（YYYYMM）")
    client = get_client()
    asset = _asset_by_ref(client, str(args["asset"]))
    return client.set_asset_statend(asset["id"], str(args["month"]))


def tool_update_user_profile(args):
    if args.get("name") is None and args.get("avatar") is None:
        raise QianjiError("PARAM", "至少提供 name 或 avatar 其一")
    return get_client().update_user_profile(
        name=args.get("name"), avatar=args.get("avatar"))


def tool_login_records(args):
    return get_client().login_records()


def tool_user_profile(args):
    return get_client().user_profile()


def tool_stats(args):
    date_from, date_to = _date_range(args)
    client = get_client()
    # 口径与 CLI/验收一致：不传 bookid = 全部账本合计；传了（含 "-1" 主账本）才按账本过滤。
    bookid_arg = args.get("bookid")
    result = _fetch_bills(client, str(bookid_arg) if bookid_arg is not None else "-1")
    # 分类层级以全量目录为准（sync 子集缺子分类时归并到一级会算错）。
    cats = _merge_categories(
        result.get("categories", []), client.list_categories(bookid=None))
    # compute_stats uses the first category seen as its '*' fallback. Keep the
    # global catalog first so a missing book-specific key falls back to -1,
    # rather than whichever other ledger happened to appear first.
    cats.sort(key=lambda c: 0 if str(c.get("bookid")) == "-1" else 1)
    stats = _clean_output_value(compute_stats(
        result["bills"],
        cats,
        date_from=date_from,
        date_to=date_to,
        bookid=str(bookid_arg) if bookid_arg is not None else None,
    ))
    return _mark_untrusted(stats, True)


TOOLS = [
    {
        "name": "qianji_status",
        "description": "查看钱迹登录态、主币种与账本列表（只读；不返回账号 ID 或用户名）",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_status,
    },
    {
        "name": "qianji_books",
        "description": "列出账本元数据（只读，不返回成员）。include_hidden=true 时含隐藏账本",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_hidden": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            },
        },
        "handler": tool_books,
    },
    {
        "name": "qianji_bills",
        "description": "按账本与日期范围查询账单（只读）。from/to 为 YYYY-MM-DD（含两端），日期按 Asia/Shanghai。默认只返回安全摘要；include_raw_text=true 时才返回清洗、截断后的 remark/desc。输出含用户可控文本时 untrusted_data=true",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bookid": {"type": "string"},
                "from": {"type": "string"},
                "to": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 5000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
                "include_raw_text": {"type": "boolean", "default": False},
            },
        },
        "handler": tool_bills,
    },
    {
        "name": "qianji_categories",
        "description": "列出指定账本的分类层级（只读，来自 /category/listv2 全量目录，含同步结果里没有的新子分类）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bookid": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            },
        },
        "handler": tool_categories,
    },
    {
        "name": "qianji_budget",
        "description": "查询月/年预算、已用与剩余（只读）。kind=month 需 year+month，kind=year 需 year",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bookid": {"type": "string"},
                "kind": {"type": "string", "enum": ["month", "year"]},
                "year": {"type": "integer"},
                "month": {"type": "integer"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            },
        },
        "handler": tool_budget,
    },
    {
        "name": "qianji_budget_set",
        "description": "设置一条预算（写入，会员功能）。money 金额（须大于 0）必填；不带 category/cateid 为总预算，给出则为该分类的分类预算（category 为支出分类名或 ID，cateid 为直传分类 ID）；book/bookid 账本（缺省默认账本）；kind=month 需 year+month、kind=year 需 year。服务端 changelist 为 (账本, 周期) 范围全量替换集，工具会先拉全量集合合并后整集提交、不会误清其它预算，写入后回拉核验目标金额与其余行无损",
        "inputSchema": {
            "type": "object",
            "properties": {
                "money": {"type": "string"},
                "category": {"type": "string"},
                "cateid": {"type": "string"},
                "book": {"type": "string"},
                "bookid": {"type": "string"},
                "kind": {"type": "string", "enum": ["month", "year"]},
                "year": {"type": "integer"},
                "month": {"type": "integer"},
            },
            "required": ["money"],
        },
        "handler": tool_budget_set,
    },
    {
        "name": "qianji_budget_delete",
        "description": "删除一条预算（写入，会员功能）。不带 category/cateid 删总预算，给出则删该分类的预算；book/bookid 账本（缺省默认账本）；kind=month 需 year+month、kind=year 需 year。删除经全量替换集剔除该行实现，工具会回拉核验其余预算无损",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
                "cateid": {"type": "string"},
                "book": {"type": "string"},
                "bookid": {"type": "string"},
                "kind": {"type": "string", "enum": ["month", "year"]},
                "year": {"type": "integer"},
                "month": {"type": "integer"},
            },
        },
        "handler": tool_budget_delete,
    },
    {
        "name": "qianji_add_bill",
        "description": "记一笔普通账单（写入）。money 金额（最多两位小数），category 分类名或 ID，type 0=支出（默认）/1=收入，bookid/book 可填账本名或 ID（缺省主账本），remark 备注，date 可选 YYYY-MM-DD（缺省今天）。currency 给出原币币种（如 USD）时 money 为原币金额，自动按币种表汇率折本位币并记录原币；base_money 可显式指定实际本位币金额覆盖折算。写入后自动回拉核验，核验通过才返回成功",
        "inputSchema": {
            "type": "object",
            "properties": {
                "money": {"type": "string"},
                "category": {"type": "string"},
                "type": {"type": "integer", "enum": [0, 1, 5]},
                "bookid": {"type": "string"},
                "book": {"type": "string"},
                "remark": {"type": "string"},
                "date": {"type": "string"},
                "currency": {"type": "string"},
                "base_money": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["money", "category"],
        },
        "handler": tool_add_bill,
    },
    {
        "name": "qianji_add_bills",
        "description": "批量记账（写入）：bills 数组一次提交，每项字段同 qianji_add_bill（money/category 必填）。全部校验通过才提交，逐笔回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bills": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "money": {"type": "string"},
                            "category": {"type": "string"},
                            "type": {"type": "integer", "enum": [0, 1, 5]},
                            "bookid": {"type": "string"},
                            "book": {"type": "string"},
                            "remark": {"type": "string"},
                            "date": {"type": "string"},
                            "currency": {"type": "string"},
                            "base_money": {"type": "string"},
                            "tags": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["money", "category"],
                    },
                },
            },
            "required": ["bills"],
        },
        "handler": tool_add_bills,
    },
    {
        "name": "qianji_currencies",
        "description": "币种表：本位币与各币种 baseprice（1 单位折合本位币的价格）；支持 limit/offset 分页",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            },
        },
        "handler": tool_currencies,
    },
    {
        "name": "qianji_update_bill",
        "description": "修改一笔普通账单（写入）。id 必填；money/category/type/remark/date 均为可选，只改给出的项；改 type 时必须同时给 category。tags 为标签 ID 数组（[] 清空，不给保留原标签）；flag 为位掩码（1=不计收支、2=不计预算，可叠加）。带资产关联/图片/外币或已关联退款报销的账单会拒绝。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "money": {"type": "string"},
                "category": {"type": "string"},
                "type": {"type": "integer", "enum": [0, 1, 5]},
                "remark": {"type": "string"},
                "date": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "flag": {"type": "integer"},
            },
            "required": ["id"],
        },
        "handler": tool_update_bill,
    },
    {
        "name": "qianji_delete_bill",
        "description": "删除一笔账单（写入，不可恢复）。id 必填；已关联退款或报销的账单会拒绝。删除后回拉确认不存在才返回成功",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_delete_bill,
    },
    {
        "name": "qianji_assets",
        "description": "资产账户列表（现金/银行卡/信用卡等及余额、分组）。include_hidden 可选",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_hidden": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            },
        },
        "handler": tool_assets,
    },
    {
        "name": "qianji_debts",
        "description": "借入/借出记录列表（钱迹的借贷账户，含方向与状态）；支持 limit/offset 分页",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            },
        },
        "handler": tool_debts,
    },
    {
        "name": "qianji_create_loan",
        "description": "新建借入/借出（写入）。name 名称、money 金额（正数）必填；direction 为 borrow 借入（缺省）/ lend 借出，符号由方向决定（借入为负、借出为正）；start_date/end_date 为 yyyy-MM-dd（起始缺省今天，到期可选）；counterparty_asset 为对方资产名称或 ID（可选）；book 账本名或 ID（缺省默认账本）；remark 备注。写入后回拉借贷列表核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "money": {"type": "string"},
                "direction": {"type": "string", "enum": ["borrow", "lend"]},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
                "counterparty_asset": {"type": "string"},
                "book": {"type": "string"},
                "remark": {"type": "string"},
            },
            "required": ["name", "money"],
        },
        "handler": tool_create_loan,
    },
    {
        "name": "qianji_finish_loan",
        "description": "借贷结清（写入）。loan 为借贷名称或 ID；结清后该借贷状态变为已结清（普通资产列表不再可见，借贷列表 status 1 可查）。已结清时直接返回。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"loan": {"type": "string"}},
            "required": ["loan"],
        },
        "handler": tool_finish_loan,
    },
    {
        "name": "qianji_create_asset",
        "description": "新建资产账户（写入）。name 名称、money 初始余额必填；type 缺省 1（现金类），currency 缺省 CNY，icon 缺省 cash，color 缺省 #3B82F6。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "money": {"type": "string"},
                "type": {"type": "integer"},
                "currency": {"type": "string"},
                "icon": {"type": "string"},
                "color": {"type": "string"},
                "remark": {"type": "string"},
            },
            "required": ["name", "money"],
        },
        "handler": tool_create_asset,
    },
    {
        "name": "qianji_update_asset",
        "description": "修改资产账户（写入）：按 id 修改名称/余额/币种/图标/颜色/备注，至少给一项。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "money": {"type": "string"},
                "currency": {"type": "string"},
                "icon": {"type": "string"},
                "color": {"type": "string"},
                "remark": {"type": "string"},
            },
            "required": ["id"],
        },
        "handler": tool_update_asset,
    },
    {
        "name": "qianji_create_category",
        "description": "新建分类（写入）。name 必填；type 0 支出（缺省）/ 1 收入；book 账本名或 ID（缺省默认账本）；icon 图标名可选；parent 为父分类名或 ID 时建子分类（类型须与父分类一致）。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "type": {"type": "integer"},
                "book": {"type": "string"},
                "icon": {"type": "string"},
                "parent": {"type": "string"},
            },
            "required": ["name"],
        },
        "handler": tool_create_category,
    },
    {
        "name": "qianji_update_category",
        "description": "修改分类名称或图标（写入）。id 必填，name/icon 至少给一项。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "icon": {"type": "string"},
            },
            "required": ["id"],
        },
        "handler": tool_update_category,
    },
    {
        "name": "qianji_delete_category",
        "description": "删除分类（写入）。写入后回拉核验确实消失",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_delete_category,
    },
    {
        "name": "qianji_transfer",
        "description": "资产间转账（写入）。from_asset/to_asset 为资产名称或 ID；money 为来源总出账；fee/discount 二选一，账单金额 = 出账 − |手续费或优惠| 即目标实际入账。成功标准含两资产余额变动核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_asset": {"type": "string"},
                "to_asset": {"type": "string"},
                "money": {"type": "string"},
                "fee": {"type": "string"},
                "discount": {"type": "string"},
                "remark": {"type": "string"},
                "book": {"type": "string"},
            },
            "required": ["from_asset", "to_asset", "money"],
        },
        "handler": tool_transfer,
    },
    {
        "name": "qianji_repayment",
        "description": "信用卡还款（写入，资产间划转）。参数与转账相同",
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_asset": {"type": "string"},
                "to_asset": {"type": "string"},
                "money": {"type": "string"},
                "fee": {"type": "string"},
                "discount": {"type": "string"},
                "remark": {"type": "string"},
                "book": {"type": "string"},
            },
            "required": ["from_asset", "to_asset", "money"],
        },
        "handler": tool_repayment,
    },
    {
        "name": "qianji_delete_asset",
        "description": "删除资产（写入）。asset 为资产名称或 ID。写入后回拉核验确实消失",
        "inputSchema": {
            "type": "object",
            "properties": {"asset": {"type": "string"}},
            "required": ["asset"],
        },
        "handler": tool_delete_asset,
    },
    {
        "name": "qianji_batch_modify_bills",
        "description": "批量改账（写入）：对多笔普通账单统一改分类/备注/日期/账本。ids 为账单 ID 数组；带退款/报销关联或资产关联的账单会被整体拒绝。tags 为标签 ID 数组（[] 清空）；flag 为位掩码（1=不计收支、2=不计预算，可叠加）。写入后逐笔回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"}},
                "category": {"type": "string"},
                "income": {"type": "boolean"},
                "remark": {"type": "string"},
                "date": {"type": "string"},
                "book": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "flag": {"type": "integer"},
            },
            "required": ["ids"],
        },
        "handler": tool_batch_modify,
    },
    {
        "name": "qianji_batch_delete_bills",
        "description": "批量删账（写入，不可恢复）：ids 为账单 ID 数组；带关联的账单会被整体拒绝。写入后逐笔回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["ids"],
        },
        "handler": tool_batch_delete,
    },
    {
        "name": "qianji_set_asset_hidden",
        "description": "隐藏或恢复显示资产（写入）。asset 为资产名称或 ID，hidden=true 隐藏、false 显示。已是目标状态时直接返回",
        "inputSchema": {
            "type": "object",
            "properties": {
                "asset": {"type": "string"},
                "hidden": {"type": "boolean"},
            },
            "required": ["asset", "hidden"],
        },
        "handler": tool_set_asset_hidden,
    },
    {
        "name": "qianji_saving_plans",
        "description": "存钱计划列表（只读；在 App 内创建的计划可在此查看，接口创建尚未研究通）；支持 limit/offset 分页",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            },
        },
        "handler": tool_saving_plans,
    },
    {
        "name": "qianji_repeat_tasks",
        "description": "周期记账任务列表（只读）；支持 limit/offset 分页",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            },
        },
        "handler": tool_repeat_tasks,
    },
    {
        "name": "qianji_installments",
        "description": "分期计划列表（只读）；支持 limit/offset 分页",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            },
        },
        "handler": tool_installments,
    },
    {
        "name": "qianji_tags",
        "description": "标签组与标签列表（只读；按标签组分页）；支持 limit/offset 分页",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            },
        },
        "handler": tool_tags,
    },
    {
        "name": "qianji_create_tag_group",
        "description": "新建标签组（写入）。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
        "handler": tool_create_tag_group,
    },
    {
        "name": "qianji_update_tag_group",
        "description": "修改标签组名（写入）。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
            "required": ["id", "name"],
        },
        "handler": tool_update_tag_group,
    },
    {
        "name": "qianji_delete_tag_group",
        "description": "删除标签组（写入）。写入后回拉核验确实消失",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_delete_tag_group,
    },
    {
        "name": "qianji_create_tag",
        "description": "新建标签（写入）。group 为标签组名称或 ID；color 缺省 #3B82F6。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "group": {"type": "string"},
                "color": {"type": "string"},
            },
            "required": ["name", "group"],
        },
        "handler": tool_create_tag,
    },
    {
        "name": "qianji_update_tag",
        "description": "修改标签（写入）：改名、改色或移动到另一标签组。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
                "color": {"type": "string"},
                "group": {"type": "string"},
            },
            "required": ["id"],
        },
        "handler": tool_update_tag,
    },
    {
        "name": "qianji_delete_tag",
        "description": "删除标签（写入）。写入后回拉核验确实消失",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_delete_tag,
    },
    {
        "name": "qianji_archive_tag",
        "description": "归档标签（写入）：归档后不再出现在活动标签列表。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_archive_tag,
    },
    {
        "name": "qianji_create_refund",
        "description": "对一笔普通支出退款（写入）。id 为原支出账单，money 退款金额（可部分退，累计不超过原支出）。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "money": {"type": "string"},
                "remark": {"type": "string"},
                "date": {"type": "string"},
            },
            "required": ["id", "money"],
        },
        "handler": tool_create_refund,
    },
    {
        "name": "qianji_reimburse_bill",
        "description": "报销一笔待报销（type=5）账单（写入）。money 报销金额，不超过原账单。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "money": {"type": "string"},
                "remark": {"type": "string"},
                "date": {"type": "string"},
            },
            "required": ["id", "money"],
        },
        "handler": tool_reimburse_bill,
    },
    {
        "name": "qianji_upgrade_reimbursement",
        "description": "一次性账号迁移：启用新版报销。账号级不可逆操作，只在用户明确要求时调用；未启用时报销会报 REIMBURSE_UPGRADE_REQUIRED",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_upgrade_reimbursement,
    },
    {
        "name": "qianji_cancel_reimbursement",
        "description": "取消一笔待报销账单的报销关系（写入）。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_cancel_reimbursement,
    },
    {
        "name": "qianji_search_bills",
        "description": "关键词搜索账单（只读，纯本地匹配备注/描述/分类名）。默认只返回安全摘要；支持 limit/offset 分页；include_raw_text=true 时才返回清洗、截断后的 remark/desc。输出含用户可控文本时 untrusted_data=true",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string"},
                "bookid": {"type": "string"},
                "book": {"type": "string"},
                "from": {"type": "string"},
                "to": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
                "include_raw_text": {"type": "boolean", "default": False},
            },
            "required": ["keyword"],
        },
        "handler": tool_search_bills,
    },
    {
        "name": "qianji_export_bills_csv",
        "description": "导出账单 CSV 文本（只读，纯本地生成）。bookid/book、from/to 可选；返回 csv 文本与笔数",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bookid": {"type": "string"},
                "book": {"type": "string"},
                "from": {"type": "string"},
                "to": {"type": "string"},
            },
        },
        "handler": tool_export_bills_csv,
    },
    {
        "name": "qianji_find_duplicates",
        "description": "重复账单检测（只读，纯本地）：同账本/同日/同类型/同金额/同分类/同备注的账单组。默认只返回安全摘要；支持 limit/offset 分页；include_raw_text=true 时才返回清洗、截断后的 remark/desc。输出含用户可控文本时 untrusted_data=true",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bookid": {"type": "string"},
                "book": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
                "include_raw_text": {"type": "boolean", "default": False},
            },
        },
        "handler": tool_find_duplicates,
    },
    {
        "name": "qianji_create_categories",
        "description": "批量新建分类（写入）。names 为名称数组（或逗号分隔字符串）；type 0 支出/1 收入；book 账本；parent 给出时批量建子分类。逐个回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "names": {"type": "array", "items": {"type": "string"}},
                "type": {"type": "integer"},
                "book": {"type": "string"},
                "parent": {"type": "string"},
            },
            "required": ["names"],
        },
        "handler": tool_create_categories,
    },
    {
        "name": "qianji_move_subcategory",
        "description": "把子分类迁移到另一个父分类下（写入）。id 为子分类 ID，parent 为目标父分类 ID。回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "parent": {"type": "string"}},
            "required": ["id", "parent"],
        },
        "handler": tool_move_subcategory,
    },
    {
        "name": "qianji_change_category_level",
        "description": "改分类层级（写入）：给 parent 把一级分类降为其子分类；不给 parent 把子分类升为一级。回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "parent": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_change_category_level,
    },
    {
        "name": "qianji_category_delete_check",
        "description": "删除分类前检查（只读）：返回上游的检查结果供删除前决策",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_category_delete_check,
    },
    {
        "name": "qianji_category_icons",
        "description": "分类图标库（只读）",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_category_icons,
    },
    {
        "name": "qianji_asset_delete_check",
        "description": "删除资产前检查（只读）。asset 为资产名称或 ID",
        "inputSchema": {
            "type": "object",
            "properties": {"asset": {"type": "string"}},
            "required": ["asset"],
        },
        "handler": tool_asset_delete_check,
    },
    {
        "name": "qianji_asset_info",
        "description": "资产详情（只读）。asset 为资产名称或 ID",
        "inputSchema": {
            "type": "object",
            "properties": {"asset": {"type": "string"}},
            "required": ["asset"],
        },
        "handler": tool_asset_info,
    },
    {
        "name": "qianji_reorder_assets",
        "description": "资产排序（写入）：ids 为按目标顺序排列的资产名称或 ID 数组。回拉核验顺序",
        "inputSchema": {
            "type": "object",
            "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["ids"],
        },
        "handler": tool_reorder_assets,
    },
    {
        "name": "qianji_asset_types",
        "description": "资产类型表（只读）",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_asset_types,
    },
    {
        "name": "qianji_banks",
        "description": "银行列表（只读）",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_banks,
    },
    {
        "name": "qianji_reorder_tag_groups",
        "description": "标签组排序（写入）：ids 为按目标顺序排列的标签组名称或 ID 数组。回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["ids"],
        },
        "handler": tool_reorder_tag_groups,
    },
    {
        "name": "qianji_reorder_tags",
        "description": "标签排序（写入）：ids 为按目标顺序排列的标签 ID 数组。回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["ids"],
        },
        "handler": tool_reorder_tags,
    },
    {
        "name": "qianji_set_book_hidden",
        "description": "隐藏或恢复显示账本（写入）。book 为账本名或 ID，hidden=true 隐藏、false 显示。已是目标状态时直接返回",
        "inputSchema": {
            "type": "object",
            "properties": {"book": {"type": "string"}, "hidden": {"type": "boolean"}},
            "required": ["book", "hidden"],
        },
        "handler": tool_set_book_hidden,
    },
    {
        "name": "qianji_reorder_books",
        "description": "账本排序（写入）：ids 为按目标顺序排列的账本名或 ID 数组。回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["ids"],
        },
        "handler": tool_reorder_books,
    },
    {
        "name": "qianji_book_members",
        "description": "共享账本成员列表（只读）。book 为账本名或 ID",
        "inputSchema": {
            "type": "object",
            "properties": {"book": {"type": "string"}},
        },
        "handler": tool_book_members,
    },
    {
        "name": "qianji_create_saving_plan",
        "description": "新建存钱计划（写入）。name 计划名必填；mode 缺省 custom（目标金额型，需 total 目标总金额，start/end 为 epoch 秒、start 缺省现在）；mode=fixedAmount 为定额周期型（需 amount 每期金额、frequency 周期 day/week/month/quarter/year、period 期数）；其余 mode（fixedAmount12/36、daily365、weekly52、reverseWeekly52、random）的 rule 字段集未实测，可经 rule 参数自备整表 rule 对象（rule.mode 须与 mode 一致）。载荷为 App 实体 @SerializedName 方言（2026-12-04 会员与免费账号均实测打通、无会员门槛），写入后回拉列表核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "mode": {"type": "string",
                         "enum": ["fixedAmount", "fixedAmount12",
                                  "fixedAmount36", "daily365", "weekly52",
                                  "reverseWeekly52", "random", "custom"]},
                "total": {"type": "string"},
                "amount": {"type": "string"},
                "frequency": {"type": "string",
                              "enum": ["day", "week", "month", "quarter",
                                       "year"]},
                "period": {"type": "integer"},
                "start": {"type": "integer"},
                "end": {"type": "integer"},
                "currency": {"type": "string"},
                "remark": {"type": "string"},
                "icon": {"type": "string"},
                "color": {"type": "string"},
                "rule": {"type": "object"},
            },
            "required": ["name"],
        },
        "handler": tool_create_saving_plan,
    },
    {
        "name": "qianji_saving_deposit",
        "description": "向存钱计划存入一笔（写入）。id 计划 ID，money 金额，remark/date 可选。存入不生成账本账单，写入后回拉计划 transactions 核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"}, "money": {"type": "string"},
                "remark": {"type": "string"}, "date": {"type": "string"},
            },
            "required": ["id", "money"],
        },
        "handler": tool_saving_deposit,
    },
    {
        "name": "qianji_saving_cancel_deposit",
        "description": "取消一笔存入（写入）。id 为存入记录 ID",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_saving_cancel_deposit,
    },
    {
        "name": "qianji_delete_saving_plan",
        "description": "删除存钱计划（写入）。delete_bills=true 时同时删除关联账单。回拉核验消失",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"}, "delete_bills": {"type": "boolean"},
            },
            "required": ["id"],
        },
        "handler": tool_delete_saving_plan,
    },
    {
        "name": "qianji_toggle_repeat_task",
        "description": "开关周期记账任务（写入）。任务可通过 qianji_create_repeat_task 创建，也可先在 App 中创建；返回切换前后的任务状态",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_toggle_repeat_task,
    },
    {
        "name": "qianji_create_repeat_task",
        "description": "新建周期记账任务（写入，会员功能）。money 金额、category 分类名或 ID、repeat_type 周期类型（day/week/month/year/workday/bystep）、repeat_values 周期值整数数组（如每月 1 号为 [1]、每周一和周三为 [1, 3]）、start_date 开始执行日期 yyyy-MM-dd 必填；type 为 0 支出（缺省）/1 收入；book 账本名或 ID（缺省默认账本）；remark 备注、from_asset_id 付款资产 ID、target_asset_id 收款资产 ID、end_date 结束日期、end_count 执行次数上限可选。载荷为 App 实体 @SerializedName 方言（2026-12-04 会员账号实测打通），写入后回拉任务列表核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "money": {"type": "string"},
                "category": {"type": "string"},
                "repeat_type": {"type": "string",
                                "enum": ["day", "week", "month", "year",
                                         "workday", "bystep"]},
                "repeat_values": {"type": "array",
                                  "items": {"type": "integer"}},
                "start_date": {"type": "string"},
                "type": {"type": "integer", "enum": [0, 1]},
                "book": {"type": "string"},
                "remark": {"type": "string"},
                "from_asset_id": {"type": "string"},
                "target_asset_id": {"type": "string"},
                "end_date": {"type": "string"},
                "end_count": {"type": "integer"},
            },
            "required": ["money", "category", "repeat_type",
                         "repeat_values", "start_date"],
        },
        "handler": tool_create_repeat_task,
    },
    {
        "name": "qianji_delete_repeat_task",
        "description": "删除周期记账任务（写入）。回拉核验消失",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_delete_repeat_task,
    },
    {
        "name": "qianji_reset_repeat_count",
        "description": "重置周期记账任务计数（写入）",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_reset_repeat_count,
    },
    {
        "name": "qianji_create_installment",
        "description": "新建分期计划（写入；须挂信用卡资产）。asset_id 信用卡资产 ID、money 分期总金额、category 分类名或 ID、count 总期数、start_date 首期消费日期 yyyy-MM-dd 必填；fee 总手续费（缺省 0）、fee_type 分摊方式 ave 平均（缺省）/first/last、name 计划名、remark 备注、book 账本名或 ID 可选。载荷为 App 实体 @SerializedName 方言（starttime/feetype，2026-12-04 会员与免费账号均实测打通、无会员门槛）；创建会立即生成首期账单（返回 bill_ids），核验以提交响应 {install, bills} 为准（单期计划创建即完结、不进分期列表，listed 字段如实标注）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "asset_id": {"type": "string"},
                "money": {"type": "string"},
                "category": {"type": "string"},
                "count": {"type": "integer"},
                "start_date": {"type": "string"},
                "fee": {"type": "string"},
                "fee_type": {"type": "string",
                             "enum": ["ave", "first", "last"]},
                "name": {"type": "string"},
                "remark": {"type": "string"},
                "book": {"type": "string"},
            },
            "required": ["asset_id", "money", "category", "count",
                         "start_date"],
        },
        "handler": tool_create_installment,
    },
    {
        "name": "qianji_delete_installment",
        "description": "删除分期计划（写入）。活跃列表中的计划回拉核验消失；单期/已满额计划不在列表中，删除请求照常提交但无法回拉核验（返回 verified=false 并注明）。删除计划不删已生成的账单",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_delete_installment,
    },
    {
        "name": "qianji_prepay_installment",
        "description": "分期提前还款（写入）：payload 为提前还款参数对象（字段口径待 App 样本确证，本工具透传提交）",
        "inputSchema": {
            "type": "object",
            "properties": {"payload": {"type": "object"}},
            "required": ["payload"],
        },
        "handler": tool_prepay_installment,
    },
    {
        "name": "qianji_book_invite_code",
        "description": "生成/获取共享账本邀请码。book 为账本名或 ID",
        "inputSchema": {
            "type": "object",
            "properties": {"book": {"type": "string"}},
        },
        "handler": tool_book_invite_code,
    },
    {
        "name": "qianji_book_info_by_code",
        "description": "按邀请码查看账本信息（只读，不加入账本）",
        "inputSchema": {
            "type": "object",
            "properties": {"code": {"type": "string"}},
            "required": ["code"],
        },
        "handler": tool_book_info_by_code,
    },
    {
        "name": "qianji_book_types",
        "description": "账本类型表（只读）",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_book_types,
    },
    {
        "name": "qianji_user_cards",
        "description": "卡包卡片列表（只读；usercard：银行卡/存折/债券/信用卡的卡号整理器，非资产）。卡号默认脱敏，include_sensitive=true 才返回完整卡号",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_sensitive": {"type": "boolean"},
            },
        },
        "handler": tool_user_cards,
    },
    {
        "name": "qianji_create_user_card",
        "description": "新建卡包卡片（写入）。cardno 卡号必填；type 0=普通（默认）/1=信用卡/2=存折/3=债券/4=其他；bank/owner/remark 可选。卡号默认脱敏，include_sensitive=true 才在返回中显示完整卡号。服务端会给卡号加空格分段。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cardno": {"type": "string"},
                "type": {"type": "integer", "enum": [0, 1, 2, 3, 4]},
                "bank": {"type": "string"},
                "owner": {"type": "string"},
                "remark": {"type": "string"},
                "include_sensitive": {"type": "boolean"},
            },
            "required": ["cardno"],
        },
        "handler": tool_create_user_card,
    },
    {
        "name": "qianji_update_user_card",
        "description": "修改卡包卡片（写入）。id 必填；cardno/type/bank/owner/remark 只改给出的项。卡号默认脱敏，include_sensitive=true 才在返回中显示完整卡号。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "cardno": {"type": "string"},
                "type": {"type": "integer", "enum": [0, 1, 2, 3, 4]},
                "bank": {"type": "string"},
                "owner": {"type": "string"},
                "remark": {"type": "string"},
                "include_sensitive": {"type": "boolean"},
            },
            "required": ["id"],
        },
        "handler": tool_update_user_card,
    },
    {
        "name": "qianji_delete_user_card",
        "description": "删除卡包卡片（写入）。id 必填；删除后回拉确认不存在",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        "handler": tool_delete_user_card,
    },
    {
        "name": "qianji_reorder_user_cards",
        "description": "卡包卡片排序（写入）。ids 为卡片 ID 数组，按给定顺序提交；回拉顺序核验",
        "inputSchema": {
            "type": "object",
            "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["ids"],
        },
        "handler": tool_reorder_user_cards,
    },
    {
        "name": "qianji_reorder_categories",
        "description": "分类排序（写入）。groups 为数字嵌套数组：第一组为顶层分类 ID 顺序，其后每组为一个父分类的子分类 ID 顺序；服务端按下标重写 sort。写入后回拉 sort 与顺序核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "groups": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
            },
            "required": ["groups"],
        },
        "handler": tool_reorder_categories,
    },
    {
        "name": "qianji_create_credit_asset",
        "description": "新建信用卡资产（写入，type=2/stype=21）。name/money 必填；statedate 账单日、paydate 还款日（字符串：\"5\"=当月 5 号、\"5d\"=次月 5 号）、statein 出账日账单归属开关（0=算当期、1=算上一期；不是免息期天数——免息期由 App 按账单日/还款日现算、不落库）、limit 额度必填；credit 信息原样落库。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "money": {"type": "string"},
                "statedate": {"type": "integer", "description": "账单日 1-31"},
                "paydate": {"type": "string", "description": "还款日：纯数字=当月该日，带 d 后缀=次月该日（如 5d）"},
                "statein": {"type": "integer", "description": "出账日账单归属开关：0=算当期（默认），1=算上一期；只能是 0 或 1"},
                "limit": {"type": "number"},
                "currency": {"type": "string"},
            },
            "required": ["name", "money", "statedate", "paydate", "statein", "limit"],
        },
        "handler": tool_create_credit_asset,
    },
    {
        "name": "qianji_set_asset_statend",
        "description": "设置资产统计截止月（写入，仅隐藏资产可用）。asset 为资产名称或 ID，month 为 YYYYMM（如 202612）；落 extra.emonth。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"asset": {"type": "string"}, "month": {"type": "string"}},
            "required": ["asset", "month"],
        },
        "handler": tool_set_asset_statend,
    },
    {
        "name": "qianji_update_user_profile",
        "description": "改个人资料（写入）。name 或 avatar 至少给一个；只含变更字段提交。写入后回拉核验",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "avatar": {"type": "string"}},
        },
        "handler": tool_update_user_profile,
    },
    {
        "name": "qianji_login_records",
        "description": "账号登录记录（只读）",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_login_records,
    },
    {
        "name": "qianji_user_profile",
        "description": "个人资料与账号配置（只读，取自初始化信息）",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_user_profile,
    },
    {
        "name": "qianji_stats",
        "description": "本地统计指定范围的收支、分类汇总与月度趋势（只读，基于全量拉取后本地计算；退款在发生期抵扣原分类支出，转账/还款/报销单列）。不传 bookid = 全部账本合计；传 bookid 只统计该账本",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bookid": {"type": "string"},
                "from": {"type": "string"},
                "to": {"type": "string"},
            },
        },
        "handler": tool_stats,
    },
]

TOOL_MAP = {t["name"]: t for t in TOOLS}

# 所有非只读工具都只由 CLI 提供；额外保留已移除的导入工具名，
# 让旧客户端调用时也能得到明确的 CLI_ONLY 提示。
CLI_ONLY_TOOLS = (
    {t["name"] for t in TOOLS if t["name"] not in READ_ONLY_TOOLS}
    | {
        "qianji_import_file",
        "qianji_import_template",
        "qianji_import_delete_pack",
        "qianji_import_platforms",
        "qianji_import_packs",
        "qianji_import_pack_bills",
    }
)
MCP_TOOLS = [t for t in TOOLS if t["name"] in READ_ONLY_TOOLS]

_MAX_REQUEST_BYTES = 1024 * 1024
_MAX_ARRAY_ITEMS = 1000


def _tool_annotations(name):
    return {
        "readOnlyHint": name in READ_ONLY_TOOLS,
        "destructiveHint": name in DESTRUCTIVE_TOOLS,
    }


def _listed_tool(tool):
    item = {
        "name": tool["name"],
        "description": tool["description"],
        "inputSchema": deepcopy(tool["inputSchema"]),
        "annotations": _tool_annotations(tool["name"]),
    }
    if tool["name"] in DESTRUCTIVE_TOOLS:
        properties = item["inputSchema"].setdefault("properties", {})
        properties["confirm"] = {
            "type": "boolean",
            "description": "破坏性操作必须显式传 true 才会执行",
        }
    return item


def _serialize_limited(payload, limit=_MAX_RESULT_CHARS):
    """按块序列化，超过安全长度时不再保留完整输出。"""
    encoder = json.JSONEncoder(ensure_ascii=True, indent=2)
    chunks = []
    size = 0
    for chunk in encoder.iterencode(payload):
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return "".join(chunks)


def make_result(payload):
    text = _serialize_limited(payload)
    if text is None:
        untrusted = payload.get("untrusted_data", True) if isinstance(
            payload, dict) else True
        text = json.dumps({
            "truncated": True,
            "reason": "RESULT_TOO_LARGE",
            "message": (
                f"结果超过安全长度 {_MAX_RESULT_CHARS} 字符；"
                "请减小 limit 并增大 offset 分批读取"),
            "max_chars": _MAX_RESULT_CHARS,
            "retry_with": {"arguments": ["limit", "offset"]},
            "untrusted_data": bool(untrusted),
        }, ensure_ascii=True, indent=2)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": False,
    }


def make_error(code, message, details=None):
    stable_code = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(code)).strip("_")[:64]
    stable_code = stable_code or "ERROR"
    display = _safe_error_text(stable_code, message)
    error = {
        "code": stable_code,
        "message": display,
    }
    if details:
        error["details"] = _clean_output_value(details)
    payload = {
        "error": error,
        "untrusted_data": True,
    }
    return {
        "content": [{
            "type": "text",
            "text": json.dumps(payload, ensure_ascii=True, indent=2),
        }],
        "isError": True,
    }


def _safe_error_text(code, message):
    stable_code = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(code)).strip("_")[:64]
    stable_code = stable_code or "ERROR"
    short_message = _clean_untrusted_text(message, _ERROR_TEXT_LIMIT)
    if not short_message:
        short_message = "操作失败"
    return f"[{stable_code}] {short_message}"


def _clean_request_id(value):
    """Keep JSON-RPC ids scalar/safe; reject surrogates and non-scalar values."""
    if value is None:
        return None
    if isinstance(value, str):
        return _clean_untrusted_text(value, 128)
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return None


def _rpc_error(rid, code, message):
    return {
        "jsonrpc": "2.0",
        "id": _clean_request_id(rid),
        "error": {"code": code, "message": message},
    }


def _tool_error(rid, code, message, details=None):
    return {"jsonrpc": "2.0", "id": _clean_request_id(rid),
            "result": make_error(code, message, details=details)}


def _validate_value(value, schema, path):
    """校验 JSON Schema 的顶层类型，并递归校验数组/对象子项。"""
    expected = schema.get("type")
    if expected == "boolean":
        if type(value) is not bool:
            return f"{path} 必须是布尔值"
    elif expected == "string":
        if not isinstance(value, str):
            return f"{path} 必须是字符串"
    elif expected == "integer":
        if type(value) is not int:
            return f"{path} 必须是整数"
    elif expected == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"{path} 必须是数字"
        if isinstance(value, float) and not math.isfinite(value):
            return f"{path} 必须是有限数字"
    elif expected == "array":
        if not isinstance(value, list):
            return f"{path} 必须是数组"
        if len(value) > _MAX_ARRAY_ITEMS:
            return f"{path} 最多允许 {_MAX_ARRAY_ITEMS} 项"
        item_schema = schema.get("items")
        if item_schema:
            for index, item in enumerate(value):
                error = _validate_value(item, item_schema, f"{path}[{index}]")
                if error:
                    return error
    elif expected == "object":
        if not isinstance(value, dict):
            return f"{path} 必须是对象"
        return _validate_object(value, schema, path)
    enum = schema.get("enum")
    if enum is not None and value not in enum:
        choices = ", ".join(str(x) for x in enum)
        return f"{path} 必须是以下值之一：{choices}"
    if expected in ("integer", "number"):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if minimum is not None and value < minimum:
            return f"{path} 不能小于 {minimum}"
        if maximum is not None and value > maximum:
            return f"{path} 不能大于 {maximum}"
    return None


def _validate_object(value, schema, path):
    required = schema.get("required") or []
    for key in required:
        if key not in value:
            return f"{path}.{key} 为必填项"
    properties = schema.get("properties") or {}
    for key, child_schema in properties.items():
        if key not in value:
            continue
        error = _validate_value(value[key], child_schema, f"{path}.{key}")
        if error:
            return error
    return None


def _validate_tool_arguments(tool, args):
    return _validate_value(args, tool["inputSchema"], "arguments")


def handle(request):
    if not isinstance(request, dict):
        return _rpc_error(None, -32600, "Invalid Request: JSON-RPC 顶层必须是对象")
    response = _handle_request(request)
    # JSON-RPC notifications have no id and must never receive a response,
    # including method errors and validation errors.
    return None if "id" not in request else response


def _handle_request(request):
    if not isinstance(request, dict):
        return _rpc_error(None, -32600, "Invalid Request: JSON-RPC 顶层必须是对象")
    method = request.get("method")
    rid = _clean_request_id(request.get("id"))
    if not isinstance(method, str):
        return _rpc_error(rid, -32600, "Invalid Request: method 必须是字符串")
    if "params" in request and not isinstance(request["params"], dict):
        return _rpc_error(rid, -32602, "Invalid params: params 必须是对象")
    params = request.get("params", {})
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "tools": [
                    _listed_tool(t)
                    for t in MCP_TOOLS
                    if _tool_allowed(t["name"])
                ]
            },
        }
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            return _tool_error(rid, "PARAM", "tools/call name 必须是字符串")
        args = params.get("arguments", {})
        if not isinstance(args, dict):
            return _tool_error(rid, "PARAM", "arguments 必须是对象")
        if name in CLI_ONLY_TOOLS:
            return _tool_error(
                rid, "CLI_ONLY",
                "该工具仅由 CLI 提供；MCP 不暴露该工具",
            )
        tool = TOOL_MAP.get(name)
        if tool is None:
            return _tool_error(
                rid, "TOOL_NOT_FOUND",
                "未知工具；请先调用 tools/list 查看可用工具",
            )
        if _toolset_mode() != "full" and name not in CORE_TOOLS:
            return _tool_error(
                rid, "TOOLSET",
                "该工具不在默认 core 工具集中；"
                "如确需使用，请设置 QIANJI_MCP_TOOLSET=full 后重启服务",
            )
        # 纵深防御：即使未来有工具漏进 CLI_ONLY，也不能在 MCP 执行非只读工具。
        if name not in READ_ONLY_TOOLS:
            return _tool_error(
                rid, "CLI_ONLY", "该工具仅由 CLI 提供；MCP 永远只读")
        validation_error = _validate_tool_arguments(tool, args)
        if validation_error:
            return _tool_error(rid, "PARAM", validation_error)
        if name in DESTRUCTIVE_TOOLS and args.get("confirm") is not True:
            return _tool_error(
                rid, "CONFIRM_REQUIRED",
                "破坏性操作需要确认目标后以 confirm=true 重新调用",
            )
        try:
            payload = tool["handler"](args)
            return {"jsonrpc": "2.0", "id": rid, "result": make_result(payload)}
        except QianjiError as e:
            return _tool_error(rid, e.code, e.message, details=e.details)
        except Exception:
            return _tool_error(
                rid, "INTERNAL",
                "工具执行失败；未返回内部异常详情",
            )
    return _rpc_error(rid, -32601, "Method not found")


def _process_line(raw):
    """解析并处理一行 stdio 请求；任何异常都转换为 JSON-RPC error。"""
    if isinstance(raw, bytes):
        if len(raw) > _MAX_REQUEST_BYTES:
            return _rpc_error(None, -32600, "Invalid Request: 请求行超过 1 MiB")
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError:
            return _rpc_error(None, -32700, "Parse error: 请求不是有效 UTF-8")
    else:
        line = str(raw)
        try:
            encoded_len = len(line.encode("utf-8"))
        except UnicodeEncodeError:
            return _rpc_error(None, -32700, "Parse error: 请求不是有效 UTF-8")
        if encoded_len > _MAX_REQUEST_BYTES:
            return _rpc_error(None, -32600, "Invalid Request: 请求行超过 1 MiB")
    if not line.strip():
        return None
    try:
        request = json.loads(line)
    except Exception:
        return _rpc_error(None, -32700, "Parse error")
    try:
        return handle(request)
    except Exception:
        rid = _clean_request_id(request.get("id")) if isinstance(request, dict) else None
        return _rpc_error(rid, -32603, "Internal error")


def _line_oversized(raw):
    if isinstance(raw, bytes):
        return len(raw) > _MAX_REQUEST_BYTES
    try:
        return len(str(raw).encode("utf-8")) > _MAX_REQUEST_BYTES
    except UnicodeEncodeError:
        return False


def _drain_line(stream, is_bytes):
    newline = b"\n" if is_bytes else "\n"
    empty = b"" if is_bytes else ""
    while True:
        chunk = stream.readline(_MAX_REQUEST_BYTES + 1)
        if chunk == empty or chunk.endswith(newline):
            return


def main():
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    while True:
        raw = stream.readline(_MAX_REQUEST_BYTES + 1)
        if raw == b"" or raw == "":
            break
        response = _process_line(raw)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=True) + "\n")
            sys.stdout.flush()
        if _line_oversized(raw) and not raw.endswith(b"\n" if isinstance(raw, bytes) else "\n"):
            _drain_line(stream, isinstance(raw, bytes))


if __name__ == "__main__":
    main()
