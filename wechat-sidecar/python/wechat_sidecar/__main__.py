# -*- coding: utf-8 -*-
r"""命令行入口。

用法（在 client 目录下）：
    python -m wechat_sidecar --once                    # 跑一次取 key/解密/解析，打印摘要后退出
    python -m wechat_sidecar --port 18777              # 起本地 HTTP 服务（只绑 127.0.0.1）
    python -m wechat_sidecar --port 18777 --token XXX  # 起服务并启用 X-CarLens-Token 校验
    python -m wechat_sidecar --once --keys-file keys.json   # 用已导出的密钥（不扫内存）
    python -m wechat_sidecar --once --db-dir "...\db_storage"  # 显式指定账号库目录

安全：日志只输出计数/路径/错误类型，不输出聊天正文与密钥。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Optional

from . import __version__, pipeline, server

logger = logging.getLogger("wechat_sidecar")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m wechat_sidecar",
        description="CarLens 微信本地只读 sidecar（取 key / 解密 / 解析 / 本地 HTTP API）",
    )
    parser.add_argument("--once", action="store_true", help="只跑一次流水线并打印摘要，不启动服务")
    parser.add_argument("--port", type=int, default=18777, help="本地 HTTP 端口（默认 18777，仅绑定 127.0.0.1）")
    parser.add_argument("--db-dir", default=None, help="微信 db_storage 目录；省略则自动定位最近登录账号")
    parser.add_argument(
        "--only",
        default=None,
        help="只解指定库（逗号分隔 rel 路径 glob）；默认 message/*.db,message_resource,session,contact,sns",
    )
    parser.add_argument("--keys-file", default=None, help="从 JSON 密钥文件读取（跳过内存扫描）")
    parser.add_argument("--keys-out", default=None, help="把取到的密钥写到 JSON（敏感数据，测试后请删除）")
    parser.add_argument("--token", default=None, help="启用 X-CarLens-Token 校验（也可用环境变量 CARLENS_WECHAT_TOKEN）")
    parser.add_argument("--keep-temp", action="store_true", help="保留明文临时目录用于排障（默认解析完立即删除）")
    parser.add_argument("--no-sns", action="store_true", help="不解析朋友圈（sns.db）")
    parser.add_argument("--no-initial-refresh", action="store_true", help="起服务时先不自动加载数据")
    parser.add_argument("--self-wxid", default=None, help="本机登录账号 wxid（默认从数据目录名推断）")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="日志级别")
    parser.add_argument("--version", action="version", version="carlens-wechat-sidecar " + __version__)
    return parser


def _parse_only(value: Optional[str]) -> Optional[list]:
    if not value:
        return None
    items = [item.strip() for item in value.split(",") if item.strip()]
    return items or None


def _configure_stdio() -> None:
    """重定向/管道输出时强制 UTF-8，避免中文摘要被 Windows 本地代码页破坏。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure") and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("wechat_sidecar.server").setLevel(getattr(logging, level, logging.INFO))


def _json_line(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, default=str), flush=True)


def _build_pipeline(args) -> pipeline.WeChatPipeline:
    return pipeline.WeChatPipeline(
        db_dir=args.db_dir,
        only=_parse_only(args.only),
        include_sns=not args.no_sns,
        keep_temp=args.keep_temp,
        keys_file=args.keys_file,
        keys_out=args.keys_out,
        self_wxid=args.self_wxid,
    )


def _run_once(args) -> int:
    pipe = _build_pipeline(args)
    try:
        result = pipe.refresh()
    except pipeline.PipelineError as exc:
        logger.error("流水线失败：%s", exc)
        _json_line({"ok": False, "error": str(exc)})
        return 2
    except Exception as exc:  # 兜底：给可读错误而不是 traceback 撑屏
        logger.error("流水线异常：%s: %s", type(exc).__name__, exc)
        _json_line({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})
        return 2
    summary = result.to_dict()
    summary["summary_text"] = (
        "取到 %d/%d 个库的 key，解密 %d 个库，解析 %d 个会话 / %d 条消息 / %d 条朋友圈，耗时 %.1fs"
        % (
            result.keys_found,
            result.keys_total,
            result.decrypted,
            result.sessions,
            result.messages,
            result.sns_feeds,
            result.elapsed_ms / 1000.0,
        )
    )
    _json_line(summary)
    return 0


def _run_server(args) -> int:
    state = server.SidecarState(_build_pipeline(args), token=server.resolve_token(args.token))
    try:
        httpd = server.create_server(state, port=args.port)
    except OSError as exc:
        logger.error("无法监听 127.0.0.1:%d：%s（端口可能被占用）", args.port, exc)
        _json_line({"ok": False, "error": "无法监听 127.0.0.1:%d：%s" % (args.port, exc)})
        return 3
    port = httpd.server_address[1]
    url = "http://%s:%d" % (server.BIND_HOST, port)
    if not args.no_initial_refresh:
        try:
            state.refresh()
        except Exception as exc:
            logger.warning("首次加载失败（服务仍会启动，可稍后 POST /refresh）：%s", exc)
    logger.info("wechat sidecar 已启动：%s（鉴权：%s）", url, "开" if state.auth_required else "关")
    _json_line(
        {
            "ok": True,
            "service": server.SERVICE_NAME,
            "version": __version__,
            "url": url,
            "port": port,
            "auth_required": state.auth_required,
        }
    )
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        logger.info("收到 Ctrl+C，正在停止服务")
    finally:
        httpd.shutdown()
        httpd.server_close()
    return 0


def main(argv: Optional[list] = None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)
    _configure_logging(args.log_level)
    if args.once:
        return _run_once(args)
    return _run_server(args)


if __name__ == "__main__":
    raise SystemExit(main())
