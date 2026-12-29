"""冷归档与还原核心模块（第二批实现，方案见 docs/plans/冷归档与还原方案.md）。

本文件按任务增量充实，当前包含：
  - 归档密码管理（方案 4.2 节）：
    * 密码存 libraries.json（本地明文，媒体端独占；方案 §10.2 #3），系统不做任何找回；
    * 首次设置必须通过风险确认（RISK_NOTICE），确认「已离线记录」；
    * 修改已有密码需校验旧密码；修改只影响之后新打的包，旧包密码不变；
    * 未设置密码时禁止启动归档（require_archive_password）；
    * 账本备份导出用 redact_config_for_backup 剔除明文密码。
  - 打包器（方案第四、4.3 节）：
    * find_bz_exe 探测 Bandizip 命令行工具；
    * plan_archives：月份分桶 + 3.9GB 滚动切包 + sha256 去重；
    * pack_archive：manifest 固定为包内第一个成员，Bandizip zipx(AES-256) +
      成员 stored，bz t 校验 + manifest 回读核对 + .sha256 侧车。

Bandizip 实测结论（bz 7.46，2026-12-07 验证）：
    - zip + -p: 默认是 ZipCrypto（弱加密），必须 -fmt:zipx 才是 AES-256
      （成员 compress_type=99 + extra 0x9901），.zip 扩展名不影响；
    - a 命令可向加密包追加成员（保持 AES）；
    - x 命令支持按成员解出（不解整包）；l 列成员（表格输出）；
    - -l:0 为 store（媒体已压缩，不二次压缩）。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import thumbs  # 缩略图兜底：归档门禁与还原后补图（docs/plans/缩略图兜底方案.md）
from contracts_media import DB_NAME, MEDIA_DB_NAME  # A/B 库文件名（纯契约，无 Telegram 依赖）

try:  # 保险箱（方案 §5.5）：bz.exe 只认路径，归档前必须解密到受控临时目录
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover
    vault_runtime = None

ARCHIVE_PASSWORD_KEY = "archive_password"
THUMB_POLICY_KEY = "archive_no_thumb_policy"  # warn（默认）/ block，见缩略图兜底方案
PASSWORD_MIN_LEN = 6

# 单包体积上限：3.9GB，贴百度网盘非会员单文件 4GB 上限（方案已确认值）
DEFAULT_MAX_ARCHIVE_BYTES = 3_900_000_000
# bz a 分批追加的批大小（Windows 命令行长度上限 32K，留足余量）
PACK_BATCH_FILES = 80

RISK_NOTICE = (
    "归档包使用 AES 加密，密码只存在本机 libraries.json，系统无法找回。"
    "一旦丢失，云端归档包将永久无法解密。"
    "请在继续之前，把密码记录到密码管理器或纸质备份等离线位置。"
)


class ArchiveError(RuntimeError):
    """归档/还原流程错误（含密码校验失败）。"""


def get_archive_password(cfg: dict) -> str | None:
    """读取归档密码；未设置（或缺字段/空串）返回 None。"""
    value = cfg.get(ARCHIVE_PASSWORD_KEY)
    return value if isinstance(value, str) and value else None


def set_archive_password(cfg: dict, password: str, *,
                         old_password: str | None = None,
                         confirm_risk: bool = False) -> str:
    """设置或修改归档密码（只改内存中的 cfg，落盘由调用方 save_config）。

    - 首次设置：必须 confirm_risk=True（前端/CLI 先展示 RISK_NOTICE 让用户确认）
    - 修改已有密码：必须提供 old_password 且匹配
    返回最终密码；失败抛 ArchiveError。
    """
    if not isinstance(password, str) or len(password) < PASSWORD_MIN_LEN:
        raise ArchiveError(f"密码至少 {PASSWORD_MIN_LEN} 个字符，且不能为空。")
    current = get_archive_password(cfg)
    if current is None:
        if not confirm_risk:
            raise ArchiveError(RISK_NOTICE)
    else:
        if old_password is None:
            raise ArchiveError("已设置过归档密码，修改需要提供原密码（注意：只影响之后新打的包）。")
        if old_password != current:
            raise ArchiveError("原密码不正确。")
    cfg[ARCHIVE_PASSWORD_KEY] = password
    return password


def require_archive_password(cfg: dict) -> str:
    """归档入口统一调用：未设置密码即抛错（禁止启动归档）。"""
    password = get_archive_password(cfg)
    if password is None:
        raise ArchiveError(
            "尚未设置归档密码。归档包使用 AES 加密，密码丢失云端包永久无法解密，"
            "请先设置密码（Web 设置入口或: python media_service.py --set-archive-password），"
            "并务必离线记录。")
    return password


def redact_config_for_backup(cfg: dict) -> dict:
    """账本备份场景的 config 视图：剔除明文归档密码（其余字段原样）。"""
    out = dict(cfg)
    out.pop(ARCHIVE_PASSWORD_KEY, None)
    return out


# --------------------------------------------------------------------------- #
# 打包器（方案第四节）
# --------------------------------------------------------------------------- #

def find_bz_exe() -> Path | None:
    """探测 Bandizip 命令行工具 bz.exe。

    优先级：BZ_EXE 环境变量 > PATH > 常见安装路径。
    找不到返回 None（调用方禁用归档入口并提示安装路径）。
    """
    env = os.environ.get("BZ_EXE")
    if env:
        p = Path(env)
        return p if p.is_file() else None
    found = shutil.which("bz")
    if found:
        return Path(found)
    roots = [os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
             os.environ.get("ProgramW6432"),
             "C:/Program Files", "C:/Program Files (x86)",
             "D:/Program Files", "D:/Program Files (x86)",
             os.environ.get("LOCALAPPDATA")]
    candidates: list[Path] = []
    for root in roots:
        if not root:
            continue
        base = Path(root)
        candidates += [base / "Bandizip" / "bz.exe",
                       base / "Programs" / "Bandizip" / "bz.exe"]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def plan_archives(entries: list[dict],
                  max_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES, *,
                  now: datetime | None = None,
                  existing_ids=None) -> list[dict]:
    """把内容条目规划为归档包（方案 4.1 分桶与切包规则）。

    输入 entries：每条为一条消息文件（可以含同 sha256 的重复内容，会合并去重）：
      {sha256, member_path, restore_paths, msg_ids, size, month}
      - member_path  库相对路径（media/YYYY/MM/xxx），作为包内成员路径
      - restore_paths 同内容硬链接的全部库相对路径（含 member_path）
      - month        'YYYY-MM'（消息日期月份桶）
    输出 plans：[{archive_id, name, month, entries, total_size, oversized}]，
    同月超限滚动切包；单文件自身超限时独立成包并标记 oversized。

    包名 archive_{month}_{YYYYMMDD}_{seq:03d}.zip：同日同月再归档不会撞名。
    existing_ids 传入账本/暂存区里已存在的 archive_id，同日同月的序号接着往后数。
    """
    # 1) 按 sha256 去重合并（同内容只进包一份，restore_paths/msg_ids 取并集）
    merged: dict[str, dict] = {}
    for e in entries:
        key = e["sha256"]
        if key in merged:
            m = merged[key]
            paths = list(dict.fromkeys(m["restore_paths"] + list(e["restore_paths"])))
            ids = list(dict.fromkeys(m["msg_ids"] + list(e["msg_ids"])))
            m["restore_paths"], m["msg_ids"] = paths, ids
            if e["member_path"] not in paths:
                m["member_path"] = e["member_path"]
                m["restore_paths"] = list(dict.fromkeys([e["member_path"]] + paths))
        else:
            merged[key] = {
                "sha256": e["sha256"],
                "member_path": e["member_path"],
                "restore_paths": list(dict.fromkeys(
                    list(e["restore_paths"]) or [e["member_path"]])),
                "msg_ids": list(e["msg_ids"]),
                "size": int(e.get("size") or 0),
                "month": e["month"],
            }

    # 2) 按月份分桶
    by_month: dict[str, list[dict]] = {}
    for e in merged.values():
        by_month.setdefault(e["month"], []).append(e)

    # 3) 月内按 3.9GB 滚动切包（包名带归档日期，同日同月续号避免撞名）
    day = (now or datetime.now()).strftime("%Y%m%d")
    used = set(existing_ids or ())

    def _next_free(prefix: str, seq: int) -> int:
        while f"{prefix}{seq:03d}" in used:
            seq += 1
        return seq

    plans: list[dict] = []
    for month in sorted(by_month):
        bucket = sorted(by_month[month], key=lambda x: x["member_path"])
        prefix = f"{month}_{day}_"
        seq, cur, cur_bytes = 1, [], 0
        for e in bucket:
            if cur and cur_bytes + e["size"] > max_bytes:
                seq = _next_free(prefix, seq)
                plans.append(_finish_plan(month, day, seq, cur, max_bytes))
                seq, cur, cur_bytes = seq + 1, [], 0
            cur.append(e)
            cur_bytes += e["size"]
        if cur:
            seq = _next_free(prefix, seq)
            plans.append(_finish_plan(month, day, seq, cur, max_bytes))
    return plans


def _finish_plan(month: str, day: str, seq: int, entries: list[dict],
                 max_bytes: int) -> dict:
    archive_id = f"{month}_{day}_{seq:03d}"
    total = sum(e["size"] for e in entries)
    return {
        "archive_id": archive_id,
        "name": f"archive_{archive_id}.zip",
        "month": month,
        "entries": entries,
        "total_size": total,
        "oversized": total > max_bytes,  # 单文件自身超限，独立成包
    }


def build_manifest(plan: dict) -> dict:
    """包内 manifest.json（方案 4.3）：自描述，DB 丢失也可凭它离线重建索引。"""
    return {
        "format_version": 1,
        "archive_id": plan["archive_id"],
        "month": plan["month"],
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "entries": [
            {
                "sha256": e["sha256"],
                "member_path": e["member_path"],
                "restore_paths": e["restore_paths"],
                "msg_ids": e["msg_ids"],
                "size": e["size"],
            }
            for e in plan["entries"]
        ],
    }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _run_bz(args: list, cwd: Path) -> None:
    proc = subprocess.run(
        [str(a) for a in args], cwd=str(cwd), capture_output=True,
        text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise ArchiveError(
            f"Bandizip 命令失败（返回码 {proc.returncode}）: "
            f"{' '.join(str(a) for a in args[1:4])}…\n"
            f"{(proc.stdout or '')[-500:]}{(proc.stderr or '')[-300:]}")


def _base_bz_args(command: str, bz_exe: Path, zip_path: Path, password: str) -> list:
    # zipx = zip 容器 + AES-256（见模块头实测记录）；-l:0 = stored 不二次压缩
    # 顺序按 bz 用法：bz <command> [<switches>...] <archive> [<files>...]
    return [bz_exe, command, "-y", "-fmt:zipx", "-l:0", f"-p:{password}", zip_path]


def pack_archive(bz_exe: Path, plan: dict, library_root: Path,
                 staging_dir: Path, password: str, *, emit=None) -> dict:
    """把一个 plan 打成 staging 里的加密 zip + .sha256 侧车（方案四、六节）。

    流程：manifest 临时落盘 → bz c（manifest 为包内第一个成员）→ 分批 bz a
    追加媒体成员（成员名=库相对路径）→ bz t 完整性校验 → 解出 manifest 回读
    核对 → 写 .sha256 侧车。staging 里已存在同名包时拒绝（窗口期保护，不覆盖）。
    返回 {archive_id, name, zip_path, sha256, size, file_count, manifest}。
    """
    library_root = Path(library_root).resolve()
    staging_dir = Path(staging_dir).resolve()
    staging_dir.mkdir(parents=True, exist_ok=True)
    zip_path = staging_dir / plan["name"]
    if zip_path.exists():
        raise ArchiveError(
            f"staging 已存在同名包 {zip_path.name}——可能是尚未确认上传的包，"
            "禁止覆盖；请先确认其上传状态或手动处理后重试。")
    for e in plan["entries"]:
        if not (library_root / e["member_path"]).is_file():
            raise ArchiveError(f"待归档文件缺失: {e['member_path']}")

    manifest = build_manifest(plan)

    def _emit(name, payload=None):
        if emit:
            emit(name, payload or {})

    _emit("pack_start", {"archive_id": plan["archive_id"],
                         "files": len(plan["entries"]), "bytes": plan["total_size"]})
    # 方案 §5.5：bz.exe 只接受路径，加密库必须先把待归档成员解密到受控临时目录，
    # 打包结束后临时目录随 TemporaryDirectory 一并删除（不长期落明文）。
    vaulted = vault_runtime is not None and vault_runtime.is_vaulted(library_root)
    # V-13：临时目录放在库内 .tmp/（豁免目录、与 archives 同卷），不再落系统 %TEMP%
    tmp_root = library_root / ".tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tg_archive_", dir=str(tmp_root)) as td:
        pack_root = library_root
        if vaulted:
            pack_root = Path(td) / "plain"
            for e in plan["entries"]:
                src = library_root / e["member_path"]
                if not vault_runtime.is_vault_file(src):
                    continue
                dst = pack_root / e["member_path"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                vault_runtime.copy_plain_to(src, dst)
        manifest_file = Path(td) / "manifest.json"
        manifest_file.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1), "utf-8")
        _run_bz(_base_bz_args("c", bz_exe, zip_path, password) + ["manifest.json"],
                Path(td))
        for i in range(0, len(plan["entries"]), PACK_BATCH_FILES):
            batch = plan["entries"][i:i + PACK_BATCH_FILES]
            _run_bz(_base_bz_args("a", bz_exe, zip_path, password)
                    + [e["member_path"] for e in batch], pack_root)
            _emit("pack_progress", {"done": min(i + len(batch), len(plan["entries"])),
                                    "total": len(plan["entries"])})

    _run_bz([bz_exe, "t", "-y", f"-p:{password}", zip_path], staging_dir)

    # 回读核对：从包里解出 manifest，与打包前生成的内容逐字比对
    with tempfile.TemporaryDirectory(prefix="tg_verify_", dir=str(tmp_root)) as td:
        _run_bz([bz_exe, "x", "-y", "-aoa", f"-p:{password}",
                 f"-o:{td}", zip_path, "manifest.json"], Path(td))
        readback = json.loads((Path(td) / "manifest.json").read_text("utf-8"))
        if readback != manifest:
            raise ArchiveError(
                f"包 {zip_path.name} 的 manifest 回读核对失败，包不可信，已弃用。")

    digest = sha256_file(zip_path)
    sidecar = zip_path.with_name(zip_path.name + ".sha256")
    sidecar.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
    _emit("pack_done", {"archive_id": plan["archive_id"], "sha256": digest,
                        "size": zip_path.stat().st_size})
    return {
        "archive_id": plan["archive_id"],
        "name": plan["name"],
        "zip_path": str(zip_path),
        "sha256": digest,
        "size": zip_path.stat().st_size,
        "file_count": len(plan["entries"]),
        "manifest": manifest,
    }


# --------------------------------------------------------------------------- #
# 归档执行流程（方案第六节）：选择 → 打包 → 先记账后删文件 → staging 待上传
# --------------------------------------------------------------------------- #

ARCHIVES_DIR_NAME = "archives"    # staging：待上传的归档包 + .sha256 校验文件
RESTORE_DIR_NAME = "restore"      # 用户从网盘下载的包放这里，兼作还原缓存
ARCHIVE_STAGING = "staging"
ARCHIVE_UPLOADED = "uploaded"
COLD_STATES = ("cold",)           # 与下载端判重跳过逻辑共用语义


def _month_cutoff(months: int, now: datetime | None = None) -> str:
    """「早于 N 个月」的日期分界（返回 'YYYY-MM-01'，date < 该值即入选）。"""
    now = now or datetime.now()
    if months <= 0:
        return f"{now.year:04d}-{now.month:02d}-32"  # 永远为真：归档所有 local 文件
    year, month = now.year, now.month - months
    while month <= 0:
        month += 12
        year -= 1
    return f"{year:04d}-{month:02d}-01"


def _chunks(seq: list, size: int):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def select_archive_candidates(conn: sqlite3.Connection, months: int, *,
                              now: datetime | None = None,
                              tags: list[str] | None = None) -> list[dict]:
    """选择器（方案六节）：state=local，按 grouped_id 整组扩充（相册原子性兜底），
    同 sha256 的所有 local 行一并纳入。

    两种模式：
    - 默认（tags 为空）：date 早于 N 个月；
    - 标签模式（tags 非空）：命中任一标签即入选（OR），**忽略时间条件**。
      标签从 file_tags(sha256, tag) 解析，按内容生效。

    返回 plan_archives 的输入条目列表；同 sha 已有非 local 行的内容跳过
    （不变式：同 sha256 的所有行必须同 state 同 archive_id）。
    注意：查询列序固定（path, sha256, size, msg_id, grouped_id, date），
    不依赖调用方设置 row_factory。
    """
    cutoff = _month_cutoff(months, now)
    tags = [t.strip() for t in (tags or []) if t and t.strip()]
    if tags:
        marks = ",".join("?" * len(tags))
        base_where = ("state='local' AND sha256 IN "
                      f"(SELECT sha256 FROM file_tags WHERE tag IN ({marks}))")
        base_params = list(tags)
    else:
        base_where = "state='local' AND date < ?"
        base_params = [cutoff]
    rows = conn.execute(
        f"SELECT path, sha256, size, msg_id, grouped_id, date FROM files "
        f"WHERE {base_where}", base_params).fetchall()
    if not rows:
        return []
    by_path = {r[0]: r for r in rows}

    gids = sorted({r[4] for r in rows if r[4]})
    for batch in _chunks(gids, 500):
        marks = ",".join("?" * len(batch))
        for r in conn.execute(
                f"SELECT path, sha256, size, msg_id, grouped_id, date FROM files "
                f"WHERE state='local' AND grouped_id IN ({marks})", batch).fetchall():
            by_path.setdefault(r[0], r)

    shas = sorted({r[1] for r in by_path.values()})
    if not shas:
        return []
    # 已有非 local 行的内容跳过，避免破坏「同 sha 同 state」不变式
    active: set[str] = set()
    for batch in _chunks(shas, 500):
        marks = ",".join("?" * len(batch))
        cold = {r[0] for r in conn.execute(
            f"SELECT DISTINCT sha256 FROM files WHERE state != 'local' "
            f"AND sha256 IN ({marks})", batch)}
        active.update(s for s in batch if s not in cold)
    if not active:
        return []

    # 同 sha 的全部 local 行（含窗口外、组外）都要进处理集：一并置 cold
    grouped: dict[str, list] = {}
    for batch in _chunks(sorted(active), 500):
        marks = ",".join("?" * len(batch))
        for r in conn.execute(
                f"SELECT path, sha256, size, msg_id, date FROM files "
                f"WHERE state='local' AND sha256 IN ({marks})", batch).fetchall():
            grouped.setdefault(r[1], []).append(r)

    entries = []
    for sha, rs in grouped.items():
        head = min(rs, key=lambda r: (r[4] or "", r[3] or 0))
        month = (head[4] or "")[:7]
        if len(month) != 7 or "-" not in month:
            month = "unknown"
        entries.append({
            "sha256": sha,
            "member_path": head[0],
            "restore_paths": sorted(r[0] for r in rs),
            "msg_ids": sorted(r[3] or 0 for r in rs),
            "size": int(head[2] or 0),
            "month": month,
        })
    return entries


def mark_archived(conn: sqlite3.Connection, plan: dict, packed: dict) -> None:
    """先记账后删文件（方案六节/十一节）：单事务写入 archives 行 + files 置 cold。

    同 sha256 的所有 path 行（plan.entries 的 restore_paths）统一置
    state='cold'、archive_id，维持不变式。失败抛 ArchiveError，不删任何文件。
    """
    now = datetime.now().isoformat(timespec="seconds")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR REPLACE INTO archives "
            "(id, name, month, size, sha256, file_count, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (plan["archive_id"], plan["name"], plan["month"],
             packed["size"], packed["sha256"], packed["file_count"],
             ARCHIVE_STAGING, now))
        for e in plan["entries"]:
            marks = ",".join("?" * len(e["restore_paths"]))
            conn.execute(
                f"UPDATE files SET state='cold', archive_id=? "
                f"WHERE path IN ({marks}) AND state='local'",
                [plan["archive_id"], *e["restore_paths"]])
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        raise ArchiveError(f"归档记账事务失败（未删除任何文件）：{exc}") from exc


def delete_local_files(library_root: Path, plan: dict) -> dict:
    """删除已记账的本地原文件（硬链接的所有 path；.thumbs 永久保留不动）。"""
    removed, kept = 0, 0
    months: set[str] = set()
    for e in plan["entries"]:
        months.add(e["month"])
        for rel in e["restore_paths"]:
            target = library_root / rel
            try:
                target.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                kept += 1  # 文件被占用等：记账已是 cold，残留不影响正确性
                _log_warning(f"无法删除 {rel}: {exc}")
    # 清理空月份目录（media/YYYY/MM 及其父 media/YYYY）
    for month in months:
        if month == "unknown" or "-" not in month:
            continue
        parts = month.split("-")
        if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        for d in (library_root / "media" / parts[0] / parts[1],
                  library_root / "media" / parts[0]):
            try:
                d.rmdir()  # 只有空目录才成功，失败静默
            except OSError:
                pass
    return {"removed": removed, "kept": kept}


def _log_warning(msg: str) -> None:
    print(f"[archive] 警告: {msg}", flush=True)


def _existing_archive_ids(conn: sqlite3.Connection,
                          staging_dir: Path) -> set[str]:
    """账本 + staging 里已占用的 archive_id（用于新包续号，避免同名覆盖）。"""
    ids: set[str] = set()
    for (aid,) in conn.execute("SELECT id FROM archives"):
        ids.add(aid)
    try:
        for p in Path(staging_dir).glob("archive_*.zip"):
            ids.add(p.stem[len("archive_"):])
    except OSError:
        pass
    return ids


def run_archive(library_root: Path, conn: sqlite3.Connection, cfg: dict,
                bz_exe: Path, *, months: int,
                max_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
                tags: list[str] | None = None,
                thumb_l1=None, thumb_policy: str | None = None,
                emit=None, now: datetime | None = None) -> dict:
    """归档执行流程（方案六节）：选择 → **缩略图门禁** → 打包 → 先记账后删 → staging。

    选择支持两种模式：默认按「早于 N 个月」；传 tags 时改为「命中任一标签」（忽略时间）。

    门禁（缩略图兜底方案 H3）：打包前逐个确认有缩略图，没图的先试 L1（thumb_l1
    回调，由调用方注入引擎）再试 L2（本地抽帧）。仍失败按 thumb_policy 处理——
    默认 warn：照常归档并记账（用户接受无图）；block：把该内容留在本地下次再试。
    必须在删本地文件之前做：删了之后想补图就只能下回整个加密包。

    前置：调用方负责与下载任务互斥（锁库）；conn 为该库的 sqlite 连接。
    """
    password = require_archive_password(cfg)
    cutoff = _month_cutoff(months, now)
    tags = [t.strip() for t in (tags or []) if t and t.strip()]
    entries = select_archive_candidates(conn, months, now=now, tags=tags)

    def _emit(name, payload=None):
        if emit:
            emit(name, payload or {})

    if not entries:
        _emit("archive_done", {"packages": [], "cutoff": cutoff, "tags": tags,
                               "candidates": 0,
                               "message": "没有符合归档条件的文件"})
        return {"cutoff": cutoff, "tags": tags, "candidates": 0, "packages": [],
                "removed_files": 0, "archived_bytes": 0, "thumbs": None}

    policy = (thumb_policy or cfg.get(THUMB_POLICY_KEY)
              or thumbs.POLICY_WARN)
    if policy not in (thumbs.POLICY_WARN, thumbs.POLICY_BLOCK):
        policy = thumbs.POLICY_WARN
    entries, thumb_report = thumbs.ensure_thumbs(
        library_root, conn, entries, l1=thumb_l1, policy=policy, cfg=cfg,
        emit=lambda name, payload: _emit(name, payload))
    if not entries:
        _emit("archive_done", {"packages": [], "cutoff": cutoff,
                               "candidates": 0, "thumbs": thumb_report,
                               "message": "所有候选都因缺缩略图被跳过（策略 block）"})
        return {"cutoff": cutoff, "candidates": 0, "packages": [],
                "removed_files": 0, "archived_bytes": 0, "thumbs": thumb_report}

    plans = plan_archives(entries, max_bytes, now=now,
                          existing_ids=_existing_archive_ids(conn, library_root / ARCHIVES_DIR_NAME))
    staging_dir = library_root / ARCHIVES_DIR_NAME
    _emit("archive_start", {"cutoff": cutoff, "candidates": len(entries),
                            "packages": len(plans),
                            "bytes": sum(p["total_size"] for p in plans)})
    results = []
    removed_files = 0
    for plan in plans:
        packed = pack_archive(bz_exe, plan, library_root, staging_dir,
                              password, emit=_emit)
        mark_archived(conn, plan, packed)     # 先记账（state=cold）……
        removal = delete_local_files(library_root, plan)  # ……后删文件
        removed_files += removal["removed"]
        results.append({
            "archive_id": plan["archive_id"], "name": plan["name"],
            "month": plan["month"], "size": packed["size"],
            "sha256": packed["sha256"], "file_count": packed["file_count"],
            "restored_size": plan["total_size"],
            "removed_files": removal["removed"], "kept_files": removal["kept"],
        })
        _emit("archived", results[-1])
    summary = {
        "cutoff": cutoff, "tags": tags, "candidates": len(entries),
        "packages": results, "removed_files": removed_files,
        "archived_bytes": sum(p["total_size"] for p in plans),
        "thumbs": thumb_report,
    }
    _emit("archive_done", summary)
    return summary


def list_staging_packages(conn: sqlite3.Connection) -> list[dict]:
    """待上传包清单（界面提示用）：staging 状态的包。列序固定，不依赖 row_factory。"""
    rows = conn.execute(
        "SELECT id, name, month, size, sha256, file_count, status, created_at "
        "FROM archives WHERE status = ? ORDER BY month, id",
        (ARCHIVE_STAGING,)).fetchall()
    keys = ("id", "name", "month", "size", "sha256", "file_count", "status",
            "created_at")
    return [dict(zip(keys, r)) for r in rows]


def list_archives(conn: sqlite3.Connection) -> list[dict]:
    """全部归档包清单（归档管理页用）：含 staging/uploaded/local 三种状态。"""
    rows = conn.execute(
        "SELECT id, name, month, size, sha256, file_count, status, created_at, "
        "uploaded_at FROM archives ORDER BY month, id").fetchall()
    keys = ("id", "name", "month", "size", "sha256", "file_count", "status",
            "created_at", "uploaded_at")
    return [dict(zip(keys, r)) for r in rows]


def sweep_temp_leftovers(library_root: Path) -> list[str]:
    """V-13：清扫库内 .tmp/ 下遗留的 tg_* 临时目录（进程被强杀后的残留）。"""
    removed: list[str] = []
    tmp_root = Path(library_root) / ".tmp"
    if not tmp_root.is_dir():
        return removed
    for pat in ("tg_archive_*", "tg_ledger_*", "tg_verify_*", "tg_manifest_*"):
        for p in tmp_root.glob(pat):
            try:
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)
                removed.append(str(p))
            except OSError:
                pass
    return removed


def ledger_backup_files(library_root: Path) -> list[dict]:
    """archives/ 里的账本备份包（同样需要手动上传网盘，界面单独提示）。"""
    d = Path(library_root) / ARCHIVES_DIR_NAME
    if not d.is_dir():
        return []
    return [{"name": p.name, "size": p.stat().st_size}
            for p in sorted(d.iterdir())
            if p.is_file() and p.name.startswith(LEDGER_PREFIX)
            and p.suffix.lower() == ".zip"]


def restore_cache_files(library_root: Path) -> list[dict]:
    """restore/ 里现存的包（还原缓存），用于界面展示与手动清理。"""
    d = restore_dir_of(library_root)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.iterdir()):
        if p.is_file() and p.suffix.lower() == ".zip":
            out.append({"name": p.name, "size": p.stat().st_size})
    return out


def clear_restore_cache(library_root: Path, names: list[str] | None = None) -> dict:
    """清理 restore/ 缓存包。names 为空表示清空全部（方案七节的「手动清理」）。

    只删 .zip 与其同名 .sha256，不碰其他文件。
    """
    d = restore_dir_of(library_root)
    if not d.is_dir():
        return {"deleted": [], "freed": 0}
    targets = [d / n for n in names] if names else [
        p for p in d.iterdir() if p.is_file() and p.suffix.lower() == ".zip"]
    deleted, freed = [], 0
    for p in targets:
        if p.parent != d:            # 防目录穿越
            continue
        for q in (p, p.with_suffix(p.suffix + ".sha256")):
            try:
                freed += q.stat().st_size
                q.unlink()
                deleted.append(q.name)
            except FileNotFoundError:
                pass
    return {"deleted": deleted, "freed": freed}


def confirm_uploaded(conn: sqlite3.Connection, library_root: Path,
                     archive_id: str) -> dict:
    """「确认已上传」（方案六节）：显式确认后清理 staging 包文件并标记 uploaded。

    包文件缺失时仍允许确认（用户可能已手动搬走），但结果里列出缺失项供核对。
    """
    row = conn.execute(
        "SELECT id, name, status FROM archives WHERE id=?",
        (archive_id,)).fetchone()
    if row is None:
        raise ArchiveError(f"未找到归档包 {archive_id}")
    if row[2] != ARCHIVE_STAGING:
        raise ArchiveError(f"包 {archive_id} 状态为 {row[2]}，无需确认上传")
    staging_dir = library_root / ARCHIVES_DIR_NAME
    deleted, missing = [], []
    for suffix in ("", ".sha256"):
        p = staging_dir / (row[1] + suffix)
        try:
            p.unlink()
            deleted.append(p.name)
        except FileNotFoundError:
            if not p.exists():
                missing.append(p.name)
    conn.execute(
        "UPDATE archives SET status=?, uploaded_at=? WHERE id=?",
        (ARCHIVE_UPLOADED,
         datetime.now().isoformat(timespec="seconds"), archive_id))
    conn.commit()
    return {"archive_id": archive_id, "deleted": deleted, "missing": missing}


# --------------------------------------------------------------------------- #
# 还原流程（方案第七节）：restore/ 缓存 → 整包校验 → 按成员解出 → 硬链接重建
# --------------------------------------------------------------------------- #

def collect_restore_plan(conn: sqlite3.Connection, *,
                         archive_id: str | None = None,
                         msg_ids: list[int] | None = None) -> dict:
    """把还原请求归并成按包分组的执行计划（方案 7.2 步骤 1）。

    - archive_id 指定：整包还原（该包全部 entries）
    - msg_ids 指定：单文件/批量还原（按 msg_id 找 cold/restoring 行）
    返回 {packages: [{archive_id, name, sha256, entries: [...]}]}；
    entries 为 manifest 形状（同 sha 的所有 path 已合并进 restore_paths）。
    """
    if not archive_id and not msg_ids:
        raise ArchiveError("还原请求需要指定 archive_id 或 msg_ids")
    if archive_id:
        rows = conn.execute(
            "SELECT path, sha256, size, msg_id, archive_id FROM files "
            "WHERE archive_id=?", (archive_id,)).fetchall()
        if not rows:
            raise ArchiveError(f"包 {archive_id} 在账本中没有冷文件记录")
    else:
        marks = ",".join("?" * len(msg_ids))
        rows = conn.execute(
            f"SELECT path, sha256, size, msg_id, archive_id FROM files "
            f"WHERE msg_id IN ({marks}) AND state IN ('cold','restoring')",
            list(msg_ids)).fetchall()
        if not rows:
            raise ArchiveError("这些消息没有已归档（cold/restoring）的文件")

    by_archive: dict[str, dict[str, dict]] = {}
    for r in rows:
        aid = r[4]
        bucket = by_archive.setdefault(aid, {})
        sha = r[1]
        if sha in bucket:
            e = bucket[sha]
            e["restore_paths"] = sorted(set(e["restore_paths"]) | {r[0]})
            e["msg_ids"] = sorted(set(e["msg_ids"]) | {r[3] or 0})
        else:
            bucket[sha] = {"sha256": sha, "member_path": None,
                           "restore_paths": {r[0]}, "msg_ids": {r[3] or 0},
                           "size": int(r[2] or 0)}

    # 同 sha256 的所有 path 都要纳入（不变式：同内容同 state）。
    # 否则只还原其中一条时，兄弟路径会留在 cold，且硬链接无法重建。
    shas = sorted({sha for bucket in by_archive.values() for sha in bucket})
    siblings: dict[str, set[str]] = {}
    for batch in _chunks(shas, 400):
        marks = ",".join("?" * len(batch))
        for path, sha in conn.execute(
                f"SELECT path, sha256 FROM files WHERE sha256 IN ({marks})",
                batch).fetchall():
            siblings.setdefault(sha, set()).add(path)
    for bucket in by_archive.values():
        for sha, e in bucket.items():
            e["restore_paths"] = sorted(set(e["restore_paths"])
                                        | siblings.get(sha, set()))
    packages = []
    for aid, bucket in sorted(by_archive.items()):
        arc = conn.execute(
            "SELECT name, sha256 FROM archives WHERE id=?", (aid,)).fetchone()
        if arc is None:
            raise ArchiveError(f"账本缺失包 {aid} 的 archives 记录（可走「从包扫描重建」）")
        entries = []
        for sha, e in sorted(bucket.items()):
            # member_path：账本里该 sha 的首个路径（与打包时一致的概率最高；
            # 即便不同，解出后也会硬链接补齐全部 restore_paths）
            member_path = sorted(e["restore_paths"])[0]
            entries.append({"sha256": sha, "member_path": member_path,
                            "restore_paths": sorted(e["restore_paths"]),
                            "msg_ids": sorted(e["msg_ids"]), "size": e["size"]})
        packages.append({"archive_id": aid, "name": arc[0], "sha256": arc[1],
                         "entries": entries})
    return {"packages": packages}


def restore_dir_of(library_root: Path) -> Path:
    return library_root / RESTORE_DIR_NAME


def check_restore_packages(library_root: Path, plan: dict) -> list[str]:
    """检查 restore/ 缓存里缺哪些包（方案 7.2：提示用户从网盘下载放入 restore/）。"""
    restore_dir = restore_dir_of(library_root)
    missing = [p["name"] for p in plan["packages"]
               if not (restore_dir / p["name"]).is_file()]
    return missing


def _verify_package(bz_exe: Path, zip_path: Path, password: str,
                    expect_sha256: str | None, cwd: Path) -> None:
    if expect_sha256:
        digest = sha256_file(zip_path)
        if digest != expect_sha256:
            raise ArchiveError(
                f"包 {zip_path.name} 校验失败（sha256 不符，可能传输损坏），"
                "请从网盘重新下载。")
    _run_bz([bz_exe, "t", "-y", f"-p:{password}", zip_path], cwd)


def _read_package_manifest(bz_exe: Path, zip_path: Path, password: str,
                           workdir: Path) -> dict:
    """从包里解出 manifest.json（包内第一个成员）。"""
    with tempfile.TemporaryDirectory(prefix="tg_manifest_", dir=str(workdir)) as td:
        _run_bz([bz_exe, "x", "-y", "-aoa", f"-p:{password}", f"-o:{td}",
                 zip_path, "manifest.json"], Path(td))
        try:
            return json.loads(
                (Path(td) / "manifest.json").read_text("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ArchiveError(f"无法从包里解出 manifest：{exc}") from exc


def _relink_copies(library_root: Path, entry: dict) -> int:
    """同内容硬链接重建（方案 7.2 步骤 3）：解出 member 一份，其余 path 建硬链接。"""
    src = library_root / entry["member_path"]
    linked = 0
    for rel in entry["restore_paths"]:
        if rel == entry["member_path"]:
            continue
        dst = library_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            dst.unlink()
        except FileNotFoundError:
            pass
        try:
            os.link(src, dst)  # 同卷硬链接：零拷贝
        except OSError:
            shutil.copy2(src, dst)  # 跨卷/权限兜底：完整拷贝
        linked += 1
    return linked


def heal_restoring_states(conn: sqlite3.Connection, library_root: Path) -> int:
    """自愈卡住的 restoring 中间态：本地已有原文件 → local，没有 → 退回 cold。

    restoring 只应是解包过程中的瞬时态。若进程被杀、包被删或校验失败，
    这些行会永久停在 restoring（浏览页一直显示「还原中」）。
    在读取账本时调用一次即可让页面恢复正确状态。
    """
    return _heal_restoring(conn, library_root)


def _heal_restoring(conn: sqlite3.Connection, library_root: Path) -> int:
    try:
        rows = conn.execute(
            "SELECT path FROM files WHERE state='restoring'").fetchall()
    except sqlite3.OperationalError:
        return 0
    if not rows:
        return 0
    library_root = Path(library_root)
    fixed = 0
    for (rel,) in rows:
        target = "local" if (library_root / rel).is_file() else "cold"
        conn.execute("UPDATE files SET state=? WHERE path=?", (target, rel))
        fixed += 1
    conn.commit()
    return fixed


def execute_restore(conn: sqlite3.Connection, library_root: Path, bz_exe: Path,
                    password: str, plan: dict, *, emit=None,
                    thumb_cfg: dict | None = None, thumb_l1=None,
                    delete_source: bool = False) -> dict:
    """执行还原（方案 7.2）：校验 → 按成员解出 → 硬链接 → state=local。

    前置：check_restore_packages 返回空（所有包都在 restore/）。
    默认包文件留在 restore/ 作为缓存（同包后续还原免再下载）；
    delete_source=True 时每个包成功还原后删除 restore/ 下的包与校验文件。
    还原后顺手补缩略图（方案 H4）：文件刚回到本地，是抽帧的又一次机会；
    补不上只记账，绝不影响还原结果。
    """
    library_root = Path(library_root).resolve()

    def _emit(name, payload=None):
        if emit:
            emit(name, payload or {})

    restore_dir = restore_dir_of(library_root)
    missing = check_restore_packages(library_root, plan)
    if missing:
        raise ArchiveError(
            "restore/ 缺少归档包，请先从网盘下载放入 "
            f"{restore_dir}：{', '.join(missing)}")

    all_paths = [rel for p in plan["packages"] for e in p["entries"]
                 for rel in e["restore_paths"]]

    _emit("restore_start", {"packages": len(plan["packages"]),
                            "files": len(all_paths)})
    restored_files = 0
    restored_bytes = 0
    try:
        for pkg in plan["packages"]:
            zip_path = restore_dir / pkg["name"]
            # 先校验包再改状态：校验失败时行仍是 cold，不会卡在 restoring 中间态
            _verify_package(bz_exe, zip_path, password, pkg["sha256"], restore_dir)
            pkg_paths = [rel for e in pkg["entries"] for rel in e["restore_paths"]]
            for batch in _chunks(pkg_paths, 400):
                marks = ",".join("?" * len(batch))
                conn.execute(f"UPDATE files SET state='restoring' WHERE path IN ({marks})",
                             batch)
            conn.commit()
            # member_path 以包内 manifest 为准（账本里猜的路径可能不是打包时那条）
            try:
                manifest = _read_package_manifest(
                    bz_exe, zip_path, password, restore_dir)
                member_of = {e["sha256"]: e["member_path"]
                             for e in manifest.get("entries") or []}
            except ArchiveError:
                member_of = {}
            for e in pkg["entries"]:
                e["member_path"] = member_of.get(e["sha256"]) or e["member_path"]
            members = [e["member_path"] for e in pkg["entries"]]
            done = 0
            for batch in _chunks(members, PACK_BATCH_FILES):
                _run_bz([bz_exe, "x", "-y", "-aoa", f"-p:{password}",
                         f"-o:{library_root}", zip_path] + batch, restore_dir)
                done += len(batch)
                _emit("restore_progress",
                      {"archive_id": pkg["archive_id"], "package": pkg["name"],
                       "done": done, "total": len(members)})
            for e in pkg["entries"]:
                if not (library_root / e["member_path"]).is_file():
                    raise ArchiveError(
                        f"解包后缺少成员 {e['member_path']}，包内容与 manifest 不符")
                _relink_copies(library_root, e)
            # 方案 §5.5：bz 只能解出明文，落到加密库后必须就地加密（整组同 inode）
            if vault_runtime is not None and vault_runtime.is_vaulted(library_root):
                for e in pkg["entries"]:
                    vault_runtime.seal_group(
                        [library_root / rel for rel in e["restore_paths"]],
                        sha_hint=e["sha256"])
            for e in pkg["entries"]:
                emarks = ",".join("?" * len(e["restore_paths"]))
                conn.execute(
                    f"UPDATE files SET state='local' WHERE path IN ({emarks})",
                    e["restore_paths"])
            conn.commit()
            restored_files += len(pkg_paths)
            restored_bytes += sum(e["size"] for e in pkg["entries"])
            if delete_source:
                # 成功还原即删源包：先记账再删，删失败不影响还原结果
                try:
                    clear_restore_cache(library_root, [pkg["name"]])
                except OSError as exc:
                    _log_warning(f"删除源包 {pkg['name']} 失败（不影响还原）：{exc}")
    except Exception:
        # 失败若把行留在 restoring，包已删除/损坏时会永久卡死（无法再还原也无法下载）。
        # 立即自愈：本地有原文件 → local，没有 → 退回 cold 可重新走归档/还原。
        _heal_restoring(conn, library_root)
        raise

    # 还原后补图：文件刚回到本地，此刻抽帧最省事（补不上只记账，不影响还原）
    restored_entries = [e for pkg in plan["packages"] for e in pkg["entries"]]
    if restored_entries:
        try:
            thumbs.ensure_thumbs(library_root, conn, restored_entries,
                                 l1=thumb_l1, policy=thumbs.POLICY_WARN,
                                 cfg=thumb_cfg, emit=_emit)
        except Exception as exc:
            _log_warning(f"还原后补缩略图失败（不影响还原）：{exc}")

    _emit("restore_done", {"files": restored_files, "bytes": restored_bytes,
                           "packages": len(plan["packages"])})
    return {"files": restored_files, "bytes": restored_bytes,
            "packages": len(plan["packages"]),
            "deleted_packages": [p["name"] for p in plan["packages"]]
            if delete_source else []}


def rebuild_from_package(conn: sqlite3.Connection, library_root: Path,
                         bz_exe: Path, zip_path: Path, password: str, *,
                         emit=None) -> dict:
    """「从包扫描重建」（方案 7.2 兜底）：DB 丢失时凭包内自描述 manifest 离线重建。

    重建 files（state=cold，缩略图需另行后台补生成）与 archives 记录；
    已存在的行不覆盖（INSERT OR IGNORE），幂等可重复执行。
    """
    zip_path = Path(zip_path).resolve()
    library_root = Path(library_root).resolve()
    manifest = _read_package_manifest(
        bz_exe, zip_path, password, zip_path.parent)
    archive_id = manifest.get("archive_id") or Path(zip_path).stem.replace("archive_", "")
    month = manifest.get("month") or archive_id[:7]
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute(
        "INSERT OR REPLACE INTO archives "
        "(id, name, month, size, sha256, file_count, status, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (archive_id, Path(zip_path).name, month, zip_path.stat().st_size,
         sha256_file(zip_path), len(manifest.get("entries") or []),
         "local", now))
    added = 0
    for e in manifest.get("entries") or []:
        for rel in e.get("restore_paths") or [e["member_path"]]:
            cur = conn.execute(
                "INSERT OR IGNORE INTO files "
                "(path, sha256, name, size, msg_id, date, state, archive_id) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (rel, e["sha256"], Path(e["member_path"]).name,
                 e.get("size"), None, f"{month}-01", "cold", archive_id))
            added += cur.rowcount
    # msg_id 回填：逐 entry 把首个 msg_id 写到其 restore_paths 行（仅在为空时）
    for e in manifest.get("entries") or []:
        if not e.get("msg_ids"):
            continue
        for rel in e.get("restore_paths") or []:
            conn.execute(
                "UPDATE files SET msg_id=? WHERE path=? AND msg_id IS NULL",
                (e["msg_ids"][0], rel))
    conn.commit()
    if emit:
        emit("rebuild_done", {"archive_id": archive_id, "files_added": added})
    return {"archive_id": archive_id, "files_added": added,
            "file_count": len(manifest.get("entries") or [])}


# --------------------------------------------------------------------------- #
# 账本备份导出（方案第八节）：VACUUM INTO 一致性快照 + 消息流水 + 原始快照
# --------------------------------------------------------------------------- #

LEDGER_PREFIX = "ledger_"
LEDGER_README = "LEDGER_README.txt"

# 账本包里的说明文件：明确写清「这是明文账本、不含媒体、不含密码」，
# 避免用户以为是加密包而随手放到不安全的地方。
LEDGER_NOTE = """账本备份（明文）
================

