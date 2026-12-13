#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
钱迹 CLI（命令名 qianji）：与 MCP 工具同一套口径，终端里直接查询与写入。

  qianji status         # 凭证来源、登录态与账本
  qianji login          # 无 Mac App / 环境变量时：账号密码登录（只发 MD5）
  qianji books          # 账本列表
  qianji bills --month 2026-11
  qianji stats --month 2026-11
  qianji budget --month 2026-11
  qianji categories
  qianji logout         # 删除本机会话文件

约定：
- 不带 --book = 全部账本合计；--book 可填账本名（精确匹配）或 bookid。
- 查询命令都支持 --json 输出机器可读结果。
- 查询与写入共用同一套客户端口径；写入结果以回拉核验为准。
- 所有写命令默认 dry-run：只打印将提交的载荷，不发任何写请求；
  加 --confirm 才真正提交（危险命令还需 --yes 或交互确认）。
"""
import argparse
import getpass
import io
import json
import os
import re
import shutil
import stat
import sys
import time
import tempfile
import unicodedata
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from . import fx as fx_mod
from . import state
from .client import (
    CATEGORY_SYNC_NOTE,
    IMPORT_MAX_BYTES,
    IMPORT_MAX_LINES,
    DryRunIntercept,
    QianjiClient,
    QianjiError,
    normalize_bill,
    normalize_category,
    validate_import_csv,
)
from .credentials import require_credentials
from .images import ImageError, image_url, load_images, validate_image_keys
from .session_store import (
    delete_session,
    load_or_create_devid,
    load_session,
    save_session,
)
from .stats import (
    TYPE_LABELS, bill_date, compute_stats, _category_name, _category_names,
    validate_date_range,
)

_ADVANCED_COMMANDS = frozenset({
    "budget-set", "budget-delete", "loan-add", "loan-finish",
    "asset-add", "asset-edit", "category-add", "category-edit",
    "category-delete", "asset-delete", "batch-modify", "batch-delete",
    "asset-hide", "asset-show", "tag-group-add", "tag-group-edit",
    "tag-group-delete", "tag-add", "tag-edit", "tag-delete",
    "tag-archive", "upgrade-reimbursement", "cancel-reimburse",
    "category-add-multiple", "category-move", "category-level",
    "category-delete-check", "category-icons", "asset-delete-check",
    "asset-info", "asset-reorder", "asset-types", "banks",
    "tag-reorder-group", "tag-reorder", "book-hide", "book-show",
    "book-reorder", "book-members", "book-invite-code",
    "book-info-by-code", "book-types", "saving-deposit",
    "saving-cancel-deposit", "saving-delete", "saving-create",
    "repeat-create", "repeat-toggle", "repeat-delete", "repeat-reset",
    "installment-delete", "installment-prepay", "installment-create",
    "cards", "card-add", "card-edit", "card-delete", "card-reorder",
    "category-reorder", "import-file", "import-template",
    "import-delete-pack", "asset-statend", "profile-update",
    "import-platforms", "import-packs", "import-pack-bills",
    "login-records", "profile",
})


# 会向服务端发写请求的命令：缺省 dry-run，--confirm 才提交。
_WRITE_COMMANDS = frozenset({
    "add", "import", "edit", "delete", "loan-add", "loan-finish",
    "asset-add", "asset-edit", "category-add", "category-edit",
    "category-delete", "transfer", "repay", "asset-delete", "batch-modify",
    "batch-delete", "asset-hide", "asset-show", "tag-group-add",
    "tag-group-edit", "tag-group-delete", "tag-add", "tag-edit",
    "tag-delete", "tag-archive", "refund", "reimburse",
    "upgrade-reimbursement", "cancel-reimburse", "category-add-multiple",
    "category-move", "category-level", "asset-reorder", "tag-reorder-group",
    "tag-reorder", "book-hide", "book-show", "book-reorder",
    "book-invite-code", "saving-deposit", "saving-cancel-deposit",
    "saving-delete", "saving-create", "repeat-create", "repeat-toggle",
    "repeat-delete", "repeat-reset", "installment-delete",
    "installment-prepay", "installment-create", "card-add", "card-edit",
    "card-delete", "card-reorder", "category-reorder", "import-file",
    "import-delete-pack", "asset-statend", "profile-update", "budget-set",
    "budget-delete", "balance-set", "refund-edit", "refund-delete", "apply",
})

DUPLICATE_WINDOW_DAYS = 7


def _advanced_help():
    print("高级/维护命令：")
    for name in sorted(_ADVANCED_COMMANDS):
        print(f"  {name}")
    print("\n用法：qianji advanced <command> [args]")


_DANGEROUS_COMMANDS = frozenset({
    "delete", "batch-modify", "batch-delete", "budget-delete",
    "category-delete", "asset-delete", "tag-group-delete", "tag-delete",
    "tag-archive", "upgrade-reimbursement", "cancel-reimburse",
    "saving-cancel-deposit", "saving-delete", "repeat-delete",
    "repeat-reset", "installment-delete", "installment-prepay",
    "card-delete", "import-delete-pack", "import-file", "import", "refund-delete",
    "loan-finish", "book-invite-code", "book-info-by-code",
})


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
_C0_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_C1_CONTROL_RE = re.compile(r"[\x80-\x9f]")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_CARDNO_TEXT_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")


def _clean_unicode_categories(text, line_separator):
    """Remove Unicode format controls and normalize Zl/Zp separators."""
    cleaned = []
    for char in text:
        category = unicodedata.category(char)
        if category == "Cf":
            continue
        if category in ("Zl", "Zp"):
            cleaned.append(line_separator)
        else:
            cleaned.append(char)
    return "".join(cleaned)


def _clean_stream_text(value):
    """Make untrusted text safe while preserving CSV/newline structure."""
    text = "" if value is None else str(value)
    text = _SURROGATE_RE.sub("\ufffd", text)
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\t", "    ")
    text = _C0_CONTROL_RE.sub("", text)
    text = _C1_CONTROL_RE.sub("", text)
    return _clean_unicode_categories(text, "\n")


def _clean_for_terminal(value, limit=240):
    """Make untrusted upstream text safe for human terminal output."""
    text = "" if value is None else str(value)
    text = _SURROGATE_RE.sub("\ufffd", text)
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\n", " ")
    text = text.replace("\t", " ")
    text = _C0_CONTROL_RE.sub("", text)
    text = _C1_CONTROL_RE.sub("", text)
    text = _clean_unicode_categories(text, " ")
    if limit is not None and len(text) > limit:
        text = text[:max(0, limit - 1)] + "…"
    return text


def _safe_print(*values, sep=" ", end="\n", file=None):
    text = sep.join(_clean_for_terminal(value, limit=None) for value in values)
    print(text, end=end, file=file)


def _safe_stream_print(value, end="", file=None):
    print(_clean_stream_text(value), end=end, file=file)


def _safe_json_dumps(payload):
    # ensure_ascii=True escapes C0/C1 controls and isolated surrogates, so the
    # output remains valid JSON without emitting terminal control sequences.
    def clean(value):
        if isinstance(value, dict):
            return {_clean_stream_text(key): clean(item)
                    for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        if isinstance(value, str):
            return _clean_stream_text(value)
        return value

    return json.dumps(clean(payload), ensure_ascii=True, indent=2)


def _is_interactive():
    return bool(
        getattr(sys.stdin, "isatty", lambda: False)()
        and getattr(sys.stdout, "isatty", lambda: False)()
    )


def _read_stdin_secret(prompt):
    if getattr(sys.stdin, "isatty", lambda: False)():
        value = getpass.getpass(prompt)
    else:
        value = sys.stdin.readline()
        if not value:
            raise QianjiError("SECRET_INPUT", "标准输入没有提供敏感值")
        value = value.rstrip("\r\n")
    if not value:
        raise QianjiError("SECRET_INPUT", "敏感值不能为空")
    return value


def _require_sensitive_display(args, purpose):
    """Gate complete sensitive values behind a real interactive terminal."""
    if not getattr(args, "show_sensitive", False):
        return False
    if not _is_interactive():
        raise QianjiError(
            "SENSITIVE_TTY_REQUIRED",
            "显示完整敏感值只允许在 stdin/stdout 都是 TTY 时使用",
        )
    print(
        f"将显示{purpose}的完整内容；完整值可能进入终端记录和模型上下文。"
        "输入 y 继续：",
        end="", file=sys.stderr, flush=True,
    )
    try:
        answer = input()
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        raise QianjiError("SENSITIVE_DECLINED", "已取消显示完整敏感值")
    return True


_INVITE_SENSITIVE_KEYS = frozenset({
    "v", "code", "invitecode", "invite_code", "inviteCode",
})


def _mask_secret(value):
    text = "" if value is None else str(value)
    if len(text) <= 8:
        return "*" * max(4, len(text))
    return text[:2] + "*" * max(4, len(text) - 4) + text[-2:]


def _mask_invite_fields(value):
    if isinstance(value, dict):
        return {
            key: (_mask_secret(item) if _is_invite_sensitive_key(key)
                  else _mask_invite_fields(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask_invite_fields(item) for item in value]
    return value


def _redact_secret_values(value, secret):
    if not secret:
        return value
    masked = _mask_secret(secret)
    if isinstance(value, dict):
        return {key: _redact_secret_values(item, secret)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_secret_values(item, secret) for item in value]
    if isinstance(value, str):
        return value.replace(str(secret), masked)
    return value


def _is_invite_sensitive_key(key):
    lowered = str(key).lower()
    return (key in _INVITE_SENSITIVE_KEYS
            or "invite" in lowered
            or lowered in ("v", "code")
            or lowered.startswith("code_")
            or lowered.endswith("_code"))


def _confirm_dangerous(args):
    if getattr(args, "cmd", None) not in _DANGEROUS_COMMANDS:
        return True
    targets = {
        key: getattr(args, key)
        for key in ("id", "ids", "book", "category", "month", "year",
                    "file", "asset", "pt", "payload", "delete_bills")
        if getattr(args, key, None) not in (None, "")
    }
    suffix = (f" {_clean_for_terminal(json.dumps(targets, ensure_ascii=False))}"
              if targets else "")
    if args.cmd == "import-file":
        print(
            "⚠ import-file 会先把文件上传到七牛/钱迹第三方存储，再提交导入。",
            file=sys.stderr,
        )
    if args.cmd == "saving-delete" and getattr(args, "delete_bills", False):
        print(
            "⚠ saving-delete --delete-bills 会同时删除该存钱计划的关联账单，不可恢复。",
            file=sys.stderr,
        )
    if getattr(args, "yes", False):
        print(
            f"[AUTO_AUTHORIZED] {args.cmd}: --yes 被解释为自动化授权，"
            "不构成人工交互确认。",
            file=sys.stderr,
        )
        return True
    if not sys.stdin.isatty():
        print(
            f"[CONFIRM_REQUIRED] {args.cmd} 是危险操作；"
            "非交互环境请显式加 --yes（自动化授权，不是人工确认）"
            + suffix,
            file=sys.stderr,
        )
        return False
    print(f"即将执行危险操作：{args.cmd}{suffix}。输入 y 继续：",
          end="", file=sys.stderr, flush=True)
    try:
        answer = input()
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


class _LimitedTextReader:
    """Text reader that enforces the import byte budget as the file grows."""

    def __init__(self, fh, limit):
        self._fh = fh
        self._limit = limit
        self._bytes = 0

    def _count(self, text):
        self._bytes += len(text.encode("utf-8"))
        if self._bytes > self._limit:
            raise QianjiError(
                "IMPORT_TOO_LARGE",
                f"导入文件超过 {self._limit // (1024 * 1024)}MB 上限")
        return text

    def readline(self, size=-1):
        remaining = self._limit - self._bytes + 1
        if size is None or size < 0 or size > remaining:
            size = remaining
        return self._count(self._fh.readline(size))

    def read(self, size=-1):
        remaining = self._limit - self._bytes + 1
        if size is None or size < 0 or size > remaining:
            size = remaining
        return self._count(self._fh.read(size))

    def readable(self):
        return True

    def __iter__(self):
        return self

    def __next__(self):
        line = self.readline()
        if line == "":
            raise StopIteration
        return line

    def __getattr__(self, name):
        return getattr(self._fh, name)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        self._fh.close()


def _open_import_input(path, text=False):
    """Open a regular, non-symlink CSV input after size checks."""
    try:
        st = os.lstat(path)
    except OSError as e:
        raise QianjiError("IMPORT_FILE", f"无法读取导入文件：{e.strerror or e}")
    if stat.S_ISLNK(st.st_mode):
        raise QianjiError("IMPORT_FILE_SYMLINK", "拒绝读取符号链接导入文件")
    if not stat.S_ISREG(st.st_mode):
        raise QianjiError("IMPORT_FILE_TYPE", "导入路径必须是普通文件")
    if st.st_size > IMPORT_MAX_BYTES:
        raise QianjiError(
            "IMPORT_TOO_LARGE",
            f"导入文件超过 {IMPORT_MAX_BYTES // (1024 * 1024)}MB 上限")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as e:
        raise QianjiError("IMPORT_FILE", f"无法打开导入文件：{e.strerror or e}")
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise QianjiError("IMPORT_FILE_TYPE", "导入路径必须是普通文件")
        if fst.st_size > IMPORT_MAX_BYTES:
            raise QianjiError(
                "IMPORT_TOO_LARGE",
                f"导入文件超过 {IMPORT_MAX_BYTES // (1024 * 1024)}MB 上限")
        if text:
            fh = os.fdopen(fd, "r", encoding="utf-8-sig", newline="")
        else:
            fh = os.fdopen(fd, "rb")
        fd = None
        return _LimitedTextReader(fh, IMPORT_MAX_BYTES) if text else fh
    finally:
        if fd is not None:
            os.close(fd)


def _read_import_csv_file(path):
    """读取并校验 CLI 导入文件；必须在任何上传/业务请求前调用。"""
    with _open_import_input(path) as fh:
        raw = fh.read(IMPORT_MAX_BYTES + 1)
    if len(raw) > IMPORT_MAX_BYTES:
        raise QianjiError(
            "IMPORT_TOO_LARGE",
            f"导入文件超过 {IMPORT_MAX_BYTES // (1024 * 1024)}MB 上限")
    try:
        csv_text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise QianjiError("IMPORT_FORMAT", "导入文件必须是 UTF-8 编码的 CSV") from e
    validate_import_csv(csv_text)
    return csv_text


def _atomic_write_private(path, text, encoding="utf-8", newline=""):
    """原子写私有文件：mkstemp -> 0600 -> fsync -> replace。"""
    path = os.fspath(path)
    if os.path.islink(path):
        raise QianjiError("OUTPUT_SYMLINK", "拒绝写入符号链接输出文件")
    parent = os.path.dirname(os.path.abspath(path)) or "."
    base = os.path.basename(path)
    tmp = None
    fd = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".{base}.", suffix=".tmp", dir=parent)
        try:
            os.chmod(tmp, 0o600)
        except OSError as e:
            raise QianjiError(
                "OUTPUT_PERMISSION",
                f"无法将输出文件权限设为 0600：{e.strerror or e}") from e
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as fh:
            fd = None
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if os.path.islink(path):
            raise QianjiError("OUTPUT_SYMLINK", "拒绝写入符号链接输出文件")
        os.replace(tmp, path)
        tmp = None
    except QianjiError:
        raise
    except OSError as e:
        raise QianjiError("OUTPUT_WRITE", f"写入输出文件失败：{e.strerror or e}") from e
    finally:
        active_error = sys.exc_info()[1]
        close_error = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError as e:
                close_error = e
        if tmp is not None:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            except OSError as cleanup_cause:
                message = (
                    f"输出写入失败且无法删除残留临时文件：{tmp}"
                    f"（{cleanup_cause.strerror or cleanup_cause}）")
                if close_error is not None:
                    message += (
                        f"；关闭临时文件也失败："
                        f"{close_error.strerror or close_error}")
                cleanup_error = QianjiError(
                    "OUTPUT_CLEANUP_FAILED", message)
                raise cleanup_error from (active_error or cleanup_cause)
        if active_error is None and close_error is not None:
            close_failure = QianjiError(
                "OUTPUT_WRITE",
                f"关闭输出临时文件失败：{close_error.strerror or close_error}")
            raise close_failure from close_error


def get_client():
    """凭证来源链：环境变量 → Mac 官方 App 登录态（实时解密）→ session.json。"""
    session, source = require_credentials()
    client = QianjiClient(session=session)
    client.credential_source = source
    # 查找原账单时若本机已有 bills --cache 缓存，先增量刷新缓存再查，避免全量回拉。
    client.cache_lookup = True
    return client


def month_range(month_str):
    """'2026-11' -> ('2026-11-01', '2026-11-30')"""
    try:
        y, m = (int(x) for x in month_str.split("-"))
        if not 1 <= m <= 12:
            raise ValueError
    except ValueError:
        raise QianjiError("PERIOD", f"月份格式应为 YYYY-MM：{month_str}")
    last = [31, 29 if y % 4 == 0 and (y % 100 != 0 or y % 400 == 0) else 28,
            31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return f"{y:04d}-{m:02d}-01", f"{y:04d}-{m:02d}-{last:02d}"


def resolve_range(args):
    if getattr(args, "month", None):
        return month_range(args.month)
    try:
        return validate_date_range(
            getattr(args, "from_date", None), getattr(args, "to_date", None))
    except ValueError as exc:
        raise QianjiError("PERIOD", str(exc)) from exc


def resolve_book(client, book_arg):
    """返回 (pull_bookid, filter_bookid)。不带 --book 时 pull '-1' 且不过滤（全部账本）。"""
    if not book_arg:
        return "-1", None
    books = client.book_list(include_hidden=True)
    by_id = [b for b in books if str(b.get("bookid")) == str(book_arg)]
    if by_id:
        bid = str(by_id[0].get("bookid"))
        return bid, bid
    named = [b for b in books if b.get("name") == book_arg]
    if len(named) == 1:
        bid = str(named[0].get("bookid"))
        return bid, bid
    if len(named) > 1:
        candidates = "；".join(
            f"id={b.get('bookid')}，name={b.get('name')}" for b in named)
        raise QianjiError(
            "BOOK_AMBIGUOUS",
            f"账本名称「{book_arg}」不唯一，请改用 bookid。候选：{candidates}")
    names = "、".join(str(b.get("name")) for b in books)
    raise QianjiError("BOOK_NOT_FOUND", f"找不到账本「{book_arg}」。现有账本：{names}")


def _non_negative_int(value):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("必须是非负整数")
    if parsed < 0:
        raise argparse.ArgumentTypeError("必须是非负整数")
    return parsed


def _card_type_arg(value):
    """卡包 --type 参数转换：数字字符串转 int（与 asset-add 等 --type
    type=int 口径一致），命名类型（normal/credit/...）原样保留给 client
    的 CARD_TYPES 映射。缺省值不走 type 转换，见 parser 处 default=0。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def emit_json(args, payload):
    if getattr(args, "json", False):
        print(_safe_json_dumps(payload))


def emit_text(args, human_text):
    lines = [_clean_for_terminal(line)
             for line in str(human_text).splitlines()]
    print("\n".join(lines))


def emit(args, payload, human_text):
    try:
        args._emitted = payload  # 供审计日志记录命令结果
    except AttributeError:
        pass
    if getattr(args, "json", False):
        emit_json(args, payload)
    else:
        emit_text(args, human_text)


def _skill_source_dir():
    """随包 skill 的唯一源目录。"""
    return Path(__file__).resolve().parent / "skills" / "qianji"


def _skill_source_path():
    """随包 skill 的唯一源文件位置。"""
    return _skill_source_dir() / "SKILL.md"


def _skill_root(target):
    if target:
        return Path(target).expanduser()
    codex_home = os.environ.get("CODEX_HOME") or "~/.codex"
    return Path(codex_home).expanduser() / "skills"


def _skill_meta_path(root):
    return root / ".qianji-skill.json"


