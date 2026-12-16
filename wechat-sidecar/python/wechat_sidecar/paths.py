# -*- coding: utf-8 -*-
r"""微信 4.x 数据目录发现（Windows）。

微信 4.x 把数据根目录写在 %APPDATA%\Tencent\xwechat\config\*.ini（UTF-8 纯文本，
内容就是数据根，例如 D:\消息），根目录下的
xwechat_files\<wxid>_<hash>\db_storage 才是 SQLCipher 库目录。

本模块只做路径推断，不读取数据库内容、不访问网络。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

DB_DIR_ENV = "CARLENS_WECHAT_DB_DIR"
XWECHAT_DIR_NAME = "xwechat_files"
DB_STORAGE_DIR_NAME = "db_storage"

_ACCOUNT_DIR_RE = re.compile(r"^(?P<wxid>.+)_(?P<hash>[0-9a-fA-F]{4})$")


class PathDiscoveryError(RuntimeError):
    """找不到/无法确认微信数据目录（消息面向用户可读）。"""


@dataclass
class AccountStorage:
    """一个已登录过账号的 db_storage。"""

    db_storage: Path
    account_dir: Path
    account_wxid: Optional[str]
    db_dir_mtime: float

    @property
    def directory_name(self) -> str:
        return self.account_dir.name


def _read_text_like(path: Path, max_bytes: int = 4096) -> Optional[str]:
    """按 utf-8 / gbk 顺序读取小文本文件（微信 ini 是 UTF-8 无 BOM）。"""
    try:
        raw = path.read_bytes()[:max_bytes]
    except OSError:
        return None
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return raw.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return None


def wechat_config_dirs() -> list:
    r"""返回可能的微信配置目录（%APPDATA%\Tencent\xwechat\config）。"""
    candidates = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "Tencent" / "xwechat" / "config")
    userprofile = os.environ.get("USERPROFILE")
    if userprofile:
        candidates.append(Path(userprofile) / "AppData" / "Roaming" / "Tencent" / "xwechat" / "config")
    out = []
    seen = set()
    for path in candidates:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        if path.is_dir():
            out.append(path)
    return out


def _root_from_ini_candidates(config_dir: Path) -> list:
    r"""从 config\*.ini 里读出数据根目录。

    微信只在这些 ini 里写一行纯文本路径；不同版本/编码可能不同，所以按
    '文件内容能否成为一个存在的目录' 来过滤，读不出就跳过。
    """
    roots = []
    seen = set()
    try:
        ini_files = sorted(config_dir.glob("*.ini"))
    except OSError:
        ini_files = []
    for ini in ini_files:
        text = _read_text_like(ini)
        if not text:
            continue
        first_line = text.splitlines()[0].strip().strip('"')
        if not first_line:
            continue
        for raw in (first_line, text.strip().strip('"')):
            try:
                candidate = Path(raw)
            except (OSError, ValueError):
                continue
            if candidate.is_dir():
                key = str(candidate).lower()
                if key not in seen:
                    seen.add(key)
                    roots.append(candidate)
                break
    return roots


def discover_data_roots() -> list:
    """扫描配置，返回微信数据根目录（含 xwechat_files 的目录）。"""
    roots = []
    seen = set()
    for config_dir in wechat_config_dirs():
        for root in _root_from_ini_candidates(config_dir):
            if (root / XWECHAT_DIR_NAME).is_dir():
                key = str(root).lower()
                if key not in seen:
                    seen.add(key)
                    roots.append(root)
    return roots


def _db_dir_mtime(db_storage: Path) -> float:
    """db_storage 下 .db/.db-wal 的最新 mtime，用来判断哪个账号最近活跃。"""
    newest = 0.0
    for dirpath, _dirnames, filenames in os.walk(db_storage):
        for name in filenames:
            low = name.lower()
            if not (low.endswith(".db") or low.endswith(".db-wal")):
                continue
            try:
                newest = max(newest, os.path.getmtime(os.path.join(dirpath, name)))
            except OSError:
                continue
    return newest


def account_wxid_from_dir(account_dir: Path) -> Optional[str]:
    """从 <wxid>_<4位hash> 目录名还原 wxid（兼容 wxid 中的下划线）。"""
    match = _ACCOUNT_DIR_RE.match(account_dir.name)
    if match:
        return match.group("wxid")
    if "_" in account_dir.name:
        return account_dir.name.rsplit("_", 1)[0]
    return None


def account_from_db_storage(db_storage: Path) -> Optional[str]:
    """由 db_storage 路径推断当前账号 wxid（即 ...</wxid>_<hash>/db_storage）。"""
    try:
        if db_storage.name.lower() == DB_STORAGE_DIR_NAME:
            return account_wxid_from_dir(db_storage.parent)
    except Exception:
        return None
    return None


def discover_account_storages(root: Optional[Path] = None) -> list:
    """列出一个数据根下所有账号的 db_storage，按最近活跃倒序。"""
    storages = []
    roots = [root] if root else discover_data_roots()
    for data_root in roots:
        xwechat = data_root / XWECHAT_DIR_NAME
        if not xwechat.is_dir():
            continue
        try:
            accounts = sorted(xwechat.iterdir())
        except OSError:
            continue
        for account_dir in accounts:
            if not account_dir.is_dir():
                continue
            db_storage = account_dir / DB_STORAGE_DIR_NAME
            if not db_storage.is_dir():
                continue
            storages.append(
                AccountStorage(
                    db_storage=db_storage,
                    account_dir=account_dir,
                    account_wxid=account_wxid_from_dir(account_dir),
                    db_dir_mtime=_db_dir_mtime(db_storage),
                )
            )
    storages.sort(key=lambda item: item.db_dir_mtime, reverse=True)
    return storages


def resolve_db_storage(explicit: Optional[str] = None) -> AccountStorage:
    """解析并返回 db_storage。

    优先级：显式参数 -> 环境变量 CARLENS_WECHAT_DB_DIR -> 配置推断（选最近活跃账号）。
    显式参数可以给：db_storage 目录本身、账号目录、或数据根目录。
    """
    raw = explicit or os.environ.get(DB_DIR_ENV)
    if raw:
        path = Path(raw).expanduser()
        if not path.exists():
            raise PathDiscoveryError("指定的微信数据目录不存在：%s" % path)
        found = _interpret_path(path)
        if found is None:
            raise PathDiscoveryError(
                "目录里没有找到 db_storage：%s；请指向 ...\\xwechat_files\\<wxid>_<hash>\\db_storage" % path
            )
        return found
    storages = discover_account_storages()
    if not storages:
        raise PathDiscoveryError(
            "未能自动定位微信数据目录。请确认微信 4.x 已登录过（本机存在 "
            "%APPDATA%\\Tencent\\xwechat\\config\\*.ini 与 xwechat_files），"
            "或用 --db-dir 显式指定 db_storage 路径。"
        )
    return storages[0]


def _interpret_path(path: Path) -> Optional[AccountStorage]:
    """把用户给的路径解释成具体账号的 db_storage。"""
    if path.name.lower() == DB_STORAGE_DIR_NAME and path.is_dir():
        account_dir = path.parent
        return AccountStorage(
            db_storage=path,
            account_dir=account_dir,
            account_wxid=account_wxid_from_dir(account_dir),
            db_dir_mtime=_db_dir_mtime(path),
        )
    if (path / DB_STORAGE_DIR_NAME).is_dir():
        return AccountStorage(
            db_storage=path / DB_STORAGE_DIR_NAME,
            account_dir=path,
            account_wxid=account_wxid_from_dir(path),
            db_dir_mtime=_db_dir_mtime(path / DB_STORAGE_DIR_NAME),
        )
    if (path / XWECHAT_DIR_NAME).is_dir():
        storages = discover_account_storages(path)
        if storages:
            return storages[0]
    if path.name.lower() == XWECHAT_DIR_NAME and path.is_dir():
        storages = []
        for account_dir in sorted(path.iterdir()):
            db_storage = account_dir / DB_STORAGE_DIR_NAME
            if account_dir.is_dir() and db_storage.is_dir():
                storages.append(
                    AccountStorage(
                        db_storage=db_storage,
                        account_dir=account_dir,
                        account_wxid=account_wxid_from_dir(account_dir),
                        db_dir_mtime=_db_dir_mtime(db_storage),
                    )
                )
        storages.sort(key=lambda item: item.db_dir_mtime, reverse=True)
        if storages:
            return storages[0]
    return None


def list_db_files(db_dir: os.PathLike) -> list:
    """返回 db_storage 下所有 .db 的相对 posix 路径（不读内容）。"""
    out = []
    root = Path(db_dir)
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            low = name.lower()
            if not low.endswith(".db"):
                continue
            if low.endswith("-wal") or low.endswith("-shm"):
                continue
            rel = os.path.relpath(os.path.join(dirpath, name), root).replace("\\", "/")
            out.append(rel)
    return sorted(out)
