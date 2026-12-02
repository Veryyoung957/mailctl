#!/usr/bin/env python3
"""mailctl —— 给人和 agent 用的邮件命令行。

只用 Python 标准库（3.10+）：IMAP 读信、SMTP 发信，支持腾讯企业邮 / QQ / 163 /
Gmail / Outlook / iCloud 以及任意自定义 IMAP/SMTP 服务器。

设计取向：
  * 给 agent 用 —— 每条命令都可以 --json，输出字段稳定；错误也走 JSON 到 stderr。
  * 默认安全   —— 读操作永不改状态（BODY.PEEK）；删除默认只移到回收站；
                  一次影响多条时要求 --yes；发信可 --dry-run 预览。
  * 省 token   —— list/search 一行一封；read 可去掉引用与签名。
  * 凭据不外泄 —— 密码只从配置文件(600)/password_cmd/环境变量读，永不回显、永不入日志。

示例：
    mailctl account add                    # 交互式添加账号（密码不回显）
    mailctl status --probe                 # 真连一次 IMAP/SMTP 验证
    mailctl list -n 10                     # 最近 10 封
    mailctl search --from billing --since 30d
    mailctl read 12345 --clean
    mailctl send --to a@b.com --subject Hi --body "hello" --dry-run
"""

from __future__ import annotations

import argparse
import base64
import getpass
import imaplib
import json
import os
import re
import smtplib
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path

VERSION = "1.0.0"

# 退出码：给 agent 判断用
EXIT_OK = 0
EXIT_OTHER = 1
EXIT_CONFIG = 2
EXIT_NOT_FOUND = 3
EXIT_POLICY = 4
EXIT_NETWORK = 5

CONFIG_PATH = Path(
    os.environ.get("MAILCTL_CONFIG")
    or (Path.home() / ".config" / "mailctl" / "accounts.json")
)
# 审计日志：默认跟着配置文件放（便于迁移，也避免 ~/.local/share 不可写时静默失败）
AUDIT_PATH = Path(
    os.environ.get("MAILCTL_AUDIT")
    or (Path.home() / ".local" / "share" / "mailctl" / "audit.jsonl")
)


def set_audit_path(config_path: Path) -> None:
    """没有显式 MAILCTL_AUDIT 时，把审计日志放到配置文件同目录。"""
    global AUDIT_PATH
    if not os.environ.get("MAILCTL_AUDIT"):
        AUDIT_PATH = Path(config_path).expanduser().parent / "audit.jsonl"

# ────────────────────────────────────────────────────────────── 服务商预设

PRESETS = {
    "exmail": {  # 腾讯企业邮
        "label": "腾讯企业邮",
        "imap_host": "imap.exmail.qq.com",
        "imap_port": 993,
        "smtp_host": "smtp.exmail.qq.com",
        "smtp_port": 465,
        "password_hint": "客户端专用密码（开了安全登录时）或邮箱密码",
        "save_sent": "auto",
    },
    "qq": {  # QQ 个人邮箱
        "label": "QQ 邮箱",
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "password_hint": "16 位授权码（设置 → 账户 → 开启 IMAP/SMTP 后生成）",
        "save_sent": "auto",
    },
    "163": {
        "label": "网易 163",
        "imap_host": "imap.163.com",
        "imap_port": 993,
        "smtp_host": "smtp.163.com",
        "smtp_port": 465,
        "password_hint": "客户端授权码",
        "save_sent": "auto",
    },
    "126": {
        "label": "网易 126",
        "imap_host": "imap.126.com",
        "imap_port": 993,
        "smtp_host": "smtp.126.com",
        "smtp_port": 465,
        "password_hint": "客户端授权码",
        "save_sent": "auto",
    },
    "gmail": {
        "label": "Gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 587,
        "smtp_security": "starttls",
        "password_hint": "应用专用密码（App Password）",
        "save_sent": "auto",
    },
    "outlook": {
        "label": "Outlook / Microsoft 365",
        "imap_host": "outlook.office365.com",
        "imap_port": 993,
        "smtp_host": "smtp.office365.com",
        "smtp_port": 587,
        "smtp_security": "starttls",
        "password_hint": "多为应用密码；若账号强制现代认证需改用 Graph，本工具不支持",
        "save_sent": "auto",
    },
    "icloud": {
        "label": "iCloud",
        "imap_host": "imap.mail.me.com",
        "imap_port": 993,
        "smtp_host": "smtp.mail.me.com",
        "smtp_port": 587,
        "smtp_security": "starttls",
        "password_hint": "App 专用密码",
        "save_sent": "auto",
    },
    "custom": {
        "label": "自定义服务器",
        "imap_host": "",
        "imap_port": 993,
        "smtp_host": "",
        "smtp_port": 465,
        "password_hint": "邮箱密码或应用专用密码",
        "save_sent": "append",
    },
}

DOMAIN_PRESET = {
    "qq.com": "qq",
    "exmail.qq.com": "exmail",
    "163.com": "163",
    "126.com": "126",
    "gmail.com": "gmail",
    "googlemail.com": "gmail",
    "outlook.com": "outlook",
    "hotmail.com": "outlook",
    "live.com": "outlook",
    "icloud.com": "icloud",
    "me.com": "icloud",
    "mac.com": "icloud",
}


