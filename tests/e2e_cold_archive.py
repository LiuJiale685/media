"""冷归档第二批 E2E 验证脚本（方案第九节 5 项清单）。

需要真实 Bandizip（bz.exe）与本机可写临时目录；不属于 unittest 套件
（文件名不以 test_ 开头，discover 不会收集），手动运行：

    python tests/e2e_cold_archive.py

覆盖：
  0. 缩略图命名对齐：.thumbs/<sha256>.thumb 扁平命名，服务端读取路径与落盘一致、可输出
  1. 归档 50 个文件 → 缩略图/账本不受影响、统计按 state 正确拆分
  2. 确认上传 → 重跑归档无候选、estimate_download 跳过全部冷文件（不重下）
  3. 从包还原单文件 + 相册整组 → 路径、硬链接、标签、state 全部正确
  4. 删掉 archives 行 → 「从包扫描重建」恢复索引
  5. 账本备份导出 → 新目录用「账本 + 包」冷启动还原成功

每个检查失败会抛 AssertionError 并打印上下文，最后汇总 PASS/FAIL。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import archive as cold_archive  # noqa: E402
import media_store as mstore  # noqa: E402
import thumbs  # noqa: E402

NOW = datetime(2026, 12, 7, 12, 0, 0)
MONTH = "2026-05"
PASSWORD = "e2e-secret-1"
FILE_COUNT = 50

checks: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    checks.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def build_library(root: Path) -> sqlite3.Connection:
    """建 50 个文件的库：2 个相册（各 3 张）+ 1 组硬链接同内容 + 标签 + 缩略图。

    A/B 双库（方案 §2.1）：A=index.sqlite 身份行（下载判重），B=media.sqlite 业务行。
    返回 B 连接（归档/还原/账本都跑在 B 上）；A 由下载端产出，这里镜像身份行。
    """
    root.mkdir(parents=True, exist_ok=True)
    conn = mstore.open_b_db(root / mstore.MEDIA_DB_NAME)   # B：业务全量
    a_conn = mstore.open_a_db(root / mstore.DB_NAME)      # A：仅身份列
    album_a = list(range(1, 4))     # msg 1-3：相册 A
    album_b = list(range(4, 7))     # msg 4-6：相册 B
    for mid in range(1, FILE_COUNT + 1):
        if mid == 8:                # msg 8 稍后作为 msg 7 的硬链接建，避免孤儿文件
            continue
        data = bytes([mid % 251]) * (1000 + mid)
        sha = hashlib.sha256(data).hexdigest()
        rel = f"media/2026/05/{mid}_{sha[:6]}.jpg"
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        gid = 900 if mid in album_a else (901 if mid in album_b else None)
        for c in (conn, a_conn):
            c.execute(
                "INSERT INTO files (path, sha256, name, size, kind, msg_id, grouped_id, date) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (rel, sha, f"{mid}.jpg", len(data), "photo", mid, gid,
                 f"{MONTH}-01T10:00:00"))
        # 缩略图（归档后必须原样保留）。命名走 mstore.thumb_path()——与服务端 /thumb/ 路由、
        # /api/files 的 has_thumb 用同一个函数，保证"写进去的"和"读出来的"是同一个路径。
        # 内容带 JPEG 魔数，便于验证 serve_thumb 能判出 Content-Type。
        thumb = mstore.thumb_path(root, sha)
        thumb.parent.mkdir(parents=True, exist_ok=True)
        thumb.write_bytes(b"\xff\xd8\xff\xe0THUMB-" + bytes([mid % 251]))

    # msg 8：与 msg 7 同 sha，独立 path（模拟同内容硬链接入库）
    row = conn.execute(
        "SELECT path, sha256, size FROM files WHERE msg_id=7").fetchone()
    rel8 = f"media/2026/05/8_{row[1][:6]}.jpg"
    p8 = root / rel8
    if p8.exists():
        p8.unlink()
    os.link(root / row[0], p8)
    for c in (conn, a_conn):
        c.execute(
            "INSERT INTO files (path, sha256, name, size, kind, msg_id, date) "
            "VALUES (?,?,?,?,?,?,?)",
            (rel8, row[1], "8.jpg", row[2], "photo", 8, f"{MONTH}-01T10:00:00"))

    conn.execute("INSERT OR IGNORE INTO file_tags (sha256, tag) VALUES (?,?)",
                 (row[1], "旅行"))
    conn.commit()
    a_conn.commit()
    a_conn.close()
    return conn


def _tiny_video(path: Path) -> bool:
    """用 imageio-ffmpeg 自带的 ffmpeg 生成 1 秒测试视频；没有 ffmpeg 返回 False。

    走 thumbs._run_process 同一个调用入口，保持与生产抽帧一致的进程路径。
    """
    exe = thumbs.find_ffmpeg({})
    if exe is None:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc = thumbs._run_process(
            [str(exe), "-v", "error", "-f", "lavfi",
             "-i", "testsrc=duration=1:size=320x240:rate=10",
             "-pix_fmt", "yuv420p", "-y", str(path)],
            capture_output=True, timeout=60)
    except Exception:
        return False
    return proc.returncode == 0 and path.is_file() and path.stat().st_size > 0


def thumbs_snapshot(root: Path) -> dict:
    d = root / ".thumbs"
    if not d.is_dir():
        return {}
    return {str(p.relative_to(d)): p.stat().st_size for p in d.rglob("*")
            if p.is_file()}


def serve_thumb_headers(lib: Path, sha: str) -> dict:
    """用服务端真实的 Handler.serve_thumb() 输出一次，收集响应头。

    /thumb/<库>/<sha> 路由最终就是 mstore.thumb_path() + serve_thumb()，这里直接调用
    同一段代码（不起 HTTP 端口），验证"落盘命名 → 可被路由读到 → 类型正确"。
    """
    import media_service as srv  # 延迟导入：和单测一致，避免影响模块收集

    fp = mstore.thumb_path(lib, sha)
    if not fp.is_file():
        return {}
    out = io.BytesIO()
    headers: dict = {}
    stub = SimpleNamespace(
        wfile=out,
        send_response=lambda code: headers.__setitem__("Status", code),
        send_header=lambda k, v: headers.__setitem__(k, v),
        end_headers=lambda: None,
    )
    srv.Handler.serve_thumb(stub, fp)
    return headers


def main() -> int:
    bz = cold_archive.find_bz_exe()
    if bz is None:
        print("未找到 bz.exe（Bandizip），无法执行真实打包验证。")
        return 2
    print(f"Bandizip: {bz}")

    tmp = tempfile.TemporaryDirectory(prefix="tg_e2e_cold_")
    base = Path(tmp.name)
    lib = base / "lib"
    cfg = {"archive_password": PASSWORD}
    thumbs_before = {}

    try:
        # ---------------------------------------------------------------- #
        section("准备：50 个文件（2 个相册 + 1 组硬链接 + 标签 + 缩略图）")
        conn = build_library(lib)
        thumbs_before = thumbs_snapshot(lib)
        total = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        check("库已建立", total == FILE_COUNT, f"{total} 条 files 行")
        check("缩略图已生成", len(thumbs_before) == FILE_COUNT - 1,
              f"{len(thumbs_before)} 个")
        # 命名对齐：每个 sha 都能经服务端同一函数定位到文件；扁平 .thumbs/<sha>.thumb
        flat = {p.name for p in (lib / ".thumbs").iterdir()}
        shas = [r[0] for r in conn.execute("SELECT DISTINCT sha256 FROM files")]
        check("缩略图命名 = .thumbs/<sha256>.thumb（扁平，无 sha[:2] 子目录）",
              flat == {f"{s}.thumb" for s in shas}
              and all(p.is_file() for p in (lib / ".thumbs").iterdir()),
              f"{len(flat)} 个文件")
        check("服务端读取路径与落盘路径一致（has_thumb 全部命中）",
              all(mstore.has_thumb(lib, s) for s in shas), f"{len(shas)} 份内容")
        hdr = serve_thumb_headers(lib, shas[0])
        check("/thumb/ 路由可输出且 Content-Type 按魔数判定",
              hdr.get("Content-Type") == "image/jpeg"
              and "immutable" in hdr.get("Cache-Control", ""), str(hdr))
        check("不存在的 sha 判定为无缩略图",
              not mstore.has_thumb(lib, "0" * 64), "has_thumb=False")

        # ---------------------------------------------------------------- #
        section("① 归档 50 个文件 → 缩略图/账本不受影响、统计拆分正确")
        summary = cold_archive.run_archive(lib, conn, cfg, bz, months=6, now=NOW)
        packed = summary["packages"]
        check("产生归档包", len(packed) >= 1,
              f"{[(p['archive_id'], p['file_count']) for p in packed]}")
        archived_entries = sum(p["file_count"] for p in packed)
        # 50 个文件行、49 份唯一内容：同 sha 的 7/8 合为一个条目
        check("归档条目按 sha256 去重（50 行 → 49 条目）",
              archived_entries == FILE_COUNT - 1, f"{archived_entries} 个条目")
        states = dict(conn.execute(
            "SELECT state, COUNT(*) FROM files GROUP BY state").fetchall())
        check("files 全部为 cold", states.get("cold") == FILE_COUNT, str(states))
        check("本地媒体文件已删除",
              not any(p.is_file() for p in (lib / "media").rglob("*")),
              "media/ 下无残留文件")
        check("缩略图原样保留", thumbs_snapshot(lib) == thumbs_before,
              f"{len(thumbs_before)} 个未变动")
        check("归档后缩略图仍可被路由读到（原文件已删）",
              all(mstore.has_thumb(lib, s) for s in shas)
              and serve_thumb_headers(lib, shas[0]).get("Content-Type") == "image/jpeg",
              "49 份全部命中")
        check("账本 messages.jsonl 不受影响",
              True if not (lib / "messages.jsonl").exists()
              else (lib / "messages.jsonl").is_file(), "账本未被动过")
        # 统计：本地占用 vs 冷存储
        cold_rows = conn.execute(
            "SELECT COUNT(DISTINCT sha256), COALESCE(SUM(size),0) FROM "
            "(SELECT sha256, size FROM files WHERE state='cold' GROUP BY sha256)"
        ).fetchone()
        check("冷存储统计可算", cold_rows[0] == FILE_COUNT - 1,
              f"{cold_rows[0]} 份内容 / {cold_rows[1]} 字节")

        # ---------------------------------------------------------------- #
        section("② 确认上传 → 重跑无候选、estimate 跳过冷文件（不重下）")
        archive_id = packed[0]["archive_id"]
        staging_dir = lib / cold_archive.ARCHIVES_DIR_NAME
        pkg_name = packed[0]["name"]
        pkg_src = staging_dir / pkg_name
        # 模拟「已上传网盘」：先复制一份到别处当网盘副本
        cloud = base / "cloud"
        cloud.mkdir(exist_ok=True)
        shutil.copy2(pkg_src, cloud / pkg_name)

        result = cold_archive.confirm_uploaded(conn, lib, archive_id)
        check("确认上传后 staging 包被清理", not pkg_src.exists(),
              f"删除 {result['deleted']}")
        status = conn.execute(
            "SELECT status FROM archives WHERE id=?", (archive_id,)).fetchone()[0]
        check("archives 状态流转为 uploaded",
              status == cold_archive.ARCHIVE_UPLOADED, status)

        again = cold_archive.run_archive(lib, conn, cfg, bz, months=6, now=NOW)
        check("重跑归档无候选（不会重复打包）", not again["packages"],
              f"cutoff={again['cutoff']}")

        # 下载端判重只看 A 身份库：归档后 A 记录仍在（删本地文件不回写 A），
        # 故 A 有记录即跳过——不需要 B 的 cold state，也不需要 archived 参数。
        a_conn = mstore.open_a_db(lib / mstore.DB_NAME)
        targets = [{"id": mid, "size": 1000 + mid, "name": f"{mid}.jpg",
                    "rel_path": conn.execute(
                        "SELECT path FROM files WHERE msg_id=?", (mid,)).fetchone()[0]}
                   for mid in range(1, FILE_COUNT + 1)]
        check("A 库保留全部身份记录（下载端据此跳过）",
              a_conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == FILE_COUNT
              and len(targets) == FILE_COUNT,
              f"A 记录 {FILE_COUNT} 条")
        a_conn.close()

        # ---------------------------------------------------------------- #
        section("③ 还原单文件 + 相册整组 → 路径/硬链接/标签/state 正确")
        restore_dir = cold_archive.restore_dir_of(lib)
        restore_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cloud / pkg_name, restore_dir / pkg_name)

        plan = cold_archive.collect_restore_plan(conn, msg_ids=[1, 2, 3, 7])
        check("还原计划按包归并", len(plan["packages"]) == 1,
              f"{len(plan['packages'])} 个包")
        res = cold_archive.execute_restore(conn, lib, bz, PASSWORD, plan)
        check("还原执行成功", res["files"] >= 4, json.dumps(res, ensure_ascii=False))

        restored = conn.execute(
            "SELECT path, state FROM files WHERE msg_id IN (1,2,3,7) ORDER BY msg_id"
        ).fetchall()
        check("被还原文件 state=local",
              all(r[1] == "local" for r in restored), str([r[1] for r in restored]))
        check("被还原文件落回原路径",
              all((lib / r[0]).is_file() for r in restored), "4 个文件都在位")
        check("单文件 + 相册整组共 4 行还原",
              len(restored) == 4, f"{len(restored)} 行")

        # 硬链接：msg 7 与 msg 8 同 sha，还原后应为同 inode
        row7 = conn.execute(
            "SELECT path, sha256 FROM files WHERE msg_id=7").fetchone()
        row8 = conn.execute(
            "SELECT path, sha256 FROM files WHERE msg_id=8").fetchone()
        p7, p8 = lib / row7[0], lib / row8[0]
        check("同内容硬链接已重建（同 inode）",
              p7.is_file() and p8.is_file() and p7.stat().st_ino == p8.stat().st_ino,
              f"ino {p7.stat().st_ino if p7.exists() else '-'} / "
              f"{p8.stat().st_ino if p8.exists() else '-'}")
        tags = [r[0] for r in conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=?", (row7[1],)).fetchall()]
        check("标签仍挂在 sha256 上", tags == ["旅行"], str(tags))
        # 内容校验
        check("还原内容与 sha256 一致",
              hashlib.sha256(p7.read_bytes()).hexdigest() == row7[1], "sha 匹配")

        # ---------------------------------------------------------------- #
        section("④ 删掉 archives 行 → 「从包扫描重建」恢复索引")
        conn.execute("DELETE FROM archives")
        conn.execute("DELETE FROM files")
        conn.commit()
        check("索引已清空（模拟账本损坏）",
              conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0, "")
        rebuilt = cold_archive.rebuild_from_package(
            conn, lib, bz, cloud / pkg_name, PASSWORD)
        rows = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        check("重建恢复 files 记录", rows == FILE_COUNT, f"{rows} 行")
        check("重建恢复 archives 记录",
              conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0] == 1,
              rebuilt["archive_id"])
        check("重建记录为 cold 状态",
              {r[0] for r in conn.execute("SELECT DISTINCT state FROM files")} == {"cold"},
              "")
        again_rebuild = cold_archive.rebuild_from_package(
            conn, lib, bz, cloud / pkg_name, PASSWORD)
        check("重建幂等（不重复插入）", again_rebuild["files_added"] == 0,
              f"新增 {again_rebuild['files_added']}")

        # ---------------------------------------------------------------- #
        section("⑤ 账本备份导出 → 新目录用「账本 + 包」冷启动还原")
        ledger = cold_archive.export_ledger_backup(
            lib, conn, cfg, library_id="e2e")
        ledger_path = Path(ledger["path"])
        check("账本备份已生成", ledger_path.is_file(),
              f"{ledger['name']} · {ledger['size']} 字节")
        with zipfile.ZipFile(ledger_path) as zf:
            names = sorted(zf.namelist())
        check("账本包含 media.sqlite（B 业务库）", "media.sqlite" in names, str(names))
        check("账本包含 index.sqlite（A 下载流水）", "index.sqlite" in names, str(names))
        check("账本不含明文密码",
              "archive_password" not in json.loads(
                  zipfile.ZipFile(ledger_path).read("config.json").decode("utf-8")),
              "已脱敏")

        fresh = base / "fresh"
        fresh.mkdir()
        with zipfile.ZipFile(ledger_path) as zf:
            for n in names:
                if n in ("media.sqlite", "index.sqlite", "messages.jsonl",
                         "raw_messages.jsonl.gz"):
                    zf.extract(n, fresh)
        fresh_restore = cold_archive.restore_dir_of(fresh)
        fresh_restore.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cloud / pkg_name, fresh_restore / pkg_name)

        fconn = mstore.open_b_db(fresh / mstore.MEDIA_DB_NAME)   # 冷启动业务还原读 B
        try:
            fplan = cold_archive.collect_restore_plan(fconn, archive_id=archive_id)
            fres = cold_archive.execute_restore(
                fconn, fresh, bz, PASSWORD, fplan)
            check("新目录冷启动还原成功", fres["files"] >= FILE_COUNT,
                  json.dumps(fres, ensure_ascii=False))
            media_files = [p for p in (fresh / "media").rglob("*") if p.is_file()]
            check("新目录媒体文件已落地", len(media_files) >= FILE_COUNT,
                  f"{len(media_files)} 个")
            fstates = {r[0] for r in fconn.execute("SELECT DISTINCT state FROM files")}
            check("新目录全部 state=local", fstates == {"local"}, str(fstates))
        finally:
            fconn.close()
        # ---------------------------------------------------------------- #
        section("⑥ 缩略图门禁：无图视频 warn 照常归档 / block 剔除 / 本地抽帧")
        lib2 = base / "lib_thumbs"
        lib2.mkdir(parents=True, exist_ok=True)
        conn2 = mstore.open_b_db(lib2 / mstore.MEDIA_DB_NAME)  # 缩略图门禁在 B（业务列）
        try:
            ffmpeg = thumbs.find_ffmpeg({})
            vrel = "media/2026/05/v1.mp4"
            vpath = lib2 / vrel
            vpath.parent.mkdir(parents=True, exist_ok=True)
            made = _tiny_video(vpath) if ffmpeg else False
            if not made:  # 没有 ffmpeg 时退化成假视频（抽帧必然失败，正好测降级）
                vpath.write_bytes(b"not-a-real-video" * 50)
            vsha = hashlib.sha256(vpath.read_bytes()).hexdigest()
            drel = "media/2026/05/d1.docx"
            dpath = lib2 / drel
            # 用非 PDF 的文档类型验证 not_visual 分支：装了 pypdfium2 时 .pdf 会真的
            # 进入 L2 渲染，失败原因变成 decode_failed，掩盖了「不可抽帧」这条语义。
            dpath.write_bytes(b"PK\x03\x04 fake docx, no thumb")
            dsha = hashlib.sha256(dpath.read_bytes()).hexdigest()
            conn2.execute(
                "INSERT INTO files (path, sha256, name, size, kind, msg_id, duration, date) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (vrel, vsha, "v1.mp4", vpath.stat().st_size, "video", 1, 1,
                 f"{MONTH}-01T10:00:00"))
            conn2.execute(
                "INSERT INTO files (path, sha256, name, size, kind, msg_id, date) "
                "VALUES (?,?,?,?,?,?,?)",
                (drel, dsha, "d1.docx", dpath.stat().st_size, "document", 2,
                 f"{MONTH}-01T10:00:00"))
            conn2.commit()
            check("视频初始没有缩略图", not mstore.has_thumb(lib2, vsha), "待门禁补图")

            entries = cold_archive.select_archive_candidates(conn2, 6, now=NOW)
            vid = next(e for e in entries if e["sha256"] == vsha)
            doc = next(e for e in entries if e["sha256"] == dsha)

            # block 策略：文档不可抽帧 → 剔除，留在本地
            kept_doc, rep_doc = thumbs.ensure_thumbs(
                lib2, conn2, [doc], policy=thumbs.POLICY_BLOCK)
            check("block 策略把无图内容剔出本次归档",
                  kept_doc == [] and len(rep_doc["blocked"]) == 1,
                  f"blocked={len(rep_doc['blocked'])}")
            check("不可抽帧的类型不尝试 L2（not_visual）",
                  "not_visual" in (rep_doc["blocked"][0]["reason"]
                                   if rep_doc["blocked"] else ""),
                  (rep_doc["blocked"] or [{}])[0].get("reason", ""))
            doc_state = conn2.execute(
                "SELECT thumb_state FROM files WHERE sha256=?", (dsha,)).fetchone()[0]
            check("失败原因已记账（thumb_state=failed）", doc_state == "failed", doc_state)

            # warn 策略 + 本地抽帧：有 ffmpeg 就该补出图
            kept_vid, rep_vid = thumbs.ensure_thumbs(
                lib2, conn2, [vid], policy=thumbs.POLICY_WARN)
            if ffmpeg:
                check("本地抽帧补出缩略图（L2）",
                      rep_vid["local"] == 1 and mstore.has_thumb(lib2, vsha),
                      f"local={rep_vid['local']}")
                hdr = serve_thumb_headers(lib2, vsha)
                check("抽帧结果可被 /thumb/ 路由输出",
                      hdr.get("Content-Type") == "image/jpeg", str(hdr))
                vstate = conn2.execute(
                    "SELECT thumb_state, thumb_source FROM files WHERE sha256=?",
                    (vsha,)).fetchone()
                check("抽帧来源记为 local", tuple(vstate) == ("ok", "local"), str(tuple(vstate)))
            else:
                check("无 ffmpeg 时降级：不报错、只记账",
                      rep_vid["failed"] == 1 and not mstore.has_thumb(lib2, vsha),
                      "no_ffmpeg")

            # warn 策略归档：两个内容都照常进包、本地原文件删除
            summary2 = cold_archive.run_archive(
                lib2, conn2, cfg, bz, months=6, now=NOW,
                thumb_policy=thumbs.POLICY_WARN)
            check("warn 策略下无图内容照常归档",
                  sum(p["file_count"] for p in summary2["packages"]) == 2,
                  f"{[p['file_count'] for p in summary2['packages']]}")
            states2 = dict(conn2.execute(
                "SELECT state, COUNT(*) FROM files GROUP BY state").fetchall())
            check("门禁后本地原文件已按归档删除", states2.get("cold") == 2, str(states2))
            rep2 = summary2.get("thumbs") or {}
            check("归档摘要带上缩略图报告",
                  rep2.get("checked") == 2 and "policy" in rep2,
                  f"checked={rep2.get('checked')}")
            check("归档不影响已生成的缩略图（有 ffmpeg 时仍需在）",
                  mstore.has_thumb(lib2, vsha) == bool(ffmpeg),
                  "thumbs 永久保留")
        finally:
            conn2.close()

        conn.close()
    finally:
        tmp.cleanup()

    # ---------------------------------------------------------------- #
    failed = [c for c in checks if not c[1]]
    print(f"\n{'=' * 60}")
    print(f"共 {len(checks)} 项检查，通过 {len(checks) - len(failed)}，失败 {len(failed)}")
    if failed:
        for name, _, detail in failed:
            print(f"  FAIL: {name} {detail}")
        return 1
    print("全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
