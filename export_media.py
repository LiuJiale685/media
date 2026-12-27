#!/usr/bin/env python3
"""导出 / 删除内核（方案 docs/plans/导出与删除方案.md §2.1）。

只依赖 media_store 与标准库，不 import media_service（避免循环导入）：

    标签树 → 目录映射    plan_tag_dirs
    导出计划             build_export_plan（只读库与磁盘）
    导出执行             run_export（cp 复制；mv 直接移动，成功后清理库内剩余内容）
    删除计划             build_delete_plan（SQL 聚合，不 stat 磁盘）

三条硬约束（方案 §1.1）：
  1. 一切以内容 sha256 为单位：同内容多条 path 是硬链接，必须整组处理；
  2. A 库只读：本模块不打开 A 库，也不写它；
  3. 导出目标目录不得位于库根 / media/ / .thumbs/ 之下，否则拒绝。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import media_store as ml

try:  # 保险箱（方案 §5.8）：库内是密文，导出到库外必须还原成明文
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover
    vault_runtime = None

TEXT_KIND = "text"
UNTAGGED_DIR_NAME = "未分类"   # 按选中内容导出时，无标签内容的兜底目录
PREVIEW_DETAIL_LIMIT = 200   # preview 明细上限（总量另算，避免大库把响应撑爆）


class ExportError(Exception):
    """参数/环境错误（目标目录非法、空间不足等），对应 HTTP 400。"""


class Cancelled(Exception):
    """调用方取消（cancel() 为真或 emit 返回 False）。已复制的文件保留不回滚。"""


def _ensure_row_factory(conn) -> None:
    """按连接类型设 Row（方案 §2.2）：sqlcipher 连接不能挂 sqlite3.Row（TypeError）。"""
    if vault_runtime is not None:
        vault_runtime.ensure_row_factory(conn)
    else:
        conn.row_factory = sqlite3.Row


# --------------------------------------------------------------------------- #
# 标签树 → 目录映射
# --------------------------------------------------------------------------- #
def plan_tag_dirs(tags) -> tuple[dict[str, str], list[str]]:
    """标签 → 目标相对目录（每段 sanitize，段间用 `/`）。

    返回 (映射, warnings)。casefold 相同的目录合并到第一次出现的那个，
    并在 warnings 里提示（Windows 上大小写不敏感，合并避免同名目录打架）。
    """
    dirs: dict[str, str] = {}
    warnings: list[str] = []
    owner: dict[str, str] = {}   # casefold 目录 → 首次占用它的标签
    for raw in tags or []:
        tag = ml.normalize_tag(raw)
        if not tag:
            continue
        rel = ml.TAG_SEP.join(ml.sanitize(seg) for seg in tag.split(ml.TAG_SEP))
        key = rel.casefold()
        if key in owner and owner[key] != tag:
            warnings.append(
                f"标签 {tag} 与 {owner[key]} 的目录名冲突（{rel}），已合并到同一目录")
            dirs[tag] = dirs[owner[key]]
            continue
        owner[key] = tag
        dirs[tag] = rel
    return dirs, warnings


def check_target(lib_root, target) -> str | None:
    """校验导出目标目录；合法返回 None，否则返回给用户看的错误文案。"""
    if not str(target or "").strip():
        return "请填写导出目标目录"
    try:
        t = Path(str(target)).expanduser().resolve()
        root = Path(lib_root).resolve()
    except (OSError, RuntimeError, ValueError):
        return "导出目标目录不合法"
    if t == root or root in t.parents:
        # 库根、media/、.thumbs/ 及其任何子目录都会让库索引与实物脱节
        return "导出目标不能位于媒体库目录内（会破坏库索引），请选择库外目录"
    if t.exists() and not t.is_dir():
        return "导出目标已存在但不是目录"
    return None


# --------------------------------------------------------------------------- #
# 导出计划
# --------------------------------------------------------------------------- #
def _unique_name(used: set[str], target: Path, rel_dir: str,
                 name: str, msg_id) -> str:
    """同名避让：原名 → `<stem>_<msg_id>` → `<stem>_2/_3...`。

    同时避开目标盘上已存在的文件与本计划内部重名（casefold 比较）。
    """
    stem = Path(name).stem or "file"
    suffix = Path(name).suffix[:20]
    candidates: list[str] = [name]
    if msg_id is not None:
        candidates.append(f"{stem}_{int(msg_id)}{suffix}")
    k = 2
    for cand in candidates:
        if f"{rel_dir}/{cand}".casefold() not in used \
                and not (target / rel_dir / cand).exists():
            used.add(f"{rel_dir}/{cand}".casefold())
            return cand
    while True:
        cand = f"{stem}_{k}{suffix}"
        if f"{rel_dir}/{cand}".casefold() not in used \
                and not (target / rel_dir / cand).exists():
            used.add(f"{rel_dir}/{cand}".casefold())
            return cand
        k += 1


def _like_prefix(tag: str) -> str:
    """`A/B` → LIKE 前缀模式 `A/B/%`（转义 % _ \\，配 ESCAPE '\\' 使用）。"""
    esc = (tag + ml.TAG_SEP).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return esc + "%"


def _branch_hits(hits: list[str], chosen: str) -> list[str]:
    """命中里与 chosen 不同分支的标签（祖先不算：A/B/C 天然带 A、A/B）。"""
    return [h for h in hits if h != chosen
            and not chosen.startswith(h + ml.TAG_SEP)]


def _best_tag(hits: list[str]) -> str:
    """多标签归属：命中最深的标签，同深度按字典序取首个。

    取最深是为了「同时选 A 与 A/B 时内容落在 A/B」，也让子树导出保留层级；
    同深度（如 A/B 与 A/C）按字典序裁决，并在 conflicts 里列明细。
    """
    return sorted(hits, key=lambda t: (-t.count(ml.TAG_SEP), t))[0]


def _untagged_dir(dirs: dict[str, str]) -> str:
    """无标签内容的兜底目录名：与已有标签目录重名时追加 _2/_3。"""
    used = {v.casefold() for v in dirs.values()}
    base = ml.sanitize(UNTAGGED_DIR_NAME) or "untagged"
    cand, k = base, 2
    while cand.casefold() in used:
        cand = f"{base}_{k}"
        k += 1
    return cand


def build_export_plan(conn, lib_root, tags, target, shas=None) -> dict:
    """构建导出计划（只读库与磁盘，供 preview 与 start 各自调用）。

    tags 与 shas 二选一：tags 按标签（含子标签）取内容，shas 严格按选中内容。
    shas 模式下目录仍按内容自身的标签层级落盘，无标签内容归入「未分类/」。

    entries: [{sha256, src_rel, dst_rel, tag, size, kind}]
    skipped: {untagged, conflict, cold, missing, text}
    totals : {contents, files, bytes, cold, untagged, conflict, missing}
    """
    lib_root = Path(lib_root)
    target = Path(target) if str(target or "").strip() else None
    _ensure_row_factory(conn)
    selected: list[str] = []
    for raw in tags or []:
        tag = ml.normalize_tag(raw)
        if tag and tag not in selected:
            selected.append(tag)
    wanted = [str(s or "").strip().lower() for s in (shas or [])]
    wanted = [s for s in dict.fromkeys(wanted) if s]
    if not selected and not wanted:
        raise ExportError("请至少选择一个标签或内容")
    if target is not None:
        err = check_target(lib_root, target)
        if err:
            raise ExportError(err)

    # 内容 → 命中的标签。file_tags 存了全祖先，选中 A 会同时命中 A/B、A/B/C；
    # 这里把子树里实际出现过的标签全部收进来，落盘时按最深标签保留层级。
    match: dict[str, list[str]] = {}
    if wanted:
        for sha in wanted:
            hits = match.setdefault(sha, [])
            for (hit,) in conn.execute(
                    "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", (sha,)):
                if hit and hit not in hits:
                    hits.append(hit)
        # 目录由内容自身的标签决定，无标签内容后面单独兜底
        dirs, warnings = plan_tag_dirs(sorted({h for hs in match.values() for h in hs}))
    else:
        for tag in selected:
            for sha, hit in conn.execute(
                    "SELECT DISTINCT t.sha256, t.tag FROM file_tags t "
                    "WHERE t.tag=? OR t.tag LIKE ? ESCAPE '\\'",
                    (tag, _like_prefix(tag))):
                hits = match.setdefault(sha, [])
                if hit not in hits:
                    hits.append(hit)
        # 子树标签一起建目录，保证 测试/壁纸/锁屏 这类深层路径能落盘
        subtree = sorted({hit for hits in match.values() for hit in hits} - set(selected))
        dirs, warnings = plan_tag_dirs(selected + subtree)

    untagged_dir = ""
    if wanted:
        if any(not hs for hs in match.values()):
            untagged_dir = _untagged_dir(dirs)
            dirs[""] = untagged_dir
            warnings.append(f"无标签内容归入 {untagged_dir}/")
        untagged = 0
    else:
        untagged = conn.execute(
            "SELECT COUNT(DISTINCT f.sha256) FROM files f WHERE NOT EXISTS("
            "SELECT 1 FROM file_tags t WHERE t.sha256=f.sha256)").fetchone()[0] or 0

    skipped = {"untagged": int(untagged), "conflict": 0, "cold": 0,
               "missing": 0, "text": 0}
    entries: list[dict] = []
    conflicts: list[dict] = []
    used: set[str] = set()
    tree_stat = {tag: {"contents": 0, "bytes": 0} for tag in dirs}

    for sha, hits in match.items():
        rows = conn.execute(
            "SELECT path, name, size, kind, msg_id, state FROM files "
            "WHERE sha256=? ORDER BY msg_id", (sha,)).fetchall()
        if not rows:
            continue
        chosen = _best_tag(hits) if hits else ""
        # 祖先命中（A/B/C 自带 A、A/B）不算冲突，只有跨分支才需要裁决
        rivals = _branch_hits(hits, chosen) if chosen else []
        if rivals:
            skipped["conflict"] += 1
            name = rows[0]["name"] or Path(rows[0]["path"]).name
            conflicts.append({"sha": sha, "name": name, "tags": sorted(hits),
                              "chosen": chosen})
        if (rows[0]["kind"] or "") == TEXT_KIND:
            skipped["text"] += 1
            continue
        local = [r for r in rows if (r["state"] or ml.FILE_STATE_LOCAL) == ml.FILE_STATE_LOCAL]
        src = next((r for r in local if (lib_root / r["path"]).is_file()), None)
        if src is None:
            skipped["cold" if not local else "missing"] += 1
            continue
        rel_dir = dirs[chosen] if chosen else untagged_dir
        if not rel_dir:
            skipped["untagged"] += 1
            continue
        name = ml.sanitize(Path(src["name"] or src["path"]).name)
        if target is not None:
            name = _unique_name(used, target, rel_dir, name, src["msg_id"])
        size = int(src["size"] or 0)
        tree_stat[chosen]["contents"] += 1
        tree_stat[chosen]["bytes"] += size
        entries.append({"sha256": sha, "src_rel": src["path"],
                        "dst_rel": f"{rel_dir}/{name}", "tag": chosen,
                        "size": size, "kind": src["kind"]})

    # 只列真正有内容的目录：子树里没内容的层级不建空目录，也不占预览
    tree = [{"tag": tag, "dir": dirs[tag],
             "contents": tree_stat[tag]["contents"],
             "bytes": tree_stat[tag]["bytes"]}
            for tag in sorted(dirs, key=lambda t: dirs[t].casefold())
            if tree_stat[tag]["contents"]]
    total_bytes = sum(e["size"] for e in entries)
    totals = {"contents": len(entries), "files": len(entries),
              "bytes": total_bytes, "cold": skipped["cold"],
              "untagged": skipped["untagged"], "conflict": skipped["conflict"],
              "missing": skipped["missing"]}
    if skipped["text"]:
        warnings.append(f"{skipped['text']} 条纯文本内容没有实体文件，已跳过")
    return {"conn": conn, "lib_root": str(lib_root),
            "target": str(target) if target is not None else "",
            "dirs": dirs, "tree": tree, "entries": entries, "skipped": skipped,
            "totals": totals, "conflicts": conflicts[:PREVIEW_DETAIL_LIMIT],
            "warnings": warnings}


# --------------------------------------------------------------------------- #
# 导出执行
# --------------------------------------------------------------------------- #
def _move_file(src: Path, dst: Path) -> None:
    """同卷直接 rename（零拷贝、原子，保留 inode/mtime）；跨卷回退 copy2 + unlink。

    加密库（方案 §5.8）：源是密文时不能整文件搬出去，必须解密落盘为明文。
    """
    if vault_runtime is not None and vault_runtime.is_vault_file(src):
        mtime = src.stat().st_mtime
        vault_runtime.copy_plain_to(src, dst)
        os.utime(dst, (mtime, mtime))
        src.unlink()
        return
    try:
        os.replace(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))


def _needs_copy_bytes(entries: list[dict], lib_root: Path, target: Path) -> int:
    """跨卷条目才需要复制落盘，同卷 rename 不占新空间。"""
    try:
        target_dev = target.stat().st_dev
    except OSError:
        return sum(int(e.get("size") or 0) for e in entries)
    need = 0
    for entry in entries:
        src = lib_root / entry["src_rel"]
        if vault_runtime is not None and vault_runtime.is_vault_file(src):
            # 密文即使同卷也不能 rename：导出必须解密成明文，等于要占一份新空间
            need += int(entry.get("size") or 0)
            continue
        try:
            same_vol = src.stat().st_dev == target_dev
        except OSError:
            same_vol = False
        if not same_vol:
            need += int(entry.get("size") or 0)
    return need


def run_export(plan: dict, *, mode: str = "cp", target=None,
               delete_source: bool = False, emit=None, cancel=None) -> dict:
    """执行导出。

    mode='cp'：只复制。mode='mv'：直接移动（同卷 os.replace，跨卷 copy2+unlink），
    移动成功的按内容 sha 清理库内剩余硬链接与缩略图；失败条目原样留库。
    emit(name, payload) 返回 False 或 cancel() 为真时抛 Cancelled，已移动文件保留。
    """
    mode = (mode or "cp").strip().lower()
    if mode not in ("cp", "mv"):
        raise ExportError("导出方式只能是 cp 或 mv")
    lib_root = Path(plan["lib_root"])
    target = Path(target or plan["target"])
    err = check_target(lib_root, target)
    if err:
        raise ExportError(err)

    entries = plan.get("entries") or []
    total = len(entries)
    total_bytes = sum(int(e.get("size") or 0) for e in entries)
    move = mode == "mv" and bool(delete_source)
    if move:
        ml.require_send2trash()   # 清理剩余硬链接/缩略图要用；缺失则零动作报错

    def _emit(name: str, payload: dict) -> None:
        if emit is not None and emit(name, payload) is False:
            raise Cancelled("已取消")

    def _check_cancel() -> None:
        if cancel is not None and cancel():
            raise Cancelled("已取消")

    target.mkdir(parents=True, exist_ok=True)
    need_bytes = _needs_copy_bytes(entries, lib_root, target) if move else total_bytes
    free = shutil.disk_usage(target).free
    if need_bytes and free < need_bytes:
        raise ExportError(
            f"目标盘可用空间不足：需要 {need_bytes} 字节，可用 {free} 字节")
    _emit("plan", {"total": total, "bytes": total_bytes, "target": str(target),
                   "mode": mode})

    moved: list[dict] = []
    failed: list[dict] = []
    for idx, entry in enumerate(entries, 1):
        _check_cancel()
        src = lib_root / entry["src_rel"]
        dst = target / entry["dst_rel"]
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if move:
                _move_file(src, dst)
            elif vault_runtime is not None and vault_runtime.is_vault_file(src):
                # cp + 加密源：解密写到目标，源保留
                mtime = src.stat().st_mtime
                vault_runtime.copy_plain_to(src, dst)
                os.utime(dst, (mtime, mtime))
            else:
                shutil.copy2(src, dst)
        except OSError as exc:
            failed.append({"sha256": entry["sha256"], "src": entry["src_rel"],
                           "dst": entry["dst_rel"], "error": str(exc)})
            _emit("copy", {"done": idx, "total": total, "failed": len(failed),
                           "name": Path(entry["dst_rel"]).name})
            continue
        moved.append(entry)
        _emit("copy", {"done": idx, "total": total, "failed": len(failed),
                       "name": Path(entry["dst_rel"]).name})

    verified = moved if move else []
    purge = {"removed_paths": 0, "removed_thumbs": 0, "shas": [], "freed": 0,
             "failed": []}
    if move and moved:
        _emit("purge", {"total": len(moved)})
        purge = ml.purge_contents(
            plan["conn"], lib_root, [e["sha256"] for e in moved], permanent=False)
        # 移走的 path 已不在库内，purge 统计不到它，这里补上
        purge["freed"] = int(purge.get("freed") or 0) + sum(
            int(e.get("size") or 0) for e in moved)

    return {"exported": len(moved), "verified": len(verified), "purged": purge,
            "skipped": plan.get("skipped") or {}, "failed": failed,
            "bytes": sum(int(e.get("size") or 0) for e in moved),
            "target": str(target), "mode": mode}


# --------------------------------------------------------------------------- #
# 删除计划（SQL 聚合，不 stat 磁盘）
# --------------------------------------------------------------------------- #
def _tag_content_shas(conn, tag: str) -> set[str]:
    """某个标签及其全部子标签下的内容 sha（file_tags 存全祖先，LIKE 一次即可）。"""
    rows = conn.execute(
        "SELECT DISTINCT sha256 FROM file_tags WHERE tag=? OR tag LIKE ?",
        (tag, f"{tag}/%"))
    return {r[0] for r in rows if r[0]}


def build_delete_plan(conn, lib_root, *, items=None, tags=None,
                      include_cold: bool = False) -> dict:
    """删除计划：按内容 sha 聚合全部硬链接 path。

    items: [{sha256, path}]（单选/多选）；tags: [...]（按标签，含子标签）。
    include_cold=False 时冷归档内容只列出不删除。
    返回 {shas, groups, cold_items, totals:{contents,paths,bytes,cold,text}}。
    """
    lib_root = Path(lib_root)
    _ensure_row_factory(conn)
    shas: set[str] = set()
    for item in items or []:
        sha = str((item or {}).get("sha256") or "").strip().lower()
        if sha:
            shas.add(sha)
    for raw in tags or []:
        tag = ml.normalize_tag(raw)
        if tag:
            shas |= _tag_content_shas(conn, tag)
    if not shas:
        raise ExportError("没有匹配到要删除的内容")

    groups: list[dict] = []
    cold_items: list[dict] = []
    deferred: list[str] = []      # 冷归档未确认 → 本次不删
    totals_paths = 0
    totals_bytes = 0
    text_count = 0
    cold_count = 0
    for sha in shas:
        rows = conn.execute(
            "SELECT path, name, size, kind, state, msg_id FROM files "
            "WHERE sha256=? ORDER BY msg_id", (sha,)).fetchall()
        if not rows:
            continue
        name = rows[0]["name"] or Path(rows[0]["path"]).name
        local_paths = [r["path"] for r in rows
                       if (r["state"] or ml.FILE_STATE_LOCAL) == ml.FILE_STATE_LOCAL
                       and (lib_root / r["path"]).is_file()]
        is_text = (rows[0]["kind"] or "") == TEXT_KIND
        if not local_paths and not is_text:
            cold_count += 1
            if not include_cold:
                deferred.append(sha)
            cold_items.append({"sha": sha, "name": name,
                               "paths": [r["path"] for r in rows],
                               "size": int(rows[0]["size"] or 0)})
            if not include_cold:
                continue
        if is_text:
            text_count += 1
        totals_paths += len(local_paths)
        totals_bytes += sum(int(r["size"] or 0) for r in rows
                            if r["path"] in set(local_paths))
        groups.append({"sha": sha, "name": name, "paths": [r["path"] for r in rows],
                       "local_paths": local_paths, "kind": rows[0]["kind"]})

    return {"shas": [g["sha"] for g in groups],
            "groups": groups[:PREVIEW_DETAIL_LIMIT],
            "cold_items": cold_items[:PREVIEW_DETAIL_LIMIT],
            "deferred": deferred,
            "totals": {"contents": len(groups), "paths": totals_paths,
                       "bytes": totals_bytes, "cold": cold_count,
                       "text": text_count}}
