"""媒体库迁移合并工具：把一个媒体库（下载目录）迁移/合并进另一个媒体库。

用法：
    python migrate_library.py <源库> <目标库> [选项]

源库/目标库可以是库目录路径，也可以是 config.json 里注册的库 id。

行为：
  - 复制 media 文件到目标库；同 sha256 的内容只复制一份，其余路径在目标库内建硬链接
    （目标库已有同 sha256 内容时直接链接，不重复复制）。
  - 目标已有相同 path：内容相同则跳过，不同则源文件加 __migN 后缀避免覆盖。
  - 合并 index.sqlite（files / file_tags / deleted_messages / tag_versions），
    同 sha256 的标签取并集并回写 files.tags。
  - 合并 messages.jsonl（按消息 id，目标已有记录优先保留）。
  - 合并 raw_messages.jsonl.gz 原始消息快照（按消息 id，目标已有记录优先）。
  - 复制 .thumbs 缩略图（同名跳过）。
  - 源库中未登记进 DB 的孤儿文件：复制到目标 media/ 但不入库，报告中列出。
  - 默认迁移（move）语义：全部校验通过后删除源库已迁移文件，源 DB/jsonl 改名为
    *.migrated.bak 留作回滚备份；--copy 则源库完全不动。
  - 默认更新 config.json：目标未注册则注册，移除源库注册，活跃库若是源则切到目标。

选项：
    --copy         只复制合并，不删除源库任何内容
    --preview      只打印迁移计划，不执行
    --verify-hash  复制后复算 sha256 校验（默认只校验文件大小）
    --no-config    不修改 config.json

注意：执行前必须关闭 server.py 与一切正在使用这两个库的进程。

适用范围与后续演进：
  - 本工具是长期通用工具，非一次性脚本：全部逻辑由 DB 相对路径驱动，
    与 media 目录是否分桶（media/YYYY/MM/）无关，规范库之间同样适用。
  - 异构 schema 兼容：只插源库已有的列，源缺的列用目标表 DEFAULT。
  - 冷文件（state=cold/restoring）暂不支持迁移，检测到即报错退出；
    冷归档功能落地后需扩展：archives 表合并 + 冷文件 DB 行随包迁移。
"""

import argparse
import gzip
import json
import os
import shutil
import sqlite3
import sys
import time
import uuid
from pathlib import Path

from media_store import (load_media_config, save_media_config, open_a_db, open_b_db,
                         sha256_file)

try:  # 加密保险箱（方案 §5.2 / §5.8）：库迁移必须按明文语义搬运
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover - 未装 vault 依赖时退回纯明文库行为
    vault_runtime = None

TEXT_PREFIX = "@text/"


def _plain_size(path: Path) -> int:
    """明文大小（加密文件读头）。进度统计与重入判断都用它。"""
    if vault_runtime is not None:
        return vault_runtime.plain_size(path)
    return path.stat().st_size


def _plain_sha(path: Path) -> str:
    """明文 sha256（加密文件先解密再算，绝不对密文求哈希）。"""
    if vault_runtime is not None:
        return vault_runtime.sha256_plain_file(path)
    return sha256_file(path)


def log(msg: str) -> None:
    print(msg, flush=True)


def resolve_library(arg: str, cfg: dict) -> tuple[str | None, Path]:
    """按库 id 或路径解析；返回 (库 id 或 None, 库路径)。"""
    for lib in cfg.get("libraries") or []:
        if lib.get("id") == arg:
            return lib["id"], Path(lib["path"]).expanduser().resolve()
    p = Path(arg).expanduser().resolve()
    for lib in cfg.get("libraries") or []:
        if Path(lib["path"]).expanduser().resolve() == p:
            return lib["id"], p
    return None, p


def read_rows(conn: sqlite3.Connection, table: str) -> list[dict]:
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    if not cols:
        return []
    return [dict(zip(cols, row)) for row in conn.execute(f"SELECT * FROM {table}")]


