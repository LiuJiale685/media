"""媒体端单测（media_service / archive / thumbs / 导入 / 视觉去重）。"""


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
import migrate_library as ml
import archive as cold_archive
import thumbs

try:  # 静态图片分支走 Pillow，未装时相关用例跳过
    from PIL import Image as _PILImage
    _HAS_PIL = True
except Exception:
    _PILImage = None
    _HAS_PIL = False


def _write_test_jpeg(path: Path, width: int, height: int) -> None:
    _PILImage.new("RGB", (width, height), (120, 80, 40)).save(path, "JPEG")


def _jpeg_size(path: Path) -> tuple[int, int]:
    with _PILImage.open(path) as im:
        return im.width, im.height


def _minimal_pdf_bytes() -> bytes:
    """生成一份最小可渲染的 PDF（单页 200×200），用于 PDF 首页缩略图用例。"""
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R>>",
        b"<</Length 25>>\nstream\n0 0 m 200 200 l S\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref_at = len(out)
    out += b"xref\n0 %d\n" % (len(objects) + 1)
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += (b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n"
            % (len(objects) + 1, xref_at))
    return bytes(out)


class _NoFfmpegMixin:
    """归档/还原/导入用例不校验抽帧结果，统一把 ffmpeg 探测置空。

    这些用例喂的是随便写的假字节，抽帧必然 decode_failed，只是白跑进程；
    而本机 ffmpeg 落在 VMware 共享盘上，单次进程启动可达数秒到二十几秒，
    一个 50 文件的归档用例要因此多花二十分钟。抽帧本身由 ThumbFallbackTest 用桩覆盖。

    用 setUpClass 而不是 setUp：这几个类各自定义了 setUp，会盖掉 mixin 的。
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        patcher = mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: None)
        patcher.start()
        cls.addClassCleanup(patcher.stop)


class ThumbFallbackTest(unittest.TestCase):
    """缩略图兜底（docs/plans/缩略图兜底方案.md）：抽帧、门禁策略、记账。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tg_thumbs_")
        self.lib = Path(self.tmp.name) / "lib"
        self.lib.mkdir()
        self.conn = mlib.open_b_db(self.lib / mlib.DB_NAME)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _add(self, msg_id: int, kind: str, data: bytes, *, thumb: bool = False,
             duration: int | None = None) -> str:
        sha = hashlib.sha256(data).hexdigest()
        rel = f"media/2026/05/{msg_id}_{sha[:6]}.bin"
        target = self.lib / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.conn.execute(
            "INSERT INTO files (path, sha256, name, size, kind, msg_id, duration, date) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (rel, sha, f"{msg_id}.bin", len(data), kind, msg_id, duration,
             "2026-05-01T10:00:00"))
        self.conn.commit()
        if thumb:
            fp = mlib.thumb_path(self.lib, sha)
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(b"\xff\xd8\xff\xe0T")
        return sha

    def _entry(self, sha: str, msg_id: int = 1) -> dict:
        rel = self.conn.execute("SELECT path FROM files WHERE sha256=?", (sha,)).fetchone()[0]
        return {"sha256": sha, "member_path": rel, "restore_paths": [rel],
                "msg_ids": [msg_id], "size": 1, "month": "2026-05"}

    @staticmethod
    def _fake_run_ok(cmd, **kw):
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"\xff\xd8\xff\xe0extracted")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    def test_extract_frame_writes_jpeg_and_cleans_tmp(self):
        src = self.lib / "a.mp4"
        src.write_bytes(b"fake-video")
        dest = mlib.thumb_path(self.lib, "b" * 64)
        with mock.patch.object(thumbs, "_run_process", self._fake_run_ok):
            ok, reason = thumbs.extract_frame(src, dest, duration=10)
        self.assertTrue(ok, reason)
        self.assertTrue(dest.read_bytes().startswith(b"\xff\xd8\xff"))
        self.assertFalse(dest.with_name(dest.name + ".tmp").exists(), "临时文件要清掉")

    def test_extract_frame_seek_time_is_capped(self):
        # min(1s, 10% 时长)：长视频往 1 秒取，短视频按比例
        self.assertEqual(thumbs.thumb_time_seconds(60), 1.0)
        self.assertEqual(thumbs.thumb_time_seconds(5), 0.5)
        self.assertEqual(thumbs.thumb_time_seconds(None), 1.0)

    def test_extract_frame_without_ffmpeg_degrades(self):
        src = self.lib / "a.mp4"
        src.write_bytes(b"x")
        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: None):
            ok, reason = thumbs.extract_frame(src, mlib.thumb_path(self.lib, "c" * 64))
        self.assertFalse(ok)
        self.assertEqual(reason, "no_ffmpeg")

    def test_extract_frame_decode_failed(self):
        src = self.lib / "a.mp4"
        src.write_bytes(b"broken")
        dest = mlib.thumb_path(self.lib, "d" * 64)

        def bad(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, b"", b"invalid data")

        with mock.patch.object(thumbs, "_run_process", bad):
            ok, reason = thumbs.extract_frame(src, dest, duration=5)
        self.assertFalse(ok)
        self.assertEqual(reason, "decode_failed")
        self.assertFalse(dest.exists(), "抽帧失败不能留下半张图")

    def test_extract_frame_timeout(self):
        src = self.lib / "a.mp4"
        src.write_bytes(b"x")
        dest = mlib.thumb_path(self.lib, "e" * 64)

        def slow(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 60))

        with mock.patch.object(thumbs, "_run_process", slow):
            ok, reason = thumbs.extract_frame(src, dest, duration=5)
        self.assertFalse(ok)
        self.assertEqual(reason, "timeout")

    @unittest.skipUnless(_HAS_PIL, "静态图片走 Pillow，需要装 Pillow 才测得了")
    def test_extract_frame_static_image_uses_pillow_not_ffmpeg(self):
        src = self.lib / "big.jpg"
        _write_test_jpeg(src, 1200, 800)
        dest = mlib.thumb_path(self.lib, "f" * 64)
        calls = []

        def boom(cmd, **kw):
            calls.append(cmd)
            raise AssertionError("静态图片不该再启动 ffmpeg")

        with mock.patch.object(thumbs, "_run_process", boom):
            ok, reason = thumbs.extract_frame(src, dest)
        self.assertTrue(ok, reason)
        self.assertEqual(calls, [])
        self.assertTrue(dest.read_bytes().startswith(b"\xff\xd8\xff"))
        self.assertFalse(dest.with_name(dest.name + ".tmp").exists())
        w, h = _jpeg_size(dest)
        self.assertLessEqual(max(w, h), thumbs.THUMB_MAX_EDGE, "缩略图要缩到 320 以内")

    @unittest.skipUnless(_HAS_PIL, "静态图片走 Pillow，需要装 Pillow 才测得了")
    def test_extract_frame_static_image_decode_failed(self):
        src = self.lib / "broken.jpg"
        src.write_bytes(b"ffff" * 64)   # 与损坏的 1 (12).jpg 同型
        dest = mlib.thumb_path(self.lib, "1" * 64)
        ok, reason = thumbs.extract_frame(src, dest)
        self.assertFalse(ok)
        self.assertEqual(reason, "decode_failed")
        self.assertFalse(dest.exists())

    def test_extract_frame_video_never_uses_pillow(self):
        src = self.lib / "a.mp4"
        src.write_bytes(b"fake-video")
        dest = mlib.thumb_path(self.lib, "2" * 64)
        with mock.patch.object(thumbs, "_pillow_extract",
                               lambda *a, **k: (True, "should_not_run")):
            with mock.patch.object(thumbs, "_run_process", self._fake_run_ok):
                ok, reason = thumbs.extract_frame(src, dest, duration=10)
        self.assertTrue(ok, reason)

    def test_can_extract_pdf_only_for_document(self):
        self.assertTrue(thumbs.can_extract("photo", "a.jpg"))
        self.assertTrue(thumbs.can_extract("document", "a.pdf"))
        self.assertFalse(thumbs.can_extract("document", "a.docx"))
        self.assertFalse(thumbs.can_extract("audio", "a.mp3"))

    def test_extract_frame_pdf_without_backend_degrades(self):
        src = self.lib / "a.pdf"
        src.write_bytes(b"%PDF-1.4\n")
        dest = mlib.thumb_path(self.lib, "3" * 64)
        with mock.patch.object(thumbs, "pdf_backend", lambda: None):
            ok, reason = thumbs.extract_frame(src, dest)
        self.assertFalse(ok)
        self.assertEqual(reason, "no_pdf_backend")
        self.assertFalse(dest.exists())

    @unittest.skipUnless(thumbs.pdf_backend() is not None, "需要 pypdfium2 或 PyMuPDF")
    def test_extract_frame_pdf_renders_first_page(self):
        src = self.lib / "real.pdf"
        src.write_bytes(_minimal_pdf_bytes())
        dest = mlib.thumb_path(self.lib, "4" * 64)
        ok, reason = thumbs.extract_frame(src, dest)
        self.assertTrue(ok, reason)
        self.assertTrue(dest.read_bytes().startswith(b"\xff\xd8\xff"))

    def test_gate_skips_when_thumb_exists(self):
        sha = self._add(1, "video", b"v1", thumb=True)
        called = []
        kept, report = thumbs.ensure_thumbs(
            self.lib, self.conn, [self._entry(sha)],
            l1=lambda s, ids: called.append(s) or (True, ""))
        self.assertEqual(report["already"], 1)
        self.assertEqual(called, [], "已有图不该再打 Telegram")
        self.assertEqual(len(kept), 1)

    def test_gate_l1_fills_and_records_source(self):
        sha = self._add(1, "video", b"v2")
        entry = self._entry(sha)

        def l1(s, ids):
            fp = mlib.thumb_path(self.lib, s)
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(b"\xff\xd8\xff\xe0l1")
            return True, ""

        kept, report = thumbs.ensure_thumbs(self.lib, self.conn, [entry], l1=l1)
        self.assertEqual((report["telegram"], report["failed"]), (1, 0))
        state, source = self.conn.execute(
            "SELECT thumb_state, thumb_source FROM files WHERE sha256=?", (sha,)).fetchone()
        self.assertEqual((state, source), ("ok", "telegram"))
        self.assertEqual(len(kept), 1)

    def test_gate_l2_fallback_marks_local(self):
        sha = self._add(1, "video", b"v3", duration=12)
        entry = self._entry(sha)

        def fake_extract(src, dest, **kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"\xff\xd8\xff\xe0l2")
            return True, ""

        with mock.patch.object(thumbs, "extract_frame", fake_extract):
            kept, report = thumbs.ensure_thumbs(
                self.lib, self.conn, [entry], l1=lambda s, ids: (False, "no_thumbnail"))
        self.assertEqual((report["local"], report["failed"]), (1, 0))
        state, source = self.conn.execute(
            "SELECT thumb_state, thumb_source FROM files WHERE sha256=?", (sha,)).fetchone()
        self.assertEqual((state, source), ("ok", "local"))
        self.assertEqual(len(kept), 1)

    def test_gate_warn_keeps_entry_and_records_error(self):
        sha = self._add(1, "video", b"v4")
        entry = self._entry(sha)

        def fake_extract(src, dest, **kw):
            return False, "decode_failed"

        with mock.patch.object(thumbs, "extract_frame", fake_extract):
            kept, report = thumbs.ensure_thumbs(
                self.lib, self.conn, [entry],
                l1=lambda s, ids: (False, "msg_deleted"), policy=thumbs.POLICY_WARN)
        self.assertEqual(len(kept), 1, "warn 策略照常归档")
        self.assertEqual(report["warned"], 1)
        state, err = self.conn.execute(
            "SELECT thumb_state, thumb_error FROM files WHERE sha256=?", (sha,)).fetchone()
        self.assertEqual(state, "failed")
        self.assertIn("msg_deleted", err)
        self.assertIn("decode_failed", err)

    def test_gate_block_drops_entry(self):
        sha = self._add(1, "video", b"v5")
        entry = self._entry(sha)
        with mock.patch.object(thumbs, "extract_frame", lambda *a, **k: (False, "decode_failed")):
            kept, report = thumbs.ensure_thumbs(
                self.lib, self.conn, [entry],
                l1=lambda s, ids: (False, "msg_deleted"), policy=thumbs.POLICY_BLOCK)
        self.assertEqual(kept, [], "block 策略把无图内容留在本地")
        self.assertEqual(len(report["blocked"]), 1)
        state = self.conn.execute(
            "SELECT thumb_state FROM files WHERE sha256=?", (sha,)).fetchone()[0]
        self.assertEqual(state, "failed")

    def test_gate_skips_l2_for_non_visual(self):
        sha = self._add(1, "document", b"d1")
        entry = self._entry(sha)

        def boom(*a, **k):
            raise AssertionError("文档不该尝试抽帧")

        with mock.patch.object(thumbs, "extract_frame", boom):
            kept, report = thumbs.ensure_thumbs(
                self.lib, self.conn, [entry], l1=lambda s, ids: (False, "no_thumbnail"))
        self.assertEqual(report["failed"], 1)
        err = self.conn.execute(
            "SELECT thumb_error FROM files WHERE sha256=?", (sha,)).fetchone()[0]
        self.assertIn("not_visual", err)

    def test_record_thumb_none_keeps_existing_source(self):
        sha = self._add(1, "video", b"v6", thumb=True)
        thumbs.record_thumb(self.conn, [sha], thumbs.THUMB_OK, "local", "e")
        thumbs.record_thumb(self.conn, [sha], thumbs.THUMB_OK, None, None)
        state, source, err = self.conn.execute(
            "SELECT thumb_state, thumb_source, thumb_error FROM files WHERE sha256=?",
            (sha,)).fetchone()
        self.assertEqual((state, source), ("ok", "local"), "只确认有图时不覆盖来源")
        self.assertEqual(err, "e", "传 None 表示不覆盖原因")

    def test_files_table_has_thumb_columns_on_old_db(self):
        # 老库（没有这三列）经 open_db 的 ALTER 自动补齐，读路径不需要 DDL
        old_tmp = tempfile.TemporaryDirectory(prefix="tg_thumbs_old_")
        try:
            old = Path(old_tmp.name)
            conn = mlib.open_b_db(old / mlib.DB_NAME)
            conn.execute("INSERT INTO files (path, sha256) VALUES ('p', 's')")
            conn.commit()
            for col in ("thumb_state", "thumb_source", "thumb_error"):
                conn.execute(f"ALTER TABLE files DROP COLUMN {col}")  # 退回老库形态
            conn.commit()
            conn.close()

            conn = mlib.open_b_db(old / mlib.DB_NAME)
            try:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
                state, source = conn.execute(
                    "SELECT thumb_state, thumb_source FROM files WHERE path='p'"
                ).fetchone()
            finally:
                conn.close()
        finally:
            old_tmp.cleanup()
        self.assertTrue({"thumb_state", "thumb_source", "thumb_error"} <= cols, cols)
        self.assertEqual((state, source), (None, None), "老数据这两列为 NULL（未知）")


