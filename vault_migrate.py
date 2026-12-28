"""媒体库加密保险箱迁移 CLI（方案 §6 Runbook 的执行入口）。

用法（密码一律走终端无回显 / stdin，绝不进命令行参数与日志）：

    python vault_migrate.py preflight <库根>            # 只体检不改数据
    python vault_migrate.py run <库根>                   # 建保险箱并迁移（可断点续跑）
    python vault_migrate.py verify <库根>                # 解密校验（默认全量）
    python vault_migrate.py status <库根>                # 查看 vault.state 与迁移进度
    python vault_migrate.py rollback-report <库根>       # 可反向解密的 COMMITTED 清单
    python vault_migrate.py rollback <库根>              # 反向解密回明文（不可逆，需二次确认）

迁移前置（Runbook 步骤 1）：必须先停媒体服务与下载端 ingest。
"""

from __future__ import annotations

import argparse
import getpass
import json
import sqlite3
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
    report = vm.preflight(Path(args.root),
                          force_outside_links=args.force_outside_links)
    print(f"库根: {report.root}")
    print(f"物理对象组: {len(report.groups)}  缩略图: {len(report.thumbs)}  "
          f"媒体总量: {report.total_bytes / 1e6:.2f} MB")
    print(f"B 库行: {len(report.db_rows)}")
    _print_exempt(report)
    if report.outside_links:
        print("\n库外硬链接（可逐条清理，或加 --force-outside-links 只加密库内）:")
        for item in report.outside_links:
            kind = "回收站" if item["in_recycle"] else "回收站外"
            print(f"  - {item['repr']}（{kind}）")
            for p in item["outside"]:
                print(f"      库外: {p}")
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
    report = vm.preflight(root, force_outside_links=args.force_outside_links)
    print(f"  组 {len(report.groups)} / 缩略图 {len(report.thumbs)} / "
          f"{report.total_bytes / 1e6:.2f} MB")
    _print_exempt(report)
    if report.outside_links:
        print("  库外硬链接（仅加密库内路径；库外那条仍为明文）:")
        for item in report.outside_links:
            for p in item["outside"]:
                print(f"    - {p}")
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
    stats = mig.run(report, progress=progress,
                    verify_sample_percent=args.verify_sample,
                    verify_recent=args.verify_recent,
                    force_outside_links=args.force_outside_links)
    print()
    dt = __import__("time").time() - t0
    print(f"迁移完成（{dt:.1f}s）:")
    print(f"  对象组提交: {stats['groups_committed']}")
    print(f"  缩略图提交: {stats['thumbs_committed']}")
    print(f"  B 库 SQLCipher 转换: {'是' if stats['db_converted'] else '否'}")
    print(f"  明文 {stats['bytes_plain']} B → 密文 {stats['bytes_cipher']} B")
    v = stats.get("verify", {})
    print(f"  最终校验: {'通过' if v.get('ok') else '失败'}"
          f"（{v.get('mode')}：比对 {v.get('checked_files')}/{v.get('total_files')} 行）")
    print(f"  vault.state = {store.state}")
    print("回滚口径: COMMITTED 清单见 .vault/migration/migration.sqlite；"
          "B 库明文备份在 .vault/migration/backup/media.sqlite.bak")
    print("回滚执行: python vault_migrate.py rollback <库根>")

    if args.prune:
        _prune_migration_files(mig, stats)


def _prune_migration_files(mig: "vm.Migration", stats: dict) -> None:
    """观察期结束后的清理：删迁移账本与明文备份（方案 §6 第 12 步）。

    只删「已确认成功」的东西：没有 vault.state=READY 或存在未提交组时一律拒绝。
    明文 B 库备份是最后一道数据兜底，删掉前必须确认它已被别处覆盖。
    """
    if mig.store.state != vm.STATE_READY:
        raise SystemExit("错误: vault.state 不是 READY，拒绝清理迁移残留")
    conn = sqlite3.connect(str(mig.mig_db))
    left = conn.execute(
        "SELECT COUNT(*) FROM groups WHERE state!='COMMITTED'").fetchone()[0]
    conn.close()
    if left:
        raise SystemExit(f"错误: 仍有 {left} 个未提交组，拒绝清理")
    backup = mig.mig_dir / "backup" / "media.sqlite.bak"
    if backup.is_file():
        backup.unlink()
        print(f"已删除明文 B 库备份: {backup}")
    print(f"迁移账本保留在 {mig.mig_db}（回滚已不可用；确认后再手工删除整个 "
          f"{mig.mig_dir}）")


