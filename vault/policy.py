"""保险箱口令策略（V-01）。

为什么不能用登录口令那套 8 位阈值：`vault.header` 自带 salt/ops/mem_mib 与
wrapped_vmk，单文件即可离线验证口令；口令强度直接决定离线猜测的成本。
因此保险箱口令统一要求 ≥12 位且至少 3 类字符。

适用范围：**仅新建 / 重新加密 / 修改密码**。存量库解锁不校验强度（旧弱口令必须
仍能解开）；修改密码时旧口令同样不校验强度。
"""

from __future__ import annotations

import re

MIN_LEN = 12
MIN_CLASSES = 3

_CLASS_PATTERNS = (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]")


def check_vault_password(pw: str | bytes | None) -> str | None:
    """返回错误提示；合规返回 None。bytes 按 utf-8 解码后校验。"""
    if isinstance(pw, (bytes, bytearray)):
        try:
            pw = bytes(pw).decode("utf-8")
        except UnicodeDecodeError:
            return "保险箱密码需为合法的 UTF-8 文本"
    pw = pw or ""
    if len(pw) < MIN_LEN:
        return f"保险箱密码至少 {MIN_LEN} 位"
    classes = sum(bool(re.search(p, pw)) for p in _CLASS_PATTERNS)
    if classes < MIN_CLASSES:
        return "保险箱密码需至少包含 3 类字符（小写/大写/数字/符号）"
    return None
