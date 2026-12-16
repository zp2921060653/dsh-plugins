# -*- coding: utf-8 -*-
"""stdio bridge used by the DSH WeChat plugin.

The DSH Host process owns this Python process and communicates with one JSON
object per line over stdin/stdout.  No network listener is opened.  Chat
content is only returned to the Host over stdout; this module logs just
exception types/messages and counts to stderr, never message bodies or search
terms.
"""
from __future__ import annotations

import json
import os
import platform
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Optional

PLUGIN_PYTHON_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_PYTHON_DIR))

SIDECAR_ROOT = os.environ.get("WECHAT_SIDECAR_ROOT") or str(PLUGIN_PYTHON_DIR)
if SIDECAR_ROOT not in sys.path:
    sys.path.insert(0, SIDECAR_ROOT)

try:
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sidecar_version = None
pipeline = None
parse = None
paths = None
IMPORT_ERROR: Optional[str] = None
wechat_image = None
IMAGE_IMPORT_ERROR: Optional[str] = None
try:
    from wechat_sidecar import __version__ as sidecar_version
    from wechat_sidecar import parse, paths, pipeline
except Exception as exc:  # keep the protocol alive so the Host can show a useful error
    IMPORT_ERROR = "%s: %s" % (type(exc).__name__, exc)
try:
    import wechat_image
except Exception as exc:
    wechat_image = None
    IMAGE_IMPORT_ERROR = "%s: %s" % (type(exc).__name__, exc)


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name, "")).strip())
    except (TypeError, ValueError):
        return default


INCLUDE_SNS = _env_bool("WECHAT_INCLUDE_SNS", False)
AUTO_REFRESH_SECONDS = max(0, _env_int("WECHAT_AUTO_REFRESH_SECONDS", 60))
MAX_MESSAGE_CHARS = max(100, _env_int("WECHAT_MAX_MESSAGE_CHARS", 6000))
DB_DIR = (os.environ.get("WECHAT_DB_DIR") or "").strip() or None
KEYS_FILE = (os.environ.get("WECHAT_KEYS_FILE") or "").strip() or None
IMAGE_DIR = (os.environ.get("WECHAT_IMAGE_DIR") or "").strip() or str(
    Path.home() / ".dsh" / "wechat-images"
)


class WorkerError(RuntimeError):
    def __init__(self, message: str, code: str = "internal"):
        super().__init__(message)
        self.code = code


def send(payload: dict) -> None:
    try:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        os._exit(0)


def log(message: str) -> None:
    try:
        sys.stderr.write(time.strftime("%H:%M:%S ") + message.rstrip() + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _mask_identifier(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    if len(value) <= 8:
        return value[:2] + "***"
    return value[:6] + "***" + value[-2:]


def _time_text(timestamp: Optional[float]) -> Optional[str]:
    if not timestamp:
        return None
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))


def _clean_error(exc: Exception) -> str:
    text = str(exc).strip() or type(exc).__name__
    # The vendored sidecar talks in CLI flags; this plugin exposes config keys.
    text = text.replace("--db-dir", "插件配置项 dbDir").replace(
        "--keys-file", "插件配置项 keysFile"
    )
    return text[:1200]


def _clamp(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(maximum, number))


def _account_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


