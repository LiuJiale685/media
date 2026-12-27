"""视觉判重（媒体端）：缩略图 dHash + 双闸过滤 + 并查集聚类。

方案见 docs/plans/视觉判重方案.md。与 thumbs.py 平级、零 Telegram 依赖：
  - 指纹只读库内已落盘的缩略图 <库>/.thumbs/<sha>.thumb，不碰原文件；
  - 缩略图整块解密到内存后由 Pillow 缩成 9×8 灰度（Pillow 缺失时回落 PyAV / ffmpeg）；
  - 动作只影响 B 库展示（隐藏 / 移入回收站），绝不参与下载端「下不下」的判定。

状态口径（visual_sigs.status）：
  ok         指纹可用
  no_thumb   缩略图缺失（等补图后下次扫描自然纳入）
  no_ffmpeg  未检测到 ffmpeg（整库不可用，不能冒充「无重复」）
  failed     缩略图解码失败或边长 <32（dHash 退化）
"""

from __future__ import annotations

import io
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

import media_store as ml
from thumbs import decoder_available, find_ffmpeg

try:  # 保险箱（方案 §5.7）：加密库的缩略图必须先解密再解码
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover
    vault_runtime = None

# 9×8 灰度裸字节数：9 列 × 8 行
_RAW_BYTES = ml.DHASH_W * ml.DHASH_H


class VisualError(Exception):
    """指纹计算失败（解码失败等），调用方据此记 failed。"""


def _ensure_row_factory(conn) -> None:
    """按连接类型设 Row：sqlite3 连接用 sqlite3.Row，sqlcipher 连接用其自带 Row。"""
    try:
        from vault import database as vault_db
        vault_db.ensure_row_factory(conn)
    except Exception:
        conn.row_factory = sqlite3.Row


# --------------------------------------------------------------------------- #
# dHash
# --------------------------------------------------------------------------- #
def compute_dhash(thumb: Path, *, ffmpeg: Path | None = None) -> bytes:
    """缩略图 → 9×8 灰度，逐行比较相邻像素得 64bit / 8 字节。

    方案 §5.7：加密库的缩略图是密文，ffmpeg 不认；优先整块解密到内存后用 PyAV 解码，
    缺 av 时才回落 ffmpeg 子进程（仅明文源可用）。
    """
    data = _decode_thumb_gray(thumb)
    if data is None:
        raise VisualError("decode_failed")
    out = bytearray()
    for row in range(ml.DHASH_H):
        base = row * ml.DHASH_W
        bits = 0
        for col in range(ml.DHASH_W - 1):
            bits = (bits << 1) | (1 if data[base + col] > data[base + col + 1] else 0)
        out.append(bits)
    return bytes(out)


def _decode_thumb_gray(thumb: Path) -> bytes | None:
    """把缩略图解成 DHASH_W×DHASH_H 灰度裸像素。"""
    sealed = vault_runtime is not None and vault_runtime.is_vault_file(thumb)
    if sealed:
        try:
            raw = vault_runtime.read_bytes(thumb)
        except Exception:
            return None
    else:
        try:
            raw = Path(thumb).read_bytes()
        except OSError:
            return None
    try:  # 1) 内存字节 → Pillow（最快，且解密源无需落地）
        import io
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as im:
            small = im.convert("L").resize((ml.DHASH_W, ml.DHASH_H))
            return small.tobytes()
    except Exception:
        pass
    try:  # 2) PyAV（仅视频/动图缩略图；缩略图本身是 JPEG，Pillow 通常已覆盖）
        import av
        with av.open(io.BytesIO(raw), mode="r") as container:
            frame = next(container.decode(container.streams.video[0]), None)
            if frame is None:
                return None
            small = frame.reformat(width=ml.DHASH_W, height=ml.DHASH_H, format="gray")
            return bytes(small.planes[0])[:ml.DHASH_W * ml.DHASH_H]
    except Exception:
        return None


def hamming(a: bytes | None, b: bytes | None) -> int:
    """两个 dHash 的 Hamming 距离；任一缺失返回 64（不相似）。"""
    if not a or not b or len(a) != len(b):
        return 64
    x = int.from_bytes(a, "big") ^ int.from_bytes(b, "big")
    return bin(x).count("1")


