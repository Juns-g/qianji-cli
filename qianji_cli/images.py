# -*- coding: utf-8 -*-
"""
账单图片：本地校验（零依赖，不缩放不压缩）与 key 规则。

上传流程参考 ljq29/MCP_qianji（MIT，见 THIRD_PARTY_NOTICES.md）：
``/common/uploadtoken {"dt": 1}`` 取七牛 token → multipart 上传
（字段 token / key / file）→ 账单 ``images`` 写入 key 列表（最多 6 个）。
本项目不引入 PIL：只按文件头魔数接受 JPEG / PNG / WEBP，单张 ≤ 10MB。
"""
import os
import re
import uuid

MAX_BILL_IMAGES = 6
MAX_IMAGE_BYTES = 10 * 1024 * 1024

# 官方 App 与本工具上传的 key 均为 32 位 hex；放宽字符集以兼容历史/第三方写入。
_IMAGE_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,256}$")

_TYPES = {
    "jpeg": ("image/jpeg", ".jpg"),
    "png": ("image/png", ".png"),
    "webp": ("image/webp", ".webp"),
}


class ImageError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def sniff_image_type(head):
    """按魔数识别图片类型；不识别返回 None。"""
    head = bytes(head or b"")
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


class BillImage:
    """一张待上传的本地图片（已校验）。"""

    def __init__(self, path, content, kind):
        self.path = path
        self.filename = os.path.basename(path)
        self.content = content
        self.kind = kind
        self.mime, self.suffix = _TYPES[kind]

    @property
    def size(self):
        return len(self.content)

    def describe(self):
        return {"file": self.filename, "bytes": self.size, "type": self.mime}

    def new_key(self):
        # 官方 App 的账单图片 key 为 32 位小写 hex，无前缀无后缀（回拉实测）。
        return uuid.uuid4().hex


def load_image(path):
    """读取并校验一张图片：常规文件、≤10MB、魔数为 JPEG/PNG/WEBP。"""
    path = os.path.expanduser(str(path))
    if not os.path.isfile(path):
        raise ImageError("IMAGE_FILE", f"图片文件不存在或不是常规文件：{os.path.basename(path)}")
    size = os.path.getsize(path)
    if size > MAX_IMAGE_BYTES:
        raise ImageError(
            "IMAGE_TOO_LARGE",
            f"图片 {os.path.basename(path)} 超过 {MAX_IMAGE_BYTES // (1024 * 1024)}MB 上限")
    if size == 0:
        raise ImageError("IMAGE_EMPTY", f"图片 {os.path.basename(path)} 是空文件")
    with open(path, "rb") as fh:
        content = fh.read(MAX_IMAGE_BYTES + 1)
    if len(content) > MAX_IMAGE_BYTES:
        raise ImageError("IMAGE_TOO_LARGE", f"图片 {os.path.basename(path)} 超过上限")
    kind = sniff_image_type(content[:16])
    if kind is None:
        raise ImageError(
            "IMAGE_TYPE",
            f"图片 {os.path.basename(path)} 不是 JPEG/PNG/WEBP（按文件头识别）")
    return BillImage(path, content, kind)


def load_images(paths):
    paths = list(paths or [])
    if len(paths) > MAX_BILL_IMAGES:
        raise ImageError("IMAGE_COUNT", f"每笔账单最多 {MAX_BILL_IMAGES} 张图片")
    return [load_image(p) for p in paths]


def validate_image_keys(keys):
    out = []
    for key in keys or []:
        key = str(key).strip()
        if not _IMAGE_KEY_RE.fullmatch(key) or "://" in key:
            raise ImageError("IMAGE_KEY", "账单 images 中有无法识别的图片 key")
        out.append(key)
    return out


_IMAGE_STYLES = {"origin": "webporigin", "md": "webpmd640", "small": "webpsmall240"}
DEFAULT_IMAGE_URL_TEMPLATE = "https://billimg.qianjiapp.com/{key}!{style}"


def image_url(key, size="origin", env=None):
    """账单图片 URL：``https://billimg.qianjiapp.com/<key>!<样式>``。

    2026-12-13 实测：三种样式 webporigin / webpmd640 / webpsmall240 均返回
    200 image/webp，裸 key 无样式返回 401。``QIANJI_IMAGE_URL_TEMPLATE``
    可覆盖（占位符 {key}、{size}、{style}）。
    """
    env = os.environ if env is None else env
    template = (env.get("QIANJI_IMAGE_URL_TEMPLATE") or "").strip() \
        or DEFAULT_IMAGE_URL_TEMPLATE
    style = _IMAGE_STYLES.get(size, _IMAGE_STYLES["origin"])
    return template.format(key=key, size=size, style=style)
