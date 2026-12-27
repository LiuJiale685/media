#!/usr/bin/env python3
"""下载目录 → 媒体库回灌工具。

下载端与媒体库分目录后（下载端写 A 库 index.sqlite + 文件，媒体端只写 B 库
media.sqlite），本工具把下载暂存目录里的新内容搬进媒体库：

    python sync_to_media.py ingest <下载暂存目录> [--library 库] [--dry-run] [--no-move]
        只处理下载暂存目录里**当前实际存在**的媒体文件：按相对路径搬进媒体库，
        并补 B 行、messages.jsonl、deleted_messages。A 库只用来查元数据，
        历史记录不参与判定，因此不会重复报「缺文件跳过」。执行前请关闭媒体服务。

媒体页「导入下载」按钮调用的就是本文件的 run_ingest（见 media_service 的
TelegramIngestJob），下载目录由媒体端配置（libraries.json 的 telegram_source_dir）。

库参数可省略（默认活跃库）；也可传库 id 或目录路径。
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

try:  # 保险箱（方案 §5.2）：搬进加密库必须落密文
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover
    vault_runtime = None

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
# caption 种子标签（新增 B 行时把描述里的标签作为初始标签）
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


# --------------------------------------------------------------------------- #
# ingest：下载暂存库（A + 文件）→ 媒体库（搬文件/缩略图 + 补 B 行 + messages）
# --------------------------------------------------------------------------- #
MESSAGES_NAME = "messages.jsonl"
# 扫描源目录时跳过的非媒体文件（库文件 / 消息流水 / 原始快照）
_SKIP_NAMES = {MESSAGES_NAME.lower(), "raw_messages.jsonl"}
_SKIP_SUFFIXES = (".sqlite", ".sqlite-wal", ".sqlite-shm", ".sqlite-journal", ".db")


def _rel_key(rel: str) -> str:
    """路径查表键：统一成 / 分隔，兼容 A 库写 \\ 而扫描得到 / 的情况。"""
    return rel.replace("\\", "/").strip()


def scan_source_media_files(source: Path) -> list[Path]:
    """列出源目录里当前实际存在的媒体文件（递归，跳过 .thumbs / 库文件 / 消息流水）。"""
    out: list[Path] = []
    for p in sorted(source.rglob("*")):
        try:
            if not p.is_file():
                continue
        except OSError:
            continue
        rel = p.relative_to(source)
        if any(part.startswith(".") for part in rel.parts):
            continue  # .thumbs / 隐藏文件
        name = p.name.lower()
        if name in _SKIP_NAMES or name.startswith("raw_messages."):
            continue
        if name.endswith(_SKIP_SUFFIXES) or name.endswith(("-wal", "-shm")):
            continue
        out.append(p)
    return out


def load_a_files_by_path(a_conn: sqlite3.Connection, a_cols: set[str]) -> dict[str, dict]:
    """把 A 库 files 读进内存（仅为按 path 查元数据，不参与判定）。"""
    out: dict[str, dict] = {}
    for r in a_conn.execute(f"SELECT {','.join(a_cols)} FROM files"):
        row = dict(zip(a_cols, r))
        rel = row.get("path") or ""
        if rel:
            out[_rel_key(rel)] = row
    return out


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
        if vault_runtime is not None and vault_runtime.is_vault_file(path):
            return vault_runtime.sha256_plain_file(path)
        return ml.sha256_file(path)
    except Exception:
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


def _find_b_row(b_conn: sqlite3.Connection, rel: str) -> tuple[str | None, str]:
    """按 path 查 B 行，兼容 \\ 与 / 两种分隔符；返回 (实际 path, sha256)。"""
    for cand in dict.fromkeys((rel, rel.replace("\\", "/"), rel.replace("/", "\\"))):
        row = b_conn.execute("SELECT sha256 FROM files WHERE path=?", (cand,)).fetchone()
        if row is not None:
            return cand, row[0] or ""
    return None, ""


def _write_b_row(b_conn: sqlite3.Connection, target_rel: str, row: dict,
                 shared: list[str], *, seed: bool) -> None:
    """写入/更新一条 B 行（source=telegram, state=local）。"""
    sha = row.get("sha256") or ""
    existing = b_conn.execute(
        "SELECT 1 FROM files WHERE path=?", (target_rel,)).fetchone()
    if existing is None:
        cols = ["path", *shared, "state", "source"]
        vals = [target_rel, *[row.get(c) for c in shared],
                ml.FILE_STATE_LOCAL, ml.SOURCE_TELEGRAM]
        b_conn.execute(
            f"INSERT OR REPLACE INTO files({','.join(cols)}) "
            f"VALUES({','.join('?' * len(cols))})", vals)
        if seed:
            _seed_tags_from_caption(b_conn, sha, row.get("caption"))
    else:
        b_conn.execute(
            f"UPDATE files SET {','.join(f'{c}=?' for c in shared)} WHERE path=?",
            [row.get(c) for c in shared] + [target_rel])


def _move_file(src: Path, dst: Path) -> None:
    """同卷秒级移动；跨卷退化为复制后删除。失败向上抛 OSError。

    保险箱（方案 §5.2）：目标库是加密库时不能在移动后留下明文，
    走 vault 的「解密→写→加密」搬运；同库内 rename 仍是零拷贝。
    """
    if vault_runtime is not None and (vault_runtime.is_vaulted(src)
                                      or vault_runtime.is_vaulted(dst)):
        vault_runtime.move_file(src, dst)
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))


def _move_thumb(source: Path, out_dir: Path, sha: str, summary: dict) -> None:
    thumb_src = ml.thumb_path(source, sha)
    if not thumb_src.is_file():
        return
    thumb_dst = ml.thumb_path(out_dir, sha)
    if thumb_dst.exists():
        try:
            thumb_src.unlink()
        except OSError:
            pass
    else:
        try:
            _move_file(thumb_src, thumb_dst)
        except OSError:
            return
    summary["thumbs"] += 1


def _handle_one_file(src_file: Path, rel: str, row: dict, source: Path, out_dir: Path,
                     b_conn: sqlite3.Connection, b_cols: set[str], shared: list[str],
                     summary: dict, path_map: dict[str, str], *,
                     dry_run: bool, move: bool) -> None:
    """处理一个源目录现存媒体文件（§3.3 判定矩阵 + §3.4 先记账后搬）。"""
    sha = row.get("sha256") or ""
    b_rel, b_sha = _find_b_row(b_conn, rel)
    same_sha = b_rel is not None and b_sha == sha
    dst_file = out_dir / rel

    # 已回灌且目标在位：清掉源副本（move 时）或跳过
    if same_sha and dst_file.is_file():
        if move and src_file.is_file():
            summary["deduped"] += 1
            if not dry_run:
                try:
                    src_file.unlink()
                except OSError:
                    pass
        else:
            summary["skipped"] += 1
        return

    # 目标路径：B 同 path 不同内容 → 先改名；若磁盘仍被占用，下面再换一个
    target_rel = rel
    if b_rel is not None and not same_sha:
        target_rel = _unique_rel(out_dir, b_conn, rel, sha)
    dst_file = out_dir / target_rel
    if target_rel != rel:
        path_map[_rel_key(rel)] = target_rel

    action = "updated" if _find_b_row(b_conn, target_rel)[0] is not None else "added"

    # 目标已有同内容：不重复搬运，只补/更新记账后删掉源副本
    if dst_file.is_file() and sha and _file_sha(dst_file) == sha:
        summary[action] += 1
        summary["deduped"] += 1
        if dry_run:
            return
        _write_b_row(b_conn, target_rel, row, shared, seed=(action == "added"))
        b_conn.commit()
        if move:
            try:
                src_file.unlink()
            except OSError:
                pass
        _move_thumb(source, out_dir, sha, summary)
        return

    if dst_file.exists():
        target_rel = _unique_rel(out_dir, b_conn, target_rel, sha)
        dst_file = out_dir / target_rel
        if target_rel != rel:
            path_map[_rel_key(rel)] = target_rel
        action = "updated" if _find_b_row(b_conn, target_rel)[0] is not None else "added"

    if dry_run:
        summary[action] += 1
        summary["moved"] += 1
        if target_rel != rel:
            summary["renamed"] += 1
        return

    # 1. 先记账（同 path 覆盖/改名新增；原 path 的旧行在改名时保留）
    prev = None
    if b_rel is not None and b_rel == target_rel:
        r = b_conn.execute(
            f"SELECT {','.join(b_cols)} FROM files WHERE path=?", (b_rel,)).fetchone()
        if r is not None:
            prev = dict(zip(b_cols, r))
    _write_b_row(b_conn, target_rel, row, shared, seed=(action == "added"))
    b_conn.commit()

    # 2. 再搬文件；失败回滚 B 行
    if move:
        try:
            _move_file(src_file, dst_file)
        except OSError as exc:
            b_conn.execute("DELETE FROM files WHERE path=?", (target_rel,))
            if prev is not None:
                cols = list(prev)
                b_conn.execute(
                    f"INSERT OR REPLACE INTO files({','.join(cols)}) "
                    f"VALUES({','.join('?' * len(cols))})",
                    [prev[c] for c in cols])
            b_conn.commit()
            summary["failed"].append({"path": rel, "error": str(exc)})
            path_map.pop(_rel_key(rel), None)
            return
        summary["moved"] += 1
        if target_rel != rel:
            summary["renamed"] += 1
    else:
        summary["moved"] += 1
        if target_rel != rel:
            summary["renamed"] += 1

    # 3. 缩略图
    if sha:
        _move_thumb(source, out_dir, sha, summary)
    summary[action] += 1


def run_ingest(source: Path | str, library: dict, *, dry_run: bool = False,
               move: bool = True, log_cb=None, progress_cb=None) -> dict:
    """把下载暂存目录里**现存**的媒体文件搬进媒体库，并同步非文件账本。

    增量口径（见 docs/plans/下载回灌增量口径改造方案.md）：
      - 只以源目录现存文件为驱动，A 库仅按 path 查元数据，历史记录不参与判定；
      - 因此不再产生「缺文件跳过」，被判重清理/冷存/移动导出/主动删除的记录不会复现；
      - 单条「先记账后搬」，搬失败回滚 B 行；@text / deleted_messages / messages.jsonl
        按 A/B 差集同步。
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
        a_rows = load_a_files_by_path(a_conn, a_cols)
        deleted = ([(r[0], r[1]) for r in
                    a_conn.execute("SELECT msg_id, deleted_at FROM deleted_messages")]
                   if _table_exists(a_conn, "deleted_messages") else [])
    finally:
        a_conn.close()

    source_files = scan_source_media_files(source)
    src_messages = _read_messages(source / MESSAGES_NAME)
    dst_messages = _read_messages(out_dir / MESSAGES_NAME)
    out_dir.mkdir(parents=True, exist_ok=True)
    b_conn = ml.open_b_db(out_dir / ml.MEDIA_DB_NAME)
    summary = {"source": str(source), "library": str(out_dir),
               "source_files": len(source_files), "source_rows": len(a_rows),
               "added": 0, "updated": 0, "skipped": 0, "moved": 0, "renamed": 0,
               "deduped": 0, "missing": [], "thumbs": 0, "messages": 0,
               "deleted": 0, "texts": 0, "unrecorded": [], "failed": [],
               "dry_run": dry_run}
    path_map: dict[str, str] = {}
    try:
        b_cols = ml._files_columns(b_conn)
        shared = [c for c in a_cols if c in b_cols and c != "path"]

        for idx, src_file in enumerate(source_files, 1):
            rel_key = _rel_key(src_file.relative_to(source).as_posix())
            row = a_rows.get(rel_key)
            if row is None:
                summary["unrecorded"].append(rel_key)
                continue
            rel = row.get("path") or rel_key
            _handle_one_file(src_file, rel, row, source, out_dir, b_conn, b_cols,
                             shared, summary, path_map, dry_run=dry_run, move=move)
            if progress_cb and idx % 50 == 0:
                progress_cb(idx, len(source_files))

        # 非文件账本 1：@text/ 纯文本记录（A 有、B 无才补）
        for row in a_rows.values():
            rel = row.get("path") or ""
            if not rel.startswith("@text/"):
                continue
            sha = row.get("sha256") or ""
            b_rel, b_sha = _find_b_row(b_conn, rel)
            if b_rel is not None and b_sha == sha:
                continue
            summary["texts"] += 1
            if dry_run:
                continue
            _write_b_row(b_conn, rel, row, shared, seed=True)
        if not dry_run:
            b_conn.commit()

        # 非文件账本 2：deleted_messages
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

        # 非文件账本 3：messages.jsonl（按 msg_id 差集追加深层，file.path 经 path_map 修正）
        new_msgs = sorted(mid for mid in src_messages if mid not in dst_messages)
        if new_msgs and not dry_run:
            out_dir.mkdir(parents=True, exist_ok=True)
            with (out_dir / MESSAGES_NAME).open("a", encoding="utf-8") as fh:
                for mid in new_msgs:
                    rec = dict(src_messages[mid])
                    info = rec.get("file")
                    if isinstance(info, dict):
                        old_rel = info.get("path")
                        new_rel = (path_map.get(old_rel)
                                   or path_map.get(_rel_key(old_rel or "")))
                        if new_rel:
                            info = dict(info)
                            info["path"] = new_rel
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
    log(f"源文件：{summary['source_files']}  新增：{summary['added']}  "
        f"更新：{summary['updated']}  跳过：{summary['skipped']}")
    log(f"搬文件：{summary['moved']}（改名 {summary['renamed']}，同内容清理 "
        f"{summary['deduped']}）  缩略图：{summary['thumbs']}  "
        f"消息：{summary['messages']}  文本：{summary['texts']}  "
        f"云端已删：{summary['deleted']}")
    if summary["failed"]:
        log(f"搬文件失败：{len(summary['failed'])} 条（B 行已回滚，源文件保留）")
        for item in summary["failed"][:10]:
            log(f"  [失败] {item['path']}：{item['error']}")
    if summary["unrecorded"]:
        log(f"未登记 A 库记录：{len(summary['unrecorded'])} 条（源文件保留，下次回灌自动补上）")
        for rel in summary["unrecorded"][:10]:
            log(f"  [未登记] {rel}")
    if dry_run:
        log("--dry-run：未写入任何变更、未搬任何文件")
    return summary


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def main() -> None:
    ap = argparse.ArgumentParser(description="下载目录 → 媒体库回灌")
    sub = ap.add_subparsers(dest="cmd")
    p_in = sub.add_parser("ingest", help="下载暂存目录 → 媒体库：搬文件/缩略图并补 B 行")
    p_in.add_argument("source", help="下载暂存目录（含 index.sqlite、messages.jsonl）")
    p_in.add_argument("--library", help="目标媒体库 id 或路径（默认活跃库）")
    p_in.add_argument("--dry-run", action="store_true", help="只报告不写入、不搬文件")
    p_in.add_argument("--no-move", action="store_true",
                      help="只补记录不搬文件（应急，文件留在暂存目录）")
    args = ap.parse_args()

    if args.cmd != "ingest":
        ap.error("请指定子命令：ingest")
        return
    lib = resolve_library(args.library)
    run_ingest(args.source, lib, dry_run=args.dry_run, move=not args.no_move)


if __name__ == "__main__":
    main()