class MailError(Exception):
    """带退出码的、可以给用户看的错误。"""

    def __init__(self, message: str, code: int = EXIT_OTHER, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.hint = hint


# ────────────────────────────────────────────────────────────── 配置与凭据


def load_config(path: Path = CONFIG_PATH) -> dict:
    if not path.exists():
        return {"default_account": None, "accounts": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise MailError(
            f"配置文件不是合法 JSON：{path}（{exc}）", EXIT_CONFIG
        ) from exc
    data.setdefault("accounts", {})
    return data


def save_config(cfg: dict, path: Path = CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def pick_account(cfg: dict, name: str | None) -> tuple[str, dict]:
    accounts = cfg.get("accounts") or {}
    if not accounts:
        raise MailError(
            "还没有配置任何邮箱账号",
            EXIT_CONFIG,
            hint="先运行：mailctl account add",
        )
    if name:
        if name not in accounts:
            raise MailError(
                f"没有名为 {name} 的账号（可用：{', '.join(accounts)}）", EXIT_CONFIG
            )
        return name, accounts[name]
    default = cfg.get("default_account")
    if default and default in accounts:
        return default, accounts[default]
    if len(accounts) == 1:
        return next(iter(accounts.items()))
    raise MailError(
        f"有多个账号，请用 --account 指定（可用：{', '.join(accounts)}）", EXIT_CONFIG
    )


def account_password(name: str, acct: dict) -> str:
    """按 环境变量 → password_cmd → 配置文件 的顺序取密码。永不打印。"""
    env_key = acct.get("password_env") or f"MAILCTL_PASSWORD_{re.sub(r'[^A-Za-z0-9]', '_', name).upper()}"
    from_env = os.environ.get(env_key)
    if from_env:
        return from_env

    cmd = acct.get("password_cmd")
    if cmd:
        try:
            out = subprocess.run(
                cmd, shell=True, capture_output=True, text=True, timeout=30
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise MailError(f"password_cmd 执行失败：{exc}", EXIT_CONFIG) from exc
        if out.returncode != 0:
            raise MailError(
                f"password_cmd 返回 {out.returncode}：{out.stderr.strip()[:200]}", EXIT_CONFIG
            )
        return out.stdout.strip()

    pwd = acct.get("password")
    if pwd:
        return pwd
    raise MailError(
        f"账号 {name} 没有密码",
        EXIT_CONFIG,
        hint=f"设置环境变量 {env_key}，或重新运行 mailctl account add",
    )


def audit(entry: dict) -> None:
    """所有写操作留痕，不记正文、不记密码。"""
    try:
        AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass  # 审计写不进去不该让操作失败


# ────────────────────────────────────────────────────────────── 文本解码


def imap_utf7_decode(text: str) -> str:
    """IMAP 的 modified UTF-7 → 普通 Unicode（中文文件夹名靠它才可读）。"""
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch != "&":
            out.append(ch)
            i += 1
            continue
        j = text.find("-", i)
        if j == -1:
            out.append(text[i:])
            break
        token = text[i + 1:j]
        if token == "":
            out.append("&")
        else:
            b64 = token.replace(",", "/")
            try:
                raw = base64.b64decode(b64 + "=" * (-len(b64) % 4))
                out.append(raw.decode("utf-16-be"))
            except (ValueError, UnicodeDecodeError):
                out.append(text[i:j + 1])
        i = j + 1
    return "".join(out)


def imap_utf7_encode(text: str) -> str:
    """普通 Unicode → IMAP 的 modified UTF-7。纯 ASCII 名字原样返回。"""
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            raw = "".join(buf).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",") + "-")
            buf.clear()

    for ch in text:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def mask(text: str) -> str:
    if not text:
        return ""
    if len(text) <= 6:
        return "*" * len(text)
    return f"{text[:2]}{'*' * (len(text) - 4)}{text[-2:]}"


def decode_bytes(data: bytes, charset: str | None) -> str:
    """邮件里的 charset 经常是 unknown-8bit / gb2312 这类雷区，逐个回退。"""
    for candidate in (charset, "utf-8", "gb18030", "big5", "latin-1"):
        if not candidate:
            continue
        try:
            return data.decode(candidate, "ignore")
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "ignore")


def decode_header_value(raw) -> str:
    if not raw:
        return ""
    parts = []
    for text, enc in decode_header(raw):
        parts.append(decode_bytes(text, enc) if isinstance(text, bytes) else text)
    return "".join(parts).strip()


def html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", html)
    html = re.sub(r"<[^>]+>", "", html)
    import html as _html

    text = _html.unescape(html)
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


QUOTE_STARTS = [
    re.compile(r"^\s*>"),
    re.compile(r"^\s*-{2,}\s*(原始邮件|Original Message|Forwarded message)", re.I),
    re.compile(r"^\s*On .{0,120}wrote:\s*$", re.I),
    re.compile(r"^\s*在\s*.{0,120}写道[:：]\s*$"),
    re.compile(r"^\s*_{5,}\s*$"),
]


def strip_quoted(text: str) -> str:
    """去掉引用块与签名，只留本轮新写的内容（给 agent 省 token）。"""
    lines = text.splitlines()
    cut = len(lines)
    for i, line in enumerate(lines):
        if any(p.match(line) for p in QUOTE_STARTS):
            cut = i
            break
    body = lines[:cut]
    # 去掉尾部签名：在末尾 20 行里找 "--" / "-- " 分隔行，取**最早**那个。
    # （有些邮件尾部还有第二个 "--"，从后往前找会漏掉真正的签名边界）
    tail_start = max(len(body) - 20, 0)
    seps = [i for i in range(tail_start, len(body)) if body[i].strip() in {"--", "-- "}]
    if seps:
        body = body[: seps[0]]
    return "\n".join(body).strip()


# ────────────────────────────────────────────────────────────── 消息模型


@dataclass
class Msg:
    uid: str
    folder: str
    subject: str = ""
    from_name: str = ""
    from_addr: str = ""
    to: list[str] = None  # type: ignore[assignment]
    date: datetime | None = None
    unread: bool = False
    flagged: bool = False
    size: int = 0
    preview: str = ""
    body: str = ""
    attachments: list[dict] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.to = self.to or []
        self.attachments = self.attachments or []

    def as_dict(self) -> dict:
        d = {
            "uid": self.uid,
            "folder": self.folder,
            "subject": self.subject,
            "from": {"name": self.from_name, "address": self.from_addr},
            "to": self.to,
            "date": self.date.isoformat(timespec="seconds") if self.date else None,
            "unread": self.unread,
            "flagged": self.flagged,
            "size": self.size,
            "preview": self.preview,
        }
        if self.body:
            d["body"] = self.body
        if self.attachments:
            d["attachments"] = self.attachments
        return d


def parse_date(raw: str) -> datetime | None:
    try:
        return parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None


def iter_fetch(data) -> list[tuple[int, bytes, bytes]]:
    """把 imaplib 的 FETCH 响应拆成 [(uid, meta, content)]。"""
    out = []
    for item in data or []:
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        meta, content = item[0] or b"", item[1]
        m = re.search(rb"UID (\d+)", meta)
        out.append((int(m.group(1)) if m else 0, meta, content))
    return sorted(out, key=lambda x: x[0])


def imap_date(value: str) -> str:
    """接受 2026-11-01 / 30d / 3w / today，转成 IMAP 的 DD-Mon-YYYY。"""
    value = (value or "").strip().lower()
    today = datetime.now()
    if value in {"today", "today's"}:
        return today.strftime("%d-%b-%Y")
    m = re.fullmatch(r"(\d+)\s*([dwmy])", value)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"d": timedelta(days=n), "w": timedelta(weeks=n),
                 "m": timedelta(days=30 * n), "y": timedelta(days=365 * n)}[unit]
        return (today - delta).strftime("%d-%b-%Y")
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%b-%Y"):
        try:
            return datetime.strptime(value, fmt).strftime("%d-%b-%Y")
        except ValueError:
            continue
    raise MailError(f"看不懂的日期：{value}（用 2026-11-01 或 30d 这种）", EXIT_OTHER)


# ────────────────────────────────────────────────────────────── IMAP 连接