def _read_skill_meta(root):
    try:
        data = json.loads(_skill_meta_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_skill_meta(root, entry):
    root.mkdir(parents=True, exist_ok=True)
    meta_path = _skill_meta_path(root)
    data = _read_skill_meta(root)
    if entry is None:
        data.pop("qianji", None)
    else:
        data["qianji"] = entry
    if not data:
        try:
            meta_path.unlink()
        except FileNotFoundError:
            pass
        return
    tmp = meta_path.with_name(meta_path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, meta_path)


def _sha256_file(path):
    import hashlib
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _same_path(left, right):
    return (os.path.normcase(os.path.realpath(str(left)))
            == os.path.normcase(os.path.realpath(str(right))))


def _skill_link_target(dest):
    raw = os.readlink(dest)
    target = Path(raw)
    if not target.is_absolute():
        target = dest.parent / target
    return Path(os.path.normpath(str(target)))


def _classify_skill_install(dest, meta_entry):
    """missing / managed_link(_dangling) / foreign_link / managed_copy / foreign_dir / foreign_file"""
    if not os.path.lexists(dest):
        return "missing"
    if dest.is_symlink():
        target = _skill_link_target(dest)
        expected = meta_entry.get("source") if meta_entry else None
        managed = _same_path(target, _skill_source_dir()) or (
            expected and _same_path(target, expected))
        if managed:
            return "managed_link" if dest.exists() else "managed_link_dangling"
        return "foreign_link"
    if dest.is_dir():
        if meta_entry and meta_entry.get("method") == "copy":
            return "managed_copy"
        return "foreign_dir"
    return "foreign_file"


def _skill_temp_path(root, kind):
    return root / f".qianji-{kind}-{os.getpid()}"


def _install_skill_link(root, source_dir):
    tmp = _skill_temp_path(root, "link")
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(str(source_dir), str(tmp), target_is_directory=True)
    return tmp


def _install_skill_copy(root, source_dir):
    tmp = _skill_temp_path(root, "copy")
    if os.path.lexists(tmp):
        shutil.rmtree(tmp)
    shutil.copytree(source_dir, tmp)
    return tmp


def _replace_skill_target(dest, tmp):
    """把临时安装项放到目标位置；真实目录先备份，失败回滚。"""
    if not os.path.lexists(dest):
        os.replace(tmp, dest)
        return None
    if dest.is_symlink() or not dest.is_dir():
        try:
            os.replace(tmp, dest)
        except OSError:
            os.unlink(dest)
            os.replace(tmp, dest)
        return None
    backup = dest.with_name(f"qianji.backup-{time.strftime('%Y%m%d-%H%M%S')}")
    suffix = 1
    while os.path.lexists(backup):
        backup = dest.with_name(
            f"qianji.backup-{time.strftime('%Y%m%d-%H%M%S')}-{suffix}")
        suffix += 1
    os.replace(dest, backup)
    try:
        os.replace(tmp, dest)
    except OSError:
        os.replace(backup, dest)
        raise
    return backup


def _skill_status(dest, meta_entry, args):
    kind = _classify_skill_install(dest, meta_entry)
    source_file = _skill_source_path()
    package_version = _package_version()
    payload = {
        "destination": str(dest),
        "state": kind,
        "method": meta_entry.get("method"),
        "source": meta_entry.get("source") or str(_skill_source_dir()),
        "installed_version": meta_entry.get("version"),
        "package_version": package_version,
        "sha256_match": None,
    }
    if kind in ("managed_link", "managed_copy"):
        try:
            payload["sha256_match"] = (
                _sha256_file(dest / "SKILL.md") == _sha256_file(source_file))
        except OSError:
            payload["sha256_match"] = False
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"state: {kind}")
        print(f"method: {payload['method'] or '-'}")
        print(f"destination: {dest}")
        print(f"source: {payload['source']}")
        print(f"installed_version: {payload['installed_version'] or '-'}")
        print(f"package_version: {package_version}")
        if payload["sha256_match"] is not None:
            print(f"sha256_match: {str(payload['sha256_match']).lower()}")
    return 0 if kind in ("managed_link", "managed_copy") else 1


def _skill_uninstall(root, dest, meta_entry):
    kind = _classify_skill_install(dest, meta_entry)
    if kind == "missing":
        print("qianji skill 未安装")
        return 0
    if kind in ("managed_link", "managed_link_dangling"):
        os.unlink(dest)
    elif kind == "managed_copy":
        shutil.rmtree(dest)
    else:
        _safe_print(
            f"[SKILL_UNMANAGED] {dest} 不是 qianji 管理的安装（{kind}），"
            "未删除；请手动处理", file=sys.stderr)
        return 1
    _write_skill_meta(root, None)
    print(f"已移除 {dest}")
    return 0


def _package_version():
    from . import __version__
    return __version__


def cmd_skill(_client, args):
    """定位、打印、安装、检查或卸载随包 qianji skill（不访问上游）。"""
    source_dir = _skill_source_dir()
    source = source_dir / "SKILL.md"
    if not source.is_file():
        _safe_print(f"[SKILL_MISSING] 随包 skill 文件缺失：{source}", file=sys.stderr)
        return 1
    action = getattr(args, "skill_action", None)
    if action == "path":
        print(source)
        return 0
    if action == "print":
        sys.stdout.write(source.read_text(encoding="utf-8"))
        return 0

    root = _skill_root(getattr(args, "target", None))
    dest = root / "qianji"
    meta_entry = _read_skill_meta(root).get("qianji") or {}
    if action == "status":
        return _skill_status(dest, meta_entry, args)
    if action == "uninstall":
        return _skill_uninstall(root, dest, meta_entry)

    kind = _classify_skill_install(dest, meta_entry)
    if kind != "missing" and not args.force:
        _safe_print(
            f"[SKILL_EXISTS] {dest} 已存在（{kind}）；使用 --force 覆盖",
            file=sys.stderr)
        return 1
    if kind == "foreign_link":
        _safe_print(
            f"[SKILL_UNMANAGED] {dest} 是指向其他位置的软链，"
            "qianji 不会覆盖；请先手动处理", file=sys.stderr)
        return 1

    root.mkdir(parents=True, exist_ok=True)
    method = args.method
    actual = method
    if method == "auto":
        actual = "copy" if os.name == "nt" else "link"
    backup = None
    try:
        if actual == "link":
            try:
                tmp = _install_skill_link(root, source_dir)
            except OSError as exc:
                if method == "auto":
                    _safe_print(
                        "[SKILL_LINK_UNAVAILABLE] 软链创建失败"
                        f"（{exc}），已改用 copy；后续升级需重新安装 skill。",
                        file=sys.stderr)
                    actual = "copy"
                    tmp = _install_skill_copy(root, source_dir)
                else:
                    _safe_print(
                        f"[SKILL_LINK_UNSUPPORTED] 无法创建软链：{exc}；"
                        "可改用 --method copy", file=sys.stderr)
                    return 1
        else:
            tmp = _install_skill_copy(root, source_dir)
        backup = _replace_skill_target(dest, tmp)
    except OSError as exc:
        _safe_print(f"[SKILL_INSTALL_FAILED] {exc}", file=sys.stderr)
        return 1

    _write_skill_meta(root, {
        "method": actual,
        "source": str(source_dir),
        "version": _package_version(),
        "sha256": _sha256_file(source),
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    })
    print(f"method: {actual}")
    print(f"destination: {dest}")
    print(f"source: {source_dir}")
    if backup is not None:
        print(f"backup: {backup}")
    print(dest / "SKILL.md")
    return 0


def cmd_status(client, args):
    init = client.client_init()
    configs = init.get("userconfigs") or {}
    books = [
        {"bookid": str(b.get("bookid")), "name": b.get("name")}
        for b in init.get("books", []) if isinstance(b, dict)
    ]
    source = getattr(client, "credential_source", None)
    profile = getattr(client, "profile", None) or {}
    lines = [
        "已登录",
        f"凭证来源：{source or '未知'}（token 不显示）",
        f"设备画像：{profile.get('name', 'default')}",
        f"主币种：{configs.get('mcurrency')}",
        f"账本 {len(books)} 个：",
    ] + [f" - {b['name']}（bookid={b['bookid']}）" for b in books]
    emit(args, {"logged_in": True, "credential_source": source,
                "profile": profile.get("name", "default"),
                "main_currency": configs.get("mcurrency"),
                "books": books, "book_count": len(books)}, "\n".join(lines))
    return 0


def cmd_books(client, args):
    books = client.book_list(include_hidden=bool(args.hidden))
    out = [{"bookid": str(b.get("bookid")), "name": b.get("name")} for b in books]
    lines = [f"账本 {len(out)} 个："] + \
        [f" - {b['name']}（bookid={b['bookid']}）" for b in out]
    emit(args, {"list": out, "count": len(out)}, "\n".join(lines))
    return 0


def _pull(client, args):
    pull_id, filter_id = resolve_book(client, getattr(args, "book", None))
    result = client.sync_pull_all(pull_id)
    return result, filter_id


def _pull_cached(client, args):
    """bills --cache：本地缓存 + 服务端水位增量。缓存只用于读。"""
    pull_id, filter_id = resolve_book(client, getattr(args, "book", None))
    uid = str(client.session.get("uid") or "")
    cache = None if getattr(args, "cache_rebuild", False) else \
        state.load_bill_cache(uid, pull_id)
    delta = client.sync_pull_since(cache["lasttimes"] if cache else None, pull_id)
    bills = dict(cache["bills"]) if cache else {}
    cats = dict(cache["categories"]) if cache else {}
    for raw in delta["changes"]:
        bills[str(raw.get("id"))] = raw
    for did in delta["deletes"]:
        bills.pop(str(did), None)
    for raw in delta["categories"]:
        cats[f"{raw.get('bookid')}:{raw.get('id')}"] = raw
    state.save_bill_cache(uid, pull_id, delta["lasttimes"], bills, cats)
    _safe_print(
        f"[CACHE] {'增量' if cache else '全量重建'}：变更 {len(delta['changes'])} 条、"
        f"删除 {len(delta['deletes'])} 条；缓存共 {len(bills)} 条",
        file=sys.stderr)
    result = {
        "bills": [normalize_bill(b) for b in bills.values()],
        "categories": [normalize_category(c) for c in cats.values()],
    }
    return result, filter_id


def cmd_bills(client, args):
    if args.limit < 0:
        raise QianjiError("PARAM", "--limit 不能为负数")
    if getattr(args, "cache", False) or getattr(args, "cache_rebuild", False):
        result, filter_id = _pull_cached(client, args)
    else:
        result, filter_id = _pull(client, args)
    date_from, date_to = resolve_range(args)
    # 分类名以全量目录为准：sync 只回子集，挂在新子分类下的账单会显示空名。
    cats = _category_names(
        list(result["categories"]) + list(client.list_categories(bookid=None)))
    rows = []
    for b in result["bills"]:
        if filter_id is not None and str(b.get("bookid")) != filter_id:
            continue
        d = bill_date(b["time"])
        if date_from and d < date_from:
            continue
        if date_to and d > date_to:
            continue
        rows.append((b, d))
    rows.sort(key=lambda x: (x[0]["time"], x[0]["id"]))
    total = len(rows)
    shown = rows[: args.limit] if args.limit else rows
    lines = []
    payload_list = []
    asset_cur = None
    for b, d in shown:
        label = TYPE_LABELS.get(b["type"], f"类型{b['type']}")
        cate = _category_name(cats, b.get("bookid"), b.get("cateid"))
        desc = b.get("desc") or b.get("remark") or ""
        money_text = str(b["money"])
        curr = (b.get("extra") or {}).get("curr") if isinstance(b.get("extra"), dict) else None
        if isinstance(curr, dict) and curr.get("ss"):
            if asset_cur is None:
                asset_cur = _asset_currency_map(client)
            if int(b["type"]) in (2, 3):
                tgt = f"{curr.get('tv')} {curr.get('ts')}" if curr.get("ts") else money_text
                money_text = f"{curr.get('sv')} {curr.get('ss')} → {tgt}"
            else:
                acur = asset_cur.get(str(b.get("assetid")), "")
                money_text = f"原币 {curr.get('sv')} {curr.get('ss')} → {money_text} {acur}".rstrip()
        lines.append(
            f"{d}  {_clean_for_terminal(label, 40):<6} "
            f"{_clean_for_terminal(cate, 60):<10} {_clean_for_terminal(money_text, 80):>12}  "
            f"{_clean_for_terminal(desc)}")
        item = dict(b)
        item["date"] = d
        item["category_name"] = cate
        payload_list.append(item)
    header = f"共 {total} 笔" + (f"，显示前 {len(shown)} 笔" if total > len(shown) else "")
    emit(args, {"total": total, "returned": len(shown), "list": payload_list},
         header + ("\n" + "\n".join(lines) if lines else ""))
    return 0


def cmd_categories(client, args):
    _pull_id, filter_id = resolve_book(client, getattr(args, "book", None))
    # 全量目录（/category/listv2）：sync 只带子集，新建子分类不在里面。
    # 顺序为目录树序：父分类后紧跟其子分类，不再按 (level, id) 平铺排序。
    cats = client.list_categories(bookid=filter_id)
    lines = [
        f"{'  ' * ((c.get('level') or 1) - 1)}"
        f"{_clean_for_terminal(c.get('name'))}（id={_clean_for_terminal(c.get('id'), 40)}）"
        for c in cats
    ]
    emit(args, {"list": cats, "count": len(cats)},
         f"分类 {len(cats)} 个：\n" + "\n".join(lines))
    return 0


def cmd_budget(client, args):
    _pull_id, filter_id = resolve_book(client, getattr(args, "book", None))
    bookid = filter_id if filter_id is not None else "-1"
    if args.year and not args.month:
        result = client.budget_list(bookid=bookid, kind="year", year=args.year)
        title = f"{args.year} 年预算"
    else:
        if args.month:
            y, m = (int(x) for x in args.month.split("-"))
        else:
            import datetime
            now = datetime.datetime.now()
            y, m = now.year, now.month
        result = client.budget_list(bookid=bookid, kind="month", year=y, month=m)
        title = f"{y}-{m:02d} 月预算"
    lines = [title + "："]
    for b in result["list"]:
        name = b.get("catename") or b.get("name") or "总预算"
        lines.append(f" - {name}：预算 {b['money']}｜已用 {b['used']}｜剩余 {b['remaining']}")
    if not result["list"]:
        lines.append("（无预算数据）")
    emit(args, result, "\n".join(lines))
    return 0


def _load_image_args(paths):
    try:
        return load_images(paths)
    except ImageError as exc:
        raise QianjiError(exc.code, exc.message) from exc


def cmd_add(client, args):
    import datetime

    if getattr(args, "income", False) and getattr(args, "reimbursable", False):
        raise QianjiError("PARAM", "--income 与 --reimbursable 互斥，请只选择一种账单类型")
    bill_type = 1 if args.income else (5 if getattr(args, "reimbursable", False) else 0)
    images = _load_image_args(getattr(args, "image", None))
    _pull_id, filter_id = resolve_book(client, args.book)
    bookid = filter_id if filter_id is not None else "-1"
    cate = client.resolve_category(bookid, args.category, bill_type)
    when = None
    if args.date:
        tz = datetime.timezone(datetime.timedelta(hours=8))
        try:
            d = datetime.datetime.strptime(args.date, "%Y-%m-%d")
        except ValueError:
            raise QianjiError("PERIOD", f"日期格式应为 YYYY-MM-DD：{args.date}")
        when = int(d.replace(hour=12, tzinfo=tz).timestamp())
    asset = None
    if getattr(args, "asset", None) not in (None, "", "-1"):
        asset = _resolve_asset(client, args.asset)
    if args.remark:
        dups = _find_recent_duplicates(
            client, args.money, args.remark, when,
            currency=getattr(args, "currency", None))
        if dups:
            desc = "；".join(
                f"账单 {d['id']}（{d['date']} {d['money']} {d['remark']}）" for d in dups)
            if not getattr(args, "confirm", False):
                _safe_print(
                    f"[DUPLICATE_WARNING] 近 {DUPLICATE_WINDOW_DAYS} 天已有同金额同备注同日账单："
                    f"{desc}；--confirm 时会被拒绝，除非加 --allow-duplicate",
                    file=sys.stderr)
            elif not getattr(args, "allow_duplicate", False):
                raise QianjiError(
                    "DUPLICATE_SUSPECT",
                    f"近 {DUPLICATE_WINDOW_DAYS} 天已有同金额同备注同日账单，已拒绝写入："
                    f"{desc}。确认不是重复请加 --allow-duplicate")
    created = client.create_bill(
        bookid=bookid, cateid=str(cate["id"]), money=args.money,
        bill_type=bill_type, remark=args.remark or "", when=when,
        currency=getattr(args, "currency", None),
        base_money=getattr(args, "base_money", None),
        tags=_parse_tags(getattr(args, "tags", None)),
        assetid=str(asset["id"]) if asset else "-1",
        images=images or None,
        account_amount=getattr(args, "account_amount", None),
        flag=getattr(args, "flag", None),
    )
    created["category_name"] = cate.get("name")
    created["bookid"] = bookid
    if asset:
        created["asset_name"] = asset.get("name")
    label = "收入" if bill_type == 1 else "支出"
    if created.get("currency"):
        curr = created.get("curr") or {}
        acct_cur = curr.get("ts") if asset and curr.get("ts") != curr.get("bs") else \
            (curr.get("ss") if asset else curr.get("bs"))
        money_desc = (f"{created['source_money']} {created['currency']}"
                      f" → 账单金额 {created['money']} {acct_cur or ''}"
                      f"（本位币 {curr.get('bv')} {curr.get('bs')}）")
        if created.get("estimated"):
            money_desc += f"［按当前汇率估算：{','.join(created.get('estimated_fields') or [])}］"
    else:
        money_desc = f"{created['money']} 元"
    human = (f"已记账并核验通过：{label} {money_desc}"
             f"｜分类 {cate.get('name')}｜账本 {bookid}"
             f"｜备注 {created['remark'] or '（无）'}｜账单 ID {created['id']}")
    if asset:
        human += f"\n资产：{asset.get('name')}（{asset.get('id')}）" + \
            _balance_text(created.get("balance_check"))
    if created.get("images"):
        human += f"\n图片 {len(created['images'])} 张已上传并核验：" + "、".join(created["images"])
    emit(args, created, human)
    return 0


def _balance_text(check):
    if not check:
        return ""
    if check.get("verified"):
        return (f"｜余额 {check.get('before')} → {check.get('after')}"
                f"（变化 {check.get('actual_delta')}，核验通过）")
    return (f"｜余额未核验（balance_verified=false）：{check.get('reason')}"
            f"；预期变化 {check.get('expected_delta')}，实际 {check.get('actual_delta')}")


def _find_recent_duplicates(client, money, remark, when, currency=None):
    """近 N 天（按服务端变更水位）里同金额、同备注、同日的账单。"""
    from decimal import Decimal, InvalidOperation

    now = int(time.time())
    since = now - DUPLICATE_WINDOW_DAYS * 86400
    pulled = client.sync_pull_since({"-1": str(since)}, "-1")
    deleted = {str(d) for d in pulled["deletes"]}
    target_date = bill_date(int(when) if when is not None else now)
    try:
        amount = Decimal(str(money))
    except InvalidOperation:
        return []
    found = []
    for raw in pulled["changes"]:
        bid = str(raw.get("id"))
        if bid in deleted or str(raw.get("remark") or "") != str(remark):
            continue
        try:
            btime = int(raw.get("time"))
            moneys = {Decimal(str(raw.get("money")))}
            curr = (raw.get("extra") or {}).get("curr") if isinstance(
                raw.get("extra"), dict) else None
            if currency and isinstance(curr, dict) and curr.get("sv") is not None:
                moneys.add(Decimal(str(curr.get("sv"))))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if amount in moneys and bill_date(btime) == target_date:
            found.append({"id": bid, "date": target_date,
                          "money": str(raw.get("money")), "remark": raw.get("remark")})
    return found