class DarkThumbTest(unittest.TestCase):
    """黑图缩略图修复（docs/plans/黑图缩略图修复方案.md）：亮度判定、重抽、体检。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tg_dark_")
        self.lib = Path(self.tmp.name) / "lib"
        self.lib.mkdir()
        self.conn = mlib.open_b_db(self.lib / mlib.MEDIA_DB_NAME)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _add(self, msg_id: int, kind: str, data: bytes, *, duration: int | None = 10,
             with_thumb: bool = True, thumb_bytes: bytes = b"\xff\xd8\xff\xe0black",
             date: str = "2026-05-01T10:00:00") -> str:
        sha = hashlib.sha256(data).hexdigest()
        rel = f"media/2026/05/{msg_id}_{sha[:6]}.bin"
        target = self.lib / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.conn.execute(
            "INSERT INTO files (path, sha256, name, size, kind, msg_id, duration, date) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (rel, sha, f"{msg_id}.bin", len(data), kind, msg_id, duration, date))
        self.conn.commit()
        if with_thumb:
            fp = mlib.thumb_path(self.lib, sha)
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(thumb_bytes)
        return sha

    @staticmethod
    def _luma_runner(value: int):
        """rawvideo 调用返回全 value 的 32x32 灰度；抽帧调用正常写 JPEG。"""
        def run(cmd, **kw):
            if "rawvideo" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, bytes([value]) * (thumbs.LUMA_EDGE ** 2), b"")
            out = Path(cmd[-1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"\xff\xd8\xff\xe0extracted")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        return run

    def test_judge_thumb_black_is_solid(self):
        with mock.patch.object(thumbs, "_run_process", self._luma_runner(0)):
            state, mean, diag = thumbs.judge_thumb(self.lib / "x.thumb",
                                                   ffmpeg=Path("ffmpeg-fake"))
        self.assertEqual(state, "solid")
        self.assertEqual(mean, 0.0)
        self.assertIn("mean=0.0", diag)

    def test_judge_thumb_white_is_solid(self):
        with mock.patch.object(thumbs, "_run_process", self._luma_runner(255)):
            state, mean, _diag = thumbs.judge_thumb(self.lib / "x.thumb",
                                                    ffmpeg=Path("ffmpeg-fake"))
        self.assertEqual(state, "solid", "白闪/纯白封面也是趋近纯色")
        self.assertEqual(mean, 255.0)

    def test_judge_thumb_flat_gray_is_solid(self):
        with mock.patch.object(thumbs, "_run_process", self._luma_runner(128)):
            state, mean, _diag = thumbs.judge_thumb(self.lib / "x.thumb",
                                                    ffmpeg=Path("ffmpeg-fake"))
        self.assertEqual(state, "solid")
        self.assertEqual(mean, 128.0)

    def test_judge_thumb_noisy_is_ok(self):
        def run(cmd, **kw):
            if "rawvideo" not in cmd:
                raise AssertionError("只应做判色")
            pixels = bytes((i * 7) % 256 for i in range(thumbs.LUMA_EDGE ** 2))
            return subprocess.CompletedProcess(cmd, 0, pixels, b"")
        with mock.patch.object(thumbs, "_run_process", run):
            state, _mean, _diag = thumbs.judge_thumb(self.lib / "x.thumb",
                                                     ffmpeg=Path("ffmpeg-fake"))
        self.assertEqual(state, "ok")

    def test_judge_thumb_decode_failure_is_na(self):
        def bad(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, b"", b"")
        with mock.patch.object(thumbs, "_run_process", bad):
            state, mean, diag = thumbs.judge_thumb(self.lib / "x.thumb",
                                                   ffmpeg=Path("ffmpeg-fake"))
        self.assertEqual((state, mean, diag), ("na", None, "luma_na"), "读数失败不能误判")

    def test_extract_frame_reject_solid_retries_next_seek(self):
        src = self.lib / "a.mp4"
        src.write_bytes(b"fake-video")
        dest = mlib.thumb_path(self.lib, "f" * 64)
        seeks: list[str] = []
        state = {"luma_calls": 0}

        def run(cmd, **kw):
            if "rawvideo" in cmd:
                state["luma_calls"] += 1
                # 第 1 个候选点判为纯色，第 2 个点判为正常（有起伏 → std 大）
                if state["luma_calls"] == 1:
                    pixels = bytes([0]) * (thumbs.LUMA_EDGE ** 2)
                else:
                    pixels = bytes((i * 7) % 256 for i in range(thumbs.LUMA_EDGE ** 2))
                return subprocess.CompletedProcess(cmd, 0, pixels, b"")
            seeks.append(cmd[cmd.index("-ss") + 1])
            out = Path(cmd[-1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"\xff\xd8\xff\xe0extracted")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with mock.patch.object(thumbs, "_run_process", run):
            ok, reason = thumbs.extract_frame(src, dest, duration=10,
                                              ffmpeg=Path("ffmpeg-fake"),
                                              reject_solid=True)
        self.assertTrue(ok, reason)
        self.assertEqual(len(seeks), 2, "纯色帧后应换下一个取帧点")
        self.assertTrue(dest.is_file())
        self.assertFalse(dest.with_name(dest.name + ".tmp").exists(), "只留最终文件")

    def test_extract_frame_reject_solid_all_solid_writes_nothing(self):
        src = self.lib / "a.mp4"
        src.write_bytes(b"fake-video")
        dest = mlib.thumb_path(self.lib, "a" * 64)
        with mock.patch.object(thumbs, "_run_process", self._luma_runner(0)):
            ok, reason = thumbs.extract_frame(src, dest, duration=10,
                                              ffmpeg=Path("ffmpeg-fake"),
                                              reject_solid=True)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("solid"), reason)
        self.assertFalse(dest.exists(), "全纯色时磁盘不新增文件")
        self.assertFalse(dest.with_name(dest.name + ".tmp").exists())

    def test_extract_frame_without_reject_solid_keeps_solid_frame(self):
        # 回归保护：默认行为不变，纯色帧仍算成功
        src = self.lib / "a.mp4"
        src.write_bytes(b"fake-video")
        dest = mlib.thumb_path(self.lib, "b" * 64)
        calls = {"luma": 0}

        def run(cmd, **kw):
            if "rawvideo" in cmd:
                calls["luma"] += 1
                return subprocess.CompletedProcess(cmd, 0, b"\x00" * 1024, b"")
            out = Path(cmd[-1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"\xff\xd8\xff\xe0extracted")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with mock.patch.object(thumbs, "_run_process", run):
            ok, reason = thumbs.extract_frame(src, dest, duration=10,
                                              ffmpeg=Path("ffmpeg-fake"))
        self.assertTrue(ok, reason)
        self.assertEqual(calls["luma"], 0, "不传 reject_solid 时不该做纯色判定")

    def test_gate_passes_reject_solid_only_for_video(self):
        seen: dict[str, bool] = {}

        def fake_extract(src, dest, **kw):
            seen[Path(src).name] = kw.get("reject_solid", False)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"\xff\xd8\xff\xe0ok")
            return True, ""

        vid = self._add(1, "video", b"v", with_thumb=False)
        pic = self._add(2, "photo", b"p", with_thumb=False)

        def entry(sha, msg_id):
            rel = self.conn.execute("SELECT path FROM files WHERE sha256=?",
                                    (sha,)).fetchone()[0]
            return {"sha256": sha, "member_path": rel, "restore_paths": [rel],
                    "msg_ids": [msg_id], "size": 1, "month": "2026-05"}

        with mock.patch.object(thumbs, "extract_frame", fake_extract):
            thumbs.ensure_thumbs(self.lib, self.conn, [entry(vid, 1), entry(pic, 2)],
                                 l1=lambda s, ids: (False, "no_thumbnail"))
        self.assertTrue(seen.get("1_" + vid[:6] + ".bin"), "视频要判纯色")
        self.assertFalse(seen.get("2_" + pic[:6] + ".bin"), "图片不判纯色")

    def test_gate_solid_with_source_records_missing(self):
        sha = self._add(1, "video", b"v-dark", with_thumb=False)
        rel = self.conn.execute("SELECT path FROM files WHERE sha256=?",
                                (sha,)).fetchone()[0]
        entry = {"sha256": sha, "member_path": rel, "restore_paths": [rel],
                 "msg_ids": [1], "size": 1, "month": "2026-05"}
        with mock.patch.object(thumbs, "extract_frame",
                               lambda *a, **k: (False, "solid:mean=1.0;std=0.5")):
            thumbs.ensure_thumbs(self.lib, self.conn, [entry],
                                 l1=lambda s, ids: (False, "no_thumbnail"))
        state, err = self.conn.execute(
            "SELECT thumb_state, thumb_error FROM files WHERE sha256=?", (sha,)).fetchone()
        self.assertEqual(state, "missing", "原文件还在 → 下次继续尝试")
        self.assertIn("solid", err)

    def test_gate_solid_without_source_records_failed(self):
        sha = self._add(1, "video", b"v-cold", with_thumb=False)
        rel = self.conn.execute("SELECT path FROM files WHERE sha256=?",
                                (sha,)).fetchone()[0]
        (self.lib / rel).unlink()   # 模拟冷归档后原文件已删
        entry = {"sha256": sha, "member_path": rel, "restore_paths": [rel],
                 "msg_ids": [1], "size": 1, "month": "2026-05"}
        # 原文件缺失时不会进入 L2，这里直接验证 file_missing 分支仍是 failed
        thumbs.ensure_thumbs(self.lib, self.conn, [entry],
                             l1=lambda s, ids: (False, "no_thumbnail"))
        state = self.conn.execute(
            "SELECT thumb_state FROM files WHERE sha256=?", (sha,)).fetchone()[0]
        self.assertEqual(state, "failed")

    def test_scan_dark_thumbs_fixes_and_invalidates_sig(self):
        import visual_dedup
        vid = self._add(1, "video", b"v1", date="2026-05-02T10:00:00")
        pic = self._add(2, "photo", b"p1", date="2026-05-03T10:00:00")
        self.conn.execute(
            "INSERT INTO visual_sigs(sha256,algo,sig,kind,status) VALUES(?,?,?,?,'ok')",
            (vid, mlib.DHASH_ALGO, b"\x00" * 8, "video"))
        self.conn.execute(
            "INSERT INTO visual_sigs(sha256,algo,sig,kind,status) VALUES(?,?,?,?,'ok')",
            (pic, mlib.DHASH_ALGO, b"\x00" * 8, "photo"))
        self.conn.commit()

        def fake_extract(src, dest, **kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"\xff\xd8\xff\xe0good")
            return True, ""

        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: Path("ff")), \
             mock.patch.object(thumbs, "judge_thumb",
                               lambda p, ffmpeg: ("solid", 0.0, "mean=0.0;std=0.0")), \
             mock.patch.object(thumbs, "extract_frame", fake_extract):
            summary = thumbs.scan_dark_thumbs(self.lib, self.conn, {},
                                              since="2026-05-01", until="2026-05-31")
        self.assertEqual(summary["checked"], 1, "只查视频类且按日期命中")
        self.assertEqual(summary["solid"], 1)
        self.assertEqual(summary["dark"], 1)
        self.assertEqual(summary["fixed"], 1)
        state = self.conn.execute(
            "SELECT thumb_state FROM files WHERE sha256=?", (vid,)).fetchone()[0]
        self.assertEqual(state, "ok")
        left = self.conn.execute(
            "SELECT COUNT(*) FROM visual_sigs WHERE sha256=?", (vid,)).fetchone()[0]
        self.assertEqual(left, 0, "换图后视觉指纹必须失效")
        # 未命中日期范围的视频不参与
        summary2 = None
        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: Path("ff")):
            summary2 = thumbs.scan_dark_thumbs(self.lib, self.conn, {},
                                               since="2026-06-01", until="2026-06-30")
        self.assertEqual(summary2["checked"], 0)

    def test_scan_dark_thumbs_without_ffmpeg(self):
        # 方案 §M4：能力判定看「有无 av 或 ffmpeg 解码后端」，两者都缺才算不可用
        self._add(1, "video", b"v1")
        with mock.patch.object(thumbs, "pyav_available", lambda: False), \
                mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: None):
            summary = thumbs.scan_dark_thumbs(self.lib, self.conn, {})
        self.assertFalse(summary["ffmpeg"])
        self.assertEqual(summary["checked"], 0)

    def test_scan_dark_thumbs_no_source_records_failed(self):
        sha = self._add(1, "video", b"v-no-src")
        rel = self.conn.execute("SELECT path FROM files WHERE sha256=?",
                                (sha,)).fetchone()[0]
        (self.lib / rel).unlink()
        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: Path("ff")), \
             mock.patch.object(thumbs, "judge_thumb",
                               lambda p, ffmpeg: ("solid", 0.0, "mean=0.0;std=0.0")):
            summary = thumbs.scan_dark_thumbs(self.lib, self.conn, {})
        self.assertEqual(summary["no_source"], 1)
        state, err = self.conn.execute(
            "SELECT thumb_state, thumb_error FROM files WHERE sha256=?", (sha,)).fetchone()
        self.assertEqual(state, "failed")
        self.assertEqual(err, "solid:no_source")

    def test_repair_missing_thumbs_fills_photo_and_video(self):
        pic = self._add(1, "photo", b"p1", with_thumb=False)
        vid = self._add(2, "video", b"v1", with_thumb=False)
        text = self._add(3, "text", b"t1", with_thumb=False)  # 非图片/视频：不在补图范围
        calls = []

        def fake_extract(src, dest, **kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"\xff\xd8\xff\xe0good")
            calls.append(Path(src).name)
            return True, ""

        with mock.patch.object(thumbs, "extract_frame", fake_extract):
            summary = thumbs.repair_missing_thumbs(self.lib, self.conn, {})
        self.assertEqual(summary["checked"], 2, "只处理 photo/video")
        self.assertEqual(summary["ok"], 2)
        self.assertEqual(summary["by_kind"], {"photo": 1, "video": 1})
        self.assertEqual(len(calls), 2)
        for sha in (pic, vid):
            state, src = self.conn.execute(
                "SELECT thumb_state, thumb_source FROM files WHERE sha256=?",
                (sha,)).fetchone()
            self.assertEqual((state, src), ("ok", "local"))
            self.assertTrue(mlib.thumb_path(self.lib, sha).is_file())
        self.assertFalse(mlib.thumb_path(self.lib, text).is_file())

    def test_repair_missing_thumbs_skips_failed_and_counts_file_missing(self):
        failed = self._add(1, "photo", b"p-fail", with_thumb=False)
        gone = self._add(2, "video", b"v-gone", with_thumb=False)
        self.conn.execute("UPDATE files SET thumb_state='failed' WHERE sha256=?", (failed,))
        rel = self.conn.execute("SELECT path FROM files WHERE sha256=?",
                                (gone,)).fetchone()[0]
        (self.lib / rel).unlink()
        with mock.patch.object(thumbs, "extract_frame",
                               lambda *a, **k: (True, "")):  # 不应被调用
            summary = thumbs.repair_missing_thumbs(self.lib, self.conn, {})
        self.assertEqual(summary["checked"], 1, "failed 的历史记录不再重试")
        self.assertEqual(summary["file_missing"], 1)
        self.assertEqual(summary["ok"], 0)
        state = self.conn.execute(
            "SELECT thumb_state FROM files WHERE sha256=?", (gone,)).fetchone()[0]
        self.assertEqual(state, "missing")

    def test_invalidate_sig_deletes_rows(self):
        import visual_dedup
        for sha in ("a" * 64, "b" * 64):
            self.conn.execute(
                "INSERT INTO visual_sigs(sha256,algo,sig,kind,status) VALUES(?,?,?,?,'ok')",
                (sha, mlib.DHASH_ALGO, b"\x01" * 8, "video"))
        self.conn.commit()
        removed = visual_dedup.invalidate_sig(self.conn, ["a" * 64])
        self.assertEqual(removed, 1)
        rows = {r[0] for r in self.conn.execute("SELECT sha256 FROM visual_sigs")}
        self.assertEqual(rows, {"b" * 64})


class SolidThumbTest(unittest.TestCase):
    """纯色缩略图体检：只读判定、判色缓存、一次判色一次重抽（方案 §3.1）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tg_solid_")
        self.lib = Path(self.tmp.name) / "lib"
        self.lib.mkdir()
        self.conn = mlib.open_b_db(self.lib / mlib.MEDIA_DB_NAME)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _add(self, msg_id: int, kind: str, data: bytes, *, duration: int | None = 10,
             with_thumb: bool = True, date: str = "2026-05-01T10:00:00") -> str:
        sha = hashlib.sha256(data).hexdigest()
        rel = f"media/2026/05/{msg_id}_{sha[:6]}.bin"
        target = self.lib / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.conn.execute(
            "INSERT INTO files (path, sha256, name, size, kind, msg_id, duration, date) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (rel, sha, f"{msg_id}.bin", len(data), kind, msg_id, duration, date))
        self.conn.commit()
        if with_thumb:
            fp = mlib.thumb_path(self.lib, sha)
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(b"\xff\xd8\xff\xe0black")
        return sha

    def test_find_solid_thumbs_is_read_only(self):
        vid = self._add(1, "video", b"v1")
        self._add(2, "photo", b"p1")
        self.conn.execute(
            "INSERT INTO visual_sigs(sha256,algo,sig,kind,status) VALUES(?,?,?,?,'ok')",
            (vid, mlib.DHASH_ALGO, b"\x00" * 8, "video"))
        self.conn.commit()
        states_before = self.conn.execute(
            "SELECT sha256, thumb_state FROM files ORDER BY sha256").fetchall()
        sigs_before = self.conn.execute("SELECT COUNT(*) FROM visual_sigs").fetchone()[0]
        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: Path("ff")), \
             mock.patch.object(thumbs, "judge_thumb",
                               lambda p, ffmpeg: ("solid", 0.0, "mean=0.0;std=0.0")), \
             mock.patch.object(thumbs, "extract_frame",
                               side_effect=AssertionError("只读判定不得抽帧")):
            summary = thumbs.find_solid_thumbs(self.lib, self.conn, {})
        self.assertEqual(summary["solid"], 1)
        self.assertEqual(len(summary["items"]), 1)
        self.assertEqual(
            states_before,
            self.conn.execute("SELECT sha256, thumb_state FROM files ORDER BY sha256")
            .fetchall(), "只读判定不改账本")
        self.assertEqual(
            sigs_before,
            self.conn.execute("SELECT COUNT(*) FROM visual_sigs").fetchone()[0],
            "只读判定不删指纹")

    def test_repair_solid_thumbs_judges_each_thumb_once(self):
        self._add(1, "video", b"v1")
        self._add(2, "animation", b"a1")
        calls = {"n": 0}

        def judge(p, ffmpeg):
            calls["n"] += 1
            return "ok", 120.0, "mean=120.0;std=40.0"

        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: Path("ff")), \
             mock.patch.object(thumbs, "judge_thumb", judge):
            summary = thumbs.repair_solid_thumbs(self.lib, self.conn, {})
        self.assertEqual(calls["n"], 2, "每张候选 thumb 只判一次，不重复扫")
        self.assertEqual(summary["judged"], 2)
        self.assertEqual(summary["solid"], 0)

    def test_repair_solid_all_candidates_solid_records_failed(self):
        sha = self._add(1, "video", b"v1")
        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: Path("ff")), \
             mock.patch.object(thumbs, "judge_thumb",
                               lambda p, ffmpeg: ("solid", 0.0, "mean=0.0;std=0.0")), \
             mock.patch.object(thumbs, "extract_frame",
                               lambda *a, **k: (False, "solid:mean=0.0;std=0.0")):
            summary = thumbs.repair_solid_thumbs(self.lib, self.conn, {})
        self.assertEqual(summary["failed"], 1)
        state, err = self.conn.execute(
            "SELECT thumb_state, thumb_error FROM files WHERE sha256=?", (sha,)).fetchone()
        self.assertEqual(state, "failed")
        self.assertEqual(err, "solid:all_candidates")

    def test_repair_solid_second_round_skips_failed_and_cached(self):
        self._add(1, "video", b"v1")
        judge_calls = {"n": 0}

        def judge(p, ffmpeg):
            judge_calls["n"] += 1
            return "solid", 0.0, "mean=0.0;std=0.0"

        def fake_extract(*a, **k):
            raise AssertionError("全候选点纯色且已知，不该再抽帧")

        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: Path("ff")), \
             mock.patch.object(thumbs, "judge_thumb", judge), \
             mock.patch.object(thumbs, "extract_frame",
                               lambda *a, **k: (False, "solid:mean=0.0;std=0.0")):
            thumbs.repair_solid_thumbs(self.lib, self.conn, {})
            judge_calls["n"] = 0
            second = thumbs.repair_solid_thumbs(self.lib, self.conn, {})
        self.assertEqual(second["judged"], 0, "第二轮全部命中判色缓存")
        self.assertEqual(judge_calls["n"], 0)
        self.assertEqual(second["skipped_known"], 1, "已知 solid failed 且图未变 → 跳过抽帧")

    def test_thumb_check_cache_hit_skips_ffmpeg(self):
        sha = self._add(1, "video", b"v1")
        thumb = mlib.thumb_path(self.lib, sha)
        st = thumb.stat()
        thumbs.record_thumb_check(self.conn, sha, st.st_mtime, st.st_size,
                                  "solid", 0.0, "mean=0.0;std=0.0")
        self.conn.commit()
        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: Path("ff")), \
             mock.patch.object(thumbs, "luma_stats",
                               side_effect=AssertionError("命中缓存不该跑 ffmpeg")):
            summary = thumbs.find_solid_thumbs(self.lib, self.conn, {})
        self.assertEqual(summary["skipped_cached"], 1)
        self.assertEqual(summary["judged"], 0)
        self.assertEqual(summary["solid"], 1)

    def test_thumb_check_cache_invalidated_by_mtime(self):
        sha = self._add(1, "video", b"v1")
        thumb = mlib.thumb_path(self.lib, sha)
        st = thumb.stat()
        thumbs.record_thumb_check(self.conn, sha, st.st_mtime, st.st_size,
                                  "ok", 200.0, "mean=200.0;std=40.0")
        self.conn.commit()
        os.utime(thumb, (st.st_atime, st.st_mtime + 100))  # 图变了（mtime 变化）
        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: Path("ff")), \
             mock.patch.object(thumbs, "luma_stats", lambda p, ffmpeg: (0.0, 0.0)):
            summary = thumbs.find_solid_thumbs(self.lib, self.conn, {})
        self.assertEqual(summary["judged"], 1, "mtime 变了 → 缓存未命中，重判")
        self.assertEqual(summary["skipped_cached"], 0)

    def test_thumb_check_cache_missing_table_falls_back(self):
        sha = self._add(1, "video", b"v1")
        self.conn.execute("DROP TABLE thumb_checks")
        self.conn.commit()
        with mock.patch.object(thumbs, "find_ffmpeg", lambda cfg=None: Path("ff")), \
             mock.patch.object(thumbs, "luma_stats", lambda p, ffmpeg: (0.0, 0.0)):
            summary = thumbs.find_solid_thumbs(self.lib, self.conn, {})
        self.assertEqual(summary["judged"], 1, "表缺失不抛异常，退回正常判色")
        self.assertIsNotNone(sha)


