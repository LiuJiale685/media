"""下载暂存目录 → 媒体库回灌（sync_to_media.py ingest）单元测试。"""

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import media_store as mlib
import sync_to_media as sm


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class IngestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tg_ingest_")
        root = Path(self.tmp.name)
        self.src = root / "tdlib_down"
        self.dst = root / "ll"
        self.src.mkdir()
        self.dst.mkdir()
        self.lib = {"id": "ll", "name": "ll", "path": str(self.dst)}
        self.a = sqlite3.connect(self.src / mlib.DB_NAME)
        self.a.executescript(mlib._A_FILES_TABLE_DDL)
        # 与下载端 A_SCHEMA 对齐：deleted_messages 随库存在
        self.a.executescript(
            "CREATE TABLE IF NOT EXISTS deleted_messages ("
            "msg_id INTEGER PRIMARY KEY, deleted_at TEXT);")
        conn = mlib.open_b_db(self.dst / mlib.MEDIA_DB_NAME)  # 建好 B 表结构
        conn.close()

    def tearDown(self):
        self.a.close()
        self.tmp.cleanup()

    # ---- 辅助 ----
    def add_row(self, rel, data=None, *, kind="photo", msg_id=1, caption="",
                name=None, sha=None):
        sha = sha or (_sha(data) if data is not None else "0" * 64)
        if data is not None:
            p = self.src / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        self.a.execute(
            "INSERT OR REPLACE INTO files(path,sha256,name,size,kind,msg_id,caption,date,mime)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (rel, sha, name or Path(rel).name, len(data) if data is not None else 0,
             kind, msg_id, caption, "2026-01-02T00:00:00+00:00", "image/jpeg"))
        self.a.commit()
        return sha

    def add_msg(self, msg_id, rel):
        rec = {"id": msg_id, "date": "2026-01-02T00:00:00+00:00", "kind": "photo",
               "file": {"path": rel}}
        with (self.src / sm.MESSAGES_NAME).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def b(self):
        return mlib.open_b_db(self.dst / mlib.MEDIA_DB_NAME)

    def b_rows(self):
        conn = self.b()
        try:
            return conn.execute(
                "SELECT path, sha256, state, source, tags FROM files").fetchall()
        finally:
            conn.close()

    def run_ingest(self, **kw):
        return sm.run_ingest(self.src, self.lib, log_cb=lambda *_: None, **kw)

    # ---- 用例 ----
    def test_basic_move_tags_thumb_messages(self):
        rel = "media/2026/01/a.jpg"
        data = b"hello-jpg"
        sha = self.add_row(rel, data, caption="#风景")
        self.add_msg(10, rel)
        thumb = self.src / mlib.THUMBS_DIR_NAME / f"{sha}{mlib.THUMB_SUFFIX}"
        thumb.parent.mkdir(parents=True)
        thumb.write_bytes(b"thumb")

        summary = self.run_ingest()

        self.assertEqual(summary["moved"], 1)
        self.assertEqual(summary["added"], 1)
        self.assertEqual(summary["thumbs"], 1)
        self.assertEqual(summary["messages"], 1)
        self.assertFalse((self.src / rel).exists(), "源文件应已搬走")
        self.assertTrue((self.dst / rel).is_file())
        self.assertTrue((self.dst / mlib.THUMBS_DIR_NAME
                         / f"{sha}{mlib.THUMB_SUFFIX}").is_file())
        rows = self.b_rows()
        self.assertEqual(len(rows), 1)
        path, bsha, state, source, tags = rows[0]
        self.assertEqual((path, bsha, state, source), (rel, sha, "local", "telegram"))
        self.assertIn("风景", (tags or "").split(","))
        msgs = (self.dst / sm.MESSAGES_NAME).read_text("utf-8").splitlines()
        self.assertEqual([json.loads(x)["id"] for x in msgs], [10])

    def test_second_run_idempotent(self):
        rel = "media/2026/01/a.jpg"
        sha = self.add_row(rel, b"abc")
        self.add_msg(1, rel)
        self.run_ingest()
        # 把源 A 里的同一行留下模拟「源记录不删、文件已搬」
        summary = self.run_ingest()
        self.assertEqual(summary["moved"], 0)
        self.assertEqual(summary["added"], 0)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["messages"], 0)
        self.assertEqual(len(self.b_rows()), 1)
        self.assertTrue((self.dst / rel).is_file())

    def test_same_content_in_target_removes_source_copy(self):
        rel = "media/2026/01/a.jpg"
        data = b"same-bytes"
        sha = _sha(data)
        self.add_row(rel, data)
        dst_file = self.dst / rel
        dst_file.parent.mkdir(parents=True)
        dst_file.write_bytes(data)
        conn = self.b()
        try:
            conn.execute(
                "INSERT INTO files(path,sha256,name,size,kind,msg_id,state,source)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (rel, sha, "a.jpg", len(data), "photo", 1, "local", "telegram"))
            conn.commit()
        finally:
            conn.close()

        summary = self.run_ingest()
        self.assertEqual(summary["deduped"], 1)
        self.assertFalse((self.src / rel).exists())
        self.assertTrue((self.dst / rel).is_file())

    def test_name_collision_renames(self):
        rel = "media/2026/01/a.jpg"
        old = b"old-bytes"
        conn = self.b()
        try:
            (self.dst / rel).parent.mkdir(parents=True)
            (self.dst / rel).write_bytes(old)
            conn.execute(
                "INSERT INTO files(path,sha256,name,size,kind,msg_id,state,source)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (rel, _sha(old), "a.jpg", len(old), "photo", 1, "local", "telegram"))
            conn.commit()
        finally:
            conn.close()

        self.add_row(rel, b"new-bytes", msg_id=2)
        summary = self.run_ingest()
        self.assertEqual(summary["renamed"], 1)
        self.assertEqual(summary["moved"], 1)
        self.assertTrue((self.dst / "media/2026/01/a_1.jpg").is_file())
        renamed = str(Path(rel).with_name("a_1.jpg"))
        paths = {r[0] for r in self.b_rows()}
        self.assertEqual(paths, {rel, renamed})

    def test_missing_file_reported_not_recorded(self):
        rel = "media/2026/01/gone.jpg"
        self.add_row(rel, data=None, sha="f" * 64)
        summary = self.run_ingest()
        self.assertEqual(summary["missing"], [rel])
        self.assertEqual(self.b_rows(), [])

    def test_text_row_indexed_without_file(self):
        text = "纯文本消息"
        rel = "@text/99"
        self.add_row(rel, data=None, sha=_sha(text.encode("utf-8")), kind="text",
                     msg_id=99, caption="说明")
        summary = self.run_ingest()
        self.assertEqual(summary["added"], 1)
        self.assertEqual({r[0] for r in self.b_rows()}, {rel})

    def test_deleted_messages_copied(self):
        self.a.execute("INSERT INTO deleted_messages(msg_id, deleted_at) VALUES(?,?)",
                       (5, "2026-01-03T00:00:00+00:00"))
        self.a.commit()
        self.run_ingest()
        conn = self.b()
        try:
            got = conn.execute("SELECT msg_id FROM deleted_messages").fetchall()
        finally:
            conn.close()
        self.assertEqual([r[0] for r in got], [5])

    def test_dry_run_changes_nothing(self):
        rel = "media/2026/01/a.jpg"
        self.add_row(rel, b"abc")
        self.add_msg(1, rel)
        summary = self.run_ingest(dry_run=True)
        self.assertEqual(summary["moved"], 1)
        self.assertEqual(summary["added"], 1)
        self.assertTrue((self.src / rel).is_file(), "预演不应搬文件")
        self.assertEqual(self.b_rows(), [])
        self.assertFalse((self.dst / sm.MESSAGES_NAME).exists())


if __name__ == "__main__":
    unittest.main()