def invalidate_sig(conn: sqlite3.Connection, shas) -> int:
    """删除这些 sha 的视觉指纹行，让下次扫描重算（缩略图被换掉时必须调用）。

    不把 status 改成 failed：failed 的 sha 下次扫描会从同一张图重算并变回 ok，
    假重复原样复现；只有删除整行才能真正失效。
    """
    shas = [s for s in dict.fromkeys(shas or []) if s]
    if not shas:
        return 0
    removed = 0
    try:
        for start in range(0, len(shas), 500):
            chunk = shas[start:start + 500]
            marks = ",".join("?" * len(chunk))
            cur = conn.execute(
                f"DELETE FROM visual_sigs WHERE sha256 IN ({marks})", chunk)
            removed += max(cur.rowcount or 0, 0)
    except sqlite3.DatabaseError:
        return removed
    return removed


# --------------------------------------------------------------------------- #
# 缩略图尺寸（不依赖 Pillow，按魔数解析 JPEG / PNG / WEBP 头）
# --------------------------------------------------------------------------- #
def image_size(path: Path) -> tuple[int, int] | None:
    """读图片宽高；解析不出返回 None（调用方按可计算处理）。

    方案 §5.7：加密库的缩略图要先解密成字节再解析，否则拿到的是 PVLTF001 密文头。
    """
    if vault_runtime is not None and vault_runtime.is_vault_file(path):
        try:
            head = vault_runtime.read_bytes(path)[:65536]
        except Exception:
            return None
    else:
        try:
            head = Path(path).read_bytes()[:65536]
        except OSError:
            return None
    if head.startswith(b"\x89PNG\r\n\x1a\n") and len(head) >= 24:
        return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP" and len(head) >= 30:
        fourcc = head[12:16]
        if fourcc == b"VP8X":
            w = int.from_bytes(head[24:27], "little") + 1
            h = int.from_bytes(head[27:30], "little") + 1
            return w, h
        if fourcc == b"VP8 ":
            w = int.from_bytes(head[26:28], "little") & 0x3FFF
            h = int.from_bytes(head[28:30], "little") & 0x3FFF
            return w, h
        if fourcc == b"VP8L" and len(head) >= 25:
            b = head[21:25]
            w = 1 + (((b[1] & 0x3F) << 8) | b[0])
            h = 1 + (((b[3] & 0x0F) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
            return w, h
        return None
    if head.startswith(b"\xff\xd8"):
        i = 2
        n = len(head)
        while i + 9 < n:
            if head[i] != 0xFF:
                i += 1
                continue
            marker = head[i + 1]
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg_len = int.from_bytes(head[i + 2:i + 4], "big")
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF) and i + 9 < n:
                h = int.from_bytes(head[i + 5:i + 7], "big")
                w = int.from_bytes(head[i + 7:i + 9], "big")
                return w, h
            if seg_len <= 0:
                return None
            i += 2 + seg_len
    return None


# --------------------------------------------------------------------------- #
# 候选与双闸
# --------------------------------------------------------------------------- #
def compare(a: dict, b: dict, *, hamming_max: int | None = None,
            duration_tol: float | None = None) -> bool:
    """两个内容是否视觉重复。photo/sticker 只比 dHash；video/animation 严格双闸。"""
    hm = ml.VISUAL_HAMMING_MAX if hamming_max is None else hamming_max
    tol = ml.VISUAL_DURATION_TOL if duration_tol is None else duration_tol
    if a.get("kind") != b.get("kind"):
        return False
    if hamming(a.get("sig"), b.get("sig")) > hm:
        return False
    if a.get("kind") in ml.VISUAL_TIMED_KINDS:
        if (a.get("width"), a.get("height")) != (b.get("width"), b.get("height")):
            return False
        da, db = a.get("duration"), b.get("duration")
        if da is None or db is None:
            return False
        limit = max(2.0, tol * max(float(da), float(db)))
        if abs(float(da) - float(db)) > limit:
            return False
    return True


def _bitrate(size: int | None, duration: int | None) -> int | None:
    if not size or not duration:
        return None
    return int(int(size) * 8 / max(1, int(duration)))


def _rep_rows(conn: sqlite3.Connection) -> list[dict]:
    """按 sha 取代表行（MIN(msg_id)），只含参与视觉判重的 kind。"""
    kinds = ",".join("?" * len(ml.VISUAL_KINDS))
    rows = conn.execute(
        f"SELECT sha256, kind, size, duration, width, height, MIN(msg_id) AS msg_id "
        f"FROM files WHERE sha256 IS NOT NULL AND kind IN ({kinds}) "
        f"GROUP BY sha256", ml.VISUAL_KINDS).fetchall()
    out = []
    for raw in rows:
        row = dict(raw)
        row["bitrate"] = _bitrate(row.get("size"), row.get("duration"))
        out.append(row)
    return out


def generate_candidates(conn: sqlite3.Connection) -> list[tuple[dict, dict]]:
    """SQL 粗筛候选对：同 kind + size 比区间（毫秒级），细节双闸在 compare()。"""
    rows = _rep_rows(conn)
    by_kind: dict[str, list[dict]] = {}
    for row in rows:
        by_kind.setdefault(row["kind"], []).append(row)
    lo, hi = ml.VISUAL_SIZE_RATIO_MIN, ml.VISUAL_SIZE_RATIO_MAX
    pairs: list[tuple[dict, dict]] = []
    for group in by_kind.values():
        group.sort(key=lambda r: r.get("size") or 0)
        for i in range(len(group)):
            a = group[i]
            size_a = a.get("size") or 0
            if size_a <= 0:
                continue
            for j in range(i + 1, len(group)):
                b = group[j]
                size_b = b.get("size") or 0
                if size_b > size_a * hi:
                    break  # 已按 size 升序，后面的更大
                if size_b < size_a * lo:
                    continue
                if a["sha256"] == b["sha256"]:
                    continue
                pairs.append((a, b))
    return pairs


def cluster(pairs: list[tuple[str, str]]) -> list[list[str]]:
    """并查集传递聚类（A≈B、B≈C 归同组），返回大小 ≥2 的连通分量。"""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in pairs:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
    groups: dict[str, list[str]] = {}
    for sha in parent:
        groups.setdefault(find(sha), []).append(sha)
    return [sorted(members) for members in groups.values() if len(members) >= 2]


# --------------------------------------------------------------------------- #
# 扫描
# --------------------------------------------------------------------------- #
def latest_scan_id(conn: sqlite3.Connection) -> str | None:
    try:
        row = conn.execute(
            "SELECT scan_id FROM dup_groups ORDER BY created_at DESC LIMIT 1").fetchone()
    except sqlite3.DatabaseError:
        return None
    return row[0] if row else None


def scan_library(lib_root: Path, conn: sqlite3.Connection, cfg: dict | None = None,
                 emit=None, cancel=None) -> dict:
    """扫描一个库：算指纹 → 找候选 → 双闸 → 聚类 → 写 dup_groups。

    emit(event, payload)：
      progress{done,total}  逐条算指纹的细粒度进度
      stage{message,done,total}  阶段进度（粗筛 / 比对 / 聚类 / 写库）
      done{summary}         结束

    cancel：vault.runtime.CancelToken，保险箱锁定时置位，逐条检查后立即停下。
    """
    lib_root = Path(lib_root)
    emit = emit or (lambda *a, **k: None)
    # 方案 §5.7：sqlcipher 连接不能用 sqlite3.Row（TypeError），统一走 ensure_row_factory
    _ensure_row_factory(conn)
    now = datetime.now().isoformat(timespec="seconds")
    rows = _rep_rows(conn)
    total = len(rows)
    emit("progress", {"done": 0, "total": total})
    ffmpeg = find_ffmpeg(cfg)
    # 方案 §M4：能力判定用「有 av 或 ffmpeg」，不能只看 ffmpeg（PyAV 独立可用）
    has_decoder = decoder_available(cfg)

    summary = {"scanned": total, "sigs_ok": 0, "no_thumb": 0, "no_ffmpeg": 0,
               "failed": 0, "groups": 0, "members": 0, "scan_id": None,
               "unavailable": False, "cancelled": False}

    # 复用上次已算好的指纹（只复用 ok 且算法一致）；no_thumb 等会重算，补图后自然纳入
    cached: dict[str, bytes] = {}
    try:
        for raw in conn.execute(
                "SELECT sha256, sig, algo, status FROM visual_sigs").fetchall():
            if raw["status"] == "ok" and raw["algo"] == ml.DHASH_ALGO and raw["sig"]:
                cached[raw["sha256"]] = bytes(raw["sig"])
    except sqlite3.DatabaseError:
        cached = {}

    sigs: dict[str, dict] = {}
    pending: list[tuple] = []
    done = 0
    for row in rows:
        if cancel is not None and cancel.should_stop():
            summary["cancelled"] = True
            emit("cancelled", {"done": done, "total": total})
            break
        sha = row["sha256"]
        sig = None
        error = None
        if not has_decoder:
            status = "no_ffmpeg"   # 状态名沿用 B 库既有取值（ok/no_thumb/no_ffmpeg/failed）
        elif sha in cached:
            sig, status = cached[sha], "ok"
        else:
            thumb = ml.thumb_path(lib_root, sha)
            if not thumb.is_file():
                status = "no_thumb"
            else:
                size = image_size(thumb)
                if size and min(size) < ml.VISUAL_MIN_THUMB_EDGE:
                    status = "failed"
                    error = f"thumb_too_small:{size[0]}x{size[1]}"
                else:
                    try:
                        sig, status = compute_dhash(thumb, ffmpeg=ffmpeg), "ok"
                    except VisualError as exc:
                        sig, status, error = None, "failed", str(exc)
        key = {"ok": "sigs_ok", "no_thumb": "no_thumb",
               "no_ffmpeg": "no_ffmpeg", "failed": "failed"}[status]
        summary[key] += 1
        sigs[sha] = {"sha256": sha, "kind": row["kind"], "size": row.get("size"),
                     "duration": row.get("duration"), "width": row.get("width"),
                     "height": row.get("height"), "bitrate": row.get("bitrate"),
                     "sig": sig, "status": status}
        pending.append(_sig_row(row, sig, status, error, now))
        done += 1
        # 进度按条上报（不按批次），小库也能立刻看到动起来
        if done % 20 == 0:
            emit("progress", {"done": done, "total": total})
        if len(pending) >= ml.VISUAL_SCAN_BATCH:
            conn.executemany(_UPSERT_SQL, pending)
            conn.commit()
            pending = []
            emit("progress", {"done": done, "total": total})
    if pending:
        conn.executemany(_UPSERT_SQL, pending)
        conn.commit()
    emit("progress", {"done": done, "total": total})

    if not has_decoder:
        # 绝不产出空结果冒充「无重复」：明确标记不可用，保留上次分组不动
        summary["unavailable"] = True
        summary["groups"] = 0
        emit("done", summary)
        return summary

    pairs = generate_candidates(conn)
    emit("stage", {"message": "比对缩略图相似度",
                   "done": 0, "total": len(pairs)})
    links: list[tuple[str, str]] = []
    for idx, (a, b) in enumerate(pairs, start=1):
        sa, sb = sigs.get(a["sha256"]), sigs.get(b["sha256"])
        if sa and sb and sa["status"] == "ok" and sb["status"] == "ok" \
                and compare(sa, sb):
            links.append((a["sha256"], b["sha256"]))
        if idx % 200 == 0:
            emit("stage", {"message": "比对缩略图相似度",
                           "done": idx, "total": len(pairs)})

    emit("stage", {"message": "整理重复分组", "done": 0, "total": 0})
    groups = cluster(links)
    scan_id = datetime.now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]
    conn.execute("DELETE FROM dup_groups")  # 重扫整体替换（dup_decisions 不动）
    payload = []
    for gid, members in enumerate(groups, start=1):
        rep = members[0]
        rep_sig = sigs[rep]["sig"]
        for sha in members:
            h = hamming(rep_sig, sigs[sha]["sig"]) if sha != rep else 0
            payload.append((scan_id, gid, sha, h, now))
        summary["members"] += len(members)
    if payload:
        conn.executemany(
            "INSERT OR REPLACE INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
            "VALUES(?,?,?,?,?)", payload)
    conn.commit()
    summary["groups"] = len(groups)
    summary["scan_id"] = scan_id
    emit("done", summary)
    return summary


_UPSERT_SQL = ("INSERT OR REPLACE INTO visual_sigs"
               "(sha256,algo,sig,kind,duration,width,height,bitrate,status,error,created_at) "
               "VALUES(?,?,?,?,?,?,?,?,?,?,?)")


def _sig_row(row: dict, sig, status, error, now) -> tuple:
    return (row["sha256"], ml.DHASH_ALGO, sig, row["kind"], row.get("duration"),
            row.get("width"), row.get("height"), row.get("bitrate"), status, error, now)