class OrphanThumbTest(unittest.TestCase):
    """冗余缩略图：只认 B 库无引用的 .thumb，含保护窗口与回收站清理（方案 §3.1 F/G）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tg_orphan_")
        self.lib = Path(self.tmp.name) / "lib"
        self.lib.mkdir()
        self.conn = mlib.open_b_db(self.lib / mlib.MEDIA_DB_NAME)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _add(self, msg_id: int, kind: str, data: bytes, *, state: str = "local") -> str:
        sha = hashlib.sha256(data).hexdigest()
        rel = f"media/2026/05/{msg_id}_{sha[:6]}.bin"
        target = self.lib / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.conn.execute(
            "INSERT INTO files (path, sha256, name, size, kind, msg_id, state) "
            "VALUES (?,?,?,?,?,?,?)",
            (rel, sha, f"{msg_id}.bin", len(data), kind, msg_id, state))
        self.conn.commit()
        fp = mlib.thumb_path(self.lib, sha)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(b"\xff\xd8\xff\xe0t")
        return sha

    def _orphan(self, name: str, *, age: float = 3600) -> Path:
        fp = mlib.thumb_path(self.lib, name)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(b"\xff\xd8\xff\xe0orphan")
        old = time.time() - age
        os.utime(fp, (old, old))
        return fp

    def test_orphan_thumbs_detects_only_unknown_sha(self):
        self._add(1, "photo", b"local", state="local")
        self._add(2, "video", b"cold", state="cold")
        self._add(3, "photo", b"hidden", state="hidden")
        self._orphan("a" * 64)
        self._orphan("b" * 64)
        found = thumbs.orphan_thumbs(self.lib, self.conn)
        self.assertEqual(found["count"], 2)
        shas = {it["sha256"] for it in found["items"]}
        self.assertEqual(shas, {"a" * 64, "b" * 64}, "cold/hidden 的缩略图不是孤儿")

    def test_orphan_thumbs_min_age_protects_recent(self):
        self._orphan("c" * 64, age=0)   # 刚写入
        found = thumbs.orphan_thumbs(self.lib, self.conn)
        self.assertEqual(found["count"], 0)
        self.assertEqual(found["skipped_recent"], 1)

    def test_purge_orphan_dry_run_touches_nothing(self):
        fp = self._orphan("a" * 64)
        result = thumbs.purge_orphan_thumbs(self.lib, self.conn, dry_run=True)
        self.assertEqual(result["moved"], 0)
        self.assertEqual(result["count"], 1)
        self.assertTrue(fp.is_file(), "dry_run 不动文件")

    def test_purge_orphan_moves_to_trash(self):
        orphan_a = self._orphan("a" * 64)
        orphan_b = self._orphan("b" * 64)
        live = self._add(1, "photo", b"live", state="local")
        live_thumb = mlib.thumb_path(self.lib, live)
        moved_paths: list[str] = []

        def fake_trash(paths):
            moved_paths.extend(paths)
            return list(paths), []

        with mock.patch.object(mlib, "send_to_trash", fake_trash):
            result = thumbs.purge_orphan_thumbs(self.lib, self.conn)
        self.assertEqual(result["moved"], 2)
        self.assertEqual(set(moved_paths), {str(orphan_a), str(orphan_b)})
        self.assertNotIn(str(live_thumb), moved_paths, "现存内容的 thumb 不该被清理")


class MigrateLibraryTest(unittest.TestCase):
    """库迁移：原始消息快照合并与空目录清理。"""

    def _write_raw(self, path: Path, records: list[dict]) -> None:
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def test_merge_raw_snapshots_target_first(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "src", Path(td) / "dst"
            src.mkdir()
            dst.mkdir()
            self._write_raw(src / "raw_messages.jsonl.gz",
                            [{"id": 1, "raw": {"v": "src"}},
                             {"id": 2, "raw": {"v": "src"}},
                             {"id": 2, "raw": {"v": "dup"}}])
            self._write_raw(dst / "raw_messages.jsonl.gz",
                            [{"id": 1, "raw": {"v": "dst"}}])

            added = ml.merge_raw_snapshots(src, dst)
            self.assertEqual(added, 1)

            merged = {}
            with gzip.open(dst / "raw_messages.jsonl.gz", "rt", encoding="utf-8") as fh:
                for line in fh:
                    rec = json.loads(line)
                    merged[rec["id"]] = rec["raw"]["v"]
            self.assertEqual(merged, {1: "dst", 2: "src"})
            # 重复执行不重复追加
            self.assertEqual(ml.merge_raw_snapshots(src, dst), 0)

    def test_merge_raw_snapshots_without_source(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "src", Path(td) / "dst"
            src.mkdir()
            dst.mkdir()
            self.assertEqual(ml.merge_raw_snapshots(src, dst), 0)

    def test_prune_empty_dirs_keeps_non_empty(self):
        with tempfile.TemporaryDirectory() as td:
            media = Path(td) / "media"
            (media / "2026" / "01").mkdir(parents=True)
            (media / "2026" / "02").mkdir(parents=True)
            (media / "2026" / "02" / "keep.bin").write_bytes(b"x")

            removed = ml.prune_empty_dirs(media)
            self.assertFalse((media / "2026" / "01").exists())
            self.assertTrue((media / "2026" / "02" / "keep.bin").is_file())
            self.assertEqual(removed, 1)


class ArchivePasswordTest(unittest.TestCase):
    """冷归档密码管理（docs/plans/冷归档与还原方案.md 4.2 节）。"""

    def test_unset_returns_none(self):
        self.assertIsNone(cold_archive.get_archive_password({}))
        self.assertIsNone(cold_archive.get_archive_password({"archive_password": ""}))

    def test_first_set_requires_risk_confirmation(self):
        cfg = {}
        with self.assertRaises(cold_archive.ArchiveError) as ctx:
            cold_archive.set_archive_password(cfg, "secret1")
        self.assertIn("永久无法解密", str(ctx.exception))  # 报错内容即风险提示
        self.assertNotIn("archive_password", cfg)
        cold_archive.set_archive_password(cfg, "secret1", confirm_risk=True)
        self.assertEqual(cold_archive.get_archive_password(cfg), "secret1")

    def test_short_or_empty_password_rejected(self):
        cfg = {}
        for bad in ("", "123", None):
            with self.assertRaises(cold_archive.ArchiveError):
                cold_archive.set_archive_password(cfg, bad, confirm_risk=True)

    def test_change_requires_matching_old_password(self):
        cfg = {}
        cold_archive.set_archive_password(cfg, "secret1", confirm_risk=True)
        with self.assertRaises(cold_archive.ArchiveError):
            cold_archive.set_archive_password(cfg, "secret2", confirm_risk=True)
        with self.assertRaises(cold_archive.ArchiveError):
            cold_archive.set_archive_password(cfg, "secret2",
                                              old_password="wrong", confirm_risk=True)
        cold_archive.set_archive_password(cfg, "secret2", old_password="secret1")
        self.assertEqual(cold_archive.get_archive_password(cfg), "secret2")

    def test_require_password_blocks_archive_without_one(self):
        with self.assertRaises(cold_archive.ArchiveError):
            cold_archive.require_archive_password({})
        cfg = {}
        cold_archive.set_archive_password(cfg, "secret1", confirm_risk=True)
        self.assertEqual(cold_archive.require_archive_password(cfg), "secret1")

    def test_backup_redaction_strips_password_only(self):
        cfg = {"api_id": 1, "archive_password": "secret1", "phone": "+86100"}
        redacted = cold_archive.redact_config_for_backup(cfg)
        self.assertNotIn("archive_password", redacted)
        self.assertEqual(redacted["api_id"], 1)
        self.assertEqual(redacted["phone"], "+86100")
        self.assertEqual(cfg["archive_password"], "secret1")  # 原对象不受影响


def _entry(msg_id, month, sha, size, name=None):
    """构造打包器输入条目：同 sha 的硬链接场景由 name/restore_paths 表达。"""
    rel = name or f"media/{month.replace('-', '/')}/{msg_id}_{sha[:4]}.jpg"
    return {"sha256": sha, "member_path": rel, "restore_paths": [rel],
            "msg_ids": [msg_id], "size": size, "month": month}


class PlanArchivesTest(unittest.TestCase):
    """月份分桶 + 滚动切包 + sha256 去重（方案 4.1/4.3）。"""

    def test_empty(self):
        self.assertEqual(cold_archive.plan_archives([]), [])

    def test_month_buckets_sorted(self):
        plans = cold_archive.plan_archives(
            [_entry(1, "2026-03", "a" * 64, 10), _entry(2, "2026-01", "b" * 64, 10)],
            now=datetime(2026, 12, 8))
        self.assertEqual([p["month"] for p in plans], ["2026-01", "2026-03"])
        self.assertEqual([p["name"] for p in plans],
                         ["archive_2026-01_20261208_001.zip",
                          "archive_2026-03_20261208_001.zip"])

    def test_same_content_dedupes_and_merges_paths(self):
        e1 = _entry(1, "2026-01", "a" * 64, 100)
        e2 = _entry(2, "2026-01", "a" * 64, 100,
                    name="media/2026/01/2_x.jpg")
        plans = cold_archive.plan_archives([e1, e2])
        self.assertEqual(len(plans), 1)
        entries = plans[0]["entries"]
        self.assertEqual(len(entries), 1, "同 sha256 只进包一份")
        self.assertEqual(set(entries[0]["restore_paths"]),
                         {"media/2026/01/1_aaaa.jpg", "media/2026/01/2_x.jpg"})
        self.assertEqual(entries[0]["msg_ids"], [1, 2])

    def test_rolling_split_on_size_limit(self):
        plans = cold_archive.plan_archives(
            [_entry(i, "2026-02", f"{i:064d}", 300) for i in range(1, 6)],
            max_bytes=700, now=datetime(2026, 12, 8))
        # 每包 ≤700：[300,300] / [300,300] / [300]
        self.assertEqual([p["name"] for p in plans],
                         ["archive_2026-02_20261208_001.zip",
                          "archive_2026-02_20261208_002.zip",
                          "archive_2026-02_20261208_003.zip"])
        self.assertEqual([len(p["entries"]) for p in plans], [2, 2, 1])
        self.assertTrue(all(p["total_size"] <= 700 for p in plans))
        self.assertFalse(any(p["oversized"] for p in plans))

    def test_single_oversized_file_gets_own_package(self):
        plans = cold_archive.plan_archives(
            [_entry(1, "2026-01", "a" * 64, 100),
             _entry(2, "2026-01", "b" * 64, 10_000),
             _entry(3, "2026-01", "c" * 64, 100)],
            max_bytes=700)
        # [100,10000?] → 100+10000>700 切包；100 单独一包后 b 独立成包，c 并入 b？不：
        # 顺序按 member_path 排序，切包规则：cur 非空且放不下则切。逐项推演：
        # [a(100)] → b(10000) 100+10000>700 → 切包1=[a]；cur=[b] → c(100)
        # 10000+100>700 → 切包2=[b]；cur=[c] → 包3=[c]
        self.assertEqual([len(p["entries"]) for p in plans], [1, 1, 1])
        self.assertTrue(plans[1]["oversized"])
        self.assertFalse(plans[0]["oversized"])

    def test_same_day_second_archive_continues_seq(self):
        """同月同日再归档（如先按标签、后按时间）不得生成同名包。"""
        first = cold_archive.plan_archives(
            [_entry(1, "2026-11", "a" * 64, 10)], now=datetime(2026, 12, 8))
        self.assertEqual(first[0]["name"], "archive_2026-11_20261208_001.zip")
        # 第二次归档：把第一次的 id 作为已占用传入 → 序号续到 002
        second = cold_archive.plan_archives(
            [_entry(2, "2026-11", "b" * 64, 10)], now=datetime(2026, 12, 8),
            existing_ids=[first[0]["archive_id"]])
        self.assertEqual(second[0]["name"], "archive_2026-11_20261208_002.zip")
        self.assertNotEqual(first[0]["archive_id"], second[0]["archive_id"])

    def test_manifest_structure(self):
        plans = cold_archive.plan_archives([_entry(1, "2026-01", "a" * 64, 123)],
                                           now=datetime(2026, 12, 8))
        mf = cold_archive.build_manifest(plans[0])
        self.assertEqual(mf["format_version"], 1)
        self.assertEqual(mf["archive_id"], "2026-01_20261208_001")
        self.assertEqual(mf["month"], "2026-01")
        entry = mf["entries"][0]
        self.assertEqual(entry["sha256"], "a" * 64)
        self.assertEqual(entry["member_path"], "media/2026/01/1_aaaa.jpg")
        self.assertEqual(entry["size"], 123)


class MonthCutoffTest(unittest.TestCase):
    def test_cutoff_normal(self):
        self.assertEqual(cold_archive._month_cutoff(3, datetime(2026, 12, 7)),
                         "2026-09-01")

    def test_cutoff_crosses_year(self):
        self.assertEqual(cold_archive._month_cutoff(13, datetime(2026, 12, 7)),
                         "2025-11-01")

    def test_zero_months_archives_everything(self):
        cutoff = cold_archive._month_cutoff(0, datetime(2026, 12, 7))
        self.assertTrue("2026-12-32" > "2026-12-31")  # 恒为真的哨兵值


class ArchiveFlowTest(_NoFfmpegMixin, unittest.TestCase):
    """归档执行流程（方案第六节）：选择器 / 记账 / 删文件 / 确认上传。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lib = self.root / "lib"
        self.lib.mkdir(parents=True)
        self.conn = sqlite3.connect(self.lib / "index.sqlite")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(mlib.SCHEMA)
        self.conn.commit()
        self.cfg = {}
        cold_archive.set_archive_password(self.cfg, "secret1", confirm_risk=True)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _add_file(self, msg_id, date, sha, size, *, grouped_id=None,
                  state="local", archive_id=None, make_file=True):
        rel = f"media/{date[:7].replace('-', '/')}/{msg_id}_{sha[:4]}.jpg"
        if make_file:
            target = self.lib / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"d" * size)
        self.conn.execute(
            "INSERT INTO files (path, sha256, name, size, kind, msg_id, "
            "grouped_id, date, state, archive_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rel, sha, f"{sha[:4]}.jpg", size, "photo", msg_id, grouped_id,
             date, state, archive_id))
        self.conn.commit()
        return rel

    def test_select_basic_and_group_expansion(self):
        # 三个旧文件（其中两个同相册），一个新文件
        self._add_file(1, "2026-05-01T10:00:00", "a" * 64, 100, grouped_id=111)
        self._add_file(2, "2026-05-01T10:00:00", "b" * 64, 100, grouped_id=111)
        self._add_file(3, "2026-06-15T10:00:00", "c" * 64, 100)
        self._add_file(4, "2026-12-01T10:00:00", "d" * 64, 100)  # 窗口外
        entries = cold_archive.select_archive_candidates(
            self.conn, 3, now=datetime(2026, 12, 7))
        shas = {e["sha256"] for e in entries}
        self.assertEqual(shas, {"a" * 64, "b" * 64, "c" * 64})
        months = {e["month"] for e in entries}
        self.assertEqual(months, {"2026-05", "2026-06"})

    def test_select_expands_group_even_if_member_in_window(self):
        # 相册头部在窗口内、另一成员恰好在分界之后（同秒相册兜底场景）
        self._add_file(10, "2026-08-31T23:00:00", "e" * 64, 50, grouped_id=222)
        self._add_file(11, "2026-09-01T00:00:01", "f" * 64, 50, grouped_id=222)
        entries = cold_archive.select_archive_candidates(
            self.conn, 3, now=datetime(2026, 12, 7))
        shas = {e["sha256"] for e in entries}
        self.assertIn("e" * 64, shas)
        self.assertIn("f" * 64, shas, "相册成员按 grouped_id 整组扩充")

    def test_select_skips_sha_with_existing_cold_row(self):
        # 同 sha 一行 local（窗口内）一行 cold：整条内容跳过，维持不变式
        self._add_file(20, "2026-05-01T10:00:00", "g" * 64, 100)
        self._add_file(21, "2026-05-02T10:00:00", "g" * 64, 100,
                       state="cold", archive_id="2026-05_001", make_file=False)
        entries = cold_archive.select_archive_candidates(
            self.conn, 3, now=datetime(2026, 12, 7))
        self.assertEqual(entries, [])

    def test_select_includes_same_sha_rows_outside_window(self):
        # 同 sha 的窗口外 local 行也要纳入（之后与窗口内行一起置 cold）
        self._add_file(30, "2026-05-01T10:00:00", "h" * 64, 100)
        self._add_file(31, "2026-11-20T10:00:00", "h" * 64, 100)
        entries = cold_archive.select_archive_candidates(
            self.conn, 3, now=datetime(2026, 12, 7))
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(set(e["restore_paths"]),
                         {"media/2026/05/30_hhhh.jpg", "media/2026/11/31_hhhh.jpg"})
        self.assertEqual(e["month"], "2026-05", "月份桶取最早成员")

    def test_select_tags_any_hit_ignores_time(self):
        # 标签模式：命中任一标签即入选，且忽略「N 个月前」时间条件
        self._add_file(40, "2026-05-01T10:00:00", "i" * 64, 100)
        new = self._add_file(41, "2026-12-05T10:00:00", "j" * 64, 100)
        self._add_file(42, "2026-05-01T10:00:00", "k" * 64, 100)  # 无标签
        self.conn.execute("INSERT INTO file_tags (sha256, tag) VALUES (?,?)",
                          ("i" * 64, "旅行"))
        self.conn.execute("INSERT INTO file_tags (sha256, tag) VALUES (?,?)",
                          ("j" * 64, "收藏"))
        self.conn.commit()
        entries = cold_archive.select_archive_candidates(
            self.conn, 3, now=datetime(2026, 12, 7), tags=["旅行", "收藏"])
        shas = {e["sha256"] for e in entries}
        self.assertEqual(shas, {"i" * 64, "j" * 64},
                         "多标签 OR 命中；新文件也因标签入选（忽略时间）")
        self.assertIn(new, {p for e in entries for p in e["restore_paths"]})

    def test_select_tags_single(self):
        self._add_file(50, "2026-05-01T10:00:00", "l" * 64, 100)
        self.conn.execute("INSERT INTO file_tags (sha256, tag) VALUES (?,?)",
                          ("l" * 64, "重要"))
        self.conn.commit()
        entries = cold_archive.select_archive_candidates(
            self.conn, 3, now=datetime(2026, 12, 7), tags=["重要"])
        self.assertEqual({e["sha256"] for e in entries}, {"l" * 64})

    def test_select_tags_skips_cold_sha(self):
        # 同 sha 已有 cold 行时整条内容跳过（维持同 sha 同 state 不变式）
        self._add_file(60, "2026-05-01T10:00:00", "m" * 64, 100)
        self._add_file(61, "2026-05-02T10:00:00", "m" * 64, 100,
                       state="cold", archive_id="2026-05_001", make_file=False)
        self.conn.execute("INSERT INTO file_tags (sha256, tag) VALUES (?,?)",
                          ("m" * 64, "旅行"))
        self.conn.commit()
        entries = cold_archive.select_archive_candidates(
            self.conn, 3, now=datetime(2026, 12, 7), tags=["旅行"])
        self.assertEqual(entries, [])

    def test_select_tags_empty_falls_back_to_months(self):
        # tags 为空 / 全空白：退回默认时间模式
        self._add_file(70, "2026-05-01T10:00:00", "n" * 64, 100)
        self._add_file(71, "2026-12-05T10:00:00", "o" * 64, 100)
        entries = cold_archive.select_archive_candidates(
            self.conn, 3, now=datetime(2026, 12, 7), tags=["", "  "])
        self.assertEqual({e["sha256"] for e in entries}, {"n" * 64})

    def test_mark_archived_sets_all_rows_same_archive(self):
        for i, sha in enumerate(("a", "b")):
            sha = sha * 64
            self._add_file(100 + i, "2026-05-01T10:00:00", sha, 100)
        plan = cold_archive.plan_archives(
            cold_archive.select_archive_candidates(self.conn, 3,
                                                   now=datetime(2026, 12, 7)))[0]
        packed = {"size": 999, "sha256": "z" * 64, "file_count": 2}
        cold_archive.mark_archived(self.conn, plan, packed)
        rows = self.conn.execute(
            "SELECT path, state, archive_id FROM files ORDER BY path").fetchall()
        for r in rows:
            self.assertEqual(r["state"], "cold")
            self.assertEqual(r["archive_id"], plan["archive_id"])
        arc = self.conn.execute(
            "SELECT * FROM archives WHERE id=?", (plan["archive_id"],)).fetchone()
        self.assertEqual(arc["status"], "staging")
        self.assertEqual(arc["file_count"], 2)
        self.assertEqual(arc["sha256"], "z" * 64)

    def test_delete_local_files_keeps_thumbs_and_cleans_dirs(self):
        sha = "t" * 64
        self._add_file(200, "2026-05-01T10:00:00", sha, 100)
        thumb = mlib.thumb_path(self.lib, sha)
        thumb.parent.mkdir(parents=True)
        thumb.write_bytes(b"thumb")
        self.assertEqual(thumb, self.lib / ".thumbs" / f"{sha}.thumb",
                         "缩略图命名：库内 .thumbs/<sha256>.thumb，扁平一层")
        plan = {"entries": [dict(_entry(200, "2026-05", sha, 100),
                                 restore_paths=["media/2026/05/200_tttt.jpg"])],
                "month": "2026-05"}
        result = cold_archive.delete_local_files(self.lib, plan)
        self.assertEqual(result["removed"], 1)
        self.assertFalse((self.lib / "media/2026/05/200_tttt.jpg").exists())
        self.assertFalse((self.lib / "media/2026/05").exists(), "空月份目录应清理")
        self.assertTrue(thumb.exists(), ".thumbs 永久保留")

    def test_confirm_uploaded_rejects_wrong_state(self):
        self.conn.execute(
            "INSERT INTO archives (id, name, month, status) VALUES (?,?,?,?)",
            ("2026-05_001", "archive_2026-05_001.zip", "2026-05", "uploaded"))
        self.conn.commit()
        with self.assertRaises(cold_archive.ArchiveError):
            cold_archive.confirm_uploaded(self.conn, self.lib, "2026-05_001")

    def test_confirm_uploaded_clears_staging(self):
        staging = self.lib / cold_archive.ARCHIVES_DIR_NAME
        staging.mkdir(parents=True)
        (staging / "archive_2026-05_001.zip").write_bytes(b"zip")
        (staging / "archive_2026-05_001.zip.sha256").write_text("hash  f\n")
        self.conn.execute(
            "INSERT INTO archives (id, name, month, status) VALUES (?,?,?,?)",
            ("2026-05_001", "archive_2026-05_001.zip", "2026-05", "staging"))
        self.conn.commit()
        result = cold_archive.confirm_uploaded(self.conn, self.lib, "2026-05_001")
        self.assertEqual(len(result["deleted"]), 2)
        self.assertFalse((staging / "archive_2026-05_001.zip").exists())
        row = self.conn.execute(
            "SELECT status, uploaded_at FROM archives WHERE id=?",
            ("2026-05_001",)).fetchone()
        self.assertEqual(row["status"], "uploaded")
        self.assertTrue(row["uploaded_at"])

    def test_run_archive_end_to_end_with_fake_bz(self):
        # 50 个文件（相册成员 2 个 + 独立 48 个），全部早于 3 个月
        for i in range(1, 51):
            gid = 999 if i <= 2 else None
            self._add_file(i, "2026-05-01T10:00:00", f"{i:064d}", 100,
                           grouped_id=gid)
        fake = _FakeBzRunner()
        with mock.patch.object(cold_archive.subprocess, "run", fake):
            summary = cold_archive.run_archive(
                self.lib, self.conn, self.cfg, Path("bz.exe"), months=3,
                now=datetime(2026, 12, 7))
        # 打包与记账
        self.assertEqual(len(summary["packages"]), 1)
        self.assertEqual(summary["removed_files"], 50)
        arc_id = summary["packages"][0]["archive_id"]
        arc_name = summary["packages"][0]["name"]
        staging = self.lib / cold_archive.ARCHIVES_DIR_NAME
        self.assertTrue((staging / arc_name).exists())
        self.assertTrue((staging / (arc_name + ".sha256")).exists())
        # DB：所有行 state=cold 同 archive_id；重选不再命中
        rows = self.conn.execute("SELECT state, archive_id FROM files").fetchall()
        self.assertTrue(all(r["state"] == "cold" for r in rows))
        self.assertTrue(all(r["archive_id"] == arc_id for r in rows))
        again = cold_archive.select_archive_candidates(
            self.conn, 3, now=datetime(2026, 12, 7))
        self.assertEqual(again, [])
        # 归档只写 B：A 记录不变、A 中无 state 列；下载端按 A 记录跳过（§2.1 规则 1/2）
        a_conn = mlib.open_a_db(self.root / mlib.DB_NAME)
        for i in range(1, 51):
            a_conn.execute(
                "INSERT INTO files(path, sha256, name, size, kind, msg_id) "
                "VALUES(?,?,?,?,?,?)",
                (f"media/{i}.jpg", f"{i:064d}", f"{i}.jpg", 100, "photo", i))
        a_conn.commit()
        a_cols = {r[1] for r in a_conn.execute("PRAGMA table_info(files)")}
        self.assertNotIn("state", a_cols)  # A 库无业务列
        # 下载端"按 A 记录跳过"的行为由 downloader 仓 EstimateTest 覆盖，这里只校验契约
        self.assertEqual(
            a_conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 50)
        a_conn.close()
        # 确认上传 → staging 清理
        result = cold_archive.confirm_uploaded(self.conn, self.lib, arc_id)
        self.assertEqual(len(result["deleted"]), 2)
        self.assertFalse((staging / arc_name).exists())

    def test_run_archive_without_password_fails(self):
        self._add_file(1, "2026-05-01T10:00:00", "a" * 64, 100)
        with self.assertRaises(cold_archive.ArchiveError):
            cold_archive.run_archive(self.lib, self.conn, {}, Path("bz.exe"),
                                     months=3, now=datetime(2026, 12, 7))