class AccountState:
    """Cached sidecar state for one local WeChat account."""

    def __init__(
        self,
        bridge: "Bridge",
        account_id: str,
        account_wxid: Optional[str],
        db_dir: str,
        last_active_epoch: float,
    ):
        self.bridge = bridge
        self.account_id = account_id
        self.account_wxid = account_wxid
        self.account_label = _mask_identifier(account_wxid or account_id) or account_id
        self.db_dir = db_dir
        self.last_active_epoch = last_active_epoch
        self.last_active_at = _time_text(last_active_epoch)
        self.pipeline = None
        self.data = None
        self.result = None
        self.last_error: Optional[str] = None
        self.last_refresh_epoch: float = 0.0
        self.last_attempt_epoch: float = 0.0
        self.last_refresh_at: Optional[str] = None
        self.cleanup_warning: Optional[str] = None

    def update_storage(self, storage) -> None:
        self.account_wxid = storage.account_wxid
        self.account_label = _mask_identifier(self.account_wxid or self.account_id) or self.account_id
        self.db_dir = str(storage.db_storage)
        self.last_active_epoch = float(storage.db_dir_mtime or 0)
        self.last_active_at = _time_text(self.last_active_epoch)

    def _get_pipeline(self):
        self.bridge._require_import()
        if self.pipeline is None:
            self.pipeline = pipeline.WeChatPipeline(
                db_dir=self.db_dir,
                include_sns=INCLUDE_SNS,
                keys_file=KEYS_FILE,
            )
        return self.pipeline

    def stale(self) -> bool:
        if self.last_refresh_epoch <= 0:
            return True
        if AUTO_REFRESH_SECONDS <= 0:
            return False
        return (time.time() - self.last_refresh_epoch) >= AUTO_REFRESH_SECONDS

    def refresh(self):
        started = time.time()
        self.last_attempt_epoch = started
        try:
            result = self._get_pipeline().refresh()
        except Exception as exc:
            self.last_error = _clean_error(exc)
            raise WorkerError(self.last_error, "refresh_failed") from exc

        if getattr(result, "temp_removed", True) is False:
            warning = (
                "解密后的明文临时目录删除失败；请检查系统临时目录中的 "
                "carlens_wechat_* 并手动清理"
            )
            if warning not in result.warnings:
                result.warnings.append(warning)
            self.cleanup_warning = warning
        else:
            self.cleanup_warning = None

        self.data = result.data
        self.result = result
        self.last_error = None
        self.last_refresh_epoch = time.time()
        self.last_refresh_at = _time_text(self.last_refresh_epoch)
        log(
            "refresh ok: account=%s sessions=%s messages=%s sns=%s elapsed=%.1fs"
            % (
                self.account_label,
                result.sessions,
                result.messages,
                result.sns_feeds,
                time.time() - started,
            )
        )
        return result

    def ensure_data(self) -> Optional[str]:
        """Load or refresh this account. Returns an optional non-fatal warning."""
        if self.data is None:
            try:
                self.refresh()
            except WorkerError as exc:
                raise WorkerError(
                    "首次读取账号 %s 失败：%s" % (self.account_label, exc), "not_loaded"
                ) from exc
            return None
        if self.stale():
            if (
                self.last_error
                and self.last_attempt_epoch
                and (time.time() - self.last_attempt_epoch) < AUTO_REFRESH_SECONDS
            ):
                return "自动刷新此前失败，仍使用缓存（%s）：%s" % (
                    self.last_refresh_at or "未知时间",
                    self.last_error,
                )
            try:
                self.refresh()
            except WorkerError as exc:
                return "自动刷新失败，以下使用上次缓存（%s）：%s" % (
                    self.last_refresh_at or "未知时间",
                    exc,
                )
        return None

    def common(self, warning: Optional[str]) -> dict:
        notices = []
        if warning:
            notices.append(warning)
        if self.cleanup_warning:
            notices.append(self.cleanup_warning)
        payload = {
            "data_as_of": self.last_refresh_at,
            "account": self.account_id,
            "account_label": self.account_label,
            "auto_refresh_seconds": AUTO_REFRESH_SECONDS,
        }
        if notices:
            payload["warning"] = "；".join(notices)
        return payload

    def info(self) -> dict:
        return {
            "account": self.account_id,
            "account_label": self.account_label,
            "last_active": self.last_active_at,
            "default": self.account_id == self.bridge.default_id,
            "loaded": self.data is not None,
            "data_as_of": self.last_refresh_at,
            "last_error": self.last_error,
            "sessions": self.result.sessions if self.result is not None else None,
            "messages": self.result.messages if self.result is not None else None,
            "sns_feeds": self.result.sns_feeds if self.result is not None else None,
        }

    def find_chat(self, key: str):
        if not key or not str(key).strip():
            raise WorkerError("缺少 chat 参数（username、hash 或显示名）", "bad_request")
        if self.data is None:
            raise WorkerError("账号 %s 的数据尚未加载" % self.account_label, "not_loaded")
        key_text = str(key).strip()
        chat = self.data.resolve_chat(key_text)
        if chat is not None:
            return chat
        needle = key_text.casefold()
        exact = [item for item in self.data.chats.values() if item.name.casefold() == needle]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            names = ", ".join("%s=%s" % (item.name, item.username) for item in exact[:5])
            raise WorkerError(
                "账号 %s 中会话名不唯一，请改用 username：%s"
                % (self.account_label, names),
                "ambiguous_chat",
            )
        partial = [
            item
            for item in self.data.chats.values()
            if needle and needle in item.name.casefold()
        ]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            names = ", ".join("%s=%s" % (item.name, item.username) for item in partial[:5])
            raise WorkerError(
                "账号 %s 中会话名匹配到多个会话，请改用 username：%s"
                % (self.account_label, names),
                "ambiguous_chat",
            )
        raise WorkerError(
            "账号 %s 中未知会话：%s" % (self.account_label, key_text),
            "unknown_chat",
        )


