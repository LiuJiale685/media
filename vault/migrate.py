"""媒体库 → 加密保险箱迁移引擎（方案 §4.3 / §6 Runbook 的实现）。

流程：
    preflight  空间门禁 + 硬链接分组扫描 + B 库行交叉 + 库外链接检测
    run        逐组事务（加密→解密回读校验→替换→重建硬链接→复核），
               断点可恢复（migration.sqlite 状态机）；缩略图逐条加密；
               B 库 sqlcipher_export + 双重校验 + 原库备份后原子替换；
               最终全量校验（每条 files 行解密比对 sha256）→ vault.state=READY

安全语义：
- 任何一组失败即中止（fail-fast），已 COMMITTED 的组不回退（可断点续跑）
- 解密校验通过才删明文（回滚不需要整库备份，方案 §2.3）
- 「原始库整体保留」不可行（空间），回滚 = 按 COMMITTED 记录反向解密
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from . import crypto
from .encrypted_io import EncryptedFileReader, encrypt_path, replace_with_retry
from .format import looks_like_vault_file
from .vaultstore import (EXEMPT_DIR_NAMES, VAULT_DIR, VaultLocked, VaultStore)

MEDIA_DIR = "media"
THUMBS_DIR = ".thumbs"
DB_NAME = "media.sqlite"
TMP_SUFFIX = ".pvlt.tmp"
SPACE_FACTOR = 1.02
SPACE_MARGIN_BYTES = 2 * 1024 * 1024 * 1024


class MigrationError(Exception):
    pass


@dataclass
class Group:
    repr_path: Path                # 组内代表路径（msg_id 最小的 B 库行优先）
    paths: list                    # 组内全部绝对路径
    ino: int
    nlink: int


@dataclass
class PreflightReport:
    root: Path
    groups: list = field(default_factory=list)
    thumbs: list = field(default_factory=list)
    total_bytes: int = 0
    db_path: Optional[Path] = None
    db_rows: dict = field(default_factory=dict)   # norm(rel) -> (sha, size, mtime)
    problems: list = field(default_factory=list)
    exempt_dirs: list = field(default_factory=list)   # 豁免目录登记（§5.5）

    @property
    def ok(self) -> bool:
        return not self.problems


def _norm(rel: str) -> str:
    return rel.replace("\\", "/").strip("/").lower()


def _load_db_rows(db_path: Path) -> dict:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = {}
        for rel, sha, size, mtime in conn.execute(
                "SELECT path, sha256, size, mtime FROM files"):
            rows[_norm(rel)] = (sha, size, mtime)
        return rows
    finally:
        conn.close()


def preflight(root: Path, *, require_db: bool = True) -> PreflightReport:
    """方案 §6 前置 2/4：空间门禁 + 扫描分组 + 异常报告。不改动任何数据。"""
    root = Path(root)
    report = PreflightReport(root=root)
    media_root = root / MEDIA_DIR

    # --- 敏感/工具目录豁免登记（方案 §5.5）---
    # 这些目录不在加密范围：archives/ 里的包本身已被 bz 加密，restore/ 是还原中转。
    # 在这里先登记（早于任何提前 return），保证报告始终反映真实豁免范围。
    for name in sorted(EXEMPT_DIR_NAMES):
        d = root / name
        if d.is_dir():
            try:
                n = sum(1 for _ in d.iterdir())
            except OSError:
                n = -1
            report.exempt_dirs.append({"name": name, "entries": n})

    db_path = root / DB_NAME
    if db_path.is_file():
        report.db_path = db_path
        report.db_rows = _load_db_rows(db_path)
    elif require_db:
        report.problems.append(f"B 库缺失: {db_path}")
        return report

    if not media_root.is_dir():
        report.problems.append(f"媒体目录缺失: {media_root}")
        return report

    # --- 扫描 media/，按 (st_dev, st_ino) 分组（物理对象 = inode） ---
    by_ino: dict = {}
    for dirpath, _dirnames, filenames in os.walk(media_root):
        for name in filenames:
            p = Path(dirpath) / name
            if name.endswith(TMP_SUFFIX):
                report.problems.append(f"残留半成品（需先恢复/清理）: {p}")
                continue
            try:
                st = p.stat()
            except OSError as exc:
                report.problems.append(f"stat 失败: {p}: {exc}")
                continue
            report.total_bytes += st.st_size
            by_ino.setdefault((st.st_dev, st.st_ino), []).append(p)

    for (dev, ino), paths in sorted(by_ino.items(),
                                     key=lambda kv: str(kv[1][0])):
        st = paths[0].stat()
        # 库外链接检测：组内路径数必须 == st_nlink
        if len(paths) != st.st_nlink:
            rels = [str(p) for p in paths]
            report.problems.append(
                f"检测到库外硬链接（nlink={st.st_nlink} > 库内路径数 {len(paths)}），"
                f"该组暂停: {rels[0]}（同组 {rels}）")
            continue
        # 代表路径：B 库行 msg_id 最小者不可得（此处不查库排序），取字典序首
        report.groups.append(Group(repr_path=sorted(paths, key=str)[0],
                                   paths=sorted(paths, key=str),
                                   ino=ino, nlink=st.st_nlink))

    # --- B 库行 ↔ 文件系统 交叉 ---
    fs_rels = {_norm(str(p.relative_to(root))) for g in report.groups
               for p in g.paths}
    for rel, (sha, size, _mtime) in report.db_rows.items():
        if rel not in fs_rels:
            report.problems.append(f"B 库行无对应文件: {rel}")
    for rel in fs_rels:
        if rel not in report.db_rows:
            report.problems.append(f"文件未入 B 库（将照常加密，但无 sha 基准）: {rel}")

    # --- 缩略图 ---
    thumbs_root = root / THUMBS_DIR
    if thumbs_root.is_dir():
        for p in sorted(thumbs_root.glob("*.thumb")):
            report.thumbs.append(p)

    # --- 空间门禁（方案 §2.3） ---
    if report.total_bytes:
        free = shutil.disk_usage(str(root)).free
        need = int(report.total_bytes * SPACE_FACTOR) + SPACE_MARGIN_BYTES
        if free < need:
            report.problems.append(
                f"空间门禁不通过: 需 {need / 1e9:.2f} GB（含 2 GB 余量），"
                f"实际剩余 {free / 1e9:.2f} GB")
    return report


class Migration:
    """迁移执行器。可重复 run()：按 migration.sqlite 状态断点续跑。"""

    def __init__(self, root: Path, store: VaultStore):
        self.root = Path(root)
        self.store = store
        self.mig_dir = store.vault_dir / "migration"
        self.mig_db = self.mig_dir / "migration.sqlite"
        self.backup_dir = self.mig_dir / "backup"

    # ------------------------------------------------------------- 记账
    def _open_mig_db(self) -> sqlite3.Connection:
        self.mig_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.mig_db))
        conn.execute("""CREATE TABLE IF NOT EXISTS groups(
            id INTEGER PRIMARY KEY, repr_path TEXT UNIQUE, state TEXT,
            verified_sha TEXT, plain_size INTEGER, n_paths INTEGER,
            cipher_size INTEGER)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS paths(
            group_id INTEGER, path TEXT UNIQUE)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS thumbs(
            path TEXT UNIQUE, state TEXT, plain_sha TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS meta(
            key TEXT PRIMARY KEY, value TEXT)""")
        return conn

    def _record_groups(self, conn: sqlite3.Connection,
                       report: PreflightReport) -> None:
        existing_paths = {r[0] for r in conn.execute("SELECT path FROM paths")}
        for g in report.groups:
            rels = [str(p.relative_to(self.root)) for p in g.paths]
            if any(r in existing_paths for r in rels):
                # resume 场景：preflight 现场分组与已记录组重叠（例如半完成
                # 事务把组内部分路径换到了新 inode）→ 以 migration.sqlite
                # 记录为准，跳过幽灵组
                continue
            rel = rels[0]
            cur = conn.execute(
                "INSERT OR IGNORE INTO groups(repr_path,state,n_paths) "
                "VALUES(?,?,?)", (rel, "PENDING", len(g.paths)))
            gid = cur.lastrowid or conn.execute(
                "SELECT id FROM groups WHERE repr_path=?", (rel,)).fetchone()[0]
            for r in rels:
                conn.execute("INSERT OR IGNORE INTO paths VALUES(?,?)", (gid, r))
                existing_paths.add(r)
        for t in report.thumbs:
            conn.execute("INSERT OR IGNORE INTO thumbs(path,state) VALUES(?,?)",
                         (str(t.relative_to(self.root)), "PENDING"))
        conn.commit()

    # ------------------------------------------------------------- 执行
    def run(self, report: Optional[PreflightReport] = None,
            *, progress=None) -> dict:
        """执行到完成或失败。返回统计。progress(done, total, label) 可选回调。"""
        if not self.store.unlocked:
            raise VaultLocked("vault must be unlocked before migration")
        if report is None:
            report = preflight(self.root)
        if not report.ok:
            raise MigrationError(
                "preflight 未通过:\n  " + "\n  ".join(report.problems))

        conn = self._open_mig_db()
        self._record_groups(conn, report)
        conn.execute("INSERT OR REPLACE INTO meta VALUES('started_at',?)",
                     (time.strftime("%Y-%m-%dT%H:%M:%S"),))
        conn.commit()

        stats = {"groups": 0, "groups_committed": 0, "thumbs": 0,
                 "thumbs_committed": 0, "db_converted": False,
                 "bytes_plain": 0, "bytes_cipher": 0}
        total = conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0]
        done = conn.execute(
            "SELECT COUNT(*) FROM groups WHERE state='COMMITTED'").fetchone()[0]

        rows = conn.execute(
            "SELECT id, repr_path, state, n_paths FROM groups "
            "ORDER BY id").fetchall()
        for gid, rel, state, n_paths in rows:
            if state == "COMMITTED":
                stats["groups_committed"] += 1
                continue
            g_done = self._migrate_group(conn, gid, rel, report.db_rows, stats)
            done += 1
            stats["groups"] += 1
            if progress:
                progress(done, total, rel)

        trows = conn.execute("SELECT path, state FROM thumbs ORDER BY path").fetchall()
        ttotal = len(trows)
        for i, (trel, tstate) in enumerate(trows, 1):
            if tstate == "COMMITTED":
                stats["thumbs_committed"] += 1
                continue
            self._migrate_thumb(conn, trel, stats)
            if progress:
                progress(done + i, total + ttotal, trel)

        if report.db_path is not None:
            stats["db_converted"] = self._convert_db(conn, report)

        verify = self.final_verify(conn)
        stats["verify"] = verify
        if not verify["ok"]:
            conn.commit()
            raise MigrationError("最终校验失败:\n  " + "\n  ".join(verify["problems"]))
        self.store.set_state("READY", migrated_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
        conn.execute("INSERT OR REPLACE INTO meta VALUES('finished_at',?)",
                     (time.strftime("%Y-%m-%dT%H:%M:%S"),))
        conn.commit()
        conn.close()
        return stats

    # --------------------------------------------------- 组事务（§4.3）
    def _migrate_group(self, conn: sqlite3.Connection, gid: int, rel: str,
                       db_rows: dict, stats: dict) -> bool:
        paths = [self.root / r[0] for r in conn.execute(
            "SELECT path FROM paths WHERE group_id=? ORDER BY path", (gid,))]
        repr_path = self.root / rel
        conn.execute("UPDATE groups SET state='ENCRYPTING' WHERE id=?", (gid,))
        conn.commit()

        # B 库 sha 基准（可选：库行缺失时用现场计算值自校验）
        row = db_rows.get(_norm(rel))
        expected_sha = row[0] if row else None

        need_encrypt = True
        if looks_like_vault_file(repr_path):
            # 恢复场景：repr 已是密文 → 校验通过则直接进入链接重建
            try:
                with EncryptedFileReader(repr_path, self.store) as rd:
                    sha = rd.sha256_plain()
                    plain_size = rd.plain_size
                if expected_sha is None or sha == expected_sha:
                    cipher_size = repr_path.stat().st_size
                    need_encrypt = False
                else:
                    raise MigrationError(
                        f"组 {rel}: repr 密文 sha 与 B 库不符（{sha} != {expected_sha}）")
            except Exception as exc:
                # 密文损坏：按明文重来的路径不可行（明文已不在）→ 直接报错
                raise MigrationError(f"组 {rel}: 残留密文无法校验: {exc}") from exc

        if need_encrypt:
            if looks_like_vault_file(repr_path):
                raise MigrationError(
                    f"组 {rel}: repr 已是密文但无 B 库 sha 基准，无法校验，中止")
            # 明文 sha（迁移基准）
            sha = hashlib.sha256()
            with open(repr_path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    sha.update(chunk)
            plain_sha = sha.hexdigest()
            if expected_sha is not None and plain_sha != expected_sha:
                raise MigrationError(
                    f"组 {rel}: 明文 sha 与 B 库不符（{plain_sha} != {expected_sha}），"
                    "库与磁盘已漂移，中止")
            expected_sha = expected_sha or plain_sha
            mtime = repr_path.stat().st_mtime

            tmp = repr_path.with_name(repr_path.name + TMP_SUFFIX)
            tmp.unlink(missing_ok=True)
            result = encrypt_path(repr_path, tmp, self.store)
            # 解密回读校验（必须，方案 §4.3 第 4 步）
            with EncryptedFileReader(tmp, self.store) as rd:
                back = rd.sha256_plain()
                plain_size = rd.plain_size
            if back != result.sha256_hex or back != expected_sha:
                tmp.unlink(missing_ok=True)
                raise MigrationError(f"组 {rel}: 加密回读校验失败")
            cipher_size = tmp.stat().st_size
            # 原子替换（会打断硬链接组 → 后面整组重建）
            replace_with_retry(tmp, repr_path)
            # mtime 恢复（保持 B 库 (path,size,mtime) 语义尽量可判）
            os.utime(repr_path, (time.time(), mtime))
            stats["bytes_plain"] += plain_size
            stats["bytes_cipher"] += cipher_size
            sha = back

        # 步骤 6-8：删除其余路径 → 从 repr 重建硬链接
        target_ino = repr_path.stat().st_ino
        for p in paths:
            if p == repr_path:
                continue
            try:
                if p.stat().st_ino == target_ino:
                    continue  # 已重建（断点续跑）
            except OSError:
                pass  # 已删除（断点续跑）
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
            os.link(repr_path, p)

        # 复核：全组同 inode；nlink == 组内路径数
        for p in paths:
            st = p.stat()
            if st.st_ino != target_ino:
                raise MigrationError(f"组 {rel}: 复核失败，{p} inode 不一致")
        final_nlink = repr_path.stat().st_nlink
        if final_nlink != len(paths):
            raise MigrationError(
                f"组 {rel}: 复核失败，nlink={final_nlink} != {len(paths)}（库外链接？）")

        conn.execute(
            "UPDATE groups SET state='COMMITTED', verified_sha=?, "
            "plain_size=?, cipher_size=? WHERE id=?",
            (sha, plain_size, cipher_size, gid))
        conn.commit()
        stats["groups_committed"] += 1
        return True

    # -------------------------------------------------------- 缩略图加密
    def _migrate_thumb(self, conn: sqlite3.Connection, rel: str,
                       stats: dict) -> bool:
        p = self.root / rel
        if not p.is_file():
            conn.execute("UPDATE thumbs SET state='MISSING' WHERE path=?", (rel,))
            conn.commit()
            return False
        if looks_like_vault_file(p):  # 断点续跑：已是密文
            try:
                with EncryptedFileReader(p, self.store) as rd:
                    rd.sha256_plain()
                conn.execute("UPDATE thumbs SET state='COMMITTED' WHERE path=?",
                             (rel,))
                conn.commit()
                stats["thumbs_committed"] += 1
                return True
            except Exception:
                p.unlink()  # 损坏密文 → 重新加密（明文已丢则只能记录）
                conn.execute("UPDATE thumbs SET state='LOST' WHERE path=?", (rel,))
                conn.commit()
                return False
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        mtime = p.stat().st_mtime
        tmp = p.with_name(p.name + TMP_SUFFIX)
        tmp.unlink(missing_ok=True)
        result = encrypt_path(p, tmp, self.store)
        with EncryptedFileReader(tmp, self.store) as rd:
            if rd.sha256_plain() != result.sha256_hex:
                tmp.unlink(missing_ok=True)
                raise MigrationError(f"缩略图回读校验失败: {rel}")
        replace_with_retry(tmp, p)
        os.utime(p, (time.time(), mtime))
        conn.execute("UPDATE thumbs SET state='COMMITTED', plain_sha=? WHERE path=?",
                     (sha, rel))
        conn.commit()
        stats["thumbs_committed"] += 1
        return True

    # -------------------------------------------------- B 库 SQLCipher 转换
    def _convert_db(self, conn: sqlite3.Connection,
                    report: PreflightReport) -> bool:
        db_path = report.db_path
        done = conn.execute(
            "SELECT value FROM meta WHERE key='db_converted'").fetchone()
        if done and done[0] == "1":
            return True

        # 0) 干净快照（顺带完成 WAL checkpoint 收编）
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        snapshot = self.backup_dir / "media.sqlite.bak"
        snapshot.unlink(missing_ok=True)
        plain = sqlite3.connect(str(db_path))
        try:
            plain.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if plain.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise MigrationError("B 库 integrity_check 失败，中止")
            dst = sqlite3.connect(str(snapshot))
            with dst:
                plain.backup(dst)
            dst.close()
        finally:
            plain.close()

        # 1) 明文库行数基准
        base = sqlite3.connect(str(snapshot))
        table_names = [r[0] for r in base.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        row_counts = {t: base.execute(f"SELECT COUNT(*) FROM \"{t}\"").fetchone()[0]
                      for t in table_names}
        n_schema = base.execute(
            "SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
        base.close()

        # 2) sqlcipher_export（方案 §1.3 实测路径）：明文库不加 key，
        #    只对 ATTACH 的新加密库给 KEY
        from sqlcipher3 import dbapi2 as sc
        enc_tmp = db_path.with_name(DB_NAME + TMP_SUFFIX)
        enc_tmp.unlink(missing_ok=True)
        src = sc.connect(str(snapshot))
        try:
            key_hex = self.store.db_key_hex()
            src.execute(f"ATTACH DATABASE '{enc_tmp.as_posix()}' AS enc "
                        f"KEY \"x'{key_hex}'\"")
            src.execute("SELECT sqlcipher_export('enc')")
            src.execute("DETACH DATABASE enc")
        finally:
            src.close()

        # 3) 校验加密库：行数 / schema / integrity
        chk = sc.connect(str(enc_tmp))
        try:
            chk.execute(f"PRAGMA key = \"x'{self.store.db_key_hex()}'\"")
            if chk.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise MigrationError("加密库 integrity_check 失败")
            enc_schema = chk.execute(
                "SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
            if enc_schema != n_schema:
                raise MigrationError(
                    f"schema 数不一致: {enc_schema} != {n_schema}")
            for t in table_names:
                n = chk.execute(f"SELECT COUNT(*) FROM \"{t}\"").fetchone()[0]
                if n != row_counts[t]:
                    raise MigrationError(
                        f"表 {t} 行数不一致: {n} != {row_counts[t]}")
        finally:
            chk.close()
        # 普通 sqlite3 必须打不开（硬保险，方案 §1.3）
        bad = None
        try:
            bad = sqlite3.connect(str(enc_tmp))
            bad.execute("SELECT COUNT(*) FROM sqlite_master")
            bad.close()
            bad = None
            raise MigrationError("普通 sqlite3 竟然能打开加密库（未加密？）")
        except sqlite3.DatabaseError:
            pass  # 预期：file is not a database
        finally:
            if bad is not None:
                bad.close()

        # 4) 原子替换
        replace_with_retry(enc_tmp, db_path)
        # 清理可能残留的明文 WAL/SHM（服务已停，安全）
        for suffix in ("-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        conn.execute("INSERT OR REPLACE INTO meta VALUES('db_converted','1')")
        conn.commit()
        return True

    # ------------------------------------------------------------ 最终校验
    def final_verify(self, conn: sqlite3.Connection) -> dict:
        problems: list = []
        # 加密库读行
        from sqlcipher3 import dbapi2 as sc
        c = sc.connect(str(self.root / DB_NAME))
        c.execute(f"PRAGMA key = \"x'{self.store.db_key_hex()}'\"")
        c.row_factory = sc.Row
        rows = c.execute("SELECT path, sha256, size FROM files").fetchall()
        for row in rows:
            rel = row["path"].replace("\\", "/")
            p = self.root / rel
            if not p.is_file():
                problems.append(f"files 行无文件: {rel}")
                continue
            try:
                with EncryptedFileReader(p, self.store) as rd:
                    sha = rd.sha256_plain()
                    if row["sha256"] and sha != row["sha256"]:
                        problems.append(f"sha 不匹配: {rel}")
                    if row["size"] and rd.plain_size != row["size"]:
                        problems.append(f"size 不匹配: {rel}: "
                                        f"{rd.plain_size} != {row['size']}")
            except Exception as exc:
                problems.append(f"解密失败: {rel}: {exc}")
        c.close()

        for (trel,) in conn.execute("SELECT path FROM thumbs WHERE state='COMMITTED'"):
            p = self.root / trel
            if not p.is_file():
                problems.append(f"缩略图缺失: {trel}")
                continue
            try:
                with EncryptedFileReader(p, self.store) as rd:
                    data = rd.read_at(0, 12)
                if not (data.startswith(b"\xff\xd8") or data.startswith(b"\x89PNG")
                        or data[:4] == b"RIFF"):
                    problems.append(f"缩略图 magic 异常: {trel}")
            except Exception as exc:
                problems.append(f"缩略图解密失败: {trel}: {exc}")
        return {"ok": not problems, "checked_files": len(rows), "problems": problems}


def rollback_report(root: Path) -> dict:
    """读 migration.sqlite，报告可反向解密回明文的 COMMITTED 清单（§2.3 回滚口径）。"""
    mig = Path(root) / VAULT_DIR / "migration" / "migration.sqlite"
    if not mig.is_file():
        return {"available": False}
    conn = sqlite3.connect(str(mig))
    groups = conn.execute(
        "SELECT repr_path, verified_sha, n_paths FROM groups "
        "WHERE state='COMMITTED'").fetchall()
    thumbs = conn.execute(
        "SELECT COUNT(*) FROM thumbs WHERE state='COMMITTED'").fetchone()[0]
    conn.close()
    return {"available": True, "groups": groups, "thumbs": thumbs}