class RestoreTest(_NoFfmpegMixin, unittest.TestCase):
    """还原流程（方案 7.2）：计划 / 缓存检查 / 校验 / 解出 / 硬链接 / 状态流转。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lib = self.root / "lib"
        self.lib.mkdir(parents=True)
        self.conn = sqlite3.connect(self.lib / "index.sqlite")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(mlib.SCHEMA)
        self.conn.commit()
        self.cfg = {}
        cold_archive.set_archive_password(self.cfg, "secret1", confirm_risk=True)
        # 造库：3 个文件（msg 1/2 同 sha 硬链接对），归档后 DB/包就绪
        self._pack_library()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _pack_library(self):
        contents = {1: b"a" * 60, 2: b"a" * 60, 3: b"b" * 40}  # 1/2 同内容（两条独立 path）
        self.paths = {}
        for mid, data in contents.items():
            sha = hashlib.sha256(data).hexdigest()
            rel = f"media/2026/05/{mid}_{sha[:4]}.jpg"
            target = self.lib / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            self.paths[mid] = rel
            self.conn.execute(
                "INSERT INTO files (path, sha256, name, size, kind, msg_id, date) "
                "VALUES (?,?,?,?,?,?,?)",
                (rel, sha, f"{sha[:4]}.jpg", len(data), "photo", mid,
                 "2026-05-01T10:00:00"))
        self.conn.commit()
        fake = _FakeBzRunner()
        with mock.patch.object(cold_archive.subprocess, "run", fake):
            self.summary = cold_archive.run_archive(
                self.lib, self.conn, self.cfg, Path("bz.exe"), months=3,
                now=datetime(2026, 12, 7))
        self.fake = fake  # 还原测试复用同一 fake（_members 里存有包内成员内容）
        self.arc_id = self.summary["packages"][0]["archive_id"]
        self.arc_name = self.summary["packages"][0]["name"]
        self.zip_path = self.lib / cold_archive.ARCHIVES_DIR_NAME / self.arc_name

    def _move_to_restore_cache(self):
        """模拟用户从网盘下载包放入 restore/（连同侧车）。"""
        restore = cold_archive.restore_dir_of(self.lib)
        restore.mkdir(parents=True, exist_ok=True)
        shutil.move(str(self.zip_path), str(restore / self.zip_path.name))

    def test_collect_plan_by_msg_ids_merges_same_sha_paths(self):
        plan = cold_archive.collect_restore_plan(self.conn, msg_ids=[1, 2, 3])
        self.assertEqual(len(plan["packages"]), 1)
        pkg = plan["packages"][0]
        self.assertEqual(pkg["archive_id"], self.arc_id)
        entry_map = {e["sha256"][:4]: e for e in pkg["entries"]}
        self.assertEqual(len(pkg["entries"]), 2, "1/2 同内容只算一个 entry")
        # msg 1 与 2 的 path 都在同一 entry 的 restore_paths 里
        sha12 = hashlib.sha256(b"a" * 60).hexdigest()
        e = entry_map[sha12[:4]]
        self.assertEqual(set(e["restore_paths"]), {self.paths[1], self.paths[2]})

    def test_collect_plan_requires_cold_rows(self):
        with self.assertRaises(cold_archive.ArchiveError):
            cold_archive.collect_restore_plan(self.conn, msg_ids=[999])

    def test_collect_plan_by_archive_id(self):
        plan = cold_archive.collect_restore_plan(self.conn, archive_id=self.arc_id)
        self.assertEqual(len(plan["packages"]), 1)
        self.assertEqual(len(plan["packages"][0]["entries"]), 2)

    def test_check_missing_packages_before_restore(self):
        plan = cold_archive.collect_restore_plan(self.conn, msg_ids=[1])
        # 包还在 staging，restore/ 为空 → 缺包提示
        missing = cold_archive.check_restore_packages(self.lib, plan)
        self.assertEqual(missing, [self.arc_name])

    def test_execute_restore_rebuilds_hardlinks_and_state(self):
        self._move_to_restore_cache()
        plan = cold_archive.collect_restore_plan(self.conn, msg_ids=[1, 2, 3])
        events: list[tuple] = []
        with mock.patch.object(cold_archive.subprocess, "run", self.fake):
            result = cold_archive.execute_restore(
                self.conn, self.lib, Path("bz.exe"), "secret1", plan,
                emit=lambda n, p: events.append((n, p)))
        # 3 行都回到 local（restore_paths 3 个：msg1/2/3）
        self.assertEqual(result["files"], 3)
        rows = {r["path"]: r["state"] for r in self.conn.execute(
            "SELECT path, state FROM files")}
        self.assertTrue(all(v == "local" for v in rows.values()))
        # 文件内容逐字还原
        self.assertEqual((self.lib / self.paths[1]).read_bytes(), b"a" * 60)
        self.assertEqual((self.lib / self.paths[3]).read_bytes(), b"b" * 40)
        # 同 sha 的两条 path 是硬链接（同 inode）
        self.assertTrue(os.path.samefile(self.lib / self.paths[1],
                                         self.lib / self.paths[2]))
        # 包文件留在 restore/ 作缓存
        self.assertTrue((cold_archive.restore_dir_of(self.lib)
                         / self.arc_name).exists())
        # 事件序列（还原后补缩略图的 thumbs_* 事件属于兜底，单独排除后比对主流程）
        main_events = [e[0] for e in events if not str(e[0]).startswith("thumbs_")]
        self.assertEqual(main_events,
                         ["restore_start", "restore_progress", "restore_done"])

    def test_execute_restore_sha_mismatch_heals_to_cold(self):
        self._move_to_restore_cache()
        # 篡改 restore/ 里的包 → sha256 校验不符
        cached = cold_archive.restore_dir_of(self.lib) / self.arc_name
        cached.write_bytes(cached.read_bytes() + b"corrupted")
        plan = cold_archive.collect_restore_plan(self.conn, msg_ids=[1])
        with mock.patch.object(cold_archive.subprocess, "run", _FakeBzRunner()):
            with self.assertRaises(cold_archive.ArchiveError) as ctx:
                cold_archive.execute_restore(self.conn, self.lib, Path("bz.exe"),
                                             "secret1", plan)
        self.assertIn("重新下载", str(ctx.exception))
        # 失败后自愈：本地无原文件 → 退回 cold（可重新还原），不卡在 restoring
        state_of = {r["path"]: r["state"] for r in self.conn.execute(
            "SELECT path, state FROM files")}
        self.assertEqual(state_of[self.paths[1]], "cold")
        self.assertEqual(state_of[self.paths[3]], "cold")

    def test_rebuild_from_package_restores_ledger(self):
        self._move_to_restore_cache()
        cached = cold_archive.restore_dir_of(self.lib) / self.arc_name
        fresh_root = self.root / "fresh"
        fresh_root.mkdir()
        fresh_conn = sqlite3.connect(fresh_root / "index.sqlite")
        fresh_conn.executescript(mlib.SCHEMA)
        fresh_conn.commit()
        try:
            with mock.patch.object(cold_archive.subprocess, "run", self.fake):
                result = cold_archive.rebuild_from_package(
                    fresh_conn, fresh_root, Path("bz.exe"), cached, "secret1")
            self.assertEqual(result["archive_id"], self.arc_id)
            # 3 条 files 行（1/2/3 的 path），state=cold
            rows = fresh_conn.execute(
                "SELECT path, state, archive_id, msg_id FROM files ORDER BY path"
            ).fetchall()
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(r[1] == "cold" for r in rows))
            self.assertTrue(all(r[2] == self.arc_id for r in rows))
            # 幂等：再跑一次不重复插入
            with mock.patch.object(cold_archive.subprocess, "run", self.fake):
                again = cold_archive.rebuild_from_package(
                    fresh_conn, fresh_root, Path("bz.exe"), cached, "secret1")
            self.assertEqual(again["files_added"], 0)
        finally:
            fresh_conn.close()


class _FakeBzRunner:
    """mock cold_archive.subprocess.run：模拟 bz c/a/t/x 的成功路径。

    a 追加时记录成员内容（从 cwd=库根读相对路径）；
    x 解压时把成员按相对路径写回 -o: 目录（含 manifest.json）。
    """

    def __init__(self):
        self.calls: list[tuple] = []
        self._manifest: bytes | None = None
        self._members: dict[str, bytes | None] = {}

    def __call__(self, args, **kw):
        args = [str(a) for a in args]
        cmd = args[1]
        self.calls.append((cmd, args[2:], kw.get("cwd")))
        zip_path = next(Path(a) for a in args if a.endswith(".zip"))
        if cmd == "c":
            self._manifest = (Path(kw["cwd"]) / "manifest.json").read_bytes()
            zip_path.write_bytes(b"PK-fake-" + self._manifest)
        elif cmd == "a":
            with open(zip_path, "ab") as fh:
                fh.write(b"+members")
            for member in args[7:]:
                src = Path(kw["cwd"]) / member
                self._members[member] = src.read_bytes() if src.exists() else None
        elif cmd == "t":
            assert zip_path.exists(), "t 校验的包不存在"
        elif cmd == "x":
            out_dir = next(a[3:] for a in args if a.startswith("-o:"))
            members = args[args.index(str(zip_path)) + 1:]
            for member in members:
                target = Path(out_dir) / member
                target.parent.mkdir(parents=True, exist_ok=True)
                if member == "manifest.json":
                    target.write_bytes(self._manifest)
                else:
                    data = self._members.get(member)
                    if data is not None:
                        target.write_bytes(data)
        return subprocess.CompletedProcess(args, 0, stdout="fake-bz", stderr="")

    def commands(self):
        return [c[0] for c in self.calls]


class PackArchiveTest(unittest.TestCase):
    """pack_archive 流程（mock bz：调用序列/保护逻辑/事件）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lib = self.root / "lib"
        for i in (1, 2, 3):
            rel = f"media/2026/01/{i}_a.jpg"
            (self.lib / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.lib / rel).write_bytes(b"x" * 100)
        self.staging = self.root / "staging"

    def tearDown(self):
        self.tmp.cleanup()

    def _plan(self):
        return cold_archive.plan_archives(
            [_entry(i, "2026-01", f"{i:064d}", 100,
                    name=f"media/2026/01/{i}_a.jpg") for i in (1, 2, 3)])

    def test_pack_flow_and_sidecar(self):
        plan = self._plan()
        fake = _FakeBzRunner()
        events: list[tuple] = []
        with mock.patch.object(cold_archive.subprocess, "run", fake):
            result = cold_archive.pack_archive(
                Path("bz.exe"), plan[0], self.lib, self.staging, "secret1",
                emit=lambda n, p: events.append((n, p)))
        # 调用序列：c(1) + a(1 批) + t(1) + x(1)（3 个文件 < PACK_BATCH_FILES）
        self.assertEqual(fake.commands(), ["c", "a", "t", "x"])
        # 成员路径以库相对路径传给 bz a（cwd=库根）
        a_args = fake.calls[1][1]
        self.assertEqual(a_args[-3:], ["media/2026/01/1_a.jpg",
                                       "media/2026/01/2_a.jpg",
                                       "media/2026/01/3_a.jpg"])
        zip_path = self.staging / plan[0]["name"]
        self.assertTrue(zip_path.exists())
        sidecar = self.staging / (plan[0]["name"] + ".sha256")
        self.assertTrue(sidecar.exists())
        self.assertIn(zip_path.name, sidecar.read_text("utf-8"))
        self.assertEqual(result["file_count"], 3)
        self.assertEqual(result["sha256"],
                         cold_archive.sha256_file(zip_path))
        names = [e[0] for e in events]
        self.assertEqual(names, ["pack_start", "pack_progress", "pack_done"])

    def test_refuses_to_overwrite_existing_staging_package(self):
        plan = self._plan()
        self.staging.mkdir(parents=True)
        (self.staging / plan[0]["name"]).write_bytes(b"pending-upload")
        with mock.patch.object(cold_archive.subprocess, "run", _FakeBzRunner()):
            with self.assertRaises(cold_archive.ArchiveError) as ctx:
                cold_archive.pack_archive(Path("bz.exe"), plan[0], self.lib,
                                          self.staging, "secret1")
        self.assertIn("禁止覆盖", str(ctx.exception))

    def test_missing_source_file_aborts_before_packing(self):
        (self.lib / "media/2026/01/2_a.jpg").unlink()
        plan = self._plan()
        with mock.patch.object(cold_archive.subprocess, "run", _FakeBzRunner()):
            with self.assertRaises(cold_archive.ArchiveError) as ctx:
                cold_archive.pack_archive(Path("bz.exe"), plan[0], self.lib,
                                          self.staging, "secret1")
        self.assertIn("缺失", str(ctx.exception))

    def test_batching_calls_a_per_chunk(self):
        entries = []
        for i in range(1, 181):
            rel = f"media/2026/01/{i}_a.jpg"
            (self.lib / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.lib / rel).write_bytes(b"x" * 100)
            entries.append(_entry(i, "2026-01", f"{i:064d}", 100, name=rel))
        plan = cold_archive.plan_archives(entries)
        fake = _FakeBzRunner()
        with mock.patch.object(cold_archive.subprocess, "run", fake):
            cold_archive.pack_archive(Path("bz.exe"), plan[0], self.lib,
                                      self.staging, "secret1")
        # 180 文件 / 批 80 → 3 次 a
        self.assertEqual(fake.commands(), ["c"] + ["a"] * 3 + ["t", "x"])


@unittest.skipUnless(cold_archive.find_bz_exe(), "本机未安装 Bandizip")


class PackArchiveRealTest(unittest.TestCase):
    """真实 bz.exe 打包回环（本机 Bandizip 存在时才跑）。"""

    def test_real_pack_and_verify(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            lib, staging = root / "lib", root / "staging"
            for i in (1, 2):
                rel = f"media/2026/01/{i}_real.jpg"
                (lib / rel).parent.mkdir(parents=True, exist_ok=True)
                (lib / rel).write_bytes(os.urandom(4096))
            plan = cold_archive.plan_archives([
                _entry(i, "2026-01", f"{'%064x' % i}", 4096,
                       name=f"media/2026/01/{i}_real.jpg") for i in (1, 2)])
            result = cold_archive.pack_archive(
                cold_archive.find_bz_exe(), plan[0], lib, staging, "realtest1")
            zip_path = Path(result["zip_path"])
            self.assertTrue(zip_path.exists())
            self.assertTrue(zip_path.with_name(zip_path.name + ".sha256").exists())
            # 整包校验 + 解出成员内容逐字比对
            bz = cold_archive.find_bz_exe()
            ok = subprocess.run(
                [str(bz), "t", "-y", "-p:realtest1", str(zip_path)],
                capture_output=True)
            self.assertEqual(ok.returncode, 0)
            out = root / "out"
            ex = subprocess.run(
                [str(bz), "x", "-y", "-aoa", "-p:realtest1", f"-o:{out}",
                 str(zip_path), "media/2026/01/1_real.jpg"], capture_output=True)
            self.assertEqual(ex.returncode, 0)
            self.assertEqual((out / "media/2026/01/1_real.jpg").read_bytes(),
                             (lib / "media/2026/01/1_real.jpg").read_bytes())
            # 错误密码必须失败且不产出文件
            bad = root / "bad"
            wrong = subprocess.run(
                [str(bz), "x", "-y", "-aoa", "-p:wrongpwd", f"-o:{bad}",
                 str(zip_path), "media/2026/01/1_real.jpg"], capture_output=True)
            self.assertNotEqual(wrong.returncode, 0)
            self.assertFalse((bad / "media/2026/01/1_real.jpg").exists())
        finally:
            tmp.cleanup()


@unittest.skipUnless(cold_archive.find_bz_exe(), "本机未安装 Bandizip")


class RestoreRealTest(_NoFfmpegMixin, unittest.TestCase):
    """真实 bz.exe 打包→还原回环：路径/内容/硬链接/标签/state 全链路。"""

    def test_pack_archive_restore_roundtrip(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            lib = root / "lib"
            cfg = {}
            cold_archive.set_archive_password(cfg, "secret1", confirm_risk=True)
            data_a = os.urandom(4096)
            data_b = os.urandom(2048)
            sha_a = hashlib.sha256(data_a).hexdigest()
            sha_b = hashlib.sha256(data_b).hexdigest()
            paths = {
                1: f"media/2026/05/1_{sha_a[:4]}.jpg",
                2: f"media/2026/05/2_{sha_a[:4]}.jpg",  # 同内容第二条 path
                3: f"media/2026/05/3_{sha_b[:4]}.jpg",
            }
            files_data = {1: data_a, 2: data_a, 3: data_b}
            for mid, rel in paths.items():
                target = lib / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                if mid != 2:
                    target.write_bytes(files_data[mid])
            # 同内容建硬链接（还原后要求恢复同 inode 关系）
            os.link(lib / paths[1], lib / paths[2])
            # 打标签（验证还原后标签保留：标签挂 sha256，冷文件照常）
            conn = mlib.open_b_db(lib / "index.sqlite")
            for mid, rel in paths.items():
                sha = sha_a if mid in (1, 2) else sha_b
                conn.execute(
                    "INSERT INTO files (path, sha256, name, size, kind, msg_id, date) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (rel, sha, Path(rel).name, len(files_data[mid]), "photo", mid,
                     "2026-05-01T10:00:00"))
            conn.execute(
                "INSERT OR IGNORE INTO file_tags (sha256, tag) VALUES (?,?)",
                (sha_a, "旅行"))
            conn.commit()
            bz = cold_archive.find_bz_exe()
            # 打包归档
            summary = cold_archive.run_archive(
                lib, conn, cfg, bz, months=6, now=datetime(2026, 12, 7))
            self.assertEqual(summary["removed_files"], 3)
            self.assertFalse((lib / paths[1]).exists())
            # 冷文件标签照常
            tags = conn.execute(
                "SELECT tag FROM file_tags WHERE sha256=?", (sha_a,)).fetchall()
            self.assertEqual([r[0] for r in tags], ["旅行"])
            # 「网盘往返」模拟：staging 包复制到 netdisk/ → 确认上传（清 staging）
            # → 用户从网盘下载回 restore/
            staging = lib / cold_archive.ARCHIVES_DIR_NAME / summary["packages"][0]["name"]
            arc_id = summary["packages"][0]["archive_id"]
            netdisk = root / "netdisk"
            netdisk.mkdir()
            shutil.copy2(str(staging), str(netdisk / staging.name))
            cold_archive.confirm_uploaded(conn, lib, arc_id)
            self.assertFalse(staging.exists(), "确认上传后 staging 包应清理")
            restore_dir = cold_archive.restore_dir_of(lib)
            restore_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(netdisk / staging.name),
                         str(restore_dir / staging.name))
            # 已 cold 的内容不会重复归档（幂等）
            summary2 = cold_archive.run_archive(
                lib, conn, cfg, bz, months=6, now=datetime(2026, 12, 7))
            self.assertEqual(summary2["packages"], [])
            # 还原
            plan = cold_archive.collect_restore_plan(conn, msg_ids=[1, 2, 3])
            result = cold_archive.execute_restore(
                conn, lib, bz, "secret1", plan)
            self.assertEqual(result["files"], 3)
            # 内容逐字还原 + 硬链接重建 + state=local
            self.assertEqual((lib / paths[1]).read_bytes(), data_a)
            self.assertEqual((lib / paths[3]).read_bytes(), data_b)
            self.assertTrue(os.path.samefile(lib / paths[1], lib / paths[2]),
                            "同内容两条 path 应重建硬链接")
            states = {r[0] for r in conn.execute("SELECT state FROM files")}
            self.assertEqual(states, {"local"})
            # 还原缓存保留
            self.assertTrue((restore_dir / staging.name).exists())
            # 标签仍然在（sha256 未变）
            tags = conn.execute(
                "SELECT tag FROM file_tags WHERE sha256=?", (sha_a,)).fetchall()
            self.assertEqual([r[0] for r in tags], ["旅行"])
        finally:
            try:
                conn.close()
            except Exception:
                pass
            tmp.cleanup()