def unique_path(rel: str, taken: set[str]) -> str:
    """path 冲突时加 __migN 后缀，直到不冲突。"""
    if rel not in taken:
        return rel
    p = Path(rel)
    for i in range(1, 1000):
        cand = str(p.with_name(f"{p.stem}__mig{i}{p.suffix}"))
        if cand not in taken:
            return cand
    raise RuntimeError(f"无法为 {rel} 找到不冲突的路径")


class Plan:
    def __init__(self) -> None:
        self.copies: list[tuple[str, str]] = []      # (源 rel, 目标 rel) 主文件复制
        self.links: list[tuple[str, str]] = []       # (目标库内已有 rel, 新 rel) 硬链接
        self.skipped: list[str] = []                 # 目标已有同 path 同内容
        self.renamed: list[tuple[str, str]] = []     # path 冲突重命名
        self.text_rows: list[dict] = []
        self.db_rows: list[dict] = []                # 最终要写入目标 files 的行（path 已调整）
        self.orphans: list[str] = []                 # 源孤儿文件 rel
        self.src_paths: list[str] = []               # 所有已迁移的源文件 rel（清理用）
        self.copy_bytes = 0


def build_plan(src: Path, dst: Path, sconn, dconn) -> Plan:
    plan = Plan()
    src_rows = [r for r in read_rows(sconn, "files")]
    # 冷文件防护：已归档（state=cold/restoring）的文件本地没有数据，
    # 不能直接按缺失跳过——需先还原，或等工具支持 archives 迁移后再合并。
    cold = [r["path"] for r in src_rows if (r.get("state") or "local") != "local"]
    if cold:
        raise ValueError(
            f"源库含 {len(cold)} 个已归档冷文件（如 {cold[0]}），"
            "当前版本仅支持热数据迁移。请先在源库还原这些文件，再执行迁移。")
    dst_rows = read_rows(dconn, "files")
    dst_by_path = {r["path"]: r for r in dst_rows}
    dst_by_sha: dict[str, str] = {}
    for r in dst_rows:
        if r["sha256"] and not r["path"].startswith(TEXT_PREFIX):
            dst_by_sha.setdefault(r["sha256"], r["path"])

    taken = set(dst_by_path)
    # 本批次内按 sha256 归组：组内只复制 msg_id 最小的一份，其余建硬链接
    batch_main: dict[str, str] = {}  # sha256 -> 目标 rel（本批复制的主文件）
    file_rows = [r for r in src_rows if not r["path"].startswith(TEXT_PREFIX)]
    file_rows.sort(key=lambda r: ((r.get("msg_id") or 0), r["path"]))
    plan.text_rows = [r for r in src_rows if r["path"].startswith(TEXT_PREFIX)]

    for row in file_rows:
        rel, sha = row["path"], row["sha256"]
        src_file = src / rel
        if not src_file.is_file():
            log(f"  [警告] 源文件缺失，跳过：{rel}")
            continue
        new_rel = rel
        if rel in dst_by_path:
            if dst_by_path[rel]["sha256"] == sha:
                plan.skipped.append(rel)
                plan.src_paths.append(rel)
                continue
            new_rel = unique_path(rel, taken | set(batch_main.values()))
            plan.renamed.append((rel, new_rel))
        taken.add(new_rel)
        plan.src_paths.append(rel)
        out_row = dict(row)
        out_row["path"] = new_rel
        plan.db_rows.append(out_row)

        if sha in dst_by_sha:  # 目标库已有同内容，直接硬链接
            plan.links.append((dst_by_sha[sha], new_rel))
        elif sha in batch_main:  # 本批已复制同内容主文件
            plan.links.append((batch_main[sha], new_rel))
        else:
            batch_main[sha] = new_rel
            plan.copies.append((rel, new_rel))
            plan.copy_bytes += _plain_size(src_file)

    plan.db_rows.extend(plan.text_rows)

    # 源孤儿文件（磁盘有、DB 无）
    db_paths = {r["path"] for r in file_rows}
    media = src / "media"
    if media.is_dir():
        for p in sorted(media.rglob("*")):
            if p.is_file():
                rel = str(p.relative_to(src))
                if rel not in db_paths:
                    plan.orphans.append(rel)
    return plan