class IMAP:
    def __init__(self, name: str, acct: dict) -> None:
        self.name = name
        self.acct = acct
        self.conn: imaplib.IMAP4 | None = None

    def __enter__(self) -> "IMAP":
        host = self.acct["imap_host"]
        port = int(self.acct.get("imap_port") or 993)
        timeout = int(self.acct.get("timeout") or 30)
        try:
            if str(self.acct.get("imap_security") or "ssl") == "starttls":
                conn = imaplib.IMAP4(host, port, timeout=timeout)
                conn.starttls(ssl.create_default_context())
            else:
                conn = imaplib.IMAP4_SSL(host, port, timeout=timeout)
            conn.login(self.acct["email"], account_password(self.name, self.acct))
        except imaplib.IMAP4.error as exc:
            raise MailError(
                f"IMAP 登录失败（{host}:{port}）：{exc}",
                EXIT_CONFIG,
                hint="腾讯企业邮：确认管理员放行了客户端访问权限，且用的是客户端专用密码",
            ) from exc
        except (OSError, ssl.SSLError) as exc:
            raise MailError(f"连不上 IMAP {host}:{port}：{exc}", EXIT_NETWORK) from exc
        self.conn = conn
        return self

    def __exit__(self, *exc) -> None:
        if self.conn:
            try:
                self.conn.logout()
            except Exception:  # noqa: BLE001
                try:
                    self.conn.shutdown()
                except Exception:  # noqa: BLE001
                    pass

    # -- 基础 --------------------------------------------------------

    def select(self, folder: str, readonly: bool = True) -> int:
        assert self.conn
        typ, data = self.conn.select(self.quote(folder), readonly=readonly)
        if typ != "OK":
            raise MailError(f"打不开文件夹 {folder}：{data}", EXIT_NOT_FOUND)
        try:
            return int(data[0])
        except (TypeError, ValueError, IndexError):
            return 0

    @staticmethod
    def quote(folder: str) -> str:
        # 中文文件夹名要先转成 IMAP 的 modified UTF-7
        encoded = imap_utf7_encode(folder)
        return '"' + encoded.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def folders(self) -> list[dict]:
        assert self.conn
        typ, data = self.conn.list()
        if typ != "OK":
            return []
        out = []
        for raw in data or []:
            if not isinstance(raw, bytes):
                continue
            line = raw.decode("utf-8", "ignore")
            m = re.match(r'\((?P<flags>[^)]*)\)\s+"(?P<delim>[^"]*)"\s+(?P<name>.*)$', line)
            if not m:
                continue
            raw_name = m.group("name").strip().strip('"')
            name = imap_utf7_decode(raw_name)
            flags = m.group("flags").upper()
            out.append({"name": name, "flags": flags, "delimiter": m.group("delim"),
                        "raw_name": raw_name})
        return out

    def find_special(self, kind: str) -> str | None:
        """按 SPECIAL-USE 或常见名称找 Sent / Drafts / Trash / Junk。"""
        folders = self.folders()
        special = {"sent": "\\SENT", "drafts": "\\DRAFTS", "trash": "\\TRASH", "junk": "\\JUNK"}[kind]
        for f in folders:
            if special in f["flags"]:
                return f["name"]
        aliases = {
            "sent": ["sent", "sent messages", "sent items", "已发送", "已发送邮件", "已寄郵件"],
            "drafts": ["drafts", "草稿", "草稿箱"],
            "trash": ["trash", "deleted", "deleted messages", "已删除", "已删除邮件", "回收站"],
            "junk": ["junk", "spam", "junk e-mail", "垃圾邮件", "廣告郵件"],
        }[kind]
        for f in folders:
            if f["name"].lower() in aliases:
                return f["name"]
        return None

    def search_uids(self, criteria: str = "ALL") -> list[int]:
        assert self.conn
        typ, data = self.conn.uid("search", None, criteria)
        if typ != "OK":
            return []
        return [int(x) for x in (data[0].split() if data and data[0] else [])]

    def fetch_headers(self, uids: list[int]) -> list[Msg]:
        """批量拉邮件头（不发已读回执、不改状态）。"""
        assert self.conn
        out: list[Msg] = []
        for i in range(0, len(uids), 100):
            spec = ",".join(str(u) for u in uids[i:i + 100])
            typ, data = self.conn.uid(
                "fetch", spec,
                "(FLAGS RFC822.SIZE INTERNALDATE "
                "BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)])",
            )
            if typ != "OK":
                continue
            for uid, meta, content in iter_fetch(data):
                if not uid:
                    continue
                msg = message_from_bytes(content)
                flags = meta.decode("utf-8", "ignore").upper()
                out.append(
                    Msg(
                        uid=str(uid),
                        folder="",
                        subject=decode_header_value(msg.get("Subject")),
                        from_name=decode_header_value(parseaddr(msg.get("From", ""))[0]),
                        from_addr=parseaddr(msg.get("From", ""))[1],
                        to=[a for _, a in [parseaddr(x) for x in (msg.get_all("To") or [])] if a],
                        # 有些服务器的副本没有 Date 头，退回服务器收件时间
                        date=parse_date(msg.get("Date", "")) or _internal_date(meta),
                        unread="\\SEEN" not in flags,
                        flagged="\\FLAGGED" in flags,
                        size=_fetch_size(meta),
                    )
                )
        return sorted(out, key=lambda m: (m.date or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)

    def fetch_full(self, uid: str) -> Msg:
        assert self.conn
        typ, data = self.conn.uid("fetch", uid, "(FLAGS BODY.PEEK[])")
        if typ != "OK" or not data:
            raise MailError(f"找不到 UID {uid}", EXIT_NOT_FOUND)
        items = iter_fetch(data)
        if not items:
            raise MailError(f"读不到 UID {uid} 的内容", EXIT_NOT_FOUND)
        _, meta, raw = items[-1]
        msg = message_from_bytes(raw)
        flags = meta.decode("utf-8", "ignore").upper()
        out = Msg(
            uid=str(uid),
            folder="",
            subject=decode_header_value(msg.get("Subject")),
            from_name=decode_header_value(parseaddr(msg.get("From", ""))[0]),
            from_addr=parseaddr(msg.get("From", ""))[1],
            to=[a for _, a in [parseaddr(x) for x in (msg.get_all("To") or [])] if a],
            date=parse_date(msg.get("Date", "")),
            unread="\\SEEN" not in flags,
            flagged="\\FLAGGED" in flags,
            size=_fetch_size(meta) or len(raw),
        )
        out.body, out.attachments = extract_body(msg)
        return out


def _internal_date(meta: bytes) -> datetime | None:
    """从 FETCH 元信息里取服务器记录的收件时间（邮件头没有 Date 时的兜底）。"""
    m = re.search(rb'INTERNALDATE "([^"]+)"', meta or b"")
    if not m:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S %z", "%d-%b-%Y %H:%M:%S"):
        try:
            return datetime.strptime(m.group(1).decode(), fmt)
        except ValueError:
            continue
    return None


def _fetch_size(meta: bytes) -> int:
    m = re.search(rb"RFC822\.SIZE (\d+)", meta or b"")
    return int(m.group(1)) if m else 0


def extract_body(msg) -> tuple[str, list[dict]]:
    """优先 text/plain，只有 HTML 时降级转换；顺带收集附件清单。"""
    text = ""
    html = ""
    attachments: list[dict] = []
    index = 0
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        disposition = (part.get("Content-Disposition") or "").lower()
        if filename or "attachment" in disposition:
            payload = part.get_payload(decode=True) or b""
            attachments.append(
                {
                    "index": index,
                    "filename": decode_header_value(filename or "(unnamed)"),
                    "content_type": part.get_content_type(),
                    "size": len(payload),
                }
            )
            index += 1
            continue
        if part.get_content_type() == "text/plain" and not text:
            text = decode_bytes(part.get_payload(decode=True) or b"", part.get_content_charset())
        elif part.get_content_type() == "text/html" and not html:
            html = decode_bytes(part.get_payload(decode=True) or b"", part.get_content_charset())
    if not text.strip() and html:
        text = html_to_text(html)
    return text.strip(), attachments


# ────────────────────────────────────────────────────────────── SMTP 发送


def smtp_send(name: str, acct: dict, msg: EmailMessage) -> None:
    host = acct["smtp_host"]
    port = int(acct.get("smtp_port") or 465)
    security = str(acct.get("smtp_security") or "ssl")
    timeout = int(acct.get("timeout") or 40)
    ctx = ssl.create_default_context()
    try:
        if security == "starttls":
            server = smtplib.SMTP(host, port, timeout=timeout)
            server.ehlo()
            server.starttls(context=ctx)
        else:
            server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=timeout)
    except (OSError, ssl.SSLError) as exc:
        raise MailError(f"连不上 SMTP {host}:{port}：{exc}", EXIT_NETWORK) from exc
    try:
        server.ehlo()
        server.login(acct["email"], account_password(name, acct))
        server.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError(
            f"SMTP 认证失败：{exc.smtp_code}",
            EXIT_CONFIG,
            hint="腾讯企业邮要用客户端专用密码；确认管理员允许外部客户端发信",
        ) from exc
    except smtplib.SMTPException as exc:
        raise MailError(f"SMTP 发送失败：{exc}", EXIT_OTHER) from exc
    finally:
        try:
            server.quit()
        except Exception:  # noqa: BLE001
            try:
                server.close()
            except Exception:  # noqa: BLE001
                pass


