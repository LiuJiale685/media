"""媒体库加密保险箱迁移 CLI（方案 §6 Runbook 的执行入口）。

用法（密码一律走终端无回显 / stdin，绝不进命令行参数与日志）：

    python vault_migrate.py preflight <库根>            # 只体检不改数据
    python vault_migrate.py run <库根>                   # 建保险箱并迁移（可断点续跑）
    python vault_migrate.py verify <库根>                # 解密校验（默认全量）
    python vault_migrate.py status <库根>                # 查看 vault.state 与迁移进度
    python vault_migrate.py rollback-report <库根>       # 可反向解密的 COMMITTED 清单
    python vault_migrate.py rollback <库根>              # 反向解密回明文（不可逆，需二次确认）
    python vault_migrate.py passwd <库根>                # 修改保险箱密码（V-27 A 档，不重加密）
    python vault_migrate.py reseal <库根>                # 巡检并重新加密库内非豁免明文文件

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
from vault import runtime as vm_runtime
from vault.encrypted_io import EncryptedFileReader
from vault.policy import check_vault_password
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
        err = check_vault_password(pw)
        if err:
            raise SystemExit(f"错误: {err}")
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
    print("回滚口径: COMMITTED 清单见 .vault/migration/migration.sqlite（SQLCipher 加密）；"
          "B 库兜底快照在 .vault/migration/backup/media.sqlite.bak.enc（加密）")
    print("回滚执行: python vault_migrate.py rollback <库根>")

    if args.prune:
        _prune_migration_files(mig, stats)


def _prune_migration_files(mig: "vm.Migration", stats: dict) -> None:
    """观察期结束后的清理：删迁移残留（方案 §6 第 12 步，V-05 抽到公共函数）。

    只删「已确认成功」的东西：没有 vault.state=READY 或存在未提交组时一律拒绝。
    明文 B 库备份是最后一道数据兜底，删掉前必须确认它已被别处覆盖。
    """
    try:
        result = vm.prune_migration_artifacts(mig.store)
    except vm.MigrationError as exc:
        raise SystemExit(f"错误: {exc}")
    for p in result["removed"]:
        print(f"已删除明文遗留: {p}")
    if result["kept_enc_snapshot"]:
        print("保留加密 B 库快照 backup/media.sqlite.bak.enc（观察窗兜底）")
    print(f"迁移账本（SQLCipher 加密）保留在 {mig.mig_db}；"
          f"确认不再回滚后可手工删除整个 {mig.mig_dir}")


def cmd_verify(args) -> None:
    root = Path(args.root)
    store = _open_unlocked(root, args)
    mig = vm.Migration(root, store)
    conn = vm._connect_ledger(mig.mig_db, store.mig_key_hex())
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
        enc = not vm._ledger_is_plain(mig)
        print(f"  迁移账本: {'SQLCipher 加密' if enc else '明文（旧版）'}")
        if enc:
            if store.exists:
                print("  （加密账本明细需先解锁查看：vault_migrate.py rollback-report）")
            return
        conn = vm._connect_ledger(mig, None)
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
    root = Path(args.root)
    store = VaultStore(root)
    if store.exists and not args.password_stdin and sys.stdin.isatty():
        store.unlock(_read_password(args))
    report = vm.rollback_report(root, store if store.unlocked else None)
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))


def cmd_rollback(args) -> None:
    root = Path(args.root)
    store = _open_unlocked(root, args)
    report = vm.rollback_report(root, store)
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
    if stats.get("stripped"):
        print("已剥离明文遗留: " + "、".join(stats["stripped"]))
    if stats.get("kept"):
        print("已保留（密文）: " + "、".join(stats["kept"]))
    if stats.get("vault_archived_to"):
        print(f".vault 已归档到: {stats['vault_archived_to']}")
    else:
        print(".vault 保留（--keep-vault）")


def cmd_passwd(args) -> None:
    """V-27 A 档：修改保险箱密码（只重写 vault.header，不重加密媒体）。

    旧口令不校验强度；新口令走 check_vault_password 并二次确认（交互模式）。
    """
    root = Path(args.root)
    store = VaultStore(root)
    if not store.exists:
        raise SystemExit(f"错误: {root} 下没有 .vault/vault.header。")
    old = _read_password(args)
    if args.password_stdin:
        new = sys.stdin.readline().rstrip("\r\n").encode("utf-8")
    else:
        new = getpass.getpass("新保险箱密码: ").encode("utf-8")
    err = check_vault_password(new)
    if err:
        raise SystemExit(f"错误: {err}")
    if not args.password_stdin:
        confirm = getpass.getpass("再输一遍新密码: ").encode("utf-8")
        if new != confirm:
            raise SystemExit("错误: 两次输入不一致")
    try:
        store.change_password(old, new)
    except Exception as exc:
        raise SystemExit(f"错误: {exc}")
    print("密码已修改（A 档：只重写 vault.header，媒体与 B 库未变动）。")
    print("请用新的 .vault/vault.header 替换所有异地备份的旧 header；"
          "旧 header 配旧密码仍可解开该库。")


def cmd_reseal(args) -> None:
    """V-08：巡检加密库内非豁免明文文件并重新加密（停服务后执行）。"""
    root = Path(args.root)
    dry_run = getattr(args, "dry_run", False)
    store = None if dry_run else _open_unlocked(root, args)
    from vault.format import looks_like_vault_file
    media_dir = root / "media"
    targets: list[Path] = []
    if media_dir.is_dir():
        for p in media_dir.rglob("*"):
            if p.is_file() and not vm_runtime.is_exempt(p) and not looks_like_vault_file(p):
                targets.append(p)
    if not targets:
        print("巡检通过：加密库内无明文残留")
        return
    if dry_run:
        print(f"巡检发现 {len(targets)} 个非豁免明文文件（--dry-run，仅列出）：")
        for p in targets:
            print(f"  {p}")
        return
    print(f"发现 {len(targets)} 个非豁免明文文件，开始重新加密…")
    done = 0
    for p in targets:
        try:
            vm_runtime.seal_inplace(p, store)
            done += 1
        except Exception as exc:
            print(f"  失败 {p}: {exc}")
    print(f"重新加密完成：{done}/{len(targets)}")
    if done != len(targets):
        raise SystemExit(1)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["preflight", "run", "verify", "status",
                                        "rollback-report", "rollback", "reseal",
                                        "passwd"])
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
    ap.add_argument("--dry-run", action="store_true",
                    help="reseal 只列出非豁免明文文件，不改数据")
    args = ap.parse_args()
    if args.command in ("run", "verify") and args.verify_recent == 0 \
            and args.verify_sample < 100:
        args.verify_recent = 100  # 抽样时默认覆盖最近 100 条
    {"preflight": cmd_preflight, "run": cmd_run, "verify": cmd_verify,
     "status": cmd_status, "rollback-report": cmd_rollback_report,
     "rollback": cmd_rollback, "reseal": cmd_reseal,
     "passwd": cmd_passwd}[args.command](args)


if __name__ == "__main__":
    main()