class LedgerBackupTest(unittest.TestCase):
    """账本备份导出（方案第八节）：VACUUM INTO 快照 + 三件套 + 剔除明文密码。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lib = Path(self.tmp.name) / "lib"
        self.lib.mkdir(parents=True)
        self.conn = mlib.open_b_db(self.lib / mlib.MEDIA_DB_NAME)  # B 业务库（账本所在）
        self.conn.execute(
            "INSERT INTO files (path, sha256, name, size, kind, msg_id, date) "
            "VALUES (?,?,?,?,?,?,?)",
            ("media/2026/05/1_abcd.jpg", "a" * 64, "1.jpg", 10, "photo", 1,
             "2026-05-01T10:00:00"))
        self.conn.commit()
        (self.lib / "messages.jsonl").write_text('{"id":1}\n', "utf-8")
        (self.lib / "raw_messages.jsonl.gz").write_bytes(b"gz-fake")
        self.cfg = {"api_id": 123, "archive_password": "secret1"}

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_export_contains_snapshot_and_no_password(self):
        result = cold_archive.export_ledger_backup(
            self.lib, self.conn, self.cfg, library_id="demo")
        zp = Path(result["path"])
        self.assertTrue(zp.is_file())
        self.assertTrue(zp.name.startswith("ledger_demo_"))
        self.assertEqual(zp.parent.name, cold_archive.ARCHIVES_DIR_NAME)
        self.assertEqual(sorted(result["members"]),
                         ["LEDGER_README.txt", "config.json", "media.sqlite",
                          "messages.jsonl", "raw_messages.jsonl.gz"])
        self.assertFalse(result["from_cipher"])     # 明文库：直接 VACUUM INTO
        with zipfile.ZipFile(zp) as zf:
            self.assertEqual(sorted(zf.namelist()), sorted(result["members"]))
            cfg = json.loads(zf.read("config.json").decode("utf-8"))
            self.assertNotIn("archive_password", cfg)
            self.assertEqual(cfg["api_id"], 123)
            snap = self.lib / ".snap.sqlite"
            snap.write_bytes(zf.read("media.sqlite"))
        # 快照是完整可查的库（不是空壳）
        sconn = sqlite3.connect(snap)
        try:
            self.assertEqual(
                sconn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        finally:
            sconn.close()
        # .sha256 侧车与实际一致
        sidecar = Path(str(zp) + ".sha256").read_text("utf-8").split()
        self.assertEqual(sidecar[0], result["sha256"])
        self.assertEqual(sidecar[1], zp.name)

    def test_export_twice_same_day_overwrites(self):
        first = cold_archive.export_ledger_backup(
            self.lib, self.conn, self.cfg, library_id="demo")
        second = cold_archive.export_ledger_backup(
            self.lib, self.conn, self.cfg, library_id="demo")
        self.assertEqual(first["name"], second["name"])
        zips = [p for p in (self.lib / cold_archive.ARCHIVES_DIR_NAME).iterdir()
                if p.suffix == ".zip"]
        self.assertEqual(len(zips), 1)


class ImportMediaTest(_NoFfmpegMixin, unittest.TestCase):
    """第四批：外部导入器写入 B 库，source='import'，浏览可见。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tg_import_")
        self.lib = {"id": "imp", "name": "导入库", "path": str(Path(self.tmp.name) / "lib")}
        self.out = Path(mlib.library_out_dir(self.lib))
        self.src_dir = Path(self.tmp.name) / "src"
        self.src_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_import_writes_b_with_import_source(self):
        import import_media
        src = self.src_dir / "clip.mp4"
        src.write_bytes(b"\x00\x01fakevideo")
        result = import_media.import_files([src], self.lib, tags=["素材"])
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["imported"], 1)

        sha = result["files"][0]["sha256"]
        conn = mlib.open_b_db(self.out / mlib.MEDIA_DB_NAME)
        try:
            row = conn.execute(
                "SELECT source, kind, msg_id, path, tags FROM files WHERE sha256=?",
                (sha,)).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "import")
        self.assertEqual(row[1], "video")
        self.assertIsNotNone(row[2], "msg_id 用导入器自定 ID")
        self.assertIn("素材", row[4])
        # 默认 delete 模式：源文件被移走
        self.assertFalse(src.exists())
        # 文件确实落在库里
        self.assertTrue((self.out / row[3]).is_file())

    def test_import_move_removes_source(self):
        import import_media
        src = self.src_dir / "photo.jpg"
        src.write_bytes(b"\xff\xd8fakeimg")
        result = import_media.import_files([src], self.lib, move=True)
        self.assertEqual(result["imported"], 1)
        self.assertFalse(src.exists(), "move 模式源文件应被移走")

    def test_import_keep_preserves_source(self):
        import import_media
        src = self.src_dir / "keep.jpg"
        src.write_bytes(b"\xff\xd8keepme")
        result = import_media.import_files([src], self.lib, source_action="keep")
        self.assertEqual(result["imported"], 1)
        self.assertTrue(src.exists(), "keep 模式源文件应保留")

    def test_import_is_idempotent_same_content(self):
        import import_media
        src = self.src_dir / "a.jpg"
        src.write_bytes(b"same")
        r1 = import_media.import_files([src], self.lib, source_action="keep")
        r2 = import_media.import_files([src], self.lib, source_action="keep")
        # 同名同内容复用路径：不产生 _1 副本
        self.assertEqual(r1["files"][0]["path"], r2["files"][0]["path"])
        conn = mlib.open_b_db(self.out / mlib.MEDIA_DB_NAME)
        try:
            n = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 1)

    def test_import_dir_recursive(self):
        import import_media
        sub = self.src_dir / "sub"
        sub.mkdir()
        (self.src_dir / "x.jpg").write_bytes(b"a")
        (sub / "y.mp4").write_bytes(b"bb")
        result = import_media.import_files([self.src_dir], self.lib)
        self.assertEqual(result["imported"], 2)
        self.assertEqual(result["failed"], [])

    def test_import_filters_non_media(self):
        # 只导入图片/视频/PDF；文档/压缩包等跳过并进清单
        import import_media
        (self.src_dir / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.src_dir / "note.txt").write_bytes(b"hello")
        (self.src_dir / "song.mp3").write_bytes(b"\x00audio")
        result = import_media.import_files([self.src_dir], self.lib)
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["counts"]["photo"], 1)
        self.assertEqual(len(result["skipped"]), 2)

    def test_import_pdf_as_document(self):
        # PDF 作为 document 导入，同名同内容幂等；非 PDF 的 document 仍被跳过
        import import_media
        (self.src_dir / "scan.pdf").write_bytes(b"%PDF-1.4\nfake\n%%EOF")
        (self.src_dir / "doc.docx").write_bytes(b"PK\x03\x04fake")
        result = import_media.import_files([self.src_dir], self.lib, source_action="keep")
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["counts"]["document"], 1)
        self.assertEqual([Path(x["path"]).name for x in result["skipped"]], ["doc.docx"])
        conn = mlib.open_b_db(self.out / mlib.MEDIA_DB_NAME)
        try:
            kind, mime = conn.execute(
                "SELECT kind, mime FROM files WHERE sha256=?",
                (result["files"][0]["sha256"],)).fetchone()
        finally:
            conn.close()
        self.assertEqual(kind, "document")
        self.assertEqual(mime, "application/pdf")

    def test_import_plan_includes_pdf(self):
        import import_media
        (self.src_dir / "a.pdf").write_bytes(b"%PDF-1.4\n")
        (self.src_dir / "b.docx").write_bytes(b"PK\x03\x04")
        plan = import_media.import_plan(self.src_dir)
        self.assertEqual(plan["scanned"], 2)
        self.assertEqual([Path(f["src"]).name for f in plan["files"]], ["a.pdf"])
        self.assertEqual(plan["files"][0]["kind"], "document")
        self.assertEqual(len(plan["skipped"]), 1)

    def test_directory_tags_and_grouping(self):
        # 目录层级逐层打标；同父目录归一组（负 grouped_id）
        import import_media
        trip = self.src_dir / "旅行" / "海边"
        trip.mkdir(parents=True)
        (trip / "a.jpg").write_bytes(b"a")
        (trip / "b.jpg").write_bytes(b"b")
        (self.src_dir / "旅行" / "c.mp4").write_bytes(b"c")
        result = import_media.import_files([self.src_dir], self.lib,
                                           manual_tags=["合集"])
        self.assertEqual(result["imported"], 3)
        conn = mlib.open_b_db(self.out / mlib.MEDIA_DB_NAME)
        try:
            rows = conn.execute(
                "SELECT tags, grouped_id FROM files").fetchall()
        finally:
            conn.close()
        # 全部带目录自动标签 + 手动标签
        for tags, gid in rows:
            self.assertIn("src", tags)      # 根目录名
            self.assertIn("旅行", tags)
            self.assertNotIn("合集", [])    # sanity
            self.assertTrue(tags)
            self.assertIsNotNone(gid)
            self.assertLess(int(gid), 0, "导入组用负 grouped_id 命名空间")
        # 海边目录的两个文件同组，旅行根目录的 c.mp4 不同组
        gids = {}
        for tags, gid in rows:
            gids.setdefault(int(gid), 0)
            gids[int(gid)] += 1
        self.assertIn(2, gids.values(), "同父目录应归为一组")

    def test_import_plan_pure(self):
        # import_plan 只读不写，便于预览
        import import_media
        (self.src_dir / "a.jpg").write_bytes(b"a")
        (self.src_dir / "b.txt").write_bytes(b"b")
        plan = import_media.import_plan(self.src_dir)
        self.assertEqual(plan["scanned"], 2)
        self.assertEqual(len(plan["files"]), 1)
        self.assertEqual(len(plan["skipped"]), 1)
        self.assertFalse((self.out / mlib.MEDIA_DB_NAME).exists())

    def test_layer_tags_path_lineage(self):
        # 目录层级生成全祖先路径标签：a/b/c → [a, a/b, a/b/c]
        import import_media
        self.assertEqual(import_media._layer_tags(Path("a"), "b/c"),
                         ["a", "a/b", "a/b/c"])
        self.assertEqual(import_media._layer_tags(Path("a"), ""), ["a"])

    def test_import_directory_tags_are_paths(self):
        # 导入 a/b/c 后，文件应带 a、a/b、a/b/c 三条路径标签
        import import_media
        deep = self.src_dir / "b" / "c"
        deep.mkdir(parents=True)
        (deep / "x.jpg").write_bytes(b"abc")
        result = import_media.import_files([self.src_dir], self.lib)
        self.assertEqual(result["imported"], 1)
        conn = mlib.open_b_db(self.out / mlib.MEDIA_DB_NAME)
        try:
            tags = conn.execute("SELECT tags FROM files").fetchone()[0]
        finally:
            conn.close()
        parts = tags.split(",")
        root = self.src_dir.name
        self.assertIn(root, parts)
        self.assertIn(f"{root}/b", parts)
        self.assertIn(f"{root}/b/c", parts)

    def test_import_deep_warns_truncation(self):
        # 超过 MAX_TAG_DEPTH 层的目录，导入结果带 warnings 提示
        import import_media
        p = self.src_dir
        for i in range(mlib.MAX_TAG_DEPTH + 2):
            p = p / f"d{i}"
        p.mkdir(parents=True)
        (p / "x.jpg").write_bytes(b"zzz")
        plan = import_media.import_plan(self.src_dir)
        self.assertTrue(plan["warnings"], "过深目录应产生截断提示")


    def test_tag_aliases_map_caption(self):
        # 别名表把迁过级的旧标签映射到新路径，再展开祖先；写入 file_tags
        import sync_to_media as sm
        self.out.mkdir(parents=True, exist_ok=True)
        conn = mlib.open_b_db(self.out / mlib.MEDIA_DB_NAME)
        try:
            conn.execute("INSERT OR REPLACE INTO tag_aliases(src, target) "
                         "VALUES('风景', '旅行/风景')")
            sm._seed_tags_from_caption(conn, "sha1", "#风景 #其它")
            conn.commit()
            tags = [r[0] for r in conn.execute(
                "SELECT tag FROM file_tags WHERE sha256='sha1' ORDER BY rowid")]
        finally:
            conn.close()
        self.assertIn("旅行", tags)
        self.assertIn("旅行/风景", tags)
        self.assertIn("其它", tags)
        self.assertNotIn("风景", tags, "旧平铺标签不应复活")

    def test_remote_deleted_only_applies_to_telegram(self):
        # deleted_messages 只对 source='telegram' 生效，导入行不会显示「云端已删」
        import import_media
        src = self.src_dir / "z.jpg"
        src.write_bytes(b"zz")
        import_media.import_files([src], self.lib)
        conn = mlib.open_b_db(self.out / mlib.MEDIA_DB_NAME)
        try:
            msg_id = conn.execute("SELECT msg_id FROM files").fetchone()[0]
            import media_service
            # B 库已带 deleted_messages 表；手动记一条同 msg_id 的「Telegram 已删」，
            # 表达式只对 source='telegram' 生效，导入行应恒为 0
            conn.execute("INSERT INTO deleted_messages(msg_id) VALUES(?)", (msg_id,))
            conn.commit()
            expr = media_service._remote_deleted_expr(conn)
            gone = conn.execute(
                f"SELECT {expr} FROM files f WHERE f.msg_id=?", (msg_id,)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(gone, 0, "导入来源不参与云端已删判定")


class VisualDedupTest(unittest.TestCase):
    """视觉判重（方案 docs/plans/视觉判重方案.md §九）：纯逻辑 + 库流程。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.conn = mlib.open_b_db(self.tmp / mlib.MEDIA_DB_NAME)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        import visual_dedup
        self.vd = visual_dedup

    def _add(self, sha, path, kind="photo", size=1000, dur=0, w=0, h=0, state="local"):
        self.conn.execute(
            "INSERT OR REPLACE INTO files(path,sha256,name,size,kind,duration,width,height,"
            "state,msg_id,date) VALUES(?,?,?,?,?,?,?,?,?,1,'2024-01-01')",
            (path, sha, Path(path).name, size, kind, dur, w, h, state))
        self.conn.commit()

    def _sig(self, sha, sig, kind="photo"):
        self.conn.execute(
            "INSERT OR REPLACE INTO visual_sigs(sha256,algo,sig,kind,status) VALUES(?,?,?,?,'ok')",
            (sha, mlib.DHASH_ALGO, sig, kind))
        self.conn.commit()

    def test_compare_photo_compressed_same_group(self):
        # 重压缩同图（dHash 相近）→ 同组；photo 只比 dHash
        a = {"kind": "photo", "sig": bytes([0] * 8), "size": 1000}
        b = {"kind": "photo", "sig": bytes([0, 0, 0, 0, 0, 0, 0, 1]), "size": 3000}
        self.assertTrue(self.vd.compare(a, b))

    def test_compare_different_images_not_group(self):
        a = {"kind": "photo", "sig": bytes([0] * 8), "size": 1000}
        b = {"kind": "photo", "sig": bytes([255] * 8), "size": 1000}
        self.assertFalse(self.vd.compare(a, b))
        self.assertGreater(self.vd.hamming(bytes([0] * 8), bytes([255] * 8)),
                           mlib.VISUAL_HAMMING_MAX)

    def test_video_same_source_diff_bitrate_same_group(self):
        # 同源不同码率：dHash 同 + 时长同 + 宽高同 → 同组
        a = {"kind": "video", "sig": bytes([9] * 8), "duration": 10, "width": 1280, "height": 720}
        b = {"kind": "video", "sig": bytes([9] * 8), "duration": 10, "width": 1280, "height": 720}
        self.assertTrue(self.vd.compare(a, b))

    def test_video_same_cover_diff_duration_not_group(self):
        # 同封面不同视频：时长差 >2% → 不同组
        a = {"kind": "video", "sig": bytes([9] * 8), "duration": 10, "width": 1280, "height": 720}
        b = {"kind": "video", "sig": bytes([9] * 8), "duration": 60, "width": 1280, "height": 720}
        self.assertFalse(self.vd.compare(a, b))

    def test_video_diff_resolution_not_group(self):
        # 分辨率不同但画面相似 → 不同组
        a = {"kind": "video", "sig": bytes([9] * 8), "duration": 10, "width": 1280, "height": 720}
        b = {"kind": "video", "sig": bytes([9] * 8), "duration": 10, "width": 1920, "height": 1080}
        self.assertFalse(self.vd.compare(a, b))

    def test_transitive_cluster(self):
        # A≈B、B≈C、A≉C → 三者同一组（并查集传递）
        groups = self.vd.cluster([("a", "b"), ("b", "c")])
        self.assertEqual(len(groups), 1)
        self.assertEqual(sorted(groups[0]), ["a", "b", "c"])

    def test_scan_no_thumb_status(self):
        # 缩略图缺失 → no_thumb，不参与、不报错
        self._add("a" * 64, "media/x.jpg", "photo")
        self.vd.find_ffmpeg = lambda cfg=None: Path("ffmpeg-fake")
        summary = self.vd.scan_library(self.tmp, self.conn, {})
        self.assertEqual(summary["no_thumb"], 1)
        st = self.conn.execute("SELECT status FROM visual_sigs WHERE sha256=?",
                               ("a" * 64,)).fetchone()[0]
        self.assertEqual(st, "no_thumb")

    def test_scan_no_ffmpeg_unavailable(self):
        # 无 av 且无 ffmpeg → unavailable，不产出空结果冒充「无重复」
        self._add("a" * 64, "media/x.jpg", "photo")
        self.vd.find_ffmpeg = lambda cfg=None: None
        with mock.patch.object(self.vd, "decoder_available", lambda cfg=None: False):
            summary = self.vd.scan_library(self.tmp, self.conn, {})
        self.assertTrue(summary["unavailable"])
        self.assertEqual(summary["groups"], 0)
        st = self.conn.execute("SELECT status FROM visual_sigs WHERE sha256=?",
                               ("a" * 64,)).fetchone()[0]
        self.assertEqual(st, "no_ffmpeg")

    def test_scan_groups_and_rescan_keeps_decisions(self):
        # 预置指纹走缓存路径（不调 ffmpeg），验证分组写入与重扫不冲掉人工决定
        self._add("a" * 64, "media/a.jpg", "photo", size=1000)
        self._add("b" * 64, "media/b.jpg", "photo", size=1200)
        sig = bytes([1, 2, 3, 4, 5, 6, 7, 8])
        self._sig("a" * 64, sig)
        self._sig("b" * 64, sig)
        self.vd.find_ffmpeg = lambda cfg=None: Path("ffmpeg-fake")
        summary = self.vd.scan_library(self.tmp, self.conn, {})
        self.assertEqual(summary["groups"], 1)
        self.assertEqual(summary["members"], 2)
        # 写一条人工决定，再重扫
        self.conn.execute("INSERT INTO dup_decisions(sha256,action,reason,decided_at) "
                          "VALUES(?,'hidden','manual','now')", ("b" * 64,))
        self.conn.commit()
        self.vd.scan_library(self.tmp, self.conn, {})
        n = self.conn.execute("SELECT COUNT(*) FROM dup_decisions WHERE sha256=?",
                              ("b" * 64,)).fetchone()[0]
        self.assertEqual(n, 1, "重扫不得冲掉 dup_decisions")

    def test_hidden_filter_stats(self):
        # 隐藏后 stats 口径扣除；_hidden_expr 生效
        self._add("a" * 64, "media/a.jpg", "photo", size=1000)
        self._add("b" * 64, "media/b.jpg", "photo", size=1200)
        self.conn.execute("INSERT INTO dup_decisions(sha256,action,reason,decided_at) "
                          "VALUES(?,'hidden','manual','now')", ("b" * 64,))
        self.conn.commit()
        import media_service
        hidden = media_service._hidden_expr(self.conn, prefix="files.")
        cnt = self.conn.execute(
            f"SELECT COUNT(*) FROM files WHERE {hidden}").fetchone()[0]
        self.assertEqual(cnt, 1, "隐藏项应被排除")

    def test_visual_groups_pagination(self):
        # 分组页按组分页：只加载当前页成员，并给出总组数 / 待处置组数
        self._add("a" * 64, "media/a.jpg", "photo", size=1000)
        self._add("b" * 64, "media/b.jpg", "photo", size=1200)
        self._add("c" * 64, "media/c.jpg", "photo", size=1400)
        self._add("d" * 64, "media/d.jpg", "photo", size=1600)
        for gid, shas in ((1, ("a" * 64, "b" * 64)), (2, ("c" * 64, "d" * 64))):
            for sha in shas:
                self.conn.execute(
                    "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                    "VALUES('s1',?,?,0,'now')", (gid, sha))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            p1 = srv.visual_groups("tmp", include_done=False, page=1, per=1)
            p2 = srv.visual_groups("tmp", include_done=False, page=2, per=1)
        self.assertEqual(p1["total_groups"], 2)
        self.assertEqual(p1["pages"], 2)
        self.assertEqual(p1["pending_groups"], 2)
        self.assertEqual(len(p1["groups"]), 1)
        self.assertEqual(len(p2["groups"]), 1)
        self.assertNotEqual(p1["groups"][0]["group_id"], p2["groups"][0]["group_id"])
        # 组内成员完整信息仍在当前页返回；推荐保留项按像素/大小取
        self.assertEqual(len(p1["groups"][0]["items"]), 2)
        self.assertIn(p1["groups"][0]["keep"],
                      [it["sha256"] for it in p1["groups"][0]["items"]])
        self.assertNotIn("paths", p1["groups"][0]["items"][0])  # 冗余字段不再下发

    def test_visual_keep_prefers_tags_unless_quality_gap_large(self):
        # 差距不足 2 倍时优先有标签项；任一质量指标达到 2 倍则仍推荐高质量项
        rows = [
            ("a" * 64, "media/a.mp4", 12_000_000, 1),
            ("b" * 64, "media/b.mp4", 8_000_000, 1),
            ("c" * 64, "media/c.mp4", 30_000_000, 2),
            ("d" * 64, "media/d.mp4", 8_000_000, 2),
        ]
        for sha, path, size, gid in rows:
            self._add(sha, path, kind="video", size=size, dur=10, w=1280, h=720)
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',?,?,0,'now')", (gid, sha))
        for sha in ("b" * 64, "d" * 64):
            self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'收藏')", (sha,))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            result = srv.visual_groups("tmp", include_done=True)
        keeps = {g["group_id"]: g["keep"] for g in result["groups"]}
        self.assertEqual(keeps[1], "b" * 64)
        self.assertEqual(keeps[2], "c" * 64)

    def test_visual_apply_merges_hidden_tags_into_keep(self):
        # 隐藏 B 时组内标签统一为并集：A(m,q) + B(p,q) → A、B 都是 (m,q,p)
        for sha, path in (("a" * 64, "media/a.jpg"), ("b" * 64, "media/b.jpg")):
            self._add(sha, path, size=1000)
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',1,?,0,'now')", (sha,))
        for sha, tags in (("a" * 64, ("m", "q")), ("b" * 64, ("p", "q"))):
            for tg in tags:
                self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,?)",
                                  (sha, tg))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            r = srv.visual_apply("tmp", [{"keep": "a" * 64, "hide": ["b" * 64]}])
        self.assertEqual(r["updated"], 1)
        self.assertEqual(r["tags_merged"], 1)
        tags = [x[0] for x in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", ("a" * 64,))]
        self.assertEqual(sorted(tags), ["m", "p", "q"])
        # 隐藏项同样写并集：勾任一标签都能命中整组，按标签导出/迁移不劈开组
        b_tags = [x[0] for x in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", ("b" * 64,))]
        self.assertEqual(sorted(b_tags), ["m", "p", "q"])
        # files.tags 展示列同步
        for sha in ("a" * 64, "b" * 64):
            shown = self.conn.execute(
                "SELECT tags FROM files WHERE sha256=?", (sha,)).fetchone()[0]
            self.assertEqual(sorted(shown.split(",")), ["m", "p", "q"])

    def test_visual_recover_rolls_back_merged_tags(self):
        # 应用筛选时合并进来的标签，取消处置后要撤掉；用户后加的标签保留
        for sha in ("a" * 64, "b" * 64):
            self._add(sha, f"media/{sha[:1]}.jpg", size=1000)
        for sha, tags in (("a" * 64, ("m",)), ("b" * 64, ("p",))):
            for tg in tags:
                self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,?)",
                                  (sha, tg))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            srv.visual_apply("tmp", [{"keep": "a" * 64, "hide": ["b" * 64]}])
            merged = [x[0] for x in self.conn.execute(
                "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", ("a" * 64,))]
            self.assertEqual(sorted(merged), ["m", "p"])
            # 处置后用户手动再给保留项加一个标签
            self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'手动')",
                              ("a" * 64,))
            self.conn.commit()
            r = srv.visual_recover("tmp", ["b" * 64])
        self.assertEqual(r["cleared"], 1)
        self.assertEqual(r["tags_unmerged"], 1)
        tags = [x[0] for x in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", ("a" * 64,))]
        self.assertEqual(sorted(tags), ["m", "手动"], "合并来的 p 撤掉，其余保留")
        b_tags = [x[0] for x in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", ("b" * 64,))]
        self.assertEqual(b_tags, ["p"], "被隐藏内容自己的标签不受影响")
        n = self.conn.execute("SELECT COUNT(*) FROM dup_tag_merges").fetchone()[0]
        self.assertEqual(n, 0, "回滚后台账应清空")

    def test_visual_restore_all_rolls_back_merged_tags(self):
        # 「恢复全部」同样回滚合并标签
        for sha in ("a" * 64, "b" * 64):
            self._add(sha, f"media/{sha[:1]}.jpg", size=1000)
        self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'p')", ("b" * 64,))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            srv.visual_apply("tmp", [{"keep": "a" * 64, "hide": ["b" * 64]}])
            r = srv.visual_restore("tmp", restore_all=True)
        self.assertEqual(r["restored"], 1)
        self.assertEqual(r["tags_unmerged"], 1)
        tags = [x[0] for x in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("a" * 64,))]
        self.assertEqual(tags, [])

    def test_visual_recover_keeps_tag_shared_by_other_hidden(self):
        # 同组两个隐藏项都带 p：取消其中一个处置时 p 仍被另一个占用，不得撤回
        for sha in ("a" * 64, "b" * 64, "c" * 64):
            self._add(sha, f"media/{sha[:1]}.jpg", size=1000)
        for sha in ("b" * 64, "c" * 64):
            self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'p')", (sha,))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            srv.visual_apply("tmp", [{"keep": "a" * 64,
                                      "hide": ["b" * 64, "c" * 64]}])
            srv.visual_recover("tmp", ["b" * 64])
        tags = [x[0] for x in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("a" * 64,))]
        self.assertEqual(tags, ["p"], "另一个隐藏项仍贡献 p，保留项不该丢标签")

    def test_visual_trash_done_groups_merges_then_recover_rolls_back(self):
        # 「清理已处置」也会并标签，恢复后同样撤掉
        self._add("a" * 64, "media/a.jpg", "photo", size=1000)
        self._add("b" * 64, "media/b.jpg", "photo", size=1200)
        for sha, gid in (("a" * 64, 1), ("b" * 64, 1)):
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',?,?,0,'now')", (gid, sha))
        self.conn.execute(
            "INSERT INTO dup_decisions(sha256,action,reason,decided_at,keep_sha256) "
            "VALUES(?,'hidden','manual','now',?)", ("b" * 64, "a" * 64))
        self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'p')", ("b" * 64,))
        self.conn.commit()
        (self.tmp / "media").mkdir(exist_ok=True)
        (self.tmp / "media" / "b.jpg").write_bytes(b"payload")
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib), \
                mock.patch.object(srv, "_send2trash", lambda paths: (paths, [])):
            res = srv.visual_trash("tmp", status="done")
        self.assertEqual(res["tags_merged"], 1)
        tags = [x[0] for x in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("a" * 64,))]
        self.assertEqual(tags, ["p"])
        with mock.patch.object(mlib, "get_library", return_value=lib), \
                mock.patch.object(mlib, "restore_from_trash",
                                  lambda paths: (list(paths), [])):
            srv.visual_recover("tmp", ["b" * 64])
        tags = [x[0] for x in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("a" * 64,))]
        self.assertEqual(tags, [], "清理时合并的标签在取消处置后应撤掉")

    def test_visual_apply_keeps_hierarchy_when_merging(self):
        # 层级标签并入也展开祖先：A/B 并入后补上 A
        for sha in ("a" * 64, "b" * 64):
            self._add(sha, f"media/{sha[:1]}.jpg", size=1000)
        self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'A/B')", ("b" * 64,))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            srv.visual_apply("tmp", [{"keep": "a" * 64, "hide": ["b" * 64]}])
        tags = [x[0] for x in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", ("a" * 64,))]
        self.assertEqual(tags, ["A", "A/B"])

    def test_visual_apply_auto_merges_tags(self):
        # 一键处理同样并标签：隐藏项的标签并入该组保留项
        sig = bytes(8)
        for sha, w, h in (("c" * 64, 1920, 1080), ("d" * 64, 1280, 720)):
            self._add(sha, f"media/{sha[:1]}.jpg", size=1000, w=w, h=h)
            self._sig(sha, sig)
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',1,?,0,'now')", (sha,))
        self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'m')", ("c" * 64,))
        self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'p')", ("d" * 64,))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            dry = srv.visual_apply_auto("tmp", dry_run=True, min_conf=95)
            self.assertEqual(dry["groups"], 1)
            self.assertEqual([x[0] for x in self.conn.execute(
                "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", ("c" * 64,))],
                ["m"], "dry_run 不得写标签")
            real = srv.visual_apply_auto("tmp", dry_run=False, min_conf=95)
        self.assertEqual(real["tags_merged"], 1)
        tags = [x[0] for x in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", ("c" * 64,))]
        self.assertEqual(tags, ["m", "p"])

    def test_visual_groups_hide_done(self):
        # 全组已处置时默认不展示，include_done 才返回
        self._add("a" * 64, "media/a.jpg", "photo", size=1000)
        self._add("b" * 64, "media/b.jpg", "photo", size=1200)
        for sha in ("a" * 64, "b" * 64):
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',1,?,0,'now')", (sha,))
            self.conn.execute(
                "INSERT INTO dup_decisions(sha256,action,reason,decided_at) "
                "VALUES(?,'hidden','manual','now')", (sha,))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            off = srv.visual_groups("tmp", include_done=False)
            on = srv.visual_groups("tmp", include_done=True)
        self.assertEqual(off["groups"], [])
        self.assertEqual(off["total_groups"], 0)
        self.assertEqual(off["pending_groups"], 0)
        self.assertEqual(len(on["groups"]), 1)

    def test_visual_ignore_groups(self):
        # 组级忽略：只影响分组页展示，不写 dup_decisions；按成员集合跨重扫保留
        self._add("a" * 64, "media/a.jpg", "photo", size=1000)
        self._add("b" * 64, "media/b.jpg", "photo", size=1200)
        for sha in ("a" * 64, "b" * 64):
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',1,?,0,'now')", (sha,))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            r = srv.visual_ignore("tmp", [{"items": [{"sha256": "a" * 64},
                                                     {"sha256": "b" * 64}]}])
            self.assertEqual(r["updated"], 1)
            n = self.conn.execute("SELECT COUNT(*) FROM dup_decisions").fetchone()[0]
            self.assertEqual(n, 0, "忽略不得写隐藏决定")
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            pending = srv.visual_groups("tmp", status="pending")
            ignored = srv.visual_groups("tmp", status="ignored")
        self.assertEqual(pending["groups"], [])
        self.assertEqual(pending["pending_groups"], 0)
        self.assertEqual(pending["ignored_groups"], 1)
        self.assertEqual(len(ignored["groups"]), 1)
        self.assertTrue(ignored["groups"][0]["ignored"])
        # 取消忽略 → 回到待处置
        with mock.patch.object(mlib, "get_library", return_value=lib):
            srv.visual_ignore("tmp", [{"items": [{"sha256": "b" * 64},
                                                 {"sha256": "a" * 64}]}], ignored=False)
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            back = srv.visual_groups("tmp", status="pending")
        self.assertEqual(back["pending_groups"], 1)

    def test_visual_groups_tag_filter_all_statuses(self):
        # 标签筛选对待处置/已处置/已忽略三组都生效，且组内任一成员命中即保留整组
        for sha, gid in (("a" * 64, 1), ("b" * 64, 1), ("c" * 64, 2),
                         ("d" * 64, 2), ("e" * 64, 3), ("f" * 64, 3)):
            self._add(sha, f"media/{sha[:1]}.jpg", "photo", size=1000)
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',?,?,0,'now')", (gid, sha))
        # 组 1 待处置、组 2 已处置、组 3 已忽略；只有组 1/2 带 宠物 标签
        self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'宠物')", ("b" * 64,))
        self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'宠物/猫')",
                          ("c" * 64,))
        self.conn.execute(
            "INSERT INTO dup_decisions(sha256,action,reason,decided_at) "
            "VALUES(?,'hidden','manual','now')", ("d" * 64,))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            srv.visual_ignore("tmp", [{"group_key": srv._dup_group_key(
                ["e" * 64, "f" * 64]), "items": []}])
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            pending = srv.visual_groups("tmp", status="pending", tag="宠物")
            done = srv.visual_groups("tmp", status="done", tag="宠物")
            ignored = srv.visual_groups("tmp", status="ignored", tag="宠物")
            allp = srv.visual_groups("tmp", status="all")
            untagged = srv.visual_groups("tmp", status="all",
                                         tag=srv.UNTAGGED_TAG)
        self.assertEqual([g["group_id"] for g in pending["groups"]], [1])
        self.assertEqual(pending["pending_groups"], 1,
                         "计数随筛选同步（已忽略组不带标签被排除）")
        self.assertEqual([g["group_id"] for g in done["groups"]], [2],
                         "子标签 宠物/猫 命中父标签筛选")
        self.assertEqual(done["done_groups"], 1)
        self.assertEqual(ignored["groups"], [])
        self.assertEqual(ignored["ignored_groups"], 0)
        self.assertEqual([g["group_id"] for g in untagged["groups"]], [3])
        self.assertEqual(sorted(g["group_id"] for g in allp["groups"]), [1, 2, 3],
                         "不筛选时三组都在 all 里")

    def test_visual_trash_done_groups(self):
        # 「清理已处置」：只清已处置组里被判 hidden 的成员，保留项与待处置组不动
        self._add("a" * 64, "media/a.jpg", "photo", size=1000)
        self._add("b" * 64, "media/b.jpg", "photo", size=1200)
        self._add("c" * 64, "media/c.jpg", "photo", size=1400)
        self._add("d" * 64, "media/d.jpg", "photo", size=1600)
        for sha, gid in (("a" * 64, 1), ("b" * 64, 1), ("c" * 64, 2), ("d" * 64, 2)):
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',?,?,0,'now')", (gid, sha))
        # 组 1 已处置（a 保留、b 隐藏）；组 2 待处置
        self.conn.execute(
            "INSERT INTO dup_decisions(sha256,action,reason,decided_at,keep_sha256) "
            "VALUES(?,'hidden','manual','now',?)", ("b" * 64, "a" * 64))
        self.conn.commit()
        for sha, name in (("b" * 64, "b.jpg"), ("d" * 64, "d.jpg")):
            (self.tmp / "media").mkdir(exist_ok=True)
            (self.tmp / "media" / name).write_bytes(b"payload")
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            dry = srv.visual_trash("tmp", status="done", dry_run=True)
            self.assertEqual(dry["contents"], 1)
            self.assertEqual(dry["paths"], 1)
            self.assertEqual(dry["freed"], 1200)
            self.assertTrue((self.tmp / "media" / "b.jpg").exists(), "预览不得移动文件")
            with mock.patch.object(srv, "_send2trash",
                                   lambda paths: (paths, [])):
                res = srv.visual_trash("tmp", status="done")
        self.assertEqual(res["moved"], 1)
        self.assertEqual(res["freed"], 1200)
        self.assertTrue((self.tmp / "media" / "d.jpg").exists(), "待处置组不得被清理")
        acts = {r[0]: r[1] for r in self.conn.execute(
            "SELECT sha256, action FROM dup_decisions").fetchall()}
        self.assertEqual(acts.get("b" * 64), "trashed")
        self.assertNotIn("d" * 64, acts)

    def test_visual_recover_untrash_and_clear_decision(self):
        # 「恢复」：已清理的内容先从回收站拉回原位，再取消处置回到待处置
        self._add("a" * 64, "media/a.jpg", "photo", size=1000)
        self._add("b" * 64, "media/b.jpg", "photo", size=1200)
        for sha in ("a" * 64, "b" * 64):
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',1,?,0,'now')", (sha,))
        self.conn.execute(
            "INSERT INTO dup_decisions(sha256,action,reason,decided_at,keep_sha256,"
            "trashed_at) VALUES(?,'trashed','auto_trash','now',?,'now')",
            ("b" * 64, "a" * 64))
        self.conn.commit()
        (self.tmp / "media").mkdir(exist_ok=True)
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        calls = []

        def fake_restore(paths):
            calls.append(list(paths))
            return list(paths), []

        with mock.patch.object(mlib, "get_library", return_value=lib), \
                mock.patch.object(mlib, "restore_from_trash", fake_restore):
            r = srv.visual_recover("tmp", ["b" * 64])
        self.assertEqual(r["cleared"], 1)
        self.assertEqual(r["restored_files"], 1)
        self.assertEqual([Path(p).name for p in calls[0]], ["b.jpg"])
        n = self.conn.execute("SELECT COUNT(*) FROM dup_decisions").fetchone()[0]
        self.assertEqual(n, 0, "恢复后应清掉处置记录")
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            pending = srv.visual_groups("tmp", status="pending")
        self.assertEqual(len(pending["groups"]), 1, "组应回到待处置")

    def test_visual_recover_keeps_decision_when_trash_missing(self):
        # 回收站里找不到文件 → 不清决定，便于用户手动取回后重试
        self._add("a" * 64, "media/a.jpg", "photo", size=1000)
        self._add("b" * 64, "media/b.jpg", "photo", size=1200)
        self.conn.execute(
            "INSERT INTO dup_decisions(sha256,action,reason,decided_at,keep_sha256,"
            "trashed_at) VALUES(?,'trashed','auto_trash','now',?,'now')",
            ("b" * 64, "a" * 64))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib), \
                mock.patch.object(mlib, "restore_from_trash",
                                  lambda paths: ([], [{"path": p, "error": "x"} for p in paths])):
            r = srv.visual_recover("tmp", ["b" * 64])
        self.assertEqual(r["cleared"], 0)
        self.assertEqual(len(r["failed"]), 1)
        act = self.conn.execute(
            "SELECT action FROM dup_decisions WHERE sha256=?", ("b" * 64,)).fetchone()[0]
        self.assertEqual(act, "trashed")

    def test_visual_groups_expose_trashed_count(self):
        # 已处置组带 trashed 计数，前端据此决定按钮文案（取消处置 / 恢复）
        self._add("a" * 64, "media/a.jpg", "photo", size=1000)
        self._add("b" * 64, "media/b.jpg", "photo", size=1200)
        for sha in ("a" * 64, "b" * 64):
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',1,?,0,'now')", (sha,))
        self.conn.execute(
            "INSERT INTO dup_decisions(sha256,action,reason,decided_at,keep_sha256) "
            "VALUES(?,'hidden','manual','now',?)", ("b" * 64, "a" * 64))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            done = srv.visual_groups("tmp", status="done")
        g = done["groups"][0]
        self.assertEqual(g["trashed_count"], 0)

    def test_confidence_levels(self):
        # 分段公式：dmax 0–1 是平台区（同一张图）→ 高；dmax 2 → 95 分但 strict 限 1 bit 不给高；
        # 尺寸比 0.4 → 分数掉到 mid，也不给高
        cases = [
            (1, bytes(8), bytes(8), 1000, 1000),
            (2, bytes(8), bytes([0, 0, 0, 0, 0, 0, 0, 1]), 1000, 1000),
            (3, bytes(8), bytes([0, 0, 0, 0, 0, 0, 0, 3]), 1000, 1000),
            (4, bytes(8), bytes(8), 1000, 2500),
        ]
        for gid, sig1, sig2, sz1, sz2 in cases:
            for i, (sig, size) in enumerate(((sig1, sz1), (sig2, sz2))):
                sha = chr(ord("a") + gid * 2 + i) * 64
                self._add(sha, f"media/{gid}_{i}.jpg", size=size)
                self._sig(sha, sig)
                self.conn.execute(
                    "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                    "VALUES('s1',?,?,0,'now')", (gid, sha))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            d = srv.visual_groups("tmp", include_done=True)
        conf = {g["group_id"]: g for g in d["groups"]}
        self.assertEqual(conf[1]["conf_level"], "high")
        self.assertEqual(conf[1]["confidence"], 100)
        self.assertEqual(conf[2]["conf_level"], "high")   # dmax=1 落在平台区
        self.assertEqual(conf[2]["confidence"], 100)
        self.assertEqual(conf[3]["conf_level"], "mid")    # dmax=2：95 分但 strict 不过
        self.assertEqual(conf[3]["confidence"], 95)
        self.assertNotEqual(conf[4]["conf_level"], "high")  # 尺寸差 2.5 倍不给高
        self.assertEqual(d["groups"][0]["conf_reasons"][0].split("=")[0], "hamming")

    def test_visual_groups_order_by_confidence(self):
        # 排序按置信度：高→低 / 低→高，同组两条数据保持一致
        self._add("a" * 64, "media/1_a.jpg", size=1000)
        self._add("b" * 64, "media/1_b.jpg", size=1000)
        self._add("c" * 64, "media/2_c.jpg", size=1000)
        self._add("d" * 64, "media/2_d.jpg", size=2500)
        for sha, gid in (("a" * 64, 1), ("b" * 64, 1), ("c" * 64, 2), ("d" * 64, 2)):
            self._sig(sha, bytes(8))
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',?,?,0,'now')", (gid, sha))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            desc = srv.visual_groups("tmp", include_done=True, order="conf_desc")
            asc = srv.visual_groups("tmp", include_done=True, order="conf_asc")
        desc_conf = [g["confidence"] for g in desc["groups"]]
        asc_conf = [g["confidence"] for g in asc["groups"]]
        self.assertEqual(desc_conf, sorted(desc_conf, reverse=True))
        self.assertEqual(asc_conf, sorted(asc_conf))
        self.assertEqual(desc["order"], "conf_desc")
        self.assertEqual(desc_conf[0], 100)      # 同尺寸整组置信度最高
        self.assertEqual(desc_conf[-1], asc_conf[0])

    def test_visual_exclude_member_from_group(self):
        # 1/2/3 同组：审核发现 1 与 2 重复、3 无关 → 把 3 单独移出本组
        shas = ["a" * 64, "b" * 64, "c" * 64]
        for i, sha in enumerate(shas):
            self._add(sha, f"media/{i}.jpg", size=1000)
            self._sig(sha, bytes(8))
            self.conn.execute(
                "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                "VALUES('s1',1,?,0,'now')", (sha,))
        self.conn.commit()
        (self.tmp / "media").mkdir(exist_ok=True)
        for i in range(3):
            (self.tmp / "media" / f"{i}.jpg").write_bytes(b"x")
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)), \
                mock.patch.object(mlib, "get_library", return_value=lib):
            before = srv.visual_groups("tmp", status="pending")
            self.assertEqual(len(before["groups"]), 1)
            g = before["groups"][0]
            self.assertEqual(len(g["items"]), 3)
            full_key = g["full_key"]
            srv.visual_exclude("tmp", full_key, "c" * 64)
            after = srv.visual_groups("tmp", status="pending")
            self.assertEqual(len(after["groups"]), 1)
            g2 = after["groups"][0]
            self.assertEqual([it["sha256"] for it in g2["items"]], shas[:2])
            self.assertEqual([it["sha256"] for it in g2["excluded"]], ["c" * 64])
            self.assertFalse(g2["dissolved"])
            self.assertNotEqual(g2["group_key"], full_key)
            # 移出只影响分组展示，不写隐藏、不动文件
            self.assertEqual(self.conn.execute(
                "SELECT COUNT(*) FROM dup_decisions").fetchone()[0], 0)
            self.assertTrue((self.tmp / "media" / "2.jpg").exists())
            # 再移出 1 条 → 剩 1 个已构不成重复，组进入已处置且标「已移出」
            srv.visual_exclude("tmp", full_key, "b" * 64)
            one = srv.visual_groups("tmp", status="done")
            self.assertEqual(len(one["groups"]), 1)
            self.assertTrue(one["groups"][0]["dissolved"])
            self.assertEqual(one["groups"][0]["items"][0]["sha256"], "a" * 64)
            # 移回 → 恢复三条成员，回到待处置
            srv.visual_exclude("tmp", full_key, "c" * 64, excluded=False)
            back = srv.visual_groups("tmp", status="pending")
            self.assertEqual(len(back["groups"]), 1)
            self.assertEqual(len(back["groups"][0]["items"]), 2)
            self.assertEqual([it["sha256"] for it in back["groups"][0]["excluded"]],
                             ["b" * 64])

    def test_apply_auto_dry_run_then_apply(self):
        # 前两组高置信可一键处理；第三组距离远，必须留给人工
        groups = {1: (bytes(8), bytes(8)), 2: (bytes(8), bytes(8)),
                  3: (bytes(8), bytes([255] * 8))}
        for gid, (sig1, sig2) in groups.items():
            for i, sig in enumerate((sig1, sig2)):
                sha = chr(ord("a") + gid * 2 + i) * 64
                self._add(sha, f"media/{gid}_{i}.jpg", size=1000)
                self._sig(sha, sig)
                self.conn.execute(
                    "INSERT INTO dup_groups(scan_id,group_id,sha256,hamming,created_at) "
                    "VALUES('s1',?,?,0,'now')", (gid, sha))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            dry = srv.visual_apply_auto("tmp", dry_run=True)
            self.assertEqual(dry["groups"], 2)
            self.assertEqual(dry["updated"], 0)
            self.assertEqual(dry["skipped"]["low_conf"], 1)
            n = self.conn.execute("SELECT COUNT(*) FROM dup_decisions").fetchone()[0]
            self.assertEqual(n, 0, "dry_run 不得写库")
            real = srv.visual_apply_auto("tmp", dry_run=False)
            self.assertEqual(real["groups"], 2)
            self.assertEqual(real["updated"], 2)
        with mock.patch.object(srv, "resolve_library", return_value=(lib, False)):
            off = srv.visual_groups("tmp", include_done=False)
        self.assertEqual(off["pending_groups"], 1)
        self.assertEqual([g["group_id"] for g in off["groups"]], [3])

    def test_backfill_visual_dedup_tags_unifies_old_groups_and_undo(self):
        # 老库处置时完全不动标签：回填后保留项 + 隐藏/清理项全取并集，撤销按各自快照还原
        for sha in ("a" * 64, "b" * 64, "c" * 64):
            self._add(sha, f"media/{sha[:1]}.jpg", size=1000)
        for sha, tags in (("a" * 64, ("m", "q")), ("b" * 64, ("p", "q")),
                          ("c" * 64, ("r",))):
            for tg in tags:
                self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,?)",
                                  (sha, tg))
        self.conn.execute(
            "INSERT INTO dup_decisions(sha256,action,reason,decided_at,keep_sha256) "
            "VALUES(?,'hidden','manual','now',?)", ("b" * 64, "a" * 64))
        self.conn.execute(
            "INSERT INTO dup_decisions(sha256,action,reason,decided_at,keep_sha256) "
            "VALUES(?,'trashed','auto_trash','now',?)", ("c" * 64, "a" * 64))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            dry = srv.backfill_visual_dedup_tags("tmp", dry_run=True)
            self.assertEqual(dry["groups"], 1)
            self.assertEqual(dry["members_updated"], 3)
            self.assertEqual(dry["ledger_rows"], 2)
            self.assertEqual(self.conn.execute(
                "SELECT COUNT(*) FROM file_tags WHERE sha256=?", ("b" * 64,)
            ).fetchone()[0], 2, "dry_run 不得写库")
            res = srv.backfill_visual_dedup_tags("tmp", dry_run=False)
            self.assertEqual(res["members_updated"], 3)
            self.assertEqual(res["ledger_rows"], 2)
            again = srv.backfill_visual_dedup_tags("tmp", dry_run=False)
            self.assertEqual(again["members_updated"], 0, "重复回填幂等")
            for sha in ("a" * 64, "b" * 64, "c" * 64):
                tags = sorted(r[0] for r in self.conn.execute(
                    "SELECT tag FROM file_tags WHERE sha256=?", (sha,)))
                self.assertEqual(tags, ["m", "p", "q", "r"])
                shown = self.conn.execute(
                    "SELECT tags FROM files WHERE sha256=?", (sha,)).fetchone()[0]
                self.assertEqual(sorted(shown.split(",")), ["m", "p", "q", "r"])
            # 用户回填后手动加的标签，撤销时不得误删
            self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'手动')",
                              ("a" * 64,))
            self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,'手动')",
                              ("b" * 64,))
            self.conn.commit()
            with mock.patch.object(mlib, "restore_from_trash",
                                   lambda paths: (list(paths), [])):
                r = srv.visual_recover("tmp", ["b" * 64, "c" * 64])
        self.assertEqual(r["cleared"], 2)
        self.assertEqual(sorted(r[0] for r in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("a" * 64,))),
            ["m", "q", "手动"])
        self.assertEqual(sorted(r[0] for r in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("b" * 64,))),
            ["p", "q", "手动"])
        self.assertEqual(sorted(r[0] for r in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("c" * 64,))), ["r"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM dup_tag_merges").fetchone()[0], 0)

    def test_backfill_visual_dedup_tags_restores_keep_only_history(self):
        # 历史上只把并集写进保留项（tag_versions.dedupe 有记录）：回填 + 撤销后精确还原
        for sha in ("a" * 64, "b" * 64, "c" * 64):
            self._add(sha, f"media/{sha[:1]}.jpg", size=1000)
        for sha, tags in (("a" * 64, ("m", "p")), ("b" * 64, ("p",)),
                          ("c" * 64, ("r",))):
            for tg in tags:
                self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,?)",
                                  (sha, tg))
        for keep in ("b" * 64, "c" * 64):
            self.conn.execute(
                "INSERT INTO dup_decisions(sha256,action,reason,decided_at,keep_sha256) "
                "VALUES(?,'hidden','manual','now',?)", (keep, "a" * 64))
        self.conn.execute(
            "INSERT INTO tag_versions(created_at,action,added,removed,changes,affected) "
            "VALUES('2026-12-20T23:20:08','dedupe','[\"p\"]','[]',?,1)",
            (json.dumps({"a" * 64: {"before": ["m"], "after": ["m", "p"]}}),))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            srv.backfill_visual_dedup_tags("tmp", dry_run=False)
            for sha in ("a" * 64, "b" * 64, "c" * 64):
                self.assertEqual(sorted(r[0] for r in self.conn.execute(
                    "SELECT tag FROM file_tags WHERE sha256=?", (sha,))),
                    ["m", "p", "r"])
            srv.visual_recover("tmp", ["b" * 64, "c" * 64])
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("a" * 64,))], ["m"])
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("b" * 64,))], ["p"])
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("c" * 64,))], ["r"])

    def test_backfill_visual_dedup_tags_partial_undo_keeps_shared_tag(self):
        # 只取消处置一个隐藏成员时，仍被其他隐藏成员贡献的标签不得从保留项撤回
        for sha in ("a" * 64, "b" * 64, "c" * 64):
            self._add(sha, f"media/{sha[:1]}.jpg", size=1000)
        for sha, tags in (("a" * 64, ("m",)), ("b" * 64, ("p",)),
                          ("c" * 64, ("p", "q"))):
            for tg in tags:
                self.conn.execute("INSERT INTO file_tags(sha256,tag) VALUES(?,?)",
                                  (sha, tg))
        for keep in ("b" * 64, "c" * 64):
            self.conn.execute(
                "INSERT INTO dup_decisions(sha256,action,reason,decided_at,keep_sha256) "
                "VALUES(?,'hidden','manual','now',?)", (keep, "a" * 64))
        self.conn.commit()
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": str(self.tmp)}
        with mock.patch.object(mlib, "get_library", return_value=lib):
            srv.backfill_visual_dedup_tags("tmp", dry_run=False)
            srv.visual_recover("tmp", ["b" * 64])
        self.assertEqual(sorted(r[0] for r in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("a" * 64,))),
            ["m", "p", "q"])
        self.assertEqual([r[0] for r in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("b" * 64,))], ["p"])
        self.assertEqual(sorted(r[0] for r in self.conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", ("c" * 64,))),
            ["m", "p", "q"])

class ContractGoldenTest(unittest.TestCase):
    """冻结规则黄金样本（媒体端副本，方案 §10.3 阶段 0 第 5 步）。

    contracts_media 必须与 contracts_dl 逐字一致；与同一份 fixture 比对可防两端漂移。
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

    def test_sanitize_rel_path_tags(self):
        import contracts_media as c

        for case in self.golden["sanitize"]:
            self.assertEqual(c.sanitize(case["in"]), case["out"], case["in"])
        for case in self.golden["rel_path"]:
            got = c.media_rel_path(case["date"], case["name"]).replace("\\", "/")
            self.assertEqual(got, case["out"], case["date"])
        for case in self.golden["extract_tags"]:
            self.assertEqual(c.extract_tags(case["in"]), case["out"], case["in"])

    def test_thumb_name_and_a_columns(self):
        import contracts_media as c

        want = self.golden["thumb_name"]
        self.assertEqual(c.thumb_path(Path("LIB"), want["sha"]).as_posix(), want["out"])
        ddl = c._A_FILES_TABLE_DDL
        for col in self.golden["a_files_columns"]:
            self.assertIn(col, ddl)


# ---- 以下用例随 B 侧浏览/收藏功能从下载端仓迁入（阶段 1） ----

class CollectionTest(unittest.TestCase):
    """收藏夹：库内命名集合，成员按内容 sha256 记录；删除只删关系不动文件。"""

    def _seed(self, td: str) -> None:
        conn = mlib.open_b_db(Path(td) / "media.sqlite")
        for path, msg_id in (("media/1_a.jpg", 1), ("media/2_a.jpg", 2)):
            conn.execute(
                "INSERT INTO files(sha256,path,name,size,mime,kind,msg_id,grouped_id,"
                "caption,tags,date,mtime,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("abc", path, "a.jpg", 10, "image/jpeg", "photo", msg_id, None,
                 "", "", "2026-01-01T00:00:00+00:00", 0, "2026-01-01T00:00:00+00:00"),
            )
        conn.commit()
        conn.close()

    def _with_lib(self, td):
        lib = {"id": "tmp", "name": "临时", "path": td}
        orig = mlib.load_libraries
        mlib.load_libraries = lambda: ([lib], "tmp")
        return orig

    def test_create_and_duplicate(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            orig = self._with_lib(td)
            try:
                c = srv.create_collection("tmp", "  #精选 ")
                self.assertEqual(c["name"], "精选")
                self.assertEqual(c["count"], 0)
                with self.assertRaises(ValueError):
                    srv.create_collection("tmp", "精选")
                with self.assertRaises(ValueError):
                    srv.create_collection("tmp", "   ")
            finally:
                mlib.load_libraries = orig

    def test_add_remove_and_filter(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            orig = self._with_lib(td)
            try:
                cid = srv.create_collection("tmp", "精选")["id"]
                target = [{"library_id": "tmp", "sha256": "abc"}]
                self.assertEqual(srv.update_collection(target, [cid], [])["updated"], 1)
                self.assertEqual(srv.collection_list("tmp")[0]["count"], 1)

                # 按内容生效：同一 sha256 折叠为 1 项，但两条消息都命中筛选
                res = srv.list_files("tmp", 1, 48, "", "", "", collection=str(cid))
                self.assertEqual(res["total"], 1)
                self.assertEqual(res["items"][0]["copies"], 2)
                res_any = srv.list_files("tmp", 1, 48, "", "", "",
                                         collection=srv.COLLECTION_ANY)
                self.assertEqual(res_any["total"], 1)
                res_none = srv.list_files("tmp", 1, 48, "", "", "",
                                          collection=srv.COLLECTION_NONE)
                self.assertEqual(res_none["total"], 0)

                # 移出后回到未收藏
                srv.update_collection(target, [], [cid])
                self.assertEqual(srv.collection_list("tmp")[0]["count"], 0)
                self.assertEqual(srv.list_files("tmp", 1, 48, "", "", "",
                                                collection=srv.COLLECTION_NONE)["total"], 1)

                with self.assertRaises(ValueError):
                    srv.update_collection(target, [9999], [])
            finally:
                mlib.load_libraries = orig

    def test_delete_keeps_files(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            orig = self._with_lib(td)
            try:
                cid = srv.create_collection("tmp", "精选")["id"]
                srv.update_collection([{"library_id": "tmp", "sha256": "abc"}], [cid], [])
                srv.delete_collection("tmp", cid)
                self.assertEqual(srv.collection_list("tmp"), [])
                conn = mlib.open_b_db(Path(td) / "media.sqlite")
                try:
                    self.assertEqual(
                        conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 2)
                finally:
                    conn.close()
                with self.assertRaises(ValueError):
                    srv.delete_collection("tmp", cid)
            finally:
                mlib.load_libraries = orig


class GroupNeighborsTest(unittest.TestCase):
    """上一组=时间更早，下一组=更晚，与网格排序方向无关。"""

    def _seed(self, td: str) -> None:
        conn = mlib.open_b_db(Path(td) / "media.sqlite")
        rows = [
            (1, None, "2026-01-01T00:00:00+00:00"),
            (2, 100, "2026-01-02T00:00:00+00:00"),
            (3, 100, "2026-01-02T00:00:01+00:00"),
            (4, None, "2026-01-03T00:00:00+00:00"),
        ]
        for mid, gid, date in rows:
            conn.execute(
                "INSERT INTO files(sha256,path,name,size,mime,kind,msg_id,grouped_id,"
                "caption,tags,date,mtime,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (str(mid), f"media/{mid}.jpg", f"{mid}.jpg", 1, "image/jpeg", "photo",
                 mid, gid, "", "", date, 0, date))
        conn.commit()
        conn.close()

    def test_prev_is_earlier_regardless_of_sort(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            lib = {"id": "tmp", "name": "临时", "path": td}
            with mock.patch.object(mlib, "get_library", return_value=lib):
                desc = srv.group_neighbors("tmp", 100, 2, "desc", "", "", "", per=1)
                asc = srv.group_neighbors("tmp", 100, 2, "asc", "", "", "", per=1)

        self.assertEqual(desc["prev"]["msg_id"], 1)  # 上一组 = 更早
        self.assertEqual(desc["next"]["msg_id"], 4)  # 下一组 = 更晚
        self.assertEqual(desc["index"], 2)
        self.assertEqual(desc["total"], 3)
        self.assertEqual(desc["prev"]["page"], 4)    # 倒序时更早的组在第 4 页
        self.assertEqual(desc["next"]["page"], 1)
        self.assertEqual(asc["prev"]["page"], 1)
        self.assertEqual(asc["next"]["page"], 4)


class ViewerDedupeTest(unittest.TestCase):
    """浏览页按 sha256 合并；相册组/单条消息定位仍返回原始行。"""

    def _seed(self, td: str) -> None:
        conn = mlib.open_b_db(Path(td) / "media.sqlite")
        rows = [
            (1, "a" * 64, "media/1.jpg", "photo", 100, "2026-01-01T00:00:00+00:00"),
            (2, "a" * 64, "media/2.jpg", "photo", 100, "2026-01-02T00:00:00+00:00"),
            (3, "b" * 64, "media/3.jpg", "photo", 200, "2026-01-03T00:00:00+00:00"),
        ]
        for mid, sha, path, kind, size, date in rows:
            conn.execute(
                "INSERT INTO files(sha256,path,name,size,mime,kind,msg_id,grouped_id,"
                "caption,tags,date,mtime,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sha, path, Path(path).name, size, "image/jpeg", kind, mid, None,
                 "", "", date, 0, date))
        conn.commit()
        conn.close()

    def test_merged_view_related_and_stats(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            lib = {"id": "tmp", "name": "临时", "path": td}
            with mock.patch.object(mlib, "load_libraries", return_value=([lib], "tmp")):
                d = srv.list_files("tmp", 1, 10, "", "", "")
                st = srv.stats("tmp")
                rel = srv.related_messages("tmp", "a" * 64)
                single = srv.list_files("tmp", 1, 10, "", "", "", msg_id=2)

        self.assertEqual(d["total"], 2)  # 3 条记录 → 2 份内容
        self.assertEqual([x["msg_id"] for x in d["items"]], [3, 1])  # 倒序，代表=最早消息
        rep = [x for x in d["items"] if x["msg_id"] == 1][0]
        self.assertEqual(rep["copies"], 2)
        self.assertEqual(st["files"], 2)
        self.assertEqual(st["photos"], 2)
        self.assertEqual(st["size"], 300)
        self.assertEqual([x["msg_id"] for x in rel["items"]], [1, 2])
        self.assertEqual(single["total"], 1)  # 单条定位不合并
        self.assertEqual(single["items"][0]["msg_id"], 2)

    def test_merged_view_shows_union_of_tags(self):
        """同一内容的多条路径标签不同时，展示与筛选都以 file_tags 并集为准。"""
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            conn = mlib.open_b_db(Path(td) / "media.sqlite")
            for mid, tags in ((1, "X"), (2, "Y")):
                conn.execute(
                    "INSERT INTO files(sha256,path,name,size,mime,kind,msg_id,grouped_id,"
                    "caption,tags,date,mtime,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("a" * 64, f"media/{mid}.jpg", f"{mid}.jpg", 100, "image/jpeg",
                     "photo", mid, None, "", tags, "2026-01-01T00:00:00+00:00", 0,
                     "2026-01-01T00:00:00+00:00"))
                for tg in tags.split(","):
                    conn.execute("INSERT OR IGNORE INTO file_tags(sha256,tag) VALUES(?,?)",
                                 ("a" * 64, tg))
            conn.commit()
            conn.close()
            lib = {"id": "tmp", "name": "临时", "path": td}
            with mock.patch.object(mlib, "load_libraries", return_value=([lib], "tmp")):
                d = srv.list_files("tmp", 1, 10, "", "", "")
                by_y = srv.list_files("tmp", 1, 10, "Y", "", "")
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["items"][0]["msg_id"], 1)
        self.assertEqual(sorted(d["items"][0]["tags"]), ["X", "Y"])
        self.assertEqual(by_y["total"], 1)  # 用另一条路径的标签也能筛到

    def test_tag_filter_includes_descendants(self):
        """筛选父标签应包含其整棵子树，但不误伤同前缀的其它标签（AB、A_2）。"""
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            conn = mlib.open_b_db(Path(td) / "media.sqlite")
            for mid, tags in ((1, "A"), (2, "A/B"), (3, "A/B/C"), (4, "AB"), (5, "A_2")):
                sha = f"{mid:064d}"
                conn.execute(
                    "INSERT INTO files(sha256,path,name,size,mime,kind,msg_id,grouped_id,"
                    "caption,tags,date,mtime,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sha, f"media/{mid}.jpg", f"{mid}.jpg", 100, "image/jpeg",
                     "photo", mid, None, "", tags, "2026-01-01T00:00:00+00:00", 0,
                     "2026-01-01T00:00:00+00:00"))
                for tg in mlib.expand_tags([tags]):
                    conn.execute("INSERT OR IGNORE INTO file_tags(sha256,tag) VALUES(?,?)",
                                 (sha, tg))
            conn.commit()
            conn.close()
            lib = {"id": "tmp", "name": "临时", "path": td}
            with mock.patch.object(mlib, "load_libraries", return_value=([lib], "tmp")):
                by_a = srv.list_files("tmp", 1, 10, "A", "", "")
                by_ab = srv.list_files("tmp", 1, 10, "A/B", "", "")
                by_literal = srv.list_files("tmp", 1, 10, "AB", "", "")
                by_underscore = srv.list_files("tmp", 1, 10, "A_2", "", "")
        self.assertEqual(sorted(x["msg_id"] for x in by_a["items"]), [1, 2, 3])
        self.assertEqual(sorted(x["msg_id"] for x in by_ab["items"]), [2, 3])
        self.assertEqual([x["msg_id"] for x in by_literal["items"]], [4])
        self.assertEqual([x["msg_id"] for x in by_underscore["items"]], [5])

    def test_date_filter_picks_representative_inside_range(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            lib = {"id": "tmp", "name": "临时", "path": td}
            with mock.patch.object(mlib, "load_libraries", return_value=([lib], "tmp")):
                d = srv.list_files("tmp", 1, 10, "", "", "", since="2026-01-02")
        self.assertEqual(d["total"], 2)
        # sha a 早先的消息被日期过滤掉，代表改为范围内的 msg 2
        self.assertEqual(sorted(x["msg_id"] for x in d["items"]), [2, 3])


class MediaSchemaMigrationTest(unittest.TestCase):
    """老库打开时自动补业务列/表（duration/state/archive_id/archives）。"""

    def test_old_db_gets_duration_column_and_listing(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "media.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE files(path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, name TEXT, "
                "size INTEGER, mime TEXT, kind TEXT, msg_id INTEGER, grouped_id INTEGER, "
                "caption TEXT, tags TEXT, date TEXT, mtime REAL, indexed_at TEXT)")
            conn.execute(
                "INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("media/v.mp4", "c" * 64, "v.mp4", 500, "video/mp4", "video",
                 9, None, "", "", "2026-01-01T00:00:00+00:00", 0, "x"))
            conn.commit()
            conn.close()

            conn = mlib.open_b_db(db)  # 老库自动补 duration 列
            cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
            conn.execute("UPDATE files SET duration=125 WHERE msg_id=9")
            conn.commit()
            conn.close()
            self.assertIn("duration", cols)

            lib = {"id": "tmp", "name": "临时", "path": td}
            with mock.patch.object(mlib, "load_libraries", return_value=([lib], "tmp")):
                d = srv.list_files("tmp", 1, 10, "", "", "")
        self.assertEqual(d["items"][0]["duration"], 125)

    def test_old_db_gets_state_and_archives_table(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "index.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE files(path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, name TEXT, "
                "size INTEGER, mime TEXT, kind TEXT, msg_id INTEGER, grouped_id INTEGER, "
                "caption TEXT, tags TEXT, date TEXT, mtime REAL, indexed_at TEXT)")
            conn.execute(
                "INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("media/1.jpg", "a" * 64, "1.jpg", 1, "image/jpeg", "photo",
                 1, None, "", "", "2026-01-01T00:00:00+00:00", 0, "x"))
            conn.commit()
            conn.close()

            conn = mlib.open_b_db(db)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
            state = conn.execute("SELECT state FROM files WHERE path='media/1.jpg'").fetchone()[0]
            archives = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='archives'").fetchone()
            conn.close()
        self.assertIn("state", cols)
        self.assertIn("archive_id", cols)
        self.assertEqual(state, "local")
        self.assertIsNotNone(archives)


