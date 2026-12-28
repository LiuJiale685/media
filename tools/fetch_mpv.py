"""下载并解压 mpv 便携版到 tools/mpv/（方案 §8 阶段 0）。

mpv.exe 解压后约 120 MB，超过 GitHub 单文件 100 MB 限制，因此二进制不入库；
改由本脚本按锁定版本号拉取，并用 sha256 校验，保证各机器一致。

    python tools/fetch_mpv.py            # 已存在则跳过
    python tools/fetch_mpv.py --force    # 强制重新下载
    python tools/fetch_mpv.py --proxy http://127.0.0.1:31313
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET_DIR = ROOT / "tools" / "mpv"

# 锁定版本（详见 docs/桌面播放器客户端方案.md「实施记录」）
RELEASE = "20261210"
ARCHIVE = f"mpv-x86_64-{RELEASE}-git-afd386480c.7z"
URL = ("https://github.com/shinchiro/mpv-winbuild-cmake/releases/download/"
       f"{RELEASE}/{ARCHIVE}")
ARCHIVE_SHA256 = "F91B579ECBBF620C7DCD4DE100E5A79589FB5EA224E9D2E95C78C792D5EEA63A"
MPV_EXE_SHA256 = "96339A3869BDBAEB4DDE87BD38BADA73DFDD7AC36A9B8B3139A27D947E5DC1F0"


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def download(url: str, dest: Path, proxy: str | None) -> None:
    if proxy:
        os.environ["HTTP_PROXY"] = proxy
        os.environ["HTTPS_PROXY"] = proxy
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        opener = urllib.request.build_opener()
    print(f"下载 {url}")
    with opener.open(url) as resp, dest.open("wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if total:
                print(f"\r  {done / total * 100:5.1f}%  {done >> 20} MB", end="")
    print()


def extract_7z(archive: Path, dest: Path) -> None:
    """优先用系统 tar（Windows 10+ 自带 libarchive 可解 7z），退回 py7zr。"""
    try:
        subprocess.run(["tar.exe", "-xf", str(archive), "-C", str(dest)],
                       check=True, capture_output=True)
        return
    except (OSError, subprocess.CalledProcessError):
        pass
    try:
        import py7zr
    except ImportError:
        raise SystemExit(
            "解压 7z 失败：系统 tar 不支持，且未安装 py7zr。\n"
            "请执行：python -m pip install py7zr")
    with py7zr.SevenZipFile(archive) as zf:
        zf.extractall(dest)


def main() -> int:
    parser = argparse.ArgumentParser(description="下载 mpv 便携版到 tools/mpv/")
    parser.add_argument("--force", action="store_true", help="已存在也重新下载")
    parser.add_argument("--proxy", default=None, help="HTTP 代理，如 http://127.0.0.1:31313")
    args = parser.parse_args()

    exe = TARGET_DIR / "mpv.exe"
    if exe.is_file() and not args.force:
        print(f"已存在：{exe}（sha256 {sha256_of(exe)[:16]}…），跳过")
        return 0

    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / ARCHIVE
        download(URL, archive, args.proxy)
        digest = sha256_of(archive)
        if digest != ARCHIVE_SHA256:
            raise SystemExit(f"sha256 不匹配：\n  期望 {ARCHIVE_SHA256}\n  实际 {digest}")
        print("归档校验通过，解压…")
        extract_7z(archive, TARGET_DIR)

    if not exe.is_file():
        raise SystemExit(f"解压后未找到 {exe}")
    got = sha256_of(exe)
    if got != MPV_EXE_SHA256:
        raise SystemExit(f"mpv.exe sha256 不匹配：\n  期望 {MPV_EXE_SHA256}\n  实际 {got}")

    # 清掉不需要的附带文件，只留可执行所需
    for name in ("doc", "installer", "updater.bat",
                 "mpv-register.bat", "mpv-unregister.bat"):
        path = TARGET_DIR / name
        if path.is_dir():
            for child in path.rglob("*"):
                if child.is_file():
                    child.unlink()
            path.rmdir()
        elif path.is_file():
            path.unlink()

    print(f"完成：{exe}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
