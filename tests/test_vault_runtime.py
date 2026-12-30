"""保险箱服务集成层（vault.runtime）与媒体链路改造的单元测试。

覆盖方案 §5 的集成点：
  - 路径属库判定、锁定即拒绝（不回落明文）
  - B 库 SQLCipher 连接 + Row 兼容
  - index_file 三列明文语义（重导不污染 sha256、快路径命中）
  - serve_file 的明文 Content-Length / Range 206
  - 缩略图 / 视觉指纹链路读密文
  - 导出、转移、归档的解密语义
"""

import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vault import database as vault_db, runtime
from vault.encrypted_io import EncryptedFileReader
from vault.format import HEADER_LEN, looks_like_vault_file, unpack_header
from vault.vaultstore import VaultBusy, VaultLocked, VaultStore, WrongPassword

import media_store as ml

PW = b"integration-password-0123456789"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class VaultRuntimeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault_rt_"))
        self.root = self.tmp / "lib"
        self.root.mkdir()
        # 任何 save_libraries() 都必须打到临时配置，绝不覆盖仓库根的真实
        # libraries.json（否则会让网页端只剩测试用的「库A/库B」）。
        self._orig_libraries_path = ml.LIBRARIES_PATH
        ml.LIBRARIES_PATH = self.tmp / "libraries.json"
        # 清空 runtime 的路径缓存与库缓存：前一用例的临时目录已删，
        # 残留的「祖先目录 → None」缓存会让新目录被误判成明文库。
        runtime._roots.clear()
        runtime._stores.clear()
        # 用 runtime 缓存的同一个实例，避免测试里出现两套密钥状态
        self.store = runtime.store(self.root)
        self.store.create(PW)
        self.store.lock()          # 与生产一致：启动即锁定

    def tearDown(self):
        runtime.lock_all()
        runtime._stores.clear()
        runtime._roots.clear()
        ml.LIBRARIES_PATH = self._orig_libraries_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, rel: str, data: bytes) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def _unlock(self):
        runtime.unlock(self.root, PW)

    # --- 共用 fixture：造一个「A 库 + 密文 B 库行 + 密文文件」的库内对象 ---
    def _mk_library_file(self, rel, data, sha):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        a = sqlite3.connect(self.root / ml.DB_NAME)
        try:
            a.executescript(ml._A_FILES_TABLE_DDL)
            a.execute(
                "INSERT OR REPLACE INTO files(path,sha256,name,size,kind,msg_id,"
                "caption,date,mime) VALUES(?,?,?,?,?,?,?,?,?)",
                (rel, sha, Path(rel).name, len(data), "photo", 1, "",
                 "2026-01-01T00:00:00+00:00", "image/jpeg"))
            a.commit()
        finally:
            a.close()
        # V-06：库根已有 .vault ⇒ B 库必须是 SQLCipher（open_b_db 拒绝明文降级）
        b = self._open_b_cipher()
        try:
            b.execute("INSERT OR REPLACE INTO files "
                      "(path, sha256, name, size, kind, msg_id, date) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (rel, sha, Path(rel).name, len(data), "photo", 1,
                       "2026-01-01T00:00:00"))
            b.commit()
        finally:
            b.close()
        runtime.encrypt_if_vaulted(p)

    def _open_b_cipher(self):
        """打开当前库的 B 库；不存在/空时建为 SQLCipher（V-06 要求）。"""
        import sqlcipher3.dbapi2 as sc
        db = self.root / ml.MEDIA_DB_NAME
        if not db.exists() or db.stat().st_size == 0:
            conn = sc.connect(str(db))
            conn.execute(f"PRAGMA key = \"x'{self.store.db_key_hex()}'\"")
            conn.execute("CREATE TABLE IF NOT EXISTS _init(x)")
            conn.commit()
            conn.close()
        return ml.open_b_db(db)

    def _cipherize_b_db(self):
        """把库内明文 B 库转成 SQLCipher（与迁移同路径）；已是密文/不存在则直接建。"""
        import sqlcipher3.dbapi2 as sc
        db = self.root / ml.MEDIA_DB_NAME
        if db.exists() and db.stat().st_size > 0:
            if vault_db.is_vault_db(db):
                return
            enc = self.root / "_enc.sqlite"
            enc.unlink(missing_ok=True)
            key = self.store.db_key_hex()
            raw = sc.connect(str(db))
            try:
                raw.execute(
                    f"ATTACH DATABASE '{enc.as_posix()}' AS enc KEY \"x'{key}'\"")
                raw.execute("SELECT sqlcipher_export('enc')")
                raw.execute("DETACH DATABASE enc")
                raw.commit()
            finally:
                raw.close()
            for x in self.root.glob("media.sqlite-*"):
                x.unlink(missing_ok=True)
            enc.replace(db)
            return
        self._open_b_cipher().close()


class RootDetection(VaultRuntimeBase):
    def test_root_of_and_locked(self):
        p = self._write("media/2026/01/a.bin", b"x")
        self.assertEqual(runtime.root_of(p), self.root.resolve())
        self.assertTrue(runtime.is_vaulted(p))
        self.assertTrue(runtime.is_locked(p))
        # 库外路径不受影响
        outside = self.tmp / "outside.bin"
        outside.write_bytes(b"y")
        self.assertIsNone(runtime.root_of(outside))
        self.assertFalse(runtime.is_locked(outside))

    def test_locked_refuses_reads(self):
        """V-09：锁定状态 plain_size 也必须抛 VaultLocked（此前可读头元数据）。"""
        p = self._write("media/a.bin", os.urandom(5000))
        self._unlock()
        runtime.seal_inplace(p, runtime.store(self.root))  # 直接加密（store 已解锁）
        # 造一个真正的加密 B 库（否则 open_b_db 会按明文新建，无从谈解锁）
        from sqlcipher3 import dbapi2 as sc
        db = self.root / ml.MEDIA_DB_NAME
        conn = sc.connect(str(db))
        conn.execute(f"PRAGMA key = \"x'{self.store.db_key_hex()}'\"")
        conn.execute("CREATE TABLE t(a)")
        conn.commit()
        conn.close()
        runtime.lock(self.root)
        runtime.forget(self.root)
        with self.assertRaises(VaultLocked):
            runtime.open_media(p)
        with self.assertRaises(VaultLocked):
            ml.open_b_db(db)                             # B 库：锁定即拒绝
        # V-09：锁定状态下 plain_size 也不得读头元数据
        with self.assertRaises(VaultLocked):
            runtime.plain_size(p)

    def test_unlock_and_roundtrip(self):
        data = os.urandom(3 * 1024 * 1024 + 17)
        p = self._write("media/big.bin", data)
        # 先解锁才能加密
        self._unlock()
        res = runtime.encrypt_if_vaulted(p, sha_hint=_sha(data))
        self.assertIsNotNone(res)
        self.assertTrue(looks_like_vault_file(p))
        self.assertEqual(runtime.plain_size(p), len(data))
        # 锁上后重新解锁读回
        runtime.lock(self.root)
        runtime.forget(self.root)
        self._unlock()
        self.assertEqual(runtime.read_bytes(p), data)
        self.assertEqual(runtime.sha256_plain_file(p), _sha(data))

    def test_unlock_wrong_password_after_unlocked(self):
        """方案 §5.6：已解锁状态下错密码必须 401，不得短路通过。"""
        runtime.unlock(self.root, PW)
        with self.assertRaises(WrongPassword):
            runtime.unlock(self.root, b"wrong-password-xxxxxxxxxxxxxxxx")
        self.assertTrue(runtime.store(self.root).unlocked)