def _parse_tags(tags_arg):
    """逗号分隔的标签 ID 列表 → list[str]；未给返回 None（不改动），
    给空串返回 []（清空标签）。"""
    if tags_arg is None:
        return None
    return [s.strip() for s in str(tags_arg).split(",") if s.strip()]


def _date_when(date_str):
    if not date_str:
        return None
    import datetime

    tz = datetime.timezone(datetime.timedelta(hours=8))
    try:
        d = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise QianjiError("PERIOD", f"日期格式应为 YYYY-MM-DD：{date_str}")
    return int(d.replace(hour=12, tzinfo=tz).timestamp())


def cmd_edit(client, args):
    if getattr(args, "income", False) and getattr(args, "expense", False):
        raise QianjiError("PARAM", "--income 与 --expense 互斥，请只选择一种账单类型")
    bill_type = None
    if args.income:
        bill_type = 1
    elif args.expense:
        bill_type = 0
    cateid = None
    if args.category:
        raw = client._find_raw_bill(args.id)
        final_type = bill_type if bill_type is not None else int(raw.get("type", 0))
        cate = client.resolve_category(str(raw.get("bookid")), args.category, final_type)
        cateid = str(cate["id"])
    images = _load_image_args(getattr(args, "image", None))
    assetid = None
    if getattr(args, "asset", None) not in (None, ""):
        assetid = "-1" if str(args.asset) == "-1" else \
            str(_resolve_asset(client, args.asset)["id"])
    updated = client.update_bill(
        args.id, money=args.money, cateid=cateid, bill_type=bill_type,
        remark=args.remark, when=_date_when(args.date),
        tags=_parse_tags(getattr(args, "tags", None)),
        flag=args.flag if getattr(args, "flag", None) is not None else None,
        assetid=assetid,
        add_images=images or None,
        clear_images=bool(getattr(args, "clear_images", False)),
        account_amount=getattr(args, "account_amount", None),
        base_money=getattr(args, "base_money", None),
        estimate=bool(getattr(args, "estimate", False)),
    )
    human = f"已改账并核验通过：{updated['money']} 元｜账单 ID {updated['id']}"
    if images or getattr(args, "clear_images", False):
        human += f"\n图片（核验后）{len(updated.get('images') or [])} 张"
    if updated.get("curr"):
        c = updated["curr"]
        human += (f"\n币种：原币 {c.get('sv')} {c.get('ss')}｜本位币 {c.get('bv')} {c.get('bs')}"
                  + (f"｜目标 {c.get('tv')} {c.get('ts')}" if c.get("ts") else ""))
        if updated.get("estimated"):
            human += f"［按当前汇率估算：{','.join(updated.get('estimated_fields') or [])}］"
    for check in updated.get("balance_checks") or []:
        human += f"\n资产 {check.get('asset_name') or check.get('asset_id')}" + \
            _balance_text(check)
    emit(args, updated, human)
    return 0


def cmd_delete(client, args):
    deleted = client.delete_bill(args.id)
    emit(args, deleted,
         f"已删除并核验通过：{deleted['money']} 元｜{deleted['remark'] or '（无备注）'}｜账单 ID {deleted['id']}")
    return 0


def _asset_currency_map(client):
    try:
        base = client.base_currency()
        return {str(a.get("id")): fx_mod.asset_currency(a, base)
                for a in client.list_assets(include_hidden=True)}
    except QianjiError:
        return {}


def cmd_assets(client, args):
    assets = client.list_assets(include_hidden=args.all)
    if getattr(args, "fx", False):
        return _assets_fx(client, args, assets)
    if args.json:
        emit(args, assets, "")
        return 0
    if not assets:
        print("没有资产账户")
        return 0
    for a in assets:
        print(f"{_clean_for_terminal(a.get('name'))}｜"
              f"{_clean_for_terminal(a.get('groupname'))}｜"
              f"余额 {_clean_for_terminal(a.get('money', '?'), 40)}｜"
              f"ID {_clean_for_terminal(a['id'], 80)}")
    return 0


def _assets_fx(client, args, assets):
    base = client.base_currency()
    summary = fx_mod.fx_summary(assets, client._price_map(), base)
    if args.json:
        emit(args, summary, "")
        return 0
    lines = [f"本位币 {base}；按当前 baseprice 折算"]
    for r in summary["assets"]:
        tags = []
        if not r["incount"]:
            tags.append("不计入总资产")
        if r["liability"]:
            tags.append("负债")
        lines.append(
            f"{_clean_for_terminal(r['name'])}｜{r['money']} {r['currency']}"
            f"｜≈ {r['base_value'] if r['base_value'] is not None else '?'} {base}"
            + (f"｜{'、'.join(tags)}" if tags else ""))
    lines.append("按币种合计：")
    for c in summary["by_currency"]:
        lines.append(f"  {c['currency']}：{c['money']}（{c['count']} 个）≈ {c['base_value']} {base}")
    tot = summary["totals"]
    lines.append(f"总计（计入总资产）：资产 {tot['assets']}｜负债 {tot['liabilities']}"
                 f"｜净值 {tot['net']} {base}；不计入总资产 {tot['not_counted']} {base}")
    if summary["missing_price"]:
        lines.append("缺少汇率的币种：" + "、".join(summary["missing_price"]))
    emit(args, summary, "\n".join(lines))
    return 0


def cmd_fx_audit(client, args):
    assets = client.list_assets(include_hidden=True)
    if getattr(args, "asset", None):
        target = _resolve_asset(client, args.asset)
        assets = [a for a in assets if str(a.get("id")) == str(target["id"])]
    base = client.base_currency()
    bills = client.sync_pull_raw("-1")["bills"]
    result = fx_mod.recompute_balances(assets, bills)
    names = {str(a.get("id")): a.get("name") for a in assets}
    curs = {str(a.get("id")): fx_mod.asset_currency(a, base) for a in assets}
    for row in result["assets"]:
        row["name"] = names.get(row["id"])
        row["currency"] = curs.get(row["id"])
    from decimal import Decimal as _D
    mismatched = [r for r in result["assets"] if _D(r["diff"]) != 0]
    result["summary"] = {"assets": len(result["assets"]), "mismatched": len(mismatched),
                         "bills_scanned": len(bills)}
    result["note"] = ("差额非 0 可能来自不生成账单的余额校准、未确认类型的账单或历史录入口径，"
                      "此处不下结论。")
    lines = ["资产｜币种｜实际余额｜账单重算｜差额｜账单数"]
    for r in result["assets"]:
        lines.append(f"{_clean_for_terminal(r['name'])}｜{r['currency']}｜{r['actual']}｜"
                     f"{r['recomputed']}｜{r['diff']}｜{r['bills']}"
                     + (f"｜其中 {r['tv_mismatch_bills']} 笔 money≠到账金额 tv"
                        f"（若按 tv 记差额 {r['diff_if_tv']}）" if r.get("tv_mismatch_bills") else "")
                     + ("" if r["initmoney"] is not None else "｜（无 initmoney，按 0 起算）"))
    lines.append(f"共 {len(result['assets'])} 个资产，差额非 0 的 {len(mismatched)} 个；"
                 f"扫描账单 {len(bills)} 笔")
    if result["unknown_types"]:
        lines.append("未计入的账单类型（含义未确认）：" + "，".join(
            f"type {k}: {v} 笔" for k, v in sorted(result["unknown_types"].items())))
    lines.append(result["note"])
    emit(args, result, "\n".join(lines))
    return 0


def cmd_currencies(client, args):
    rows = client.currencies()
    base = client.base_currency()
    if args.json:
        emit(args, {"base": base, "currencies": rows}, "")
        return 0
    print(f"本位币：{_clean_for_terminal(base, 20)}")
    for r in rows:
        mark = "（本位币）" if r["symbol"] == base else ""
        print(f"{_clean_for_terminal(r['symbol'], 20)}｜"
              f"{_clean_for_terminal(r.get('name'))}｜"
              f"baseprice {_clean_for_terminal(r.get('baseprice'), 40)}{mark}")
    return 0


_TYPE_WORDS = {"支出": 0, "收入": 1, "待报销": 5, "0": 0, "1": 1, "5": 5,
               "expense": 0, "income": 1, "reimbursable": 5}


def cmd_import(client, args):
    import csv as csv_mod

    asset_memo = {}
    try:
        specs, errors = [], []
        with _open_import_input(args.file, text=True) as fh:
            reader = csv_mod.DictReader(fh)
            fields = set(reader.fieldnames or [])
            required = {"date", "type", "money", "category"}
            missing = sorted(required - fields)
            if missing:
                raise QianjiError(
                    "IMPORT_FORMAT",
                    "CSV 缺少必需列：" + "、".join(missing))
            for i, row in enumerate(reader, start=2):
                if i > IMPORT_MAX_LINES + 1:
                    raise QianjiError(
                        "IMPORT_TOO_MANY_LINES",
                        f"导入文件超过 {IMPORT_MAX_LINES} 行上限")
                try:
                    raw_type = str(row.get("type") or "支出").strip()
                    if raw_type not in _TYPE_WORDS:
                        raise QianjiError("TYPE", f"类型无法识别：{raw_type}")
                    bill_type = _TYPE_WORDS[raw_type]
                    book_arg = (row.get("book") or "").strip() or args.book
                    _pull_id, filter_id = resolve_book(client, book_arg)
                    bookid = filter_id if filter_id is not None else "-1"
                    category = str(row.get("category") or "").strip()
                    if not category:
                        raise QianjiError("CATEGORY", "缺少 category 列值")
                    cate = client.resolve_category(bookid, category, bill_type)
                    money = str(row.get("money") or "").strip()
                    if not money:
                        raise QianjiError("MONEY", "缺少 money 列值")
                    currency = str(row.get("currency") or "").strip() or None
                    base_money = str(row.get("base_money") or "").strip() or None
                    asset_arg = str(row.get("asset") or "").strip() or \
                        (getattr(args, "asset", None) or "-1")
                    if asset_arg not in asset_memo:
                        asset_memo[asset_arg] = "-1" if str(asset_arg) == "-1" \
                            else str(_resolve_asset(client, asset_arg)["id"])
                    assetid = asset_memo[asset_arg]
                    specs.append({
                        "assetid": assetid,
                        "bookid": bookid, "cateid": str(cate["id"]), "money": money,
                        "bill_type": bill_type,
                        "remark": str(row.get("remark") or "").strip(),
                        "when": _date_when(str(row.get("date") or "").strip() or None),
                        "currency": currency, "base_money": base_money,
                        "account_amount": str(row.get("account_amount") or "").strip() or None,
                        "flag": (str(row.get("flag") or "").strip()
                                 or getattr(args, "flag", None)) or None,
                    })
                except QianjiError as exc:
                    errors.append(f"第 {i} 行：{exc}")
    except UnicodeDecodeError as exc:
        raise QianjiError("IMPORT_FORMAT", "导入文件必须是 UTF-8 编码的 CSV") from exc
    except csv_mod.Error as exc:
        raise QianjiError("IMPORT_FORMAT", f"CSV 解析失败：{exc}") from exc
    if not specs and not errors:
        raise QianjiError("FILE", "CSV 没有数据行")
    if errors:
        raise QianjiError("IMPORT", "导入前校验未通过，已整体放弃：\n" + "\n".join(errors))
    created = client.create_bills(specs)
    from decimal import Decimal
    total = sum(Decimal(str(b["money"])) for b in created)
    human = (f"已批量导入并逐笔核验通过：{len(created)} 笔｜本位币金额合计 {total:.2f}\n"
             + "\n".join(f"  账单 ID {b['id']}｜{b['money']}｜{b['remark'] or '（无备注）'}"
                         for b in created))
    checks = {b["balance_check"]["asset_id"]: b["balance_check"]
              for b in created if b.get("balance_check")}
    for check in checks.values():
        human += (f"\n资产 {check.get('asset_name') or check.get('asset_id')}"
                  + _balance_text(check))
    emit(args, {"bills": created, "count": len(created),
                "balance_checks": list(checks.values())}, human)
    return 0


def cmd_asset_add(client, args):
    if getattr(args, "credit", False):
        created = client.create_credit_asset(
            name=args.name, money=args.money,
            statedate=args.statedate, paydate=args.paydate,
            statein=args.statein, limit=args.limit,
            currency=args.currency,
        )
        human = (f"已创建信用卡资产并核验通过：{created.get('name')}｜"
                 f"账单日 {created.get('credit_parsed', {}).get('statedate')}｜"
                 f"还款日 {created.get('credit_parsed', {}).get('paydate')}｜"
                 f"出账日归属 {'上一期' if str(created.get('credit_parsed', {}).get('statein')) == '1' else '当期'}｜"
                 f"额度 {created.get('credit_parsed', {}).get('limit')}｜资产 ID {created['id']}")
        emit(args, created, human)
        return 0
    created = client.submit_asset(
        name=args.name, money=args.money, asset_type=args.type,
        currency=args.currency, icon=args.icon, color=args.color,
        remark=args.remark,
    )
    human = (f"已创建资产并核验通过：{created.get('name')}｜余额 {created.get('money')}"
             f"｜币种 {created.get('currency')}｜资产 ID {created['id']}")
    emit(args, created, human)
    return 0


def cmd_asset_edit(client, args):
    if all(v is None for v in (args.name, args.money, args.icon, args.color, args.remark)):
        raise QianjiError("PARAM", "至少提供一项要修改的内容")
    updated = client.submit_asset(
        asset_id=args.id, name=args.name, money=args.money,
        icon=args.icon, color=args.color, remark=args.remark,
    )
    human = (f"已修改资产并核验通过：{updated.get('name')}｜余额 {updated.get('money')}"
             f"｜资产 ID {updated['id']}")
    emit(args, updated, human)
    return 0


def _resolve_asset(client, arg):
    assets = client.list_assets(include_hidden=True)
    by_id = [a for a in assets if str(a.get("id")) == str(arg)]
    if by_id:
        return by_id[0]
    named = [a for a in assets if a.get("name") == arg]
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        candidates = "；".join(
            f"id={a.get('id')}，name={a.get('name')}" for a in named)
        raise QianjiError(
            "ASSET_AMBIGUOUS",
            f"资产名称「{arg}」不唯一，请改用资产 ID。候选：{candidates}")
    names = "、".join(str(a.get("name")) for a in assets)
    raise QianjiError("ASSET_NOT_FOUND", f"找不到资产「{arg}」。现有资产：{names}")


def _resolve_category_id(client, bookid, arg, bill_type):
    cate = client.resolve_category(bookid, arg, bill_type)
    return str(cate["id"])


def cmd_transfer(client, args, credit=False):
    _pull_id, filter_id = resolve_book(client, args.book)
    bookid = filter_id if filter_id is not None else "-1"
    src = _resolve_asset(client, args.from_asset)
    dst = _resolve_asset(client, args.to_asset)
    created = client.create_transfer(
        bookid=bookid, from_id=src["id"], target_id=dst["id"],
        money=args.money, fee=args.fee or 0, discount=args.discount or 0,
        remark=args.remark or "", when=_date_when(args.date), credit=credit,
        to_amount=getattr(args, "to_amount", None),
        estimate=bool(getattr(args, "estimate", False)),
        base_money=getattr(args, "base_money", None),
    )
    label = "信用卡还款" if credit else "转账"
    human = (f"已{label}并核验通过：{src.get('name')} → {dst.get('name')}"
             f"｜出账 {created['money']} {created.get('from_currency') or ''}"
             f"｜入账 {created.get('target_amount', created['stored_money'])}"
             f" {created.get('target_currency') or ''}"
             f"｜账单 ID {created['id']}")
    if created.get("estimated"):
        human += f"［按当前汇率估算：{','.join(created.get('estimated_fields') or [])}］"
    if created.get("balance_checks"):
        human += "｜两端余额核验通过"
    emit(args, created, human)
    return 0


def cmd_repay(client, args):
    return cmd_transfer(client, args, credit=True)


def cmd_asset_delete(client, args):
    try:
        asset = _resolve_asset(client, args.id)
    except QianjiError as exc:
        if exc.code != "ASSET_NOT_FOUND":
            raise
        # 已结清的借贷不在普通资产列表里，回退到借贷列表解析
        asset = _resolve_loan(client, args.id)
    out = client.delete_asset(asset["id"])
    human = f"已删除资产并核验通过：{out.get('name')}｜资产 ID {out['id']}"
    emit(args, out, human)
    return 0


def cmd_category_add(client, args):
    _pull_id, filter_id = resolve_book(client, args.book)
    bookid = filter_id if filter_id is not None else "-1"
    cate_type = 1 if args.income else 0
    parent_id = None
    if getattr(args, "parent", None):
        parent_id = _resolve_category_id(client, bookid, args.parent, cate_type)
    created = client.create_category(
        name=args.name, cate_type=cate_type,
        bookid=bookid, icon=args.icon, parent_id=parent_id,
    )
    label = "收入" if args.income else "支出"
    human = (f"已创建{label}分类并核验通过：{created.get('name')}"
             f"｜账本 {bookid}｜分类 ID {created['id']}"
             + (f"｜父分类 {args.parent}" if parent_id else "")
             + f"｜{CATEGORY_SYNC_NOTE}")
    emit(args, created, human)
    return 0


def cmd_category_edit(client, args):
    updated = client.update_category(args.id, name=args.name, icon=args.icon)
    human = (f"已修改分类并核验通过：{updated.get('name')}｜分类 ID {updated['id']}")
    emit(args, updated, human)
    return 0


def cmd_category_delete(client, args):
    out = client.delete_category(args.id)
    human = f"已删除分类并核验通过：分类 ID {out['id']}"
    emit(args, out, human)
    return 0


def cmd_batch_modify(client, args):
    ids = [s.strip() for s in str(args.ids).split(",") if s.strip()]
    category_id = None
    if args.category:
        _pull_id, filter_id = resolve_book(client, args.book)
        bookid = filter_id if filter_id is not None else "-1"
        bill_type = 1 if args.income else 0
        category_id = _resolve_category_id(client, bookid, args.category, bill_type)
    bookid = None
    if args.book:
        _pull_id, filter_id = resolve_book(client, args.book)
        bookid = filter_id if filter_id is not None else "-1"
    out = client.batch_modify_bills(
        ids, category_id=category_id, remark=args.remark,
        when=_date_when(args.date), bookid=bookid,
        tags=_parse_tags(getattr(args, "tags", None)),
        flag=args.flag if getattr(args, "flag", None) is not None else None)
    human = f"已批量改账并核验通过：{out['modified']} 笔"
    emit(args, out, human)
    return 0


def cmd_batch_delete(client, args):
    ids = [s.strip() for s in str(args.ids).split(",") if s.strip()]
    out = client.batch_delete_bills(ids)
    human = f"已批量删账并核验通过：{out['deleted']} 笔"
    emit(args, out, human)
    return 0


def cmd_asset_hide(client, args):
    asset = _resolve_asset(client, args.id)
    out = client.set_asset_hidden(asset["id"], True)
    human = f"已隐藏资产并核验通过：{asset.get('name')}"
    emit(args, out, human)
    return 0


def cmd_asset_show(client, args):
    asset = _resolve_asset(client, args.id)
    out = client.set_asset_hidden(asset["id"], False)
    human = f"已恢复显示资产并核验通过：{asset.get('name')}"
    emit(args, out, human)
    return 0


def cmd_savings(client, args):
    plans = client.list_saving_plans()
    if args.json:
        emit(args, {"plans": plans}, "")
        return 0
    if not plans:
        print("（暂无存钱计划）")
    for p in plans:
        plan_id = p.get("planid")
        if plan_id in (None, ""):
            plan_id = p.get("id")
        if plan_id in (None, ""):
            plan_id = p.get("planId")
        print(f"{_clean_for_terminal(p.get('name'))}｜"
              f"{_clean_for_terminal(plan_id, 80)}")
    return 0