def cmd_verify(args) -> None:
    root = Path(args.root)
    store = _open_unlocked(root, args)
    mig = vm.Migration(root, store)
    conn = sqlite3.connect(str(mig.mig_db))
    result = mig.final_verify(conn,
                              sample_percent=args.verify_sample,
                              recent=args.verify_recent)
    conn.close()
    print(f"校验口径: {result['mode']}，比对 {result['checked_files']}/"
          f"{result['total_files']} 行")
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


def cmd_rollback(args) -> None:
    root = Path(args.root)
    store = _open_unlocked(root, args)
    report = vm.rollback_report(root)
    if not report.get("available"):
        raise SystemExit("没有迁移记录，无法回滚")
    n_groups = len(report["groups"])
    print(f"将把 {n_groups} 个对象组、{report['thumbs']} 个缩略图、"
          f"{report['bytes_to_restore'] / 1e9:.2f} GB 解密回明文，")
    print("并把 .vault 改名归档（服务将回到明文模式）。")
    if not args.yes:
        ans = input("确认执行回滚？输入 ROLLBACK 继续: ").strip()
        if ans != "ROLLBACK":
            raise SystemExit("已取消")

    def progress(done, total, label):
        pct = 100 * done // max(total, 1)
        print(f"\r  [{pct:3d}%] {done}/{total} {label}"[:110], end="", flush=True)

    stats = vm.Rollback(root, store).run(progress=progress, keep_vault=args.keep_vault)
    print()
    print(f"回滚完成：对象组 {stats['groups_restored']}、缩略图 "
          f"{stats['thumbs_restored']}、B 库 {'已还原' if stats['db_restored'] else '未变更'}")
    if stats.get("vault_archived_to"):
        print(f".vault 已归档到: {stats['vault_archived_to']}")
    else:
        print(".vault 保留（--keep-vault）")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["preflight", "run", "verify", "status",
                                        "rollback-report", "rollback"])
    ap.add_argument("root", help="库根目录（如 H:\\Sky Mirror\\test）")
    ap.add_argument("--password-stdin", action="store_true",
                    help="从 stdin 读密码（自动化用；终端交互默认 getpass）")
    ap.add_argument("--verify-sample", type=int, default=100, metavar="PCT",
                    help="最终校验抽样比例（默认 100=全量；大库可降到 1~10）")
    ap.add_argument("--verify-recent", type=int, default=0, metavar="N",
                    help="抽样时额外全量校验最近 N 条（默认 100，建议至少 100）")
    ap.add_argument("--prune", action="store_true",
                    help="run 成功后清理迁移账本与明文 B 库备份（观察期结束后用）")
    ap.add_argument("--yes", action="store_true",
                    help="rollback 跳过交互确认（自动化用）")
    ap.add_argument("--keep-vault", action="store_true",
                    help="rollback 后保留 .vault 目录（默认改名归档）")
    ap.add_argument("--force-outside-links", action="store_true",
                    help="库外硬链接不阻塞，只加密库内路径（库外那条仍是明文）")
    args = ap.parse_args()
    if args.command in ("run", "verify") and args.verify_recent == 0 \
            and args.verify_sample < 100:
        args.verify_recent = 100  # 抽样时默认覆盖最近 100 条
    {"preflight": cmd_preflight, "run": cmd_run, "verify": cmd_verify,
     "status": cmd_status, "rollback-report": cmd_rollback_report,
     "rollback": cmd_rollback}[args.command](args)


if __name__ == "__main__":
    main()
