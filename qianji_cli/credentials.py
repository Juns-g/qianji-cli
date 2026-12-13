# -*- coding: utf-8 -*-
"""
凭证来源链（只读，绝不落盘 token）。

优先级：
1. 环境变量 ``QIANJI_UID`` + ``QIANJI_TOKEN``（可选 ``QIANJI_DEVID``）；
2. macOS 上官方钱迹 App 的登录态（容器偏好 plist，AES-256-CTR 字段实时解密）；
3. ``qianji login`` 保存的 session.json（见 session_store.py）。

``QIANJI_CREDENTIAL_SOURCE=env|plist|session`` 可强制只用某一来源。

plist 模式每次调用实时解密，不缓存、不写 session 文件。解密依赖纯 Python
AES 实现（仅需分组加密方向，CTR 模式加解密同构），零第三方依赖。
"""
import base64
import json
import os
import plistlib
import sys

from .client import QianjiError

SOURCE_ENV = "env"
SOURCE_PLIST = "plist"
SOURCE_SESSION = "session"
_SOURCES = (SOURCE_ENV, SOURCE_PLIST, SOURCE_SESSION)

DEFAULT_PLIST_PATH = os.path.expanduser(
    "~/Library/Containers/com.mutangtech.qianji.fltios/Data/Library/"
    "Preferences/com.mutangtech.qianji.fltios.plist"
)
_PLIST_ACCOUNT_KEY = "flutter.u_account_datav2"
_PLIST_TOKEN_PREFIX = "flutter.u_actok2_"
_PLIST_DEVID_KEY = "flutter.local_device_id"

# Mac App 登录态字段的 AES-256-CTR 密钥/IV：App 内置的静态互操作常量，
# 来源为公开逆向资料（mac-1580 profile），本机对 Mac App 4.6.x 观察仍可解密。
# 不是用户凭证；用户 token 只在运行时从本机 plist 解出。
PLIST_KEY = base64.b64decode("hgpP0QMj0dB6j2YxmL5GcRzvYv8cQsY4MetQIHu7H5A=")
PLIST_IV = base64.b64decode("hKAIYc6AcDWQjpaREdGU2w==")


# ---------------------------------------------------------------- AES-256
def _xtime(a):
    a <<= 1
    return (a ^ 0x11B) & 0xFF if a & 0x100 else a


