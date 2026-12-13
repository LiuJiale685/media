"""契约层单测（contracts_media/media_store / schema / 标签）。运行：python -m unittest discover -s tests -t ."""


import asyncio
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import media_store as mlib


class SanitizeTest(unittest.TestCase):
    def test_strips_path_and_invalid_chars(self):
        self.assertEqual(mlib.sanitize("a/b\\c:d*e?.mp4"), "c_d_e_.mp4")
        self.assertEqual(mlib.sanitize("  ..name..  "), "name")
        self.assertEqual(mlib.sanitize(""), "unnamed")

    def test_windows_reserved_names_are_prefixed(self):
        # CON.jpg / NUL.mp4 在 Windows 上无法直接落盘
        self.assertEqual(mlib.sanitize("CON.jpg"), "_CON.jpg")
        self.assertEqual(mlib.sanitize("nul.mp4"), "_nul.mp4")
        self.assertEqual(mlib.sanitize("COM1.txt"), "_COM1.txt")
        self.assertEqual(mlib.sanitize("console.txt"), "console.txt")

    def test_truncates_but_keeps_suffix(self):
        name = mlib.sanitize("x" * 300 + ".mp4", limit=20)
        self.assertLessEqual(len(name), 20)
        self.assertTrue(name.endswith(".mp4"))


class ExtractTagsTest(unittest.TestCase):
    def test_hash_tags(self):
        self.assertEqual(mlib.extract_tags("#工作 #素材"), ["工作", "素材"])
        self.assertEqual(mlib.extract_tags("＃全角 标签"), ["全角"])

    def test_plain_short_caption_becomes_tag(self):
        self.assertEqual(mlib.extract_tags("  旅行照片 "), ["旅行照片"])

    def test_long_or_multiline_caption_has_no_tag(self):
        self.assertEqual(mlib.extract_tags("这是一段超过二十个字的描述，用来确认不会被当作标签"), [])
        self.assertEqual(mlib.extract_tags("第一行\n第二行"), [])
        self.assertEqual(mlib.extract_tags("https://example.com/a"), [])
        self.assertEqual(mlib.extract_tags(""), [])

    def test_dedupes_tags(self):
        self.assertEqual(mlib.extract_tags("#a #a #b"), ["a", "b"])


class TextIndexTest(unittest.TestCase):
    def test_text_message_indexed_without_file(self):
        with tempfile.TemporaryDirectory() as td:
            conn = mlib.open_b_db(Path(td) / "index.sqlite")
            mlib.index_text(conn, {
                "id": 42, "text": "hello #标签", "caption": "hello #标签",
                "tags": ["标签"], "date": "2026-12-05T00:00:00+00:00", "grouped_id": None,
            })
            row = conn.execute(
                "SELECT path, kind, name, caption FROM files WHERE msg_id=42").fetchone()
            self.assertEqual(row[0], "@text/42")
            self.assertEqual(row[1], "text")
            self.assertIsNone(row[2])
            self.assertEqual(row[3], "hello #标签")
            tags = [r[0] for r in conn.execute("SELECT tag FROM file_tags")]
            self.assertEqual(tags, ["标签"])
            conn.close()


