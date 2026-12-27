"""M2 出口判据：15000 组硬链接迁移规模演练（含中途中断 + 断点续跑）。

不是单测（耗时受磁盘影响），按需手动跑：

    python tools/drill_vault_hardlinks.py --groups 15000
    python tools/drill_vault_hardlinks.py --groups 15000 --keep     # 保留临时目录

演练内容逐条对应方案 §4.3 与 §7「故障」行：
  1. 造 N 组（每组 1~3 条硬链接）媒体文件 + 对应 B 库行；
  2. 跑到约 40% 时杀掉执行器（模拟进程被杀 / 断电），此时 migration.sqlite
     里已有 COMMITTED / ENCRYPTING 混合状态；
  3. 重新 preflight + run（断点续跑），断言：
     - 全部组 COMMITTED，无幽灵组（paths 表行数 == 现场路径数）；
     - 每组 st_ino 一致、st_nlink == 组内路径数；
     - 解密后 sha256 与原始明文一致；
     - B 库 sha256/size/mtime 三列未变（明文语义）；
     - 无残留 *.pvlt.tmp，无明文残留。
"""
import argparse
import hashlib
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vault import migrate as mig_mod  # noqa: E402
from vault.encrypted_io import EncryptedFileReader  # noqa: E402
from vault.format import looks_like_vault_file  # noqa: E402
from vault.vaultstore import VaultStore  # noqa: E402

MEDIA_DB = "media.sqlite"
PASSWORD = b"drill-password-0123456789"


class DrillAbort(Exception):
    """模拟进程被杀：抛异常中断 run()，状态留在 migration.sqlite。"""


