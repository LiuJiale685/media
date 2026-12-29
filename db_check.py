"""库检查 / 修复的固定入口（生产环境排障用）。

约定：所有「一次性」的库结构排查与修补都写进这个文件，不再散落临时脚本。
  - 检查：只读对比「目标库现状」与「open_b_db / open_a_db 生成的规范结构」，列出
    缺表、缺列、列名不符、缺索引、悬空引用，并跑 quick_check。
  - 修复：只做安全的结构变更（重命名老列名、建缺失的表/列/索引），不动任何业务数据；
    行级问题（悬空引用等）只报告，不自动改。

用法：
    python db_check.py                      # 检查 libraries.json 登记的全部库（B 库）
    python db_check.py --fix                # 检查并修复
    python db_check.py H:\\ll               # 指定库目录
    python db_check.py H:\\ll\\media.sqlite # 指定库文件
    python db_check.py --a                  # 同时检查 A 库（index.sqlite）

注意：--fix 会写库，请先停掉媒体服务，避免与正在运行的进程抢锁。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import media_store as ml  # noqa: E402

try:  # 加密保险箱（方案 §2.2）：B 库可能是 SQLCipher，裸 sqlite3 会报 not a database
    from vault import database as vault_db
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover - 未装 vault 依赖时按纯明文库处理
    vault_db = vault_runtime = None


def open_for_check(db_path: Path, kind: str = "B"):
    """按库类型打开用于检查的连接。

    A 库 index.sqlite 在加密库里仍保持明文（方案 §5.8），走裸 sqlite3；
    B 库若是 SQLCipher，必须用 .vault 里的 DbKey 解密——这里复用已解锁的
    runtime store；未解锁且给了密码时现场解锁，否则明确报错而不是
    「file is not a database」。
    """
    db_path = Path(db_path)
    is_enc = vault_db is not None and vault_db.is_vault_db(db_path)
    if not is_enc:
        return sqlite3.connect(db_path), False
    if vault_runtime is None:
        raise RuntimeError(
            "该库是加密库，但当前环境缺少 vault 依赖（pip install -r requirements-vault.txt）")
    root = vault_runtime.root_of(db_path)
    if root is None:
        raise RuntimeError(f"加密库不在任何保险箱内：{db_path}")
    store = vault_runtime.store(root)
    if not store.unlocked:
        pwd = _read_password()
        if pwd is None:
            raise RuntimeError(
                f"保险箱已锁定，无法检查加密库：{root}\n"
                "请加 --password-stdin（或直接在终端运行以交互输入密码）")
        store.unlock(pwd)
    return vault_db.connect(db_path, store.db_key_hex(), timeout=5), True


_pw_cache: bytes | None = None


def _read_password() -> bytes | None:
    """按 vault_migrate 的约定取密码：--password-stdin 或交互 getpass。

    命令行参数不带密码（会进进程列表和 shell 历史）。同一进程内只问一次。
    """
    global _pw_cache
    if _pw_cache is not None:
        return _pw_cache
    if "--password-stdin" in sys.argv:
        _pw_cache = sys.stdin.readline().rstrip("\r\n").encode("utf-8")
        return _pw_cache
    if not sys.stdin.isatty():
        return None
    import getpass
    _pw_cache = getpass.getpass("保险箱解锁密码: ").encode("utf-8")
    return _pw_cache

# 历史列名 → 现约定列名。老库建表早于改名，而建表语句是 CREATE TABLE IF NOT EXISTS，
# 不会修正已存在的表；不重命名就会在查询处报 no such column（如 dup_tag_merges 的 from_sha）。
RENAMES: dict[str, dict[str, str]] = {
    "dup_tag_merges": {"keep_sha256": "keep_sha", "hide_sha256": "from_sha"},
}

# 悬空引用检查：(表, 列, 说明)。这些列都指向 files.sha256，引用不到说明内容已不存在。
DANGLING = [
    ("dup_decisions", "sha256", "处置决定指向的内容不在库内"),
    ("dup_decisions", "keep_sha256", "处置决定里的保留项不在库内"),
    ("dup_tag_merges", "keep_sha", "标签台账的保留项不在库内"),
    ("dup_tag_merges", "from_sha", "标签台账的来源不在库内"),
    ("file_tags", "sha256", "标签指向的内容不在库内"),
    ("visual_sigs", "sha256", "视觉指纹指向的内容不在库内"),
    ("dup_excluded_members", "sha256", "移出成员指向的内容不在库内"),
]


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, dict]:
    cols: dict[str, dict] = {}
    for _cid, col, ctype, notnull, dflt, pk in conn.execute(
            f"PRAGMA table_info({_q(table)})"):
        cols[col] = {"type": ctype or "", "notnull": notnull, "default": dflt, "pk": pk}
    return cols


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _indexes(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")}


def _reference(kind: str) -> tuple[set[str], dict[str, dict[str, dict]], set[str]]:
    """用 open_b_db / open_a_db 在临时目录造一个规范库，作为结构对比基准。"""
    with tempfile.TemporaryDirectory(prefix="dbcheck_ref_") as td:
        ref_path = Path(td) / "ref.sqlite"
        opener = ml.open_a_db if kind == "A" else ml.open_b_db
        conn = opener(ref_path)
        try:
            tables = _tables(conn)
            cols = {t: _columns(conn, t) for t in tables}
            return tables, cols, _indexes(conn)
        finally:
            conn.close()


def check(db_path: Path, kind: str = "B") -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """返回 (结构问题, 数据提示)。前者可被 --fix 自动修，后者只报告。"""
    errors: list[tuple[str, str]] = []
    warns: list[tuple[str, str]] = []
    ref_tables, ref_cols, ref_indexes = _reference(kind)
    conn, _ = open_for_check(Path(db_path), kind)
    try:
        ok = conn.execute("PRAGMA quick_check").fetchone()
        if not ok or ok[0] != "ok":
            errors.append(("数据库完整性", f"quick_check: {ok[0] if ok else '无返回'}"))

        tables = _tables(conn)
        for t in sorted(ref_tables - tables):
            errors.append(("缺表", t))
        for t in sorted(tables & ref_tables):
            have = _columns(conn, t)
            renamed_old: set[str] = set()
            renamed_new: set[str] = set()
            for old, new in RENAMES.get(t, {}).items():
                if old in have and new not in have:
                    errors.append(("列名不符", f"{t}.{old} 应为 {new}"))
                    renamed_old.add(old)
                    renamed_new.add(new)
            for col in ref_cols[t]:
                if col not in have and col not in renamed_new:
                    errors.append(("缺列", f"{t}.{col}"))
            for col in sorted(set(have) - set(ref_cols[t]) - renamed_old):
                warns.append(("多余列", f"{t}.{col}（代码不再使用，不影响运行）"))

        have_idx = _indexes(conn)
        for ix in sorted(ref_indexes - have_idx):
            errors.append(("缺索引", ix))

        if "files" in tables:
            for table, col, desc in DANGLING:
                if table not in tables or col not in _columns(conn, table):
                    continue
                n = conn.execute(
                    f"SELECT COUNT(*) FROM {_q(table)} WHERE {_q(col)} IS NOT NULL "
                    f"AND {_q(col)} != '' AND {_q(col)} NOT IN "
                    f"(SELECT sha256 FROM files WHERE sha256 IS NOT NULL)").fetchone()[0]
                if n:
                    warns.append(("悬空引用", f"{table}.{col} {n} 行：{desc}"))
        if "dup_ignored_groups" in tables:
            bad = 0
            for (shas,) in conn.execute("SELECT shas FROM dup_ignored_groups"):
                text = (shas or "").strip()
                if not text:
                    continue
                # 历史数据可能是 JSON 数组，现行 media_service 写入的是逗号分隔串
                if text.startswith("["):
                    try:
                        items = json.loads(text)
                    except (ValueError, TypeError):
                        bad += 1
                        continue
                else:
                    items = [s.strip() for s in text.split(",") if s.strip()]
                if not items:
                    continue
                marks = ",".join("?" * len(items))
                hit = conn.execute(
                    f"SELECT COUNT(*) FROM files WHERE sha256 IN ({marks})",
                    list(items)).fetchone()[0]
                if hit == 0:
                    bad += 1
            if bad:
                warns.append(("悬空引用", f"dup_ignored_groups {bad} 组：忽略的组成员都不在库内"))
    finally:
        conn.close()
    return errors, warns


def fix(db_path: Path, kind: str = "B") -> list[str]:
    """只做安全的结构修复：重命名老列名 → 交给 open_b_db/open_a_db 补表/补列/补索引。"""
    applied: list[str] = []
    conn, _ = open_for_check(Path(db_path), kind)
    try:
        for table, mapping in RENAMES.items():
            if table not in _tables(conn):
                continue
            for old, new in mapping.items():
                have = _columns(conn, table)
                if old in have and new not in have:
                    conn.execute(
                        f"ALTER TABLE {_q(table)} RENAME COLUMN {_q(old)} TO {_q(new)}")
                    applied.append(f"重命名列 {table}.{old} → {new}")
        conn.commit()
        before_tables = _tables(conn)
    finally:
        conn.close()
    opener = ml.open_a_db if kind == "A" else ml.open_b_db
    conn = opener(db_path)  # 规范 DDL 补齐缺表 / 缺列 / 缺索引
    try:
        after_tables = _tables(conn)
    finally:
        conn.close()
    for t in sorted(after_tables - before_tables):
        applied.append(f"建表 {t}")
    return applied


def _resolve_targets(args) -> list[tuple[Path, str]]:
    targets: list[tuple[Path, str]] = []
    if args.paths:
        for p in args.paths:
            path = Path(p)
            if path.suffix in (".sqlite", ".db"):
                targets.append((path, "A" if path.name == ml.DB_NAME else "B"))
            else:
                targets.append((path / ml.MEDIA_DB_NAME, "B"))
                if args.a:
                    targets.append((path / ml.DB_NAME, "A"))
    else:
        for lib in ml.load_libraries()[0]:
            root = ml.library_out_dir(lib)
            targets.append((root / ml.MEDIA_DB_NAME, "B"))
            if args.a:
                targets.append((root / ml.DB_NAME, "A"))
    return targets


def main() -> int:
    ap = argparse.ArgumentParser(description="媒体库结构检查 / 修复")
    ap.add_argument("paths", nargs="*", help="库目录或 sqlite 文件路径，默认读 libraries.json")
    ap.add_argument("--fix", action="store_true", help="执行安全修复（默认只检查）")
    ap.add_argument("--a", action="store_true", help="同时检查 A 库（index.sqlite）")
    ap.add_argument("--password-stdin", action="store_true",
                    help="从 stdin 读保险箱密码（加密库必需；密码不进命令行）")
    args = ap.parse_args()

    remaining = 0
    for db_path, kind in _resolve_targets(args):
        label = f"[{kind}] {db_path}"
        if not db_path.exists():
            print(f"{label}\n  跳过：文件不存在")
            continue
        try:
            errors, warns = check(db_path, kind)
        except Exception as exc:  # 生产库可能被占用 / 权限不足，报出来别中断其它库
            print(f"{label}\n  检查失败：{exc}")
            remaining += 1
            continue
        print(label)
        if args.fix and errors:
            applied = fix(db_path, kind)
            for line in applied:
                print(f"  已修复：{line}")
            if not applied:
                print("  无需结构修复（问题需人工确认）")
            errors, warns = check(db_path, kind)
            if not errors:
                print("  结构检查：通过")
        for kind_name, detail in errors:
            print(f"  [问题] {kind_name}：{detail}")
        for kind_name, detail in warns:
            print(f"  [提示] {kind_name}：{detail}")
        if not errors and not warns:
            print("  通过：结构一致，无悬空引用")
        remaining += len(errors)
    # V-08：只读巡检——加密库内是否存在非豁免明文残留（不自动修）
    if vault_runtime is not None:
        for lib in ml.load_libraries()[0]:
            root = ml.library_out_dir(lib)
            if vault_runtime.root_of(root) is None:
                continue
            try:
                report = vault_migrate_plain_scan(root)
            except Exception as exc:
                print(f"[V-08] {root}\n  巡检失败：{exc}")
                continue
            plain = report.get("plain", [])
            if plain:
                print(f"[V-08] {root}\n  发现 {len(plain)} 个非豁免明文文件（须重新加密）：")
                for rel in plain[:20]:
                    print(f"    {rel}")
                if len(plain) > 20:
                    print(f"    … 其余 {len(plain) - 20} 个")
                print("  处理：停服务后执行 python vault_migrate.py reseal <库根>")
    return 1 if remaining else 0


def vault_migrate_plain_scan(root: Path) -> dict:
    """只读扫描加密库：列出 media/ 下非 PVLT 文件（V-08 巡检用，不自动改）。"""
    from vault.format import looks_like_vault_file
    root = Path(root)
    plain: list[str] = []
    media_dir = root / "media"
    if not media_dir.is_dir():
        return {"plain": plain}
    for p in media_dir.rglob("*"):
        if not p.is_file():
            continue
        if vault_runtime.is_exempt(p):
            continue
        if not looks_like_vault_file(p):
            plain.append(str(p.relative_to(root)).replace("\\", "/"))
    return {"plain": plain}


if __name__ == "__main__":
    sys.exit(main())
