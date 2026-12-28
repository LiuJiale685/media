"""文本格式化小工具（与 web/app-common.js 的展示口径保持一致）。"""

from __future__ import annotations

KIND_LABEL = {
    "photo": "图片", "video": "视频", "animation": "动图", "sticker": "贴纸",
    "audio": "音频", "voice": "语音", "document": "文件", "text": "文本",
}


def kind_label(kind: str | None) -> str:
    return KIND_LABEL.get(kind or "", kind or "")


def fmt_size(n) -> str:
    if n is None:
        return "—"
    units = ["B", "KB", "MB", "GB", "TB"]
    v, i = float(n), 0
    while v >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    return f"{v:.0f}{units[i]}" if i == 0 else f"{v:.1f}{units[i]}"


def fmt_duration(seconds) -> str:
    sec = max(0, int(seconds or 0))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def elide(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1] + "…"
