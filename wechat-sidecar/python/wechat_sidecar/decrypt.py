# -*- coding: utf-8 -*-
r"""SQLCipher4 逐页解密（微信 4.x WCDB 本地库）。

口径（与 docs/wechat-local-probe.md 实测一致）：
    * 每页 4096 字节，保留区 80 字节 = IV(16) + HMAC-SHA512(64)
    * 第 1 页前 16 字节是 salt；第 1 页的 16..4016 是密文（含 SQLite 头）
    * HMAC key = PBKDF2-HMAC-SHA512(enc_key, salt ^ 0x3a, iterations=2, dklen=32)
    * 第 1 页 HMAC 覆盖 page1[16:4032] + LE32(1)；后续页 HMAC 覆盖 page[0:4016] + LE32(pgno)
    * 加密：AES-256-CBC（无 padding），IV 每页随机且存放在页尾保留区

本模块只做"读加密库 -> 写明文副本"：
    * 源库只以 rb 方式打开，绝不写回微信数据目录；
    * 明文只写到调用方指定的目录（组件默认用系统临时目录，解析完即删）；
    * 不联网、不涉及进程注入。

依赖：cryptography（首选）或 pycryptodome（回退），二选一即可。
"""
from __future__ import annotations

import fnmatch
import hashlib
import hmac
import os
import shutil
import struct
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence

PAGE_SZ = 4096
KEY_SZ = 32
SALT_SZ = 16
IV_SZ = 16
HMAC_SZ = 64
RESERVE_SZ = 80  # IV(16) + HMAC(64)
PBKDF2_ITER = 2
SQLITE_HEADER = b"SQLite format 3\x00"


class DecryptError(RuntimeError):
    """解密失败（基类，消息面向最终用户可读）。"""


class InvalidKeyError(DecryptError):
    """page-1 HMAC 校验失败：key 不对 / 不是 SQLCipher4 / 数据库不匹配。"""


class CryptoBackendError(DecryptError):
    """缺少 AES 实现依赖。"""


# ---------------------------------------------------------------------------
# 密码学原语
# ---------------------------------------------------------------------------

_cipher_backend: Optional[str] = None
_cipher_modules: dict = {}


def _load_cipher_backend() -> str:
    """惰性加载 AES-CBC 实现，优先 cryptography，回退 pycryptodome。"""
    global _cipher_backend
    if _cipher_backend:
        return _cipher_backend
    try:
        from cryptography.hazmat.primitives.ciphers import (  # noqa: F401
            Cipher,
            algorithms,
            modes,
        )

        _cipher_modules["cryptography"] = (Cipher, algorithms, modes)
        _cipher_backend = "cryptography"
        return _cipher_backend
    except Exception:
        pass
    try:
        from Crypto.Cipher import AES  # noqa: F401

        _cipher_modules["pycryptodome"] = AES
        _cipher_backend = "pycryptodome"
        return _cipher_backend
    except Exception:
        pass
    raise CryptoBackendError(
        "缺少 AES 依赖：请安装 cryptography（推荐）或 pycryptodome，"
        "例如：python -m pip install -r requirements.txt"
    )


def aes_256_cbc_decrypt(enc_key: bytes, iv: bytes, data: bytes) -> bytes:
    """AES-256-CBC 解密（无 padding，密文长度必须是 16 的倍数）。"""
    if len(enc_key) != KEY_SZ:
        raise ValueError("AES-256 key 必须是 32 字节，当前 %d" % len(enc_key))
    if len(iv) != IV_SZ:
        raise ValueError("AES-CBC IV 必须是 16 字节，当前 %d" % len(iv))
    if len(data) % 16 != 0:
        raise ValueError("AES-CBC 密文长度必须是 16 的倍数，当前 %d" % len(data))
    backend = _load_cipher_backend()
    if backend == "cryptography":
        Cipher, algorithms, modes = _cipher_modules["cryptography"]
        decryptor = Cipher(algorithms.AES(enc_key), modes.CBC(iv)).decryptor()
        return decryptor.update(data) + decryptor.finalize()
    AES = _cipher_modules["pycryptodome"]
    return AES.new(enc_key, AES.MODE_CBC, iv).decrypt(data)


def derive_mac_key(enc_key: bytes, salt: bytes) -> bytes:
    """SQLCipher4 的 HMAC key：mac_salt = salt xor 0x3a，PBKDF2-SHA512 2 轮。"""
    if len(salt) != SALT_SZ:
        raise ValueError("salt 必须是 16 字节，当前 %d" % len(salt))
    mac_salt = bytes(b ^ 0x3A for b in salt)
    return hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, PBKDF2_ITER, dklen=KEY_SZ)


