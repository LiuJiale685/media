"""媒体库加密保险箱迁移 CLI（方案 §6 Runbook 的执行入口）。

用法（密码一律走终端无回显 / stdin，绝不进命令行参数与日志）：

    python vault_migrate.py preflight <库根>            # 只体检不改数据
    python vault_migrate.py run <库根>                   # 建保险箱并迁移（可断点续跑）
    python vault_migrate.py verify <库根>                # 全量解密校验
    python vault_migrate.py status <库根>                # 查看 vault.state 与迁移进度
    python vault_migrate.py rollback-report <库根>       # 可反向解密的 COMMITTED 清单

迁移前置（Runbook 步骤 1）：必须先停媒体服务与下载端 ingest。
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from vault import migrate as vm
from vault.encrypted_io import EncryptedFileReader
from vault.vaultstore import VaultStore


def _read_password(args) -> bytes:
    if args.password_stdin:
        data = sys.stdin.readline().rstrip("\r\n")
        return data.encode("utf-8")
    return getpass.getpass("保险箱解锁密码: ").encode("utf-8")


def _open_unlocked(root: Path, args) -> VaultStore:
    store = VaultStore(root)
    if not store.exists:
        raise SystemExit(f"错误: {root} 下没有 .vault/vault.header（先 run 初始化）")
    store.unlock(_read_password(args))
    return store


def _print_exempt(report) -> None:
    """方案 §5.5：豁免目录登记（不在加密范围，仅作可见性提示）。"""
    if not report.exempt_dirs:
        return
    items = "、".join(f"{d['name']}/（{d['entries']} 项）" for d in report.exempt_dirs)
    print(f"豁免目录（不加密）: {items}")


def cmd_preflight(args) -> None:
    report = vm.preflight(Path(args.root))
    print(f"库根: {report.root}")
    print(f"物理对象组: {len(report.groups)}  缩略图: {len(report.thumbs)}  "
          f"媒体总量: {report.total_bytes / 1e6:.2f} MB")
    print(f"B 库行: {len(report.db_rows)}")
    _print_exempt(report)
    if report.problems:
        print("\n问题（迁移将拒绝启动，直到解决）:")
        for p in report.problems:
            print(f"  - {p}")
        raise SystemExit(1)
    print("\npreflight 通过。")


def cmd_run(args) -> None:
    root = Path(args.root)
    store = VaultStore(root)
    if not store.exists:
        pw = _read_password(args)
        if len(pw) < 8:
            raise SystemExit("错误: 密码至少 8 个字符（迁移不设上限，越长越好）")
        if not args.password_stdin:  # 交互模式才做二次确认（stdin 管道无 EOF 重试能力）
            pw2 = getpass.getpass("再输一遍确认: ").encode("utf-8")
            if pw != pw2:
                raise SystemExit("错误: 两次输入不一致")
        print("初始化 .vault（Argon2id 256MiB/3轮，约 0.5s）...", flush=True)
        store.create(pw)
        print("vault.header 已创建。", flush=True)
    else:
        store.unlock(_read_password(args))

    print("preflight 扫描中 ...", flush=True)
    report = vm.preflight(root)
    print(f"  组 {len(report.groups)} / 缩略图 {len(report.thumbs)} / "
          f"{report.total_bytes / 1e6:.2f} MB")
    _print_exempt(report)
    if report.problems:
        print("preflight 未通过:")
        for p in report.problems:
            print(f"  - {p}")
        raise SystemExit(1)

    t0 = __import__("time").time()

    def progress(done, total, label):
        pct = 100 * done // max(total, 1)
        print(f"\r  [{pct:3d}%] {done}/{total} {label}"[:110], end="", flush=True)

    mig = vm.Migration(root, store)
    stats = mig.run(report, progress=progress)
    print()
    dt = __import__("time").time() - t0
    print(f"迁移完成（{dt:.1f}s）:")
    print(f"  对象组提交: {stats['groups_committed']}")
    print(f"  缩略图提交: {stats['thumbs_committed']}")
    print(f"  B 库 SQLCipher 转换: {'是' if stats['db_converted'] else '否'}")
    print(f"  明文 {stats['bytes_plain']} B → 密文 {stats['bytes_cipher']} B")
    v = stats.get("verify", {})
    print(f"  最终校验: {'通过' if v.get('ok') else '失败'}"
          f"（files {v.get('checked_files')} 行全量解密比对）")
    print(f"  vault.state = {store.state}")
    print("回滚口径: COMMITTED 清单见 .vault/migration/migration.sqlite；"
          "B 库明文备份在 .vault/migration/backup/media.sqlite.bak")


def cmd_verify(args) -> None:
    root = Path(args.root)
    store = _open_unlocked(root, args)
    mig = vm.Migration(root, store)
    import sqlite3
    conn = sqlite3.connect(str(mig.mig_db))
    result = mig.final_verify(conn)
    conn.close()
    print(f"校验 files 行: {result['checked_files']}")
    if result["ok"]:
        print("全部通过。")
    else:
        print("失败项:")
        for p in result["problems"]:
            print(f"  - {p}")
        raise SystemExit(1)


def cmd_status(args) -> None:
    root = Path(args.root)
    store = VaultStore(root)
    print(f"vault 存在: {store.exists}")
    print(f"vault.state: {store.state}")
    import sqlite3
    mig = root / ".vault" / "migration" / "migration.sqlite"
    if mig.is_file():
        conn = sqlite3.connect(str(mig))
        for state, n in conn.execute(
                "SELECT state, COUNT(*) FROM groups GROUP BY state"):
            print(f"  对象组 {state}: {n}")
        for state, n in conn.execute(
                "SELECT state, COUNT(*) FROM thumbs GROUP BY state"):
            print(f"  缩略图 {state}: {n}")
        conn.close()
    else:
        print("  （无 migration.sqlite）")


def cmd_rollback_report(args) -> None:
    report = vm.rollback_report(Path(args.root))
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["preflight", "run", "verify", "status",
                                        "rollback-report"])
    ap.add_argument("root", help="库根目录（如 H:\\Sky Mirror\\test）")
    ap.add_argument("--password-stdin", action="store_true",
                    help="从 stdin 读密码（自动化用；终端交互默认 getpass）")
    args = ap.parse_args()
    {"preflight": cmd_preflight, "run": cmd_run, "verify": cmd_verify,
     "status": cmd_status, "rollback-report": cmd_rollback_report}[args.command](args)


if __name__ == "__main__":
    main()
