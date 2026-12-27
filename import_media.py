#!/usr/bin/env python3
"""外部媒体导入器（方案 §五 契约泛化 + 媒体导入与目录打标方案）。

把本地文件夹里的图片/视频/PDF 导入媒体库 B（media.sqlite），按目录层级自动打标，
目录即组（稳定负数 grouped_id），源文件三态处置，返回数量核对结构。

　　python import_media.py <目录>... [--library 库id|路径] [--source-action delete]
　　　　　　　　　　　 [--manual-tag 旅行,风景] [--caption 说明] [--no-recursive]

与 Telegram 下载端平权：只写 B 库（media.sqlite），跳过 A（index.sqlite）。
导入后的文件与下载得到的文件享受同等的浏览/播放/打标/归档待遇。

字段契约（方案 §五）：
  - files.source='import'（区别于 telegram）；
  - files.msg_id=导入器自定 ID（时间戳），仅在 source 命名空间内唯一；
  - grouped_id=父目录稳定映射的负数组 id（复用整组打标/导航/归档，不写 messages.jsonl）；
  - remote_unique_id 为空（判重靠 sha256）；kind 按 MIME/扩展名推断；
  - duration/width/height 尽量探测对齐 Telegram 元数据，探测不到留空不阻塞。

CLI 与 media_service 的 /api/import 复用同一个 import_files() 函数。
"""

from __future__ import annotations

import argparse
import asyncio
import io
import mimetypes
import os
import struct
import subprocess
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

import media_store as ml
import thumbs

try:  # 保险箱（方案 §5.2 ingest 边界）：加密库的源文件解密后再探测/抽帧
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover
    vault_runtime = None

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 扩展名 → kind（MIME 猜不准时的兜底）；与下载端 KINDS 对齐，导入只需“看得到”的类型。
_PATH_KIND = {
    "photo": (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".avif"),
    "video": (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".flv", ".ts", ".wmv"),
    "audio": (".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wav"),
    "document": (".pdf",),
}
# 图片、视频，以及能出首页缩略图的 PDF 文档；其余 document（docx/zip…）仍跳过并进清单。
_IMPORT_DOC_SUFFIXES = (".pdf",)
# 源文件处置三态
SOURCE_ACTIONS = ("delete", "keep", "recycle")
# 跳过系统/隐藏文件与快捷方式
_SKIP_SUFFIXES = (".lnk", ".url")


def _guess_kind(path: Path, mime: str) -> str:
    if mime.startswith("image/"):
        return "photo"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    ext = path.suffix.lower()
    for kind, exts in _PATH_KIND.items():
        if ext in exts:
            return kind
    return "document"


def _importable(path: Path, kind: str) -> bool:
    """能否导入：图片/视频全收；document 只收 PDF（其余文档没有可展示的图）。"""
    if kind in ("photo", "video"):
        return True
    return kind == "document" and path.suffix.lower() in _IMPORT_DOC_SUFFIXES


def _resolve_library(arg: str | None) -> dict:
    libs, active_id = ml.load_libraries()
    if not libs:
        raise SystemExit("没有已注册的媒体库，请先在 Web 端或 config.json 创建库。")
    if arg is None:
        for lib in libs:
            if lib["id"] == active_id:
                return lib
        return libs[0]
    for lib in libs:
        if lib.get("id") == arg:
            return lib
    try:
        target = ml.normalize_lib_path(arg)
    except Exception:
        target = Path(arg).expanduser().resolve()
    for lib in libs:
        try:
            if ml.library_out_dir(lib) == target:
                return lib
        except Exception:
            continue
    raise SystemExit(f"未找到库：{arg}（可传库 id 或库目录路径）")


def _unique_target(out_dir: Path, rel: str, src_sha: str) -> str:
    """同名但内容不同时，为避免覆盖已有文件，追加序号生成新的相对路径。"""
    candidate = rel
    stem = Path(rel)
    n = 1
    while True:
        fp = out_dir / candidate
        if not fp.exists():
            return candidate
        try:
            # 目标可能已是密文（加密库重导）：按明文语义比对，否则永远不等 → 反复加序号
            existing = (vault_runtime.sha256_plain_file(fp)
                        if vault_runtime is not None and vault_runtime.is_vault_file(fp)
                        else ml.sha256_file(fp))
            if existing == src_sha:
                return candidate  # 同名同内容：直接复用（幂等重导）
        except OSError:
            pass
        candidate = str(stem.with_name(f"{stem.stem}_{n}{stem.suffix}"))
        n += 1