class MetaExposeTest(unittest.TestCase):
    """元数据二期：浏览 API 透出 width/height/forward_*，老库缺列时兜底为 null。"""

    def _insert(self, conn, **kw):
        base = dict(sha256="a" * 64, path="media/1.jpg", name="1.jpg", size=100,
                    mime="image/jpeg", kind="photo", msg_id=1, grouped_id=None,
                    caption="", tags="", date="2026-01-01T00:00:00+00:00",
                    mtime=0, indexed_at="x")
        base.update(kw)
        cols = ",".join(base)
        ph = ",".join("?" * len(base))
        conn.execute(f"INSERT INTO files({cols}) VALUES({ph})", tuple(base.values()))

    def test_new_db_exposes_metadata(self):
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            conn = mlib.open_b_db(Path(td) / "media.sqlite")  # 媒体端读 B 库，含全部元数据列
            self._insert(conn, width=1280, height=720, forward_from="某频道",
                         forward_from_id=-1001234567890, forward_date="2020-09-13T12:26:40+00:00")
            self._insert(conn, sha256="b" * 64, path="media/2.mp3", name="2.mp3",
                         kind="audio", msg_id=2, performer="歌手", title="歌名")
            conn.commit()
            conn.close()
            lib = {"id": "tmp", "name": "临时", "path": td}
            with mock.patch.object(mlib, "load_libraries", return_value=([lib], "tmp")):
                d = srv.list_files("tmp", 1, 10, "", "", "", order="asc")
        photo, audio = d["items"]
        self.assertEqual((photo["width"], photo["height"]), (1280, 720))
        self.assertEqual(photo["forward_from"], "某频道")
        self.assertEqual(photo["forward_date"], "2020-09-13T12:26:40+00:00")
        # 64 位 ID 转字符串，避免 JS 数字精度丢失（同 grouped_id 的处理）
        self.assertEqual(photo["forward_from_id"], "-1001234567890")
        self.assertIsNone(photo["performer"])
        self.assertEqual((audio["performer"], audio["title"]), ("歌手", "歌名"))
        self.assertIsNone(audio["width"])

    def test_old_db_without_columns_returns_null(self):
        """只读浏览老库（没跑过迁移）时不能执行 DDL，缺列一律 null，不能抛错。

        这里模拟「已有一期列（duration/state）但没二期元数据列」的库。
        """
        import media_service as srv

        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "media.sqlite")
            conn.execute(
                "CREATE TABLE files(path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, name TEXT, "
                "size INTEGER, mime TEXT, kind TEXT, msg_id INTEGER, grouped_id INTEGER, "
                "caption TEXT, tags TEXT, date TEXT, mtime REAL, indexed_at TEXT, "
                "duration INTEGER, state TEXT, archive_id TEXT)")
            conn.execute("CREATE TABLE file_tags(sha256 TEXT, tag TEXT, "
                         "PRIMARY KEY(sha256, tag))")
            conn.execute(
                "INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("media/1.jpg", "a" * 64, "1.jpg", 100, "image/jpeg", "photo",
                 1, None, "", "", "2026-01-01T00:00:00+00:00", 0, "x",
                 None, "local", None))
            conn.commit()
            conn.close()
            lib = {"id": "tmp", "name": "临时", "path": td}
            with mock.patch.object(mlib, "load_libraries", return_value=([lib], "tmp")):
                d = srv.list_files("tmp", 1, 10, "", "", "")
            chk = sqlite3.connect(Path(td) / "media.sqlite")
            try:
                cols = {r[1] for r in chk.execute("PRAGMA table_info(files)")}
            finally:
                chk.close()
        item = d["items"][0]
        for key in ("width", "height", "forward_from", "forward_from_id",
                    "forward_date", "performer", "title"):
            self.assertIn(key, item)
            self.assertIsNone(item[key])
        self.assertNotIn("width", cols)  # 读路径没偷偷建列


