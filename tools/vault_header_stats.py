"""全库 header 参数统计（T-44 / 发布前一次性检查）。

扫描给定目录树（默认当前目录）下所有加密库的 `.vault/vault.header` 与 PVLT 密文
文件，汇总 Argon2id 参数（ops / mem_mib）与文件头参数（chunk_size / plain_size）的
分布，并核对是否都落在实现允许的区间内（V-10 / V-23）。

用法：
    python tools/vault_header_stats.py [根目录 ...] [--json]

退出码：0 全部在允许区间内；1 存在越界/损坏的 header（上线前须处理）。
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vault import crypto, format as vf  # noqa: E402
from vault.vaultstore import HEADER_FILE_LEN, _HEADER_FMT  # noqa: E402


def scan_vault_headers(base: Path) -> list[dict]:
    """扫 `.vault/vault.header`，返回每个库的 Argon2 参数。"""
    rows: list[dict] = []
    for hp in sorted(base.rglob("vault.header")):
        if ".vault" not in hp.parts:
            continue
        try:
            raw = hp.read_bytes()
            if len(raw) < HEADER_FILE_LEN:
                raise ValueError(f"header 长度不足 {len(raw)} < {HEADER_FILE_LEN}")
            magic, ver, salt, ops, mem_mib, uuid, wrapped = struct.unpack(
                _HEADER_FMT, raw[:HEADER_FILE_LEN])
            if magic != b"PVLTVA01":
                raise ValueError(f"magic 不匹配: {magic!r}")
            ok = (crypto.KDF_OPS_MIN <= ops <= crypto.KDF_OPS_MAX
                  and crypto.KDF_MEM_MIN_MIB <= mem_mib <= crypto.KDF_MEM_MAX_MIB)
            rows.append({
                "kind": "vault", "path": str(hp.parent.parent),
                "version": ver, "ops": ops, "mem_mib": mem_mib, "ok": ok,
            })
        except Exception as exc:  # noqa: BLE001 - 统计脚本要报告损坏项
            rows.append({"kind": "vault", "path": str(hp.parent.parent),
                         "error": str(exc), "ok": False})
    return rows


def scan_pvlt_files(base: Path) -> list[dict]:
    """扫密文文件（magic PVLTF001），读 120B 头统计 chunk_size / plain_size。"""
    rows: list[dict] = []
    for p in base.rglob("*"):
        if not p.is_file():
            continue
        try:
            with open(p, "rb") as fh:
                head = fh.read(8)
                if head != vf.MAGIC:
                    continue
                fh.seek(0)
                data = fh.read(vf.HEADER_LEN)
            h = vf.unpack_header(data)
            rows.append({
                "kind": "file", "path": str(p), "chunk_size": h.chunk_size,
                "plain_size": h.plain_size,
                "ok": h.chunk_size in vf.ALLOWED_CHUNK_SIZES
                      and h.plain_size <= vf.MAX_PLAIN_SIZE,
            })
        except Exception as exc:  # noqa: BLE001
            rows.append({"kind": "file", "path": str(p), "error": str(exc),
                         "ok": False})
    return rows


def summarize(root: Path) -> dict:
    vrows = scan_vault_headers(root)
    frows = scan_pvlt_files(root)
    bad = [r for r in vrows + frows if not r.get("ok")]
    return {
        "root": str(root),
        "vault_headers": vrows,
        "pvlt_files": len(frows),
        "argon2_ops": dict(Counter(r.get("ops") for r in vrows if "ops" in r)),
        "argon2_mem_mib": dict(Counter(r.get("mem_mib") for r in vrows if "mem_mib" in r)),
        "chunk_size": dict(Counter(r.get("chunk_size") for r in frows if "chunk_size" in r)),
        "plain_size_max": max((r.get("plain_size", 0) for r in frows), default=0),
        "bad": bad,
        "ok": not bad,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="全库 header 参数统计（T-44）")
    ap.add_argument("roots", nargs="*", default=["."],
                    help="要扫描的根目录（默认当前目录）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)
    results = [summarize(Path(r)) for r in args.roots]
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    else:
        for res in results:
            print(f"扫描根: {res['root']}")
            print(f"  保险箱 header: {len(res['vault_headers'])} 个")
            print(f"  Argon2 ops 分布: {res['argon2_ops']}  "
                  f"(允许 {crypto.KDF_OPS_MIN}..{crypto.KDF_OPS_MAX})")
            print(f"  Argon2 mem_mib 分布: {res['argon2_mem_mib']}  "
                  f"(允许 {crypto.KDF_MEM_MIN_MIB}..{crypto.KDF_MEM_MAX_MIB})")
            print(f"  密文文件: {res['pvlt_files']} 个，chunk_size 分布: "
                  f"{res['chunk_size']} (允许 {vf.ALLOWED_CHUNK_SIZES})")
            print(f"  最大 plain_size: {res['plain_size_max']} (上界 {vf.MAX_PLAIN_SIZE})")
            if res["bad"]:
                print(f"  ! 越界/损坏 {len(res['bad'])} 项:")
                for b in res["bad"]:
                    print(f"    - {b['path']}: {b.get('error') or b}")
            else:
                print("  全部在允许区间内。")
    ok = all(r["ok"] for r in results)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