class Bridge:
    def __init__(self) -> None:
        self.states: dict = {}
        self.order: list = []
        self.default_id: Optional[str] = None
        self.accounts_loaded = False
        self.account_error: Optional[str] = None
        self.image_aes_key: Optional[bytes] = None

    # ------------------------------------------------------------------
    def info(self) -> dict:
        return {
            "python": platform.python_version(),
            "executable": sys.executable,
            "platform": sys.platform,
            "sidecar_version": sidecar_version,
            "sidecar_root": SIDECAR_ROOT,
            "import_error": IMPORT_ERROR,
            "include_sns": INCLUDE_SNS,
            "auto_refresh_seconds": AUTO_REFRESH_SECONDS,
            "max_message_chars": MAX_MESSAGE_CHARS,
            "image_dir": IMAGE_DIR,
            "image_backend": getattr(wechat_image, "_BACKEND", None) if wechat_image is not None else None,
            "image_import_error": IMAGE_IMPORT_ERROR,
        }

    def _require_import(self) -> None:
        if IMPORT_ERROR is not None:
            raise WorkerError(
                "无法加载微信 sidecar（%s）。请确认配置的 Python 已安装 cryptography 或 "
                "pycryptodome，Python 3.14 以下还需要 zstandard。原始错误：%s"
                % (SIDECAR_ROOT, IMPORT_ERROR),
                "sidecar_import_failed",
            )

    # ------------------------------------------------------------------
    def _accounts_error_message(self) -> str:
        if self.account_error:
            return "未发现可读的微信账号：%s" % self.account_error
        return "未发现可读的微信账号（请确认 Windows 微信 4.x 已登录过）"

    def _discover(self, force: bool = False) -> None:
        if self.accounts_loaded and not force:
            return
        self.accounts_loaded = True
        self.account_error = None
        if IMPORT_ERROR is not None:
            self.account_error = IMPORT_ERROR
            self.states = {}
            self.order = []
            self.default_id = None
            return

        storages = []
        try:
            if DB_DIR:
                storages = [paths.resolve_db_storage(DB_DIR)]
            else:
                storages = paths.discover_account_storages()
                if KEYS_FILE and storages:
                    # A keys file belongs to one account; keep the default one.
                    storages = storages[:1]
            if not storages:
                self.account_error = (
                    "未在微信配置中找到数据库目录（需要 %APPDATA%\\Tencent\\xwechat\\config"
                    " 下的数据根和 xwechat_files）"
                )
        except Exception as exc:
            self.account_error = _clean_error(exc)
            storages = []

        old_default = self.default_id
        new_states = {}
        order = []
        for storage in storages:
            key = storage.directory_name
            state = self.states.get(key)
            if state is None:
                state = AccountState(
                    self,
                    key,
                    storage.account_wxid,
                    str(storage.db_storage),
                    float(storage.db_dir_mtime or 0),
                )
            else:
                state.update_storage(storage)
            new_states[key] = state
            order.append(key)

        self.states = new_states
        self.order = order
        if old_default in new_states:
            self.default_id = old_default
        elif order:
            self.default_id = order[0]
        else:
            self.default_id = None

    def _ordered_states(self) -> list:
        return [self.states[key] for key in self.order if key in self.states]

    def _default_state(self) -> Optional[AccountState]:
        if self.default_id and self.default_id in self.states:
            return self.states[self.default_id]
        return None

    def _get_state(self, account: Optional[str]) -> AccountState:
        self._discover()
        if not self.states:
            raise WorkerError(self._accounts_error_message(), "not_loaded")
        text = _account_text(account)
        if not text:
            state = self._default_state()
            if state is not None:
                return state
            raise WorkerError(self._accounts_error_message(), "not_loaded")
        if text in self.states:
            return self.states[text]
        lowered = text.casefold()
        for state in self._ordered_states():
            if state.account_id.casefold() == lowered:
                return state
            if state.account_wxid and state.account_wxid.casefold() == lowered:
                return state
        label_matches = [
            state
            for state in self._ordered_states()
            if state.account_label and state.account_label.casefold() == lowered
        ]
        if len(label_matches) == 1:
            return label_matches[0]
        names = ", ".join(
            "%s=%s" % (state.account_label, state.account_id)
            for state in self._ordered_states()
        )
        raise WorkerError("未知账号：%s。可用账号：%s" % (text, names), "unknown_account")

    def _select_states(self, account: Any, default_all: bool = True) -> list:
        self._discover()
        if not self.states:
            raise WorkerError(self._accounts_error_message(), "not_loaded")
        text = _account_text(account)
        if not text:
            if default_all:
                return self._ordered_states()
            state = self._default_state()
            if state is None:
                raise WorkerError(self._accounts_error_message(), "not_loaded")
            return [state]
        if text.lower() == "all":
            return self._ordered_states()
        return [self._get_state(text)]

    def _load_states(self, states: list) -> tuple:
        loaded = []
        warnings = []
        for state in states:
            try:
                warning = state.ensure_data()
            except WorkerError as exc:
                warnings.append("账号 %s 读取失败：%s" % (state.account_label, exc))
                continue
            if warning:
                warnings.append("账号 %s：%s" % (state.account_label, warning))
            loaded.append(state)
        return loaded, warnings

    def _require_loaded(self, states: list) -> tuple:
        loaded, warnings = self._load_states(states)
        if not loaded:
            detail = "；".join(warnings) if warnings else self._accounts_error_message()
            raise WorkerError("无法读取任何微信账号的数据：%s" % detail, "not_loaded")
        return loaded, warnings

    @staticmethod
    def _sources(states: list) -> list:
        return [
            {
                "account": state.account_id,
                "account_label": state.account_label,
                "data_as_of": state.last_refresh_at,
                "last_active": state.last_active_at,
            }
            for state in states
        ]

    def _probe_wechat(self) -> tuple:
        if IMPORT_ERROR is not None:
            return None, [], IMPORT_ERROR
        try:
            probe = pipeline.WeChatPipeline(
                db_dir=DB_DIR,
                include_sns=INCLUDE_SNS,
                keys_file=KEYS_FILE,
            )
            return probe.check_wechat_running()
        except Exception as exc:
            return None, [], _clean_error(exc)

    # ------------------------------------------------------------------
    def op_hello(self, _args: dict) -> dict:
        return {"ok": True, "info": self.info()}

    def op_status(self, args: dict) -> dict:
        self._discover(force=True)
        load = args.get("load", True) is not False
        running, pids, process_error = self._probe_wechat()
        default = self._default_state()

        if load and default is not None and (default.data is None or default.stale()):
            try:
                default.refresh()
            except WorkerError:
                pass

        loaded = default is not None and default.data is not None
        return {
            "ok": True,
            "loaded": loaded,
            "stale": bool(loaded and default.stale()),
            "account": default.account_id if default is not None else None,
            "account_label": default.account_label if default is not None else None,
            "last_refresh_at": default.last_refresh_at if default is not None else None,
            "last_refresh_epoch": (
                default.last_refresh_epoch if default is not None and default.last_refresh_epoch else None
            ),
            "last_error": (
                (default.last_error if default is not None else None) or self.account_error
            ),
            "wechat": {"running": running, "pids": pids, "error": process_error},
            "summary": (
                default.result.to_dict()
                if default is not None and default.result is not None
                else None
            ),
            "accounts": [state.info() for state in self._ordered_states()],
            "info": self.info(),
            "config": {
                "include_sns": INCLUDE_SNS,
                "auto_refresh_seconds": AUTO_REFRESH_SECONDS,
                "max_message_chars": MAX_MESSAGE_CHARS,
                "db_dir_override": bool(DB_DIR),
                "keys_file_override": bool(KEYS_FILE),
                "image_dir": IMAGE_DIR,
            },
        }

    def op_refresh(self, args: dict) -> dict:
        self._discover(force=True)
        states = self._select_states(args.get("account"), default_all=True)
        results = []
        warnings = []
        for state in states:
            try:
                result = state.refresh()
                results.append(
                    {
                        "account": state.account_id,
                        "account_label": state.account_label,
                        "ok": True,
                        "summary": result.to_dict(),
                        "data_as_of": state.last_refresh_at,
                    }
                )
            except WorkerError as exc:
                results.append(
                    {
                        "account": state.account_id,
                        "account_label": state.account_label,
                        "ok": False,
                        "error": str(exc),
                    }
                )
                warnings.append("账号 %s 刷新失败：%s" % (state.account_label, exc))

        if not any(item.get("ok") for item in results):
            raise WorkerError(
                "；".join(warnings) or "刷新微信账号失败",
                "refresh_failed",
            )
        payload = {
            "ok": True,
            "refreshed": True,
            "results": results,
            "sources": self._sources([state for state in states if state.last_refresh_at]),
        }
        if warnings:
            payload["warning"] = "；".join(warnings)
        return payload

    # ------------------------------------------------------------------
    def _message_payload(self, msg, max_chars: Any = None) -> dict:
        text = msg.text or ""
        total_length = len(text)
        limit_chars = (
            MAX_MESSAGE_CHARS
            if max_chars is None
            else _clamp(max_chars, MAX_MESSAGE_CHARS, 100, 50000)
        )
        truncated = total_length > limit_chars
        if truncated:
            text = text[:limit_chars] + "…[已截断]"
        payload = {
            "id": msg.local_id,
            "time": parse.format_unix_time(msg.create_time),
            "sender": msg.sender_name or msg.sender,
            "is_self": bool(msg.is_self),
            "type": msg.type_name,
            "text": text,
        }
        if truncated:
            payload["text_truncated"] = True
            payload["text_length"] = total_length
        forwarded = getattr(msg, "record", None)
        if isinstance(forwarded, dict):
            payload["forwarded_record"] = {
                "title": forwarded.get("title") or "",
                "count": forwarded.get("count") or 0,
            }
        return payload

    def op_sessions(self, args: dict) -> dict:
        self._discover(force=True)
        query = str(args.get("query") or "").strip().casefold()
        kind = str(args.get("kind") or "all").strip().lower()
        if kind not in ("all", "group", "groups", "single", "singles", "direct"):
            raise WorkerError("kind 必须是 all、group 或 single", "bad_request")
        limit = _clamp(args.get("limit"), 10, 1, 200)
        offset = _clamp(args.get("offset"), 0, 0, 1_000_000)

        states = self._select_states(args.get("account"), default_all=True)
        loaded, warnings = self._require_loaded(states)

        chats = []
        for state in loaded:
            for chat in state.data.sessions():
                item = chat.to_dict()
                item["account"] = state.account_id
                item["account_label"] = state.account_label
                chats.append(item)
        chats.sort(
            key=lambda item: (
                item.get("last_timestamp") or 0,
                item.get("message_count") or 0,
                item.get("name") or "",
                item.get("account") or "",
            ),
            reverse=True,
        )
        if kind in ("group", "groups"):
            chats = [item for item in chats if item.get("is_group")]
        elif kind in ("single", "singles", "direct"):
            chats = [item for item in chats if not item.get("is_group")]
        if query:
            chats = [
                item
                for item in chats
                if query in (item.get("name") or "").casefold()
                or query in (item.get("username") or "").casefold()
            ]
        total = len(chats)
        page = chats[offset : offset + limit]
        payload = {
            "ok": True,
            "total": total,
            "count": len(page),
            "offset": offset,
            "has_more": offset + len(page) < total,
            "sessions": page,
            "sources": self._sources(loaded),
            "multi_account": len(loaded) > 1,
            "auto_refresh_seconds": AUTO_REFRESH_SECONDS,
        }
        if warnings:
            payload["warning"] = "；".join(warnings)
        return payload

    def op_messages(self, args: dict) -> dict:
        account_text = _account_text(args.get("account"))
        if account_text.lower() == "all":
            raise WorkerError(
                "wechat_messages 需要单个账号；请先用 wechat_sessions 选定会话并传入它的 account",
                "bad_request",
            )
        state = self._get_state(account_text or None)
        warning = state.ensure_data()
        chat = state.find_chat(args.get("chat"))
        limit = _clamp(args.get("limit"), 20, 1, 200)
        max_chars = args.get("max_chars")
        since_id = args.get("since_id")
        before_id = args.get("before_id")
        if since_id is not None and before_id is not None:
            raise WorkerError("since_id 和 before_id 不能同时使用", "bad_request")
        since = None
        before = None
        if since_id is not None:
            try:
                since = int(since_id)
            except (TypeError, ValueError):
                raise WorkerError("since_id 必须是整数", "bad_request")
        if before_id is not None:
            try:
                before = int(before_id)
            except (TypeError, ValueError):
                raise WorkerError("before_id 必须是整数", "bad_request")

        items = list(state.data.messages.get(chat.username, []))
        page = []
        has_more = False
        window = "latest"
        next_before_id = None
        next_since_id = None
        if since is not None:
            window = "since_id"
            candidates = [msg for msg in items if msg.local_id > since]
            page = candidates[:limit]
            has_more = len(candidates) > len(page)
        elif before is not None:
            window = "before_id"
            candidates = [msg for msg in items if msg.local_id < before]
            if len(candidates) > limit:
                page = candidates[-limit:]
                has_more = True
            else:
                page = candidates
            if page and has_more:
                next_before_id = page[0].local_id
        else:
            if len(items) > limit:
                page = items[-limit:]
                has_more = True
            else:
                page = items
            if page and has_more:
                next_before_id = page[0].local_id
        if page and next_since_id is None:
            next_since_id = page[-1].local_id

        chat_dict = chat.to_dict()
        chat_dict["account"] = state.account_id
        chat_dict["account_label"] = state.account_label
        payload = {
            "ok": True,
            "chat": chat_dict,
            "window": window,
            "count": len(page),
            "total_cached": len(items),
            "has_more": has_more,
            "next_before_id": next_before_id,
            "next_since_id": next_since_id,
            "messages": [self._message_payload(msg, max_chars) for msg in page],
        }
        payload.update(state.common(warning))
        return payload

    def _find_message(self, state: AccountState, chat, message_id: int):
        for candidate in state.data.messages.get(chat.username, []):
            if candidate.local_id == message_id:
                return candidate
        return None

    def _ensure_image_key(self, data: bytes):
        if wechat_image is None:
            raise WorkerError(
                "图片读取模块不可用：%s" % (IMAGE_IMPORT_ERROR or "无法载入"),
                "image_unavailable",
            )
        if not wechat_image.is_v2(data):
            return None
        ciphertext = wechat_image.v2_ciphertext(data)
        if not ciphertext:
            raise WorkerError("图片文件不完整，无法读取 V2 头", "image_error")
        if self.image_aes_key and wechat_image.key_is_valid(self.image_aes_key, ciphertext):
            return self.image_aes_key
        if self.image_aes_key:
            self.image_aes_key = None
        key = wechat_image.find_image_aes_key(ciphertext)
        if not key:
            raise WorkerError(
                "无法从微信进程内存提取图片 AES 密钥。微信只在查看图片时把密钥放到内存；"
                "请先在微信里点开一张图片（最好打开这条聊天记录里的图片），然后重试。",
                "image_key_not_found",
            )
        self.image_aes_key = key
        log("image AES key captured (%d bytes)" % len(key))
        return key

    def op_image(self, args: dict) -> dict:
        if wechat_image is None:
            raise WorkerError(
                "图片读取模块不可用：%s" % (IMAGE_IMPORT_ERROR or "无法载入"),
                "image_unavailable",
            )
        account_text = _account_text(args.get("account"))
        if account_text.lower() == "all":
            raise WorkerError(
                "wechat_image 需要单个账号；请传 wechat_messages 结果里的 account",
                "bad_request",
            )
        try:
            message_id = int(args.get("message_id"))
        except (TypeError, ValueError):
            raise WorkerError("message_id 必须是整数", "bad_request")
        item_arg = args.get("item")
        item_index = None
        if item_arg not in (None, ""):
            try:
                item_index = int(item_arg)
            except (TypeError, ValueError):
                raise WorkerError("item 必须是记录项序号（整数）", "bad_request")
            if item_index <= 0:
                raise WorkerError("item 必须是从 1 开始的记录项序号", "bad_request")

        state = self._get_state(account_text or None)
        warning = state.ensure_data()
        chat = state.find_chat(args.get("chat"))
        message = self._find_message(state, chat, message_id)
        if message is None:
            raise WorkerError(
                "账号 %s 的会话 %s 中没有 id=%d 的消息"
                % (state.account_label, chat.name, message_id),
                "message_not_found",
            )

        account_root = Path(state.db_dir).parent
        record = getattr(message, "record", None)
        source_path = None
        if isinstance(record, dict):
            items = list(record.get("items") or [])
            image_items = [it for it in items if int(it.get("datatype") or 0) == 2]
            if not image_items:
                raise WorkerError("这条转发聊天记录里没有图片项", "not_image")
            if item_index is None:
                if len(image_items) == 1:
                    item_index = int(image_items[0].get("index") or 0)
                else:
                    preview = ", ".join(str(it.get("index")) for it in image_items[:30])
                    raise WorkerError(
                        "这条转发聊天记录里有 %d 张图片，请用 item 指定序号（例如 item=%s）。图片项：%s"
                        % (
                            len(image_items),
                            image_items[0].get("index"),
                            preview,
                        ),
                        "item_required",
                    )
            target_item = None
            for item in items:
                try:
                    if int(item.get("index") or -1) == item_index:
                        target_item = item
                        break
                except (TypeError, ValueError):
                    continue
            if target_item is None:
                raise WorkerError(
                    "转发聊天记录里没有序号为 #%d 的记录项" % item_index,
                    "bad_request",
                )
            if int(target_item.get("datatype") or 0) != 2:
                raise WorkerError(
                    "记录项 #%d 不是图片（类型：%s）"
                    % (item_index, target_item.get("type") or target_item.get("datatype")),
                    "not_image",
                )
            source_path = wechat_image.find_record_cache_file(
                account_root, chat.username, message_id, item_index
            )
            if source_path is None:
                raise WorkerError(
                    "没有找到记录项 #%d 的本地图片缓存；请先在微信中打开这条聊天记录"
                    "（必要时点开该图片）后重试。" % item_index,
                    "image_not_cached",
                )
            kind = "record_image"
        elif getattr(message, "type", None) == 3:
            if item_index is not None:
                raise WorkerError("普通图片消息不需要 item 参数", "bad_request")
            md5 = getattr(message, "image_md5", None)
            if not md5:
                raise WorkerError(
                    "没有找到这条图片消息的文件 MD5（可能当前 sidecar 源码未提供图片映射扩展）",
                    "image_unavailable",
                )
            source_path = wechat_image.find_message_image_file(
                account_root, chat.username, md5
            )
            if source_path is None:
                raise WorkerError(
                    "没有找到这条图片消息的本地 .dat 缓存；请先在微信里点开该图片后重试。",
                    "image_not_cached",
                )
            kind = "message_image"
        else:
            raise WorkerError(
                "这条消息不是图片；如果是转发聊天记录，请用 item 指定记录项序号。",
                "not_image",
            )

        raw = source_path.read_bytes()
        aes_key = self._ensure_image_key(raw)
        plain, fmt, media = wechat_image.decrypt_image(raw, aes_key=aes_key)
        if fmt == "hevc":
            try:
                plain = wechat_image.decode_wxgf_to_jpeg(plain)
            except getattr(wechat_image, "ImageFFmpegMissing", RuntimeError) as exc:
                raise WorkerError(str(exc), "image_wxgf_unavailable") from exc
            except Exception as exc:
                raise WorkerError(
                    "微信 wxgf 图片转码失败：%s" % exc,
                    "image_error",
                ) from exc
            fmt = "jpeg"
            media = ("jpg", "image/jpeg")
        ext, media_type = media
        out_path = wechat_image.save_image(
            IMAGE_DIR,
            state.account_id,
            chat.username,
            message_id,
            item_index,
            ext,
            plain,
        )
        chat_dict = chat.to_dict()
        chat_dict["account"] = state.account_id
        chat_dict["account_label"] = state.account_label
        payload = {
            "ok": True,
            "kind": kind,
            "item": item_index,
            "path": str(out_path),
            "format": fmt,
            "media_type": media_type,
            "size": len(plain),
            "source_size": len(raw),
            "chat": chat_dict,
            "message": {
                "id": message.local_id,
                "time": parse.format_unix_time(message.create_time),
                "sender": message.sender_name or message.sender,
                "is_self": bool(message.is_self),
                "type": message.type_name,
            },
        }
        payload.update(state.common(warning))
        return payload

    def op_record(self, args: dict) -> dict:
        account_text = _account_text(args.get("account"))
        if account_text.lower() == "all":
            raise WorkerError(
                "wechat_record 需要单个账号；请传 wechat_messages 结果里的 account",
                "bad_request",
            )
        message_id = args.get("message_id")
        try:
            message_id = int(message_id)
        except (TypeError, ValueError):
            raise WorkerError("message_id 必须是整数", "bad_request")
        limit = _clamp(args.get("limit"), 20, 1, 200)
        offset = _clamp(args.get("offset"), 0, 0, 1_000_000)
        max_chars = args.get("max_chars")
        limit_chars = (
            MAX_MESSAGE_CHARS
            if max_chars is None
            else _clamp(max_chars, MAX_MESSAGE_CHARS, 100, 50000)
        )
        state = self._get_state(account_text or None)
        warning = state.ensure_data()
        chat = state.find_chat(args.get("chat"))
        message = None
        for candidate in state.data.messages.get(chat.username, []):
            if candidate.local_id == message_id:
                message = candidate
                break
        if message is None:
            raise WorkerError(
                "账号 %s 的会话 %s 中没有 id=%d 的消息"
                % (state.account_label, chat.name, message_id),
                "message_not_found",
            )
        record = getattr(message, "record", None)
        if not isinstance(record, dict):
            raise WorkerError(
                "这条消息不是可解析的转发聊天记录（或当前 sidecar 源码未提供该解析功能，"
                "请使用插件内置源码）",
                "record_unavailable",
            )
        items = list(record.get("items") or [])
        total = len(items)
        page = items[offset : offset + limit]
        rows = []
        for item in page:
            row = dict(item)
            text = row.get("text") or ""
            if len(text) > limit_chars:
                row["text"] = text[:limit_chars] + "…[已截断]"
                row["text_truncated"] = True
                row["text_length"] = len(text)
            rows.append(row)
        chat_dict = chat.to_dict()
        chat_dict["account"] = state.account_id
        chat_dict["account_label"] = state.account_label
        payload = {
            "ok": True,
            "chat": chat_dict,
            "message": {
                "id": message.local_id,
                "time": parse.format_unix_time(message.create_time),
                "sender": message.sender_name or message.sender,
                "is_self": bool(message.is_self),
                "type": message.type_name,
            },
            "record": {
                "title": record.get("title") or "",
                "total": total,
                "declared_count": record.get("declared_count", total),
            },
            "count": len(rows),
            "offset": offset,
            "has_more": offset + len(rows) < total,
            "items": rows,
        }
        payload.update(state.common(warning))
        return payload

    def _resolve_chat_for_search(self, account_text: str, chat_key: str) -> tuple:
        if account_text and account_text.lower() != "all":
            state = self._get_state(account_text)
            state.ensure_data()
            return state, state.find_chat(chat_key), []

        self._discover()
        states = self._ordered_states()
        if not states:
            raise WorkerError(self._accounts_error_message(), "not_loaded")
        loaded, warnings = self._require_loaded(states)
        matches = []
        ambiguous = []
        for state in loaded:
            try:
                chat = state.find_chat(chat_key)
            except WorkerError as exc:
                if exc.code == "ambiguous_chat":
                    ambiguous.append(str(exc))
                elif exc.code == "unknown_chat":
                    pass
                else:
                    warnings.append("账号 %s：%s" % (state.account_label, exc))
                continue
            matches.append((state, chat))
        if len(matches) == 1 and not ambiguous:
            return matches[0][0], matches[0][1], warnings
        if len(matches) > 1:
            names = "；".join(
                "账号 %s：%s [%s]" % (state.account_label, chat.name, chat.username)
                for state, chat in matches
            )
            raise WorkerError("会话在多个账号中存在，请指定 account：%s" % names, "ambiguous_chat")
        if ambiguous:
            raise WorkerError("；".join(ambiguous), "ambiguous_chat")
        raise WorkerError("在所选账号中没有找到会话：%s" % chat_key, "unknown_chat")

    def op_search(self, args: dict) -> dict:
        query = str(args.get("query") or "").strip()
        if not query:
            raise WorkerError("缺少 query 参数（要搜索的消息正文）", "bad_request")
        limit = _clamp(args.get("limit"), 10, 1, 100)
        offset = _clamp(args.get("offset"), 0, 0, 1_000_000)
        max_chars = args.get("max_chars")
        needle = query.casefold()
        account_text = _account_text(args.get("account"))
        chat_key = str(args.get("chat") or "").strip()

        if chat_key:
            state, chat, warnings = self._resolve_chat_for_search(account_text, chat_key)
            loaded = [state]
            matches = [
                (state, chat, msg)
                for msg in state.data.messages.get(chat.username, [])
                if needle in (msg.text or "").casefold()
            ]
        else:
            states = self._select_states(account_text or None, default_all=True)
            loaded, warnings = self._require_loaded(states)
            matches = []
            for state in loaded:
                for chat in state.data.chats.values():
                    for msg in state.data.messages.get(chat.username, []):
                        if needle in (msg.text or "").casefold():
                            matches.append((state, chat, msg))

        matches.sort(
            key=lambda triple: (
                triple[2].create_time,
                triple[2].local_id,
                triple[2].chat,
                triple[0].account_id,
            ),
            reverse=True,
        )
        total = len(matches)
        page = matches[offset : offset + limit]
        rows = []
        for state, chat, msg in page:
            row = self._message_payload(msg, max_chars)
            row["chat"] = chat.name
            row["chat_username"] = chat.username
            row["account"] = state.account_id
            row["account_label"] = state.account_label
            rows.append(row)
        payload = {
            "ok": True,
            "query": query,
            "total": total,
            "count": len(rows),
            "offset": offset,
            "has_more": offset + len(rows) < total,
            "matches": rows,
            "sources": self._sources(loaded),
            "multi_account": len(loaded) > 1,
            "auto_refresh_seconds": AUTO_REFRESH_SECONDS,
        }
        if warnings:
            payload["warning"] = "；".join(warnings)
        return payload

    def op_sns(self, args: dict) -> dict:
        if not INCLUDE_SNS:
            raise WorkerError(
                "朋友圈读取未启用：在插件配置中把 includeSns 设为 true 后重载插件",
                "sns_disabled",
            )
        self._discover()
        limit = _clamp(args.get("limit"), 10, 1, 50)
        offset = _clamp(args.get("offset"), 0, 0, 1_000_000)
        max_chars = args.get("max_chars")
        limit_chars = (
            MAX_MESSAGE_CHARS
            if max_chars is None
            else _clamp(max_chars, MAX_MESSAGE_CHARS, 100, 50000)
        )
        states = self._select_states(args.get("account"), default_all=False)
        loaded, warnings = self._require_loaded(states)

        feeds = []
        for state in loaded:
            for feed in state.data.sns:
                feeds.append((state, feed))
        feeds.sort(
            key=lambda pair: (
                pair[1].create_time,
                pair[1].tid,
                pair[0].account_id,
            ),
            reverse=True,
        )
        total = len(feeds)
        page = feeds[offset : offset + limit]
        rows = []
        for state, feed in page:
            row = feed.to_dict()
            row["account"] = state.account_id
            row["account_label"] = state.account_label
            content = row.get("content") or ""
            if len(content) > limit_chars:
                row["content"] = content[:limit_chars] + "…[已截断]"
                row["content_truncated"] = True
                row["content_length"] = len(content)
            rows.append(row)
        payload = {
            "ok": True,
            "total": total,
            "count": len(rows),
            "offset": offset,
            "has_more": offset + len(rows) < total,
            "feeds": rows,
            "sources": self._sources(loaded),
            "multi_account": len(loaded) > 1,
            "auto_refresh_seconds": AUTO_REFRESH_SECONDS,
        }
        if warnings:
            payload["warning"] = "；".join(warnings)
        return payload

    def dispatch(self, op: str, args: dict) -> dict:
        handlers = {
            "hello": self.op_hello,
            "status": self.op_status,
            "refresh": self.op_refresh,
            "sessions": self.op_sessions,
            "messages": self.op_messages,
            "record": self.op_record,
            "image": self.op_image,
            "search": self.op_search,
            "sns": self.op_sns,
        }
        handler = handlers.get(op)
        if handler is None:
            raise WorkerError("未知操作：%s" % op, "bad_request")
        return handler(args if isinstance(args, dict) else {})


def main() -> int:
    bridge = Bridge()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        request_id = None
        try:
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError("request must be an object")
            request_id = request.get("id")
            op = str(request.get("op") or "")
            if op == "shutdown":
                send({"id": request_id, "ok": True})
                return 0
            payload = bridge.dispatch(op, request.get("params") or {})
            payload["id"] = request_id
            send(payload)
        except WorkerError as exc:
            send(
                {
                    "id": request_id,
                    "ok": False,
                    "error": str(exc),
                    "code": exc.code,
                }
            )
        except Exception as exc:
            log("internal error: %s" % type(exc).__name__)
            log(traceback.format_exc())
            send(
                {
                    "id": request_id,
                    "ok": False,
                    "error": "%s: %s" % (type(exc).__name__, _clean_error(exc)),
                    "code": "internal",
                }
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