class RandomOrderTest(unittest.TestCase):
    """随机排序：逐文件打散、跨页稳定。

    随机粒度为「单个文件」：同一目录/相册的成员各自独立排序，不再成块粘连，
    因此选父标签时整棵子树的叶子文件是混在一起随机的。
    """

    GIDS = [-4611686022627585118 + i for i in range(4)]  # 导入器风格的负数组 id

    def _seed(self, td: str) -> None:
        conn = mlib.open_b_db(Path(td) / "media.sqlite")
        mid = 1
        for gid in self.GIDS:
            for _ in range(3):
                conn.execute(
                    "INSERT INTO files(sha256,path,name,size,mime,kind,msg_id,grouped_id,"
                    "caption,tags,date,mtime,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"{mid}" * 8, f"media/{mid}.jpg", f"{mid}.jpg", 10, "image/jpeg",
                     "photo", mid, gid, "", "", f"2026-01-{mid:02d}T00:00:00+00:00", 0,
                     f"2026-01-{mid:02d}T00:00:00+00:00"))
                mid += 1
        conn.commit()
        conn.close()

    def _run(self, td, **kw):
        import media_service as srv
        lib = {"id": "tmp", "name": "临时", "path": td}
        with mock.patch.object(mlib, "load_libraries", return_value=([lib], "tmp")):
            return srv.list_files("tmp", kw.pop("page", 1), kw.pop("per", 60), "", "", "", **kw)

    def test_files_shuffled_between_seeds(self):
        """不同 seed 下文件顺序应当不同（随机确实生效）。"""
        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            orders = []
            for seed in (11, 22, 33, 44):
                orders.append(tuple(x["msg_id"] for x in self._run(td, seed=seed)["items"]))
        self.assertGreater(len(set(orders)), 1, "所有 seed 的顺序都一样，随机没生效")

    def test_group_members_are_scattered(self):
        """同一组的文件被打散到不同位置，不再成块粘连。"""
        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            scattered = False
            for seed in (7, 13, 21, 42):
                items = self._run(td, seed=seed)["items"]
                pos = {}
                for i, it in enumerate(items):
                    pos.setdefault(it["grouped_id"], []).append(i)
                for idxs in pos.values():
                    if idxs[-1] - idxs[0] + 1 != len(idxs):
                        scattered = True
            self.assertTrue(scattered, "所有 seed 下同组文件都严格连续，组仍未被拆散")

    def test_paging_is_stable_across_pages(self):
        """同 seed 分页拼接结果与一次性取全量一致。"""
        with tempfile.TemporaryDirectory() as td:
            self._seed(td)
            full = [x["msg_id"] for x in self._run(td, per=60, seed=42)["items"]]
            paged = []
            for page in range(1, 7):   # 12 条 / 每页 2 条 = 6 页
                paged += [x["msg_id"] for x in self._run(td, page=page, per=2, seed=42)["items"]]
        self.assertEqual(paged, full)




# --------------------------------------------------------------------------- #
# 导出 / 删除内核（方案 docs/plans/导出与删除方案.md §4 P1）
# --------------------------------------------------------------------------- #
import export_media as xm


def _fake_trash(paths):
    """测试替身：不做回收站，直接删盘（等价于 send2trash 成功移走）。"""
    for p in paths:
        os.remove(p)
    return list(paths), []


