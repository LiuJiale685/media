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
        # 源文件已被搬走：第二次回灌时源目录没有文件，不做任何判定
        summary = self.run_ingest()
        self.assertEqual(summary["source_files"], 0)
        self.assertEqual(summary["moved"], 0)
        self.assertEqual(summary["added"], 0)
        self.assertEqual(summary["skipped"], 0)
        self.assertEqual(summary["messages"], 0)
        self.assertEqual(len(self.b_rows()), 1)
        self.assertTrue((self.dst / rel).is_file())

    def test_only_source_files_counted(self):
        """A 库 100 条历史记录（源目录无文件）+ 源目录 2 个文件：只处理这 2 个。"""
        for i in range(100):
            self.add_row(f"media/2026/01/hist{i}.jpg", data=None, sha=f"{i:064d}")
        for i in range(2):
            self.add_row(f"media/2026/12/new{i}.jpg", data=f"data-{i}".encode())
        summary = self.run_ingest()
        self.assertEqual(summary["source_files"], 2)
        self.assertEqual((summary["added"], summary["moved"]), (2, 2))
        self.assertEqual(summary["missing"], [])
        self.assertEqual(summary["skipped"], 0)

    def test_unrecorded_source_file_kept(self):
        """源目录有文件但 A 库无记录：不写 B 行、保留源文件、列入 unrecorded。"""
        rel = "media/2026/12/stray.jpg"
        p = self.src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"stray")
        summary = self.run_ingest()
        self.assertEqual(summary["unrecorded"], [rel])
        self.assertEqual(self.b_rows(), [])
        self.assertTrue(p.is_file())

    def test_move_failure_rolls_back_b_row(self):
        """先记账后搬：搬文件失败时回滚 B 行，源文件保留，计入 failed。"""
        rel = "media/2026/01/fail.jpg"
        self.add_row(rel, b"fail-bytes")
        orig = sm._move_file
        sm._move_file = lambda *a, **k: (_ for _ in ()).throw(OSError("boom"))
        try:
            summary = self.run_ingest()
        finally:
            sm._move_file = orig
        self.assertEqual(len(summary["failed"]), 1)
        self.assertEqual(summary["added"], 0)
        self.assertEqual(self.b_rows(), [])
        self.assertTrue((self.src / rel).is_file())
        # 重跑即可成功
        summary = self.run_ingest()
        self.assertEqual((summary["added"], summary["moved"]), (1, 1))
        self.assertTrue((self.dst / rel).is_file())

    def test_resume_after_interrupt(self):
        """上次中断：B 行已写、目标文件未到 → 重跑补搬文件，不重复插行。"""
        rel = "media/2026/01/resume.jpg"
        sha = self.add_row(rel, b"resume-bytes")
        conn = self.b()
        try:
            conn.execute(
                "INSERT INTO files(path,sha256,name,size,kind,msg_id,state,source)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (rel, sha, "resume.jpg", 12, "photo", 1, "local", "telegram"))
            conn.commit()
        finally:
            conn.close()

        summary = self.run_ingest()
        self.assertEqual((summary["updated"], summary["moved"]), (1, 1))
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
        self.add_msg(2, rel.replace("/", "\\"))
        summary = self.run_ingest()
        self.assertEqual(summary["renamed"], 1)
        self.assertEqual(summary["moved"], 1)
        self.assertTrue((self.dst / "media/2026/01/a_1.jpg").is_file())
        renamed = str(Path(rel).with_name("a_1.jpg"))
        paths = {r[0] for r in self.b_rows()}
        self.assertEqual(paths, {rel, renamed})
        # messages 里的 file.path 应改写到改名后的目标路径
        msgs = (self.dst / sm.MESSAGES_NAME).read_text("utf-8").splitlines()
        self.assertEqual([json.loads(x)["file"]["path"] for x in msgs], [renamed])

    def test_missing_file_not_counted(self):
        """A 库有记录但源目录无文件：不进入统计，missing 恒为空。"""
        rel = "media/2026/01/gone.jpg"
        self.add_row(rel, data=None, sha="f" * 64)
        summary = self.run_ingest()
        self.assertEqual(summary["source_files"], 0)
        self.assertEqual(summary["missing"], [])
        self.assertEqual(summary["added"], 0)
        self.assertEqual(self.b_rows(), [])

    def test_text_row_synced_by_diff(self):
        """@text/ 走非文件账本差集：计入 texts，不计入 added。"""
        text = "纯文本消息"
        rel = "@text/99"
        self.add_row(rel, data=None, sha=_sha(text.encode("utf-8")), kind="text",
                     msg_id=99, caption="说明")
        summary = self.run_ingest()
        self.assertEqual(summary["texts"], 1)
        self.assertEqual(summary["added"], 0)
        self.assertEqual({r[0] for r in self.b_rows()}, {rel})
        # 再跑一次不重复
        self.assertEqual(self.run_ingest()["texts"], 0)
        self.assertEqual(len(self.b_rows()), 1)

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

    def test_non_file_ledgers_combined(self):
        """@text + deleted_messages + messages.jsonl 差集同步，均不进 missing。"""
        self.add_row("@text/1", data=None, sha=_sha(b"t1"), kind="text", msg_id=1)
        self.add_row("@text/2", data=None, sha=_sha(b"t2"), kind="text", msg_id=2)
        for mid in (5, 6, 7):
            self.a.execute(
                "INSERT INTO deleted_messages(msg_id, deleted_at) VALUES(?,?)",
                (mid, "2026-01-03T00:00:00+00:00"))
        self.a.commit()
        rel = "media/2026/01/a.jpg"
        self.add_row(rel, b"abc")
        self.add_msg(10, rel)
        summary = self.run_ingest()
        self.assertEqual((summary["texts"], summary["deleted"], summary["messages"]),
                         (2, 3, 1))
        self.assertEqual(summary["missing"], [])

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