class DatabaseLayer(VaultRuntimeBase):
    def test_open_db_on_cipher(self):
        self._unlock()
        db = self.root / "media.sqlite"
        # 用 sqlcipher 建一个加密库
        from sqlcipher3 import dbapi2 as sc
        conn = sc.connect(str(db))
        conn.execute(f"PRAGMA key = \"x'{self.store.db_key_hex()}'\"")
        conn.execute("CREATE TABLE t(a TEXT)")
        conn.execute("INSERT INTO t VALUES('hi')")
        conn.commit()
        conn.close()

        self.assertTrue(vault_db.is_vault_db(db))
        rconn = runtime.open_db(db)
        try:
            self.assertIsInstance(rconn.row_factory, type(sc.Row))
            self.assertEqual(rconn.execute("SELECT a FROM t").fetchone()[0], "hi")
            self.assertEqual(rconn.execute("SELECT a FROM t").fetchone()["a"], "hi")
        finally:
            rconn.close()

    def test_plain_db_unchanged(self):
        # V-06：库根有 .vault 时，只有 index.sqlite（A 库）允许明文直连
        db = self.root / ml.DB_NAME
        conn = runtime.open_db(db)
        try:
            self.assertIs(conn.row_factory, sqlite3.Row)
        finally:
            conn.close()


class IndexFileSemantics(VaultRuntimeBase):
    """方案 §5.4：加密库里 size / sha256 / mtime 三列必须保持明文语义。"""

    def setUp(self):
        super().setUp()
        self._unlock()
        # V-06：加密库内 B 库必须是 SQLCipher，先建一个空的口令库再打开
        db = self.root / ml.MEDIA_DB_NAME
        if not vault_db.is_vault_db(db):
            from sqlcipher3 import dbapi2 as sc
            c = sc.connect(str(db))
            c.execute(f"PRAGMA key = \"x'{self.store.db_key_hex()}'\"")
            c.execute("CREATE TABLE IF NOT EXISTS _init(x)")
            c.commit()
            c.close()
        self.conn = ml.open_b_db(db)

    def tearDown(self):
        self.conn.close()
        super().tearDown()

    def _item(self, name: str, data: bytes) -> dict:
        return {"file_name": name, "mime": "image/jpeg", "kind": "photo",
                "id": 1, "grouped_id": None, "caption": "", "date": "2026-01-01",
                "tags": ["t"], "width": 1, "height": 1}

    def test_sha256_size_mtime_stay_plain(self):
        import asyncio
        data = os.urandom(200_000)
        p = self._write("media/2026/01/x.jpg", data)
        item = self._item("x.jpg", data)
        sha, dup = asyncio.run(ml.index_file(self.conn, self.root, p,
                                            "media/2026/01/x.jpg", item))
        self.assertEqual(sha, _sha(data))
        self.assertFalse(dup)
        row = self.conn.execute(
            "SELECT sha256, size, mtime FROM files WHERE path=?",
            ("media/2026/01/x.jpg",)).fetchone()
        self.assertEqual(row[0], _sha(data))
        self.assertEqual(row[1], len(data))         # 明文大小，不是密文大小
        self.assertAlmostEqual(row[2], p.stat().st_mtime, places=3)

        # 重导一次：快路径（path+size+mtime）必须命中，sha 不变、不产生新行
        sha2, dup2 = asyncio.run(ml.index_file(self.conn, self.root, p,
                                             "media/2026/01/x.jpg", item))
        self.assertEqual(sha2, _sha(data))
        self.assertTrue(dup2)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_hardlink_group_not_broken(self):
        """同内容两条 path 是硬链接；加密后仍必须同 inode。"""
        data = os.urandom(50_000)
        a = self._write("media/g/a.jpg", data)
        b = self.root / "media/g/b.jpg"
        os.link(a, b)
        self.conn.execute(
            "INSERT INTO files(path, sha256, name, size, kind, msg_id, mtime) "
            "VALUES(?,?,?,?,?,?,?)",
            ("media/g/a.jpg", _sha(data), "a.jpg", len(data), "photo", 1, 1.0))
        self.conn.commit()
        runtime.seal_group([a, b], sha_hint=_sha(data))
        self.assertEqual(a.stat().st_ino, b.stat().st_ino)
        self.assertTrue(looks_like_vault_file(a))
        with EncryptedFileReader(a, self.store) as rd:
            self.assertEqual(rd.read_at(0, None), data)


