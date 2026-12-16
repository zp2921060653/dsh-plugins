# -*- coding: utf-8 -*-
r"""本地 HTTP API（CarLens 客户端 <-> 微信本地只读 sidecar）。

安全约束（硬性）：
    * 只绑定 127.0.0.1，拒绝其它 host；
    * 可选 X-CarLens-Token 头校验（--token 或环境变量 CARLENS_WECHAT_TOKEN）；
    * 访问日志只记录 "方法 + 去掉 query 的路径 + 状态码"，绝不记录消息正文/chat 参数/密钥；
    * 响应里的聊天内容只发给本机调用方，不写日志、不回显到错误信息。

端点：
    GET  /health                          健康检查 + 缓存计数
    GET  /sessions                        会话列表
    GET  /messages?chat=&since_id=&limit= 某会话消息（增量拉取）
    GET  /sns?limit=                      朋友圈 feed
    POST /refresh                         重新取 key/解密/解析
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from . import __version__, parse, pipeline

logger = logging.getLogger("wechat_sidecar.server")
access_logger = logging.getLogger("wechat_sidecar.access")

BIND_HOST = "127.0.0.1"
TOKEN_HEADER = "X-CarLens-Token"
TOKEN_ENV = "CARLENS_WECHAT_TOKEN"
SERVICE_NAME = "carlens-wechat-sidecar"


class RefreshBusyError(RuntimeError):
    pass


class SidecarState:
    """服务端状态：最近一次成功解析的数据 + 刷新状态。"""

    def __init__(self, pipeline_obj: pipeline.WeChatPipeline, token: Optional[str] = None):
        self.pipeline = pipeline_obj
        self.token = (token or "").strip() or None
        self._lock = threading.RLock()
        self.data: Optional[parse.WeChatData] = None
        self.result: Optional[pipeline.PipelineResult] = None
        self.last_error: Optional[str] = None
        self.last_refresh_at: Optional[float] = None
        self.refreshing = False

    # ------------------------------------------------------------------
    @property
    def auth_required(self) -> bool:
        return bool(self.token)

    def check_token(self, provided: Optional[str]) -> bool:
        if not self.token:
            return True
        if not provided:
            return False
        return hmac.compare_digest(str(provided), str(self.token))

    # ------------------------------------------------------------------
    def health(self) -> dict:
        with self._lock:
            result = self.result
            payload = {
                "ok": True,
                "service": SERVICE_NAME,
                "version": __version__,
                "bind": BIND_HOST,
                "auth_required": self.auth_required,
                "refreshing": self.refreshing,
                "cache_loaded": self.data is not None,
                "last_refresh_at": _iso_time(self.last_refresh_at),
                "last_error": self.last_error,
                "wechat": {
                    "running": bool(result.wechat_running) if result else None,
                    "pids": list(result.wechat_pids) if result else [],
                },
            }
            if result is not None:
                payload["cache"] = {
                    "account_masked": _mask_identifier(result.account_wxid),
                    "sessions": result.sessions,
                    "groups": result.groups,
                    "singles": result.singles,
                    "messages": result.messages,
                    "sns_feeds": result.sns_feeds,
                    "message_tables": result.message_tables,
                    "keys_found": result.keys_found,
                    "keys_total": result.keys_total,
                    "elapsed_ms": result.elapsed_ms,
                    "db_dir": result.db_dir,
                }
            return payload

    def sessions_payload(self) -> dict:
        with self._lock:
            data = self.data
        if data is None:
            return _not_ready(self.last_error)
        chats = data.sessions()
        return {
            "ok": True,
            "count": len(chats),
            "sessions": [chat.to_dict() for chat in chats],
        }

    def messages_payload(self, chat_key: str, since_id: Optional[int], limit: int) -> dict:
        with self._lock:
            data = self.data
        if data is None:
            return _not_ready(self.last_error)
        chat, messages, has_more = data.messages_for(chat_key, since_id=since_id, limit=limit)
        if chat is None:
            return {"ok": False, "error": "未知会话（chat 需为 username 或 Msg 表 md5）"}
        result = {
            "ok": True,
            "chat": chat.to_dict(),
            "count": len(messages),
            "has_more": has_more,
            "messages": [message.to_dict() for message in messages],
        }
        if messages:
            result["next_since_id"] = messages[-1].local_id
        return result

    def sns_payload(self, limit: int) -> dict:
        with self._lock:
            data = self.data
        if data is None:
            return _not_ready(self.last_error)
        feeds = data.sns_feed(limit)
        return {"ok": True, "count": len(feeds), "feeds": [feed.to_dict() for feed in feeds]}

    # ------------------------------------------------------------------
    def refresh(self) -> dict:
        with self._lock:
            if self.refreshing:
                raise RefreshBusyError("刷新正在进行中，请稍后重试")
            self.refreshing = True
        try:
            result = self.pipeline.refresh()
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
            logger.error("刷新失败：%s: %s", type(exc).__name__, exc)
            raise
        finally:
            with self._lock:
                self.refreshing = False
        with self._lock:
            self.data = result.data
            self.result = result
            self.last_error = None
            self.last_refresh_at = time.time()
        logger.info(
            "刷新完成：%d 会话 / %d 消息 / %d 朋友圈 / 解密 %d 库 / %.1fs",
            result.sessions,
            result.messages,
            result.sns_feeds,
            result.decrypted,
            result.elapsed_ms / 1000.0,
        )
        return result.to_dict()


def _not_ready(last_error: Optional[str]) -> dict:
    return {
        "ok": False,
        "error": "尚未完成首次数据加载，请稍后重试或调用 POST /refresh",
        "last_error": last_error,
    }


def _iso_time(timestamp: Optional[float]) -> Optional[str]:
    if not timestamp:
        return None
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))


def _mask_identifier(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    if len(value) <= 8:
        return value[:2] + "***"
    return value[:6] + "***" + value[-2:]


def resolve_token(explicit: Optional[str] = None) -> Optional[str]:
    """解析 token：显式参数优先，其次环境变量；空值表示不启用鉴权。"""
    token = explicit if explicit is not None else os.environ.get(TOKEN_ENV)
    token = (token or "").strip()
    return token or None


class SidecarRequestHandler(BaseHTTPRequestHandler):
    server_version = "CarLensWeChatSidecar/" + __version__
    sys_version = ""

    # ---- 日志：绝不输出 query / 正文 ----
    def log_request(self, code="-", size="-"):
        try:
            safe_path = self.path.split("?", 1)[0]
        except Exception:
            safe_path = "-"
        access_logger.info("%s %s -> %s", getattr(self, "command", "-"), safe_path, code)

    def log_error(self, fmt, *args):
        # 基类会把请求细节塞进 fmt/args；这里只记固定文本，避免泄露 query 内容
        logger.debug("HTTP 请求错误")

    def log_message(self, fmt, *args):
        logger.debug("HTTP 消息")

    # ---- 响应工具 ----
    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-CarLens-Sidecar", SERVICE_NAME + "/" + __version__)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"ok": False, "error": message})

    def _state(self) -> SidecarState:
        return self.server.state  # type: ignore[attr-defined]

    def _check_auth(self) -> bool:
        state = self._state()
        if state.check_token(self.headers.get(TOKEN_HEADER)):
            return True
        self._send_error_json(401, "缺少或错误的 %s 请求头" % TOKEN_HEADER)
        return False

    def _split_path(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        return path, urllib.parse.parse_qs(parsed.query)

    # ---- GET ----
    def do_GET(self):
        if not self._check_auth():
            return
        try:
            path, query = self._split_path()
            state = self._state()
            if path == "/health":
                self._send_json(200, state.health())
            elif path == "/sessions":
                payload = state.sessions_payload()
                self._send_json(200 if payload.get("ok") else 503, payload)
            elif path == "/messages":
                chat_key = _first(query, "chat", "")
                if not chat_key:
                    self._send_error_json(400, "缺少 chat 参数（username 或 Msg 表 md5）")
                    return
                since_id = _parse_int(_first(query, "since_id", None))
                limit = _parse_int(_first(query, "limit", None), default=parse.DEFAULT_MESSAGE_LIMIT)
                payload = state.messages_payload(chat_key, since_id, limit)
                if payload.get("ok"):
                    status = 200
                elif "last_error" in payload:
                    status = 503
                else:
                    status = 404
                self._send_json(status, payload)
            elif path == "/sns":
                limit = _parse_int(_first(query, "limit", None), default=parse.DEFAULT_SNS_LIMIT)
                payload = state.sns_payload(limit)
                self._send_json(200 if payload.get("ok") else 503, payload)
            else:
                self._send_error_json(404, "未知接口：%s" % path)
        except Exception as exc:  # 不把 traceback/正文回给调用方
            logger.error("GET 处理失败：%s: %s", type(exc).__name__, exc)
            self._send_error_json(500, "服务内部错误：%s" % type(exc).__name__)

    # ---- POST ----
    def do_POST(self):
        if not self._check_auth():
            return
        try:
            path, _query = self._split_path()
            if path != "/refresh":
                self._send_error_json(404, "未知接口：%s" % path)
                return
            try:
                result = self._state().refresh()
            except RefreshBusyError as exc:
                self._send_error_json(409, str(exc))
                return
            except pipeline.PipelineError as exc:
                self._send_error_json(503, str(exc))
                return
            except Exception as exc:
                logger.error("刷新异常：%s: %s", type(exc).__name__, exc)
                self._send_error_json(500, "刷新失败：%s" % type(exc).__name__)
                return
            self._send_json(200, result)
        except Exception as exc:
            logger.error("POST 处理失败：%s: %s", type(exc).__name__, exc)
            self._send_error_json(500, "服务内部错误：%s" % type(exc).__name__)


def _first(query: dict, name: str, default):
    values = query.get(name)
    if not values:
        return default
    return values[0]


def _parse_int(value, default=None):
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def create_server(
    state: SidecarState,
    port: int = 18777,
    host: str = BIND_HOST,
) -> ThreadingHTTPServer:
    """创建（未启动的）HTTP 服务；host 必须是 127.0.0.1。"""
    if host != BIND_HOST:
        raise ValueError("sidecar 只允许绑定 %s，拒绝 %s" % (BIND_HOST, host))
    httpd = ThreadingHTTPServer((host, port), SidecarRequestHandler)
    httpd.daemon_threads = True
    httpd.state = state  # type: ignore[attr-defined]
    return httpd
