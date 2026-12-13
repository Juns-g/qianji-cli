# -*- coding: utf-8 -*-
"""
多币种只读视图：资产折算汇总（assets --fx）与按账单重算余额（fx-audit）。

纯函数、只读，不发请求。账单 money 的口径见 README「多币种」：
- 普通支出/待报销（0/5）：资产 −money；收入（1）、退款（20）、报销入账（21）：资产 +money；
- 转账/信用卡还款（2/3）：转出资产 −(money + max(transfee, 0))，转入资产 +tv（跨币种 curr 带 ts/tv 时）
  否则 +(money + max(−transfee, 0))——手续费由转出方多付、优惠由转入方多收（作者账号账单重算验证）；
- 其余类型（4/6/7/9/10/11/22 等）含义未确认，不计入，单列计数。
"""
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN

LIABILITY_ASSET_TYPES = ("2", "5")  # 信用卡 / 借贷
_OUT_TYPES = ("0", "5")
_IN_TYPES = ("1", "20", "21")
_TRANSFER_TYPES = ("2", "3")


def _dec(value, default=None):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return default


def _extra(obj):
    extra = obj.get("extra")
    if isinstance(extra, str) and extra.strip().startswith("{"):
        try:
            extra = json.loads(extra)
        except ValueError:
            return {}
    return extra if isinstance(extra, dict) else {}


def asset_currency(asset, base):
    return str(asset.get("currency") or "").strip() or base


def fx_summary(assets, prices, base):
    """每个资产原币余额 + 按当前 baseprice 折本位币；按币种合计与总计。"""
    rows, by_currency = [], {}
    totals = {"assets": Decimal("0"), "liabilities": Decimal("0"),
              "net": Decimal("0"), "not_counted": Decimal("0")}
    missing_price = set()
    for a in assets:
        cur = asset_currency(a, base)
        money = _dec(a.get("money"), Decimal("0"))
        price = prices.get(cur)
        if price is None:
            missing_price.add(cur)
            base_value = None
        else:
            base_value = (money * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        incount = str(a.get("incount", "1")) not in ("0", "False", "false")
        liability = str(a.get("type")) in LIABILITY_ASSET_TYPES or money < 0
        rows.append({
            "id": str(a.get("id")), "name": a.get("name"), "type": str(a.get("type")),
            "currency": cur, "money": format(money, "f"),
            "baseprice": None if price is None else format(price, "f"),
            "base_value": None if base_value is None else format(base_value, "f"),
            "incount": incount, "liability": liability,
        })
        slot = by_currency.setdefault(cur, {"currency": cur, "money": Decimal("0"),
                                            "base_value": Decimal("0"), "count": 0})
        slot["money"] += money
        slot["count"] += 1
        if base_value is not None:
            slot["base_value"] += base_value
            if not incount:
                totals["not_counted"] += base_value
            elif liability:
                totals["liabilities"] += base_value
            else:
                totals["assets"] += base_value
    totals["net"] = totals["assets"] + totals["liabilities"]
    return {
        "base": base,
        "assets": rows,
        "by_currency": [
            {"currency": s["currency"], "count": s["count"], "money": format(s["money"], "f"),
             "base_value": format(s["base_value"], "f")}
            for s in sorted(by_currency.values(), key=lambda s: s["currency"])],
        "totals": {k: format(v, "f") for k, v in totals.items()},
        "missing_price": sorted(missing_price),
    }


def recompute_balances(assets, bills):
    """按账单重算每个资产余额：initmoney + 各类账单影响。"""
    index = {}
    asset_currency = {}
    for a in assets:
        init = _dec(_extra(a).get("initmoney"))
        asset_currency[str(a.get("id"))] = a.get("currency") or None
        index[str(a.get("id"))] = {
            "actual": _dec(a.get("money"), Decimal("0")),
            "init": init, "delta": Decimal("0"), "count": 0,
            "tv_mismatch": 0, "tv_delta": Decimal("0"),
        }
    unknown_types, bad_rows = {}, 0

    def bump(aid, amount):
        slot = index.get(str(aid))
        if slot is not None:
            slot["delta"] += amount
            slot["count"] += 1

    for b in bills:
        t = str(b.get("type"))
        money = _dec(b.get("money"))
        if money is None:
            bad_rows += 1
            continue
        extra = _extra(b)
        if t in _OUT_TYPES or t in _IN_TYPES:
            # 历史账单（官方 App 写入）按 money 记账；但 curr.ts 等于资产币种且 tv≠money
            # 的行口径不一致（服务端接口写入时按 tv 入账，2026-12-13 实测），单独标出。
            sign = Decimal("-1") if t in _OUT_TYPES else Decimal("1")
            bump(b.get("assetid"), sign * money)
            curr = extra.get("curr") if isinstance(extra.get("curr"), dict) else None
            cur = asset_currency.get(str(b.get("assetid")))
            tv = _dec(curr.get("tv")) if curr and cur and curr.get("ts") == cur else None
            if tv is not None and tv != money:
                slot = index.get(str(b.get("assetid")))
                if slot is not None:
                    slot["tv_mismatch"] += 1
                    slot["tv_delta"] += sign * (tv - money)
        elif t in _TRANSFER_TYPES:
            fee = _dec(extra.get("transfee"), Decimal("0"))
            bump(b.get("fromid"), -(money + max(fee, Decimal("0"))))
            curr = extra.get("curr") if isinstance(extra.get("curr"), dict) else None
            target = money + max(-fee, Decimal("0"))
            if curr and curr.get("ts") and curr.get("tv") is not None \
                    and curr.get("ts") != curr.get("ss"):
                target = _dec(curr.get("tv"), money)
            bump(b.get("targetid"), target)
        else:
            unknown_types[t] = unknown_types.get(t, 0) + 1
    rows = []
    for aid, slot in index.items():
        start = slot["init"] if slot["init"] is not None else Decimal("0")
        computed = start + slot["delta"]
        rows.append({
            "id": aid, "actual": format(slot["actual"], "f"),
            "initmoney": None if slot["init"] is None else format(slot["init"], "f"),
            "recomputed": format(computed, "f"),
            "diff": format(slot["actual"] - computed, "f"),
            "bills": slot["count"],
            "tv_mismatch_bills": slot["tv_mismatch"],
            "diff_if_tv": format(slot["actual"] - computed - slot["tv_delta"], "f"),
        })
    return {"assets": rows, "unknown_types": unknown_types, "bad_rows": bad_rows}


def bill_effects(bill):
    """单笔账单对资产余额的预期影响：返回 [(asset_id, delta)]；类型未确认返回 None。

    口径同 recompute_balances：0/5 减、1/20/21 加、2/3 两腿（手续费转出方多付、
    优惠转入方多收、跨币种转入按 tv）。
    """
    t = str(bill.get("type"))
    money = _dec(bill.get("money"))
    if money is None:
        return None
    extra = _extra(bill)
    if t in _OUT_TYPES:
        return [(str(bill.get("assetid", "-1")), -money)]
    if t in _IN_TYPES:
        return [(str(bill.get("assetid", "-1")), money)]
    if t in _TRANSFER_TYPES:
        fee = _dec(extra.get("transfee"), Decimal("0"))
        curr = extra.get("curr") if isinstance(extra.get("curr"), dict) else None
        target = money + max(-fee, Decimal("0"))
        if curr and curr.get("ts") and curr.get("tv") is not None \
                and curr.get("ts") != curr.get("ss"):
            target = _dec(curr.get("tv"), money)
        return [(str(bill.get("fromid", "-1")), -(money + max(fee, Decimal("0")))),
                (str(bill.get("targetid", "-1")), target)]
    return None