本包用于数据库损坏/丢失后的冷启动恢复，内容全部是**明文**：
  media.sqlite          B 库快照（文件名、sha256、标签、合集、归档账本）
  index.sqlite          A 库下载流水快照（若原库存在）
  messages.jsonl        消息流水
  raw_messages.jsonl.gz 原始消息快照（若原库存在）
  config.json           配置视图（已剔除明文归档密码）

不含媒体内容，不含任何密码，但**包含文件名与标签文字**。
请把它当作隐私数据保管，上传网盘时使用自己的加密空间。

加密库说明：本快照已从 SQLCipher 解开为明文，因此即使 .vault/ 丢失，
也能直接用 sqlite3 打开恢复；代价是它不再具备静态加密保护。
"""


def _ledger_plain_snapshot(conn, library_root: Path, dest: Path) -> bool:
    """把 B 库拍成**明文**快照（加密库先解密）。返回源库是否为加密库。

    为什么不用 VACUUM INTO：在 sqlcipher 连接上 VACUUM INTO 会继承密钥，
    产出的快照仍是密文 —— 而账本包里不含 .vault/，冷启动时根本解不开，
    备份在最需要它的场景下等于废纸（实测见 docs/plans 业务链路复核）。
    """
    try:
        from vault import database as vault_db
        from vault import runtime as vault_runtime
    except Exception:                                    # pragma: no cover
        vault_db = vault_runtime = None
    root = vault_runtime.root_of(library_root) if vault_runtime else None
    if root is None or not vault_db.is_vault_db(library_root / MEDIA_DB_NAME):
        conn.execute("VACUUM INTO ?", (str(dest),))       # 明文库：原路径最快
        return False
    store = vault_runtime.store(root)
    if not store.unlocked:
        from vault.vaultstore import VaultLocked
        raise VaultLocked(f"保险箱未解锁，无法导出账本备份: {root}")
    vault_db.export_plain(library_root / MEDIA_DB_NAME, store.db_key_hex(), dest)
    return True


def _safe_name_part(text: str) -> str:
    """文件名安全化：库 ID 可能带点、空格、中文，压成 [A-Za-z0-9_-]。"""
    keep = [c if (c.isalnum() and c.isascii()) or c in "-_" else "_"
            for c in str(text or "lib")]
    return "".join(keep).strip("_") or "lib"


def export_ledger_backup(library_root: Path, conn: sqlite3.Connection, cfg: dict,
                         *, library_id: str) -> dict:
    """导出账本为 ledger_<库ID>_<日期>.zip，放入 staging（archives/）。

    成员：
      - media.sqlite          B 库一致性快照（**明文**；加密库在此处解密）
      - index.sqlite          A 库（下载流水）快照，若库目录存在（冷启动重下判重要用）
      - messages.jsonl        消息流水（扫描记录）
      - raw_messages.jsonl.gz 原始消息快照（若存在）
      - config.json           剔除明文归档密码后的配置视图（config.json + libraries.json 合并，冷启动还原要用库注册信息）
      - LEDGER_README.txt     说明本包是明文账本、不含媒体与密码

    不加密：账本不含媒体内容，也不含明文密码；包本身要用户自己上传网盘。
    加密库必须导出为明文快照，否则包里缺 .vault/ 时无法恢复（见 _ledger_plain_snapshot）。
    同名（同一天重复导出）直接覆盖——备份只保留最新一份。
    """
    library_root = Path(library_root).resolve()
    stamp = datetime.now().strftime("%Y%m%d")
    name = f"{LEDGER_PREFIX}{_safe_name_part(library_id)}_{stamp}.zip"
    staging_dir = library_root / ARCHIVES_DIR_NAME
    staging_dir.mkdir(parents=True, exist_ok=True)
    is_vaulted = vault_runtime is not None and vault_runtime.is_vaulted(library_root)
    zip_path = staging_dir / name
    if is_vaulted:
        # V-07：账本包是明文（含 B 库解密快照），加密库内改写到库外导出目录，
        # 避免 ledger_*.zip 明文长期驻留在库内 archives/
        out_dir = library_root.parent / (library_root.name + "-ledger-export")
        out_dir.mkdir(parents=True, exist_ok=True)
        zip_path = out_dir / name
        staging_dir = out_dir

    members: list[str] = []
    # V-13：临时快照放库内 .tmp/，不再落系统 %TEMP%
    tmp_root = library_root / ".tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tg_ledger_", dir=str(tmp_root)) as td:
        tmp = Path(td)
        # B：业务库是账本核心，必须独立备份（不可从 A 重建，方案 §325）
        snap_b = tmp / MEDIA_DB_NAME
        from_cipher = _ledger_plain_snapshot(conn, library_root, snap_b)
        members.append(MEDIA_DB_NAME)
        # A：下载流水（若存在）一并快照，便于冷启动后下载端判重不重下
        a_path = library_root / DB_NAME
        if a_path.is_file():
            snap_a = tmp / DB_NAME
            src = sqlite3.connect(str(a_path))
            try:
                src.execute("VACUUM INTO ?", (str(snap_a),))
            finally:
                src.close()
            members.append(DB_NAME)

        for fname in ("messages.jsonl", "raw_messages.jsonl.gz"):
            src = library_root / fname
            if src.is_file():
                shutil.copy2(src, tmp / fname)
                members.append(fname)

        (tmp / "config.json").write_text(
            json.dumps(redact_config_for_backup(cfg), ensure_ascii=False, indent=2),
            "utf-8")
        members.append("config.json")

        (tmp / LEDGER_README).write_text(LEDGER_NOTE, "utf-8")
        members.append(LEDGER_README)

        tmp_zip = tmp / name
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            for m in members:
                zf.write(tmp / m, m)
        shutil.move(str(tmp_zip), str(zip_path))

    digest = sha256_file(zip_path)
    zip_path.with_suffix(zip_path.suffix + ".sha256").write_text(
        f"{digest}  {name}\n", "utf-8")
    return {
        "name": name,
        "path": str(zip_path),
        "size": zip_path.stat().st_size,
        "sha256": digest,
        "members": members,
        "from_cipher": from_cipher,
    }
