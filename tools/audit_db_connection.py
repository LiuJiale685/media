"""M0 审计基线生成器：现场 grep 连接点 / 长连接 / row_factory，输出归属表。

用法：python tools/audit_db_connection.py [--out docs/db连接归属基线.md]
"""
import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 每类连接点的归属判定：命中文件 → 归属库
OWNER = {
    "contracts_media.py": "契约（冻结，不改）",
    "contracts_dl.py": "契约（冻结，不改）",
    "vault/database.py": "B 库（SQLCipher 工厂）",
    "vault/runtime.py": "B 库（按文件头分流：明文走 sqlite3）",
    "vault_serve.py": "B 库（只读试用服务）",
    "vault_migrate.py": "A 库 / 迁移状态库（CLI 查询，明文）",
    "visual_dedup.py": "B 库",
    "media_store.py": "B 库",
    "media_service.py": "B 库 / 会话",
    "archive.py": "B 库",
    "transfer_media.py": "B 库（源+目标）",
    "export_media.py": "B 库（只读）",
    "compress_archive.py": "B 库",
    "dedup_clean.py": "B 库",
    "migrate_library.py": "B 库",
    "sync_to_media.py": "A 库（只读，明文）",
    "db_check.py": "A/B 库（排障）",
    "vault/migrate.py": "B 库（迁移器）",
}

PATTERNS = [
    ("sqlite3.connect", re.compile(r"sqlite3\.connect\(")),
    ("_connect(", re.compile(r"(?<![\w.])_connect\(")),
    ("connect_db(", re.compile(r"(?<![\w.])connect_db\(")),
    ("open_b_db(", re.compile(r"(?<![\w.])open_b_db\(")),
    ("runtime.open_db(", re.compile(r"runtime\.open_db\(")),
    ("row_factory", re.compile(r"row_factory\s*=")),
]


def scan():
    files = sorted(list(ROOT.glob("*.py")) + list(ROOT.glob("vault/*.py"))
                   + list(ROOT.glob("tests/*.py")))
    rows = []
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("tests/") or rel == "tools/audit_db_connection.py":
            continue
        try:
            lines = path.read_text("utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            for label, pat in PATTERNS:
                if pat.search(line):
                    rows.append((rel, i, label, stripped[:110]))
    return rows


def render(rows):
    owners = sorted({OWNER[r[0]] for r in rows if r[0] in OWNER} |
                    {OWNER.get(r[0], "未归属（需人工确认）") for r in rows})
    lines = ["# 数据库连接点归属基线（M0）", "",
             "由 `python tools/audit_db_connection.py` 现场生成，不要手改。",
             "里程碑 M0 的出口判据是「每一处连接都标注归属库」，",
             "本表即该判据的落地物：`sqlite3.connect` 只允许出现在 B 库链路，",
             "其余一律经 `media_store.open_b_db` 或 `vault.runtime.open_db`。", "",
             "## 统计", ""]
    for label, _ in PATTERNS:
        n = sum(1 for r in rows if r[2] == label)
        lines.append(f"- `{label}`：{n} 处")
    lines += ["", "## 归属概览", ""]
    for owner in owners:
        n = sum(1 for r in rows if OWNER.get(r[0], "未归属（需人工确认）") == owner)
        lines.append(f"- {owner}：{n} 处")
    lines += ["", "## 明细", "", "| 文件 | 行 | 类型 | 归属 | 代码 |",
              "| --- | --- | --- | --- | --- |"]
    for rel, i, label, code in rows:
        owner = OWNER.get(rel, "未归属（需人工确认）")
        safe = code.replace("|", "\\|")
        lines.append(f"| `{rel}` | {i} | `{label}` | {owner} | `{safe}` |")
    lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/db连接归属基线.md")
    args = ap.parse_args()
    rows = scan()
    text = render(rows)
    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, "utf-8")
    unknown = [r for r in rows if r[0] not in OWNER]
    print(f"共 {len(rows)} 处连接点，未归属 {len(unknown)} 处 → {out}")
    for r in unknown:
        print(f"  未归属: {r[0]}:{r[1]} {r[2]} {r[3]}")
    return 1 if unknown else 0


if __name__ == "__main__":
    raise SystemExit(main())