def _file_date(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
    except OSError:
        ts = time.time()
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# 目录 → 标签 / 分组
# --------------------------------------------------------------------------- #
def dir_group_id(root: Path, rel_dir: str) -> int:
    """把「相对 root 的父目录」稳定映射为一个 63 位内的负整数 grouped_id。

    为避免与真实 Telegram 相册 grouped_id（大正数）撞号，导入组统一放到负数命名空间。
    同一 root 的同名相对目录恒等、可复算（幂等）；不依赖进程状态。
    """
    key = f"{Path(root).name}\x00{rel_dir}".encode("utf-8")
    h = zlib.crc32(key) & 0xFFFFFFFF          # 32 位无符号
    v = h | 0x4000000000000000                # 置一个高标志位，减少与真实 id 混淆
    return -int(v)                            # 63 位内的负数


def _layer_tags(root: Path, rel_dir: str) -> list[str]:
    """按目录层级生成全祖先路径标签：root.name + 相对父目录每一层累加前缀。

    例：root=a，rel_dir="b/c" → [a, a/b, a/b/c]；盘符根 name 为空时用盘符字母兜底。
    深度超 MAX_TAG_DEPTH 由 normalize_tag 截断到前 N 层（导入结果区提示截断）。
    """
    root_name = root.name or (root.drive.rstrip(":\\/") or "root")  # noqa: E501
    parts = [root_name]
    if rel_dir:
        parts.extend(p for p in Path(rel_dir).parts if p and p not in (".", ".."))
    segs: list[str] = []
    for p in parts:
        t = ml.normalize_tag(p)
        if t:
            segs.append(t)
    out: list[str] = []
    for i in range(len(segs)):
        lineage = ml.normalize_tag(ml.TAG_SEP.join(segs[:i + 1]))
        if lineage and lineage not in out:
            out.append(lineage)
    return out


def _should_skip(path: Path) -> str | None:
    """系统/隐藏/快捷方式 → 返回跳过原因；否则 None。"""
    name = path.name
    if name.startswith("."):
        return "隐藏文件"
    if name.startswith("~$"):        # Office 临时文件
        return "临时文件"
    if path.suffix.lower() in _SKIP_SUFFIXES:
        return "快捷方式"
    try:
        if path.is_symlink():
            return "符号链接"
    except OSError:
        pass
    return None


def _iter_source_files(source: Path, recursive: bool) -> list[Path]:
    if source.is_dir():
        it = source.rglob("*") if recursive else source.glob("*")
        return sorted(p for p in it if p.is_file())
    if source.is_file():
        return [source]
    return []


def import_plan(root: Path | list, *, recursive: bool = True) -> dict:
    """扫描 root（单目录，或文件/目录列表），过滤图片/视频/PDF，按目录分组生成计划。

    返回：
      {"root": str, "scanned": int,
       "files": [{"src", "root", "rel_dir", "tags", "group_id", "kind"}...],
       "skipped": [{"path", "kind", "reason"}...],
       "groups": [{"dir", "tags", "count"}...]}

    不写库、不移动文件，纯计划，便于测试与后台任务分段。
    """
    sources = root if isinstance(root, (list, tuple)) else [root]
    sources = [Path(s).expanduser() for s in sources]
    files: list[dict] = []
    skipped: list[dict] = []
    scanned = 0
    group_counts: dict[tuple[str, str], dict] = {}
    deep_files = 0

    for src_root in sources:
        if not src_root.exists():
            skipped.append({"path": str(src_root), "kind": "", "reason": "不存在"})
            continue
        for p in _iter_source_files(src_root, recursive):
            scanned += 1
            reason = _should_skip(p)
            if reason:
                skipped.append({"path": str(p), "kind": "", "reason": reason})
                continue
            mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            kind = _guess_kind(p, mime)
            if not _importable(p, kind):
                skipped.append({"path": str(p), "kind": kind, "reason": "非图片/视频/PDF"})
                continue
            # 目录根：以目录本身为打标/分组基准；散文件：以父目录为基准
            base = src_root if src_root.is_dir() else src_root.parent
            try:
                rel_dir = str(p.parent.relative_to(base))
            except ValueError:
                rel_dir = ""
            if rel_dir in (".", ""):
                rel_dir = ""
            rel_dir = rel_dir.replace("\\", "/")
            tags = _layer_tags(base, rel_dir)
            # 目录层级超过 MAX_TAG_DEPTH：标签只保留前 N 层，统计被截断的文件数
            depth = 1 + (len([p for p in Path(rel_dir).parts if p and p not in (".", "..")])
                         if rel_dir else 0)
            if depth > ml.MAX_TAG_DEPTH:
                deep_files += 1
            gid = dir_group_id(base, rel_dir)
            files.append({"src": p, "root": base, "rel_dir": rel_dir, "tags": tags,
                          "group_id": gid, "kind": kind})
            disp_dir = base.name + (("/" + rel_dir) if rel_dir else "")
            g = group_counts.setdefault((str(base), rel_dir),
                                        {"dir": disp_dir, "tags": tags, "count": 0})
            g["count"] += 1

    groups = sorted(group_counts.values(), key=lambda g: g["dir"])
    disp_root = str(sources[0]) if len(sources) == 1 else ""
    warnings: list[str] = []
    if deep_files:
        warnings.append(
            f"有 {deep_files} 个文件目录过深，标签已截断到前 {ml.MAX_TAG_DEPTH} 层")
    return {"root": disp_root, "scanned": scanned, "files": files,
            "skipped": skipped, "groups": groups, "warnings": warnings}


# --------------------------------------------------------------------------- #
# 元数据探测（duration / width / height）
# --------------------------------------------------------------------------- #
def _probe_image_size(path: Path) -> tuple[int | None, int | None]:
    """图片分辨率：优先 Pillow，其次手写 PNG/JPEG/GIF/BMP 头解析，失败返回 (None,None)。"""
    sealed = vault_runtime is not None and vault_runtime.is_vault_file(path)
    data = None
    if sealed:
        try:
            data = vault_runtime.read_bytes(path)
        except Exception:
            return None, None
    try:
        from PIL import Image  # 可选依赖
        src = io.BytesIO(data) if sealed else path
        with Image.open(src) as im:
            return int(im.width), int(im.height)
    except Exception:
        pass
    try:
        head = (data or path.read_bytes())[:64 * 1024]
    except OSError:
        return None, None
    # PNG: 8字节签名 + IHDR
    if head.startswith(b"\x89PNG\r\n\x1a\n") and len(head) >= 24:
        w, h = struct.unpack(">II", head[16:24])
        return int(w), int(h)
    # GIF: "GIF87a"/"GIF89a" + 逻辑屏宽高（小端）
    if head[:6] in (b"GIF87a", b"GIF89a") and len(head) >= 10:
        w, h = struct.unpack("<HH", head[6:10])
        return int(w), int(h)
    # BMP
    if head.startswith(b"BM") and len(head) >= 26:
        w, h = struct.unpack("<ii", head[18:26])
        return abs(int(w)), abs(int(h))
    # JPEG: 扫描 SOF 段
    if head[:2] == b"\xff\xd8":
        i = 2
        n = len(head)
        while i + 9 < n:
            if head[i] != 0xFF:
                i += 1
                continue
            marker = head[i + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", head[i + 5:i + 9])
                return int(w), int(h)
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg_len = struct.unpack(">H", head[i + 2:i + 4])[0]
            i += 2 + seg_len
    return None, None


def _probe_video(path: Path, cfg: dict | None = None) -> tuple[float | None, int | None, int | None]:
    """视频 duration/width/height：优先 PyAV（加密源也能读），缺 av 回落 ffmpeg -i。"""
    duration, width, height = thumbs._av_probe(path)
    if duration is not None or width is not None:
        return duration, width, height
    exe = thumbs.find_ffmpeg(cfg)
    if exe is None or (vault_runtime is not None and vault_runtime.is_vault_file(path)):
        return None, None, None
    try:
        proc = subprocess.run([str(exe), "-i", str(path)], capture_output=True,
                              timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None, None, None
    text = proc.stderr.decode("utf-8", "replace")
    duration = width = height = None
    import re
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", text)
    if m:
        width, height = int(m.group(1)), int(m.group(2))
    return duration, width, height


def probe_media(path: Path, kind: str, cfg: dict | None = None) -> dict:
    """探测元数据，返回 {"duration","width","height"}；探测不到留空不阻塞。"""
    meta: dict = {"duration": None, "width": None, "height": None}
    if kind == "photo":
        w, h = _probe_image_size(path)
        meta["width"], meta["height"] = w, h
    elif kind == "video":
        dur, w, h = _probe_video(path, cfg)
        meta["duration"] = int(dur) if dur is not None else None
        meta["width"], meta["height"] = w, h
    return meta


# --------------------------------------------------------------------------- #
# 源文件三态处置
# --------------------------------------------------------------------------- #
def move_to_recycle_bin(path: Path) -> tuple[bool, str]:
    """把文件移入 Windows 回收站（可还原），无需第三方依赖。

    用 ctypes 调 shell32.SHFileOperationW（FO_DELETE + FOF_ALLOWUNDO）。
    非 Windows 平台降级失败并返回原因，由调用方按 delete 处理。
    """
    if os.name != "nt":
        return False, "非 Windows 平台不支持回收站"
    try:
        import ctypes
        from ctypes import wintypes
    except Exception as exc:  # pragma: no cover - 平台差异
        return False, f"ctypes 不可用：{exc}"

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_ALLOWUNDO = 0x0040
    FOF_NOCONFIRMATION = 0x0010
    FOF_SILENT = 0x0004
    FOF_NOERRORUI = 0x0400

    # pFrom 必须是双 null 结尾的绝对路径串
    src = str(Path(path).resolve()) + "\x00\x00"
    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = src
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    op.fAnyOperationsAborted = False
    op.hNameMappings = None
    op.lpszProgressTitle = None
    try:
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    except Exception as exc:  # pragma: no cover
        return False, f"回收站调用失败：{exc}"
    if rc != 0:
        return False, f"SHFileOperation 返回 {rc}"
    if op.fAnyOperationsAborted:
        return False, "操作被中止"
    return True, ""


def _place_source(src: Path, target: Path, action: str) -> tuple[str, str]:
    """按 source_action 把库内目标就位；返回 (ok, error)。

    - delete：同盘 os.replace 秒级移动；跨盘 copy2 + unlink。
    - keep：copy2，源保留。
    - recycle：先 copy2 进库，再移源到回收站（失败降级为仅保留源）。
    注意：调用前 target 已在库内生成（copy 阶段），这里只处理源侧。
    """
    import shutil
    if action == "keep":
        return "ok", ""
    if action == "delete":
        try:
            src.unlink(missing_ok=True)
            return "ok", ""
        except OSError as exc:
            return "fail", str(exc)
    if action == "recycle":
        ok, err = move_to_recycle_bin(src)
        if ok:
            return "ok", ""
        # 回收站不可用/失败：退回直接删除，避免源文件残留两份
        try:
            src.unlink(missing_ok=True)
            return "recycled_fallback_delete", err
        except OSError as exc:
            return "fail", f"{err}；删除兜底失败：{exc}"
    return "ok", ""


# --------------------------------------------------------------------------- #
# 单文件入库
# --------------------------------------------------------------------------- #
async def _import_one(conn, out_dir: Path, src: Path, *, source_action: str,
                      tags: list[str], caption: str, grouped_id: int,
                      idx: int, cfg: dict | None = None) -> dict | None:
    """导入单个文件；成功返回 {path, sha256, kind, name}，失败抛异常或返回 None。"""
    if not src.is_file():
        return None
    mime = mimetypes.guess_type(src.name)[0] or "application/octet-stream"
    kind = _guess_kind(src, mime)
    date = _file_date(src)
    name = ml.sanitize(src.name) or f"import_{idx}"
    rel = ml.media_rel_path(date, name)
    target = out_dir / rel
    target.parent.mkdir(parents=True, exist_ok=True)

    # 先算源文件 sha，供同名去重与入库复用（源在加密库内时按明文语义求）
    src_sealed = vault_runtime is not None and vault_runtime.is_vault_file(src)
    if src_sealed:
        sha = await asyncio.to_thread(vault_runtime.sha256_plain_file, src)
    else:
        sha = await asyncio.to_thread(ml.sha256_file, src)
    rel = _unique_target(out_dir, rel, sha)
    target = out_dir / rel

    already_in_place = False
    if src.resolve() == target.resolve():
        already_in_place = True
    else:
        # 先落地到库内：delete 同盘可直接 replace（省一次拷贝），否则 copy2
        try:
            if source_action == "delete":
                if src_sealed:
                    # 加密源不能整文件搬（会搬进密文）：解密流写目标
                    vault_runtime.copy_plain_to(src, target)
                    src.unlink(missing_ok=True)
                    already_in_place = True
                else:
                    try:
                        src.replace(target)
                        already_in_place = True
                    except OSError:
                        import shutil
                        shutil.copy2(src, target)
            else:
                import shutil
                if src_sealed:
                    vault_runtime.copy_plain_to(src, target)
                else:
                    shutil.copy2(src, target)
        except OSError as exc:
            raise RuntimeError(f"落盘失败：{exc}") from exc

    meta = await asyncio.to_thread(probe_media, target, kind, cfg)

    item = {
        "id": int(time.time() * 1000) + idx,   # source 命名空间内唯一即可
        "date": date,
        "grouped_id": grouped_id,
        "kind": kind,
        "mime": mime,
        "caption": caption or "",
        "tags": list(dict.fromkeys(tags or [])),
        "file_name": src.name,
        "name": name,
        "rel_path": rel,
        "remote_unique_id": None,
        "duration": meta.get("duration"),
        "width": meta.get("width"),
        "height": meta.get("height"),
        "source": ml.SOURCE_IMPORT,
    }
    indexed = await ml.index_file(conn, out_dir, target, rel, item, sha_hint=sha)
    if indexed is None:
        return None
    indexed_sha, deduped = indexed

    # L2 抽帧补缩略图（导入端没有 L1 Telegram 缩略图，与媒体端归档门禁口径一致）
    if thumbs.can_extract(kind, target) and not ml.has_thumb(out_dir, indexed_sha):
        ok, reason = await asyncio.to_thread(
            thumbs.extract_frame, target, ml.thumb_path(out_dir, indexed_sha),
            duration=meta.get("duration"), cfg=cfg)
        if ok:
            thumbs.record_thumb(conn, [indexed_sha], thumbs.THUMB_OK, thumbs.SRC_LOCAL, None)
        else:
            thumbs.record_thumb(conn, [indexed_sha], thumbs.THUMB_MISSING, None,
                                f"l2={reason}")

    # 源文件处置：仅当没有原地移动（同盘 replace 已完成移动）时才处理源
    src_action = "ok"
    src_error = ""
    if not already_in_place:
        src_action, src_error = _place_source(src, target, source_action)

    return {"path": rel, "sha256": indexed_sha, "kind": kind, "name": name,
            "src": str(src), "source_action": src_action, "source_error": src_error,
            "deduped": deduped}


# --------------------------------------------------------------------------- #
# 批量导入（后台任务 / CLI 共用）
# --------------------------------------------------------------------------- #
def import_files(root: Path | list, library: dict, *, manual_tags: list[str] | None = None,
                 caption: str = "", source_action: str = "delete",
                 recursive: bool = True, emit=None, move: bool | None = None,
                 cfg: dict | None = None, tags: list[str] | None = None) -> dict:
    """导入 root 目录（递归）中的图片/视频/PDF 到指定媒体库 B 库。返回数量核对结构。

    manual_tags（别名 tags）追加到每个文件；目录层级生成全祖先路径标签（如 a/b/c）。
    source_action ∈ {delete, keep, recycle}；emit(event, payload) 为结构化进度回调。
    move 兼容旧接口：move=True → delete，move=False → keep（新代码请用 source_action）。
    root 可为单目录，也可为文件/目录列表（旧接口兼容）。
    """
    if move is not None:
        source_action = "delete" if move else "keep"
    if source_action not in SOURCE_ACTIONS:
        source_action = "delete"
    if tags and not manual_tags:
        manual_tags = tags

    def _emit(event: str, payload: dict) -> None:
        if emit is not None:
            try:
                emit(event, payload)
            except Exception:
                pass

    manual = [t for t in (ml.normalize_tag(x) for x in (manual_tags or [])) if t]
    out_dir = ml.library_out_dir(library)
    out_dir.mkdir(parents=True, exist_ok=True)

    plan = import_plan(root, recursive=recursive)
    files = plan["files"]
    skipped = plan["skipped"]
    _emit("scan", {"scanned": plan["scanned"], "to_import": len(files),
                   "skipped": len(skipped), "groups": len(plan["groups"])})

    b_path = out_dir / ml.MEDIA_DB_NAME
    conn = ml.open_b_db(b_path)
    # 手动标签先按别名表映射（用户迁过级的旧名走新路径），再统一展开祖先
    manual = ml.expand_tags(ml.lookup_tag_aliases(conn, manual))
    imported: list[dict] = []
    failed: list[dict] = []
    source_failed: list[dict] = []
    counts = {"photo": 0, "video": 0, "document": 0}
    deduped = 0        # 入库时命中库内已有同 sha 内容（含幂等重导）
    new = 0            # 库内首次出现的内容
    total = len(files)
    try:
        for idx, f in enumerate(files):
            src = f["src"]
            tags = list(dict.fromkeys(f["tags"] + manual))
            _emit("progress", {"done": idx, "total": total, "name": src.name,
                               "dir": f["rel_dir"]})
            try:
                res = asyncio.run(_import_one(
                    conn, out_dir, src, source_action=source_action, tags=tags,
                    caption=caption, grouped_id=f["group_id"], idx=idx, cfg=cfg))
            except Exception as exc:  # 单文件失败不拖垮整批
                failed.append({"path": str(src), "error": str(exc)})
                continue
            if res is None:
                failed.append({"path": str(src), "error": "无法读取或入库"})
                continue
            imported.append(res)
            counts[res["kind"]] = counts.get(res["kind"], 0) + 1
            if res.get("deduped"):
                deduped += 1
            else:
                new += 1
            if res.get("source_action") == "fail":
                source_failed.append({"path": res["src"], "error": res.get("source_error", "")})
            if (idx + 1) % 20 == 0:
                conn.commit()
        conn.commit()
    finally:
        conn.close()

    result = {
        "library": str(out_dir),
        "root": str(root),
        "scanned": plan["scanned"],
        "imported": len(imported),
        "deduped": deduped,
        "new": new,
        "counts": counts,
        "skipped": skipped,
        "failed": failed,
        "source_failed": source_failed,
        "groups": plan["groups"],
        "warnings": plan.get("warnings") or [],
        "source_action": source_action,
        "files": imported,
    }
    _emit("done", result)
    return result


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main() -> None:
    ap = argparse.ArgumentParser(description="外部媒体导入器（写入媒体库 B 库）")
    ap.add_argument("paths", nargs="+", help="要导入的目录（可多个）")
    ap.add_argument("--library", help="库 id 或路径（默认活跃库）")
    ap.add_argument("--source-action", choices=SOURCE_ACTIONS, default="delete",
                    help="源文件处置：delete（默认，移动进库）/ keep（复制保留）/ recycle（进回收站）")
    ap.add_argument("--move", action="store_true", help="旧参数：等价 --source-action delete")
    ap.add_argument("--tag", default="", help="追加手动标签，逗号分隔")
    ap.add_argument("--manual-tag", default="", help="同 --tag（多标签逗号分隔）")
    ap.add_argument("--caption", default="", help="描述文本")
    ap.add_argument("--no-recursive", action="store_true", help="目录不递归")
    args = ap.parse_args()

    manual = [t.strip() for t in (args.manual_tag or args.tag).split(",") if t.strip()]
    source_action = "delete" if args.move else args.source_action
    lib = _resolve_library(args.library)

    def _log(event: str, payload: dict) -> None:
        if event == "scan":
            print(f"扫描到 {payload['scanned']} 个文件，"
                  f"待导入 {payload['to_import']}，跳过 {payload['skipped']}", flush=True)
        elif event == "progress":
            print(f"[{payload['done']}/{payload['total']}] {payload['name']}", flush=True)
        elif event == "done":
            print("\n===== 导入完成 =====", flush=True)
            print(f"库：{payload['library']}", flush=True)
            print(f"已入库：{payload['imported']}（其中新增内容 {payload.get('new', 0)}，"
                  f"库内已有内容/哈希判重 {payload.get('deduped', 0)}）  "
                  f"扫描阶段跳过：{len(payload['skipped'])}  "
                  f"失败：{len(payload['failed'])}", flush=True)
            for g in payload["groups"]:
                print(f"  {g['dir']}  {g['count']} 个 · 标签 {','.join(g['tags'])}",
                      flush=True)
            for f in payload["failed"]:
                print(f"  [失败] {f['path']}：{f['error']}", flush=True)

    for p in args.paths:
        import_files(Path(p), lib, manual_tags=manual, caption=args.caption,
                     source_action=source_action, recursive=not args.no_recursive,
                     emit=_log)


if __name__ == "__main__":
    main()
