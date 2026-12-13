#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
钱迹私有后端客户端的 clean-room Python 实现。

本模块只依据互操作所需的协议事实、公开文档和可观察请求/响应结果实现；
不包含官方二进制、官方客户端源码或未授权第三方源码。协议常量、
请求装配、签名计算和错误映射由本项目独立实现，来源与许可说明见
PROVENANCE.md 和 THIRD_PARTY_NOTICES.md。

传输层约束：服务端按全小写请求头名读取画像字段，Python 标准库的
urllib 会规范化头名大小写，因此这里使用 http.client 原样发送头名。

约束：
- MCP 只读；写操作仅在 CLI 暴露，并在提交后回拉核验。
- ID 与金额按字符串/Decimal 无损处理。
- 未知结构 fail closed；写结果不明确时绝不报告成功。
- 密码只在登录调用时即时摘要，明文不落盘、不进日志。
"""
import base64
import csv
import hashlib
import http.client
import json
import os
import re
import ssl
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager

try:
    import fcntl
except ImportError:  # Windows fallback: thread lock still applies
    fcntl = None

BASE_URL = "https://api.qianjiapp.com"
API_MAX_RESPONSE_BYTES = 32 * 1024 * 1024

# 分类在 App 侧的出现时延（2026-12-03 研究确证）：
# App 分类只存本地库，全量拉 /category/listv2 更新，但非强制刷新有本地
# 30 分钟节流；账单页下拉刷新不碰分类。建分类后已登录设备最迟约 30 分钟
# 后打开记账页时才自动出现，立即看需去分类管理页下拉刷新或重新登录。
CATEGORY_SYNC_NOTE = ("App 里最迟约 30 分钟后打开记账页时自动出现；"
                      "立即看可在分类管理页下拉刷新或重新登录")

# 设备/版本画像。服务端按全小写头名读取这些字段。
# default：作者本人账号 2026-12-13 黑盒实测可用的安卓画像（全部接口 ec=200）；
# berbai：上游 BerBai/qianji-mcp v1.1.1 的原画像，可用 QIANJI_PROFILE=berbai 回退。
# 单字段可用 QIANJI_PROFILE_<字段大写>（如 QIANJI_PROFILE_VSN）覆盖。
_PROFILES = {
    "default": {
        "fields": (
            ("pkg", "com.mutangtech.qianji"),
            ("vs", "1234"),
            ("vsn", "4.5.4"),
            ("os", "1"),
            ("osvs", "36"),
            ("clang", "zh"),
            ("cregion", "CN"),
            ("timezoneoffset", "28800"),
            ("mk", "guanwang"),
            ("devbrand", "vivo"),
            ("devname", "V2324A"),
            ("accept", "application/json"),
            ("user-agent", "Qianji/4.5.4 (Android 16)"),
        ),
        "content_type": "application/x-www-form-urlencoded; charset=UTF-8",
        # 每个请求都带 htoken: 1（与实测请求一致）。
        "htoken_all": True,
        "clock_offset": 9015591,
    },
    "berbai": {
        "fields": (
            ("pkg", "com.mutangtech.qianji"),
            ("vs", "1207"),
            ("vsn", "4.5.1b3"),
            ("os", "1"),
            ("osvs", "36"),
            ("clang", "zh"),
            ("cregion", "CN"),
            ("timezoneoffset", "28800"),
            ("mk", "beta"),
            ("devbrand", "MCP"),
            ("devname", "MCP"),
        ),
        "content_type": "application/x-www-form-urlencoded",
        "htoken_all": False,
        "clock_offset": 9081127,
    },
}
_PROFILE_OVERRIDABLE = ("pkg", "vs", "vsn", "os", "osvs", "clang", "cregion",
                        "timezoneoffset", "mk", "devbrand", "devname")


def resolve_profile(name=None, env=None):
    """返回 {"name", "fields"(有序元组), "content_type", "htoken_all", "clock_offset"}。"""
    env = os.environ if env is None else env
    name = (name or env.get("QIANJI_PROFILE") or "default").strip().lower()
    if name not in _PROFILES:
        raise QianjiError(
            "PROFILE", f"未知设备画像 {name}；可选：{', '.join(sorted(_PROFILES))}")
    base = _PROFILES[name]
    fields = []
    for key, value in base["fields"]:
        if key in _PROFILE_OVERRIDABLE:
            override = env.get("QIANJI_PROFILE_" + key.upper())
            if override:
                value = override.strip()
        fields.append((key, value))
    profile = dict(base)
    profile["name"] = name
    profile["fields"] = tuple(fields)
    return profile


# 兼容旧名：模块级默认画像字段（不含环境变量覆盖）。
_CLIENT_PROFILE_FIELDS = _PROFILES["default"]["fields"]
_CLIENT_PROFILE = dict(_CLIENT_PROFILE_FIELDS)

# 这些路由需要额外的 htoken 请求头。
_HEADER_TOKEN_PATHS = frozenset({
    "/syncv2/pull", "/bill/syncall", "/tag/list",
})

_ERROR_TEXT = {
    8888: "上游未接受当前登录态或账号凭据；请重新登录并核对邮箱与密码",
    400404: "请求签名未通过；请校准本机时间并确认客户端协议版本",
    9002: "上游未完成请求；常见原因是参数被拒绝或短时过载，请核查后再试",
    5: "上游接口不存在或已变更",
}

# ---------- 普通用户 vs 会员：权限边界（单一事实源） ----------
# 权限边界：把普通用户可执行的操作落到工具层——越权操作在
# 前端（client 层）发出任何业务请求之前就拦掉；服务端 8888/9002 的
# 翻译只作兜底（档位识别不了或服务端规则变化时）。README 与接口文档
# 的同名表格与本表保持一致，改口径先改这里。
# 证据分级：实证 = App 亲验或本工具在测试账号实测；官方清单 =
# 官方会员页所列会员功能；未验 = 无会员账号、未实测。
FREE_TAG_LIMIT = 6  # 普通用户标签总数上限（实证）

ENTITLEMENTS = [
    {"feature": "标签总数", "free": f"上限 {FREE_TAG_LIMIT} 个",
     "member": "未验",
     "evidence": "实证：App 亲验 + 2026-12-03 探针堆到 7 个后 App 标签页空白",
     "enforcement": "create_tag 提交前计数拦截（普通用户口径）"},
    {"feature": "每笔账单标签数", "free": "限 1 个", "member": "可用",
     "evidence": "实证：App 亲验 + 服务端行为吻合（免费 2 个以上整段 extra 被丢弃）；2026-12-04 会员账号双标签账单回拉两 ID 齐全",
     "enforcement": "新建/改账/批量改账提交前拦截（普通用户口径）"},
    {"feature": "预算", "free": "不可用（服务端回 8888）", "member": "可用",
     "evidence": "官方清单 + 服务端实测（创建/列表均回 8888 明示升级会员）；2026-12-04 会员账号 /budget/list 正常返回；同日测试账本内 /budget/submitv2 建/删分类预算实测成功（changelist 为 (bookid, flts) 范围全量替换集，删除=整集剔除、空集传 \"[]\"）；2026-12-04 免费账号用现 client 复核坐实：/budget/list 回 8888「请升级会员后再使用此功能」，budget_set 写流程第一步拉全量集合即被拒——读+写门槛坐实（免费账号实测）",
     "enforcement": "budget_list / budget_set / budget_delete 前端拦截；服务端 8888 翻译兜底"},
    {"feature": "多账本（创建/隐藏/排序）", "free": "不可用（创建回 8888）",
     "member": "可用",
     "evidence": "官方清单 + 服务端实测（book/submit 回 8888「请升级会员」）；2026-12-04 会员账号 /book/submit 建测试账本成功；同日 set_book_hidden / reorder_books 以测试账本为靶实测通过（隐藏/还原、排序移位/还原均回拉核验，基线顺序逐项还原）",
     "enforcement": "set_book_hidden / reorder_books 前端拦截（创建账本工具未提供）"},
    {"feature": "共享账本（成员/邀请码）", "free": "不可用", "member": "可用",
     "evidence": "官方清单；2026-12-04 会员账号 members/invitecode 实测通过（个人账本取不到邀请码是账本类型限制）",
     "enforcement": "book_members / book_invite_code 前端拦截"},
    {"feature": "周期记账", "free": "不可用", "member": "可用",
     "evidence": "官方清单 + 实测坐实：2026-12-04 会员账号按实体 @SerializedName 方言载荷（data.start / repeat.value / fromid / targetid）提交成功、回拉一致、删除干净；免费账号未实测创建、维持保守拦截",
     "enforcement": "create/toggle/delete/reset_repeat 前端拦截（普通用户口径）"},
    {"feature": "分期管理", "free": "可用", "member": "可用",
     "evidence": "官方清单曾列会员功能，但实测无门槛：2026-12-04 会员账号按实体 @SerializedName 方言载荷（starttime / feetype=\"ave\"）/installment/submit 实测成功：首期账单自动生成、可定位可删、信用卡余额还原；单期计划创建即完结、不进 list（status=-1）；同日免费测试账号同载荷实测提交成功、生成账单可删、余额还原——无会员门槛（免费账号实测）",
     "enforcement": "无前端拦截（免费/会员均可写，2026-12-04 免费账号实测坐实）"},
    {"feature": "存钱计划（写入）", "free": "可用",
     "member": "可用",
     "evidence": "2026-12-04 结案：9002 真因是旧载荷方言错误——rule 缺 mode 键、FixedAmount 的 startInSec 应为 start（实体 @SerializedName 方言），残缺 rule 被服务端前置校验以 9002 拒；修正载荷后会员账号 submit/deposit/delete 全链路实测通过、零残留（非会员门槛、非整族拦截）；2026-12-04 免费测试账号用修正载荷 submit/deposit/delete 全链路实测通过、列表归零——存钱无会员门槛",
     "enforcement": "无前端拦截（免费/会员均可写，2026-12-04 免费账号实测坐实）"},
    {"feature": "资产负债表 & 资产趋势", "free": "不可用", "member": "可用",
     "evidence": "官方清单", "enforcement": "工具未提供该功能"},
    {"feature": "账单图片", "free": "不可用", "member": "可用",
     "evidence": "官方清单", "enforcement": "工具不处理图片字段"},
    {"feature": "高级导出", "free": "不可用", "member": "可用",
     "evidence": "官方清单", "enforcement": "工具未提供该功能（本地 CSV 导出为本地功能、不受限）"},
]

# 已知会员门控端点（路径 → 功能名），供 call() 的服务端码翻译兜底用。
MEMBER_GATED_PATHS = {
    "/book/submit": "多账本（创建账本）",
    "/book/visible": "多账本（账本隐藏/显示）",
    "/book/reorder": "多账本（账本排序）",
    "/book/members": "共享账本（成员列表）",
    "/book/invitecode": "共享账本（邀请码）",
    "/budget/submitv2": "预算",
    "/budget/submit": "预算",
    "/budget/list": "预算",
    "/repeat_task/submit": "周期记账",
    "/repeat_task/toggle": "周期记账",
    "/repeat_task/delete": "周期记账",
    "/repeat_task/resetcount": "周期记账",
}

def membership_from_userinfo(user, now_ts=None):
    """由 /client/init 的 userinfo.vip* 字段判定账号档位。

    实测确证（2026-12-04，测试账号原始字段）：userinfo 带 viptype /
    vipstart / vipend，普通账号三者均为 "-1"。判定：viptype 缺失 →
    unknown（工具按普通用户保守口径执行）；viptype 为 -1/0 → free；
    viptype 为其他值且 vipend 未过期（或无到期值）→ member；
    vipend 已过期 → free。vip* 的类型枚举官方未公开，不臆造具体数值含义。
    """
    user = user or {}
    base = {"viptype": user.get("viptype"), "vipstart": user.get("vipstart"),
            "vipend": user.get("vipend")}
    viptype = user.get("viptype")
    if viptype is None or str(viptype) == "":
        return dict(base, tier="unknown",
                    basis="userinfo 无 viptype 字段，无法从接口判定档位")
    if str(viptype) in ("-1", "0"):
        return dict(base, tier="free", basis="viptype=-1/0（普通账号实测形态）")
    vipend = user.get("vipend")
    if vipend is not None and str(vipend) not in ("", "-1", "0"):
        try:
            end = int(str(vipend))
        except ValueError:
            return dict(base, tier="unknown", basis="vipend 格式未知，无法判定档位")
        now = int(now_ts if now_ts is not None else time.time())
        if end <= now:
            return dict(base, tier="free", basis="vipend 已过期，按普通用户处理")
    return dict(base, tier="member", basis="viptype 为会员类型且未见过期")


def _repeat_file_message(path, ec, upstream_msg):
    """重复文件导入翻译（2026-12-04 测试账号实测坐实）。

    同一份文件已确认落账后，再 submitfile（哪怕换了七牛 key 与文件名）
    服务端按**文件内容**判重，回 ec=8888 + 文案「此文件已经导入过，
    请勿重复导入」。8888 的缺省翻译是「登录失败」，在这里会严重误导，
    故在 call() 里先于会员翻译与缺省文案拦截。注意客户端协议常量
    ERROR_REPEAT_FILE=8001 本轮实测从未出现（同 key/同内容在未确认前
    重复提交均正常建包），服务端现行口径以 8888+文案为准。
    """
    if path == "/import/submitfile" and ec == 8888 and (
            "已经导入过" in upstream_msg or "重复导入" in upstream_msg):
        return ("该文件已经导入过，请勿重复导入：服务端按文件内容判重"
                "（同一份文件已确认落账后，换文件名或重新上传再提交也会"
                "被拒，ec=8888）。如需重新导入，请先删除原导入包（注意："
                "删包会连带删除该包全部账单），或修改文件内容后再导")
    return None


def _membership_error_message(path, ec, upstream_msg):
    """服务端码翻译（兜底层）：把会员门槛的拒绝翻成明确提示。

    不属于会员门槛时返回 None、保持原有报错。8888 三义（登录失败 /
    版本过低 / 会员门槛）靠 em 文案与路径区分：文案含版本字样时绝不
    翻译；**只有文案本身提到会员/升级/开通、或文案为空且路径在门控
    表里，才按会员门槛翻译**——2026-12-04 会员账号实测：门控路径
    上的 8888 也可能是纯参数校验（「请选择账本」「此分类不存在」
    「请设置开始执行日期」），此前仅凭路径就翻成「会员未开通」是误
    标；返回 None 时 call() 会原样抛出上游文案。9002 是通用参数/状
    态拒绝码，一律不翻译、保持原样：存钱写家族当年的 9002 已于
    2026-12-04 结案——真因是旧载荷方言错误（rule 缺 mode 键、
    startInSec 应为 start），修正载荷后会员账号全链路通过，此前按
    「疑似会员门槛」的特殊翻译已随之撤销。前端拦截（_require_member
    等）才是主防线，本翻译只在档位识别不了、或服务端规则变化、或
    工具未设前端拦截的端点上兜底。
    """
    if "版本" in upstream_msg or "太旧" in upstream_msg:
        return None
    feature = MEMBER_GATED_PATHS.get(path)
    mentions_member = any(
        w in upstream_msg for w in ("会员", "升级", "开通"))
    if ec == 8888 and (mentions_member or (not upstream_msg and feature)):
        name = feature or "该功能"
        detail = upstream_msg or "服务端要求升级会员"
        return (f"「{name}」是会员功能，当前账号未开通会员，服务端已拒绝："
                f"{detail}（ec=8888）")
    return None


def md5(value: str) -> str:
    """Return the legacy interoperability digest as lowercase hexadecimal."""
    digest = hashlib.new("md5", str(value).encode("utf-8"))
    return digest.hexdigest()


def _digest_parts(*parts):
    """Hash UTF-8 fragments in order without materializing a joined string."""
    digest = hashlib.new("md5")
    for part in parts:
        digest.update(str(part).encode("utf-8"))
    return digest.hexdigest()


_REQID_SALT = "free20170908&x_*1127"
_TOKEN_SALT = "michaeljackson"
_TOKEN_VERSION = "1172020"


def _route_components(path):
    components = [part for part in str(path).split("/") if part]
    if len(components) != 2:
        raise ValueError("接口路径必须包含 ctrl 与 act 两段")
    return components[0], components[1]


def _interop_proofs(ctrl, act, timestamp_ms, profile):
    fields = dict(profile["fields"])
    shifted_ms = int(timestamp_ms) + int(fields["vs"]) + int(profile["clock_offset"])
    reqidv2 = _digest_parts(fields["pkg"], shifted_ms, ctrl, act, _REQID_SALT)
    inner = _digest_parts(reqidv2, _TOKEN_SALT)
    token = _digest_parts(reqidv2, _TOKEN_VERSION, ctrl, inner, act)
    return reqidv2, token


def signature(path: str, ms: int, profile=None):
    """Build the request proof headers required for wire compatibility.

    算法（MD5 拼接）与作者 legacy 脚本在真实服务端验证过的一致：
    reqid = md5(pkg + str(ms + vs + 偏移) + ctrl + act + salt)；
    tok = md5(reqid + "1172020" + ctrl + md5(reqid + "michaeljackson") + act)。
    profile 缺省为不含环境覆盖的 default 画像；传字符串时按画像名解析。
    """
    if profile is None or isinstance(profile, str):
        profile = resolve_profile(profile or "default", env={})
    ctrl, act = _route_components(path)
    reqidv2, token = _interop_proofs(ctrl, act, ms, profile)
    return {
        "ctrl": ctrl,
        "act": act,
        "reqidv2": reqidv2,
        "tok": token,
    }


class QianjiError(Exception):
    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.message = message
        # 写入结果不确定时，调用方需要机器可读的 ID/候选/重试语义。
        # 保持旧构造方式兼容，只在显式传入时暴露 details。
        self.details = details


class RawNum(str):
    """JSON 数字的原始文本（str 子类）：行为与 str 完全一致，但记得自己来自
    数字 token，回写时可原样输出为数字（保留 rfds/bxs 等关系字段的类型）。"""

    __slots__ = ()


def encode_preserving(value):
    """把回拉结构原样编码回 JSON：RawNum 输出为数字 token，其余按 JSON 编码。"""
    if isinstance(value, RawNum):
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(
            f"{json.dumps(str(k), ensure_ascii=False)}:{encode_preserving(v)}"
            for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(encode_preserving(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def parse_upstream(text: str):
    """无损解析：所有 JSON 数字先变字符串（RawNum），避免大整数 ID 被 float/int
    舍入后丢真；RawNum 是 str 子类，同时记住原本是数字，便于原样回写。"""
    try:
        return json.loads(text, parse_int=RawNum, parse_float=RawNum)
    except Exception:
        raise QianjiError("UPSTREAM_FORMAT", "钱迹返回了无法解析的数据")


def em_message(data):
    """em 有时是二次编码的 JSON 字符串 {"msg": ...}，解出可读消息供报错。"""
    em = data.get("em") if isinstance(data, dict) else None
    if isinstance(em, str) and em.strip().startswith("{"):
        try:
            msg = json.loads(em).get("msg")
            if isinstance(msg, str) and msg:
                return msg
        except Exception:
            pass
    return em if isinstance(em, str) else ""


def _no_proxy_matches(host, port):
    """Return True when NO_PROXY/no_proxy excludes host:port.

    Supports ``*``, exact hosts, ``.example.com`` suffixes, ``example.com``
    suffix matches, and an optional ``:port``.  This is intentionally small
    and deterministic rather than relying on urllib's global proxy state.
    """
    raw = os.environ.get("NO_PROXY")
    if raw is None:
        raw = os.environ.get("no_proxy")
    if not raw:
        return False
    host = str(host or "").lower().rstrip(".")
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 443
    for raw_item in str(raw).split(","):
        item = raw_item.strip().lower()
        if not item:
            continue
        if item == "*":
            return True
        if "://" in item:
            parsed = urllib.parse.urlparse(item)
            item = parsed.netloc or parsed.path
        item = item.split("/", 1)[0]
        item_port = None
        if item.startswith("["):
            end = item.find("]")
            if end != -1:
                item_host = item[1:end]
                if item[end + 1:].startswith(":"):
                    try:
                        item_port = int(item[end + 2:])
                    except ValueError:
                        item_port = None
            else:
                item_host = item
        else:
            item_host = item
            if ":" in item:
                maybe_host, maybe_port = item.rsplit(":", 1)
                if maybe_port.isdigit():
                    item_host, item_port = maybe_host, int(maybe_port)
        item_host = item_host.strip().strip("[]").rstrip(".")
        if item_host.startswith("*."):
            item_host = item_host[1:]
        if item_host.startswith("."):
            suffix = item_host
            matched = host == item_host[1:] or host.endswith(suffix)
        else:
            matched = host == item_host or host.endswith("." + item_host)
        if matched and (item_port is None or item_port == port):
            return True
    return False


def _new_connection(host, port, context):
    """Build a direct or CONNECT-tunnel connection with the right scheme."""
    proxy_url = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not proxy_url or _no_proxy_matches(host, port):
        return http.client.HTTPSConnection(
            host, port, timeout=25, context=context)

    proxy = urllib.parse.urlparse(proxy_url)
    scheme = (proxy.scheme or "http").lower()
    if scheme not in ("http", "https") or not proxy.hostname:
        raise QianjiError("PROXY_CONFIG", "HTTPS_PROXY 必须是 http:// 或 https:// 代理地址")
    proxy_port = proxy.port or (443 if scheme == "https" else 80)
    if scheme == "https":
        # Python's stdlib cannot nest TLS-to-proxy then TLS-to-target in a
        # single CONNECT flow. Fail closed instead of silently sending
        # plaintext or trusting the proxy certificate as the target.
        raise QianjiError(
            "PROXY_CONFIG",
            "暂不支持 https:// 代理；请使用 http:// CONNECT 代理")
    # For an HTTP proxy targeting HTTPS, HTTPSConnection connects to the
    # proxy, sends CONNECT in plaintext, then wraps the tunnel with TLS using
    # the target hostname. This is the stdlib-supported correct flow.
    conn = http.client.HTTPSConnection(
        proxy.hostname, proxy_port, timeout=25, context=context)
    tunnel_headers = {}
    if proxy.username:
        cred = base64.b64encode(
            f"{urllib.parse.unquote(proxy.username)}:"
            f"{urllib.parse.unquote(proxy.password or '')}".encode()
        ).decode()
        tunnel_headers["Proxy-Authorization"] = f"Basic {cred}"
    conn.set_tunnel(host, port, headers=tunnel_headers)
    return conn


def _raw_post(url, headers, body_str):
    """逐字发送小写头名的 POST（见模块头注）。支持 HTTPS_PROXY CONNECT 隧道。"""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    port = parsed.port or 443
    path = parsed.path or "/"
    body = body_str.encode("utf-8")
    ctx = ssl.create_default_context()
    conn = None
    try:
        conn = _new_connection(host, port, ctx)
        conn.putrequest("POST", path, skip_accept_encoding=True)
        for k, v in headers.items():
            conn.putheader(k, str(v))
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        status = resp.status
        content_length = resp.getheader("Content-Length") if hasattr(
            resp, "getheader") else None
        if content_length:
            try:
                if int(content_length) > API_MAX_RESPONSE_BYTES:
                    raise QianjiError(
                        "UPSTREAM_TOO_LARGE", "钱迹返回内容超过安全上限")
            except ValueError:
                pass
        raw = resp.read(API_MAX_RESPONSE_BYTES + 1)
        if len(raw) > API_MAX_RESPONSE_BYTES:
            raise QianjiError("UPSTREAM_TOO_LARGE", "钱迹返回内容超过安全上限")
        text = raw.decode("utf-8")
    except QianjiError:
        raise
    except Exception:
        raise QianjiError("UPSTREAM_UNCERTAIN", "钱迹连接超时或中断，请重试查询")
    finally:
        if conn is not None:
            conn.close()
    if status != 200:
        raise QianjiError("UPSTREAM_HTTP", f"钱迹服务暂不可用（HTTP {status}）")
    return text


# ---------- 官方导入模板（Qianji_MuBan_V10.csv） ----------
# 官方模板是 res 静态文件（指南页 docs.qianjiapp.com/other/import_templete.html
# 给出下载链），不是服务端端点。实拉确证（2026-12-04）：https 直拉可达，
# 但 CDN 按 UA 拦截（缺省 UA 回 403），须带浏览器 UA。真实列序以官方
# 文件为准：时间,分类,二级分类,类型,金额,账户1,账户2,备注,账单标记,
# 手续费,优惠券,标签,账单图片（账单图片在最后一列）。
IMPORT_TEMPLATE_URL = "https://res.qianjiapp.com/Qianji_MuBan_V10.csv"
IMPORT_TEMPLATE_COLUMNS = [
    "时间", "分类", "二级分类", "类型", "金额", "账户1", "账户2", "备注",
    "账单标记", "手续费", "优惠券", "标签", "账单图片",
]
# 内置回退：官方模板原文（2026-12-04 实拉落档，表头 + 4 行官方示例，
# 行尾统一为 \n、写文件时由调用方按 utf-8-sig 编码）。CDN 不可达时用它，
# 保证用户永远能拿到与官方列定义一致的模板。
OFFICIAL_IMPORT_TEMPLATE_CSV = (
    "时间,分类,二级分类,类型,金额,账户1,账户2,备注,账单标记,手续费,优惠券,标签,账单图片\n"
    "2022/7/12 21:20,三餐,午餐,支出,28.58,微信,,去肯德基吃汉堡（此行数据是示例，可以删除）,不计收支,,,种草,http://billimg.qianjiapp.com/202006300908267611e24759b6c1c8781361af861!webporigin\n"
    "2022/7/8 22:15,工资,,收入,1000,,,7月份工资（此行数据是示例，可以删除）,,,,#老婆#旅行,\n"
    "2022/7/8 10:10,,,转账,200,支付宝,招商银行卡,支付宝提现1000元到银行卡（此行数据是示例，可以删除）,,,,#冲动消费#拔草,\n"
    "2022/7/8 22:15,零食,奶茶,支出,12.5,,,茶百道（此行数据是示例，可以删除）,不计收支&预算,,,,\n"
)
# 旧 7 列简化表头（v0.8.x 工具口径，服务端按表头名解析、至今兼容）。
LEGACY_IMPORT_TEMPLATE_COLUMNS = ["日期", "类型", "金额", "分类", "子分类", "账户", "备注"]
IMPORT_MAX_BYTES = 10 * 1024 * 1024
IMPORT_MAX_LINES = 50000
IMPORT_MAX_FILENAME = 255
UPLOAD_MAX_RESPONSE_BYTES = 64 * 1024
SYNC_MAX_PAGES = 1000
SYNC_MAX_RECORDS = 200000
SYNC_MAX_BYTES = 64 * 1024 * 1024
SEARCH_MAX_LIMIT = 1000

# 进程级限速状态：MCP 每次 tools/call 都会新建 QianjiClient，实例级
# _last_request_at 无法覆盖这种调用方式，因此按 (BASE_URL, uid) 共享。
_PROCESS_PACE_LOCK = threading.Lock()
_PROCESS_PACE_LAST = {}


def _download_text(url, timeout=30):
    """拉一个静态文本文件（curl 子进程 + 浏览器 UA，写入临时文件）。

    与 _qiniu_upload 同口径：本工具的运行环境里 curl 可通、Python
    直连常被出口拦；且钱迹 CDN 按 UA 拦截（缺省 UA 回 403），必须
    带浏览器 UA。失败抛异常，由 download_import_template 回退内置。
    """
    import subprocess
    import tempfile

    fd, tmp = tempfile.mkstemp(prefix="qianji-template-", suffix=".csv")
    os.close(fd)
    try:
        proc = subprocess.run(
            ["curl", "-sS", "--fail", "--max-time", str(timeout),
             "--max-redirs", "0", "--proto", "=https",
             "--max-filesize", str(IMPORT_MAX_BYTES),
             "-A", ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0 Safari/537.36"),
             "-o", tmp, url],
            capture_output=True, timeout=timeout + 10)
        if proc.returncode != 0:
            raise QianjiError(
                "IMPORT_TEMPLATE",
                f"官方模板下载失败 rc={proc.returncode}: "
                f"{proc.stderr.decode('utf-8', 'replace')[:200]}")
        st = os.lstat(tmp)
        if not stat.S_ISREG(st.st_mode):
            raise QianjiError("IMPORT_TEMPLATE", "模板临时文件不是普通文件")
        if st.st_size > IMPORT_MAX_BYTES:
            raise QianjiError("IMPORT_TOO_LARGE", "官方模板超过安全上限")
        read_fd = os.open(tmp, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(read_fd, "rb") as fh:
            raw = fh.read(IMPORT_MAX_BYTES + 1)
        if len(raw) > IMPORT_MAX_BYTES:
            raise QianjiError("IMPORT_TOO_LARGE", "官方模板超过安全上限")
        return raw.decode("utf-8-sig")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def detect_import_csv_format(csv_text):
    """按首行表头识别导入 CSV 的格式：official13 / legacy7 / unknown。"""
    first = ""
    for line in str(csv_text or "").splitlines():
        if line.strip():
            first = line
            break
    first = first.lstrip("﻿")
    if not first:
        return "unknown"
    try:
        cells = [c.strip() for c in next(csv.reader([first], strict=True))]
    except (csv.Error, StopIteration):
        return "unknown"
    if cells[:len(IMPORT_TEMPLATE_COLUMNS)] == IMPORT_TEMPLATE_COLUMNS:
        return "official13"
    if cells[:len(LEGACY_IMPORT_TEMPLATE_COLUMNS)] == LEGACY_IMPORT_TEMPLATE_COLUMNS:
        return "legacy7"
    return "unknown"


def validate_import_csv(csv_text):
    """校验第三方账单 CSV 的内容边界，返回识别出的表头格式。

    只接受官方 13 列或旧 7 列表头；unknown 在上传前直接拒绝，避免把
    任意文本先传到七牛再由上游处理。大小/行数限制是防止误传大文件
    或恶意输入造成内存/带宽放大的低成本防线。
    """
    if not isinstance(csv_text, str):
        raise QianjiError("PARAM", "导入内容必须是 UTF-8 文本")
    text = csv_text
    if not text.strip():
        raise QianjiError("PARAM", "导入内容不能为空")
    try:
        encoded_size = len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise QianjiError("IMPORT_FORMAT", "导入内容不是有效的 UTF-8 文本") from exc
    if encoded_size > IMPORT_MAX_BYTES:
        raise QianjiError(
            "IMPORT_TOO_LARGE",
            f"导入文件超过 {IMPORT_MAX_BYTES // (1024 * 1024)}MB 上限")
    if len(text.splitlines()) > IMPORT_MAX_LINES:
        raise QianjiError(
            "IMPORT_TOO_MANY_LINES",
            f"导入文件超过 {IMPORT_MAX_LINES} 行上限")
    fmt = detect_import_csv_format(text)
    if fmt == "unknown":
        expected = "、".join(IMPORT_TEMPLATE_COLUMNS)
        legacy = "、".join(LEGACY_IMPORT_TEMPLATE_COLUMNS)
        raise QianjiError(
            "IMPORT_FORMAT",
            f"无法识别导入表头；仅支持官方 13 列（{expected}）"
            f"或旧 7 列（{legacy}）CSV")
    return fmt


def _validate_import_filename(filename):
    if filename is None:
        return "import.csv"
    if not isinstance(filename, str) or not filename.strip():
        raise QianjiError("PARAM", "导入文件名不能为空")
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    if basename in (".", "..") or len(basename) > min(IMPORT_MAX_FILENAME, 128):
        raise QianjiError("PARAM", "导入文件名不合法")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", basename):
        raise QianjiError("PARAM", "导入文件名只允许字母、数字、点、下划线和连字符")
    return basename


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_no_redirect(request, timeout, context=None):
    handlers = [_NoRedirectHandler()]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    opener = urllib.request.build_opener(*handlers)
    return opener.open(request, timeout=timeout)


# 七牛上传域名允许列表：up-z2.qiniu.com 为 CSV 导入实测地址；账单图片桶
# qianjibillimage 的上传凭证 policy 指向 z2 区（2026-12-13 实测），HTTPS 走
# up-z2.qiniup.com（up-z2.qiniu.com 的证书不覆盖该域名，HTTPS 校验失败）。
QINIU_UPLOAD_HOSTS = ("up-z2.qiniu.com", "up-z2.qiniup.com",
                      "upload-z2.qiniup.com", "upload.qiniup.com")
DEFAULT_IMAGE_UPLOAD_URL = "https://up-z2.qiniup.com"


def _validate_qiniu_final_url(url, code="IMPORT_UPLOAD"):
    parsed = urllib.parse.urlparse(str(url or ""))
    if parsed.scheme != "https" or parsed.hostname not in QINIU_UPLOAD_HOSTS \
            or parsed.port not in (None, 443) or parsed.username or parsed.password:
        raise QianjiError(code, "七牛上传最终地址不在允许范围内")


def image_upload_url(env=None):
    env = os.environ if env is None else env
    url = (env.get("QIANJI_QINIU_UPLOAD_URL") or DEFAULT_IMAGE_UPLOAD_URL).strip()
    _validate_qiniu_final_url(url, "IMAGE_UPLOAD")
    return url


def _validate_result_window(value, field, minimum=0, maximum=None):
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise QianjiError("PARAM", f"{field} 必须是整数") from exc
    if number < minimum or (maximum is not None and number > maximum):
        bound = f"{minimum}..{maximum}" if maximum is not None else f">={minimum}"
        raise QianjiError("PARAM", f"{field} 必须在 {bound} 范围内")
    return number


# 纯读接口（无状态变更）：只有这些路径在 ec=9002 时才允许自动退避重试；
# 写路径结果未知时绝不自动重提（防重复落账/重复建资产）。
_READ_PATHS = frozenset({
    "/account/loginrecords2", "/asset/banklist", "/asset/deletecheck",
    "/asset/info", "/asset/list", "/asset/listloan",
    "/asset/typelist", "/book/infobycode", "/book/list", "/book/members",
    "/book/typelist", "/budget/list", "/category/deletecheckv2",
    "/category/iconlist", "/category/listv2", "/client/init",
    "/currency/listv2", "/import/packs", "/import/platforms",
    "/installment/list", "/repeat_task/list", "/saving/list",
    "/syncv2/pull", "/tag/list", "/usercard/listv2",
})

# ec=9002（疑似服务端按频率限流）时纯读接口的退避秒数：最多重试 2 次。
_9002_BACKOFF = (8, 20)


def _default_min_interval():
    """请求最小间隔（秒）：环境变量 QIANJI_MIN_INTERVAL_MS（毫秒）可调，
    缺省 1.0 秒；设 0 关闭。2026-12-04 实测密集请求会触发服务端
    ec=9002 间歇拦截，客户端侧先把频率压下来。"""
    raw = os.environ.get("QIANJI_MIN_INTERVAL_MS")
    if raw is not None:
        try:
            return max(0.0, float(raw) / 1000.0)
        except ValueError:
            pass
    return 1.0


class DryRunIntercept(Exception):
    """dry-run 模式下拦截到第一个写请求：载荷已记录，未发送。

    故意不继承 QianjiError，避免被写路径内部的错误处理吞掉或改写。
    """

    def __init__(self, path, body):
        super().__init__(f"dry-run 拦截写请求 {path}")
        self.path = path
        self.body = dict(body or {})


def is_read_path(path):
    return path in _READ_PATHS


class QianjiClient:
    _budget_scope_locks = {}
    _budget_scope_locks_guard = threading.Lock()

    def __init__(self, session=None, fetcher=None, now_ms=None,
                 min_interval=None, sleeper=None, clock=None, pace_key=None,
                 profile=None, dry_run=False, read_only=False):
        # session: {"uid": str, "utoken": str, "devid": str}
        self.session = session or {"uid": "", "utoken": "", "devid": ""}
        self._fetcher = fetcher  # 可注入的假传输层（测试用）：fn(url, headers, body_str) -> text
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._last_ms = {}
        self._tagon_on = False  # 标签开关已确认开启后缓存，避免反复拉 init
        self._membership = None  # 账号档位判定结果缓存（见 account_membership）
        self._platform_rows = None  # 导入平台表缓存（见 _import_platform_rows）
        self._pending_write_path = None  # 写请求已成功但尚未完成回拉核验
        # 设备画像：缺省按 QIANJI_PROFILE / QIANJI_PROFILE_<字段> 解析。
        self.profile = profile if isinstance(profile, dict) else resolve_profile(profile)
        # dry_run：任何非只读路径在发送前被拦截（DryRunIntercept），读请求照常；
        # read_only：非只读路径直接报错（MCP 纵深防御）。
        self.dry_run = bool(dry_run)
        self.read_only = bool(read_only)
        # 已真正发送的写请求（供审计日志）：[{path, body, data}]
        self.write_log = []
        # 写操作前的原始记录（改/删账时的原账单），供审计日志
        self.audit_before = []
        # dry-run 时被跳过的前置写（如开启标签开关、图片上传）说明
        self.dry_run_notes = []
        self.dry_run_images = []
        # 本实例已上传成功的图片 key（供报错/审计）
        self.uploaded_image_keys = []
        # 单次命令内的读缓存：原始账单与资产列表；任何写成功后清空
        self._raw_bill_memo = {}
        self._asset_memo = {}
        # 由 CLI 打开：查找原账单时可用本地增量缓存（state 目录）
        self.cache_lookup = False
        # 请求频率控制（2026-12-04）：同一实例内相邻请求至少间隔
        # min_interval 秒（_pace 补足差额）；sleeper/clock 可注入便于测试。
        # 注入了假传输层（离线测试）时缺省不限速，显式传参仍生效。
        if min_interval is None:
            min_interval = 0.0 if fetcher is not None else _default_min_interval()
        self._min_interval = max(0.0, float(min_interval))
        self._sleeper = sleeper or time.sleep
        self._clock = clock or time.monotonic
        # 测试可传独立 pace_key；生产默认按账号共享，确保 MCP 每次新建
        # client 时仍然遵守进程级请求间隔。
        self._pace_key = pace_key if pace_key is not None else (
            BASE_URL, str(self.session.get("uid") or ""))

    # ---------- 传输层 ----------
    def _http_post(self, url, headers, body_str):
        if self._fetcher is not None:
            return self._fetcher(url, headers, body_str)
        return _raw_post(url, headers, body_str)

    def _pace(self):
        """补足进程级最小请求间隔，防触发服务端 9002 限流。

        在锁内预留下一次可发送时间，再在锁外 sleep；并发调用会排队，
        不会因为多个 client 实例各自持有 _last_request_at 而绕过节流。
        """
        if self._min_interval <= 0:
            return
        now = self._clock()
        with _PROCESS_PACE_LOCK:
            last = _PROCESS_PACE_LAST.get(self._pace_key)
            target = max(now, last + self._min_interval) if last is not None else now
            _PROCESS_PACE_LAST[self._pace_key] = target
        deficit = target - now
        if deficit > 0:
            self._sleeper(deficit)

    def call(self, path, body=None):
        """统一请求入口：先限速，再发请求。

        ec=9002（疑似按频率限流）时，纯读路径（_READ_PATHS）按
        _9002_BACKOFF 退避重试至多 2 次；写路径不自动重试——结果
        未知时重提可能造成重复落账，宁可把错误抛给调用方核查。
        """
        if path not in _READ_PATHS:
            if self.read_only:
                raise QianjiError(
                    "READ_ONLY", f"只读模式禁止写请求 {path}")
            if self.dry_run:
                raise DryRunIntercept(path, body)
        retries = _9002_BACKOFF if path in _READ_PATHS else ()
        attempt = 0
        while True:
            self._pace()
            try:
                result = self._call_once(path, body)
            except QianjiError as e:
                if path in _READ_PATHS and self._pending_write_path and \
                        getattr(e, "code", "") not in (
                            "WRITE_UNCONFIRMED", "WRITE_PARTIAL_UNCONFIRMED"):
                    write_path = self._pending_write_path
                    self._pending_write_path = None
                    raise QianjiError(
                        "WRITE_UNCONFIRMED",
                        f"{write_path} 已被上游接受，但后置查询 {path} 失败；"
                        "请先核查，不要直接重试",
                        write_path=write_path, read_path=path,
                        retryable=False, verified=False,
                        error_code=getattr(e, "code", "ERROR"),
                    ) from e
                if getattr(e, "code", "") != "QIANJI_9002" or \
                        attempt >= len(retries):
                    raise
                self._sleeper(retries[attempt])
                attempt += 1
            else:
                if path in _READ_PATHS:
                    self._pending_write_path = None
                else:
                    self._pending_write_path = path
                    self.write_log.append(
                        {"path": path, "body": dict(body or {}), "data": result})
                    self._raw_bill_memo = {}
                    self._asset_memo = {}
                return result

    def _next_request_ms(self, path):
        previous = self._last_ms.get(path)
        timestamp = int(self._now_ms())
        if previous is not None and timestamp <= previous:
            timestamp = previous + 1
        self._last_ms[path] = timestamp
        return timestamp

    def _build_headers(self, path, timestamp):
        # 头名一律小写：带 utoken 的请求服务端按小写名校验，
        # 大小写不符会被误报 ec=8888「版本太旧」。
        profile = self.profile
        wire_headers = {"content-type": profile["content_type"]}
        wire_headers.update(profile["fields"])
        signed = signature(path, timestamp, profile)
        wire_headers["ctrl"] = signed["ctrl"]
        wire_headers["act"] = signed["act"]
        wire_headers["reqidv2"] = signed["reqidv2"]
        wire_headers["tok"] = signed["tok"]
        wire_headers["devid"] = str(self.session.get("devid", ""))
        token = self.session.get("utoken")
        if token:
            wire_headers["utoken"] = str(token)
        if profile.get("htoken_all") or path in _HEADER_TOKEN_PATHS:
            wire_headers["htoken"] = "1"
        return {str(k).lower(): v for k, v in wire_headers.items()}

    def _encode_form(self, body):
        pairs = [(key, str(value)) for key, value in (body or {}).items()]
        uid = self.session.get("uid")
        if uid:
            present = {key for key, _value in pairs}
            if "uid" not in present:
                pairs.append(("uid", str(uid)))
            if "fr" not in present:
                pairs.append(("fr", str(uid)))
        return urllib.parse.urlencode(pairs)

    @staticmethod
    def _parse_envelope(text):
        envelope = parse_upstream(text)
        if not isinstance(envelope, dict) or "ec" not in envelope:
            raise QianjiError("UPSTREAM_FORMAT", "钱迹返回信封结构异常（缺 ec）")
        return envelope

    @staticmethod
    def _raise_for_envelope(path, envelope):
        ec = int(envelope["ec"])
        if ec == 200:
            return
        upstream_msg = em_message(envelope)
        repeat_msg = _repeat_file_message(path, ec, upstream_msg)
        if repeat_msg is not None:
            raise QianjiError("IMPORT_REPEAT_FILE", repeat_msg)
        member_msg = _membership_error_message(path, ec, upstream_msg)
        if member_msg is not None:
            raise QianjiError("MEMBERSHIP", member_msg)
        message = upstream_msg or _ERROR_TEXT.get(
            ec, f"钱迹返回业务错误（ec={ec}）")
        raise QianjiError(f"QIANJI_{ec}", message)

    def _prepare_request(self, path, body):
        timestamp = self._next_request_ms(path)
        return (
            BASE_URL + path,
            self._build_headers(path, timestamp),
            self._encode_form(body),
        )

    def _call_once(self, path, body=None):
        url, headers, form = self._prepare_request(path, body)
        envelope = self._parse_envelope(self._http_post(url, headers, form))
        self._raise_for_envelope(path, envelope)
        return envelope.get("data")

    # ---------- 登录 ----------
    @staticmethod
    def new_devid():
        import secrets

        return "mac-" + secrets.token_hex(8)

    def login(self, email: str, password_plain: str, devid: str):
        """密码只在此处即时 MD5 后发送；明文不保存。调用方负责持久化 devid。"""
        anon = QianjiClient(
            session={"uid": "", "utoken": "", "devid": devid},
            fetcher=self._fetcher,
            now_ms=self._now_ms,
            min_interval=self._min_interval,
            sleeper=self._sleeper,
            clock=self._clock,
            profile=self.profile,
        )
        result = anon.call(
            "/account/login", {"v": email, "pwd": md5(password_plain)}
        )
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("user"), dict)
            or result["user"].get("id") in (None, "")
            or not isinstance(result.get("token"), str)
            or not result.get("token")
        ):
            raise QianjiError("LOGIN_RESPONSE", "登录响应不完整，未保存会话")
        uid = str(result["user"]["id"])
        if uid.startswith("__"):
            raise QianjiError("LOGIN_RESPONSE", "登录响应异常，未保存会话")
        self.session = {
            "uid": uid,
            "utoken": result["token"],
            "devid": devid,
        }
        return {
            "uid": uid,
            "name": result["user"].get("name"),
            "email": result["user"].get("email"),
        }

    # ---------- 只读接口 ----------
    def client_init(self):
        data = self.call("/client/init", {})
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("userinfo"), dict)
            or str(data["userinfo"].get("id", "")) != self.session.get("uid", "")
        ):
            raise QianjiError(
                "INIT_STRUCTURE", "初始化返回的账号信息不完整"
            )
        # 上游对无账本账号不返回 books 字段（缺失按空列表处理）；
        # 字段存在但不是列表仍属结构异常，必须抛错。
        if "books" in data and not isinstance(data["books"], list):
            raise QianjiError("INIT_STRUCTURE", "初始化返回的账本列表结构异常")
        data.setdefault("books", [])
        return data

    def book_list(self, include_hidden=False):
        data = self.call("/book/list", {"t": -1 if include_hidden else 1})
        return require_list(data, "list")

    def sync_pull_all(self, bookid="-1"):
        """全量拉取一个账本的账单与分类：游标分页走完才返回，失败不返回半成品。"""
        bills = {}
        categories = {}
        deletes = []
        cur_bookid, pageoffset, pagesign = str(bookid), 0, ""
        lasttimes = "0"
        seen = set()
        complete = False
        cursors = None
        total_records = 0
        total_bytes = 0
        for page_no in range(1, SYNC_MAX_PAGES + 1):
            key = json.dumps([cur_bookid, pageoffset, pagesign])
            if key in seen:
                raise QianjiError("SYNC_STALLED", "同步游标没有前进，已中止")
            seen.add(key)
            data = self.call(
                "/syncv2/pull",
                {
                    "bookid": cur_bookid,
                    "pageoffset": pageoffset,
                    "pagesign": pagesign,
                    "lasttimes": lasttimes,
                },
            )
            if (
                not isinstance(data, dict)
                or str(data.get("hasmore")) not in ("0", "1")
                or data.get("bookid") is None
                or not isinstance(data.get("deletes"), list)
            ):
                raise QianjiError("SYNC_STRUCTURE", "同步响应结构异常")
            changes = require_list(data, "changes")
            page_categories = (require_list(data, "categories")
                               if data.get("categories") is not None else [])
            page_records = len(changes) + len(data["deletes"]) + len(page_categories)
            page_bytes = len(json.dumps(
                data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            total_records += page_records
            total_bytes += page_bytes
            if total_records > SYNC_MAX_RECORDS:
                raise QianjiError(
                    "PAGINATION_LIMIT",
                    f"同步记录超过总条数上限 {SYNC_MAX_RECORDS}，已中止")
            if total_bytes > SYNC_MAX_BYTES:
                raise QianjiError(
                    "PAGINATION_LIMIT",
                    f"同步响应超过总字节上限 {SYNC_MAX_BYTES}，已中止")
            if page_no >= SYNC_MAX_PAGES and str(data["hasmore"]) != "0":
                raise QianjiError(
                    "PAGINATION_LIMIT",
                    f"同步超过最大页数 {SYNC_MAX_PAGES}，已中止")
            for raw in changes:
                b = normalize_bill(raw)
                bills[b["id"]] = b
            for did in data["deletes"]:
                if not str(did).lstrip("-").isdigit():
                    raise QianjiError("SYNC_DELETE", "删除记录 ID 无效")
                deletes.append(str(did))
                bills.pop(str(did), None)
            for raw in page_categories:
                c = normalize_category(raw)
                categories[c["bookid"] + ":" + c["id"]] = c
            if str(data["hasmore"]) == "0":
                lt = data.get("lasttimes")
                if not isinstance(lt, dict):
                    raise QianjiError("SYNC_CURSOR", "同步缺少最终增量游标")
                cursors = lt
                complete = True
                break
            cur_bookid = str(data["bookid"])
            pageoffset = int(data["pageoffset"])
            pagesign = str(data["pagesign"])
        if not complete:
            raise QianjiError("PAGINATION_LIMIT", "同步超过页数上限，已中止")
        return {
            "bills": list(bills.values()),
            "categories": list(categories.values()),
            "deletes": deletes,
            "cursors": cursors,
        }

    def sync_pull_raw(self, bookid="-1"):
        """与 sync_pull_all 相同的拉取与游标纪律，但返回未归一化的原始记录（改账需要原样回填）。"""
        bills, categories, deletes = {}, {}, []
        cur_bookid, pageoffset, pagesign = str(bookid), 0, ""
        lasttimes = "0"
        seen = set()
        complete = False
        total_records = 0
        total_bytes = 0
        for page_no in range(1, SYNC_MAX_PAGES + 1):
            key = json.dumps([cur_bookid, pageoffset, pagesign])
            if key in seen:
                raise QianjiError("SYNC_STALLED", "同步游标没有前进，已中止")
            seen.add(key)
            data = self.call(
                "/syncv2/pull",
                {
                    "bookid": cur_bookid,
                    "pageoffset": pageoffset,
                    "pagesign": pagesign,
                    "lasttimes": lasttimes,
                },
            )
            if (
                not isinstance(data, dict)
                or str(data.get("hasmore")) not in ("0", "1")
                or data.get("bookid") is None
                or not isinstance(data.get("deletes"), list)
            ):
                raise QianjiError("SYNC_STRUCTURE", "同步响应结构异常")
            changes = require_list(data, "changes")
            page_categories = (require_list(data, "categories")
                               if data.get("categories") is not None else [])
            page_records = len(changes) + len(data["deletes"]) + len(page_categories)
            page_bytes = len(json.dumps(
                data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            total_records += page_records
            total_bytes += page_bytes
            if total_records > SYNC_MAX_RECORDS:
                raise QianjiError(
                    "PAGINATION_LIMIT",
                    f"同步记录超过总条数上限 {SYNC_MAX_RECORDS}，已中止")
            if total_bytes > SYNC_MAX_BYTES:
                raise QianjiError(
                    "PAGINATION_LIMIT",
                    f"同步响应超过总字节上限 {SYNC_MAX_BYTES}，已中止")
            if page_no >= SYNC_MAX_PAGES and str(data["hasmore"]) != "0":
                raise QianjiError(
                    "PAGINATION_LIMIT",
                    f"同步超过最大页数 {SYNC_MAX_PAGES}，已中止")
            for raw in changes:
                bills[str(raw.get("id"))] = raw
            for did in data["deletes"]:
                deletes.append(str(did))
                bills.pop(str(did), None)
            for raw in page_categories:
                categories[str(raw.get("bookid")) + ":" + str(raw.get("id"))] = raw
            if str(data["hasmore"]) == "0":
                if not isinstance(data.get("lasttimes"), dict):
                    raise QianjiError("SYNC_CURSOR", "同步缺少最终增量游标")
                complete = True
                break
            cur_bookid = str(data["bookid"])
            pageoffset = int(data["pageoffset"])
            pagesign = str(data["pagesign"])
        if not complete:
            raise QianjiError("PAGINATION_LIMIT", "同步超过页数上限，已中止")
        return {
            "bills": list(bills.values()),
            "categories": list(categories.values()),
            "deletes": deletes,
        }

    def sync_pull_since(self, lasttimes=None, bookid="-1"):
        """增量拉取：从给定 lasttimes 水位（dict，如 {"-1": "<unix秒>"}；None=全量）
        开始翻页，翻页游标 pageoffset/pagesign 与最终 lasttimes 一律原样
        使用服务端下发值，不在本地自增。返回原始记录（未归一化）。"""
        cur_bookid, pageoffset, pagesign = str(bookid), 0, ""
        lt_param = "0" if not lasttimes else json.dumps(
            lasttimes, separators=(",", ":"))
        changes, deletes, categories = [], [], []
        seen = set()
        total_records = 0
        for page_no in range(1, SYNC_MAX_PAGES + 1):
            key = json.dumps([cur_bookid, pageoffset, pagesign])
            if key in seen:
                raise QianjiError("SYNC_STALLED", "同步游标没有前进，已中止")
            seen.add(key)
            data = self.call("/syncv2/pull", {
                "bookid": cur_bookid, "pageoffset": pageoffset,
                "pagesign": pagesign, "lasttimes": lt_param,
            })
            if (not isinstance(data, dict)
                    or str(data.get("hasmore")) not in ("0", "1")
                    or not isinstance(data.get("deletes"), list)):
                raise QianjiError("SYNC_STRUCTURE", "同步响应结构异常")
            page_changes = require_list(data, "changes")
            page_categories = (require_list(data, "categories")
                               if data.get("categories") is not None else [])
            total_records += len(page_changes) + len(data["deletes"])
            if total_records > SYNC_MAX_RECORDS:
                raise QianjiError(
                    "PAGINATION_LIMIT", f"同步记录超过总条数上限 {SYNC_MAX_RECORDS}，已中止")
            changes.extend(page_changes)
            deletes.extend(str(d) for d in data["deletes"])
            categories.extend(page_categories)
            if str(data["hasmore"]) == "0":
                final = data.get("lasttimes")
                if not isinstance(final, dict):
                    raise QianjiError("SYNC_CURSOR", "同步缺少最终增量游标")
                return {"changes": changes, "deletes": deletes,
                        "categories": categories, "lasttimes": final}
            if data.get("bookid") is None:
                raise QianjiError("SYNC_STRUCTURE", "同步响应缺少翻页游标")
            cur_bookid = str(data["bookid"])
            pageoffset = int(data["pageoffset"])
            pagesign = str(data["pagesign"])
        raise QianjiError("PAGINATION_LIMIT", "同步超过页数上限，已中止")

    # ---------- 写入：新建普通账单（唯一开放的写路径） ----------
    @staticmethod
    def new_bill_id(now_ms=None):
        """钱迹客户端账单 ID 约定：毫秒 * 1_000_000 + [100000, 200000) 随机数。"""
        import secrets

        ms = now_ms if now_ms is not None else int(time.time() * 1000)
        return str(ms * 1_000_000 + 100_000 + secrets.randbelow(100_000))

    # ---------- 只读：币种与汇率 ----------
    def currencies(self):
        """币种表（/currency/listv2）：baseprice = 1 单位该币种折合本位币的价格。"""
        cached = getattr(self, "_currencies_cache", None)
        if cached is not None:
            return cached
        data = self.call("/currency/listv2", {})
        rows = []
        for r in require_list(data, "list"):
            row = dict(r)
            row["symbol"] = str(r.get("symbol", ""))
            rows.append(row)
        self._currencies_cache = rows
        return rows

    def base_currency(self):
        """本位币：币种表中 baseprice 恰为 1 的币种（有且仅有一个）。"""
        from decimal import Decimal, InvalidOperation

        bases = []
        for r in self.currencies():
            try:
                if Decimal(str(r.get("baseprice"))) == 1:
                    bases.append(r["symbol"])
            except InvalidOperation:
                raise QianjiError("CURRENCY", f"币种 {r['symbol']} 的价格无效")
        if len(bases) != 1:
            raise QianjiError("CURRENCY", "无法从币种表确定本位币")
        return bases[0]

    def _price_map(self):
        from decimal import Decimal, InvalidOperation

        prices = {}
        for r in self.currencies():
            try:
                prices[r["symbol"]] = Decimal(str(r.get("baseprice")))
            except InvalidOperation:
                raise QianjiError("CURRENCY", f"币种 {r['symbol']} 的价格无效")
        return prices

    @staticmethod
    def _convert(amount, src_price, dst_price):
        """官方口径：汇率 = 两币种 baseprice 之比，先 HALF_UP 保留 10 位，
        换算金额再 HALF_EVEN 取 2 位（按实际汇率落账行为实现）。"""
        from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP

        rate = (src_price / dst_price).quantize(
            Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
        return (amount * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)

    # ---------- 多币种模型 ----------
    # extra.curr = {ss, sv, bs, bv, ts, tv}（作者账号 1 万笔账单反推，见 README「多币种」）：
    #   ss/sv 来源币种/金额；bs/bv 写入时本位币折算；ts/tv 资金实际进出资产的币种/金额。
    #   普通收支 money = 资产币种金额：资产币种 = ss 时 money = sv（此时 ts/tv 记本位币口径），
    #   否则 money = tv（ts = 资产币种）。转账 ss/sv 为转出、ts/tv 为转入。
    # 汇率口径参考 fangzhengjin/qianji-mcp（MIT）：baseprice 之比 HALF_UP 10 位，金额 HALF_EVEN 2 位。

    def asset_currency(self, assetid, assets=None):
        """资产币种；不关联资产返回 None，资产未标币种按本位币。"""
        assetid = str(assetid if assetid is not None else "-1")
        if assetid == "-1":
            return None
        index = assets if assets is not None else self._asset_index()
        row = index.get(assetid)
        if row is None:
            raise QianjiError("ASSET_NOT_FOUND", f"资产不存在：{assetid}")
        return str(row.get("currency") or "").strip() or self.base_currency()

    def fx_convert(self, amount, src, dst):
        """按当前币种表换算（同币种原样返回）。"""
        from decimal import Decimal

        amount = Decimal(str(amount))
        if src == dst:
            return amount
        prices = self._price_map()
        for sym in (src, dst):
            if sym not in prices or prices[sym] <= 0:
                raise QianjiError("CURRENCY", f"未知币种或缺少汇率：{sym}")
        return self._convert(amount, prices[src], prices[dst])

    @staticmethod
    def fx_rescale(value, previous, nxt):
        """按账单历史汇率等比缩放已保存金额（value/previous 保留 10 位 HALF_UP，再 HALF_EVEN 2 位）。"""
        from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP

        value, previous, nxt = (Decimal(str(x)) for x in (value, previous, nxt))
        if value <= 0 or previous <= 0 or previous == nxt:
            return value
        ratio = (value / previous).quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
        return (ratio * nxt).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)

    def build_common_curr(self, src, sv, asset_cur, account_amount=None,
                          base_money=None, allow_estimate=True, hint=None):
        """普通收支（0/1/5）的 curr 与账单 money。

        src/sv：来源币种/金额；asset_cur：资产币种（None = 不关联资产）；
        account_amount：资产币种实际金额（tv）；base_money：本位币金额（bv）；
        hint：{"tv","bv"} 改账时按历史汇率缩放得到的缺省值（优先于实时汇率）。
        返回 (curr|None, stored_money, estimated_fields)。
        """
        from decimal import Decimal

        hint = hint or {}
        base = self.base_currency()
        sv = Decimal(str(sv))
        acct = None if account_amount in (None, "") else self._validate_money(account_amount)
        bmon = None if base_money in (None, "") else self._validate_money(base_money)
        estimated = []

        def base_value(default_from_src=True):
            if bmon is not None:
                return bmon
            if hint.get("bv") is not None:
                return Decimal(str(hint["bv"]))
            estimated.append("bv")
            return self.fx_convert(sv, src, base)

        if asset_cur is None:
            if acct is not None:
                raise QianjiError("CURRENCY", "未关联资产时不接受 --account-amount")
            if src == base:
                if bmon is not None and bmon != sv:
                    raise QianjiError("CURRENCY", "本位币账单不需要 base_money")
                return None, sv, estimated
            bv = base_value()
            return {"ss": src, "sv": sv, "bs": base, "bv": bv}, bv, estimated
        if src == asset_cur:
            if acct is not None and acct != sv:
                raise QianjiError(
                    "CURRENCY", "来源币种与资产币种相同时 --account-amount 必须等于 --money（可省略）")
            if asset_cur == base:
                if bmon is not None and bmon != sv:
                    raise QianjiError("CURRENCY", "本位币账单不需要 base_money")
                return None, sv, estimated
            bv = base_value()
            # 官方 App 形态：资产币种 = ss 时 ts/tv 记本位币口径
            return ({"ss": src, "sv": sv, "bs": base, "bv": bv, "ts": base, "tv": bv},
                    sv, estimated)
        # 来源币种 ≠ 资产币种：money = 资产币种实际金额 tv
        if acct is not None:
            tv = acct
        elif hint.get("tv") is not None:
            tv = Decimal(str(hint["tv"]))
        elif allow_estimate:
            tv = self.fx_convert(sv, src, asset_cur)
            estimated.append("tv")
        else:
            raise QianjiError(
                "ACCOUNT_AMOUNT_REQUIRED",
                f"{src} → {asset_cur} 跨币种：请用 --account-amount 给出资产币种实际金额，或加 --estimate 按汇率估算")
        if tv <= 0:
            raise QianjiError("MONEY", "资产币种金额必须大于 0")
        if asset_cur == base:
            if bmon is not None and bmon != tv:
                raise QianjiError(
                    "CURRENCY", "资产币种为本位币时 --base-money 必须等于资产实际金额")
            bv = tv
        else:
            bv = base_value()
        return ({"ss": src, "sv": sv, "bs": base, "bv": bv, "ts": asset_cur, "tv": tv},
                tv, estimated)

    @staticmethod
    def curr_json(curr):
        """curr 编码为 JSON（金额为数字 token），键序 ss,sv,bs,bv,ts,tv。"""
        from decimal import Decimal

        parts = []
        for key in ("ss", "sv", "bs", "bv", "ts", "tv"):
            if key not in curr or curr[key] is None:
                continue
            value = curr[key]
            if key in ("ss", "bs", "ts"):
                parts.append(f'"{key}":{json.dumps(str(value))}')
            else:
                parts.append(f'"{key}":{format(Decimal(str(value)), "f")}')
        return "{" + ",".join(parts) + "}"

    @staticmethod
    def curr_problems(got, want):
        """回拉 curr 与预期逐键比较（金额按 Decimal）。"""
        from decimal import Decimal, InvalidOperation

        got = got if isinstance(got, dict) else {}
        problems = []
        for key in ("ss", "bs", "ts"):
            if key in want and str(got.get(key)) != str(want[key]):
                problems.append(f"curr.{key}={got.get(key)} ≠ {want[key]}")
        for key in ("sv", "bv", "tv"):
            if key in want:
                try:
                    if Decimal(str(got.get(key))) != Decimal(str(want[key])):
                        problems.append(f"curr.{key}={got.get(key)} ≠ {want[key]}")
                except (InvalidOperation, TypeError, ValueError):
                    problems.append(f"curr.{key} 回拉值无效：{got.get(key)}")
        return problems

    # ---------- 写入：新建账单（单笔/批量/外币） ----------
    def _prepare_bill(self, bookid, cateid, money, bill_type=0, remark="",
                      when=None, currency=None, base_money=None, tags=None,
                      assetid="-1", images=None, account_amount=None, flag=None):
        """校验并组装一笔账单的提交规格。

        money 是来源币种金额（--currency 缺省 = 资产币种；不关联资产时 = 本位币）；
        规格里的 amount 是账单 money：关联资产时为资产币种金额，不关联资产时为本位币
        金额（沿用上游）。curr 见 build_common_curr。
        tags 为标签 ID 列表（字符串数组，2026-12-03 第七轮实测：新建项
        extra 写 {"tags": [...]} 即落库）。"""
        from decimal import Decimal, InvalidOperation

        try:
            amount = Decimal(str(money))
        except InvalidOperation:
            raise QianjiError("MONEY", "金额无效")
        if amount <= 0 or amount > Decimal("999999999.99") or \
                amount != amount.quantize(Decimal("0.01")):
            raise QianjiError("MONEY", "金额必须大于 0、最多两位小数")
        if bill_type not in (0, 1, 5):
            raise QianjiError("TYPE", "记账只支持支出（0）、收入（1）与待报销支出（5）")
        if not str(bookid).lstrip("-").isdigit() or not str(cateid).lstrip("-").isdigit():
            raise QianjiError("PAYLOAD", "bookid / cateid 必须是数字 ID")
        assetid = "-1" if assetid in (None, "") else str(assetid)
        if not assetid.lstrip("-").isdigit():
            raise QianjiError("PAYLOAD", "assetid 必须是数字 ID（-1 表示不关联资产）")
        curr, stored, estimated = None, amount, []
        currency = (str(currency).strip().upper() or None) if currency else None
        needs_fx = (currency is not None or base_money not in (None, "")
                    or account_amount not in (None, "") or assetid != "-1")
        if needs_fx:
            asset_cur = self.asset_currency(assetid)
            src = currency or asset_cur or self.base_currency()
            if currency is not None and currency not in self._price_map():
                raise QianjiError("CURRENCY", f"未知币种 {currency}")
            curr, stored, estimated = self.build_common_curr(
                src, amount, asset_cur, account_amount=account_amount,
                base_money=base_money)
        tag_ids = None
        if tags is not None:
            if not isinstance(tags, (list, tuple)):
                raise QianjiError("PARAM", "tags 须为标签 ID 列表")
            tag_ids = [str(t) for t in tags]
            self._check_tag_count(tag_ids)
        return {
            "bookid": str(bookid), "cateid": str(cateid), "amount": stored,
            "bill_type": bill_type, "remark": remark or "",
            "ts": int(when) if when is not None else int(time.time()),
            "curr": curr, "tags": tag_ids, "assetid": assetid,
            "images": list(images or []), "image_keys": [],
            "estimated": list(estimated),
            "flag": None if flag in (None, "", 0, "0") else self._validate_flag(flag),
        }

    @staticmethod
    def _validate_flag(flag):
        try:
            value = int(flag)
        except (TypeError, ValueError):
            raise QianjiError("PARAM", "flag 须为 1（不计收支）、2（不计预算）或 3")
        if value not in (1, 2, 3):
            raise QianjiError("PARAM", "flag 须为 1（不计收支）、2（不计预算）或 3")
        return value

    def _bill_json(self, spec, bill_id, now):
        # 数字字段必须是真正的 JSON 数字 token（长 ID 不能过 float）；
        # 账单结构扁平，逐字段拼装以保证精确编码。
        fields = [
            ("id", bill_id, "num"),
            ("userid", self.session.get("uid", ""), "str"),
            ("bookid", spec["bookid"], "num"),
            ("time", str(spec["ts"]), "num"),
            ("type", str(spec["bill_type"]), "num"),
            ("money", format(spec["amount"], "f"), "num"),
            ("remark", spec["remark"], "str"),
            ("status", "2", "num"),
            ("cateid", spec["cateid"], "num"),
            ("assetid", spec.get("assetid") or "-1", "num"),
            ("fromid", "-1", "num"),
            ("targetid", "-1", "num"),
            ("createtime", str(now), "num"),
            ("updatetime", str(now), "num"),
            ("platform", "0", "num"),
            ("images", list(spec.get("image_keys") or []), "list"),
        ]
        parts = []
        for key, value, kind in fields:
            if kind == "num":
                parts.append(f"{json.dumps(key)}:{value}")
            elif kind == "str":
                parts.append(f"{json.dumps(key)}:{json.dumps(str(value), ensure_ascii=False)}")
            else:
                parts.append(f"{json.dumps(key)}:"
                             + json.dumps([str(x) for x in value], ensure_ascii=False))
        if spec.get("curr") or spec.get("tags") is not None or spec.get("flag"):
            curr = spec.get("curr")
            extra = ('"extra":{"flag":' + str(int(spec.get("flag") or 0)) + ',"tags":'
                     + json.dumps(spec.get("tags") or [], ensure_ascii=False)
                     + ',"transfee":0')
            if curr:
                extra += ',"curr":' + self.curr_json(curr)
            parts.append(extra + "}")
        return "{" + ",".join(parts) + "}"

    def _submit_bills(self, specs, verify=True):
        """一批账单一次 changelist 提交；成功标准：new_ids 覆盖全部新 ID、
        无冲突，且逐笔回拉逐字段一致（含外币 curr）。

        部分接受不是整批拒绝：只要上游已接受任一 ID，就抛
        ``WRITE_PARTIAL_UNCONFIRMED`` 并携带 accepted/missing/conflicted
        ID。调用方不得整批重试，否则会重复创建已接受账单。
        """
        balance_entries = [
            # amount 已是资产币种金额（见 build_common_curr），可精确核验
            (spec.get("assetid") or "-1", spec["bill_type"], spec["amount"], False)
            for spec in specs if str(spec.get("assetid") or "-1") != "-1"]
        balance_before = None
        if balance_entries:
            # 写前确认资产存在并记下余额（读请求，dry-run 也会执行）。
            # dry-run 不需要实时余额，可复用本命令里已读过的资产列表。
            balance_before = self._asset_index(fresh=not self.dry_run)
            missing_assets = sorted({
                str(e[0]) for e in balance_entries
                if str(e[0]) not in balance_before})
            if missing_assets:
                raise QianjiError(
                    "ASSET_NOT_FOUND", f"资产不存在：{','.join(missing_assets)}")
        for spec in specs:
            if spec.get("images"):
                # 先上传全部图片拿到 key，再提交账单（上传失败不会提交账单）。
                spec["image_keys"] = self.upload_bill_images(spec["images"])
        try:
            return self._submit_bill_specs(specs, verify, balance_entries, balance_before)
        except QianjiError as exc:
            uploaded = [k for s in specs for k in s.get("image_keys") or []
                        if not k.startswith("<")]
            if uploaded and "uploaded_keys" not in (exc.details or {}):
                exc.details = dict(exc.details or {}, uploaded_keys=uploaded)
                exc.message = (exc.message + f"（图片已上传 key：{uploaded}，未自动重试）")
                exc.args = (exc.message,)
            raise

    def _submit_bill_specs(self, specs, verify, balance_entries, balance_before):
        now = int(time.time())
        ids = [self.new_bill_id() for _ in specs]
        payload = '{"bills":{"changelist":[' + ",".join(
            self._bill_json(spec, bid, now) for spec, bid in zip(specs, ids)) + "]}}"
        data = self.call("/bill/syncall", {"v": payload})
        result = None
        if isinstance(data, dict):
            sync_result = data.get("sync_result")
            if isinstance(sync_result, dict):
                result = sync_result.get("bill")
        if not isinstance(result, dict):
            raise QianjiError("WRITE_UNCONFIRMED", "钱迹未返回明确的写入结果，请先核查账本再重试")
        new_ids = [str(x) for x in result.get("new_ids") or []]
        conf_ids = [str(x) for x in result.get("conf_ids") or []]
        accepted_ids = [bid for bid in ids if bid in set(new_ids)]
        missing_ids = [bid for bid in ids if bid not in set(new_ids)]
        conflicted_ids = [bid for bid in ids if bid in set(conf_ids)]
        has_failed = str(result.get("has_failed")) in ("1", "True", "true")
        if missing_ids or conflicted_ids or has_failed:
            if not accepted_ids:
                raise QianjiError(
                    "WRITE_REJECTED",
                    f"钱迹未接受这批账单（new_ids={new_ids}，conf_ids={conf_ids}），请核查账本",
                    accepted_ids=[], missing_ids=missing_ids,
                    conflicted_ids=conflicted_ids, retryable=True,
                )
            verified_accepted_ids = []
            unverified_accepted_ids = list(accepted_ids)
            verification_problems = []
            if verify:
                accepted_set = set(accepted_ids)
                accepted_specs = [
                    spec for spec, bid in zip(specs, ids) if bid in accepted_set]
                try:
                    found = self._pull_submitted_bills(accepted_specs, accepted_ids)
                    field_problems = {}
                    for spec, bid in zip(accepted_specs, accepted_ids):
                        if bid not in found:
                            continue
                        problems = self._bill_verification_problems(
                            found[bid], spec)
                        if problems:
                            field_problems[bid] = problems
                    verified_accepted_ids = [
                        bid for bid in accepted_ids
                        if bid in found and bid not in field_problems]
                    unverified_accepted_ids = [
                        bid for bid in accepted_ids
                        if bid not in found or bid in field_problems]
                    if unverified_accepted_ids:
                        verification_problems.append(
                            "回拉未查到已接受账单：" + ",".join(unverified_accepted_ids))
                    for bid, problems in field_problems.items():
                        verification_problems.append(
                            f"账单 {bid} 字段不一致：" + "；".join(problems))
                except QianjiError as exc:
                    verification_problems.append(
                        f"回拉失败（{exc.code}: {exc.message}）")
            raise QianjiError(
                "WRITE_PARTIAL_UNCONFIRMED",
                "钱迹只接受了部分账单，已接受项不得整批重试"
                f"（accepted={accepted_ids}，missing={missing_ids}，"
                f"conflicted={conflicted_ids}）"
                + ("；" + "；".join(verification_problems)
                   if verification_problems else ""),
                accepted_ids=accepted_ids,
                missing_ids=missing_ids,
                conflicted_ids=conflicted_ids,
                verified_accepted_ids=verified_accepted_ids,
                unverified_accepted_ids=unverified_accepted_ids,
                retryable=False,
            )
        created = []
        for spec, bid in zip(specs, ids):
            row = {
                "id": bid, "bookid": spec["bookid"], "cateid": spec["cateid"],
                "type": spec["bill_type"], "money": format(spec["amount"], "f"),
                "remark": spec["remark"], "time": spec["ts"],
            }
            if spec.get("curr"):
                row["currency"] = spec["curr"]["ss"]
                row["source_money"] = format(spec["curr"]["sv"], "f")
                row["curr"] = {k: (format(v, "f") if not isinstance(v, str) else v)
                               for k, v in spec["curr"].items()}
                if spec.get("estimated"):
                    row["estimated"] = True
                    row["estimated_fields"] = list(spec["estimated"])
            row["assetid"] = str(spec.get("assetid") or "-1")
            if spec.get("image_keys"):
                row["images"] = list(spec["image_keys"])
            created.append(row)
        if not verify:
            return created
        try:
            found = self._pull_submitted_bills(specs, ids)
        except QianjiError as exc:
            raise QianjiError(
                "WRITE_UNCONFIRMED",
                "写入已被上游接受，但后置回拉失败，请核查账本后再决定是否重试"
                f"（{exc.code}: {exc.message}）",
                accepted_ids=list(ids), verified=False, retryable=False,
            ) from exc
        for spec, row in zip(specs, created):
            b = found.get(row["id"])
            if b is None:
                raise QianjiError("WRITE_UNCONFIRMED", "写入已被上游接受，但回拉未查到账单，请核查后再重试")
            problems = self._bill_verification_problems(b, spec)
            if problems:
                raise QianjiError(
                    "WRITE_UNCONFIRMED",
                    "回拉到的账单字段与写入不一致：" + "；".join(problems),
                    accepted_ids=list(ids), retryable=False)
            row["verified"] = True
            if spec.get("tags") is not None:
                row["tags"] = list(spec["tags"])
        if balance_before is not None:
            checks = self._check_balances(
                balance_before, self._balance_expectations(
                    [(a, t, m, f, 1) for a, t, m, f in balance_entries]),
                accepted_ids=list(ids))
            by_asset = {c["asset_id"]: c for c in checks}
            for row in created:
                check = by_asset.get(row["assetid"])
                if check is not None:
                    row["balance_verified"] = check["verified"]
                    row["balance_check"] = check
        return created

    def _pull_submitted_bills(self, specs, ids):
        """回拉一批已提交账单（增量优先，缺失再按账本全量），返回 {bill_id: pulled_row}。"""
        found, _deleted = self._verify_pull(ids, [spec["bookid"] for spec in specs])
        return found

    @staticmethod
    def _bill_verification_problems(bill, spec):
        """把提交规格与回拉账单逐字段比较，返回可读问题列表。"""
        from decimal import Decimal, InvalidOperation

        problems = []
        if str(bill.get("bookid")) != str(spec["bookid"]):
            problems.append(
                f"bookid={bill.get('bookid')} ≠ {spec['bookid']}")
        if str(bill.get("time")) != str(spec["ts"]):
            problems.append(f"time={bill.get('time')} ≠ {spec['ts']}")
        if str(bill.get("type")) != str(spec["bill_type"]):
            problems.append(f"type={bill.get('type')} ≠ {spec['bill_type']}")
        if str(bill.get("remark") or "") != str(spec.get("remark") or ""):
            problems.append(
                f"remark={bill.get('remark')!r} ≠ {spec.get('remark')!r}")
        try:
            if Decimal(str(bill.get("money"))) != spec["amount"]:
                problems.append(
                    f"money={bill.get('money')} ≠ {spec['amount']}")
        except (InvalidOperation, TypeError, ValueError):
            problems.append(f"money 回拉值无效：{bill.get('money')}")
        if spec.get("flag"):
            got_flag = str((bill.get("extra") or {}).get("flag"))
            if got_flag != str(spec["flag"]):
                problems.append(f"flag={got_flag} ≠ {spec['flag']}")
        if spec.get("image_keys"):
            got_images = [str(x) for x in (bill.get("images") or [])]
            if got_images != [str(x) for x in spec["image_keys"]]:
                problems.append(f"images={got_images} ≠ {spec['image_keys']}")
        want_asset = str(spec.get("assetid") or "-1")
        if want_asset != "-1" and str(bill.get("assetid")) != want_asset:
            problems.append(f"assetid={bill.get('assetid')} ≠ {want_asset}")
        # 传 -1 时上游会自动映射到默认分类，属服务端归一化，不算不一致。
        if spec["cateid"] != "-1" and \
                str(bill.get("cateid")) != str(spec["cateid"]):
            problems.append(
                f"cateid={bill.get('cateid')} ≠ {spec['cateid']}")
        if spec.get("curr"):
            got = (bill.get("extra") or {}).get("curr") or {}
            curr_issues = QianjiClient.curr_problems(got, spec["curr"])
            if curr_issues:
                problems.append("外币 curr 与提交不一致：" + "；".join(curr_issues))
        if spec.get("tags") is not None:
            got_tags = [str(t) for t in
                        ((bill.get("extra") or {}).get("tags") or [])]
            if got_tags != [str(t) for t in spec["tags"]]:
                problems.append(
                    f"tags={got_tags} ≠ {[str(t) for t in spec['tags']]}")
        return problems

    def _check_tag_count(self, tag_ids):
        """权限边界：普通用户每笔账单只能挂 1 个标签（App 实证，
        与服务端行为吻合）：extra.tags 传 2 个以上时服务端会丢弃整段
        extra——新建账单丢标签、改账还会连带清掉账单原有的标签与
        flag（2026-12-03 实测，25+ 种编码变体一致）。这是免费档的
        产品规则、不是服务端 bug；普通用户口径下在提交前直接拒绝，
        绝不让这种提交落到服务端。会员档位下放行提交（会员可否多
        标签未验），仍保留回拉核验、不一致照常报错。"""
        if len(tag_ids) <= 1:
            return
        if self.account_membership()["tier"] == "member":
            return
        raise QianjiError(
            "UNSUPPORTED",
            "普通用户每笔账单只能挂 1 个标签（会员可否多标签未验）："
            "传 2 个以上标签时服务端会丢弃整段附加信息（改账还会清掉"
            "原有标签），已在提交前拦截",
        )

    # ---------- 资产余额核验（普通收支/改账/删账） ----------
    # 信用卡（2）与借贷（5）类资产的余额符号口径未在真实账号核验，
    # 不一致时只报 balance_verified=false，不当失败。
    _BALANCE_TENTATIVE_ASSET_TYPES = ("2", "5")

    def _asset_index(self, fresh=False):
        """资产索引；fresh=True 时绕过单命令读缓存（余额核验前后必须实时读）。"""
        if fresh:
            self._asset_memo = {}
        return {a["id"]: a for a in self.list_assets(include_hidden=True)}

    @staticmethod
    def _bill_asset_effect(bill_type, amount):
        """普通账单对关联资产余额的预期影响：支出/待报销减、收入加。"""
        t = int(bill_type)
        if t in (0, 5):
            return -amount
        if t == 1:
            return amount
        return None

    def _balance_expectations(self, entries):
        """entries: [(assetid, bill_type, amount, foreign, sign)]，sign=+1 计入、-1 回滚。

        返回 {assetid: {"delta": Decimal|None, "reasons": [...], "tentative": bool}}。
        """
        from decimal import Decimal

        out = {}
        for assetid, bill_type, amount, foreign, sign in entries:
            assetid = str(assetid)
            if assetid == "-1":
                continue
            slot = out.setdefault(
                assetid, {"delta": Decimal("0"), "reasons": [], "tentative": False})
            if foreign:
                slot["reasons"].append("外币账单，余额按原币/汇率联动，无法精确判断")
            effect = self._bill_asset_effect(bill_type, Decimal(str(amount)))
            if effect is None:
                slot["reasons"].append(f"账单类型 {bill_type} 的余额口径未知")
                continue
            if int(bill_type) == 5:
                slot["tentative"] = True
            if slot["delta"] is not None:
                slot["delta"] += effect * sign
        return out

    def _check_balances(self, before, expectations, accepted_ids=None):
        """写后重读资产余额并与预期比较；返回检查结果列表。

        普通资金资产在可判断时余额变化不符抛 WRITE_UNCONFIRMED（账单已落账，
        不要重试）；外币/信用卡/借贷/口径未知时只报 verified=false 并说明。
        """
        from decimal import Decimal, InvalidOperation

        if not expectations:
            return []
        checks = []
        try:
            after = self._asset_index(fresh=True)
        except QianjiError as exc:
            for assetid, exp in expectations.items():
                checks.append({
                    "asset_id": assetid, "verified": False,
                    "reason": f"写后读取资产失败（{exc.code}），余额未核验"})
            return checks
        hard_failures = []
        for assetid, exp in expectations.items():
            old = before.get(assetid) or {}
            new = after.get(assetid) or {}
            reasons = list(exp["reasons"])
            tentative = exp["tentative"]
            # 预期变化量一律是资产币种金额（账单 money / 转入 tv / 退款到账额），
            # 外币资产同样精确核验。
            if str(old.get("type")) in self._BALANCE_TENTATIVE_ASSET_TYPES:
                tentative = True
            try:
                before_money = Decimal(str(old.get("money")))
                after_money = Decimal(str(new.get("money")))
                actual = after_money - before_money
            except (InvalidOperation, TypeError, ValueError):
                before_money = after_money = actual = None
                reasons.append("资产余额字段无效或资产已不存在")
            expected = exp["delta"]
            check = {
                "asset_id": assetid,
                "asset_name": new.get("name") or old.get("name"),
                "currency": str(old.get("currency") or new.get("currency") or "") or None,
                "before": None if before_money is None else format(before_money, "f"),
                "after": None if after_money is None else format(after_money, "f"),
                "expected_delta": None if expected is None else format(expected, "f"),
                "actual_delta": None if actual is None else format(actual, "f"),
            }
            if reasons or expected is None or actual is None:
                check["verified"] = False
                check["reason"] = "；".join(reasons) or "余额口径无法判断"
            elif actual == expected:
                check["verified"] = True
            else:
                check["verified"] = False
                if tentative:
                    check["reason"] = ("信用卡/借贷类资产或待报销账单的余额口径未核实，"
                                       "实际变化与预期不同，请人工确认")
                else:
                    check["reason"] = "余额变化与预期不一致"
                    hard_failures.append(check)
            checks.append(check)
        self.last_balance_checks = checks
        if hard_failures:
            desc = "；".join(
                f"资产 {c['asset_id']} 预期 {c['expected_delta']} 实际 {c['actual_delta']}"
                for c in hard_failures)
            raise QianjiError(
                "WRITE_UNCONFIRMED",
                "账单已落账，但资产余额变化与预期不一致（不要重试，请核查）：" + desc,
                accepted_ids=list(accepted_ids or []), balance_checks=checks,
                retryable=False, verified=False)
        return checks

    def create_bill(self, bookid, cateid, money, bill_type=0, remark="",
                    when=None, verify=True, currency=None, base_money=None,
                    tags=None, assetid="-1", images=None, account_amount=None,
                    flag=None):
        """新建一笔普通账单（支出 0 / 收入 1 / 待报销 5）。

        currency 给出原币币种时 money 为原币金额：按币种表汇率换算成本位币
        存储，extra.curr 记录原币；base_money 可显式指定实际本位币金额
        （如银行卡实际结算额），覆盖汇率换算。tags 为标签 ID 列表，写进
        extra.tags 并回拉核验；给出 tags 时会先自动开启账号标签开关
        （tagon，见 _ensure_tag_enabled）。成功标准同 _submit_bills。
        """
        spec = self._prepare_bill(bookid, cateid, money, bill_type, remark,
                                  when, currency, base_money, tags=tags,
                                  assetid=assetid, images=images,
                                  account_amount=account_amount, flag=flag)
        if tags is not None:
            self._ensure_tag_enabled()
        return self._submit_bills([spec], verify=verify)[0]

    def create_bills(self, bill_kwargs_list):
        """批量新建账单：参数为 create_bill 的 kwargs 列表（cateid 须已解析）。
        一次提交、逐笔回拉核验；任一笔校验失败在提交前整体放弃。"""
        specs = [self._prepare_bill(**kw) for kw in bill_kwargs_list]
        if not specs:
            raise QianjiError("PARAM", "批量记账至少需要一笔")
        if any(kw.get("tags") is not None for kw in bill_kwargs_list):
            self._ensure_tag_enabled()
        return self._submit_bills(specs, verify=True)

    # ---------- 写入：平账（把资产调到目标余额） ----------
    def balance_set(self, asset_id, target, mode="bill", cateids=None, when=None,
                    remark=None, bookid="-1"):
        """把资产余额调到 target（资产币种）。

        mode="bill"：生成一笔平账账单补差额（差额 >0 收入、<0 支出，extra.flag=1
        不计收支，备注「平账(旧 ~ 新)」+ 用户备注），写后核验余额恰为目标值。
        与官方 App「改余额并生成账单」形态一致。cateids={0: 支出分类, 1: 收入分类}，
        缺省 -1（服务端映射默认分类）。
        mode="silent"：不生成账单，/asset/submit 直接改余额；核验余额并如实报告
        extra.initmoney 是否被服务端改动。差额为 0 时什么都不做。
        """
        from decimal import Decimal, InvalidOperation

        if mode not in ("bill", "silent"):
            raise QianjiError("PARAM", "mode 只能是 bill 或 silent")
        try:
            goal = Decimal(str(target))
        except InvalidOperation:
            raise QianjiError("MONEY", "目标余额无效")
        if goal != goal.quantize(Decimal("0.01")) or abs(goal) > Decimal("999999999.99"):
            raise QianjiError("MONEY", "目标余额最多两位小数")
        goal = goal.quantize(Decimal("0.01"))
        before = self._asset_index(fresh=not self.dry_run)
        asset_id = str(asset_id)
        asset = before.get(asset_id)
        if asset is None:
            raise QianjiError("ASSET_NOT_FOUND", f"资产不存在：{asset_id}")
        currency = self.asset_currency(asset_id, before)
        old = Decimal(str(asset.get("money")))
        diff = goal - old
        result = {
            "asset_id": asset_id, "asset_name": asset.get("name"), "currency": currency,
            "mode": mode, "before": format(old, "f"), "target": format(goal, "f"),
            "diff": format(diff, "f"),
        }
        if diff == 0:
            result.update(changed=False, verified=True,
                          message="当前余额已等于目标值，未做任何修改")
            return result
        note = f"{asset.get('name')}：{format(old, 'f')} → {format(goal, 'f')} {currency}（差额 {format(diff, 'f')}）"
        if mode == "bill":
            bill_type = 1 if diff > 0 else 0
            text = f"平账({format(old, 'f')} ~ {format(goal, 'f')})"
            if remark:
                text += f" {remark}"
            cateid = str((cateids or {}).get(bill_type, "-1"))
            if self.dry_run:
                self.dry_run_notes.append(
                    f"平账（生成账单，flag=1 不计收支）{note}；"
                    f"将记 {'收入' if bill_type == 1 else '支出'} {format(abs(diff), 'f')} {currency}")
            created = self.create_bill(
                bookid, cateid, format(abs(diff), "f"), bill_type=bill_type, remark=text,
                when=when, assetid=asset_id, flag=1)
            check = created.get("balance_check") or {}
            final = check.get("after")
            ok = final is not None and Decimal(str(final)) == goal
            result.update(changed=True, bill_id=created["id"], bill_type=bill_type,
                          remark=text, after=final, balance_verified=ok,
                          verified=bool(created.get("verified")) and ok, bill=created)
            if not ok:
                result["reason"] = check.get("reason") or "写后余额不等于目标值"
            return result
        # silent：直接改资产余额
        init_before = self._asset_initmoney(asset)
        if self.dry_run:
            self.dry_run_notes.append(f"平账（静默改余额，不生成账单）{note}")
        self.submit_asset(asset_id=asset_id, money=format(goal, "f"))
        after = self._asset_index(fresh=True).get(asset_id) or {}
        final = Decimal(str(after.get("money")))
        init_after = self._asset_initmoney(after)
        result.update(
            changed=True, after=format(final, "f"), balance_verified=final == goal,
            verified=final == goal, initmoney_before=init_before,
            initmoney_after=init_after,
            initmoney_changed=(init_before != init_after) if None not in (
                init_before, init_after) else None)
        if final != goal:
            raise QianjiError(
                "WRITE_UNCONFIRMED", f"已提交改余额，但回拉余额 {format(final, 'f')} ≠ 目标 "
                f"{format(goal, 'f')}，请核查（不要重试）", retryable=False)
        return result

    @staticmethod
    def _asset_initmoney(asset):
        extra = asset.get("extra")
        if isinstance(extra, str) and extra.strip().startswith("{"):
            try:
                extra = json.loads(extra)
            except ValueError:
                extra = {}
        if not isinstance(extra, dict) or extra.get("initmoney") is None:
            return None
        return str(extra.get("initmoney"))

    # ---------- 写入：转账与信用卡还款 ----------
    def create_transfer(self, bookid, from_id, target_id, money, fee=0,
                        discount=0, remark="", when=None, credit=False,
                        to_amount=None, estimate=False, base_money=None):
        """转账（type=2）或信用卡还款（type=3），资产间划转。

        金额口径（按实际接口行为整理，沙箱实测无费情形）：
        money 为来源资产的总出账；transfee = 手续费（正）或优惠（负），
        两者不能同时大于 0；账单 money = 总出账 − |transfee|，即目标资产
        的实际入账。成功标准：回拉账单字段一致，且两资产余额变动与口径
        一致（来源 −money、目标 +账单 money）。
        """
        from decimal import Decimal

        amount = self._validate_money(money)

        def _amt(value, label):
            from decimal import Decimal as D, InvalidOperation

            try:
                d = D(str(value))
            except InvalidOperation:
                raise QianjiError("MONEY", f"{label}无效")
            if d < 0 or d > D("999999999.99") or d != d.quantize(D("0.01")):
                raise QianjiError("MONEY", f"{label}必须不小于 0、最多两位小数")
            return d

        fee_d = _amt(fee, "手续费")
        dis_d = _amt(discount, "优惠金额")
        if fee_d > 0 and dis_d > 0:
            raise QianjiError("PARAM", "手续费与优惠不能同时大于 0")
        if fee_d > amount or dis_d > amount:
            raise QianjiError("PARAM", "手续费/优惠不能大于转账金额")
        adjustment = fee_d if fee_d > 0 else -dis_d
        stored = amount - abs(adjustment)
        assets = self._asset_index(fresh=not self.dry_run)
        if str(from_id) not in assets:
            raise QianjiError("ASSET_NOT_FOUND", "来源资产不存在")
        if str(target_id) not in assets:
            raise QianjiError("ASSET_NOT_FOUND", "目标资产不存在")
        if str(from_id) == str(target_id):
            raise QianjiError("PARAM", "来源与目标资产不能相同")
        src, dst = assets[str(from_id)], assets[str(target_id)]
        before_src = Decimal(str(src["money"]))
        before_dst = Decimal(str(dst["money"]))
        # 跨币种：ss/sv = 转出资产币种/金额，ts/tv = 转入资产币种/实际到账，bs/bv = 本位币折算。
        base = self.base_currency()
        src_cur = str(src.get("currency") or "").strip() or base
        dst_cur = str(dst.get("currency") or "").strip() or base
        # 余额口径（作者账号 1 万笔账单重算验证，54 笔带优惠的转账/还款）：
        #   手续费 transfee>0：转出 −(money+手续费)，转入 +money；
        #   优惠   transfee<0：转出 −money，        转入 +(money+优惠)。
        # 即转出 −money−max(fee,0)，转入 +money+max(−fee,0)（跨币种时转入 +tv）。
        debited = stored + max(adjustment, Decimal("0"))
        effective = stored + max(-adjustment, Decimal("0"))
        curr, credited, estimated = None, effective, []
        if src_cur != dst_cur:
            if to_amount not in (None, ""):
                tv = self._validate_money(to_amount)
            elif estimate:
                tv = self.fx_convert(effective, src_cur, dst_cur)
                estimated.append("tv")
            else:
                raise QianjiError(
                    "TO_AMOUNT_REQUIRED",
                    f"{src_cur} → {dst_cur} 跨币种转账：请用 --to-amount 给出转入资产实际到账金额，"
                    "或加 --estimate 按当前汇率估算")
            if dst_cur == base:
                bv = tv
            elif src_cur == base:
                bv = effective
            elif base_money not in (None, ""):
                bv = self._validate_money(base_money)
            else:
                bv = self.fx_convert(effective, src_cur, base)
                estimated.append("bv")
            if base_money not in (None, "") and bv != self._validate_money(base_money):
                raise QianjiError("CURRENCY", "一端为本位币时 --base-money 由该端金额决定，不能另给")
            curr = {"ss": src_cur, "sv": amount, "bs": base, "bv": bv,
                    "ts": dst_cur, "tv": tv}
            credited = tv
        elif to_amount not in (None, "") and self._validate_money(to_amount) != effective:
            raise QianjiError("CURRENCY", "同币种转账的到账金额由金额与手续费决定，不接受 --to-amount")
        now = int(time.time())
        ts = int(when) if when is not None else now
        bill_id = self.new_bill_id()
        bill_type = 3 if credit else 2
        adj_token = str(int(adjustment)) if adjustment == adjustment.to_integral_value() \
            else format(adjustment, "f")
        parts = [
            f'"id":{bill_id}',
            f'"userid":{json.dumps(self.session.get("uid", ""))}',
            f'"bookid":{int(bookid)}',
            f'"time":{ts}',
            f'"type":{bill_type}',
            f'"money":{format(stored, "f")}',
            f'"remark":{json.dumps(remark or "", ensure_ascii=False)}',
            '"status":2',
            '"cateid":-1',
            '"assetid":-1',
            f'"fromid":{int(from_id)}',
            f'"targetid":{int(target_id)}',
            f'"fromact":{json.dumps(src.get("name", ""), ensure_ascii=False)}',
            f'"targetact":{json.dumps(dst.get("name", ""), ensure_ascii=False)}',
            f'"descinfo":{json.dumps(str(src.get("name", "")) + "->" + str(dst.get("name", "")), ensure_ascii=False)}',
            f'"createtime":{now}',
            f'"updatetime":{now}',
            '"platform":0',
            '"images":[]',
            '"extra":{"transfee":' + adj_token
            + (',"curr":' + self.curr_json(curr) if curr else "") + "}",
        ]
        payload = '{"bills":{"changelist":[{' + ",".join(parts) + "}]}}"
        data = self.call("/bill/syncall", {"v": payload})
        self._check_sync_result(data, "new_ids", bill_id)
        found_map, _deleted = self._verify_pull([bill_id], [str(bookid)])
        found = found_map.get(bill_id)
        if found is None:
            raise QianjiError("WRITE_UNCONFIRMED", "写入已被上游接受，但回拉未查到这笔转账，请核查后再重试")
        if found["type"] != bill_type or str(found.get("fromid")) != str(from_id) or \
                str(found.get("targetid")) != str(target_id) or \
                Decimal(str(found["money"])) != stored:
            raise QianjiError("WRITE_UNCONFIRMED", "回拉到的转账字段与写入不一致")
        if curr:
            issues = self.curr_problems((found.get("extra") or {}).get("curr"), curr)
            if issues:
                raise QianjiError(
                    "WRITE_UNCONFIRMED", "回拉到的跨币种金额与写入不一致：" + "；".join(issues),
                    accepted_ids=[bill_id], retryable=False)
        after = self._asset_index(fresh=True)
        got_src = Decimal(str(after[str(from_id)]["money"])) - before_src
        got_dst = Decimal(str(after[str(target_id)]["money"])) - before_dst
        balance_checks = [
            {"asset_id": str(from_id), "currency": src_cur,
             "expected_delta": format(-debited, "f"), "actual_delta": format(got_src, "f"),
             "verified": got_src == -debited},
            {"asset_id": str(target_id), "currency": dst_cur,
             "expected_delta": format(credited, "f"), "actual_delta": format(got_dst, "f"),
             "verified": got_dst == credited},
        ]
        if not all(c["verified"] for c in balance_checks):
            raise QianjiError(
                "WRITE_UNCONFIRMED", "转账已落账，但资产余额变动与预期不一致，请核查（不要重试）",
                accepted_ids=[bill_id], balance_checks=balance_checks, retryable=False)
        return {
            "id": bill_id, "type": bill_type, "bookid": str(bookid),
            "fromid": str(from_id), "targetid": str(target_id),
            "from_name": src.get("name"), "target_name": dst.get("name"),
            "money": format(amount, "f"), "stored_money": format(stored, "f"),
            "transfee": format(adjustment, "f"), "remark": remark or "",
            "time": ts, "verified": True,
            "from_currency": src_cur, "target_currency": dst_cur,
            "target_amount": format(credited, "f"),
            "curr": ({k: (v if isinstance(v, str) else format(v, "f")) for k, v in curr.items()}
                     if curr else None),
            "estimated": bool(estimated), "estimated_fields": estimated,
            "balance_checks": balance_checks, "balance_verified": True,
        }

    # ---------- 写入：改账与删账 ----------
    _NUMERIC_KEYS = {
        "id", "bookid", "cateid", "assetid", "fromid", "targetid", "time",
        "type", "money", "status", "createtime", "updatetime", "platform",
        "billid",
    }
    _KNOWN_BILL_KEYS = _NUMERIC_KEYS | {"userid", "remark", "images", "extra", "tags"}

    @classmethod
    def _encode_bill(cls, bill):
        """把账单 dict 编码为 syncall 载荷：数字字段用裸数字 token，其余 JSON 编码。"""
        parts = []
        for key, value in bill.items():
            if key in cls._NUMERIC_KEYS:
                parts.append(f"{json.dumps(key)}:{value}")
            elif key == "extra":
                parts.append(f"{json.dumps(key)}:{cls._encode_extra(value)}")
            else:
                parts.append(f"{json.dumps(key)}:{json.dumps(value, ensure_ascii=False)}")
        return "{" + ",".join(parts) + "}"

    @staticmethod
    def _encode_extra(extra):
        """extra 支持 flag/tags/transfee/curr 四键；其他复杂结构直接拒绝编辑。

        标签口径（2026-12-03 第七轮实测确证）：tags 为 tagId 字符串数组，
        原样编码进 extra.tags。"""
        if not isinstance(extra, dict):
            raise QianjiError("WRITE_SCENARIO", "账单 extra 结构异常，暂不支持编辑")
        if set(extra) - {"flag", "tags", "transfee", "curr"}:
            raise QianjiError("WRITE_SCENARIO", "账单带优惠等复杂附加信息，暂不支持编辑")
        tags = extra.get("tags") or []
        if not isinstance(tags, list):
            raise QianjiError("WRITE_SCENARIO", "账单 extra.tags 结构异常，暂不支持编辑")
        out = '{"flag":%s,"tags":%s,"transfee":%s' % (
            extra.get("flag", 0),
            json.dumps([str(t) for t in tags], ensure_ascii=False),
            extra.get("transfee", 0))
        curr = extra.get("curr")
        if curr:
            if not isinstance(curr, dict) or set(curr) - {"ss", "sv", "bs", "bv", "ts", "tv"}:
                raise QianjiError("WRITE_SCENARIO", "账单 extra.curr 含未识别字段，暂不支持编辑")
            out += ',"curr":' + QianjiClient.curr_json(curr)
        return out + "}"

    @staticmethod
    def _bill_has_relations(raw):
        extra = raw.get("extra")
        if not isinstance(extra, dict):
            return False
        if extra.get("rfds") or extra.get("bxs"):
            return True
        try:
            if float(extra.get("refundv") or 0) > 0:
                return True
        except (TypeError, ValueError):
            return True
        return str(extra.get("baoxiaoed", "0")) == "1"

    def _check_sync_result(self, data, key, bill_id):
        result = None
        if isinstance(data, dict):
            sync_result = data.get("sync_result")
            if isinstance(sync_result, dict):
                result = sync_result.get("bill")
        if not isinstance(result, dict):
            raise QianjiError("WRITE_UNCONFIRMED", "钱迹未返回明确的写入结果，请先核查账本再重试")
        ids = [str(x) for x in result.get(key) or []]
        conf_ids = [str(x) for x in result.get("conf_ids") or []]
        if bill_id not in ids or conf_ids or \
                str(result.get("has_failed")) in ("1", "True", "true"):
            raise QianjiError(
                "WRITE_REJECTED",
                f"钱迹未接受本次操作（{key}={ids}，conf_ids={conf_ids}），请核查账本",
            )

    # 查找原账单的增量窗口（按服务端变更时间过滤；作者账号观察：窗口内
    # 返回的账单业务日期可远早于窗口，说明 lasttimes 是变更水位）。
    FIND_BILL_WINDOW_SECONDS = 14 * 86400
    VERIFY_WINDOW_SECONDS = 3600

    def _window_pull(self, seconds):
        since = int(time.time()) - int(seconds)
        return self.sync_pull_since({"-1": str(since)}, "-1")

    def _cache_pull(self):
        """用本地增量缓存（若有）：先按缓存水位增量刷新再返回全部原始账单。"""
        if not self.cache_lookup:
            return None
        from . import state

        uid = str(self.session.get("uid") or "")
        cache = state.load_bill_cache(uid, "-1")
        if cache is None:
            return None
        delta = self.sync_pull_since(cache["lasttimes"], "-1")
        bills = dict(cache["bills"])
        cats = dict(cache.get("categories") or {})
        for raw in delta["changes"]:
            bills[str(raw.get("id"))] = raw
        for did in delta["deletes"]:
            bills.pop(str(did), None)
        for raw in delta["categories"]:
            cats[f"{raw.get('bookid')}:{raw.get('id')}"] = raw
        try:
            state.save_bill_cache(uid, "-1", delta["lasttimes"], bills, cats)
        except OSError:
            pass
        return bills

    def _find_raw_bill(self, bill_id, live=False):
        """找原始账单：本命令读缓存 → 本地增量缓存 → 近期增量窗口 → 全量。

        live=True 时跳过本地文件缓存（文件缓存丢失了数字/字符串类型信息，
        需要原样回写关系字段时必须实时回拉）。
        """
        bill_id = str(bill_id)
        if bill_id in self._raw_bill_memo:
            return dict(self._raw_bill_memo[bill_id])
        found = None
        cached = None if live else self._cache_pull()
        if cached is not None and bill_id in cached:
            found = cached[bill_id]
        if found is None:
            window = self._window_pull(self.FIND_BILL_WINDOW_SECONDS)
            for raw in window["changes"]:
                if str(raw.get("id")) == bill_id:
                    found = raw
            if found is not None and bill_id in set(window["deletes"]):
                found = None
        if found is None:
            pulled = self.sync_pull_raw("-1")
            for raw in pulled["bills"]:
                if str(raw.get("id")) == bill_id:
                    found = raw
        if found is None:
            raise QianjiError("BILL_NOT_FOUND", f"找不到账单 {bill_id}")
        self._raw_bill_memo[bill_id] = dict(found)
        return dict(found)

    def _verify_pull(self, ids, bookids=None, optional=()):
        """写后核验回拉：先拉近 1 小时变更窗口，缺的再按账本全量回拉。

        返回 ({id: 归一化账单}, {已在增量里被删除的 id})。
        """
        ids = [str(x) for x in ids]
        optional = {str(x) for x in optional}
        found, deleted = {}, set()
        window = self._window_pull(self.VERIFY_WINDOW_SECONDS)
        for raw in window["changes"]:
            rid = str(raw.get("id"))
            if rid in ids or rid in optional:
                found[rid] = normalize_bill(raw)
        for did in window["deletes"]:
            if str(did) in ids:
                deleted.add(str(did))
                found.pop(str(did), None)
        missing = [i for i in ids if i not in found and i not in deleted]
        if missing:
            for bookid in sorted(set(bookids or ["-1"])):
                pulled = self.sync_pull_all(str(bookid))
                for b in pulled["bills"]:
                    if b["id"] in missing:
                        found[b["id"]] = b
        return found, deleted

    def _assert_own_bill(self, raw):
        uid = self.session.get("uid")
        if uid and str(raw.get("userid")) != str(uid):
            raise QianjiError("OWNERSHIP", "只能操作自己创建的账单")

    def delete_bill(self, bill_id):
        """删除一笔账单：syncall 的 dellist。删后回拉确认不存在才算成功。"""
        bill_id = str(bill_id)
        if not bill_id.isdigit():
            raise QianjiError("PARAM", "账单 ID 无效")
        raw = self._find_raw_bill(bill_id)
        self._assert_own_bill(raw)
        self.audit_before.append(dict(raw))
        if self._bill_has_relations(raw):
            raise QianjiError("RELATED_BILL", "已关联退款或报销的账单暂不支持删除，请先在钱迹 App 处理关联记录")
        summary = {
            "id": bill_id, "bookid": str(raw.get("bookid")),
            "money": str(raw.get("money")), "type": int(raw.get("type", 0)),
            "remark": raw.get("remark", ""), "time": int(raw.get("time", 0)),
            "assetid": str(raw.get("assetid", "-1")),
        }
        asset_rows = None
        if summary["assetid"] != "-1" and int(raw.get("type", -1)) in (0, 1, 5):
            asset_rows = self._asset_index(fresh=not self.dry_run)
        data = self.call("/bill/syncall", {"v": f'{{"bills":{{"dellist":[{bill_id}]}}}}'})
        self._check_sync_result(data, "del_ids", bill_id)
        found, _deleted = self._verify_pull([bill_id], ["-1"])
        if bill_id in found:
            raise QianjiError("WRITE_UNCONFIRMED", "上游接受了删除，但回拉仍能查到这笔账单，请核查")
        summary["deleted"] = True
        summary["verified"] = True
        if asset_rows is not None:
            # 删除由服务端回滚余额（作者账号观察）；这里只报告，不当删除失败。
            foreign = False  # 账单 money 即资产币种金额
            try:
                checks = self._check_balances(asset_rows, self._balance_expectations([
                    (summary["assetid"], int(raw.get("type")), raw.get("money"), foreign, -1)
                ]), accepted_ids=[bill_id])
            except QianjiError as exc:
                checks = list((exc.details or {}).get("balance_checks") or [])
            summary["balance_checks"] = checks
            summary["balance_verified"] = bool(checks) and all(c["verified"] for c in checks)
        return summary

    # 回拉账单里的展示字段：普通收支关联资产时 fromact/descinfo 为资产名
    # （作者账号观察，2026-12-13）；改资产时同步改写，不关联时移除。
    _ASSET_DISPLAY_KEYS = ("fromact", "descinfo")

    def update_bill(self, bill_id, money=None, cateid=None, bill_type=None,
                    remark=None, when=None, tags=None, flag=None, assetid=None,
                    add_images=None, clear_images=False, account_amount=None,
                    base_money=None, estimate=False):
        """修改一笔普通账单：以原始账单为底回填全量字段，只覆盖要改的项。

        护栏：外币/未知字段，或已关联退款报销的账单拒绝编辑；图片原样保留，可追加或清空；
        改收支类型时必须同时给新分类。关联资产的账单允许编辑，assetid
        可改到另一资产或 "-1"（取消关联）；金额/资产/类型变化时写后
        核验相关资产余额（旧资产回滚、新资产扣/加）。

        标签铁律（2026-12-03 第七轮 2 正 4 负对照实测）：changelist 更新项
        须顶层 "tags" 与 extra.tags 同时出现，extra 才会落库，最终存值取
        extra.tags；tags=[] 可清空标签。flag 为位掩码（1=不计收支、2=不计
        预算，可叠加），以字符串存进 extra.flag。未传 tags/flag 时原值保留。
        """
        from decimal import Decimal, InvalidOperation

        bill_id = str(bill_id)
        raw = self._find_raw_bill(bill_id)
        self._assert_own_bill(raw)
        if self._bill_has_relations(raw):
            funds = {"money": money, "bill_type": bill_type, "assetid": assetid,
                     "account_amount": account_amount, "base_money": base_money,
                     "image": add_images or None,
                     "clear_images": clear_images or None}
            touched = sorted(k for k, v in funds.items() if v not in (None, "", False))
            if touched:
                raise QianjiError(
                    "RELATED_BILL",
                    "已关联退款或报销的账单只能改备注/分类/日期/标签/flag，"
                    f"不能改 {'、'.join(touched)}（会破坏关联金额）")
            return self._update_related_bill(bill_id, cateid, remark, when, tags, flag)
        self.audit_before.append(dict(raw))
        # 服务端回拉会带展示字段（bookname 等），回填前统一剔除
        raw = {k: v for k, v in raw.items()
               if k not in ("bookname", "category", "asset", "user")}
        unknown = set(raw) - self._KNOWN_BILL_KEYS - set(self._ASSET_DISPLAY_KEYS)
        if unknown:
            raise QianjiError("WRITE_SCENARIO", f"账单含未识别字段 {sorted(unknown)}，暂不支持编辑")
        from .images import MAX_BILL_IMAGES, ImageError, validate_image_keys

        old_images = raw.get("images") or []
        if not isinstance(old_images, list):
            raise QianjiError("WRITE_SCENARIO", "账单 images 结构异常，暂不支持编辑")
        try:
            old_images = validate_image_keys(old_images)
        except ImageError as exc:
            raise QianjiError("WRITE_SCENARIO", exc.message)
        add_images = list(add_images or [])
        kept_images = [] if clear_images else list(old_images)
        if len(kept_images) + len(add_images) > MAX_BILL_IMAGES:
            raise QianjiError(
                "IMAGE_COUNT",
                f"每笔账单最多 {MAX_BILL_IMAGES} 张图片（原有 {len(kept_images)} 张，"
                f"追加 {len(add_images)} 张）")
        if self._bill_has_relations(raw):
            raise QianjiError("RELATED_BILL", "已关联退款或报销的账单暂不支持编辑")
        if int(raw.get("type", -1)) not in (0, 1, 5):
            raise QianjiError("WRITE_SCENARIO", "只支持编辑支出/收入/待报销账单")
        old_asset = str(raw.get("assetid", "-1"))
        old_type = int(raw.get("type"))
        try:
            old_money = Decimal(str(raw.get("money")))
        except InvalidOperation:
            raise QianjiError("WRITE_SCENARIO", "原账单金额无效，暂不支持编辑")
        updated = dict(raw)
        if bill_type is not None:
            if int(bill_type) not in (0, 1, 5):
                raise QianjiError("TYPE", "类型只支持 0 支出 / 1 收入 / 5 待报销")
            if int(bill_type) != int(raw["type"]) and cateid is None:
                raise QianjiError("PARAM", "修改收支类型时必须同时提供新分类")
            updated["type"] = str(int(bill_type))
        if money is not None:
            try:
                amount = Decimal(str(money))
            except InvalidOperation:
                raise QianjiError("MONEY", "金额无效")
            if amount <= 0 or amount > Decimal("999999999.99") or \
                    amount != amount.quantize(Decimal("0.01")):
                raise QianjiError("MONEY", "金额必须大于 0、最多两位小数")
            updated["money"] = format(amount, "f")
        if cateid is not None:
            updated["cateid"] = str(cateid)
        if remark is not None:
            updated["remark"] = remark
        if when is not None:
            updated["time"] = str(int(when))
        new_asset = old_asset
        asset_rows = None
        if assetid is not None:
            new_asset = str(assetid)
            if not new_asset.lstrip("-").isdigit():
                raise QianjiError("PAYLOAD", "assetid 必须是数字 ID（-1 表示不关联资产）")
        # ---- 多币种：--money 是来源币种金额（sv），账单 money = 资产币种金额 ----
        old_extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}
        old_curr = old_extra.get("curr") if isinstance(old_extra.get("curr"), dict) else None
        # 只有金额/资产/换算金额变化时才重建 curr；否则原样保留（含历史形态）。
        fx_relevant = (money is not None or new_asset != old_asset
                       or account_amount not in (None, "") or base_money not in (None, "")) \
            and (old_curr is not None or account_amount not in (None, "")
                 or base_money not in (None, "")
                 or old_asset != "-1" or new_asset != "-1")
        new_curr = old_curr
        fx_estimated = []
        if fx_relevant:
            rows = self._asset_index(fresh=not self.dry_run)
            base = self.base_currency()
            if new_asset != "-1" and new_asset not in rows:
                raise QianjiError("ASSET_NOT_FOUND", f"资产不存在：{new_asset}")
            oa_cur = self.asset_currency(old_asset, rows) if old_asset in rows else None
            na_cur = self.asset_currency(new_asset, rows) if new_asset != "-1" else None
            src = str(old_curr.get("ss")) if old_curr else (oa_cur or base)
            old_sv = Decimal(str(old_curr.get("sv"))) if old_curr else old_money
            new_sv = Decimal(str(updated["money"])) if money is not None else old_sv
            needs_curr = (old_curr is not None or src != base or (na_cur not in (None, base))
                          or account_amount not in (None, "") or base_money not in (None, ""))
            if needs_curr:
                hint = {}
                if old_curr and old_curr.get("bv") is not None and \
                        (na_cur is not None or old_asset == "-1"):
                    hint["bv"] = self.fx_rescale(old_curr["bv"], old_sv, new_sv)
                same_target = (na_cur == oa_cur and new_asset == old_asset)
                if same_target and na_cur is not None and src != na_cur:
                    if old_curr and old_curr.get("ts") == na_cur and old_curr.get("tv") is not None:
                        hint["tv"] = self.fx_rescale(old_curr["tv"], old_sv, new_sv)
                    else:
                        # 旧账单无 ts/tv：按模型 money 即资产币种金额
                        hint["tv"] = self.fx_rescale(old_money, old_sv, new_sv)
                new_curr, stored, fx_estimated = self.build_common_curr(
                    src, new_sv, na_cur, account_amount=account_amount,
                    base_money=base_money, allow_estimate=bool(estimate), hint=hint)
                updated["money"] = format(stored, "f")
        self.last_fx_estimated = list(fx_estimated)
        new_extra_curr = new_curr
        new_type = int(updated["type"])
        new_money = Decimal(str(updated["money"]))
        balance_relevant = (new_asset != old_asset or new_type != old_type
                            or new_money != old_money)
        if balance_relevant and (old_asset != "-1" or new_asset != "-1"):
            asset_rows = self._asset_index(fresh=not self.dry_run)
            if new_asset != "-1" and new_asset not in asset_rows:
                raise QianjiError("ASSET_NOT_FOUND", f"资产不存在：{new_asset}")
        if new_asset != old_asset:
            updated["assetid"] = new_asset
            if new_asset == "-1":
                for key in self._ASSET_DISPLAY_KEYS:
                    updated.pop(key, None)
            else:
                name = str((asset_rows or {}).get(new_asset, {}).get("name") or "")
                for key in self._ASSET_DISPLAY_KEYS:
                    if key in raw or name:
                        updated[key] = name
        # 标签/flag：extra 与顶层 tags 必须同时出现，extra 才会落库。
        new_extra = dict(updated.get("extra") or {})
        if new_extra_curr:
            new_extra["curr"] = new_extra_curr
        else:
            new_extra.pop("curr", None)
        if tags is not None:
            if not isinstance(tags, (list, tuple)):
                raise QianjiError("PARAM", "tags 须为标签 ID 列表")
            self._check_tag_count([str(t) for t in tags])
            self._ensure_tag_enabled()
            new_extra["tags"] = [str(t) for t in tags]
        if flag is not None:
            new_extra["flag"] = str(int(flag))
        updated["extra"] = new_extra
        updated["tags"] = list(new_extra.get("tags") or [])
        sent_tags = [str(t) for t in updated["tags"]]
        sent_flag = (str(new_extra.get("flag"))
                     if "flag" in new_extra else None)
        # 即使调用方没有显式传 tags，原账单的多标签也会随全量回填再次提交。
        # 普通用户提交多标签会触发服务端丢弃整段 extra，因此必须对“实际
        # 发送值”检查，而不是只检查本次显式参数。
        self._check_tag_count(sent_tags)
        updated["updatetime"] = str(int(time.time()))
        # status=2 是「本地已变更待同步」标记：回拉到的账单 status=1，
        # 原样回填会被服务端当作无变更跳过（change_total=1 但 update_ids 为空，
        # 2026-12-03 测试账号实测）；改账必须置 2，与新建一致。
        updated["status"] = "2"
        images_changed = bool(add_images) or (clear_images and bool(old_images))
        # 原有图片 key 原样保留，追加的图片先上传拿 key（失败则不提交账单）。
        new_keys = self.upload_bill_images(add_images) if add_images else []
        expected_images = kept_images + new_keys
        if images_changed or "images" in updated:
            updated["images"] = expected_images
        payload = '{"bills":{"changelist":[' + self._encode_bill(updated) + "]}}"
        try:
            return self._finish_update(
                bill_id, raw, updated, payload, money, cateid, bill_type, remark,
                sent_tags, sent_flag, new_asset, asset_rows, old_asset, old_type,
                old_money, new_type, new_money, expected_images)
        except QianjiError as exc:
            if new_keys and "uploaded_keys" not in (exc.details or {}):
                exc.details = dict(exc.details or {}, uploaded_keys=list(new_keys))
                exc.message += f"（图片已上传 key：{new_keys}，未自动重试）"
                exc.args = (exc.message,)
            raise

    # 关联退款/报销账单编辑时必须原样保留的 extra 之外的关系相关键由服务端维护；
    # extra 里除 flag/tags 外一律原样回写（rfds/bxs/refundsid/baoxiaoed/curr 等）。
    _EDITABLE_EXTRA_KEYS = ("flag", "tags")

    def _update_related_bill(self, bill_id, cateid, remark, when, tags, flag):
        """编辑已关联退款/报销的账单的非资金字段（备注/分类/日期/标签/flag）。

        原始账单实时回拉（不用文件缓存，保住数字类型），同 ID status=2 提交，
        extra 中的关系字段原样回写；回拉核验关系字段、金额、资产、类型不变，
        且写前写后全部资产余额不变。
        """
        from decimal import Decimal

        self._raw_bill_memo.pop(bill_id, None)
        raw = self._find_raw_bill(bill_id, live=True)
        self._assert_own_bill(raw)
        self.audit_before.append(dict(raw))
        raw = {k: v for k, v in raw.items()
               if k not in ("bookname", "category", "asset", "user")}
        unknown = set(raw) - self._KNOWN_BILL_KEYS - set(self._ASSET_DISPLAY_KEYS)
        if unknown:
            raise QianjiError("WRITE_SCENARIO", f"账单含未识别字段 {sorted(unknown)}，暂不支持编辑")
        if int(raw.get("type", -1)) not in (0, 1, 5):
            raise QianjiError("WRITE_SCENARIO", "只支持编辑支出/收入/待报销账单（退款单请用 refund-edit）")
        extra = raw.get("extra") if isinstance(raw.get("extra"), dict) else {}
        updated = dict(raw)
        if cateid is not None:
            updated["cateid"] = RawNum(str(int(cateid)))
        if remark is not None:
            updated["remark"] = remark
        if when is not None:
            updated["time"] = RawNum(str(int(when)))
        new_extra = dict(extra)
        if tags is not None:
            if not isinstance(tags, (list, tuple)):
                raise QianjiError("PARAM", "tags 须为标签 ID 列表")
            self._check_tag_count([str(t) for t in tags])
            self._ensure_tag_enabled()
            new_extra["tags"] = [str(t) for t in tags]
        if flag is not None:
            new_extra["flag"] = RawNum(str(int(flag)))
        sent_tags = [str(t) for t in (new_extra.get("tags") or [])]
        self._check_tag_count(sent_tags)
        updated["extra"] = new_extra
        updated["tags"] = sent_tags
        updated["updatetime"] = RawNum(str(int(time.time())))
        updated["status"] = RawNum("2")
        payload = '{"bills":{"changelist":[' + encode_preserving(updated) + "]}}"
        before_assets = self._asset_index(fresh=not self.dry_run)
        data = self.call("/bill/syncall", {"v": payload})
        self._check_sync_result(data, "update_ids", bill_id)
        found, _deleted = self._verify_pull([bill_id], [str(raw.get("bookid"))])
        b = found.get(bill_id)
        if b is None:
            raise QianjiError("WRITE_UNCONFIRMED", "上游接受了修改，但回拉未查到这笔账单，请核查",
                              accepted_ids=[bill_id], retryable=False)
        problems = []
        for key in ("money", "assetid", "type", "bookid"):
            want, got = raw.get(key, "-1" if key == "assetid" else None), b.get(key)
            if key == "money":
                if Decimal(str(got)) != Decimal(str(want)):
                    problems.append(f"money {got} ≠ {want}")
            elif str(got) != str(want):
                problems.append(f"{key} {got} ≠ {want}")
        got_extra = b.get("extra") if isinstance(b.get("extra"), dict) else {}
        for key in sorted(set(extra) | set(got_extra)):
            if key in self._EDITABLE_EXTRA_KEYS:
                continue
            if encode_preserving(got_extra.get(key)).replace('"', "") != \
                    encode_preserving(extra.get(key)).replace('"', ""):
                problems.append(f"关系字段 extra.{key} 回拉后变化")
        if remark is not None and str(b.get("remark") or "") != remark:
            problems.append("备注未生效")
        if cateid is not None and str(cateid) != "-1" and str(b.get("cateid")) != str(cateid):
            problems.append("分类未生效")
        if when is not None and str(b.get("time")) != str(int(when)):
            problems.append("日期未生效")
        if [str(t) for t in (got_extra.get("tags") or [])] != sent_tags:
            problems.append("标签未生效")
        if flag is not None and str(got_extra.get("flag")) != str(int(flag)):
            problems.append("flag 未生效")
        after_assets = self._asset_index(fresh=True)
        moved = sorted(
            aid for aid in set(before_assets) | set(after_assets)
            if str((before_assets.get(aid) or {}).get("money")) !=
            str((after_assets.get(aid) or {}).get("money")))
        if moved:
            problems.append("资产余额发生变化：" + ",".join(moved))
        if problems:
            raise QianjiError(
                "WRITE_UNCONFIRMED", "关联账单已提交修改，但核验发现异常（不要重试，请核查）："
                + "；".join(problems), accepted_ids=[bill_id], retryable=False)
        return {
            "id": bill_id, "bookid": str(b.get("bookid")), "money": b["money"],
            "cateid": b.get("cateid"), "type": b["type"], "remark": b.get("remark"),
            "time": b.get("time"), "assetid": str(b.get("assetid", "-1")),
            "relations_preserved": True, "balances_unchanged": True,
            "balance_verified": True, "verified": True,
        }

    def _finish_update(self, bill_id, raw, updated, payload, money, cateid,
                       bill_type, remark, sent_tags, sent_flag, new_asset,
                       asset_rows, old_asset, old_type, old_money, new_type,
                       new_money, expected_images):
        from decimal import Decimal

        data = self.call("/bill/syncall", {"v": payload})
        self._check_sync_result(data, "update_ids", bill_id)
        try:
            found, _deleted = self._verify_pull([bill_id], [str(raw.get("bookid"))])
            pulled = {"bills": list(found.values())}
        except QianjiError as exc:
            raise QianjiError(
                "WRITE_UNCONFIRMED",
                "改账已被上游接受，但后置回拉失败；请先核查，不要直接重试"
                f"（{exc.code}: {exc.message}）",
                accepted_ids=[bill_id], verified=False, retryable=False,
            ) from exc
        for b in pulled["bills"]:
            if b["id"] == bill_id:
                if Decimal(b["money"]) != Decimal(str(updated["money"])):
                    raise QianjiError("WRITE_UNCONFIRMED", "回拉到的金额与修改不一致",
                                      accepted_ids=[bill_id], retryable=False)
                want_curr = (updated.get("extra") or {}).get("curr")
                if want_curr:
                    issues = self.curr_problems((b.get("extra") or {}).get("curr"), want_curr)
                    if issues:
                        raise QianjiError(
                            "WRITE_UNCONFIRMED", "回拉到的币种金额与修改不一致：" + "；".join(issues),
                            accepted_ids=[bill_id], retryable=False)
                if cateid is not None and str(cateid) != "-1" and b["cateid"] != str(cateid):
                    raise QianjiError("WRITE_UNCONFIRMED", "回拉到的分类与修改不一致")
                if bill_type is not None and b["type"] != int(bill_type):
                    raise QianjiError("WRITE_UNCONFIRMED", "回拉到的类型与修改不一致")
                if remark is not None and b["remark"] != remark:
                    raise QianjiError("WRITE_UNCONFIRMED", "回拉到的备注与修改不一致")
                if str(b.get("assetid", "-1")) != new_asset:
                    raise QianjiError(
                        "WRITE_UNCONFIRMED", "回拉到的资产与修改不一致",
                        accepted_ids=[bill_id], retryable=False)
                got_images = [str(x) for x in (b.get("images") or [])]
                if got_images != expected_images:
                    raise QianjiError(
                        "WRITE_UNCONFIRMED",
                        f"回拉到的图片与修改不一致（{got_images} ≠ {expected_images}）",
                        accepted_ids=[bill_id], retryable=False)
                if str(b.get("time")) != str(updated["time"]):
                    raise QianjiError(
                        "WRITE_UNCONFIRMED", "回拉到的账单时间与修改不一致",
                        accepted_ids=[bill_id], retryable=False)
                got_tags = [
                    str(t) for t in ((b.get("extra") or {}).get("tags") or [])]
                if got_tags != sent_tags:
                    raise QianjiError(
                        "WRITE_UNCONFIRMED", "回拉到的标签与修改不一致",
                        accepted_ids=[bill_id], retryable=False)
                if sent_flag is not None and \
                        str((b.get("extra") or {}).get("flag")) != sent_flag:
                    raise QianjiError(
                        "WRITE_UNCONFIRMED", "回拉到的 flag 与修改不一致",
                        accepted_ids=[bill_id], retryable=False)
                result = {
                    "id": bill_id, "bookid": str(raw.get("bookid")),
                    "money": b["money"], "cateid": b["cateid"], "type": b["type"],
                    "remark": b["remark"], "time": b["time"],
                    "assetid": str(b.get("assetid", "-1")),
                    "images": got_images, "verified": True,
                }
                if getattr(self, "last_fx_estimated", None):
                    result["estimated"] = True
                    result["estimated_fields"] = list(self.last_fx_estimated)
                want_curr = (updated.get("extra") or {}).get("curr")
                if want_curr:
                    result["curr"] = {k: (v if isinstance(v, str) else format(Decimal(str(v)), "f"))
                                      for k, v in want_curr.items()}
                if asset_rows is not None:
                    expectations = self._balance_expectations([
                        (old_asset, old_type, old_money, False, -1),
                        (new_asset, new_type, new_money, False, 1),
                    ])
                    # 资产不变且净影响为 0（如只改分类）时无需核验
                    expectations = {
                        k: v for k, v in expectations.items()
                        if v["reasons"] or v["delta"] is None or v["delta"] != 0}
                    checks = self._check_balances(
                        asset_rows, expectations, accepted_ids=[bill_id])
                    result["balance_checks"] = checks
                    result["balance_verified"] = all(c["verified"] for c in checks)
                return result
        raise QianjiError("WRITE_UNCONFIRMED", "上游接受了修改，但回拉未查到这笔账单，请核查")

    # ---------- 只读：资产与借贷 ----------
    def list_assets(self, include_hidden=False):
        """资产账户（/asset/list）：status 0 正常，2 隐藏。返回原始字段 + 分组名。"""
        memo_key = bool(include_hidden)
        if memo_key in self._asset_memo:
            return [dict(a) for a in self._asset_memo[memo_key]]
        statuses = ["0", "2"] if include_hidden else ["0"]
        groups, assets = {}, []
        for status in statuses:
            data = self.call("/asset/list", {"status": status})
            if not isinstance(data, dict):
                raise QianjiError("UPSTREAM_SHAPE", "/asset/list 的 data 不是对象")
            for g in require_list(data, "groups"):
                groups[str(g.get("groupid"))] = g.get("name", "")
            for a in require_list(data, "list"):
                row = dict(a)
                row["id"] = str(a.get("id"))
                row["groupname"] = groups.get(str(a.get("groupid")), "")
                assets.append(row)
        self._asset_memo[memo_key] = [dict(a) for a in assets]
        return assets

    def list_debts(self):
        """借入/借出记录（/asset/listloan）：t=51 借入、52 借出；status 0/1 都取并标注。"""
        rows = []
        for t, label in (("51", "借入"), ("52", "借出")):
            for status in ("0", "1"):
                data = self.call("/asset/listloan", {"t": t, "status": status})
                if not isinstance(data, dict):
                    raise QianjiError("UPSTREAM_SHAPE", "/asset/listloan 的 data 不是对象")
                for a in require_list(data, "list"):
                    row = dict(a)
                    row["id"] = str(a.get("id"))
                    row["direction"] = label
                    row["loan_status"] = status
                    rows.append(row)
        return rows

    # ---------- 写入：资产与分类（submit 通道） ----------
    @staticmethod
    def _asset_money(money, allow_negative=False):
        from decimal import Decimal, InvalidOperation

        try:
            amount = Decimal(str(money))
        except InvalidOperation:
            raise QianjiError("MONEY", "金额无效")
        low = Decimal("-999999999.99") if allow_negative else Decimal("0")
        if amount < low or amount > Decimal("999999999.99") or \
                amount != amount.quantize(Decimal("0.01")):
            if allow_negative:
                raise QianjiError(
                    "MONEY",
                    "金额必须在 -999999999.99 到 999999999.99 之间、最多两位小数",
                )
            raise QianjiError("MONEY", "金额必须不小于 0、最多两位小数")
        return amount

    @staticmethod
    def _num(amount):
        return int(amount) if amount == amount.to_integral_value() else float(amount)

    @staticmethod
    def _asset_value_equal(key, want, got):
        from decimal import Decimal, InvalidOperation

        if key == "credit" and isinstance(want, dict):
            if not isinstance(got, dict):
                return False
            for subkey, subwant in want.items():
                if subkey not in got or got.get(subkey) is None:
                    return False
                subgot = got.get(subkey)
                if subkey == "paydate" and isinstance(subwant, str) \
                        and str(subwant).endswith("d"):
                    if str(subgot) not in (str(subwant), str(subwant)[:-1]):
                        return False
                    continue
                if not QianjiClient._asset_value_equal(subkey, subwant, subgot):
                    return False
            return True
        if want is None or got is None:
            return want is got
        if isinstance(want, bool) or isinstance(got, bool):
            return want is got
        if isinstance(want, (int, float)) or key in ("money", "status", "incount",
                                                     "sort", "groupid", "type",
                                                     "stype"):
            try:
                return Decimal(str(want)) == Decimal(str(got))
            except (InvalidOperation, TypeError, ValueError):
                return False
        return str(want) == str(got)

    @staticmethod
    def _asset_submit_problems(submitted, fetched):
        problems = []
        for key, want in submitted.items():
            if key == "id":
                continue
            if key not in fetched:
                # 回拉行不提供的键不参与核验：/asset/list 行的字段集
                # 是服务端自己的表示，恒不含 remark/groupid 两键
                # （2026-12-06 实测行字段），此前把「行无此键」判为
                # 不一致，使任何新建资产都误报 WRITE_UNCONFIRMED
                # （资产其实已建成）。行里有的键仍逐项严格比对；
                # 信用卡 credit 另有 asset_info 专项核验兜底。
                continue
            if not QianjiClient._asset_value_equal(key, want, fetched.get(key)):
                problems.append(
                    f"{key} 回拉 {fetched.get(key)!r} ≠ 提交 {want!r}")
        return problems

    # 信用卡资产类型表自带图标/颜色（2026-12-03 第七轮类型表实测）
    _CREDIT_STYLE = {
        "icon": "http://res3.qianjiapp.com/assetv2/asset_icon_credit.png",
        "color": "56B5F0",
    }

    def submit_asset(self, name=None, money=None, asset_type=1, currency=None,
                     icon=None, color=None, remark=None, asset_id=None,
                     credit=None):
        """创建或编辑资产（/asset/submit，v = 资产 JSON）。

        实测口径（2026-12-03 测试账号）：icon/color 必填非空（缺失回字段级
        校验错误）；服务端分配短 ID、自动写 extra.initmoney=初始金额；带
        已有 id 再 submit 即编辑（name/money 可改，initmoney 不变）。
        成功标准：回拉 /asset/list 查到该资产且名称、金额一致。

        信用卡（asset_type=2，stype=21）：credit 信息的线上键名是 `credit`
        （第七轮实测确证），描述性键 {"statedate", "paydate", "statein",
        "limit"} 原样落库；混淆键 a–h 只过存在性校验、值全取默认，不可用。
        信用卡资产的 money 可为负（欠款，2026-12-04 测试账号实测：
        money=-123.45 原样落库、回拉一致）；普通资产 money 仍须 >= 0。
        """
        if asset_id is not None:
            current = None
            for a in self.list_assets(include_hidden=True):
                if a["id"] == str(asset_id):
                    current = a
                    break
            if current is None:
                raise QianjiError("ASSET_NOT_FOUND", "资产不存在")
            obj = {k: v for k, v in current.items()
                   if k not in ("groupname", "extra")}
            for key in ("type", "stype", "status", "incount", "sort",
                        "groupid", "createtime"):
                if key in obj:
                    try:
                        obj[key] = int(obj[key])
                    except (TypeError, ValueError):
                        pass
            obj["id"] = int(obj["id"])
            is_credit = int(current.get("type", 0)) == 2
            obj["money"] = self._num(
                self._asset_money(current["money"], allow_negative=is_credit))
            if name is not None:
                obj["name"] = name
            if money is not None:
                obj["money"] = self._num(
                    self._asset_money(money, allow_negative=is_credit))
            if currency is not None:
                obj["currency"] = currency
            if icon is not None:
                obj["icon"] = icon
            if color is not None:
                obj["color"] = color
            if remark is not None:
                obj["remark"] = remark
            if credit is not None:
                obj["credit"] = self._validate_credit(credit)
        else:
            if not name:
                raise QianjiError("PARAM", "新建资产需要名称")
            if money is None:
                raise QianjiError("PARAM", "新建资产需要金额（初始余额）")
            amount = self._asset_money(
                money, allow_negative=int(asset_type) == 2)
            is_credit = int(asset_type) == 2
            obj = {
                "name": name, "type": int(asset_type),
                "stype": 21 if is_credit else 0,
                "money": self._num(amount), "currency": currency or "CNY",
                "status": 0, "incount": 1,
                "icon": icon or (self._CREDIT_STYLE["icon"] if is_credit else "cash"),
                "color": color or (self._CREDIT_STYLE["color"] if is_credit else "#3B82F6"),
                "remark": remark or "",
                "sort": 0, "groupid": -1,
            }
            if is_credit:
                if credit is None:
                    raise QianjiError(
                        "PARAM",
                        "信用卡资产需要 credit 信息（账单日 statedate / 还款日 paydate / "
                        "出账日归属开关 statein / 额度 limit），请用 create_credit_asset",
                    )
                obj["credit"] = self._validate_credit(credit)
        try:
            data = self.call("/asset/submit", {"v": json.dumps(obj, ensure_ascii=False)})
        except QianjiError as e:
            if getattr(e, "code", "") == "QIANJI_9002":
                # 2026-12-04 实测观察：密集探针提交后的一段时间里，
                # /asset/submit（以及 /asset/list）间歇回 ec=9002「请求
                # 错误」，其间同一账号、同一资产数量下单次创建又曾成功，
                # 「资产数量上限」假设已被该次成功推翻；形态更像短时
                # 风控/频率限制，未坐实。提示用户停手等待、不要密集重试。
                raise QianjiError(
                    "QIANJI_9002",
                    "服务端暂时拒绝新建资产（ec=9002 请求错误）：疑似短时"
                    "风控/频率限制（2026-12-04 实测：密集请求后间歇出现、"
                    "同条件单次创建曾成功，未坐实）；请停止密集重试，"
                    "隔几分钟后再试",
                ) from e
            raise
        stored = data.get("asset") if isinstance(data, dict) else None
        if not isinstance(stored, dict) or stored.get("id") is None:
            raise QianjiError("WRITE_UNCONFIRMED", "上游未返回资产对象，写入未确认")
        sid = str(stored["id"])
        for a in self.list_assets(include_hidden=True):
            if a["id"] == sid:
                problems = self._asset_submit_problems(obj, a)
                if problems:
                    raise QianjiError(
                        "WRITE_UNCONFIRMED",
                        "回拉到的资产与提交不一致：" + "；".join(problems))
                row = dict(a)
                row["verified"] = True
                return row
        raise QianjiError("WRITE_UNCONFIRMED", "上游接受了提交，但回拉未查到该资产")

    @staticmethod
    def _validate_credit(credit):
        """校验信用卡信息描述性键（第七轮实测口径；statein 语义经
        2026-12-04 实际请求字段实证纠正）。

        四个键的真实语义（CreditInfo 字段 a/b/e/d）：
        - statedate：账单日（int，1-31）
        - paydate：还款日字符串——纯数字是当月该日（"5"=当月 5 号），
          带 "d" 后缀是次月该日（"5d"=次月 5 号，App 的
          buildPayDateValue/isLaterPayDate 口径）
        - statein：**出账日账单归属开关**（对应字段 e
          stateDateInLastCycle），只能是 0 或 1——0=出账日账单算当期
          （默认）、1=算上一期。它不是免息期天数：钱迹的免息期是 App
          按账单日/还款日现算的展示值，不落库，CreditInfo 里没有
          免息期字段。旧版工具曾把它误标为「免息期天数」，已纠正。
        - limit：额度（数字）
        """
        if not isinstance(credit, dict):
            raise QianjiError("PARAM", "credit 须为对象")
        if set(credit) - {"statedate", "paydate", "statein", "limit"}:
            raise QianjiError("PARAM", "credit 只支持 statedate/paydate/statein/limit")
        out = {}
        if "statedate" in credit:
            try:
                statedate = int(credit["statedate"])
            except (TypeError, ValueError):
                raise QianjiError("PARAM", "credit.statedate 须为整数")
            if not 1 <= statedate <= 31:
                raise QianjiError("PARAM", "credit.statedate 须为 1-31 的账单日")
            out["statedate"] = statedate
        if "statein" in credit:
            try:
                statein = int(credit["statein"])
            except (TypeError, ValueError):
                raise QianjiError("PARAM", "credit.statein 须为整数 0 或 1")
            if statein not in (0, 1):
                raise QianjiError(
                    "PARAM",
                    "credit.statein 只能是 0 或 1：它是「出账日账单归属」"
                    "开关（0=算当期、1=算上一期），不是免息期天数——"
                    "钱迹的免息期由 App 按账单日/还款日现算、不落库",
                )
            out["statein"] = statein
        if "paydate" in credit:
            paydate = credit["paydate"]
            if isinstance(paydate, int):
                paydate = str(paydate)
            if not isinstance(paydate, str) or \
                    not re.fullmatch(r"\d{1,2}d?", paydate) or \
                    not 1 <= int(paydate.rstrip("d")) <= 31:
                raise QianjiError(
                    "PARAM",
                    "credit.paydate 须为还款日字符串：纯数字是当月该日"
                    "（如 \"5\"=当月 5 号），带 d 后缀是次月该日"
                    "（如 \"5d\"=次月 5 号）",
                )
            out["paydate"] = paydate
        if "limit" in credit:
            try:
                out["limit"] = float(credit["limit"])
            except (TypeError, ValueError):
                raise QianjiError("PARAM", "credit.limit 须为数字")
        return out

    @staticmethod
    def _parse_credit(raw):
        """回拉的 credit 可能是对象或 JSON 字符串，统一解析为 dict。"""
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip().startswith("{"):
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}
        return {}

    def create_credit_asset(self, name, money, statedate, paydate, statein,
                            limit, currency="CNY"):
        """新建信用卡资产（type=2/stype=21；第七轮实测确证口径）。

        credit 描述性键原样落库：statedate 账单日（int）、paydate 还款日
        （字符串，纯数字=当月该日、带 d 后缀=次月该日，如 "5d"=次月 5 号）、
        statein 出账日账单归属开关（int，0=算当期、1=算上一期；不是免息期
        天数，语义经 2026-12-04 实际请求字段实证纠正）、limit 额度。
        成功标准：回拉资产的 credit 各键与提交一致。
        """
        credit = {
            "statedate": statedate, "paydate": paydate,
            "statein": statein, "limit": limit,
        }
        created = self.submit_asset(
            name=name, money=money, asset_type=2, currency=currency,
            credit=credit,
        )
        # /asset/info 回拉 credit 字段核验（list 行未必带 credit）
        info = self.asset_info(created["id"])
        got = self._parse_credit(info.get("credit") if isinstance(info, dict)
                                 else created.get("credit"))
        want = self._validate_credit(credit)
        from decimal import Decimal, InvalidOperation

        def _same(a, b):
            # 服务端会把 10000.0 回成 10000（或 "10000"）：数值字段按
            # Decimal 比，格式不同但数值相等不算不一致（v0.8.0 实测修复）。
            try:
                return Decimal(str(a)) == Decimal(str(b))
            except (InvalidOperation, ValueError, TypeError):
                return str(a) == str(b)

        for key, value in want.items():
            if key == "paydate":
                # 2026-12-04 实测：提交 "5d"（次月 5 号）后，服务端在提交
                # 回执与 /asset/info 里都只回 "5"（d 后缀不经 API 回显），
                # 但 App 端显示的还款日口径正确（App 当日亲验）。故 paydate
                # 核验按去掉 d 后缀的日号比对，不再把 "5d" vs "5" 误报为
                # 回拉不一致（此前真卡建成却报 WRITE_UNCONFIRMED）。
                same = str(got.get(key)).rstrip("d") == str(value).rstrip("d")
            else:
                same = _same(got.get(key), value)
            if not same:
                raise QianjiError(
                    "WRITE_UNCONFIRMED",
                    f"信用卡信息回拉不一致：{key} 提交 {value}、回拉 {got.get(key)}",
                )
        created["credit_parsed"] = got
        return created

    # 借贷类型表自带图标/颜色（资产类型表实测；缺失或自造会被
    # 服务端字段级拒绝，如 icon is required）
    _LOAN_STYLE = {
        "borrow": {"stype": 51, "sign": -1, "label": "借入",
                   "icon": "http://res.qianjiapp.com/assetv2/asset_icon_jieru.png",
                   "color": "36C37E"},
        "lend": {"stype": 52, "sign": 1, "label": "借出",
                 "icon": "http://res.qianjiapp.com/assetv2/asset_icon_jiechu.png",
                 "color": "ff524f"},
    }

    def create_loan(self, name, money, direction="borrow", start_date=None,
                    end_date=None, bookid="-1", counterparty_id=None,
                    remark=None):
        """新建借入/借出（/asset/submit 的借贷形态）。

        实测口径（2026-12-03 第五轮实际请求行为 + 测试账号双向实测）：
        type 恒为 5、stype 51 借入 / 52 借出（此前把 51/52 当 type 填是
        借贷建不进 listloan 的根因）；money 传正数、符号由方向决定（借入
        为负、借出为正）；loanInfo 用混淆键 {a: 对方账户 id（新建 0）,
        b: 起始日, c: 到期日（可选）, e: 总额（带符号）, f: 已还 0}，日期
        yyyy-MM-dd；对方账户 id 与备注走表单 extra（{bookid, accountId?,
        remark?}），由服务端落库；icon/color 必填且用类型表自带值。
        成功标准：回拉 /asset/listloan 查到该借贷且名称、金额一致。
        """
        from decimal import Decimal
        import datetime

        style = self._LOAN_STYLE.get(direction)
        if style is None:
            raise QianjiError("PARAM", "direction 须为 borrow（借入）或 lend（借出）")
        if not name:
            raise QianjiError("PARAM", "新建借贷需要名称")
        amount = self._validate_money(money)
        signed = amount * style["sign"]
        start = str(start_date) if start_date else datetime.date.today().isoformat()
        for label, d in (("起始日期", start), ("到期日期", end_date)):
            if d is not None:
                try:
                    datetime.date.fromisoformat(str(d))
                except ValueError:
                    raise QianjiError("PARAM", f"{label}须为 yyyy-MM-dd 格式")
        loan_info = {"a": 0, "b": start, "e": float(signed), "f": 0.0}
        if end_date:
            loan_info["c"] = str(end_date)
        obj = {
            "color": style["color"], "createtime": 0, "icon": style["icon"],
            "id": -1, "incount": 1, "lastPayTime": 0, "loanInfo": loan_info,
            "money": float(signed), "name": name, "sort": 0, "status": 0,
            "stype": style["stype"], "type": 5, "usecount": 0,
        }
        try:
            extra = {"bookid": int(bookid)}
        except (TypeError, ValueError):
            extra = {"bookid": bookid}
        if counterparty_id is not None:
            try:
                extra["accountId"] = int(counterparty_id)
            except (TypeError, ValueError):
                raise QianjiError("PARAM", "对方账户 id 须为数字")
        if remark:
            extra["remark"] = remark
        data = self.call("/asset/submit", {
            "v": json.dumps(obj, ensure_ascii=False),
            "extra": json.dumps(extra, ensure_ascii=False),
        })
        stored = data.get("asset") if isinstance(data, dict) else None
        sid = None
        if isinstance(stored, dict) and stored.get("id") is not None:
            sid = str(stored["id"])
        for row in self.list_debts():
            if sid is not None and row["id"] != sid:
                continue
            if sid is None and not (row.get("name") == name
                                    and row["direction"] == style["label"]):
                continue
            if row.get("name") != name or \
                    Decimal(str(row.get("money"))) != signed:
                raise QianjiError("WRITE_UNCONFIRMED", "回拉到的借贷与提交不一致")
            out = dict(row)
            out["verified"] = True
            return out
        raise QianjiError("WRITE_UNCONFIRMED", "上游接受了提交，但回拉借贷列表未查到该借贷")

    def finish_loan(self, loan_id):
        """借贷结清（/asset/finish {did}，2026-12-03 实测确证）。

        效果：借贷 status 0→1、extra 写入 ftime（结清时间戳）；已结清的
        借贷不再出现在普通资产列表，只能经 /asset/listloan（status 1）
        查到。成功标准：回拉 listloan 中该借贷 loan_status 变为 "1"。
        已结清时直接返回（幂等）。
        """
        loan_id = str(loan_id)
        current = None
        for row in self.list_debts():
            if row["id"] == loan_id:
                current = row
                break
        if current is None:
            raise QianjiError("LOAN_NOT_FOUND", "借贷记录不存在")
        if current["loan_status"] == "1":
            out = dict(current)
            out["finished"] = True
            out["verified"] = True
            return out
        self.call("/asset/finish", {"did": loan_id})
        for row in self.list_debts():
            if row["id"] == loan_id and row["loan_status"] == "1":
                out = dict(row)
                out["finished"] = True
                out["verified"] = True
                return out
        raise QianjiError("WRITE_UNCONFIRMED", "结清后回拉状态未变为已结清")

    def _all_categories(self):
        """全量分类目录（/category/listv2，含子分类展开）。"""
        data = self.call("/category/listv2", {})

        def walk(items):
            for item in items or []:
                yield item
                yield from walk(item.get("sublist"))

        return list(walk(require_list(data, "list")))

    def _find_category(self, category_id):
        for cat in self._all_categories():
            if str(cat.get("id")) == str(category_id):
                return cat
        return None

    def list_categories(self, bookid="-1"):
        """全量分类目录（公开）：/category/listv2 含子分类展开，按账本过滤。

        不能用 sync_pull_all 的 categories 代替：同步只带与账单相关/增量
        的分类子集（2026-12-03 测试账号实测：全量 39 个、sync 只回 5 个，
        刚建好还没记过账的子分类「早餐」不在 sync 里，列表命令因此漏显）。
        过滤口径与既有列表命令一致：保留 bookid 等于目标账本或 "-1"
        （全局）的分类；bookid=None 表示不过滤（全部账本）。
        返回顺序为目录树序：父分类后紧跟其子分类（listv2 的 walk 序）。
        """
        cats = []
        for raw in self._all_categories():
            cat = normalize_category(raw)
            cat.pop("sublist", None)
            cats.append(cat)
        if bookid is None:
            return cats
        want = str(bookid)
        return [c for c in cats if str(c.get("bookid")) in (want, "-1")]

    def _merged_categories(self, sync_categories):
        """sync 分类 ∪ 全量目录（同 (bookid,id) 以全量为准）。

        sync 只带子集，挂在新子分类下的账单在 sync 里查不到分类名；
        全量目录兜底，sync 里独有的（目录已删但旧账单仍引用）也保留。
        """
        merged = {}
        for c in sync_categories or []:
            key = (str(c.get("bookid", "-1")), str(c.get("id")))
            merged[key] = c
        for c in self.list_categories(bookid=None):
            key = (str(c.get("bookid", "-1")), str(c.get("id")))
            merged[key] = c
        return list(merged.values())

    def create_category(self, name, cate_type=0, bookid="-1", icon=None,
                        parent_id=None):
        """新建分类（/category/submitv2；2026-12-03 实际请求行为 +
        测试账号实测）：v = 名称字符串，t = 类型（0 支出 / 1 收入），
        parent_id 给出时建子分类，icon 可选。旧端点 /category/submit 不
        接受 parentid，已弃用。成功标准：回拉目录查到且字段一致。
        """
        if int(cate_type) not in (0, 1):
            raise QianjiError("TYPE", "分类类型只支持 0 支出 / 1 收入")
        body = {"v": name, "t": str(int(cate_type)), "bookid": str(bookid)}
        if parent_id is not None:
            parent = self._find_category(parent_id)
            if parent is None:
                raise QianjiError("CATEGORY", "父分类不存在")
            if str(parent.get("type")) != str(int(cate_type)):
                raise QianjiError("CATEGORY", "子分类类型必须与父分类一致")
            body["parentid"] = str(parent_id)
        if icon:
            body["icon"] = icon
        data = self.call("/category/submitv2", body)
        if not isinstance(data, dict) or data.get("id") is None:
            raise QianjiError("WRITE_UNCONFIRMED", "上游未返回分类对象，写入未确认")
        cid = str(data["id"])
        want_parent = str(parent_id) if parent_id is not None else "-1"
        cat = self._find_category(cid)
        if cat is None:
            # 2026-12-04 会员账号实测：账本专属分类（bookid 为某账本）
            # 落库成功，但 /category/listv2 恒只回全局（bookid=-1）分类，
            # 回拉查不到；此前一律报 WRITE_UNCONFIRMED 是误报。此时改
            # 以提交响应行本身核验（服务端回显的创建行）：字段一致即接受。
            resp = data
            if resp.get("name") != name or str(resp.get("type")) != str(int(cate_type)) \
                    or str(resp.get("bookid")) != str(bookid) \
                    or str(resp.get("parentid")) != want_parent:
                raise QianjiError("WRITE_UNCONFIRMED",
                                  "上游接受了提交，但回拉未查到该分类、且响应行与提交不一致")
            row = dict(resp)
            row["verified"] = True
            return row
        if cat.get("name") != name or str(cat.get("type")) != str(int(cate_type)) \
                or str(cat.get("bookid")) != str(bookid) \
                or str(cat.get("parentid")) != want_parent:
            raise QianjiError("WRITE_UNCONFIRMED", "回拉到的分类与提交不一致")
        row = dict(cat)
        row["verified"] = True
        return row

    def update_category(self, category_id, name=None, icon=None):
        """改分类名称/图标（submitv2 带 did；类型与父级保持不变）。"""
        current = self._find_category(category_id)
        if current is None:
            raise QianjiError("CATEGORY", "分类不存在")
        if name is None and icon is None:
            raise QianjiError("PARAM", "至少提供新名称或新图标")
        body = {
            "v": name if name is not None else current.get("name"),
            "t": str(current.get("type")),
            "bookid": str(current.get("bookid")),
            "did": str(category_id),
        }
        if str(current.get("parentid")) not in ("-1", "None", None):
            body["parentid"] = str(current.get("parentid"))
        if icon is not None:
            body["icon"] = icon
        elif current.get("icon"):
            body["icon"] = current["icon"]
        self.call("/category/submitv2", body)
        after = self._find_category(category_id)
        if after is None or after.get("name") != body["v"] or \
                (icon is not None and after.get("icon") != icon):
            raise QianjiError("WRITE_UNCONFIRMED", "分类修改后回拉不一致")
        row = dict(after)
        row["verified"] = True
        return row

    def delete_category(self, category_id):
        """删除分类（/category/deletev2，did 参数）。成功标准：回拉目录已无此分类。"""
        if self._find_category(category_id) is None:
            raise QianjiError("CATEGORY", "分类不存在")
        self.call("/category/deletev2", {"did": str(category_id)})
        if self._find_category(category_id) is not None:
            raise QianjiError("WRITE_UNCONFIRMED", "删除后回拉仍能查到该分类")
        return {"id": str(category_id), "deleted": True, "verified": True}

    # ---------- 本地功能：搜索 / CSV 导出 / 重复检测（不碰新端点） ----------
    def search_bills(self, keyword, bookid="-1", date_from=None, date_to=None,
                     limit=None, offset=0):
        """关键词搜索账单（纯本地：全量拉取后在本地匹配备注/描述/分类名）。"""
        from .stats import search_bills_local, validate_date_range

        try:
            date_from, date_to = validate_date_range(date_from, date_to)
        except ValueError as exc:
            raise QianjiError("PARAM", str(exc)) from exc
        pulled = self.sync_pull_all(str(bookid))
        filter_id = None if str(bookid) == "-1" else str(bookid)
        try:
            rows = search_bills_local(
                pulled["bills"], self._merged_categories(pulled["categories"]),
                keyword,
                bookid=filter_id, date_from=date_from, date_to=date_to)
        except ValueError as exc:
            raise QianjiError("PARAM", str(exc))
        total = len(rows)
        offset = _validate_result_window(offset, "offset")
        if limit is not None:
            limit = _validate_result_window(limit, "limit", minimum=1,
                                            maximum=SEARCH_MAX_LIMIT)
        shown = rows[offset:offset + limit] if limit is not None else rows[offset:]
        return {"keyword": keyword, "count": total, "total": total,
                "returned": len(shown), "offset": offset, "limit": limit,
                "truncated": len(shown) < total, "list": shown}

    def export_bills_csv(self, bookid="-1", date_from=None, date_to=None):
        """导出账单 CSV（纯本地生成文本，不调用任何写端点）。"""
        from .stats import bill_date, bills_to_csv, validate_date_range

        try:
            date_from, date_to = validate_date_range(date_from, date_to)
        except ValueError as exc:
            raise QianjiError("PARAM", str(exc)) from exc
        pulled = self.sync_pull_all(str(bookid))
        rows = []
        for b in pulled["bills"]:
            if str(bookid) != "-1" and str(b.get("bookid")) != str(bookid):
                continue
            d = bill_date(b["time"])
            if date_from and d < date_from:
                continue
            if date_to and d > date_to:
                continue
            rows.append(b)
        return {"csv": bills_to_csv(rows, self._merged_categories(pulled["categories"])),
                "count": len(rows)}

    def find_duplicate_bills(self, bookid="-1", limit=None, offset=0):
        """重复账单检测（纯本地）：同账本/同日/同类型/同金额/同分类/同备注。"""
        from .stats import find_duplicates_local

        pulled = self.sync_pull_all(str(bookid))
        filter_id = None if str(bookid) == "-1" else str(bookid)
        groups = find_duplicates_local(pulled["bills"], bookid=filter_id)
        total_groups = len(groups)
        offset = _validate_result_window(offset, "offset")
        if limit is not None:
            limit = _validate_result_window(limit, "limit", minimum=1,
                                            maximum=SEARCH_MAX_LIMIT)
        shown = groups[offset:offset + limit] if limit is not None else groups[offset:]
        return {"groups": shown, "group_count": total_groups,
                "bill_count": sum(g["count"] for g in groups),
                "returned_group_count": len(shown),
                "offset": offset, "limit": limit,
                "truncated": len(shown) < total_groups}

    # ---------- 分类进阶：批量创建 / 迁移 / 改层级 / 删除前检查 / 图标库 ----------
    def create_categories(self, names, cate_type=0, bookid="-1", parent_id=None):
        """批量新建分类（/category/submitmultiple；实际请求契约：
        bookid + v + t，parentid>0 时带）。v 的格式为 JSON **对象数组**
        [{"name": 名称}, ...]——2026-12-03 Phase 1 真实账号实测确证：
        早先按字符串数组提交会被服务端回 Transaction aborted；对象数组
        成功时返回 {"list": [{id, name, ...}, ...]}。成功标准：优先用返回
        list 里的 id 逐个回拉核验（名称/类型/父级/账本一致），返回缺失时
        回退逐名回拉核验。批量操作允许部分成功，返回
        ``created/missing/verified`` 结构；有任何一项未核验成功时
        ``verified=false``，绝不把部分结果报成全部成功。

        创建判定以提交前分类 ID 快照为边界：只有提交后新出现且唯一的
        ID 才算 created；提交前已存在的同名分类、重复回执 ID 或同名多
        候选一律不计为新建成功。
        """
        names = [str(n).strip() for n in names if str(n).strip()]
        if not names:
            raise QianjiError("PARAM", "至少提供一个分类名称")
        if len(set(names)) != len(names):
            raise QianjiError("PARAM", "批量创建分类不允许重复名称")
        if int(cate_type) not in (0, 1):
            raise QianjiError("TYPE", "分类类型只支持 0 支出 / 1 收入")
        before_categories = self._all_categories()
        before_ids = {str(c.get("id")) for c in before_categories
                      if c.get("id") is not None}
        body = {"bookid": str(bookid),
                "v": json.dumps([{"name": n} for n in names],
                                ensure_ascii=False),
                "t": str(int(cate_type))}
        if parent_id is not None:
            parent = self._find_category(parent_id)
            if parent is None:
                raise QianjiError("CATEGORY", "父分类不存在")
            if str(parent.get("type")) != str(int(cate_type)):
                raise QianjiError("CATEGORY", "子分类类型必须与父分类一致")
            body["parentid"] = str(parent_id)
        result = self.call("/category/submitmultiple", body)
        want_parent = str(parent_id) if parent_id is not None else "-1"

        def _matches(cat, name):
            return cat is not None and                 cat.get("name") == name and                 str(cat.get("type")) == str(int(cate_type)) and                 str(cat.get("bookid")) == str(bookid) and                 str(cat.get("parentid")) == want_parent

        returned = result.get("list") if isinstance(result, dict) else None
        returned_by_name = {}
        ambiguous_returned_names = set()
        returned_id_counts = {}
        if isinstance(returned, list):
            for row in returned:
                if not isinstance(row, dict) or row.get("name") is None:
                    continue
                name = str(row.get("name"))
                rid = row.get("id")
                if rid is not None:
                    sid = str(rid)
                    returned_id_counts[sid] = returned_id_counts.get(sid, 0) + 1
                if name in returned_by_name:
                    ambiguous_returned_names.add(name)
                else:
                    returned_by_name[name] = row

        all_after = None
        created = []
        missing = []
        for name in names:
            ret = None if name in ambiguous_returned_names                 else returned_by_name.get(name)
            candidates = []
            if ret is not None and ret.get("id") is not None:
                rid = str(ret.get("id"))
                if rid not in before_ids and returned_id_counts.get(rid) == 1                         and _matches(ret, name):
                    candidates.append(ret)
            if not candidates:
                if all_after is None:
                    all_after = self._all_categories()
                fresh = {
                    str(cat.get("id")): cat for cat in all_after
                    if cat.get("id") is not None
                    and str(cat.get("id")) not in before_ids
                    and _matches(cat, name)
                }
                candidates = list(fresh.values())
            if len(candidates) == 1:
                row = dict(candidates[0])
                row["verified"] = True
                created.append(row)
                continue
            if name in ambiguous_returned_names:
                reason = "响应含多个同名分类，无法确认唯一新建 ID"
            elif len(candidates) > 1:
                reason = "提交后出现多个字段一致的候选 ID，无法确认唯一新建项"
            else:
                reason = "提交前快照之外未找到唯一的新分类"
            missing.append({
                "name": name,
                "returned_id": (str(ret.get("id")) if isinstance(ret, dict)
                                and ret.get("id") is not None else None),
                "reason": reason,
            })
        return {
            "created": created,
            "missing": missing,
            "requested": len(names),
            "verified": not missing,
            "status": "batch_verified" if not missing else "batch_partial",
        }

    def move_subcategory(self, category_id, new_parent_id):
        """把子分类迁移到另一个父分类下（/category/movesubcate {did, parentid}）。"""
        current = self._find_category(category_id)
        if current is None:
            raise QianjiError("CATEGORY", "分类不存在")
        if str(current.get("parentid")) in ("-1", "None", None):
            raise QianjiError("CATEGORY", "只有子分类可以迁移父级；一级分类请用改层级")
        parent = self._find_category(new_parent_id)
        if parent is None:
            raise QianjiError("CATEGORY", "目标父分类不存在")
        if str(parent.get("parentid")) not in ("-1", "None", None):
            raise QianjiError("CATEGORY", "目标必须是父级（一级）分类")
        if str(parent.get("type")) != str(current.get("type")):
            raise QianjiError("CATEGORY", "目标父分类的收支类型必须与子分类一致")
        self.call("/category/movesubcate", {
            "did": str(category_id), "parentid": str(new_parent_id)})
        after = self._find_category(category_id)
        if after is None or str(after.get("parentid")) != str(new_parent_id):
            raise QianjiError("WRITE_UNCONFIRMED", "迁移后回拉到的父级不一致")
        row = dict(after)
        row["verified"] = True
        return row

    def change_category_level(self, category_id, parent_id=None):
        """改分类层级：给 parent_id 时把分类挂到该父分类下；不给时把
        子分类升为一级。

        端点按当前层级分流（2026-12-07 受控实测坐实，纠正此前
        基于 v100 M3 的误判）：/category/changelevel 的真实契约是
        「did 为一级分类时，带 parentid 即降级、不带即无操作；
        did 已是子分类时，该端点一律按升级处理、parentid 被
        忽略」。v100 M3 拿已是子分类的分类做降级，才得出「服务
        端忽略 parentid」的错误结论；本轮对一级分类实测降级一次
        成功。故：一级降级与子分类升级走 changelevel；子分类换父
        走 move_subcategory（movesubcate）；已挂在目标父级下时
        视为无操作直接返回。/category/submitv2 编辑同样忽略
        parentid（2026-12-07 复验轮坐实），不可用作降级路径。
        """
        current = self._find_category(category_id)
        if current is None:
            raise QianjiError("CATEGORY", "分类不存在")
        cur_parent = str(current.get("parentid"))
        is_top = cur_parent in ("-1", "None", None)
        if parent_id is not None:
            parent = self._find_category(parent_id)
            if parent is None:
                raise QianjiError("CATEGORY", "目标父分类不存在")
            if str(parent_id) == str(category_id):
                raise QianjiError("CATEGORY", "不能把分类设为自己的子分类")
            if str(parent.get("type")) != str(current.get("type")):
                raise QianjiError("CATEGORY", "目标父分类的收支类型必须一致")
            if cur_parent == str(parent_id):
                row = dict(current)
                row["verified"] = True
                return row
            if not is_top:
                # 子分类换父：changelevel 会误升一级，改走迁移端点
                return self.move_subcategory(category_id, parent_id)
            if str(parent.get("parentid")) not in ("-1", "None", None):
                raise QianjiError("CATEGORY", "目标父分类必须是一级分类")
            self.call("/category/changelevel", {
                "did": str(category_id), "parentid": str(parent_id)})
        else:
            if is_top:
                raise QianjiError("CATEGORY", "该分类已是一级分类，无需升级")
            self.call("/category/changelevel", {"did": str(category_id)})
        after = self._find_category(category_id)
        want = str(parent_id) if parent_id is not None else "-1"
        if after is None or str(after.get("parentid")) != want:
            raise QianjiError("WRITE_UNCONFIRMED", "改层级后回拉到的父级不一致")
        row = dict(after)
        row["verified"] = True
        return row

    def category_delete_check(self, category_id):
        """删除分类前检查（/category/deletecheckv2 {did}，只读）：
        返回上游给出的检查结果（如关联账单数），供删除前决策。"""
        if self._find_category(category_id) is None:
            raise QianjiError("CATEGORY", "分类不存在")
        return self.call("/category/deletecheckv2", {"did": str(category_id)})

    def category_icons(self):
        """分类图标库（/category/iconlist，只读）。"""
        return self.call("/category/iconlist", {})

    def reorder_categories(self, ordered_groups):
        """分类排序（/category/reorder3 {v}；2026-12-03 第七轮实际请求行为
        + 测试账号实测确证）。

        ordered_groups 为数字嵌套数组：[[顶层分类 id…], [父 1 的子分类 id…],
        …]，服务端按每组下标重写 sort。成功标准：回拉 listv2 后，每组内
        sort 沿给定顺序严格递增，且扁平展开顺序中该组相对顺序一致。
        """
        groups = []
        for g in ordered_groups or []:
            if not isinstance(g, (list, tuple)) or not g:
                raise QianjiError("PARAM", "每组排序至少需要一个分类 ID")
            groups.append([int(x) for x in g])
        if not groups or len(groups[0]) < 2:
            raise QianjiError("PARAM", "分类排序至少需要两个顶层分类")
        known = {c["id"] for c in self._all_categories()}
        missing = [str(i) for g in groups for i in g if str(i) not in known]
        if missing:
            raise QianjiError("CATEGORY", f"分类不存在：{missing}")
        self.call("/category/reorder3", {"v": json.dumps(groups)})
        data = self.call("/category/listv2", {})

        def walk(items):
            for item in items or []:
                yield item
                yield from walk(item.get("sublist"))

        rows = list(walk(require_list(data, "list")))
        by_id = {str(r.get("id")): r for r in rows}
        flat = [str(r.get("id")) for r in rows]
        for g in groups:
            ids = [str(i) for i in g]
            sorts = []
            for cid in ids:
                row = by_id.get(cid)
                if row is None:
                    raise QianjiError("WRITE_UNCONFIRMED", f"排序后回拉不到分类 {cid}")
                try:
                    sorts.append(float(row.get("sort")))
                except (TypeError, ValueError):
                    sorts.append(None)
            if any(s is None for s in sorts) or not all(
                    sorts[k] < sorts[k + 1] for k in range(len(sorts) - 1)):
                raise QianjiError("WRITE_UNCONFIRMED", "分类排序已提交，但回拉 sort 未按给定顺序重写")
            pos = [flat.index(cid) for cid in ids]
            if pos != sorted(pos):
                raise QianjiError("WRITE_UNCONFIRMED", "分类排序已提交，但回拉顺序未确认到位")
        return {"groups": groups, "verified": True}

    # ---------- 资产进阶：删除前检查 / 详情 / 排序 / 类型表 / 银行列表 ----------
    def asset_delete_check(self, asset_id):
        """删除资产前检查（/asset/deletecheck {did}，只读）。"""
        return self.call("/asset/deletecheck", {"did": str(asset_id)})

    def asset_info(self, asset_id):
        """资产详情（/asset/info {did}，只读）。"""
        return self.call("/asset/info", {"did": str(asset_id)})

    def reorder_assets(self, ordered_ids):
        """资产排序（/asset/reorder {v = JSON 列表}）：按给定顺序提交资产 ID
        列表；成功标准：回拉资产的 sort 沿给定顺序单调不减或返回顺序一致。"""
        ids = [str(x) for x in ordered_ids]
        if len(ids) < 2:
            raise QianjiError("PARAM", "排序至少需要两个资产")
        known = {a["id"] for a in self.list_assets(include_hidden=True)}
        missing = [i for i in ids if i not in known]
        if missing:
            raise QianjiError("ASSET_NOT_FOUND", f"资产不存在：{missing}")
        self.call("/asset/reorder", {"v": json.dumps([int(i) for i in ids])})
        after = self.list_assets(include_hidden=True)
        returned = [a["id"] for a in after if a["id"] in set(ids)]
        if returned == ids:
            return {"ids": ids, "verified": True}
        by_id = {a["id"]: a for a in after}
        try:
            sorts = [float(by_id[i].get("sort")) for i in ids]
        except (TypeError, ValueError, KeyError):
            sorts = []
        if sorts and all(sorts[k] <= sorts[k + 1] for k in range(len(sorts) - 1)) \
                and len(set(sorts)) > 1:
            return {"ids": ids, "verified": True}
        raise QianjiError("WRITE_UNCONFIRMED", "资产排序已提交，但回拉顺序未确认到位")

    def asset_types(self):
        """资产类型表（/asset/typelist，只读）。"""
        return self.call("/asset/typelist", {})

    def bank_list(self):
        """银行列表（/asset/banklist，只读）。"""
        return self.call("/asset/banklist", {})

    # ---------- 标签排序 ----------
    def reorder_tag_groups(self, ordered_ids):
        """标签组排序（/tag/reordergroup {v = JSON 列表}）；回拉顺序核验。

        服务端默认组排除口径（2026-12-04 全量实测 P5 确证）：/tag/list 含一
        个默认组（id=''、name=None、sort=1000），服务端将其固定置尾、不参
        与排序；把它纳入提交与核验会必然误报（提交顺序只要默认组不在末位
        就核验失败，而真实组的 sort 实际已被正确改写）。因此提交与核验
        只针对用户组，默认组 id 一律过滤掉。
        """
        ids = [str(x) for x in ordered_ids if str(x) != ""]
        if len(ids) < 2:
            raise QianjiError("PARAM", "排序至少需要两个标签组")
        self._ensure_tag_enabled()
        self.call("/tag/reordergroup", {"v": json.dumps(ids)})
        returned = [str(g.get("id")) for g in self.list_tags()
                    if str(g.get("id")) in set(ids)]
        if returned != ids:
            raise QianjiError("WRITE_UNCONFIRMED", "标签组排序已提交，但回拉顺序未确认到位")
        return {"ids": ids, "verified": True}

    def reorder_tags(self, ordered_ids):
        """标签排序（/tag/reordertag {v = JSON 列表}）；按组内回拉顺序核验。"""
        ids = [str(x) for x in ordered_ids]
        if len(ids) < 2:
            raise QianjiError("PARAM", "排序至少需要两个标签")
        self._ensure_tag_enabled()
        self.call("/tag/reordertag", {"v": json.dumps(ids)})
        found_order = []
        for group in self.list_tags():
            for tag in group.get("tags") or []:
                if str(tag.get("id")) in set(ids):
                    found_order.append(str(tag.get("id")))
        if found_order != ids:
            raise QianjiError("WRITE_UNCONFIRMED", "标签排序已提交，但回拉顺序未确认到位")
        return {"ids": ids, "verified": True}

    # ---------- 账本：隐藏/显示、排序、成员、邀请码 ----------
    def _book_hidden_map(self):
        visible = {str(b.get("bookid")) for b in self.book_list()}
        all_books = {str(b.get("bookid")): b
                     for b in self.book_list(include_hidden=True)}
        return all_books, visible

    def set_book_hidden(self, bookid, hidden):
        """隐藏/显示账本（/book/visible 是开关；先查状态、已是目标态不重复触发）。"""
        self._require_member("多账本")
        all_books, visible = self._book_hidden_map()
        if str(bookid) not in all_books:
            raise QianjiError("BOOK_NOT_FOUND", "账本不存在")
        is_hidden = str(bookid) not in visible
        if is_hidden == bool(hidden):
            return {"bookid": str(bookid), "hidden": is_hidden, "verified": True}
        self.call("/book/visible", {"bookid": str(bookid)})
        _all2, visible2 = self._book_hidden_map()
        now_hidden = str(bookid) not in visible2
        if now_hidden != bool(hidden):
            raise QianjiError("WRITE_UNCONFIRMED", "账本可见状态未切换到位")
        return {"bookid": str(bookid), "hidden": bool(hidden), "verified": True}

    def reorder_books(self, ordered_ids):
        """账本排序（/book/reorder {v = JSON 数组}）；回拉顺序核验。"""
        self._require_member("多账本")
        ids = [str(x) for x in ordered_ids]
        if len(ids) < 2:
            raise QianjiError("PARAM", "排序至少需要两个账本")
        self.call("/book/reorder", {"v": json.dumps([int(i) for i in ids])})
        returned = [str(b.get("bookid")) for b in self.book_list(include_hidden=True)
                    if str(b.get("bookid")) in set(ids)]
        if returned != ids:
            raise QianjiError("WRITE_UNCONFIRMED", "账本排序已提交，但回拉顺序未确认到位")
        return {"ids": ids, "verified": True}

    def book_members(self, bookid):
        """共享账本成员列表（/book/members {bookid}，只读）。

        共享账本是会员功能：普通用户口径下前端直接拦截、不发请求。
        """
        self._require_member("共享账本")
        data = self.call("/book/members", {"bookid": str(bookid)})
        if isinstance(data, dict):
            rows = data.get("list") or data.get("members") or []
            return rows if isinstance(rows, list) else data
        return data

    def book_invite_code(self, bookid):
        """生成/获取共享账本邀请码（/book/invitecode {bookid}）。

        共享账本是会员功能：普通用户口径下前端直接拦截、不发请求。
        """
        self._require_member("共享账本")
        return self.call("/book/invitecode", {"bookid": str(bookid)})

    def book_info_by_code(self, code):
        """按邀请码查看账本信息（/book/infobycode {v}，只读，不加入）。"""
        return self.call("/book/infobycode", {"v": str(code)})

    def book_types(self):
        """账本类型表（/book/typelist，只读）。"""
        return self.call("/book/typelist", {})

    # ---------- 存钱计划写操作（需 App 已建实例；端点契约来自实际请求行为） ----------
    @staticmethod
    def _saving_plan_id(plan):
        return str(plan.get("planid") or plan.get("id") or plan.get("planId"))

    def _find_saving_plan(self, plan_id):
        for p in self.list_saving_plans():
            if self._saving_plan_id(p) == str(plan_id):
                return p
        return None

    @staticmethod
    def _parse_saving_rule(raw):
        """存钱计划 rule 归一：服务端回存为 JSON 串（值字符串化），
        也可能是对象；解析失败返回 {}。"""
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except ValueError:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return {}

    @staticmethod
    def _saving_rule_value_equal(want, got):
        from decimal import Decimal, InvalidOperation

        if isinstance(want, bool) or isinstance(got, bool):
            return want is got
        if isinstance(want, (int, float)):
            try:
                return Decimal(str(got)) == Decimal(str(want))
            except (InvalidOperation, TypeError, ValueError):
                return False
        return str(want) == str(got)

    @staticmethod
    def _epoch_seconds(value, label):
        try:
            ts = int(str(value).strip())
        except (TypeError, ValueError):
            raise QianjiError("PARAM", f"{label} 须为 epoch 秒（整数）")
        if str(value).strip() != str(ts) or ts <= 0:
            raise QianjiError("PARAM", f"{label} 须为 epoch 秒（整数）")
        return ts

    # 存钱 rule 的 mode wire 串全集（DepositRule 枚举；服务端存储的
    # rule JSON 里 mode 即此串，「首负」计划原文实证）。
    _SAVING_MODES = ("fixedAmount", "fixedAmount12", "fixedAmount36",
                     "daily365", "weekly52", "reverseWeekly52", "random",
                     "custom")
    _SAVING_FREQUENCIES = ("day", "week", "month", "quarter", "year")

    def _build_saving_rule(self, mode, total, amount, frequency, period,
                           start, end):
        """按 mode 组装 rule（@SerializedName 方言）。

        只开放字段集已逐项实测的 custom 与 fixedAmount：custom =
        {mode, total, start[, end]}（CustomDepositRule），fixedAmount =
        {mode, amount, frequency, period, start}（FixedAmountDepositRule，
        startInSec 的注解键是 start——旧载荷写 startInSec 且缺 mode，
        被服务端前置校验以 9002 拒，即当年「整族拦截」的真相）。
        其余 mode（fixedAmount12/36、daily365、weekly52、
        reverseWeekly52、random）的 rule 字段集未逐项实测，不臆造；
        Increasing 家族（initialAmount/increment/start/period）虽有
        注解表，仍待实测后再按本方法加分支开放，调用方也可经
        create_saving_plan 的 rule 参数按已确证规格自备整表。
        """
        def _amount(value, label):
            try:
                return self._validate_money(value)
            except QianjiError:
                raise QianjiError("PARAM", f"{label} 无效：须大于 0、最多两位小数")

        start_ts = (self._epoch_seconds(start, "start")
                    if start is not None else int(time.time()))
        if mode == "custom":
            if total is None:
                raise QianjiError("PARAM", "custom 模式需要 total（目标总金额）")
            rule = {"mode": "custom",
                    "total": float(_amount(total, "total")),
                    "start": start_ts}
            if end is not None:
                rule["end"] = self._epoch_seconds(end, "end")
            return rule
        if mode == "fixedAmount":
            if amount is None:
                raise QianjiError("PARAM", "fixedAmount 模式需要 amount（每期金额）")
            if frequency not in self._SAVING_FREQUENCIES:
                raise QianjiError(
                    "PARAM", "frequency 须为 day/week/month/quarter/year 之一")
            try:
                period_n = int(str(period).strip())
            except (TypeError, ValueError):
                raise QianjiError("PARAM", "period 须为正整数（期数）")
            if period is None or str(period).strip() != str(period_n) \
                    or period_n <= 0:
                raise QianjiError("PARAM", "period 须为正整数（期数）")
            return {"mode": "fixedAmount",
                    "amount": float(_amount(amount, "amount")),
                    "frequency": str(frequency), "period": period_n,
                    "start": start_ts}
        raise QianjiError(
            "PARAM",
            f"mode {mode} 的 rule 字段集尚未逐项实测、本版未开放"
            "（可经 rule 参数按已确证规格自备整表 rule）")

    def create_saving_plan(self, name, mode="custom", total=None, amount=None,
                           frequency=None, period=None, start=None, end=None,
                           currency=None, remark=None, icon=None, color=None,
                           rule=None):
        """新建存钱计划（/saving/submit；新建不带 did）。

        载荷口径（2026-12-04 实际请求字段行为
        + 会员真实账号实测全链路打通）：表单参数 {mode, name,
        rule(JSON 串), currency?, remark?, icon?, color?}；rule 内
        mode 用 wire 串、FixedAmount 的开始时间键是 start（不是
        startInSec）。旧载荷缺 mode 且错键，残缺 rule 被服务端前置
        校验回 9002——那不是会员门槛也不是整族拦截（已结案）。
        参数面：mode 只开放 custom（目标金额型）与 fixedAmount
        （定额周期型）；其余 mode 可经 rule 参数自备整表（须为 dict
        且 rule["mode"] 与 mode 一致）。start/end 为 epoch 秒，
        start 缺省取当前时间。
        成功标准：提交后回拉计划列表定位到新计划（优先用提交响应
        的 planid、其次提交前快照差集），且 name 与 rule 的 mode /
        关键金额字段逐项一致。
        """
        if not isinstance(name, str) or not name.strip():
            raise QianjiError("PARAM", "存钱计划需要 name（计划名称）")
        if mode not in self._SAVING_MODES:
            raise QianjiError(
                "PARAM", "mode 须为 " + "/".join(self._SAVING_MODES) + " 之一")
        if rule is not None:
            if not isinstance(rule, dict) or rule.get("mode") != mode:
                raise QianjiError(
                    "PARAM", "rule 须为 dict 且 rule['mode'] 与 mode 一致")
            rule_obj = dict(rule)
        else:
            rule_obj = self._build_saving_rule(
                mode, total, amount, frequency, period, start, end)
        required_rule_fields = {
            "custom": ("mode", "total", "start"),
            "fixedAmount": ("mode", "amount", "frequency", "period", "start"),
            "fixedAmount12": ("mode", "amount", "start"),
            "fixedAmount36": ("mode", "amount", "start"),
            "weekly52": ("mode", "amount", "start"),
            "reverseWeekly52": ("mode", "amount", "start"),
            "daily365": ("mode", "initialAmount", "increment", "start", "period"),
        }.get(mode, ("mode", "start"))
        missing_rule = [key for key in required_rule_fields
                        if key not in rule_obj or rule_obj.get(key) is None]
        if missing_rule:
            raise QianjiError(
                "PARAM",
                f"mode {mode} 的 rule 缺少关键字段：{','.join(missing_rule)}")
        body = {"mode": str(mode), "name": name,
                "rule": json.dumps(rule_obj, ensure_ascii=False)}
        for key, value in (("currency", currency), ("remark", remark),
                           ("icon", icon), ("color", color)):
            if value is not None:
                body[key] = str(value)
        before_ids = {self._saving_plan_id(p)
                      for p in self.list_saving_plans()}
        data = self.call("/saving/submit", body)
        resp_id = None
        if isinstance(data, dict):
            resp_id = data.get("planid") or data.get("id")
        rows = self.list_saving_plans()
        new_plan = None
        if resp_id is not None:
            new_plan = next(
                (p for p in rows
                 if self._saving_plan_id(p) == str(resp_id)), None)
        if new_plan is None:
            fresh = [p for p in rows
                     if self._saving_plan_id(p) not in before_ids]
            if len(fresh) == 1:
                new_plan = fresh[0]
            elif len(fresh) > 1:
                named = [p for p in fresh if p.get("name") == name]
                if len(named) == 1:
                    new_plan = named[0]
        if new_plan is None:
            raise QianjiError(
                "WRITE_UNCONFIRMED", "提交后回拉未能定位到新建的存钱计划")
        problems = []
        if new_plan.get("name") != name:
            problems.append(
                f"name 回拉 {new_plan.get('name')} ≠ 提交 {name}")
        got_rule = self._parse_saving_rule(new_plan.get("rule"))
        for key, want in rule_obj.items():
            if key not in got_rule or got_rule.get(key) is None:
                problems.append(f"rule.{key} 回拉缺失（提交 {want}）")
            elif not self._saving_rule_value_equal(want, got_rule.get(key)):
                problems.append(
                    f"rule.{key} 回拉 {got_rule.get(key)} ≠ 提交 {want}")
        if problems:
            raise QianjiError(
                "WRITE_UNCONFIRMED", "新计划回拉字段不一致：" + "；".join(problems))
        out = dict(new_plan)
        out["id"] = self._saving_plan_id(new_plan)
        out["planid"] = out["id"]
        out["verified"] = True
        return out

    def saving_deposit(self, plan_id, amount, remark="", when=None):
        """向存钱计划存入一笔（/saving/deposit {did, amount, remark, time}）。

        存入不生成账本账单（2026-12-04 会员账号实测：transaction 的
        billid=null）。成功标准：提交后回拉计划，transactions 出现
        一笔金额一致的新记录。若回拉缺少 transactions、无法唯一定位新
        记录或时间/备注不一致，则返回 ``verified=false``，不把已提交但
        未核验的存入报成成功。
        """
        from decimal import Decimal

        amount = self._validate_money(amount)
        before = self._find_saving_plan(plan_id)
        if before is None:
            raise QianjiError("SAVING_NOT_FOUND", "存钱计划不存在")
        before_trans = {str(t.get("transid") or t.get("id"))
                        for t in before.get("transactions") or []
                        if isinstance(t, dict)}
        ts = int(when) if when is not None else int(time.time())
        data = self.call("/saving/deposit", {
            "did": str(plan_id), "amount": format(amount, "f"),
            "remark": remark or "", "time": str(ts)})
        after = self._find_saving_plan(plan_id)
        if after is None:
            raise QianjiError("WRITE_UNCONFIRMED", "存入已提交，但回拉不到该存钱计划")
        response_id = (data.get("id") or data.get("transid")
                       if isinstance(data, dict) else None)
        out = {"plan_id": str(plan_id), "amount": format(amount, "f"),
               "result": data, "confirmed": True, "verified": False}
        trans = after.get("transactions")
        if not isinstance(trans, list):
            out.update({
                "error_code": "WRITE_UNCONFIRMED",
                "error": "存入已提交，但回拉计划缺少 transactions 数组，无法核验",
            })
            return out

        def _trans_id(t):
            return str(t.get("transid") or t.get("id") or "")

        def _amount_eq(t):
            try:
                return Decimal(str(t.get("amount"))) == amount
            except Exception:
                return False

        if response_id is not None and str(response_id) not in before_trans:
            matched = [t for t in trans if isinstance(t, dict)
                       and _trans_id(t) == str(response_id)]
        else:
            matched = [t for t in trans if isinstance(t, dict)
                       and _trans_id(t) not in before_trans and _amount_eq(t)]
        if len(matched) != 1:
            out.update({
                "error_code": "WRITE_UNCONFIRMED",
                "error": ("存入已提交，但回拉 transactions 无法唯一定位新记录"
                          f"（命中 {len(matched)} 条）"),
            })
            return out
        record = matched[0]
        if not _amount_eq(record):
            out.update({
                "error_code": "WRITE_UNCONFIRMED",
                "error": "存入已提交，但新 transaction 金额不一致",
            })
            return out
        if record.get("time") is not None and str(record.get("time")) != str(ts):
            out.update({
                "error_code": "WRITE_UNCONFIRMED",
                "error": "存入已提交，但新 transaction 时间不一致",
            })
            return out
        if record.get("remark") is not None \
                and str(record.get("remark")) != str(remark or ""):
            out.update({
                "error_code": "WRITE_UNCONFIRMED",
                "error": "存入已提交，但新 transaction 备注不一致",
            })
            return out
        out.update({"trans_id": _trans_id(record), "verified": True,
                    "status": "write_verified"})
        return out

    def saving_cancel_deposit(self, deposit_id):
        """取消一笔存入（/saving/canceldeposit {did = 存入记录 ID}）。

        取消后必须回拉计划列表，确认该 transid 已从 transactions 消失；
        计划行缺少 transactions 或记录仍存在时返回 verified=false。
        """
        before = self.list_saving_plans()
        found = False
        saw_transactions = False
        target_plan_id = None
        for plan in before:
            trans = plan.get("transactions")
            if not isinstance(trans, list):
                continue
            saw_transactions = True
            if any(isinstance(t, dict)
                   and str(t.get("transid") or t.get("id")) == str(deposit_id)
                   for t in trans):
                found = True
                target_plan_id = self._saving_plan_id(plan)
                break
        if not saw_transactions:
            raise QianjiError(
                "SAVING_DEPOSIT_UNCONFIRMED",
                "存钱计划列表缺少 transactions，取消前无法定位存入记录")
        if not found:
            raise QianjiError("SAVING_DEPOSIT_NOT_FOUND", "存入记录不存在")
        data = self.call("/saving/canceldeposit", {"did": str(deposit_id)})
        after = self.list_saving_plans()
        target_after = next(
            (plan for plan in after
             if self._saving_plan_id(plan) == str(target_plan_id)), None)
        if target_after is None:
            return {"deposit_id": str(deposit_id), "result": data,
                    "verified": False, "confirmed": True,
                    "error_code": "WRITE_UNCONFIRMED",
                    "error": "取消已提交，但回拉找不到原目标计划，无法核验"}
        trans = target_after.get("transactions")
        if not isinstance(trans, list):
            return {"deposit_id": str(deposit_id), "result": data,
                    "verified": False, "confirmed": True,
                    "error_code": "WRITE_UNCONFIRMED",
                    "error": "取消已提交，但原目标计划缺少 transactions，无法核验"}
        if any(isinstance(t, dict)
               and str(t.get("transid") or t.get("id")) == str(deposit_id)
               for t in trans):
            return {"deposit_id": str(deposit_id), "result": data,
                    "verified": False, "confirmed": True,
                    "error_code": "WRITE_UNCONFIRMED",
                    "error": "取消已提交，但原目标计划 transactions 仍存在该记录"}
        return {"deposit_id": str(deposit_id), "result": data,
                "verified": True, "status": "write_verified"}

    def delete_saving_plan(self, plan_id, delete_bills=False):
        """删除存钱计划（/saving/delete {did, deleteBills}）。回拉确认消失。

        返回带上游 result（2026-12-04 会员账号实测形如
        {"trans": "1", "bills": "0"}：本次删除的存入记录数与关联
        账单数），供调用方核对删除范围。
        """
        plan = self._find_saving_plan(plan_id)
        if plan is None:
            raise QianjiError("SAVING_NOT_FOUND", "存钱计划不存在")
        target_bill_ids = set()
        for trans in plan.get("transactions") or []:
            if not isinstance(trans, dict):
                continue
            for key in ("billid", "billId", "bill_id"):
                if trans.get(key) not in (None, "", "-1"):
                    target_bill_ids.add(str(trans[key]))
                    break
        before_bill_ids = None
        if delete_bills:
            before_bill_ids = {
                str(b.get("id")) for b in self.sync_pull_all("-1")["bills"]
                if b.get("id") is not None}
        data = self.call("/saving/delete", {
            "did": str(plan_id), "deleteBills": "1" if delete_bills else "0"})
        if self._find_saving_plan(plan_id) is not None:
            raise QianjiError("WRITE_UNCONFIRMED", "删除后回拉仍能查到该存钱计划")
        if not delete_bills:
            return {"plan_id": str(plan_id), "deleted": True, "verified": True,
                    "result": data}
        if not target_bill_ids:
            return {
                "plan_id": str(plan_id), "deleted": True, "verified": False,
                "status": "delete_accepted_unverified",
                "error_code": "WRITE_UNCONFIRMED",
                "error": "计划已删除，但无法从计划记录中确定关联账单 ID，"
                         "无法核验 deleteBills 的删除范围",
                "result": data,
            }
        try:
            after = self.sync_pull_all("-1")
        except QianjiError as exc:
            return {
                "plan_id": str(plan_id), "deleted": True, "verified": False,
                "status": "delete_accepted_unverified",
                "error_code": "WRITE_UNCONFIRMED",
                "error": "计划已删除，但后置账单回拉失败，无法核验删除范围："
                         f"{exc.code}: {exc.message}",
                "result": data,
            }
        after_bill_ids = {
            str(b.get("id")) for b in after["bills"]
            if b.get("id") is not None}
        remaining = sorted(target_bill_ids & after_bill_ids)
        unexpected = sorted(
            (before_bill_ids or set()) - target_bill_ids - after_bill_ids)
        if remaining or unexpected:
            return {
                "plan_id": str(plan_id), "deleted": True, "verified": False,
                "status": "delete_accepted_unverified",
                "error_code": "WRITE_UNCONFIRMED",
                "error": "计划已删除，但账单删除范围核验失败"
                         + (f"；目标账单仍存在：{','.join(remaining)}"
                            if remaining else "")
                         + (f"；无关账单意外消失：{','.join(unexpected)}"
                            if unexpected else ""),
                "remaining_bill_ids": remaining,
                "unexpected_missing_bill_ids": unexpected,
                "result": data,
            }
        return {"plan_id": str(plan_id), "deleted": True, "verified": True,
                "deleted_bill_ids": sorted(target_bill_ids), "result": data}

    # ---------- 周期记账写操作 ----------
    # 周期类型（RepeatConfig.type，实际请求字段确证）
    _REPEAT_TYPES = ("day", "week", "month", "year", "workday", "bystep")

    @staticmethod
    def _category_dialect(raw):
        """listv2 原始分类行 → repeat_task 提交载荷内嵌的 Category 对象。

        键名以实体 @SerializedName 方言为准（bookid/parentid/sublist/
        userid 等与 listv2 原始键同名）；id/bookid/parentid/level/type/
        sort 按实体类型数值化，None 值按 Gson 缺省口径省略不带。
        """
        def num(v):
            try:
                return int(str(v))
            except (TypeError, ValueError):
                return v

        out = {}
        for key in ("bookid", "editable", "icon", "id", "level", "name",
                    "parentid", "sort", "type", "userid"):
            if raw.get(key) is not None:
                out[key] = (num(raw[key]) if key in
                            ("bookid", "id", "level", "parentid", "sort",
                             "type") else raw[key])
        subs = raw.get("sublist")
        out["sublist"] = [QianjiClient._category_dialect(s)
                          for s in subs] if subs else []
        return out

    def create_repeat_task(self, bookid, cateid, money, repeat_type,
                           repeat_values, start_date, bill_type=0,
                           remark=None, from_asset_id=None,
                           target_asset_id=None, fee=0, end_date=None,
                           end_count=None, time=None, tag_ids=None):
        """新建周期记账任务（/repeat_task/submit，会员功能）。

        载荷口径（2026-12-04 实际请求字段行为
        + 会员真实账号实测打通）：v = RepeatTask 实体的注解方言
        JSON——键名不是 Java 字段名：任务层为 createtime/updatetime/
        packid（回拉行 id 键为 id）；data 层日期是 start（String
        yyyy-MM-dd，不是 startDate）、资产是 fromid/targetid（不是
        fromAssetId/targetAssetId）、标签是 tags；repeat 的取值数组键
        是 value（单数，不是 values）。此前按裸字段名或全小写猜测键
        提交均被服务端 8888 拒绝（「请选择账本」「请设置开始执行
        日期」等误导文案），方言键带齐后一次通过、回拉一致。
        category 对象按 Category 方言全字段内嵌（由 listv2 原始行
        转换）；账本专属分类在 listv2 不可见、取不到原始行时直接
        报错，不降级提交。
        成功标准：提交后回拉任务列表，按提交前快照的差集定位新任务，
        且 bookid/cateid/money/start/repeat/remark/type 逐项一致。
        bill_type 只开放 0 支出 / 1 收入：转账类任务的 type 编码未
        实测、不臆造；from/target 资产参数对支出/收入任务即付款/
        收款账户（缺省 -1 不指定）。
        """
        import datetime
        from decimal import Decimal, InvalidOperation

        self._require_member("周期记账")
        if str(repeat_type) not in self._REPEAT_TYPES:
            raise QianjiError(
                "PARAM", "repeat_type 须为 day/week/month/year/workday/bystep 之一")
        amount = self._validate_money(money)
        try:
            start = datetime.datetime.strptime(str(start_date), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            raise QianjiError("PARAM", "start_date 须为 yyyy-MM-dd 格式")
        if start.isoformat() != str(start_date):
            raise QianjiError("PARAM", "start_date 须为 yyyy-MM-dd 格式")
        if bill_type not in (0, 1):
            raise QianjiError(
                "PARAM", "bill_type 只支持 0 支出 / 1 收入（转账类任务的 type 编码未实测）")
        if not isinstance(repeat_values, (list, tuple)) or not repeat_values:
            raise QianjiError(
                "PARAM", "repeat_values 须为非空整数列表（如每月 1 号为 [1]）")
        values = []
        for v in repeat_values:
            if isinstance(v, bool) or (isinstance(v, float)
                                       and not float(v).is_integer()):
                raise QianjiError("PARAM", "repeat_values 须为整数列表")
            try:
                values.append(int(v))
            except (TypeError, ValueError):
                raise QianjiError("PARAM", "repeat_values 须为整数列表")
        try:
            fee_amount = Decimal(str(fee))
        except InvalidOperation:
            raise QianjiError("PARAM", "fee 须为金额")
        if fee_amount < 0 or fee_amount != fee_amount.quantize(Decimal("0.01")):
            raise QianjiError("PARAM", "fee 须为不小于 0、最多两位小数的金额")
        end = None
        if end_date is not None or end_count is not None:
            end = {}
            if end_date is not None:
                try:
                    end_day = datetime.datetime.strptime(
                        str(end_date), "%Y-%m-%d").date()
                except (TypeError, ValueError):
                    raise QianjiError("PARAM", "end_date 须为 yyyy-MM-dd 格式")
                if end_day.isoformat() != str(end_date):
                    raise QianjiError("PARAM", "end_date 须为 yyyy-MM-dd 格式")
                end["date"] = end_day.isoformat()
            if end_count is not None:
                try:
                    count = int(end_count)
                except (TypeError, ValueError):
                    raise QianjiError("PARAM", "end_count 须为正整数")
                if count <= 0 or str(end_count).strip() != str(count):
                    raise QianjiError("PARAM", "end_count 须为正整数")
                end["count"] = count
            else:
                end["count"] = -1
        if time is not None and not re.match(r"^\d{1,2}:\d{2}$", str(time)):
            raise QianjiError("PARAM", "time 须为 HH:mm 格式")
        raw_cat = self._find_category(cateid)
        if raw_cat is None:
            raise QianjiError(
                "CATEGORY",
                f"分类不存在或在全量目录中不可见：{cateid}（账本专属分类在 "
                "/category/listv2 不可见、无法内嵌 category 对象，请改用全局分类）")
        data = {
            "billflag": 0,
            "bookid": int(str(bookid)),
            "cateid": int(str(cateid)),
            "category": self._category_dialect(raw_cat),
            "fee": float(fee_amount),
            "fromid": int(str(from_asset_id)) if from_asset_id is not None else -1,
            "images": [],
            "money": float(amount),
            "repeat": {"type": str(repeat_type), "value": values},
            "start": start.isoformat(),
            "targetid": int(str(target_asset_id)) if target_asset_id is not None else -1,
        }
        if remark is not None:
            data["remark"] = str(remark)
        if end is not None:
            data["end"] = end
        if time is not None:
            data["time"] = str(time)
        if tag_ids is not None:
            data["tags"] = [str(t) for t in tag_ids]
        task = {"count": 0, "createtime": 0, "data": data, "packid": 0,
                "status": 0, "type": int(bill_type), "updatetime": 0}
        before_ids = {str(t.get("id")) for t in self.list_repeat_tasks()}
        self.call("/repeat_task/submit", {"v": json.dumps(task, ensure_ascii=False)})
        new_rows = [t for t in self.list_repeat_tasks()
                    if str(t.get("id")) not in before_ids]
        if len(new_rows) != 1:
            raise QianjiError(
                "WRITE_UNCONFIRMED",
                f"提交后回拉未能唯一定位新任务（新增 {len(new_rows)} 条）")
        row = new_rows[0]
        got = row.get("data") or {}
        rep = got.get("repeat") or {}
        problems = []
        if str(got.get("bookid")) != str(bookid):
            problems.append(f"bookid 回拉 {got.get('bookid')} ≠ 提交 {bookid}")
        if str(got.get("cateid")) != str(cateid):
            problems.append(f"cateid 回拉 {got.get('cateid')} ≠ 提交 {cateid}")
        try:
            if Decimal(str(got.get("money"))) != amount:
                problems.append(f"money 回拉 {got.get('money')} ≠ 提交 {amount}")
        except InvalidOperation:
            problems.append(f"money 回拉值无效：{got.get('money')}")
        if got.get("start") != start.isoformat():
            problems.append(f"start 回拉 {got.get('start')} ≠ 提交 {start.isoformat()}")
        if str(rep.get("type")) != str(repeat_type):
            problems.append(f"repeat.type 回拉 {rep.get('type')} ≠ 提交 {repeat_type}")
        try:
            got_values = [int(v) for v in rep.get("value") or []]
        except (TypeError, ValueError):
            got_values = None
        if got_values != values:
            problems.append(f"repeat.value 回拉 {rep.get('value')} ≠ 提交 {values}")
        if str(row.get("type")) != str(bill_type):
            problems.append(f"type 回拉 {row.get('type')} ≠ 提交 {bill_type}")
        if (got.get("remark") or "") != (remark or ""):
            problems.append(f"remark 回拉 {got.get('remark')} ≠ 提交 {remark}")
        expected_from = str(from_asset_id) if from_asset_id is not None else "-1"
        expected_target = (str(target_asset_id)
                           if target_asset_id is not None else "-1")
        # 服务端对取缺省值的 fromid/targetid/fee 不回字段（回拉为
        # None，2026-12-06 实测）：缺省期望下 None 与 -1/0 等价；
        # 显式提交了非缺省值却回 None 仍判不一致。
        got_from = got.get("fromid")
        if not (got_from is None and expected_from == "-1") \
                and str(got_from) != expected_from:
            problems.append(
                f"fromid 回拉 {got.get('fromid')} ≠ 提交 {expected_from}")
        got_target = got.get("targetid")
        if not (got_target is None and expected_target == "-1") \
                and str(got_target) != expected_target:
            problems.append(
                f"targetid 回拉 {got.get('targetid')} ≠ 提交 {expected_target}")
        got_fee = got.get("fee")
        if got_fee is None:
            if fee_amount != 0:
                problems.append(f"fee 回拉 None ≠ 提交 {fee_amount}")
        else:
            try:
                if Decimal(str(got_fee)) != fee_amount:
                    problems.append(
                        f"fee 回拉 {got.get('fee')} ≠ 提交 {fee_amount}")
            except (InvalidOperation, TypeError, ValueError):
                problems.append(f"fee 回拉值无效：{got.get('fee')}")
        if end is not None:
            def _normalize_end(value):
                if not isinstance(value, dict):
                    return value
                normalized = {}
                if value.get("date") is not None:
                    normalized["date"] = str(value["date"])
                if value.get("count") is not None:
                    try:
                        normalized["count"] = int(value["count"])
                    except (TypeError, ValueError):
                        normalized["count"] = value["count"]
                return normalized

            if _normalize_end(got.get("end")) != _normalize_end(end):
                problems.append(
                    f"end 回拉 {got.get('end')} ≠ 提交 {end}")
        if time is not None and str(got.get("time")) != str(time):
            problems.append(
                f"time 回拉 {got.get('time')} ≠ 提交 {time}")
        if tag_ids is not None:
            got_tags = [str(t) for t in (got.get("tags") or [])]
            expected_tags = [str(t) for t in tag_ids]
            if got_tags != expected_tags:
                problems.append(
                    f"tags 回拉 {got_tags} ≠ 提交 {expected_tags}")
        if problems:
            raise QianjiError(
                "WRITE_UNCONFIRMED", "新任务回拉字段不一致：" + "；".join(problems))
        out = dict(row)
        out["verified"] = True
        return out

    def _find_repeat_task(self, task_id):
        for t in self.list_repeat_tasks():
            if str(t.get("id")) == str(task_id):
                return t
        return None

    def toggle_repeat_task(self, task_id):
        """开关周期记账任务（/repeat_task/toggle {did}，开关型端点）。"""
        self._require_member("周期记账")
        before = self._find_repeat_task(task_id)
        if before is None:
            raise QianjiError(
                "REPEAT_NOT_FOUND",
                "周期任务不存在；可先用 repeat-create 创建，也可在 App 中创建")
        self.call("/repeat_task/toggle", {"did": str(task_id)})
        after = self._find_repeat_task(task_id)
        if after is None:
            raise QianjiError("WRITE_UNCONFIRMED", "开关已提交，但回拉不到该周期任务")
        before_status = before.get("status")
        after_status = after.get("status")
        if before_status is None or after_status is None \
                or str(before_status) == str(after_status):
            raise QianjiError(
                "WRITE_UNCONFIRMED",
                "周期任务开关已提交，但回拉 status 未发生变化，无法确认生效")
        return {"task_id": str(task_id), "before": before, "after": after,
                "verified": True}

    def delete_repeat_task(self, task_id):
        """删除周期记账任务（/repeat_task/delete {did}）。回拉确认消失。"""
        self._require_member("周期记账")
        if self._find_repeat_task(task_id) is None:
            raise QianjiError("REPEAT_NOT_FOUND", "周期任务不存在")
        self.call("/repeat_task/delete", {"did": str(task_id)})
        if self._find_repeat_task(task_id) is not None:
            raise QianjiError("WRITE_UNCONFIRMED", "删除后回拉仍能查到该周期任务")
        return {"task_id": str(task_id), "deleted": True, "verified": True}

    def reset_repeat_count(self, task_id):
        """重置周期任务计数——已知限制，不发请求直接报错。

        定性（2026-12-05 全量实测坐实）：/repeat_task/resetcount 在
        生产服务端未注册，请求被明确拒绝（Action 'resetcount' was
        not found on handler 'repeat_task'），与 /import/packbills
        同类的死端点。故客户端侧直接抛 UNSUPPORTED；待从 App 抓到
        正确 action 名后再恢复本方法。
        """
        raise QianjiError(
            "UNSUPPORTED",
            "重置周期任务计数是已知限制：/repeat_task/resetcount 在生产"
            "服务端未注册该 action（2026-12-05 实测被明确拒绝），无法"
            "经本工具执行；如需重置请在钱迹 App 内操作。")

    # ---------- 分期写操作 ----------
    # 费率分摊方式（Installment 常量，实际请求字段实证）：
    # ave 平均分摊 / first 首期承担 / last 末期承担。
    _INSTALLMENT_FEE_TYPES = ("ave", "first", "last")

    def create_installment(self, asset_id, cateid, total_money, total_count,
                           start_time, name=None, fee=0, fee_type="ave",
                           fee_in_count=0, remark=None):
        """新建分期计划（/installment/submit {v}）。

        载荷口径（2026-12-04 实际请求字段行为
        + 会员真实账号实测打通）：v = Installment 实体方言
        JSON——首期时间键是 starttime（旧探针写 startTimeInSec、
        服务端读不到、回 8888「请设置首期消费时间」）、费率类型
        feetype 用 "ave"（不是 "average"，另有 first/last）、期数键
        totalcount、data 内 cateid/billflag/feeincount 等均为注解键。
        type 固定 1（TYPE_CREDIT 信用卡分期，常量实证）；TYPE_LOAN=2
        的载荷差异未实测、不开放。计划须挂信用卡资产（type=2）。
        start_time 为首期消费时间（epoch 秒）。
        成功标准（不能只靠 list 回拉）：以提交响应 {install, bills}
        为准——install 的 assetid/totalcount/totalmoney 逐项一致、
        starttime 与 data.cateid 在回执回带时一致、自动生成的首期
        账单（在默认账本、挂该信用卡资产、金额为每期分摊额
        (总额+总手续费)/期数，HALF_UP 两位小数）字段一致；首期
        开始日在未来时回执 bills 为空（服务端正常形态），改以 list
        回拉核验计划本体；单期
        计划创建即完结（status=-1）、不进 /installment/list，
        返回里 listed 如实标注。生成的账单 ID 在 bill_ids 中，
        删除账单用 delete_bill、与计划的关联即账单的 assetid +
        同名 remark + packid 同源。
        回执口径注意：install.money 恒为 0（2026-12-04 免费测试
        账号实测——计划实际已建成、首期账单与卡余额变动均可证，
        money 是服务端回执字段口径、不回带提交金额），故金额
        判据只认 totalmoney，money 不参与比对；此前拿 money 比对
        会误报 WRITE_UNCONFIRMED、且异常在返回前抛出、丢失计划
        id，现改为先捕获 install.id，核验不过时错误信息带 id，
        供调用方核查/删除、勿直接重试。
        """
        from decimal import Decimal, InvalidOperation

        total = self._validate_money(total_money)
        try:
            count = int(str(total_count).strip())
        except (TypeError, ValueError):
            raise QianjiError("PARAM", "total_count 须为正整数（总期数）")
        if isinstance(total_count, bool) or str(total_count).strip() != str(count) \
                or count <= 0:
            raise QianjiError("PARAM", "total_count 须为正整数（总期数）")
        try:
            fee_amount = Decimal(str(fee))
        except InvalidOperation:
            raise QianjiError("PARAM", "fee 须为金额（总手续费）")
        if fee_amount < 0 or fee_amount != fee_amount.quantize(Decimal("0.01")):
            raise QianjiError("PARAM", "fee 须为不小于 0、最多两位小数的金额")
        if fee_type not in self._INSTALLMENT_FEE_TYPES:
            raise QianjiError(
                "PARAM", "fee_type 须为 ave（平均分摊）/ first / last 之一")
        try:
            fic = int(str(fee_in_count).strip())
        except (TypeError, ValueError):
            raise QianjiError("PARAM", "fee_in_count 须为不小于 0 的整数")
        if str(fee_in_count).strip() != str(fic) or fic < 0:
            raise QianjiError("PARAM", "fee_in_count 须为不小于 0 的整数")
        start_ts = self._epoch_seconds(start_time, "start_time")
        asset = next((a for a in self.list_assets(include_hidden=True)
                      if str(a.get("id")) == str(asset_id)), None)
        if asset is None:
            raise QianjiError("ASSET", f"资产不存在：{asset_id}")
        if asset.get("type") is not None and str(asset.get("type")) != "2":
            raise QianjiError(
                "PARAM", "分期计划须挂信用卡资产（type=2），该资产不是信用卡")
        raw_cat = self._find_category(cateid)
        if raw_cat is None:
            raise QianjiError(
                "CATEGORY",
                f"分类不存在或在全量目录中不可见：{cateid}（账本专属分类在 "
                "/category/listv2 不可见、无法内嵌 category 对象，请改用全局分类）")
        plan_name = name if name is not None else (remark or "分期")
        entity = {
            "assetid": int(str(asset_id)),
            "count": 0, "createtime": 0,
            "data": {
                "asset": str(asset_id), "billflag": 0,
                "cateid": int(str(cateid)),
                "category": self._category_dialect(raw_cat),
                "feeincount": fic, "feetype": str(fee_type),
                "images": [], "lefttype": "first", "prepay": 0,
                "remark": remark if remark is not None else plan_name,
            },
            "fee": float(fee_amount), "incount": 0,
            "money": float(total), "name": plan_name, "packid": 0,
            "starttime": start_ts, "status": 0,
            "totalcount": count, "totalfee": float(fee_amount),
            "totalmoney": float(total), "type": 1, "updatetime": 0,
        }
        data = self.call("/installment/submit",
                         {"v": json.dumps(entity, ensure_ascii=False)})
        install = data.get("install") if isinstance(data, dict) else None
        if not isinstance(install, dict) or install.get("id") is None:
            raise QianjiError(
                "WRITE_UNCONFIRMED", "提交响应未带 install 对象，创建未确认")
        # 先捕获计划 id：核验不过时也要让调用方拿到 id 去核查/删除，
        # 不重蹈「计划已建成却因回执核验异常丢失 id」的覆辙。
        install_id = str(install["id"])
        problems = []
        if str(install.get("assetid")) != str(asset_id):
            problems.append(
                f"assetid 回执 {install.get('assetid')} ≠ 提交 {asset_id}")
        try:
            if int(str(install.get("totalcount"))) != count:
                problems.append(
                    f"totalcount 回执 {install.get('totalcount')} ≠ 提交 {count}")
        except (TypeError, ValueError):
            problems.append(f"totalcount 回执无效：{install.get('totalcount')}")
        # 金额判据只认 totalmoney：回执 install.money 恒为 0（服务端
        # 回执口径，2026-12-04 免费账号实测），不参与比对。
        try:
            if Decimal(str(install.get("totalmoney"))) != total:
                problems.append(
                    f"totalmoney 回执 {install.get('totalmoney')} ≠ 提交 {total}")
        except InvalidOperation:
            problems.append(f"totalmoney 回执无效：{install.get('totalmoney')}")
        # starttime / data.cateid：回执回带时比对，缺失不判负。
        if install.get("starttime") is not None:
            try:
                if int(str(install.get("starttime"))) != start_ts:
                    problems.append(
                        f"starttime 回执 {install.get('starttime')} "
                        f"≠ 提交 {start_ts}")
            except (TypeError, ValueError):
                problems.append(
                    f"starttime 回执无效：{install.get('starttime')}")
        idata = install.get("data")
        if isinstance(idata, dict) and idata.get("cateid") is not None \
                and str(idata.get("cateid")) != str(cateid):
            problems.append(
                f"data.cateid 回执 {idata.get('cateid')} ≠ 提交 {cateid}")
        bills = data.get("bills")
        # 每期分摊额判据：(总额 + 总手续费) / 期数，HALF_UP 两位小数。
        from decimal import ROUND_HALF_UP
        per = ((total + fee_amount) / count).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP)
        listed_row = None
        if not isinstance(bills, list) or not bills:
            bills = []
            # 首期开始日在未来时，回执 bills 为空是服务端的正常形态
            # （2026-12-06 实测：计划已建成、原始 list 可查）：此时
            # 改以 list 回拉核验计划本体（assetid/totalcount/
            # totalmoney 与提交一致即接受，bill_ids 为空）。首期已
            # 到期却无账单、或回拉定位不到计划，仍判未确认。
            if start_ts > self._now_ms() // 1000:
                listed_row = self._find_installment(install_id)
            if listed_row is not None:
                row_ok = True
                if str(listed_row.get("assetid")) != str(asset_id):
                    row_ok = False
                try:
                    if int(str(listed_row.get("totalcount"))) != count:
                        row_ok = False
                    if Decimal(str(listed_row.get("totalmoney"))) != total:
                        row_ok = False
                except (TypeError, ValueError, InvalidOperation):
                    row_ok = False
                if not row_ok:
                    problems.append("回拉到的计划与提交不一致")
                    listed_row = None
            if listed_row is None:
                problems.append("bills 必须是非空数组，且至少包含一笔首期账单")
        seen_bill_ids = set()
        for index, b in enumerate(bills, 1):
            if not isinstance(b, dict):
                problems.append(f"bills 第 {index} 项不是对象")
                continue
            bid = b.get("id")
            if bid is None or str(bid).strip() == "":
                problems.append(f"bills 第 {index} 项缺少账单 id")
            else:
                sid = str(bid)
                if sid in seen_bill_ids:
                    problems.append(f"bills 含重复账单 id：{sid}")
                seen_bill_ids.add(sid)
            if b.get("assetid") is None or \
                    str(b.get("assetid")) != str(asset_id):
                problems.append(
                    f"生成账单 {bid} 的 assetid {b.get('assetid')} "
                    f"≠ 提交资产 {asset_id}")
            if b.get("cateid") is None or \
                    str(b.get("cateid")) != str(cateid):
                problems.append(
                    f"生成账单 {bid} 的 cateid {b.get('cateid')} "
                    f"≠ 提交分类 {cateid}")
            if b.get("money") is None:
                problems.append(f"生成账单 {bid} 缺少金额")
            else:
                try:
                    if Decimal(str(b.get("money"))) != per:
                        problems.append(
                            f"生成账单 {bid} 金额 {b.get('money')} "
                            f"≠ 每期分摊 {per}")
                except InvalidOperation:
                    problems.append(f"生成账单 {bid} 金额无效：{b.get('money')}")
        if problems:
            raise QianjiError(
                "WRITE_UNCONFIRMED",
                f"分期回执字段不一致（计划可能已建成，id={install_id}，"
                "请先核查、勿直接重试）：" + "；".join(problems))
        return {"id": install_id, "install": install, "bills": bills,
                "bill_ids": [str(b.get("id")) for b in bills
                             if isinstance(b, dict)],
                "listed": listed_row is not None
                or self._find_installment(install_id) is not None,
                "verified": True}

    def _find_installment(self, plan_id):
        for p in self.list_installments():
            if str(p.get("id")) == str(plan_id):
                return p
        return None

    def delete_installment(self, plan_id):
        """删除分期计划（/installment/delete {did}）。

        活跃列表中的计划：删除后回拉确认消失。在列表中查不到的
        计划（单期/已满额计划创建即完结、不进 list，2026-12-04
        会员账号实测）不再误判「不存在」：照常提交删除（服务端
        接受、回 {}），但这类计划无法回拉核验，返回 verified=False
        并在 note 里如实说明。注意删除计划不删已生成的账单，
        账单需另行 delete_bill。
        """
        before = self._find_installment(plan_id)
        self.call("/installment/delete", {"did": str(plan_id)})
        if before is not None:
            if self._find_installment(plan_id) is not None:
                raise QianjiError(
                    "WRITE_UNCONFIRMED", "删除后回拉仍能查到该分期计划")
            return {"plan_id": str(plan_id), "deleted": True, "verified": True}
        return {"plan_id": str(plan_id), "deleted": True, "verified": False,
                "note": "计划不在活跃列表（单期/已满额计划创建即完结、"
                        "不进 list），删除请求已被服务端接受，但无法"
                        "回拉核验删除结果"}

    def prepay_installment(self, payload):
        """分期提前还款（/installment/prepay {v = JSON}）。

        字段口径与回拉判据尚未完全确证；提交成功只代表上游接受了请求，
        不做虚假核验，返回 verified=false 供调用方自行查看计划状态。
        """
        if not isinstance(payload, dict) or not payload:
            raise QianjiError("PARAM", "提前还款需要 payload 对象")
        data = self.call("/installment/prepay", {
            "v": json.dumps(payload, ensure_ascii=False)})
        return {
            "result": data,
            "verified": False,
            "note": "上游已接受提前还款请求；字段口径与计划状态核验尚未确证，"
                    "请到钱迹 App 查看分期计划/余额确认结果",
        }

    # ---------- 只读调研：usercard / 第三方导入 / 账号 ----------
    def _list_user_cards_raw(self):
        """用户卡片原始列表（内部使用，卡号为完整值）。"""
        data = self.call("/usercard/listv2", {})
        if isinstance(data, dict):
            rows = data.get("list")
            return rows if isinstance(rows, list) else data
        return data

    @classmethod
    def _mask_cardno(cls, cardno):
        digits = cls._card_digits(cardno)
        if len(digits) <= 4:
            return "****"
        return "**** **** **** " + digits[-4:]

    @classmethod
    def _public_user_card(cls, row, include_sensitive=False):
        if not isinstance(row, dict):
            return row
        out = dict(row)
        if not include_sensitive and "cardno" in out:
            out["cardno"] = cls._mask_cardno(out.get("cardno"))
        if not include_sensitive and isinstance(out.get("list"), list):
            out["list"] = [
                cls._public_user_card(item, include_sensitive=False)
                for item in out["list"]
            ]
        return out

    def list_user_cards(self, include_sensitive=False):
        """用户卡片列表（/usercard/listv2）。卡包：银行卡/存折/债券/信用卡
        的卡号整理器（非资产），2026-12-03 第七轮定性并实测。

        默认对卡号脱敏，只保留后四位；确实需要完整卡号时显式传
        include_sensitive=True。
        """
        data = self._list_user_cards_raw()
        if include_sensitive:
            return data
        if isinstance(data, list):
            return [self._public_user_card(row) for row in data]
        return self._public_user_card(data)

    # 卡包类型（第七轮常量）：0 普通 / 1 信用卡 / 2 存折 / 3 债券 / 4 其他
    CARD_TYPES = {"normal": 0, "credit": 1, "bankbook": 2, "bond": 3, "other": 4}

    def _find_user_card(self, card_id):
        for row in self._list_user_cards_raw():
            if str(row.get("id")) == str(card_id):
                return row
        return None

    @staticmethod
    def _card_digits(cardno):
        return "".join(ch for ch in str(cardno or "") if ch.isdigit())

    def create_user_card(self, cardno, card_type=0, bank="", owner="",
                         remark="", images=None, bankicon="",
                         include_sensitive=False):
        """新建卡包卡片（/usercard/submit；第七轮实测确证）。

        v = toSubmitJson，键序 id/cardno/type/bank/bankicon/owner/remark/
        images（images 是数组的 JSON 字符串）。服务端会给卡号加空格分段、
        缺省补默认 bankicon，故核验时卡号只比数字、bankicon 不比。
        成功标准：回拉列表查到该卡且卡号数字、类型一致。
        """
        if isinstance(card_type, str):
            if card_type not in self.CARD_TYPES:
                raise QianjiError("PARAM", "卡片类型须为 0-4 或 normal/credit/bankbook/bond/other")
            card_type = self.CARD_TYPES[card_type]
        if int(card_type) not in (0, 1, 2, 3, 4):
            raise QianjiError("PARAM", "卡片类型须为 0 普通 / 1 信用卡 / 2 存折 / 3 债券 / 4 其他")
        if not self._card_digits(cardno):
            raise QianjiError("PARAM", "卡号不能为空")
        obj = {
            "id": 0, "cardno": str(cardno), "type": int(card_type),
            "bank": bank or "", "bankicon": bankicon or "",
            "owner": owner or "", "remark": remark or "",
            "images": json.dumps(images or [], ensure_ascii=False),
        }
        data = self.call("/usercard/submit", {"v": json.dumps(obj, ensure_ascii=False)})
        sid = None
        if isinstance(data, dict):
            sid = data.get("id") or (data.get("card") or {}).get("id")
        for row in self._list_user_cards_raw():
            if sid is not None and str(row.get("id")) != str(sid):
                continue
            if self._card_digits(row.get("cardno")) == self._card_digits(cardno) and \
                    str(row.get("type")) == str(int(card_type)):
                mismatched = [
                    key for key in ("bank", "owner", "remark")
                    if str(row.get(key) or "") != str(obj.get(key) or "")]
                def _normalize_images(value):
                    if isinstance(value, str):
                        try:
                            value = json.loads(value)
                        except ValueError:
                            return value
                    return value
                if _normalize_images(row.get("images")) != \
                        _normalize_images(obj.get("images")):
                    mismatched.append("images")
                if mismatched:
                    raise QianjiError(
                        "WRITE_UNCONFIRMED",
                        "新建卡片回拉字段不一致：" + ",".join(mismatched),
                        accepted_ids=[str(row.get("id"))], retryable=False)
                out = self._public_user_card(row, include_sensitive)
                out["verified"] = True
                return out
        raise QianjiError("WRITE_UNCONFIRMED", "上游接受了提交，但回拉未查到该卡片")

    def update_user_card(self, card_id, cardno=None, card_type=None,
                         bank=None, owner=None, remark=None, images=None,
                         bankicon=None, include_sensitive=False):
        """修改卡包卡片（submit 带 id，未给字段保持原值）。

        内部回填与核验使用完整卡号；返回值默认脱敏。
        """
        current = self._find_user_card(card_id)
        if current is None:
            raise QianjiError("CARD_NOT_FOUND", "卡片不存在")
        if isinstance(card_type, str):
            card_type = self.CARD_TYPES.get(card_type, card_type)
        obj = {
            "id": int(card_id),
            "cardno": cardno if cardno is not None else current.get("cardno", ""),
            "type": int(card_type) if card_type is not None else int(current.get("type", 0)),
            "bank": bank if bank is not None else current.get("bank", ""),
            "bankicon": bankicon if bankicon is not None else current.get("bankicon", ""),
            "owner": owner if owner is not None else current.get("owner", ""),
            "remark": remark if remark is not None else current.get("remark", ""),
            "images": "",
        }
        # images 提交形态是数组的 JSON 字符串；回拉值已是该形态时直接沿用，
        # 避免二次编码。
        if images is not None:
            obj["images"] = json.dumps(list(images), ensure_ascii=False)
        elif isinstance(current.get("images"), str):
            obj["images"] = current["images"]
        elif isinstance(current.get("images"), list):
            obj["images"] = json.dumps(current["images"], ensure_ascii=False)
        else:
            obj["images"] = "[]"
        self.call("/usercard/submit", {"v": json.dumps(obj, ensure_ascii=False)})
        after = self._find_user_card(card_id)
        if after is None:
            raise QianjiError("WRITE_UNCONFIRMED", "修改后回拉未查到该卡片")
        if self._card_digits(after.get("cardno")) != self._card_digits(obj["cardno"]) or \
                str(after.get("type")) != str(obj["type"]):
            raise QianjiError("WRITE_UNCONFIRMED", "卡片修改后回拉不一致")
        mismatched = []
        for key in ("bank", "owner", "remark"):
            if str(after.get(key) or "") != str(obj.get(key) or ""):
                mismatched.append(key)

        def _normalize_images(value):
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    return value
            return value if isinstance(value, list) else value

        if _normalize_images(after.get("images")) != \
                _normalize_images(obj.get("images")):
            mismatched.append("images")
        if mismatched:
            raise QianjiError(
                "WRITE_UNCONFIRMED",
                "卡片修改后回拉字段不一致：" + ",".join(mismatched),
                accepted_ids=[str(card_id)], retryable=False)
        out = self._public_user_card(after, include_sensitive)
        out["verified"] = True
        return out

    def delete_user_card(self, card_id):
        """删除卡包卡片（/usercard/delete {did}）。"""
        if self._find_user_card(card_id) is None:
            raise QianjiError("CARD_NOT_FOUND", "卡片不存在")
        self.call("/usercard/delete", {"did": str(card_id)})
        if self._find_user_card(card_id) is not None:
            raise QianjiError("WRITE_UNCONFIRMED", "删除后回拉仍能查到该卡片")
        return {"id": str(card_id), "deleted": True, "verified": True}

    def reorder_user_cards(self, ordered_ids):
        """卡包排序（/usercard/reorder {v = 数字 id 的 JSON 数组}；第七轮实测）。"""
        ids = [str(x) for x in ordered_ids]
        if len(ids) < 2:
            raise QianjiError("PARAM", "排序至少需要两张卡片")
        self.call("/usercard/reorder", {"v": json.dumps([int(i) for i in ids])})
        returned = [str(r.get("id")) for r in self.list_user_cards()
                    if str(r.get("id")) in set(ids)]
        if returned != ids:
            raise QianjiError("WRITE_UNCONFIRMED", "卡片排序已提交，但回拉顺序未确认到位")
        return {"ids": ids, "verified": True}

    def import_platforms(self):
        """第三方账单导入平台表（/import/platforms，只读）。

        实测形状（2026-12-04 测试账号只读拉取）：{"list": [{"id": "77",
        "name": "模板导入", "icon": ..., "guide": ""}, ...]}——平台码在
        id 字段（字符串数字），共 16 家，完全由服务端下发（服务端未下发
        写死码表，App 也是拉表后按 code 传 pt）。全表以服务端下发为准。
        """
        return self.call("/import/platforms", {})

    def import_platform_rows(self):
        """导入平台表归一化只读出口：[{"code", "name", "icon", "guide"}]。"""
        return self._import_platform_rows()

    def _import_platform_rows(self):
        """平台表归一化为 [{"code": "77", "name": "模板导入", ...}]（实例内缓存）。

        服务端现行键是 id，个别旧形态用 pt/code，一并兼容。
        """
        if self._platform_rows is None:
            data = self.import_platforms()
            rows = data.get("list") if isinstance(data, dict) else data
            out = []
            for r in rows or []:
                if not isinstance(r, dict):
                    continue
                code = r.get("id", r.get("pt", r.get("code")))
                name = r.get("name")
                if code is None or not name:
                    continue
                out.append({"code": str(code), "name": str(name),
                            "icon": r.get("icon"), "guide": r.get("guide")})
            self._platform_rows = out
        return self._platform_rows

    def _import_pack_rows(self):
        """严格读取导入包列表。

        删包/确认等不可逆或已产生副作用的后置核验不能把异常结构当空列表。
        这里统一要求 ``{"list": [...]}``（或旧形态的裸数组），每条都是带非空
        ``id`` 的对象，且 id 不得重复；任何异常都 fail closed。
        """
        packs = self.import_packs()
        if isinstance(packs, dict):
            if "list" not in packs:
                raise QianjiError(
                    "IMPORT_PACKS_FORMAT", "导入包列表响应缺少 list 字段")
            rows = packs.get("list")
        elif isinstance(packs, list):
            rows = packs
        else:
            raise QianjiError(
                "IMPORT_PACKS_FORMAT", "导入包列表响应不是对象或数组")
        if not isinstance(rows, list):
            raise QianjiError(
                "IMPORT_PACKS_FORMAT", "导入包列表 list 字段不是数组")
        out = []
        seen = set()
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise QianjiError(
                    "IMPORT_PACKS_FORMAT",
                    f"导入包列表第 {index + 1} 项不是对象")
            pid = row.get("id")
            if pid is None or str(pid).strip() == "":
                raise QianjiError(
                    "IMPORT_PACKS_FORMAT",
                    f"导入包列表第 {index + 1} 项缺少非空 id")
            sid = str(pid)
            if sid in seen:
                raise QianjiError(
                    "IMPORT_PACKS_FORMAT", f"导入包列表存在重复 id：{sid}")
            seen.add(sid)
            out.append(row)
        return out

    @staticmethod
    def _import_pack_correlation(row, key, pt, bookid, assetid, filename):
        """返回导入包与本次提交精确匹配的字段集合。

        异步导入必须能核验提交的 ``key`` 才允许自动确认。filename/pt/
        bookid/assetid 都可能在并发导入中撞车，不能替代 key；列表行没有
        暴露 key 时返回空集合，由调用方 fail closed。
        """
        aliases = {
            "key": ("key", "v", "filekey", "uploadkey"),
            "filename": ("filename", "fileName", "file_name"),
            "pt": ("pt", "platformid", "platform_id", "platformcode"),
            "bookid": ("bookid", "bookId", "book_id"),
            "assetid": ("assetid", "assetId", "asset_id"),
        }
        wanted = {"key": key, "filename": filename, "pt": pt,
                  "bookid": bookid, "assetid": assetid}
        matched = set()
        for name, names in aliases.items():
            actual = None
            for alias in names:
                if alias in row and row.get(alias) not in (None, ""):
                    actual = row.get(alias)
                    break
            if actual is None:
                continue
            if str(actual) != str(wanted[name]):
                return None
            matched.add(name)
        return matched if "key" in matched else set()

    def resolve_import_platform(self, ref):
        """把导入平台引用解析成数字 pt 码（int 返回）。

        ref 可为：数字码（77 / "77"）、平台全名（"模板导入"）、或去掉
        「账单」后缀的常用简称（"支付宝" → "支付宝账单"）——简称须唯一
        命中，歧义或查无此平台抛 PARAM 并附全表供挑选。
        """
        if ref is None or str(ref).strip() == "":
            raise QianjiError("PARAM", "导入平台不能为空")
        s = str(ref).strip()
        if s.isdigit():
            # 数字码直接透传：服务端平台表是事实源、可能增删，客户端不
            # 拿一份缓存表去否决数字码；码错了 submitfile 会拒绝。
            return int(s)
        rows = self._import_platform_rows()
        for r in rows:
            if r["name"] == s:
                return int(r["code"])
        hits = [r for r in rows
                if r["name"].removesuffix("账单") == s or r["name"].startswith(s)]
        if len(hits) == 1:
            return int(hits[0]["code"])
        raise QianjiError(
            "PARAM",
            f"平台「{s}」无法唯一解析；可用平台："
            + "、".join(f"{r['name']}({r['code']})" for r in rows))

    def import_packs(self):
        """已上传的导入包列表（/import/packs，只读）。"""
        return self.call("/import/packs", {})

    def import_pack_bills(self, pack_id, page=1):
        """某个导入包内的账单列表——已知限制，不发请求直接报错。

        定性（2026-12-04 接口行为分析）：端点
        /import/packbills {did, page} 在官方 App 4.5.6 里是**零调用的
        死代码**（全仓交叉引用扫描无任何调用方，签名还停留在 did 用
        int 的老形态），生产服务端根本没有注册这个 action——工具的
        请求构造（URL/POST/uid+did+page/签名头）与 App 等价、并非调错。
        App 自己也不用它：确认页的包内账单来自 submitfile 响应内嵌的
        billList，落账后就是带顶层 packid 的普通账单。故客户端侧直接
        抛 UNSUPPORTED，不发请求。包内账单可用普通账单查询按账单顶层
        packid 字段筛选查看（导入落账的账单均带 packid）。
        """
        raise QianjiError(
            "UNSUPPORTED",
            "导入包内账单列表是已知限制：/import/packbills 在官方 App 里"
            "是零调用的死代码、生产服务端未注册该 action（工具的请求构造"
            "与 App 等价，并非调错），无法经本工具读取；包内账单可用账单"
            "查询按 packid 查看（导入落账的账单顶层带 packid 字段）。")

    # ---------- 写入：第三方账单导入（第七轮全流程实测确证） ----------
    def import_upload_token(self):
        """拿七牛上传凭证（/common/uploadtoken {dt: "3"}；桶 qianjifile）。"""
        data = self.call("/common/uploadtoken", {"dt": "3"})
        if not isinstance(data, dict) or not data.get("v"):
            raise QianjiError("IMPORT_TOKEN", "未拿到七牛上传凭证")
        return {"token": data["v"], "expireAt": data.get("expireAt")}

    def _qiniu_upload(self, token, key, file_bytes, filename="import.csv"):
        """把账单文件以 HTTPS multipart 上传到七牛 up-z2。

        multipart 里的上传文件名固定为 import.csv；原始 filename 只用于
        后续 /import/submitfile，不拼进 HTTP 表单，避免文件名注入。
        token/key 只放在请求体中，不进入进程参数或日志。
        """
        if self.read_only:
            raise QianjiError("READ_ONLY", "只读模式禁止上传文件")
        if self.dry_run:
            raise DryRunIntercept("qiniu-upload", {"filename": filename,
                                                   "bytes": len(file_bytes)})
        if not isinstance(file_bytes, (bytes, bytearray)):
            raise QianjiError("PARAM", "上传内容必须是字节串")
        if len(file_bytes) > IMPORT_MAX_BYTES:
            raise QianjiError(
                "IMPORT_TOO_LARGE",
                f"导入文件超过 {IMPORT_MAX_BYTES // (1024 * 1024)}MB 上限")
        return self._qiniu_post(
            "https://up-z2.qiniu.com", token, key, bytes(file_bytes),
            "import.csv", "text/csv", "IMPORT_UPLOAD")

    def _qiniu_post(self, url, token, key, file_bytes, upload_name,
                    content_type, code):
        """七牛 multipart 上传（字段 token / key / file），校验最终地址与回显 key。"""
        import secrets

        if self.read_only:
            raise QianjiError("READ_ONLY", "只读模式禁止上传文件")
        if self.dry_run:
            raise DryRunIntercept("qiniu-upload", {"bytes": len(file_bytes)})
        _validate_qiniu_final_url(url, code)
        boundary = "----qianji-" + secrets.token_hex(16)
        for name, value in (("token", token), ("key", key)):
            if not isinstance(value, str) or not value:
                raise QianjiError("PARAM", f"七牛 {name} 不能为空")
            if any(ch in value for ch in "\r\n\x00") or boundary in value:
                raise QianjiError(
                    "PARAM", f"七牛 {name} 包含非法控制字符或 multipart 边界")

        def field(name, value):
            return (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")

        body = b"".join((
            field("token", token),
            field("key", key),
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; '
                f'filename="{upload_name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8"),
            file_bytes,
            b"\r\n",
            f"--{boundary}--\r\n".encode("ascii"),
        ))
        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        try:
            with _open_no_redirect(
                    request, timeout=120,
                    context=ssl.create_default_context()) as response:
                final_url = response.geturl() if hasattr(response, "geturl") \
                    else request.full_url
                _validate_qiniu_final_url(final_url, code)
                raw = response.read(UPLOAD_MAX_RESPONSE_BYTES + 1)
                if len(raw) > UPLOAD_MAX_RESPONSE_BYTES:
                    raise QianjiError(code, "七牛返回内容过长")
                out = raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise QianjiError(code, f"七牛上传失败 HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise QianjiError(code, f"七牛上传失败：{type(e).__name__}")
        try:
            result = json.loads(out)
        except Exception:
            raise QianjiError(code, "七牛返回无法解析")
        if not isinstance(result, dict) or result.get("key") != key:
            raise QianjiError(code, "七牛返回的 key 与提交不一致")
        return result

    # ---------- 账单图片 ----------
    def image_upload_token(self):
        """账单图片上传凭证：/common/uploadtoken {dt: 1}（data.v 或 data.token）。"""
        data = self.call("/common/uploadtoken", {"dt": "1"})
        token = (data.get("v") or data.get("token")) if isinstance(data, dict) else None
        if not token or not isinstance(token, str):
            raise QianjiError("IMAGE_TOKEN", "未拿到图片上传凭证")
        return token

    def upload_bill_images(self, images):
        """依次上传图片，返回 key 列表。

        dry-run：不取 token、不上传，返回占位 key 并记一条说明。
        中途失败抛 IMAGE_UPLOAD，details.uploaded_keys 列出已上传成功的 key（不重试）。
        """
        images = list(images or [])
        if not images:
            return []
        if self.dry_run:
            self.dry_run_notes.append(
                "将先上传图片（/common/uploadtoken dt=1 → 七牛），未实际上传："
                + "；".join(f"{im.filename} {im.size} 字节 {im.mime}" for im in images))
            self.dry_run_images = [im.describe() for im in images]
            return [f"<待上传:{im.filename}>" for im in images]
        if self.read_only:
            raise QianjiError("READ_ONLY", "只读模式禁止上传图片")
        url = image_upload_url()
        token = self.image_upload_token()
        uploaded = []
        for im in images:
            key = im.new_key()
            try:
                self._qiniu_post(url, token, key, im.content, "image" + im.suffix,
                                 im.mime, "IMAGE_UPLOAD")
            except QianjiError as exc:
                raise QianjiError(
                    "IMAGE_UPLOAD",
                    f"图片 {im.filename} 上传失败（{exc.message}）；"
                    f"已上传 {len(uploaded)} 张：{uploaded or '无'}；未提交账单，不会自动重试",
                    uploaded_keys=list(uploaded), retryable=False) from exc
            uploaded.append(key)
            self.uploaded_image_keys.append(key)
        return uploaded

    def _pack_ids(self):
        return {str(r["id"]): r for r in self._import_pack_rows()}

    @staticmethod
    def _bill_matches_pack(bill, pack_id):
        if str(bill.get("packid")) == str(pack_id):
            return True
        extra = bill.get("extra")
        return isinstance(extra, dict) and \
            str(extra.get("packid")) == str(pack_id)

    def import_submit_file(self, key, pt, bookid, assetid, filename):
        """提交导入文件（/import/submitfile {v=key, pt, bookid, assetid,
        filename}），返回解析出的导入包（含 billlist 与分类/标签清单）。

        实测（v0.8.0）：submitfile 的响应可能不带导入包（包在服务端异步
        生成）——此时轮询 /import/packs，等提交前不存在的新包出现（上限
        约 30 秒），拿到新包 id 后按包行返回。"""
        filename = _validate_import_filename(filename)
        before = self._pack_ids()
        request_details = {
            "key": str(key), "pt": str(pt), "bookid": str(bookid),
            "assetid": str(assetid), "filename": filename,
            "retryable": False,
        }
        try:
            data = self.call("/import/submitfile", {
                "v": str(key), "pt": str(pt), "bookid": str(bookid),
                "assetid": str(assetid), "filename": filename,
            })
        except QianjiError as exc:
            if exc.code != "UPSTREAM_UNCERTAIN":
                raise
            raise QianjiError(
                "IMPORT_SUBMIT_UNCONFIRMED",
                "导入提交连接中断，无法确认上游是否已接受；请先核查导入包，"
                "不要直接重试", **request_details, error_code=exc.code) from exc
        if isinstance(data, dict) and data.get("id") is not None:
            fields = self._import_pack_correlation(
                data, key, pt, bookid, assetid, filename)
            if fields is not None and "key" in fields:
                return data
            raise QianjiError(
                "IMPORT_SUBMIT_UNCONFIRMED",
                "导入提交响应回带的 key 与本次提交不一致，无法确认导入包",
                **request_details, candidate_pack_ids=[str(data.get("id"))])
        # 实测（v0.8.0 复验）：包嵌在响应的 pack 键下，不是顶层 id；
        # 且未确认的包不进 /import/packs 列表，轮询只能作兜底。
        if isinstance(data, dict) and isinstance(data.get("pack"), dict) \
                and data["pack"].get("id") is not None:
            pack = data["pack"]
            fields = self._import_pack_correlation(
                pack, key, pt, bookid, assetid, filename)
            if fields is not None and "key" in fields:
                return pack
            raise QianjiError(
                "IMPORT_SUBMIT_UNCONFIRMED",
                "导入提交响应中的导入包 key 与本次提交不一致，无法确认",
                **request_details, candidate_pack_ids=[str(pack.get("id"))])
        unmatched_ids = []
        for _ in range(15):
            self._sleeper(2)
            try:
                now = self._pack_ids()
            except QianjiError as exc:
                raise QianjiError(
                    "IMPORT_SUBMIT_UNCONFIRMED",
                    "导入提交请求已发出，但后置轮询导入包失败；请先核查，"
                    "不要直接重试", **request_details,
                    candidate_pack_ids=list(unmatched_ids),
                    error_code=exc.code) from exc
            new_ids = [pid for pid in now if pid not in before]
            matched = []
            unmatched_ids = []
            for pid in new_ids:
                fields = self._import_pack_correlation(
                    now[pid], key, pt, bookid, assetid, filename)
                if fields:
                    matched.append((pid, fields))
                else:
                    unmatched_ids.append(pid)
            if len(matched) > 1:
                raise QianjiError(
                    "IMPORT_SUBMIT_AMBIGUOUS",
                    "轮询到多个与本次提交关联字段匹配的导入包，已停止确认："
                    + ",".join(pid for pid, _fields in matched),
                    **request_details,
                    candidate_pack_ids=[pid for pid, _fields in matched])
            if len(matched) == 1:
                pid = matched[0][0]
                row = dict(now[pid])
                row.setdefault("id", pid)
                return row
        suffix = (f"；未匹配的新包：{','.join(unmatched_ids)}"
                  if unmatched_ids else "")
        raise QianjiError(
            "IMPORT_SUBMIT_UNCONFIRMED",
            "提交导入文件后未能凭精确 key 唯一确认新导入包；请先核查候选包，"
            "不要直接重试" + suffix,
            **request_details, candidate_pack_ids=list(unmatched_ids),
            status="submitted_unverified")

    def import_confirm_pack(self, pack_id, bookid="-1", confirm=True, pack=None):
        """确认/取消导入包（/import/confirmresult {did, v: "1"确认/"0"取消}）。

        确认请求成功与落账核验分离：确认后的回拉失败、结构异常或数量/ID
        不完整时返回 ``confirmed=true, verified=false``，明确表示“已确认、
        尚未核验”，绝不再把它报成整体失败或直接成功。确认请求本身失败时
        抛 ``IMPORT_CONFIRM_UNCONFIRMED``，表示尚未确认、可先核查再重试。
        """
        try:
            self.call("/import/confirmresult", {
                "did": str(pack_id), "v": "1" if confirm else "0",
            })
        except QianjiError as exc:
            if not confirm:
                raise
            raise QianjiError(
                "IMPORT_CONFIRM_UNCONFIRMED",
                "导入确认请求未成功，当前不能确认已落账；请先核查导入包后"
                f"再重试（上游 {exc.code}: {exc.message}）") from exc
        if not confirm:
            return {"pack_id": str(pack_id), "confirmed": False, "verified": True}

        base = {"pack_id": str(pack_id), "confirmed": True,
                "status": "confirmed_unverified", "retryable": False,
                "bill_ids": []}
        problems = []
        expected_count = None
        expected_ids = set()
        metadata = pack
        if metadata is None:
            try:
                rows = self._import_pack_rows()
            except QianjiError as exc:
                base.update({
                    "verified": False, "error_code": exc.code,
                    "error": "导入已确认，但读取导入包元数据失败：" + exc.message,
                })
                return base
            metadata = next(
                (r for r in rows if str(r.get("id")) == str(pack_id)), None)
            if metadata is None:
                problems.append("确认后导入包列表中找不到该包元数据")
                metadata = {}
        if not isinstance(metadata, dict):
            problems.append("导入包元数据不是对象")
            metadata = {}

        count_key = next(
            (key for key in ("count", "billcount", "billCount")
             if key in metadata), None)
        raw_count = metadata.get(count_key) if count_key is not None else None
        if raw_count is not None:
            try:
                count_text = str(raw_count).strip()
                expected_count = int(count_text)
                if count_text != str(expected_count) or expected_count < 0:
                    raise ValueError
            except (TypeError, ValueError):
                problems.append(f"导入包 count 非法：{raw_count!r}")
                expected_count = None
        billlist_key = next(
            (key for key in ("billlist", "billList") if key in metadata), None)
        if billlist_key is not None and metadata.get(billlist_key) is not None:
            raw_ids = metadata.get(billlist_key)
            if not isinstance(raw_ids, list):
                problems.append("导入包 billlist 不是数组")
            else:
                for item in raw_ids:
                    bid = None
                    if isinstance(item, dict):
                        bid = item.get("id", item.get("billid"))
                    elif isinstance(item, (str, int)) and not isinstance(item, bool):
                        bid = item
                    if bid is None or str(bid).strip() == "":
                        problems.append("导入包 billlist 含缺少 id 的项")
                        continue
                    expected_ids.add(str(bid))
        if expected_count is None and expected_ids:
            expected_count = len(expected_ids)
        if expected_count is not None and expected_ids \
                and expected_count != len(expected_ids):
            problems.append(
                f"导入包 count={expected_count} 与 billlist 数量 "
                f"{len(expected_ids)} 不一致")
        if expected_count is None and not expected_ids:
            problems.append("导入包缺少 count/billlist，无法核验完整数量")

        pulled = None
        try:
            pulled = self.sync_pull_all(str(bookid))
        except QianjiError as exc:
            base.update({
                "verified": False, "error_code": exc.code,
                "error": "导入已确认，但回拉账单失败：" + exc.message,
            })
            return base
        # 实测（v0.8.0 复验）：导入落账的 packid 在账单顶层字段（不在
        # extra 里，账单甚至没有 extra）；两种位置都认，防服务端口径漂移。
        bill_ids = [b["id"] for b in pulled["bills"]
                    if self._bill_matches_pack(b, pack_id)]
        actual_ids = {str(bid) for bid in bill_ids}
        if expected_count is not None and len(actual_ids) != expected_count:
            problems.append(
                f"回拉账单数量 {len(actual_ids)} ≠ 导入包预期 {expected_count}")
        if expected_ids:
            missing = sorted(expected_ids - actual_ids)
            extra = sorted(actual_ids - expected_ids)
            if missing or extra:
                problems.append(
                    "回拉账单 ID 与 billlist 不一致"
                    + (f"；缺少 {','.join(missing)}" if missing else "")
                    + (f"；多出 {','.join(extra)}" if extra else ""))
        if str(bookid) != "-1":
            wrong_book = [str(b.get("id")) for b in pulled["bills"]
                          if self._bill_matches_pack(b, pack_id)
                          and b.get("bookid") is not None
                          and str(b.get("bookid")) != str(bookid)]
            if wrong_book:
                problems.append("回拉账单账本不一致：" + ",".join(wrong_book))
        base.update({
            "bill_ids": sorted(actual_ids),
            "actual_count": len(actual_ids),
            "expected_count": expected_count,
        })
        if problems:
            base.update({
                "verified": False, "error_code": "IMPORT_PARTIAL_OR_UNVERIFIED",
                "error": "导入已确认，但落账核验未通过：" + "；".join(problems),
            })
            return base
        base.update({"verified": True, "status": "confirmed_verified"})
        return base

    # 删包危险性（官方指南语义）：删包 = 撤销这次导入，会连带删除该包
    # 全部已落账账单，不可恢复。CLI/MCP 描述与返回都带这句警告。
    DELETE_PACK_WARNING = ("警告：删除导入包会连带删除该包全部已落账账单"
                           "（官方「已导入管理 → 删除」语义），不可恢复")

    def import_delete_pack(self, pack_id):
        """删除导入包（/import/deletepack {did}）。

        ⚠ 危险：删包会**连带删除该包全部已落账账单**（官方指南明文，
        这就是钱迹的「撤销导入」），不可恢复。调用前请确认包 id 无误。
        """
        rows = self._import_pack_rows()
        if not any(str(r.get("id")) == str(pack_id) for r in rows):
            raise QianjiError("IMPORT_PACK_NOT_FOUND", "导入包不存在")
        # 删除前先建立不可绕过的基线：拿不到包/账单现状就不要执行不可逆
        # 删除，避免删完才发现无法判断残留。
        try:
            before = self.sync_pull_all("-1")
        except QianjiError as exc:
            raise QianjiError(
                "IMPORT_DELETE_PRECHECK",
                "删包前无法回拉关联账单，未执行删除：" + exc.message) from exc
        before_all_bill_ids = {
            str(b.get("id")) for b in before["bills"]
            if b.get("id") is not None
        }
        before_bills = sorted({
            str(b.get("id")) for b in before["bills"]
            if b.get("id") is not None and self._bill_matches_pack(b, pack_id)
        })
        try:
            self.call("/import/deletepack", {"did": str(pack_id)})
        except QianjiError as exc:
            raise QianjiError(
                "IMPORT_DELETE_UNCONFIRMED",
                "删包请求未成功，无法确认包或关联账单是否已删除；请先核查"
                f"（上游 {exc.code}: {exc.message}）") from exc

        problems = []
        remaining_packs = []
        try:
            after_rows = self._import_pack_rows()
            remaining_packs = sorted(
                str(r.get("id")) for r in after_rows
                if str(r.get("id")) == str(pack_id))
        except QianjiError as exc:
            problems.append("删包后导入包列表结构异常：" + exc.message)
        remaining_bills = []
        after_all_bill_ids = None
        try:
            after = self.sync_pull_all("-1")
            after_all_bill_ids = {
                str(b.get("id")) for b in after["bills"]
                if b.get("id") is not None
            }
            remaining_bills = sorted({
                str(b.get("id")) for b in after["bills"]
                if b.get("id") is not None and self._bill_matches_pack(b, pack_id)
            })
        except QianjiError as exc:
            problems.append("删包后回拉账单失败：" + exc.message)
        if remaining_packs:
            problems.append("删包后仍能查到导入包：" + ",".join(remaining_packs))
        if remaining_bills:
            problems.append("删包后仍能查到关联账单：" + ",".join(remaining_bills))
        unexpected_missing = []
        if after_all_bill_ids is not None:
            unexpected_missing = sorted(
                before_all_bill_ids - set(before_bills) - after_all_bill_ids)
            if unexpected_missing:
                problems.append(
                    "删包同时导致无关账单消失："
                    + ",".join(unexpected_missing))
        verified = not problems
        out = {
            "pack_id": str(pack_id), "delete_accepted": True,
            "deleted": verified, "verified": verified,
            "before_bill_ids": before_bills,
            "remaining_pack_ids": remaining_packs,
            "remaining_bill_ids": remaining_bills,
            "unexpected_missing_bill_ids": unexpected_missing,
            "warning": self.DELETE_PACK_WARNING,
        }
        if problems:
            out.update({
                "status": "delete_accepted_unverified",
                "error_code": "IMPORT_DELETE_UNVERIFIED",
                "error": "删包已提交，但删除结果核验未通过：" + "；".join(problems),
            })
        else:
            out["status"] = "delete_verified"
        return out

    def import_template_file(self, csv_text, bookid="-1", assetid="-1",
                             filename="import.csv", pt=77):
        """模板导入全链路：拿 token → 七牛上传 → submitfile → 确认落账。

        CSV 由服务端按表头名解析，两种表头都支持：
        - 官方 13 列（Qianji_MuBan_V10.csv）：时间,分类,二级分类,类型,
          金额,账户1,账户2,备注,账单标记,手续费,优惠券,标签,账单图片
          ——双账户转账/还款、手续费、优惠券、账单标记只有这套表头
          表达得了（标签与账单图片是会员相关，免费账号的服务端行为
          见内部接口笔记（未随仓库发布）的逐列实测表）；
        - 旧 7 列简化表头（日期,类型,金额,分类,子分类,账户,备注）继续
          兼容，老文件照常能导。
        pt 可传平台码（77）或平台名（"模板导入"/"支付宝"），经
        resolve_import_platform 解析。返回导入包与落账账单 ID，另带
        format（识别出的表头格式）与解析后的 pt/platform。
        清理（删账单、删包）由调用方另行处理。
        """
        import secrets

        fmt = validate_import_csv(csv_text)
        filename = _validate_import_filename(filename)
        pt_code = self.resolve_import_platform(pt)
        token_info = self.import_upload_token()
        uid = str(self.session.get("uid") or "u")
        key = (f"importfile/{uid}_"
               f"{int(time.time())}{secrets.randbelow(1000)}.csv")
        self._qiniu_upload(token_info["token"], key,
                           str(csv_text).encode("utf-8"), filename)
        pack = self.import_submit_file(key, pt_code, bookid, assetid, filename)
        pack_id = str(pack.get("id"))
        confirmed = self.import_confirm_pack(
            pack_id, bookid=bookid, pack=pack)
        platform_name = None
        platform_error = None
        try:
            platform_name = next(
                (r["name"] for r in self._import_platform_rows()
                 if r["code"] == str(pt_code)), None)
        except Exception as exc:
            # 平台显示名只是展示信息；确认后绝不能因它失败而把已落账导入
            # 报成整体失败。保留错误摘要供调用方诊断。
            platform_error = f"{type(exc).__name__}: {exc}"
        out = {"pack": pack, "pack_id": pack_id,
               "bill_ids": confirmed.get("bill_ids") or [],
               "confirmed": confirmed.get("confirmed", True),
               "verified": bool(confirmed.get("verified")),
               "status": confirmed.get("status"),
               "format": fmt, "pt": pt_code, "platform": platform_name}
        if platform_error:
            out["platform_error"] = platform_error
        for key in ("error", "error_code", "expected_count", "actual_count",
                    "retryable"):
            if key in confirmed:
                out[key] = confirmed[key]
        return out

    def download_import_template(self):
        """获取官方 13 列导入模板（Qianji_MuBan_V10.csv）。

        优先直拉 res 静态文件（须带浏览器 UA，CDN 会拦缺省 UA）；
        拉不到时回退内置的官方模板原文（2026-12-04 实拉落档），
        列定义与官方一致。返回 {"csv_text", "source", "url",
        "columns"}；csv_text 不含 BOM，写文件时请用 utf-8-sig 编码。
        """
        try:
            text = _download_text(IMPORT_TEMPLATE_URL)
            if detect_import_csv_format(text) != "official13":
                raise QianjiError("UPSTREAM_FORMAT", "拉到的模板表头与官方 13 列不一致")
            return {"csv_text": text, "source": "live",
                    "url": IMPORT_TEMPLATE_URL,
                    "columns": list(IMPORT_TEMPLATE_COLUMNS)}
        except Exception:
            return {"csv_text": OFFICIAL_IMPORT_TEMPLATE_CSV,
                    "source": "builtin", "url": IMPORT_TEMPLATE_URL,
                    "columns": list(IMPORT_TEMPLATE_COLUMNS)}

    # ---------- 写入小件：资产统计截止月 / 个人资料 ----------
    def set_asset_statend(self, asset_id, year_month):
        """资产统计截止月（/asset/statend {did, v=YYYYMM}；第七轮实测）。

        仅隐藏资产可用（可见资产服务端回 9002）；落 extra.emonth。
        成功标准：回拉该资产 extra.emonth 等于给定月份。
        """
        ym = str(year_month)
        if len(ym) != 6 or not ym.isdigit() or not 1 <= int(ym[4:6]) <= 12:
            raise QianjiError("PARAM", "月份格式应为 YYYYMM（如 202612）")
        current = None
        for a in self.list_assets(include_hidden=True):
            if a["id"] == str(asset_id):
                current = a
                break
        if current is None:
            raise QianjiError("ASSET_NOT_FOUND", "资产不存在")
        if str(current.get("status")) != "2":
            raise QianjiError(
                "ASSET_NOT_HIDDEN",
                "statend 仅隐藏资产可用：请先隐藏该资产再设置统计截止月",
            )
        self.call("/asset/statend", {"did": str(asset_id), "v": ym})
        for a in self.list_assets(include_hidden=True):
            if a["id"] == str(asset_id):
                extra = a.get("extra")
                if isinstance(extra, str):
                    try:
                        extra = json.loads(extra)
                    except Exception:
                        extra = {}
                if isinstance(extra, dict) and str(extra.get("emonth")) == ym:
                    out = dict(a)
                    out["verified"] = True
                    return out
                raise QianjiError("WRITE_UNCONFIRMED", "设置后回拉 extra.emonth 未更新")
        raise QianjiError("WRITE_UNCONFIRMED", "设置后回拉未查到该资产")

    def update_user_profile(self, name=None, avatar=None):
        """改个人资料（/user/update {v = 只含变更字段的 JSON}；第七轮实测
        改名往返）。成功标准：/client/init 回拉 userinfo 一致。"""
        changes = {}
        if name is not None:
            changes["name"] = name
        if avatar is not None:
            changes["avatar"] = avatar
        if not changes:
            raise QianjiError("PARAM", "至少提供 name 或 avatar 其一")
        self.call("/user/update", {"v": json.dumps(changes, ensure_ascii=False)})
        user = (self.client_init().get("userinfo") or {})
        for key, value in changes.items():
            if str(user.get(key)) != str(value):
                raise QianjiError("WRITE_UNCONFIRMED", f"改资料后回拉 {key} 未更新")
        return {"updated": changes, "verified": True}

    def login_records(self):
        """登录记录（/account/loginrecords2，只读）。"""
        return self.call("/account/loginrecords2", {})

    def user_profile(self):
        """个人资料（只读，取自 /client/init 的 userinfo 与 userconfigs）。

        附带 membership：由 userinfo.vip* 字段判定的账号档位
        （free / member / unknown，见 membership_from_userinfo）。
        """
        init = self.client_init()
        user = init.get("userinfo")
        return {"user": user, "configs": init.get("userconfigs"),
                "membership": membership_from_userinfo(user)}

    def account_membership(self):
        """账号会员档位（实例内缓存）：{tier, viptype, vipstart, vipend, basis}。

        tier 为 member 才按会员口径放行会员门槛操作；free 与 unknown
        （接口字段缺失、无法判定）都按普通用户保守口径执行。
        """
        if self._membership is None:
            self._membership = self.user_profile()["membership"]
        return self._membership

    def entitlements(self):
        """权限边界表（普通用户 vs 会员）与本账号档位（只读）。

        表格内容即模块级 ENTITLEMENTS 单一事实源，与 README、接口文档
        的同名章节保持一致。
        """
        return {"membership": self.account_membership(), "limits": ENTITLEMENTS}

    def _require_member(self, feature, suspected=False):
        """前端拦截：会员功能在普通用户口径下不发任何业务请求、直接拦下。

        这是主防线（2026-12-04 口径）；服务端 8888/9002 的翻译
        （call 层）只作兜底。档位为 member 才放行；free 与 unknown
        一律按普通用户保守口径拦截。
        """
        tier = self.account_membership()["tier"]
        if tier == "member":
            return
        who = ("当前账号是普通用户" if tier == "free"
               else "当前账号档位无法从接口确认，按普通用户口径处理")
        note = "（该判断基于服务端整族拦截形态推断、疑为会员门槛）" if suspected else ""
        raise QianjiError(
            "MEMBERSHIP",
            f"「{feature}」是会员功能{note}：{who}，已在本地拦截、"
            "未向服务端发出请求；开通钱迹会员后可用")

    # ---------- 写入：批量改账/删账（billbatch） ----------
    def _check_batchable(self, bill_ids):
        """批量操作前逐笔把关：账单须存在、无退款/报销关联、非资产关联账单。"""
        pulled = self.sync_pull_all("-1")
        by_id = {b["id"]: b for b in pulled["bills"]}
        raws = []
        for bid in bill_ids:
            raw = by_id.get(str(bid))
            if raw is None:
                raise QianjiError("BILL_NOT_FOUND", f"账单不存在：{bid}")
            self._assert_own_bill(raw)
            if self._bill_has_relations(raw):
                raise QianjiError("BILL_RELATION", f"账单 {bid} 带有退款/报销关联，拒绝批量操作")
            assetid = raw.get("assetid")
            linked = assetid is not None and str(assetid) != "-1"
            if linked or int(raw.get("type", -1)) not in (0, 1, 5):
                raise QianjiError("BILL_RELATION", f"账单 {bid} 不是普通账单，拒绝批量操作")
            raws.append(raw)
        return raws

    def batch_modify_bills(self, bill_ids, category_id=None, remark=None,
                           when=None, bookid=None, tags=None, flag=None):
        """批量改账（/billbatch/modify；2026-12-03 实际请求行为 + 实测）。

        values 的键名以 App 为准：分类键是 category（不是 cateid）、时间键
        time（秒）、账本键 bookid、备注键 remark；只带要改的键。成功标准：
        回拉逐笔核对改动字段一致。

        标签（2026-12-03 第七轮实测）：values.tags = tagId 字符串数组，
        [] 清空；values.flag = int，落库为 extra.flag 字符串；位义 1=不计
        收支、2=不计预算，可叠加。
        """
        ids = [str(b) for b in bill_ids]
        if not ids:
            raise QianjiError("PARAM", "至少提供一笔账单")
        values = {}
        if category_id is not None:
            values["category"] = int(category_id)
        if remark is not None:
            values["remark"] = remark
        if when is not None:
            values["time"] = int(when)
        if bookid is not None:
            values["bookid"] = int(bookid)
        if tags is not None:
            if not isinstance(tags, (list, tuple)):
                raise QianjiError("PARAM", "tags 须为标签 ID 列表")
            self._check_tag_count([str(t) for t in tags])
            self._ensure_tag_enabled()
            values["tags"] = [str(t) for t in tags]
        if flag is not None:
            values["flag"] = int(flag)
        if not values:
            raise QianjiError("PARAM", "至少提供一项要改的内容（分类/备注/日期/账本）")
        self._check_batchable(ids)
        self.call("/billbatch/modify", {
            "billIds": json.dumps([int(b) for b in ids]),
            "values": json.dumps(values, ensure_ascii=False),
        })
        pulled = {b["id"]: b for b in self.sync_pull_all("-1")["bills"]}
        for bid in ids:
            after = pulled.get(bid)
            if after is None:
                raise QianjiError("WRITE_UNCONFIRMED", f"批量改账后回拉不到账单 {bid}")
            if category_id is not None and str(after.get("cateid")) != str(category_id):
                raise QianjiError("WRITE_UNCONFIRMED", f"账单 {bid} 的分类未改到位")
            if remark is not None and after.get("remark") != remark:
                raise QianjiError("WRITE_UNCONFIRMED", f"账单 {bid} 的备注未改到位")
            if when is not None and int(after.get("time", 0)) != int(when):
                raise QianjiError("WRITE_UNCONFIRMED", f"账单 {bid} 的日期未改到位")
            if bookid is not None and str(after.get("bookid")) != str(bookid):
                raise QianjiError("WRITE_UNCONFIRMED", f"账单 {bid} 的账本未改到位")
            if tags is not None:
                got_tags = [str(t) for t in ((after.get("extra") or {}).get("tags") or [])]
                if got_tags != [str(t) for t in tags]:
                    raise QianjiError("WRITE_UNCONFIRMED", f"账单 {bid} 的标签未改到位")
            if flag is not None and \
                    str((after.get("extra") or {}).get("flag")) != str(int(flag)):
                raise QianjiError("WRITE_UNCONFIRMED", f"账单 {bid} 的 flag 未改到位")
        return {"ids": ids, "values": values, "modified": len(ids), "verified": True}

    def batch_delete_bills(self, bill_ids):
        """批量删账（/billbatch/deletev2）。成功标准：回拉逐笔确认已消失。"""
        ids = [str(b) for b in bill_ids]
        if not ids:
            raise QianjiError("PARAM", "至少提供一笔账单")
        self._check_batchable(ids)
        self.call("/billbatch/deletev2", {
            "billIds": json.dumps([int(b) for b in ids]),
        })
        pulled = {b["id"] for b in self.sync_pull_all("-1")["bills"]}
        left = [b for b in ids if b in pulled]
        if left:
            raise QianjiError("WRITE_UNCONFIRMED", f"批量删账后仍能查到：{left}")
        return {"ids": ids, "deleted": len(ids), "verified": True}

    # ---------- 写入：资产删除 ----------
    def delete_asset(self, asset_id):
        """删除资产（/asset/delete，did 参数；2026-12-03 实际请求行为 + 实测）。
        借贷资产（含已结清、普通资产列表不可见的）也按 id 一并查找。
        成功标准：回拉资产与借贷列表均已无此资产。"""
        current = None
        for a in self.list_assets(include_hidden=True):
            if a["id"] == str(asset_id):
                current = a
                break
        if current is None:
            for d in self.list_debts():
                if d["id"] == str(asset_id):
                    current = d
                    break
        if current is None:
            raise QianjiError("ASSET_NOT_FOUND", "资产不存在")
        self.call("/asset/delete", {"did": str(asset_id)})
        for a in self.list_assets(include_hidden=True):
            if a["id"] == str(asset_id):
                raise QianjiError("WRITE_UNCONFIRMED", "删除后回拉仍能查到该资产")
        for d in self.list_debts():
            if d["id"] == str(asset_id):
                raise QianjiError("WRITE_UNCONFIRMED", "删除后回拉借贷列表仍能查到该资产")
        return {"id": str(asset_id), "name": current.get("name"),
                "deleted": True, "verified": True}

    def set_asset_hidden(self, asset_id, hidden):
        """隐藏/显示资产（/asset/visible 是开关；先查状态、已是目标态不重复触发）。"""
        def find():
            for a in self.list_assets(include_hidden=True):
                if a["id"] == str(asset_id):
                    return a
            return None

        current = find()
        if current is None:
            raise QianjiError("ASSET_NOT_FOUND", "资产不存在")
        is_hidden = str(current.get("status")) == "2"
        if is_hidden == bool(hidden):
            return {"id": str(asset_id), "hidden": is_hidden, "verified": True}
        self.call("/asset/visible", {"did": str(asset_id)})
        after = find()
        if after is None or (str(after.get("status")) == "2") != bool(hidden):
            raise QianjiError("WRITE_UNCONFIRMED", "资产可见状态未切换到位")
        return {"id": str(asset_id), "hidden": bool(hidden), "verified": True}

    # ---------- 只读：存钱计划 / 周期记账 / 分期 ----------
    def list_saving_plans(self):
        """存钱计划列表（/saving/list，只读）。"""
        data = self.call("/saving/list", {})
        return require_list(data, "list")

    def _paged_list(self, path, extra=None, paged=True):
        """分页列表拉取。服务端部分端点忽略 page 参数、每页回同一批
        数据（2026-12-05 实测 /repeat_task/list），故按 id 去重、
        整页无新 id 即停，避免同一行重复多份、也避免打满 50 页
        放大频控风险。无 id 的行按整行指纹去重。

        paged=False 时只发一发不带 page 的请求：/installment/list
        对 page 参数不是忽略而是直接改变结果集（2026-12-06 受控
        实测：同 did 带 page=1 回空、不带回计划），这类端点必须
        单发查询，不能走分页注入。
        """
        if not paged:
            data = self.call(path, dict(extra) if extra else {})
            return require_list(data, "list")
        rows = []
        seen = set()
        for page in range(1, 51):
            body = {"page": str(page)}
            if extra:
                body.update(extra)
            data = self.call(path, body)
            batch = require_list(data, "list")
            if not batch:
                break
            fresh = []
            for row in batch:
                if isinstance(row, dict) and row.get("id") is not None:
                    key = str(row.get("id"))
                else:
                    key = json.dumps(row, sort_keys=True, ensure_ascii=False)
                if key not in seen:
                    seen.add(key)
                    fresh.append(row)
            rows.extend(fresh)
            if not fresh:
                break
        else:
            raise QianjiError(
                "PAGINATION_LIMIT",
                f"{path} 第 50 页仍有新数据，已中止以免返回不完整列表",
                path=path, page=50, returned=len(rows))
        return rows

    def list_repeat_tasks(self):
        """周期记账任务列表（/repeat_task/list，只读）。"""
        return self._paged_list("/repeat_task/list")

    def list_installments(self):
        """分期计划列表（/installment/list，只读）。

        口径（2026-12-05 实测纠正）：服务端按**资产 id** 返回计划
        （did=某信用卡资产 id 时回该卡的计划），did="-1" 恒为空。
        故遍历全部信用卡资产（type=2）逐个查询后按计划 id 合并去重。
        查询必须不带 page：该端点带 page=1 直接回空（2026-12-06
        受控实测），故走 _paged_list 的 paged=False 单发模式。
        """
        rows = []
        seen = set()
        for asset in self.list_assets(include_hidden=True):
            if str(asset.get("type")) != "2":
                continue
            for row in self._paged_list("/installment/list",
                                        {"did": str(asset.get("id"))},
                                        paged=False):
                key = str(row.get("id")) if isinstance(row, dict) else None
                if key is not None:
                    if key in seen:
                        continue
                    seen.add(key)
                rows.append(row)
        return rows

    # ---------- 标签（全套） ----------
    def _ensure_tag_enabled(self):
        """使用标签功能时自动开启账号标签开关（tagon）。

        开关在账号配置 userconfigs.tagon（经 /client/init 回拉）。与报销
        的一次性迁移 upgradev2 不同，tagon 只是普通用户开关、可开可关、
        无不可逆风险；2026-12-03 决策：写标签 / 给账单挂标签时自动
        开启、不再加确认门槛。已开启直接返回；未开启调
        /user/updateconfig 置 1 并回拉确认，回拉仍不是 1 报
        WRITE_UNCONFIRMED。结果在实例内缓存，避免每次都拉 init。
        纯读操作不调用本方法，避免只读产生写副作用。
        """
        if self._tagon_on:
            return
        configs = self.user_profile().get("configs") or {}
        if str(configs.get("tagon")) != "1" and self.dry_run:
            # dry-run：标签开关是前置写，不拦在这里，记一笔说明后继续
            # 走到真正的账单载荷，方便用户看到完整提交内容。
            self.dry_run_notes.append(
                "提交前会先调用 /user/updateconfig 开启账号标签开关（tagon=1）")
            self._tagon_on = True
            return
        if str(configs.get("tagon")) != "1":
            self.call("/user/updateconfig", {"v": json.dumps({"tagon": 1})})
            configs = self.user_profile().get("configs") or {}
            if str(configs.get("tagon")) != "1":
                raise QianjiError(
                    "WRITE_UNCONFIRMED", "标签开关开启后回拉 tagon 未变为 1")
        self._tagon_on = True

    def list_tags(self):
        """标签组列表，每组带其 tags（/tag/list）。"""
        data = self.call("/tag/list", {})
        return require_list(data, "list")

    def _find_tag(self, tag_id):
        for group in self.list_tags():
            for tag in group.get("tags") or []:
                if str(tag.get("id")) == str(tag_id):
                    return group, tag
        return None, None

    @staticmethod
    def _tag_group_name_matches(stored, submitted):
        """标签组名核验：服务端把组名截断到 10 个字符存储
        （2026-12-06 实测），故存储名等于提交名、或等于提交名的
        前 10 字（提交名更长时）都算一致。"""
        if stored == submitted:
            return True
        return len(submitted) > 10 and stored == submitted[:10]

    def create_tag_group(self, name):
        """新建标签组（/tag/submitgroup：v = 组名纯字符串，传 JSON 会被当作组名存下）。

        服务端把组名截断到 10 字存储：提交更长的名字时返回行带
        name_truncated=True、name 为截断后的实际存储名。
        """
        self._ensure_tag_enabled()
        data = self.call("/tag/submitgroup", {"v": name})
        if not isinstance(data, dict) or data.get("id") is None:
            raise QianjiError("WRITE_UNCONFIRMED", "上游未返回标签组对象，写入未确认")
        gid = str(data["id"])
        for group in self.list_tags():
            if str(group.get("id")) == gid and \
                    self._tag_group_name_matches(group.get("name"), name):
                row = dict(group)
                if group.get("name") != name:
                    row["name_truncated"] = True
                row["verified"] = True
                return row
        raise QianjiError(
            "WRITE_UNCONFIRMED",
            f"上游接受了提交（标签组 id={gid}），但回拉未查到该标签组或组名不一致")

    def update_tag_group(self, group_id, name):
        """改标签组名（submitgroup 带 did；组名同样受服务端 10 字截断）。"""
        self._ensure_tag_enabled()
        self.call("/tag/submitgroup", {"did": str(group_id), "v": name})
        for group in self.list_tags():
            if str(group.get("id")) == str(group_id):
                if not self._tag_group_name_matches(group.get("name"), name):
                    raise QianjiError("WRITE_UNCONFIRMED", "标签组改名后回拉不一致")
                row = dict(group)
                if group.get("name") != name:
                    row["name_truncated"] = True
                row["verified"] = True
                return row
        raise QianjiError("WRITE_UNCONFIRMED", "回拉未查到该标签组")

    def delete_tag_group(self, group_id):
        """删除标签组（/tag/deletegroup，did 参数）。"""
        self._ensure_tag_enabled()
        self.call("/tag/deletegroup", {"did": str(group_id)})
        for group in self.list_tags():
            if str(group.get("id")) == str(group_id):
                raise QianjiError("WRITE_UNCONFIRMED", "删除后回拉仍能查到该标签组")
        return {"id": str(group_id), "deleted": True, "verified": True}

    def tag_count(self):
        """当前账号标签总数（/tag/list 全组计数，含已归档——归档标签
        仍在列表中占位；上限口径与实测的超限事故一致）。"""
        return sum(len(g.get("tags") or []) for g in self.list_tags())

    def _check_tag_total_limit(self):
        """权限边界：普通用户标签总数上限 FREE_TAG_LIMIT 个（实证）。

        2026-12-03 探针把测试账号标签堆到 7 个后，App 标签页直接
        空白——超限不是服务端报错、是把账号数据弄脏。因此普通用户
        口径下在提交前先计数拦截，绝不先提交再说。会员档位下放行
        （会员上限未验），提交后仍有回拉核验。
        """
        if self.account_membership()["tier"] == "member":
            return
        total = self.tag_count()
        if total >= FREE_TAG_LIMIT:
            raise QianjiError(
                "TAG_LIMIT",
                f"普通用户标签上限 {FREE_TAG_LIMIT} 个，当前已有 {total} 个："
                "再建会让 App 标签页异常（超限后标签页空白，2026-12-03 实测），"
                "已在提交前拦截；请先删除不用的标签（会员上限未验）")

    def create_tag(self, name, group_id, color="#3B82F6"):
        """新建标签（/tag/submittag：v = JSON{groupid, name, color}）。

        普通用户口径下先过标签总数上限拦截（_check_tag_total_limit），
        再自动开启标签开关、提交并回拉核验。
        """
        self._check_tag_total_limit()
        self._ensure_tag_enabled()
        payload = json.dumps(
            {"groupid": str(group_id), "name": name, "color": color},
            ensure_ascii=False)
        data = self.call("/tag/submittag", {"v": payload})
        if not isinstance(data, dict) or data.get("id") is None:
            raise QianjiError("WRITE_UNCONFIRMED", "上游未返回标签对象，写入未确认")
        _g, tag = self._find_tag(str(data["id"]))
        if tag is None or tag.get("name") != name \
                or tag.get("color") != color \
                or str(_g.get("id")) != str(group_id):
            raise QianjiError(
                "WRITE_UNCONFIRMED",
                "上游接受了提交，但回拉标签的 name/color/groupid 与提交不一致")
        row = dict(tag)
        row["verified"] = True
        return row

    def update_tag(self, tag_id, name=None, color=None, group_id=None):
        """改标签（submittag 带 did，未给的字段保持原值）。"""
        group, tag = self._find_tag(tag_id)
        if tag is None:
            raise QianjiError("TAG", "标签不存在")
        self._ensure_tag_enabled()
        expected_name = name if name is not None else tag.get("name")
        expected_color = color if color is not None else tag.get("color")
        expected_group = str(group_id) if group_id is not None else str(group.get("id"))
        payload = json.dumps({
            "groupid": expected_group,
            "name": expected_name,
            "color": expected_color,
        }, ensure_ascii=False)
        self.call("/tag/submittag", {"did": str(tag_id), "v": payload})
        group_after, after = self._find_tag(tag_id)
        problems = []
        if after is None or group_after is None:
            problems.append("回拉未找到该标签")
        else:
            if after.get("name") != expected_name:
                problems.append(f"name 回拉 {after.get('name')} ≠ 提交 {expected_name}")
            if after.get("color") != expected_color:
                problems.append(f"color 回拉 {after.get('color')} ≠ 提交 {expected_color}")
            if str(group_after.get("id")) != expected_group:
                problems.append(
                    f"groupid 回拉 {group_after.get('id')} ≠ 提交 {expected_group}")
        if problems:
            raise QianjiError(
                "WRITE_UNCONFIRMED", "标签修改后回拉不一致：" + "；".join(problems))
        row = dict(after)
        row["verified"] = True
        return row

    def delete_tag(self, tag_id):
        """删除标签（/tag/deletetag，did 参数）。"""
        self._ensure_tag_enabled()
        self.call("/tag/deletetag", {"did": str(tag_id)})
        _g, tag = self._find_tag(tag_id)
        if tag is not None:
            raise QianjiError("WRITE_UNCONFIRMED", "删除后回拉仍能查到该标签")
        return {"id": str(tag_id), "deleted": True, "verified": True}

    def archive_tag(self, tag_id):
        """归档标签（/tag/archivetag，did 参数）。

        实测口径（2026-12-03）：该端点是开关——归档后标签仍在 /tag/list
        中，status 由 "1"（启用）变 "2"（归档），再调一次会切回启用。
        本方法先查状态：已归档则直接返回，不重复触发开关。
        """
        _g, tag = self._find_tag(tag_id)
        if tag is None:
            raise QianjiError("TAG", "标签不存在")
        self._ensure_tag_enabled()
        if str(tag.get("status")) == "2":
            return {"id": str(tag_id), "archived": True, "verified": True}
        self.call("/tag/archivetag", {"did": str(tag_id)})
        _g, after = self._find_tag(tag_id)
        if after is None:
            raise QianjiError("WRITE_UNCONFIRMED", "归档后回拉不到该标签")
        if str(after.get("status")) != "2":
            raise QianjiError("WRITE_UNCONFIRMED", "归档后标签状态未变为已归档")
        return {"id": str(tag_id), "archived": True, "verified": True}

    # ---------- 写入：退款与报销 ----------
    @staticmethod
    def _validate_money(money):
        from decimal import Decimal, InvalidOperation

        try:
            amount = Decimal(str(money))
        except InvalidOperation:
            raise QianjiError("MONEY", "金额无效")
        if amount <= 0 or amount > Decimal("999999999.99") or \
                amount != amount.quantize(Decimal("0.01")):
            raise QianjiError("MONEY", "金额必须大于 0、最多两位小数")
        return amount

    def _refund_children(self, source_id, rfds):
        """原账单的全部退款子账单（type=20，refundsid=原账单）：增量窗口优先，
        父账 rfds 里记的子账单不在窗口内时再全量。"""
        window = self._window_pull(self.FIND_BILL_WINDOW_SECONDS)
        deleted = {str(d) for d in window["deletes"]}
        rows = {str(r.get("id")): r for r in window["changes"]
                if str(r.get("id")) not in deleted}
        if any(str(k) not in rows for k in (rfds or {})):
            rows = {str(r.get("id")): r for r in self.sync_pull_raw("-1")["bills"]}
        children = []
        for rid, r in rows.items():
            extra = r.get("extra") if isinstance(r.get("extra"), dict) else {}
            if str(r.get("type")) == "20" and str(extra.get("refundsid")) == source_id:
                children.append(r)
        return children

    def _refund_plan(self, source, sv, dest, assets, account_amount=None,
                     estimate=False, base_money=None, exclude_id=None, hint=None):
        """退款金额规划（新建/修改共用）。

        sv：原消费币种退款额；dest：到账资产 ID（-1 = 不关联）；exclude_id：
        修改既有退款时排除其自身的已退额；hint：{"tv","bv"} 修改时按原退款
        的历史比例缩放得到的缺省值（同一到账资产且未给 account_amount 时用）。
        """
        from decimal import Decimal

        base = self.base_currency()
        source_id = str(source.get("id"))
        extra = source.get("extra") if isinstance(source.get("extra"), dict) else {}
        source_curr = extra.get("curr") if isinstance(extra.get("curr"), dict) else None
        source_asset = str(source.get("assetid", "-1"))
        source_asset_cur = (self.asset_currency(source_asset, assets)
                            if source_asset in assets else None)
        original = str(source_curr.get("ss")) if source_curr else (source_asset_cur or base)
        total = (Decimal(str(source_curr.get("sv"))) if source_curr
                 else Decimal(str(source.get("money"))))
        rfds = extra.get("rfds") if isinstance(extra.get("rfds"), dict) else {}
        refunded = Decimal("0")
        for child in self._refund_children(source_id, rfds):
            if exclude_id is not None and str(child.get("id")) == str(exclude_id):
                continue
            cextra = child.get("extra") if isinstance(child.get("extra"), dict) else {}
            ccurr = cextra.get("curr") if isinstance(cextra.get("curr"), dict) else None
            refunded += Decimal(str(ccurr.get("sv") if ccurr else child.get("money")))
        if sv + refunded > total:
            raise QianjiError(
                "REFUND_AMOUNT",
                f"退款金额超过剩余可退（原支出 {format(total, 'f')} {original}，"
                f"其他退款已退 {format(refunded, 'f')} {original}）")
        if dest != "-1" and dest not in assets:
            raise QianjiError("ASSET_NOT_FOUND", f"到账资产不存在：{dest}")
        dest_cur = self.asset_currency(dest, assets) if dest != "-1" else base
        acct = None if account_amount in (None, "") else self._validate_money(account_amount)
        hint = hint or {}
        estimated = []
        if original == dest_cur:
            if acct is not None and acct != sv:
                raise QianjiError("CURRENCY", "原币与到账资产同币种时 --account-amount 必须等于 --money")
            tv = sv
        elif acct is not None:
            tv = acct
        elif hint.get("tv") is not None:
            tv = Decimal(str(hint["tv"]))
        elif estimate:
            tv = self.fx_convert(sv, original, dest_cur)
            estimated.append("tv")
        else:
            raise QianjiError(
                "ACCOUNT_AMOUNT_REQUIRED",
                f"原消费币种 {original} → 到账资产 {dest_cur}：请用 --account-amount 给出到账实际金额，"
                "或加 --estimate 按汇率估算")
        if tv <= 0:
            raise QianjiError(
                "ACCOUNT_AMOUNT_REQUIRED",
                "按原比例换算后的到账金额为 0，请用 --account-amount 给出到账实际金额")
        currency = None
        if original != base or dest_cur != base:
            if dest_cur == base:
                bv = tv
            elif original == base:
                bv = sv
            elif base_money not in (None, ""):
                bv = self._validate_money(base_money)
            elif hint.get("bv") is not None:
                bv = Decimal(str(hint["bv"]))
            else:
                bv = self.fx_convert(sv, original, base)
                estimated.append("bv")
            currency = {"ss": original, "sv": sv, "ts": dest_cur, "tv": tv,
                        "bs": base, "bv": bv}
        return {"original": original, "total": total, "refunded_others": refunded,
                "dest": dest, "dest_cur": dest_cur, "tv": tv, "currency": currency,
                "estimated": estimated, "rfds_before": {str(k) for k in rfds}}

    @staticmethod
    def _refund_inner(plan, ts, remark, billid=None, tags=None, force_asset=False):
        inner = "{"
        if billid is not None:
            inner += '"billid":%s,' % int(billid)
        inner += '"money":%s,"time":%d' % (format(plan["tv"], "f"), int(ts))
        if remark:
            inner += ',"remark":' + json.dumps(remark, ensure_ascii=False)
        if (force_asset or plan["currency"] is not None) and plan["dest"] != "-1":
            inner += ',"assetid":%s' % int(plan["dest"])
        if tags:
            inner += ',"tags":' + json.dumps([str(t) for t in tags], ensure_ascii=False)
        if plan["currency"] is not None:
            inner += ',"currency":' + QianjiClient.curr_json(plan["currency"])
        return inner + "}"

    def _refund_result(self, child, source_id, plan, sv, rows):
        child_id = child["id"]
        parent = next((r for r in rows if str(r.get("id")) == source_id), None)
        parent_rfds = ((parent or {}).get("extra") or {}).get("rfds") if parent else None
        currency = plan["currency"]
        return {
            "id": child_id, "source_id": source_id, "money": child["money"],
            "type": 20, "remark": child.get("remark", ""), "time": child.get("time", 0),
            "to_asset": plan["dest"], "original_currency": plan["original"],
            "original_amount": format(sv, "f"), "account_currency": plan["dest_cur"],
            "account_amount": format(plan["tv"], "f"),
            "currency": ({k: (v if isinstance(v, str) else format(v, "f"))
                          for k, v in currency.items()} if currency else None),
            "estimated": bool(plan["estimated"]), "estimated_fields": plan["estimated"],
            "parent_rfds_linked": (child_id in {str(k) for k in parent_rfds}
                                   if isinstance(parent_rfds, dict) else None),
            "parent_rfds_value": (parent_rfds.get(child_id) if isinstance(parent_rfds, dict)
                                  else None),
            "verified": True,
        }

    def create_refund(self, source_id, money, remark=None, when=None,
                      to_asset=None, account_amount=None, estimate=False,
                      base_money=None):
        """对一笔普通支出退款（/bill/refund2）：可部分退，累计不超过原支出。

        多币种（参考 Nevery-qiao/qianji-agent，MIT）：money 是原消费币种的退款额
        （curr.sv；累计可退按原币判断）；到账资产缺省为原账资产，account_amount 为
        到账资产币种实际金额（与原币不同币种时必须给，或 estimate=True 按汇率估算）。
        需要时 v 带 currency={ss,sv,ts,tv,bs,bv}，v.money = 到账实际金额。
        成功标准：回拉到新的 type=20 退款账单（money/curr 一致、关联原账单），
        到账资产余额 +到账金额（可确定时精确核验）。
        """
        from decimal import Decimal

        amount = self._validate_money(money)
        source_id = str(source_id)
        raw = self._find_raw_bill(source_id)
        self._assert_own_bill(raw)
        if int(raw.get("type", -1)) != 0:
            raise QianjiError("REFUND_TYPE", "只能对普通支出账单退款")
        assets = self._asset_index(fresh=not self.dry_run)
        dest = str(to_asset) if to_asset not in (None, "") else str(raw.get("assetid", "-1"))
        plan = self._refund_plan(raw, amount, dest, assets, account_amount=account_amount,
                                 estimate=estimate, base_money=base_money)
        ts = int(when) if when is not None else int(time.time())
        # 服务端不会把到账资产默认为原账资产：不带 assetid 时退款行 assetid=-1、不入任何账户
        # （2026-12-13 实测），所以有到账资产时总是显式提交。
        inner = self._refund_inner(plan, ts, remark, force_asset=True)
        self.call("/bill/refund2", {"did": source_id, "v": inner})
        tv = plan["tv"]
        window = self._window_pull(self.VERIFY_WINDOW_SECONDS)
        rows = list(window["changes"])
        child = None
        for attempt in range(2):
            for b in rows:
                bextra = b.get("extra") if isinstance(b.get("extra"), dict) else {}
                if str(b.get("type")) == "20" and str(bextra.get("refundsid")) == source_id \
                        and str(b.get("id")) not in plan["rfds_before"] \
                        and Decimal(str(b.get("money"))) == tv:
                    child = b
            if child is not None or attempt:
                break
            rows = self.sync_pull_raw("-1")["bills"]
        if child is None:
            raise QianjiError("WRITE_UNCONFIRMED", "退款已提交，但回拉未查到退款账单，请核查后再重试")
        child = normalize_bill(child)
        if plan["currency"] is not None:
            issues = self.curr_problems((child.get("extra") or {}).get("curr"), plan["currency"])
            if issues:
                raise QianjiError(
                    "WRITE_UNCONFIRMED", "退款已落账，但回拉的币种金额与提交不一致：" + "；".join(issues),
                    accepted_ids=[child["id"]], retryable=False)
        result = self._refund_result(child, source_id, plan, amount, rows)
        if str(child.get("assetid", "-1")) != dest:
            raise QianjiError(
                "WRITE_UNCONFIRMED",
                f"退款已落账，但到账资产为 {child.get('assetid')}（预期 {dest}），请核查",
                accepted_ids=[child["id"]], retryable=False)
        if dest != "-1":
            checks = self._check_balances(
                # 到账资产按 currency.tv（= v.money）入账；2026-12-13 跨币种实测通过
                assets, {dest: {"delta": tv, "reasons": [], "tentative": False}},
                accepted_ids=[child["id"]])
            result["balance_checks"] = checks
            result["balance_verified"] = all(c["verified"] for c in checks)
        return result

    def _load_refund(self, refund_id):
        refund = self._find_raw_bill(str(refund_id), live=True)
        self._assert_own_bill(refund)
        extra = refund.get("extra") if isinstance(refund.get("extra"), dict) else {}
        if str(refund.get("type")) != "20" or not extra.get("refundsid"):
            raise QianjiError("REFUND_TYPE", "只能对退款账单（type=20，带 refundsid）操作")
        source_id = str(extra.get("refundsid"))
        source = self._find_raw_bill(source_id, live=True)
        self._assert_own_bill(source)
        return refund, source

    def refund_edit(self, refund_id, money=None, to_asset=None, account_amount=None,
                    estimate=False, base_money=None, when=None, remark=None):
        """修改既有退款：/bill/refund2（did=原账单）且 v 带 billid=退款 ID。

        money 为原消费币种退款额（缺省沿用原退款）；累计可退按原币校验并排除
        本退款自身；同一到账资产且未给 account_amount 时，到账金额按原退款比例缩放。
        核验：退款行 money/time/assetid/remark/curr、父账 rfds 仍关联，新旧到账资产余额。
        """
        from decimal import Decimal

        refund_id = str(refund_id)
        refund, source = self._load_refund(refund_id)
        self.audit_before.append(dict(refund))
        source_id = str(source.get("id"))
        rextra = refund.get("extra") if isinstance(refund.get("extra"), dict) else {}
        rcurr = rextra.get("curr") if isinstance(rextra.get("curr"), dict) else None
        old_sv = Decimal(str(rcurr.get("sv") if rcurr else refund.get("money")))
        old_money = Decimal(str(refund.get("money")))
        sv = self._validate_money(money) if money not in (None, "") else old_sv
        old_dest = str(refund.get("assetid", "-1"))
        dest = str(to_asset) if to_asset not in (None, "") else old_dest
        assets = self._asset_index(fresh=not self.dry_run)
        hint = {}
        if dest == old_dest and account_amount in (None, ""):
            hint["tv"] = self.fx_rescale(old_money, old_sv, sv)
            if rcurr and rcurr.get("bv") is not None:
                hint["bv"] = self.fx_rescale(rcurr["bv"], old_sv, sv)
        plan = self._refund_plan(source, sv, dest, assets, account_amount=account_amount,
                                 estimate=estimate, base_money=base_money,
                                 exclude_id=refund_id, hint=hint)
        ts = int(when) if when is not None else int(refund.get("time"))
        text = remark if remark is not None else str(refund.get("remark") or "")
        tags = [str(t) for t in (rextra.get("tags") or [])]
        inner = self._refund_inner(plan, ts, text, billid=refund_id, tags=tags,
                                   force_asset=True)
        self.call("/bill/refund2", {"did": source_id, "v": inner})
        found, deleted = self._verify_pull([refund_id], [str(refund.get("bookid"))],
                                           optional=[source_id])
        child = found.get(refund_id)
        if child is None:
            raise QianjiError("WRITE_UNCONFIRMED", "退款修改已提交，但回拉未查到该退款，请核查",
                              accepted_ids=[refund_id], retryable=False)
        problems = []
        if Decimal(str(child.get("money"))) != plan["tv"]:
            problems.append(f"money {child.get('money')} ≠ {format(plan['tv'], 'f')}")
        if str(child.get("time")) != str(ts):
            problems.append("time 未生效")
        if str(child.get("assetid", "-1")) != dest:
            problems.append(f"assetid {child.get('assetid')} ≠ {dest}")
        if str(child.get("remark") or "") != text:
            problems.append("备注未生效")
        if str((child.get("extra") or {}).get("refundsid")) != source_id:
            problems.append("退款与原账单的关联变化")
        if plan["currency"] is not None:
            problems += self.curr_problems((child.get("extra") or {}).get("curr"),
                                           plan["currency"])
        if problems:
            raise QianjiError("WRITE_UNCONFIRMED", "退款修改已提交，但回拉不一致（不要重试）："
                              + "；".join(problems), accepted_ids=[refund_id], retryable=False)
        parent = found.get(source_id)
        rows = [parent] if parent is not None else []
        result = self._refund_result(child, source_id, plan, sv, rows)
        result["previous"] = {"money": format(old_money, "f"), "asset": old_dest,
                              "original_amount": format(old_sv, "f")}
        expectations = {}
        for aid, delta, soft in ((old_dest, -old_money, False),
                                 (dest, plan["tv"], False)):
            if aid == "-1":
                continue
            slot = expectations.setdefault(aid, {"delta": Decimal("0"), "reasons": [],
                                                 "tentative": False})
            slot["delta"] += delta
            slot["tentative"] = slot["tentative"] or soft
        expectations = {k: v for k, v in expectations.items() if v["delta"] != 0}
        if expectations:
            checks = self._check_balances(assets, expectations, accepted_ids=[refund_id])
            result["balance_checks"] = checks
            result["balance_verified"] = all(c["verified"] for c in checks)
        return result

    def refund_delete(self, refund_id):
        """删除一条退款（syncall dellist），核验退款行消失、父账 rfds 是否移除该退款、
        到账资产余额回滚。父账 rfds 是否由服务端同步清理尚未在真实账号确认，
        结果里以 parent_rfds_cleaned 如实报告。"""
        from decimal import Decimal

        refund_id = str(refund_id)
        refund, source = self._load_refund(refund_id)
        self.audit_before.append(dict(refund))
        self.audit_before.append(dict(source))
        source_id = str(source.get("id"))
        sextra = source.get("extra") if isinstance(source.get("extra"), dict) else {}
        rfds_before = sextra.get("rfds") if isinstance(sextra.get("rfds"), dict) else {}
        dest = str(refund.get("assetid", "-1"))
        assets = self._asset_index(fresh=not self.dry_run) if dest != "-1" else None
        money = Decimal(str(refund.get("money")))
        data = self.call("/bill/syncall", {"v": f'{{"bills":{{"dellist":[{refund_id}]}}}}'})
        self._check_sync_result(data, "del_ids", refund_id)
        # 父账作为可选项：近 1 小时没被修改就不在增量里，此时 rfds 必然未变。
        found, _deleted = self._verify_pull([refund_id], [str(source.get("bookid"))],
                                            optional=[source_id])
        if refund_id in found:
            raise QianjiError("WRITE_UNCONFIRMED", "上游接受了删除，但回拉仍能查到这笔退款，请核查",
                              accepted_ids=[refund_id], retryable=False)
        parent = found.get(source_id)
        if parent is None:
            parent = normalize_bill(source)  # 未被修改：沿用删除前的原账单
        prfds = ((parent or {}).get("extra") or {}).get("rfds") if parent else None
        cleaned = None
        if parent is not None:
            cleaned = refund_id not in {str(k) for k in (prfds or {})} \
                if isinstance(prfds, dict) or prfds in (None, "", []) else None
        others_kept = None
        if isinstance(prfds, dict) or prfds in (None, "", []):
            others_kept = {str(k) for k in rfds_before if str(k) != refund_id} <= \
                {str(k) for k in (prfds or {})}
        result = {
            "id": refund_id, "source_id": source_id, "money": format(money, "f"),
            "to_asset": dest, "deleted": True, "verified": True,
            "parent_rfds_had_refund": refund_id in {str(k) for k in rfds_before},
            "parent_rfds_cleaned": cleaned, "other_refunds_kept": others_kept,
        }
        if cleaned is False:
            result["warning"] = ("退款已删除，但原账单 extra.rfds 仍记录该退款（服务端未同步清理），"
                                 "原账单可退额可能被占用，请在 App 里核对")
        if assets is not None:
            try:
                checks = self._check_balances(assets, {dest: {
                    "delta": -money, "reasons": [], "tentative": False}},
                    accepted_ids=[refund_id])
            except QianjiError as exc:
                checks = list((exc.details or {}).get("balance_checks") or [])
            result["balance_checks"] = checks
            result["balance_verified"] = bool(checks) and all(c["verified"] for c in checks)
        return result

    def upgrade_reimbursement(self):
        """一次性账号迁移：启用新版报销（/baoxiao/upgradev2）。

        账号级不可逆迁移，只应在用户明确要求时调用；成功标志是上游返回 v=1。
        """
        data = self.call("/baoxiao/upgradev2", {})
        value = data.get("v") if isinstance(data, dict) else data
        if str(value) != "1":
            raise QianjiError("UPGRADE_FAILED", f"新版报销迁移未成功（上游返回 {data!r}）")
        return {"upgraded": True}

    def reimburse(self, source_id, money, remark=None, when=None):
        """报销一笔待报销支出（/baoxiao/baoxiao）：报销额不超过原账单。

        成功标准：回拉后原账单 extra.bxs 出现报销关系。
        """
        from decimal import Decimal

        amount = self._validate_money(money)
        source_id = str(source_id)
        raw = self._find_raw_bill(source_id)
        self._assert_own_bill(raw)
        if int(raw.get("type", -1)) != 5:
            raise QianjiError("REIMBURSE_TYPE", "只能对待报销（type=5）账单报销")
        if self._bill_has_relations(raw):
            raise QianjiError("REIMBURSE_RELATION", "该账单已有退款或报销关系，暂不支持追加报销")
        if amount > Decimal(str(raw.get("money"))):
            raise QianjiError("REIMBURSE_AMOUNT", "报销金额不能超过原账单金额")
        ts = int(when) if when is not None else int(time.time())
        v = '{"%s":{"money":%s}}' % (source_id, format(amount, "f"))
        try:
            self.call("/baoxiao/baoxiao", {"v": v, "bxtime": str(ts), "remark": remark or ""})
        except QianjiError as e:
            if "公测" in e.message or "升级" in e.message:
                raise QianjiError(
                    "REIMBURSE_UPGRADE_REQUIRED",
                    "该账号尚未启用新版报销（一次性账号迁移）。确认后运行 "
                    "qianji upgrade-reimbursement 再重试",
                ) from e
            raise
        after_raw = self._find_raw_bill(source_id)
        extra = after_raw.get("extra") or {}
        if isinstance(extra, dict) and extra.get("bxs"):
            return {
                "id": source_id, "money": format(amount, "f"),
                "reimbursed": True, "verified": True,
            }
        raise QianjiError("WRITE_UNCONFIRMED", "报销已提交，但回拉未见报销关系，请核查后再重试")

    def cancel_reimburse(self, source_id):
        """取消一笔待报销账单的报销关系（/baoxiao/cancelbaoxiao）。"""
        source_id = str(source_id)
        raw = self._find_raw_bill(source_id)
        self._assert_own_bill(raw)
        extra = raw.get("extra") or {}
        if int(raw.get("type", -1)) != 5 or not (isinstance(extra, dict) and extra.get("bxs")):
            raise QianjiError("REIMBURSE_RELATION", "该账单没有可取消的报销关系")
        self.call("/baoxiao/cancelbaoxiao", {"v": f"[{source_id}]"})
        after_raw = self._find_raw_bill(source_id)
        extra2 = after_raw.get("extra") or {}
        if isinstance(extra2, dict) and extra2.get("bxs"):
            raise QianjiError("WRITE_UNCONFIRMED", "取消报销已提交，但回拉仍见报销关系，请核查")
        return {"id": source_id, "cancelled": True, "verified": True}

    def resolve_category(self, bookid, category, bill_type):
        """在目标账本（含全局分类）里按 ID 或精确名称找分类，并校验收支类型。

        数据源须合并两处：同步拉取只带账单实际引用过的分类（测试账号实测
        只有「其它」收支各一），全量目录在 /category/listv2（含子分类展开）；
        只查拉取快照会把从未用过的分类误报为不存在。
        """
        # 只用分类目录（/category/listv2，含子分类展开），不再全量拉账单：
        # 账单同步只带被引用过的分类子集，目录本身才是全集；同名多个即报歧义。
        want_type = 1 if bill_type == 1 else 0
        pool = self._all_categories()
        cands = [
            c for c in pool
            if str(c.get("bookid")) in (str(bookid), "-1")
            and int(str(c.get("type"))) == want_type
        ]
        for c in cands:
            if str(c.get("id")) == str(category):
                return c
        name_matches = [c for c in cands if c.get("name") == category]
        if len(name_matches) == 1:
            return name_matches[0]
        if len(name_matches) > 1:
            candidates = "；".join(
                f"id={c.get('id')}, name={c.get('name')}"
                for c in name_matches)
            raise QianjiError(
                "CATEGORY_AMBIGUOUS",
                f"分类名称「{category}」存在多个候选：{candidates}；"
                "请改用分类 ID")
        kind = "收入" if bill_type == 1 else "支出"
        raise QianjiError(
            "CATEGORY", f"在该账本找不到{kind}分类「{category}」，请先用 categories 查看可用分类"
        )

    @staticmethod
    def _budget_period(kind, year, month):
        """预算周期编码：返回 (flts, type, typeinfo)。

        type（Budget 实体口径）：1 月 / 2 年 / 3 区间（本工具只开放
        月与年）；typeinfo 与 flts 的值同形（月 "2027,1"、年 "2027"）。
        """
        if kind == "month":
            if year is None or month is None:
                raise QianjiError("PERIOD", "月预算需要 year 与 month")
            info = f"{int(year)},{int(month)}"
            return json.dumps({"month": info}), 1, info
        if kind == "year":
            if year is None:
                raise QianjiError("PERIOD", "年预算需要 year")
            info = str(int(year))
            return json.dumps({"year": info}), 2, info
        raise QianjiError("PERIOD", "kind 只支持 month / year")

    def _budget_raw_rows(self, bookid, flts):
        """预算原始行（/budget/list，不做归一化）：写操作的全量集合来源。"""
        data = self.call("/budget/list", {"bookid": str(bookid), "flts": flts})
        return require_list(data, "list")

    @classmethod
    @contextmanager
    def _budget_scope_lock(cls, bookid, flts):
        """Serialize full budget replacements across threads and local processes."""
        key = (str(bookid), str(flts))
        with cls._budget_scope_locks_guard:
            lock = cls._budget_scope_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                cls._budget_scope_locks[key] = lock
        with lock:
            if fcntl is None:
                yield
                return
            lock_dir = os.path.join(tempfile.gettempdir(), "qianji-cli-budget-locks")
            os.makedirs(lock_dir, mode=0o700, exist_ok=True)
            lock_name = hashlib.sha256(
                (str(bookid) + "\0" + str(flts)).encode("utf-8")
            ).hexdigest() + ".lock"
            lock_path = os.path.join(lock_dir, lock_name)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    @staticmethod
    def _budget_snapshot(rows):
        """预算范围快照：用于提交前检测读后写之间的并发变化。"""
        return json.dumps(rows, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"))

    @staticmethod
    def _budget_api_row(row):
        """Budget.toAPIJson() 口径：Gson 树去掉 category 与 createtime
        两键，其余字段（含 budgetid/used/count）原样透传。"""
        return {k: v for k, v in row.items()
                if k not in ("category", "createtime")}

    @staticmethod
    def _budget_target(rows, cateid):
        """在预算集合里定位目标行：cateid=None 为总预算（flag=1），
        否则为该分类的分类预算（flag=2）。"""
        for row in rows:
            if cateid is None:
                if str(row.get("flag")) == "1":
                    return row
            elif str(row.get("flag")) == "2" \
                    and str(row.get("cateid")) == str(cateid):
                return row
        return None

    def budget_list(self, bookid="-1", kind="month", year=None, month=None):
        # 预算是会员功能：普通用户口径下前端直接拦截，不发请求
        # （服务端对普通账号连列表也回 8888，翻译层只是兜底）。
        self._require_member("预算")
        flts, _type, _info = self._budget_period(kind, year, month)
        data = self.call("/budget/list", {"bookid": str(bookid), "flts": flts})
        out = []
        for b in require_list(data, "list"):
            if b.get("money") is None:
                raise QianjiError("BUDGET_STRUCTURE", "预算金额结构尚未确认")
            # 2026-12-04 会员账号实测：个别预算行不带 used 字段（如总计行
            # 之外的分类行），此前缺 used 即报 BUDGET_STRUCTURE 是客户端
            # 校验过严；缺失按 0 计。
            from decimal import Decimal

            used = b.get("used")
            if used is None:
                used = 0
            item = dict(b)
            item["money"] = str(b["money"])
            item["used"] = str(used)
            item["remaining"] = str(
                Decimal(str(b["money"])) - Decimal(str(used))
            )
            out.append(item)
        return {"list": out, "daystats": data.get("daystats") if isinstance(data, dict) else None}

    def budget_set(self, bookid="-1", money=None, cateid=None, kind="month",
                   year=None, month=None):
        """设置一条预算（/budget/submitv2，会员功能）。

        cateid=None 设总预算（flag=1），给出 cateid 设该分类的分类
        预算（flag=2）；目标行已存在则改其 money、其余字段原样保留，
        不存在则按实测字段集新建（新总预算行的 cateid 取 "-1"，
        沿用钱迹「无分类」的 -1 约定，此点未单独实测、特此标注）。
        **全量替换语义（硬约束）**：changelist 是 (bookid, flts)
        范围的全量替换集——本方法先拉当前全量集合、合并本次变更
        后整集提交，绝不盲提局部集（否则同范围其它预算会被清掉）。
        服务端不接受 money=0 的预算行（回 8888「保存预算失败，参数
        错误」），删除预算走 budget_delete。
        成功标准：回拉集合中目标行 money 与提交一致，且其余各行
        （budgetid → money 映射）与提交前逐项相同、无一丢失。
        """
        from decimal import Decimal, InvalidOperation

        self._require_member("预算")
        amount = self._validate_money(money)
        flts, type_code, typeinfo = self._budget_period(kind, year, month)
        with self._budget_scope_lock(bookid, flts):
            rows = self._budget_raw_rows(bookid, flts)
            initial_snapshot = self._budget_snapshot(rows)
            target = self._budget_target(rows, cateid)
            target_bid = str(target.get("budgetid")) if target is not None else None
            others_before = {
                str(r.get("budgetid")): str(r.get("money"))
                for r in rows if target is None
                or str(r.get("budgetid")) != target_bid}
            user = None
            if target is None:
                user = self.user_profile().get("user") or {}
            checked_rows = self._budget_raw_rows(bookid, flts)
            if self._budget_snapshot(checked_rows) != initial_snapshot:
                raise QianjiError(
                    "BUDGET_CONCURRENT_MODIFICATION",
                    "预算范围在读取后、提交前发生并发变化；已中止全量替换，"
                    "请重新读取后再操作",
                    bookid=str(bookid), flts=flts, retryable=True)
            changelist = []
            for row in checked_rows:
                api_row = self._budget_api_row(row)
                if target is not None and \
                        str(row.get("budgetid")) == target_bid:
                    api_row["money"] = float(amount)
                changelist.append(api_row)
            if target is None:
                changelist.append({
                    "bookid": str(bookid),
                    "cateid": str(cateid) if cateid is not None else "-1",
                    "flag": 1 if cateid is None else 2,
                    "type": type_code, "typeinfo": typeinfo,
                    "money": float(amount), "count": 0, "used": 0,
                    "userid": str(user.get("id") or self.session.get("uid", "")),
                    "notbudget": 0, "totalCateLimit": 0, "totalCateUsed": 0})
            self.call("/budget/submitv2", {
                "bookid": str(bookid), "flts": flts,
                "changelist": json.dumps(changelist, ensure_ascii=False)})
            try:
                after = self._budget_raw_rows(bookid, flts)
            except QianjiError as exc:
                raise QianjiError(
                    "WRITE_UNCONFIRMED",
                    "预算写入已被上游接受，但后置回拉失败；请先核查，不要直接重试"
                    f"（{exc.code}: {exc.message}）",
                    bookid=str(bookid), flts=flts, retryable=False) from exc
            problems = []
            new_target = self._budget_target(after, cateid)
            if new_target is None:
                problems.append("回拉未找到目标预算行")
            else:
                try:
                    if Decimal(str(new_target.get("money"))) != amount:
                        problems.append(
                            f"money 回拉 {new_target.get('money')} ≠ 提交 {amount}")
                except InvalidOperation:
                    problems.append(
                        f"money 回拉值无效：{new_target.get('money')}")
            others_after = {
                str(r.get("budgetid")): str(r.get("money"))
                for r in after if new_target is None
                or str(r.get("budgetid")) != str(new_target.get("budgetid"))}
            if others_after != others_before:
                problems.append("其余预算行在提交后发生变化（全量替换可能误清）")
            if problems:
                raise QianjiError(
                    "WRITE_UNCONFIRMED", "预算回拉核验失败：" + "；".join(problems))
            return {"bookid": str(bookid),
                    "cateid": str(cateid) if cateid is not None else None,
                    "money": format(amount, "f"),
                    "budgetid": str(new_target.get("budgetid")),
                    "rows": len(after), "verified": True}

    def budget_delete(self, bookid="-1", cateid=None, kind="month",
                      year=None, month=None):
        """删除一条预算（/budget/submitv2，会员功能）。

        删除语义（2026-12-04 会员账号实测）：changelist 是
        (bookid, flts) 范围的全量替换集，删除 = 把目标行从集合中
        剔除后整集回提；集合清空时 changelist 为 "[]"。本方法先拉
        全量集合再剔除，绝不盲提局部集。
        成功标准：回拉集合中目标行已消失，且其余各行（budgetid →
        money 映射）与提交前逐项相同。
        """
        self._require_member("预算")
        flts, _type, _info = self._budget_period(kind, year, month)
        with self._budget_scope_lock(bookid, flts):
            rows = self._budget_raw_rows(bookid, flts)
            initial_snapshot = self._budget_snapshot(rows)
            target = self._budget_target(rows, cateid)
            if target is None:
                raise QianjiError("BUDGET_NOT_FOUND", "该范围内没有这条预算可删")
            rest = [r for r in rows if r is not target]
            before = {str(r.get("budgetid")): str(r.get("money")) for r in rest}
            checked_rows = self._budget_raw_rows(bookid, flts)
            if self._budget_snapshot(checked_rows) != initial_snapshot:
                raise QianjiError(
                    "BUDGET_CONCURRENT_MODIFICATION",
                    "预算范围在读取后、提交前发生并发变化；已中止全量替换，"
                    "请重新读取后再操作",
                    bookid=str(bookid), flts=flts, retryable=True)
            checked_target = self._budget_target(checked_rows, cateid)
            if checked_target is None:
                raise QianjiError(
                    "BUDGET_CONCURRENT_MODIFICATION",
                    "目标预算在提交前消失；已中止删除", retryable=True)
            rest = [r for r in checked_rows if r is not checked_target]
            changelist = [self._budget_api_row(r) for r in rest]
            self.call("/budget/submitv2", {
                "bookid": str(bookid), "flts": flts,
                "changelist": json.dumps(changelist, ensure_ascii=False)})
            try:
                after = self._budget_raw_rows(bookid, flts)
            except QianjiError as exc:
                raise QianjiError(
                    "WRITE_UNCONFIRMED",
                    "预算删除已被上游接受，但后置回拉失败；请先核查，不要直接重试"
                    f"（{exc.code}: {exc.message}）",
                    bookid=str(bookid), flts=flts, retryable=False) from exc
            problems = []
            if self._budget_target(after, cateid) is not None:
                problems.append("删除后回拉仍能查到目标预算行")
            after_map = {str(r.get("budgetid")): str(r.get("money"))
                         for r in after}
            if after_map != before:
                problems.append("其余预算行在提交后发生变化（全量替换可能误清）")
            if problems:
                raise QianjiError(
                    "WRITE_UNCONFIRMED",
                    "预算删除回拉核验失败：" + "；".join(problems))
            return {"bookid": str(bookid),
                    "cateid": str(cateid) if cateid is not None else None,
                    "deleted": True, "verified": True, "remaining": len(after)}


def require_list(data, field="list"):
    if (
        not isinstance(data, dict)
        or not isinstance(data.get(field), list)
        or any(
            not isinstance(x, dict) for x in data[field]
        )
    ):
        raise QianjiError(
            "UPSTREAM_STRUCTURE",
            f"接口数据结构尚未确认（{field} 不是对象数组），不能判断为空数据",
        )
    return data[field]


def normalize_bill(raw):
    if (
        not isinstance(raw, dict)
        or raw.get("id") is None
        or raw.get("bookid") is None
        or raw.get("money") is None
        or raw.get("time") is None
    ):
        raise QianjiError("BILL_STRUCTURE", "账单结构不完整，同步未保存")
    from decimal import Decimal, InvalidOperation

    try:
        money = Decimal(str(raw["money"]))
        btype = int(raw["type"])
        btime = int(raw["time"])
    except (InvalidOperation, ValueError, TypeError, KeyError):
        raise QianjiError("BILL_STRUCTURE", "账单金额或类型无效")
    out = dict(raw)
    out.update(
        {
            "id": str(raw["id"]),
            "bookid": str(raw["bookid"]),
            "userid": str(raw.get("userid", "")),
            "cateid": str(raw.get("cateid", "-1")),
            "type": btype,
            "time": btime,
            "money": format(money, "f"),
        }
    )
    # 服务端生成的账单（如退款单）原始记录没有 remark 字段，归一化补空串，
    # 保证下游可以稳定取 b["remark"]（2026-12-03 实测踩到 KeyError）
    out.setdefault("remark", "")
    return out


def normalize_category(raw):
    if not isinstance(raw, dict) or raw.get("id") is None or not isinstance(
        raw.get("name"), str
    ):
        raise QianjiError("CATEGORY_STRUCTURE", "分类结构不完整")
    out = dict(raw)
    out.update(
        {
            "name": str(raw["name"]),
            "id": str(raw["id"]),
            "bookid": str(raw.get("bookid", "-1")),
            "parentid": str(raw.get("parentid", "-1")),
            "type": int(raw["type"]) if raw.get("type") is not None else None,
            "level": int(raw.get("level", 1)),
        }
    )
    return out
