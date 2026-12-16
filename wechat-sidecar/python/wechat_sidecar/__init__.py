# -*- coding: utf-8 -*-
r"""CarLens WeChat sidecar —— 微信 4.x 本地只读解密/解析组件（B 路线，可选高级功能）。

安全边界（重要）：
    * 只读微信数据目录与微信进程内存；不注入、不 hook、不修改微信文件；
    * 明文副本只写系统临时目录，解析后立即删除；
    * 只监听 127.0.0.1，可选 X-CarLens-Token；不联网、不上传任何聊天内容；
    * 日志只输出计数/异常类型，绝不输出消息正文。

模块：
    wcdb_key  只读内存扫描 WCDB Config.Cipher 提取密钥（HMAC 校验）
    decrypt   SQLCipher4 逐页解密（AES-256-CBC + HMAC-SHA512）
    parse     消息/会话/联系人/朋友圈解析
    pipeline  取 key -> 解密 -> 解析 的编排（明文用完即删）
    server    本地 HTTP API（仅 127.0.0.1）
"""
from __future__ import annotations

__version__ = "0.1.0"
__all__ = ["__version__"]
