# -*- coding: utf-8 -*-
r"""Pipeline 编排：定位数据目录 -> 取 key -> 解密到临时目录 -> 解析 -> 删除明文。

设计要点：
    * 明文副本只写系统临时目录，解析完成后默认立即删除（--keep-temp 可保留用于排障）；
    * 密钥默认只在内存中；落盘必须显式 --keys-out（会提示该文件是敏感数据）；
    * 取 key 失败时仍允许用 --keys-file 或上一次成功缓存（会逐库用 page-1 HMAC 重新校验）；
    * 每次 refresh 都重新读库，不做长期缓存，避免与 WAL 快照不一致导致越读越旧。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Sequence

from . import decrypt, parse, paths, wcdb_key

logger = logging.getLogger(__name__)

# 默认只解与消息/会话/朋友圈直接相关的库，减少明文落盘体积与耗时。
DEFAULT_ONLY = [
    "message/message_[0-9]*.db",
    "message/message_resource.db",
    "session/session.db",
    "contact/contact.db",
    "sns/sns.db",
]


class PipelineError(RuntimeError):
    """Pipeline 致命错误（消息面向用户可读）。"""


@dataclass
class PipelineResult:
    ok: bool
    db_dir: str = ""
    account_wxid: Optional[str] = None
    keys_found: int = 0
    keys_total: int = 0
    key_source: str = ""
    decrypted: int = 0
    plaintext_copied: int = 0
    skipped_no_key: list = field(default_factory=list)
    failed: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    sessions: int = 0
    groups: int = 0
    singles: int = 0
    messages: int = 0
    sns_feeds: int = 0
    message_tables: int = 0
    wechat_running: bool = False
    wechat_pids: list = field(default_factory=list)
    elapsed_ms: int = 0
    temp_removed: bool = True
    keys_out_path: Optional[str] = None
    data: Optional[parse.WeChatData] = field(default=None, repr=False)

    def to_dict(self) -> dict:
        """可安全打印/返回的摘要（无消息正文、无密钥）。"""
        return {
            "ok": self.ok,
            "db_dir": self.db_dir,
            "account_masked": _mask_identifier(self.account_wxid),
            "keys_found": self.keys_found,
            "keys_total": self.keys_total,
            "key_source": self.key_source,
            "decrypted": self.decrypted,
            "plaintext_copied": self.plaintext_copied,
            "skipped_no_key": list(self.skipped_no_key),
            "failed": [dict(item) if isinstance(item, dict) else {"db": item[0], "reason": item[1]} for item in self.failed],
            "sessions": self.sessions,
            "groups": self.groups,
            "singles": self.singles,
            "messages": self.messages,
            "sns_feeds": self.sns_feeds,
            "message_tables": self.message_tables,
            "wechat_running": self.wechat_running,
            "wechat_pids": list(self.wechat_pids),
            "elapsed_ms": self.elapsed_ms,
            "temp_removed": self.temp_removed,
            "warnings": list(self.warnings),
        }


def _mask_identifier(value: Optional[str]) -> Optional[str]:
    """对 wxid 之类的标识做掩码（日志/报告用）。"""
    if not value:
        return None
    if len(value) <= 8:
        return value[:2] + "***"
    return value[:6] + "***" + value[-2:]


class WeChatPipeline:
    """一次 refresh = 取 key + 解密 + 解析；可重复调用（服务端 /refresh）。"""

    def __init__(
        self,
        db_dir: Optional[str] = None,
        *,
        only: Optional[Sequence[str]] = None,
        include_sns: bool = True,
        keep_temp: bool = False,
        keys_file: Optional[str] = None,
        keys_out: Optional[str] = None,
        self_wxid: Optional[str] = None,
        progress: Optional[Callable[[str], None]] = None,
    ):
        self.db_dir = db_dir
        self.only = list(only) if only else list(DEFAULT_ONLY)
        self.include_sns = include_sns
        self.keep_temp = keep_temp
        self.keys_file = keys_file
        self.keys_out = keys_out
        self.self_wxid = self_wxid
        self.progress = progress
        self._keys: dict = {}
        self._lock = threading.RLock()
        self.last_result: Optional[PipelineResult] = None

    # ------------------------------------------------------------------
    def refresh(self) -> PipelineResult:
        with self._lock:
            result = self._refresh_locked()
            self.last_result = result
            return result

    # ------------------------------------------------------------------
    def _notify(self, message: str) -> None:
        logger.info(message)
        if self.progress:
            try:
                self.progress(message)
            except Exception:
                pass

    def _refresh_locked(self) -> PipelineResult:
        started = time.time()
        warnings: list = []

        # 1) 定位微信数据目录（db_storage）
        try:
            storage = paths.resolve_db_storage(self.db_dir)
        except paths.PathDiscoveryError as exc:
            raise PipelineError(str(exc)) from exc
        db_dir = str(storage.db_storage)
        account = self.self_wxid or storage.account_wxid
        self._notify("微信数据库目录：%s（账号 %s）" % (db_dir, _mask_identifier(account) or "未知"))

        # 2) 清点数据库文件
        files = decrypt.collect_db_files(db_dir)
        if not files:
            raise PipelineError(
                "目录里没有可解密的 .db 文件：%s；请确认 --db-dir 指向 db_storage" % db_dir
            )
        encrypted_total = len([item for item in files if not item.plaintext])

        # 3) 微信进程状态（仅用于报告/降级提示，不阻断 --keys-file 路线）
        running = False
        pids: list = []
        processes = None
        try:
            processes = wcdb_key.list_wechat_processes()
            running = True
            pids = [process.pid for process in processes]
        except wcdb_key.UnsupportedPlatformError as exc:
            warnings.append(str(exc))
        except wcdb_key.KeyExtractionError as exc:
            warnings.append(str(exc))

        # 4) 取 key（文件 > 缓存（校验后）> 内存扫描）
        keys, key_source, key_warnings = self._ensure_keys(files, processes, db_dir)
        warnings.extend(key_warnings)
        if not keys:
            raise PipelineError(
                "没有取到任何数据库密钥，无法解密。请确认微信已登录目标账号、"
                "或使用 --keys-file 指定已导出的密钥文件。"
            )
        self._keys = dict(keys)

        # 5) 解密到临时目录
        temp_dir = decrypt.make_temp_output_dir()
        self._notify("开始解密：临时目录 %s" % temp_dir)
        removed = False
        try:
            try:
                stats = decrypt.decrypt_databases(
                    db_dir,
                    temp_dir,
                    keys,
                    only=self.only,
                    db_files=files,
                    progress=self._decrypt_progress,
                )
            except Exception as exc:
                logger.debug("解密阶段异常", exc_info=True)
                raise PipelineError("解密阶段失败：%s: %s" % (type(exc).__name__, exc)) from exc
            warnings.extend("解密失败：%s（%s）" % (rel, reason) for rel, reason in stats.failed)
            if stats.skipped_missing_key:
                warnings.append(
                    "有 %d 个待解密库缺少密钥，已跳过：%s"
                    % (len(stats.skipped_missing_key), ", ".join(stats.skipped_missing_key))
                )
            if stats.decrypted + stats.plaintext == 0:
                raise PipelineError(
                    "没有成功解密任何库（失败 %d 个，缺 key %d 个）。%s"
                    % (
                        len(stats.failed),
                        len(stats.skipped_missing_key),
                        ("首个失败原因：" + stats.failed[0][1]) if stats.failed else "",
                    )
                )

            # 6) 解析（临时明文目录在此之后删除）
            self._notify("开始解析消息/会话/朋友圈")
            try:
                data = parse.load(
                    temp_dir,
                    self_wxid=account,
                    include_sns=self.include_sns,
                    progress=self._notify,
                )
            except parse.ParseError as exc:
                raise PipelineError("解析失败：%s" % exc) from exc
            except Exception as exc:
                logger.debug("解析异常", exc_info=True)
                raise PipelineError("解析失败：%s: %s" % (type(exc).__name__, exc)) from exc
            warnings.extend(data.warnings)
        finally:
            if self.keep_temp:
                warnings.append("已保留明文临时目录（--keep-temp）：%s" % temp_dir)
                removed = False
            else:
                removed = self._remove_temp(temp_dir)

        summary = data.summary()
        elapsed_ms = int((time.time() - started) * 1000)
        result = PipelineResult(
            ok=True,
            db_dir=db_dir,
            account_wxid=account,
            keys_found=len(keys),
            keys_total=encrypted_total,
            key_source=key_source,
            decrypted=stats.decrypted,
            plaintext_copied=stats.plaintext,
            skipped_no_key=list(stats.skipped_missing_key),
            failed=[{"db": rel, "reason": reason} for rel, reason in stats.failed],
            warnings=warnings,
            sessions=summary["sessions"],
            groups=summary["groups"],
            singles=summary["singles"],
            messages=summary["messages"],
            sns_feeds=summary["sns_feeds"],
            message_tables=summary["message_tables"],
            wechat_running=running,
            wechat_pids=pids,
            elapsed_ms=elapsed_ms,
            temp_removed=removed,
            keys_out_path=self._maybe_save_keys(keys, db_dir, warnings),
            data=data,
        )
        self._notify(
            "完成：%d 个库密钥 / 解密 %d 个库 / %d 个会话 / %d 条消息 / %d 条朋友圈（%.1fs）"
            % (
                result.keys_found,
                result.decrypted,
                result.sessions,
                result.messages,
                result.sns_feeds,
                elapsed_ms / 1000.0,
            )
        )
        return result

    # ------------------------------------------------------------------
    def _ensure_keys(self, files, processes, db_dir: str) -> tuple:
        """返回 (key_map, source, warnings)。"""
        warnings: list = []
        if self.keys_file:
            try:
                keys = wcdb_key.load_keys_json(self.keys_file)
            except (OSError, KeyError, ValueError, wcdb_key.KeyExtractionError) as exc:
                raise PipelineError("读取密钥文件失败：%s" % exc) from exc
            self._notify("已从密钥文件加载 %d 个库的密钥" % len(keys))
            return keys, "file", warnings

        cached = self._valid_cached_keys(files)
        if cached is not None:
            self._notify("复用上次成功获取的密钥（已逐库 HMAC 复核）")
            return cached, "cache", warnings

        if processes is None:
            raise PipelineError(
                "无法从微信进程内存取 key：%s。可先登录微信后重试，"
                "或用 --keys-file 指定已导出的密钥文件。"
                % (warnings[-1] if warnings else "未检测到微信进程")
            )
        self._notify("开始从微信进程内存只读提取密钥（不会注入/修改微信）")
        report = wcdb_key.scan_keys(
            db_dir,
            db_files=files,
            process_provider=lambda: processes,
            progress=self._notify,
        )
        warnings.extend(report.warnings)
        if report.total_missing:
            warnings.append(
                "有 %d 个库未取到密钥（不影响其余库）：%s"
                % (len(report.total_missing), ", ".join(report.total_missing))
            )
        self._notify(
            "取 key 完成：%d/%d 个库（候选 %d，耗时 %.1fs）"
            % (len(report.keys), report.encrypted_databases, report.candidates, report.elapsed_seconds)
        )
        return report.keys, "memory", warnings

    def _valid_cached_keys(self, files) -> Optional[dict]:
        """上一次的 key 是否仍覆盖当前全部加密库（逐库 HMAC 复核）。"""
        if not self._keys:
            return None
        mapping: dict = {}
        for item in files:
            if item.plaintext or not item.salt_hex:
                continue
            raw = decrypt.lookup_key(self._keys, item.rel)
            if raw is None:
                return None
            try:
                if not decrypt.verify_page1_hmac(raw, item.page1):
                    return None
            except decrypt.DecryptError:
                return None
            mapping[item.rel] = raw.hex()
        return mapping or None

    # ------------------------------------------------------------------
    def _decrypt_progress(self, rel: str, stage: str, fraction: Optional[float]) -> None:
        if stage == "ok" and fraction is not None:
            logger.debug("解密完成 %s（%.0f%%）", rel, fraction * 100)

    def _remove_temp(self, temp_dir: str) -> bool:
        removed = decrypt.safe_cleanup(temp_dir)
        if removed:
            logger.info("已删除明文临时目录")
        else:
            logger.warning("明文临时目录删除失败（请手动清理）：%s", temp_dir)
        return removed

    def _maybe_save_keys(self, keys: dict, db_dir: str, warnings: list) -> Optional[str]:
        if not self.keys_out:
            return None
        try:
            path = wcdb_key.save_keys_json(self.keys_out, keys, db_dir=db_dir)
            warnings.append("已按 --keys-out 保存密钥文件（敏感数据，请勿上传/外传）：%s" % path)
            logger.warning("密钥已写入 %s（敏感数据，测试后请删除）", path)
            return path
        except OSError as exc:
            warnings.append("保存密钥文件失败：%s" % exc)
            return None

    # ------------------------------------------------------------------
    def check_wechat_running(self) -> tuple:
        """返回 (running, pids, error_message)。只枚举进程，不读内存。"""
        try:
            processes = wcdb_key.list_wechat_processes()
            return True, [process.pid for process in processes], None
        except wcdb_key.KeyExtractionError as exc:
            return False, [], str(exc)