class TagWriteTest(unittest.TestCase):
    """浏览页打标：按内容（sha256）生效，file_tags 与 files.tags 同步。"""

    def _seed(self, td: str) -> None:
        conn = mlib.open_b_db(Path(td) / "media.sqlite")
        for path, msg_id in (("media/1_a.jpg", 1), ("media/2_a.jpg", 2)):
            conn.execute(
                "INSERT INTO files(sha256,path,name,size,mime,kind,msg_id,grouped_id,"
                "caption,tags,date,mtime,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("abc", path, "a.jpg", 10, "image/jpeg", "photo", msg_id, None,
                 "", "", "2026-01-01T00:00:00+00:00", 0, "2026-01-01T00:00:00+00:00"),
            )
        conn.execute("INSERT OR IGNORE INTO file_tags(sha256, tag) VALUES('abc','原标签')")
        conn.execute("UPDATE files SET tags='原标签' WHERE sha256='abc'")
        conn.commit()
        conn.close()

    def _tags(self, td: str) -> tuple[list[str], list[str]]:
        conn = mlib.open_b_db(Path(td) / "media.sqlite")
        try:
            content = [r[0] for r in conn.execute(
                "SELECT tag FROM file_tags WHERE sha256='abc' ORDER BY rowid")]
            paths = [r[0] for r in conn.execute(
                "SELECT tags FROM files WHERE sha256='abc' ORDER BY path")]
            return content, paths
        finally:
            conn.close()

    def test_add_and_remove_tags(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            lib = {"id": "tmp", "name": "临时", "path": td}
            orig = mlib.load_libraries
            mlib.load_libraries = lambda: ([lib], "tmp")
            try:
                result = srv.update_tags([{"library_id": "tmp", "sha256": "abc"}],
                                         ["旅行", "风景"], [])
                self.assertEqual(result["updated"], 1)
                content, paths = self._tags(td)
                self.assertEqual(content, ["原标签", "旅行", "风景"])
                # 同一份内容的所有路径一起更新，搜索（files.tags）才查得到
                self.assertEqual(paths, ["原标签,旅行,风景"] * 2)

                srv.update_tags([{"library_id": "tmp", "sha256": "abc"}], [], ["旅行", "原标签"])
                content, paths = self._tags(td)
                self.assertEqual(content, ["风景"])
                self.assertEqual(paths, ["风景"] * 2)
            finally:
                mlib.load_libraries = orig

    def test_normalize_tag(self):
        import media_service as srv

        self.assertEqual(srv.normalize_tag("  #旅行 "), "旅行")
        self.assertEqual(srv.normalize_tag("a,b"), "a b")
        self.assertEqual(srv.normalize_tag("第一行\n第二行"), "第一行 第二行")
        self.assertEqual(len(srv.normalize_tag("x" * 50)), 32)
        self.assertIsNone(srv.normalize_tag("   "))
        self.assertIsNone(srv.normalize_tag("#"))
        # 层级：放行 /，逐段规范化；空段非法判空
        self.assertEqual(srv.normalize_tag("A/B/C"), "A/B/C")
        self.assertEqual(srv.normalize_tag("#A / B"), "A/B")
        self.assertIsNone(srv.normalize_tag("A//B"))
        self.assertIsNone(srv.normalize_tag("/A"))
        self.assertIsNone(srv.normalize_tag("A/"))
        # 深度超过 6 段只保留前 6
        deep = "/".join(f"L{i}" for i in range(9))
        self.assertEqual(srv.normalize_tag(deep), "/".join(f"L{i}" for i in range(6)))

    def test_tag_lineage_and_expand(self):
        import media_store as m

        self.assertEqual(m.tag_lineage("A/B/C"), ["A", "A/B", "A/B/C"])
        self.assertEqual(m.tag_lineage("A"), ["A"])
        self.assertEqual(m.tag_lineage("A//B"), [])
        self.assertEqual(m.expand_tags(["A/B", "A"]), ["A", "A/B"])
        self.assertEqual(m.expand_tags(["A/B", "C/D"]), ["A", "A/B", "C", "C/D"])

    def test_reparent_tag_prefix(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            lib = {"id": "tmp", "name": "临时", "path": td}
            orig = mlib.load_libraries
            mlib.load_libraries = lambda: ([lib], "tmp")
            try:
                target = [{"library_id": "tmp", "sha256": "abc"}]
                # 造出 A/2024 与 B/2024 两条同名分支
                srv.update_tags(target, ["A/2024", "B/2024"], [])
                content, _ = self._tags(td)
                for tg in ("A", "A/2024", "B", "B/2024"):
                    self.assertIn(tg, content)

                # 预演不动库
                pre = srv.reparent_tag("tmp", "2024", "X", confirm=False)
                self.assertEqual(pre["affected"], 0, "根级 2024 不存在，仅 A/2024、B/2024")
                pre2 = srv.reparent_tag("tmp", "A/2024", "X", confirm=False)
                self.assertEqual(pre2["affected"], 1)

                srv.reparent_tag("tmp", "A/2024", "X", confirm=True)
                content, _ = self._tags(td)
                self.assertIn("X/2024", content)
                self.assertIn("X", content)
                self.assertNotIn("A/2024", content)
                self.assertIn("B/2024", content, "不同分支的 B/2024 不受影响")
                # 别名写入，供 caption 同步防复活
                conn = mlib.open_b_db(Path(td) / "media.sqlite")
                try:
                    row = conn.execute(
                        "SELECT target FROM tag_aliases WHERE src='A/2024'").fetchone()
                finally:
                    conn.close()
                self.assertEqual(row[0], "X/2024")
            finally:
                mlib.load_libraries = orig

    def test_delete_tag_lifts_children(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            lib = {"id": "tmp", "name": "临时", "path": td}
            orig = mlib.load_libraries
            mlib.load_libraries = lambda: ([lib], "tmp")
            try:
                target = [{"library_id": "tmp", "sha256": "abc"}]
                srv.update_tags(target, ["A/B/C"], [])
                self.assertEqual(self._tags(td)[0], ["原标签", "A", "A/B", "A/B/C"])

                result = srv.delete_tag("tmp", "A")
                self.assertEqual(result["removed"], 1)
                self.assertGreaterEqual(result["children"], 1)
                content, _ = self._tags(td)
                self.assertNotIn("A", content)
                self.assertNotIn("A/B", content)
                self.assertNotIn("A/B/C", content)
                self.assertIn("B", content)
                self.assertIn("B/C", content)
                conn = mlib.open_b_db(Path(td) / "media.sqlite")
                try:
                    row = conn.execute(
                        "SELECT target FROM tag_aliases WHERE src='A/B'").fetchone()
                finally:
                    conn.close()
                self.assertEqual(row[0], "B")
            finally:
                mlib.load_libraries = orig

    def test_missing_library_is_rejected(self):
        import media_service as srv

        with self.assertRaises(ValueError):
            srv.update_tags([{"library_id": "nope", "sha256": "abc"}], ["x"], [])

    def test_versions_record_and_restore(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            lib = {"id": "tmp", "name": "临时", "path": td}
            orig = mlib.load_libraries
            mlib.load_libraries = lambda: ([lib], "tmp")
            target = [{"library_id": "tmp", "sha256": "abc"}]
            try:
                srv.update_tags(target, ["A"], [])
                srv.update_tags(target, ["B"], [])
                srv.update_tags(target, [], ["A"])
                self.assertEqual(self._tags(td)[0], ["原标签", "B"])

                versions = srv.tag_versions("tmp")
                self.assertEqual([v["action"] for v in versions],
                                 ["update", "update", "update"])
                self.assertEqual(versions[0]["removed"], ["A"])
                self.assertEqual(versions[0]["library_name"], "临时")

                # 恢复第 2 个版本 = 撤销它及之后的操作（回到添加 B 之前）
                v2 = versions[0]["id"] - 1
                srv.restore_tag_version("tmp", v2)
                self.assertEqual(self._tags(td)[0], ["原标签", "A"])
                self.assertEqual(srv.tag_versions("tmp")[0]["action"], "restore")

                # 恢复第 1 个版本 = 连添加 A 也一并撤销
                v1 = versions[-1]["id"]
                srv.restore_tag_version("tmp", v1)
                self.assertEqual(self._tags(td)[0], ["原标签"])
            finally:
                mlib.load_libraries = orig

    def test_delete_tag_globally(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            lib = {"id": "tmp", "name": "临时", "path": td}
            orig = mlib.load_libraries
            mlib.load_libraries = lambda: ([lib], "tmp")
            try:
                target = [{"library_id": "tmp", "sha256": "abc"}]
                srv.update_tags(target, ["错标签"], [])
                self.assertEqual(self._tags(td)[0], ["原标签", "错标签"])

                result = srv.delete_tag("tmp", "错标签")
                self.assertEqual(result["removed"], 1)
                self.assertEqual(self._tags(td), (["原标签"], ["原标签"] * 2))
                # 只改标签，不删文件行
                conn = mlib.open_b_db(Path(td) / "media.sqlite")
                try:
                    self.assertEqual(
                        conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 2)
                finally:
                    conn.close()

                top = srv.tag_versions("tmp")[0]
                self.assertEqual(top["action"], "delete")
                self.assertEqual(top["removed"], ["错标签"])

                # 不存在的标签不报错，也不记版本
                self.assertEqual(srv.delete_tag("tmp", "不存在")["removed"], 0)
            finally:
                mlib.load_libraries = orig

    def test_restore_unknown_version(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            lib = {"id": "tmp", "name": "临时", "path": td}
            orig = mlib.load_libraries
            mlib.load_libraries = lambda: ([lib], "tmp")
            try:
                with self.assertRaises(ValueError):
                    srv.restore_tag_version("tmp", 9999)
            finally:
                mlib.load_libraries = orig


class SourceColumnTest(unittest.TestCase):
    """第四批：files.source 契约列（B 库），历史行回填 telegram。"""

    def test_new_b_db_has_source_default_telegram(self):
        with tempfile.TemporaryDirectory() as td:
            conn = mlib.open_b_db(Path(td) / mlib.MEDIA_DB_NAME)
            conn.execute("INSERT INTO files(path, sha256) VALUES('p', 's')")
            conn.commit()
            src = conn.execute("SELECT source FROM files WHERE path='p'").fetchone()[0]
            conn.close()
        self.assertEqual(src, "telegram")

    def test_old_b_db_backfills_telegram(self):
        # 老 B 库没有 source 列：ALTER 补齐，并回填历史行为 telegram
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / mlib.MEDIA_DB_NAME
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE files(path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, name TEXT, "
                "size INTEGER, mime TEXT, kind TEXT, msg_id INTEGER, grouped_id INTEGER, "
                "caption TEXT, tags TEXT, date TEXT, mtime REAL, indexed_at TEXT, "
                "state TEXT DEFAULT 'local', archive_id TEXT)")
            conn.execute("INSERT INTO files(path, sha256, state) VALUES('p', 's', 'local')")
            conn.commit()
            conn.close()

            conn = mlib.open_b_db(db)
            src = conn.execute("SELECT source FROM files WHERE path='p'").fetchone()[0]
            conn.close()
        self.assertEqual(src, "telegram")

    def test_a_db_has_no_source_column(self):
        with tempfile.TemporaryDirectory() as td:
            conn = mlib.open_a_db(Path(td) / mlib.DB_NAME)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
            conn.close()
        self.assertNotIn("source", cols)


class SchemaVersionTest(unittest.TestCase):
    """跨仓数据契约版本门禁：新库打版本、老库(0)自动升级、高版本拒开。"""

    def test_new_dbs_stamped_with_current_version(self):
        with tempfile.TemporaryDirectory() as td:
            for name, opener in ((mlib.DB_NAME, mlib.open_a_db),
                                 (mlib.MEDIA_DB_NAME, mlib.open_b_db)):
                conn = opener(Path(td) / name)
                try:
                    ver = conn.execute("PRAGMA user_version").fetchone()[0]
                finally:
                    conn.close()
                self.assertEqual(ver, mlib.SCHEMA_VERSION)

    def test_old_db_without_version_is_upgraded_in_place(self):
        # user_version=0（老库/未打版本）：放行、迁移后补盖当前版本
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / mlib.MEDIA_DB_NAME
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE files(path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, name TEXT, "
                "size INTEGER, mime TEXT, kind TEXT, msg_id INTEGER, grouped_id INTEGER, "
                "caption TEXT, tags TEXT, date TEXT, mtime REAL, indexed_at TEXT, "
                "state TEXT DEFAULT 'local', archive_id TEXT)")
            conn.execute("INSERT INTO files(path, sha256, state) VALUES('p', 's', 'local')")
            conn.commit()
            conn.close()

            conn = mlib.open_b_db(db)
            try:
                ver = conn.execute("PRAGMA user_version").fetchone()[0]
                cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
            finally:
                conn.close()
            self.assertEqual(ver, mlib.SCHEMA_VERSION)
            self.assertIn("source", cols)  # ALTER 迁移生效（老库补契约列）

    def test_future_version_refused(self):
        # 更高版本（对方用了更新契约）：拒绝打开而非静默 ALTER
        with tempfile.TemporaryDirectory() as td:
            for name, opener in ((mlib.DB_NAME, mlib.open_a_db),
                                 (mlib.MEDIA_DB_NAME, mlib.open_b_db)):
                db = Path(td) / name
                conn = sqlite3.connect(db)
                conn.execute(f"PRAGMA user_version={mlib.SCHEMA_VERSION + 1}")
                conn.commit()
                conn.close()
                with self.assertRaises((mlib.SchemaVersionError, mlib.SchemaVersionError)):
                    opener(db)

class ContractGoldenTest(unittest.TestCase):
    """冻结规则黄金样本（方案 §10.3 阶段 0 第 5 步）。

    contracts_dl 是下载端持有的冻结规则副本；与 tests/fixtures/contract_golden.json
    不一致说明规则漂移，会导致拆仓后两端行为分叉，必须显式修改 fixture 并双端同步。
    """

    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parent / "fixtures" / "contract_golden.json"
        cls.golden = json.loads(path.read_text(encoding="utf-8"))

    def test_constants(self):
        import contracts_media as c

        g = self.golden
        self.assertEqual(c.SCHEMA_VERSION, g["version"])
        self.assertEqual(c.DB_NAME, g["db_name"])
        self.assertEqual(c.MEDIA_DB_NAME, g["media_db_name"])
        self.assertEqual(c.MEDIA_DIR_NAME, g["media_dir_name"])
        self.assertEqual(list(c.KINDS), g["kinds"])
        self.assertEqual(c.THUMB_SUFFIX, g["thumb_suffix"])
        self.assertEqual(c.THUMBS_DIR_NAME, g["thumbs_dir_name"])
        self.assertEqual(c.MAX_PLAIN_TAG_LEN, g["max_plain_tag_len"])

    def test_sanitize(self):
        import contracts_media as c

        for case in self.golden["sanitize"]:
            self.assertEqual(c.sanitize(case["in"]), case["out"], case["in"])

    def test_media_rel_path(self):
        import contracts_media as c

        for case in self.golden["rel_path"]:
            got = c.media_rel_path(case["date"], case["name"]).replace("\\", "/")
            self.assertEqual(got, case["out"], case["date"])

    def test_extract_tags(self):
        import contracts_media as c

        for case in self.golden["extract_tags"]:
            self.assertEqual(c.extract_tags(case["in"]), case["out"], case["in"])

    def test_thumb_name(self):
        import contracts_media as c

        want = self.golden["thumb_name"]
        self.assertEqual(c.thumb_path(Path("LIB"), want["sha"]).as_posix(), want["out"])

    def test_a_files_columns(self):
        import contracts_media as c

        ddl = c._A_FILES_TABLE_DDL
        for col in self.golden["a_files_columns"]:
            self.assertIn(col, ddl)
        for business in ("state", "archive_id", "tags", "thumb_state"):
            self.assertNotIn(business, ddl, "A 库不得含业务列")