def cmd_repeats(client, args):
    tasks = client.list_repeat_tasks()
    emit(args, {"tasks": tasks}, "")
    if not args.json:
        if not tasks:
            print("（暂无周期记账任务）")
        for t in tasks:
            print(_clean_for_terminal(json.dumps(t, ensure_ascii=False), 160))
    return 0


def cmd_installments(client, args):
    plans = client.list_installments()
    emit(args, {"plans": plans}, "")
    if not args.json:
        if not plans:
            print("（暂无分期计划）")
        for p in plans:
            print(_clean_for_terminal(json.dumps(p, ensure_ascii=False), 160))
    return 0


def cmd_tags(client, args):
    groups = client.list_tags()
    if args.json:
        emit(args, {"groups": groups}, "")
        return 0
    if not groups:
        print("（暂无标签组）")
        return 0
    for g in groups:
        print(f"组 {_clean_for_terminal(g.get('name'))}（"
              f"{_clean_for_terminal(g.get('id'), 80)}）")
        for t in g.get("tags") or []:
            print(f"  - {_clean_for_terminal(t.get('name'))}（"
                  f"{_clean_for_terminal(t.get('id'), 80)}）"
                  f"{_clean_for_terminal(t.get('color'), 40)}")
    return 0


def _resolve_tag_group(client, arg):
    groups = client.list_tags()
    by_id = [g for g in groups if str(g.get("id")) == str(arg)]
    if by_id:
        return by_id[0]
    named = [g for g in groups if g.get("name") == arg]
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        candidates = "；".join(
            f"id={g.get('id')}，name={g.get('name')}" for g in named)
        raise QianjiError(
            "TAG_GROUP_AMBIGUOUS",
            f"标签组名称「{arg}」不唯一，请改用标签组 ID。候选：{candidates}")
    raise QianjiError("TAG", f"找不到标签组「{arg}」")


def cmd_tag_group_add(client, args):
    created = client.create_tag_group(args.name)
    human = f"已创建标签组并核验通过：{created.get('name')}｜组 ID {created['id']}"
    emit(args, created, human)
    return 0


def cmd_tag_group_edit(client, args):
    updated = client.update_tag_group(args.id, args.name)
    human = f"已修改标签组并核验通过：{updated.get('name')}｜组 ID {updated['id']}"
    emit(args, updated, human)
    return 0


def cmd_tag_group_delete(client, args):
    out = client.delete_tag_group(args.id)
    human = f"已删除标签组并核验通过：组 ID {out['id']}"
    emit(args, out, human)
    return 0


def cmd_tag_add(client, args):
    group = _resolve_tag_group(client, args.group)
    created = client.create_tag(args.name, group["id"], color=args.color or "#3B82F6")
    human = (f"已创建标签并核验通过：{created.get('name')}"
             f"｜组 {group.get('name')}｜标签 ID {created['id']}")
    emit(args, created, human)
    return 0


def cmd_tag_edit(client, args):
    group_id = None
    if getattr(args, "group", None):
        group_id = _resolve_tag_group(client, args.group)["id"]
    updated = client.update_tag(args.id, name=args.name, color=args.color,
                                group_id=group_id)
    human = f"已修改标签并核验通过：{updated.get('name')}｜标签 ID {updated['id']}"
    emit(args, updated, human)
    return 0


def cmd_tag_delete(client, args):
    out = client.delete_tag(args.id)
    human = f"已删除标签并核验通过：标签 ID {out['id']}"
    emit(args, out, human)
    return 0


def cmd_tag_archive(client, args):
    out = client.archive_tag(args.id)
    human = f"已归档标签并核验通过：标签 ID {out['id']}"
    emit(args, out, human)
    return 0


def cmd_debts(client, args):
    rows = client.list_debts()
    if args.json:
        emit(args, rows, "")
        return 0
    if not rows:
        print("没有借入/借出记录")
        return 0
    for r in rows:
        print(f"{_clean_for_terminal(r['direction'], 40)}｜"
              f"{_clean_for_terminal(r.get('name'))}｜"
              f"金额 {_clean_for_terminal(r.get('money', '?'), 40)}｜"
              f"状态 {_clean_for_terminal(r['loan_status'], 20)}｜"
              f"ID {_clean_for_terminal(r['id'], 80)}")
    return 0


def _resolve_loan(client, arg):
    rows = client.list_debts()
    by_id = [r for r in rows if str(r.get("id")) == str(arg)]
    if by_id:
        return by_id[0]
    named = [r for r in rows if r.get("name") == arg]
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        candidates = "；".join(
            f"id={r.get('id')}，name={r.get('name')}" for r in named)
        raise QianjiError(
            "LOAN_AMBIGUOUS",
            f"借贷名称「{arg}」不唯一，请改用借贷 ID。候选：{candidates}")
    names = "、".join(str(r.get("name")) for r in rows)
    raise QianjiError("LOAN_NOT_FOUND", f"找不到借贷「{arg}」。现有借贷：{names or '（无）'}")


def cmd_loan_add(client, args):
    _pull_id, filter_id = resolve_book(client, args.book)
    bookid = filter_id if filter_id is not None else "-1"
    counterparty_id = None
    if args.counterparty:
        counterparty_id = _resolve_asset(client, args.counterparty)["id"]
    created = client.create_loan(
        name=args.name, money=args.money, direction=args.direction,
        start_date=args.start, end_date=args.end, bookid=bookid,
        counterparty_id=counterparty_id, remark=args.remark,
    )
    human = (f"已创建{created['direction']}并核验通过：{created.get('name')}"
             f"｜金额 {created.get('money')}｜借贷 ID {created['id']}")
    emit(args, created, human)
    return 0


def cmd_loan_finish(client, args):
    loan = _resolve_loan(client, args.id)
    out = client.finish_loan(loan["id"])
    human = (f"已结清借贷并核验通过：{out.get('name')}｜{out.get('direction')}"
             f"｜金额 {out.get('money')}｜借贷 ID {out['id']}")
    emit(args, out, human)
    return 0


def cmd_refund(client, args):
    to_asset = None
    if getattr(args, "to_asset", None) not in (None, ""):
        to_asset = str(_resolve_asset(client, args.to_asset)["id"])
    out = client.create_refund(
        args.id, args.money, remark=args.remark, when=_date_when(args.date),
        to_asset=to_asset, account_amount=getattr(args, "account_amount", None),
        estimate=bool(getattr(args, "estimate", False)),
        base_money=getattr(args, "base_money", None))
    human = (f"已退款并核验通过：原币 {out['original_amount']} {out['original_currency']}"
             f" → 到账 {out['account_amount']} {out['account_currency']}"
             f"｜退款账单 ID {out['id']}")
    if out.get("estimated"):
        human += f"［按当前汇率估算：{','.join(out.get('estimated_fields') or [])}］"
    for check in out.get("balance_checks") or []:
        human += f"\n到账资产 {check.get('asset_name') or check.get('asset_id')}" + \
            _balance_text(check)
    emit(args, out, human)
    return 0


def cmd_balance_set(client, args):
    asset = _resolve_asset(client, args.asset)
    cateids = {}
    if getattr(args, "category", None):
        for bill_type in (0, 1):
            try:
                cateids[bill_type] = str(client.resolve_category("-1", args.category, bill_type)["id"])
            except QianjiError:
                pass
        if not cateids:
            raise QianjiError("CATEGORY", f"找不到分类「{args.category}」")
    out = client.balance_set(
        asset["id"], args.to, mode=args.mode, cateids=cateids,
        when=_date_when(args.date), remark=args.remark)
    if not out.get("changed"):
        human = f"{out['asset_name']}：余额已是 {out['target']} {out['currency']}，无需平账"
    elif out["mode"] == "bill":
        human = (f"已平账并核验：{out['asset_name']} {out['before']} → {out.get('after')} "
                 f"{out['currency']}｜差额 {out['diff']}｜平账账单 {out['bill_id']}（flag=1 不计收支）")
        if not out.get("balance_verified"):
            human += f"\n⚠ 余额未核验通过：{out.get('reason')}"
    else:
        human = (f"已静默改余额并核验：{out['asset_name']} {out['before']} → {out['after']} "
                 f"{out['currency']}（未生成账单）｜initmoney {out.get('initmoney_before')} → "
                 f"{out.get('initmoney_after')}"
                 + ("（服务端改动了 initmoney）" if out.get("initmoney_changed") else ""))
    emit(args, out, human)
    return 0


def cmd_refund_edit(client, args):
    to_asset = None
    if getattr(args, "to_asset", None) not in (None, ""):
        to_asset = str(_resolve_asset(client, args.to_asset)["id"])
    out = client.refund_edit(
        args.id, money=args.money, to_asset=to_asset,
        account_amount=args.account_amount, estimate=bool(args.estimate),
        base_money=args.base_money, when=_date_when(args.date), remark=args.remark)
    prev = out.get("previous") or {}
    human = (f"已修改退款并核验：原币 {prev.get('original_amount')} → {out['original_amount']} "
             f"{out['original_currency']}｜到账 {prev.get('money')} → {out['account_amount']} "
             f"{out['account_currency']}｜退款 ID {out['id']}")
    for check in out.get("balance_checks") or []:
        human += f"\n资产 {check.get('asset_name') or check.get('asset_id')}" + _balance_text(check)
    emit(args, out, human)
    return 0


def cmd_refund_delete(client, args):
    out = client.refund_delete(args.id)
    human = f"已删除退款 {out['id']}（{out['money']}）｜原账单 {out['source_id']}"
    if out.get("parent_rfds_cleaned") is True:
        human += "｜原账单退款关系已移除"
    elif out.get("parent_rfds_cleaned") is False:
        human += "\n⚠ " + out.get("warning", "原账单 rfds 仍含该退款")
    for check in out.get("balance_checks") or []:
        human += f"\n资产 {check.get('asset_name') or check.get('asset_id')}" + _balance_text(check)
    emit(args, out, human)
    return 0


def cmd_reimburse(client, args):
    out = client.reimburse(args.id, args.money, remark=args.remark,
                           when=_date_when(args.date))
    emit(args, out, f"已报销并核验通过：{out['money']} 元｜账单 ID {out['id']}")
    return 0


def cmd_cancel_reimburse(client, args):
    out = client.cancel_reimburse(args.id)
    emit(args, out, f"已取消报销并核验通过｜账单 ID {out['id']}")
    return 0


def cmd_upgrade_reimbursement(client, args):
    out = client.upgrade_reimbursement()
    emit(args, out, "新版报销已启用（一次性账号迁移完成）")
    return 0


def cmd_search(client, args):
    _pull_id, filter_id = resolve_book(client, getattr(args, "book", None))
    bookid = filter_id if filter_id is not None else "-1"
    date_from, date_to = resolve_range(args)
    out = client.search_bills(
        args.keyword, bookid=bookid, date_from=date_from, date_to=date_to,
        limit=args.limit or None)
    if args.json:
        emit(args, out, "")
        return 0
    if out["truncated"]:
        heading = f"命中 {out['count']} 笔（显示前 {out['limit']} 笔）："
    else:
        heading = f"命中 {out['count']} 笔："
    print(f"关键词「{_clean_for_terminal(args.keyword, 80)}」{heading}")
    for b in out["list"]:
        print(f"{_clean_for_terminal(b['date'], 20)}  "
              f"{_clean_for_terminal(b['money'], 40):>12}  "
              f"{_clean_for_terminal(b.get('category_name', ''), 60)}  "
              f"{_clean_for_terminal(b.get('remark', ''))}  "
              f"ID {_clean_for_terminal(b['id'], 80)}")
    return 0


def cmd_export(client, args):
    _pull_id, filter_id = resolve_book(client, getattr(args, "book", None))
    bookid = filter_id if filter_id is not None else "-1"
    date_from, date_to = resolve_range(args)
    out = client.export_bills_csv(bookid=bookid, date_from=date_from, date_to=date_to)
    if args.file:
        _atomic_write_private(args.file, out["csv"], newline="")
        if args.json:
            emit_json(args, {"count": out["count"], "saved_to": args.file})
        else:
            _safe_print(f"已导出 {out['count']} 笔账单到 {args.file}")
        return 0
    if args.json:
        emit_json(args, out)
        return 0
    if not getattr(args, "raw", False):
        raise QianjiError(
            "EXPORT_OUTPUT_REQUIRED",
            "CSV 输出必须使用 --file，或显式使用 --raw 输出到非 TTY stdout",
        )
    if getattr(sys.stdout, "isatty", lambda: False)():
        raise QianjiError(
            "EXPORT_RAW_TTY_REFUSED",
            "拒绝在 TTY 上直接输出 CSV；请使用 --file",
        )
    _safe_stream_print(out["csv"])
    return 0


def cmd_duplicates(client, args):
    _pull_id, filter_id = resolve_book(client, getattr(args, "book", None))
    bookid = filter_id if filter_id is not None else "-1"
    out = client.find_duplicate_bills(bookid=bookid)
    if args.json:
        emit(args, out, "")
        return 0
    print(f"疑似重复 {out['group_count']} 组 / {out['bill_count']} 笔：")
    for g in out["groups"]:
        print(f"{_clean_for_terminal(g['date'], 20)}  "
              f"{_clean_for_terminal(g['money'], 40)}  ×{g['count']}  "
              f"{_clean_for_terminal(g['remark'] or '（无备注）')}  "
              f"ID {_clean_for_terminal(','.join(g['ids']), 200)}")
    return 0


def cmd_category_add_multiple(client, args):
    _pull_id, filter_id = resolve_book(client, args.book)
    bookid = filter_id if filter_id is not None else "-1"
    cate_type = 1 if args.income else 0
    parent_id = None
    if getattr(args, "parent", None):
        parent_id = _resolve_category_id(client, bookid, args.parent, cate_type)
    names = [s.strip() for s in str(args.names).split(",") if s.strip()]
    result = client.create_categories(names, cate_type=cate_type,
                                      bookid=bookid, parent_id=parent_id)
    if isinstance(result, dict):
        made = [m for m in result.get("created") or [] if isinstance(m, dict)]
        missing = [m for m in result.get("missing") or [] if isinstance(m, dict)]
        verified = result.get("verified") is True and not missing
        payload = dict(result)
        payload["note"] = CATEGORY_SYNC_NOTE
        if verified:
            human = (f"已批量创建并核验通过：{len(made)} 个分类｜"
                     + "、".join(f"{m.get('name')}({m['id']})" for m in made)
                     + f"｜{CATEGORY_SYNC_NOTE}")
        else:
            names_missing = "、".join(str(m.get("name")) for m in missing)
            human = (f"批量创建部分完成：成功 {len(made)} 个，未核验 {len(missing)} 个"
                     + (f"（{names_missing}）" if names_missing else "")
                     + f"｜{CATEGORY_SYNC_NOTE}｜请先核查，勿直接重试")
    else:
        made = result
        missing = []
        verified = True
        payload = {"categories": made, "count": len(made),
                   "note": CATEGORY_SYNC_NOTE}
        human = (f"已批量创建并核验通过：{len(made)} 个分类｜"
                 + "、".join(f"{m.get('name')}({m['id']})" for m in made)
                 + f"｜{CATEGORY_SYNC_NOTE}")
    emit(args, payload, human)
    return 0 if verified else 1


def cmd_category_move(client, args):
    out = client.move_subcategory(args.id, args.parent)
    emit(args, out, f"已迁移子分类并核验通过：{out.get('name')}｜新父级 {out.get('parentid')}")
    return 0


def cmd_category_level(client, args):
    out = client.change_category_level(args.id, parent_id=args.parent)
    emit(args, out, f"已改层级并核验通过：{out.get('name')}｜父级 {out.get('parentid')}")
    return 0


def cmd_category_delete_check(client, args):
    out = client.category_delete_check(args.id)
    emit(args, out, json.dumps(out, ensure_ascii=False))
    return 0


def cmd_category_icons(client, args):
    out = client.category_icons()
    emit(args, out, json.dumps(out, ensure_ascii=False)[:2000])
    return 0


def cmd_asset_delete_check(client, args):
    asset = _resolve_asset(client, args.id)
    out = client.asset_delete_check(asset["id"])
    emit(args, out, json.dumps(out, ensure_ascii=False))
    return 0


def cmd_asset_info(client, args):
    asset = _resolve_asset(client, args.id)
    out = client.asset_info(asset["id"])
    emit(args, out, json.dumps(out, ensure_ascii=False)[:2000])
    return 0


def cmd_asset_reorder(client, args):
    ids = []
    for token in str(args.ids).split(","):
        token = token.strip()
        if token:
            ids.append(_resolve_asset(client, token)["id"])
    out = client.reorder_assets(ids)
    emit(args, out, f"已调整资产顺序并核验通过：{','.join(out['ids'])}")
    return 0


def cmd_asset_types(client, args):
    out = client.asset_types()
    emit(args, out, json.dumps(out, ensure_ascii=False)[:2000])
    return 0


def cmd_banks(client, args):
    out = client.bank_list()
    emit(args, out, json.dumps(out, ensure_ascii=False)[:2000])
    return 0


def cmd_tag_reorder_group(client, args):
    ids = [s.strip() for s in str(args.ids).split(",") if s.strip()]
    resolved = [str(_resolve_tag_group(client, i)["id"]) for i in ids]
    out = client.reorder_tag_groups(resolved)
    emit(args, out, f"已调整标签组顺序并核验通过：{','.join(out['ids'])}")
    return 0


def cmd_tag_reorder(client, args):
    ids = [s.strip() for s in str(args.ids).split(",") if s.strip()]
    out = client.reorder_tags(ids)
    emit(args, out, f"已调整标签顺序并核验通过：{','.join(out['ids'])}")
    return 0


def cmd_book_hide(client, args):
    _pull_id, filter_id = resolve_book(client, args.book)
    out = client.set_book_hidden(filter_id, True)
    emit(args, out, f"已隐藏账本并核验通过：bookid={out['bookid']}")
    return 0


def cmd_book_show(client, args):
    _pull_id, filter_id = resolve_book(client, args.book)
    out = client.set_book_hidden(filter_id, False)
    emit(args, out, f"已恢复显示账本并核验通过：bookid={out['bookid']}")
    return 0


def cmd_book_reorder(client, args):
    ids = []
    for token in str(args.ids).split(","):
        token = token.strip()
        if token:
            _p, fid = resolve_book(client, token)
            ids.append(fid)
    out = client.reorder_books(ids)
    emit(args, out, f"已调整账本顺序并核验通过：{','.join(out['ids'])}")
    return 0


def cmd_book_members(client, args):
    _pull_id, filter_id = resolve_book(client, args.book)
    members = client.book_members(filter_id)
    emit(args, {"members": members}, json.dumps(members, ensure_ascii=False)[:2000])
    return 0


def cmd_book_invite_code(client, args):
    # Fail closed before generating a capability when the caller asked to
    # reveal it but is not on an interactive terminal.
    reveal = _require_sensitive_display(args, "共享账本邀请码")
    _pull_id, filter_id = resolve_book(client, args.book)
    out = client.book_invite_code(filter_id)
    display = out if reveal else _mask_invite_fields(out)
    emit(args, display, json.dumps(display, ensure_ascii=True))
    return 0


def cmd_book_info_by_code(client, args):
    if not getattr(args, "code_stdin", False) and not getattr(
            sys.stdin, "isatty", lambda: False)():
        raise QianjiError(
            "CODE_INPUT_REQUIRED",
            "非交互环境必须使用 --code-stdin 提供邀请码；禁止通过 argv 传递",
        )
    code = _read_stdin_secret("共享账本邀请码（输入不显示）: ")
    try:
        out = client.book_info_by_code(code)
    except QianjiError as exc:
        raise QianjiError(
            exc.code,
            _clean_for_terminal(str(exc.message).replace(
                code, _mask_secret(code)), limit=None),
        ) from exc
    display = _redact_secret_values(_mask_invite_fields(out), code)
    emit(args, display, json.dumps(display, ensure_ascii=True)[:2000])
    return 0


def cmd_book_types(client, args):
    out = client.book_types()
    emit(args, out, json.dumps(out, ensure_ascii=False)[:2000])
    return 0


