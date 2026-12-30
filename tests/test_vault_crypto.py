"""vault 加密内核与迁移事务的单元测试（方案 §7 验收口径）。"""

import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vault import crypto
from vault.encrypted_io import (EncryptedFileReader, encrypt_path,
                                replace_with_retry)
from vault.format import (CHUNK_SIZE, HEADER_LEN, VaultFormatError,
                          chunk_cipher_offset, looks_like_vault_file, unpack_header)
from vault.vaultstore import VaultStore, WrongPassword
from vault.migrate import (Migration, PreflightReport, preflight,
                           remove_outside_links)

PW = b"unit-test-password-0123456789"
PW2 = b"Another-Test-Pass-0123"      # V-01：≥12 位且含 3 类字符


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class CryptoRoundtrip(unittest.TestCase):
    """§7 加密正确性：回读 / 篡改 / 截断 / 换块 / 改头 / 错密钥。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault_unit_"))
        self.store = VaultStore(self.tmp / "lib")
        self.store.create(PW)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _encrypt(self, data: bytes, name="f.bin") -> Path:
        src = self.tmp / name
        src.write_bytes(data)
        dst = self.tmp / (name + ".pvlt")
        encrypt_path(src, dst, self.store)
        return dst

    def test_roundtrip_sizes(self):
        for size in (0, 1, 15, CHUNK_SIZE - 1, CHUNK_SIZE,
                     CHUNK_SIZE + 1, CHUNK_SIZE * 2 + 12345):
            data = os.urandom(size)
            dst = self._encrypt(data, f"f{size}.bin")
            with EncryptedFileReader(dst, self.store) as rd:
                self.assertEqual(rd.plain_size, size)
                self.assertEqual(rd.read_at(0, None), data)
                self.assertEqual(rd.sha256_plain(), _sha(data))
            # 密文长度公式
            h = unpack_header(dst.read_bytes()[:HEADER_LEN])
            self.assertEqual(dst.stat().st_size, h.ciphertext_size)

    def test_range_reads_match_plaintext(self):
        rng = 1234567890
        data = bytearray(3 * CHUNK_SIZE + 7)
        # 确定性伪随机
        for i in range(len(data)):
            data[i] = (i * 7 + (i >> 9)) & 0xFF
        data = bytes(data)
        dst = self._encrypt(data, "range.bin")
        with EncryptedFileReader(dst, self.store) as rd:
            for start, ln in [(0, 100), (CHUNK_SIZE - 50, 100),
                              (CHUNK_SIZE, CHUNK_SIZE), (CHUNK_SIZE * 2 + 3, 4),
                              (CHUNK_SIZE * 2 + 3, None), (len(data) - 1, 5),
                              (0, None)]:
                self.assertEqual(
                    rd.read_at(start, ln),
                    data[start:start + (ln if ln is not None else len(data))])
            # 流式分片一致
            self.assertEqual(b"".join(rd.iter_range(17, 9000, 512)),
                             data[17:9017])

    def test_tamper_ciphertext(self):
        data = os.urandom(2 * CHUNK_SIZE + 999)
        dst = self._encrypt(data)
        raw = bytearray(dst.read_bytes())
        raw[HEADER_LEN + 500] ^= 0xFF  # 翻转第 0 块一个密文字节
        dst.write_bytes(raw)
        with self.assertRaises(crypto.CryptoFailure):
            EncryptedFileReader(dst, self.store).read_at(0, 10)
        # 部分区间读到另一块也应连带失败（换块攻击：0 块换成 1 块内容）
        raw2 = bytearray(dst.read_bytes())
        h2 = unpack_header(bytes(raw2[:HEADER_LEN]))
        off1 = chunk_cipher_offset(h2, 1)
        raw2[HEADER_LEN:HEADER_LEN + 64] = raw2[off1:off1 + 64]
        dst.write_bytes(raw2)
        with self.assertRaises(crypto.CryptoFailure):
            EncryptedFileReader(dst, self.store).read_at(0, 10)

    def test_tamper_header(self):
        data = os.urandom(1024)
        dst = self._encrypt(data)
        # 改 plain_size（高位字节翻转通常触发格式校验，低位则触发 tag 校验）
        raw = bytearray(dst.read_bytes())
        raw[19] ^= 0x01  # plain_size 低字节
        dst.write_bytes(raw)
        with self.assertRaises((crypto.CryptoFailure, VaultFormatError)):
            EncryptedFileReader(dst, self.store).read_at(0, 10)
        raw = bytearray(dst.read_bytes())
        raw[104] ^= 0xFF  # 改 header_tag
        dst.write_bytes(raw)
        # V-15：header 被改后 ciphertext_size 校验可能先抛 VaultFormatError
        with self.assertRaises((crypto.CryptoFailure, VaultFormatError)):
            EncryptedFileReader(dst, self.store).read_at(0, 10)

    def test_truncation(self):
        data = os.urandom(CHUNK_SIZE + 100)
        dst = self._encrypt(data)
        raw = dst.read_bytes()
        dst.write_bytes(raw[:-20])  # 截掉末块尾部
        with self.assertRaises((crypto.CryptoFailure, VaultFormatError)):
            EncryptedFileReader(dst, self.store).read_at(0, None)

    def test_wrong_password_and_cross_vault(self):
        data = os.urandom(4096)
        dst = self._encrypt(data)
        other = VaultStore(self.tmp / "lib2")
        other.create(PW2)
        st2 = VaultStore(self.tmp / "lib")
        with self.assertRaises(WrongPassword):
            st2.unlock(PW2)
        st2.unlock(PW)
        with EncryptedFileReader(dst, st2) as rd:  # 同库重新解锁后可读
            self.assertEqual(rd.read_at(0, None), data)
        # 跨库：other 的密钥解不开本库文件
        with self.assertRaises(crypto.CryptoFailure):
            EncryptedFileReader(dst, other).read_at(0, 10)

    def test_file_object_semantics(self):
        data = os.urandom(CHUNK_SIZE + 123)
        dst = self._encrypt(data)
        rd = EncryptedFileReader(dst, self.store)
        self.assertEqual(rd.tell(), 0)
        head = rd.read(64)
        self.assertEqual(head, data[:64])
        self.assertEqual(rd.tell(), 64)
        rd.seek(CHUNK_SIZE + 10)
        self.assertEqual(rd.read(32), data[CHUNK_SIZE + 10:CHUNK_SIZE + 42])
        rd.seek(-4, 2)
        self.assertEqual(rd.read(), data[-4:])
        rd.seek(0)
        self.assertEqual(rd.read(), data)
        rd.close()

    def test_reencrypt_generates_new_uuid(self):
        data = os.urandom(2048)
        d1 = self._encrypt(data, "a.bin")
        d2 = self._encrypt(data, "b.bin")
        h1 = unpack_header(d1.read_bytes()[:HEADER_LEN])
        h2 = unpack_header(d2.read_bytes()[:HEADER_LEN])
        self.assertNotEqual(h1.object_uuid, h2.object_uuid)
        self.assertNotEqual(h1.wrapped_dek, h2.wrapped_dek)
        # 确定性 nonce 封装 + 新 uuid → 同明文两份密文互不相同
        self.assertNotEqual(d1.read_bytes(), d2.read_bytes())


class MigrationFlowTest(unittest.TestCase):
    """硬链接整组事务 + B 库 SQLCipher 转换 + 断点恢复。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault_mig_"))
        self.root = self.tmp / "lib"
        (self.root / "media" / "2021" / "01").mkdir(parents=True)
        (self.root / "media" / "2022" / "02").mkdir(parents=True)
        (self.root / ".thumbs").mkdir()
        # 单例文件
        self.a = self.root / "media" / "2021" / "01" / "a.jpg"
        self.a_data = os.urandom(300_000)
        self.a.write_bytes(self.a_data)
        # 三路径硬链接组
        b_dir = self.root / "media" / "2022" / "02"
        self.b_data = os.urandom(2 * CHUNK_SIZE + 777)
        (b_dir / "b1.jpg").write_bytes(self.b_data)
        os.link(b_dir / "b1.jpg", b_dir / "b2.jpg")
        os.link(b_dir / "b1.jpg", b_dir / "b3.jpg")
        self.b_paths = [b_dir / f"b{i}.jpg" for i in (1, 2, 3)]
        # 缩略图
        self.thumb = self.root / ".thumbs" / f"{_sha(self.a_data)}.thumb"
        self.thumb.write_bytes(b"\xff\xd8\xff" + os.urandom(2048))
        # 简化 B 库（migrate 只需 path/sha256/size/mtime）
        db = self.root / "media.sqlite"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE files(path TEXT, sha256 TEXT, size INT, "
                     "mtime REAL)")
        conn.executemany(
            "INSERT INTO files VALUES(?,?,?,?)",
            [(str(self.a.relative_to(self.root)), _sha(self.a_data),
              len(self.a_data), 1.0)] + [
                (str(p.relative_to(self.root)), _sha(self.b_data),
                 len(self.b_data), 1.0) for p in self.b_paths])
        conn.commit()
        conn.close()
        self.store = VaultStore(self.root)
        self.store.create(PW)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_migration(self):
        report = preflight(self.root)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(len(report.groups), 2)
        self.assertEqual(len(report.thumbs), 1)

        mig = Migration(self.root, self.store)
        stats = mig.run(report)
        self.assertTrue(stats["verify"]["ok"], stats["verify"]["problems"])
        self.assertEqual(stats["groups_committed"], 2)
        self.assertEqual(stats["thumbs_committed"], 1)
        self.assertTrue(stats["db_converted"])

        # 全部文件是密文
        for p in [self.a] + self.b_paths + [self.thumb]:
            self.assertTrue(looks_like_vault_file(p), f"{p} 不是密文")
        # 硬链接组保住：同 inode、nlink=3
        inos = {p.stat().st_ino for p in self.b_paths}
        self.assertEqual(len(inos), 1)
        self.assertEqual(self.b_paths[0].stat().st_nlink, 3)
        # 解密回读
        with EncryptedFileReader(self.a, self.store) as rd:
            self.assertEqual(rd.read_at(0, None), self.a_data)
        for p in self.b_paths:
            with EncryptedFileReader(p, self.store) as rd:
                self.assertEqual(rd.read_at(0, None), self.b_data)
        with EncryptedFileReader(self.thumb, self.store) as rd:
            self.assertEqual(rd.read_at(0, None)[:3], b"\xff\xd8\xff")
        # B 库：明文 sqlite 打不开；sqlcipher 打得开且行数一致
        with self.assertRaises(sqlite3.DatabaseError):
            c = sqlite3.connect(str(self.root / "media.sqlite"))
            c.execute("SELECT COUNT(*) FROM files")
        from sqlcipher3 import dbapi2 as sc
        c = sc.connect(str(self.root / "media.sqlite"))
        c.execute(f"PRAGMA key = \"x'{self.store.db_key_hex()}'\"")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM files").fetchone()[0], 4)
        c.close()
        # V-05：不落明文快照，只保留加密快照 .bak.enc（观察窗兜底）
        bak_dir = self.root / ".vault" / "migration" / "backup"
        self.assertFalse((bak_dir / "media.sqlite.bak").is_file())
        self.assertTrue((bak_dir / "media.sqlite.bak.enc").is_file())
        # vault.state
        self.assertEqual(self.store.state, "READY")

    def test_resume_completes_partial_group(self):
        """断点恢复：repr 已密文、其余路径仍明文 → run 补完 6-8 步。"""
        b_dir = self.root / "media" / "2022" / "02"
        repr_path = b_dir / "b1.jpg"
        tmp = repr_path.with_name(repr_path.name + ".pvlt.tmp")
        result = encrypt_path(repr_path, tmp, self.store)
        replace_with_retry(tmp, repr_path)   # Windows 上 os.replace 偶发 WinError 5
        # b2/b3 仍指向旧明文 inode
        # 手工造 migration.sqlite：ENCRYPTING 状态
        mig = Migration(self.root, self.store)
        conn = mig._open_mig_db()
        cur = conn.execute(
            "INSERT INTO groups(repr_path,state,n_paths) VALUES(?,?,?)",
            (str(repr_path.relative_to(self.root)), "ENCRYPTING", 3))
        gid = cur.lastrowid
        for p in self.b_paths:
            conn.execute("INSERT INTO paths VALUES(?,?)",
                         (gid, str(p.relative_to(self.root))))
        conn.commit()
        conn.close()

        stats = mig.run()  # 内部重新 preflight（会看到 b1 是密文——恢复路径）
        self.assertTrue(stats["verify"]["ok"], stats["verify"]["problems"])
        inos = {p.stat().st_ino for p in self.b_paths}
        self.assertEqual(len(inos), 1)
        self.assertEqual(self.b_paths[0].stat().st_nlink, 3)
        with EncryptedFileReader(repr_path, self.store) as rd:
            self.assertEqual(rd.read_at(0, None), self.b_data)

    def test_outside_hardlink_aborts(self):
        outside = self.tmp / "outside_copy.jpg"
        os.link(self.b_paths[0], outside)  # nlink 变 4 > 库内 3
        report = preflight(self.root)
        self.assertFalse(report.ok)
        self.assertTrue(any("库外硬链接" in p for p in report.problems))
        with self.assertRaises(Exception):
            Migration(self.root, self.store).run()

    def test_outside_hardlink_reports_real_path(self):
        """库外链接要报出具体路径，且不再连带报「B 库行无对应文件」。"""
        outside = self.tmp / "outside_copy.jpg"
        os.link(self.b_paths[0], outside)
        report = preflight(self.root)
        self.assertEqual(len(report.outside_links), 1)
        item = report.outside_links[0]
        self.assertEqual([Path(p) for p in item["outside"]], [outside])
        self.assertFalse(item["in_recycle"])
        self.assertFalse(any("B 库行无对应文件" in p for p in report.problems))
        # 原始库内 3 条路径仍要出现在 library_paths 里
        self.assertEqual(len(item["library_paths"]), 3)

    def test_remove_outside_link(self):
        outside = self.tmp / "outside_copy.jpg"
        os.link(self.b_paths[0], outside)
        report = preflight(self.root)
        result = remove_outside_links(self.root, report.outside_links)
        self.assertEqual(result["failed"], [])
        self.assertEqual([Path(p) for p in result["removed"]], [outside])
        self.assertFalse(outside.exists())
        # 库内文件全部还在，且 nlink 恢复成 3
        self.assertTrue(all(p.is_file() for p in self.b_paths))
        self.assertEqual(self.b_paths[0].stat().st_nlink, 3)
        self.assertTrue(preflight(self.root).ok)

    def test_remove_refuses_library_path(self):
        """即便构造出库内路径，也不能被删（防误删）。"""
        report = preflight(self.root)
        bogus = [{"repr": str(self.b_paths[0]),
                  "outside": [str(self.b_paths[1])]}]
        result = remove_outside_links(self.root, bogus)
        self.assertEqual(result["removed"], [])
        self.assertTrue(result["failed"])
        self.assertTrue(all(p.is_file() for p in self.b_paths))

    def test_force_outside_links_encrypts_library_only(self):
        """强制模式：只加密库内路径，库外那份保持明文。"""
        outside = self.tmp / "outside_copy.jpg"
        os.link(self.b_paths[0], outside)
        report = preflight(self.root, force_outside_links=True)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(len(report.outside_links), 1)
        stats = Migration(self.root, self.store).run(report)
        self.assertTrue(stats["verify"]["ok"], stats["verify"]["problems"])
        # 库内三条同 inode 且是密文
        self.assertEqual(len({p.stat().st_ino for p in self.b_paths}), 1)
        for p in self.b_paths:
            self.assertTrue(looks_like_vault_file(p))
        # 库外那条仍是明文（原 inode 未被动过）
        self.assertFalse(looks_like_vault_file(outside))
        self.assertEqual(outside.read_bytes(), self.b_data)


if __name__ == "__main__":
    unittest.main()
