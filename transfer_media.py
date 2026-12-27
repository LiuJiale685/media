#!/usr/bin/env python3
"""媒体库 → 媒体库的按标签转移内核。

同一台机器上注册了多个媒体库时，用户可能想「把 A 库里打了某标签的内容搬到 B 库」。
本模块只做这一件事：

    转移计划   build_transfer_plan（只读源库与磁盘、只读目标库做冲突检查）
    转移执行   run_transfer（复制实体文件 + 复制缩略图 + 写目标 B 库记录与标签）

三条硬约束（与导出/删除同口径）：
  1. 一切以内容 sha256 为单位：同内容多条 path 是硬链接，只搬一份实体；
  2. 目标库已有同内容时不重复占空间，只把标签合并进目标库；
  3. mode='cp' 源库只读；mode='mv' 搬完后按 sha 清理源库剩余硬链接、缩略图与 B 行
     （复用 ml.purge_contents，与导出 mv 同一套清理逻辑）。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import media_store as ml

try:  # 保险箱（方案 §5.8）：跨库搬运要按「源明文 / 目标密文」各自处理
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover
    vault_runtime = None

TEXT_KIND = "text"
PREVIEW_DETAIL_LIMIT = 200   # preview 明细上限（总量另算）


class TransferError(Exception):
    """参数/环境错误（库相同、目标不可写、空间不足等），对应 HTTP 400。"""


class Cancelled(Exception):
    """调用方取消（cancel() 为真或 emit 返回 False）。已复制的文件保留不回滚。"""


def _ensure_row_factory(conn) -> None:
    """按连接类型设 Row（方案 §2.2）：sqlcipher 连接不能挂 sqlite3.Row（TypeError）。"""
    if vault_runtime is not None:
        vault_runtime.ensure_row_factory(conn)
    else:
        conn.row_factory = sqlite3.Row


# --------------------------------------------------------------------------- #
# 目标库冲突
# --------------------------------------------------------------------------- #
def _unique_rel(dst_conn: sqlite3.Connection, dst_root: Path, rel: str,
                sha: str) -> str:
    """目标库同名路径被占用（磁盘或库记录）时追加 _n。

    同路径同内容直接复用（幂等重导）；同名不同内容则改名为 `<stem>_n<suffix>`。
    """
    stem = Path(rel)
    cand = rel
    n = 1
    while True:
        exists = (dst_root / cand).exists()
        row = dst_conn.execute("SELECT sha256 FROM files WHERE path=?", (cand,)).fetchone()
        if not exists and row is None:
            return cand
        if not exists and row is not None and (row[0] or "") == sha:
            return cand
        if exists and not row:
            try:
                if _plain_sha(dst_root / cand) == sha:
                    return cand
            except OSError:
                pass
        cand = str(stem.with_name(f"{stem.stem}_{n}{stem.suffix}"))
        n += 1


def _tags_of(conn: sqlite3.Connection, sha: str) -> list[str]:
    rows = conn.execute(
        "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", (sha,))
    return [r[0] for r in rows if r[0]]


def _dst_has_content(dst_conn: sqlite3.Connection, dst_root: Path, sha: str) -> bool:
    """目标库是否真有该内容（有 row 且至少一条 path 在盘上）。

    只按 row 判断会误判：目标库留着脏记录但文件已被手工删掉时，
    mv 会把源内容一起清掉，导致两边都没有。
    """
    for row in dst_conn.execute("SELECT path FROM files WHERE sha256=?", (sha,)):
        if (dst_root / row[0]).is_file():
            return True
    return False


def _cross_volume_bytes(entries: list[dict], src_root: Path, dst_root: Path) -> int:
    """mv 时只有跨卷条目才真正占目标盘空间（同卷 rename 零拷贝）。"""
    try:
        dst_dev = dst_root.stat().st_dev
    except OSError:
        return sum(int(e.get("size") or 0) for e in entries)
    need = 0
    for entry in entries:
        try:
            same_vol = (src_root / entry["src_rel"]).stat().st_dev == dst_dev
        except OSError:
            same_vol = False
        if not same_vol:
            need += int(entry.get("size") or 0)
    return need


# --------------------------------------------------------------------------- #
# 转移计划
# --------------------------------------------------------------------------- #
def build_transfer_plan(src_conn: sqlite3.Connection, src_root, tags,
                        dst_conn: sqlite3.Connection, dst_root,
                        shas=None) -> dict:
    """构建转移计划（只读源库/磁盘与目标库记录）。

    tags 与 shas 二选一：tags 按标签（含子标签）取内容，shas 严格按选中内容。

    entries: [{sha256, src_rel, dst_rel, name, size, kind, tags, merge}]
             merge=True 表示目标库已有同内容，只合并标签、不复制文件。
    skipped: {cold, missing, text}
    totals : {contents, files, bytes, merge, cold, missing, text}
    """
    src_root = Path(src_root)
    dst_root = Path(dst_root)
    names = [ml.normalize_tag(t) for t in (tags or [])]
    names = [t for t in dict.fromkeys(names) if t]
    wanted: list[str] = []
    for sha in shas or []:
        s = str(sha or "").strip().lower()
        if s and s not in wanted:
            wanted.append(s)
    if not names and not wanted:
        raise TransferError("请至少选择一个标签或内容")

    _ensure_row_factory(src_conn)
    _ensure_row_factory(dst_conn)
    match: dict[str, list[str]] = {}
    if wanted:
        for sha in wanted:
            match.setdefault(sha, [])
    else:
        for tag in names:
            for row in src_conn.execute(
                    "SELECT DISTINCT f.sha256 FROM files f "
                    "JOIN file_tags t ON t.sha256=f.sha256 WHERE t.tag=?", (tag,)):
                match.setdefault(row[0], []).append(tag)

    skipped = {"cold": 0, "missing": 0, "text": 0}
    entries: list[dict] = []
    used: set[str] = set()

    for sha in match:
        rows = src_conn.execute(
            "SELECT path, name, size, kind, state, date, msg_id FROM files "
            "WHERE sha256=? ORDER BY msg_id", (sha,)).fetchall()
        if not rows:
            continue
        if (rows[0]["kind"] or "") == TEXT_KIND:
            skipped["text"] += 1
            continue
        local = [r for r in rows
                 if (r["state"] or ml.FILE_STATE_LOCAL) == ml.FILE_STATE_LOCAL]
        src = next((r for r in local if (src_root / r["path"]).is_file()), None)
        if src is None:
            skipped["cold" if not local else "missing"] += 1
            continue

        base_rel = src["path"]
        merge = _dst_has_content(dst_conn, dst_root, sha)
        if merge:
            dst_rel = base_rel
        else:
            dst_rel = _unique_rel(dst_conn, dst_root, base_rel, sha)
            key = dst_rel.casefold()
            if key in used:      # 计划内部重名（不同 sha 撞同一路径名）
                dst_rel = _unique_rel(dst_conn, dst_root, dst_rel, sha)
                key = dst_rel.casefold()
            used.add(key)

        entries.append({
            "sha256": sha, "src_rel": base_rel, "dst_rel": dst_rel,
            "name": ml.sanitize(src["name"] or Path(base_rel).name),
            "size": int(src["size"] or 0), "kind": src["kind"],
            "tags": _tags_of(src_conn, sha), "merge": merge,
        })

    total_bytes = sum(e["size"] for e in entries if not e["merge"])
    merge_count = sum(1 for e in entries if e["merge"])
    totals = {"contents": len(entries),
              "files": len(entries) - merge_count,
              "bytes": total_bytes, "merge": merge_count,
              "cold": skipped["cold"], "missing": skipped["missing"],
              "text": skipped["text"]}
    warnings: list[str] = []
    if skipped["text"]:
        warnings.append(f"{skipped['text']} 条纯文本内容没有实体文件，已跳过")
    if merge_count:
        warnings.append(f"{merge_count} 个内容目标库已存在，将只合并标签、不复制文件")
    return {"src_conn": src_conn, "dst_conn": dst_conn,
            "src_root": str(src_root), "dst_root": str(dst_root),
            "tags": names, "entries": entries, "skipped": skipped,
            "totals": totals, "warnings": warnings}


# --------------------------------------------------------------------------- #
# 转移执行
# --------------------------------------------------------------------------- #
def _move_file(src: Path, dst: Path) -> None:
    """同卷直接 rename（零拷贝、原子，保留 inode/mtime）；跨卷回退 copy2 + unlink。

    保险箱（方案 §5.8）：任一侧是加密库时不能整文件搬运，必须按明文语义重写。
    """
    if vault_runtime is not None and (vault_runtime.is_vaulted(src)
                                      or vault_runtime.is_vaulted(dst)):
        vault_runtime.move_file(src, dst)
        return
    try:
        os.replace(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))


def _copy_file(src: Path, dst: Path) -> None:
    """复制单个文件；加密库参与时按明文语义（目标在加密库则落密文）。"""
    if vault_runtime is not None and (vault_runtime.is_vaulted(src)
                                      or vault_runtime.is_vaulted(dst)):
        vault_runtime.copy_file(src, dst)
        return
    shutil.copy2(src, dst)


def _plain_sha(path: Path) -> str:
    """目标已有文件的内容 sha：加密库按明文语义求（密文 sha 无法与内容 sha 比较）。"""
    if vault_runtime is not None and vault_runtime.is_vault_file(path):
        return vault_runtime.sha256_plain_file(path)
    return ml.sha256_file(path)


def _insert_row(dst_conn: sqlite3.Connection, src_row: dict, dst_rel: str,
                tags: list[str]) -> None:
    """在目标 B 库写入一条内容记录（保留来源元数据，状态归为本地）。"""
    dst_conn.execute(
        "INSERT OR REPLACE INTO files(sha256,path,name,size,duration,mime,kind,msg_id,"
        "grouped_id,caption,tags,date,mtime,indexed_at,width,height,forward_from,"
        "forward_from_id,forward_date,performer,title,state,archive_id,source,"
        "remote_unique_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (src_row.get("sha256"), dst_rel, src_row.get("name"), src_row.get("size"),
         src_row.get("duration"), src_row.get("mime"), src_row.get("kind"),
         src_row.get("msg_id"), src_row.get("grouped_id"), src_row.get("caption"),
         ",".join(tags), src_row.get("date"), src_row.get("mtime"),
         src_row.get("indexed_at"), src_row.get("width"), src_row.get("height"),
         src_row.get("forward_from"), src_row.get("forward_from_id"),
         src_row.get("forward_date"), src_row.get("performer"), src_row.get("title"),
         ml.FILE_STATE_LOCAL, None,
         src_row.get("source") or ml.SOURCE_TELEGRAM,
         src_row.get("remote_unique_id")))


def _merge_tags(dst_conn: sqlite3.Connection, sha: str, tags: list[str]) -> None:
    """把一组标签并入目标库 file_tags，并同步 files.tags（内容级）。

    目标库原有标签（file_tags 行 + files.tags 列）一并保留，不做覆盖。
    """
    if not tags:
        return
    existing = _tags_of(dst_conn, sha)
    col = dst_conn.execute(
        "SELECT tags FROM files WHERE sha256=? AND tags IS NOT NULL AND tags<>''",
        (sha,)).fetchone()
    if col is not None:
        existing.extend(t for t in col[0].split(",") if t.strip())
    ml.write_file_tags(dst_conn, sha, existing + list(tags))
    final = _tags_of(dst_conn, sha)
    dst_conn.execute("UPDATE files SET tags=? WHERE sha256=?", (",".join(final), sha))


def run_transfer(plan: dict, *, mode: str = "cp", emit=None, cancel=None) -> dict:
    """执行转移：搬/复制实体与缩略图、写目标库记录与标签。

    mode='cp'：只复制，源库不动。
    mode='mv'：同卷 os.replace、跨卷 copy2+unlink，成功的按 sha 清理源库剩余硬链接、
              缩略图与 B 行（ml.purge_contents，进回收站）；失败条目原样留源库。
    emit(name, payload) 返回 False 或 cancel() 为真时抛 Cancelled，已完成的条目保留。
    """
    mode = (mode or "cp").strip().lower()
    if mode not in ("cp", "mv"):
        raise TransferError("转移方式只能是 cp 或 mv")
    move = mode == "mv"
    src_root = Path(plan["src_root"])
    dst_root = Path(plan["dst_root"])
    src_conn = plan["src_conn"]
    dst_conn = plan["dst_conn"]
    entries = plan.get("entries") or []
    total = len(entries)
    if move:
        ml.require_send2trash()   # 清理源库剩余硬链接/缩略图要用，缺失则零动作报错

    def _emit(name: str, payload: dict) -> None:
        if emit is not None and emit(name, payload) is False:
            raise Cancelled("已取消")

    def _check_cancel() -> None:
        if cancel is not None and cancel():
            raise Cancelled("已取消")

    need_bytes = _cross_volume_bytes(entries, src_root, dst_root) if move else sum(
        int(e.get("size") or 0) for e in entries if not e.get("merge"))
    dst_root.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(dst_root).free
    if need_bytes and free < need_bytes:
        raise TransferError(
            f"目标库所在磁盘空间不足：需要 {need_bytes} 字节，可用 {free} 字节")

    _emit("plan", {"total": total, "bytes": need_bytes,
                   "target": str(dst_root), "mode": mode})

    copied: list[dict] = []
    merged: list[dict] = []
    failed: list[dict] = []
    for idx, entry in enumerate(entries, 1):
        _check_cancel()
        sha = entry["sha256"]
        dst = dst_root / entry["dst_rel"]
        try:
            if entry.get("merge"):
                merged.append(entry)
            else:
                src = src_root / entry["src_rel"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists() and _plain_sha(dst) == sha:
                    if move:
                        src.unlink()   # 目标盘已有同内容实体，源侧这份直接去掉
                elif move:
                    _move_file(src, dst)
                else:
                    _copy_file(src, dst)
                row = src_conn.execute(
                    "SELECT sha256, name, size, duration, mime, kind, msg_id, grouped_id,"
                    " caption, date, mtime, indexed_at, width, height, forward_from,"
                    " forward_from_id, forward_date, performer, title, source,"
                    " remote_unique_id FROM files WHERE path=?",
                    (entry["src_rel"],)).fetchone()
                _insert_row(dst_conn, dict(row) if row else {}, entry["dst_rel"],
                            entry["tags"])
                # 缩略图按 sha 命名、同内容共用一张：mv 时直接挪，目标已有则丢源侧
                thumb_src = ml.thumb_path(src_root, sha)
                thumb_dst = ml.thumb_path(dst_root, sha)
                if thumb_src.is_file():
                    if thumb_dst.exists():
                        if move:
                            thumb_src.unlink()
                    else:
                        thumb_dst.parent.mkdir(parents=True, exist_ok=True)
                        if move:
                            _move_file(thumb_src, thumb_dst)
                        else:
                            _copy_file(thumb_src, thumb_dst)
                copied.append(entry)
            _merge_tags(dst_conn, sha, entry["tags"])
            dst_conn.commit()
        except OSError as exc:
            dst_conn.rollback()
            failed.append({"sha256": sha, "src": entry.get("src_rel"),
                           "dst": entry.get("dst_rel"), "error": str(exc)})
        _emit("copy", {"done": idx, "total": total, "failed": len(failed),
                       "name": entry.get("name") or Path(entry["dst_rel"]).name})

    try:
        dst_conn.commit()
    except sqlite3.DatabaseError:
        pass

    purge = {"removed_paths": 0, "removed_thumbs": 0, "shas": [], "freed": 0,
             "failed": []}
    if move and (copied or merged):
        # mv 语义：只要目标库已有该内容（含 merge 条目），源库这份也要清掉
        _emit("purge", {"total": len(copied) + len(merged)})
        purge = ml.purge_contents(src_conn, src_root,
                                  [e["sha256"] for e in copied + merged],
                                  permanent=False)
        # 已 move 走的那条 path 不在源库了，purge 统计不到，补上它的体积
        purge["freed"] = int(purge.get("freed") or 0) + sum(
            int(e.get("size") or 0) for e in copied)
    return {"copied": len(copied), "merged": len(merged),
            "bytes": sum(int(e.get("size") or 0) for e in copied),
            "failed": failed, "purged": purge, "mode": mode,
            "target": str(dst_root),
            "tags": plan.get("tags") or [], "skipped": plan.get("skipped") or {}}