class ServeSemantics(VaultRuntimeBase):
    """方案 §5.1：Content-Length 用 plain_size；Range 206 走解密流。"""

    def test_plain_size_and_range(self):
        data = bytes(range(256)) * 4000      # 1 MB 有序数据，便于比对区间
        p = self._write("media/v.mp4", data)
        self._unlock()
        runtime.encrypt_if_vaulted(p)
        # Content-Length 基准
        self.assertEqual(runtime.plain_size(p), len(data))
        cipher_len = p.stat().st_size
        self.assertGreater(cipher_len, len(data))
        self.assertEqual(unpack_header(p.read_bytes()[:HEADER_LEN]).plain_size, len(data))
        # Range 读取与明文切片一致
        fh = runtime.open_media(p)
        try:
            fh.seek(1000)
            self.assertEqual(fh.read(500), data[1000:1500])
            self.assertEqual(fh.tell(), 1500)
        finally:
            fh.close()
        with EncryptedFileReader(p, self.store) as rd:
            self.assertEqual(rd.read_at(4096, 4096), data[4096:8192])

    def test_readinto(self):
        data = os.urandom(10_000)
        p = self._write("media/r.bin", data)
        self._unlock()
        runtime.encrypt_if_vaulted(p)
        buf = bytearray(3000)
        with EncryptedFileReader(p, self.store) as rd:
            self.assertEqual(rd.readinto(buf), 3000)
            self.assertEqual(bytes(buf), data[:3000])
            rest = rd.read()
            self.assertEqual(rest, data[3000:])


class ThumbChain(VaultRuntimeBase):
    """方案 §5.3 / §5.7：缩略图与视觉指纹必须读密文源。"""

    def test_thumb_extract_and_dhash(self):
        try:
            from PIL import Image
        except Exception:
            self.skipTest("no Pillow")
        import thumbs
        import visual_dedup

        buf = io.BytesIO()
        Image.new("RGB", (800, 600), (30, 120, 200)).save(buf, "PNG")
        data = buf.getvalue()
        src = self._write("media/p.png", data)
        self._unlock()
        runtime.encrypt_if_vaulted(src)
        self.assertTrue(looks_like_vault_file(src))

        dest = self.root / ".thumbs" / "abc.thumb"
        dest.parent.mkdir(parents=True, exist_ok=True)
        ok, reason = thumbs.extract_frame(src, dest)
        self.assertTrue(ok, reason)
        self.assertTrue(looks_like_vault_file(dest), "缩略图必须以密文落盘")
        thumb_bytes = runtime.read_bytes(dest)
        self.assertTrue(thumb_bytes.startswith(b"\xff\xd8"))
        self.assertIsNotNone(visual_dedup.image_size(dest))
        sig = visual_dedup.compute_dhash(dest)
        self.assertEqual(len(sig), 8)

    def test_pdf_thumb_memory_input(self):
        try:
            import pypdfium2  # noqa: F401
        except Exception:
            self.skipTest("no pypdfium2")
        import thumbs
        pdf = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
               b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
               b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
               b"trailer<</Root 1 0 R>>")
        src = self._write("media/d.pdf", pdf)
        self._unlock()
        runtime.encrypt_if_vaulted(src)
        dest = self.root / ".thumbs" / "d.thumb"
        dest.parent.mkdir(parents=True, exist_ok=True)
        ok, reason = thumbs.extract_frame(src, dest)
        # 后端能正常解析的最小 PDF 才可能成功；失败也必须是「可解释原因」而非崩溃
        self.assertIn(reason, ("", "decode_failed", "no_pdf_backend", "no_pillow"))


class ExportTransfer(VaultRuntimeBase):
    """方案 §5.8：加密库对外必须还原明文，对内必须落密文。"""

    def test_export_decrypts(self):
        data = os.urandom(100_000)
        src = self._write("media/e.jpg", data)
        self._unlock()
        runtime.encrypt_if_vaulted(src)
        out = self.tmp / "export" / "e.jpg"
        out.parent.mkdir(parents=True)
        runtime.copy_file(src, out)
        self.assertFalse(looks_like_vault_file(out))
        self.assertEqual(out.read_bytes(), data)
        self.assertAlmostEqual(out.stat().st_mtime, src.stat().st_mtime, places=3)

    def test_transfer_into_vault_seals(self):
        # 明 → 密
        plain_root = self.tmp / "plain_lib" / "media"
        plain_root.mkdir(parents=True)
        src = plain_root / "t.jpg"
        data = os.urandom(70_000)
        src.write_bytes(data)
        dst = self.root / "media" / "t.jpg"
        dst.parent.mkdir(parents=True, exist_ok=True)
        self._unlock()
        runtime.copy_file(src, dst)
        self.assertTrue(looks_like_vault_file(dst))
        self.assertEqual(runtime.read_bytes(dst), data)
        # 密 → 明
        back = self.tmp / "back.jpg"
        runtime.copy_file(dst, back)
        self.assertFalse(looks_like_vault_file(back))
        self.assertEqual(back.read_bytes(), data)

    def test_move_within_vault_is_rename(self):
        data = os.urandom(20_000)
        src = self._write("media/m1.jpg", data)
        self._unlock()
        runtime.encrypt_if_vaulted(src)
        dst = self.root / "media" / "m2.jpg"
        runtime.move_file(src, dst)
        self.assertFalse(src.exists())
        self.assertTrue(looks_like_vault_file(dst))
        self.assertEqual(runtime.read_bytes(dst), data)


class ArchiveAccess(VaultRuntimeBase):
    def test_plain_temp_for_bz(self):
        """归档时加密成员必须先解密到临时目录（bz.exe 只认路径）。"""
        import archive
        data = os.urandom(30_000)
        src = self._write("media/a.jpg", data)
        self._unlock()
        runtime.encrypt_if_vaulted(src)
        # 模拟 pack_archive 的解密落盘步骤
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "media" / "a.jpg"
            dst.parent.mkdir(parents=True)
            runtime.copy_plain_to(src, dst)
            self.assertEqual(dst.read_bytes(), data)
        self.assertTrue(hasattr(archive, "pack_archive"))