def copy_file(src: Path, dst: Path, verify_hash: str | None = None) -> None:
    """按明文语义复制：源加密则解密，目标加密则重新加密（方案 §5.8）。

    不走 shutil.copy2 —— 那会把密文当字节流搬进明文库（静默污染），
    或在两个加密库之间做密文比对导致 sha256 校验必然失败。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_size, dst_size = _plain_size(src), (_plain_size(dst) if dst.exists() else -1)
    if dst.exists() and dst_size == src_size:
        return  # 重入：已复制过且明文大小一致
    if vault_runtime is not None:
        vault_runtime.copy_file(src, dst)
    else:
        shutil.copy2(src, dst)
    if _plain_size(dst) != src_size:
        raise RuntimeError(f"复制校验失败（大小不符）：{dst}")
    if verify_hash and _plain_sha(dst) != verify_hash:
        raise RuntimeError(f"复制校验失败（sha256 不符）：{dst}")


def make_link(target: Path, existing: Path) -> None:
    """把 target 建成 existing 的硬链接；target 已存在时先比 inode。

    加密库内硬链接直接把密文 inode 链过去（同一把密钥，无需重加密）；
    跨加密/明文库边界时硬链接无意义，退化为 copy_file 的明文语义复制。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        try:
            if target.stat().st_ino == existing.stat().st_ino:
                return  # 已是同一份数据
        except OSError:
            pass
        target.unlink()
    if vault_runtime is not None:
        sealed_target = (vault_runtime.root_of(target) is not None
                         and not vault_runtime.is_exempt(target))
        sealed_existing = vault_runtime.is_vault_file(existing)
        if sealed_target != sealed_existing:
            copy_file(existing, target)   # 跨边界：本质是格式转换，不能硬链接
            return
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex[:6]}.link")
    try:
        os.link(existing, tmp)
        tmp.replace(target)
    except OSError:
        tmp.unlink(missing_ok=True)
        copy_file(existing, target)  # 非 NTFS 等不支持硬链接时退化为副本


