"""Vault 安全审计验收用例（docs/Vault_安全审计待修复项与实施计划.md §9）。

单元/集成层：T-04、T-05、T-07～T-18、T-21、T-23～T-25、T-27、T-29、T-33～T-39、
T-42、T-43、T-48～T-55、T-57、T-58。
HTTP 层（T-01～T-03、T-06、T-19、T-20、T-22、T-26、T-28、T-30、T-31、
T-40、T-41、T-44～T-47、T-56）见 tests/test_vault_sec_e2e.py。
"""

import ast
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import media_store as ml
import vault.format as vfmt
import vault.policy as policy
from vault import crypto as vcrypto
from vault import runtime
from vault.encrypted_io import EncryptedFileReader
from vault.migrate import Migration, Rollback, preflight
from vault.format import VaultFormatError
from vault.vaultstore import (VaultBusy, VaultCorrupt, VaultLocked, VaultStore,
                              WrongPassword)

PW = b"integration-password-0123456789"
NEW_PW = b"New-Vault-Password-98765"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class SecBase(unittest.TestCase):
    """每个用例独立临时库根：构造 .vault 后默认锁定，按需解锁。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault_sec_"))
        self.root = self.tmp / "lib"
        self.root.mkdir()
        self._orig_lib_path = ml.LIBRARIES_PATH
        ml.LIBRARIES_PATH = self.tmp / "libraries.json"
        runtime._roots.clear()
        runtime._stores.clear()
        runtime._roots_checked.clear()
        runtime._kdf_locks.clear()
        runtime._sealing.clear()
        self.store = runtime.store(self.root)
        self.store.create(PW)
        self.store.lock()

    def tearDown(self):
        runtime.lock_all()
        runtime._stores.clear()
        runtime._roots.clear()
        runtime._roots_checked.clear()
        runtime._sealing.clear()
        ml.LIBRARIES_PATH = self._orig_lib_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, rel: str, data: bytes) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def _unlock(self):
        runtime.unlock(self.root, PW)

    def _cipher_b_db(self):
        """在库根建 SQLCipher B 库（V-06：库内有 .vault 时 B 库必须加密）。"""
        import sqlcipher3.dbapi2 as sc
        db = self.root / ml.MEDIA_DB_NAME
        if db.exists() and db.stat().st_size > 0:
            return
        c = sc.connect(str(db))
        c.execute(f"PRAGMA key = \"x'{self.store.db_key_hex()}'\"")
        c.execute("CREATE TABLE IF NOT EXISTS _init(x)")
        c.commit()
        c.close()


# --------------------------------------------------------------------------- #
# V-01 口令强度（T-04 / T-05）
# --------------------------------------------------------------------------- #
class PasswordPolicySec(SecBase):
    def test_t04_weak_passwords_rejected(self):
        """T-04：12345678 / abcdefgh / Password1 三个入口全部拒绝。"""
        for weak in (b"12345678", b"abcdefgh", b"Password1"):
            err = policy.check_vault_password(weak)
            self.assertIsNotNone(err, weak)
        self.assertIn("12", policy.check_vault_password(b"12345678"))
        self.assertIn("12", policy.check_vault_password(b"abcdefgh"))
        self.assertIn("3", policy.check_vault_password(b"password12345"))
        # 入口 1：VaultStore.create
        other = self.tmp / "other_lib"
        other.mkdir()
        with self.assertRaises(Exception):
            VaultStore(other).create(b"Password1")
        # 入口 2：vault_migrate.cmd_run 走 check_vault_password（见申报代码）
        src = (ROOT / "vault_migrate.py").read_text(encoding="utf-8")
        self.assertIn("check_vault_password", src)
        # 入口 3：start_seal_job 走 check_vault_password
        svc = (ROOT / "media_service.py").read_text(encoding="utf-8")
        self.assertIn("check_vault_password", svc)

    def test_t05_existing_weak_password_unlock_still_works(self):
        """T-05：存量库用旧弱口令解锁必须成功（策略只约束新建）。"""
        legacy = self.tmp / "legacy_lib"
        legacy.mkdir()
        st = VaultStore(legacy)
        # 绕过 create 的强度校验，模拟存量弱口令库
        with mock.patch.object(policy, "check_vault_password", return_value=None):
            st.create(b"12345678")
        st.lock()
        st.unlock(b"12345678")        # 必须成功
        self.assertTrue(st.unlocked)


# --------------------------------------------------------------------------- #
# V-03 KDF 并发（T-07）
# --------------------------------------------------------------------------- #
class KdfConcurrencySec(SecBase):
    def test_t07_concurrent_unlock_serialized(self):
        """T-07：并发 10 路 unlock，进入 KDF 的线程数 ≤1。"""
        self._unlock()
        runtime.lock(self.root)

        in_kdf = {"cur": 0, "max": 0}
        lock = threading.Lock()
        orig = vcrypto.derive_kek

        def slow_derive(*a, **kw):
            with lock:
                in_kdf["cur"] += 1
                in_kdf["max"] = max(in_kdf["max"], in_kdf["cur"])
            try:
                time.sleep(0.05)
                return orig(*a, **kw)
            finally:
                with lock:
                    in_kdf["cur"] -= 1

        results = []

        def worker():
            try:
                runtime.unlock(self.root, PW, timeout=0.2)
                results.append("ok")
            except VaultBusy:
                results.append("busy")
            except Exception as exc:        # pragma: no cover
                results.append(f"err:{exc}")

        with mock.patch.object(vcrypto, "derive_kek", slow_derive):
            ts = [threading.Thread(target=worker) for _ in range(10)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertLessEqual(in_kdf["max"], 1, "并发进入 KDF 的线程数超过 1")
        self.assertTrue(results)


# --------------------------------------------------------------------------- #
# V-10 Argon2 参数上下限（T-08 / T-09 / T-10）
# --------------------------------------------------------------------------- #
class Argon2HeaderSec(SecBase):
    def _tamper_param(self, field: str, value: int) -> None:
        hp = self.root / ".vault" / "vault.header"
        raw = bytearray(hp.read_bytes())
        import struct
        # 0:magic 8, 8:ver 2, 10:salt 16, 26:ops 4, 30:mem 4
        off = 26 if field == "ops" else 30
        struct.pack_into(">I", raw, off, value)
        hp.write_bytes(raw)

    def test_t08_ops_ffffffff_rejected_fast(self):
        """T-08：ops=0xFFFFFFFF 在 100ms 内抛 VaultCorrupt（不分配大内存）。"""
        self._tamper_param("ops", 0xFFFFFFFF)
        t0 = time.monotonic()
        with self.assertRaises(VaultCorrupt):
            self.store.unlock(PW)
        self.assertLess(time.monotonic() - t0, 0.1)

    def test_t09_mem_ffffffff_rejected_fast(self):
        """T-09：mem_mib=0xFFFFFFFF 在 100ms 内抛 VaultCorrupt。"""
        self._tamper_param("mem_mib", 0xFFFFFFFF)
        t0 = time.monotonic()
        with self.assertRaises(VaultCorrupt):
            self.store.unlock(PW)
        self.assertLess(time.monotonic() - t0, 0.1)

    def test_t10_zero_params_rejected(self):
        """T-10：ops=0 / mem_mib=0 抛 VaultCorrupt。"""
        for field in ("ops", "mem_mib"):
            st = self.tmp / f"zero_{field}"
            st.mkdir()
            store = VaultStore(st)
            store.create(PW)
            hp = st / ".vault" / "vault.header"
            raw = bytearray(hp.read_bytes())
            import struct
            struct.pack_into(">I", raw, 26 if field == "ops" else 30, 0)
            hp.write_bytes(raw)
            with self.assertRaises(VaultCorrupt, msg=field):
                store.unlock(PW)


# --------------------------------------------------------------------------- #
# V-06 B 库强制 SQLCipher（T-11 / T-12 / T-13 / T-14）
# --------------------------------------------------------------------------- #
class BDbMandatoryCipherSec(SecBase):
    def test_t11_plain_bdb_rejected_no_new_sqlite(self):
        """T-11：.vault 存在，media.sqlite 替换为明文 SQLite → open_b_db 抛 VaultCorrupt。"""
        db = self.root / ml.MEDIA_DB_NAME
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE files(x)")
        conn.commit()
        conn.close()
        before = sorted(p.name for p in self.root.iterdir())
        self._unlock()
        with self.assertRaises(VaultCorrupt):
            ml.open_b_db(db)
        after = sorted(p.name for p in self.root.iterdir())
        self.assertEqual(set(before), set(after), "目录下不得新增 sqlite 文件")

    def test_t12_missing_bdb_rejected(self):
        """T-12：.vault 存在，media.sqlite 被删除 → open_b_db 抛错。"""
        self._unlock()
        with self.assertRaises(VaultCorrupt):
            runtime.open_db(self.root / ml.MEDIA_DB_NAME)
        self.assertFalse((self.root / ml.MEDIA_DB_NAME).exists())

    def test_t13_empty_bdb_rejected(self):
        """T-13：.vault 存在，media.sqlite 为空文件 → 抛错，不建明文库。"""
        db = self.root / ml.MEDIA_DB_NAME
        db.write_bytes(b"")
        self._unlock()
        with self.assertRaises(VaultCorrupt):
            ml.open_b_db(db)
        # 仍为空，未被 upgrade 建表
        self.assertEqual(db.stat().st_size, 0)

    def test_t14_plain_a_db_allowed(self):
        """T-14：加密库内 index.sqlite 明文打开成功（A 库白名单）。"""
        self._unlock()
        a = self.root / ml.DB_NAME
        conn = ml.open_a_db(a)
        conn.close()
        self.assertTrue(a.exists())


# --------------------------------------------------------------------------- #
# V-08 先判解锁再判格式（T-15 / T-16 / T-17）
# --------------------------------------------------------------------------- #
class OpenMediaOrderSec(SecBase):
    def test_t15_locked_plain_raises_locked(self):
        """T-15：锁定状态下 open_media 读库内明文文件 → VaultLocked。"""
        p = self._write("media/plain.bin", b"plain")
        with self.assertRaises(VaultLocked):
            runtime.open_media(p)

    def test_t16_unlocked_plain_raises_format(self):
        """T-16：解锁后 open_media 读库内明文文件 → VaultFormatError。"""
        p = self._write("media/plain.bin", b"plain")
        self._unlock()
        with self.assertRaises(VaultFormatError):
            runtime.open_media(p)

    def test_t17_exempt_dir_readable_both_states(self):
        """T-17：锁定/解锁状态下 open_media 读豁免目录文件均成功。"""
        p = self._write("restore/pkg.zip", b"plain-restore")
        # 锁定状态
        with runtime.open_media(p) as rd:
            self.assertEqual(rd.read(), b"plain-restore")
        # 解锁状态
        self._unlock()
        with runtime.open_media(p) as rd:
            self.assertEqual(rd.read(), b"plain-restore")


# --------------------------------------------------------------------------- #
# V-09 plain_size / plain_stat 锁定态拒绝（T-18）
# --------------------------------------------------------------------------- #
class PlainStatSec(SecBase):
    def test_t18_locked_plain_size_and_stat(self):
        """T-18：锁定状态下 plain_size / plain_stat 抛 VaultLocked。"""
        self._unlock()
        p = self._write("media/a.bin", b"x" * 100)
        runtime.encrypt_if_vaulted(p)
        self.assertIsNotNone(p)
        runtime.lock(self.root)
        with self.assertRaises(VaultLocked):
            runtime.plain_size(p)
        with self.assertRaises(VaultLocked):
            runtime.plain_stat(p)


# --------------------------------------------------------------------------- #
# V-05/V-11/V-22 迁移快照与账本（T-21 / T-23 / T-24 / T-25）
# --------------------------------------------------------------------------- #
class MigrationSec(SecBase):
    def _plain_library(self):
        """迁移前状态：.vault 已由 SecBase.setUp 建好并锁定，B 库/media 仍明文。"""
        st = self.store
        st.unlock(PW)
        data = b"\xff\xd8\xff\xe0" + b"jpeg" * 400
        rel = "media/2026/01/a.jpg"
        p = self._write(rel, data)
        a = sqlite3.connect(self.root / ml.DB_NAME)
        try:
            a.executescript(ml._A_FILES_TABLE_DDL)
            a.execute("INSERT OR REPLACE INTO files(path,sha256,name,size,kind,"
                      "msg_id,caption,date,mime) VALUES(?,?,?,?,?,?,?,?,?)",
                      (rel, _sha(data), "a.jpg", len(data), "photo", 1, "",
                       "2026-01-01", "image/jpeg"))
            a.commit()
        finally:
            a.close()
        b = sqlite3.connect(self.root / ml.MEDIA_DB_NAME)
        try:
            b.execute("CREATE TABLE IF NOT EXISTS files("
                      "path TEXT PRIMARY KEY, sha256 TEXT, name TEXT, size INTEGER,"
                      "kind TEXT, msg_id INTEGER, mtime REAL, date TEXT)")
            b.execute("INSERT OR REPLACE INTO files(path,sha256,name,size,kind,"
                      "msg_id,date) VALUES(?,?,?,?,?,?,?)",
                      (rel, _sha(data), "a.jpg", len(data), "photo", 1,
                       "2026-01-01"))
            b.commit()
        finally:
            b.close()
        return rel, data

    def _run_migration(self):
        report = preflight(self.root)
        mig = Migration(self.root, self.store)
        stats = mig.run(report)
        return mig, stats

    def test_t21_cli_and_web_share_artifact_structure(self):
        """T-21：CLI run 与网页 seal/start 产出的目录结构一致。

        两者都走 vault.migrate.Migration + prune_migration_artifacts，此处以
        start_seal_job 的源码断言 + 目录结构断言核对。
        """
        svc = (ROOT / "media_service.py").read_text(encoding="utf-8")
        self.assertIn("vault_migrate.Migration", svc)
        self.assertIn("prune_migration_artifacts", svc)
        self._plain_library()
        mig, stats = self._run_migration()
        va = self.root / ".vault"
        # 关键产物目录
        self.assertTrue((va / "vault.header").is_file())
        self.assertTrue((va / "vault.state").is_file())
        self.assertTrue((va / "migration").is_dir())
        self.assertTrue((va / "migration" / "migration.sqlite").is_file())
        self.assertEqual(self.store.state, "READY")

    def test_t23_rollback_restores_plain(self):
        """T-23：迁移完成后 rollback 成功还原为明文；不依赖明文快照。"""
        rel, data = self._plain_library()
        mig, stats = self._run_migration()
        # 迁移后媒体是密文
        p = self.root / rel
        self.assertTrue(vfmt.looks_like_vault_file(p))
        # 确认没有明文快照（本用例夹具 .vault 初始无 bak）
        rb = Rollback(self.root, self.store)
        rb.run()
        self.assertTrue(p.is_file())
        self.assertFalse(vfmt.looks_like_vault_file(p), "回滚后必须是明文")
        self.assertEqual(p.read_bytes(), data)

    def test_t24_rollback_archive_has_no_plain_leftovers(self):
        """T-24：.vault.rolledback-* 内不含明文 media.sqlite.bak，且账本若有须为密文。"""
        self._plain_library()
        mig, stats = self._run_migration()
        rb = Rollback(self.root, self.store)
        rb.run()
        archives = list(self.root.glob(".vault.rolledback-*"))
        self.assertTrue(archives, "应有 .vault.rolledback-* 归档目录")
        for arch in archives:
            for p in arch.rglob("*"):
                if p.is_file():
                    n = p.name.lower()
                    self.assertNotEqual(n, "media.sqlite.bak", f"残留明文快照: {p}")
                    if n == "migration.sqlite":
                        head = p.read_bytes()[:16]
                        self.assertNotEqual(
                            head, b"SQLite format 3\x00",
                            f"归档里残留明文账本: {p}")

    def test_t25_ready_ledger_is_cipher_or_absent(self):
        """T-25：READY 库的 migration.sqlite 不存在或为 SQLCipher。"""
        self._plain_library()
        self._run_migration()
        led = self.root / ".vault" / "migration" / "migration.sqlite"
        if not led.is_file():
            return
        head = led.read_bytes()[:16]
        self.assertNotEqual(head, b"SQLite format 3\x00",
                            "migration.sqlite 不能是明文 SQLite")

    def test_rollback_drill_full_loop(self):
        """§10.4 回滚演练：加密 → 校验 → 回滚 → 校验明文 → 再加密 → 再回滚。

        验收点：每轮 sha256 与 B 库记录一致；.vault.rolledback-* 无明文遗留；
        无 .plain.tmp/.pvlt.tmp 残留。
        """
        rel, data = self._plain_library()
        p = self.root / rel

        def _b_sha():
            """从当前状态的 B 库读出记录文件 sha（加密库走 open_b_db，明文库直连）。"""
            db = self.root / ml.MEDIA_DB_NAME
            if (self.root / ".vault").is_dir():
                conn = ml.open_b_db(db)
            else:
                conn = sqlite3.connect(str(db))
            try:
                row = conn.execute(
                    "SELECT sha256 FROM files WHERE path=?", (rel,)).fetchone()
                return row[0] if row else None
            finally:
                conn.close()

        def _tmp_leftovers():
            return [x.name for x in self.root.rglob("*")
                    if x.name.endswith((".plain.tmp", ".pvlt.tmp"))]

        # --- 第 1 轮：加密 ---
        _, stats1 = self._run_migration()
        self.assertEqual(self.store.state, "READY")
        self.assertTrue(vfmt.looks_like_vault_file(p))
        self.assertNotEqual(p.read_bytes(), data, "媒体已密文化")
        self.assertEqual(_b_sha(), _sha(data), "加密后 B 库 sha 应仍是原明文 sha")
        self.assertEqual(_tmp_leftovers(), [])

        # --- 校验：迁移器内部已逐组解密回读校验，这里额外确认 READY 与账本 ---
        led = self.root / ".vault" / "migration" / "migration.sqlite"
        if led.exists():
            self.assertNotEqual(led.read_bytes()[:16], b"SQLite format 3\x00")

        # --- 回滚 #1 ---
        self.store.unlock(PW)
        rb = Rollback(self.root, self.store)
        rb_stats = rb.run()
        self.assertFalse(vfmt.looks_like_vault_file(p), "回滚后必须为明文")
        self.assertEqual(_sha(p.read_bytes()), _sha(data), "回滚后内容 sha 必须一致")
        self.assertEqual(len(list(self.root.glob(".vault.rolledback-*"))), 1)
        for arch in self.root.glob(".vault.rolledback-*"):
            for f in arch.rglob("*"):
                if f.is_file():
                    self.assertNotEqual(f.name.lower(), "media.sqlite.bak")
        self.assertEqual(_tmp_leftovers(), [])

        # --- 第 2 轮：再加密 ---
        # 回滚后 .vault 已归档，需要重新建立 .vault 才能迁移
        self.store = runtime.store(self.root)
        self.store.create(PW)
        self.store.unlock(PW)
        _, stats2 = self._run_migration()
        self.assertEqual(self.store.state, "READY")
        self.assertTrue(vfmt.looks_like_vault_file(p))
        self.assertEqual(_b_sha(), _sha(data))
        self.assertEqual(_tmp_leftovers(), [])

        # --- 再回滚 #2 ---
        self.store.unlock(PW)
        rb2 = Rollback(self.root, self.store)
        rb2.run()
        self.assertFalse(vfmt.looks_like_vault_file(p))
        self.assertEqual(_sha(p.read_bytes()), _sha(data))
        self.assertEqual(_tmp_leftovers(), [])
        # 两轮回滚归档都存在
        self.assertEqual(len(list(self.root.glob(".vault.rolledback-*"))), 2)


# --------------------------------------------------------------------------- #
# V-13 preflight 拦截 *.plain.tmp（T-27）
# --------------------------------------------------------------------------- #
class PreflightTmpSec(SecBase):
    def test_t27_preflight_flags_plain_tmp(self):
        """T-27：preflight 遇 *.plain.tmp 报告为问题并拒绝迁移。"""
        # preflight 先检查 B 库存在，再扫描 media/；须先造 B 库与媒体目录
        b = sqlite3.connect(self.root / ml.MEDIA_DB_NAME)
        b.execute("CREATE TABLE files(path TEXT PRIMARY KEY, sha256 TEXT, "
                  "name TEXT, size INTEGER, mtime REAL)")
        b.commit()
        b.close()
        self._write("media/2026/01/a.jpg", b"x" * 10)
        self._write("media/2026/01/a.jpg.plain.tmp", b"tmp")
        report = preflight(self.root)
        self.assertFalse(report.ok)
        self.assertTrue(any("plain.tmp" in p or ".tmp" in p
                            for p in report.problems), report.problems)


# --------------------------------------------------------------------------- #
# V-07 archives 后缀白名单（T-29）
# --------------------------------------------------------------------------- #
class ArchiveWhitelistSec(SecBase):
    def test_t29_bz_stays_plain(self):
        """T-29：archives/ 下 *.bz 仍不加密（工具链可读）。"""
        self._unlock()
        bz = self._write("archives/2026-01-01.bz", b"BZIPDATA")
        self.assertTrue(runtime.is_exempt(bz))
        self.assertIsNone(runtime.encrypt_if_vaulted(bz))
        self.assertFalse(vfmt.looks_like_vault_file(bz))
        self.assertEqual(bz.read_bytes(), b"BZIPDATA")


# --------------------------------------------------------------------------- #
# V-15/V-16 密文长度与区间参数（T-33～T-35）
# --------------------------------------------------------------------------- #
class CryptoIoBoundsSec(SecBase):
    def test_t33_tail_append_and_truncate_rejected(self):
        """T-33：密文尾部追加 1 字节 / 截断 1 字节 → VaultFormatError。"""
        self._unlock()
        p = self._write("media/a.bin", b"hello world" * 100)
        runtime.encrypt_if_vaulted(p)
        orig = p.read_bytes()
        # 追加 1 字节
        p.write_bytes(orig + b"X")
        with self.assertRaises(VaultFormatError):
            EncryptedFileReader(p, self.store)
        # 截断 1 字节
        p.write_bytes(orig[:-1])
        with self.assertRaises(VaultFormatError):
            EncryptedFileReader(p, self.store)

    def test_t34_iter_range_out_chunk_zero(self):
        """T-34：iter_range(out_chunk=0) 抛 ValueError。"""
        self._unlock()
        p = self._write("media/b.bin", b"x" * 500)
        runtime.encrypt_if_vaulted(p)
        with EncryptedFileReader(p, self.store) as rd:
            with self.assertRaises(ValueError):
                list(rd.iter_range(0, 100, out_chunk=0))

    def test_t35_iter_range_negative_args(self):
        """T-35：out_chunk=-1 抛错；length=-1 按文档读到末尾。"""
        self._unlock()
        p = self._write("media/c.bin", b"abcdef" * 100)
        runtime.encrypt_if_vaulted(p)
        with EncryptedFileReader(p, self.store) as rd:
            with self.assertRaises(ValueError):
                list(rd.iter_range(0, 100, out_chunk=-1))
            got = b"".join(rd.iter_range(0, -1))
            self.assertEqual(got, b"abcdef" * 100)


# --------------------------------------------------------------------------- #
# V-19 读取中锁定 / 慢 I/O（T-36 / T-37）
# --------------------------------------------------------------------------- #
class ReaderAbortSec(SecBase):
    def test_t36_lock_mid_stream_aborts(self):
        """T-36：读取过程中调用 lock() → 随后抛 VaultLocked。"""
        self._unlock()
        data = os.urandom(300 * 1024)
        p = self._write("media/big.bin", data)
        runtime.encrypt_if_vaulted(p)
        rd = EncryptedFileReader(p, self.store)
        it = rd.iter_range(0, None, out_chunk=64 * 1024)
        first = next(it)
        self.assertEqual(len(first), 64 * 1024)
        runtime.lock(self.root)
        with self.assertRaises(VaultLocked):
            list(it)
        rd.close()

    def test_t37_lock_returns_fast_under_slow_read(self):
        """T-37：lock() 不等待慢 I/O，100ms 内返回。"""
        self._unlock()
        p = self._write("media/big2.bin", os.urandom(200 * 1024))
        runtime.encrypt_if_vaulted(p)
        rd = EncryptedFileReader(p, self.store)
        # 模拟慢读：替换 _read_slice 为阻塞
        orig = rd._read_slice
        entered = threading.Event()
        release = threading.Event()

        def slow_slice(start, length):
            entered.set()
            release.wait(2.0)
            return orig(start, length)

        rd._read_slice = slow_slice
        t = threading.Thread(target=lambda: list(rd.iter_range(0, None,
                                                               out_chunk=64 * 1024)))
        t.start()
        entered.wait(2.0)
        t0 = time.monotonic()
        runtime.lock(self.root)
        elapsed = time.monotonic() - t0
        release.set()
        t.join()
        self.assertLess(elapsed, 0.1)
        self.assertTrue(rd._aborted)
        rd.close()


# --------------------------------------------------------------------------- #
# V-20 connect_read 保护与 open_a_db 断言（T-38 / T-39）
# --------------------------------------------------------------------------- #
class MediaStoreGuardsSec(unittest.TestCase):
    def test_t38_connect_read_without_vault_deps(self):
        """T-38：vault 依赖未安装时 connect_read 不抛 AttributeError。"""
        tmp = Path(tempfile.mkdtemp(prefix="vault_nodep_"))
        db = tmp / "media.sqlite"
        try:
            with mock.patch.object(ml, "vault_runtime", None):
                conn = ml.connect_read(db)
                try:
                    conn.execute("CREATE TABLE IF NOT EXISTS t(x)")
                    conn.commit()
                finally:
                    conn.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_t39_open_a_db_rejects_media_db(self):
        """T-39：open_a_db 传 media.sqlite → ValueError。"""
        tmp = Path(tempfile.mkdtemp(prefix="vault_a_"))
        try:
            with self.assertRaises(ValueError):
                ml.open_a_db(tmp / "media.sqlite")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# V-17 root_of TTL 复核（T-42）
# --------------------------------------------------------------------------- #
class RootCacheTtlSec(unittest.TestCase):
    def test_t42_new_vault_detected_after_ttl(self):
        """T-42：缓存“明文”后，进程内创建 .vault，TTL 过后 root_of 识别为加密库。"""
        tmp = Path(tempfile.mkdtemp(prefix="vault_ttl_"))
        root = tmp / "lib"
        root.mkdir()
        try:
            runtime._roots.clear()
            runtime._stores.clear()
            runtime._roots_checked.clear()
            p = root / "media" / "a.bin"
            p.parent.mkdir(parents=True)
            p.write_bytes(b"x")
            # 首次判定为明文（缓存 None）
            self.assertIsNone(runtime.root_of(p))
            # 模拟服务运行期间用 CLI 新建 .vault
            st = VaultStore(root)
            st.create(PW)
            st.lock()
            # TTL 内仍按缓存返回 None
            self.assertIsNone(runtime.root_of(p))
            # 等价于 TTL(5s) 过期：把该目录的复核时间戳回拨
            for k in list(runtime._roots_checked):
                runtime._roots_checked[k] = 0.0
            self.assertEqual(runtime.root_of(p), root.resolve())
        finally:
            runtime._stores.clear()
            runtime._roots.clear()
            runtime._roots_checked.clear()
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# V-23 chunk_size 白名单（T-43）
# --------------------------------------------------------------------------- #
class ChunkSizeSec(unittest.TestCase):
    def test_t43_chunk_size_64mib_rejected(self):
        """T-43：chunk_size=64MiB 的头被白名单拒绝。"""
        import struct
        body = bytearray(vfmt.pack_header_body(
            100, os.urandom(16), os.urandom(16), os.urandom(48),
            chunk_size=1024 * 1024))
        # 覆写 chunk_size（偏移 12：magic8+hdr_len2+version2）
        struct.pack_into(">I", body, 12, 64 * 1024 * 1024)
        raw = bytes(body) + os.urandom(16)
        with self.assertRaises(VaultFormatError):
            vfmt.unpack_header(raw)


# --------------------------------------------------------------------------- #
# V-26 空闲自动锁定单元（T-48～T-52）
# --------------------------------------------------------------------------- #
class IdleLockUnitSec(SecBase):
    def setUp(self):
        super().setUp()
        runtime.configure_idle(60.0, 60.0)

    def tearDown(self):
        runtime.configure_idle(1800.0, 1800.0)
        super().tearDown()

    def test_t48_sealing_skipped(self):
        """T-49：mark_sealing 状态下 lock_idle 跳过，不打断迁移。"""
        self._unlock()
        runtime.mark_sealing(self.root)
        try:
            # 手动把活动时间推远
            k = runtime._key_of(self.root)
            runtime._last_activity[k] = time.monotonic() - 1000
            locked = runtime.lock_idle()
            self.assertEqual(locked, [])
            self.assertTrue(self.store.unlocked)
        finally:
            runtime.clear_sealing(self.root)

    def test_t48b_playing_skipped(self):
        """T-48：传输中（begin_play）触发 lock_idle 跳过。"""
        self._unlock()
        p = self._write("media/a.bin", b"x" * 100)
        runtime.begin_play(p)
        try:
            k = runtime._key_of(self.root)
            runtime._last_activity[k] = time.monotonic() - 1000
            self.assertEqual(runtime.lock_idle(), [])
            self.assertTrue(self.store.unlocked)
        finally:
            runtime.end_play(p)

    def test_t50_active_task_skipped(self):
        """T-50：有活跃 CancelToken 的库本轮顺延，任务结束后可锁。"""
        self._unlock()
        tok = runtime.CancelToken(self.root)
        try:
            k = runtime._key_of(self.root)
            runtime._last_activity[k] = time.monotonic() - 1000
            self.assertEqual(runtime.lock_idle(), [])
            self.assertTrue(self.store.unlocked)
        finally:
            tok.close()
        k = runtime._key_of(self.root)
        runtime._last_activity[k] = time.monotonic() - 1000
        locked = runtime.lock_idle()
        self.assertEqual(len(locked), 1)
        self.assertFalse(self.store.unlocked)

    def test_t51_idle_zero_disables(self):
        """T-51：vault_idle_seconds=0 不做任何自动锁定。"""
        self._unlock()
        runtime.configure_idle(0, 0)
        k = runtime._key_of(self.root)
        runtime._last_activity[k] = time.monotonic() - 10000
        self.assertEqual(runtime.lock_idle(), [])
        self.assertTrue(self.store.unlocked)

    def test_t52_keepalive_history_not_permanent(self):
        """T-52：keepalive 停止满阈值后正常锁定（不因历史 keepalive 永久豁免）。"""
        self._unlock()
        p = self._write("media/a.bin", b"x")
        runtime.begin_play(p)
        k = runtime._key_of(self.root)
        runtime._last_activity[k] = time.monotonic() - 1000
        self.assertEqual(runtime.lock_idle(), [])
        runtime.end_play(p)
        # end_play 重置计时；再推远即满阈值
        runtime._last_activity[k] = time.monotonic() - 1000
        self.assertEqual(len(runtime.lock_idle()), 1)
        self.assertFalse(self.store.unlocked)


# --------------------------------------------------------------------------- #
# V-27 修改密码 A 档（T-53～T-55 / T-57 / T-58）
# --------------------------------------------------------------------------- #
class ChangePasswordSec(SecBase):
    def _media_file(self):
        self._unlock()
        # > 2 个 8KiB 块，保证 on-the-fly 区间迭代有「下一块」
        data = b"\xff\xd8\xff\xe0" + os.urandom(40 * 1024)
        p = self._write("media/2026/01/a.jpg", data)
        runtime.encrypt_if_vaulted(p, sha_hint=_sha(data))
        self._cipher_b_db()
        return p, data

    def test_t53_change_password_rekeys_header(self):
        """T-53：改密码后旧口令失败、新口令成功；媒体与 B 库仍可读。"""
        p, data = self._media_file()
        header_before = (self.root / ".vault" / "vault.header").read_bytes()
        runtime.change_password(self.root, PW, NEW_PW)
        header_after = (self.root / ".vault" / "vault.header").read_bytes()
        self.assertNotEqual(header_before, header_after)
        # vault_uuid 不变（偏移 34：末 16 字节）
        self.assertEqual(header_before[34:50], header_after[34:50])
        # 锁定后旧口令失败、新口令成功
        runtime.lock(self.root)
        with self.assertRaises(WrongPassword):
            runtime.unlock(self.root, PW)
        runtime.unlock(self.root, NEW_PW)
        self.assertEqual(runtime.read_bytes(p), data)
        conn = ml.open_b_db(self.root / ml.MEDIA_DB_NAME)
        try:
            conn.execute("SELECT count(*) FROM _init").fetchone()
        finally:
            conn.close()

    def test_t54_wrong_old_password_keeps_header(self):
        """T-54：旧口令错误时改密码失败，vault.header 字节不变。"""
        self._unlock()
        hb = (self.root / ".vault" / "vault.header").read_bytes()
        with self.assertRaises(WrongPassword):
            runtime.change_password(self.root, b"wrong-old-password-xxxxx", NEW_PW)
        self.assertEqual((self.root / ".vault" / "vault.header").read_bytes(), hb)

    def test_t55_weak_new_password_keeps_header(self):
        """T-55：新口令不满足强度 → 拒绝，vault.header 不变。"""
        self._unlock()
        hb = (self.root / ".vault" / "vault.header").read_bytes()
        with self.assertRaises(Exception):
            runtime.change_password(self.root, PW, b"12345678")
        self.assertEqual((self.root / ".vault" / "vault.header").read_bytes(), hb)

    def test_t57_inflight_reader_aborted_on_password_change(self):
        """T-57：改密码后旧 epoch 的在飞 reader 下一块抛 VaultLocked。"""
        p, data = self._media_file()
        rd = EncryptedFileReader(p, self.store)
        it = rd.iter_range(0, None, out_chunk=8192)
        first = next(it)
        self.assertTrue(first)
        runtime.change_password(self.root, PW, NEW_PW)
        with self.assertRaises(VaultLocked):
            list(it)
        rd.close()

    def test_t58_cli_passwd_password_stdin(self):
        """T-58：CLI passwd --password-stdin 成功，密码不出现在命令行参数。"""
        self._unlock()
        runtime.lock(self.root)
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        proc = subprocess.run(
            [sys.executable, str(ROOT / "vault_migrate.py"), "passwd",
             str(self.root), "--password-stdin"],
            input=f"{PW.decode()}\n{NEW_PW.decode()}\n",
            capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn(NEW_PW.decode(), " ".join(proc.args))
        # 新口令可解锁
        runtime.forget(self.root)
        st = runtime.store(self.root)
        st.unlock(NEW_PW)
        self.assertTrue(st.unlocked)


if __name__ == "__main__":
    unittest.main(verbosity=2)