class ExemptDirs(VaultRuntimeBase):
    """方案 §5.5：库根下的工具目录（archives/、restore/）不参与加密。"""

    def test_exempt_dirs_are_not_sealed(self):
        self._unlock()
        # V-07：archives/ 仅 .bz/.bz.sha256/.sha256 豁免；其余目录仍整目录豁免
        for rel in ("archives/pkg.bz", "archives/pkg.bz.sha256",
                    "restore/pkg.zip", ".cache/x.tmp", "logs/run.log"):
            p = self._write(rel, b"plain-bytes")
            self.assertTrue(runtime.is_vaulted(p))
            self.assertTrue(runtime.is_exempt(p), rel)
            self.assertIsNone(runtime.encrypt_if_vaulted(p))
            self.assertFalse(looks_like_vault_file(p), rel)
            self.assertEqual(p.read_bytes(), b"plain-bytes")

    def test_media_and_thumbs_are_sealed(self):
        self._unlock()
        for rel in ("media/2026/01/a.jpg", ".thumbs/abc.thumb", "media/archives/a.jpg"):
            p = self._write(rel, os.urandom(2048))
            plain = p.read_bytes()
            self.assertFalse(runtime.is_exempt(p), rel)   # 只豁免库根第一层
            self.assertIsNotNone(runtime.encrypt_if_vaulted(p))
            self.assertTrue(looks_like_vault_file(p), rel)
            self.assertEqual(runtime.read_bytes(p), plain)
            self.assertEqual(runtime.plain_size(p), 2048)

    def test_copy_file_into_exempt_dir_stays_plain(self):
        self._unlock()
        src = self._write("media/a.bin", b"x" * 1000)
        runtime.encrypt_if_vaulted(src)
        dst = self.root / "archives" / "a.bz"
        dst.parent.mkdir(parents=True, exist_ok=True)
        runtime.copy_file(src, dst)
        self.assertFalse(looks_like_vault_file(dst))
        self.assertEqual(dst.read_bytes(), b"x" * 1000)

    def test_preflight_registers_exempt_dirs(self):
        from vault import migrate as vm
        (self.root / "archives").mkdir()
        (self.root / "archives" / "p.bz").write_bytes(b"z")
        (self.root / "restore").mkdir()
        report = vm.preflight(self.root)
        names = {d["name"] for d in report.exempt_dirs}
        # V-07：EXEMPT_DIR_NAMES 不再含 archives（仅后缀白名单放行）
        self.assertIn("restore", names)
        self.assertNotIn("archives", names)
        # 豁免目录里的文件不会被当成待加密对象
        for g in report.groups:
            for p in g.paths:
                self.assertNotIn("archives", Path(p).parts)
                self.assertNotIn("restore", Path(p).parts)


class SessionCancel(VaultRuntimeBase):
    """方案 §5.6：锁定瞬间取消在飞读取流，已打开的读取器不再吐明文。"""

    def test_reader_stops_after_relock(self):
        self._unlock()
        data = os.urandom(3 * 1024 * 1024)
        p = self._write("media/big.bin", data)
        runtime.encrypt_if_vaulted(p)
        from vault.encrypted_io import EncryptedFileReader
        rd = EncryptedFileReader(p, self.store)
        try:
            first = rd.read(1024)
            self.assertEqual(first, data[:1024])
            runtime.lock(self.root)          # 中途锁定 → 纪元递增
            with self.assertRaises(VaultLocked):
                rd.read(1024)
        finally:
            rd.close()

    def test_cancel_token_fires_on_lock(self):
        seen = []
        token = runtime.CancelToken()
        runtime.on_lock(lambda root: seen.append(("lock", root)))
        try:
            self.assertFalse(token.should_stop())
            self._unlock()
            runtime.lock(self.root)
            self.assertTrue(token.should_stop())
            self.assertEqual(seen[-1], ("lock", self.root))
        finally:
            token.close()

    def test_cancel_token_close_unregisters(self):
        token = runtime.CancelToken()
        token.close()
        self._unlock()
        runtime.lock(self.root)
        self.assertFalse(token.stopped)   # 注销后不再被锁定事件置位


class SealingIsolation(VaultRuntimeBase):
    """网页端就地加密：该库全程不可读写，其它库（含其它库根的存储层）不受影响。

    这是「加密中切到 A 库一片空白、切到 B 库正常」的直接保障：加密中的库靠
    runtime.mark_sealing 注册，凡是碰它的读写都抛 VaultBusy，不能靠解锁绕过。
    """

    def setUp(self):
        super().setUp()
        # 另外一个独立明文库：A 加密期间它必须完全正常
        self.other = self.tmp / "other"
        self.other.mkdir()
        self._b = self.root / ml.MEDIA_DB_NAME   # 注意：此时 root 已是加密库
        ml.save_libraries([
            {"id": "liba0001", "name": "库A", "path": str(self.root)},
            {"id": "libb0001", "name": "库B", "path": str(self.other)},
        ], "liba0001")

    def tearDown(self):
        runtime.clear_sealing(self.root)
        super().tearDown()

    def test_sealing_blocks_only_that_library(self):
        p = self._write("media/a.bin", b"x" * 100)
        db = self.root / ml.MEDIA_DB_NAME
        runtime.mark_sealing(self.root)

        # 该库：媒体、B 库、连接层全部拒绝（解锁也没用）
        self.assertTrue(runtime.is_sealing(p))
        self.assertTrue(runtime.is_sealing(db))
        self.assertTrue(runtime.is_sealing(self.root))
        with self.assertRaises(VaultBusy):
            runtime.open_media(p)
        with self.assertRaises(VaultBusy):
            runtime.open_db(db)
        with self.assertRaises(VaultBusy):
            ml.open_b_db(db)
        with self.assertRaises(VaultBusy):
            ml.connect_read(db)
        self._unlock()                       # 已解锁也不放行
        with self.assertRaises(VaultBusy):
            runtime.open_media(p)
        with self.assertRaises(VaultBusy):
            runtime.encrypt_if_vaulted(p)    # 写入类同样拒绝

        # 其它库：路径判定与连接层都完全正常
        other_file = self.other / "media" / "b.bin"
        other_file.parent.mkdir(parents=True)
        other_file.write_bytes(b"y" * 50)
        self.assertFalse(runtime.is_sealing(other_file))
        self.assertEqual(runtime.read_bytes(other_file), b"y" * 50)
        other_db = self.other / ml.MEDIA_DB_NAME
        ml.open_b_db(other_db).close()
        ml.connect_read(other_db).close()

    def test_online_libraries_skips_sealing(self):
        """聚合视图（library=all）跳过加密中的库，而不是整体报错。"""
        ml.open_b_db(self.other / ml.MEDIA_DB_NAME).close()
        ids = {l["id"] for l in ml.online_libraries()}
        self.assertIn("libb0001", ids)
        runtime.mark_sealing(self.root)
        ids = {l["id"] for l in ml.online_libraries()}
        self.assertEqual(ids, {"libb0001"})
        runtime.clear_sealing(self.root)
        self.assertIn("liba0001", {l["id"] for l in ml.online_libraries()})

    def test_forget_paths_keeps_unlocked_store(self):
        """就地加密后只清路径缓存：库立刻被认成加密库，且不必重新输密码。

        用一个独立的明文库模拟「加密前已被缓存成明文」的状态。
        """
        p = self.other / "media" / "c.bin"
        p.parent.mkdir(parents=True)
        p.write_bytes(b"z" * 10)
        self.assertIsNone(runtime.root_of(p))      # 加密前：明文判断被缓存
        st = runtime.store(self.other)
        st.create(PW)                              # 相当于网页端刚建好 .vault
        runtime.forget_paths(self.other)
        try:
            self.assertEqual(runtime.root_of(p), self.other.resolve())
            self.assertTrue(runtime.store(self.other).unlocked)
            # V-08：加密库内不允许明文读取；加密后再读
            runtime.encrypt_if_vaulted(p)
            self.assertTrue(looks_like_vault_file(p))
            self.assertEqual(runtime.read_bytes(p), b"z" * 10)
        finally:
            st.lock()
            runtime._stores.pop(str(self.other.resolve()), None)
            runtime.forget(self.other)


