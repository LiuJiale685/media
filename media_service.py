#!/usr/bin/env python3
"""媒体服务：浏览/播放/打标/统计/冷归档/还原 + 库管理。

    python media_service.py            # 默认 http://127.0.0.1:8766（局域网用本机 IP:8766）
    python media_service.py --port 9000 --no-browser
    python media_service.py --host 127.0.0.1   # 仅本机访问
    python media_service.py --auth             # 启用登录门禁（默认免鉴权，见 AUTH_DISABLED_BY_DEFAULT）

与下载器服务（server.py, 8765）并列，独立端口、互不依赖、可单独启停。
本进程零 Telegram 依赖：只消费「库目录 + index.sqlite + 文件系统」，
不 import 下载端模块。方案见 docs/plans/媒体库剥离方案.md（归档仓保留完整设计文档）。

页面（各自闭环，侧边栏互链）：
    /viewer.html    媒体浏览（默认首页）
    /photo.html     沉浸看图（上下翻、缩放、组内缩略图）
    /archive.html   冷归档与还原
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import mimetypes
import os
import socket
import sqlite3
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import archive as cold_archive
import auth as auth_mod
import migrate_library
import media_store as ml
import visual_dedup

class _BodyRejected(Exception):
    """V-14：read_json 已发出 415，调用栈直接 unwind 回 do_POST。"""


try:  # 保险箱（方案 docs/plans/媒体库加密保险箱方案.md）是可选能力
    from vault import migrate as vault_migrate
    from vault import policy as vault_policy
    from vault import runtime as vault
    from vault.format import VaultFormatError
    from vault.vaultstore import (VaultBusy, VaultCorrupt, VaultError,
                                  VaultLocked, WrongPassword)
except Exception:  # pragma: no cover - 缺依赖时纯明文库照常工作
    vault = None
    vault_policy = None
    vault_migrate = None
    VaultCorrupt = VaultError

    class VaultLocked(Exception):
        pass

    class VaultBusy(Exception):
        pass

    class VaultError(Exception):
        pass

    class WrongPassword(VaultError):
        pass

    class VaultFormatError(Exception):
        pass

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"

UNTAGGED_TAG = "__untagged__"   # /api/files?tag=... 的哨兵值：筛选无标签文件
COLLECTION_NONE = "__none__"    # /api/files?collection=... 的哨兵值：筛选未收藏文件
COLLECTION_ANY = "__any__"      # 哨兵值：筛选已收藏（任意收藏夹）文件
MESSAGES_NAME = "messages.jsonl"  # 库内消息记录（补标建议的相册判定用）


# --------------------------------------------------------------------------- #
# 媒体库解析辅助（库注册表与解析函数都在 media_store，此处直接复用）
# --------------------------------------------------------------------------- #
lan_addresses = ml.lan_addresses
resolve_library = ml.resolve_library
online_libraries = ml.online_libraries
library_snapshot = ml.library_snapshot
date_bounds = ml.date_bounds
_connect = ml.connect_read   # 按库判定：加密库走 SQLCipher，明文库等价于 connect_db
_has_deleted_table = ml.has_deleted_table


def _ensure_row_factory(conn) -> None:
    """按连接类型设 Row（方案 §2.2）：sqlcipher 连接挂 sqlite3.Row 会抛 TypeError。"""
    if vault is not None:
        vault.ensure_row_factory(conn)
    else:
        conn.row_factory = sqlite3.Row


def load_records(path: Path) -> dict:
    """读取库内 messages.jsonl（逐行 JSON）；文件不存在按空处理。"""
    records: dict = {}
    if not path.exists():
        return records
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                records[rec["id"]] = rec
            except (json.JSONDecodeError, KeyError):
                continue
    return records


# --------------------------------------------------------------------------- #
# 数据库查询（按媒体库）
# --------------------------------------------------------------------------- #
def _remote_deleted_expr(conn: sqlite3.Connection, prefix: str = "f.") -> str:
    """「云端已删」标记表达式。deleted_messages 是纯 Telegram 语义（方案 §五），
    只对 source='telegram'（或无 source 列的老库）生效；导入等其它来源恒为未删。"""
    if not _has_deleted_table(conn):
        return "0"
    src = f"{prefix}source" if "source" in _file_columns(conn) else "'telegram'"
    return (f"EXISTS(SELECT 1 FROM deleted_messages d WHERE d.msg_id={prefix}msg_id "
            f"AND {src}='telegram')")


META_COLS = ("width", "height", "forward_from", "forward_from_id",
             "forward_date", "performer", "title",
             "thumb_state", "thumb_source", "source")


def _file_columns(conn: sqlite3.Connection) -> set[str]:
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(files)")}
    except sqlite3.DatabaseError:
        return set()


def _meta_select(conn: sqlite3.Connection, prefix: str = "f.") -> str:
    cols = _file_columns(conn)
    return "".join(f"{prefix}{c}," if c in cols else f"NULL AS {c}," for c in META_COLS)


def _has_dup_decisions(conn: sqlite3.Connection) -> bool:
    return _has_table(conn, "dup_decisions")


def _hidden_expr(conn: sqlite3.Connection, prefix: str = "f.") -> str:
    """「被视觉判重隐藏/清理」过滤片段（方案 §4.5）。

    存在性检查，表不存在（老库）时恒为真，兼容老库；作用于列表/统计/标签/关联四处
    同口径，避免「列表隐藏了点进去还能看到」。归档候选不过滤（不传本片段）。
    """
    if not _has_dup_decisions(conn):
        return "1"
    return (f"NOT EXISTS(SELECT 1 FROM dup_decisions d "
            f"WHERE d.sha256={prefix}sha256)")


def _build_clause(tag: str, kind: str, q: str, since: str | None = None,
                  until: str | None = None, grouped_id: int | None = None,
                  msg_id: int | None = None,
                  collection: str | None = None,
                  hidden_expr: str | None = None) -> tuple[str, list]:
    where, args = [], []
    if hidden_expr and hidden_expr != "1":
        where.append(hidden_expr)
    if kind:
        where.append("f.kind = ?")
        args.append(kind)
    if collection:
        if collection == COLLECTION_NONE:
            where.append(
                "NOT EXISTS(SELECT 1 FROM collection_files cf WHERE cf.sha256=f.sha256)")
        elif collection == COLLECTION_ANY:
            where.append(
                "EXISTS(SELECT 1 FROM collection_files cf WHERE cf.sha256=f.sha256)")
        else:
            where.append(
                "EXISTS(SELECT 1 FROM collection_files cf "
                "WHERE cf.sha256=f.sha256 AND cf.collection_id=?)")
            try:
                args.append(int(collection))
            except (TypeError, ValueError):
                args.append(-1)
    if tag:
        if tag == UNTAGGED_TAG:
            where.append(
                "NOT EXISTS(SELECT 1 FROM file_tags t WHERE t.sha256=f.sha256)")
        else:
            # 点父标签即含其整棵子树：tag = T 或 tag LIKE T/%
            where.append(
                "EXISTS(SELECT 1 FROM file_tags t WHERE t.sha256=f.sha256 "
                "AND (t.tag=? OR t.tag LIKE ? ESCAPE '\\'))")
            args.extend([tag, tag.replace("\\", "\\\\").replace("%", "\\%")
                         .replace("_", "\\_") + "/%"])
    if q:
        where.append("(f.name LIKE ? OR f.path LIKE ? OR f.caption LIKE ? OR f.tags LIKE ?)")
        args.extend([f"%{q}%"] * 4)
    if since:
        where.append("f.date >= ?")
        args.append(since)
    if until:
        where.append("f.date < ?")
        args.append(until)
    if grouped_id is not None:
        where.append("f.grouped_id = ?")
        args.append(grouped_id)
    if msg_id is not None:
        where.append("f.msg_id = ?")
        args.append(msg_id)
    return ("WHERE " + " AND ".join(where)) if where else "", args


RAND_MULT = 2654435761        # 斐波那契散列乘数
RAND_MOD = 2147483647         # 梅森素数：每步乘积都留在 int64 内，不触发 SQLite 浮点降级
FILE_KEY_MOD = 1000000007     # 文件键归一化模数，避免 63 位 id 溢出 int64


def _rand_key_expr(seed: int) -> str:
    """文件键 → 稳定伪随机序值。

    按「单个文件」随机：同一目录/相册里的文件各自拿到独立随机值，互不粘连，
    这样选了父标签后整棵子树的叶子文件是混在一起打散的。

    三步混合（乘散列 → 平方 → 乘 seed）：
      · 同 seed 跨页一致，可以直接交给 SQL 的 ORDER BY / LIMIT / OFFSET 分页；
      · seed 是乘进去的而不是加进去的，换 seed 得到的是真正重排，而不是整体平移。
    """
    key = f"({_file_key_expr()})"
    h1 = f"(({key} * {RAND_MULT}) % {RAND_MOD})"
    h2 = f"((({h1}) * ({h1})) % {RAND_MOD})"
    return f"(({h2} * {int(seed) % RAND_MOD}) % {RAND_MOD})"


def _file_key_expr() -> str:
    """文件键：msg_id 在库内唯一，直接作为每行的随机种子输入。

    先取模：导入库的 id 是毫秒时间戳量级，Telegram 的 msg_id 也很大，
    不取模会让后续乘散列溢出 int64 并被 SQLite 降级成浮点。
    """
    return f"(ABS(COALESCE(f.msg_id, 0)) % {FILE_KEY_MOD})"


def _rand_val(key: int, seed: int) -> int:
    h = (abs(int(key)) % RAND_MOD * RAND_MULT) % RAND_MOD
    h = (h * h) % RAND_MOD
    return (h * (int(seed) % RAND_MOD)) % RAND_MOD


def rand_file_key(item: dict, seed: int) -> tuple:
    """与 _rand_key_expr 对齐的 Python 版随机排序键（逐文件随机）。

    末尾带上 library_id / msg_id，保证多库聚合时全序确定、不随查询顺序抖动。
    """
    try:
        key = abs(int(item.get("msg_id") or 0)) % FILE_KEY_MOD
    except (TypeError, ValueError):
        key = 0
    return (_rand_val(key, seed), key, str(item.get("library_id") or ""),
            item.get("msg_id") or 0)


def _query_library(lib: dict, tag: str, kind: str, q: str,
                   since: str | None = None, until: str | None = None,
                   limit: int | None = None, offset: int = 0,
                   desc: bool = True, grouped_id: int | None = None,
                   msg_id: int | None = None,
                   dedupe: bool = False,
                   collection: str | None = None,
                   include_hidden: bool = False,
                   rand_seed: int | None = None,
                   sort_by: str = "date") -> tuple[int, list[dict]]:
    """查单个库：(匹配总数, 本页行)。limit=None 时只取总数。"""
    db_path = ml.library_db_path(lib)
    if not db_path.exists():
        return 0, []
    conn = _connect(db_path)
    try:
        has_coll = _has_table(conn, "collection_files")
        hidden = None if include_hidden else _hidden_expr(conn)
        clause, args = _build_clause(tag, kind, q, since, until, grouped_id, msg_id,
                                     collection if has_coll else None,
                                     hidden_expr=hidden)
        order = "DESC" if desc else "ASC"
        if dedupe:
            total = conn.execute(
                f"SELECT COUNT(DISTINCT f.sha256) FROM files f {clause}", args).fetchone()[0]
        else:
            total = conn.execute(f"SELECT COUNT(*) FROM files f {clause}", args).fetchone()[0]
        rows: list = []
        if limit is not None and total:
            gone = _remote_deleted_expr(conn)
            hidden_col = ("EXISTS(SELECT 1 FROM dup_decisions d WHERE d.sha256=f.sha256)"
                          if _has_dup_decisions(conn) else "0")
            where = clause[len("WHERE "):] if clause.startswith("WHERE ") else ""
            rep = ("f.msg_id IN "
                   f"(SELECT MIN(f.msg_id) FROM files f {clause} GROUP BY f.sha256)")
            cond = f"WHERE ({where}) AND {rep}" if where else f"WHERE {rep}"
            coll_expr = ("(SELECT GROUP_CONCAT(cf.collection_id, ',') FROM collection_files cf "
                         "WHERE cf.sha256=f.sha256)" if has_coll else "NULL")
            if rand_seed is None:
                field = {"size": "f.size", "name": "f.name"}.get(sort_by, "f.date")
                # msg_id 兜底保证同值时全序稳定，分页不重不漏
                order_by = f"{field} {order}, f.msg_id {order}"
            else:
                # 逐文件打乱：每个文件独立一个随机序值，组/目录不再成块粘连
                order_by = f"{_rand_key_expr(rand_seed)}, f.msg_id {order}"
            sql = (f"SELECT f.sha256,f.path,f.name,f.size,f.duration,f.mime,f.kind,f.msg_id,f.grouped_id,"
                   f"f.caption,f.tags,f.date,{_meta_select(conn)}{gone} AS remote_deleted,"
                   f"{hidden_col} AS hidden,"
                   f"f.state,f.archive_id,"
                   f"(SELECT COUNT(*) FROM files c WHERE c.sha256=f.sha256) AS copies,"
                   f"(SELECT GROUP_CONCAT(ft.tag, ',') FROM file_tags ft "
                   f"WHERE ft.sha256=f.sha256) AS tag_union,"
                   f"{coll_expr} AS collection_union "
                   f"FROM files f {cond if dedupe else clause} "
                   f"ORDER BY {order_by} LIMIT ? OFFSET ?")
            sql_args = args + args if dedupe else args
            rows = conn.execute(sql, sql_args + [limit, offset]).fetchall()
    finally:
        conn.close()
    return total or 0, [dict(row) for row in rows]


def _enrich(rows: list[dict], lib: dict) -> list[dict]:
    """补 URL、标签数组、名称兜底与存在性；只对当前页做磁盘 stat。"""
    out_dir = ml.library_out_dir(lib)
    items = []
    for item in rows:
        is_text = item["kind"] == "text"
        item["url"] = "" if is_text else (
            "/media/" + lib["id"] + "/" + urllib.parse.quote(item["path"].replace("\\", "/")))
        if "tag_union" in item:
            raw_tags = item.pop("tag_union") or ""
        else:
            raw_tags = item["tags"] or ""
        item["tags"] = [x for x in raw_tags.split(",") if x]
        raw_coll = item.pop("collection_union", "") or ""
        item["collection_ids"] = [int(x) for x in raw_coll.split(",") if x]
        item["copies"] = int(item.pop("copies", 1) or 1)
        item["duration"] = int(item["duration"]) if item.get("duration") else None
        item["state"] = item.get("state") or "local"
        item["archive_id"] = item.get("archive_id") or None
        item["width"] = int(item["width"]) if item.get("width") else None
        item["height"] = int(item["height"]) if item.get("height") else None
        item["forward_from"] = item.get("forward_from") or None
        item["forward_date"] = item.get("forward_date") or None
        item["performer"] = item.get("performer") or None
        item["title"] = item.get("title") or None
        fwd_id = item.get("forward_from_id")
        item["forward_from_id"] = str(fwd_id) if fwd_id else None
        gid = item.get("grouped_id")
        item["grouped_id"] = str(gid) if gid else None
        if not item["name"]:
            item["name"] = "(文本)" if is_text else Path(item["path"]).name
        item["exists"] = True if is_text else (out_dir / item["path"]).exists()
        item["has_thumb"] = (not is_text) and ml.has_thumb(out_dir, item["sha256"])
        item["thumb"] = (f"/thumb/{lib['id']}/{item['sha256']}"
                         if item["has_thumb"] else "")
        item["thumb_state"] = item.get("thumb_state") or None
        item["thumb_source"] = item.get("thumb_source") or None
        item["source"] = item.get("source") or ml.SOURCE_TELEGRAM
        item["hidden"] = bool(item.pop("hidden", 0))
        item["library_id"] = lib["id"]
        item["library_name"] = lib["name"]
        items.append(item)
    return items


_HEAL_LOCK = threading.Lock()
_HEAL_AT: dict[str, float] = {}
_HEAL_INTERVAL = 15.0


def _restore_running() -> bool:
    try:
        return RESTORE_JOB.snapshot().get("status") == "running"
    except NameError:
        return False


def _heal_library(lib: dict) -> None:
    """把库里卡死的 restoring 行自愈为 local/cold（按本地文件是否存在判定）。"""
    lib_id = lib["id"]
    now = time.monotonic()
    with _HEAL_LOCK:
        if now - _HEAL_AT.get(lib_id, 0.0) < _HEAL_INTERVAL:
            return
        _HEAL_AT[lib_id] = now
    db_path = ml.library_db_path(lib)
    if not db_path.exists():
        return
    try:
        conn = _connect(db_path)
        try:
            cold_archive.heal_restoring_states(conn, ml.library_out_dir(lib))
        finally:
            conn.close()
    except Exception:
        pass


def list_files(library: str | None, page: int, per: int, tag: str, kind: str, q: str,
               since: str | None = None, until: str | None = None,
               order: str = "desc", grouped_id: int | None = None,
               msg_id: int | None = None, collection: str | None = None,
               include_hidden: bool = False, seed: int | None = None,
               sort_by: str = "date") -> dict:
    lib, is_all = resolve_library(library)
    since, until = date_bounds(since, until)
    desc = order != "asc"
    rand_seed = int(seed) if seed is not None else None
    libs = online_libraries() if is_all else [lib]
    if not _restore_running():
        for l in libs:
            _heal_library(l)
    page = max(1, page)
    dedupe = grouped_id is None and msg_id is None

    if is_all:
        counted = [(l, _query_library(l, tag, kind, q, since, until,
                                      grouped_id=grouped_id, msg_id=msg_id,
                                      dedupe=dedupe, collection=collection,
                                      include_hidden=include_hidden)[0])
                   for l in libs]
        total = sum(n for _, n in counted)
        pages = max(1, (total + per - 1) // per) if total else 0
        page = min(page, pages or 1)
        offset = (page - 1) * per
        merged: list[dict] = []
        for l, n in counted:
            if not n:
                continue
            _, rows = _query_library(l, tag, kind, q, since, until,
                                     limit=offset + per, desc=desc,
                                     grouped_id=grouped_id, msg_id=msg_id,
                                     dedupe=dedupe, collection=collection,
                                     include_hidden=include_hidden,
                                     rand_seed=rand_seed, sort_by=sort_by)
            merged.extend(_enrich(rows, l))
        if rand_seed is None:
            if sort_by == "size":
                merged.sort(key=lambda it: (it.get("size") or 0,
                                            it.get("msg_id") or 0), reverse=desc)
            elif sort_by == "name":
                # 与 SQL 的 f.name 字节序一致（UTF-8 字节序 == 码位序），否则跨库分页会错位
                merged.sort(key=lambda it: (str(it.get("name") or ""),
                                            it.get("msg_id") or 0), reverse=desc)
            else:
                merged.sort(key=lambda it: ((it.get("date") or ""),
                                            it.get("msg_id") or 0), reverse=desc)
        else:
            # 逐文件随机：按（随机键, 文件键, 库, msg_id）整体重排，多库也得到确定全序
            merged.sort(key=lambda it: rand_file_key(it, rand_seed))
        items = merged[offset:offset + per]
    else:
        total, _ = _query_library(lib, tag, kind, q, since, until,
                                  grouped_id=grouped_id, msg_id=msg_id,
                                  dedupe=dedupe, collection=collection,
                                  include_hidden=include_hidden)
        pages = max(1, (total + per - 1) // per) if total else 0
        page = min(page, pages or 1)
        _, rows = _query_library(lib, tag, kind, q, since, until,
                                 limit=per, offset=(page - 1) * per, desc=desc,
                                 grouped_id=grouped_id, msg_id=msg_id,
                                 dedupe=dedupe, collection=collection,
                                 include_hidden=include_hidden,
                                 rand_seed=rand_seed, sort_by=sort_by)
        items = _enrich(rows, lib)

    return {"total": total, "page": page, "per": per, "pages": pages, "items": items}


def list_selection(library: str | None, tag: str, kind: str, q: str,
                   since: str | None = None, until: str | None = None,
                   collection: str | None = None,
                   include_hidden: bool = False) -> dict:
    """按当前筛选条件返回全部内容键（批量选择「全选」用，不分页）。

    只取定位所需字段（library_id / sha256 / path / msg_id / state），
    避免把整库元数据塞进响应。
    """
    lib, is_all = resolve_library(library)
    since, until = date_bounds(since, until)
    libs = online_libraries() if is_all else ([lib] if lib else [])
    items: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for l in libs:
        db_path = ml.library_db_path(l)
        if not db_path.exists():
            continue
        conn = _connect(db_path)
        try:
            clause, args = _build_clause(
                tag, kind, q, since, until,
                collection=collection if _has_table(conn, "collection_files") else None,
                hidden_expr=_hidden_expr(conn))
            for sha, path, msg_id, state in conn.execute(
                    f"SELECT f.sha256, MIN(f.path), MIN(f.msg_id), MIN(f.state) "
                    f"FROM files f {clause} GROUP BY f.sha256", args):
                key = (l["id"], sha)
                if key in seen:
                    continue
                seen.add(key)
                items.append({"library_id": l["id"], "sha256": sha, "path": path,
                              "msg_id": msg_id, "state": state or "local"})
        finally:
            conn.close()
    return {"items": items, "total": len(items)}


def related_messages(library: str | None, sha256: str) -> dict:
    """同一内容 sha256 对应的全部消息记录。"""
    lib = ml.get_library(library) if library else None
    lib = lib or ml.active_library()
    db_path = ml.library_db_path(lib)
    if not db_path.exists():
        return {"library_id": lib["id"], "sha256": sha256, "items": []}
    conn = _connect(db_path)
    try:
        gone = _remote_deleted_expr(conn)
        hidden = _hidden_expr(conn)
        rows = conn.execute(
            f"SELECT f.msg_id,f.path,f.name,f.size,f.kind,f.date,f.grouped_id,"
            f"{gone} AS remote_deleted FROM files f WHERE f.sha256=? AND {hidden} "
            f"ORDER BY f.date ASC, f.msg_id ASC", (sha256,)).fetchall()
    finally:
        conn.close()
    out_dir = ml.library_out_dir(lib)
    items = []
    for raw in rows:
        item = dict(raw)
        gid = item.get("grouped_id")
        item["grouped_id"] = str(gid) if gid else None
        item["exists"] = (out_dir / item["path"]).exists()
        item["library_id"] = lib["id"]
        item["library_name"] = lib["name"]
        items.append(item)
    return {"library_id": lib["id"], "sha256": sha256, "items": items}


def _group_key(row: dict) -> str:
    gid = row.get("grouped_id")
    return f"g:{gid}" if gid else f"m:{row.get('msg_id')}"


def group_neighbors(library: str | None, grouped_id: int | None, msg_id: int,
                    order: str, tag: str, kind: str, q: str,
                    since: str | None = None, until: str | None = None,
                    per: int = 48) -> dict:
    """当前组的时间前/后相邻组及所在页码。"""
    lib = ml.get_library(library) if library else None
    lib = lib or ml.active_library()
    db_path = ml.library_db_path(lib)
    if not db_path.exists():
        return {"prev": None, "next": None, "index": 0, "total": 0}
    since, until = date_bounds(since, until)
    conn = _connect(db_path)
    try:
        clause, args = _build_clause(tag, kind, q, since, until,
                                     hidden_expr=_hidden_expr(conn))
        rows = conn.execute(
            f"SELECT f.msg_id,f.grouped_id FROM files f {clause} "
            f"ORDER BY f.date ASC, f.msg_id ASC", args).fetchall()
    finally:
        conn.close()

    groups: list[dict] = []
    seen: set[str] = set()
    for i, raw in enumerate(rows):
        row = dict(raw)
        k = _group_key(row)
        if k in seen:
            continue
        seen.add(k)
        groups.append({"key": k, "msg_id": row["msg_id"],
                       "grouped_id": row["grouped_id"], "offset": i})

    cur = f"g:{grouped_id}" if grouped_id else f"m:{msg_id}"
    idx = next((i for i, g in enumerate(groups) if g["key"] == cur), -1)
    row_count = len(rows)

    def pack(g: dict | None) -> dict | None:
        if g is None:
            return None
        gid = g["grouped_id"]
        offset = g["offset"] if order == "asc" else row_count - 1 - g["offset"]
        return {"msg_id": g["msg_id"],
                "grouped_id": str(gid) if gid else None,
                "page": offset // max(1, per) + 1}

    return {
        "prev": pack(groups[idx - 1]) if idx > 0 else None,
        "next": pack(groups[idx + 1]) if 0 <= idx < len(groups) - 1 else None,
        "index": idx + 1 if idx >= 0 else 0,
        "total": len(groups),
    }


def _suggest_item(lib: dict, row: dict) -> dict:
    kind = row["kind"]
    return {
        "library_id": lib["id"], "msg_id": int(row["msg_id"]),
        "sha256": row["sha256"], "path": row["path"],
        "name": row["name"] or Path(row["path"]).name, "kind": kind,
        "url": "" if kind == "text" else (
            "/media/" + lib["id"] + "/" + urllib.parse.quote(row["path"].replace("\\", "/"))),
    }


def _library_tag_suggestions(lib: dict) -> list[dict]:
    """单库扫描相册续组候选（保守判定）。"""
    out_dir = ml.library_out_dir(lib)
    records = load_records(out_dir / MESSAGES_NAME)
    db_path = ml.library_db_path(lib)
    if not records or not db_path.exists():
        return []
    conn = _connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT msg_id,sha256,path,name,kind,tags FROM files").fetchall()]
    finally:
        conn.close()
    by_msg = {int(r["msg_id"]): r for r in rows}

    groups: dict[str, dict] = {}
    order: list[dict] = []
    for mid, rec in records.items():
        gid = rec.get("grouped_id")
        key = f"g:{gid}" if gid else f"m:{mid}"
        g = groups.get(key)
        if g is None:
            g = {"key": key, "gid": gid or None, "ids": [], "kinds": set(),
                 "files": [], "tags": set(), "cap": False}
            groups[key] = g
            order.append(g)
        g["ids"].append(int(mid))
        g["kinds"].add(rec.get("kind"))
        if rec.get("caption"):
            g["cap"] = True
        f = by_msg.get(int(mid))
        if f:
            g["files"].append(f)
            g["tags"].update(x for x in (f["tags"] or "").split(",") if x)

    for g in groups.values():
        g["ids"].sort()
        g["first"], g["last"], g["count"] = g["ids"][0], g["ids"][-1], len(g["ids"])
    order.sort(key=lambda g: g["first"])

    suggestions: list[dict] = []
    for a, b in zip(order, order[1:]):
        if not a["tags"] or b["cap"]:
            continue
        if a["kinds"] != b["kinds"] or b["kinds"] - {"video", "photo"}:
            continue
        gap = b["first"] - a["last"]
        if gap < 0 or gap > 10 or b["count"] < 2:
            continue
        untagged = [x for x in b["files"] if not (x["tags"] or "").strip()]
        if not untagged:
            continue
        cover = next((x for x in a["files"] if x["kind"] in ("photo", "video")), None)
        from_items = sorted((_suggest_item(lib, x) for x in a["files"]),
                            key=lambda x: x["msg_id"])
        to_all = sorted((_suggest_item(lib, x) for x in b["files"]),
                        key=lambda x: x["msg_id"])
        items = sorted((_suggest_item(lib, x) for x in untagged),
                       key=lambda x: x["msg_id"])
        suggestions.append({
            "id": f"{lib['id']}:{a['key']}:{b['key']}",
            "library_id": lib["id"], "library_name": lib["name"],
            "tags": sorted(a["tags"]),
            "from": {"grouped_id": str(a["gid"]) if a["gid"] else None,
                     "msg_id": a["first"], "count": a["count"],
                     "downloaded": len(a["files"]),
                     "cover": _suggest_item(lib, cover)["url"] if cover else "",
                     "items": from_items},
            "to": {"grouped_id": str(b["gid"]) if b["gid"] else None,
                   "msg_id": b["first"], "count": b["count"],
                   "downloaded": len(b["files"]),
                   "already": len(b["files"]) - len(untagged),
                   "items": items, "preview_items": to_all},
        })
    return suggestions


def tag_suggestions(library: str | None) -> dict:
    lib, is_all = resolve_library(library)
    libs = online_libraries() if is_all else ([lib] if lib else [])
    dismissed = _load_dismissed_suggestions()
    out: list[dict] = []
    for l in libs:
        out.extend(_library_tag_suggestions(l))
    out = [s for s in out if s["id"] not in dismissed]
    out.sort(key=lambda s: s["to"]["msg_id"])
    if is_all or not lib:
        scoped = len(dismissed)
    else:
        prefix = f"{lib['id']}:"
        scoped = sum(1 for x in dismissed if x.startswith(prefix))
    return {"count": len(out), "suggestions": out, "dismissed": scoped}


SUGGEST_DISMISSED_PATH = BASE_DIR / "tag_suggestions_dismissed.json"
_SUGGEST_LOCK = threading.Lock()


def _load_dismissed_suggestions() -> set[str]:
    try:
        data = json.loads(SUGGEST_DISMISSED_PATH.read_text(encoding="utf-8"))
        return {str(x) for x in data if x}
    except (OSError, ValueError, TypeError):
        return set()


def _save_dismissed_suggestions(ids: set[str]) -> None:
    tmp = SUGGEST_DISMISSED_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(sorted(ids), ensure_ascii=False), encoding="utf-8")
    tmp.replace(SUGGEST_DISMISSED_PATH)


def dismiss_suggestions(ids: list[str]) -> dict:
    with _SUGGEST_LOCK:
        cur = _load_dismissed_suggestions()
        before = len(cur)
        cur.update(str(x) for x in ids if x)
        if len(cur) != before:
            _save_dismissed_suggestions(cur)
        return {"dismissed": len(cur), "added": len(cur) - before}


def restore_dismissed_suggestions(library: str | None) -> dict:
    lib, is_all = resolve_library(library)
    prefix = "" if is_all or not lib else f"{lib['id']}:"
    with _SUGGEST_LOCK:
        cur = _load_dismissed_suggestions()
        keep = ({x for x in cur if not x.startswith(prefix)} if prefix else set())
        removed = len(cur) - len(keep)
        if removed:
            _save_dismissed_suggestions(keep)
        return {"dismissed": len(keep), "restored": removed}


_TAG_LOCK = threading.Lock()
TAG_VERSION_KEEP = 100


def normalize_tag(raw) -> str | None:
    # 规范化口径统一定义在 media_store.normalize_tag，导入器与打标共用一份实现
    return ml.normalize_tag(raw)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone() is not None
    except sqlite3.DatabaseError:
        return False


def _ensure_tag_versions(conn: sqlite3.Connection) -> None:
    conn.executescript(ml.TAG_VERSIONS_DDL)


def _tags_of(conn: sqlite3.Connection, sha: str) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", (sha,))]


def _write_tags(conn: sqlite3.Connection, sha: str, tags: list[str]) -> list[str]:
    """覆盖某 sha 的全部标签：展开祖先后写 file_tags，并同步 files.tags 展示列。"""
    conn.execute("DELETE FROM file_tags WHERE sha256=?", (sha,))
    final = ml.write_file_tags(conn, sha, tags)
    conn.execute("UPDATE files SET tags=? WHERE sha256=?", (",".join(final), sha))
    return final


def _record_version(conn: sqlite3.Connection, action: str, added: list[str],
                    removed: list[str], changes: dict) -> int:
    cur = conn.execute(
        "INSERT INTO tag_versions(created_at, action, added, removed, changes, affected) "
        "VALUES(?,?,?,?,?,?)",
        (datetime.now().isoformat(timespec="seconds"), action,
         json.dumps(added, ensure_ascii=False), json.dumps(removed, ensure_ascii=False),
         json.dumps(changes, ensure_ascii=False), len(changes)),
    )
    conn.execute(
        "DELETE FROM tag_versions WHERE id NOT IN "
        "(SELECT id FROM tag_versions ORDER BY id DESC LIMIT ?)", (TAG_VERSION_KEEP,))
    return cur.lastrowid


def update_tags(targets: list[dict], add: list[str], remove: list[str]) -> dict:
    groups: dict[str, set[str]] = {}
    for it in targets:
        lid, sha = it.get("library_id"), it.get("sha256")
        if lid and sha:
            groups.setdefault(str(lid), set()).add(str(sha))
    if not groups:
        raise ValueError("没有可更新的文件")

    changed = 0
    with _TAG_LOCK:
        for lid, shas in groups.items():
            lib = ml.get_library(lid)
            if lib is None:
                raise ValueError(f"媒体库不存在：{lid}")
            db_path = ml.library_db_path(lib)
            if not db_path.exists():
                raise ValueError(f"媒体库索引不存在：{lib['name']}")
            conn = ml.open_b_db(db_path)   # 加密库走 SQLCipher（裸 sqlite3 会报 not a database）
            try:
                with conn:
                    _ensure_tag_versions(conn)
                    changes: dict[str, dict] = {}
                    for sha in sorted(shas):
                        before = _tags_of(conn, sha)
                        kept = [x for x in before if x not in remove]
                        # 展开祖先补全层级；remove 的标签即使作为祖先也不再补回
                        after = [t for t in ml.expand_tags(kept + list(add)) if t not in remove]
                        if after == before:
                            continue
                        _write_tags(conn, sha, after)
                        changes[sha] = {"before": before, "after": after}
                        changed += 1
                    if changes:
                        _record_version(conn, "update", add, remove, changes)
            finally:
                conn.close()
    return {"updated": changed, "libraries": len(groups)}


def delete_tag(library: str | None, tag: str) -> dict:
    """删除标签「本级」；其子标签去掉前缀改名升根（A/B → B、A/B/C → B/C）。

    只删标签关系，不动文件。改名的子标签写 tag_aliases，供后续 caption 同步防复活。
    """
    tag = normalize_tag(tag)
    if not tag:
        raise ValueError("标签为空")
    lib, is_all = resolve_library(library)
    libs = online_libraries() if is_all else ([lib] if lib else [])
    if not libs:
        raise ValueError("没有可用的媒体库")

    prefix = tag + ml.TAG_SEP
    removed = 0
    children = 0
    hit_libs = 0
    with _TAG_LOCK:
        for l in libs:
            db_path = ml.library_db_path(l)
            if not db_path.exists():
                continue
            conn = ml.open_b_db(db_path)   # 加密库走 SQLCipher（裸 sqlite3 会报 not a database）
            try:
                with conn:
                    _ensure_tag_versions(conn)
                    conn.executescript(ml.TAG_ALIASES_DDL)
                    # 受影响内容：本级 + 所有子标签（substr 精确前缀，避免 LIKE 通配符误伤）
                    shas = [r[0] for r in conn.execute(
                        "SELECT DISTINCT sha256 FROM file_tags "
                        "WHERE tag=? OR substr(tag,1,?)=?", (tag, len(prefix), prefix))]
                    renamed: dict[str, str] = {}
                    changes: dict[str, dict] = {}
                    for sha in shas:
                        before = _tags_of(conn, sha)
                        after: list[str] = []
                        for t in before:
                            if t == tag:
                                continue  # 删本级
                            if t.startswith(prefix):
                                new = ml.normalize_tag(t[len(prefix):])
                                if not new:
                                    continue
                                renamed[t] = new
                                after.extend(ml.tag_lineage(new))
                            else:
                                after.append(t)
                        after = list(dict.fromkeys(after))
                        if after == before:
                            continue
                        _write_tags(conn, sha, after)
                        changes[sha] = {"before": before, "after": after}
                    if changes:
                        for src, target in renamed.items():
                            conn.execute(
                                "INSERT OR REPLACE INTO tag_aliases(src, target, created_at) "
                                "VALUES(?,?,?)",
                                (src, target, datetime.now().isoformat(timespec="seconds")))
                        _record_version(conn, "delete", [], [tag], changes)
                        removed += len(changes)
                        children += len(renamed)
                        hit_libs += 1
            finally:
                conn.close()
    return {"removed": removed, "children": children,
            "libraries": hit_libs, "tag": tag}


def reparent_tag(library: str | None, tag: str, parent: str,
                 confirm: bool = False) -> dict:
    """把标签 T 及其整个子树挂到 P 之下：T → P/末段(T)，T/... 前缀整体替换。

    匹配口径是整条标签前缀（tag = T 或 tag LIKE T || '/%'），不是末段同名，
    因此 A/B 不会被 reparent('B') 波及（方案 §3.3）。
    confirm=False 只预演返回 {affected, groups}；True 才写库并记版本/别名。
    """
    tag = normalize_tag(tag)
    parent = normalize_tag(parent)
    if not tag:
        raise ValueError("标签为空")
    if not parent:
        raise ValueError("上级标签为空")
    if parent == tag:
        raise ValueError("上级标签不能与自身相同")
    if parent.startswith(tag + ml.TAG_SEP):
        raise ValueError("不能把标签挂到自己的子孙之下")
    leaf = tag.split(ml.TAG_SEP)[-1]
    new_root = parent + ml.TAG_SEP + leaf
    if len(tag.split(ml.TAG_SEP)) + len(parent.split(ml.TAG_SEP)) > ml.MAX_TAG_DEPTH:
        raise ValueError(f"迁级后层级会超过 {ml.MAX_TAG_DEPTH} 层，已拒绝")

    lib, is_all = resolve_library(library)
    libs = online_libraries() if is_all else ([lib] if lib else [])
    if not libs:
        raise ValueError("没有可用的媒体库")

    prefix = tag + ml.TAG_SEP
    affected = 0
    groups: set = set()
    hit_libs = 0
    with _TAG_LOCK:
        for l in libs:
            db_path = ml.library_db_path(l)
            if not db_path.exists():
                continue
            conn = ml.open_b_db(db_path)   # 加密库走 SQLCipher（裸 sqlite3 会报 not a database）
            try:
                with conn:
                    _ensure_tag_versions(conn)
                    conn.executescript(ml.TAG_ALIASES_DDL)
                    shas = [r[0] for r in conn.execute(
                        "SELECT DISTINCT sha256 FROM file_tags "
                        "WHERE tag=? OR substr(tag,1,?)=?", (tag, len(prefix), prefix))]
                    if shas:
                        ph = ",".join("?" * len(shas))
                        for (gid,) in conn.execute(
                                "SELECT DISTINCT grouped_id FROM files WHERE sha256 IN "
                                f"({ph}) AND grouped_id IS NOT NULL", shas):
                            groups.add(gid)
                    affected += len(shas)
                    if not confirm or not shas:
                        continue
                    aliases: dict[str, str] = {}
                    changes: dict[str, dict] = {}
                    for sha in shas:
                        before = _tags_of(conn, sha)
                        out: list[str] = []
                        for t in before:
                            if t == tag:
                                new = new_root
                            elif t.startswith(prefix):
                                new = new_root + ml.TAG_SEP + t[len(prefix):]
                            else:
                                out.append(t)
                                continue
                            aliases[t] = new
                            out.extend(ml.tag_lineage(new))
                        out = list(dict.fromkeys(out))
                        if out == before:
                            continue
                        _write_tags(conn, sha, out)
                        changes[sha] = {"before": before, "after": out}
                    if changes:
                        for src, target in aliases.items():
                            conn.execute(
                                "INSERT OR REPLACE INTO tag_aliases(src, target, created_at) "
                                "VALUES(?,?,?)",
                                (src, target, datetime.now().isoformat(timespec="seconds")))
                        _record_version(conn, "reparent", [new_root], [tag], changes)
                        hit_libs += 1
            finally:
                conn.close()
    return {"affected": affected, "groups": len(groups),
            "libraries": hit_libs, "tag": tag, "parent": parent, "confirm": confirm}


def tag_versions(library: str | None, limit: int = TAG_VERSION_KEEP) -> list[dict]:
    lib, is_all = resolve_library(library)
    libs = online_libraries() if is_all else [lib]
    out: list[dict] = []
    for l in libs:
        db_path = ml.library_db_path(l)
        if not db_path.exists():
            continue
        conn = _connect(db_path)
        try:
            if not _has_table(conn, "tag_versions"):
                continue
            rows = conn.execute(
                "SELECT id, created_at, action, added, removed, affected "
                "FROM tag_versions ORDER BY id DESC LIMIT ?", (limit,),
            ).fetchall()
        finally:
            conn.close()
        for row in rows:
            out.append({
                "id": row["id"],
                "created_at": row["created_at"],
                "action": row["action"],
                "added": json.loads(row["added"] or "[]"),
                "removed": json.loads(row["removed"] or "[]"),
                "affected": row["affected"] or 0,
                "library_id": l["id"],
                "library_name": l["name"],
            })
    out.sort(key=lambda v: (v["created_at"] or "", v["id"]), reverse=True)
    return out[:limit]


def restore_tag_version(library_id: str, version_id: int) -> dict:
    lib = ml.get_library(library_id)
    if lib is None:
        raise ValueError(f"媒体库不存在：{library_id}")
    db_path = ml.library_db_path(lib)
    if not db_path.exists():
        raise ValueError(f"媒体库索引不存在：{lib['name']}")

    with _TAG_LOCK:
        conn = ml.open_b_db(db_path)   # 加密库走 SQLCipher（裸 sqlite3 会报 not a database）
        try:
            with conn:
                _ensure_tag_versions(conn)
                if not conn.execute(
                        "SELECT 1 FROM tag_versions WHERE id=?", (version_id,)).fetchone():
                    raise ValueError("该版本不存在或已被清理")
                rows = conn.execute(
                    "SELECT changes FROM tag_versions WHERE id>=? ORDER BY id DESC",
                    (version_id,),
                ).fetchall()
                target: dict[str, list[str]] = {}
                for row in rows:
                    for sha, ch in json.loads(row[0] or "{}").items():
                        target[sha] = list(ch.get("before") or [])
                changes: dict[str, dict] = {}
                for sha, tags in target.items():
                    tags = ml.expand_tags(tags)  # 回放旧版本也统一补全祖先，防带回平铺旧值
                    before = _tags_of(conn, sha)
                    if before == tags:
                        continue
                    _write_tags(conn, sha, tags)
                    changes[sha] = {"before": before, "after": tags}
                new_id = _record_version(conn, "restore", [], [], changes) if changes else None
        finally:
            conn.close()
    return {"restored": len(changes), "version": new_id, "library_id": library_id}


def collection_list(library: str | None) -> list[dict]:
    """列出库内收藏夹及其内容数。"""
    lib, is_all = resolve_library(library)
    libs = online_libraries() if is_all else [lib]
    merged: dict[str, dict] = {}
    for l in libs:
        db_path = ml.library_db_path(l)
        if not db_path.exists():
            continue
        conn = _connect(db_path)
        try:
            if not _has_table(conn, "collections"):
                continue
            rows = conn.execute(
                "SELECT c.id, c.name, c.created_at, "
                "(SELECT COUNT(*) FROM collection_files cf WHERE cf.collection_id=c.id) AS n "
                "FROM collections c ORDER BY c.id ASC").fetchall()
        finally:
            conn.close()
        for row in rows:
            key = f"{l['id']}:{row['id']}"
            merged[key] = {"id": row["id"], "name": row["name"],
                           "created_at": row["created_at"], "count": row["n"] or 0,
                           "library_id": l["id"], "library_name": l["name"]}
    return list(merged.values())


def create_collection(library: str | None, name: str) -> dict:
    """新建收藏夹。名字为空或重名时报错。"""
    clean = normalize_tag(name)
    if not clean:
        raise ValueError("收藏夹名称不能为空")
    lib = ml.get_library(library) if library else None
    if library and lib is None:
        raise ValueError("请先选择一个具体的媒体库")
    lib = lib or ml.active_library()
    db_path = ml.library_db_path(lib)
    if not db_path.exists():
        raise ValueError(f"媒体库索引不存在：{lib['name']}")
    with _TAG_LOCK:
        conn = ml.open_b_db(db_path)   # 加密库走 SQLCipher（裸 sqlite3 会报 not a database）
        try:
            with conn:
                conn.executescript(ml.COLLECTIONS_DDL)
                exists = conn.execute(
                    "SELECT id FROM collections WHERE name=?", (clean,)).fetchone()
                if exists:
                    raise ValueError(f"收藏夹已存在：{clean}")
                cur = conn.execute(
                    "INSERT INTO collections(name, created_at) VALUES(?,?)",
                    (clean, datetime.now().isoformat(timespec="seconds")))
                new_id = cur.lastrowid
        finally:
            conn.close()
    return {"id": new_id, "name": clean, "count": 0,
            "library_id": lib["id"], "library_name": lib["name"]}


def delete_collection(library: str | None, collection_id: int) -> dict:
    """删除收藏夹：只删关系行，不动 files / 磁盘文件。"""
    lib = ml.get_library(library) if library else None
    if library and lib is None:
        raise ValueError("请先选择一个具体的媒体库")
    lib = lib or ml.active_library()
    db_path = ml.library_db_path(lib)
    if not db_path.exists():
        raise ValueError(f"媒体库索引不存在：{lib['name']}")
    with _TAG_LOCK:
        conn = ml.open_b_db(db_path)   # 加密库走 SQLCipher（裸 sqlite3 会报 not a database）
        try:
            with conn:
                conn.executescript(ml.COLLECTIONS_DDL)
                row = conn.execute(
                    "SELECT name FROM collections WHERE id=?", (collection_id,)).fetchone()
                if not row:
                    raise ValueError("收藏夹不存在")
                name = row[0]
                conn.execute("DELETE FROM collection_files WHERE collection_id=?",
                             (collection_id,))
                conn.execute("DELETE FROM collections WHERE id=?", (collection_id,))
        finally:
            conn.close()
    return {"deleted": True, "id": collection_id, "name": name}


def update_collection(targets: list[dict], add: list[int], remove: list[int]) -> dict:
    """把内容（sha256）加入 / 移出收藏夹。按内容生效，与打标同口径。"""
    groups: dict[str, set[str]] = {}
    for it in targets:
        lid, sha = it.get("library_id"), it.get("sha256")
        if lid and sha:
            groups.setdefault(str(lid), set()).add(str(sha))
    if not groups:
        raise ValueError("没有可操作的文件")
    add_ids = [int(x) for x in add if str(x).strip()]
    rm_ids = [int(x) for x in remove if str(x).strip()]
    if not add_ids and not rm_ids:
        raise ValueError("请选择要加入或移出的收藏夹")

    changed = 0
    with _TAG_LOCK:
        for lid, shas in groups.items():
            lib = ml.get_library(lid)
            if lib is None:
                raise ValueError(f"媒体库不存在：{lid}")
            db_path = ml.library_db_path(lib)
            if not db_path.exists():
                raise ValueError(f"媒体库索引不存在：{lib['name']}")
            conn = ml.open_b_db(db_path)   # 加密库走 SQLCipher（裸 sqlite3 会报 not a database）
            try:
                with conn:
                    conn.executescript(ml.COLLECTIONS_DDL)
                    known = {r[0] for r in conn.execute("SELECT id FROM collections")}
                    for cid in add_ids + rm_ids:
                        if cid not in known:
                            raise ValueError(f"收藏夹不存在：{cid}")
                    now = datetime.now().isoformat(timespec="seconds")
                    for sha in sorted(shas):
                        hit = False
                        for cid in add_ids:
                            cur = conn.execute(
                                "INSERT OR IGNORE INTO collection_files"
                                "(collection_id, sha256, added_at) VALUES(?,?,?)",
                                (cid, sha, now))
                            hit = hit or cur.rowcount > 0
                        for cid in rm_ids:
                            cur = conn.execute(
                                "DELETE FROM collection_files "
                                "WHERE collection_id=? AND sha256=?", (cid, sha))
                            hit = hit or cur.rowcount > 0
                        if hit:
                            changed += 1
            finally:
                conn.close()
    return {"updated": changed, "libraries": len(groups)}


def tag_counts(library: str | None) -> list[dict]:
    lib, is_all = resolve_library(library)
    libs = online_libraries() if is_all else [lib]
    merged: dict[str, int] = {}
    for l in libs:
        db_path = ml.library_db_path(l)
        if not db_path.exists():
            continue
        conn = _connect(db_path)
        try:
            sql = ("SELECT tag, COUNT(*) AS n FROM file_tags "
                   "WHERE NOT EXISTS(SELECT 1 FROM dup_decisions d "
                   "WHERE d.sha256=file_tags.sha256)" if _has_dup_decisions(conn)
                   else "SELECT tag, COUNT(*) AS n FROM file_tags")
            sql += " GROUP BY tag"
            for row in conn.execute(sql):
                merged[row["tag"]] = merged.get(row["tag"], 0) + (row["n"] or 0)
        finally:
            conn.close()
    return [{"tag": tg, "count": n} for tg, n in sorted(merged.items(), key=lambda x: (-x[1], x[0]))]


def stats(library: str | None, tag: str = "") -> dict:
    """库整体统计；传 tag 时只统计该标签（含子标签）范围内的文件。"""
    lib, is_all = resolve_library(library)
    libs = online_libraries() if is_all else [lib]
    agg = {"files": 0, "size": 0, "videos": 0, "photos": 0,
           "cold_files": 0, "cold_size": 0, "hidden_files": 0, "hidden_size": 0}
    tag_set: set[str] = set()
    for l in libs:
        db_path = ml.library_db_path(l)
        if not db_path.exists():
            continue
        conn = _connect(db_path)
        try:
            hidden = _hidden_expr(conn)
            clause, args = _build_clause(tag, "", "", hidden_expr=hidden)
            # 先按 sha256 归并同一内容的多条消息记录，再在结果上做总量统计
            grouped = ("SELECT f.sha256, MAX(f.size) AS size, MAX(f.kind) AS kind, "
                       "MAX(CASE WHEN f.state='cold' THEN 1 ELSE 0 END) AS cold "
                       f"FROM files f {clause} GROUP BY f.sha256")
            row = conn.execute(
                "SELECT COUNT(*) c, COALESCE(SUM(size),0) s, "
                "COALESCE(SUM(kind='video'),0) v, COALESCE(SUM(kind='photo'),0) p, "
                "COALESCE(SUM(cold),0) cf, "
                "COALESCE(SUM(CASE WHEN cold=1 THEN size ELSE 0 END),0) cs "
                f"FROM ({grouped})", args).fetchone()
            agg["files"] += row["c"] or 0
            agg["size"] += row["s"] or 0
            agg["videos"] += row["v"] or 0
            agg["photos"] += row["p"] or 0
            agg["cold_files"] += row["cf"] or 0
            agg["cold_size"] += row["cs"] or 0
            if not tag and _has_dup_decisions(conn):
                hid = conn.execute(
                    "SELECT COUNT(DISTINCT sha256) c, "
                    "(SELECT COALESCE(SUM(size),0) FROM (SELECT size FROM files "
                    "WHERE sha256 IN (SELECT sha256 FROM dup_decisions) GROUP BY sha256)) s "
                    "FROM files WHERE sha256 IN (SELECT sha256 FROM dup_decisions)"
                ).fetchone()
                agg["hidden_files"] += hid["c"] or 0
                agg["hidden_size"] += hid["s"] or 0
            if not tag:
                for (tg,) in conn.execute("SELECT DISTINCT tag FROM file_tags").fetchall():
                    tag_set.add(tg)
        finally:
            conn.close()
    if not tag:
        agg["tags"] = len(tag_set)
    return agg


# --------------------------------------------------------------------------- #
# 库迁移合并
# --------------------------------------------------------------------------- #
class Migrate:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.status = "idle"
        self.message = ""
        self.error = None
        self.logs: list[str] = []
        self.started_at = None
        self.finished_at = None

    def begin(self) -> None:
        with self.lock:
            self.status = "running"
            self.message = "迁移进行中..."
            self.error = None
            self.logs = []
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.finished_at = None

    def log(self, msg) -> None:
        with self.lock:
            self.logs.append(str(msg))
            if len(self.logs) > 400:
                self.logs = self.logs[-400:]

    def finish(self, error: str | None = None) -> None:
        with self.lock:
            self.status = "error" if error else "done"
            self.error = error
            self.message = "迁移失败" if error else "迁移完成"
            self.finished_at = datetime.now().isoformat(timespec="seconds")

    def snapshot(self) -> dict:
        with self.lock:
            return {"status": self.status, "message": self.message, "error": self.error,
                    "logs": list(self.logs), "started_at": self.started_at,
                    "finished_at": self.finished_at}


MIGRATE = Migrate()


def run_migration_job(source: str, target: str, copy: bool, verify_hash: bool) -> None:
    MIGRATE.begin()

    def worker():
        try:
            migrate_library.run_migration(source, target, copy=copy,
                                          verify_hash=verify_hash, log_cb=MIGRATE.log)
            MIGRATE.finish()
        except Exception as exc:
            MIGRATE.log(f"错误：{exc}")
            MIGRATE.finish(str(exc))

    threading.Thread(target=worker, daemon=True).start()


# --------------------------------------------------------------------------- #
# 冷归档 / 还原任务（进程内互斥）
# --------------------------------------------------------------------------- #
class ArchiveJob:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.status = "idle"
        self.message = ""
        self.error = None
        self.progress: dict = {}
        self.summary: dict | None = None
        self.started_at = None
        self.finished_at = None

    @property
    def running(self) -> bool:
        return self.status == "running"

    def begin(self, message: str = "归档进行中...") -> None:
        with self.lock:
            self.status = "running"
            self.message = message
            self.error = None
            self.progress = {}
            self.summary = None
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.finished_at = None

    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "archive_start":
                self.message = (f"符合条件 {payload['candidates']} 个文件，"
                                f"将打成 {payload['packages']} 个包")
            elif name == "pack_start":
                self.message = f"打包 {payload.get('archive_id', '')}（共 {payload.get('files', 0)} 个文件）"
            elif name == "pack_progress":
                self.progress = dict(payload)
                self.message = (f"打包 {payload.get('archive_id', '')}："
                                f"{payload.get('done', 0)}/{payload.get('total', 0)}")
            elif name == "archived":
                self.message = (f"包 {payload.get('name', '')} 完成，"
                                f"已删除本地 {payload.get('removed_files', 0)} 个文件")
            elif name == "pack_done":
                self.progress = {}

    def finish(self, error: str | None = None) -> None:
        with self.lock:
            self.status = "error" if error else "done"
            self.error = error
            self.message = "归档失败" if error else (self.message or "归档完成")
            self.progress = {}
            self.finished_at = datetime.now().isoformat(timespec="seconds")

    def snapshot(self) -> dict:
        with self.lock:
            return {"status": self.status, "message": self.message,
                    "error": self.error, "progress": dict(self.progress),
                    "summary": self.summary, "started_at": self.started_at,
                    "finished_at": self.finished_at}


ARCHIVE_JOB = ArchiveJob()


class RestoreJob(ArchiveJob):
    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "restore_start":
                self.message = (f"还原 {payload['files']} 个文件"
                                f"（{payload['packages']} 个包）")
            elif name == "restore_progress":
                self.progress = dict(payload)
                self.message = (f"解包 {payload.get('package', '')}："
                                f"{payload.get('done', 0)}/{payload.get('total', 0)}")
            elif name == "restore_done":
                self.progress = {}
                self.message = f"还原完成：{payload.get('files', 0)} 个文件"

    def begin(self, message: str = "还原进行中...") -> None:
        with self.lock:
            self.status = "running"
            self.message = message
            self.error = None
            self.progress = {}
            self.summary = None
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.finished_at = None


RESTORE_JOB = RestoreJob()


class ImportJob(ArchiveJob):
    """导入后台任务。单工作线程按队列串行执行；结构化进度 scan / progress / done。"""

    def __init__(self) -> None:
        super().__init__()
        self.root = None          # 当前正在导入的目录
        self.queue: list[dict] = []   # 待导入队列（仅用于状态展示/计数）
        self.results: list[dict] = []  # 本批次已完成任务的总结（累积，供前端聚合）

    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "scan":
                self.message = (f"扫描到 {payload.get('scanned', 0)} 个文件，"
                                f"待导入 {payload.get('to_import', 0)}，"
                                f"跳过 {payload.get('skipped', 0)}")
                self.progress = {"done": 0, "total": payload.get("to_import", 0)}
            elif name == "progress":
                total = payload.get("total", 0) or 0
                done = payload.get("done", 0)
                self.progress = dict(payload)
                self.message = f"处理 {done}/{total} · {payload.get('name', '')}"
            elif name == "done":
                self.progress = {}
                cnt = payload.get("counts") or {}
                self.summary = payload
                self.results.append(payload)
                docs = cnt.get("document", 0)
                self.message = (f"导入完成：入库 {payload.get('imported', 0)} 个"
                                f"（图片 {cnt.get('photo', 0)} / 视频 {cnt.get('video', 0)}"
                                + (f" / PDF {docs}" if docs else "") + "；"
                                f"其中新增内容 {payload.get('new', 0)}，"
                                f"库内已有内容(哈希判重) {payload.get('deduped', 0)}），"
                                f"扫描阶段跳过 {len(payload.get('skipped') or [])}，"
                                f"失败 {len(payload.get('failed') or [])}")

    def snapshot(self) -> dict:
        with self.lock:
            return {"status": self.status, "message": self.message,
                    "error": self.error, "progress": dict(self.progress),
                    "summary": self.summary, "started_at": self.started_at,
                    "finished_at": self.finished_at,
                    "root": self.root, "queued": len(self.queue),
                    "results": list(self.results)}


IMPORT_JOB = ImportJob()


class TelegramIngestJob(ArchiveJob):
    """下载目录回灌任务（sync_to_media.run_ingest）：把下载端暂存目录里的
    新文件/缩略图搬进媒体库并补 B 行。单实例串行，进度由 run_ingest 回调驱动。"""

    def __init__(self) -> None:
        super().__init__()
        self.source = None        # 本次回灌的下载目录
        self.logs: list[str] = []  # 最近若干行日志（供前端展示）

    def log(self, line: str) -> None:
        with self.lock:
            self.logs.append(line)
            if len(self.logs) > 200:
                del self.logs[:len(self.logs) - 200]
            self.message = line

    def report_progress(self, done: int, total: int) -> None:
        with self.lock:
            self.progress = {"done": done, "total": total}

    def snapshot(self) -> dict:
        with self.lock:
            return {"status": self.status, "message": self.message,
                    "error": self.error, "progress": dict(self.progress),
                    "summary": self.summary, "started_at": self.started_at,
                    "finished_at": self.finished_at, "source": self.source,
                    "logs": list(self.logs)}


TELEGRAM_INGEST_JOB = TelegramIngestJob()


def start_telegram_ingest(source: str, lib: dict) -> None:
    """后台线程执行一次下载目录回灌（调用前须已确认无其它任务在跑）。"""
    TELEGRAM_INGEST_JOB.logs = []
    TELEGRAM_INGEST_JOB.source = source
    TELEGRAM_INGEST_JOB.begin(f"正在回灌：{source}")

    def _run() -> None:
        try:
            import sync_to_media
            summary = sync_to_media.run_ingest(
                source, lib, log_cb=TELEGRAM_INGEST_JOB.log,
                progress_cb=TELEGRAM_INGEST_JOB.report_progress)
            with TELEGRAM_INGEST_JOB.lock:
                TELEGRAM_INGEST_JOB.summary = summary
            TELEGRAM_INGEST_JOB.finish()
        except SystemExit as exc:      # run_ingest 用 SystemExit 报前置条件错误
            TELEGRAM_INGEST_JOB.finish(str(exc))
        except Exception as exc:
            TELEGRAM_INGEST_JOB.finish(f"{type(exc).__name__}: {exc}")

    threading.Thread(target=_run, daemon=True).start()


# 导入串行队列：配好多个目录后逐个排队，前一个结束自动跑下一个。
_IMPORT_PENDING: list[dict] = []          # 待执行任务 {"root","lib","params"}
_IMPORT_LOCK = threading.Condition()
_IMPORT_RUNNER: threading.Thread | None = None
_IMPORT_NEW_BATCH = True                  # 下一批开始时清空累计结果


def _ensure_import_runner() -> None:
    """惰性启动常驻导入工作线程（一次即可）。"""
    global _IMPORT_RUNNER
    if _IMPORT_RUNNER is not None and _IMPORT_RUNNER.is_alive():
        return
    _IMPORT_RUNNER = threading.Thread(target=_import_runner_loop, daemon=True)
    _IMPORT_RUNNER.start()


def _import_runner_loop() -> None:
    global _IMPORT_NEW_BATCH
    while True:
        with _IMPORT_LOCK:
            while not _IMPORT_PENDING:
                _IMPORT_LOCK.wait()
            job = _IMPORT_PENDING.pop(0)
            new_batch = _IMPORT_NEW_BATCH
            _IMPORT_NEW_BATCH = False
            with IMPORT_JOB.lock:
                IMPORT_JOB.queue = list(_IMPORT_PENDING)
                IMPORT_JOB.root = job["root"]
                if new_batch:
                    IMPORT_JOB.results = []      # 新一批从零累计
                IMPORT_JOB.summary = None
        IMPORT_JOB.begin(f"导入进行中：{Path(job['root']).name}")
        try:
            import import_media
            import_media.import_files(
                Path(job["root"]), job["lib"],
                manual_tags=job["params"].get("manual_tags") or [],
                caption=job["params"].get("caption") or "",
                source_action=job["params"].get("source_action") or "delete",
                recursive=job["params"].get("recursive", True) is not False,
                emit=IMPORT_JOB.update)
            IMPORT_JOB.finish()
        except Exception as exc:
            IMPORT_JOB.finish(str(exc))
        finally:
            with IMPORT_JOB.lock:
                IMPORT_JOB.root = None
                IMPORT_JOB.queue = list(_IMPORT_PENDING)


def enqueue_import(root: str, lib: dict, params: dict) -> dict:
    """把一次导入加入串行队列；返回 {queued, position}。position 为前面还有几个任务。"""
    global _IMPORT_NEW_BATCH
    _ensure_import_runner()
    with _IMPORT_LOCK:
        idle = (not _IMPORT_PENDING) and (not IMPORT_JOB.running)
        ahead = len(_IMPORT_PENDING) + (1 if IMPORT_JOB.running else 0)
        if idle:
            _IMPORT_NEW_BATCH = True     # 空闲时新入队 → 视为新一批
        _IMPORT_PENDING.append({"root": root, "lib": lib, "params": params})
        with IMPORT_JOB.lock:
            IMPORT_JOB.queue = list(_IMPORT_PENDING)
        _IMPORT_LOCK.notify()
    return {"queued": ahead > 0, "position": ahead}


# 选中的路径写入 argv[1] 指定的文件（UTF-8），不走 stdout：
# 子进程 stdout 编码取决于其启动环境（cp936/UTF-8 都可能），按固定编码解码中文路径会失败。
_PICK_FOLDER_SCRIPT = (
    "import sys\n"
    "import tkinter as tk\n"
    "from tkinter import filedialog\n"
    "root=tk.Tk(); root.withdraw(); root.attributes('-topmost', True)\n"
    "p=filedialog.askdirectory(title='选择文件夹')\n"
    "root.destroy()\n"
    "open(sys.argv[1],'w',encoding='utf-8').write(p or '')\n"
)


def pick_folder() -> str:
    """用子进程弹原生目录选择框，返回选中路径（取消/不可用返回空串）。

    子进程方式规避 tkinter 需要 GUI 主线程的问题；服务端进程本身不持有 GUI。
    """
    import subprocess
    import sys as _sys
    import tempfile
    fd, out_name = tempfile.mkstemp(prefix="pickdir_", suffix=".txt")
    os.close(fd)
    try:
        try:
            proc = subprocess.run([_sys.executable, "-c", _PICK_FOLDER_SCRIPT, out_name],
                                  capture_output=True, timeout=180)
        except (OSError, subprocess.SubprocessError):
            return ""
        if proc.returncode != 0:
            return ""
        try:
            path = Path(out_name).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""
    finally:
        try:
            os.unlink(out_name)
        except OSError:
            pass
    if not path:
        return ""
    try:
        p = Path(path).expanduser().resolve()
    except Exception:
        return ""
    return str(p) if p.is_dir() else ""


def reveal_file(lib: dict, rel_path: str) -> dict:
    """在资源管理器里定位库内文件；文件不存在时退化为打开其父目录。

    只接受库目录内的相对路径，越界（.. / 绝对路径）一律拒绝。
    """
    raw = str(rel_path or "").strip()
    if not raw:
        raise ValueError("缺少文件路径")
    rel = Path(raw.replace("\\", "/"))
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("文件路径不合法")
    root = ml.library_out_dir(lib).resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise ValueError("文件路径不合法")
    if not target.exists():
        parent = target.parent
        while not parent.exists() and parent != root and root in parent.parents:
            parent = parent.parent
        if not parent.exists():
            raise ValueError("目录不存在")
        os.startfile(str(parent))
        return {"path": str(parent), "selected": False}
    # 加密库里的文件是密文：在资源管理器里双击打不开，只会让用户以为文件坏了
    if vault is not None and vault.is_vault_file(target):
        raise ValueError("该文件已加密，资源管理器无法打开；请在网页中查看，或先导出为明文")
    # explorer /select 会打开父目录并选中文件（Windows 专用）
    import subprocess
    subprocess.Popen(["explorer", "/select,", str(target)])
    return {"path": str(target), "selected": True}


def _job_busy() -> str | None:
    """归档/还原/迁移类任务的互斥检查：返回占用提示，空闲返回 None。

    注意：导入不在此列——多次导入走串行队列（enqueue_import），可连续排队。
    """
    if ARCHIVE_JOB.running:
        return "归档任务正在进行中，请等它结束"
    if TELEGRAM_INGEST_JOB.running:
        return "下载目录回灌正在进行中，请等它结束"
    if RESTORE_JOB.running:
        return "已有还原任务在进行"
    if MIGRATE.status == "running":
        return "正在迁移媒体库，请等迁移结束再操作"
    if VISUAL_JOB.running:
        return "视觉判重扫描正在进行中，请等它结束"
    if DARK_THUMB_JOB.running:
        return "重抽纯色缩略图正在进行中，请等它结束"
    if THUMB_REPAIR_JOB.running:
        return "补缩略图任务正在进行中，请等它结束"
    if THUMB_ORPHAN_JOB.running:
        return "清理冗余缩略图正在进行中，请等它结束"
    if EXPORT_JOB.running:
        return "导出任务正在进行中，请等它结束"
    if DELETE_JOB.running:
        return "删除任务正在进行中，请等它结束"
    if TRANSFER_JOB.running:
        return "跨库转移任务正在进行中，请等它结束"
    return None


# --------------------------------------------------------------------------- #
# 视觉判重（方案 docs/plans/视觉判重方案.md）：后台扫描任务 + 分组/决定/清理
# --------------------------------------------------------------------------- #
class VisualJob(ArchiveJob):
    """视觉判重扫描后台任务（单工作线程，经 _job_busy 与归档/还原/迁移互斥）。"""

    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "progress":
                total = payload.get("total", 0) or 0
                done = payload.get("done", 0)
                self.progress = dict(payload)
                self.message = f"计算缩略图指纹 {done}/{total}"
            elif name == "stage":
                # 粗筛后的比对/聚类阶段没有逐条进度，也要给出阶段状态
                total = payload.get("total", 0) or 0
                done = payload.get("done", 0)
                self.progress = {"done": done, "total": total} if total else {}
                msg = payload.get("message") or "扫描中"
                self.message = f"{msg} {done}/{total}" if total else msg
            elif name == "done":
                self.progress = {}
                self.summary = payload
                if payload.get("unavailable"):
                    self.message = "未检测到可用的视频解码后端（PyAV/ffmpeg），视觉判重不可用"
                else:
                    self.message = (f"扫描完成：{payload.get('groups', 0)} 组疑似重复"
                                    f"（{payload.get('members', 0)} 个内容）")

    def begin(self, message: str = "视觉判重扫描进行中...") -> None:
        with self.lock:
            self.status = "running"
            self.message = message
            self.error = None
            self.progress = {}
            self.summary = None
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.finished_at = None

    def snapshot(self) -> dict:
        with self.lock:
            return {"status": self.status, "message": self.message,
                    "error": self.error, "progress": dict(self.progress),
                    "summary": self.summary, "started_at": self.started_at,
                    "finished_at": self.finished_at}


VISUAL_JOB = VisualJob()


class DarkThumbJob(ArchiveJob):
    """重抽纯色缩略图后台任务（方案 docs/plans/缩略图体检方案.md）。"""

    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "progress":
                total = payload.get("total", 0) or 0
                done = payload.get("done", 0)
                self.progress = dict(payload)
                self.message = f"重抽纯色缩略图 {done}/{total}"
            elif name == "done":
                self.progress = {}
                self.summary = payload
                if not payload.get("ffmpeg"):
                    self.message = "未检测到可用的视频解码后端（PyAV/ffmpeg），无法重抽纯色缩略图"
                else:
                    self.message = (f"重抽完成：检查 {payload.get('checked', 0)} 个，"
                                    f"纯色 {payload.get('solid', 0)} 个，"
                                    f"修好 {payload.get('fixed', 0)} 个")

    def begin(self, message: str = "重抽纯色缩略图进行中...") -> None:
        with self.lock:
            self.status = "running"
            self.message = message
            self.error = None
            self.progress = {}
            self.summary = None
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.finished_at = None


DARK_THUMB_JOB = DarkThumbJob()


class ThumbRepairJob(ArchiveJob):
    """补缺失缩略图后台任务：图片走 Pillow、视频走 ffmpeg（复用 thumbs.extract_frame）。"""

    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "progress":
                total = payload.get("total", 0) or 0
                done = payload.get("done", 0)
                self.progress = dict(payload)
                self.message = f"补缩略图 {done}/{total}"
            elif name == "done":
                self.progress = {}
                self.summary = payload
                if not payload.get("ffmpeg") and not payload.get("pillow"):
                    self.message = "未检测到视频解码后端（PyAV/ffmpeg）与 Pillow，无法补缩略图"
                else:
                    self.message = (f"补图完成：待补 {payload.get('checked', 0)} 个，"
                                    f"成功 {payload.get('ok', 0)} 个，"
                                    f"失败 {payload.get('failed', 0)} 个")

    def begin(self, message: str = "补缩略图进行中...") -> None:
        with self.lock:
            self.status = "running"
            self.message = message
            self.error = None
            self.progress = {}
            self.summary = None
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.finished_at = None


THUMB_REPAIR_JOB = ThumbRepairJob()


class ThumbOrphanJob(ArchiveJob):
    """清理冗余缩略图后台任务：把 .thumbs 下不被 B 库引用的缩略图移入回收站。"""

    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "progress":
                total = payload.get("total", 0) or 0
                done = payload.get("done", 0)
                self.progress = dict(payload)
                self.message = f"清理冗余缩略图 {done}/{total}"
            elif name == "done":
                self.progress = {}
                self.summary = payload
                self.message = (f"清理完成：移入回收站 {payload.get('moved', 0)} 个，"
                                f"失败 {len(payload.get('failed') or [])} 个")

    def begin(self, message: str = "清理冗余缩略图进行中...") -> None:
        with self.lock:
            self.status = "running"
            self.message = message
            self.error = None
            self.progress = {}
            self.summary = None
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.finished_at = None


THUMB_ORPHAN_JOB = ThumbOrphanJob()


# --------------------------------------------------------------------------- #
# 导出 / 删除（方案 docs/plans/导出与删除方案.md §2.3）
# --------------------------------------------------------------------------- #
class ExportJob(ArchiveJob):
    """导出后台任务：plan → copy/move(done/total) → purge → done。"""

    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "plan":
                self.progress = {"done": 0, "total": payload.get("total", 0)}
                self.message = (f"准备导出 {payload.get('total', 0)} 个内容"
                                f"（{'移动' if payload.get('mode') == 'mv' else '复制'}）")
            elif name == "copy":
                self.progress = dict(payload)
                self.message = (f"导出 {payload.get('done', 0)}/{payload.get('total', 0)}"
                                f" · {payload.get('name', '')}")
            elif name == "purge":
                self.progress = {"done": 0, "total": payload.get("total", 0)}
                self.message = "已移动，正在清理库内剩余文件"
            elif name == "done":
                self.progress = {}
                self.summary = payload
                self.message = (f"导出完成：{payload.get('exported', 0)} 个文件，"
                                f"清理库内 {payload.get('purged', {}).get('removed_paths', 0)}"
                                f" 条路径，失败 {len(payload.get('failed') or [])}")

    def finish(self, error: str | None = None, message: str | None = None) -> None:
        with self.lock:
            self.status = "error" if error else "done"
            self.error = error
            if message:
                self.message = message
            elif error:
                self.message = "导出失败"
            self.progress = {}
            self.finished_at = datetime.now().isoformat(timespec="seconds")


EXPORT_JOB = ExportJob()


class DeleteJob(ArchiveJob):
    """删除后台任务：plan → trash(done/total) → db → done。"""

    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "plan":
                self.progress = {"done": 0, "total": payload.get("total", 0)}
                self.message = f"准备删除 {payload.get('total', 0)} 个内容"
            elif name == "trash":
                self.progress = dict(payload)
                self.message = (f"删除 {payload.get('done', 0)}/{payload.get('total', 0)}"
                                f" · {payload.get('name', '')}")
            elif name == "db":
                self.message = "正在清理账本记录"
            elif name == "done":
                self.progress = {}
                self.summary = payload
                self.message = (f"删除完成：{payload.get('contents', 0)} 个内容 / "
                                f"{payload.get('removed_paths', 0)} 条路径，"
                                f"失败 {len(payload.get('failed') or [])}")

    def finish(self, error: str | None = None, message: str | None = None) -> None:
        with self.lock:
            self.status = "error" if error else "done"
            self.error = error
            if message:
                self.message = message
            elif error:
                self.message = "删除失败"
            self.progress = {}
            self.finished_at = datetime.now().isoformat(timespec="seconds")


DELETE_JOB = DeleteJob()


class TransferJob(ArchiveJob):
    """跨库转移后台任务：plan → copy(done/total) → purge → done。

    mode='cp' 源库只读；mode='mv' 搬完后清理源库剩余硬链接/缩略图/B 行。
    """

    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "plan":
                self.progress = {"done": 0, "total": payload.get("total", 0)}
                act = "移动" if payload.get("mode") == "mv" else "复制"
                self.message = (f"准备{act} {payload.get('total', 0)} 个内容到 "
                                f"{payload.get('target', '')}")
            elif name == "copy":
                self.progress = dict(payload)
                self.message = (f"转移 {payload.get('done', 0)}/{payload.get('total', 0)}"
                                f" · {payload.get('name', '')}")
            elif name == "purge":
                self.message = "已移动，正在清理源库剩余硬链接与缩略图"
            elif name == "done":
                self.progress = {}
                self.summary = payload
                purged = payload.get("purged") or {}
                tail = (f"，清理源库 {purged.get('removed_paths', 0)} 条路径"
                        if payload.get("mode") == "mv" else "")
                self.message = (f"转移完成：复制 {payload.get('copied', 0)} 个内容，"
                                f"合并 {payload.get('merged', 0)} 个重复内容"
                                f"{tail}，失败 {len(payload.get('failed') or [])}")

    def finish(self, error: str | None = None, message: str | None = None) -> None:
        with self.lock:
            self.status = "error" if error else "done"
            self.error = error
            if message:
                self.message = message
            elif error:
                self.message = "转移失败"
            self.progress = {}
            self.finished_at = datetime.now().isoformat(timespec="seconds")


TRANSFER_JOB = TransferJob()


def _brief_job(snap: dict) -> dict:
    """精简任务快照：/api/status 每 1.5 秒轮询一次，日志类字段不能带上去。"""
    return {k: v for k, v in snap.items() if k not in ("logs", "results")}


def _library_arg(lib_id) -> dict | None:
    """按 id 取库；不接受聚合态（'all' 无法确定归属）。"""
    if (lib_id or "") == "all":
        return None
    return ml.get_library(lib_id) if lib_id else ml.active_library()


def _norm_tag_list(raw) -> list[str]:
    if isinstance(raw, str):
        raw = raw.split(",")
    return [str(t).strip() for t in (raw or []) if str(t).strip()]


def _norm_sha_list(raw) -> list[str]:
    """选中内容的 sha 列表（导出/转移严格按选中项时使用）。"""
    out: list[str] = []
    for item in raw or []:
        sha = item.get("sha256") if isinstance(item, dict) else item
        sha = str(sha or "").strip().lower()
        if sha and sha not in out:
            out.append(sha)
    return out


def export_preview(lib: dict, tags, target: str, mode: str, items=None) -> dict:
    """导出预览：只读库与磁盘，返回目录树/统计/冲突明细。"""
    import export_media as xm

    lib_root = Path(ml.library_out_dir(lib))
    conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
    try:
        plan = xm.build_export_plan(conn, lib_root, _norm_tag_list(tags), target,
                                    shas=_norm_sha_list(items))
    finally:
        conn.close()
    return {"tree": plan["tree"], "totals": plan["totals"],
            "conflicts": plan["conflicts"], "skipped": plan["skipped"],
            "warnings": plan["warnings"], "mode": mode}


def start_export_job(lib: dict, tags, target: str, mode: str,
                     delete_source: bool, items=None) -> None:
    """启动导出后台任务（start 时重新建计划，避免 preview 到执行之间的库变动）。"""
    EXPORT_JOB.begin("导出进行中...")
    lib_root = ml.library_out_dir(lib)
    shas = _norm_sha_list(items)

    def worker():
        import export_media as xm

        conn = None
        try:
            conn = ml.open_b_db(Path(lib_root) / ml.MEDIA_DB_NAME)
            plan = xm.build_export_plan(conn, lib_root, _norm_tag_list(tags), target,
                                        shas=shas)
            result = xm.run_export(plan, mode=mode, target=target,
                                   delete_source=delete_source,
                                   emit=EXPORT_JOB.update)
            EXPORT_JOB.update("done", result)
            EXPORT_JOB.finish()
        except xm.Cancelled:
            EXPORT_JOB.finish(None, "已取消（已导出的文件保留在目标目录，未处理的内容仍在库内）")
        except Exception as exc:
            EXPORT_JOB.finish(str(exc))
        finally:
            if conn is not None:
                conn.close()

    threading.Thread(target=worker, daemon=True).start()


def delete_preview(lib: dict, items, tags, include_cold: bool) -> dict:
    """删除预览：SQL 聚合，不 stat 磁盘。"""
    import export_media as xm

    lib_root = Path(ml.library_out_dir(lib))
    conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
    try:
        plan = xm.build_delete_plan(conn, lib_root, items=items,
                                    tags=_norm_tag_list(tags),
                                    include_cold=bool(include_cold))
    finally:
        conn.close()
    return {"totals": plan["totals"], "cold_items": plan["cold_items"],
            "groups": plan["groups"]}


def start_delete_job(lib: dict, items, tags, permanent: bool,
                     include_cold: bool) -> None:
    """启动删除后台任务（默认回收站；永久删除需 permanent=True）。"""
    DELETE_JOB.begin("删除进行中...")
    lib_root = Path(ml.library_out_dir(lib))

    def worker():
        import export_media as xm

        conn = None
        try:
            conn = ml.open_b_db(Path(lib_root) / ml.MEDIA_DB_NAME)
            plan = xm.build_delete_plan(conn, lib_root, items=items,
                                        tags=_norm_tag_list(tags),
                                        include_cold=bool(include_cold))
            total = len(plan["shas"])
            DELETE_JOB.update("plan", {"total": total})

            def emit(done, tot):
                DELETE_JOB.update("trash", {"done": done, "total": tot})

            result = ml.purge_contents(conn, lib_root, plan["shas"],
                                       permanent=bool(permanent), emit=emit)
            summary = {"contents": len(result["shas"]),
                       "removed_paths": result["removed_paths"],
                       "removed_thumbs": result["removed_thumbs"],
                       "freed": result["freed"], "failed": result["failed"],
                       "permanent": bool(permanent)}
            DELETE_JOB.update("done", summary)
            DELETE_JOB.finish()
        except ml.DependencyError as exc:
            DELETE_JOB.finish(str(exc))
        except Exception as exc:
            DELETE_JOB.finish(str(exc))
        finally:
            if conn is not None:
                conn.close()

    threading.Thread(target=worker, daemon=True).start()


def _transfer_mode(raw) -> str:
    """转移方式：只有显式传 cp 才复制，默认 mv（用户期望「搬到另一个库」）。"""
    return "cp" if str(raw or "").strip().lower() == "cp" else "mv"


def _transfer_roots(src_lib: dict, dst_lib: dict) -> tuple[Path, Path]:
    """校验源/目标库并返回两者的库根目录（同库、目标不可用时报错）。"""
    src_root = ml.library_out_dir(src_lib)
    dst_root = ml.library_out_dir(dst_lib)
    if src_root.resolve() == dst_root.resolve():
        raise ValueError("源库与目标库是同一个库，请选择另一个库")
    if not dst_root.exists():
        raise ValueError(f"目标库目录不存在：{dst_root}")
    return Path(src_root), Path(dst_root)


def _open_transfer_dbs(src_root: Path, dst_root: Path):
    src_db = src_root / ml.MEDIA_DB_NAME
    if not src_db.exists():
        raise ValueError("源库还没有媒体索引，无法转移")
    return ml.open_b_db(src_db), ml.open_b_db(dst_root / ml.MEDIA_DB_NAME)


def transfer_preview(src_lib: dict, dst_lib: dict, tags, mode: str = "mv",
                     items=None) -> dict:
    """跨库转移预览：只读源/目标库与磁盘，返回统计与明细。"""
    import transfer_media as tm

    src_root, dst_root = _transfer_roots(src_lib, dst_lib)
    src_conn, dst_conn = _open_transfer_dbs(src_root, dst_root)
    try:
        plan = tm.build_transfer_plan(src_conn, src_root, _norm_tag_list(tags),
                                      dst_conn, dst_root,
                                      shas=_norm_sha_list(items))
        need = (tm._cross_volume_bytes(plan["entries"], src_root, dst_root)
                if mode == "mv" else plan["totals"]["bytes"])
    finally:
        src_conn.close()
        dst_conn.close()
    entries = plan["entries"]
    return {"totals": plan["totals"], "skipped": plan["skipped"],
            "warnings": plan["warnings"], "mode": mode, "need_bytes": need,
            "items": [{"name": e["name"], "size": e["size"], "kind": e["kind"],
                       "merge": e["merge"], "dst_rel": e["dst_rel"]}
                      for e in entries[:tm.PREVIEW_DETAIL_LIMIT]],
            "target": {"id": dst_lib.get("id"), "name": dst_lib.get("name"),
                       "path": str(dst_root)}}


def start_transfer_job(src_lib: dict, dst_lib: dict, tags,
                       mode: str = "mv", items=None) -> None:
    """启动跨库转移后台任务（start 时重建计划，避免 preview 到执行之间的变动）。"""
    mode = "cp" if (mode or "").strip().lower() == "cp" else "mv"
    TRANSFER_JOB.begin("跨库转移进行中...")
    src_root = Path(ml.library_out_dir(src_lib))
    dst_root = Path(ml.library_out_dir(dst_lib))
    tag_list = _norm_tag_list(tags)
    shas = _norm_sha_list(items)

    def worker():
        import transfer_media as tm

        src_conn = dst_conn = None
        try:
            src_conn = ml.open_b_db(src_root / ml.MEDIA_DB_NAME)
            dst_conn = ml.open_b_db(dst_root / ml.MEDIA_DB_NAME)
            plan = tm.build_transfer_plan(src_conn, src_root, tag_list,
                                          dst_conn, dst_root, shas=shas)
            if not plan["entries"]:
                TRANSFER_JOB.finish(None, "没有可转移的内容（可能都是纯文本或已归档）")
                return
            result = tm.run_transfer(plan, mode=mode, emit=TRANSFER_JOB.update)
            TRANSFER_JOB.update("done", result)
            TRANSFER_JOB.finish()
        except tm.Cancelled:
            TRANSFER_JOB.finish(None, "已取消（已完成的部分保留，源库剩余内容未改动）")
        except Exception as exc:
            TRANSFER_JOB.finish(str(exc))
        finally:
            if src_conn is not None:
                src_conn.close()
            if dst_conn is not None:
                dst_conn.close()

    threading.Thread(target=worker, daemon=True).start()


def run_dark_thumb_scan(lib: dict, since: str | None = None,
                        until: str | None = None) -> None:
    """启动后台黑图体检（单库）。"""
    import thumbs

    lib_root = Path(ml.library_out_dir(lib))
    DARK_THUMB_JOB.begin()

    def worker():
        cfg = ml.service_config()
        conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
        try:
            b_since, b_until = ml.date_bounds(since, until)
            summary = thumbs.scan_dark_thumbs(
                lib_root, conn, cfg, since=b_since, until=b_until,
                emit=DARK_THUMB_JOB.update)
            with DARK_THUMB_JOB.lock:
                DARK_THUMB_JOB.summary = summary
            DARK_THUMB_JOB.finish()
        except Exception as exc:
            DARK_THUMB_JOB.finish(str(exc))
        finally:
            conn.close()

    threading.Thread(target=worker, daemon=True).start()


def run_thumb_repair(lib: dict) -> None:
    """启动后台补缺失缩略图（单库，图片走 Pillow / 视频走 ffmpeg）。"""
    import thumbs

    lib_root = Path(ml.library_out_dir(lib))
    THUMB_REPAIR_JOB.begin()

    def worker():
        try:
            cfg = ml.service_config()
            conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
        except VaultLocked:
            THUMB_REPAIR_JOB.finish("保险箱已锁定，请先解锁")
            return
        try:
            cancel = vault.CancelToken(lib_root) if vault else None
            try:
                summary = thumbs.repair_missing_thumbs(
                    lib_root, conn, cfg, emit=THUMB_REPAIR_JOB.update,
                    cancel=cancel)
            finally:
                if cancel:
                    cancel.close()
            with THUMB_REPAIR_JOB.lock:
                THUMB_REPAIR_JOB.summary = summary
            if summary.get("cancelled"):
                THUMB_REPAIR_JOB.finish(message="保险箱已锁定，补图已中止")
            else:
                THUMB_REPAIR_JOB.finish()
        except Exception as exc:
            THUMB_REPAIR_JOB.finish(str(exc))
        finally:
            conn.close()

    threading.Thread(target=worker, daemon=True).start()


def run_orphan_purge(lib: dict, dry_run: bool = False) -> None:
    """清理冗余缩略图。dry_run 时同步执行并直接返回统计（不启线程）。"""
    import thumbs

    lib_root = Path(ml.library_out_dir(lib))
    if dry_run:
        conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
        try:
            return thumbs.orphan_thumbs(lib_root, conn)
        finally:
            conn.close()

    THUMB_ORPHAN_JOB.begin()

    def worker():
        try:
            conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
        except VaultLocked:
            THUMB_ORPHAN_JOB.finish("保险箱已锁定，请先解锁")
            return
        try:
            summary = thumbs.purge_orphan_thumbs(lib_root, conn,
                                                 emit=THUMB_ORPHAN_JOB.update)
            with THUMB_ORPHAN_JOB.lock:
                THUMB_ORPHAN_JOB.summary = summary
            THUMB_ORPHAN_JOB.finish()
        except Exception as exc:
            THUMB_ORPHAN_JOB.finish(str(exc))
        finally:
            conn.close()

    threading.Thread(target=worker, daemon=True).start()


def run_visual_scan(lib: dict) -> None:
    """启动后台视觉判重扫描（单库）。"""
    lib_root = Path(ml.library_out_dir(lib))
    VISUAL_JOB.begin()

    def worker():
        try:
            cfg = ml.service_config()
            conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
        except VaultLocked:
            VISUAL_JOB.finish("保险箱已锁定，请先解锁")
            return
        try:
            cancel = vault.CancelToken(lib_root) if vault else None
            try:
                summary = visual_dedup.scan_library(
                    lib_root, conn, cfg, emit=VISUAL_JOB.update, cancel=cancel)
            finally:
                if cancel:
                    cancel.close()
            with VISUAL_JOB.lock:
                VISUAL_JOB.summary = summary
            if summary.get("cancelled"):
                VISUAL_JOB.finish(message="保险箱已锁定，扫描已中止")
            else:
                VISUAL_JOB.finish()
        except Exception as exc:
            VISUAL_JOB.finish(str(exc))
        finally:
            conn.close()

    threading.Thread(target=worker, daemon=True).start()


VISUAL_KEEP_QUALITY_GAP_RATIO = 2.0


def _keep_sort_key(item: dict) -> tuple:
    """基础质量排序（方案 §4.7）：本地存在且 local → 分辨率像素 → 码率 → size，降序。"""
    exists = 1 if (item.get("exists") and item.get("state") == ml.FILE_STATE_LOCAL) else 0
    pixels = int(item.get("width") or 0) * int(item.get("height") or 0)
    return (exists, pixels, int(item.get("bitrate") or 0), int(item.get("size") or 0))


def _large_keep_quality_gap(best: dict, tagged: dict) -> bool:
    """最佳质量项是否在像素、码率或大小上至少达到有标签项的 2 倍。"""
    best_pixels = int(best.get("width") or 0) * int(best.get("height") or 0)
    tagged_pixels = int(tagged.get("width") or 0) * int(tagged.get("height") or 0)
    pairs = ((best_pixels, tagged_pixels),
             (int(best.get("bitrate") or 0), int(tagged.get("bitrate") or 0)),
             (int(best.get("size") or 0), int(tagged.get("size") or 0)))
    return any(a >= b * VISUAL_KEEP_QUALITY_GAP_RATIO
               for a, b in pairs if a > 0 and b > 0)


def _prefer_tagged_keep(items: list[dict]) -> None:
    """质量差距不大时把最高质量的有标签项提为推荐；本地可用优先级保持不变。"""
    if not items or items[0].get("tags"):
        return
    best = items[0]
    best_exists = _keep_sort_key(best)[0]
    tagged = next((it for it in items[1:]
                   if it.get("tags") and _keep_sort_key(it)[0] == best_exists
                   and not _large_keep_quality_gap(best, it)), None)
    if tagged is not None:
        items.remove(tagged)
        items.insert(0, tagged)


def _member_rows(conn: sqlite3.Connection, sha: str) -> list[dict]:
    gone = _remote_deleted_expr(conn)
    coll = ("(SELECT GROUP_CONCAT(cf.collection_id, ',') FROM collection_files cf "
            "WHERE cf.sha256=f.sha256)") if _has_table(conn, "collection_files") else "NULL"
    rows = conn.execute(
        f"SELECT f.sha256,f.path,f.name,f.size,f.duration,f.kind,f.msg_id,f.date,"
        f"{_meta_select(conn)}{gone} AS remote_deleted,f.state,"
        f"(SELECT COUNT(*) FROM files c WHERE c.sha256=f.sha256) AS copies,"
        f"(SELECT GROUP_CONCAT(ft.tag, ',') FROM file_tags ft WHERE ft.sha256=f.sha256) "
        f"AS tag_union,{coll} AS collection_union "
        f"FROM files f WHERE f.sha256=? ORDER BY f.date ASC, f.msg_id ASC", (sha,)).fetchall()
    return [dict(r) for r in rows]


VISUAL_GROUPS_PER = 20          # 分组页默认每页组数
VISUAL_GROUPS_PER_MAX = 100     # 单页上限，防止前端传大值把全量拉回来


def _visual_confidence(members: list[dict]) -> tuple[int, str, list[str]]:
    """组置信度 → (0-100 分, high/mid/low, 依据)。只用于展示与「一键处理」，不改判重结果。

    分量：组内两两最大 dHash 距离（无指纹时退回存储的 hamming）、尺寸比、
    视频额外看时长差与分辨率。任一「指纹缺失 / kind 混杂 / 视频分辨率不一致」直接判低。
    """
    kinds = {m.get("kind") for m in members if m.get("kind")}
    sigs = [bytes(m["sig"]) for m in members if m.get("sig")]
    reasons: list[str] = []
    if len(kinds) > 1:
        return 0, "low", ["kind_mixed"]
    timed = next(iter(kinds), None) in ml.VISUAL_TIMED_KINDS

    if len(sigs) >= 2:
        dmax = max(visual_dedup.hamming(a, b)
                   for i, a in enumerate(sigs) for b in sigs[i + 1:])
        reasons.append(f"hamming={dmax}")
    else:
        dmax = max(int(m.get("hamming") or 0) for m in members)
        reasons.append("hamming=stored" if sigs else "sig_missing")
    # 有成员缺指纹时组内距离不可信，不给高置信
    sig_missing = len(sigs) < len(members)

    sizes = [int(m["size"]) for m in members if m.get("size")]
    ratio = (min(sizes) / max(sizes)) if len(sizes) == len(members) and max(sizes) > 0 else 0.0
    reasons.append(f"size_ratio={ratio:.2f}")

    # 分段公式（方案 A）：dmax 落在平台区记满分，之后按「跨组下沿」比例衰减，
    # 不再把判重阈值 VISUAL_HAMMING_MAX 当分母（否则阈值边缘必然 0 分）。
    flat, scale = ml.VISUAL_HASH_CONF_FLAT, ml.VISUAL_HASH_CONF_SCALE
    s_hash = 1.0 if dmax <= flat else max(0.0, 1.0 - (dmax - flat) / (scale - flat))
    s_size = 0.0 if ratio <= 0 else max(
        0.0, 1.0 - min(1.0, abs(math.log(ratio)) / math.log(ml.VISUAL_SIZE_RATIO_MAX)))

    if timed:
        durs = [float(m["duration"]) for m in members if m.get("duration")]
        if len(durs) != len(members) or max(durs) <= 0:
            return 40, "low", reasons + ["dur_missing"]
        delta = (max(durs) - min(durs)) / max(durs)
        s_dur = max(0.0, 1.0 - min(1.0, delta / ml.VISUAL_DURATION_TOL))
        res = {(m.get("width"), m.get("height")) for m in members}
        reasons.append(f"dur_delta={delta:.3f}")
        if len(res) > 1:
            return 60, "low", reasons + ["res_mismatch"]
        conf = 100.0 * (0.65 * s_hash + 0.15 * s_size + 0.20 * s_dur)
        strict = dmax <= ml.VISUAL_STRICT_HAMMING and ratio >= 0.95 and delta <= ml.VISUAL_DURATION_TOL / 2
    else:
        conf = 100.0 * (0.80 * s_hash + 0.20 * s_size)
        strict = dmax <= ml.VISUAL_STRICT_HAMMING and ratio >= 0.95

    score = int(round(max(0.0, min(100.0, conf))))
    if len(members) > ml.VISUAL_AUTO_MAX_MEMBERS:
        return score, ("mid" if score >= ml.VISUAL_CONF_MID else "low"), reasons + ["group_too_big"]
    if strict and not sig_missing and score >= ml.VISUAL_CONF_HIGH:
        return score, "high", reasons
    if score >= ml.VISUAL_CONF_MID:
        return score, "mid", reasons
    return score, "low", reasons


def _dup_group_key(shas: list[str]) -> str:
    """组身份摘要：组号会随重扫变化，用「成员 sha 集合」判定仍是同一组，忽略状态才可跨重扫保留。"""
    uniq = sorted({(s or "").strip().lower() for s in shas if s})
    return hashlib.sha1(",".join(uniq).encode("utf-8")).hexdigest()


def _group_meta(conn: sqlite3.Connection, l: dict) -> list[dict]:
    """取库内每组元信息（不加载成员详情）：成员 sha、最后日期、批次、置信度。

    大库（几万组）只在这一步做一次聚合查询；成员详情留给当前页。
    """
    if not _has_table(conn, "dup_groups"):
        return []
    sig_join = ("LEFT JOIN visual_sigs v ON v.sha256=g.sha256"
                if _has_table(conn, "visual_sigs") else "")
    sig_cols = (", MAX(v.sig) AS sig, MAX(v.status) AS sig_status"
                if sig_join else ", NULL AS sig, NULL AS sig_status")
    rows = conn.execute(
        "SELECT g.group_id AS group_id, g.sha256 AS sha256, g.hamming AS hamming, "
        "MAX(g.scan_id) AS scan_id, MAX(f.date) AS last_date, "
        "MAX(f.size) AS size, MAX(f.kind) AS kind, MAX(f.duration) AS duration, "
        "MAX(f.width) AS width, MAX(f.height) AS height" + sig_cols + " "
        "FROM dup_groups g LEFT JOIN files f ON f.sha256=g.sha256 " + sig_join + " "
        "GROUP BY g.group_id, g.sha256 "
        "ORDER BY g.group_id").fetchall()
    if not rows:
        return []
    decisions = {r["sha256"]: r["action"] for r in conn.execute(
        "SELECT sha256, action FROM dup_decisions").fetchall()}
    ignored_keys = ({r[0] for r in conn.execute(
        "SELECT group_key FROM dup_ignored_groups")}
        if _has_table(conn, "dup_ignored_groups") else set())
    # 组内被人工移出的成员：按「扫描出的完整组身份」记录，重扫后仍能对上
    excluded_map: dict[str, set[str]] = {}
    if _has_table(conn, "dup_excluded_members"):
        for r in conn.execute(
                "SELECT group_key, sha256 FROM dup_excluded_members").fetchall():
            excluded_map.setdefault(r[0], set()).add(r[1])
    scan_id = next((r["scan_id"] for r in rows if r["scan_id"]), None)
    groups: dict[int, dict] = {}
    for r in rows:
        g = groups.setdefault(r["group_id"], {"members": [], "last_date": None})
        g["members"].append({"sha256": r["sha256"], "hamming": r["hamming"],
                             "decision": decisions.get(r["sha256"]),
                             "size": r["size"], "kind": r["kind"],
                             "duration": r["duration"], "width": r["width"],
                             "height": r["height"],
                             "sig": r["sig"] if r["sig_status"] == "ok" else None})
        if r["last_date"] and (g["last_date"] or "") < r["last_date"]:
            g["last_date"] = r["last_date"]
    out = []
    for gid, g in groups.items():
        full_key = _dup_group_key([m["sha256"] for m in g["members"]])
        excluded = excluded_map.get(full_key, set())
        kept = [m for m in g["members"] if m["sha256"] not in excluded]
        dropped = [m for m in g["members"] if m["sha256"] in excluded]
        if not kept:
            continue          # 整组都被移出，不再作为分组出现
        # 「已处置」= 组内至多剩一个未决定项（N 选 1 达成），且确实做过决定。
        # 不用 all(decision)：保留项本身不写 dup_decisions（写了会被全站隐藏），
        # 用 all() 会让刚处理完的组一直留在待处置列表里。
        undecided = sum(1 for m in kept if not m["decision"])
        done = undecided <= 1 and undecided < len(kept)
        n_trashed = sum(1 for m in kept if m["decision"] == "trashed")
        # 移出后不足 2 个已构不成重复，视为处理完毕（仍可从这里恢复移出项）
        dissolved = len(kept) < 2
        if dissolved:
            done = True
        conf, level, reasons = _visual_confidence(kept)
        key = _dup_group_key([m["sha256"] for m in kept])
        out.append({"group_id": gid, "library_id": l["id"], "library_name": l["name"],
                    "scan_id": scan_id, "members": kept, "excluded": dropped,
                    "last_date": g["last_date"], "group_key": key,
                    "full_key": full_key, "dissolved": dissolved,
                    "confidence": conf, "conf_level": level, "conf_reasons": reasons,
                    "done": done, "ignored": key in ignored_keys,
                    "trashed_count": n_trashed})
    return out


def _group_items(conn: sqlite3.Connection, l: dict, group: dict) -> list[dict]:
    """加载单组成员详情（含推荐保留排序所需的元数据与决定）。"""
    items = []
    for m in group["members"]:
        shas = _member_rows(conn, m["sha256"])
        if not shas:
            continue
        # 优先选一个本地存在的路径（同内容多硬链接时，首条可能已归档），视频点播要用它
        lib_root = ml.library_out_dir(l)
        pick = next((s for s in shas
                     if s.get("state") != "restore_deleted"
                     and (lib_root / s["path"]).exists()), shas[0])
        enr = _enrich([pick], l)[0]
        enr["bitrate"] = (int(enr["size"] * 8 / max(1, enr["duration"]))
                          if enr.get("duration") and enr.get("size") else None)
        enr["hamming"] = m["hamming"]
        enr["copies_paths"] = len(shas)
        enr["exists_any"] = any(
            (ml.library_out_dir(l) / s["path"]).exists()
            for s in shas if s.get("state") != "restore_deleted")
        enr["decision"] = m["decision"]
        items.append(enr)
    items.sort(key=_keep_sort_key, reverse=True)
    _prefer_tagged_keep(items)
    return items


def _tag_sha_set(conn: sqlite3.Connection, tag: str) -> set[str] | None:
    """取「带某标签（含子标签）」的 sha 集合；tag 为空返回 None 表示不筛选。

    tag 为 UNTAGGED_TAG 时返回「有标签」的 sha 集合，由调用方反向判断。
    """
    if not tag:
        return None
    if not _has_table(conn, "file_tags"):
        return set()
    if tag == UNTAGGED_TAG:
        return {r[0] for r in conn.execute("SELECT DISTINCT sha256 FROM file_tags")}
    prefix = tag + ml.TAG_SEP
    return {r[0] for r in conn.execute(
        "SELECT DISTINCT sha256 FROM file_tags "
        "WHERE tag=? OR substr(tag,1,?)=?", (tag, len(prefix), prefix))}


def visual_groups(library: str | None, include_done: bool = False,
                  page: int = 1, per: int = VISUAL_GROUPS_PER,
                  min_conf: int | None = None,
                  status: str = "pending", order: str = "conf_desc",
                  tag: str | None = None) -> dict:
    """分组级分页返回当前扫描结果：先取全部组元信息，再只为当前页加载成员详情。

    status 三态（另加 all）：
        pending  待处置：未处置且未忽略
        done     已处置：组内已完成 N 选 1
        ignored  已忽略：人工点过「忽略」
        all      全部
    order 排序：conf_desc 置信度从高到低（默认）/ conf_asc 从低到高。
    include_done 仅为老调用方保留，等价于 status='all'。
    """
    if include_done:
        status = "all"
    if status not in ("pending", "done", "ignored", "all"):
        status = "pending"
    if order not in ("conf_desc", "conf_asc"):
        order = "conf_desc"
    lib, is_all = resolve_library(library)
    libs = online_libraries() if is_all else [lib]
    metas: list[dict] = []
    conns: dict[str, sqlite3.Connection] = {}
    libs_by_id: dict[str, dict] = {}
    tag_sets: dict[str, set[str] | None] = {}
    try:
        for l in libs:
            db_path = ml.library_db_path(l)
            if not db_path.exists():
                continue
            conn = _connect(db_path)
            conns[l["id"]] = conn
            libs_by_id[l["id"]] = l
            if tag:
                tag_sets[l["id"]] = _tag_sha_set(conn, tag)
            metas.extend(_group_meta(conn, l))
        if tag:
            # 组内任一成员带该标签即保留本组（含子标签、含已移出成员）；
            # 选「无标签」时反过来：整组成员都没有任何标签的组才展示
            def _hit(g: dict) -> bool:
                pool = tag_sets.get(g["library_id"]) or set()
                return any(m["sha256"] in pool
                           for m in list(g["members"]) + list(g["excluded"]))
            if tag == UNTAGGED_TAG:
                metas = [g for g in metas if not _hit(g)]
            else:
                metas = [g for g in metas if _hit(g)]
        pending = [g for g in metas if not g["done"] and not g["ignored"]]
        done = [g for g in metas if g["done"] and not g["ignored"]]
        ignored = [g for g in metas if g["ignored"]]
        shown = {"pending": pending, "done": done,
                 "ignored": ignored, "all": metas}[status]
        if min_conf:
            shown = [g for g in shown if g.get("confidence", 0) >= int(min_conf)]
        # 先按最后日期/库/组号定稳定次序，再按置信度排序（稳定排序，同分保持日期序）
        shown = sorted(shown, key=lambda g: (g["last_date"] or "", g["library_id"],
                                             g["group_id"]), reverse=True)
        shown = sorted(shown, key=lambda g: g.get("confidence") or 0,
                       reverse=(order == "conf_desc"))
        per = max(1, min(int(per or VISUAL_GROUPS_PER), VISUAL_GROUPS_PER_MAX))
        pages = max(1, (len(shown) + per - 1) // per)
        page = max(1, min(int(page or 1), pages))
        start = (page - 1) * per
        out: list[dict] = []
        for g in shown[start:start + per]:
            conn = conns.get(g["library_id"])
            lib_meta = libs_by_id.get(g["library_id"])
            if conn is None or lib_meta is None:
                continue
            items = _group_items(conn, lib_meta, g)
            excluded_items = (_group_items(conn, lib_meta, {"members": g["excluded"]})
                              if g.get("excluded") else [])
            out.append({"group_id": g["group_id"], "library_id": g["library_id"],
                        "library_name": g["library_name"], "group_key": g["group_key"],
                        "full_key": g["full_key"], "dissolved": g["dissolved"],
                        "done": g["done"], "ignored": g["ignored"],
                        "trashed_count": g.get("trashed_count", 0),
                        "keep": items[0]["sha256"] if items else None,
                        "confidence": g.get("confidence", 0),
                        "conf_level": g.get("conf_level", "low"),
                        "conf_reasons": g.get("conf_reasons", []),
                        "items": items, "excluded": excluded_items})
        scan_id = next((g["scan_id"] for g in metas if g["scan_id"]), None)
    finally:
        for conn in conns.values():
            conn.close()
    return {"scan_id": scan_id, "groups": out, "job": VISUAL_JOB.snapshot(),
            "page": page, "per": per, "pages": pages, "total_groups": len(shown),
            "status": status, "order": order, "tag": tag or "",
            "pending_groups": len(pending), "done_groups": len(done),
            "ignored_groups": len(ignored), "all_groups": len(metas)}


def visual_ignore(library: str | None, groups: list[dict] | None = None,
                  group_keys: list[str] | None = None,
                  ignored: bool = True) -> dict:
    """组级「忽略 / 取消忽略」：只影响分组页展示，不隐藏内容、不动文件。

    忽略按成员 sha 集合摘要（group_key）落库，重扫换组号后仍能对上；
    ignored=False 时删除忽略记录（恢复待处置）。
    """
    lib = ml.get_library(library) if library else None
    lib = lib or ml.active_library()
    lib_root = Path(ml.library_out_dir(lib))
    targets: list[tuple[str, list[str]]] = [
        (k, []) for k in (group_keys or []) if k]
    for g in groups or []:
        key = (g.get("group_key") or "").strip()
        members = [it.get("sha256") for it in (g.get("items") or [])
                   if it.get("sha256")]
        if not key and members:
            key = _dup_group_key(members)
        if key:
            targets.append((key, sorted(set(members))))
    merged: dict[str, list[str]] = {}
    for key, members in targets:
        merged.setdefault(key, members)
    conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
    try:
        changed = 0
        scan_id = visual_dedup.latest_scan_id(conn)
        for key, members in merged.items():
            if not ignored:
                cur = conn.execute(
                    "DELETE FROM dup_ignored_groups WHERE group_key=?", (key,))
                changed += cur.rowcount or 0
                continue
            conn.execute(
                "INSERT OR REPLACE INTO dup_ignored_groups"
                "(group_key,scan_id,shas,reason,created_at) VALUES(?,?,?,?,?)",
                (key, scan_id, ",".join(members), "manual", _now_iso()))
            changed += 1
        conn.commit()
    finally:
        conn.close()
    return {"updated": changed, "ignored": bool(ignored)}


def visual_exclude(library: str | None, full_key: str, sha256: str,
                   excluded: bool = True) -> dict:
    """把单条内容移出所在分组（或撤销移出）。

    按扫描出的「完整组身份摘要 full_key」+ sha 落库：重扫后组号变了仍能对上，
    剩余成员 <2 时该组自然消失。只影响分组展示，不隐藏、不动文件。
    """
    full_key = (full_key or "").strip()
    sha256 = (sha256 or "").strip().lower()
    if not full_key or not sha256:
        raise ValueError("缺少 full_key 或 sha256")
    lib = ml.get_library(library) if library else None
    lib = lib or ml.active_library()
    conn = ml.open_b_db(ml.library_out_dir(lib) / ml.MEDIA_DB_NAME)
    try:
        if excluded:
            conn.execute(
                "INSERT OR REPLACE INTO dup_excluded_members"
                "(group_key,sha256,created_at) VALUES(?,?,?)",
                (full_key, sha256, _now_iso()))
        else:
            conn.execute(
                "DELETE FROM dup_excluded_members WHERE group_key=? AND sha256=?",
                (full_key, sha256))
        conn.commit()
    finally:
        conn.close()
    return {"excluded": bool(excluded), "sha256": sha256}


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _save_tag_merge(conn: sqlite3.Connection, keep: str, from_sha: str,
                    tags: list[str], prev_tags: list[str] | None = None,
                    merged_tags: list[str] | None = None) -> None:
    """登记「from_sha 的标签被并入 keep / 与 keep 统一」，供取消处置时精确撤销。

    prev_tags / merged_tags 只在首次登记时落库（该成员处置前的原标签、统一后写入的
    并集），后续重复处置同一组时只累加 tags，不覆盖首次快照，撤销才能还原最初状态。
    """
    if not _has_table(conn, "dup_tag_merges"):
        return
    row = conn.execute(
        "SELECT tags FROM dup_tag_merges WHERE keep_sha=? AND from_sha=?",
        (keep, from_sha)).fetchone()
    merged = list(tags)
    if row:
        try:
            merged = list(dict.fromkeys(json.loads(row[0] or "[]") + merged))
        except (ValueError, TypeError):
            pass
        conn.execute(
            "UPDATE dup_tag_merges SET tags=?, prev_tags=COALESCE(prev_tags,?), "
            "merged_tags=COALESCE(merged_tags,?) WHERE keep_sha=? AND from_sha=?",
            (json.dumps(merged, ensure_ascii=False),
             None if prev_tags is None else json.dumps(prev_tags, ensure_ascii=False),
             None if merged_tags is None else json.dumps(merged_tags, ensure_ascii=False),
             keep, from_sha))
    else:
        conn.execute(
            "INSERT INTO dup_tag_merges"
            "(keep_sha,from_sha,tags,prev_tags,merged_tags,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (keep, from_sha, json.dumps(merged, ensure_ascii=False),
             None if prev_tags is None else json.dumps(prev_tags, ensure_ascii=False),
             None if merged_tags is None else json.dumps(merged_tags, ensure_ascii=False),
             _now_iso()))


def _merge_tags_to_keep(conn: sqlite3.Connection, keep: str,
                        hides: list[str]) -> list[str]:
    """把组内标签统一成并集：保留项与被隐藏内容共享同一套标签（按内容 sha 生效）。

    例：A 标签 m,q、B 标签 p,q → A、B 都变为 m,q,p。
    单向写入只让保留项拿到并集，勾任一标签只能命中保留项，按标签迁移/导出会劈开组；
    统一之后「勾任一标签命中整组」，与按组的处置结果自洽。
    每个来源贡献的标签记入 dup_tag_merges，撤销时按来源精确撤销：
    保留项只回收合并来的标签，被隐藏成员按 prev_tags 快照还原。
    """
    if not keep or not hides or not _has_table(conn, "file_tags"):
        return []
    before = _tags_of(conn, keep)
    own: dict[str, set[str]] = {}
    prev: dict[str, list[str]] = {}
    incoming: list[str] = []
    for sha in hides:
        cur = _tags_of(conn, sha)
        prev[sha] = cur
        tags = ml.expand_tags(cur)
        own[sha] = set(tags)
        for tg in tags:
            if tg not in incoming:
                incoming.append(tg)
    final = ml.expand_tags(before + incoming)
    added = [t for t in final if t not in before]
    # 保留项：只写并集（并集相对保留项变化时才写）
    if added:
        _write_tags(conn, keep, final)
    # 隐藏项：也统一成同一套并集，勾任一标签都能命中整组
    for sha in hides:
        if ml.expand_tags(prev[sha]) != final:
            _write_tags(conn, sha, final)
    # 只登记「本次真正新增到保留项的标签」，撤销时据此从保留项精确回收；
    # 祖先标签可能没有任何来源直接持有，归属到第一个来源，保证一并回收
    for tg in added:
        owners = [sha for sha in hides if tg in own.get(sha, ())] or [hides[0]]
        for sha in owners:
            _save_tag_merge(conn, keep, sha, [tg], prev[sha], final)
    # 即使无新增标签也要登记 prev_tags / merged_tags，撤销才能还原各成员原标签
    for sha in hides:
        _save_tag_merge(conn, keep, sha, [], prev[sha], final)
    _ensure_tag_versions(conn)
    changes = {keep: {"before": before, "after": final}}
    for sha in hides:
        if ml.expand_tags(prev[sha]) != final:
            changes[sha] = {"before": prev[sha], "after": final}
    _record_version(conn, "dedupe", added, [], changes)
    return added


def _unmerge_tags_from_keep(conn: sqlite3.Connection, keep: str,
                            from_shas: list[str],
                            unify: bool = True) -> list[str]:
    """撤销这些来源内容曾并入 keep 的标签（取消处置 / 恢复时调用）。

    只回收「因合并而新增、且没有其他仍在隐藏的来源 / 保留项原本就有」的标签，
    用户处置后自己手动加的标签不受影响。
    unify=True 时一并把被取消处置的成员还原成它处置前的标签快照（prev_tags），
    与 _merge_tags_to_keep 的双向统一对称。
    """
    uniq = [s for s in dict.fromkeys(from_shas) if s]
    if not keep or not uniq or not _has_table(conn, "dup_tag_merges"):
        return []
    marks = ",".join("?" * len(uniq))
    rows = conn.execute(
        f"SELECT from_sha, tags, prev_tags, merged_tags FROM dup_tag_merges "
        f"WHERE keep_sha=? AND from_sha IN ({marks})",
        [keep, *uniq]).fetchall()
    if not rows:
        return []
    undo: set[str] = set()
    prev_map: dict[str, list[str]] = {}
    gain_map: dict[str, set[str]] = {}
    for from_sha, tags, prev_tags, merged_tags in rows:
        try:
            undo.update(json.loads(tags or "[]"))
        except (ValueError, TypeError):
            pass
        if prev_tags is not None:
            try:
                prev_map[from_sha] = list(json.loads(prev_tags))
            except (ValueError, TypeError):
                pass
        if merged_tags is not None:
            try:
                merged = set(json.loads(merged_tags))
            except (ValueError, TypeError):
                merged = set()
            gain_map[from_sha] = merged - set(prev_map.get(from_sha, ()))
    others = conn.execute(
        f"SELECT tags FROM dup_tag_merges "
        f"WHERE keep_sha=? AND from_sha NOT IN ({marks})",
        [keep, *uniq]).fetchall()
    still: set[str] = set()
    for (tags,) in others:
        try:
            still.update(json.loads(tags or "[]"))
        except (ValueError, TypeError):
            pass
    removed: list[str] = []
    if undo:
        current = _tags_of(conn, keep)
        final = [t for t in current if not (t in undo and t not in still)]
        removed = [t for t in current if t not in final]
        if removed:
            _write_tags(conn, keep, final)
            _ensure_tag_versions(conn)
            _record_version(conn, "dedupe_undo", [], removed,
                            {keep: {"before": current, "after": final}})
    if unify:
        # 被取消处置的成员：只回收合并带给它的标签（merged_tags - prev_tags），
        # 用户处置后自己加的标签保留；老台账没有这两列则不动（当时也没做双向同步）
        changes: dict[str, dict] = {}
        for from_sha, gain in gain_map.items():
            if not gain:
                continue
            current = _tags_of(conn, from_sha)
            final = [t for t in current if t not in gain]
            if current != final:
                _write_tags(conn, from_sha, final)
                changes[from_sha] = {"before": current, "after": final}
        if changes:
            _ensure_tag_versions(conn)
            _record_version(conn, "dedupe_undo", [], [], changes)
    conn.execute(
        f"DELETE FROM dup_tag_merges WHERE keep_sha=? AND from_sha IN ({marks})",
        [keep, *uniq])
    return removed


def _unmerge_tags_by_decisions(conn: sqlite3.Connection, shas: list[str]) -> int:
    """按将被清除的决定行，把它们曾并入保留项的标签回滚。返回撤销的标签数。"""
    if not shas or not _has_table(conn, "dup_decisions"):
        return 0
    marks = ",".join("?" * len(shas))
    rows = conn.execute(
        f"SELECT sha256, keep_sha256 FROM dup_decisions "
        f"WHERE sha256 IN ({marks})", shas).fetchall()
    grouped: dict[str, list[str]] = {}
    for sha, keep in rows:
        if keep:
            grouped.setdefault(keep, []).append(sha)
    total = 0
    for keep, from_shas in grouped.items():
        total += len(_unmerge_tags_from_keep(conn, keep, from_shas))
    return total


def backfill_visual_dedup_tags(library: str | None = None,
                               dry_run: bool = True) -> dict:
    """回填历史已处置视觉判重组的「组内标签统一」（保留项 + 隐藏/清理项全取并集）。

    老库存在两类历史遗留：
      1. 处置时完全不动标签（dup_tag_merges 为空、tag_versions 无 dedupe 记录）；
      2. 只把并集写进保留项，隐藏成员未动（tag_versions 有 dedupe 记录）。

    按 dup_decisions.keep_sha256 归组，把组内所有成员当前标签的并集补写到每个成员
    （只增不减，不动用户后加的标签），并重建 dup_tag_merges 的 tags / prev_tags /
    merged_tags 三列台账，使之后「取消处置 / 恢复全部」能按成员各自的快照精确还原。
    已有台账的快照不覆盖；重复执行幂等。
    """
    lib = ml.get_library(library) if library else None
    lib = lib or ml.active_library()
    db_path = ml.library_db_path(lib)
    result = {"dry_run": bool(dry_run), "groups": 0, "members": 0,
              "members_updated": 0, "tags_added": 0, "ledger_rows": 0}
    if not db_path.exists():
        return result
    conn = _connect(db_path)
    try:
        if not _has_table(conn, "dup_decisions") or not _has_table(conn, "file_tags"):
            return result
        by_keep: dict[str, list[str]] = {}
        for sha, keep in conn.execute(
                "SELECT sha256, keep_sha256 FROM dup_decisions "
                "WHERE keep_sha256 IS NOT NULL AND keep_sha256 != ''"):
            if sha and sha != keep:
                hides = by_keep.setdefault(keep, [])
                if sha not in hides:
                    hides.append(sha)
        if not by_keep:
            return result
        all_shas = set(by_keep) | {s for hs in by_keep.values() for s in hs}
        marks = ",".join("?" * len(all_shas))
        raw_tags: dict[str, list[str]] = {s: [] for s in all_shas}
        for sha, tag in conn.execute(
                f"SELECT sha256, tag FROM file_tags WHERE sha256 IN ({marks})",
                list(all_shas)):
            raw_tags.setdefault(sha, []).append(tag)
        cur = {s: ml.expand_tags(raw_tags.get(s, [])) for s in all_shas}

        # 老库「只并保留项」的历史增量（tag_versions.action='dedupe'）：
        # 撤销时这些标签也应从保留项回收，避免历史合并残留
        hist_added: dict[str, set[str]] = {}
        if _has_table(conn, "tag_versions"):
            for (changes,) in conn.execute(
                    "SELECT changes FROM tag_versions WHERE action='dedupe' "
                    "ORDER BY id ASC"):
                try:
                    ch = json.loads(changes or "{}")
                except (ValueError, TypeError):
                    continue
                for sha, pair in ch.items():
                    if sha not in all_shas or not isinstance(pair, dict):
                        continue
                    before = set(pair.get("before") or [])
                    after = set(pair.get("after") or [])
                    hist_added.setdefault(sha, set()).update(after - before)

        # 先按「当前标签快照」算各组并集，再汇总到每个成员；
        # 少数 sha 同时是 A 组保留项与 B 组隐藏项，做不动点迭代保证一次跑完即收敛
        final_of: dict[str, list[str]] = {s: list(cur[s]) for s in all_shas}
        group_finals: dict[str, list[str]] = {}
        for _ in range(10):
            changed = False
            for keep, hides in by_keep.items():
                joined: list[str] = []
                for s in (keep, *hides):
                    joined.extend(final_of[s])
                final = ml.expand_tags(joined)
                if final != group_finals.get(keep):
                    group_finals[keep] = final
                    changed = True
                for s in (keep, *hides):
                    if final != final_of[s]:
                        nxt = ml.expand_tags(final_of[s] + final)
                        if nxt != final_of[s]:
                            final_of[s] = nxt
                            changed = True
            if not changed:
                break

        write_plan = {s: v for s, v in final_of.items() if cur[s] != v}
        has_ledger = _has_table(conn, "dup_tag_merges")
        ledger: list[tuple[str, str, list[str], list[str], list[str]]] = []
        for keep, hides in by_keep.items():
            # 保留项应可回收的标签 = 历史并入 + 本次新增，按来源归属给隐藏成员
            keep_gain = ml.expand_tags(
                list(hist_added.get(keep, ()))
                + [t for t in final_of[keep] if t not in cur[keep]])
            own = {h: set(cur[h]) for h in hides}
            contrib: dict[str, list[str]] = {h: [] for h in hides}
            for tg in keep_gain:
                owners = [h for h in hides if tg in own[h]] or [hides[0]]
                for h in owners:
                    contrib[h].append(tg)
            for h in hides:
                ledger.append((keep, h, contrib[h], cur[h], final_of[h]))

        result["groups"] = len(by_keep)
        result["members"] = len(all_shas)
        result["members_updated"] = len(write_plan)
        result["tags_added"] = sum(len(set(v) - set(cur[s]))
                                   for s, v in write_plan.items())
        result["ledger_rows"] = len(ledger) if has_ledger else 0
        if dry_run or (not write_plan and not ledger):
            return result
        for sha, final in write_plan.items():
            _write_tags(conn, sha, final)
        if has_ledger:
            for keep, h, contrib, prev, merged in ledger:
                _save_tag_merge(conn, keep, h, contrib, prev, merged)
        _ensure_tag_versions(conn)
        changes = {s: {"before": cur[s], "after": v}
                   for s, v in write_plan.items()}
        added_all = {t for s, v in write_plan.items()
                     for t in set(v) - set(cur[s])}
        _record_version(conn, "dedupe_backfill", sorted(added_all), [],
                        changes)
        conn.commit()
    finally:
        conn.close()
    return result


def visual_apply(library: str | None, groups: list[dict]) -> dict:
    """写人工决定（隐藏）：被隐藏的 sha 写 dup_decisions action='hidden'。"""
    lib = ml.get_library(library) if library else None
    lib = lib or ml.active_library()
    lib_root = Path(ml.library_out_dir(lib))
    conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
    try:
        scan_id = visual_dedup.latest_scan_id(conn)
        changed = 0
        merged = 0
        for g in groups or []:
            keep = (g.get("keep") or "").strip() or None
            hide = [(sha or "").strip().lower() for sha in (g.get("hide") or [])]
            hide = [sha for sha in hide if sha and sha != keep]
            for sha in hide:
                conn.execute(
                    "INSERT OR REPLACE INTO dup_decisions"
                    "(sha256,action,group_scan,keep_sha256,reason,decided_at,trashed_at) "
                    "VALUES(?,?,?,?,?,?,NULL)",
                    (sha, "hidden", scan_id, keep,
                     "manual", _now_iso()))
                changed += 1
            if keep and hide:
                merged += len(_merge_tags_to_keep(conn, keep, hide))
        conn.commit()
    finally:
        conn.close()
    return {"updated": changed, "tags_merged": merged}


def visual_apply_auto(library: str | None, min_conf: int | None = None,
                      max_members: int | None = None, max_groups: int | None = None,
                      dry_run: bool = True) -> dict:
    """高置信组一键处理：按推荐保留项留 1、其余写 hidden（reason='auto'）。

    不看前端分页，直接遍历该库全部组；dry_run=True 只返回计划不写库。
    只写「隐藏」，不动文件，可用「恢复全部」整体回滚。
    """
    min_conf = ml.VISUAL_CONF_HIGH if min_conf is None else int(min_conf)
    max_members = (ml.VISUAL_AUTO_MAX_MEMBERS if max_members is None
                   else max(2, int(max_members)))
    max_groups = (ml.VISUAL_AUTO_MAX_GROUPS if max_groups is None
                  else max(1, int(max_groups)))
    lib = ml.get_library(library) if library else None
    lib = lib or ml.active_library()
    db_path = ml.library_db_path(lib)
    plan: list[dict] = []
    updated = 0
    merged = 0
    skipped = {"low_conf": 0, "too_many": 0}
    pending = 0
    if db_path.exists():
        conn = _connect(db_path)
        try:
            metas = _group_meta(conn, lib)
            pend = [g for g in metas if not g["done"] and not g["ignored"]]
            pending = len(pend)
            cand = []
            for g in pend:
                if g["conf_level"] != "high" or g["confidence"] < min_conf:
                    skipped["low_conf"] += 1
                    continue
                if len(g["members"]) > max_members:
                    skipped["too_many"] += 1
                    continue
                cand.append(g)
            cand.sort(key=lambda g: (g["confidence"], g["last_date"] or ""), reverse=True)
            for g in cand[:max_groups]:
                items = _group_items(conn, lib, g)
                if len(items) < 2:
                    continue
                keep_sha = items[0]["sha256"]
                hide = [it["sha256"] for it in items if it["sha256"] != keep_sha]
                plan.append({
                    "group_id": g["group_id"], "keep": keep_sha,
                    "keep_name": items[0].get("name"),
                    "keep_thumb": items[0].get("thumb"),
                    "confidence": g["confidence"], "conf_reasons": g["conf_reasons"],
                    "hide": hide,
                    "items": [{"sha256": it["sha256"], "name": it.get("name"),
                               "thumb": it.get("thumb"), "size": it.get("size"),
                               "width": it.get("width"), "height": it.get("height"),
                               "duration": it.get("duration")} for it in items]})
            if not dry_run and plan:
                scan_id = visual_dedup.latest_scan_id(conn)
                now = _now_iso()
                rows = [(sha, "hidden", scan_id, p["keep"], "auto", now)
                        for p in plan for sha in p["hide"]]
                conn.executemany(
                    "INSERT OR REPLACE INTO dup_decisions"
                    "(sha256,action,group_scan,keep_sha256,reason,decided_at,trashed_at) "
                    "VALUES(?,?,?,?,?,?,NULL)", rows)
                for p in plan:
                    merged += len(_merge_tags_to_keep(conn, p["keep"], p["hide"]))
                conn.commit()
                updated = len(rows)
        finally:
            conn.close()
    return {"dry_run": dry_run, "plan": plan, "groups": len(plan),
            "updated": updated, "pending": pending, "skipped": skipped,
            "tags_merged": merged,
            "min_conf": min_conf, "max_members": max_members, "max_groups": max_groups}


def visual_restore(library: str | None, shas: list[str] | None = None,
                   restore_all: bool = False) -> dict:
    """恢复展示：删除决定行（hidden / trashed 都删，trashed 需用户自行从回收站还原文件）。

    restore_all=True 时恢复该库全部决定行（分组页「恢复全部」用，避免前端拉全量 sha）。
    处置时并入保留项的标签在此一并回滚，避免保留项残留重复内容的标签。
    """
    lib = ml.get_library(library) if library else None
    lib = lib or ml.active_library()
    lib_root = Path(ml.library_out_dir(lib))
    conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
    try:
        restored = 0
        unmerged = 0
        if restore_all:
            todo = [r[0] for r in conn.execute(
                "SELECT sha256 FROM dup_decisions").fetchall()]
            unmerged += _unmerge_tags_by_decisions(conn, todo)
            cur = conn.execute("DELETE FROM dup_decisions")
            restored = cur.rowcount or 0
        for sha in shas or []:
            sha = (sha or "").strip().lower()
            if not sha:
                continue
            unmerged += _unmerge_tags_by_decisions(conn, [sha])
            cur = conn.execute("DELETE FROM dup_decisions WHERE sha256=?", (sha,))
            restored += cur.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    return {"restored": restored, "tags_unmerged": unmerged}


def visual_recover(library: str | None, shas: list[str] | None = None) -> dict:
    """取消处置：把指定内容的决定行删掉，回到待处置。

    若内容已被「清理」（决定 action='trashed'、本地文件缺失），先从回收站按原路径
    拉回文件再取消处置；还原失败的内容保留 trashed 决定，方便重试。
    处置时并入保留项的标签同时回滚，恢复被隐藏内容自己的标签体系现状。
    """
    lib = ml.get_library(library) if library else None
    lib = lib or ml.active_library()
    lib_root = Path(ml.library_out_dir(lib))
    uniq = [s for s in dict.fromkeys((x or "").strip().lower()
                                     for x in (shas or [])) if s]
    result = {"cleared": 0, "restored_files": 0, "paths": 0, "failed": [],
              "tags_unmerged": 0}
    if not uniq:
        return result
    conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
    _ensure_row_factory(conn)
    try:
        marks = ",".join("?" * len(uniq))
        decisions = {r["sha256"]: r["action"] for r in conn.execute(
            f"SELECT sha256, action FROM dup_decisions WHERE sha256 IN ({marks})",
            uniq).fetchall()}
        # 只对被清理过的内容做「回收站 → 原位」还原；本地文件还在的不必动
        missing: dict[str, list[str]] = {}
        for sha in uniq:
            if decisions.get(sha) != "trashed":
                continue
            rows = conn.execute("SELECT path, state FROM files WHERE sha256=?",
                                (sha,)).fetchall()
            need = [str(lib_root / r["path"]) for r in rows
                    if (r["state"] or "local") == "local"
                    and not (lib_root / r["path"]).exists()]
            if need:
                missing[sha] = need
        ok_paths: set[str] = set()
        failed: list[dict] = []
        if missing:
            restored, failed = ml.restore_from_trash(
                [p for paths in missing.values() for p in paths])
            ok_paths = set(restored)
        blocked = {sha for sha, paths in missing.items()
                   if not set(paths) <= ok_paths}
        cleared = 0
        unmerged = 0
        for sha in uniq:
            if sha in blocked:
                continue
            unmerged += _unmerge_tags_by_decisions(conn, [sha])
            cur = conn.execute("DELETE FROM dup_decisions WHERE sha256=?", (sha,))
            cleared += cur.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    return {"cleared": cleared, "restored_files": len(ok_paths),
            "paths": sum(len(v) for v in missing.values()), "failed": failed,
            "tags_unmerged": unmerged}


def _send2trash(paths: list[str]) -> tuple[list[str], list[dict]]:
    """把路径移入回收站。缺 send2trash 直接报错，绝不回退成 os.remove（永久删除）。

    实现已下沉到 media_store.send_to_trash（导出/删除共用）；此处保留薄封装。
    """
    try:
        return ml.send_to_trash(paths)
    except ml.DependencyError as exc:
        raise VisualDependencyError(str(exc)) from exc


class VisualDependencyError(ml.DependencyError):
    """视觉判重可选依赖缺失（如 Send2Trash）。"""


def visual_trash(library: str | None, groups: list[dict] | None = None,
                 shas: list[str] | None = None, status: str | None = None,
                 dry_run: bool = False) -> dict:
    """清理：按 sha 聚合全部硬链接 path 一起移入回收站（不动缩略图）。

    目标来源两种：显式 groups/shas（按勾选），或 status='done'（清理全部「已处置」组
    里被判为 hidden 的成员）。dry_run=True 只统计不移动，供前端确认框预览。
    只处理 state='local' 且实际存在的路径；cold 无本地文件跳过。
    写 dup_decisions action='trashed'；A 库零改动（判重命中，永不重下）。
    缩略图一律保留：内容可能仍从回收站还原，也便于日后复查分组。
    """
    lib = ml.get_library(library) if library else None
    lib = lib or ml.active_library()
    lib_root = Path(ml.library_out_dir(lib))
    targets: dict[str, str | None] = {}   # sha -> keep
    for g in groups or []:
        keep = (g.get("keep") or "").strip() or None
        for sha in (g.get("hide") or []):
            sha = (sha or "").strip().lower()
            if sha and sha != keep:
                targets[sha] = keep
    for sha in shas or []:
        sha = (sha or "").strip().lower()
        if sha:
            targets.setdefault(sha, None)

    conn = ml.open_b_db(lib_root / ml.MEDIA_DB_NAME)
    _ensure_row_factory(conn)
    try:
        if status == "done" and not targets:
            # 已处置组：保留项仍是组内唯一未决定成员，其余 hidden 成员即清理目标
            for g in _group_meta(conn, lib):
                if not g["done"] or g["ignored"]:
                    continue
                keep = next((m["sha256"] for m in g["members"]
                             if not m["decision"]), None)
                for m in g["members"]:
                    if m["decision"] == "hidden":
                        targets[m["sha256"]] = keep
        if not targets:
            return {"moved": 0, "failed": [], "freed": 0, "paths": 0, "thumbs": 0}

        file_paths: list[str] = []
        freed = 0
        plan: dict[str, list[str]] = {}
        for sha in targets:
            rows = conn.execute(
                "SELECT path, size, state FROM files WHERE sha256=?", (sha,)).fetchall()
            plan[sha] = [r["path"] for r in rows]
            for r in rows:
                if (r["state"] or "local") != "local":
                    continue
                fp = lib_root / r["path"]
                if fp.exists():
                    file_paths.append(str(fp))
                    freed += int(r["size"] or 0)
        if dry_run:
            return {"dry_run": True, "contents": len(targets),
                    "paths": len(file_paths), "freed": freed, "thumbs": 0}
        if not file_paths:
            return {"moved": 0, "failed": [], "freed": 0, "paths": 0, "thumbs": 0,
                    "note": "没有可清理的本地文件（可能已归档为 cold）"}
        moved, failed = _send2trash(file_paths)
        moved_set = set(moved)
        scan_id = visual_dedup.latest_scan_id(conn)
        trashed = 0
        merged: dict[str, list[str]] = {}
        for sha, keep in targets.items():
            if keep:
                merged.setdefault(keep, []).append(sha)
        merged_tags = sum(len(_merge_tags_to_keep(conn, keep, hides))
                          for keep, hides in merged.items())
        for sha, paths in plan.items():
            if not any(str((lib_root / p)) in moved_set for p in paths):
                # 该 sha 没有任何路径被移动（可能全 cold/缺失），仍按决定隐藏
                pass
            conn.execute(
                "INSERT OR REPLACE INTO dup_decisions"
                "(sha256,action,group_scan,keep_sha256,reason,decided_at,trashed_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (sha, "trashed", scan_id, targets[sha], "auto_trash",
                 _now_iso(), _now_iso()))
            trashed += 1
        conn.commit()
    finally:
        conn.close()
    return {"moved": len(moved), "failed": failed, "freed": freed,
            "paths": len(file_paths), "thumbs": 0,
            "trashed": trashed, "tags_merged": merged_tags}


def run_restore_job(params: dict, lib: dict) -> dict | None:
    """启动还原任务。缺包时返回 {need_download}（不启动），否则返回 None。"""
    msg_ids = [int(x) for x in (params.get("msg_ids") or [])]
    archive_id = params.get("archive_id")
    lib_root = ml.library_out_dir(lib)
    cfg = ml.service_config()
    conn = ml.open_b_db(Path(lib_root) / ml.MEDIA_DB_NAME)
    try:
        try:
            plan = cold_archive.collect_restore_plan(
                conn, archive_id=archive_id, msg_ids=msg_ids or None)
        except cold_archive.ArchiveError as exc:
            return {"error": str(exc)}
    finally:
        conn.close()
    missing = cold_archive.check_restore_packages(Path(lib_root), plan)
    if missing:
        return {"need_download": missing,
                "restore_dir": str(cold_archive.restore_dir_of(Path(lib_root)))}

    RESTORE_JOB.begin()
    delete_source = bool(params.get("delete_source", False))

    def worker():
        bz_exe = cold_archive.find_bz_exe()
        if bz_exe is None:
            RESTORE_JOB.finish("未找到 Bandizip 命令行工具 bz.exe。")
            return
        conn = ml.open_b_db(Path(lib_root) / ml.MEDIA_DB_NAME)
        try:
            result = cold_archive.execute_restore(
                conn, Path(lib_root), bz_exe,
                cold_archive.require_archive_password(cfg), plan,
                emit=RESTORE_JOB.update,
                # 媒体端无 Telegram 引擎：L1 传 None，只走 L2 本地抽帧兜底
                thumb_cfg=cfg,
                thumb_l1=None,
                delete_source=delete_source)
            with RESTORE_JOB.lock:
                RESTORE_JOB.summary = result
            RESTORE_JOB.finish()
        except Exception as exc:
            RESTORE_JOB.finish(
                f"还原失败（未完成的文件留在 restoring 状态，可重试）：{exc}")
        finally:
            conn.close()

    threading.Thread(target=worker, daemon=True).start()
    return None


def run_archive_job(params: dict, lib: dict) -> None:
    try:
        months = max(0, int(params.get("months") or 3))
    except (TypeError, ValueError):
        months = 3
    raw_tags = params.get("tags") or []
    if isinstance(raw_tags, str):
        raw_tags = [t for t in raw_tags.split(",") if t.strip()]
    tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    ARCHIVE_JOB.begin()
    lib_root = ml.library_out_dir(lib)
    policy = params.get("no_thumb_policy") or None

    def worker():
        cfg = ml.service_config()
        bz_exe = cold_archive.find_bz_exe()
        if bz_exe is None:
            ARCHIVE_JOB.finish(
                "未找到 Bandizip 命令行工具 bz.exe，请安装 Bandizip "
                "或设置环境变量 BZ_EXE。")
            return
        conn = ml.open_b_db(Path(lib_root) / ml.MEDIA_DB_NAME)
        try:
            summary = cold_archive.run_archive(
                lib_root, conn, cfg, bz_exe, months=months, tags=tags or None,
                emit=ARCHIVE_JOB.update,
                # 媒体端无 Telegram 引擎：L1 传 None，只走 L2 本地抽帧兜底
                thumb_l1=None,
                thumb_policy=policy)
            with ARCHIVE_JOB.lock:
                ARCHIVE_JOB.summary = summary
                thumb_note = ""
                rep = summary.get("thumbs") or {}
                if rep.get("failed"):
                    thumb_note = f"；{rep['failed']} 个内容无缩略图（已记账）"
                ARCHIVE_JOB.message = (
                    f"归档完成：{len(summary['packages'])} 个包待上传，"
                    f"删除本地 {summary['removed_files']} 个文件{thumb_note}")
            ARCHIVE_JOB.finish()
        except Exception as exc:
            ARCHIVE_JOB.finish(str(exc))
        finally:
            conn.close()

    threading.Thread(target=worker, daemon=True).start()


# --------------------------------------------------------------------------- #
# 保险箱（方案 §5.6：启动即 LOCKED，解锁/锁定只走最小接口面）
# --------------------------------------------------------------------------- #
def _lib_root_or_active(library_id: str | None) -> Path:
    lib = ml.get_library(library_id) if library_id else None
    lib = lib or ml.active_library()
    return Path(ml.library_out_dir(lib))


def vault_status(library_id: str | None) -> dict:
    """列出该库（及全部已注册库）的保险箱状态；密码永不返回。"""
    root = _lib_root_or_active(library_id)
    if vault is None:
        return {"vaulted": False, "locked": False, "state": None,
                "supported": False, "libraries": []}
    exists = vault.root_of(root) is not None
    st = vault.store(root) if exists else None
    libs = []
    for lib in ml.load_libraries()[0]:
        lroot = Path(ml.library_out_dir(lib))
        vroot = vault.root_of(lroot)
        libs.append({
            "id": lib.get("id"), "name": lib.get("name"),
            "vaulted": vroot is not None,
            "locked": bool(vroot is not None and not vault.store(vroot).unlocked),
            "state": vault.store(vroot).state if vroot is not None else None,
        })
    idle = vault.idle_snapshot(root) if exists else {}
    return {
        "vaulted": exists,
        "locked": bool(st is not None and not st.unlocked),
        "state": st.state if st is not None else None,
        "supported": True,
        "libraries": libs,
        # V-26：空闲自动锁定可见性（limit=0 表示关闭）
        **idle,
    }


# V-03：解锁失败限速（键 = (client_ip, root_key)），与 auth._fails 分开计数。
UNLOCK_MAX_FAILS = 5
UNLOCK_LOCK_SECONDS = 300
_unlock_fails: dict[tuple[str, str], tuple[int, float]] = {}
_unlock_fails_lock = threading.Lock()


def _unlock_root_key(root: Path) -> str:
    try:
        return str(root.resolve()).lower()
    except OSError:
        return str(root.absolute()).lower()


def _unlock_blocked_seconds(client: str, key: str) -> int:
    """返回还需等待的秒数；0 表示未限速（窗口已过则顺带清零）。"""
    now = time.time()
    with _unlock_fails_lock:
        count, last_ts = _unlock_fails.get((client, key), (0, 0.0))
        if count >= UNLOCK_MAX_FAILS:
            remain = int(UNLOCK_LOCK_SECONDS - (now - last_ts)) + 1
            if remain > 0:
                return remain
            _unlock_fails.pop((client, key), None)
    return 0


def _unlock_record_fail(client: str, key: str) -> None:
    now = time.time()
    with _unlock_fails_lock:
        count, last_ts = _unlock_fails.get((client, key), (0, 0.0))
        if now - last_ts > UNLOCK_LOCK_SECONDS:
            count = 0
        _unlock_fails[(client, key)] = (count + 1, now)


def _unlock_clear_fails(client: str, key: str) -> None:
    with _unlock_fails_lock:
        _unlock_fails.pop((client, key), None)


def _vault_unlock(library_id: str | None, password: str,
                  client: str = "?") -> tuple[dict, int, list[tuple[str, str]] | None]:
    """解锁。已解锁状态下同样走完整密码验证（错密码 401，不得短路通过）。

    V-03：限速在进 KDF 之前判断（避免被限速的请求还去抢锁）；成功清零。
    """
    if vault is None:
        return {"ok": False, "error": "当前环境未安装保险箱依赖"}, 501, None
    root = _lib_root_or_active(library_id)
    if vault.root_of(root) is None:
        return {"ok": False, "error": "该库不是加密库"}, 400, None
    rkey = _unlock_root_key(root)
    remain = _unlock_blocked_seconds(client, rkey)
    if remain:
        return ({"ok": False,
                 "error": f"密码错误次数过多，请 {remain} 秒后再试"}, 429,
                [("Retry-After", str(remain))])
    if not password:
        return {"ok": False, "error": "密码不能为空"}, 400, None
    try:
        vault.unlock(root, password.encode("utf-8"))
    except WrongPassword:
        _unlock_record_fail(client, rkey)
        return {"ok": False, "error": "密码错误"}, 401, None
    except VaultBusy as exc:
        return {"ok": False, "error": str(exc) or "系统正在处理其他解锁请求，请稍后重试"}, 503, None
    except VaultError as exc:
        return {"ok": False, "error": str(exc)}, 400, None
    _unlock_clear_fails(client, rkey)
    if vault is not None:
        vault.touch(root)
    return {"ok": True, "locked": False}, 200, None


def _vault_change_password(library_id: str | None, old_password: str,
                           new_password: str, client: str = "?"
                           ) -> tuple[dict, int, list[tuple[str, str]] | None]:
    """V-27 A 档：修改保险箱密码（只重写 vault.header，不重加密媒体）。"""
    if vault is None:
        return {"ok": False, "error": "当前环境未安装保险箱依赖"}, 501, None
    root = _lib_root_or_active(library_id)
    if vault.root_of(root) is None:
        return {"ok": False, "error": "该库不是加密库"}, 400, None
    st = vault.store(root)
    if not st.unlocked:
        return {"ok": False, "error": "保险箱已锁定，请先解锁"}, 423, None
    rkey = _unlock_root_key(root)
    remain = _unlock_blocked_seconds(client, rkey)
    if remain:
        return ({"ok": False,
                 "error": f"密码错误次数过多，请 {remain} 秒后再试"}, 429,
                [("Retry-After", str(remain))])
    if not old_password:
        return {"ok": False, "error": "旧密码不能为空"}, 400, None
    if not new_password:
        return {"ok": False, "error": "新密码不能为空"}, 400, None
    try:
        vault.change_password(root, old_password.encode("utf-8"),
                              new_password.encode("utf-8"))
    except WrongPassword:
        _unlock_record_fail(client, rkey)
        return {"ok": False, "error": "旧密码错误"}, 401, None
    except VaultBusy as exc:
        return {"ok": False, "error": str(exc) or "系统忙，请稍后重试"}, 503, None
    except VaultError as exc:
        return {"ok": False, "error": str(exc)}, 400, None
    _unlock_clear_fails(client, rkey)
    return {
        "ok": True,
        "notice": "密码已修改。请用新的 .vault/vault.header 替换所有异地备份的旧 header；"
                  "旧 header 配旧密码仍可解开该库（A 档）。",
    }, 200, None


def _vault_lock(library_id: str | None) -> tuple[bool, str | None]:
    """锁定指定库。返回 (是否成功, 错误原因)。

    不传 library_id 时锁 active 库——但客户端与 active 可能脱钩，
    因此调用方应尽量显式传库 id；这里仅作为兼容兜底。
    """
    if vault is None:
        return False, "当前环境未安装保险箱依赖"
    root = _lib_root_or_active(library_id)
    if vault.root_of(root) is None:
        return False, "该库不是加密库，无需锁定"
    if not vault.store(root).unlocked:
        return True, None        # 已锁定：幂等成功，不报错
    vault.lock(root)
    return True, None


def seal_brief() -> dict:
    """加密中的库清单（前端据此判断「当前库是否正在加密」，聚合查询也用它跳过）。"""
    if vault is None:
        return {"sealing": [], "running": False}
    return {"sealing": vault.sealing_roots(), "running": SEAL_JOB.running}


def _vault_brief() -> dict:
    """/api/status 用的精简保险箱状态（不列每库明细，只给当前库 + 是否有加密库）。"""
    if vault is None:
        return {"vaulted": False, "locked": False, "supported": False}
    try:
        root = _lib_root_or_active(None)
    except Exception:
        return {"vaulted": False, "locked": False, "supported": True}
    vroot = vault.root_of(root)
    if vroot is None:
        return {"vaulted": False, "locked": False, "supported": True}
    return {"vaulted": True, "locked": not vault.store(vroot).unlocked,
            "supported": True}


# --------------------------------------------------------------------------- #
# 网页端就地加密（方案 §6 Runbook 的服务内入口）
#
# 与 CLI 的区别：CLI 要求停机；网页入口在服务运行中直接迁移，因此必须做到
#   - 该库在迁移全程「不可读写」（runtime.mark_sealing → 该库所有请求 409）
#   - 其它库完全不受影响（按库根判定，不是全局开关；也不占全局任务互斥）
#   - 迁移失败不破坏原库（vault.migrate 逐组事务，失败置 FAILED，可续跑）
# --------------------------------------------------------------------------- #
class SealJob(ArchiveJob):
    """单个库的加密任务（同一时刻只允许一个库在加密）。"""

    def __init__(self) -> None:
        super().__init__()
        self.library_id: str | None = None
        self.library_name = ""
        self.root: str | None = None
        self.progress: dict = {}
        self.summary: dict | None = None

    def begin(self, lib: dict, root: Path) -> None:
        super().begin(f"正在加密「{lib['name']}」…")
        with self.lock:
            self.library_id = lib.get("id")
            self.library_name = lib.get("name") or ""
            self.root = str(root)
            self.progress = {}

    def update(self, name: str, payload: dict) -> None:
        with self.lock:
            if name == "progress":
                done = int(payload.get("done") or 0)
                total = int(payload.get("total") or 0)
                self.progress = {"done": done, "total": total,
                                 "label": payload.get("label") or ""}
                pct = 100 * done // max(total, 1)
                self.message = f"加密「{self.library_name}」{pct}%（{done}/{total}）"

    def finish(self, error: str | None = None) -> None:
        with self.lock:
            self.status = "error" if error else "done"
            self.error = error
            if error:
                self.message = f"加密「{self.library_name}」失败"
            else:
                self.message = f"加密「{self.library_name}」完成"
            self.progress = {}
            self.finished_at = datetime.now().isoformat(timespec="seconds")

    def snapshot(self) -> dict:
        snap = super().snapshot()
        snap.update({"library_id": self.library_id,
                     "library_name": self.library_name})
        return snap


SEAL_JOB = SealJob()


def seal_preflight(lib_id: str | None) -> dict:
    """加密前体检（只读）：体积、组数、缩略图数、问题清单、是否已加密。"""
    lib = ml.get_library(lib_id) if lib_id else None
    if lib_id and lib is None:
        raise ValueError("指定的媒体库不存在")
    lib = lib or ml.active_library()
    if vault is None or vault_migrate is None:
        raise ValueError("当前环境未安装保险箱依赖（pip install -r requirements-vault.txt）")
    root = Path(ml.library_out_dir(lib))
    if not root.is_dir():
        raise ValueError(f"库目录不可用：{root}")
    if vault.root_of(root) is not None:
        return {"ok": True, "library": {"id": lib["id"], "name": lib["name"]},
                "vaulted": True, "state": vault.store(root).state}
    if SEAL_JOB.running:
        raise ValueError(f"正在加密「{SEAL_JOB.library_name}」，请等它结束")
    busy = _job_busy()
    if busy:
        raise ValueError(busy)
    report = vault_migrate.preflight(root)
    # 库外硬链接只由它引起的问题（其余问题仍须人工处理），可先清理或强制跳过
    outside = [dict(item) for item in report.outside_links]
    blocking = [p for p in report.problems if "库外硬链接" not in p]
    return {
        "ok": True, "vaulted": False,
        "library": {"id": lib["id"], "name": lib["name"]},
        "root": str(root),
        "groups": len(report.groups),
        "thumbs": len(report.thumbs),
        "db_rows": len(report.db_rows),
        "bytes": report.total_bytes,
        "exempt_dirs": report.exempt_dirs,
        "problems": report.problems,
        "outside_links": outside,
        # 剩下的问题仅来自库外硬链接 → 允许「强制只加密库内」绕过
        "force_allowed": bool(outside) and not blocking,
        "ready": report.ok,
    }


def cleanup_outside_links(lib_id: str | None, entries: list) -> dict:
    """清理库外硬链接（直接删除，不进回收站）。仅限 preflight 报出来的路径。"""
    if vault is None or vault_migrate is None:
        raise ValueError("当前环境未安装保险箱依赖")
    if SEAL_JOB.running:
        raise ValueError(f"正在加密「{SEAL_JOB.library_name}」，请等它结束")
    busy = _job_busy()
    if busy:
        raise ValueError(busy)
    lib = ml.get_library(lib_id) if lib_id else None
    if lib_id and lib is None:
        raise ValueError("指定的媒体库不存在")
    lib = lib or ml.active_library()
    root = Path(ml.library_out_dir(lib))
    if not root.is_dir():
        raise ValueError(f"库目录不可用：{root}")
    # 只接受当前体检真实报出的「库内 ↔ 库外」配对，避免前端/外部构造任意路径
    report = vault_migrate.preflight(root)
    allowed = {}
    for item in report.outside_links:
        allowed[os.path.normcase(item["repr"])] = {
            os.path.normcase(p) for p in item["outside"]}
    targets = []
    rejected = []
    for raw in entries or []:
        repr_path = str((raw or {}).get("repr") or "")
        paths = (raw or {}).get("outside") or []
        whitelist = allowed.get(os.path.normcase(repr_path))
        if not whitelist:
            rejected.extend({"path": p, "error": "该组未被体检判定为库外硬链接"}
                            for p in paths)
            continue
        keep = [p for p in paths if os.path.normcase(str(p)) in whitelist]
        rejected.extend({"path": p, "error": "该路径不在体检结果中"}
                        for p in paths if p not in keep)
        if keep:
            targets.append({"repr": repr_path, "outside": keep,
                            "library_paths": next(
                                (i.get("library_paths") for i in report.outside_links
                                 if os.path.normcase(i["repr"]) == os.path.normcase(repr_path)),
                                None)})
    result = vault_migrate.remove_outside_links(root, targets)
    result["failed"].extend(rejected)
    result["ok"] = True
    return result


def start_seal_job(lib_id: str | None, password: str,
                   force_outside_links: bool = False) -> dict:
    """启动后台加密。密码只进内存，不落盘、不进日志。

    force_outside_links：库外硬链接不阻塞，只加密库内路径。
    """
    if vault is None or vault_migrate is None:
        raise ValueError("当前环境未安装保险箱依赖")
    if SEAL_JOB.running:
        raise ValueError(f"正在加密「{SEAL_JOB.library_name}」，请等它结束")
    busy = _job_busy()
    if busy:
        raise ValueError(busy)
    lib = ml.get_library(lib_id) if lib_id else None
    if lib_id and lib is None:
        raise ValueError("指定的媒体库不存在")
    lib = lib or ml.active_library()
    root = Path(ml.library_out_dir(lib))
    if not root.is_dir():
        raise ValueError(f"库目录不可用：{root}")
    if vault.root_of(root) is not None:
        raise ValueError(f"库「{lib['name']}」已经是加密库")
    if not password:
        raise ValueError("密码不能为空")
    err = vault_policy.check_vault_password(password) if vault_policy else None
    if err:
        raise ValueError(err)

    SEAL_JOB.begin(lib, root)
    pw = password.encode("utf-8")

    def worker():
        try:
            vault.mark_sealing(root)
            store = vault.store(root)
            if not store.exists:
                store.create(pw)          # 初始化 .vault/vault.header
            else:
                store.unlock(pw)
            report = vault_migrate.preflight(
                root, force_outside_links=force_outside_links)
            if not report.ok:
                raise VaultError("体检未通过：\n" + "\n".join(report.problems))

            def progress(done, total, label):
                SEAL_JOB.update("progress", {"done": done, "total": total,
                                             "label": label})

            mig = vault_migrate.Migration(root, store)
            stats = mig.run(report, progress=progress)
            # 只清「路径→所属库」缓存：加密前这些目录被记成明文。store 本身刚由
            # 本次 create/unlock 出来，不能清，否则用户要再输一次密码。
            vault.forget_paths(root)
            SEAL_JOB.summary = stats
            # V-05：与 CLI --prune 共用清理逻辑（仅 READY 且无未提交组时生效）
            if store.state == vault_migrate.STATE_READY:
                try:
                    vault_migrate.prune_migration_artifacts(store)
                except Exception:
                    pass
            SEAL_JOB.finish()
        except BaseException as exc:      # noqa: BLE001 - 后台任务必须兜住一切
            SEAL_JOB.finish(str(exc) or exc.__class__.__name__)
        finally:
            vault.clear_sealing(root)

    threading.Thread(target=worker, daemon=True).start()
    return SEAL_JOB.snapshot()


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
# 免鉴权模式下 current_user() 的返回值，仅用于界面展示当前账号。
NO_AUTH_USER = "(免鉴权)"

# ===========================================================================
# 【登录门禁开关】AUTH_DISABLED_BY_DEFAULT = False
#
# 默认要求登录（密码 + TOTP）。方案 §5.6（媒体库加密保险箱）要求：一旦存在加密库，
# 「锁定」必须真正生效，因此不能默认免鉴权——否则同网段任何人都能直接调解锁后的接口。
#
# 仍然保留 --no-auth 供本地自用临时关闭；但**库里存在 .vault 时 --no-auth 会被强制
# 忽略**（main() 里检查），避免把加密库暴露在免鉴权端口上。
#
# 定位方法：全仓搜索 "AUTH_DISABLED" 与 "no_auth" 即可找全所有点。
# ===========================================================================
AUTH_DISABLED_BY_DEFAULT = False


class Handler(BaseHTTPRequestHandler):
    server_version = "MediaService/1.0"
    # 见上方 AUTH_DISABLED_BY_DEFAULT；由 main() 按启动参数写入。
    AUTH_DISABLED = AUTH_DISABLED_BY_DEFAULT
    # V-14：由 main() 按 --https 写入；为 True 时会话 Cookie 加 Secure
    HTTPS_ENABLED = False

    def log_message(self, fmt, *args):
        pass

    # -- 工具方法 -------------------------------------------------------- #
    def send_json(self, data, status: int = 200,
                  headers: list[tuple[str, str]] | None = None) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers or []:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, message: str, status: int = 400) -> None:
        self.send_json({"ok": False, "error": message}, status)

    def redirect(self, location: str, status: int = 302) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.end_headers()

    def read_json(self) -> dict:
        # V-14：带请求体的 POST 必须声明 application/json（含 ; charset=utf-8），否则 415。
        # 无请求体（Content-Length 为 0/缺失）的接口（pick-folder / activate / logout）
        # 不要求 Content-Type —— 它们没有可被 CSRF 篡改的负载，且前后端都不发这个头。
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self.send_error_json("Content-Type 必须为 application/json", 415)
            raise _BodyRejected()
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    # V-26：不计入空闲的路径（否则 1.5s 轮询会让计时永不推进）
    IDLE_EXEMPT_PREFIXES = ("/api/status", "/api/vault/status", "/api/vault/seal/status",
                            "/api/auth/session", "/api/vault/keepalive",
                            "/api/libraries", "/api/migrate/status")

    def _note_vault_activity(self, path: str, query: dict | None = None) -> None:
        """V-26：业务请求记账为活动；只对加密库生效，轮询/静态资源不计。"""
        if vault is None or path.startswith(self.IDLE_EXEMPT_PREFIXES):
            return
        if path.startswith("/api/vault/"):
            return          # 保险箱自身状态查询不续命（解锁本身单独处理）
        if path.startswith(("/media/", "/thumb/", "/.thumbs/")):
            return          # 媒体传输由 serve_file 的 begin_play/end_play 计时
        if not path.startswith("/api/"):
            return          # 静态资源
        lib_id = None
        if query:
            lib_id = (query.get("library", [""])[0] or None)
        try:
            root = _lib_root_or_active(lib_id)
            vault.touch(root)
        except Exception:
            pass

    def _check_origin(self) -> bool:
        """V-14：状态变更接口校验 Origin（缺失退回 Referer，都缺则放行非浏览器客户端）。"""
        host = self.headers.get("Host") or ""
        origin = self.headers.get("Origin")
        if origin:
            return urllib.parse.urlparse(origin).netloc.lower() == host.lower()
        referer = self.headers.get("Referer")
        if referer:
            return urllib.parse.urlparse(referer).netloc.lower() == host.lower()
        return True

    def _lib_from_body(self, body: dict) -> dict | None:
        """POST 请求里按 library_id 取库；缺省/不存在时回退活跃库。"""
        lib_id = body.get("library_id")
        lib = ml.get_library(lib_id) if lib_id else None
        if lib_id and lib is None:
            return None
        return lib or ml.active_library()

    # -- 用户系统（登录页与登录接口免鉴权，其余一律需要会话） -------------- #
    PUBLIC_PATHS = {"/login.html", "/login.js", "/app.css", "/app-common.js",
                    "/favicon.ico"}

    def _cookie_token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return None
        morsel = jar.get(auth_mod.SESSION_COOKIE)
        return morsel.value if morsel else None

    def current_user(self) -> str | None:
        if Handler.AUTH_DISABLED:
            return NO_AUTH_USER
        return auth_mod.verify_session(self._cookie_token())

    def _client(self) -> str:
        return self.client_address[0] if self.client_address else "?"

    def _deny(self, path: str) -> bool:
        """未登录拦截。返回 True 表示已给出响应，调用方应立即 return。"""
        if Handler.AUTH_DISABLED:
            return False
        if path in self.PUBLIC_PATHS or path.startswith("/api/auth/"):
            return False
        if self.current_user():
            return False
        if (path.startswith("/api/") or path.startswith("/thumb/")
                or path.startswith("/media/")):
            self.send_error_json("未登录或登录已过期", 401)
        else:
            nxt = urllib.parse.quote(self.path or "/viewer.html", safe="")
            self.redirect(f"/login.html?next={nxt}")
        return True

    def _set_session_cookie(self, token: str, ttl: int) -> list[tuple[str, str]]:
        # V-14：仅 --https 部署时加 Secure（HTTP 下强制加会让登录完全失效）
        secure = "; Secure" if Handler.HTTPS_ENABLED else ""
        return [("Set-Cookie",
                 f"{auth_mod.SESSION_COOKIE}={token}; Path=/; Max-Age={ttl}; "
                 f"HttpOnly; SameSite=Strict{secure}")]

    def _clear_session_cookie(self) -> list[tuple[str, str]]:
        secure = "; Secure" if Handler.HTTPS_ENABLED else ""
        return [("Set-Cookie",
                 f"{auth_mod.SESSION_COOKIE}=; Path=/; Max-Age=0; "
                 f"HttpOnly; SameSite=Strict{secure}")]

    # -- 路由 ------------------------------------------------------------ #
    def send_sealing_json(self) -> None:
        """该库正在加密。用 409 而不是 423：423 会被前端当成「保险箱锁定」去弹
        解锁框，而加密中输入密码也没用——必须让前端识别成另一类状态。"""
        self.send_json({"ok": False, "sealing": True,
                        "error": "该媒体库正在加密中，暂不可读写"}, 409)

    def do_GET(self):
        try:
            self._handle_get()
        except VaultBusy:
            self.send_sealing_json()
        except VaultLocked:
            # 方案 §5.1：库已加密但未解锁 → 423，绝不回落到明文数据
            self.send_error_json("保险箱已锁定，请先解锁", 423)

    def do_POST(self):
        try:
            self._handle_post()
        except _BodyRejected:
            return          # V-14：read_json 已发出 415 响应
        except VaultBusy:
            self.send_sealing_json()
        except VaultLocked:
            self.send_error_json("保险箱已锁定，请先解锁", 423)

    def _handle_get(self):
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)

        if self._deny(path):
            return

        self._note_vault_activity(path, query)

        if path == "/api/auth/session":
            user = self.current_user()
            self.send_json({"ok": True, "authenticated": bool(user), "user": user,
                            "no_auth": Handler.AUTH_DISABLED})
            return

        if path in ("/", "/index.html"):
            self.redirect("/viewer.html"); return

        if path == "/api/status":
            self.send_json({
                "ok": True,
                "archive": ARCHIVE_JOB.snapshot(),
                "restore": RESTORE_JOB.snapshot(),
                "import": IMPORT_JOB.snapshot(),
                "visual": VISUAL_JOB.snapshot(),
                "dark_thumbs": DARK_THUMB_JOB.snapshot(),
                "thumb_repair": THUMB_REPAIR_JOB.snapshot(),
                "thumb_orphan": THUMB_ORPHAN_JOB.snapshot(),
                "export": EXPORT_JOB.snapshot(),
                "delete": DELETE_JOB.snapshot(),
                "transfer": TRANSFER_JOB.snapshot(),
                "telegram": _brief_job(TELEGRAM_INGEST_JOB.snapshot()),
                "migrate": _brief_job(MIGRATE.snapshot()),
                "libraries_online": [
                    {"id": l["id"], "name": l["name"]} for l in online_libraries()],
                "vault": _vault_brief(),
                "seal": _brief_job(SEAL_JOB.snapshot()),
            })
            return
        if path == "/api/archive/password":
            cfg = ml.service_config()
            self.send_json({
                "ok": True,
                "set": cold_archive.get_archive_password(cfg) is not None,
            })
            return
        if path == "/api/archive/status":
            lib_param = query.get("library", [""])[0] or None
            staging: list[dict] = []
            archives: list[dict] = []
            cache: list[dict] = []
            ledgers: list[dict] = []
            restore_dir = ""
            bz_ok = cold_archive.find_bz_exe() is not None
            lib = (ml.get_library(lib_param) if lib_param else ml.active_library()) \
                if lib_param != "all" else None
            if lib:
                lib_root = Path(ml.library_out_dir(lib))
                restore_dir = str(cold_archive.restore_dir_of(lib_root))
                db = lib_root / ml.MEDIA_DB_NAME
                if db.exists():
                    conn = ml.open_b_db(db)
                    try:
                        staging = cold_archive.list_staging_packages(conn)
                        archives = cold_archive.list_archives(conn)
                    finally:
                        conn.close()
                cache = cold_archive.restore_cache_files(lib_root)
                ledgers = cold_archive.ledger_backup_files(lib_root)
            self.send_json({
                "ok": True,
                "job": ARCHIVE_JOB.snapshot(),
                "restore_job": RESTORE_JOB.snapshot(),
                "dark_thumbs": DARK_THUMB_JOB.snapshot(),
                "thumb_repair": THUMB_REPAIR_JOB.snapshot(),
                "thumb_orphan": THUMB_ORPHAN_JOB.snapshot(),
                "staging": staging,
                "archives": archives,
                "restore_cache": cache,
                "ledger_backups": ledgers,
                "restore_dir": restore_dir,
                "bz_available": bz_ok,
                "password_set": cold_archive.get_archive_password(ml.service_config())
                is not None,
            })
            return
        if path == "/api/restore/status":
            self.send_json({"ok": True, "job": RESTORE_JOB.snapshot()})
            return
        if path == "/api/export/status":
            self.send_json({"ok": True, "job": EXPORT_JOB.snapshot()})
            return
        if path == "/api/delete/status":
            self.send_json({"ok": True, "job": DELETE_JOB.snapshot()})
            return
        if path == "/api/transfer/status":
            self.send_json({"ok": True, "job": TRANSFER_JOB.snapshot()})
            return
        if path == "/api/export/preview":
            lib = _library_arg(query.get("library", [""])[0] or None)
            if lib is None:
                self.send_error_json("请先选择单个媒体库（聚合视图不支持导出）")
                return
            items = query.get("items", [""])[0]
            try:
                result = export_preview(
                    lib, query.get("tags", [""])[0], query.get("target", [""])[0],
                    query.get("mode", ["cp"])[0], items.split(",") if items else None)
            except Exception as exc:
                self.send_error_json(str(exc), 400)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/import/status":
            self.send_json({"ok": True, "import": IMPORT_JOB.snapshot()})
            return
        if path == "/api/telegram/status":
            self.send_json({"ok": True,
                            "telegram": TELEGRAM_INGEST_JOB.snapshot(),
                            "source_dir": ml.get_telegram_source_dir()})
            return
        if path == "/api/visual/status":
            self.send_json({"ok": True, "visual": VISUAL_JOB.snapshot()})
            return
        if path == "/api/thumbs/dark/status":
            self.send_json({"ok": True, "dark_thumbs": DARK_THUMB_JOB.snapshot()})
            return
        if path == "/api/thumbs/repair/status":
            self.send_json({"ok": True, "thumb_repair": THUMB_REPAIR_JOB.snapshot()})
            return
        if path == "/api/visual/groups":
            include_done = query.get("include_done", ["0"])[0] in ("1", "true", "yes")
            vlib = query.get("library", [""])[0] or None
            vstatus = query.get("status", [""])[0] or None
            vorder = query.get("order", [""])[0] or "conf_desc"
            vtag = query.get("tag", [""])[0] or None
            try:
                page = int(query.get("page", ["1"])[0])
                per = int(query.get("per", [str(VISUAL_GROUPS_PER)])[0])
                min_conf = int(query.get("min_conf", ["0"])[0] or 0)
            except ValueError:
                self.send_error_json("page/per/min_conf 必须是数字")
                return
            self.send_json({"ok": True, **visual_groups(
                vlib, include_done, page, per, min_conf or None,
                status=vstatus or "pending", order=vorder, tag=vtag)})
            return
        if path == "/api/libraries":
            self.send_json({"ok": True, **library_snapshot()})
            return
        if path == "/api/vault/status":
            self.send_json({"ok": True, **vault_status(
                query.get("library", [""])[0] or None)})
            return
        if path == "/api/vault/seal/status":
            self.send_json({"ok": True, "seal": SEAL_JOB.snapshot(),
                            "sealing": seal_brief()})
            return
        if path == "/api/vault/seal/preflight":
            try:
                data = seal_preflight(query.get("library", [""])[0] or None)
            except ValueError as exc:
                self.send_error_json(str(exc), 400)
                return
            self.send_json(data)
            return
        if path == "/api/migrate/status":
            self.send_json({"ok": True, "migrate": MIGRATE.snapshot()})
            return

        lib_param = query.get("library", [""])[0] or None
        if path == "/api/tags":
            self.send_json({"ok": True, "tags": tag_counts(lib_param)})
            return
        if path == "/api/collections":
            self.send_json({"ok": True, "collections": collection_list(lib_param)})
            return
        if path == "/api/tag-suggestions":
            self.send_json({"ok": True, **tag_suggestions(lib_param)})
            return
        if path == "/api/tag-versions":
            try:
                limit = max(1, min(int(query.get("limit", ["50"])[0]), TAG_VERSION_KEEP))
            except ValueError:
                limit = 50
            self.send_json({"ok": True, "versions": tag_versions(lib_param, limit)})
            return
        if path == "/api/stats":
            self.send_json({"ok": True, "stats": stats(
                lib_param, query.get("tag", [""])[0] or "")})
            return
        if path == "/api/files":
            try:
                page = int(query.get("page", ["1"])[0])
                per = int(query.get("per", ["24"])[0])
            except ValueError:
                self.send_error_json("page/per 必须是数字")
                return
            per = max(1, min(per, 200))
            gid_raw = query.get("grouped_id", [""])[0]
            mid_raw = query.get("msg_id", [""])[0]
            try:
                gid = int(gid_raw) if gid_raw not in ("", "null") else None
                mid = int(mid_raw) if mid_raw not in ("", "null") else None
            except ValueError:
                self.send_error_json("grouped_id/msg_id 必须是整数")
                return
            seed_raw = query.get("seed", [""])[0]
            try:
                seed = int(seed_raw) if seed_raw not in ("", "null") else None
            except ValueError:
                seed = None
            self.send_json({
                "ok": True,
                **list_files(lib_param, page, per, query.get("tag", [""])[0],
                             query.get("kind", [""])[0], query.get("q", [""])[0].strip(),
                             since=query.get("since", [""])[0],
                             until=query.get("until", [""])[0],
                             order=query.get("sort", ["desc"])[0],
                             grouped_id=gid, msg_id=mid,
                             collection=query.get("collection", [""])[0] or None,
                             include_hidden=query.get("include_hidden", ["0"])[0]
                             in ("1", "true", "yes"),
                             seed=seed,
                             sort_by=query.get("sort_by", ["date"])[0]),
            })
            return
        if path == "/api/select-all":
            # 批量选择「全选」：按当前筛选条件（库/标签/搜索等）返回全部内容键
            self.send_json({"ok": True, **list_selection(
                lib_param,
                query.get("tag", [""])[0],
                query.get("kind", [""])[0],
                query.get("q", [""])[0].strip(),
                since=query.get("since", [""])[0],
                until=query.get("until", [""])[0],
                collection=query.get("collection", [""])[0] or None,
                include_hidden=query.get("include_hidden", ["0"])[0]
                in ("1", "true", "yes"))})
            return
        if path == "/api/group-neighbors":
            gid_raw = query.get("grouped_id", [""])[0]
            try:
                mid = int(query.get("msg_id", ["0"])[0])
                gid = int(gid_raw) if gid_raw not in ("", "null", "0") else None
                per = int(query.get("per", ["48"])[0])
            except (TypeError, ValueError):
                self.send_error_json("参数不合法")
                return
            self.send_json({"ok": True, **group_neighbors(
                lib_param, gid, mid, query.get("sort", ["desc"])[0],
                query.get("tag", [""])[0], query.get("kind", [""])[0],
                query.get("q", [""])[0].strip(),
                since=query.get("since", [""])[0],
                until=query.get("until", [""])[0],
                per=max(1, min(per, 200)))})
            return
        if path == "/api/related":
            sha = query.get("sha256", [""])[0].lower()
            if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                self.send_error_json("sha256 不合法")
                return
            self.send_json({"ok": True, **related_messages(lib_param, sha)})
            return

        if path.startswith("/thumb/"):
            rel = path[len("/thumb/"):]
            parts = rel.split("/", 1)
            sha = parts[1].lower() if len(parts) == 2 else ""
            if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
                self.send_error(404)
                return
            lib = ml.get_library(parts[0])
            if lib is None:
                self.send_error(404)
                return
            if vault is not None:      # 加密中的库：缩略图也在迁移范围，一律拒绝
                vault.require_not_sealing(ml.library_out_dir(lib))
            fp = ml.thumb_path(ml.library_out_dir(lib), sha)
            if not fp.is_file():
                self.send_error(404)
                return
            self.serve_thumb(fp)
            return

        if path.startswith("/media/"):
            rel = path[len("/media/"):]
            lib = None
            parts = rel.split("/", 1)
            if len(parts) == 2:
                lib = ml.get_library(parts[0])
            if lib is not None:
                root = ml.library_out_dir(lib)
                sub = parts[1]
            else:
                root = ml.library_out_dir(ml.active_library())
                sub = rel
            root_resolved = root.resolve()
            target = (root / sub).resolve()
            try:
                target.relative_to(root_resolved)
            except ValueError:
                self.send_error(404)
                return
            if not target.is_file():
                self.send_error(404)
                return
            self.serve_file(target)
            return

        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if path.endswith(".html") or path.endswith(".css") or path.endswith(".js"):
            target = (WEB_DIR / path.lstrip("/")).resolve()
            if target.is_relative_to(WEB_DIR) and target.is_file():
                self.serve_file(target)
                return

        self.send_error(404)

    def _handle_post(self):
        path = urllib.parse.urlparse(self.path).path

        # V-14：所有 POST 先校验 Origin/Referer（login/logout 也在内）
        if not self._check_origin():
            self.send_error_json("跨站请求被拒绝（Origin/Referer 不匹配）", 403)
            return

        if path == "/api/auth/login":
            body = self.read_json()
            try:
                ok, reason = auth_mod.authenticate(
                    str(body.get("username") or "").strip(),
                    str(body.get("password") or ""),
                    str(body.get("code") or ""),
                    source=self._client())
            except SystemExit as exc:
                self.send_error_json(str(exc), 500)
                return
            if not ok:
                self.send_error_json(reason, 401)
                return
            token, ttl = auth_mod.issue_session(
                str(body.get("username") or "").strip())
            self.send_json({"ok": True}, headers=self._set_session_cookie(token, ttl))
            return
        if path == "/api/auth/logout":
            self.send_json({"ok": True}, headers=self._clear_session_cookie())
            return

        if self._deny(path):
            return

        self._note_vault_activity(path)

        if path == "/api/auth/password":
            # 修改当前登录账号的密码（/api/auth/ 前缀在 _deny 里放行，这里必须自己要求登录）
            if Handler.AUTH_DISABLED:
                self.send_error_json("当前为免鉴权模式，无需修改登录密码", 400)
                return
            user = self.current_user()
            if not user:
                self.send_error_json("未登录或登录已过期", 401)
                return
            body = self.read_json()
            old_pw = str(body.get("old_password") or "")
            new_pw = str(body.get("new_password") or "")
            if not old_pw:
                self.send_error_json("旧密码不能为空", 400)
                return
            if not new_pw:
                self.send_error_json("新密码不能为空", 400)
                return
            try:
                ok, reason, status = auth_mod.change_password(
                    user, old_pw, new_pw, source=self._client())
            except SystemExit as exc:
                self.send_error_json(str(exc), 500)
                return
            if not ok:
                self.send_error_json(reason, status)
                return
            # 改密会递增会话版本：给当前端换发新 Cookie，其它端旧会话全部失效
            token, ttl = auth_mod.issue_session(user)
            self.send_json({"ok": True},
                           headers=self._set_session_cookie(token, ttl))
            return

        # V-02：四个 vault 接口一律在 _deny 之后处理（此前在鉴权前，可免凭据爆破/劫持）
        if path == "/api/vault/unlock":
            body = self.read_json()
            data, status, headers = _vault_unlock(
                body.get("library_id"), str(body.get("password") or ""),
                client=self._client())
            self.send_json(data, status, headers=headers)
            return
        if path == "/api/vault/lock":
            body = self.read_json()
            ok, err = _vault_lock(body.get("library_id"))
            if not ok:
                self.send_error_json(err or "锁定失败",
                                     400 if vault is not None else 501)
                return
            self.send_json({"ok": True, "locked": True})
            return
        if path == "/api/vault/password":
            # V-27 A 档：需登录（在 _deny 之后）、需已解锁、旧密码错误计入 V-03 限速
            body = self.read_json()
            data, status, headers = _vault_change_password(
                body.get("library_id"), str(body.get("old_password") or ""),
                str(body.get("new_password") or ""), client=self._client())
            self.send_json(data, status, headers=headers)
            return
        if path == "/api/vault/keepalive":
            # V-26：播放/活跃心跳（需登录，见 _deny；保持解锁直到停止心跳）
            body = self.read_json()
            if vault is not None:
                try:
                    root = _lib_root_or_active(body.get("library_id"))
                    if vault.root_of(root) is not None:
                        vault.touch(root)
                        vault.begin_play(root)
                        vault.end_play(root)
                except Exception:
                    pass
            self.send_json({"ok": True, "locked": False})
            return
        if path == "/api/vault/seal/start":
            body = self.read_json()
            if str(body.get("confirm") or "") != "SEAL":
                self.send_error_json("缺少确认字段（confirm 需为 SEAL）", 400)
                return
            try:
                snap = start_seal_job(body.get("library_id"),
                                      str(body.get("password") or ""),
                                      bool(body.get("force_outside_links")))
            except (ValueError, VaultError) as exc:
                self.send_error_json(str(exc), 400)
                return
            self.send_json({"ok": True, "seal": snap})
            return
        if path == "/api/vault/seal/cleanup-links":
            body = self.read_json()
            try:
                data = cleanup_outside_links(body.get("library_id"),
                                             body.get("entries") or [])
            except (ValueError, VaultError) as exc:
                self.send_error_json(str(exc), 400)
                return
            self.send_json(data)
            return

        if path == "/api/archive/password":
            body = self.read_json()
            cfg = ml.service_config()
            try:
                cold_archive.set_archive_password(
                    cfg, body.get("password") or "",
                    old_password=body.get("old_password"),
                    confirm_risk=bool(body.get("confirm_risk")))
            except cold_archive.ArchiveError as exc:
                self.send_error_json(str(exc), 400)
                return
            ml.save_media_config(cfg)
            self.send_json({"ok": True})
            return
        if path == "/api/archive/start":
            if ARCHIVE_JOB.running:
                self.send_error_json("归档任务正在进行中")
                return
            busy = _job_busy()
            if busy:
                self.send_error_json(busy)
                return
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            run_archive_job(body, lib)
            self.send_json({"ok": True})
            return
        if path == "/api/restore/start":
            busy = _job_busy()
            if busy:
                self.send_error_json(busy, 409)
                return
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            problem = run_restore_job(body, lib)
            if problem:
                if problem.get("need_download"):
                    self.send_json({"ok": False, **problem})
                else:
                    self.send_error_json(problem.get("error") or "还原请求无效", 400)
                return
            self.send_json({"ok": True})
            return
        if path == "/api/restore/rebuild":
            body = self.read_json()
            zip_arg = (body.get("zip") or "").strip()
            if not zip_arg:
                self.send_error_json("缺少归档包路径（zip）")
                return
            zip_path = Path(zip_arg).expanduser()
            if not zip_path.is_file():
                self.send_error_json(f"归档包不存在: {zip_path}")
                return
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            lib_root = ml.library_out_dir(lib)
            cfg = ml.service_config()
            bz_exe = cold_archive.find_bz_exe()
            if bz_exe is None:
                self.send_error_json("未找到 Bandizip 命令行工具 bz.exe")
                return
            try:
                cold_archive.require_archive_password(cfg)
                conn = ml.open_b_db(Path(lib_root) / ml.MEDIA_DB_NAME)
                try:
                    result = cold_archive.rebuild_from_package(
                        conn, Path(lib_root), bz_exe, zip_path,
                        cold_archive.require_archive_password(cfg))
                finally:
                    conn.close()
            except cold_archive.ArchiveError as exc:
                self.send_error_json(str(exc), 400)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/ledger/export":
            if ARCHIVE_JOB.running:
                self.send_error_json("归档任务正在进行中，请等它结束再导出账本")
                return
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            lib_root = Path(ml.library_out_dir(lib))
            db = lib_root / ml.MEDIA_DB_NAME
            if not db.exists():
                self.send_error_json("该媒体库还没有账本（media.sqlite）")
                return
            conn = ml.open_b_db(db)
            try:
                result = cold_archive.export_ledger_backup(
                    lib_root, conn, ml.service_config(), library_id=lib.get("id"))
            except Exception as exc:
                self.send_error_json(f"导出失败：{exc}")
                return
            finally:
                conn.close()
            self.send_json({"ok": True, **result})
            return
        if path == "/api/restore/clear":
            if RESTORE_JOB.running:
                self.send_error_json("还原任务正在进行中，请等它结束再清理缓存")
                return
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            names = [str(n) for n in (body.get("names") or [])] or None
            result = cold_archive.clear_restore_cache(
                Path(ml.library_out_dir(lib)), names)
            self.send_json({"ok": True, **result})
            return
        if path == "/api/archive/confirm":
            body = self.read_json()
            if ARCHIVE_JOB.running:
                self.send_error_json("归档任务正在进行中，请等它结束再确认上传")
                return
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            archive_id = (body.get("archive_id") or "").strip()
            if not archive_id:
                self.send_error_json("缺少归档包 ID（archive_id）")
                return
            lib_root = ml.library_out_dir(lib)
            conn = ml.open_b_db(Path(lib_root) / ml.MEDIA_DB_NAME)
            try:
                result = cold_archive.confirm_uploaded(conn, lib_root, archive_id)
            except cold_archive.ArchiveError as exc:
                self.send_error_json(str(exc), 400)
                return
            finally:
                conn.close()
            self.send_json({"ok": True, **result})
            return
        if path == "/api/visual/scan":
            busy = _job_busy()
            if busy:
                self.send_error_json(busy, 409)
                return
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            if not ml.library_out_dir(lib).exists():
                self.send_error_json("该媒体库目录不可用（离线？）")
                return
            run_visual_scan(lib)
            self.send_json({"ok": True, "started": True})
            return
        if path == "/api/thumbs/dark/scan":
            busy = _job_busy()
            if busy:
                self.send_error_json(busy, 409)
                return
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            if not ml.library_out_dir(lib).exists():
                self.send_error_json("该媒体库目录不可用（离线？）")
                return
            run_dark_thumb_scan(lib, body.get("since"), body.get("until"))
            self.send_json({"ok": True, "started": True})
            return
        if path == "/api/thumbs/repair/scan":
            busy = _job_busy()
            if busy:
                self.send_error_json(busy, 409)
                return
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            if not ml.library_out_dir(lib).exists():
                self.send_error_json("该媒体库目录不可用（离线？）")
                return
            run_thumb_repair(lib)
            self.send_json({"ok": True, "started": True})
            return
        if path == "/api/thumbs/orphan/scan":
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            if not ml.library_out_dir(lib).exists():
                self.send_error_json("该媒体库目录不可用（离线？）")
                return
            found = run_orphan_purge(lib, dry_run=True)
            self.send_json({"ok": True, "count": found["count"],
                            "bytes": found["bytes"],
                            "skipped_recent": found["skipped_recent"]})
            return
        if path == "/api/thumbs/orphan/purge":
            busy = _job_busy()
            if busy:
                self.send_error_json(busy, 409)
                return
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            if not ml.library_out_dir(lib).exists():
                self.send_error_json("该媒体库目录不可用（离线？）")
                return
            try:
                ml.require_send2trash()   # 缺依赖直接 400，一个文件都不动
            except ml.DependencyError as exc:
                self.send_error_json(str(exc), 400)
                return
            run_orphan_purge(lib)
            self.send_json({"ok": True, "started": True})
            return
        if path == "/api/visual/apply":
            body = self.read_json()
            groups = body.get("groups") or []
            if not groups:
                self.send_error_json("缺少分组决定（groups）")
                return
            try:
                result = visual_apply(body.get("library_id"), groups)
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/visual/apply_auto":
            body = self.read_json()
            try:
                result = visual_apply_auto(
                    body.get("library_id"),
                    min_conf=body.get("min_conf"),
                    max_members=body.get("max_members"),
                    max_groups=body.get("max_groups"),
                    dry_run=bool(body.get("dry_run", True)))
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/visual/ignore":
            body = self.read_json()
            groups = body.get("groups") or []
            keys = body.get("group_keys") or []
            if not groups and not keys:
                self.send_error_json("缺少要忽略的分组（groups 或 group_keys）")
                return
            try:
                result = visual_ignore(body.get("library_id"), groups, keys,
                                       ignored=bool(body.get("ignored", True)))
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/visual/exclude":
            body = self.read_json()
            try:
                result = visual_exclude(body.get("library_id"),
                                        body.get("full_key", ""),
                                        body.get("sha256", ""),
                                        excluded=bool(body.get("excluded", True)))
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/visual/restore":
            body = self.read_json()
            shas = body.get("shas") or []
            restore_all = bool(body.get("all"))
            if not shas and not restore_all:
                self.send_error_json("缺少要恢复的 sha256（shas）")
                return
            try:
                result = visual_restore(body.get("library_id"), shas, restore_all)
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/visual/recover":
            body = self.read_json()
            shas = body.get("shas") or []
            if not shas:
                self.send_error_json("缺少要恢复的内容（shas）")
                return
            try:
                result = visual_recover(body.get("library_id"), shas)
            except ml.DependencyError as exc:
                self.send_error_json(str(exc), 400)
                return
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/visual/trash":
            body = self.read_json()
            groups = body.get("groups") or []
            shas = body.get("shas") or []
            status = (body.get("status") or "").strip() or None
            dry_run = bool(body.get("dry_run"))
            if not groups and not shas and status != "done":
                self.send_error_json("缺少要清理的内容（groups / shas / status=done）")
                return
            try:
                result = visual_trash(body.get("library_id"), groups, shas,
                                      status, dry_run)
            except VisualDependencyError as exc:
                self.send_error_json(str(exc), 400)
                return
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/export/start":
            busy = _job_busy()
            if busy:
                self.send_error_json(busy, 409)
                return
            body = self.read_json()
            lib = _library_arg(body.get("library_id"))
            if lib is None:
                self.send_error_json("请先选择单个媒体库（聚合视图不支持导出）")
                return
            tags = _norm_tag_list(body.get("tags"))
            items = body.get("items") or []
            if not tags and not items:
                self.send_error_json("请至少选择一个标签或内容")
                return
            target = (body.get("target") or "").strip()
            mode = (body.get("mode") or "cp").strip().lower()
            if mode not in ("cp", "mv"):
                self.send_error_json("导出方式只能是 cp 或 mv")
                return
            try:
                export_preview(lib, tags, target, mode, items)   # 先校验参数/目录/空间
            except Exception as exc:
                self.send_error_json(str(exc), 400)
                return
            start_export_job(lib, tags, target, mode,
                             bool(body.get("delete_source")) and mode == "mv", items)
            self.send_json({"ok": True, "started": True})
            return
        if path == "/api/transfer/preview":
            body = self.read_json()
            src_lib = _library_arg(body.get("library_id"))
            dst_lib = ml.get_library(body.get("target_library_id") or "")
            if src_lib is None or dst_lib is None:
                self.send_error_json("请选择源库与目标库（聚合视图不支持跨库转移）")
                return
            try:
                result = transfer_preview(src_lib, dst_lib, body.get("tags"),
                                          _transfer_mode(body.get("mode")),
                                          body.get("items"))
            except Exception as exc:
                self.send_error_json(str(exc), 400)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/transfer/start":
            busy = _job_busy()
            if busy:
                self.send_error_json(busy, 409)
                return
            body = self.read_json()
            src_lib = _library_arg(body.get("library_id"))
            dst_lib = ml.get_library(body.get("target_library_id") or "")
            if src_lib is None or dst_lib is None:
                self.send_error_json("请选择源库与目标库（聚合视图不支持跨库转移）")
                return
            tags = _norm_tag_list(body.get("tags"))
            items = body.get("items") or []
            if not tags and not items:
                self.send_error_json("请至少选择一个标签或内容")
                return
            mode = _transfer_mode(body.get("mode"))
            try:
                transfer_preview(src_lib, dst_lib, tags, mode, items)   # 先校验参数/库/空间
            except Exception as exc:
                self.send_error_json(str(exc), 400)
                return
            start_transfer_job(src_lib, dst_lib, tags, mode, items)
            self.send_json({"ok": True, "started": True})
            return
        if path == "/api/delete/preview":
            body = self.read_json()
            lib = _library_arg(body.get("library_id"))
            if lib is None:
                self.send_error_json("请先选择单个媒体库（聚合视图不支持删除）")
                return
            try:
                result = delete_preview(lib, body.get("items"),
                                        body.get("tags"), body.get("include_cold"))
            except Exception as exc:
                self.send_error_json(str(exc), 400)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/delete/start":
            busy = _job_busy()
            if busy:
                self.send_error_json(busy, 409)
                return
            body = self.read_json()
            lib = _library_arg(body.get("library_id"))
            if lib is None:
                self.send_error_json("请先选择单个媒体库（聚合视图不支持删除）")
                return
            permanent = bool(body.get("permanent"))
            if permanent and body.get("confirm") != "DELETE":
                self.send_error_json("永久删除需要输入 DELETE 确认")
                return
            try:
                delete_preview(lib, body.get("items"), body.get("tags"),
                               body.get("include_cold"))
            except Exception as exc:
                self.send_error_json(str(exc), 400)
                return
            start_delete_job(lib, body.get("items"), body.get("tags"),
                             permanent, bool(body.get("include_cold")))
            self.send_json({"ok": True, "started": True})
            return
        if path == "/api/import":
            busy = _job_busy()
            if busy:
                self.send_error_json(busy, 409)
                return
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            # root：单目录绝对路径；兼容旧 paths（列表）取首个目录
            raw_root = body.get("root") or ""
            if not raw_root:
                raw_paths = body.get("paths") or []
                if isinstance(raw_paths, str):
                    raw_paths = [raw_paths]
                raw_root = raw_paths[0] if raw_paths else ""
            if not raw_root:
                self.send_error_json("缺少要导入的目录（root）")
                return
            try:
                root_path = Path(str(raw_root)).expanduser().resolve()
            except Exception:
                self.send_error_json("目录路径不合法")
                return
            if not root_path.is_absolute() or not root_path.is_dir():
                self.send_error_json(f"目录不存在或不是绝对路径：{root_path}")
                return
            source_action = (body.get("source_action") or "delete").strip().lower()
            # 兼容旧 move 布尔
            if "source_action" not in body and "move" in body:
                source_action = "delete" if body.get("move") else "keep"
            if source_action not in ("delete", "keep", "recycle"):
                source_action = "delete"
            manual_tags = [t for t in (normalize_tag(x) for x in (body.get("manual_tags")
                            or body.get("tags") or [])) if t]
            params = {
                "manual_tags": manual_tags,
                "caption": body.get("caption") or "",
                "source_action": source_action,
                "recursive": body.get("recursive", True) is not False,
            }
            res = enqueue_import(str(root_path), lib, params)
            self.send_json({"ok": True, "started": True, **res})
            return
        if path == "/api/pick-folder":
            # 用子进程跑 tkinter 弹原生目录选择框（规避需 GUI 主线程的问题）
            folder = pick_folder()
            self.send_json({"ok": True, "path": folder})
            return
        if path == "/api/telegram/import":
            busy = _job_busy()
            if busy:
                self.send_error_json(busy, 409)
                return
            if IMPORT_JOB.running or IMPORT_JOB.queue:
                self.send_error_json("导入文件夹任务正在进行中，请等它结束", 409)
                return
            body = self.read_json()
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            raw_source = str(body.get("source_dir") or "").strip()
            if raw_source:
                try:
                    source = ml.normalize_lib_path(raw_source)
                except Exception:
                    self.send_error_json("下载目录路径不合法")
                    return
                if not source.is_dir():
                    self.send_error_json(f"下载目录不存在：{source}")
                    return
                try:  # 手动指定的目录一并记住，下次免填
                    ml.set_telegram_source_dir(str(source))
                except ValueError:
                    pass
                source_str = str(source)
            else:
                source_str = ml.get_telegram_source_dir()
                if not source_str:
                    self.send_error_json("请先配置 Telegram 下载目录")
                    return
                if not Path(source_str).is_dir():
                    self.send_error_json(f"下载目录不存在：{source_str}")
                    return
            if source_str == str(ml.library_out_dir(lib)):
                self.send_error_json("下载目录与媒体库目录相同，无需回灌")
                return
            start_telegram_ingest(source_str, lib)
            self.send_json({"ok": True, "started": True, "source_dir": source_str})
            return
        if path == "/api/reveal":
            # 只对本机开放：接口会在服务器所在机器上弹出资源管理器窗口
            if self._client() not in ("127.0.0.1", "::1"):
                self.send_error_json("只能在运行服务的本机上打开目录", 403)
                return
            body = self.read_json()
            if (body.get("library_id") or "") == "all":
                self.send_error_json("聚合视图下请先选择单个媒体库")
                return
            lib = self._lib_from_body(body)
            if lib is None:
                self.send_error_json("指定的媒体库不存在")
                return
            try:
                result = reveal_file(lib, body.get("path") or "")
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            except OSError as exc:
                self.send_error_json(f"打开目录失败：{exc}", 500)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/collections/create":
            body = self.read_json()
            try:
                result = create_collection(body.get("library"), body.get("name") or "")
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有下载任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, "collection": result})
            return
        if path == "/api/collections/delete":
            body = self.read_json()
            try:
                cid = int(body.get("id"))
            except (TypeError, ValueError):
                self.send_error_json("收藏夹 ID 不合法")
                return
            try:
                result = delete_collection(body.get("library"), cid)
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有下载任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/collections/update":
            body = self.read_json()
            targets = body.get("targets") or []
            if not targets:
                self.send_error_json("请先选择要收藏的文件")
                return
            try:
                result = update_collection(targets, body.get("add") or [],
                                           body.get("remove") or [])
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有下载任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/tags/delete":
            body = self.read_json()
            tag = normalize_tag(body.get("tag"))
            if not tag:
                self.send_error_json("缺少要删除的标签")
                return
            try:
                result = delete_tag(body.get("library"), tag)
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有下载任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/tags/reparent":
            body = self.read_json()
            tag = normalize_tag(body.get("tag"))
            parent = normalize_tag(body.get("parent"))
            if not tag or not parent:
                self.send_error_json("缺少要迁级的标签或上级标签")
                return
            confirm = bool(body.get("confirm"))
            try:
                result = reparent_tag(body.get("library"), tag, parent, confirm=confirm)
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有下载任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/tags":
            body = self.read_json()
            targets = body.get("targets") or []
            add = [x for x in (normalize_tag(v) for v in (body.get("add") or [])) if x]
            remove = [x for x in (normalize_tag(v) for v in (body.get("remove") or [])) if x]
            if not targets:
                self.send_error_json("请先选择要打标的文件")
                return
            if not add and not remove:
                self.send_error_json("请填写标签")
                return
            try:
                result = update_tags(targets, add, remove)
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有下载任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/tag-suggestions/dismiss":
            body = self.read_json()
            ids = [str(x) for x in (body.get("ids") or []) if x]
            if not ids:
                self.send_error_json("缺少建议 ID")
                return
            self.send_json({"ok": True, **dismiss_suggestions(ids)})
            return
        if path == "/api/tag-suggestions/restore":
            body = self.read_json()
            self.send_json(
                {"ok": True, **restore_dismissed_suggestions(body.get("library"))})
            return
        if path == "/api/tag-restore":
            body = self.read_json()
            lib_id = body.get("library_id")
            try:
                version_id = int(body.get("version"))
            except (TypeError, ValueError):
                self.send_error_json("缺少版本号")
                return
            if not lib_id:
                self.send_error_json("缺少媒体库")
                return
            try:
                result = restore_tag_version(str(lib_id), version_id)
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            except sqlite3.OperationalError as exc:
                self.send_error_json(
                    f"索引库被占用（可能有下载任务正在写入），请稍后重试：{exc}", 409)
                return
            self.send_json({"ok": True, **result})
            return
        if path == "/api/libraries":
            body = self.read_json()
            try:
                lib = ml.add_library(body.get("name"), body.get("path"))
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            self.send_json({"ok": True, "library": lib})
            return
        if path in ("/api/migrate/preview", "/api/migrate/start"):
            if MIGRATE.status == "running":
                self.send_error_json("已有迁移任务在运行")
                return
            body = self.read_json()
            source = (body.get("source") or "").strip()
            target = (body.get("target") or "").strip()
            if not source or not target:
                self.send_error_json("source 与 target 不能为空（库 id 或绝对路径）")
                return
            copy = bool(body.get("copy"))
            if path == "/api/migrate/preview":
                try:
                    result = migrate_library.run_migration(
                        source, target, preview=True, log_cb=lambda m: None)
                except Exception as exc:
                    self.send_error_json(str(exc))
                    return
                self.send_json({"ok": True, **result})
                return
            if not copy and (body.get("confirm") or "").strip() != "迁移":
                self.send_error_json("二次确认未通过：迁移会删除源库文件，请在确认框输入「迁移」")
                return
            run_migration_job(source, target, copy, bool(body.get("verify_hash")))
            self.send_json({"ok": True})
            return
        if path.startswith("/api/libraries/"):
            rest = path[len("/api/libraries/"):]
            if rest.endswith("/activate"):
                lib_id = rest[:-len("/activate")]
                try:
                    ml.activate_library(lib_id)
                except ValueError as exc:
                    self.send_error_json(str(exc))
                    return
                self.send_json({"ok": True})
                return
            if rest.endswith("/update"):
                lib_id = rest[:-len("/update")]
                body = self.read_json()
                busy = _job_busy()
                if busy:
                    self.send_error_json(busy)
                    return
                try:
                    lib = ml.update_library(
                        lib_id, name=body.get("name"), path=body.get("path"),
                        move_files=bool(body.get("move_files")))
                except ValueError as exc:
                    self.send_error_json(str(exc))
                    return
                except OSError as exc:
                    self.send_error_json(f"目录操作失败：{exc}")
                    return
                self.send_json({"ok": True, "library": lib})
                return
        self.send_error_json("未知接口", 404)

    def do_DELETE(self):
        path = urllib.parse.urlparse(self.path).path
        # V-14：DELETE 同样校验 Origin/Referer
        if not self._check_origin():
            self.send_error_json("跨站请求被拒绝（Origin/Referer 不匹配）", 403)
            return
        if self._deny(path):
            return
        if path.startswith("/api/libraries/"):
            lib_id = path[len("/api/libraries/"):]
            try:
                ml.remove_library(lib_id)
            except ValueError as exc:
                self.send_error_json(str(exc))
                return
            self.send_json({"ok": True})
            return
        self.send_error_json("未知接口", 404)

    # -- 缩略图输出（小文件，按魔数判类型，长缓存） ------------------------ #
    def serve_thumb(self, path: Path) -> None:
        try:
            # 方案 §5.1：缩略图 ≤ 数百 KB，整块解密后再嗅探魔数
            if vault:
                vault.require_unlocked(path)   # 锁定 → 423，不泄漏任何字节
                data = vault.read_bytes(path)
            else:
                data = path.read_bytes()
        except VaultBusy:
            self.send_sealing_json()
            return
        except VaultLocked:
            self.send_error_json("保险箱已锁定", 423)
            return
        except OSError:
            self.send_error(404)
            return
        if data.startswith(b"\xff\xd8\xff"):
            ctype = "image/jpeg"
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            ctype = "image/webp"
        elif data.startswith(b"\x89PNG\r\n\x1a\n"):
            ctype = "image/png"
        elif data.startswith(b"GIF8"):
            ctype = "image/gif"
        else:
            ctype = "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        # V-12：加密库缩略图不得被浏览器缓存（锁定后缓存仍可见）；明文库去掉 public
        if vault and vault.is_vaulted(path):
            self.send_header("Cache-Control", "private, no-store")
        else:
            self.send_header("Cache-Control", "private, max-age=31536000, immutable")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    # -- 文件输出（支持 Range，视频可拖动进度） --------------------------- #
    def serve_file(self, path: Path) -> None:
        try:
            # 方案 §5.1/§5.4：Content-Length 与 Content-Range 一律用明文大小
            if vault:
                vault.require_unlocked(path)   # 锁定 → 423，绝不回落到明文
                size = vault.plain_size(path)
            else:
                size = path.stat().st_size
        except VaultBusy:
            self.send_sealing_json()
            return
        except VaultLocked:
            self.send_error_json("保险箱已锁定", 423)
            return
        except VaultFormatError as exc:
            # V-08：加密库内非密文/头损坏 → 500 + 明确提示（不是 404，避免误判为文件消失）
            self.send_error_json(
                f"{exc}\n请运行 python vault_migrate.py reseal <库根> 巡检并重新加密明文残留",
                500)
            return
        except Exception:
            self.send_error(404)
            return
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"

        start, end = 0, size - 1
        partial = False
        header = self.headers.get("Range", "")
        if header.startswith("bytes="):
            spec = header[6:].split(",")[0].strip()
            first, _, last = spec.partition("-")
            try:
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                elif last:
                    start = max(0, size - int(last))
                partial = True
            except ValueError:
                partial = False
        start = max(0, min(start, max(size - 1, 0)))
        end = max(start, min(end, size - 1))
        length = end - start + 1 if size else 0

        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        # V-12：加密库资源 private, no-store（保留 ETag/Last-Modified 供 304）；
        # 非加密库 private, max-age=3600（不再带 public）
        if vault and vault.is_vaulted(path):
            cache = "private, no-store"
        elif path.suffix.lower() in (".html", ".css", ".js"):
            cache = "no-cache"
        else:
            cache = "private, max-age=3600"
        self.send_header("Cache-Control", cache)
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()

        try:
            fh = vault.open_media(path) if vault else path.open("rb")
        except (VaultLocked, VaultBusy, VaultFormatError):
            return          # 发头之后才被锁定/开始加密/发现非密文：直接断流（不泄漏明文字节）
        except (OSError, ValueError):
            return          # V-19：reader 已被 _abort() 关闭句柄时读会抛 ValueError
        # V-26：传输/播放期间不计空闲，结束后重新计时
        if vault is not None:
            vault.begin_play(path)
        try:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
        except (VaultLocked, VaultBusy, VaultFormatError, ValueError):
            pass            # 流式解密中途锁定/加密/reader 被中止：立即停止，已发部分不可撤回
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            try:
                fh.close()
            except Exception:
                pass
            if vault is not None:
                vault.end_play(path)


# --------------------------------------------------------------------------- #
# 离线 CLI：归档 / 还原 / 账本 / 归档密码（不需要 Telegram 登录）
#
# 方案 §10.2 #2：这组入口从下载端迁到媒体端，媒体端能力不再白挂在
# 下载主程序上。媒体端无 Telegram 引擎，缩略图只走 L2 本地抽帧（thumb_l1=None）。
# --------------------------------------------------------------------------- #
def _cli_library_dir(library: str | None) -> tuple[Path, str]:
    """把 --library（库 id / 路径 / 省略=活跃库）解析成 (库目录, 库 id)。"""
    if library and ml.get_library(library) is None:
        out_dir = ml.normalize_lib_path(library)
        return out_dir, ml.library_id_for_dir(out_dir)
    lib, all_multi = ml.resolve_library(library)
    if all_multi or lib is None:
        raise SystemExit("请用 --library 指定一个库（归档/还原不支持下 all 聚合）")
    return ml.library_out_dir(lib), lib.get("id", "")


def add_user_cli(username: str | None) -> None:
    """交互式新建/重置账号（--set-user）：设密码并绑定 TOTP。"""
    if not username:
        username = input("用户名: ").strip()
    if not username:
        raise SystemExit("用户名不能为空。")
    pwd1 = _prompt_secret("登录密码（>=8 位）: ")
    pwd2 = _prompt_secret("再输入一遍密码: ")
    if pwd1 != pwd2:
        raise SystemExit("两次输入的密码不一致，未创建。")
    try:
        secret = auth_mod.create_user(username, pwd1)
    except ValueError as exc:
        raise SystemExit(str(exc))
    uri = auth_mod.otpauth_uri(username, secret)
    print(f"\n账号「{username}」已创建/重置。")
    print("请用手机验证器（Google Authenticator / 1Password / Aegis 等）添加该账号：")
    print(f"  密钥（手动输入）: {secret}")
    print(f"  或扫码/粘贴 URI : {uri}")
    print("\n注意：重置账号会换新 TOTP 密钥，旧验证器条目需删除后重新绑定。")


def list_users_cli() -> None:
    rows = auth_mod.users()
    if not rows:
        print("尚未创建任何账号，请先执行：python media_service.py --set-user")
        return
    print(f"共 {len(rows)} 个账号：")
    for row in rows:
        print(f"  - {row['username']}  创建于 {row['created_at'] or '—'}"
              f"  最近登录 {row['last_login'] or '—'}")


def delete_user_cli(username: str | None) -> None:
    if not username:
        username = input("要删除的用户名: ").strip()
    if not auth_mod.delete_user(username):
        raise SystemExit(f"账号「{username}」不存在。")
    print(f"账号「{username}」已删除。")


def set_archive_password_cli() -> None:
    """交互式设置/修改归档密码（--set-archive-password，无需登录）。"""
    cfg = ml.service_config()
    changing = cold_archive.get_archive_password(cfg) is not None
    if changing:
        print("已设置过归档密码，本次为修改（只影响之后新打的包，旧包仍用旧密码）。")
        old = _prompt_secret("原密码: ")
    else:
        print(f"\n{'!' * 3} {cold_archive.RISK_NOTICE}\n")
        old = None
    pwd1 = _prompt_secret("新密码（>=6 字符）: ")
    pwd2 = _prompt_secret("再输入一遍: ")
    if pwd1 != pwd2:
        raise SystemExit("两次输入不一致，未修改。")
    try:
        # CLI 交互已经当面展示过风险提示并要求二次输入，视为已确认
        cold_archive.set_archive_password(
            cfg, pwd1, old_password=old, confirm_risk=True)
    except cold_archive.ArchiveError as exc:
        raise SystemExit(str(exc))
    ml.save_media_config(cfg)
    print("归档密码已保存到 libraries.json。请务必离线记录（密码管理器/纸质），"
          "丢失后云端包永久无法解密。")


def archive_cli(out_dir: Path, *, months: int, tags: list[str] | None = None) -> None:
    """CLI 归档入口：--archive N 或 --archive-tags（无需登录）。"""
    cfg = ml.service_config()
    bz_exe = cold_archive.find_bz_exe()
    if bz_exe is None:
        raise SystemExit(
            "未找到 Bandizip 命令行工具 bz.exe。请安装 Bandizip，"
            "或设置环境变量 BZ_EXE 指向 bz.exe 的完整路径。")
    tags = [t.strip() for t in (tags or []) if t and t.strip()]
    if tags:
        print(f"归档命中任一标签的文件（忽略时间）: {', '.join(tags)} → {out_dir}")
    else:
        print(f"归档早于 {months} 个月的文件: {out_dir}")

    def archive_emit(name, payload):
        if name == "archive_start":
            print(f"  符合条件 {payload['candidates']} 个文件，"
                  f"将打成 {payload['packages']} 个包，共 {payload['bytes']/1e9:.2f}GB", flush=True)
        elif name == "pack_progress":
            print(f"  [{payload.get('archive_id', '')}] 打包 {payload['done']}/{payload['total']}",
                  flush=True)
        elif name == "archived":
            print(f"  包 {payload['name']} 完成：{payload['file_count']} 个文件，"
                  f"{payload['size']/1e6:.1f}MB，删除本地 {payload['removed_files']} 个文件", flush=True)

    conn = ml.open_b_db(out_dir / ml.MEDIA_DB_NAME)
    try:
        summary = cold_archive.run_archive(
            out_dir, conn, cfg, bz_exe, months=months, tags=tags or None,
            emit=archive_emit,
            # 媒体端无 Telegram 引擎：L1 传 None，只走 L2 本地抽帧兜底
            thumb_l1=None)
    except cold_archive.ArchiveError as exc:
        raise SystemExit(f"归档失败：{exc}")
    finally:
        conn.close()

    import thumbs  # 延迟导入：仅在 CLI 归档路径需要 summarize
    rep = summary.get("thumbs") or {}
    if rep.get("checked"):
        print("缩略图门禁：" + thumbs.summarize(rep))
        if rep.get("blocked") and rep.get("policy") == thumbs.POLICY_BLOCK:
            print(f"  已跳过 {len(rep['blocked'])} 个无图内容（留在本地，下次归档再试）：")
            for b in rep["blocked"][:20]:
                print(f"    {b['name']}  [{b['reason']}]")
    if not summary["packages"]:
        print(f"  没有符合归档条件的文件（分界线 {summary['cutoff']}）。")
        return
    print(f"归档完成：{len(summary['packages'])} 个包在 {out_dir / cold_archive.ARCHIVES_DIR_NAME}/，"
          f"删除本地 {summary['removed_files']} 个文件，"
          f"释放约 {summary['archived_bytes']/1e9:.2f}GB。")
    print("下一步：把 archives/ 里的包（连同 .sha256 侧车）上传到百度网盘，"
          "然后运行 --archive-confirm <包ID> 确认（包ID 如 "
          f"{summary['packages'][0]['archive_id']}）。")


def archive_confirm_cli(out_dir: Path, archive_id: str) -> None:
    """CLI 确认已上传：--archive-confirm ID（staging 包清理 + 记账 uploaded）。"""
    conn = ml.open_b_db(out_dir / ml.MEDIA_DB_NAME)
    try:
        result = cold_archive.confirm_uploaded(conn, out_dir, archive_id)
    except cold_archive.ArchiveError as exc:
        raise SystemExit(f"确认失败：{exc}")
    finally:
        conn.close()
    if result["missing"]:
        print(f"注意：staging 中未找到 {result['missing']}（可能已被移动）。")
    print(f"已确认 {archive_id} 上传，staging 清理完成：{result['deleted']}。")


def wipe_system_temp_leftovers() -> None:
    """V-13：清理系统临时目录下历史遗留的 tg_* 明文临时目录（--wipe-temp）。"""
    import shutil
    import tempfile
    base = Path(tempfile.gettempdir())
    removed = 0
    for pat in ("tg_archive_*", "tg_ledger_*", "tg_verify_*", "tg_manifest_*"):
        for p in base.glob(pat):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
                removed += 1
            elif p.is_file():
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
    print(f"已清扫系统临时目录 {base} 下 tg_* 遗留 {removed} 项")


def export_ledger_cli(out_dir: Path, library_id: str) -> None:
    """CLI 导出账本备份：--export-ledger（无需登录）。"""
    conn = ml.open_b_db(out_dir / ml.MEDIA_DB_NAME)
    try:
        result = cold_archive.export_ledger_backup(
            out_dir, conn, ml.service_config(), library_id=library_id)
    finally:
        conn.close()
    print(f"账本备份已导出：{result['path']}")
    print(f"  大小 {result['size']} 字节 · 成员 {', '.join(result['members'])}")
    print(f"  SHA256 {result['sha256']}")
    print("  请连同归档包一起上传网盘；本包不含明文归档密码。")


def parse_id_list(raw: str | None) -> list[int]:
    if not raw:
        return []
    try:
        return [int(x) for x in raw.split(",") if x.strip()]
    except ValueError:
        raise SystemExit(f"--restore 的 ID 列表格式有误: {raw}（示例: 101,102,103）")


def restore_cli(out_dir: Path, *, msg_ids: list[int], archive_id: str | None) -> None:
    """CLI 还原入口：--restore IDS / --restore-package ID（无需登录）。"""
    cfg = ml.service_config()
    bz_exe = cold_archive.find_bz_exe()
    if bz_exe is None:
        raise SystemExit("未找到 Bandizip 命令行工具 bz.exe（或设置环境变量 BZ_EXE）。")
    try:
        password = cold_archive.require_archive_password(cfg)
    except cold_archive.ArchiveError as exc:
        raise SystemExit(str(exc))
    conn = ml.open_b_db(out_dir / ml.MEDIA_DB_NAME)
    try:
        plan = cold_archive.collect_restore_plan(
            conn, archive_id=archive_id, msg_ids=msg_ids or None)
    except cold_archive.ArchiveError as exc:
        raise SystemExit(str(exc))
    finally:
        conn.close()

    restore_dir = cold_archive.restore_dir_of(out_dir)
    missing = cold_archive.check_restore_packages(out_dir, plan)
    if missing:
        print(f"缺少归档包，请先从百度网盘下载放入 {restore_dir}：")
        for name in missing:
            print(f"  {name}")
        return

    print(f"还原 {sum(len(p['entries']) for p in plan['packages'])} 个文件"
          f"（{len(plan['packages'])} 个包，缓存目录 {restore_dir}）...")

    def restore_emit(name, payload):
        if name == "restore_progress":
            print(f"  [{payload['package']}] 解包 {payload['done']}/{payload['total']}",
                  flush=True)

    conn = ml.open_b_db(out_dir / ml.MEDIA_DB_NAME)
    try:
        result = cold_archive.execute_restore(
            conn, out_dir, bz_exe, password, plan, emit=restore_emit,
            # 媒体端无 Telegram 引擎：还原后补图只走 L2 本地抽帧
            thumb_cfg=cfg, thumb_l1=None)
    except cold_archive.ArchiveError as exc:
        raise SystemExit(f"还原失败（未完成的文件留在 restoring 状态，可重试）：{exc}")
    finally:
        conn.close()
    print(f"还原完成：{result['files']} 个文件已回到本地（state=local），"
          f"包文件保留在 {restore_dir} 作缓存，可手动清理。")


def rebuild_cli(out_dir: Path, zip_path: Path) -> None:
    """CLI 账本兜底重建：--rebuild-from-package <zip>。"""
    cfg = ml.service_config()
    bz_exe = cold_archive.find_bz_exe()
    if bz_exe is None:
        raise SystemExit("未找到 Bandizip 命令行工具 bz.exe（或设置环境变量 BZ_EXE）。")
    try:
        password = cold_archive.require_archive_password(cfg)
    except cold_archive.ArchiveError as exc:
        raise SystemExit(str(exc))
    if not zip_path.is_file():
        raise SystemExit(f"归档包不存在: {zip_path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = ml.open_b_db(out_dir / ml.MEDIA_DB_NAME)
    try:
        result = cold_archive.rebuild_from_package(
            conn, out_dir, bz_exe, zip_path, password)
    except cold_archive.ArchiveError as exc:
        raise SystemExit(f"重建失败：{exc}")
    finally:
        conn.close()
    print(f"已从包内 manifest 重建索引：包 {result['archive_id']}，"
          f"新增 {result['files_added']} 条 files 记录（state=cold，缩略图可后续补生成）。")


def backfill_cli(library: str | None = None, apply: bool = False) -> None:
    """CLI：回填历史已处置视觉判重组的组内统一标签（--backfill-dedup-tags [--apply]）。"""
    out_dir, lib_id = _cli_library_dir(library)
    res = backfill_visual_dedup_tags(library=lib_id, dry_run=not apply)
    mode = "已回填" if apply else "预览（未写库，加 --apply 执行）"
    print(f"{mode}：库 {out_dir}，已处置组 {res['groups']}，涉及成员 {res['members']}，"
          f"需补标签成员 {res['members_updated']}，新增标签项 {res['tags_added']}，"
          f"台账行 {res['ledger_rows']}")


def _prompt_secret(prompt: str) -> str:
    """交互环境走 getpass（不回显）；管道/重定向场景回退普通 input（仅供脚本测试）。"""
    import getpass
    import sys
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    return input(prompt)


def run_cli(args) -> bool:
    """处理离线 CLI 子命令；返回 True 表示已处理、不再启动 HTTP 服务。"""
    if getattr(args, "set_user", None) is not None:
        add_user_cli(args.set_user)
        return True
    if getattr(args, "list_users", False):
        list_users_cli()
        return True
    if getattr(args, "del_user", None) is not None:
        delete_user_cli(args.del_user)
        return True
    if getattr(args, "show_totp", None):
        secret = auth_mod.totp_secret_of(args.show_totp)
        if not secret:
            raise SystemExit(f"账号「{args.show_totp}」不存在。")
        print(f"TOTP 密钥: {secret}")
        print(f"绑定 URI : {auth_mod.otpauth_uri(args.show_totp, secret)}")
        print(f"当前动态码: {auth_mod.totp_at(secret)}")
        return True
    if getattr(args, "set_archive_password", False):
        set_archive_password_cli()
        return True
    months = getattr(args, "archive_months", None)
    raw_tags = getattr(args, "archive_tags", None)
    if months is not None or raw_tags:
        tags = [t for t in raw_tags.split(",") if t.strip()] if raw_tags else None
        out_dir, _ = _cli_library_dir(getattr(args, "library", None))
        archive_cli(out_dir, months=months or 3, tags=tags)
        return True
    if getattr(args, "archive_confirm", None):
        out_dir, _ = _cli_library_dir(getattr(args, "library", None))
        archive_confirm_cli(out_dir, args.archive_confirm)
        return True
    if getattr(args, "restore_ids", None) or getattr(args, "restore_package", None):
        out_dir, _ = _cli_library_dir(getattr(args, "library", None))
        restore_cli(out_dir,
                    msg_ids=parse_id_list(args.restore_ids),
                    archive_id=args.restore_package)
        return True
    if getattr(args, "export_ledger", False):
        out_dir, lib_id = _cli_library_dir(getattr(args, "library", None))
        export_ledger_cli(out_dir, lib_id)
        return True
    if getattr(args, "rebuild_zip", None):
        out_dir, _ = _cli_library_dir(getattr(args, "library", None))
        rebuild_cli(out_dir, Path(args.rebuild_zip).expanduser().resolve())
        return True
    if getattr(args, "backfill_dedup_tags", False):
        backfill_cli(getattr(args, "library", None),
                     apply=getattr(args, "apply", False))
        return True
    return False


def _assert_library_ready(lib: dict, db_path: Path) -> None:
    """迁移/回滚未完成的库拒绝启动（方案 §6「不可自动降级」）。

    为什么必须在启动时拦：迁移是「媒体先加密、B 库后转密文」的分步过程，
    中途存在 B 库还是明文、媒体已是密文的一段时间。此时若服务起来，浏览页会
    把密文当图片/视频直接吐出去，看起来就是「文件全坏了」，而用户很可能
    在这个过程中做出错误处置（删文件、重建库）。
    """
    if vault is None:
        return
    root = vault.root_of(ml.library_out_dir(lib))
    if root is None:
        return
    state = vault.store(root).state
    if state in (None, "READY"):
        # V-05：READY 库若遗留旧版明文快照，启动期只告警（不自动删）
        legacy = root / ".vault" / "migration" / "backup" / "media.sqlite.bak"
        if legacy.is_file():
            print(f"  ! 库「{lib['name']}」遗留明文 B 库快照：{legacy}\n"
                  "    确认无需回滚后请执行：python vault_migrate.py run <库根> --prune")
        # V-06：.vault 存在 ⇒ B 库必须存在且为 SQLCipher；缺失/明文一律拒绝启动
        if not db_path.exists():
            raise SystemExit(
                f"库「{lib['name']}」已有 .vault 但 B 库缺失：{db_path}\n"
                "拒绝以明文模式启动。恢复路径：python vault_migrate.py rollback <库根>"
                "，或 python media_service.py --rebuild-from-package <zip>")
        if not vault.is_vault_db(db_path):
            raise SystemExit(
                f"库「{lib['name']}」已有 .vault 但 B 库不是 SQLCipher（可能被替换为明文）："
                f"{db_path}\n拒绝降级启动。请从备份恢复，或运行 python db_check.py 排查。")
        return
    hint = {
        "MIGRATING": "迁移进行中，请等 vault_migrate.py run 跑完（中断则重跑续跑）",
        "ROLLING_BACK": "正在反向解密回明文，请等 vault_migrate.py rollback 跑完",
        "FAILED": "上次迁移中断，请重跑 vault_migrate.py run 续跑，或 rollback 回退",
    }.get(state, "状态未知，请检查 .vault/vault.state")
    raise SystemExit(
        f"库「{lib['name']}」的保险箱状态为 {state}，拒绝启动：{hint}")


def main() -> None:
    parser = argparse.ArgumentParser(description="收藏媒体库服务（浏览/归档）")
    parser.add_argument("--host", default="0.0.0.0",
                        help="监听地址，默认 0.0.0.0（局域网可访问）；仅本机访问用 127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    # 鉴权开关：默认值来自 AUTH_DISABLED_BY_DEFAULT（当前为 False，即默认需要登录）。
    auth_group = parser.add_mutually_exclusive_group()
    auth_group.add_argument("--no-auth", action="store_true", default=None,
                            help="临时关闭全站登录门禁（库内有加密库时会被强制忽略）")
    auth_group.add_argument("--auth", action="store_true",
                            help="启用登录门禁（临时覆盖默认值，等同改回需要登录）")
    # 用户系统（登录 + 双因素）
    parser.add_argument("--set-user", metavar="NAME", nargs="?", const="",
                        help="交互式新建/重置登录账号（设置密码并生成 TOTP 密钥）")
    parser.add_argument("--list-users", action="store_true", help="列出登录账号")
    parser.add_argument("--del-user", metavar="NAME", nargs="?", const="",
                        help="删除登录账号")
    parser.add_argument("--show-totp", metavar="NAME",
                        help="重新显示某账号的 TOTP 密钥与当前动态码（重新绑定用）")
    # 离线归档 CLI（方案 §10.2 #2：从下载端迁入媒体端）
    parser.add_argument("--library", metavar="ID",
                        help="离线 CLI 操作的库（库 id / 路径；省略=当前活跃库）")
    parser.add_argument("--set-archive-password", action="store_true",
                        help="设置或修改归档密码（AES 加密包用，不需要登录 Telegram）")
    parser.add_argument("--archive", type=int, metavar="N", dest="archive_months",
                        help="归档早于 N 个月的本地文件到 archives/（不需要登录 Telegram）")
    parser.add_argument("--archive-tags", metavar="TAGS", dest="archive_tags",
                        help="归档命中任一标签的本地文件（逗号分隔，忽略时间条件）")
    parser.add_argument("--archive-confirm", metavar="ID", dest="archive_confirm",
                        help="确认归档包 ID 已上传网盘（清理 staging 并记账）")
    parser.add_argument("--restore", metavar="IDS", dest="restore_ids",
                        help="还原消息文件：逗号分隔的 msg_id 列表（不需要登录）")
    parser.add_argument("--restore-package", metavar="ID", dest="restore_package",
                        help="整包还原：归档包 ID（包文件需已在 restore/ 目录）")
    parser.add_argument("--rebuild-from-package", metavar="ZIP", dest="rebuild_zip",
                        help="账本丢失兜底：从归档包内 manifest 重建索引记录")
    parser.add_argument("--export-ledger", action="store_true",
                        help="导出账本备份 ledger_<库ID>_<日期>.zip 到 archives/")
    parser.add_argument("--backfill-dedup-tags", action="store_true",
                        help="回填历史已处置视觉判重组的组内统一标签（默认仅预览，配 --apply 才写库）")
    parser.add_argument("--apply", action="store_true",
                        help="配合 --backfill-dedup-tags 实际写入数据库")
    parser.add_argument("--wipe-temp", action="store_true",
                        help="清理系统 %%TEMP%% 下遗留的 tg_* 明文临时目录后退出")
    parser.add_argument("--https", action="store_true",
                        help="V-14：经 HTTPS 反代部署时启用，会话 Cookie 加 Secure")
    args = parser.parse_args()
    Handler.HTTPS_ENABLED = bool(args.https)

    if args.wipe_temp:
        wipe_system_temp_leftovers()
        return

    if run_cli(args):
        return

    # 首次启动种子默认库；离线库（移动盘已拔掉）只告警不创建。
    libs, _ = ml.load_libraries()
    for lib in libs:
        try:
            ml.library_out_dir(lib).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"  ! 库「{lib['name']}」当前不可用（{exc}），按离线处理")
            continue
        # V-13：清扫上次异常退出遗留的 .tmp/tg_* 明文临时目录
        try:
            swept = cold_archive.sweep_temp_leftovers(ml.library_out_dir(lib))
        except Exception:
            swept = []
        if swept:
            print(f"  · 库「{lib['name']}」清扫遗留临时目录 {len(swept)} 项")
        # V-13：缩略图目录里的 *.tmp 明文半成品（抽帧被强杀/断电残留）
        try:
            import thumbs as _thumbs
            tt = _thumbs.sweep_thumb_tmp(ml.thumbs_dir_of(ml.library_out_dir(lib)))
        except Exception:
            tt = []
        if tt:
            print(f"  · 库「{lib['name']}」清扫缩略图 .tmp 残留 {len(tt)} 项")

    # Windows 的 SO_REUSEADDR 允许两个进程同时绑定同端口，启动前探测一次。
    # 监听 0.0.0.0 时用 127.0.0.1 探测，避免把通配地址当目标去连。
    probe_host = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.settimeout(0.3)
        if probe.connect_ex((probe_host, args.port)) == 0:
            raise SystemExit(
                f"端口 {args.port} 已被占用：请先停止已有的媒体服务进程后再启动")
    finally:
        probe.close()

    # 启动时统一升级各库索引结构，避免浏览页读到旧表。
    # 方案 §5.6：加密库（B 库已 SQLCipher 化）在未解锁时不得打开——此时跳过，
    # 结构升级推迟到解锁后的第一次连接（open_b_db 内含同一套升级）。
    for lib in ml.load_libraries()[0]:
        db_path = ml.library_db_path(lib)
        # V-06：.vault 存在但 B 库缺失/为明文时，必须在「db 不存在就跳过」之前拦截
        _assert_library_ready(lib, db_path)
        if not db_path.exists():
            continue
        if vault is not None and vault.is_vault_db(db_path):
            print(f"  · 库「{lib['name']}」为加密库：启动即锁定，请先在页面解锁")
            continue
        try:
            ml.open_b_db(db_path).close()
        except Exception as exc:
            print(f"  ! 库「{lib['name']}」索引升级失败：{exc}")

    # 有加密库时强制登录门禁：锁定状态下免鉴权等于把解锁接口公开给同网段
    vaulted_libs = [lib for lib in ml.load_libraries()[0]
                    if vault is not None
                    and vault.root_of(ml.library_out_dir(lib)) is not None]
    if vaulted_libs and (args.no_auth or Handler.AUTH_DISABLED):
        print("  ! 检测到加密库，已强制启用登录门禁（忽略 --no-auth）")
        args.no_auth = False
        args.auth = True
    # V-04：加密库 + 无登录账号 → 无人能登录也就无法解锁，直接拒绝启动
    if vaulted_libs and not auth_mod.has_user():
        raise SystemExit(
            "检测到加密媒体库，但尚未创建登录账号。\n"
            "请先执行：python media_service.py --set-user\n"
            "（否则无人能登录，也就无法解锁保险箱）")
    if vaulted_libs:
        names = "、".join(f"「{lib['name']}」" for lib in vaulted_libs)
        print(f"  加密库（需登录并解锁）：{names}")
    # V-26：空闲自动锁定配置（默认 1800s，0 关闭）+ 后台清扫线程
    if vault is not None:
        scfg = ml.service_config()
        try:
            idle_s = float(scfg.get("vault_idle_seconds", 1800) or 0)
        except (TypeError, ValueError):
            idle_s = 1800.0
        try:
            grace_s = float(scfg.get("vault_pause_grace", idle_s) or idle_s)
        except (TypeError, ValueError):
            grace_s = idle_s
        vault.configure_idle(idle_s, grace_s)
        if idle_s > 0 and vaulted_libs:
            vault.start_idle_watcher()
            print(f"  空闲自动锁定：{int(idle_s)} 秒无操作（0 可关闭 vault_idle_seconds）")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    # 0.0.0.0 不能直接当浏览器地址，本机用 127.0.0.1，另列出局域网地址供其他设备访问。
    local_host = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
    # 默认值见 AUTH_DISABLED_BY_DEFAULT；--auth / --no-auth 临时覆盖。
    if args.auth:
        Handler.AUTH_DISABLED = False
    elif args.no_auth:
        Handler.AUTH_DISABLED = True
    else:
        Handler.AUTH_DISABLED = AUTH_DISABLED_BY_DEFAULT
    if Handler.AUTH_DISABLED:
        url = f"http://{local_host}:{args.port}/viewer.html"
        print(f"媒体服务已启动: {url}")
        print("  !!! 免鉴权模式（当前默认）：未登录即可访问全部页面与接口。")
        print("  !!! 想恢复登录门禁：python media_service.py --auth"
              "（永久改回见 media_service.py 里 AUTH_DISABLED_BY_DEFAULT 注释）")
        if args.host in ("0.0.0.0", ""):
            print("  !!! 当前监听 0.0.0.0，同网段任何设备都能直接打开。")
    else:
        url = f"http://{local_host}:{args.port}/login.html"
        print(f"媒体服务已启动: {url}")
        if not auth_mod.has_user():
            print("  ! 尚未创建登录账号，任何人都无法进入网站。"
                  "请先执行：python media_service.py --set-user")
        else:
            print(f"  登录账号: {', '.join(u['username'] for u in auth_mod.users())}")
    if args.host in ("0.0.0.0", ""):
        for ip in lan_addresses():
            entry = "/viewer.html" if Handler.AUTH_DISABLED else "/login.html"
            print(f"  局域网访问: http://{ip}:{args.port}{entry}")
    print("  /viewer.html    媒体浏览（默认首页"
          + ("" if Handler.AUTH_DISABLED else "，需登录") + "）")
    print("  /photo.html     沉浸看图（上下翻、缩放、组内缩略图）")
    print("  /archive.html   冷归档与还原")
    libs, active_id = ml.load_libraries()
    print("媒体库（可在网页中新增/切换）：")
    for lib in libs:
        mark = " *活跃" if lib["id"] == active_id else ""
        print(f"  - {lib['name']}: {lib['path']}{mark}")
    print("媒体浏览、沉浸看图、冷归档三页通过左侧栏互相切换。按 Ctrl+C 停止")

    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()