def save_sent_mode(acct: dict) -> str:
    """返回 "auto"（服务器自己存）/ "append"（我们 APPEND）/ "off"（不存）。

    QQ、腾讯企业邮、Gmail、Outlook、iCloud 都会把 SMTP 发出的邮件自动放进
    “已发送”（有几秒到几分钟延迟），此时再 APPEND 会产生重复副本；
    而自建 Dovecot 之类需要显式 APPEND。
    """
    value = acct.get("save_sent")
    if value is False:
        return "off"
    if value is True:
        return "append"
    if isinstance(value, str) and value in {"auto", "append", "off"}:
        return value
    preset = PRESETS.get(acct.get("preset", ""), {})
    return preset.get("save_sent", "auto")


def append_to_sent(name: str, acct: dict, raw: bytes) -> str | None:
    """SMTP 不会自动留副本，这里 APPEND 到已发送文件夹。失败只警告。"""
    if save_sent_mode(acct) != "append":
        return None
    try:
        with IMAP(name, acct) as im:
            sent = acct.get("sent_folder") or im.find_special("sent")
            if not sent:
                return None
            assert im.conn
            # 有些服务器（QQ/企业邮）要先 SELECT 过文件夹才真正落盘，
            # 否则 APPEND 返回 OK 但邮件不会出现。
            im.select("INBOX")
            typ, _ = im.conn.append(im.quote(sent), "(\\Seen)", None, raw)
            return sent if typ == "OK" else None
    except MailError:
        return None


