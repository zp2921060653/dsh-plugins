# -*- coding: utf-8 -*-
r"""解析微信 4.x 解密后的本地 SQLite 库（只读）。

覆盖：
    * 会话：session.db / SessionTable + message_*.db / Name2Id
    * 消息：message_*.db 里按聊天分表的 Msg_<md5(username)>
      - WCDB_CT_message_content=0 -> 明文 TEXT
      - WCDB_CT_message_content=4 -> zstd 压缩 BLOB（用 zstandard 或 Python 3.14 标准库解压）
      - 群聊文本剥离 "发送者wxid:\n" 前缀
      - real_sender_id -> 本库 Name2Id(rowid) 成为发送者（实测 4.2.x 是这一张表；
        message_resource.db / SenderName2Id 作为回退映射）
    * 群名 / 昵称 / 备注：contact.db / contact
    * 朋友圈：sns/sns.db / SnsTimeLine（content 是 TimelineObject XML）

本模块只读 sqlite（mode=ro&immutable=1），不写任何库、不联网。
对聊天正文不做日志输出（日志只记计数/异常类型）。
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import sqlite3
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

MSG_TABLE_PREFIX = "Msg_"
WCDB_CT_ZSTD = 4
DEFAULT_MESSAGE_LIMIT = 50
MAX_MESSAGE_LIMIT = 500
DEFAULT_SNS_LIMIT = 20
MAX_SNS_LIMIT = 200

TYPE_NAMES = {
    1: "文本",
    3: "图片",
    34: "语音",
    37: "好友请求",
    42: "名片",
    43: "视频",
    47: "表情",
    48: "位置",
    49: "应用消息",
    50: "视频通话",
    51: "状态通知",
    62: "短视频",
    63: "直播",
    2000: "转账",
    2001: "红包",
    10000: "系统消息",
    10002: "系统消息",
}

GROUP_SUFFIX = "@chatroom"
_FILEHELPER = "filehelper"

_TYPE_PREFIX_RE = re.compile(r"^([A-Za-z0-9_\-@\.]{2,64}):\r?\n")


class ParseError(RuntimeError):
    """解析失败（消息面向用户可读）。"""


class ZstdUnavailableError(ParseError):
    pass


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def base_type(local_type) -> int:
    """local_type 低 32 位是基础类型，高位是 subtype/flags。"""
    try:
        return int(local_type) & 0xFFFFFFFF
    except (TypeError, ValueError):
        return 0


def type_name(local_type) -> str:
    base = base_type(local_type)
    return TYPE_NAMES.get(base, "其他消息(%d)" % base)


def format_unix_time(timestamp) -> str:
    """Unix 秒 -> 本地时间字符串；0/None 返回空字符串。"""
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    import datetime

    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return ""


def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_str(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


# ---------------------------------------------------------------------------
# zstd
# ---------------------------------------------------------------------------

_zstd_kind = None
_zstd_impl = None


def _load_zstd():
    """优先 zstandard，回退 Python 3.14+ 标准库 compression.zstd。"""
    global _zstd_kind, _zstd_impl
    if _zstd_kind:
        return _zstd_kind
    try:
        import zstandard  # type: ignore

        _zstd_kind = "zstandard"
        _zstd_impl = zstandard
        return _zstd_kind
    except ImportError:
        pass
    try:
        from compression import zstd as std_zstd  # type: ignore

        _zstd_kind = "stdlib"
        _zstd_impl = std_zstd
        return _zstd_kind
    except ImportError:
        raise ZstdUnavailableError(
            "解析 zstd 压缩消息需要 zstandard 库（或 Python 3.14+ 的标准库 compression.zstd）："
            "python -m pip install zstandard"
        )


def zstd_available() -> bool:
    try:
        _load_zstd()
        return True
    except ZstdUnavailableError:
        return False


def zstd_decompress(data: bytes) -> bytes:
    """解压一帧 zstd；兼容未写 content-size 的帧。"""
    kind = _load_zstd()
    if kind == "stdlib":
        return _zstd_impl.decompress(data)
    dctx = _zstd_impl.ZstdDecompressor()
    try:
        return dctx.decompress(data)
    except _zstd_impl.ZstdError:
        with dctx.stream_reader(io.BytesIO(data)) as reader:
            return reader.read()


def decode_message_content(raw, wcdb_ct) -> tuple:
    """解码 message_content，返回 (text, error_or_None)。"""
    if raw is None:
        return "", None
    if isinstance(raw, memoryview):
        raw = bytes(raw)
    if isinstance(raw, (bytes, bytearray)):
        if wcdb_ct == WCDB_CT_ZSTD:
            try:
                return zstd_decompress(bytes(raw)).decode("utf-8", "replace"), None
            except ZstdUnavailableError:
                raise
            except Exception as exc:  # 损坏帧：保留可读信息而不是整表失败
                return bytes(raw).decode("utf-8", "replace"), "%s: %s" % (type(exc).__name__, exc)
        return bytes(raw).decode("utf-8", "replace"), None
    return str(raw), None


# ---------------------------------------------------------------------------
# 群聊前缀
# ---------------------------------------------------------------------------

def strip_group_prefix(text: str, sender_username: str, known_usernames: Optional[Iterable] = None):
    """剥离群聊文本 '发送者:\\\\n' 前缀（仅当前缀可信时）。

    返回 (cleaned_text, prefix_or_None)。前缀可信条件：等于已解析发送者、属于已知
    用户名集合、或以 wxid_ 开头（避免误伤 "10:30\\\\n今天..." 这类正文）。
    """
    if not text:
        return text, None
    match = _TYPE_PREFIX_RE.match(text)
    if not match:
        return text, None
    prefix = match.group(1)
    known = known_usernames if known_usernames is not None else ()
    if (
        prefix == sender_username
        or prefix in known
        or prefix.startswith("wxid_")
        or prefix.endswith(GROUP_SUFFIX)
    ):
        return text[match.end():], prefix
    return text, None


# ---------------------------------------------------------------------------
# 富文本可读摘要（不追求完整解码）
# ---------------------------------------------------------------------------

def _xml_root(text: str):
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        return None


def _first_text(root, paths) -> str:
    if root is None:
        return ""
    for path in paths:
        node = root.find(path)
        if node is not None:
            value = "".join(node.itertext()).strip()
            if value:
                return value
    return ""


def extract_readable_text(local_type, raw_text: str) -> str:
    """按类型抽一个可读摘要：文本原样；系统/应用消息取关键文本；富媒体返回空串。"""
    base = base_type(local_type)
    text = raw_text or ""
    if base == 1:
        return text
    if not text.strip():
        return ""
    if base == 10000:
        root = _xml_root(text)
        value = _first_text(root, (".//content", ".//sysmsg/content"))
        if value:
            return value
        # 非 XML 的系统提示（"xxx邀请你加入了群聊"等）原样返回
        return text.strip() if not text.lstrip().startswith("<") else ""
    if base == 49:
        root = _xml_root(text)
        if root is None:
            return ""
        for path in (".//appmsg/title", ".//title", ".//appmsg/des"):
            value = _first_text(root, (path,))
            if value:
                return value
        return ""
    if base == 50:
        root = _xml_root(text)
        return _first_text(root, (".//VoIPBubbleMsg/msg", ".//msg"))
    return ""


def _record_item_type_name(datatype_text: str) -> str:
    if datatype_text == "1":
        return "文本"
    if datatype_text == "2":
        return "图片"
    return "其他(%s)" % (datatype_text or "?")


def parse_forwarded_record(raw_text: str) -> Optional[dict]:
    """解析应用消息里的“合并转发聊天记录”（appmsg type 19）。

    返回 ``{"title", "count", "declared_count", "items"}``；items 里的每项含
    index/datatype/type/dataid/text/sender/time。图片类条目只保留类型和
    datadesc 占位，不下载或解密缩略图。不是聊天记录或 XML 不完整时返回 None。
    """
    if not raw_text or "recorditem" not in raw_text:
        return None
    root = _xml_root(raw_text)
    if root is None:
        return None
    app_type = _first_text(root, (".//appmsg/type",))
    if app_type:
        try:
            if int(app_type) != 19:
                return None
        except (TypeError, ValueError):
            return None
    recorditem = _first_text(root, (".//appmsg/recorditem",))
    if not recorditem:
        return None
    record_root = _xml_root(recorditem)
    if record_root is None:
        return None
    title = _first_text(record_root, ("title", ".//title"))
    datalist = record_root.find("datalist")
    if datalist is not None:
        item_nodes = datalist.findall("dataitem")
        declared_count = datalist.get("count")
    else:
        item_nodes = record_root.findall(".//dataitem")
        declared_count = None
    items = []
    for index, node in enumerate(item_nodes, 1):
        datatype_text = (node.get("datatype") or "").strip()
        try:
            datatype = int(datatype_text)
        except (TypeError, ValueError):
            datatype = 0
        items.append(
            {
                "index": index,
                "datatype": datatype,
                "type": _record_item_type_name(datatype_text),
                "dataid": node.get("dataid") or "",
                "text": node.findtext("datadesc") or "",
                "sender": node.findtext("sourcename") or "",
                "time": node.findtext("sourcetime") or "",
            }
        )
    try:
        declared_count = int(declared_count) if declared_count is not None else len(items)
    except (TypeError, ValueError):
        declared_count = len(items)
    return {
        "title": title or "",
        "count": len(items),
        "declared_count": declared_count,
        "items": items,
    }


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclass
class Chat:
    username: str
    name: str
    is_group: bool
    hash: str
    message_count: int = 0
    last_timestamp: int = 0
    unread_count: int = 0
    last_msg_type: Optional[int] = None

    def to_dict(self) -> dict:
        return {
            "username": self.username,
            "name": self.name,
            "is_group": self.is_group,
            "hash": self.hash,
            "message_count": self.message_count,
            "last_timestamp": self.last_timestamp,
            "last_time": format_unix_time(self.last_timestamp),
            "unread_count": self.unread_count,
            "last_msg_type": self.last_msg_type,
        }


@dataclass
class Message:
    local_id: int
    server_id: Optional[int]
    chat: str
    chat_name: str
    is_group: bool
    sender: str
    sender_name: str
    is_self: bool
    create_time: int
    local_type: int
    type: int
    type_name: str
    text: str
    sort_seq: Optional[int] = None
    record: Optional[dict] = None
    image_md5: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.local_id,
            "server_id": self.server_id,
            "chat": self.chat,
            "chat_name": self.chat_name,
            "is_group": self.is_group,
            "sender": self.sender,
            "sender_name": self.sender_name,
            "is_self": self.is_self,
            "time": self.create_time,
            "time_str": format_unix_time(self.create_time),
            "local_type": self.local_type,
            "type": self.type,
            "type_name": self.type_name,
            "text": self.text,
        }


@dataclass
class SnsFeed:
    tid: str
    feed_id: str
    username: str
    nickname: str
    create_time: int
    content: str
    title: str = ""
    content_url: str = ""
    media: list = field(default_factory=list)
    location: dict = field(default_factory=dict)
    like_count: int = 0
    comment_count: int = 0

    def to_dict(self) -> dict:
        return {
            "tid": self.tid,
            "feed_id": self.feed_id,
            "username": self.username,
            "nickname": self.nickname,
            "create_time": self.create_time,
            "time_str": format_unix_time(self.create_time),
            "content": self.content,
            "title": self.title,
            "content_url": self.content_url,
            "media": list(self.media),
            "location": dict(self.location),
            "like_count": self.like_count,
            "comment_count": self.comment_count,
        }


@dataclass
class WeChatData:
    own_wxid: Optional[str]
    decrypted_dir: str
    chats: dict
    messages: dict
    sns: list
    stats: dict
    warnings: list

    # ---- 查询接口（server / 上层组件用）----
    def sessions(self) -> list:
        """按最后活跃时间倒序的会话列表。"""
        items = list(self.chats.values())
        items.sort(
            key=lambda chat: (chat.last_timestamp or 0, chat.message_count, chat.name),
            reverse=True,
        )
        return items

    def resolve_chat(self, key: str) -> Optional[Chat]:
        """支持 username 或 Msg 表 hash（md5(username)）定位会话。"""
        if not key:
            return None
        if key in self.chats:
            return self.chats[key]
        lowered = key.strip().lower()
        for chat in self.chats.values():
            if chat.username.lower() == lowered or chat.hash == lowered:
                return chat
        return None

    def messages_for(self, chat_key: str, since_id: Optional[int] = None, limit: int = DEFAULT_MESSAGE_LIMIT):
        """返回 (chat, messages, has_more)；chat 不存在时返回 (None, [], False)。"""
        chat = self.resolve_chat(chat_key)
        if chat is None:
            return None, [], False
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = DEFAULT_MESSAGE_LIMIT
        limit = max(1, min(limit, MAX_MESSAGE_LIMIT))
        items = self.messages.get(chat.username, [])
        if since_id is not None:
            try:
                since = int(since_id)
            except (TypeError, ValueError):
                since = 0
            items = [msg for msg in items if msg.local_id > since]
        return chat, items[:limit], len(items) > limit

    def sns_feed(self, limit: int = DEFAULT_SNS_LIMIT) -> list:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = DEFAULT_SNS_LIMIT
        limit = max(1, min(limit, MAX_SNS_LIMIT))
        return list(self.sns[:limit])

    def summary(self) -> dict:
        """只含计数/耗时的摘要（可直接打日志，安全）。"""
        chat_values = list(self.chats.values())
        messages = sum(len(items) for items in self.messages.values())
        return {
            "own_wxid_present": bool(self.own_wxid),
            "sessions": len(chat_values),
            "groups": sum(1 for chat in chat_values if chat.is_group),
            "singles": sum(1 for chat in chat_values if not chat.is_group),
            "messages": messages,
            "message_tables": self.stats.get("message_tables", 0),
            "sns_feeds": len(self.sns),
            "compressed_messages": self.stats.get("compressed_messages", 0),
        }


# ---------------------------------------------------------------------------
# SQLite 打开 / 通用读取
# ---------------------------------------------------------------------------

def connect_ro(db_path: os.PathLike) -> sqlite3.Connection:
    """只读打开 SQLite（不创建文件、不应用 WAL）。"""
    path = Path(db_path)
    if not path.is_file():
        raise ParseError("数据库文件不存在：%s" % path)
    uri = "file:%s?mode=ro&immutable=1" % urllib.parse.quote(path.as_posix(), safe="/:")
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA query_only = ON")
        return conn
    except sqlite3.Error as exc:
        raise ParseError("无法打开数据库 %s：%s" % (path.name, exc)) from exc


def table_names(conn: sqlite3.Connection) -> list:
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    except sqlite3.Error:
        return []
    return [row[0] for row in rows]


def table_columns(conn: sqlite3.Connection, table: str) -> set:
    try:
        rows = conn.execute('PRAGMA table_info("%s")' % table).fetchall()
    except sqlite3.Error:
        return set()
    return {row[1] for row in rows}


# ---------------------------------------------------------------------------
# 联系人 / 会话 / 发送者回退映射
# ---------------------------------------------------------------------------

def _read_contact_db(conn: sqlite3.Connection, names: dict, known: set, stats: dict) -> None:
    tables = set(table_names(conn))
    if "contact" in tables:
        columns = table_columns(conn, "contact")
        wanted = [col for col in ("username", "remark", "nick_name", "local_type") if col in columns]
        try:
            rows = conn.execute('SELECT %s FROM contact' % ", ".join('"%s"' % col for col in wanted)).fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            record = dict(zip(wanted, row))
            username = _as_str(record.get("username"))
            if not username:
                continue
            names[username] = {
                "remark": _as_str(record.get("remark")),
                "nick": _as_str(record.get("nick_name")),
                "local_type": _as_int(record.get("local_type")),
            }
            known.add(username)
        stats["contacts"] = len(names)
    for table in ("name2id", "chat_room", "encrypt_name2id"):
        if table not in tables:
            continue
        columns = table_columns(conn, table)
        if "username" not in columns:
            continue
        try:
            for (value,) in conn.execute('SELECT username FROM "%s"' % table):
                value = _as_str(value)
                if value:
                    known.add(value)
        except sqlite3.Error:
            continue


def _read_session_db(conn: sqlite3.Connection, sessions: dict, known: set, stats: dict) -> None:
    tables = set(table_names(conn))
    if "SessionTable" in tables:
        columns = table_columns(conn, "SessionTable")
        wanted = [
            col
            for col in (
                "username",
                "type",
                "unread_count",
                "last_timestamp",
                "last_msg_type",
                "last_msg_locald_id",
            )
            if col in columns
        ]
        try:
            rows = conn.execute(
                'SELECT %s FROM SessionTable' % ", ".join('"%s"' % col for col in wanted)
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            record = dict(zip(wanted, row))
            username = _as_str(record.get("username"))
            if not username:
                continue
            sessions[username] = {
                "unread_count": _as_int(record.get("unread_count")),
                "last_timestamp": _as_int(record.get("last_timestamp")),
                "last_msg_type": record.get("last_msg_type"),
                "last_msg_locald_id": _as_int(record.get("last_msg_locald_id")),
            }
            known.add(username)
    for table in ("Name2Id", "SessionNoContactInfoTable", "SessionDraft"):
        if table not in tables:
            continue
        columns = table_columns(conn, table)
        target = "user_name" if "user_name" in columns else ("username" if "username" in columns else None)
        if target is None:
            continue
        try:
            for (value,) in conn.execute('SELECT "%s" FROM "%s"' % (target, table)):
                value = _as_str(value)
                if value:
                    known.add(value)
        except sqlite3.Error:
            continue
    stats["session_rows"] = len(sessions)


def _extract_resource_md5(blob) -> Optional[str]:
    """从 message_resource.db 的 packed_info 中提取图片文件的 32 位 hex MD5。"""
    if not blob or not isinstance(blob, (bytes, bytearray, memoryview)):
        return None
    data = bytes(blob)
    marker = b"\x12\x22\x0a\x20"
    index = data.find(marker)
    if index >= 0 and index + len(marker) + 32 <= len(data):
        candidate = data[index + len(marker): index + len(marker) + 32]
        try:
            value = candidate.decode("ascii")
            int(value, 16)
            return value.lower()
        except (UnicodeDecodeError, ValueError):
            pass
    hex_chars = set(b"0123456789abcdefABCDEF")
    i = 0
    while i <= len(data) - 32:
        chunk = data[i:i + 32]
        if all(byte in hex_chars for byte in chunk):
            try:
                return chunk.decode("ascii").lower()
            except UnicodeDecodeError:
                pass
            i += 32
        else:
            i += 1
    return None


def _read_message_resource(
    conn: sqlite3.Connection,
    sender_fallback: dict,
    known: set,
    image_map: Optional[dict] = None,
) -> None:
    tables = set(table_names(conn))
    if "SenderName2Id" in tables:
        try:
            for rowid, value in conn.execute("SELECT rowid, user_name FROM SenderName2Id"):
                value = _as_str(value)
                if rowid and value:
                    sender_fallback[int(rowid)] = value
                if value:
                    known.add(value)
        except sqlite3.Error:
            pass
    chat_names = {}
    if "ChatName2Id" in tables:
        try:
            for rowid, value in conn.execute("SELECT rowid, user_name FROM ChatName2Id"):
                value = _as_str(value)
                if value:
                    known.add(value)
                    try:
                        chat_names[int(rowid)] = value
                    except (TypeError, ValueError):
                        pass
        except sqlite3.Error:
            pass
    if image_map is not None and "MessageResourceInfo" in tables:
        try:
            for chat_id, local_id, packed in conn.execute(
                "SELECT chat_id, message_local_id, packed_info FROM MessageResourceInfo"
            ):
                try:
                    username = chat_names.get(int(chat_id))
                    local = int(local_id)
                except (TypeError, ValueError):
                    continue
                md5 = _extract_resource_md5(packed)
                if username and md5:
                    image_map[(username, local)] = md5
        except sqlite3.Error:
            pass


def _read_name2id(conn: sqlite3.Connection, mapping: dict, known: set) -> None:
    """读取某个 message_*.db 自己的 Name2Id（rowid -> username）。"""
    if "Name2Id" not in set(table_names(conn)):
        return
    columns = table_columns(conn, "Name2Id")
    target = "user_name" if "user_name" in columns else ("username" if "username" in columns else None)
    if target is None:
        return
    try:
        for rowid, value in conn.execute('SELECT rowid, "%s" FROM Name2Id' % target):
            value = _as_str(value)
            if not value:
                continue
            mapping[int(rowid)] = value
            known.add(value)
    except sqlite3.Error:
        return


# ---------------------------------------------------------------------------
# 名称映射
# ---------------------------------------------------------------------------

def display_name(names: dict, username: str) -> str:
    if not username:
        return ""
    info = names.get(username)
    if info:
        value = (info.get("remark") or "").strip() or (info.get("nick") or "").strip()
        if value:
            return value
    return username


def sender_display_name(names: dict, username: str, own_wxid: Optional[str]) -> str:
    if own_wxid and username == own_wxid:
        return "我"
    return display_name(names, username)


# ---------------------------------------------------------------------------
# 消息解析
# ---------------------------------------------------------------------------

class _MessageReader:
    """遍历一个 message_*.db 里的所有 Msg_<md5> 分表。"""

    def __init__(self, db_path: Path, md5_map: dict, names: dict, own_wxid: Optional[str]):
        self.db_path = db_path
        self.md5_map = md5_map
        self.names = names
        self.own_wxid = own_wxid

    def read(self, conn: sqlite3.Connection, sender_fallback: dict, known: set, stats: dict) -> dict:
        messages: dict = {}
        self._sender_names: dict = {}
        _read_name2id(conn, self._sender_names, known)
        self._sender_values = (
            set(self._sender_names.values()) | set(sender_fallback.values()) | set(known)
        )
        tables = sorted(name for name in table_names(conn) if name.startswith(MSG_TABLE_PREFIX))
        for table in tables:
            digest = table[len(MSG_TABLE_PREFIX):].lower()
            username = self.md5_map.get(digest)
            if not username:
                stats["unmapped_tables"] = stats.get("unmapped_tables", 0) + 1
                logger.warning("跳过无法映射聊天的消息分表 %s（hash=%s）", table[:12] + "...", digest[:8])
                continue
            stats["message_tables"] = stats.get("message_tables", 0) + 1
            bucket = messages.setdefault(username, [])
            bucket.extend(self._read_table(conn, table, username, sender_fallback, stats))
        for username, items in messages.items():
            items.sort(key=lambda msg: (msg.create_time, msg.local_id))
        return messages

    def _read_table(
        self,
        conn: sqlite3.Connection,
        table: str,
        username: str,
        sender_fallback: dict,
        stats: dict,
    ) -> list:
        is_group = username.endswith(GROUP_SUFFIX)
        chat_name = display_name(self.names, username)
        columns = table_columns(conn, table)
        required = ("local_id", "local_type", "real_sender_id", "create_time", "message_content")
        if not all(col in columns for col in required):
            stats["malformed_tables"] = stats.get("malformed_tables", 0) + 1
            return []
        wanted = [
            col
            for col in (
                "local_id",
                "server_id",
                "local_type",
                "sort_seq",
                "real_sender_id",
                "create_time",
                "message_content",
                "WCDB_CT_message_content",
            )
            if col in columns
        ]
        try:
            rows = conn.execute(
                'SELECT %s FROM "%s" ORDER BY local_id' % (", ".join('"%s"' % col for col in wanted), table)
            )
        except sqlite3.Error as exc:
            stats["malformed_tables"] = stats.get("malformed_tables", 0) + 1
            logger.warning("读取消息分表失败（%s）：%s", type(exc).__name__, exc)
            return []
        result = []
        for row in rows:
            record = dict(zip(wanted, row))
            local_type = _as_int(record.get("local_type"))
            sender_id = _as_int(record.get("real_sender_id"))
            sender_username = self._sender_names.get(sender_id) or sender_fallback.get(sender_id) or ""
            wcdb_ct = record.get("WCDB_CT_message_content")
            raw = record.get("message_content")
            try:
                text, error = decode_message_content(raw, wcdb_ct)
            except ZstdUnavailableError:
                raise
            except Exception as exc:
                text, error = _as_str(raw), "%s: %s" % (type(exc).__name__, exc)
            if error:
                stats["content_decode_errors"] = stats.get("content_decode_errors", 0) + 1
            if wcdb_ct == WCDB_CT_ZSTD:
                stats["compressed_messages"] = stats.get("compressed_messages", 0) + 1
            if is_group:
                stripped, prefix = strip_group_prefix(
                    text, sender_username, known_usernames=self._sender_values
                )
                if prefix:
                    stats["group_prefix_stripped"] = stats.get("group_prefix_stripped", 0) + 1
                if prefix and not sender_username:
                    sender_username = prefix
                text = stripped
            message_type = base_type(local_type)
            forwarded = parse_forwarded_record(text) if message_type == 49 else None
            text = extract_readable_text(local_type, text) if message_type != 1 else text
            is_self = bool(self.own_wxid and sender_username == self.own_wxid)
            result.append(
                Message(
                    local_id=_as_int(record.get("local_id")),
                    server_id=_as_optional_int(record.get("server_id")),
                    chat=username,
                    chat_name=chat_name,
                    is_group=is_group,
                    sender=sender_username,
                    sender_name=sender_display_name(self.names, sender_username, self.own_wxid),
                    is_self=is_self,
                    create_time=_as_int(record.get("create_time")),
                    local_type=local_type,
                    type=message_type,
                    type_name=type_name(local_type),
                    text=text,
                    sort_seq=_as_optional_int(record.get("sort_seq")),
                    record=forwarded,
                )
            )
        return result


def _as_optional_int(value) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def _find_message_dbs(decrypted_dir: Path) -> list:
    message_dir = decrypted_dir / "message"
    out = []
    if not message_dir.is_dir():
        return out
    pattern = re.compile(r"^message_\d+\.db$", re.IGNORECASE)
    for path in sorted(message_dir.iterdir()):
        if path.is_file() and pattern.match(path.name):
            out.append(path)
    return out


def _collect_known_usernames(
    contact_conn: Optional[sqlite3.Connection],
    session_conn: Optional[sqlite3.Connection],
    resource_conn: Optional[sqlite3.Connection],
    message_conns: list,
    own_wxid: Optional[str],
) -> set:
    known = set()
    if own_wxid:
        known.add(own_wxid)
    # 只取用户名集合，不保留连接
    for conn, reader in (
        (contact_conn, _scan_contact_usernames),
        (session_conn, _scan_session_usernames),
        (resource_conn, _scan_resource_usernames),
    ):
        if conn is None:
            continue
        try:
            known.update(reader(conn))
        except sqlite3.Error:
            continue
    for conn in message_conns:
        try:
            names: dict = {}
            _read_name2id(conn, names, known)
        except sqlite3.Error:
            continue
    return known


def _scan_contact_usernames(conn: sqlite3.Connection) -> set:
    out = set()
    tables = set(table_names(conn))
    if "contact" in tables:
        try:
            for (value,) in conn.execute("SELECT username FROM contact"):
                value = _as_str(value)
                if value:
                    out.add(value)
        except sqlite3.Error:
            pass
    for table in ("name2id", "chat_room"):
        if table in tables and "username" in table_columns(conn, table):
            try:
                for (value,) in conn.execute('SELECT username FROM "%s"' % table):
                    value = _as_str(value)
                    if value:
                        out.add(value)
            except sqlite3.Error:
                pass
    return out


def _scan_session_usernames(conn: sqlite3.Connection) -> set:
    out = set()
    tables = set(table_names(conn))
    if "SessionTable" in tables:
        try:
            for (value,) in conn.execute("SELECT username FROM SessionTable"):
                value = _as_str(value)
                if value:
                    out.add(value)
        except sqlite3.Error:
            pass
    if "Name2Id" in tables:
        columns = table_columns(conn, "Name2Id")
        target = "user_name" if "user_name" in columns else ("username" if "username" in columns else None)
        if target:
            try:
                for (value,) in conn.execute('SELECT "%s" FROM Name2Id' % target):
                    value = _as_str(value)
                    if value:
                        out.add(value)
            except sqlite3.Error:
                pass
    return out


def _scan_resource_usernames(conn: sqlite3.Connection) -> set:
    out = set()
    tables = set(table_names(conn))
    for table in ("SenderName2Id", "ChatName2Id"):
        if table in tables:
            try:
                for (value,) in conn.execute('SELECT user_name FROM "%s"' % table):
                    value = _as_str(value)
                    if value:
                        out.add(value)
            except sqlite3.Error:
                pass
    return out


# ---------------------------------------------------------------------------
# 朋友圈
# ---------------------------------------------------------------------------

def parse_sns_content(xml_text: str) -> Optional[dict]:
    """解析 SnsTimeLine.content（SnsDataItem/TimelineObject XML）。失败返回 None。"""
    if not xml_text or not xml_text.strip():
        return None
    root = _xml_root(xml_text)
    if root is None:
        return None
    timeline = root if root.tag == "TimelineObject" else root.find(".//TimelineObject")
    if timeline is None:
        return None
    result = {
        "feed_id": _as_str(_node_text(timeline, "id")),
        "username": _as_str(_node_text(timeline, "username")),
        "create_time": _as_int(_node_text(timeline, "createTime")),
        "content": _as_str(_node_text(timeline, "contentDesc")),
        "title": "",
        "content_url": "",
        "media": [],
        "location": {},
        "like_count": 0,
        "comment_count": 0,
        "nickname": "",
    }
    content_object = timeline.find("ContentObject")
    if content_object is not None:
        result["title"] = _as_str(_node_text(content_object, "title"))
        result["content_url"] = _as_str(_node_text(content_object, "contentUrl"))
        media_list = content_object.find("mediaList")
        if media_list is not None:
            for media in media_list.findall("media"):
                item = {
                    "type": _as_int(_node_text(media, "type")),
                    "url": _as_str(_node_text(media, "url")),
                    "thumb": _as_str(_node_text(media, "thumb")),
                }
                size = media.find("size")
                if size is not None:
                    item["width"] = _as_int(size.get("width"))
                    item["height"] = _as_int(size.get("height"))
                duration = _node_text(media, "videoDuration")
                if duration:
                    item["video_duration"] = _as_int(duration)
                result["media"].append(item)
    location = timeline.find("location")
    if location is not None:
        for key in ("poiName", "poiAddress", "city", "country", "latitude", "longitude"):
            value = location.get(key)
            if value:
                result["location"][key] = value
    extra = root.find("LocalExtraInfo")
    if extra is not None:
        result["nickname"] = _as_str(_node_text(extra, "nickname"))
        like_list = extra.find("like_user_list")
        if like_list is not None:
            result["like_count"] = len(list(like_list))
        comment_list = extra.find("comment_user_list")
        if comment_list is not None:
            result["comment_count"] = len(list(comment_list))
    return result


def _node_text(node, tag: str) -> str:
    child = node.find(tag)
    if child is None:
        return ""
    return "".join(child.itertext()).strip()


def read_sns(conn: sqlite3.Connection, max_items: int = 1000) -> tuple:
    """读取 SnsTimeLine，返回 (feeds, parse_errors)。"""
    if "SnsTimeLine" not in set(table_names(conn)):
        return [], 0
    feeds = []
    errors = 0
    try:
        rows = conn.execute(
            "SELECT tid, user_name, content FROM SnsTimeLine ORDER BY tid DESC LIMIT ?",
            (max(1, int(max_items)),),
        ).fetchall()
    except sqlite3.Error:
        return [], 1
    for tid, user_name, content in rows:
        try:
            parsed = parse_sns_content(_as_str(content))
        except Exception:
            parsed = None
        if not parsed:
            errors += 1
            continue
        feeds.append(
            SnsFeed(
                tid=str(tid),
                feed_id=parsed["feed_id"],
                username=parsed["username"] or _as_str(user_name),
                nickname=parsed["nickname"],
                create_time=parsed["create_time"],
                content=parsed["content"],
                title=parsed["title"],
                content_url=parsed["content_url"],
                media=parsed["media"],
                location=parsed["location"],
                like_count=parsed["like_count"],
                comment_count=parsed["comment_count"],
            )
        )
    feeds.sort(key=lambda feed: (feed.create_time, feed.tid), reverse=True)
    return feeds, errors


# ---------------------------------------------------------------------------
# load
# ---------------------------------------------------------------------------

def load(
    decrypted_dir: os.PathLike,
    *,
    self_wxid: Optional[str] = None,
    include_sns: bool = True,
    max_sns: int = 1000,
    progress=None,
) -> WeChatData:
    """解析解密目录，返回 WeChatData。

    目录结构约定（与解密输出一致）：
        contact/contact.db  session/session.db  message/message_0.db
        message/message_resource.db  sns/sns.db
    """
    root = Path(decrypted_dir)
    if not root.is_dir():
        raise ParseError("解密目录不存在：%s" % root)
    warnings = []
    stats = {
        "contacts": 0,
        "session_rows": 0,
        "message_tables": 0,
        "compressed_messages": 0,
        "content_decode_errors": 0,
        "group_prefix_stripped": 0,
        "unmapped_tables": 0,
        "malformed_tables": 0,
        "sns_feeds": 0,
        "sns_parse_errors": 0,
    }
    names: dict = {}
    sessions: dict = {}
    sender_fallback: dict = {}
    known: set = set()
    image_map: dict = {}
    if self_wxid:
        known.add(self_wxid)

    contact_path = root / "contact" / "contact.db"
    session_path = root / "session" / "session.db"
    resource_path = root / "message" / "message_resource.db"
    sns_path = root / "sns" / "sns.db"

    def report(stage, exc) -> None:
        message = "%s：%s" % (stage, exc)
        warnings.append(message)
        logger.warning(message)

    contact_conn = None
    if contact_path.is_file():
        try:
            contact_conn = connect_ro(contact_path)
            _read_contact_db(contact_conn, names, known, stats)
        except ParseError as exc:
            report("读取联系人库失败", exc)
    else:
        warnings.append("缺少 contact/contact.db，联系人/群名将回退为 username")

    session_conn = None
    if session_path.is_file():
        try:
            session_conn = connect_ro(session_path)
            _read_session_db(session_conn, sessions, known, stats)
        except ParseError as exc:
            report("读取会话库失败", exc)
    else:
        warnings.append("缺少 session/session.db，会话列表将只来自消息分表")

    resource_conn = None
    if resource_path.is_file():
        try:
            resource_conn = connect_ro(resource_path)
            _read_message_resource(resource_conn, sender_fallback, known, image_map)
        except ParseError as exc:
            report("读取 message_resource.db 失败", exc)

    message_dbs = _find_message_dbs(root)
    if not message_dbs:
        warnings.append("没有找到 message/message_*.db，消息为空")
    message_conns = []
    for path in message_dbs:
        try:
            message_conns.append((path, connect_ro(path)))
        except ParseError as exc:
            report("打开消息库 %s 失败" % path.name, exc)
    try:
        known = _collect_known_usernames(contact_conn, session_conn, resource_conn, [c for _, c in message_conns], self_wxid)
        md5_map = {hashlib.md5(account.encode("utf-8", "replace")).hexdigest(): account for account in known if account}
        messages: dict = {}
        for path, conn in message_conns:
            reader = _MessageReader(path, md5_map, names, self_wxid)
            try:
                part = reader.read(conn, sender_fallback, known, stats)
            except ZstdUnavailableError:
                raise
            except sqlite3.Error as exc:
                report("读取消息库 %s 失败" % path.name, exc)
                continue
            for username, items in part.items():
                messages.setdefault(username, []).extend(items)
        # 合并后按时间排序（跨分库）
        for items in messages.values():
            items.sort(key=lambda msg: (msg.create_time, msg.local_id))
            for msg in items:
                md5 = image_map.get((msg.chat, msg.local_id))
                if md5:
                    msg.image_md5 = md5
    finally:
        for _, conn in message_conns:
            try:
                conn.close()
            except Exception:
                pass
        for conn in (contact_conn, session_conn, resource_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # ---- 会话聚合 ----
    chats: dict = {}
    for username, info in sessions.items():
        chats[username] = Chat(
            username=username,
            name=display_name(names, username),
            is_group=username.endswith(GROUP_SUFFIX),
            hash=hashlib.md5(username.encode("utf-8", "replace")).hexdigest(),
            unread_count=_as_int(info.get("unread_count")),
            last_timestamp=_as_int(info.get("last_timestamp")),
            last_msg_type=_as_optional_int(info.get("last_msg_type")),
        )
    for username, items in messages.items():
        chat = chats.get(username)
        if chat is None:
            chat = Chat(
                username=username,
                name=display_name(names, username),
                is_group=username.endswith(GROUP_SUFFIX),
                hash=hashlib.md5(username.encode("utf-8", "replace")).hexdigest(),
            )
            chats[username] = chat
        chat.message_count = len(items)
        if items:
            last = items[-1]
            chat.last_timestamp = max(chat.last_timestamp, last.create_time)
            if chat.last_msg_type is None:
                chat.last_msg_type = last.local_type

    # ---- 朋友圈 ----
    sns_feeds: list = []
    if include_sns:
        if sns_path.is_file():
            try:
                conn = connect_ro(sns_path)
                try:
                    sns_feeds, errors = read_sns(conn, max_items=max_sns)
                    stats["sns_parse_errors"] = errors
                    stats["sns_feeds"] = len(sns_feeds)
                finally:
                    conn.close()
            except ParseError as exc:
                report("读取朋友圈库失败", exc)
        else:
            warnings.append("缺少 sns/sns.db，朋友圈为空")

    if not chats and not messages and not sns_feeds:
        raise ParseError(
            "解密目录里没有可解析的会话/消息/朋友圈数据：%s（检查 --only 是否只解了无关的库）" % root
        )
    if progress:
        progress("解析完成：%d 个会话 / %d 条消息 / %d 条朋友圈" % (
            len(chats), sum(len(items) for items in messages.values()), len(sns_feeds)
        ))
    return WeChatData(
        own_wxid=self_wxid,
        decrypted_dir=str(root),
        chats=chats,
        messages=messages,
        sns=sns_feeds,
        stats=stats,
        warnings=warnings,
    )
