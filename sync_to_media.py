#!/usr/bin/env python3
"""A→B 同步工具（方案 §2.1 规则 3）。

拆库后两个库各管一摊：
  - A 库 index.sqlite：下载流水（身份行，不可变）；下载端只写这里。
  - B 库 media.sqlite：媒体业务（state/archive_id/tags/缩略图/归档账本）。
新下载只落 A，媒体浏览页在同步前看不到（已接受的新鲜度延迟）。

本工具三个子命令：

    python sync_to_media.py split [库]
        一次性把旧单库（含 state/tags 等业务列的 index.sqlite）拆成
        A 身份库 index.sqlite + B 业务库 media.sqlite。文件本体与 .thumbs 零搬迁。

    python sync_to_media.py sync [库] [--dry-run]
        按 path 主键幂等 upsert A 身份行 → B；新增行把 caption 标签作为初始 tags。
        输出「新增/更新/跳过/冲突」对账摘要。失败整批重跑幂等。

    python sync_to_media.py ingest <下载暂存目录> [--library 库] [--dry-run] [--no-move]
        下载端与媒体库分目录后的回灌：把下载暂存目录（只含 A 库与文件）里的新文件、
        缩略图按相对路径搬进媒体库，并补 B 行、messages.jsonl、deleted_messages。
        幂等：搬完后源文件消失，B 行已存在的下次直接跳过。执行前请关闭媒体服务。

判重只看 A 库记录：只要 A 有记录即视为已下载，不 stat 磁盘。

库参数可省略（默认活跃库）；也可传库 id 或目录路径。执行前请关闭服务进程，
避免与下载/归档任务并发写同一库。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import media_store as ml

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 库解析
# --------------------------------------------------------------------------- #
def resolve_library(arg: str | None) -> dict:
    """按 id / 路径解析库；省略时取活跃库。"""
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


def _log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- #
# sync：A 身份行 → B（按 path 幂等 upsert）
# --------------------------------------------------------------------------- #
def _seed_tags_from_caption(b_conn: sqlite3.Connection, sha: str | None,
                            caption: str | None) -> None:
    """把 caption 里的标签作为 B 的初始 tags（仅新增行用，不覆盖手动标签）。

    写入前先查 tag_aliases 把迁过级的旧标签映射到新路径，再展开祖先（方案 §3.5）。
    """
    if not sha:
        return
    tags = [tag for tag in ml.expand_tags(
        ml.lookup_tag_aliases(b_conn, ml.extract_tags(caption or ""))) if tag]
    ml.write_file_tags(b_conn, sha, tags)
    tags = [r[0] for r in b_conn.execute(
        "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", (sha,))]
    b_conn.execute("UPDATE files SET tags=? WHERE sha256=?", (",".join(tags), sha))


def run_sync(library: dict, *, dry_run: bool = False, log_cb=None) -> dict:
    """执行（或预演）A→B 同步；返回对账摘要。"""
    log = log_cb or _log
    out_dir = ml.library_out_dir(library)
    a_path = out_dir / ml.DB_NAME
    if not a_path.is_file():
        raise SystemExit(f"A 库不存在：{a_path}（无下载记录可同步）")

    # A 库只读打开（方案 §10.3 阶段 0 第 3 步）：同步是单向读 A，不得触发任何建表/迁移写入。
    a_conn = sqlite3.connect(f"file:{a_path.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        a_cols = ml._files_columns(a_conn)
        rows = [dict(zip(a_cols, r)) for r in
                a_conn.execute(f"SELECT {','.join(a_cols)} FROM files")]
        deleted = ([(r[0], r[1]) for r in
                    a_conn.execute("SELECT msg_id, deleted_at FROM deleted_messages")]
                   if _table_exists(a_conn, "deleted_messages") else [])
    finally:
        a_conn.close()

    b_path = out_dir / ml.MEDIA_DB_NAME
    b_conn = ml.open_b_db(b_path)
    summary = {"library": str(out_dir), "source": len(rows), "added": 0,
               "updated": 0, "skipped": 0, "conflicts": [], "deleted_added": 0,
               "dry_run": dry_run}
    try:
        b_cols = ml._files_columns(b_conn)
        # 只写两库都有的身份列；state 等业务列不在此覆盖
        shared = [c for c in a_cols if c in b_cols and c != "path"]
        for row in rows:
            path = row["path"]
            existing = b_conn.execute(
                "SELECT sha256, " + ",".join(shared) + " FROM files WHERE path=?",
                (path,)).fetchone()
            if existing is None:
                vals = {c: row.get(c) for c in shared}
                vals["state"] = ml.FILE_STATE_LOCAL
                cols = ["path", *shared, "state"]
                ph = ",".join("?" * len(cols))
                b_conn.execute(f"INSERT INTO files({','.join(cols)}) VALUES({ph})",
                               [path, *[vals[c] for c in shared], vals["state"]])
                _seed_tags_from_caption(b_conn, row.get("sha256"), row.get("caption"))
                summary["added"] += 1
                continue
            old = dict(zip(["sha256", *shared], existing))
            if (old.get("sha256") or "") != (row.get("sha256") or ""):
                # 同一 path 身份不一致：不静默覆盖 B 的既有归属，交人工判断
                summary["conflicts"].append(path)
                continue
            if all(old.get(c) == row.get(c) for c in shared):
                summary["skipped"] += 1
                continue
            sets = ",".join(f"{c}=?" for c in shared)
            b_conn.execute(f"UPDATE files SET {sets} WHERE path=?",
                           [row.get(c) for c in shared] + [path])
            summary["updated"] += 1

        for msg_id, deleted_at in deleted:
            cur = b_conn.execute(
                "INSERT OR IGNORE INTO deleted_messages(msg_id, deleted_at) VALUES(?,?)",
                (msg_id, deleted_at))
            if cur.rowcount:
                summary["deleted_added"] += 1

        if dry_run:
            b_conn.rollback()
        else:
            b_conn.commit()
    finally:
        b_conn.close()

    log(f"\n===== A→B 同步{'（预演）' if dry_run else ''} =====")
    log(f"库：{out_dir}")
    log(f"源 A 记录：{summary['source']}")
    log(f"新增：{summary['added']}  更新：{summary['updated']}  "
        f"跳过：{summary['skipped']}  冲突：{len(summary['conflicts'])}")
    log(f"云端已删同步：{summary['deleted_added']}")
    for path in summary["conflicts"]:
        log(f"  [冲突] {path}（A/B sha256 不一致，未覆盖）")
    if dry_run:
        log("--dry-run：未写入任何变更")
    return summary


# --------------------------------------------------------------------------- #
# ingest：下载暂存库（A + 文件）→ 媒体库（搬文件/缩略图 + 补 B 行 + messages）
# --------------------------------------------------------------------------- #
MESSAGES_NAME = "messages.jsonl"


def _read_messages(path: Path) -> dict[int, dict]:
    """逐行读取 messages.jsonl，返回 {msg_id: record}；坏行跳过。"""
    out: dict[int, dict] = {}
    if not path.is_file():
        return out
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                out[int(rec["id"])] = rec
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
    return out


def _file_sha(path: Path) -> str | None:
    try:
        return ml.sha256_file(path)
    except OSError:
        return None


def _unique_rel(out_dir: Path, b_conn: sqlite3.Connection, rel: str, sha: str | None) -> str:
    """同名路径被占用（磁盘或 B 库）时追加 _n；同内容可直接复用该路径。"""
    stem = Path(rel)
    cand = rel
    n = 1
    while True:
        exists = (out_dir / cand).exists()
        row = b_conn.execute("SELECT sha256 FROM files WHERE path=?", (cand,)).fetchone()
        if not exists and row is None:
            return cand
        if sha:
            if exists and _file_sha(out_dir / cand) == sha:
                return cand
            if not exists and row is not None and (row[0] or "") == sha:
                return cand
        cand = str(stem.with_name(f"{stem.stem}_{n}{stem.suffix}"))
        n += 1


def run_ingest(source: Path | str, library: dict, *, dry_run: bool = False,
               move: bool = True, log_cb=None) -> dict:
    """把下载暂存目录的新文件/缩略图搬进媒体库，并补 B 行与消息记录。

    源目录只需有 index.sqlite(A) 与（可选的）messages.jsonl、media/、.thumbs/；
    目标库按 path 主键幂等 upsert。规则见 docs/plans/下载与媒体目录拆分方案.md §4.4：
      - 目标 B 已有同 path 同 sha 且文件在位 → 跳过；
      - 同名不同内容 → 自动改名 `<stem>_n<suffix>` 后入库；
      - 源文件缺失但目标文件在（上次搬到一半）→ 只补 B 行；
      - 两边都没有文件 → missing，不写库。
    move=False 时只补记录不搬文件（应急）。执行前应关闭媒体服务。
    """
    log = log_cb or _log
    source = ml.normalize_lib_path(source)
    out_dir = ml.library_out_dir(library)
    if source == out_dir:
        raise SystemExit("源目录与目标库相同，无需 ingest。")
    a_path = source / ml.DB_NAME
    if not a_path.is_file():
        raise SystemExit(f"源 A 库不存在：{a_path}")

    a_conn = sqlite3.connect(f"file:{a_path.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        a_cols = ml._files_columns(a_conn)
        rows = [dict(zip(a_cols, r)) for r in
                a_conn.execute(f"SELECT {','.join(a_cols)} FROM files")]
        deleted = ([(r[0], r[1]) for r in
                    a_conn.execute("SELECT msg_id, deleted_at FROM deleted_messages")]
                   if _table_exists(a_conn, "deleted_messages") else [])
    finally:
        a_conn.close()

    src_messages = _read_messages(source / MESSAGES_NAME)
    dst_messages = _read_messages(out_dir / MESSAGES_NAME)
    out_dir.mkdir(parents=True, exist_ok=True)
    b_conn = ml.open_b_db(out_dir / ml.MEDIA_DB_NAME)
    summary = {"source": str(source), "library": str(out_dir), "source_rows": len(rows),
               "added": 0, "updated": 0, "skipped": 0, "moved": 0, "renamed": 0,
               "deduped": 0, "missing": [], "thumbs": 0, "messages": 0,
               "deleted": 0, "dry_run": dry_run}
    path_map: dict[str, str] = {}
    try:
        b_cols = ml._files_columns(b_conn)
        shared = [c for c in a_cols if c in b_cols and c != "path"]
        changed = 0
        for row in rows:
            rel = row.get("path") or ""
            if not rel:
                continue
            sha = row.get("sha256") or ""
            is_text = rel.startswith("@text/")
            dst_file = out_dir / rel
            src_file = source / rel
            existing = b_conn.execute(
                "SELECT sha256 FROM files WHERE path=?", (rel,)).fetchone()
            same_sha = existing is not None and (existing[0] or "") == sha
            if same_sha and (is_text or dst_file.is_file()):
                # 目标已有同 path 同内容：暂存目录里若还留着副本就清掉，避免双份
                if not is_text and move and src_file.is_file():
                    summary["deduped"] += 1
                    if not dry_run:
                        try:
                            src_file.unlink()
                        except OSError:
                            pass
                else:
                    summary["skipped"] += 1
                continue

            target_rel = rel
            if existing is not None and not same_sha:
                target_rel = _unique_rel(out_dir, b_conn, rel, sha)
            dst_file = out_dir / target_rel

            if not is_text:
                if src_file.is_file():
                    same_at_dst = (dst_file.is_file() and sha
                                   and _file_sha(dst_file) == sha)
                    if same_at_dst:
                        # 目标已有同内容：不重复占空间，删掉暂存副本
                        summary["deduped"] += 1
                        if move and not dry_run:
                            try:
                                src_file.unlink()
                            except OSError:
                                pass
                    else:
                        if dst_file.exists():
                            target_rel = _unique_rel(out_dir, b_conn, target_rel, sha)
                            dst_file = out_dir / target_rel
                        if not dry_run:
                            dst_file.parent.mkdir(parents=True, exist_ok=True)
                            if move:
                                try:  # 同卷秒级移动；跨卷退化为复制后删除
                                    os.replace(src_file, dst_file)
                                except OSError:
                                    shutil.move(str(src_file), str(dst_file))
                        summary["moved"] += 1
                        if target_rel != rel:
                            summary["renamed"] += 1
                        path_map[rel] = target_rel
                elif dst_file.is_file():
                    pass  # 上次已搬完、只差记账
                else:
                    summary["missing"].append(rel)
                    continue

            action = "updated" if (existing is not None and target_rel == rel) else "added"
            summary[action] += 1
            if action == "added" or target_rel != rel:
                path_map[rel] = target_rel
            if dry_run:
                continue

            if action == "added":
                cols = ["path", *shared, "state", "source"]
                vals = [target_rel, *[row.get(c) for c in shared],
                        ml.FILE_STATE_LOCAL, ml.SOURCE_TELEGRAM]
                b_conn.execute(
                    f"INSERT OR REPLACE INTO files({','.join(cols)}) "
                    f"VALUES({','.join('?' * len(cols))})", vals)
                _seed_tags_from_caption(b_conn, sha, row.get("caption"))
            else:
                b_conn.execute(
                    f"UPDATE files SET {','.join(f'{c}=?' for c in shared)} WHERE path=?",
                    [row.get(c) for c in shared] + [target_rel])

            if sha and not is_text:
                thumb_src = ml.thumb_path(source, sha)
                thumb_dst = ml.thumb_path(out_dir, sha)
                if thumb_src.is_file():
                    if thumb_dst.exists():
                        try:
                            thumb_src.unlink()
                        except OSError:
                            pass
                    else:
                        thumb_dst.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            os.replace(thumb_src, thumb_dst)
                        except OSError:
                            shutil.move(str(thumb_src), str(thumb_dst))
                    summary["thumbs"] += 1

            changed += 1
            if changed % 50 == 0:
                b_conn.commit()

        for msg_id, deleted_at in deleted:
            seen = b_conn.execute(
                "SELECT 1 FROM deleted_messages WHERE msg_id=?", (msg_id,)).fetchone()
            if seen is not None:
                continue
            if dry_run:
                summary["deleted"] += 1
                continue
            b_conn.execute(
                "INSERT OR IGNORE INTO deleted_messages(msg_id, deleted_at) VALUES(?,?)",
                (msg_id, deleted_at))
            summary["deleted"] += 1

        new_msgs = sorted(mid for mid in src_messages if mid not in dst_messages)
        if new_msgs and not dry_run:
            out_dir.mkdir(parents=True, exist_ok=True)
            with (out_dir / MESSAGES_NAME).open("a", encoding="utf-8") as fh:
                for mid in new_msgs:
                    rec = dict(src_messages[mid])
                    info = rec.get("file")
                    if isinstance(info, dict):
                        old_rel = info.get("path")
                        if old_rel in path_map:
                            info = dict(info)
                            info["path"] = path_map[old_rel]
                            rec["file"] = info
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        summary["messages"] = len(new_msgs)

        if dry_run:
            b_conn.rollback()
        else:
            b_conn.commit()
    finally:
        b_conn.close()

    log(f"\n===== 下载目录回灌{'（预演）' if dry_run else ''} =====")
    log(f"源：{source}")
    log(f"库：{out_dir}")
    log(f"源 A 记录：{summary['source_rows']}  新增：{summary['added']}  "
        f"更新：{summary['updated']}  跳过：{summary['skipped']}")
    log(f"搬文件：{summary['moved']}（改名 {summary['renamed']}，同内容清理 "
        f"{summary['deduped']}）  缩略图：{summary['thumbs']}  "
        f"消息：{summary['messages']}  云端已删：{summary['deleted']}")
    if summary["missing"]:
        log(f"缺文件跳过：{len(summary['missing'])} 条")
        for rel in summary["missing"][:10]:
            log(f"  [缺文件] {rel}")
    if dry_run:
        log("--dry-run：未写入任何变更、未搬任何文件")
    return summary


# --------------------------------------------------------------------------- #
# split：旧单库 index.sqlite → A（身份行）+ B（业务行/业务表）一次性拆分
# --------------------------------------------------------------------------- #
def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _open_a_for_migration(a_path: Path) -> sqlite3.Connection:
    """以可写连接打开 A 库，供 `split` 重建身份表结构（一次性存量迁移专用）。"""
    conn = sqlite3.connect(a_path, timeout=10)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.DatabaseError:
        pass
    return conn


def run_split(library: dict, *, log_cb=None) -> dict:
    """把旧单库（含业务列）拆成 A 身份库 + B 业务库；文件本体与 .thumbs 零搬迁。

    幂等：已拆分的库（有 media.sqlite）默认跳过，除非 B 为空。本操作直接操作 A 的
    files 表结构（删业务列重建），风险较高——调用前务必关闭所有使用该库的进程。
    """
    log = log_cb or _log
    out_dir = ml.library_out_dir(library)
    a_path = out_dir / ml.DB_NAME
    b_path = out_dir / ml.MEDIA_DB_NAME
    if not a_path.is_file():
        raise SystemExit(f"未找到旧单库：{a_path}")
    if b_path.is_file():
        b_conn = ml.open_b_db(b_path)
        n = b_conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        b_conn.close()
        if n:
            log(f"B 库已存在且非空（{n} 行），判定已拆分，跳过。")
            return {"library": str(out_dir), "skipped": True, "reason": "already_split"}

    src = sqlite3.connect(a_path)
    src.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in src.execute("PRAGMA table_info(files)")}
        if "state" not in cols:
            log("旧库无业务列（已是 A 身份库），无需拆分。")
            return {"library": str(out_dir), "skipped": True, "reason": "already_identity"}
        identity = [c for c in ml._FILES_IDENTITY_COLUMNS if c in cols]
        rows = [dict(r) for r in src.execute("SELECT * FROM files")]
        file_tags = ([tuple(r) for r in src.execute("SELECT sha256, tag FROM file_tags")]
                     if _table_exists(src, "file_tags") else [])
        tag_versions = ([dict(r) for r in src.execute("SELECT * FROM tag_versions")]
                        if _table_exists(src, "tag_versions") else [])
        archives = ([dict(r) for r in src.execute("SELECT * FROM archives")]
                    if _table_exists(src, "archives") else [])
        deleted = ([tuple(r) for r in src.execute("SELECT msg_id, deleted_at FROM deleted_messages")]
                   if _table_exists(src, "deleted_messages") else [])
        tag_aliases = ([tuple(r) for r in src.execute("SELECT src, target, created_at FROM tag_aliases")]
                       if _table_exists(src, "tag_aliases") else [])
    finally:
        src.close()

    # ---- B：全量身份列 + 业务列 ----
    b_conn = ml.open_b_db(b_path)
    try:
        b_cols = ml._files_columns(b_conn)
        shared = [c for c in rows[0].keys() if rows and c in b_cols] if rows else []
        for row in rows:
            vals = [row.get(c) for c in shared]
            ph = ",".join("?" * len(shared))
            b_conn.execute(f"INSERT OR REPLACE INTO files({','.join(shared)}) VALUES({ph})", vals)
        for sha, tag in file_tags:
            b_conn.execute("INSERT OR IGNORE INTO file_tags(sha256, tag) VALUES(?,?)", (sha, tag))
        for row in tag_versions:
            keys = [k for k in row.keys() if k in
                    ("created_at", "action", "added", "removed", "changes", "affected")]
            b_conn.execute(
                f"INSERT INTO tag_versions({','.join(keys)}) VALUES({','.join('?'*len(keys))})",
                [row[k] for k in keys])
        for row in archives:
            keys = list(row.keys())
            b_conn.execute(
                f"INSERT OR REPLACE INTO archives({','.join(keys)}) VALUES({','.join('?'*len(keys))})",
                [row[k] for k in keys])
        for msg_id, deleted_at in deleted:
            b_conn.execute("INSERT OR IGNORE INTO deleted_messages(msg_id, deleted_at) VALUES(?,?)",
                           (msg_id, deleted_at))
        for src_tag, target_tag, created_at in tag_aliases:
            b_conn.execute(
                "INSERT OR IGNORE INTO tag_aliases(src, target, created_at) VALUES(?,?,?)",
                (src_tag, target_tag, created_at))
        b_conn.commit()
    finally:
        b_conn.close()

    # ---- A：删业务列，重建为身份库 ----
    # `split` 是媒体端持有的一次性存量迁移工具（方案 §10.3 阶段 0 第 3 步只约束 `sync`
    # 只读 A）；这里必须写 A，故就地直连打开，不经任何一端的 open_a_db。
    a_conn = _open_a_for_migration(a_path)
    try:
        a_conn_identity = [c for c in identity if c in ml._files_columns(a_conn)]
        a_conn.execute("ALTER TABLE files RENAME TO files_old")
        a_conn.executescript(ml._A_FILES_TABLE_DDL)
        ph = ",".join("?" * len(a_conn_identity))
        a_conn.execute(
            f"INSERT INTO files({','.join(a_conn_identity)}) "
            f"SELECT {','.join(a_conn_identity)} FROM files_old")
        a_conn.execute("DROP TABLE files_old")
        a_conn.commit()
    finally:
        a_conn.close()

    result = {"library": str(out_dir), "skipped": False, "files": len(rows),
              "file_tags": len(file_tags), "archives": len(archives),
              "deleted": len(deleted), "tag_aliases": len(tag_aliases)}
    log("\n===== 旧单库拆分 =====")
    log(f"库：{out_dir}")
    log(f"files：{len(rows)} 行 → A（身份列）+ B（全量）；"
        f"file_tags：{len(file_tags)}  archives：{len(archives)}  deleted：{len(deleted)}")
    log("完成。文件本体与 .thumbs 未搬迁。")
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description="A→B 同步 / 存量库拆分（媒体库剥离）")
    sub = ap.add_subparsers(dest="cmd")
    p_sync = sub.add_parser("sync", help="A 身份行 → B 幂等 upsert")
    p_sync.add_argument("library", nargs="?", help="库 id 或路径（默认活跃库）")
    p_sync.add_argument("--dry-run", action="store_true", help="只报告不写入")
    p_sp = sub.add_parser("split", help="旧单库 index.sqlite → A 身份库 + B 业务库（一次性）")
    p_sp.add_argument("library", nargs="?", help="库 id 或路径（默认活跃库）")
    p_in = sub.add_parser("ingest", help="下载暂存目录 → 媒体库：搬文件/缩略图并补 B 行")
    p_in.add_argument("source", help="下载暂存目录（含 index.sqlite、messages.jsonl）")
    p_in.add_argument("--library", help="目标媒体库 id 或路径（默认活跃库）")
    p_in.add_argument("--dry-run", action="store_true", help="只报告不写入、不搬文件")
    p_in.add_argument("--no-move", action="store_true",
                      help="只补记录不搬文件（应急，文件留在暂存目录）")
    args = ap.parse_args()

    cmd = args.cmd or "sync"
    if cmd == "split":
        lib = resolve_library(getattr(args, "library", None))
        run_split(lib)
    elif cmd == "ingest":
        lib = resolve_library(getattr(args, "library", None))
        run_ingest(args.source, lib, dry_run=args.dry_run, move=not args.no_move)
    else:
        lib = resolve_library(getattr(args, "library", None))
        run_sync(lib, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