def build_message(
    acct: dict,
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    attachments: list[str] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    body_html: str | None = None,
    headers: list[str] | None = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((acct.get("from_name") or "", acct["email"]))
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=acct["email"].split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        chain = f"{references} {in_reply_to}".strip() if references else in_reply_to
        msg["References"] = chain
    msg.set_content(body)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    for raw_header in headers or []:
        if ":" not in raw_header:
            raise MailError(f"头部格式应为 'Key: Value'：{raw_header}", EXIT_OTHER)
        key, _, value = raw_header.partition(":")
        msg[key.strip()] = value.strip()
    for path_str in attachments or []:
        p = Path(path_str).expanduser()
        if not p.is_file():
            raise MailError(f"附件不存在：{path_str}", EXIT_OTHER)
        data = p.read_bytes()
        maintype, _, subtype = (p.suffix.lstrip(".").lower() or "octet-stream").partition("/")
        if maintype in {"png", "jpg", "jpeg", "gif", "webp"}:
            msg.add_attachment(data, maintype="image", subtype="jpeg" if maintype == "jpg" else maintype,
                               filename=p.name)
        elif maintype == "pdf":
            msg.add_attachment(data, maintype="application", subtype="pdf", filename=p.name)
        else:
            msg.add_attachment(data, maintype="application", subtype="octet-stream", filename=p.name)
    return msg


# ────────────────────────────────────────────────────────────── 输出


class Out:
    def __init__(self, as_json: bool, quiet: bool = False) -> None:
        self.json = as_json
        self.quiet = quiet

    def emit(self, payload: dict | list, text: str = "") -> None:
        if self.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif not self.quiet and text:
            print(text)

    def error(self, err: MailError) -> int:
        if self.json:
            body = {"error": err.message, "code": err.code}
            if err.hint:
                body["hint"] = err.hint
            print(json.dumps(body, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"错误：{err.message}", file=sys.stderr)
            if err.hint:
                print(f"提示：{err.hint}", file=sys.stderr)
        return err.code


def human_size(n: int) -> str:
    for unit in ("B", "K", "M", "G"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}T"


def fmt_msg_line(m: Msg) -> str:
    flag = "*" if m.unread else " "
    star = "!" if m.flagged else " "
    date = m.date.astimezone().strftime("%m-%d %H:%M") if m.date else "  ?   "
    who = m.from_name or m.from_addr or "(未知)"
    if len(who) > 18:
        who = who[:17] + "…"
    subj = m.subject or "(无主题)"
    return f"{flag}{star} {m.uid:>7} {date}  {who:<18} | {subj}"


def fmt_msg_detail(m: Msg) -> str:
    lines = [
        f"UID:     {m.uid}",
        f"From:    {formataddr((m.from_name, m.from_addr))}",
        f"To:      {', '.join(m.to)}",
        f"Date:    {m.date.astimezone().strftime('%Y-%m-%d %H:%M %Z') if m.date else '-'}",
        f"Subject: {m.subject}",
        f"Flags:   {'unread ' if m.unread else ''}{'flagged' if m.flagged else ''}".strip() or "-",
    ]
    if m.attachments:
        lines.append("附件:    " + ", ".join(
            f"[{a['index']}] {a['filename']} ({human_size(a['size'])})" for a in m.attachments
        ))
    lines += ["", m.body or "(空)"]
    return "\n".join(lines)


# ────────────────────────────────────────────────────────────── 命令实现


def _ask(prompt: str, default: str = "") -> str:
    """非交互场景（stdin 被管道占用）时给出清楚的错误，而不是 EOFError 栈。"""
    try:
        return input(prompt).strip() or default
    except EOFError as exc:
        raise MailError(
            f"需要交互输入：{prompt.strip()}"
            "\n请补齐参数（如 --email/--preset/--imap-host/--smtp-host）后重试",
            EXIT_OTHER,
        ) from exc


def cmd_account_add(args, out: Out) -> int:
    print("添加邮箱账号（密码输入不回显）", file=sys.stderr)
    email = (args.email or _ask("邮箱地址: ")).strip()
    if not email or "@" not in email:
        raise MailError(f"邮箱地址不合法：{email}", EXIT_OTHER)

    preset = args.preset
    if not preset:
        domain = email.split("@")[-1].lower()
        guess = DOMAIN_PRESET.get(domain, "custom")
        table = "  ".join(f"{k}({v['label']})" for k, v in PRESETS.items())
        shown = _ask(f"服务商预设 [默认 {guess}]（{table}）: ", guess)
        preset = shown
    if preset not in PRESETS:
        raise MailError(f"未知预设 {preset}，可选：{', '.join(PRESETS)}", EXIT_OTHER)
    p = PRESETS[preset]
    print(f"  服务商：{p['label']}  密码要求：{p['password_hint']}", file=sys.stderr)

    imap_host = args.imap_host or p["imap_host"] or _ask("IMAP 服务器: ")
    smtp_host = args.smtp_host or p["smtp_host"] or _ask("SMTP 服务器: ")
    if not imap_host or not smtp_host:
        raise MailError("IMAP/SMTP 服务器不能为空", EXIT_OTHER)

    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("密码/授权码: ")
    if not password:
        raise MailError("密码为空", EXIT_OTHER)

    name = args.name or re.split(r"[@.]", email)[0]
    cfg = load_config(Path(args.config))
    cfg.setdefault("accounts", {})
    acct = {
        "email": email,
        "preset": preset,
        "imap_host": imap_host,
        "imap_port": int(args.imap_port or p["imap_port"]),
        "imap_security": args.imap_security or "ssl",
        "smtp_host": smtp_host,
        "smtp_port": int(args.smtp_port or p["smtp_port"]),
        "smtp_security": args.smtp_security or p.get("smtp_security", "ssl"),
        "from_name": args.from_name or "",
        "save_sent": p.get("save_sent", "auto"),
        "password": password,
        "policy": {"allow_send": True, "allow_delete": False, "max_bulk": 20},
    }
    cfg["accounts"][name] = acct
    if not cfg.get("default_account") or len(cfg["accounts"]) == 1:
        cfg["default_account"] = name
    save_config(cfg, Path(args.config))

    audit({"action": "account_add", "account": name, "email": email, "preset": preset})
    out.emit(
        {"status": "added", "account": name, "email": email, "preset": preset,
         "config": str(Path(args.config))},
        f"✓ 已添加账号 {name}（{email}，{p['label']}）\n  配置：{Path(args.config)}（权限 600）\n"
        f"  下一步：mailctl status --probe --account {name}",
    )
    return EXIT_OK


def cmd_accounts(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    accounts = cfg.get("accounts") or {}
    rows = []
    for name, a in accounts.items():
        rows.append(
            {
                "account": name,
                "email": a.get("email"),
                "preset": a.get("preset"),
                "imap": f"{a.get('imap_host')}:{a.get('imap_port')}",
                "smtp": f"{a.get('smtp_host')}:{a.get('smtp_port')}",
                "default": name == cfg.get("default_account"),
                "has_password": bool(a.get("password") or a.get("password_cmd") or a.get("password_env")),
            }
        )
    text = "\n".join(
        f"{'*' if r['default'] else ' '} {r['account']:<12} {r['email']:<28} "
        f"{r['preset']:<8} {r['imap']}"
        for r in rows
    ) or "（没有账号，运行 mailctl account add）"
    out.emit({"accounts": rows, "default": cfg.get("default_account")}, text)
    return EXIT_OK


def cmd_status(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    report: dict = {
        "account": name,
        "email": acct.get("email"),
        "preset": acct.get("preset"),
        "imap": f"{acct.get('imap_host')}:{acct.get('imap_port')}",
        "smtp": f"{acct.get('smtp_host')}:{acct.get('smtp_port')}",
        "probe": None,
    }
    text_lines = [
        f"账号 {name}（{acct.get('email')}，{acct.get('preset')}）",
        f"  IMAP  {acct.get('imap_host')}:{acct.get('imap_port')}",
        f"  SMTP  {acct.get('smtp_host')}:{acct.get('smtp_port')}",
    ]
    if acct.get("password"):
        report["password_store"] = "config"
        text_lines.append(f"  密码  配置文件中（{mask(acct['password'])}）")
    elif acct.get("password_cmd"):
        report["password_store"] = "cmd"
        text_lines.append(f"  密码  password_cmd: {acct['password_cmd']}")
    else:
        report["password_store"] = "env"
        text_lines.append("  密码  环境变量")

    if args.probe:
        probe: dict = {}
        try:
            with IMAP(name, acct) as im:
                n = im.select("INBOX")
                folders = im.folders()
                sent = im.find_special("sent")
                probe["imap"] = "ok"
                probe["inbox_messages"] = n
                probe["folders"] = len(folders)
                probe["sent_folder"] = sent
                text_lines.append(f"  ✓ IMAP 正常，INBOX {n} 封，{len(folders)} 个文件夹，已发送={sent or '未识别'}")
        except MailError as exc:
            probe["imap"] = f"fail: {exc.message}"
            text_lines.append(f"  ✗ IMAP {exc.message}")
        try:
            ctx = ssl.create_default_context()
            port = int(acct.get("smtp_port") or 465)
            if str(acct.get("smtp_security") or "ssl") == "starttls":
                s = smtplib.SMTP(acct["smtp_host"], port, timeout=20)
                s.ehlo()
                s.starttls(context=ctx)
            else:
                s = smtplib.SMTP_SSL(acct["smtp_host"], port, context=ctx, timeout=20)
            s.ehlo()
            s.login(acct["email"], account_password(name, acct))
            s.quit()
            probe["smtp"] = "ok"
            text_lines.append("  ✓ SMTP 认证通过")
        except MailError as exc:
            probe["smtp"] = f"fail: {exc.message}"
            text_lines.append(f"  ✗ SMTP {exc.message}")
        except Exception as exc:  # noqa: BLE001
            probe["smtp"] = f"fail: {exc}"
            text_lines.append(f"  ✗ SMTP {exc}")
        report["probe"] = probe
        if any(v != "ok" for k, v in probe.items() if k in {"imap", "smtp"}):
            out.emit(report, "\n".join(text_lines))
            return EXIT_CONFIG
    out.emit(report, "\n".join(text_lines))
    return EXIT_OK


def cmd_folders(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    with IMAP(name, acct) as im:
        im.select("INBOX")
        rows = []
        for f in im.folders():
            if args.no_counts:
                rows.append({"name": f["name"], "flags": f["flags"]})
                continue
            try:
                typ, data = im.conn.select(im.quote(f["name"]), readonly=True)
                total = int(data[0]) if typ == "OK" and data and data[0] else 0
                unread = 0
                if typ == "OK":
                    typ2, d2 = im.conn.status(im.quote(f["name"]), "(UNSEEN)")
                    if typ2 == "OK" and d2 and d2[0]:
                        m = re.search(rb"UNSEEN (\d+)", d2[0])
                        unread = int(m.group(1)) if m else 0
                rows.append({"name": f["name"], "total": total, "unread": unread, "flags": f["flags"]})
            except Exception:  # noqa: BLE001
                rows.append({"name": f["name"], "total": None, "unread": None, "flags": f["flags"]})
    text = "\n".join(
        f"  {r['name']:<28} {str(r.get('total', '-')):>6} 封  未读 {str(r.get('unread', '-')):>4}"
        for r in rows
    ) or "（没有文件夹）"
    out.emit({"account": name, "folders": rows}, text)
    return EXIT_OK


def _candidate_uids(im: IMAP, args) -> list[int]:
    crit = []
    if getattr(args, "unseen", False):
        crit.append("UNSEEN")
    if getattr(args, "since", None):
        crit.append(f"SINCE {imap_date(args.since)}")
    if getattr(args, "before", None):
        crit.append(f"BEFORE {imap_date(args.before)}")
    if getattr(args, "larger", None):
        crit.append(f"LARGER {int(args.larger)}")
    criteria = " ".join(crit) or "ALL"
    return im.search_uids(criteria)


def cmd_list(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    folder = args.folder or "INBOX"
    with IMAP(name, acct) as im:
        im.select(folder)
        uids = _candidate_uids(im, args)
        uids = uids[-args.limit:] if args.limit else uids
        msgs = im.fetch_headers(uids)
    for m in msgs:
        m.folder = folder
    out.emit(
        {"account": name, "folder": folder, "count": len(msgs),
         "messages": [m.as_dict() for m in msgs]},
        "\n".join(fmt_msg_line(m) for m in msgs) or "（没有符合条件的邮件）",
    )
    return EXIT_OK


def cmd_search(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    folder = args.folder or "INBOX"
    with IMAP(name, acct) as im:
        im.select(folder)
        uids = _candidate_uids(im, args)
        # 服务端只按时间/未读筛，文本匹配在本地做：不依赖各家的 SEARCH 方言
        window = uids[-args.window:] if args.window else uids
        msgs = im.fetch_headers(window)
        hits = []
        for m in msgs:
            if args.from_ and args.from_.lower() not in f"{m.from_name} {m.from_addr}".lower():
                continue
            if args.subject and args.subject.lower() not in m.subject.lower():
                continue
            hits.append(m)
        body_hits = 0
        if args.body:
            narrowed = []
            for m in hits[: args.body_scan_limit]:
                try:
                    full = im.fetch_full(m.uid)
                except MailError:
                    continue
                if args.body.lower() in (full.body or "").lower():
                    narrowed.append(m)
                body_hits += 1
            hits = narrowed
        hits = hits[: args.limit]
    for m in hits:
        m.folder = folder
    payload = {
        "account": name,
        "folder": folder,
        "count": len(hits),
        "scanned": len(window),
        "messages": [m.as_dict() for m in hits],
    }
    if args.body:
        payload["body_scanned"] = body_hits
    text = "\n".join(fmt_msg_line(m) for m in hits) or "（没有匹配的邮件）"
    if args.body:
        text += f"\n\n（正文匹配扫描了 {body_hits} 封）"
    out.emit(payload, text)
    return EXIT_OK


def cmd_read(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    folder = args.folder or "INBOX"
    results = []
    with IMAP(name, acct) as im:
        im.select(folder)
        for uid in args.uid:
            m = im.fetch_full(uid)
            m.folder = folder
            if args.clean:
                m.body = strip_quoted(m.body)
            if args.max and len(m.body) > args.max:
                m.body = m.body[: args.max] + f"\n…（已截断，原长 {len(m.body)} 字符）"
            results.append(m)
    if args.json:
        out.emit(
            {"account": name, "folder": folder,
             "messages": [r.as_dict() for r in results]},
        )
    else:
        print("\n\n" + ("─" * 60 + "\n\n").join(fmt_msg_detail(m) for m in results))
    return EXIT_OK


def cmd_attach(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    folder = args.folder or "INBOX"
    outdir = Path(args.out or ".").expanduser()
    outdir.mkdir(parents=True, exist_ok=True)
    saved = []
    with IMAP(name, acct) as im:
        im.select(folder)
        typ, data = im.conn.uid("fetch", args.uid, "(BODY.PEEK[])")
        if typ != "OK" or not data:
            raise MailError(f"找不到 UID {args.uid}", EXIT_NOT_FOUND)
        raw = next((it[1] for it in data if isinstance(it, tuple)), b"")
        msg = message_from_bytes(raw)
        index = 0
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            filename = part.get_filename()
            disposition = (part.get("Content-Disposition") or "").lower()
            if not (filename or "attachment" in disposition):
                continue
            if args.index is not None and index != args.index:
                index += 1
                continue
            payload = part.get_payload(decode=True) or b""
            safe = re.sub(r"[^\w.\-()\[\] ]+", "_", decode_header_value(filename or f"part{index}"))
            target = outdir / safe
            target.write_bytes(payload)
            saved.append({"index": index, "path": str(target), "size": len(payload)})
            index += 1
    if not saved:
        raise MailError("这封邮件没有匹配的附件", EXIT_NOT_FOUND)
    out.emit({"uid": args.uid, "saved": saved},
             "\n".join(f"✓ {s['path']} ({human_size(s['size'])})" for s in saved))
    return EXIT_OK


def _check_bulk(acct: dict, count: int, assume_yes: bool) -> None:
    limit = int((acct.get("policy") or {}).get("max_bulk") or 20)
    if count > limit and not assume_yes:
        raise MailError(
            f"这次操作影响 {count} 封，超过 max_bulk={limit}",
            EXIT_POLICY,
            hint="确认无误请加 --yes；或调大 policy.max_bulk",
        )


def cmd_send(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    policy = acct.get("policy") or {}
    if policy.get("allow_send") is False:
        raise MailError("该账号禁止发信（policy.allow_send=false）", EXIT_POLICY)

    to = [x.strip() for x in (args.to or []) if x.strip()]
    if not to:
        raise MailError("缺少 --to", EXIT_OTHER)
    body = args.body
    if args.body_file:
        body = Path(args.body_file).expanduser().read_text(encoding="utf-8")
    if body is None:
        raise MailError("缺少 --body 或 --body-file", EXIT_OTHER)

    msg = build_message(
        acct, to, args.subject or "", body,
        cc=args.cc, bcc=args.bcc, attachments=args.attach,
        body_html=Path(args.html_file).expanduser().read_text(encoding="utf-8") if args.html_file else None,
        headers=getattr(args, "header", None),
    )
    preview = {
        "from": msg["From"], "to": to, "cc": args.cc or [], "bcc": args.bcc or [],
        "subject": msg["Subject"], "attachments": args.attach or [],
        "body_chars": len(body),
    }
    if args.dry_run:
        out.emit({"status": "dry-run", **preview, "body": body},
                 f"[dry-run] 未发送\n" + "\n".join(f"  {k}: {v}" for k, v in preview.items())
                 + f"\n\n{body[:800]}")
        return EXIT_OK

    smtp_send(name, acct, msg)
    mode = save_sent_mode(acct)
    sent_folder = append_to_sent(name, acct, bytes(msg)) if mode == "append" else None
    if mode == "auto":
        copy_note = "由服务器自动保存到「已发送」（可能有几分钟延迟）"
    elif mode == "append":
        copy_note = f"已存副本：{sent_folder}" if sent_folder else "副本保存失败（邮件已发出）"
    else:
        copy_note = "未保存副本（save_sent=off）"
    audit({"action": "send", "account": name, "to": to, "subject": args.subject,
           "attachments": args.attach or []})
    out.emit(
        {"status": "sent", **preview, "message_id": msg["Message-ID"],
         "save_sent": mode, "saved_to": sent_folder},
        f"✓ 已发送 → {', '.join(to)}\n  主题：{args.subject}\n"
        f"  Message-ID：{msg['Message-ID']}\n  {copy_note}",
    )
    return EXIT_OK


def cmd_reply(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    policy = acct.get("policy") or {}
    if policy.get("allow_send") is False:
        raise MailError("该账号禁止发信（policy.allow_send=false）", EXIT_POLICY)

    folder = args.folder or "INBOX"
    with IMAP(name, acct) as im:
        im.select(folder)
        orig = im.fetch_full(args.uid)
        typ, data = im.conn.uid("fetch", args.uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES)])")
        raw_head = next((it[1] for it in data if isinstance(it, tuple)), b"") if typ == "OK" else b""
        head = message_from_bytes(raw_head)
        original_id = (head.get("Message-ID") or "").strip()
        references = (head.get("References") or "").strip()

    body = args.body
    if args.body_file:
        body = Path(args.body_file).expanduser().read_text(encoding="utf-8")
    if body is None:
        raise MailError("缺少 --body 或 --body-file", EXIT_OTHER)

    to = [orig.from_addr] if orig.from_addr else []
    if args.all:
        to = list({orig.from_addr, *orig.to} - {acct["email"]})
    cc = [x for x in orig.to if x != acct["email"] and x not in to] if args.all else []
    subject = orig.subject if re.match(r"(?i)^(re|回复|答复)\s*[:：]", orig.subject) else f"Re: {orig.subject}"

    msg = build_message(
        acct, to, subject, body, cc=cc or None,
        attachments=args.attach,
        in_reply_to=original_id or None, references=references or None,
    )
    preview = {"to": to, "cc": cc, "subject": subject, "in_reply_to": original_id}
    if args.dry_run:
        out.emit({"status": "dry-run", **preview, "body": body},
                 f"[dry-run] 未发送\n  To: {', '.join(to)}\n  主题：{subject}\n\n{body[:800]}")
        return EXIT_OK

    smtp_send(name, acct, msg)
    mode = save_sent_mode(acct)
    appended = append_to_sent(name, acct, bytes(msg)) if mode == "append" else None
    audit({"action": "reply", "account": name, "uid": args.uid, "to": to, "subject": subject})
    out.emit({"status": "sent", **preview, "message_id": msg["Message-ID"],
              "save_sent": mode, "saved_to": appended},
             f"✓ 已回复 {orig.from_addr}\n  主题：{subject}")
    return EXIT_OK


def cmd_forward(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    if (acct.get("policy") or {}).get("allow_send") is False:
        raise MailError("该账号禁止发信（policy.allow_send=false）", EXIT_POLICY)
    folder = args.folder or "INBOX"
    with IMAP(name, acct) as im:
        im.select(folder)
        orig = im.fetch_full(args.uid)
    to = [x.strip() for x in (args.to or []) if x.strip()]
    if not to:
        raise MailError("缺少 --to", EXIT_OTHER)
    note = args.body or ""
    quoted = "\n".join("> " + ln for ln in (orig.body or "").splitlines())
    body = f"{note}\n\n---------- 转发邮件 ----------\n发件人：{formataddr((orig.from_name, orig.from_addr))}\n" \
           f"日期：{orig.date}\n主题：{orig.subject}\n\n{quoted}"
    subject = orig.subject if orig.subject.lower().startswith("fwd:") else f"Fwd: {orig.subject}"
    msg = build_message(acct, to, subject, body, attachments=args.attach)
    if args.dry_run:
        out.emit({"status": "dry-run", "to": to, "subject": subject, "body": body[:800]},
                 f"[dry-run] 未发送\n  To: {', '.join(to)}\n  主题：{subject}\n\n{body[:800]}")
        return EXIT_OK
    smtp_send(name, acct, msg)
    if save_sent_mode(acct) == "append":
        append_to_sent(name, acct, bytes(msg))
    audit({"action": "forward", "account": name, "uid": args.uid, "to": to})
    out.emit({"status": "sent", "to": to, "subject": subject},
             f"✓ 已转发 → {', '.join(to)}\n  主题：{subject}")
    return EXIT_OK


def cmd_mark(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    _check_bulk(acct, len(args.uid), args.yes)
    op = "+FLAGS.SILENT" if args.add else "-FLAGS.SILENT"
    flag = "\\Seen" if args.flag_name in {"seen", "read"} else "\\Flagged"
    folder = args.folder or "INBOX"
    done = []
    with IMAP(name, acct) as im:
        im.select(folder, readonly=False)
        for uid in args.uid:
            typ, _ = im.conn.uid("store", uid, op, flag)
            if typ == "OK":
                done.append(uid)
    audit({"action": "mark", "account": name, "uids": done, "flag": flag, "add": args.add})
    out.emit({"status": "ok", "account": name, "changed": done, "flag": flag, "add": args.add},
             f"✓ 已{'加上' if args.add else '去掉'} {flag}：{', '.join(done)}")
    return EXIT_OK


def cmd_move(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    _check_bulk(acct, len(args.uid), args.yes)
    folder = args.folder or "INBOX"
    target = args.to
    if target == "trash":
        with IMAP(name, acct) as im:
            im.select(folder)
            target = im.find_special("trash") or "Trash"
    done = []
    with IMAP(name, acct) as im:
        im.select(folder, readonly=False)
        for uid in args.uid:
            try:
                typ, _ = im.conn.uid("copy", uid, im.quote(target))
                if typ != "OK":
                    continue
                im.conn.uid("store", uid, "+FLAGS.SILENT", "\\Deleted")
                done.append(uid)
            except imaplib.IMAP4.error:
                continue
        if done:
            im.conn.expunge()
    audit({"action": "move", "account": name, "uids": done, "to": target})
    out.emit({"status": "ok", "moved": done, "to": target},
             f"✓ 已移到 {target}：{', '.join(done)}" if done else "（没有邮件被移动）")
    return EXIT_OK


def cmd_delete(args, out: Out) -> int:
    cfg = load_config(Path(args.config))
    name, acct = pick_account(cfg, args.account)
    if args.permanent and (acct.get("policy") or {}).get("allow_delete") is not True:
        raise MailError(
            "该账号不允许永久删除（policy.allow_delete 不为 true）",
            EXIT_POLICY,
            hint="普通删除请去掉 --permanent；要永久删除请先改 policy.allow_delete",
        )
    _check_bulk(acct, len(args.uid), args.yes)
    folder = args.folder or "INBOX"
    done = []
    with IMAP(name, acct) as im:
        im.select(folder, readonly=False)
        if not args.permanent:
            target = im.find_special("trash") or "Trash"
            for uid in args.uid:
                try:
                    if im.conn.uid("copy", uid, im.quote(target))[0] == "OK":
                        im.conn.uid("store", uid, "+FLAGS.SILENT", "\\Deleted")
                        done.append(uid)
                except imaplib.IMAP4.error:
                    continue
        else:
            for uid in args.uid:
                if im.conn.uid("store", uid, "+FLAGS.SILENT", "\\Deleted")[0] == "OK":
                    done.append(uid)
        if done:
            im.conn.expunge()
    audit({"action": "delete", "account": name, "uids": done, "permanent": args.permanent})
    verb = "永久删除" if args.permanent else "移到回收站"
    out.emit({"status": "ok", "deleted": done, "permanent": args.permanent},
             f"✓ 已{verb}：{', '.join(done)}" if done else "（没有邮件被删除）")
    return EXIT_OK


def cmd_audit(args, out: Out) -> int:
    if not AUDIT_PATH.exists():
        out.emit([], "（还没有操作记录）")
        return EXIT_OK
    lines = AUDIT_PATH.read_text(encoding="utf-8").splitlines()[-args.limit:]
    if args.json:
        out.emit([json.loads(x) for x in lines if x.strip()])
    else:
        print("\n".join(lines))
    return EXIT_OK


# ────────────────────────────────────────────────────────────── 入口


def build_parser() -> argparse.ArgumentParser:
    # 子命令里用 SUPPRESS 作默认值，这样 `--config` 写在子命令前后都能生效，
    # 而且子命令不会用默认值覆盖掉前面已经解析到的值。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="配置文件路径")
    common.add_argument("--account", "-a", default=argparse.SUPPRESS, help="账号名（多账号时必填）")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON（给 agent 用）")
    common.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS, help="只输出结果不输出提示")

    p = argparse.ArgumentParser(
        prog="mailctl",
        description="给人和 agent 用的邮件命令行（IMAP 读、SMTP 发）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""常用：
  mailctl account add                 添加账号（密码不回显）
  mailctl status --probe              验证 IMAP/SMTP 是否通
  mailctl list -n 10                  最近 10 封
  mailctl search --from billing --since 30d
  mailctl read 12345 --clean          读信（去掉引用和签名）
  mailctl send --to a@b.com --subject Hi --body hello --dry-run
""",
    )
    p.add_argument("--version", action="version", version=f"mailctl {VERSION}")
    # 全局参数也可以写在子命令之前
    p.add_argument("--config", default=str(CONFIG_PATH), help="配置文件路径")
    p.add_argument("--account", "-a", default=None, help="账号名（多账号时必填）")
    p.add_argument("--json", action="store_true", help="输出 JSON（给 agent 用）")
    p.add_argument("-q", "--quiet", action="store_true", help="只输出结果不输出提示")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("account-add", parents=[common], help="添加/更新账号")
    sp.add_argument("--name", default=None)
    sp.add_argument("--email", default=None)
    sp.add_argument("--preset", default=None, choices=list(PRESETS))
    sp.add_argument("--imap-host", default=None)
    sp.add_argument("--imap-port", type=int, default=None)
    sp.add_argument("--imap-security", default=None, choices=["ssl", "starttls"])
    sp.add_argument("--smtp-host", default=None)
    sp.add_argument("--smtp-port", type=int, default=None)
    sp.add_argument("--smtp-security", default=None, choices=["ssl", "starttls"])
    sp.add_argument("--from-name", default=None)
    sp.add_argument("--password-stdin", action="store_true", help="从 stdin 读密码（脚本用）")

    sub.add_parser("accounts", parents=[common], help="列出账号")
    sp = sub.add_parser("status", parents=[common], help="显示账号配置，--probe 真连一次")
    sp.add_argument("--probe", action="store_true")

    sp = sub.add_parser("folders", parents=[common], help="列出文件夹")
    sp.add_argument("--no-counts", action="store_true")

    for name, help_text in (("list", "列出邮件"), ("search", "搜索邮件")):
        sp = sub.add_parser(name, parents=[common], help=help_text)
        sp.add_argument("--folder", "-f", default=None)
        sp.add_argument("--limit", "-n", type=int, default=20)
        sp.add_argument("--unseen", action="store_true")
        sp.add_argument("--since", default=None, help="2026-11-01 / 30d / 3w")
        sp.add_argument("--before", default=None)
        sp.add_argument("--larger", type=int, default=None, help="大于多少字节")
        if name == "search":
            sp.add_argument("--from", dest="from_", default=None)
            sp.add_argument("--subject", default=None)
            sp.add_argument("--body", default=None)
            sp.add_argument("--window", type=int, default=300, help="本地扫描的候选封数上限")
            sp.add_argument("--body-scan-limit", type=int, default=50)

    sp = sub.add_parser("read", parents=[common], help="读一封或多封")
    sp.add_argument("uid", nargs="+")
    sp.add_argument("--folder", "-f", default=None)
    sp.add_argument("--clean", action="store_true", default=True, help="去掉引用与签名（默认开）")
    sp.add_argument("--no-clean", dest="clean", action="store_false")
    sp.add_argument("--max", type=int, default=0, help="正文最多多少字符（0=不截断）")
    sp.add_argument("--raw", action="store_true", help="保留原始 HTML 转文本")

    sp = sub.add_parser("attach", parents=[common], help="下载附件")
    sp.add_argument("uid")
    sp.add_argument("--index", type=int, default=None, help="第几个附件（从 0 开始），省略=全部")
    sp.add_argument("--out", "-o", default=".")
    sp.add_argument("--folder", "-f", default=None)

    sp = sub.add_parser("send", parents=[common], help="发信")
    sp.add_argument("--to", action="append", required=True)
    sp.add_argument("--subject", default="")
    sp.add_argument("--body", default=None)
    sp.add_argument("--body-file", default=None)
    sp.add_argument("--html-file", default=None)
    sp.add_argument("--cc", action="append")
    sp.add_argument("--bcc", action="append")
    sp.add_argument("--attach", action="append")
    sp.add_argument("--header", action="append", help="额外邮件头，如 'X-Foo: bar'（可重复）")
    sp.add_argument("--dry-run", action="store_true")

    sp = sub.add_parser("reply", parents=[common], help="回复")
    sp.add_argument("uid")
    sp.add_argument("--body", default=None)
    sp.add_argument("--body-file", default=None)
    sp.add_argument("--attach", action="append")
    sp.add_argument("--all", action="store_true", help="回复全部")
    sp.add_argument("--folder", "-f", default=None)
    sp.add_argument("--dry-run", action="store_true")

    sp = sub.add_parser("forward", parents=[common], help="转发")
    sp.add_argument("uid")
    sp.add_argument("--to", action="append", required=True)
    sp.add_argument("--body", default=None)
    sp.add_argument("--attach", action="append")
    sp.add_argument("--folder", "-f", default=None)
    sp.add_argument("--dry-run", action="store_true")

    sp = sub.add_parser("mark", parents=[common], help="标记已读/星标")
    sp.add_argument("uid", nargs="+")
    sp.add_argument("--folder", "-f", default=None)
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--read", dest="flag_name", action="store_const", const="seen")
    g.add_argument("--unread", dest="flag_name", action="store_const", const="seen")
    g.add_argument("--flag", dest="flag_name", action="store_const", const="flagged")
    g.add_argument("--unflag", dest="flag_name", action="store_const", const="flagged")
    sp.add_argument("--yes", action="store_true")

    sp = sub.add_parser("move", parents=[common], help="移动到文件夹")
    sp.add_argument("uid", nargs="+")
    sp.add_argument("--to", required=True, help="目标文件夹，或 trash")
    sp.add_argument("--folder", "-f", default=None)
    sp.add_argument("--yes", action="store_true")

    sp = sub.add_parser("delete", parents=[common], help="删除（默认移到回收站）")
    sp.add_argument("uid", nargs="+")
    sp.add_argument("--folder", "-f", default=None)
    sp.add_argument("--permanent", action="store_true")
    sp.add_argument("--yes", action="store_true")

    sp = sub.add_parser("audit", parents=[common], help="查看操作记录")
    sp.add_argument("-n", "--limit", type=int, default=30)

    return p


COMMANDS = {
    "account-add": cmd_account_add,
    "accounts": cmd_accounts,
    "status": cmd_status,
    "folders": cmd_folders,
    "list": cmd_list,
    "search": cmd_search,
    "read": cmd_read,
    "attach": cmd_attach,
    "send": cmd_send,
    "reply": cmd_reply,
    "forward": cmd_forward,
    "mark": cmd_mark,
    "move": cmd_move,
    "delete": cmd_delete,
    "audit": cmd_audit,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    set_audit_path(Path(args.config))
    out = Out(as_json=getattr(args, "json", False), quiet=getattr(args, "quiet", False))
    # mark 的 --read/--unread 用同一个 flag_name，需要区分加/减
    if args.cmd == "mark":
        argv = argv if argv is not None else sys.argv[1:]
        flag = next((a for a in argv if a in {"--read", "--unread", "--flag", "--unflag"}), "")
        args.add = flag in {"--read", "--flag"}
    try:
        return COMMANDS[args.cmd](args, out)
    except MailError as exc:
        return out.error(exc)
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001
        return out.error(MailError(f"{type(exc).__name__}: {exc}", EXIT_OTHER))


if __name__ == "__main__":
    sys.exit(main())