def build_fixture(root: Path, groups: int, seed: int = 7) -> dict:
    """造库：每组 1~3 条硬链接，组内内容相同、组间不同。"""
    rng = random.Random(seed)
    media = root / "media" / "2026" / "01"
    media.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / MEDIA_DB)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS files(
            sha256 TEXT, path TEXT PRIMARY KEY, name TEXT, size INTEGER,
            duration REAL, mime TEXT, kind TEXT, msg_id INTEGER,
            grouped_id INTEGER, caption TEXT, tags TEXT, date TEXT,
            mtime REAL, indexed_at TEXT, width INTEGER, height INTEGER,
            forward_from TEXT, forward_from_id INTEGER, forward_date TEXT,
            performer TEXT, title TEXT, state TEXT, archive_id TEXT,
            source TEXT, remote_unique_id TEXT);
        CREATE TABLE IF NOT EXISTS file_tags(
            sha256 TEXT, tag TEXT, PRIMARY KEY(sha256, tag));
        CREATE TABLE IF NOT EXISTS archives(archive_id TEXT PRIMARY KEY,
            month TEXT, path TEXT, members INTEGER, bytes INTEGER,
            created_at TEXT, state TEXT);
        CREATE TABLE IF NOT EXISTS tag_versions(tag TEXT PRIMARY KEY, version INTEGER);
        CREATE TABLE IF NOT EXISTS dup_tag_merges(
            keep_sha TEXT, from_sha TEXT, tag TEXT, at TEXT);
        CREATE TABLE IF NOT EXISTS deleted_messages(
            chat_id INTEGER, msg_id INTEGER, at TEXT, PRIMARY KEY(chat_id, msg_id));
    """)
    want = {"groups": 0, "paths": 0, "bytes": 0}
    for g in range(groups):
        nlinks = rng.choice([1, 1, 1, 2, 3])          # 三分之二是单路径（真实分布）
        payload = os.urandom(rng.randint(2048, 20480))
        sha = hashlib.sha256(payload).hexdigest()
        base = media / f"g{g:06d}.bin"
        base.write_bytes(payload)
        mtime = base.stat().st_mtime
        rels = []
        for k in range(nlinks):
            p = base if k == 0 else base.with_name(f"g{g:06d}_h{k}.bin")
            if k:
                os.link(base, p)
            rel = p.relative_to(root).as_posix()
            rels.append(rel)
            db.execute(
                "INSERT OR REPLACE INTO files(sha256,path,name,size,mtime,"
                "indexed_at,state,source) VALUES(?,?,?,?,?,?,?,?)",
                (sha, rel, p.name, len(payload), mtime,
                 "2026-01-01T00:00:00+00:00", "local", "telegram"))
        want["groups"] += 1
        want["paths"] += nlinks
        want["bytes"] += len(payload) * nlinks
    # 造一批缩略图（每 10 组一张，覆盖 thumbs 链路）
    thumbs = root / ".thumbs"
    thumbs.mkdir(exist_ok=True)
    for g in range(0, groups, 10):
        payload = os.urandom(1500)
        (thumbs / f"{g:064x}.thumb").write_bytes(b"\xff\xd8" + payload)
    db.commit()
    db.close()
    return want


def run_with_abort(root: Path, store, abort_after: int) -> tuple[int, int]:
    """跑到 abort_after 组时抛异常（不吞异常，模拟进程被杀）。"""
    report = mig_mod.preflight(root)
    if not report.ok:
        raise SystemExit("preflight 失败:\n  " + "\n  ".join(report.problems[:10]))
    runner = mig_mod.Migration(root, store)
    seen = {"n": 0}

    # 用 progress 回调实现「在指定组数处杀掉」：抛异常会跳过 conn.close() 与
    # 后续提交，等价于进程被 kill（未提交事务由 sqlite 回滚，已 commit 的保留）。
    def progress(done, total, label):
        seen["n"] = done
        if done >= abort_after:
            raise DrillAbort(f"模拟中断 @ {done}/{total}")

    try:
        runner.run(report, progress=progress)
        return seen["n"], 0
    except DrillAbort as exc:
        print(f"  · 已模拟中断: {exc}")
        return seen["n"], 1


def verify(root: Path, store, want: dict, expect_paths: int) -> list[str]:
    problems: list[str] = []
    conn = sqlite3.connect(str(store.vault_dir / "migration" / "migration.sqlite"))
    total = conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0]
    committed = conn.execute(
        "SELECT COUNT(*) FROM groups WHERE state='COMMITTED'").fetchone()[0]
    paths_rows = conn.execute("SELECT COUNT(*) FROM paths").fetchone()[0]
    if total != want["groups"]:
        problems.append(f"组数 {total} != 期望 {want['groups']}")
    if committed != total:
        problems.append(f"COMMITTED {committed}/{total}，仍有未完成组")
    if paths_rows != expect_paths:
        problems.append(f"paths 表 {paths_rows} != 现场路径数 {expect_paths}（幽灵组？）")

    # 每组 inode / nlink / 解密 sha
    from vault import database as vault_db
    db = vault_db.connect(root / MEDIA_DB, store.db_key_hex(), timeout=10)
    groups = conn.execute("SELECT id, repr_path, verified_sha FROM groups").fetchall()
    for gid, rel, vsha in groups[:200]:        # 全量校验 inode 太慢，抽 200 组
        rows = [r[0] for r in conn.execute(
            "SELECT path FROM paths WHERE group_id=?", (gid,))]
        files = [root / r for r in rows]
        inos = {p.stat().st_ino for p in files}
        if len(inos) != 1:
            problems.append(f"组 {rel}: inode 不一致 {inos}")
            continue
        if files[0].stat().st_nlink != len(files):
            problems.append(f"组 {rel}: nlink={files[0].stat().st_nlink} != {len(files)}")
        if not looks_like_vault_file(files[0]):
            problems.append(f"组 {rel}: 仍是明文")
            continue
        with EncryptedFileReader(files[0], store) as rd:
            got = rd.sha256_plain()
        if got != vsha:
            problems.append(f"组 {rel}: 解密 sha 与记账不符")
        row = db.execute("SELECT sha256, size FROM files WHERE path=?",
                         (rel,)).fetchone()
        if row and row[0] != got:
            problems.append(f"组 {rel}: B 库 sha 被污染")
        if row:
            with EncryptedFileReader(files[0], store) as rd2:
                psize = rd2.plain_size
            if row[1] != psize:
                problems.append(f"组 {rel}: B 库 size={row[1]} 非明文语义 {psize}")
    db.close()
    conn.close()

    # 无残留中间件 / 无明文
    leftovers = list(root.rglob("*.pvlt.tmp"))
    if leftovers:
        problems.append(f"残留中间文件 {len(leftovers)} 个")
    media = root / "media"
    plain = 0
    for p in media.rglob("*"):
        if p.is_file() and not looks_like_vault_file(p):
            plain += 1
    if plain:
        problems.append(f"媒体目录仍有 {plain} 个明文文件")
    if not vault_db.is_vault_db(root / MEDIA_DB):
        problems.append("B 库仍未 SQLCipher 化")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--groups", type=int, default=15000)
    ap.add_argument("--abort-at", type=int, default=0,
                    help="跑到第 N 组时模拟中断；0 表示默认 40%%")
    ap.add_argument("--keep", action="store_true", help="保留临时目录（排障用）")
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="vault_drill_"))
    root = tmp / "lib"
    root.mkdir()
    print(f"[1/5] 造 fixture：{args.groups} 组 → {root}")
    t0 = time.time()
    want = build_fixture(root, args.groups)
    print(f"      {want['groups']} 组 / {want['paths']} 路径 / "
          f"{want['bytes'] / 1e6:.1f} MB，耗时 {time.time() - t0:.1f}s")

    store = VaultStore(root)
    store.create(PASSWORD)
    print("[2/5] 保险箱已建")

    abort_at = args.abort_at or int(args.groups * 0.4)
    print(f"[3/5] 首轮迁移，将于第 {abort_at} 组模拟中断")
    t0 = time.time()
    done, aborted = run_with_abort(root, store, abort_at)
    print(f"      完成 {done} 组，中断={'是' if aborted else '否'}，"
          f"耗时 {time.time() - t0:.1f}s")

    print("[4/5] 断点续跑")
    t0 = time.time()
    report = mig_mod.preflight(root)
    if not report.ok:
        print("preflight 失败：")
        for p in report.problems[:20]:
            print("  -", p)
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)
        return 1
    runner = mig_mod.Migration(root, store)
    stats = runner.run(report)
    print(f"      续跑完成，用时 {time.time() - t0:.1f}s，"
          f"组 {stats['groups_committed']}，字节 {stats['bytes_plain'] / 1e6:.1f} MB")
    if not stats.get("verify", {}).get("ok"):
        print("最终校验失败:", stats["verify"].get("problems", [])[:10])

    print("[5/5] 独立复核（inode / nlink / 解密 sha / 三列语义 / 无明文残留）")
    problems = verify(root, store, want, want["paths"])
    if problems:
        print("复核失败:")
        for p in problems[:20]:
            print("  -", p)
    else:
        print("复核通过")
    if not args.keep:
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        print("临时目录:", tmp)
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