def _build_sbox():
    sbox = [0] * 256
    p = q = 1
    while True:
        # p 遍历 GF(2^8) 乘法群（乘 3），q 为其逆元（除以 3）
        p = p ^ _xtime(p)
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q ^ ((q << 1) | (q >> 7)) ^ ((q << 2) | (q >> 6)) \
            ^ ((q << 3) | (q >> 5)) ^ ((q << 4) | (q >> 4))
        sbox[p] = (x ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


_SBOX = _build_sbox()


def _expand_key(key):
    if len(key) != 32:
        raise ValueError("AES-256 需要 32 字节密钥")
    words = [list(key[i:i + 4]) for i in range(0, 32, 4)]
    rcon = 1
    for i in range(8, 60):
        temp = list(words[i - 1])
        if i % 8 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= rcon
            rcon = _xtime(rcon)
        elif i % 8 == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([a ^ b for a, b in zip(words[i - 8], temp)])
    return [sum(words[r * 4:r * 4 + 4], []) for r in range(15)]


def _encrypt_block(round_keys, block):
    s = [b ^ k for b, k in zip(block, round_keys[0])]
    for rnd in range(1, 15):
        s = [_SBOX[b] for b in s]
        # ShiftRows（列主序：s[c*4 + r]）
        s = [s[((c + r) % 4) * 4 + r] for c in range(4) for r in range(4)]
        if rnd != 14:
            mixed = []
            for c in range(4):
                a = s[c * 4:c * 4 + 4]
                t = a[0] ^ a[1] ^ a[2] ^ a[3]
                mixed += [a[i] ^ t ^ _xtime(a[i] ^ a[(i + 1) % 4])
                          for i in range(4)]
            s = mixed
        s = [b ^ k for b, k in zip(s, round_keys[rnd])]
    return bytes(s)


def aes256_ctr(key, iv, data):
    """AES-256-CTR（128 位大端计数器，与 openssl -aes-256-ctr 一致）。加解密同一函数。"""
    if len(iv) != 16:
        raise ValueError("CTR 需要 16 字节 IV")
    round_keys = _expand_key(bytes(key))
    counter = int.from_bytes(iv, "big")
    out = bytearray()
    for offset in range(0, len(data), 16):
        stream = _encrypt_block(
            round_keys, list(counter.to_bytes(16, "big")))
        chunk = data[offset:offset + 16]
        out += bytes(a ^ b for a, b in zip(chunk, stream))
        counter = (counter + 1) % (1 << 128)
    return bytes(out)


def decrypt_plist_value(b64_value, key=PLIST_KEY, iv=PLIST_IV):
    """解出 plist 中的加密字段；PKCS#7 风格填充校验失败直接报错，不做硬解。"""
    try:
        cipher = base64.b64decode(str(b64_value), validate=True)
    except (ValueError, TypeError):
        raise QianjiError(
            "CREDENTIAL_PLIST", "钱迹 App 登录态字段不是合法 base64，无法解密")
    if not cipher:
        raise QianjiError("CREDENTIAL_PLIST", "钱迹 App 登录态字段为空")
    raw = aes256_ctr(key, iv, cipher)
    pad = raw[-1]
    if not 1 <= pad <= 16 or len(raw) < pad or raw[-pad:] != bytes([pad]) * pad:
        raise QianjiError(
            "CREDENTIAL_PLIST",
            "钱迹 App 登录态解密后填充校验失败（App 可能更换了密钥）；"
            "可改用 QIANJI_UID/QIANJI_TOKEN 环境变量或 qianji login")
    try:
        return raw[:-pad].decode("utf-8")
    except UnicodeDecodeError:
        raise QianjiError(
            "CREDENTIAL_PLIST", "钱迹 App 登录态解密结果不是 UTF-8 文本")


def encrypt_plist_value(text, key=PLIST_KEY, iv=PLIST_IV):
    """decrypt_plist_value 的逆运算（测试与互操作自检用）。"""
    raw = text.encode("utf-8")
    pad = 16 - len(raw) % 16
    raw += bytes([pad]) * pad
    return base64.b64encode(aes256_ctr(key, iv, raw)).decode("ascii")


# ------------------------------------------------------------ 来源链
def _from_env(env):
    uid = (env.get("QIANJI_UID") or "").strip()
    token = (env.get("QIANJI_TOKEN") or "").strip()
    if not uid and not token:
        return None
    if not uid or not token:
        raise QianjiError(
            "CREDENTIAL_ENV", "QIANJI_UID 与 QIANJI_TOKEN 必须同时设置")
    devid = (env.get("QIANJI_DEVID") or "").strip()
    if not devid:
        from .session_store import load_or_create_devid
        from .client import QianjiClient

        devid = load_or_create_devid(QianjiClient.new_devid)
    return {"uid": uid, "utoken": token, "devid": devid}


def plist_available(path=None, platform=None):
    platform = platform or sys.platform
    return platform == "darwin" and os.path.isfile(path or DEFAULT_PLIST_PATH)


def load_plist_session(path=None):
    """从 Mac 官方 App 偏好 plist 实时解密 uid/token/devid；只读，不写任何文件。

    plist 存在但没有登录字段时返回 None（视为 App 未登录，交给下一来源）；
    字段存在但解密/解析失败时抛 CREDENTIAL_PLIST，避免静默换来源。
    """
    path = path or DEFAULT_PLIST_PATH
    try:
        with open(path, "rb") as fh:
            prefs = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        raise QianjiError(
            "CREDENTIAL_PLIST", f"读取钱迹 App 偏好文件失败：{type(exc).__name__}")
    if not isinstance(prefs, dict) or not prefs.get(_PLIST_ACCOUNT_KEY):
        return None
    try:
        user = json.loads(decrypt_plist_value(prefs[_PLIST_ACCOUNT_KEY]))
    except ValueError:
        raise QianjiError("CREDENTIAL_PLIST", "钱迹 App 账号数据解密后不是 JSON")
    uid = str((user or {}).get("id") or "") if isinstance(user, dict) else ""
    if not uid:
        raise QianjiError("CREDENTIAL_PLIST", "钱迹 App 账号数据缺少用户 ID")
    token_field = prefs.get(_PLIST_TOKEN_PREFIX + uid)
    if not token_field:
        return None
    token = decrypt_plist_value(token_field).strip()
    if not token:
        raise QianjiError("CREDENTIAL_PLIST", "钱迹 App 登录 token 为空")
    devid = str(prefs.get(_PLIST_DEVID_KEY) or "").strip()
    if not devid:
        from .client import QianjiClient

        # 不写 device.json：plist 模式承诺零落盘；没有 devid 时用进程内临时值。
        devid = QianjiClient.new_devid()
    return {"uid": uid, "utoken": token, "devid": devid}


def resolve_credentials(env=None, plist_path=None, platform=None,
                        session_loader=None):
    """按来源链返回 ``(session, source)``；都没有时返回 ``(None, None)``。"""
    env = os.environ if env is None else env
    forced = (env.get("QIANJI_CREDENTIAL_SOURCE") or "").strip().lower()
    if forced and forced not in _SOURCES:
        raise QianjiError(
            "CREDENTIAL_SOURCE",
            "QIANJI_CREDENTIAL_SOURCE 只能是 env / plist / session")
    if session_loader is None:
        from .session_store import load_session as session_loader

    if forced in ("", SOURCE_ENV):
        session = _from_env(env)
        if session is not None:
            return session, SOURCE_ENV
        if forced == SOURCE_ENV:
            raise QianjiError(
                "CREDENTIAL_ENV", "已指定 env 来源，但未设置 QIANJI_UID/QIANJI_TOKEN")
    if forced in ("", SOURCE_PLIST):
        if plist_available(plist_path, platform):
            session = load_plist_session(plist_path)
            if session is not None:
                return session, SOURCE_PLIST
        if forced == SOURCE_PLIST:
            raise QianjiError(
                "CREDENTIAL_PLIST", "已指定 plist 来源，但本机没有已登录的 Mac 钱迹 App")
    session = session_loader()
    if session is not None:
        return session, SOURCE_SESSION
    return None, None


def require_credentials(**kwargs):
    session, source = resolve_credentials(**kwargs)
    if session is None:
        raise QianjiError(
            "NOT_LOGGED_IN",
            "未找到钱迹凭证：在 Mac 上登录官方钱迹 App，或设置 "
            "QIANJI_UID/QIANJI_TOKEN，或运行 qianji login")
    return session, source
