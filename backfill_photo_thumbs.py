"""一次性脚本：为库内缺失缩略图的图片重跑 extract_frame 补生成。

背景：ffmpeg 9 下 `-ss 0.000` 放在 -i 前会让静态图片抽帧失败（rc=0 但无输出），
历史导入的图片因此全部 thumb_state=missing。thumbs._ffmpeg_cmd 已修复，
本脚本把 files 表里 kind='photo' 且磁盘上没有缩略图的行重新抽取。

用法：
  python backfill_photo_thumbs.py                 # 默认处理 libraries.json 的 active_library
  python backfill_photo_thumbs.py --library H:\\ll
  python backfill_photo_thumbs.py --dry-run       # 只统计，不落盘
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import contracts_media as cm
import media_store as ml
import thumbs


def _pick_library(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    cfg_path = Path(__file__).resolve().parent / "libraries.json"
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    active = data.get("active_library")
    for lib in data.get("libraries", []):
        if lib.get("id") == active or len(data.get("libraries", [])) == 1:
            return Path(lib["path"])
    raise SystemExit("libraries.json 里没有可用库，请用 --library 指定")


def main() -> int:
    ap = argparse.ArgumentParser(description="为缺失缩略图的图片补生成缩略图")
    ap.add_argument("--library", help="库根目录，默认取 libraries.json 的 active_library")
    ap.add_argument("--dry-run", action="store_true", help="只统计待处理数量，不写文件")
    args = ap.parse_args()

    out_dir = _pick_library(args.library)
    db_path = out_dir / cm.MEDIA_DB_NAME
    if not db_path.is_file():
        raise SystemExit(f"找不到 B 库：{db_path}")

    cfg = ml.load_config()
    ffmpeg = thumbs.find_ffmpeg(cfg)
    if not ffmpeg:
        raise SystemExit("找不到 ffmpeg，无法抽帧")

    conn = ml.open_b_db(db_path)
    conn.row_factory = None  # open_b_db 不设 row_factory，统一用位置索引读取
    rows = conn.execute(
        "SELECT sha256, path, duration FROM files WHERE kind='photo'").fetchall()

    stat = {"rows": len(rows), "has_thumb": 0, "missing_file": 0,
            "ok": 0, "failed": 0, "skipped_dup": 0}
    done_shas: set[str] = set()
    failures: list[str] = []
    started = time.perf_counter()

    for i, (sha, rel_path, duration) in enumerate(rows, 1):
        if not sha or sha in done_shas:  # 同内容多 path：缩略图按 sha 去重，只做一次
            stat["skipped_dup"] += 1
            continue
        done_shas.add(sha)
        dest = ml.thumb_path(out_dir, sha)
        if ml.has_thumb(out_dir, sha):
            stat["has_thumb"] += 1
            continue
        target = out_dir / rel_path
        if not target.is_file():
            stat["missing_file"] += 1
            continue
        if args.dry_run:
            stat["ok"] += 1  # dry-run 下"ok"表示待处理
            continue

        dest.parent.mkdir(parents=True, exist_ok=True)
        ok, reason = thumbs.extract_frame(
            target, dest, duration=duration, cfg=cfg, ffmpeg=ffmpeg)
        if ok:
            thumbs.record_thumb(conn, [sha], thumbs.THUMB_OK, thumbs.SRC_LOCAL, None)
            stat["ok"] += 1
        else:
            thumbs.record_thumb(conn, [sha], thumbs.THUMB_MISSING, None, f"l2={reason}")
            stat["failed"] += 1
            if len(failures) < 10:
                failures.append(f"{rel_path} → {reason}")
        if i % 50 == 0:
            conn.commit()
            print(f"... 已处理 {i}/{len(rows)}  ok={stat['ok']} failed={stat['failed']}")

    if not args.dry_run:
        conn.commit()
    conn.close()

    print(f"\n库：{out_dir}")
    print(f"photo 行数：{stat['rows']}  已有缩略图：{stat['has_thumb']}  "
          f"同内容重复：{stat['skipped_dup']}  实物缺失：{stat['missing_file']}")
    print(f"{'待处理' if args.dry_run else '成功生成'}：{stat['ok']}  失败：{stat['failed']}")
    if failures:
        print("失败样例：" + "\n  " + "\n  ".join(failures))
    print(f"耗时：{time.perf_counter() - started:.1f}s")
    return 0 if stat["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