class Workflows(VaultRuntimeBase):
    """加密库上的四条业务链路：导入文件夹 / 导入下载 / 按标签导出 / 冷归档+还原。

    这些是最容易被「明文语义假设」破坏的入口（方案 §5.2 / §5.4 / §5.5 / §5.8）。
    """

    def _b(self):
        # V-06：库内 B 库必须是 SQLCipher，首次调用先建密文库
        self._open_b_cipher().close()
        return ml.open_b_db(self.root / ml.MEDIA_DB_NAME)

    def _seed(self, n=3, tag="旅行"):
        import asyncio
        import import_media as im
        inbox = self.tmp / "inbox"
        inbox.mkdir(exist_ok=True)
        files = []
        for i in range(n):
            f = inbox / f"p{i}.jpg"
            f.write_bytes(b"JPEG" + bytes([i]) * 4000)
            files.append(f)
        conn = self._b()
        out = []
        try:
            for i, f in enumerate(files):
                out.append(asyncio.run(im._import_one(
                    conn, self.root, f, source_action="keep",
                    tags=[tag, f"{tag}/日本"], caption="", grouped_id=0, idx=i,
                    cfg={})))
            conn.commit()   # 单文件入口不 commit，批量入口 import_files 统一提交
        finally:
            conn.close()
        return [r for r in out if r]

    def test_import_folder_seals_and_records_plain(self):
        self._unlock()
        rows = self._seed()
        self.assertEqual(len(rows), 3)
        conn = self._b()
        try:
            for r in rows:
                p = self.root / r["path"]
                self.assertTrue(looks_like_vault_file(p), r["path"])
                row = conn.execute(
                    "SELECT sha256, size FROM files WHERE path=?",
                    (r["path"],)).fetchone()
                self.assertEqual(row[0], r["sha256"])
                self.assertEqual(row[1], runtime.plain_size(p))   # 明文大小
        finally:
            conn.close()

    def test_export_by_tag_is_plain(self):
        import export_media as xm
        self._unlock()
        rows = self._seed()
        conn = self._b()
        try:
            plan = xm.build_export_plan(conn, self.root, ["旅行"], str(self.tmp / "out"))
            self.assertEqual(plan["totals"]["contents"], 3)
            res = xm.run_export(plan, mode="cp", target=self.tmp / "out")
            self.assertEqual(res["exported"], 3)
            self.assertEqual(res["failed"], [])
        finally:
            conn.close()
        for e in plan["entries"]:
            f = self.tmp / "out" / e["dst_rel"]
            self.assertFalse(looks_like_vault_file(f), e["dst_rel"])
            self.assertTrue(f.read_bytes().startswith(b"JPEG"))

    def test_cold_archive_decrypts_and_restore_reseals(self):
        import archive as arc
        self._unlock()
        rows = self._seed()
        conn = self._b()
        try:
            # 用 zip 冒充 bz：只验证「解密来源 + 还原后重新加密」这条语义链
            import zipfile
            packed = {}

            def fake_pack(bz_exe, plan, library_root, staging_dir, password, *, emit=None):
                staging_dir = Path(staging_dir)
                staging_dir.mkdir(parents=True, exist_ok=True)
                zp = staging_dir / plan["name"]
                with zipfile.ZipFile(zp, "w") as zf:
                    zf.writestr("manifest.json", json.dumps(
                        arc.build_manifest(plan), ensure_ascii=False))
                    for e in plan["entries"]:
                        src = Path(library_root) / e["member_path"]
                        # 关键断言：打包取到的是明文
                        data = (runtime.read_bytes(src) if looks_like_vault_file(src)
                                else src.read_bytes())
                        zf.writestr(e["member_path"].replace("\\", "/"), data)
                packed["zp"] = zp
                return {"archive_id": plan["archive_id"], "name": plan["name"],
                        "zip_path": str(zp), "sha256": arc.sha256_file(zp),
                        "size": zp.stat().st_size, "file_count": len(plan["entries"]),
                        "manifest": arc.build_manifest(plan)}

            orig_pack, orig_run = arc.pack_archive, arc._run_bz
            arc.pack_archive = fake_pack

            def fake_run_bz(args, cwd):
                cmd = str(args[1])
                out = next((Path(str(a)[3:]) for a in args if str(a).startswith("-o:")),
                           Path(cwd))
                zp = next(Path(a) for a in args if str(a).lower().endswith(".zip"))
                if cmd == "x":
                    names = [str(a) for a in args
                             if not str(a).startswith("-")
                             and not str(a).lower().endswith(".zip")
                             and a not in (args[0], "x")]
                    with zipfile.ZipFile(zp) as zf:
                        all_names = zf.namelist()
                        for n in names:
                            hit = n if n in all_names else next(
                                (x for x in all_names
                                 if x.replace("\\", "/") == n.replace("\\", "/")), None)
                            self.assertIsNotNone(hit, n)
                            dst = out / n.replace("\\", "/")
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            dst.write_bytes(zf.read(hit))
                elif cmd == "t":
                    with zipfile.ZipFile(zp):
                        pass

            arc._run_bz = fake_run_bz
            try:
                summary = arc.run_archive(self.root, conn,
                                          {"archive_password": "pw"}, self.tmp / "bz",
                                          months=0, tags=["旅行"])
            finally:
                arc.pack_archive, arc._run_bz = orig_pack, orig_run

            self.assertEqual(len(summary["packages"]), 1)
            self.assertEqual(summary["removed_files"], 3)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM files WHERE state='cold'").fetchone()[0], 3)
            self.assertEqual([p for p in (self.root / "media").rglob("*") if p.is_file()], [])

            # 还原：包已在 archives/，挪到 restore/ 后执行
            pkg = summary["packages"][0]
            rd = arc.restore_dir_of(self.root)
            rd.mkdir(parents=True, exist_ok=True)
            for f in (self.root / arc.ARCHIVES_DIR_NAME).glob(pkg["name"] + "*"):
                shutil.move(str(f), str(rd / f.name))
            plan = arc.collect_restore_plan(conn, archive_id=pkg["archive_id"])

            arc._run_bz = fake_run_bz
            try:
                res = arc.execute_restore(conn, self.root, None, "pw", plan,
                                          delete_source=True)
            finally:
                arc._run_bz = orig_run
            self.assertEqual(res["files"], 3)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM files WHERE state!='local'").fetchone()[0], 0)
            for rel in (r["path"] for r in rows):
                p = self.root / rel
                self.assertTrue(p.is_file(), rel)
                self.assertTrue(looks_like_vault_file(p), rel)   # 还原后重新加密
        finally:
            conn.close()

    def test_ingest_download_seals_media_and_thumb(self):
        import sync_to_media as sm
        self._unlock()
        # V-06：加密库内 B 库必须先建为 SQLCipher（生产里是已迁移库）
        self._open_b_cipher().close()
        src = self.tmp / "tdlib_down"
        src.mkdir()
        data = b"JPEG" + b"\x00" * 5000
        rel = "media/2026/01/a.jpg"
        (src / rel).parent.mkdir(parents=True)
        (src / rel).write_bytes(data)
        sha = _sha(data)
        thumb = ml.thumb_path(src, sha)
        thumb.parent.mkdir(parents=True, exist_ok=True)
        thumb.write_bytes(b"THUMB" * 100)

        a = sqlite3.connect(src / ml.DB_NAME)
        a.executescript(ml._A_FILES_TABLE_DDL)
        a.executescript("CREATE TABLE IF NOT EXISTS deleted_messages ("
                        "msg_id INTEGER PRIMARY KEY, deleted_at TEXT);")
        a.execute("INSERT INTO files(path,sha256,name,size,kind,msg_id,caption,date,mime)"
                  " VALUES(?,?,?,?,?,?,?,?,?)",
                  (rel, sha, "a.jpg", len(data), "photo", 1, "",
                   "2026-01-02T00:00:00+00:00", "image/jpeg"))
        a.commit()
        a.close()
        with (src / sm.MESSAGES_NAME).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": 1, "date": "2026-01-02T00:00:00+00:00",
                                 "kind": "photo", "file": {"path": rel}}) + "\n")

        summary = sm.run_ingest(src, {"id": "L1", "name": "L1", "path": str(self.root)},
                                move=True)
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["failed"], [])
        conn = self._b()
        try:
            row = conn.execute("SELECT path, sha256, size FROM files").fetchone()
            self.assertEqual(row[1], sha)
            self.assertEqual(row[2], len(data))          # 明文大小
        finally:
            conn.close()
        dst = self.root / rel
        self.assertTrue(looks_like_vault_file(dst))
        self.assertEqual(runtime.read_bytes(dst), data)
        t = ml.thumb_path(self.root, sha)
        self.assertTrue(t.is_file())
        self.assertTrue(looks_like_vault_file(t))
        self.assertEqual(runtime.read_bytes(t), b"THUMB" * 100)

    def test_media_service_tagging_on_cipher(self):
        """批量打标签/合集/版本/统计走 B 库：加密连接下必须可用。"""
        import media_service as svc
        self._unlock()
        rows = self._seed(1, tag="原始")
        sha = rows[0]["sha256"]
        orig_get, orig_db = svc.ml.get_library, svc.ml.library_db_path
        svc.ml.get_library = lambda lid=None: {"id": "L1", "name": "L1",
                                              "path": str(self.root)}
        svc.ml.library_db_path = lambda lib: self.root / ml.MEDIA_DB_NAME
        try:
            self.assertEqual(svc.update_tags(
                [{"library_id": "L1", "sha256": sha}], ["新标签"], [])["updated"], 1)
            self.assertTrue(any(c["tag"] == "新标签" for c in svc.tag_counts("L1")))
            self.assertEqual(svc.create_collection("L1", "合集")["name"], "合集")
            self.assertEqual(svc.update_collection(
                [{"library_id": "L1", "sha256": sha}], [1], [])["updated"], 1)
            self.assertEqual(len(svc.tag_versions("L1")), 1)
            self.assertEqual(svc.stats("L1")["files"], 1)
        finally:
            svc.ml.get_library, svc.ml.library_db_path = orig_get, orig_db