def cmd_saving_deposit(client, args):
    out = client.saving_deposit(args.id, args.money, remark=args.remark or "",
                                when=_date_when(args.date))
    if out.get("verified") is True:
        human = f"已存入并核验通过：{out['amount']}｜计划 {out['plan_id']}"
    else:
        human = (f"存入请求已提交，但未能核验：计划 {out['plan_id']}｜"
                 "请先到 App 核查，勿直接重试")
        if out.get("error"):
            human += f"｜{out['error']}"
    emit(args, out, human)
    return 0


def cmd_saving_cancel_deposit(client, args):
    out = client.saving_cancel_deposit(args.id)
    if out.get("verified") is True:
        human = f"已取消存入并核验通过：记录 {out['deposit_id']}"
    else:
        human = (f"取消存入请求已提交，但未能核验：记录 {out['deposit_id']}｜"
                 "请先到 App 核查")
        if out.get("error"):
            human += f"｜{out['error']}"
    emit(args, out, human)
    return 0


def cmd_saving_delete(client, args):
    out = client.delete_saving_plan(args.id, delete_bills=bool(args.delete_bills))
    if out.get("verified") is True:
        human = f"已删除存钱计划并核验通过：{out['plan_id']}"
    else:
        status = out.get("status") or "confirmed_unverified"
        human = (f"删除已提交但未确认：计划 {out['plan_id']}｜状态 {status}｜"
                 "请先核查，勿直接重试")
        if out.get("error"):
            human += f"｜{out['error']}"
    emit(args, out, human)
    return 0


def _epoch_arg(value):
    """epoch 秒参数：纯数字按 epoch 秒用，否则按 YYYY-MM-DD（当天中午 +08）转。"""
    if value is None:
        return None
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    return _date_when(text)


def cmd_saving_create(client, args):
    out = client.create_saving_plan(
        args.name, mode=args.mode, total=args.total, amount=args.amount,
        frequency=args.frequency, period=args.period,
        start=_epoch_arg(args.start), end=_epoch_arg(args.end),
        currency=args.currency, remark=args.remark)
    emit(args, out, f"已新建存钱计划并核验通过：{out['name']}（id={out['id']}）")
    return 0


def cmd_repeat_create(client, args):
    bill_type = 1 if args.income else 0
    _pull_id, filter_id = resolve_book(client, args.book)
    bookid = filter_id if filter_id is not None else "-1"
    cate = client.resolve_category(bookid, args.category, bill_type)
    try:
        values = [int(x) for x in str(args.values).split(",") if x.strip()]
    except ValueError:
        raise QianjiError("PARAM", "--values 须为逗号分隔的整数（如 1 或 1,3）")
    if not values:
        raise QianjiError("PARAM", "--values 须为逗号分隔的整数（如 1 或 1,3）")
    out = client.create_repeat_task(
        bookid=bookid, cateid=str(cate["id"]), money=args.money,
        repeat_type=args.type, repeat_values=values,
        start_date=args.start, bill_type=bill_type,
        remark=args.remark, from_asset_id=args.from_asset,
        target_asset_id=args.target_asset, end_date=args.end_date,
        end_count=args.end_count)
    emit(args, out,
         f"已新建周期记账任务并核验通过：{out.get('id')}｜{args.type} {values}"
         f"｜{args.money} 元｜分类 {cate.get('name')}｜自 {args.start} 起")
    return 0


def cmd_repeat_toggle(client, args):
    out = client.toggle_repeat_task(args.id)
    emit(args, out, f"已切换周期任务开关并核验通过：{out['task_id']}")
    return 0


def cmd_repeat_delete(client, args):
    out = client.delete_repeat_task(args.id)
    emit(args, out, f"已删除周期任务并核验通过：{out['task_id']}")
    return 0


def cmd_repeat_reset(client, args):
    out = client.reset_repeat_count(args.id)
    emit(args, out, f"已重置周期任务计数并核验通过：{out['task_id']}")
    return 0


def cmd_installment_delete(client, args):
    out = client.delete_installment(args.id)
    if out.get("verified") is True:
        human = f"已删除分期计划并核验通过：{out['plan_id']}"
    else:
        human = f"删除请求已提交，但无法回拉核验：{out['plan_id']}（请到 App 确认）"
    emit(args, out, human)
    return 0


def cmd_installment_prepay(client, args):
    try:
        payload = json.loads(args.payload)
    except json.JSONDecodeError:
        raise QianjiError("PARAM", "--payload 必须是 JSON 对象字符串")
    out = client.prepay_installment(payload)
    if out.get("verified") is True:
        human = "已提交分期提前还款并核验通过"
    else:
        human = "提前还款请求已提交，但无法回拉核验；请到 App 查看计划与余额"
    emit(args, out, human)
    return 0


def _resolve_asset_id(client, ref):
    """资产按 ID 或精确名称解析（分期创建用）。"""
    assets = client.list_assets(include_hidden=True)
    by_id = [a for a in assets if str(a.get("id")) == str(ref)]
    if by_id:
        return str(by_id[0].get("id"))
    named = [a for a in assets if a.get("name") == ref]
    if len(named) == 1:
        return str(named[0].get("id"))
    if len(named) > 1:
        candidates = "；".join(
            f"id={a.get('id')}，name={a.get('name')}" for a in named)
        raise QianjiError(
            "ASSET_AMBIGUOUS",
            f"资产名称「{ref}」不唯一，请改用资产 ID。候选：{candidates}")
    raise QianjiError("ASSET", f"找不到资产「{ref}」")


def cmd_installment_create(client, args):
    _pull_id, filter_id = resolve_book(client, getattr(args, "book", None))
    bookid = filter_id if filter_id is not None else "-1"
    cate = client.resolve_category(bookid, args.category, 0)
    asset_id = _resolve_asset_id(client, args.asset)
    out = client.create_installment(
        asset_id=asset_id, cateid=str(cate["id"]), total_money=args.money,
        total_count=args.count, start_time=_epoch_arg(args.start),
        name=args.name, fee=args.fee, fee_type=args.fee_type,
        remark=args.remark)
    emit(args, out,
         f"已新建分期计划并核验通过：{out['id']}｜共 {args.count} 期"
         f"｜总额 {args.money}｜分类 {cate.get('name')}"
         f"｜自动生成账单 {len(out['bill_ids'])} 笔")
    return 0


def _budget_period_args(args):
    """与 budget 命令同口径：只给 --year 为年预算，否则按月（缺省本月）。"""
    if args.year and not args.month:
        return "year", args.year, None
    if args.month:
        y, m = (int(x) for x in args.month.split("-"))
    else:
        import datetime
        now = datetime.datetime.now()
        y, m = now.year, now.month
    return "month", y, m


def _resolve_budget_cateid(client, bookid, category):
    """预算分类按 ID 或精确名称解析（不限收支类型，查全量目录）。"""
    if category is None:
        return None
    cats = client.list_categories(bookid=bookid)
    for c in cats:
        if str(c.get("id")) == str(category):
            return str(c["id"])
    named = [c for c in cats if c.get("name") == category]
    if len(named) == 1:
        return str(named[0]["id"])
    raise QianjiError("CATEGORY", f"找不到分类「{category}」")


def cmd_budget_set(client, args):
    _pull_id, filter_id = resolve_book(client, getattr(args, "book", None))
    bookid = filter_id if filter_id is not None else "-1"
    cateid = _resolve_budget_cateid(client, bookid, args.category)
    kind, y, m = _budget_period_args(args)
    out = client.budget_set(bookid=bookid, money=args.money, cateid=cateid,
                            kind=kind, year=y, month=m)
    target = args.category or "总预算"
    emit(args, out, f"已设置预算并核验通过：{target}｜{out['money']}")
    return 0


def cmd_budget_delete(client, args):
    _pull_id, filter_id = resolve_book(client, getattr(args, "book", None))
    bookid = filter_id if filter_id is not None else "-1"
    cateid = _resolve_budget_cateid(client, bookid, args.category)
    kind, y, m = _budget_period_args(args)
    out = client.budget_delete(bookid=bookid, cateid=cateid,
                               kind=kind, year=y, month=m)
    target = args.category or "总预算"
    emit(args, out, f"已删除预算并核验通过：{target}")
    return 0


def _mask_cardno(cardno):
    """默认输出只保留卡号末四位；已脱敏值原样保留，避免二次脱敏。"""
    text = str(cardno or "")
    if "*" in text:
        return text
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) <= 4:
        return "****"
    return f"**** **** **** {digits[-4:]}"


def _card_for_output(card, include_sensitive):
    if include_sensitive or not isinstance(card, dict) or "cardno" not in card:
        return card
    masked = dict(card)
    masked["cardno"] = _mask_cardno(masked.get("cardno"))
    return masked


def _cards_for_output(rows, include_sensitive):
    if include_sensitive:
        return rows
    if isinstance(rows, list):
        return [_card_for_output(row, False) for row in rows]
    if isinstance(rows, dict):
        wrapped = dict(rows)
        if isinstance(wrapped.get("list"), list):
            wrapped["list"] = [_card_for_output(row, False)
                               for row in wrapped["list"]]
            return wrapped
        return _card_for_output(wrapped, False)
    return rows


def _redact_card_error(exc, cardno):
    message = _clean_for_terminal(str(getattr(exc, "message", exc)), limit=None)
    if cardno:
        raw = str(cardno)
        digits = "".join(char for char in raw if char.isdigit())
        message = message.replace(raw, _mask_cardno(raw))
        if digits and digits != raw:
            message = message.replace(digits, _mask_cardno(digits))
    message = _CARDNO_TEXT_RE.sub(
        lambda match: _mask_cardno(match.group(0)), message)
    return QianjiError(getattr(exc, "code", "CARD_ERROR"), message)


def cmd_cards(client, args):
    include_sensitive = _require_sensitive_display(args, "银行卡卡号")
    rows = client.list_user_cards(include_sensitive=include_sensitive)
    display_rows = _cards_for_output(rows, include_sensitive)
    emit(args, {"cards": display_rows},
         json.dumps(display_rows, ensure_ascii=False)[:2000])
    return 0


def _read_cardno_for_write(args, required):
    if getattr(args, "cardno_stdin", False):
        return _read_stdin_secret("卡号（输入不显示）: ")
    if not required:
        return None
    if not getattr(sys.stdin, "isatty", lambda: False)():
        raise QianjiError(
            "CARDNO_INPUT_REQUIRED",
            "非交互环境必须使用 --cardno-stdin 提供卡号；禁止通过 argv 传卡号",
        )
    return _read_stdin_secret("卡号（输入不显示）: ")


def cmd_card_add(client, args):
    include_sensitive = _require_sensitive_display(args, "银行卡卡号")
    cardno = _read_cardno_for_write(args, required=True)
    try:
        created = client.create_user_card(
            cardno=cardno, card_type=args.type, bank=args.bank or "",
            owner=args.owner or "", remark=args.remark or "",
            include_sensitive=include_sensitive,
        )
    except QianjiError as exc:
        raise _redact_card_error(exc, cardno) from exc
    display = _card_for_output(created, include_sensitive)
    human = (f"已创建卡包卡片并核验通过：{display.get('bank') or '（无银行）'}｜"
             f"卡号 {display.get('cardno')}｜卡片 ID {display['id']}")
    emit(args, display, human)
    return 0


def cmd_card_edit(client, args):
    include_sensitive = _require_sensitive_display(args, "银行卡卡号")
    cardno = _read_cardno_for_write(args, required=False)
    try:
        out = client.update_user_card(
            args.id, cardno=cardno,
            card_type=args.type, bank=args.bank, owner=args.owner,
            remark=args.remark,
            include_sensitive=include_sensitive,
        )
    except QianjiError as exc:
        raise _redact_card_error(exc, cardno) from exc
    display = _card_for_output(out, include_sensitive)
    human = (f"已修改卡包卡片并核验通过：卡号 {display.get('cardno')}｜"
             f"卡片 ID {display['id']}")
    emit(args, display, human)
    return 0


def cmd_card_delete(client, args):
    out = client.delete_user_card(args.id)
    emit(args, out, f"已删除卡包卡片并核验通过：卡片 ID {out['id']}")
    return 0


def cmd_card_reorder(client, args):
    ids = [s.strip() for s in str(args.ids).split(",") if s.strip()]
    out = client.reorder_user_cards(ids)
    emit(args, out, f"已调整卡片顺序并核验通过：{','.join(out['ids'])}")
    return 0


def cmd_category_reorder(client, args):
    groups = []
    for group in str(args.groups).split(";"):
        ids = [s.strip() for s in group.split(",") if s.strip()]
        if ids:
            groups.append(ids)
    out = client.reorder_categories(groups)
    emit(args, out, f"已调整分类顺序并核验通过：{len(groups)} 组")
    return 0


def cmd_import_file(client, args):
    # 先做本地内容/路径校验，unknown 表头绝不进入上传链路。
    csv_text = _read_import_csv_file(args.file)
    _pull_id, filter_id = resolve_book(client, args.book)
    bookid = filter_id if filter_id is not None else "-1"
    assetid = "-1"
    if args.asset:
        assetid = _resolve_asset(client, args.asset)["id"]
    out = client.import_template_file(
        csv_text, bookid=bookid, assetid=assetid,
        filename=os.path.basename(args.file), pt=args.pt,
    )
    if out.get("verified") is True:
        human = (f"已导入并核验落账：导入包 {out['pack_id']}｜"
                 f"平台 {out.get('platform') or out.get('pt')}｜表头格式 {out.get('format')}｜"
                 f"落账 {len(out['bill_ids'])} 笔｜账单 ID {','.join(out['bill_ids'])}")
    else:
        human = (f"导入已确认，但未能完整核验：导入包 {out['pack_id']}｜"
                 f"状态 {out.get('status') or 'confirmed_unverified'}｜"
                 f"已知落账 {len(out['bill_ids'])} 笔｜请先核查，勿直接重试")
        if out.get("error"):
            human += f"｜{out['error']}"
    emit(args, out, human)
    return 0


def cmd_import_template(client, args):
    out = client.download_import_template()
    if args.out:
        _atomic_write_private(
            args.out, out["csv_text"].replace("\r\n", "\n"),
            encoding="utf-8-sig", newline="")
        human = (f"官方导入模板已保存到 {args.out}"
                 f"（来源：{'官方直拉' if out['source'] == 'live' else '内置官方原文'}，"
                 f"13 列：{','.join(out['columns'])}）")
        emit(args, {**out, "saved_to": args.out}, human)
    elif getattr(args, "json", False):
        emit(args, out, out["csv_text"])
    elif getattr(args, "raw", False):
        if getattr(sys.stdout, "isatty", lambda: False)():
            raise QianjiError(
                "IMPORT_TEMPLATE_RAW_TTY_REFUSED",
                "拒绝在 TTY 上直接输出 CSV 模板；请使用 --out",
            )
        _safe_stream_print(out["csv_text"])
    else:
        raise QianjiError(
            "IMPORT_TEMPLATE_OUTPUT_REQUIRED",
            "模板输出必须使用 --out，或显式使用 --raw 输出到非 TTY stdout",
        )
    return 0


def cmd_import_delete_pack(client, args):
    # 删包不可逆且连带删账单：执行前先把警告打到 stderr（--json 时也不污染 stdout）
    _safe_print(f"⚠ {client.DELETE_PACK_WARNING}", file=sys.stderr)
    out = client.import_delete_pack(args.id)
    if out.get("verified") is True:
        human = (f"已删除导入包并核验通过：{out['pack_id']}｜"
                 f"⚠ {out['warning']}")
    else:
        human = (f"删除导入包请求已提交，但未能核验：{out['pack_id']}｜"
                 f"⚠ {out['warning']}｜请先核查残留账单，勿直接重试")
        if out.get("error"):
            human += f"｜{out['error']}"
    emit(args, out, human)
    return 0


def cmd_asset_statend(client, args):
    asset = _resolve_asset(client, args.id)
    out = client.set_asset_statend(asset["id"], args.month)
    emit(args, out, f"已设置资产统计截止月并核验通过：{asset.get('name')}｜{args.month}")
    return 0


def cmd_profile_update(client, args):
    out = client.update_user_profile(name=args.name, avatar=args.avatar)
    emit(args, out, f"已修改个人资料并核验通过：{json.dumps(out['updated'], ensure_ascii=False)}")
    return 0


def cmd_import_platforms(client, args):
    out = client.import_platforms()
    rows = client.import_platform_rows()
    human = "导入平台（服务端下发全表，pt 传码或名均可）：\n" + "\n".join(
        f"  {r['code']:>4}  {r['name']}" for r in rows)
    emit(args, out, human)
    return 0


def cmd_import_packs(client, args):
    out = client.import_packs()
    emit(args, out, json.dumps(out, ensure_ascii=False)[:2000])
    return 0


def cmd_import_pack_bills(client, args):
    out = client.import_pack_bills(args.id, page=args.page)
    emit(args, out, json.dumps(out, ensure_ascii=False)[:2000])
    return 0


def cmd_login_records(client, args):
    out = client.login_records()
    emit(args, out, json.dumps(out, ensure_ascii=False)[:2000])
    return 0


def cmd_profile(client, args):
    out = client.user_profile()
    emit(args, out, json.dumps(out, ensure_ascii=False)[:2000])
    return 0


def cmd_stats(client, args):
    result, filter_id = _pull(client, args)
    date_from, date_to = resolve_range(args)
    # 分类层级以全量目录为准（sync 子集缺子分类时归并到一级会算错）。
    cats = {(str(c.get("bookid")), str(c.get("id"))): c
            for c in result["categories"]}
    for c in client.list_categories(bookid=None):
        cats[(str(c.get("bookid")), str(c.get("id")))] = c
    s = compute_stats(result["bills"], list(cats.values()),
                      date_from=date_from, date_to=date_to, bookid=filter_id)
    t = s["totals"]
    scope = f"{date_from or '…'} 至 {date_to or '…'}"
    lines = [
        f"统计范围：{scope}｜共 {s['count']} 笔",
        f"支出 {t['expense']}｜退款抵扣 {t['refund_offset']}｜净支出 {t['net_expense']}",
        f"收入 {t['income']}｜结余 {t['balance']}",
    ]
    if s["by_month"]:
        lines.append("按月：")
        for m in s["by_month"]:
            lines.append(f" - {m['month']}：支出 {m['expense']}｜收入 {m['income']}"
                         f"｜退款抵扣 {m['refund_offset']}")
    if s["by_category"]:
        lines.append("支出前十分类：")
        for c in s["by_category"][:10]:
            lines.append(f" - {c['name']}：支出 {c['expense']}｜收入 {c['income']}")
    if s["other_types"]:
        lines.append("其他类型：" + "；".join(
            f"{o['label']} {o['count']}笔 {o['money']}" for o in s["other_types"]))
    emit(args, s, "\n".join(lines))
    return 0


def _prompt_login(prompt, secret=False):
    try:
        if secret:
            return getpass.getpass(prompt)
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        _safe_print("登录已取消：未收到完整输入", file=sys.stderr)
        return None


