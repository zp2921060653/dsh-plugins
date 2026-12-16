# -*- coding: utf-8 -*-
r"""只读提取微信 4.x 的 WCDB 数据库密钥（Windows）。

路线：WCDB Config.Cipher 运行时对象只读扫描（docs/wechat-local-probe.md 3.3 节）。

原理（微信 4.1+/4.2.x Windows）：
    1. 以 PROCESS_VM_READ | PROCESS_QUERY_INFORMATION 打开 Weixin.exe（不注入、不 hook、
       不使用 Frida / 调试器 / 远程线程；只调用 OpenProcess / VirtualQueryEx /
       ReadProcessMemory / CloseHandle）；
    2. 在可读内存里找锚点字符串 b"com.Tencent.WCDB.Config.Cipher"；
    3. WCDB 字符串对象形如 [refcount/...][ptr][len]，且配置对象挂在其后：
       node = pair_addr - 0x10, node+0x10 = 锚点地址, node+0x18 = 28,
       node+0x28 = config 指针；config+0x88 处是 [..][data_ptr][data_len] 的 blob；
    4. blob 用固定 21 字节 mask 异或后是 x'<64hex key>[<32hex salt>]' 形式的字面量；
    5. 对每个候选 32 字节 key，用各库第 1 页做 HMAC-SHA512 校验（唯一可信判定），
       校验通过才收进结果。绝不做"猜一个就返回"。

约束：与微信同用户运行（微信提权时取数进程需管理员）；不修改微信文件/内存；
不联网；结果只在内存与调用方指定路径。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import re
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Optional, Sequence

from . import decrypt

logger = logging.getLogger(__name__)

# ---- 锚点与内存布局（版本适配点，见 docs/wechat-sidecar.md）----------------
CONFIG_CIPHER_NEEDLE = b"com.Tencent.WCDB.Config.Cipher"
CONFIG_CIPHER_XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
CONFIG_BLOB_MAX = 1024
NODE_PAIR_OFFSET = 0x10          # node 内的 [ptr][len] 对偏移
NODE_CONFIG_PTR_OFFSET = 0x28    # node 内 config 指针偏移
CONFIG_BLOB_OFFSET = 0x88        # config 内 [..][data_ptr][data_len] 偏移
MAX_USER_ADDRESS = 0x0000_8000_0000_0000
READ_CHUNK = 4 * 1024 * 1024
READ_OVERLAP = 0x100
MAX_REGION_SIZE = 500 * 1024 * 1024

# x'<hex>': 微信把 key（必要时带 salt）序列化在这个字面量里；4.0.x 为 96 hex，
# 4.1+ 的 Config.Cipher blob 里仍会出现同形态（可能更长）。
_KEY_LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")
_WECHAT_EXE_NAMES = {"weixin.exe", "wechat.exe"}


class KeyExtractionError(RuntimeError):
    """取 key 失败（消息面向用户可读，不含密钥内容）。"""


class UnsupportedPlatformError(KeyExtractionError):
    pass


class WeChatNotRunningError(KeyExtractionError):
    pass


class AccessDeniedError(KeyExtractionError):
    pass


class AnchorNotFoundError(KeyExtractionError):
    pass


class UnverifiedKeyError(KeyExtractionError):
    pass


@dataclass
class WeChatProcess:
    pid: int
    name: str
    working_set_kb: int = 0

    @property
    def working_set_mb(self) -> int:
        return int(self.working_set_kb / 1024)


@dataclass
class KeyScanReport:
    """一次取 key 的结果与统计（不含密钥明文日志）。"""

    keys: dict = field(default_factory=dict)              # 相对 posix 路径 -> 64 hex
    total_databases: int = 0
    encrypted_databases: int = 0
    total_salts: int = 0
    matched_salts: int = 0
    candidates: int = 0
    anchor_hits: int = 0
    config_nodes: int = 0
    scanned_processes: list = field(default_factory=list)
    access_denied_pids: list = field(default_factory=list)
    elapsed_seconds: float = 0.0
    db_dir: str = ""
    warnings: list = field(default_factory=list)
    total_missing: list = field(default_factory=list)

    @property
    def missing(self) -> list:
        """仍未取到 key 的加密库相对路径（按库清单顺序）。"""
        return list(self.total_missing)

    def to_dict(self) -> dict:
        return {
            "db_dir": self.db_dir,
            "keys_found": len(self.keys),
            "total_databases": self.total_databases,
            "encrypted_databases": self.encrypted_databases,
            "total_salts": self.total_salts,
            "matched_salts": self.matched_salts,
            "candidates": self.candidates,
            "anchor_hits": self.anchor_hits,
            "config_nodes": self.config_nodes,
            "scanned_processes": [p.pid for p in self.scanned_processes],
            "access_denied_pids": list(self.access_denied_pids),
            "missing": list(self.total_missing),
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "warnings": list(self.warnings),
        }


def key_fingerprint(key_hex: str) -> str:
    """密钥指纹（仅供日志/排查，不可逆推出密钥）。"""
    try:
        raw = bytes.fromhex(key_hex)
    except ValueError:
        return "invalid"
    return hashlib.sha256(raw).hexdigest()[:8]


# ---------------------------------------------------------------------------
# 进程枚举（Windows）
# ---------------------------------------------------------------------------

def _parse_tasklist_csv(text: str) -> list:
    processes = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 2:
            continue
        name, pid_text = row[0].strip(), row[1].strip()
        if not name or not pid_text.isdigit():
            continue
        mem_kb = 0
        if len(row) >= 5:
            digits = re.sub(r"[^0-9]", "", row[4])
            mem_kb = int(digits) if digits else 0
        processes.append(WeChatProcess(pid=int(pid_text), name=name, working_set_kb=mem_kb))
    return processes


def list_wechat_processes() -> list:
    """列出 Weixin.exe / WeChat.exe 进程（按内存从大到小）。仅 Windows。"""
    if sys.platform != "win32":
        raise UnsupportedPlatformError(
            "密钥提取仅支持 Windows（需要读取 Weixin.exe 进程内存）；"
            "本机为 %s，解密/解析能力不受影响，可用 --keys-file 传入已导出的密钥。"
            % sys.platform
        )
    creationflags = 0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    try:
        proc = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
            creationflags=creationflags,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise KeyExtractionError("无法执行 tasklist 枚举微信进程：%s" % exc) from exc
    processes = [
        item for item in _parse_tasklist_csv(proc.stdout or "") if item.name.lower() in _WECHAT_EXE_NAMES
    ]
    if not processes:
        raise WeChatNotRunningError(
            "未检测到 Weixin.exe / WeChat.exe 进程。取 key 需要：微信正在运行、"
            "且要读取的账号处于已登录状态；请登录微信后重试。"
        )
    processes.sort(key=lambda item: item.working_set_kb, reverse=True)
    return processes


# Windows ctypes 结构/函数（延迟初始化，方便在非 Windows 上 import 本模块做单测）
_WIN = {}


def _init_windows_api():
    if _WIN.get("ready"):
        return _WIN
    import ctypes
    import ctypes.wintypes as wt

    if sys.maxsize <= 2 ** 32:
        raise UnsupportedPlatformError(
            "需要 64 位 Python 才能扫描 64 位微信进程；当前为 32 位解释器。"
        )

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    u64 = ctypes.c_uint64

    class MEMORY_BASIC_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", u64),
            ("AllocationBase", u64),
            ("AllocationProtect", wt.DWORD),
            ("PartitionId", wt.WORD),
            ("RegionSize", u64),
            ("State", wt.DWORD),
            ("Protect", wt.DWORD),
            ("Type", wt.DWORD),
            ("Reserved1", wt.WORD),
            ("Reserved2", wt.WORD),
        ]

    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.ReadProcessMemory.argtypes = [
        wt.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.ReadProcessMemory.restype = wt.BOOL
    kernel32.VirtualQueryEx.argtypes = [
        wt.HANDLE,
        ctypes.c_void_p,
        ctypes.POINTER(MEMORY_BASIC_INFORMATION),
        ctypes.c_size_t,
    ]
    kernel32.VirtualQueryEx.restype = ctypes.c_size_t

    _WIN.update(
        ready=True,
        ctypes=ctypes,
        kernel32=kernel32,
        MBI=MEMORY_BASIC_INFORMATION,
        PROCESS_VM_READ=0x0010,
        PROCESS_QUERY_INFORMATION=0x0400,
        MEM_COMMIT=0x1000,
        PAGE_GUARD=0x100,
        READABLE={0x02, 0x04, 0x08, 0x20, 0x40, 0x80},
    )
    return _WIN


class WindowsProcessMemory:
    """只读句柄封装：枚举可读内存区并按需 ReadProcessMemory。"""

    def __init__(self, pid: int):
        api = _init_windows_api()
        self.pid = pid
        self._api = api
        self._handle = api["kernel32"].OpenProcess(
            api["PROCESS_VM_READ"] | api["PROCESS_QUERY_INFORMATION"], False, pid
        )
        if not self._handle:
            err = api["ctypes"].get_last_error()
            raise AccessDeniedError(
                "无法打开微信进程 PID=%d 的内存（Windows 错误码 %d）。"
                "取 key 需要与微信相同用户运行；若微信以管理员身份运行，"
                "请同样以管理员身份运行本程序。" % (pid, err)
            )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self) -> None:
        if self._handle:
            try:
                self._api["kernel32"].CloseHandle(self._handle)
            finally:
                self._handle = None

    def regions(self) -> list:
        """返回 [(base, size)]：MEM_COMMIT 且可读、非 PAGE_GUARD、大小合理的区域。"""
        api = self._api
        kernel32 = api["kernel32"]
        ctypes = api["ctypes"]
        MBI = api["MBI"]
        out = []
        address = 0
        mbi = MBI()
        while address < MAX_USER_ADDRESS:
            result = kernel32.VirtualQueryEx(
                self._handle, ctypes.c_void_p(address), ctypes.byref(mbi), ctypes.sizeof(mbi)
            )
            if not result:
                break
            base = int(mbi.BaseAddress)
            size = int(mbi.RegionSize)
            if size <= 0:
                break
            if (
                mbi.State == api["MEM_COMMIT"]
                and (mbi.Protect & 0xFF) in api["READABLE"]
                and not (mbi.Protect & api["PAGE_GUARD"])
                and size <= MAX_REGION_SIZE
            ):
                out.append((base, size))
            next_address = base + size
            if next_address <= address:
                break
            address = next_address
        return out

    def read(self, address: int, size: int) -> Optional[bytes]:
        if size <= 0:
            return b""
        api = self._api
        ctypes = api["ctypes"]
        buf = ctypes.create_string_buffer(size)
        read = ctypes.c_size_t(0)
        ok = api["kernel32"].ReadProcessMemory(
            self._handle,
            ctypes.c_void_p(address),
            buf,
            size,
            ctypes.byref(read),
        )
        if not ok:
            return None
        return buf.raw[: read.value]

    def read_u64(self, address: int) -> Optional[int]:
        data = self.read(address, 8)
        if not data or len(data) != 8:
            return None
        return struct.unpack("<Q", data)[0]


# ---------------------------------------------------------------------------
# 内存遍历工具（可注入假实现，便于单测）
# ---------------------------------------------------------------------------

def iter_region_chunks(
    regions: Iterable,
    read: Callable,
    *,
    chunk_size: int = READ_CHUNK,
    overlap: int = READ_OVERLAP,
):
    """按块读取内存区域，yield (data_base, data)。

    overlap 用于避免跨块边界的匹配漏掉；相邻块有重复数据，调用方自行去重。
    """
    for base, size in regions:
        offset = 0
        tail = b""
        tail_base = base
        while offset < size:
            current = min(chunk_size, size - offset)
            chunk = read(base + offset, current) or b""
            data = tail + chunk
            data_base = tail_base if tail else base + offset
            if data:
                yield data_base, data
            if overlap and data:
                tail = data[-overlap:]
                tail_base = data_base + (len(data) - len(tail))
            else:
                tail = b""
                tail_base = base + offset + current
            offset += current


def find_bytes(regions: Iterable, read: Callable, needle: bytes) -> set:
    """在区域内查找 needle 的全部出现地址。"""
    addresses = set()
    if not needle:
        return addresses
    for data_base, data in iter_region_chunks(regions, read, overlap=max(0, len(needle) - 1)):
        pos = data.find(needle)
        while pos >= 0:
            addresses.add(data_base + pos)
            pos = data.find(needle, pos + 1)
    return addresses


def _probable_key(raw: bytes) -> bool:
    """过滤明显不是 key 的 32 字节（全 0 / 全 ff / 字节种类过少）。"""
    return (
        len(raw) == decrypt.KEY_SZ
        and len(set(raw)) >= 15
        and raw not in (b"\x00" * decrypt.KEY_SZ, b"\xff" * decrypt.KEY_SZ)
    )


def _xor_repeat(data: bytes, mask: bytes) -> bytes:
    return bytes(value ^ mask[index % len(mask)] for index, value in enumerate(data))


def decode_config_cipher_blob(blob: bytes) -> list:
    """解码 Config.Cipher blob 里的候选 (key_hex, salt_hex|None)。

    纯函数，便于单测；不接触进程内存。
    """
    if not blob or len(blob) > CONFIG_BLOB_MAX:
        return []
    decoded = _xor_repeat(blob, CONFIG_CIPHER_XOR_MASK)
    out = []
    seen = set()
    for match in _KEY_LITERAL_RE.finditer(decoded):
        run = match.group(1).decode("ascii").lower()
        starts = [0]
        if len(run) > 96:
            starts.extend(range(0, len(run) - 63, 32))
            starts.append(len(run) - 64)
        for start in dict.fromkeys(starts):
            if start < 0 or start + 64 > len(run):
                continue
            enc_key_hex = run[start: start + 64]
            try:
                enc_key = bytes.fromhex(enc_key_hex)
            except ValueError:
                continue
            if not _probable_key(enc_key):
                continue
            embedded_salt = run[start + 64: start + 96] if start + 96 <= len(run) else None
            item = (enc_key_hex, embedded_salt)
            if item not in seen:
                seen.add(item)
                out.append(item)
    return out


def verify_candidate(
    enc_key_hex: str,
    embedded_salt: Optional[str],
    db_files: Sequence,
    salt_to_dbs: Mapping,
    key_map: dict,
    remaining_salts: set,
) -> int:
    """对候选 key 做 page-1 HMAC 校验，返回命中的 salt 数。"""
    if not remaining_salts:
        return 0
    try:
        enc_key = bytes.fromhex(enc_key_hex)
    except ValueError:
        return 0
    if not _probable_key(enc_key):
        return 0
    targets = [embedded_salt] if embedded_salt in remaining_salts else list(remaining_salts)
    matched = 0
    for salt_hex in targets:
        if salt_hex not in remaining_salts:
            continue
        for item in db_files:
            if item.salt_hex != salt_hex:
                continue
            try:
                page1 = item.page1
            except decrypt.DecryptError:
                continue
            if decrypt.verify_page1_hmac(enc_key, page1):
                key_map[salt_hex] = enc_key_hex
                remaining_salts.discard(salt_hex)
                matched += 1
                break
    return matched


def scan_process_config_cipher(
    pid: int,
    read: Callable,
    regions: Sequence,
    db_files: Sequence,
    salt_to_dbs: Mapping,
    key_map: dict,
    remaining_salts: set,
    stats: dict,
) -> None:
    """在单个进程内存里执行 Config.Cipher 扫描（可注入 read/regions 做单测）。"""
    if not remaining_salts:
        return
    needle = CONFIG_CIPHER_NEEDLE
    needle_len_bytes = struct.pack("<Q", len(needle))
    anchors = find_bytes(regions, read, needle)
    stats["anchor_hits"] = stats.get("anchor_hits", 0) + len(anchors)
    logger.info("PID=%d 找到 Config.Cipher 锚点 %d 处", pid, len(anchors))
    if not anchors:
        return

    seen_config_ptrs = set()
    seen_candidates = set()
    pair_addr_seen = set()
    for data_base, data in iter_region_chunks(regions, read):
        if not remaining_salts:
            break
        pos = data.find(needle_len_bytes)
        while pos >= 0:
            # 找到的是 node+0x18 处的 len（8 字节）；pair 起点 = len 位置 - 8
            pair_addr = data_base + pos - 8
            if pair_addr not in pair_addr_seen:
                pair_addr_seen.add(pair_addr)
                node_base = pair_addr - NODE_PAIR_OFFSET
                node = read(node_base, 0x50)
                if node and len(node) >= 0x40:
                    node_ptr = struct.unpack_from("<Q", node, NODE_PAIR_OFFSET)[0]
                    node_len = struct.unpack_from("<Q", node, NODE_PAIR_OFFSET + 8)[0]
                    if node_ptr in anchors and node_len == len(needle):
                        config_ptr = struct.unpack_from("<Q", node, NODE_CONFIG_PTR_OFFSET)[0]
                        if 0x10000 <= config_ptr < MAX_USER_ADDRESS:
                            stats["config_nodes"] = stats.get("config_nodes", 0) + 1
                            if config_ptr not in seen_config_ptrs:
                                seen_config_ptrs.add(config_ptr)
                                _try_extract_from_config(
                                    read,
                                    config_ptr,
                                    db_files,
                                    salt_to_dbs,
                                    key_map,
                                    remaining_salts,
                                    stats,
                                    seen_candidates,
                                )
            pos = data.find(needle_len_bytes, pos + 1)
    stats["config_ptr_candidates"] = len(seen_config_ptrs)


def _try_extract_from_config(
    read: Callable,
    config_ptr: int,
    db_files: Sequence,
    salt_to_dbs: Mapping,
    key_map: dict,
    remaining_salts: set,
    stats: dict,
    seen_candidates: set,
) -> None:
    """从 config+0x88 的 blob 里解码候选并逐个 HMAC 校验。"""
    obj = read(config_ptr + CONFIG_BLOB_OFFSET, 0x28)
    if not obj or len(obj) < 0x18:
        return
    data_ptr = struct.unpack_from("<Q", obj, 0x8)[0]
    data_len = struct.unpack_from("<Q", obj, 0x10)[0]
    if not (0 < data_len <= CONFIG_BLOB_MAX and 0x10000 <= data_ptr < MAX_USER_ADDRESS):
        return
    blob = read(data_ptr, int(data_len))
    if not blob or len(blob) != data_len:
        return
    for enc_key_hex, embedded_salt in decode_config_cipher_blob(blob):
        item = (enc_key_hex, embedded_salt)
        if item in seen_candidates:
            continue
        seen_candidates.add(item)
        stats["candidates"] = stats.get("candidates", 0) + 1
        matched = verify_candidate(
            enc_key_hex, embedded_salt, db_files, salt_to_dbs, key_map, remaining_salts
        )
        if matched:
            stats["verified_candidates"] = stats.get("verified_candidates", 0) + 1
            stats["matched_salts"] = stats.get("matched_salts", 0) + matched
            logger.debug(
                "PID 内候选 key 通过 HMAC 校验（指纹 %s，覆盖 %d 个库）",
                key_fingerprint(enc_key_hex),
                matched,
            )


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------

def scan_keys(
    db_dir: Optional[str] = None,
    *,
    db_files: Optional[Sequence] = None,
    process_provider: Optional[Callable[[], list]] = None,
    memory_factory: Optional[Callable[[int], object]] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> KeyScanReport:
    """扫描微信进程内存，返回所有通过 page-1 HMAC 校验的库密钥。

    db_files 可传入 decrypt.collect_db_files 的结果以免重复读页；
    process_provider / memory_factory 用于单测注入假实现。
    """
    started = time.time()
    files = list(db_files) if db_files is not None else decrypt.collect_db_files(db_dir)
    if not files:
        raise KeyExtractionError("数据库目录下没有找到可解密的 .db 文件：%s" % (db_dir or ""))
    encrypted = [item for item in files if not item.plaintext and item.salt_hex]
    report = KeyScanReport(db_dir=str(db_dir or ""), total_databases=len(files))
    report.encrypted_databases = len(encrypted)
    if not encrypted:
        raise KeyExtractionError("目录下的库都是明文，无需取 key：%s" % (db_dir or ""))

    salt_to_dbs: dict = {}
    for item in encrypted:
        salt_to_dbs.setdefault(item.salt_hex, []).append(item.rel)
    report.total_salts = len(salt_to_dbs)
    remaining_salts = set(salt_to_dbs.keys())
    key_map: dict = {}

    provider = process_provider or list_wechat_processes
    factory = memory_factory or WindowsProcessMemory
    processes = provider()
    if not processes:
        raise WeChatNotRunningError(
            "未检测到 Weixin.exe / WeChat.exe 进程。取 key 需要：微信正在运行、"
            "且要读取的账号处于已登录状态；请登录微信后重试。"
        )
    stats: dict = {}
    for process in processes:
        if not remaining_salts:
            break
        if progress:
            progress("扫描微信进程 PID=%d（%d MB）" % (process.pid, process.working_set_mb))
        logger.info("扫描 Weixin 进程 PID=%d（%d MB）", process.pid, process.working_set_mb)
        try:
            memory = factory(process.pid)
        except AccessDeniedError as exc:
            report.access_denied_pids.append(process.pid)
            report.warnings.append(str(exc))
            logger.warning(str(exc))
            continue
        with memory:
            regions = memory.regions()
            scan_process_config_cipher(
                process.pid,
                memory.read,
                regions,
                encrypted,
                salt_to_dbs,
                key_map,
                remaining_salts,
                stats,
            )
        report.scanned_processes.append(process)
    report.candidates = stats.get("candidates", 0)
    report.anchor_hits = stats.get("anchor_hits", 0)
    report.config_nodes = stats.get("config_nodes", 0)
    report.matched_salts = stats.get("matched_salts", 0)
    report.elapsed_seconds = time.time() - started

    if not key_map:
        if not report.scanned_processes and report.access_denied_pids:
            raise AccessDeniedError(
                "无法读取微信进程内存（权限不足）。请以与微信相同用户运行本程序；"
                "若微信以管理员身份运行，本程序也需要管理员权限。"
            )
        if report.anchor_hits == 0:
            raise AnchorNotFoundError(
                "在微信进程内存中未找到 WCDB Config.Cipher 锚点（扫描了 %d 个进程）。"
                "常见原因：① 目标账号未登录（内存中没有对应密钥对象）；"
                "② 微信版本变化导致内存布局/锚点失效（参考 docs/wechat-sidecar.md 的版本适配点）。"
                % len(report.scanned_processes)
            )
        if report.candidates == 0:
            raise UnverifiedKeyError(
                "找到 Config.Cipher 对象，但没有解出候选密钥（候选 0 个）。"
                "该微信版本的 blob 布局可能已变化，请参考版本适配点排查。"
            )
        raise UnverifiedKeyError(
            "找到 %d 个候选密钥，但没有任何一个通过 page-1 HMAC 校验。"
            "常见原因：数据库目录不是当前登录账号的（--db-dir 指错了账号）、"
            "微信版本参数已变化、或 token 未完全登录。"
            % report.candidates
        )

    # 把 salt -> key 展开成每个库的相对路径 -> key
    for item in files:
        if item.plaintext or not item.salt_hex:
            continue
        matched_hex = key_map.get(item.salt_hex)
        if matched_hex:
            report.keys[item.rel] = matched_hex
        else:
            report.total_missing.append(item.rel)
    report.matched_salts = len(key_map)
    if report.total_missing:
        report.warnings.append(
            "仍有 %d 个库没取到密钥（可能是其他账号/未登录账号的库）" % len(report.total_missing)
        )
        logger.warning(report.warnings[-1])
    logger.info(
        "取 key 完成：%d/%d 个库，%d 个 salt，候选 %d，耗时 %.1fs",
        len(report.keys),
        len(encrypted),
        len(key_map),
        report.candidates,
        report.elapsed_seconds,
    )
    return report


def extract_keys(db_dir: Optional[str] = None, **kwargs) -> dict:
    """便捷接口：只返回 {相对路径: 64位hex}；一个都没取到会抛 KeyExtractionError。"""
    return scan_keys(db_dir, **kwargs).keys


# ---------------------------------------------------------------------------
# 密钥文件（可选落盘；默认不落盘）
# ---------------------------------------------------------------------------

KEY_FILE_FORMAT = "carlens-wechat-keys-v1"


def save_keys_json(path: str, keys: Mapping[str, str], db_dir: Optional[str] = None) -> str:
    """把密钥写到指定 JSON（默认权限 0600）。密钥是敏感数据，仅限本机保存。"""
    target = os.path.abspath(path)
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    payload = {
        "format": KEY_FILE_FORMAT,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "db_dir": db_dir or "",
        "key_count": len(keys),
        "keys": {str(rel).replace("\\", "/"): str(value).lower() for rel, value in keys.items()},
    }
    with open(target, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def load_keys_json(path: str) -> dict:
    """读取密钥文件；兼容本组件格式与 docs 探针的 all_keys.json 格式。"""
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise KeyExtractionError("密钥文件格式不正确：%s" % path)
    keys_section = data.get("keys") if isinstance(data.get("keys"), dict) else data
    normalized = decrypt.normalize_key_map(keys_section)
    result = {}
    for rel, value in keys_section.items():
        if str(rel).startswith("_"):
            continue
        if isinstance(value, str):
            result[str(rel).replace("\\", "/")] = value.lower()
    if not result:
        # 探针格式：rel -> {"enc_key": hex, ...}
        result = {rel: value for rel, value in normalized.items()}
    if not result:
        raise KeyExtractionError("密钥文件里没有有效密钥：%s" % path)
    return result