class Tooling(VaultRuntimeBase):
    """加密库上的运维工具：库迁移 / 账本备份 / 排障 / 明文专用工具拒绝。"""

    def _init_cipher_target(self, root: Path) -> VaultStore:
        """建目标加密库：先建 .vault，再把 B 库初始化成 SQLCipher（V-06 要求）。"""
        st = runtime.store(root)
        st.create(PW)
        st.unlock(PW)
        self._init_empty_b_db(root, st)
        return st

    def _init_empty_b_db(self, root: Path, st: VaultStore) -> None:
        import sqlcipher3.dbapi2 as sc
        db = root / ml.MEDIA_DB_NAME
        if db.exists() and db.stat().st_size > 0:
            return
        c = sc.connect(str(db))
        c.execute(f"PRAGMA key = \"x'{st.db_key_hex()}'\"")
        c.execute("CREATE TABLE IF NOT EXISTS _init(x)")
        c.commit()
        c.close()

    def test_migrate_cipher_to_cipher(self):
        """加密库 → 加密库：目标仍是密文，sha256 按明文比对不再误报失败。"""
        import migrate_library as mlib
        self._unlock()
        data = b"JPEG" + b"\x00" * 8000
        sha = _sha(data)
        src_rel = "media/2026/01/a.jpg"
        self._mk_library_file(src_rel, data, sha)
        dst_root = self.tmp / "dst"
        dst_root.mkdir()
        self._init_cipher_target(dst_root)

        mlib.run_migration(str(self.root), str(dst_root), copy=True,
                           update_cfg=False, verify_hash=True,
                           log_cb=lambda m: None)
        tgt = dst_root / src_rel
        self.assertTrue(looks_like_vault_file(tgt))
        self.assertEqual(runtime.read_bytes(tgt), data)
        conn = ml.open_b_db(dst_root / ml.MEDIA_DB_NAME)
        try:
            row = conn.execute("SELECT sha256, size FROM files").fetchone()
            self.assertEqual(row[0], sha)          # 明文 sha
            self.assertEqual(row[1], len(data))    # 明文 size
        finally:
            conn.close()

    def test_migrate_thumb_stays_sealed(self):
        import migrate_library as mlib
        self._unlock()
        data = b"JPEG" + b"\x00" * 2000
        sha = _sha(data)
        rel = "media/2026/01/c.jpg"
        self._mk_library_file(rel, data, sha)
        tp = ml.thumb_path(self.root, sha)
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_bytes(b"THUMB" * 40)
        runtime.encrypt_if_vaulted(tp)

        dst_root = self.tmp / "thumb_dst"
        dst_root.mkdir()
        self._init_cipher_target(dst_root)
        mlib.run_migration(str(self.root), str(dst_root), copy=True,
                           update_cfg=False, log_cb=lambda m: None)
        t2 = ml.thumb_path(dst_root, sha)
        self.assertTrue(t2.is_file())
        self.assertTrue(looks_like_vault_file(t2))
        self.assertEqual(runtime.read_bytes(t2), b"THUMB" * 40)

    def test_ledger_backup_plain_snapshot(self):
        """账本备份必须是可离线打开的明文快照（包里没有 .vault/）。"""
        import archive as arc
        self._unlock()
        self._mk_library_file("media/2026/01/a.jpg", b"JPEG" * 100, _sha(b"JPEG" * 100))
        self._cipherize_b_db()
        conn = ml.open_b_db(self.root / ml.MEDIA_DB_NAME)
        try:
            res = arc.export_ledger_backup(self.root, conn, {}, library_id="L1")
        finally:
            conn.close()
        self.assertTrue(res["from_cipher"])
        self.assertIn(arc.LEDGER_README, res["members"])
        import zipfile
        with zipfile.ZipFile(Path(res["path"])) as zf:
            snap = zf.read(ml.MEDIA_DB_NAME)
            self.assertTrue(zf.read(arc.LEDGER_README).decode("utf-8"))
        self.assertTrue(snap.startswith(b"SQLite format 3\x00"), "快照必须明文")
        out = self.tmp / "restored.db"
        out.write_bytes(snap)
        raw = sqlite3.connect(out)     # 裸 sqlite3 能开 → 冷启动可恢复
        try:
            self.assertEqual(raw.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        finally:
            raw.close()

    def test_db_check_opens_cipher_db(self):
        """排障工具必须能检查加密 B 库（旧实现裸 sqlite3 → not a database）。"""
        import db_check
        self._unlock()
        self._mk_library_file("media/2026/01/a.jpg", b"JPEG" * 100, _sha(b"JPEG" * 100))
        self._cipherize_b_db()
        self.assertTrue(vault_db.is_vault_db(self.root / ml.MEDIA_DB_NAME))

        db_check._pw_cache = PW
        errors, warns = db_check.check(self.root / ml.MEDIA_DB_NAME, "B")
        self.assertEqual(errors, [])

    def test_db_check_refuses_when_locked(self):
        import db_check
        self._unlock()
        self._cipherize_b_db()

        runtime.lock(self.root)
        runtime._stores.clear()
        runtime._roots.clear()
        db_check._pw_cache = None       # 无密码可用
        with mock.patch.object(db_check, "_read_password", lambda: None):
            with self.assertRaises(RuntimeError) as ctx:
                db_check.check(self.root / ml.MEDIA_DB_NAME, "B")
        self.assertIn("锁定", str(ctx.exception))

    def test_mp4_ts_fix_refuses_sealed(self):
        import mp4_ts_fix
        self._unlock()
        v = self.root / "media" / "v.mp4"
        v.parent.mkdir(parents=True, exist_ok=True)
        v.write_bytes(b"\x00\x00\x00\x08ftypisom" + b"\x00" * 400)
        runtime.encrypt_if_vaulted(v)

        class Args:
            check = False
            inplace = False
            output_dir = None
            suffix = "_fixed"

        status, _, msg, _ = mp4_ts_fix.process_one(v, Args())
        self.assertEqual(status, "SKIP")
        self.assertIn("加密保险箱", msg)

    def test_reveal_refuses_sealed(self):
        import media_service as svc
        self._unlock()
        rel = "media/2026/01/a.jpg"
        self._mk_library_file(rel, b"JPEG" * 100, _sha(b"JPEG" * 100))
        with self.assertRaises(ValueError) as ctx:
            svc.reveal_file({"id": "L1", "name": "L1", "path": str(self.root)}, rel)
        self.assertIn("加密", str(ctx.exception))


class MigrationLifecycle(VaultRuntimeBase):
    """迁移状态机与回滚（方案 §6「不可自动降级」+ §2.3 回滚口径）。"""

    def setUp(self):
        super().setUp()
        # 迁移前先「解锁」；库此时还没 .vault，直接往明文库写行与文件
        self.store.unlock(PW)
        import media_store as ml2
        self._mk_plain_db()
        self._lib = ml2
        # 一份真实媒体文件（明文），交给迁移处理
        self.data = b"\xff\xd8\xff\xe0" + b"jpeg-body" * 500
        self.rel = "media/2026/01/a.jpg"
        self._mk_plain_media(self.rel, self.data, _sha(self.data))

    def _mk_plain_db(self):
        """建一个最小可用的明文 B 库（迁移前的状态：.vault 已建、B 库仍明文）。

        V-06 后 ml.open_b_db 在库根有 .vault 时拒绝明文 B 库，迁移前只能裸 sqlite3 建。
        """
        conn = sqlite3.connect(self.root / ml.MEDIA_DB_NAME)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS files("
                         "path TEXT PRIMARY KEY, sha256 TEXT, name TEXT, "
                         "size INTEGER, kind TEXT, msg_id INTEGER, "
                         "mtime REAL, date TEXT)")
            conn.commit()
        finally:
            conn.close()

    def _mk_plain_media(self, rel, data, sha):
        """迁移前的库内明文媒体 + 明文库行（不带加密，VaultStore 已存在但未加密过）。"""
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        a = sqlite3.connect(self.root / ml.DB_NAME)
        try:
            a.executescript(ml._A_FILES_TABLE_DDL)
            a.execute(
                "INSERT OR REPLACE INTO files(path,sha256,name,size,kind,msg_id,"
                "caption,date,mime) VALUES(?,?,?,?,?,?,?,?,?)",
                (rel, sha, Path(rel).name, len(data), "photo", 1, "",
                 "2026-01-01T00:00:00+00:00", "image/jpeg"))
            a.commit()
        finally:
            a.close()
        b = sqlite3.connect(self.root / ml.MEDIA_DB_NAME)
        try:
            b.execute("INSERT OR REPLACE INTO files "
                      "(path, sha256, name, size, kind, msg_id, date) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (rel, sha, Path(rel).name, len(data), "photo", 1,
                       "2026-01-01T00:00:00"))
            b.commit()
        finally:
            b.close()

    def test_run_sets_migrating_then_ready(self):
        """迁移开始即写 MIGRATING：中途起服务必须被拦住。"""
        from vault import migrate as vm
        mig = vm.Migration(self.root, self.store)
        self.assertEqual(vm.preflight(self.root).problems, [])
        seen = []

        def progress(done, total, label):
            if not seen:
                seen.append(self.store.state)  # 第一组开始时的状态

        mig.run(progress=progress)
        self.assertEqual(seen, [vm.STATE_MIGRATING])
        self.assertEqual(self.store.state, vm.STATE_READY)

    def test_failed_migration_leaves_failed_state(self):
        """迁移中途抛错 → vault.state=FAILED，不能停在 MIGRATING。"""
        from vault import migrate as vm
        mig = vm.Migration(self.root, self.store)
        with mock.patch.object(vm.Migration, "_migrate_group",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                mig.run()
        self.assertEqual(self.store.state, vm.STATE_FAILED)

    def test_service_refuses_non_ready_state(self):
        """media_service 的启动护栏：MIGRATING/FAILED 一律拒绝启动。"""
        import media_service
        lib = {"id": "x", "name": "测试库", "out_dir": str(self.root)}
        with mock.patch.object(media_service, "vault", runtime):
            with mock.patch.object(ml, "library_out_dir", return_value=self.root):
                # V-06：READY 也要求 B 库已 SQLCipher；先建加密 B 库，否则会先抛 V-06
                self._cipherize_b_db()
                for state in ("MIGRATING", "ROLLING_BACK", "FAILED"):
                    self.store.set_state(state)
                    with self.assertRaises(SystemExit) as cm:
                        media_service._assert_library_ready(
                            lib, self.root / ml.MEDIA_DB_NAME)
                    self.assertIn(state, str(cm.exception))
                self.store.set_state("READY")
                media_service._assert_library_ready(
                    lib, self.root / ml.MEDIA_DB_NAME)  # 不抛

    def test_rollback_restores_plain_and_archives_vault(self):
        """迁移后回滚：媒体回到明文、B 库回到明文、.vault 被改名归档。"""
        from vault import migrate as vm
        mig = vm.Migration(self.root, self.store)
        mig.run()
        self.assertEqual(self.store.state, vm.STATE_READY)
        media = self.root / self.rel
        self.assertTrue(looks_like_vault_file(media))
        self.assertTrue(vault_db.is_vault_db(self.root / ml.MEDIA_DB_NAME))

        stats = vm.Rollback(self.root, self.store).run()
        self.assertEqual(stats["groups_restored"], 1)
        self.assertTrue(stats["db_restored"])
        self.assertEqual(media.read_bytes(), self.data)
        self.assertFalse(looks_like_vault_file(media))
        self.assertFalse(vault_db.is_vault_db(self.root / ml.MEDIA_DB_NAME))
        # .vault 必须消失，否则服务仍当成加密库
        self.assertFalse((self.root / ".vault" / "vault.header").exists())
        self.assertTrue(Path(stats["vault_archived_to"]).is_dir())
        # B 库明文可读，行仍在
        conn = sqlite3.connect(str(self.root / ml.MEDIA_DB_NAME))
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        finally:
            conn.close()
        # 清理归档目录，避免 tearDown 前占用
        shutil.rmtree(stats["vault_archived_to"], ignore_errors=True)

    def test_rollback_aborts_on_sha_mismatch(self):
        """密文损坏时回滚必须中止，且不留下半截明文。"""
        from vault import migrate as vm
        mig = vm.Migration(self.root, self.store)
        mig.run()
        media = self.root / self.rel
        raw = bytearray(media.read_bytes())
        raw[-1] ^= 0xFF          # 破坏最后一个块的 tag
        media.write_bytes(bytes(raw))
        with self.assertRaises(Exception):
            vm.Rollback(self.root, self.store).run()
        self.assertFalse(media.with_name(media.name + ".pvlt.tmp").exists())

    def test_verify_sample_covers_recent(self):
        """抽样校验必须覆盖最近 N 条，且报告如实标注口径。"""
        from vault import migrate as vm
        mig = vm.Migration(self.root, self.store)
        mig.run()
        # V-22：账本已 SQLCipher 化，不能用裸 sqlite3 打开
        conn = mig._open_mig_db()
        try:
            result = mig.final_verify(conn, sample_percent=1, recent=100)
        finally:
            conn.close()
        self.assertTrue(result["ok"])
        self.assertIn("sample", result["mode"])
        self.assertEqual(result["total_files"], 1)


if __name__ == "__main__":
    unittest.main()