def cmd_login(_client, args):
    existing = load_session()
    if existing:
        _safe_print(
            f"已存在会话（uid={existing['uid']}）。"
            "如需清理本机会话，先运行 qianji logout。"
        )
        return 0
    if not getattr(sys.stdin, "isatty", lambda: False)():
        _safe_print(
            "[LOGIN_REQUIRES_TTY] 登录需要交互式终端；"
            "请在终端中手动运行 qianji login",
            file=sys.stderr,
        )
        return 1
    email = _prompt_login("钱迹登录邮箱: ")
    if email is None:
        return 1
    email = email.strip()
    if not email:
        _safe_print("邮箱为空，已取消。", file=sys.stderr)
        return 1
    password = _prompt_login("钱迹密码（输入不显示）: ", secret=True)
    if password is None:
        return 1
    if not password:
        _safe_print("密码为空，已取消。", file=sys.stderr)
        return 1
    try:
        devid = load_or_create_devid(QianjiClient.new_devid)
    except OSError as e:
        raise QianjiError(
            "SESSION_STORE", f"设备文件写入失败，未保存会话：{e}") from e
    client = QianjiClient()
    try:
        client.login(email, password, devid)
    except QianjiError as e:
        _safe_print(f"登录失败 [{e.code}] {e.message}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        _safe_print("登录已取消：登录请求中断", file=sys.stderr)
        return 1
    finally:
        password = None  # 明文尽早释放
    try:
        save_session(client.session)
    except OSError as e:
        raise QianjiError(
            "SESSION_STORE", f"会话文件写入失败，未保存登录态：{e}") from e
    print("登录成功并已保存本机会话")
    try:
        init = client.client_init()
        _safe_print(
            f"自检通过：共 {len(init.get('books', []))} 个账本，"
            f"主币种 {(init.get('userconfigs') or {}).get('mcurrency')}"
        )
    except QianjiError as e:
        _safe_print(
            f"登录已保存，但自检失败 [{e.code}] {e.message}",
            file=sys.stderr,
        )
        return 1
    except (EOFError, KeyboardInterrupt):
        _safe_print("登录已保存，但自检中断", file=sys.stderr)
        return 1
    return 0


def cmd_logout(_client, _args):
    try:
        removed = delete_session()
    except OSError as e:
        raise QianjiError(
            "LOGOUT_CLEANUP_FAILED",
            f"删除本机会话文件失败：{e.strerror or e}") from e
    if removed:
        print(
            "已删除本机会话文件（session.json/device.json）。"
            "仅清理本地文件，不会撤销上游服务已签发的 token。"
        )
    else:
        print(
            "没有找到会话文件，本来就未登录。"
            "logout 只清理本地文件，不会撤销上游服务已签发的 token。"
        )
    return 0


class _SafeArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message):
        redacted = _CARDNO_TEXT_RE.sub(
            lambda match: _mask_cardno(match.group(0)), message)
        if redacted == message and (
                "unrecognized arguments" in message
                or "ignored explicit argument" in message):
            # Unknown/abbreviated options can otherwise echo an arbitrary
            # secret-looking value that the card-number regex cannot detect.
            redacted = (
                "参数错误；敏感值禁止通过命令行参数传递；"
                "请使用 --cardno-stdin/--code-stdin 或 TTY 隐藏输入")
        super().error(redacted)


def _reject_sensitive_argv(parser, argv):
    """Reject secret-bearing command-line forms before argparse echoes argv."""
    for index, token in enumerate(argv):
        if ((token.startswith("--cardno") and token != "--cardno-stdin")
                or (token.startswith("--cod") and token != "--code-stdin")):
            parser.error(
                "敏感值禁止通过命令行参数传递；"
                "请使用 --cardno-stdin/--code-stdin 或 TTY 隐藏输入")
        if (token in ("--cardno-stdin", "--code-stdin")
                and index + 1 < len(argv)
                and not argv[index + 1].startswith("-")):
            parser.error(
                "敏感值禁止通过命令行参数传递；"
                "请使用 --cardno-stdin/--code-stdin 或 TTY 隐藏输入")


