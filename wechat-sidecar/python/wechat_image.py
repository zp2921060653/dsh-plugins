# -*- coding: utf-8 -*-
"""Decrypt and locate local WeChat images for the DSH plugin.

WeChat 4.x image files use several formats:

* legacy single-byte XOR;
* V1: ``07 08 56 31 08 07`` with a fixed AES-128 key and XOR tail;
* V2: ``07 08 56 32 08 07`` with an AES-128 key held in WeChat process memory
  while images are viewed.

Only decrypted image bytes are written under the plugin image directory.  The
image AES key is kept in worker memory and is never logged or persisted.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

try:
    from Crypto.Cipher import AES as _CryptoAES
    from Crypto.Util import Padding as _CryptoPadding
    _BACKEND = "pycryptodome"
except Exception:
    _CryptoAES = None
    _CryptoPadding = None
    _BACKEND = None

if _BACKEND is None:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher as _Cipher
        from cryptography.hazmat.primitives.ciphers import algorithms as _algorithms
        from cryptography.hazmat.primitives.ciphers import modes as _modes
        _BACKEND = "cryptography"
    except Exception:
        _Cipher = None
        _algorithms = None
        _modes = None

V1_MAGIC = b"\x07\x08V1\x08\x07"
V2_MAGIC = b"\x07\x08V2\x08\x07"
V1_AES_KEY = b"cfcd208495d565ef"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

IMAGE_FORMATS = {
    "jpeg": ("jpg", "image/jpeg"),
    "png": ("png", "image/png"),
    "gif": ("gif", "image/gif"),
    "webp": ("webp", "image/webp"),
    "hevc": ("hevc", "image/hevc"),
}

_KEY_PREFIXES = (
    b"\xff\xd8\xff",
    PNG_SIGNATURE,
    b"GIF87a",
    b"GIF89a",
    b"RIFF",
    b"wxgf",
)
_RE_ALNUM_32 = re.compile(rb"(?<![A-Za-z0-9])[A-Za-z0-9]{32}(?![A-Za-z0-9])")
_RE_ALNUM_16 = re.compile(rb"(?<![A-Za-z0-9])[A-Za-z0-9]{16}(?![A-Za-z0-9])")


class ImageError(RuntimeError):
    pass


class ImageFFmpegMissing(ImageError):
    pass


def _require_backend() -> None:
    if _BACKEND is None:
        raise ImageError(
            "缺少图片解密依赖：请安装 cryptography 或 pycryptodome"
        )


def _unpad_pkcs7(data: bytes, block_size: int = 16) -> bytes:
    if not data:
        raise ValueError("empty padded data")
    pad = data[-1]
    if pad < 1 or pad > block_size:
        raise ValueError("invalid PKCS7 padding")
    if data[-pad:] != bytes([pad]) * pad:
        raise ValueError("invalid PKCS7 padding bytes")
    return data[:-pad]


def _aes_ecb_block(key: bytes, block: bytes) -> bytes:
    _require_backend()
    if len(key) < 16:
        raise ValueError("AES key must be at least 16 bytes")
    if _BACKEND == "pycryptodome":
        return _CryptoAES.new(key[:16], _CryptoAES.MODE_ECB).decrypt(block)
    decryptor = _Cipher(_algorithms.AES(key[:16]), _modes.ECB()).decryptor()
    return decryptor.update(block) + decryptor.finalize()


def _aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    if _BACKEND == "pycryptodome":
        padded = _CryptoAES.new(key[:16], _CryptoAES.MODE_ECB).decrypt(data)
        return _CryptoPadding.unpad(padded, 16)
    decryptor = _Cipher(_algorithms.AES(key[:16]), _modes.ECB()).decryptor()
    padded = decryptor.update(data) + decryptor.finalize()
    return _unpad_pkcs7(padded)


def _key_opens_image(key: bytes, ciphertext: bytes) -> Optional[str]:
    try:
        block = _aes_ecb_block(key, ciphertext)
    except Exception:
        return None
    for prefix in _KEY_PREFIXES:
        if block.startswith(prefix):
            return "image"
    return None


def key_is_valid(key: bytes, ciphertext: bytes) -> bool:
    return bool(key) and _key_opens_image(key, ciphertext) is not None


def detect_format(data: bytes):
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg", IMAGE_FORMATS["jpeg"]
    if data[:8] == PNG_SIGNATURE:
        return "png", IMAGE_FORMATS["png"]
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", IMAGE_FORMATS["gif"]
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", IMAGE_FORMATS["webp"]
    if data[:4] == b"wxgf":
        return "hevc", IMAGE_FORMATS["hevc"]
    return None, None


def is_v2(data: bytes) -> bool:
    return data[:6] == V2_MAGIC


def is_encrypted(data: bytes) -> bool:
    return data[:6] in (V1_MAGIC, V2_MAGIC)


def v2_ciphertext(data: bytes) -> Optional[bytes]:
    if not is_v2(data) or len(data) < 31:
        return None
    return data[15:31]


def _derive_xor_key(data: bytes, fmt: Optional[str]) -> int:
    if fmt == "jpeg" and len(data) >= 2:
        key = data[-2] ^ 0xFF
        if (data[-1] ^ key) == 0xD9:
            return key
    elif fmt == "png" and len(data) >= 2:
        key = data[-2] ^ 0x60
        if (data[-1] ^ key) == 0x82:
            return key
    elif fmt == "gif" and data:
        return data[-1] ^ 0x3B
    return 0x88


def _decrypt_v2(data: bytes, aes_key: Optional[bytes]):
    if len(data) < 15:
        raise ImageError("图片文件太短，无法解析 V2 头")
    signature = data[:6]
    aes_size, xor_size = struct.unpack_from("<LL", data, 6)
    aligned_aes_size = aes_size - ~(~aes_size % 16)
    if aligned_aes_size < 0 or 15 + aligned_aes_size > len(data):
        raise ImageError("图片 V2 头中的长度超出文件范围")
    if xor_size < 0 or xor_size > len(data) - (15 + aligned_aes_size):
        raise ImageError("图片 V2 头中的 XOR 长度超出文件范围")
    key = V1_AES_KEY if signature == V1_MAGIC else aes_key
    if not key:
        raise ImageError("V2 图片需要 WeChat 进程内存里的 AES 密钥")
    try:
        dec_aes = _aes_ecb_decrypt(key, data[15:15 + aligned_aes_size])
    except Exception as exc:
        raise ImageError("图片 AES 解密失败：%s" % exc) from exc

    raw_end = len(data) - xor_size
    raw_data = data[15 + aligned_aes_size:raw_end] if raw_end >= 15 + aligned_aes_size else b""
    fmt_guess, _media = detect_format(dec_aes)
    xor_key = _derive_xor_key(data, fmt_guess)
    xor_data = data[raw_end:] if xor_size else b""
    dec_xor = bytes(byte ^ xor_key for byte in xor_data)
    plain = dec_aes + raw_data + dec_xor
    fmt, media = detect_format(plain)
    if not fmt:
        raise ImageError("解密结果不是受支持的图片格式")
    return plain, fmt, media


def _detect_legacy_xor_key(data: bytes) -> Optional[int]:
    if len(data) < 4:
        return None
    if data[:4] == b"RIFF" or data[:3] == b"\xff\xd8\xff" or data[:8] == PNG_SIGNATURE:
        # Looks like a plaintext image already.
        return 0
    for prefix in (b"\xff\xd8\xff", PNG_SIGNATURE, b"GIF87a", b"GIF89a", b"RIFF", b"BM"):
        key = data[0] ^ prefix[0]
        if all((data[i] ^ key) == prefix[i] for i in range(len(prefix))):
            return key
    return None


def decrypt_image(data: bytes, aes_key: Optional[bytes] = None):
    """Return (plaintext, format, (extension, media_type))."""
    _require_backend()
    if is_encrypted(data):
        return _decrypt_v2(data, aes_key)
    key = _detect_legacy_xor_key(data)
    if key is None:
        raise ImageError("无法识别图片加密格式或旧版 XOR 密钥")
    plain = data if key == 0 else bytes(byte ^ key for byte in data)
    fmt, media = detect_format(plain)
    if not fmt:
        raise ImageError("解密结果不是受支持的图片格式")
    return plain, fmt, media


def _ffmpeg_executable() -> Optional[str]:
    try:
        import imageio_ffmpeg  # type: ignore
        candidate = imageio_ffmpeg.get_ffmpeg_exe()
        if candidate and Path(candidate).is_file():
            return candidate
    except Exception:
        pass
    candidate = shutil.which("ffmpeg")
    if candidate:
        return candidate
    return None


def decode_wxgf_to_jpeg(data: bytes) -> bytes:
    """Decode the first frame of a WeChat wxgf/H.265 image to JPEG.

    The wxgf container carries an Annex-B HEVC stream.  ffmpeg is used only for
    local conversion; the HEVC temp file is created in an owned temp directory
    and removed immediately afterwards.
    """
    exe = _ffmpeg_executable()
    if not exe:
        raise ImageFFmpegMissing(
            "解码微信 wxgf/HEVC 图片需要 ffmpeg：请安装 imageio-ffmpeg，"
            "或把 ffmpeg 加入 PATH 后重载插件"
        )
    if data[:4] != b"wxgf":
        raise ImageError("wxgf 图片头不正确")
    start = data.find(b"\x00\x00\x00\x01\x40\x01")
    if start < 0:
        start = data.find(b"\x00\x00\x00\x01")
    if start < 0:
        raise ImageError("wxgf 图片里没有找到 HEVC VPS/NAL 起始码")
    hevc_stream = data[start:]
    creationflags = 0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    temp_dir = tempfile.mkdtemp(prefix="carlens_wechat_img_")
    try:
        source = Path(temp_dir) / "frame.hevc"
        target_pattern = Path(temp_dir) / "frame-%02d.jpg"
        source.write_bytes(hevc_stream)
        completed = subprocess.run(
            [
                exe,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "hevc",
                "-i",
                str(source),
                "-frames:v",
                "10",
                "-q:v",
                "2",
                str(target_pattern),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=35,
            creationflags=creationflags,
        )
        targets = sorted(Path(temp_dir).glob("frame-*.jpg"))
        if completed.returncode != 0 or not targets:
            detail = (completed.stderr or "").strip().splitlines()
            raise ImageError(
                "ffmpeg 解码 wxgf 失败%s"
                % (("：" + detail[-1]) if detail else "")
            )
        # Some wxgf still images start with a blank frame and carry the real
        # picture in a following frame; choose the largest rendered frame.
        target = max(targets, key=lambda item: item.stat().st_size)
        result = target.read_bytes()
        if result[:3] != b"\xff\xd8\xff":
            raise ImageError("ffmpeg 解码 wxgf 后没有产生 JPEG")
        return result
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _rw_regions(handle, api):
    ctypes = api["ctypes"]
    kernel32 = api["kernel32"]
    mbi_type = api["MBI"]
    out = []
    address = 0
    mbi = mbi_type()
    while address < 0x7FFFFFFFFFFF:
        if not kernel32.VirtualQueryEx(
            handle, ctypes.c_void_p(address), ctypes.byref(mbi), ctypes.sizeof(mbi)
        ):
            break
        base = int(mbi.BaseAddress)
        size = int(mbi.RegionSize)
        if size <= 0:
            break
        protect = mbi.Protect & 0xFF
        if (
            mbi.State == api["MEM_COMMIT"]
            and not (mbi.Protect & api["PAGE_GUARD"])
            and protect in (0x04, 0x08, 0x40, 0x80)
            and size <= 50 * 1024 * 1024
        ):
            out.append((base, size))
        nxt = base + size
        if nxt <= address:
            break
        address = nxt
    return out


def _scan_key_in_regions(
    handle,
    api,
    regions,
    ciphertext: bytes,
    deadline: float,
) -> Optional[bytes]:
    ctypes = api["ctypes"]
    kernel32 = api["kernel32"]
    chunk_size = 4 * 1024 * 1024
    for base, size in regions:
        if time.time() >= deadline:
            return None
        offset = 0
        tail = b""
        while offset < size:
            if time.time() >= deadline:
                return None
            current = min(chunk_size, size - offset)
            buffer = ctypes.create_string_buffer(current)
            read = ctypes.c_size_t(0)
            ok = kernel32.ReadProcessMemory(
                handle,
                ctypes.c_void_p(base + offset),
                buffer,
                current,
                ctypes.byref(read),
            )
            if not ok:
                break
            chunk = buffer.raw[:read.value]
            if not chunk:
                break
            data = tail + chunk
            for match in _RE_ALNUM_32.finditer(data):
                if _key_opens_image(match.group()[:16], ciphertext):
                    return match.group()[:16]
            for match in _RE_ALNUM_16.finditer(data):
                candidate = match.group()
                if _key_opens_image(candidate, ciphertext):
                    return candidate
            tail = data[-64:]
            offset += current
    return None


def find_image_aes_key(ciphertext: bytes, timeout_seconds: float = 75.0) -> Optional[bytes]:
    """Scan the running WeChat processes for the V2 image AES key.

    The key only exists in memory while WeChat has image viewing state loaded;
    a missing key is reported to the caller with a retry hint.
    """
    from wechat_sidecar import wcdb_key

    if not ciphertext:
        return None
    try:
        processes = wcdb_key.list_wechat_processes()
    except Exception:
        return None
    api = wcdb_key._init_windows_api()
    deadline = time.time() + max(5.0, timeout_seconds)
    for process in processes:
        if time.time() >= deadline:
            break
        handle = api["kernel32"].OpenProcess(
            api["PROCESS_VM_READ"] | api["PROCESS_QUERY_INFORMATION"],
            False,
            process.pid,
        )
        if not handle:
            continue
        try:
            regions = _rw_regions(handle, api)
            key = _scan_key_in_regions(handle, api, regions, ciphertext, deadline)
            if key:
                return key
        finally:
            api["kernel32"].CloseHandle(handle)
    return None


def _safe_component(value: object) -> str:
    text = re.sub(r"[^A-Za-z0-9_.@-]+", "_", str(value or "")).strip("._")
    return (text or "x")[:120]


def find_record_cache_file(
    account_root,
    chat_username: str,
    message_id: int,
    item_index: int,
) -> Optional[Path]:
    chat_hash = hashlib.md5(chat_username.encode("utf-8", "replace")).hexdigest()
    cache_root = Path(account_root) / "cache"
    if not cache_root.is_dir():
        return None
    index0 = str(max(0, int(item_index) - 1))
    matches = []
    for month in cache_root.iterdir():
        rec_root = month / "Message" / chat_hash / "RecTmp"
        if not rec_root.is_dir():
            continue
        for folder in rec_root.glob("%d_*" % int(message_id)):
            for file_path in folder.rglob("%s_b*" % index0):
                if file_path.is_file():
                    matches.append(file_path)
    if not matches:
        return None
    return max(matches, key=lambda item: item.stat().st_mtime)


def find_message_image_file(
    account_root,
    chat_username: str,
    file_md5: str,
) -> Optional[Path]:
    if not file_md5:
        return None
    chat_hash = hashlib.md5(chat_username.encode("utf-8", "replace")).hexdigest()
    attach_root = Path(account_root) / "msg" / "attach" / chat_hash
    if not attach_root.is_dir():
        return None
    candidates = []
    for month in attach_root.iterdir():
        img_dir = month / "Img"
        if img_dir.is_dir():
            candidates.extend(img_dir.glob(file_md5 + "*.dat"))
    if not candidates:
        return None
    for suffix in ("_h.dat", ".dat"):
        for file_path in candidates:
            if file_path.name == file_md5 + suffix:
                return file_path
    for file_path in candidates:
        if not file_path.name.endswith(("_t.dat", "_h.dat")):
            return file_path
    return candidates[0]


def save_image(
    image_dir,
    account_id: str,
    chat_username: str,
    message_id: int,
    item_index: Optional[int],
    extension: str,
    data: bytes,
) -> Path:
    base = Path(image_dir) / _safe_component(account_id) / _safe_component(chat_username)
    if item_index is None:
        target = base / ("%d.%s" % (int(message_id), extension))
    else:
        target = base / str(int(message_id)) / ("item-%d.%s" % (int(item_index), extension))
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, target)
    return target