def merge_db(a_conn, b_conn, plan: Plan, sconn) -> None:
    """把源库合并进目标的 A/B 双库。

    身份列 → A 库（index.sqlite）；业务列与业务表（file_tags / tag_versions /
    tag_aliases / files.tags）→ B 库（media.sqlite）；deleted_messages 两端同表，
    写入 A（下载人口径）。业务表在源库缺失时跳过（源已是 A-only 拆分库）。
    """
    src_cols = {r[1] for r in sconn.execute("PRAGMA table_info(files)")}
    # 身份行同时写入 A、B 两库：B 库需要同 sha 的行来承载标签并集
    for conn in (a_conn, b_conn):
        dst_cols = [r[1] for r in conn.execute("PRAGMA table_info(files)")]
        cols = [c for c in dst_cols if c in src_cols]
        ph = ",".join("?" * len(cols))
        for row in plan.db_rows:
            conn.execute(f"INSERT OR REPLACE INTO files({','.join(cols)}) VALUES({ph})",
                         [row.get(c) for c in cols])

    affected_sha: set[str] = {r["sha256"] for r in plan.db_rows if r.get("sha256")}
    src_tables = {r[0] for r in sconn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "file_tags" in src_tables:
        for (sha, tag) in sconn.execute("SELECT sha256, tag FROM file_tags"):
            b_conn.execute("INSERT OR IGNORE INTO file_tags(sha256, tag) VALUES(?,?)", (sha, tag))
            affected_sha.add(sha)
    # 同 sha256 的所有 path 行同步成并集标签（与 index_file 的约定一致）
    for sha in affected_sha:
        tags = [r[0] for r in b_conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", (sha,))]
        b_conn.execute("UPDATE files SET tags=? WHERE sha256=?", (",".join(tags), sha))
    for row in read_rows(sconn, "deleted_messages"):
        a_conn.execute("INSERT OR IGNORE INTO deleted_messages(msg_id, deleted_at) VALUES(?,?)",
                       (row.get("msg_id"), row.get("deleted_at")))
    if "tag_versions" in src_tables:
        for row in read_rows(sconn, "tag_versions"):
            b_conn.execute(
                "INSERT INTO tag_versions(created_at, action, added, removed, changes, affected)"
                " VALUES(?,?,?,?,?,?)",
                (row.get("created_at"), row.get("action"), row.get("added"),
                 row.get("removed"), row.get("changes"), row.get("affected")))
    # 标签别名（迁级/删父级后的 src→target）：跨库合并时一并搬运，src 冲突以目标库为准
    if "tag_aliases" in src_tables:
        for row in read_rows(sconn, "tag_aliases"):
            b_conn.execute(
                "INSERT OR IGNORE INTO tag_aliases(src, target, created_at) VALUES(?,?,?)",
                (row.get("src"), row.get("target"), row.get("created_at")))


def merge_jsonl(src: Path, dst: Path) -> int:
    """messages.jsonl 按 id 合并，目标已有记录优先。返回新增条数。"""
    def load(p: Path) -> dict:
        out = {}
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    try:
                        rec = json.loads(line)
                        out[rec["id"]] = rec
                    except (json.JSONDecodeError, KeyError):
                        continue
        return out
    srecs, drecs = load(src / "messages.jsonl"), load(dst / "messages.jsonl")
    added = 0
    for mid, rec in srecs.items():
        if mid not in drecs:
            drecs[mid] = rec
            added += 1
    with (dst / "messages.jsonl").open("w", encoding="utf-8") as fh:
        for mid in sorted(drecs):
            fh.write(json.dumps(drecs[mid], ensure_ascii=False) + "\n")
    return added


def merge_raw_snapshots(src: Path, dst: Path) -> int:
    """raw_messages.jsonl.gz 按消息 id 合并，目标已有记录优先。返回新增条数。

    快照文件可能很大，采用流式处理：先只读目标库的 id 集合，再把源库独有的行
    追加到目标 gzip（gzip 支持多成员追加）。重复运行最多产生重复行，
    读取侧按 id 取最后一条即可。
    """
    src_path, dst_path = src / "raw_messages.jsonl.gz", dst / "raw_messages.jsonl.gz"
    if not src_path.is_file():
        return 0

    known: set[int] = set()
    if dst_path.is_file():
        with gzip.open(dst_path, "rt", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    known.add(int(json.loads(line)["id"]))
                except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                    continue

    added = 0
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(src_path, "rt", encoding="utf-8") as fh, \
            gzip.open(dst_path, "at", encoding="utf-8") as out:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                mid = int(json.loads(line)["id"])
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
            if mid in known:
                continue
            known.add(mid)
            out.write(line + "\n")
            added += 1
    return added


def prune_empty_dirs(root: Path) -> int:
    """自底向上删除空目录（不含 root 本身），返回删除数量。

    分桶后源库迁移完会留下 media/YYYY/MM/ 空目录树，这里一并清理。
    """
    if not root.is_dir():
        return 0
    removed = 0
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if not path.is_dir():
            continue
        try:
            path.rmdir()
            removed += 1
        except OSError:
            pass  # 目录非空或正被占用，保留
    return removed


def update_config(cfg: dict, src_id: str | None, dst_id: str | None, dst: Path) -> None:
    libs = list(cfg.get("libraries") or [])
    if dst_id is None:  # 目标未注册，登记新库
        dst_id = uuid.uuid4().hex[:8]
        libs.append({"id": dst_id, "name": dst.name or str(dst), "path": str(dst)})
    libs = [l for l in libs if l.get("id") != src_id]
    cfg["libraries"] = libs
    changed_active = False
    if cfg.get("active_library") == src_id or not any(
            l["id"] == cfg.get("active_library") for l in libs):
        cfg["active_library"] = dst_id
        changed_active = True
    save_media_config(cfg)
    log("libraries.json 已更新：" + ("活跃库切换为目标库" if changed_active else "活跃库保持不变")
        + f"（目标库 id={dst_id}）")


def plan_summary(plan: Plan) -> dict:
    """迁移计划摘要（Web 预览与 CLI 共用）。"""
    return {
        "copies": len(plan.copies),
        "copy_bytes": plan.copy_bytes,
        "links": len(plan.links),
        "skipped": len(plan.skipped),
        "renamed": [{"from": a, "to": b} for a, b in plan.renamed],
        "text_rows": len(plan.text_rows),
        "db_rows": len(plan.db_rows),
        "orphans": list(plan.orphans),
    }


def run_migration(source: str, target: str, *, copy: bool = False, preview: bool = False,
                  verify_hash: bool = False, update_cfg: bool = True,
                  log_cb=None) -> dict:
    """执行（或预览）库迁移合并；CLI 与 Web 服务共用的入口。

    返回 {"plan": 计划摘要, "jsonl_added": int, "raw_added": int,
    "thumbs_added": int, "preview": bool}。
    preview=True 时只计算并返回计划，不做任何复制/写入（目标库 schema 初始化除外）。
    """
    global log
    if log_cb:
        log = log_cb
    cfg = load_media_config()
    src_id, src = resolve_library(source, cfg)
    dst_id, dst = resolve_library(target, cfg)
    if src == dst:
        raise ValueError("源库与目标库相同")
    if not (src / "index.sqlite").is_file():
        raise ValueError(f"源库不存在或缺少 index.sqlite：{src}")
    log(f"源库：{src}（id={src_id}）")
    log(f"目标库：{dst}（id={dst_id}）")
    dst.mkdir(parents=True, exist_ok=True)

    sconn = sqlite3.connect(f"file:{src / 'index.sqlite'}?mode=ro", uri=True)
    # 目标拆成 A（index.sqlite：身份列）/ B（media.sqlite：业务列与业务表）
    a_conn = open_a_db(dst / "index.sqlite")  # 不存在则按 A schema 创建
    b_conn = open_b_db(dst / "media.sqlite")  # 不存在则按 B schema 创建
    plan = build_plan(src, dst, sconn, a_conn)
    summary = plan_summary(plan)

    log("\n===== 迁移计划 =====")
    log(f"复制主文件：{summary['copies']} 个，{plan.copy_bytes / 1048576 / 1024:.2f} GB")
    log(f"硬链接（同内容去重）：{summary['links']} 个")
    log(f"跳过（目标已有）：{summary['skipped']} 个")
    log(f"path 冲突重命名：{len(summary['renamed'])} 个")
    for item in summary["renamed"][:10]:
        log(f"    {item['from']} -> {item['to']}")
    log(f"文本消息行：{summary['text_rows']}")
    log(f"files 入库总行数：{summary['db_rows']}")
    log(f"孤儿文件（复制但不入库）：{len(plan.orphans)} 个")
    for rel in plan.orphans:
        log(f"    {rel}")
    result = {"plan": summary, "jsonl_added": 0, "raw_added": 0,
              "thumbs_added": 0, "preview": preview}
    if preview:
        log("\n--preview：未执行任何操作")
        a_conn.close()
        b_conn.close()
        sconn.close()
        return result

    # ---- 1. 复制主文件（带进度与校验）----
    log("\n[1/6] 复制媒体文件 ...")
    t0 = time.time()
    done_bytes = 0
    sha_by_rel = {r["path"]: r["sha256"] for r in plan.db_rows}
    for i, (srel, drel) in enumerate(plan.copies, 1):
        copy_file(src / srel, dst / drel,
                  verify_hash=sha_by_rel.get(drel) if verify_hash else None)
        done_bytes += _plain_size(dst / drel)
        if i % 20 == 0 or i == len(plan.copies):
            pct = done_bytes / plan.copy_bytes * 100 if plan.copy_bytes else 100
            log(f"    {i}/{len(plan.copies)} 个，{done_bytes/1048576/1024:.2f} GB"
                f"（{pct:.0f}%），耗时 {time.time()-t0:.0f}s")

    # ---- 2. 硬链接 ----
    log("[2/6] 建立硬链接 ...")
    for existing_rel, new_rel in plan.links:
        make_link(dst / new_rel, dst / existing_rel)

    # ---- 3. 孤儿文件 ----
    for rel in plan.orphans:
        target_rel = unique_path(rel, {r["path"] for r in plan.db_rows})
        copy_file(src / rel, dst / target_rel)
        log(f"    孤儿文件已复制（未入库）：{rel}")

    # ---- 4. 缩略图 ----
    log("[3/6] 复制缩略图 ...")
    thumbs = src / ".thumbs"
    n_thumb = 0
    if thumbs.is_dir():
        for p in thumbs.rglob("*"):
            if p.is_file():
                rel = p.relative_to(src)
                tp = dst / rel
                if not tp.exists():
                    tp.parent.mkdir(parents=True, exist_ok=True)
                    # 缩略图同样按明文语义搬运（加密库的缩略图也是密文）
                    if vault_runtime is not None:
                        vault_runtime.copy_file(p, tp)
                    else:
                        shutil.copy2(p, tp)
                    n_thumb += 1
    log(f"    新增缩略图 {n_thumb} 个")
    result["thumbs_added"] = n_thumb

    # ---- 5. 合并 DB + jsonl ----
    log("[4/6] 合并 index.sqlite / media.sqlite ...")
    merge_db(a_conn, b_conn, plan, sconn)
    a_conn.commit()
    b_conn.commit()
    log("[5/6] 合并 messages.jsonl ...")
    added = merge_jsonl(src, dst)
    log(f"    新增消息记录 {added} 条")
    result["jsonl_added"] = added
    raw_added = merge_raw_snapshots(src, dst)
    log(f"    新增原始消息快照 {raw_added} 条")
    result["raw_added"] = raw_added

    # 源清理前关闭所有 DB 连接，避免自锁导致 rename 失败（WinError 32）
    a_conn.close()
    b_conn.close()
    sconn.close()

    # ---- 6. config + 源清理 ----
    if update_cfg:
        update_config(cfg, src_id, dst_id, dst)

    if not copy:
        log("[6/6] 清理源库（DB/jsonl 保留为 .migrated.bak）...")
        for rel in plan.src_paths:
            (src / rel).unlink(missing_ok=True)
        for rel in plan.orphans:
            (src / rel).unlink(missing_ok=True)
        if thumbs.is_dir():
            for p in sorted(thumbs.rglob("*"), reverse=True):
                if p.is_file():
                    p.unlink(missing_ok=True)
        for name in ("index.sqlite", "messages.jsonl"):
            sp = src / name
            if sp.exists():
                sp.rename(src / f"{name}.migrated.bak")
        for wal in ("index.sqlite-wal", "index.sqlite-shm"):
            (src / wal).unlink(missing_ok=True)
        removed = prune_empty_dirs(src / "media")
        log(f"    源库已清空，清理空目录 {removed} 个"
            "（viewer.html 等遗留文件未动，可手动删除）")
    else:
        log("[6/6] --copy 模式，源库保持原样")

    log("\n迁移完成。")
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description="媒体库迁移合并工具")
    ap.add_argument("source")
    ap.add_argument("target")
    ap.add_argument("--copy", action="store_true", help="只复制合并，源库不动")
    ap.add_argument("--preview", action="store_true", help="只打印计划")
    ap.add_argument("--verify-hash", action="store_true", help="复制后复算 sha256 校验")
    ap.add_argument("--no-config", action="store_true", help="不改 config.json")
    args = ap.parse_args()
    try:
        run_migration(args.source, args.target, copy=args.copy, preview=args.preview,
                      verify_hash=args.verify_hash, update_cfg=not args.no_config)
    except ValueError as exc:
        raise SystemExit(str(exc))


if __name__ == "__main__":
    main()