def compute_page_hmac(enc_key: bytes, salt: bytes, page: bytes, pgno: int) -> bytes:
    """计算第 pgno 页的 HMAC-SHA512 期望值（salt 一律取第 1 页的 salt）。"""
    mac_key = derive_mac_key(enc_key, salt)
    if pgno == 1:
        covered = page[SALT_SZ: PAGE_SZ - RESERVE_SZ + IV_SZ]
    else:
        covered = page[: PAGE_SZ - RESERVE_SZ + IV_SZ]
    h = hmac.new(mac_key, covered, hashlib.sha512)
    h.update(struct.pack("<I", pgno))
    return h.digest()


def page_hmac(enc_key: bytes, page1: bytes) -> bytes:
    """计算第 1 页的 HMAC-SHA512 期望值（便于单测/诊断）。"""
    return compute_page_hmac(enc_key, page1[:SALT_SZ], page1, 1)


def verify_page_hmac(enc_key: bytes, salt: bytes, page: bytes, pgno: int) -> bool:
    """校验任意一页的 HMAC（数据完整性；不匹配说明 key/参数/数据有误）。"""
    try:
        if len(enc_key) != KEY_SZ or len(page) < PAGE_SZ or len(salt) != SALT_SZ:
            return False
        stored = page[PAGE_SZ - HMAC_SZ: PAGE_SZ]
        return hmac.compare_digest(compute_page_hmac(enc_key, salt, page, pgno), stored)
    except Exception:
        return False


def verify_page1_hmac(enc_key: bytes, page1: bytes) -> bool:
    """唯一可信的 key 判定：page-1 HMAC 是否匹配。任何异常一律返回 False。"""
    try:
        if len(enc_key) != KEY_SZ or len(page1) < PAGE_SZ:
            return False
        return verify_page_hmac(enc_key, page1[:SALT_SZ], page1, 1)
    except Exception:
        return False


def is_plaintext_sqlite(page1: bytes) -> bool:
    """判断页首是否是未加密的 SQLite 头（少数本地库可能是明文）。"""
    return len(page1) >= len(SQLITE_HEADER) and page1[: len(SQLITE_HEADER)] == SQLITE_HEADER


# ---------------------------------------------------------------------------
# 页 / 库解密
# ---------------------------------------------------------------------------

def decrypt_page(enc_key: bytes, page_data: bytes, pgno: int) -> bytes:
    """解密单页，返回 4096 字节（保留区写 0，SQLite 不再需要它）。"""
    if len(page_data) < PAGE_SZ:
        raise DecryptError("页数据不足 %d 字节（pgno=%d）" % (PAGE_SZ, pgno))
    page = page_data[:PAGE_SZ]
    iv = page[PAGE_SZ - RESERVE_SZ: PAGE_SZ - RESERVE_SZ + IV_SZ]
    if pgno == 1:
        encrypted = page[SALT_SZ: PAGE_SZ - RESERVE_SZ]
        plain = aes_256_cbc_decrypt(enc_key, iv, encrypted)
        return SQLITE_HEADER + plain + b"\x00" * RESERVE_SZ
    encrypted = page[: PAGE_SZ - RESERVE_SZ]
    plain = aes_256_cbc_decrypt(enc_key, iv, encrypted)
    return plain + b"\x00" * RESERVE_SZ


def read_page1(path: os.PathLike) -> bytes:
    with open(path, "rb") as f:
        return f.read(PAGE_SZ)