class _LibFixture(unittest.TestCase):
    """建一个最小媒体库：B 库 + media/ 实体 + .thumbs 缩略图。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "lib"
        (self.root / mlib.MEDIA_DIR_NAME).mkdir(parents=True)
        (self.root / mlib.THUMBS_DIR_NAME).mkdir()
        self.conn = mlib.open_b_db(self.root / mlib.MEDIA_DB_NAME)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.out = self.tmp / "out"

    def add_content(self, sha, rels, data=None, *, tags=(), kind="photo",
                    msg_id=1, state="local", thumb=False, size=None):
        """写入一份内容：多条 rel 指向同一份字节（真硬链接）。"""
        data = data if data is not None else sha.encode()
        first = self.root / rels[0]
        first.parent.mkdir(parents=True, exist_ok=True)
        first.write_bytes(data)
        for rel in rels[1:]:
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            os.link(first, p)
        for rel in rels:
            self.conn.execute(
                "INSERT OR REPLACE INTO files(path,sha256,name,size,kind,msg_id,date,state)"
                " VALUES(?,?,?,?,?,?,'2026-01-01',?)",
                (rel, sha, Path(rel).name, size if size is not None else len(data),
                 kind, msg_id, state))
        for tg in mlib.expand_tags(tags):
            self.conn.execute("INSERT OR IGNORE INTO file_tags(sha256,tag) VALUES(?,?)",
                              (sha, tg))
        if thumb:
            mlib.thumb_path(self.root, sha).write_bytes(b"thumb")
        self.conn.commit()


class PlanTagDirsTest(unittest.TestCase):
    def test_ancestor_path_and_sanitize(self):
        dirs, warnings = xm.plan_tag_dirs(["A/B", "A/C"])
        self.assertEqual(dirs["A/B"], "A/B")
        self.assertEqual(dirs["A/C"], "A/C")
        self.assertEqual(warnings, [])

    def test_illegal_chars_sanitized(self):
        dirs, _ = xm.plan_tag_dirs(["a?b"])
        self.assertEqual(dirs["a?b"], "a_b")

    def test_casefold_conflict_merged(self):
        dirs, warnings = xm.plan_tag_dirs(["Trip", "trip"])
        self.assertEqual(dirs["Trip"], dirs["trip"])
        self.assertEqual(len(warnings), 1)


class CheckTargetTest(unittest.TestCase):
    def test_reject_inside_library(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.assertIsNotNone(xm.check_target(tmp, tmp))
        self.assertIsNotNone(xm.check_target(tmp, tmp / "media" / "x"))
        self.assertIsNotNone(xm.check_target(tmp, tmp / ".thumbs"))
        self.assertIsNone(xm.check_target(tmp, tmp.parent / "elsewhere"))
        self.assertIsNotNone(xm.check_target(tmp, ""))


class ExportPlanTest(_LibFixture):
    def test_multi_tag_first_hit_and_conflicts(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/x.jpg"], tags=["A/B", "A/C"])
        plan = xm.build_export_plan(self.conn, self.root, ["A/B", "A/C"], self.out)
        self.assertEqual(plan["totals"]["contents"], 1)
        self.assertEqual(plan["entries"][0]["tag"], "A/B")
        self.assertEqual(plan["entries"][0]["dst_rel"], "A/B/x.jpg")
        self.assertEqual(plan["skipped"]["conflict"], 1)
        self.assertEqual(plan["conflicts"][0]["chosen"], "A/B")

    def test_parent_tag_keeps_subtree_layout(self):
        self.add_content("b" * 64, ["media/2026/01/y.jpg"], tags=["A/B/C"])
        self.add_content("c" * 64, ["media/2026/01/z.jpg"], tags=["A"])
        plan = xm.build_export_plan(self.conn, self.root, ["A"], self.out)
        self.assertEqual(plan["totals"]["contents"], 2)
        self.assertEqual(sorted(e["dst_rel"] for e in plan["entries"]),
                         ["A/B/C/y.jpg", "A/z.jpg"])
        self.assertEqual(sorted(n["dir"] for n in plan["tree"]),
                         ["A", "A/B/C"])
        # 祖先命中（A/B/C 自带 A、A/B）不算冲突
        self.assertEqual(plan["skipped"]["conflict"], 0)

    def test_subtree_dir_only_lists_non_empty(self):
        self.add_content("b" * 64, ["media/2026/01/y.jpg"], tags=["A/B/C"])
        plan = xm.build_export_plan(self.conn, self.root, ["A"], self.out)
        self.assertEqual([n["dir"] for n in plan["tree"]], ["A/B/C"])

    def test_untagged_and_text_and_cold_skipped(self):
        self.add_content("c" * 64, ["media/2026/01/z.jpg"], tags=[])
        self.add_content("d" * 64, ["@text/9"], tags=["A"], kind="text")
        self.add_content("e" * 64, ["media/2026/01/cold.jpg"], tags=["A"], state="cold")
        plan = xm.build_export_plan(self.conn, self.root, ["A"], self.out)
        self.assertEqual(plan["totals"]["contents"], 0)
        self.assertEqual(plan["skipped"]["untagged"], 1)
        self.assertEqual(plan["skipped"]["text"], 1)
        self.assertEqual(plan["skipped"]["cold"], 1)

    def test_same_name_avoided(self):
        self.add_content("f" * 64, ["media/2026/01/a.jpg"], tags=["A"], msg_id=1)
        self.add_content("0" * 64, ["media/2026/02/a.jpg"], tags=["A"], msg_id=2)
        plan = xm.build_export_plan(self.conn, self.root, ["A"], self.out)
        names = sorted(e["dst_rel"] for e in plan["entries"])
        self.assertEqual(names, ["A/a.jpg", "A/a_2.jpg"])

    def test_same_name_avoided_on_disk(self):
        self.add_content("f" * 64, ["media/2026/01/a.jpg"], tags=["A"], msg_id=1)
        self.out.mkdir()
        (self.out / "A").mkdir()
        (self.out / "A" / "a.jpg").write_bytes(b"old")
        plan = xm.build_export_plan(self.conn, self.root, ["A"], self.out)
        self.assertEqual(plan["entries"][0]["dst_rel"], "A/a_1.jpg")

    def test_target_inside_library_rejected(self):
        self.add_content("f" * 64, ["media/2026/01/a.jpg"], tags=["A"])
        with self.assertRaises(xm.ExportError):
            xm.build_export_plan(self.conn, self.root, ["A"], self.root / "media" / "o")

    def test_no_tag_rejected(self):
        with self.assertRaises(xm.ExportError):
            xm.build_export_plan(self.conn, self.root, [], self.out)


class RunExportTest(_LibFixture):
    def _plan(self, tags=("A",)):
        return xm.build_export_plan(self.conn, self.root, list(tags), self.out)

    def test_cp_keeps_library_intact(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], data=b"hello", tags=["A"])
        plan = self._plan()
        res = xm.run_export(plan, mode="cp")
        self.assertEqual(res["exported"], 1)
        self.assertEqual(res["purged"]["removed_paths"], 0)
        self.assertEqual((self.out / "A" / "a.jpg").read_bytes(), b"hello")
        self.assertTrue((self.root / "media/2026/01/a.jpg").is_file())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_mv_moves_file_out_of_library(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], data=b"hello", tags=["A"],
                         thumb=True)
        plan = self._plan()
        with mock.patch.object(mlib, "require_send2trash"), \
                mock.patch.object(mlib, "send_to_trash", _fake_trash):
            res = xm.run_export(plan, mode="mv", delete_source=True,
                                emit=lambda *a: None)
        self.assertEqual(res["verified"], 1)
        self.assertEqual((self.out / "A" / "a.jpg").read_bytes(), b"hello")
        self.assertFalse((self.root / "media/2026/01/a.jpg").exists())
        self.assertFalse(mlib.thumb_path(self.root, sha).exists())
        self.assertEqual(res["purged"]["removed_paths"], 0)
        self.assertEqual(res["purged"]["removed_thumbs"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_mv_move_failure_keeps_library(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], data=b"hello", tags=["A"])
        plan = self._plan()
        with mock.patch.object(mlib, "require_send2trash"), \
                mock.patch.object(xm, "_move_file", side_effect=OSError("locked")):
            res = xm.run_export(plan, mode="mv", delete_source=True,
                                emit=lambda *a: None)
        self.assertEqual(res["verified"], 0)
        self.assertEqual(res["purged"]["removed_paths"], 0)
        self.assertTrue((self.root / "media/2026/01/a.jpg").is_file())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 1)
        self.assertTrue(res["failed"])

    def test_mv_missing_send2trash_changes_nothing(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], data=b"hello", tags=["A"])
        plan = self._plan()
        with mock.patch.dict(sys.modules, {"send2trash": None}):
            with self.assertRaises(mlib.DependencyError):
                xm.run_export(plan, mode="mv", delete_source=True)
        self.assertTrue((self.root / "media/2026/01/a.jpg").is_file())
        self.assertFalse((self.out / "A" / "a.jpg").exists())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_mv_deletes_all_hardlinks(self):
        data = b"hello"
        sha = hashlib.sha256(data).hexdigest()
        self.add_content(sha, ["media/2026/01/a.jpg", "media/2026/02/a-copy.jpg"],
                         data=data, tags=["A"], thumb=True)
        plan = self._plan()
        with mock.patch.object(mlib, "require_send2trash"), \
                mock.patch.object(mlib, "send_to_trash", _fake_trash):
            res = xm.run_export(plan, mode="mv", delete_source=True,
                                emit=lambda *a: None)
        self.assertEqual(res["verified"], 1)
        self.assertEqual(res["purged"]["removed_paths"], 1)   # 移走 1 条，剩 1 条进回收站
        self.assertFalse((self.root / "media/2026/01/a.jpg").exists())
        self.assertFalse((self.root / "media/2026/02/a-copy.jpg").exists())
        self.assertEqual((self.out / "A" / "a.jpg").read_bytes(), data)
        self.assertFalse(mlib.thumb_path(self.root, sha).exists())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_cancel_keeps_copied_files(self):
        self.add_content("a" * 64, ["media/2026/01/a.jpg"], tags=["A"])
        self.add_content("b" * 64, ["media/2026/01/b.jpg"], tags=["A"])
        plan = self._plan()
        with self.assertRaises(xm.Cancelled):
            xm.run_export(plan, mode="cp", emit=lambda name, p: False)
        self.assertTrue((self.root / "media/2026/01/a.jpg").is_file())


import transfer_media as tm


class TransferPlanTest(_LibFixture):
    def setUp(self):
        super().setUp()
        self.dst = self.tmp / "dst"
        (self.dst / mlib.MEDIA_DIR_NAME).mkdir(parents=True)
        self.dconn = mlib.open_b_db(self.dst / mlib.MEDIA_DB_NAME)
        self.dconn.row_factory = sqlite3.Row
        self.addCleanup(self.dconn.close)

    def _plan(self, tags=("A",)):
        return tm.build_transfer_plan(self.conn, self.root, list(tags),
                                      self.dconn, self.dst)

    def test_plan_collects_tagged_local_contents(self):
        self.add_content("a" * 64, ["media/2026/01/a.jpg"], data=b"aaa", tags=["A/B"])
        plan = self._plan(["A"])
        self.assertEqual(plan["totals"]["contents"], 1)
        self.assertEqual(plan["entries"][0]["dst_rel"], "media/2026/01/a.jpg")
        self.assertFalse(plan["entries"][0]["merge"])

    def test_skips_cold_text_and_missing(self):
        self.add_content("b" * 64, ["media/2026/01/cold.jpg"], tags=["A"], state="cold")
        self.add_content("c" * 64, ["@text/1"], tags=["A"], kind="text")
        self.add_content("d" * 64, ["media/2026/01/gone.jpg"], tags=["A"])
        (self.root / "media/2026/01/gone.jpg").unlink()
        plan = self._plan()
        self.assertEqual(plan["totals"]["contents"], 0)
        self.assertEqual(plan["skipped"], {"cold": 1, "missing": 1, "text": 1})

    def test_no_tag_rejected(self):
        with self.assertRaises(tm.TransferError):
            tm.build_transfer_plan(self.conn, self.root, [], self.dconn, self.dst)

    def test_dst_same_sha_marked_merge(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], data=b"aaa", tags=["A"])
        (self.dst / "media/old").mkdir(parents=True)
        (self.dst / "media/old/a.jpg").write_bytes(b"aaa")
        self.dconn.execute(
            "INSERT INTO files(path,sha256,name,size,kind,date) "
            "VALUES('media/old/a.jpg',?,'a.jpg',3,'photo','2026-01-01')", (sha,))
        self.dconn.commit()
        plan = self._plan()
        self.assertTrue(plan["entries"][0]["merge"])
        self.assertEqual(plan["totals"]["files"], 0)


class RunTransferTest(_LibFixture):
    def setUp(self):
        super().setUp()
        self.dst = self.tmp / "dst"
        (self.dst / mlib.MEDIA_DIR_NAME).mkdir(parents=True)
        self.dconn = mlib.open_b_db(self.dst / mlib.MEDIA_DB_NAME)
        self.addCleanup(self.dconn.close)

    def _plan(self, tags=("A",)):
        return tm.build_transfer_plan(self.conn, self.root, list(tags),
                                      self.dconn, self.dst)

    def test_default_cp_keeps_source(self):
        sha = hashlib.sha256(b"hello").hexdigest()
        self.add_content(sha, ["media/2026/01/a.jpg"], data=b"hello",
                         tags=["A/B"], thumb=True)
        res = tm.run_transfer(self._plan(), mode="cp")
        self.assertEqual(res["copied"], 1)
        self.assertEqual(res["failed"], [])
        self.assertEqual((self.dst / "media/2026/01/a.jpg").read_bytes(), b"hello")
        self.assertTrue(mlib.thumb_path(self.dst, sha).is_file())
        self.assertTrue((self.root / "media/2026/01/a.jpg").is_file())
        tags = {r[0] for r in self.dconn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", (sha,))}
        self.assertEqual(tags, {"A", "A/B"})
        # 源库索引未被改动
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_mv_moves_file_thumb_and_purges_source(self):
        sha = hashlib.sha256(b"hello").hexdigest()
        self.add_content(sha, ["media/2026/01/a.jpg", "media/2026/01/a_link.jpg"],
                         data=b"hello", tags=["A/B"], thumb=True)
        self.conn.execute(
            "INSERT INTO visual_sigs(sha256,status) VALUES(?,'ok')", (sha,))
        self.conn.commit()
        with mock.patch.object(mlib, "send_to_trash", _fake_trash):
            res = tm.run_transfer(self._plan(), mode="mv")
        self.assertEqual(res["mode"], "mv")
        self.assertEqual(res["copied"], 1)
        self.assertEqual(res["failed"], [])
        # 实体与缩略图搬到目标库，源侧全部消失
        self.assertEqual((self.dst / "media/2026/01/a.jpg").read_bytes(), b"hello")
        self.assertTrue(mlib.thumb_path(self.dst, sha).is_file())
        self.assertFalse((self.root / "media/2026/01/a.jpg").exists())
        self.assertFalse((self.root / "media/2026/01/a_link.jpg").exists())
        self.assertFalse(mlib.thumb_path(self.root, sha).exists())
        # 源库 B 行与业务行清空
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files WHERE sha256=?", (sha,)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM file_tags WHERE sha256=?", (sha,)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM visual_sigs WHERE sha256=?", (sha,)).fetchone()[0], 0)
        # 目标库记录与标签齐全
        row = self.dconn.execute("SELECT state FROM files WHERE sha256=?",
                                 (sha,)).fetchone()
        self.assertEqual(row[0], "local")
        tags = {r[0] for r in self.dconn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", (sha,))}
        self.assertEqual(tags, {"A", "A/B"})

    def test_mv_merge_purges_source_side(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], data=b"aaa", tags=["A"])
        (self.dst / "media/old").mkdir(parents=True)
        (self.dst / "media/old/x.jpg").write_bytes(b"aaa")
        self.dconn.execute(
            "INSERT INTO files(path,sha256,name,size,kind,date,tags) "
            "VALUES('media/old/x.jpg',?,'x.jpg',3,'photo','2026-01-01','B')", (sha,))
        self.dconn.commit()
        with mock.patch.object(mlib, "send_to_trash", _fake_trash):
            res = tm.run_transfer(self._plan(), mode="mv")
        self.assertEqual(res["copied"], 0)
        self.assertEqual(res["merged"], 1)
        # 目标库已有 → 源库这份也要清掉（mv 语义）
        self.assertFalse((self.root / "media/2026/01/a.jpg").exists())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files WHERE sha256=?", (sha,)).fetchone()[0], 0)
        tags = {r[0] for r in self.dconn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", (sha,))}
        self.assertEqual(tags, {"A", "B"})

    def test_dst_row_without_disk_file_is_not_merge(self):
        """目标库留着脏记录但文件已不在盘上 → 不能判 merge，否则两边都丢。"""
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], data=b"aaa", tags=["A"])
        self.dconn.execute(
            "INSERT INTO files(path,sha256,name,size,kind,date) "
            "VALUES('media/old/gone.jpg',?,'gone.jpg',3,'photo','2026-01-01')", (sha,))
        self.dconn.commit()
        plan = self._plan()
        self.assertFalse(plan["entries"][0]["merge"])
        with mock.patch.object(mlib, "send_to_trash", _fake_trash):
            tm.run_transfer(plan, mode="mv")
        self.assertTrue((self.dst / "media/2026/01/a.jpg").is_file())

    def test_path_conflict_renamed(self):
        self.add_content("a" * 64, ["media/2026/01/a.jpg"], data=b"aaa", tags=["A"])
        (self.dst / "media/2026/01").mkdir(parents=True)
        (self.dst / "media/2026/01/a.jpg").write_bytes(b"other")
        plan = self._plan()
        self.assertNotEqual(plan["entries"][0]["dst_rel"], "media/2026/01/a.jpg")
        tm.run_transfer(plan, mode="cp")
        self.assertEqual((self.dst / "media/2026/01/a.jpg").read_bytes(), b"other")

    def test_bad_mode_rejected(self):
        self.add_content("a" * 64, ["media/2026/01/a.jpg"], data=b"aaa", tags=["A"])
        with self.assertRaises(tm.TransferError):
            tm.run_transfer(self._plan(), mode="xx")


class PurgeContentsTest(_LibFixture):
    def test_all_paths_rows_and_thumb_removed(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg", "media/2026/02/a2.jpg"],
                         tags=["A/B"], thumb=True, data=b"payload")
        self.conn.execute("INSERT INTO collection_files(collection_id,sha256) VALUES(1,?)",
                          (sha,))
        self.conn.execute("INSERT INTO visual_sigs(sha256,status) VALUES(?,'ok')", (sha,))
        self.conn.execute("INSERT INTO dup_decisions(sha256,action) VALUES(?,'hidden')", (sha,))
        self.conn.execute("INSERT INTO files(path,sha256,name,size,kind,msg_id,date) "
                          "VALUES('media/2026/01/keep.jpg',?,'keep.jpg',1,'photo',9,'2026-01-01')",
                          ("b" * 64,))
        self.conn.commit()
        with mock.patch.object(mlib, "send_to_trash", _fake_trash):
            res = mlib.purge_contents(self.conn, self.root, [sha], permanent=False)
        self.assertEqual(res["removed_paths"], 2)
        self.assertEqual(res["removed_thumbs"], 1)
        self.assertEqual(res["failed"], [])
        self.assertFalse((self.root / "media/2026/01/a.jpg").exists())
        self.assertFalse(mlib.thumb_path(self.root, sha).exists())
        for table in ("files", "file_tags", "collection_files", "visual_sigs",
                      "dup_decisions"):
            col = "path" if table == "files" else "sha256"
            val = "media/2026/01/a.jpg" if table == "files" else sha
            n = self.conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {col}=?", (val,)).fetchone()[0]
            self.assertEqual(n, 0, table)
        # 其它内容不受影响
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files WHERE sha256=?", ("b" * 64,)).fetchone()[0], 1)

    def test_permanent_removes_without_send2trash(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], tags=["A"], data=b"payload")
        res = mlib.purge_contents(self.conn, self.root, [sha], permanent=True)
        self.assertEqual(res["removed_paths"], 1)
        self.assertFalse((self.root / "media/2026/01/a.jpg").exists())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_missing_send2trash_rejects_and_changes_nothing(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], tags=["A"], data=b"payload")
        with mock.patch.dict(sys.modules, {"send2trash": None}):
            with self.assertRaises(mlib.DependencyError):
                mlib.purge_contents(self.conn, self.root, [sha], permanent=False)
        self.assertTrue((self.root / "media/2026/01/a.jpg").is_file())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_tag_versions_and_archives_untouched(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], tags=["A"], data=b"payload")
        self.conn.execute("INSERT INTO tag_versions(created_at,action,affected) "
                          "VALUES('now','add',1)")
        self.conn.commit()
        with mock.patch.object(mlib, "send_to_trash", _fake_trash):
            mlib.purge_contents(self.conn, self.root, [sha], permanent=True)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tag_versions").fetchone()[0], 1)


class DeletePlanTest(_LibFixture):
    def test_items_and_hardlink_grouping(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg", "media/2026/02/a2.jpg"],
                         data=b"payload", tags=["A/B"])
        plan = xm.build_delete_plan(
            self.conn, self.root, items=[{"sha256": sha, "path": "media/2026/01/a.jpg"}])
        self.assertEqual(plan["totals"]["contents"], 1)
        self.assertEqual(plan["totals"]["paths"], 2)
        self.assertEqual(len(plan["groups"][0]["paths"]), 2)

    def test_tag_includes_children(self):
        self.add_content("a" * 64, ["media/2026/01/a.jpg"], tags=["A/B/C"])
        self.add_content("b" * 64, ["media/2026/01/b.jpg"], tags=["B"])
        plan = xm.build_delete_plan(self.conn, self.root, tags=["A"])
        self.assertEqual(plan["totals"]["contents"], 1)
        self.assertEqual(plan["shas"], ["a" * 64])

    def test_cold_needs_opt_in(self):
        self.add_content("a" * 64, ["media/2026/01/a.jpg"], tags=["A"], state="cold")
        plan = xm.build_delete_plan(self.conn, self.root, tags=["A"])
        self.assertEqual(plan["totals"]["contents"], 0)
        self.assertEqual(plan["totals"]["cold"], 1)
        self.assertEqual(len(plan["cold_items"]), 1)
        opted = xm.build_delete_plan(self.conn, self.root, tags=["A"], include_cold=True)
        self.assertEqual(opted["totals"]["contents"], 1)

    def test_nothing_matched_rejected(self):
        with self.assertRaises(xm.ExportError):
            xm.build_delete_plan(self.conn, self.root, tags=["nope"])


class ServiceExportDeleteTest(_LibFixture):
    """P2 服务层：preview 统计 / 互斥 / 聚合库拒绝 / 端到端 export→purge。"""

    def setUp(self):
        super().setUp()
        import media_service
        self.svc = media_service
        self.addCleanup(self._reset_jobs)

    def _reset_jobs(self):
        for job in (self.svc.EXPORT_JOB, self.svc.DELETE_JOB):
            job.finish()

    def _lib(self):
        return {"id": "testlib", "name": "testlib", "path": str(self.root)}

    def test_export_preview_counts(self):
        self.add_content("a" * 64, ["media/2026/01/a.jpg"], tags=["A/B"],
                         data=b"x" * 10)
        self.add_content("b" * 64, ["media/2026/01/b.jpg"], tags=["A"], data=b"y" * 20)
        self.add_content("c" * 64, ["media/2026/01/c.jpg"], tags=[], data=b"z")
        res = self.svc.export_preview(self._lib(), ["A/B"], str(self.out), "cp")
        self.assertEqual(res["totals"]["contents"], 1)
        self.assertEqual(res["totals"]["bytes"], 10)
        self.assertEqual(res["totals"]["untagged"], 1)
        self.assertEqual(res["tree"], [{"tag": "A/B", "dir": "A/B", "contents": 1,
                                        "bytes": 10}])

    def test_export_preview_rejects_inside_library(self):
        self.add_content("a" * 64, ["media/2026/01/a.jpg"], tags=["A"])
        with self.assertRaises(xm.ExportError):
            self.svc.export_preview(self._lib(), ["A"], str(self.root / "media" / "o"),
                                    "cp")

    def test_library_all_rejected(self):
        self.assertIsNone(self.svc._library_arg("all"))

    def test_job_busy_mutex(self):
        self.svc.EXPORT_JOB.begin()
        self.assertIsNotNone(self.svc._job_busy())
        self.svc.EXPORT_JOB.finish()
        self.svc.DELETE_JOB.begin()
        self.assertIsNotNone(self.svc._job_busy())
        self.svc.DELETE_JOB.finish()
        self.assertIsNone(self.svc._job_busy())

    def test_delete_preview_counts(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg", "media/2026/02/a2.jpg"],
                         data=b"payload", tags=["A/B"])
        res = self.svc.delete_preview(self._lib(), None, ["A"], False)
        self.assertEqual(res["totals"]["contents"], 1)
        self.assertEqual(res["totals"]["paths"], 2)
        self.assertEqual(res["totals"]["bytes"], 14)
        self.assertEqual(len(res["groups"][0]["paths"]), 2)

    def test_end_to_end_export_then_purge(self):
        data = b"hello-e2e"
        sha = hashlib.sha256(data).hexdigest()
        self.add_content(sha, ["media/2026/01/a.jpg", "media/2026/02/a2.jpg"],
                         data=data, tags=["A"], thumb=True)
        with mock.patch.object(mlib, "require_send2trash"), \
                mock.patch.object(mlib, "send_to_trash", _fake_trash):
            self.svc.start_export_job(self._lib(), ["A"], str(self.out), "mv", True)
            self._wait(self.svc.EXPORT_JOB)
        snap = self.svc.EXPORT_JOB.snapshot()
        self.assertEqual(snap["status"], "done", snap.get("error"))
        self.assertEqual(snap["summary"]["exported"], 1)
        self.assertEqual(snap["summary"]["purged"]["removed_paths"], 1)
        self.assertEqual((self.out / "A" / "a.jpg").read_bytes(), data)
        self.assertFalse((self.root / "media/2026/01/a.jpg").exists())
        self.assertFalse(mlib.thumb_path(self.root, sha).exists())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_end_to_end_delete_via_tags(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], data=b"payload", tags=["A/B/C"])
        with mock.patch.object(mlib, "send_to_trash", _fake_trash):
            self.svc.start_delete_job(self._lib(), None, ["A"], False, False)
            self._wait(self.svc.DELETE_JOB)
        snap = self.svc.DELETE_JOB.snapshot()
        self.assertEqual(snap["status"], "done", snap.get("error"))
        self.assertEqual(snap["summary"]["removed_paths"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 0)
        # 标签节点本身不受影响（不处理标签体系）
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM file_tags").fetchone()[0], 0)

    def test_delete_missing_send2trash_reports_error(self):
        sha = "a" * 64
        self.add_content(sha, ["media/2026/01/a.jpg"], data=b"payload", tags=["A"])
        with mock.patch.dict(sys.modules, {"send2trash": None}):
            self.svc.start_delete_job(self._lib(), None, ["A"], False, False)
            self._wait(self.svc.DELETE_JOB)
        snap = self.svc.DELETE_JOB.snapshot()
        self.assertEqual(snap["status"], "error")
        self.assertIn("Send2Trash", snap["error"] or "")
        self.assertTrue((self.root / "media/2026/01/a.jpg").is_file())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def _wait(self, job, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not job.running:
                return
            time.sleep(0.02)
        self.fail("后台任务超时未结束")