def build_parser():
    p = _SafeArgumentParser(
        prog="qianji",
        description="钱迹 CLI（与 MCP 同口径）",
        epilog="高级/维护命令可用 qianji advanced <command> ... 访问；直接使用旧命令仍兼容。",
    )
    p.add_argument("--yes", action="store_true", help="危险操作跳过交互确认（需与 --confirm 同用）")
    p.add_argument("--confirm", action="store_true",
                   help="真正提交写请求；不加时所有写命令只 dry-run 打印载荷")
    sub = p.add_subparsers(
        dest="cmd", required=True, parser_class=_SafeArgumentParser)

    def common(sp, month=False, book=True):
        sp.add_argument("--json", action="store_true", help="输出 JSON")
        if book:
            sp.add_argument("--book", help="账本名或 bookid（缺省 = 全部账本）")
        if month:
            sp.add_argument("--month", help="YYYY-MM")
            sp.add_argument("--from", dest="from_date", help="YYYY-MM-DD")
            sp.add_argument("--to", dest="to_date", help="YYYY-MM-DD")

    sp = sub.add_parser("login", help="首次登录（密码无回显）")
    sp.set_defaults(fn=cmd_login, no_client=True)

    sp = sub.add_parser("logout", help="仅删除本机会话文件（不撤销上游 token）")
    sp.set_defaults(fn=cmd_logout, no_client=True)

    sp = sub.add_parser("status", help="登录态与账本列表")
    common(sp, book=False)
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("books", help="账本列表")
    common(sp, book=False)
    sp.add_argument("--hidden", action="store_true", help="含隐藏账本")
    sp.set_defaults(fn=cmd_books)

    sp = sub.add_parser("skill", help="随包 qianji skill：path / print / install / status / uninstall")
    ssub = sp.add_subparsers(dest="skill_action", required=True)
    sp = ssub.add_parser("path", help="打印随包 SKILL.md 路径")
    sp.set_defaults(fn=cmd_skill, no_client=True)
    sp = ssub.add_parser("print", help="输出随包 SKILL.md 内容")
    sp.set_defaults(fn=cmd_skill, no_client=True)
    sp = ssub.add_parser("install", help="安装 skill（默认软链；Windows/失败时复制）")
    sp.add_argument("--target", help="skills 根目录（缺省 $CODEX_HOME/skills）")
    sp.add_argument("--method", choices=["auto", "link", "copy"], default="auto",
                    help="auto=软链优先并回退复制；link=强制软链；copy=复制快照")
    sp.add_argument("--force", action="store_true", help="替换已存在的安装（真实目录会先备份）")
    sp.set_defaults(fn=cmd_skill, no_client=True)
    sp = ssub.add_parser("status", help="查看安装方式、来源、版本与悬空状态")
    sp.add_argument("--target", help="skills 根目录（缺省 $CODEX_HOME/skills）")
    common(sp, book=False)
    sp.set_defaults(fn=cmd_skill, no_client=True)
    sp = ssub.add_parser("uninstall", help="卸载 qianji 管理的 skill")
    sp.add_argument("--target", help="skills 根目录（缺省 $CODEX_HOME/skills）")
    sp.set_defaults(fn=cmd_skill, no_client=True)

    sp = sub.add_parser("bills", help="按范围查账单")
    common(sp, month=True)
    sp.add_argument("--limit", type=int, default=50, help="最多显示条数（0 = 全部，默认 50）")
    sp.add_argument("--cache", action="store_true",
                    help="使用本地增量缓存（state 目录；只用于读，写入核验永远实时回拉）")
    sp.add_argument("--cache-rebuild", action="store_true",
                    help="丢弃旧缓存并全量重建")
    sp.set_defaults(fn=cmd_bills)

    sp = sub.add_parser("bill-image", help="列出账单图片（只读；输出 key，配置模板时输出 URL）")
    sp.add_argument("id", help="账单 ID")
    sp.add_argument("--size", choices=("origin", "md", "small"), default="origin")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_bill_image)

    sp = sub.add_parser("fx-audit", help="按账单重算资产余额并与实际余额对比（只读，全量拉账单）")
    sp.add_argument("--asset", help="只看某个资产（名称或 ID）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_fx_audit)

    sp = sub.add_parser("apply", help="按 JSONL 计划文件批量写（缺省整份 dry-run；--confirm 串行执行并写 journal）")
    sp.add_argument("plan", help="计划文件：每行 {\"op\": \"add|edit|...\", \"key\": \"唯一键\", ...同名参数}")
    sp.add_argument("--journal", help="journal 路径（缺省 state 目录 apply-<计划名>.journal.jsonl）")
    sp.add_argument("--stop-on-mismatch", action="store_true", default=True,
                    help="任一笔核验失败或余额不符即停止（缺省即如此）")
    sp.add_argument("--keep-going", action="store_true",
                    help="仅对“未发出写请求就失败”的行继续往下执行")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_apply)

    sp = sub.add_parser("audit", help="查看本机审计日志（--confirm 写入记录）")
    sp.add_argument("--limit", type=int, default=20, help="最近 N 条（0 = 全部）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_audit, no_client=True)

    sp = sub.add_parser("categories", help="分类层级")
    common(sp)
    sp.set_defaults(fn=cmd_categories)

    sp = sub.add_parser("budget", help="月/年预算")
    common(sp)
    sp.add_argument("--month", help="YYYY-MM（缺省 = 本月）")
    sp.add_argument("--year", type=int, help="YYYY（只给年 = 年预算）")
    sp.set_defaults(fn=cmd_budget)

    sp = sub.add_parser("budget-set", help="设置预算（会员功能；不带 --category 为总预算；全量替换语义、自动合并现有集合）")
    common(sp)
    sp.add_argument("--money", required=True, help="预算金额，最多两位小数（须大于 0，删除用 budget-delete）")
    sp.add_argument("--category", help="分类名或 ID（缺省 = 总预算）")
    sp.add_argument("--month", help="YYYY-MM（缺省 = 本月）")
    sp.add_argument("--year", type=int, help="YYYY（只给年 = 年预算）")
    sp.set_defaults(fn=cmd_budget_set)

    sp = sub.add_parser("budget-delete", help="删除一条预算（会员功能；不带 --category 为总预算）")
    common(sp)
    sp.add_argument("--category", help="分类名或 ID（缺省 = 总预算）")
    sp.add_argument("--month", help="YYYY-MM（缺省 = 本月）")
    sp.add_argument("--year", type=int, help="YYYY（只给年 = 年预算）")
    sp.set_defaults(fn=cmd_budget_delete)

    sp = sub.add_parser("add", help="记一笔账（支出/收入，写入后自动核验）")
    common(sp)
    sp.add_argument("--money", required=True, help="金额，最多两位小数")
    sp.add_argument("--category", required=True, help="分类名或 ID")
    bill_type_group = sp.add_mutually_exclusive_group()
    bill_type_group.add_argument("--income", action="store_true", help="收入（缺省为支出）")
    bill_type_group.add_argument("--reimbursable", action="store_true", help="待报销支出（type=5，与 --income 互斥）")
    sp.add_argument("--remark", help="备注")
    sp.add_argument("--date", help="YYYY-MM-DD（缺省今天）")
    sp.add_argument("--currency", help="原币币种（如 USD）；给出时 --money 为原币金额，自动按汇率折本位币")
    sp.add_argument("--base-money", help="本位币金额 bv（覆盖汇率折算）")
    sp.add_argument("--account-amount",
                    help="资产币种实际扣款/入账额（--currency 与资产币种不同时，如信用卡结算额）；不给按汇率估算")
    sp.add_argument("--tags", help="标签 ID，逗号分隔（写进 extra.tags）")
    sp.add_argument("--asset", default="-1",
                    help="资产账户名称或 ID（缺省 -1 = 不关联资产）；写入后核验余额变化")
    sp.add_argument("--image", action="append", metavar="PATH",
                    help="账单图片（JPEG/PNG/WEBP，≤10MB，可重复，最多 6 张）")
    sp.add_argument("--flag", type=int, choices=(1, 2, 3),
                    help="extra.flag：1=不计收支、2=不计预算、3=两者")
    sp.add_argument("--allow-duplicate", action="store_true",
                    help=f"近 {DUPLICATE_WINDOW_DAYS} 天已有同金额同备注同日账单时仍写入")
    sp.set_defaults(fn=cmd_add)

    sp = sub.add_parser("import", help="从 CSV 批量导入账单（列：date,type,money,category,remark,currency,base_money,book,asset）")
    sp.add_argument("--file", required=True, help="CSV 文件路径")
    sp.add_argument("--book", help="缺省账本名或 ID（行内 book 列优先）")
    sp.add_argument("--asset", default="-1",
                    help="缺省资产名称或 ID（行内 asset 列优先；-1 = 不关联）")
    sp.add_argument("--flag", type=int, choices=(1, 2, 3),
                    help="缺省 extra.flag（行内 flag 列优先）：1=不计收支、2=不计预算")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_import)

    sp = sub.add_parser("currencies", help="币种表与汇率（baseprice 折本位币）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_currencies)

    sp = sub.add_parser("edit", help="修改一笔账单")
    sp.add_argument("--id", required=True, help="账单 ID")
    sp.add_argument("--money", help="新金额")
    sp.add_argument("--category", help="新分类名或 ID")
    edit_type_group = sp.add_mutually_exclusive_group()
    edit_type_group.add_argument("--income", action="store_true", help="改为收入（须同时给 --category）")
    edit_type_group.add_argument("--expense", action="store_true", help="改为支出（须同时给 --category）")
    sp.add_argument("--remark", help="新备注")
    sp.add_argument("--date", help="新日期 YYYY-MM-DD")
    sp.add_argument("--tags", help="标签 ID，逗号分隔（空串清空；不给保留原标签）")
    sp.add_argument("--flag", type=int, help="flag 位掩码：1=不计收支、2=不计预算，可叠加")
    sp.add_argument("--asset", help="改关联资产：名称或 ID；-1 取消关联")
    sp.add_argument("--image", action="append", metavar="PATH",
                    help="追加账单图片（可重复；原有图片保留，总数 ≤6）")
    sp.add_argument("--account-amount", help="外币账单：资产币种实际金额 tv（覆盖按历史汇率缩放）")
    sp.add_argument("--base-money", help="外币账单：本位币金额 bv（覆盖按历史汇率缩放）")
    sp.add_argument("--estimate", action="store_true",
                    help="改到不同币种资产且未给 --account-amount 时，按当前汇率估算")
    sp.add_argument("--clear-images", action="store_true",
                    help="清空账单原有图片（可与 --image 同用：先清空再追加）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_edit)

    sp = sub.add_parser("delete", help="删除一笔账单（不可恢复）")
    sp.add_argument("--id", required=True, help="账单 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_delete)

    sp = sub.add_parser("assets", help="资产账户列表")
    sp.add_argument("--all", action="store_true", help="包含隐藏资产")
    sp.add_argument("--fx", action="store_true", help="多币种视图：原币余额、折本位币、按币种合计")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_assets)

    sp = sub.add_parser("debts", help="借入/借出记录")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_debts)

    sp = sub.add_parser("loan-add", help="新建借入/借出（写入后自动核验）")
    sp.add_argument("--name", required=True, help="借贷名称（如借款人）")
    sp.add_argument("--money", required=True, help="金额（正数，符号由方向决定）")
    sp.add_argument("--direction", required=True, choices=["borrow", "lend"],
                    help="borrow 借入 / lend 借出")
    sp.add_argument("--start", help="起始日期 YYYY-MM-DD（缺省今天）")
    sp.add_argument("--end", help="到期日期 YYYY-MM-DD（可选）")
    sp.add_argument("--counterparty", help="对方资产名称或 ID（可选）")
    sp.add_argument("--remark", help="备注")
    sp.add_argument("--book", help="账本名或 ID（缺省默认账本）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_loan_add)

    sp = sub.add_parser("loan-finish", help="借贷结清（写入后自动核验）")
    sp.add_argument("--id", required=True, help="借贷名称或 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_loan_finish)

    sp = sub.add_parser("asset-add", help="新建资产账户（写入后自动核验）")
    sp.add_argument("--name", required=True, help="资产名称")
    sp.add_argument("--money", required=True, help="初始余额")
    sp.add_argument("--type", type=int, default=1, help="资产类型（缺省 1，常见：1 现金类 / 2 信用卡）")
    sp.add_argument("--currency", default="CNY")
    sp.add_argument("--icon", default="cash")
    sp.add_argument("--color", default="#3B82F6")
    sp.add_argument("--remark")
    sp.add_argument("--credit", action="store_true", help="建信用卡资产（须同时给 --statedate/--paydate/--statein/--limit）")
    sp.add_argument("--statedate", type=int, help="信用卡账单日（1-28）")
    sp.add_argument("--paydate", help="信用卡还款日（\"5\"=当月 5 号，\"5d\"=次月 5 号）")
    sp.add_argument("--statein", type=int, help="出账日账单归属开关（0=算当期，默认；1=算上一期；不是免息期天数）")
    sp.add_argument("--limit", help="信用卡额度")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_asset_add)

    sp = sub.add_parser("asset-edit", help="修改资产（名称/余额/图标/颜色/备注）")
    sp.add_argument("--id", required=True, help="资产 ID")
    sp.add_argument("--name")
    sp.add_argument("--money", help="新余额")
    sp.add_argument("--icon")
    sp.add_argument("--color")
    sp.add_argument("--remark")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_asset_edit)

    sp = sub.add_parser("category-add", help="新建分类（--parent 建子分类）")
    sp.add_argument("--name", required=True, help="分类名称")
    sp.add_argument("--income", action="store_true", help="收入分类（缺省为支出）")
    sp.add_argument("--book", help="账本名或 ID（缺省默认账本）")
    sp.add_argument("--icon", help="图标名（如 cateic_lingshi.png）")
    sp.add_argument("--parent", help="父分类名称或 ID（建子分类时）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_category_add)

    sp = sub.add_parser("category-edit", help="修改分类名称/图标")
    sp.add_argument("--id", required=True, help="分类 ID")
    sp.add_argument("--name", help="新名称")
    sp.add_argument("--icon", help="新图标")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_category_edit)

    sp = sub.add_parser("category-delete", help="删除分类")
    sp.add_argument("--id", required=True, help="分类 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_category_delete)

    sp = sub.add_parser("transfer", help="资产间转账")
    sp.add_argument("--from", dest="from_asset", required=True, help="来源资产名称或 ID")
    sp.add_argument("--to", dest="to_asset", required=True, help="目标资产名称或 ID")
    sp.add_argument("--money", required=True, help="出账金额（两位小数以内）")
    sp.add_argument("--fee", help="手续费（与优惠二选一）")
    sp.add_argument("--discount", help="优惠金额（与手续费二选一）")
    sp.add_argument("--remark", help="备注")
    sp.add_argument("--date", help="日期 YYYY-MM-DD（缺省今天）")
    sp.add_argument("--book", help="账本名或 ID（缺省默认账本）")
    sp.add_argument("--to-amount", help="跨币种：转入资产实际到账金额（转入资产币种）")
    sp.add_argument("--estimate", action="store_true", help="跨币种且未给 --to-amount 时按当前汇率估算到账")
    sp.add_argument("--base-money", help="跨币种且两端都不是本位币时：本位币折算金额 bv")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_transfer)

    sp = sub.add_parser("repay", help="信用卡还款（资产间划转）")
    sp.add_argument("--from", dest="from_asset", required=True, help="来源资产名称或 ID")
    sp.add_argument("--to", dest="to_asset", required=True, help="目标资产名称或 ID")
    sp.add_argument("--money", required=True, help="出账金额（两位小数以内）")
    sp.add_argument("--fee", help="手续费（与优惠二选一）")
    sp.add_argument("--discount", help="优惠金额（与手续费二选一）")
    sp.add_argument("--remark", help="备注")
    sp.add_argument("--date", help="日期 YYYY-MM-DD（缺省今天）")
    sp.add_argument("--book", help="账本名或 ID（缺省默认账本）")
    sp.add_argument("--to-amount", help="跨币种：转入资产实际到账金额（转入资产币种）")
    sp.add_argument("--estimate", action="store_true", help="跨币种且未给 --to-amount 时按当前汇率估算到账")
    sp.add_argument("--base-money", help="跨币种且两端都不是本位币时：本位币折算金额 bv")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_repay)

    sp = sub.add_parser("asset-delete", help="删除资产")
    sp.add_argument("--id", required=True, help="资产名称或 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_asset_delete)

    sp = sub.add_parser("batch-modify", help="批量改账（分类/备注/日期/账本）")
    sp.add_argument("--ids", required=True, help="账单 ID，逗号分隔")
    sp.add_argument("--category", help="新分类名称或 ID")
    sp.add_argument("--income", action="store_true", help="分类为收入类（配合 --category）")
    sp.add_argument("--remark", help="新备注")
    sp.add_argument("--date", help="新日期 YYYY-MM-DD")
    sp.add_argument("--book", help="目标账本名或 ID")
    sp.add_argument("--tags", help="标签 ID，逗号分隔（空串清空）")
    sp.add_argument("--flag", type=int, help="flag 位掩码：1=不计收支、2=不计预算，可叠加")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_batch_modify)

    sp = sub.add_parser("batch-delete", help="批量删账")
    sp.add_argument("--ids", required=True, help="账单 ID，逗号分隔")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_batch_delete)

    sp = sub.add_parser("asset-hide", help="隐藏资产")
    sp.add_argument("--id", required=True, help="资产名称或 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_asset_hide)

    sp = sub.add_parser("asset-show", help="恢复显示资产")
    sp.add_argument("--id", required=True, help="资产名称或 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_asset_show)

    sp = sub.add_parser("savings", help="存钱计划列表（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_savings)

    sp = sub.add_parser("repeats", help="周期记账任务列表（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_repeats)

    sp = sub.add_parser("installments", help="分期计划列表（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_installments)

    sp = sub.add_parser("tags", help="标签组与标签列表")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tags)

    sp = sub.add_parser("tag-group-add", help="新建标签组")
    sp.add_argument("--name", required=True, help="组名")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tag_group_add)

    sp = sub.add_parser("tag-group-edit", help="修改标签组名")
    sp.add_argument("--id", required=True, help="组 ID")
    sp.add_argument("--name", required=True, help="新组名")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tag_group_edit)

    sp = sub.add_parser("tag-group-delete", help="删除标签组")
    sp.add_argument("--id", required=True, help="组 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tag_group_delete)

    sp = sub.add_parser("tag-add", help="新建标签")
    sp.add_argument("--name", required=True, help="标签名")
    sp.add_argument("--group", required=True, help="标签组名称或 ID")
    sp.add_argument("--color", help="颜色，如 #FF0000（缺省 #3B82F6）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tag_add)

    sp = sub.add_parser("tag-edit", help="修改标签")
    sp.add_argument("--id", required=True, help="标签 ID")
    sp.add_argument("--name", help="新名称")
    sp.add_argument("--color", help="新颜色")
    sp.add_argument("--group", help="移动到标签组（名称或 ID）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tag_edit)

    sp = sub.add_parser("tag-delete", help="删除标签")
    sp.add_argument("--id", required=True, help="标签 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tag_delete)

    sp = sub.add_parser("tag-archive", help="归档标签")
    sp.add_argument("--id", required=True, help="标签 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tag_archive)

    sp = sub.add_parser("refund", help="对一笔支出退款")
    sp.add_argument("--id", required=True, help="原支出账单 ID")
    sp.add_argument("--money", required=True, help="退款金额（原消费币种；累计不超过原支出）")
    sp.add_argument("--to-asset", help="到账资产名称或 ID（缺省原账资产）")
    sp.add_argument("--account-amount", help="到账资产币种实际金额（与原消费币种不同时必填，或 --estimate）")
    sp.add_argument("--estimate", action="store_true", help="跨币种且未给 --account-amount 时按当前汇率估算")
    sp.add_argument("--base-money", help="两端都不是本位币时：本位币折算金额")
    sp.add_argument("--remark")
    sp.add_argument("--date", help="YYYY-MM-DD（缺省今天）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_refund)

    sp = sub.add_parser("refund-edit", help="修改既有退款（金额/到账资产/日期/备注）")
    sp.add_argument("--id", required=True, help="退款账单 ID（type=20）")
    sp.add_argument("--money", help="新退款额（原消费币种）")
    sp.add_argument("--to-asset", help="新到账资产名称或 ID")
    sp.add_argument("--account-amount", help="到账资产币种实际金额")
    sp.add_argument("--estimate", action="store_true", help="跨币种且无法沿用原比例时按汇率估算")
    sp.add_argument("--base-money", help="两端都不是本位币时：本位币折算金额")
    sp.add_argument("--date", help="YYYY-MM-DD")
    sp.add_argument("--remark")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_refund_edit)

    sp = sub.add_parser("refund-delete", help="删除一条退款（危险；核验原账单退款关系与余额回滚）")
    sp.add_argument("--id", required=True, help="退款账单 ID（type=20）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_refund_delete)

    sp = sub.add_parser("balance-set", help="把资产调到目标余额（平账）")
    sp.add_argument("--asset", required=True, help="资产名称或 ID")
    sp.add_argument("--to", required=True, help="目标余额（资产币种）")
    sp.add_argument("--mode", choices=("bill", "silent"), default="bill",
                    help="bill=生成 flag=1 平账账单（默认）；silent=直接改余额不生成账单")
    sp.add_argument("--date", help="平账账单日期 YYYY-MM-DD（bill 模式）")
    sp.add_argument("--remark", help="追加在「平账(旧 ~ 新)」后的备注")
    sp.add_argument("--category", help="平账账单分类名或 ID（缺省由服务端映射默认分类）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_balance_set)

    sp = sub.add_parser("reimburse", help="报销一笔待报销支出")
    sp.add_argument("--id", required=True, help="待报销账单 ID")
    sp.add_argument("--money", required=True, help="报销金额")
    sp.add_argument("--remark")
    sp.add_argument("--date", help="YYYY-MM-DD（缺省今天）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_reimburse)

    sp = sub.add_parser("upgrade-reimbursement", help="一次性迁移：启用新版报销（账号级）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_upgrade_reimbursement)

    sp = sub.add_parser("cancel-reimburse", help="取消一笔账单的报销关系")
    sp.add_argument("--id", required=True, help="待报销账单 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_cancel_reimburse)

    sp = sub.add_parser("search", help="关键词搜索账单（本地匹配备注/分类名）")
    common(sp, month=True)
    sp.add_argument("--keyword", required=True, help="关键词")
    sp.add_argument("--limit", type=_non_negative_int, default=0,
                    help="最多显示 N 笔（0 表示全部）")
    sp.set_defaults(fn=cmd_search)

    sp = sub.add_parser("export", help="导出账单 CSV（本地生成；stdout 需显式 --raw）")
    common(sp, month=True)
    sp.add_argument("--file", help="输出文件路径（推荐；缺省需同时指定 --raw）")
    sp.add_argument("--raw", action="store_true",
                    help="显式允许把 CSV 输出到非 TTY stdout")
    sp.set_defaults(fn=cmd_export)

    sp = sub.add_parser("duplicates", help="重复账单检测（本地）")
    common(sp)
    sp.set_defaults(fn=cmd_duplicates)

    sp = sub.add_parser("category-add-multiple", help="批量新建分类（逗号分隔名称）")
    sp.add_argument("--names", required=True, help="分类名称，逗号分隔")
    sp.add_argument("--income", action="store_true", help="收入分类（缺省为支出）")
    sp.add_argument("--book", help="账本名或 ID（缺省默认账本）")
    sp.add_argument("--parent", help="父分类名称或 ID（批量建子分类时）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_category_add_multiple)

    sp = sub.add_parser("category-move", help="把子分类迁移到另一个父分类下")
    sp.add_argument("--id", required=True, help="子分类 ID")
    sp.add_argument("--parent", required=True, help="目标父分类 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_category_move)

    sp = sub.add_parser("category-level", help="改分类层级（给 --parent 降为子分类，不给升为一级）")
    sp.add_argument("--id", required=True, help="分类 ID")
    sp.add_argument("--parent", help="目标父分类 ID（缺省 = 升为一级）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_category_level)

    sp = sub.add_parser("category-delete-check", help="删除分类前检查（只读）")
    sp.add_argument("--id", required=True, help="分类 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_category_delete_check)

    sp = sub.add_parser("category-icons", help="分类图标库（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_category_icons)

    sp = sub.add_parser("asset-delete-check", help="删除资产前检查（只读）")
    sp.add_argument("--id", required=True, help="资产名称或 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_asset_delete_check)

    sp = sub.add_parser("asset-info", help="资产详情（只读）")
    sp.add_argument("--id", required=True, help="资产名称或 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_asset_info)

    sp = sub.add_parser("asset-reorder", help="资产排序（按给定顺序，名称或 ID 逗号分隔）")
    sp.add_argument("--ids", required=True, help="资产名称或 ID，逗号分隔")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_asset_reorder)

    sp = sub.add_parser("asset-types", help="资产类型表（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_asset_types)

    sp = sub.add_parser("banks", help="银行列表（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_banks)

    sp = sub.add_parser("tag-reorder-group", help="标签组排序（组名或 ID 逗号分隔）")
    sp.add_argument("--ids", required=True, help="标签组名称或 ID，逗号分隔")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tag_reorder_group)

    sp = sub.add_parser("tag-reorder", help="标签排序（标签 ID 逗号分隔）")
    sp.add_argument("--ids", required=True, help="标签 ID，逗号分隔")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_tag_reorder)

    sp = sub.add_parser("book-hide", help="隐藏账本")
    sp.add_argument("--book", required=True, help="账本名或 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_book_hide)

    sp = sub.add_parser("book-show", help="恢复显示账本")
    sp.add_argument("--book", required=True, help="账本名或 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_book_show)

    sp = sub.add_parser("book-reorder", help="账本排序（账本名或 ID 逗号分隔）")
    sp.add_argument("--ids", required=True, help="账本名或 ID，逗号分隔")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_book_reorder)

    sp = sub.add_parser("book-members", help="共享账本成员列表（只读）")
    sp.add_argument("--book", required=True, help="账本名或 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_book_members)

    sp = sub.add_parser("book-invite-code", help="生成/获取共享账本邀请码（默认脱敏）")
    sp.add_argument("--book", required=True, help="账本名或 ID")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--show-sensitive", action="store_true",
                    help="在 TTY 中经确认后显示完整邀请码")
    sp.set_defaults(fn=cmd_book_invite_code)

    sp = sub.add_parser("book-info-by-code", help="按邀请码查看账本信息（只读，不加入）")
    sp.add_argument("--code-stdin", action="store_true",
                    help="从标准输入/隐藏提示读取邀请码；禁止通过 argv 传递")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_book_info_by_code)

    sp = sub.add_parser("book-types", help="账本类型表（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_book_types)

    sp = sub.add_parser("saving-deposit", help="向存钱计划存入一笔（计划可先用 saving-create 创建，也可在 App 创建）")
    sp.add_argument("--id", required=True, help="存钱计划 ID")
    sp.add_argument("--money", required=True, help="存入金额")
    sp.add_argument("--remark", help="备注")
    sp.add_argument("--date", help="YYYY-MM-DD（缺省今天）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_saving_deposit)

    sp = sub.add_parser("saving-cancel-deposit", help="取消一笔存入")
    sp.add_argument("--id", required=True, help="存入记录 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_saving_cancel_deposit)

    sp = sub.add_parser("saving-delete", help="删除存钱计划")
    sp.add_argument("--id", required=True, help="存钱计划 ID")
    sp.add_argument("--delete-bills", action="store_true", help="同时删除关联账单")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_saving_delete)

    sp = sub.add_parser("saving-create", help="新建存钱计划（写入后自动核验）")
    sp.add_argument("--name", required=True, help="计划名称")
    sp.add_argument("--mode", default="custom",
                    choices=["custom", "fixedAmount"],
                    help="规则类型：custom 目标金额型（缺省）/ fixedAmount 定额周期型；其余 mode 的 rule 字段集未实测、未开放")
    sp.add_argument("--total", help="custom：目标总金额")
    sp.add_argument("--amount", help="fixedAmount：每期金额")
    sp.add_argument("--frequency", help="fixedAmount：周期 day/week/month/quarter/year")
    sp.add_argument("--period", help="fixedAmount：期数（正整数）")
    sp.add_argument("--start", help="开始时间：epoch 秒或 YYYY-MM-DD（缺省现在）")
    sp.add_argument("--end", help="custom：结束时间：epoch 秒或 YYYY-MM-DD（可选）")
    sp.add_argument("--currency", help="币种（可选，缺省服务端默认）")
    sp.add_argument("--remark", help="备注")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_saving_create)

    sp = sub.add_parser("repeat-create", help="新建周期记账任务（会员功能，写入后自动核验）")
    common(sp)
    sp.add_argument("--money", required=True, help="每期金额，最多两位小数")
    sp.add_argument("--category", required=True, help="分类名或 ID")
    sp.add_argument("--income", action="store_true", help="收入任务（缺省为支出）")
    sp.add_argument("--type", required=True,
                    choices=["day", "week", "month", "year", "workday", "bystep"],
                    help="周期类型")
    sp.add_argument("--values", required=True,
                    help="周期值，逗号分隔整数（如每月 1 号填 1、每周一和周三填 1,3）")
    sp.add_argument("--start", required=True, help="开始执行日期 YYYY-MM-DD")
    sp.add_argument("--remark", help="备注")
    sp.add_argument("--from-asset", help="付款资产 ID（可选）")
    sp.add_argument("--target-asset", help="收款资产 ID（可选）")
    sp.add_argument("--end-date", help="结束日期 YYYY-MM-DD（可选）")
    sp.add_argument("--end-count", type=int, help="执行次数上限（可选）")
    sp.set_defaults(fn=cmd_repeat_create)

    sp = sub.add_parser("repeat-toggle", help="开关周期记账任务")
    sp.add_argument("--id", required=True, help="周期任务 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_repeat_toggle)

    sp = sub.add_parser("repeat-delete", help="删除周期记账任务")
    sp.add_argument("--id", required=True, help="周期任务 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_repeat_delete)

    sp = sub.add_parser("repeat-reset", help="重置周期任务计数")
    sp.add_argument("--id", required=True, help="周期任务 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_repeat_reset)

    sp = sub.add_parser("installment-delete", help="删除分期计划")
    sp.add_argument("--id", required=True, help="分期计划 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_installment_delete)

    sp = sub.add_parser("installment-prepay", help="分期提前还款（--payload 传 JSON 对象，字段口径待 App 样本确证）")
    sp.add_argument("--payload", required=True, help="提前还款参数 JSON 对象字符串")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_installment_prepay)

    sp = sub.add_parser("installment-create", help="新建分期计划（须挂信用卡资产，写入后自动核验）")
    common(sp)
    sp.add_argument("--asset", required=True, help="信用卡资产 ID 或名称")
    sp.add_argument("--money", required=True, help="分期总金额，最多两位小数")
    sp.add_argument("--category", required=True, help="分类名或 ID")
    sp.add_argument("--count", required=True, type=int, help="总期数（正整数）")
    sp.add_argument("--start", required=True, help="首期消费时间：YYYY-MM-DD 或 epoch 秒")
    sp.add_argument("--fee", default="0", help="总手续费（缺省 0）")
    sp.add_argument("--fee-type", default="ave", choices=["ave", "first", "last"],
                    help="手续费分摊：ave 平均（缺省）/ first 首期 / last 末期")
    sp.add_argument("--name", help="计划名称（缺省取备注或「分期」）")
    sp.add_argument("--remark", help="备注")
    sp.set_defaults(fn=cmd_installment_create)

    sp = sub.add_parser("cards", help="卡包卡片列表（银行卡/存折/债券/信用卡卡号整理器）")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--show-sensitive", action="store_true",
                    help="显示完整卡号（会进入终端记录/模型上下文）")
    sp.set_defaults(fn=cmd_cards)

    sp = sub.add_parser("card-add", help="新建卡包卡片（写入后自动核验）")
    sp.add_argument("--cardno-stdin", action="store_true",
                    help="从标准输入读取卡号；TTY 下可用隐藏提示")
    sp.add_argument("--type", type=_card_type_arg, default=0,
                    help="类型：0 普通 / 1 信用卡 / 2 存折 / 3 债券 / 4 其他（也可传 normal/credit/bankbook/bond/other）")
    sp.add_argument("--bank", help="银行/发卡机构")
    sp.add_argument("--owner", help="持卡人")
    sp.add_argument("--remark", help="备注")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--show-sensitive", action="store_true",
                    help="输出完整卡号（会进入终端记录/模型上下文）")
    sp.set_defaults(fn=cmd_card_add)

    sp = sub.add_parser("card-edit", help="修改卡包卡片")
    sp.add_argument("--id", required=True, help="卡片 ID")
    sp.add_argument("--cardno-stdin", action="store_true",
                    help="从标准输入读取新卡号；禁止通过 argv 传递")
    sp.add_argument("--type", type=_card_type_arg, help="新类型：0/1/2/3/4（也可传 normal/credit/bankbook/bond/other）")
    sp.add_argument("--bank", help="新银行/发卡机构")
    sp.add_argument("--owner", help="新持卡人")
    sp.add_argument("--remark", help="新备注")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--show-sensitive", action="store_true",
                    help="输出完整卡号（会进入终端记录/模型上下文）")
    sp.set_defaults(fn=cmd_card_edit)

    sp = sub.add_parser("card-delete", help="删除卡包卡片")
    sp.add_argument("--id", required=True, help="卡片 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_card_delete)

    sp = sub.add_parser("card-reorder", help="卡包卡片排序（卡片 ID 逗号分隔）")
    sp.add_argument("--ids", required=True, help="卡片 ID，逗号分隔")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_card_reorder)

    sp = sub.add_parser("category-reorder", help="分类排序（组用分号分隔，每组内 ID 逗号分隔；第一组为顶层分类）")
    sp.add_argument("--groups", required=True, help="如：101,102,103;201,202")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_category_reorder)

    sp = sub.add_parser("import-file", help="第三方账单导入写链路（CSV：官方 13 列模板或旧 7 列简化表头均可，服务端按表头名解析）")
    sp.add_argument("--file", required=True, help="CSV 文件路径")
    sp.add_argument("--book", help="账本名或 ID（缺省默认账本）")
    sp.add_argument("--asset", help="账户资产名或 ID（缺省 -1）")
    sp.add_argument("--pt", default="77", help="导入平台：平台码或平台名（如 77 / 模板导入 / 支付宝），缺省 77=模板导入")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_import_file)

    sp = sub.add_parser("import-template", help="获取官方 13 列导入模板 Qianji_MuBan_V10.csv（直拉官方静态文件，失败回退内置官方原文）")
    sp.add_argument("--out", help="保存到文件路径（推荐）")
    sp.add_argument("--raw", action="store_true",
                    help="显式允许把模板 CSV 输出到非 TTY stdout")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_import_template)

    sp = sub.add_parser("import-delete-pack", help="删除导入包（⚠ 危险：会连带删除该包全部已落账账单，不可恢复）")
    sp.add_argument("--id", required=True, help="导入包 ID")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_import_delete_pack)

    sp = sub.add_parser("asset-statend", help="设置资产统计截止月（仅隐藏资产可用，YYYYMM）")
    sp.add_argument("--id", required=True, help="资产名称或 ID")
    sp.add_argument("--month", required=True, help="YYYYMM，如 202612")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_asset_statend)

    sp = sub.add_parser("profile-update", help="改个人资料（改名/头像）")
    sp.add_argument("--name", help="新用户名")
    sp.add_argument("--avatar", help="新头像 URL")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_profile_update)

    sp = sub.add_parser("import-platforms", help="第三方账单导入平台表（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_import_platforms)

    sp = sub.add_parser("import-packs", help="已上传的导入包列表（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_import_packs)

    sp = sub.add_parser("import-pack-bills", help="导入包内账单列表（已知限制：该 action 在官方 App 里是零调用死代码、服务端未注册，调用直接报错；包内账单请按 packid 查账单）")
    sp.add_argument("--id", required=True, help="导入包 ID")
    sp.add_argument("--page", type=int, default=1)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_import_pack_bills)

    sp = sub.add_parser("login-records", help="登录记录（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_login_records)

    sp = sub.add_parser("profile", help="个人资料（只读）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_profile)

    sp = sub.add_parser("stats", help="本地统计收支")
    common(sp, month=True)
    sp.set_defaults(fn=cmd_stats)
    return p


def cmd_audit(_client, args):
    if args.limit < 0:
        raise QianjiError("PARAM", "--limit 不能为负数")
    rows = state.read_audit(args.limit)
    if getattr(args, "json", False):
        print(_safe_json_dumps({"path": os.path.join(state.state_dir(), state.AUDIT_FILE),
                                "list": rows, "count": len(rows)}))
        return 0
    if not rows:
        print("（暂无审计记录）")
        return 0
    for r in rows:
        writes = ",".join(w.get("path", "?") for w in r.get("writes") or [])
        ids = []
        for w in r.get("writes") or []:
            res = w.get("result") or {}
            if isinstance(res, dict):
                for key in ("new_ids", "update_ids", "del_ids"):
                    ids += [f"{key[:-4]}:{x}" for x in res.get(key) or []]
        status = "失败 " + str(r.get("error_code")) if r.get("error_code") else "成功"
        _safe_print(
            f"{r.get('ts')}  {r.get('command')}  {status}  写={writes or '-'}  "
            f"ID={' '.join(ids) or '-'}  核验={r.get('verified')}"
            + (f"  余额核验={r.get('balance_verified')}"
               if r.get("balance_verified") is not None else ""))
    return 0


def cmd_bill_image(client, args):
    raw = client._find_raw_bill(args.id)
    try:
        keys = validate_image_keys(raw.get("images") or [])
    except ImageError as exc:
        raise QianjiError(exc.code, exc.message) from exc
    rows = [{"key": k, "url": image_url(k, args.size)} for k in keys]
    payload = {"id": str(args.id), "size": args.size, "count": len(rows),
               "images": rows, "url_known": any(r["url"] for r in rows)}
    if not rows:
        human = f"账单 {args.id} 没有图片"
    else:
        lines = [f"账单 {args.id} 图片 {len(rows)} 张（size={args.size}）："]
        for r in rows:
            lines.append("  " + (r["url"] or r["key"]))
        human = "\n".join(lines)
    emit(args, payload, human)
    return 0


def _dry_run_summary(path, request):
    lines = []
    bills = request.get("v", {}).get("bills") if isinstance(request.get("v"), dict) else None
    if path == "/bill/syncall" and isinstance(bills, dict):
        type_names = {"0": "支出", "1": "收入", "2": "转账", "3": "还款",
                      "5": "待报销", "20": "退款"}
        for bill in bills.get("changelist") or []:
            lines.append(
                f"  提交账单 id={bill.get('id')} 类型={type_names.get(str(bill.get('type')), bill.get('type'))}"
                f" 金额={bill.get('money')} 分类={bill.get('cateid')} 资产assetid={bill.get('assetid')}"
                f" 账本={bill.get('bookid')} status={bill.get('status')}"
                f" 备注={_clean_for_terminal(bill.get('remark') or '')}"
                + (f" 图片={len(bill.get('images'))}张" if bill.get("images") else ""))
        for bid in bills.get("dellist") or []:
            lines.append(f"  删除账单 id={bid}")
    else:
        lines.append("  表单字段：" + "、".join(sorted(request)) if request else "  （无表单字段）")
    return lines


def _print_dry_run(args, client, intercept):
    # 卡号/邀请码等敏感字段在预览里同样打码（与审计日志同一规则）。
    request = state.scrub(state.decode_write_request(intercept.path, intercept.body))
    notes = list(getattr(client, "dry_run_notes", None) or [])
    is_bill_sync = intercept.path == "/bill/syncall" and isinstance(
        intercept.body.get("v"), str)
    if getattr(args, "json", False):
        print(_safe_json_dumps({"dry_run": True, "command": args.cmd,
                                "path": intercept.path, "request": request,
                                "raw_v": intercept.body.get("v") if is_bill_sync else None,
                                "images_to_upload": list(
                                    getattr(client, "dry_run_images", None) or []),
                                "notes": notes}))
        return
    lines = [f"[DRY-RUN] 未加 --confirm：没有发送任何写请求（命令 {args.cmd}）。",
             f"将调用：{intercept.path}", "载荷摘要："]
    lines += _dry_run_summary(intercept.path, request)
    for im in getattr(client, "dry_run_images", None) or []:
        lines.append(f"  待上传图片：{im['file']}｜{im['bytes']} 字节｜{im['type']}")
    for note in notes:
        lines.append(f"  注意：{note}")
    raw_v = intercept.body.get("v")
    if is_bill_sync:
        # 原样打印将发送的 v 字段（数字保持 JSON 数字 token，与线上字节一致）。
        lines.append("changelist JSON（原样载荷）：")
        print("\n".join(_clean_for_terminal(line, 2000) for line in lines))
        _safe_print(raw_v)
    else:
        lines.append("请求 JSON：")
        print("\n".join(_clean_for_terminal(line, 2000) for line in lines))
        print(_safe_json_dumps(request))
    hint = "确认无误后追加 --confirm 重新执行"
    if args.cmd in _DANGEROUS_COMMANDS:
        hint += "（危险命令还需 --yes 或交互输入 y）"
    print(hint + "。后续步骤（回拉核验等）在 dry-run 中不会执行。")


# ---------------------------------------------------------------- apply
APPLY_OPS = ("add", "edit", "delete", "refund", "refund-edit", "refund-delete",
             "transfer", "repay", "balance-set")
_APPLY_RESERVED = frozenset({"op", "key", "confirm", "yes", "json"})
_APPLY_STOP_STATUSES = ("unconfirmed", "mismatch")


def _apply_argv(entry):
    argv = [entry["op"]]
    for key, value in entry.items():
        if key in _APPLY_RESERVED:
            continue
        flag = "--" + str(key).replace("_", "-")
        if value is None or value is False:
            continue
        if value is True:
            argv.append(flag)
        elif isinstance(value, list):
            for item in value:
                argv += [flag, str(item)]
        elif isinstance(value, (dict,)):
            raise QianjiError("APPLY_PLAN", f"字段 {key} 不能是对象")
        else:
            argv += [flag, str(value)]
    return argv


def _load_plan(path):
    entries, keys = [], set()
    try:
        fh = open(os.path.expanduser(path), encoding="utf-8")
    except OSError as exc:
        raise QianjiError("APPLY_PLAN", f"无法读取计划文件：{exc.strerror or exc}") from exc
    with fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                entry = json.loads(line)
            except ValueError as exc:
                raise QianjiError("APPLY_PLAN", f"第 {lineno} 行不是合法 JSON：{exc}") from exc
            if not isinstance(entry, dict):
                raise QianjiError("APPLY_PLAN", f"第 {lineno} 行必须是 JSON 对象")
            op, key = entry.get("op"), entry.get("key")
            if op not in APPLY_OPS:
                raise QianjiError("APPLY_PLAN",
                                  f"第 {lineno} 行 op 不支持：{op}（可选：{', '.join(APPLY_OPS)}）")
            if not isinstance(key, str) or not key.strip():
                raise QianjiError("APPLY_PLAN", f"第 {lineno} 行缺少非空字符串 key")
            if key in keys:
                raise QianjiError("APPLY_PLAN", f"第 {lineno} 行 key 重复：{key}")
            keys.add(key)
            entry["_line"] = lineno
            entries.append(entry)
    if not entries:
        raise QianjiError("APPLY_PLAN", "计划文件没有任何操作")
    return entries


def _parse_op(entry):
    parser = build_parser()
    argv = _apply_argv({k: v for k, v in entry.items() if k != "_line"})
    err = io.StringIO()
    try:
        with redirect_stderr(err):
            sub_args = parser.parse_args(argv)
    except SystemExit:
        msg = err.getvalue().strip().splitlines()[-1:] or ["参数错误"]
        raise QianjiError("APPLY_PLAN", f"第 {entry['_line']} 行（key={entry['key']}）参数无效：{msg[0]}")
    return argv, sub_args


def _journal_path(args):
    if args.journal:
        return os.path.expanduser(args.journal)
    base = os.path.splitext(os.path.basename(args.plan))[0] or "plan"
    return os.path.join(state.state_dir(), f"apply-{base}.journal.jsonl")


def _read_journal(path):
    last = {}
    if not os.path.isfile(path):
        return last
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("key"):
                last[row["key"]] = row
    return last


def _append_journal(path, row):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def _intercept_deltas(client, intercept):
    """dry-run 拦截到的写请求对资产余额的预期影响（尽力估算）。"""
    from decimal import Decimal

    deltas, notes = {}, []

    def add(effects):
        for aid, delta in effects or []:
            if aid not in (None, "", "-1"):
                deltas[aid] = deltas.get(aid, Decimal("0")) + delta

    memo = getattr(client, "_raw_bill_memo", {}) or {}
    body = intercept.body or {}
    try:
        v = json.loads(body.get("v") or "{}", parse_int=str, parse_float=str)
    except ValueError:
        v = {}
    if intercept.path == "/bill/syncall":
        bills = (v.get("bills") or {}) if isinstance(v, dict) else {}
        for bill in bills.get("changelist") or []:
            old = memo.get(str(bill.get("id")))
            if old is not None:
                add([(a, -d) for a, d in (fx_mod.bill_effects(old) or [])])
            eff = fx_mod.bill_effects(bill)
            if eff is None:
                notes.append(f"账单类型 {bill.get('type')} 余额影响未知")
            add(eff)
        for bid in bills.get("dellist") or []:
            old = memo.get(str(bid))
            if old is None:
                notes.append(f"删除 {bid}：原账单未在本次读取中，余额回滚未估算")
            else:
                add([(a, -d) for a, d in (fx_mod.bill_effects(old) or [])])
    elif intercept.path == "/bill/refund2" and isinstance(v, dict):
        source = memo.get(str(body.get("did")))
        if v.get("billid") is not None:
            old = memo.get(str(v.get("billid")))
            if old is not None:
                add([(a, -d) for a, d in (fx_mod.bill_effects(old) or [])])
        dest = str(v.get("assetid") or (source or {}).get("assetid") or "-1")
        add([(dest, Decimal(str(v.get("money"))))])
    elif intercept.path == "/asset/submit" and isinstance(v, dict):
        cur = {str(a.get("id")): a for a in client.list_assets(include_hidden=True)}
        old = cur.get(str(v.get("id")))
        if old is not None and v.get("money") is not None:
            add([(str(v.get("id")), Decimal(str(v.get("money"))) - Decimal(str(old.get("money"))))])
    else:
        notes.append(f"{intercept.path} 的余额影响未估算")
    return {k: v for k, v in deltas.items() if v != 0}, notes


def cmd_apply(client, args):
    from decimal import Decimal

    entries = _load_plan(args.plan)
    parsed = [(entry,) + _parse_op(entry) for entry in entries]
    confirm = bool(getattr(args, "confirm", False))
    dangerous = [e["key"] for e, _a, sa in parsed if sa.cmd in _DANGEROUS_COMMANDS]
    if confirm and dangerous and not getattr(args, "yes", False):
        raise QianjiError(
            "CONFIRM_REQUIRED",
            f"计划含危险操作（{', '.join(dangerous)}）：真正执行需在命令行另加 --yes")
    journal = _journal_path(args)
    done = _read_journal(journal) if confirm else {}
    results, totals = [], {}
    stopped = None
    names = {}

    def reset():
        for attr, value in (("write_log", []), ("audit_before", []),
                            ("uploaded_image_keys", []), ("dry_run_notes", []),
                            ("dry_run_images", [])):
            if hasattr(client, attr):
                setattr(client, attr, value)

    for entry, argv, sub_args in parsed:
        key = entry["key"]
        prev = done.get(key)
        if prev and prev.get("status") == "ok":
            results.append({"key": key, "op": entry["op"], "status": "skipped",
                            "reason": "journal 已记录成功"})
            continue
        if prev and prev.get("status") in _APPLY_STOP_STATUSES:
            stopped = (f"key={key} 上次结果为 {prev['status']}（{prev.get('message', '')}），"
                       "需人工核查；确认后编辑 journal 把该行 status 改为 ok 或删除该行再运行")
            results.append({"key": key, "op": entry["op"], "status": "blocked"})
            break
        reset()
        sub_args.confirm = confirm
        sub_args.yes = bool(getattr(args, "yes", False))
        sub_args.json = True
        sub_args._emitted = None
        out = io.StringIO()
        row = {"key": key, "op": entry["op"], "line": entry["_line"]}
        error = None
        try:
            with redirect_stdout(out):
                code = sub_args.fn(client, sub_args)
            payload = sub_args._emitted if isinstance(sub_args._emitted, dict) else {}
            verified = payload.get("verified") is not False and code == 0
            balance_ok = payload.get("balance_verified") is not False
            row["status"] = "ok" if verified and balance_ok else "mismatch"
            ids = [payload.get(k) for k in ("id", "bill_id") if payload.get(k)]
            ids += [b.get("id") for b in payload.get("bills") or [] if isinstance(b, dict)]
            row.update(ids=[str(i) for i in ids], verified=payload.get("verified"),
                       balance_verified=payload.get("balance_verified"))
            if row["status"] != "ok":
                row["message"] = payload.get("reason") or "核验未通过或余额不符"
        except DryRunIntercept as intercept:
            deltas, notes = _intercept_deltas(client, intercept)
            request = state.scrub(state.decode_write_request(intercept.path, intercept.body))
            row.update(status="dry-run", path=intercept.path,
                       summary=[line.strip() for line in _dry_run_summary(intercept.path, request)],
                       notes=list(getattr(client, "dry_run_notes", None) or []) + notes,
                       expected_deltas={k: format(v, "f") for k, v in deltas.items()},
                       raw_v=intercept.body.get("v") if intercept.path == "/bill/syncall" else None)
            for aid, delta in deltas.items():
                totals[aid] = totals.get(aid, Decimal("0")) + delta
        except QianjiError as exc:
            error = exc
            wrote = bool(getattr(client, "write_log", None))
            row.update(status="unconfirmed" if wrote else "failed_no_write",
                       error_code=exc.code, message=exc.message)
        if confirm:
            _maybe_audit(sub_args, client, argv, 0 if row["status"] == "ok" else 1, error)
            row["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            _append_journal(journal, {k: v for k, v in row.items() if k != "raw_v"})
            reset()
        results.append(row)
        if row["status"] not in ("ok", "dry-run"):
            if row["status"] == "failed_no_write" and getattr(args, "keep_going", False):
                continue
            stopped = f"key={key} {row['status']}：{row.get('message', '')}"
            break
    if totals:
        try:
            names = {str(a.get("id")): a.get("name") for a in client.list_assets(include_hidden=True)}
        except QianjiError:
            names = {}
    pending = [e["key"] for e, _a, _s in parsed
               if e["key"] not in {r["key"] for r in results}]
    summary = {
        "plan": args.plan, "confirm": confirm, "journal": journal if confirm else None,
        "results": results, "not_run": pending, "stopped": stopped,
        "expected_net_by_asset": [
            {"asset_id": aid, "asset_name": names.get(aid), "delta": format(d, "f")}
            for aid, d in sorted(totals.items())],
    }
    lines = [f"{'执行' if confirm else 'DRY-RUN（未加 --confirm，没有发送任何写请求）'}：{args.plan}"]
    for r in results:
        line = f"[{r['status']}] {r['key']}（{r['op']}）"
        if r.get("summary"):
            line += "\n    " + "\n    ".join(r["summary"])
        if r.get("notes"):
            line += "\n    注意：" + "；".join(r["notes"])
        if r.get("expected_deltas"):
            line += "\n    预期余额变化：" + "，".join(f"{a} {d}" for a, d in r["expected_deltas"].items())
        if r.get("ids"):
            line += f"｜ID {','.join(r['ids'])}"
        if r.get("message"):
            line += f"｜{r['message']}"
        lines.append(line)
    if summary["expected_net_by_asset"]:
        lines.append("按资产预期净变化（各行独立估算，未叠加前序操作的影响）：")
        lines += [f"  {x['asset_name'] or x['asset_id']}：{x['delta']}"
                  for x in summary["expected_net_by_asset"]]
    if pending:
        lines.append("未执行：" + "、".join(pending))
    if stopped:
        lines.append("已停止：" + stopped)
    if confirm:
        lines.append(f"journal：{journal}")
    emit(args, summary, "\n".join(_clean_for_terminal(x, 4000) for x in lines))
    return 1 if stopped else 0


def _maybe_audit(args, client, argv, exit_code, error=None):
    """--confirm 且真正发出过写请求时追加审计日志；失败只告警不影响结果。"""
    if not getattr(args, "confirm", False) or client is None:
        return
    writes = list(getattr(client, "write_log", None) or [])
    if not writes:
        return
    session = getattr(client, "session", None) or {}
    payload = getattr(args, "_emitted", None)
    entry = {
        "command": args.cmd,
        "argv": list(argv),
        "uid": str(session.get("uid") or ""),
        "credential_source": getattr(client, "credential_source", None),
        "target_ids": [str(x) for x in (
            [getattr(args, "id", None)] if getattr(args, "id", None) else []) + (
            list(getattr(args, "ids", None) or [])
            if isinstance(getattr(args, "ids", None), (list, tuple)) else
            ([getattr(args, "ids")] if getattr(args, "ids", None) else []))],
        "before": list(getattr(client, "audit_before", None) or []),
        "writes": [{"path": w["path"],
                    "request": state.decode_write_request(w["path"], w["body"]),
                    "result": state.summarize_write_result(w["path"], w.get("data"))}
                   for w in writes],
        "after": payload,
        "uploaded_image_keys": list(getattr(client, "uploaded_image_keys", None) or []),
        "exit_code": exit_code,
    }
    if isinstance(payload, dict):
        entry["verified"] = payload.get("verified")
        if "balance_verified" in payload:
            entry["balance_verified"] = payload.get("balance_verified")
    if error is not None:
        entry["error_code"] = getattr(error, "code", type(error).__name__)
        entry["error_message"] = getattr(error, "message", str(error))
        details = getattr(error, "details", None)
        if details:
            entry["error_details"] = details
        entry["verified"] = False
    try:
        state.append_audit(entry, secrets=(str(session.get("utoken") or ""),))
    except OSError as exc:
        _safe_print(f"[AUDIT_WARNING] 审计日志写入失败：{exc}", file=sys.stderr)


def main(argv=None, client_factory=get_client):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "advanced":
        if len(raw_argv) == 1 or raw_argv[1] in ("-h", "--help"):
            _advanced_help()
            return 0
        command = raw_argv[1]
        if command not in _ADVANCED_COMMANDS:
            _safe_print(f"[ADVANCED] 未知高级命令：{command}", file=sys.stderr)
            return 2
        raw_argv = raw_argv[1:]
    assume_yes = "--yes" in raw_argv
    if assume_yes:
        raw_argv = [arg for arg in raw_argv if arg != "--yes"]
    confirm = "--confirm" in raw_argv
    if confirm:
        raw_argv = [arg for arg in raw_argv if arg != "--confirm"]
    parser = build_parser()
    _reject_sensitive_argv(parser, raw_argv)
    args = parser.parse_args(raw_argv)
    args.yes = bool(assume_yes or getattr(args, "yes", False))
    args.confirm = bool(confirm or getattr(args, "confirm", False))
    # 写命令不带 --confirm 时只 dry-run，无需危险确认；真正提交时
    # 危险命令仍需 --yes 或交互 y。非写入的敏感命令保持原确认语义。
    if args.cmd in _DANGEROUS_COMMANDS and (
            args.confirm or args.cmd not in _WRITE_COMMANDS):
        if not _confirm_dangerous(args):
            return 1
    client = None
    try:
        client = None if getattr(args, "no_client", False) else client_factory()
        if client is not None:
            try:
                client.dry_run = not args.confirm
            except AttributeError:
                pass
        code = args.fn(client, args)
        _maybe_audit(args, client, raw_argv, code)
        return code
    except DryRunIntercept as intercept:
        _print_dry_run(args, client, intercept)
        return 0
    except QianjiError as e:
        _maybe_audit(args, client, raw_argv, 1, e)
        if getattr(args, "json", False):
            payload = {"error": {"code": e.code, "message": e.message}}
            if getattr(e, "details", None):
                payload["error"].update(e.details)
            print(_safe_json_dumps(payload), file=sys.stderr)
        else:
            _safe_print(f"[{e.code}] {e.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