def decrypt_database(
    src: os.PathLike,
    dst: os.PathLike,
    enc_key: bytes,
    *,
    verify: bool = True,
    verify_pages: bool = False,
    progress: Optional[Callable[[int, int], None]] = None,
) -> int:
    """解密单个库到 dst，返回页数。先校验 page-1 HMAC 再解密（verify=False 仅内部测试用）。"""
    src = Path(src)
    dst = Path(dst)
    size = src.stat().st_size
    if size < PAGE_SZ:
        raise DecryptError("数据库文件过小（%d 字节）：%s" % (size, src.name))
    page1 = read_page1(src)
    if verify and not verify_page1_hmac(enc_key, page1):
        raise InvalidKeyError(
            "page-1 HMAC 校验失败（key 与数据库不匹配）：%s；"
            "请确认取到的是该账号/该库的密钥，且微信版本仍为 SQLCipher4 参数" % src.name
        )
    salt = page1[:SALT_SZ]
    total_pages = (size + PAGE_SZ - 1) // PAGE_SZ
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            pgno = 0
            while True:
                block = fin.read(PAGE_SZ * 64)
                if not block:
                    break
                for off in range(0, len(block), PAGE_SZ):
                    chunk = block[off: off + PAGE_SZ]
                    if not chunk:
                        break
                    pgno += 1
                    if len(chunk) < PAGE_SZ:
                        chunk = chunk + b"\x00" * (PAGE_SZ - len(chunk))
                    if verify_pages and pgno > 1 and not verify_page_hmac(enc_key, salt, chunk, pgno):
                        raise InvalidKeyError(
                            "第 %d 页 HMAC 校验失败（数据损坏或 SQLCipher 参数不符）：%s"
                            % (pgno, src.name)
                        )
                    fout.write(decrypt_page(enc_key, chunk, pgno))
                    if progress and (pgno == 1 or pgno % 5000 == 0):
                        progress(pgno, total_pages)
            fout.flush()
            os.fsync(fout.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    if pgno != total_pages:
        # 文件大小不是 4096 的整数倍时按补零处理，这里仅提示不一致
        pass
    return total_pages


# ---------------------------------------------------------------------------
# 库清单 / 选择
# ---------------------------------------------------------------------------

@dataclass
class DbFile:
    """一个待解密的 .db（相对 db_storage 的 posix 路径）。"""

    rel: str
    path: str
    size: int
    salt_hex: Optional[str] = None
    plaintext: bool = False
    _page1: Optional[bytes] = field(default=None, repr=False)

    @property
    def page1(self) -> bytes:
        if self._page1 is None:
            page1 = read_page1(self.path)
            if len(page1) < PAGE_SZ:
                raise DecryptError("数据库文件不足一页：%s" % self.rel)
            self._page1 = page1
        return self._page1

    @property
    def display_name(self) -> str:
        return self.rel


SKIP_DIR_NAMES = {"$recycle.bin", "system volume information"}


def iter_db_paths(db_dir: os.PathLike) -> Iterable[tuple[str, str, int]]:
    """遍历 db_storage 下的 .db 文件，产出 (posix 相对路径, 绝对路径, 大小)。"""
    root = Path(db_dir)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIR_NAMES]
        for name in sorted(filenames):
            low = name.lower()
            if not low.endswith(".db"):
                continue
            if low.endswith("-wal") or low.endswith("-shm"):
                continue
            path = os.path.join(dirpath, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            rel = os.path.relpath(path, root).replace("\\", "/")
            yield rel, path, size


def collect_db_files(db_dir: os.PathLike, *, min_size: int = PAGE_SZ) -> list:
    """收集可解密库，并预读第 1 页（salt 用于取 key / HMAC 校验）。"""
    out: list = []
    for rel, path, size in sorted(iter_db_paths(db_dir), key=lambda x: x[0]):
        if size < min_size:
            continue
        item = DbFile(rel=rel, path=path, size=size)
        page1 = read_page1(path)
        item._page1 = page1
        if is_plaintext_sqlite(page1):
            item.plaintext = True
        else:
            item.salt_hex = page1[:SALT_SZ].hex()
        out.append(item)
    return out


def select_db_files(db_files: Sequence[DbFile], only: Optional[Sequence[str]]) -> list:
    """按 glob/精确相对路径筛选要解密的库；only 为空表示全部。"""
    if not only:
        return list(db_files)
    patterns = [str(p).replace("\\", "/").strip().lower() for p in only if str(p).strip()]
    picked = []
    for item in db_files:
        rel = item.rel.lower()
        if any(rel == p or fnmatch.fnmatchcase(rel, p) for p in patterns):
            picked.append(item)
    return picked


def normalize_key_map(keys: Mapping[str, str]) -> dict:
    """规范化 {相对路径: 64位hex}，同时兼容 {相对路径: {enc_key: ...}}（探针格式）。"""
    out: dict = {}
    for key, value in (keys or {}).items():
        if str(key).startswith("_"):
            continue
        if isinstance(value, Mapping):
            value = value.get("enc_key")
        if not value or not isinstance(value, str):
            continue
        rel = str(key).replace("\\", "/")
        out[rel.lower()] = value.lower()
    return out


def lookup_key(keys: Mapping[str, str], rel: str) -> Optional[bytes]:
    """按相对路径（大小写不敏感，必要时退化为唯一文件名）找 key。"""
    norm = normalize_key_map(keys)
    rel_norm = str(rel).replace("\\", "/").lower()
    hex_key = norm.get(rel_norm)
    if hex_key is None:
        tail = rel_norm.rsplit("/", 1)[-1]
        matches = [(k, v) for k, v in norm.items() if k.rsplit("/", 1)[-1] == tail]
        if len(matches) == 1:
            hex_key = matches[0][1]
    if not hex_key:
        return None
    try:
        raw = bytes.fromhex(hex_key)
    except ValueError:
        raise InvalidKeyError("密钥不是合法 hex：%s" % rel)
    if len(raw) != KEY_SZ:
        raise InvalidKeyError("密钥长度应为 32 字节（64 hex）：%s" % rel)
    return raw


# ---------------------------------------------------------------------------
# 批量解密
# ---------------------------------------------------------------------------

@dataclass
class DecryptStats:
    out_dir: str
    requested: int = 0
    decrypted: int = 0
    plaintext: int = 0
    skipped_missing_key: list = field(default_factory=list)
    failed: list = field(default_factory=list)  # [(rel, reason)]
    total_bytes: int = 0
    files: list = field(default_factory=list)  # [{rel, status, pages, bytes}]

    @property
    def ok(self) -> bool:
        return not self.failed

    def to_dict(self) -> dict:
        return {
            "out_dir": self.out_dir,
            "requested": self.requested,
            "decrypted": self.decrypted,
            "plaintext": self.plaintext,
            "skipped_missing_key": list(self.skipped_missing_key),
            "failed": [{"db": rel, "reason": reason} for rel, reason in self.failed],
            "total_bytes": self.total_bytes,
            "files": list(self.files),
        }


def decrypt_databases(
    db_dir: os.PathLike,
    out_dir: os.PathLike,
    keys: Mapping[str, str],
    *,
    only: Optional[Sequence[str]] = None,
    db_files: Optional[Sequence[DbFile]] = None,
    progress: Optional[Callable[[str, str, Optional[float]], None]] = None,
) -> DecryptStats:
    """把 db_dir 中选中的库解密到 out_dir（保持相对目录结构）。

    * 明文库直接复制（极少见，但存在）；
    * 无 key 的库记入 skipped_missing_key，不抛异常（由上层判断严重性）；
    * 单个库失败不中断其他库，原因写入 stats.failed。
    """
    db_root = Path(db_dir)
    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    files = list(db_files) if db_files is not None else collect_db_files(db_root)
    selected = select_db_files(files, only)
    stats = DecryptStats(out_dir=str(out_root))
    stats.requested = len(selected)
    total = len(selected)
    for index, item in enumerate(selected, 1):
        dst = out_root / item.rel
        if progress:
            progress(item.rel, "start", index / total if total else None)
        try:
            if item.plaintext:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item.path, dst)
                stats.plaintext += 1
                stats.files.append({"db": item.rel, "status": "plaintext", "bytes": item.size})
            else:
                raw_key = lookup_key(keys, item.rel)
                if raw_key is None:
                    stats.skipped_missing_key.append(item.rel)
                    stats.files.append({"db": item.rel, "status": "skipped_no_key", "bytes": item.size})
                    continue
                pages = decrypt_database(item.path, dst, raw_key)
                stats.decrypted += 1
                stats.total_bytes += item.size
                stats.files.append(
                    {"db": item.rel, "status": "decrypted", "pages": pages, "bytes": item.size}
                )
                if progress:
                    progress(item.rel, "ok", index / total if total else None)
        except DecryptError as exc:
            stats.failed.append((item.rel, str(exc)))
            stats.files.append({"db": item.rel, "status": "failed", "reason": str(exc)})
        except OSError as exc:
            stats.failed.append((item.rel, "文件读写失败：%s" % exc))
            stats.files.append({"db": item.rel, "status": "failed", "reason": str(exc)})
        except Exception as exc:  # 防御：单个库异常不应炸掉整批
            stats.failed.append((item.rel, "%s: %s" % (type(exc).__name__, exc)))
            stats.files.append({"db": item.rel, "status": "failed", "reason": str(exc)})
    return stats


def make_temp_output_dir(prefix: str = "carlens_wechat_") -> str:
    """创建仅当前用户可访问的临时目录（Windows 上 ACL 由系统临时目录保证）。"""
    path = tempfile.mkdtemp(prefix=prefix)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def remove_temp_output_dir(path: Optional[str], retries: int = 3) -> bool:
    """删除明文临时副本；返回是否已删除。

    Windows 上 sqlite/杀软可能短时间占用文件，重试几次再判断，避免把
    "删除失败" 静默吞掉（明文副本必须清理）。
    """
    if not path:
        return False
    for attempt in range(max(1, retries)):
        try:
            shutil.rmtree(path, ignore_errors=False)
        except OSError:
            pass
        if not os.path.exists(path):
            return True
        if attempt + 1 < retries:
            time.sleep(0.15 * (attempt + 1))
    return not os.path.exists(path)


def safe_cleanup(path: Optional[str]) -> bool:
    """尽力清理临时明文目录，绝不因清理失败而抛错；返回是否已删除。"""
    try:
        return remove_temp_output_dir(path)
    except Exception:
        return False
