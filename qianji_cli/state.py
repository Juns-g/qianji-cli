# -*- coding: utf-8 -*-
"""
本地状态目录：审计日志（audit.jsonl）与只读增量缓存。

位置：``QIANJI_STATE_DIR``，缺省 ``~/.local/state/qianji-cli``（目录 0700、文件 0600）。

- 审计日志：每次 ``--confirm`` 真正发出写请求后追加一行 JSON；
  绝不记录 token/密码/卡号等凭证类字段（uid 可记录）。
- 增量缓存：``bills --cache`` 保存 syncv2/pull 的原始账单与服务端下发的
  ``lasttimes`` 水位，下次只拉增量。缓存只用于读；写入核验永远实时回拉。
"""
import datetime
import hashlib
import json
import os
import stat
import tempfile

AUDIT_FILE = "audit.jsonl"
CACHE_VERSION = 1

# 这些键的值一律打码（递归匹配，不区分大小写）。
_SENSITIVE_KEYS = frozenset({
    "utoken", "token", "pwd", "password", "cardno", "code", "invitecode",
    "secret", "authorization", "htoken_value",
})


def state_dir():
    return os.environ.get("QIANJI_STATE_DIR") or os.path.join(
        os.path.expanduser("~"), ".local", "state", "qianji-cli")


def _ensure_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def scrub(value, secrets=()):
    """递归打码敏感键，并把等于已知密钥串的值替换掉。"""
    secrets = tuple(s for s in secrets if s)
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                out[key] = "***"
            else:
                out[key] = scrub(item, secrets)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret in value:
                value = value.replace(secret, "***")
        return value
    return value


def _jsonable(value):
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def decode_write_request(path, body):
    """把写请求表单解码成可读结构：v 字段尝试解析 JSON（大整数保持字符串）。"""
    out = {}
    for key, value in (body or {}).items():
        if key in ("uid", "fr"):
            continue
        if isinstance(value, str) and value[:1] in ("{", "["):
            try:
                out[key] = json.loads(value, parse_int=str, parse_float=str)
                continue
            except ValueError:
                pass
        out[key] = value
    return out


def summarize_write_result(path, data):
    """写响应摘要：syncall 类只保留 ID 列表与失败标记，其余保留（体积受限）。"""
    if isinstance(data, dict) and isinstance(data.get("sync_result"), dict):
        bill = data["sync_result"].get("bill")
        if isinstance(bill, dict):
            return {k: bill.get(k) for k in (
                "new_ids", "update_ids", "del_ids", "conf_ids", "has_failed")
                if k in bill}
    text = json.dumps(_jsonable(data), ensure_ascii=False)
    if len(text) > 4000:
        return {"truncated": True, "size": len(text)}
    return data


def append_audit(entry, secrets=()):
    """追加一行审计记录；返回文件路径。"""
    directory = state_dir()
    _ensure_dir(directory)
    path = os.path.join(directory, AUDIT_FILE)
    record = scrub(_jsonable(entry), secrets)
    record.setdefault(
        "ts", datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(
            timespec="seconds"))
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    return path


def read_audit(limit=20):
    path = os.path.join(state_dir(), AUDIT_FILE)
    if not os.path.isfile(path):
        return []
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                rows.append({"corrupt_line": line[:200]})
    if limit:
        rows = rows[-limit:]
    return rows


# ---------------------------------------------------------------- 缓存
def _cache_path(uid, bookid):
    digest = hashlib.sha256(str(uid).encode("utf-8")).hexdigest()[:16]
    safe_book = str(bookid).replace("/", "_")
    return os.path.join(state_dir(), "cache", f"bills-{digest}-{safe_book}.json")


def load_bill_cache(uid, bookid):
    path = _cache_path(uid, bookid)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh, parse_int=str, parse_float=str)
    except (OSError, ValueError):
        return None
    if (not isinstance(data, dict) or str(data.get("version")) != str(CACHE_VERSION)
            or str(data.get("bookid")) != str(bookid)
            or not isinstance(data.get("lasttimes"), dict)
            or not isinstance(data.get("bills"), dict)):
        return None
    data.setdefault("categories", {})
    return data


def save_bill_cache(uid, bookid, lasttimes, bills, categories):
    path = _cache_path(uid, bookid)
    _ensure_dir(os.path.dirname(path))
    payload = {
        "version": CACHE_VERSION, "bookid": str(bookid),
        "lasttimes": lasttimes, "bills": bills, "categories": categories,
        "saved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(
            timespec="seconds"),
    }
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".cache-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def delete_bill_cache(uid, bookid):
    try:
        os.unlink(_cache_path(uid, bookid))
        return True
    except FileNotFoundError:
        return False
