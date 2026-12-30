"""媒体端存储层（B 库 + libraries.json + 库注册表 + 层级标签），零 Telegram 依赖。

拆分自原共享存储层（方案 §10.1.1 / §10.3 阶段 0 第 2 步）：
  - libraries.json 的唯一持有者（库注册/切换/删除/归档密码，原子写）；
  - B 库 media.sqlite 的 SCHEMA、打开与老库迁移、业务列与全部业务表；
  - 层级标签（normalize_tag / expand_tags / tag_lineage / write_file_tags / 别名表）；
  - 视觉判重常量；
  - 冻结规则（命名/路径/缩略图/A 表 DDL/版本校验）一律取自 contracts_media。

说明：不含 A 库打开与判重（下载端独占）；index_file 仍保留自适应 A/B 分支，
拆仓阶段 1 时删除 A 分支。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from contracts_media import (  # 拆仓冻结规则（与 contracts_dl 逐字一致）
    DB_NAME, MEDIA_DB_NAME, MEDIA_DIR_NAME, KINDS, INVALID_CHARS,
    _WIN_RESERVED, TAG_RE, MAX_PLAIN_TAG_LEN, THUMBS_DIR_NAME, THUMB_SUFFIX,
    thumb_file, sanitize, media_rel_path, thumbs_dir_of, thumb_path,
    has_thumb, extract_tags, connect_db, _connect, has_deleted_table,
    _has_deleted_table, date_bounds, _A_FILES_TABLE_DDL, _FILES_INDEX_DDL,
    SCHEMA_VERSION, SchemaVersionError, _read_user_version,
    _check_schema_version, _stamp_schema_version,
)

try:  # 保险箱是可选能力：缺 PyNaCl 等依赖时明文库照常工作
    from vault import runtime as vault_runtime
except Exception:  # pragma: no cover - 依赖缺失时的明文降级
    vault_runtime = None


BASE_DIR = Path(__file__).resolve().parent
# 拆仓边界（方案 §10.2 #3）：下载端运行配置与媒体端库/密码分文件保存。
#   config.json    —— 下载端运行配置（凭据 / download / watch / notify / 缩略图策略）
#   libraries.json —— 媒体端独占（库列表 / 活跃库 / 归档密码）
# 两文件都由本模块统一原子读写，各自只有一个写方，拆仓后互不共享可写状态。
CONFIG_PATH = BASE_DIR / "config.json"
LIBRARIES_PATH = BASE_DIR / "libraries.json"
# A/B 双库（方案 §2.1）：A=下载流水（index.sqlite，不可变身份行），B=媒体业务（media.sqlite）。

# --------------------------------------------------------------------------- #
# 缩略图落盘命名的唯一定义：<库>/.thumbs/<sha256>.thumb（扁平一层，按内容去重）。
# 服务端读取、入库写入、回填、测试都经由 thumb_file()，不要再手拼路径或扩展名。
# --------------------------------------------------------------------------- #




# --------------------------------------------------------------------------- #
# Schema / 常量
# --------------------------------------------------------------------------- #
FILE_STATE_LOCAL = "local"  # files.state：local / cold（已归档）/ restoring（还原中）
COLD_STATES = ("cold", "restoring")  # 本地没有原文件，下载任务不得重下
# files.source（仅 B 库）：内容来源命名空间。telegram=下载器写入；import=外部导入器写入。
# 契约泛化（方案 §五）：msg_id 语义=来源命名空间内的外部 ID，各来源各自唯一即可。
SOURCE_TELEGRAM = "telegram"
SOURCE_IMPORT = "import"
# Windows 保留设备名：CON.jpg、NUL.mp4 之类无法落盘，会反复失败
# #标签 / ＃标签，支持中文、英文、数字

# 标签层级（方案《标签层级体系方案》）：`/` 专用于层级，写入前展开全祖先路径。
TAG_SEP = "/"
MAX_TAG_DEPTH = 6      # 最大层级深度
SEG_MAX = 32           # 单段字符上限
TAG_MAX = 128          # 整条路径标签（含 /）字符上限
HASH_CHUNK = 1024 * 1024

# 视觉判重（方案 §4.1）：缩略图 dHash 指纹参数。动作仅隐藏/清理展示，可逆，
# 允许假阳性，绝不参与下载端「下不下」的判定。
DHASH_ALGO = "dhash64-v1"       # visual_sigs.algo
DHASH_W, DHASH_H = 9, 8         # 9 列相邻比较 → 8×8 = 64bit
VISUAL_HAMMING_MAX = 6          # 64bit 中允许不同的位数，调小更严
VISUAL_SIZE_RATIO_MIN = 0.3     # 候选粗筛大小比下限
VISUAL_SIZE_RATIO_MAX = 3.0     # 候选粗筛大小比上限
VISUAL_DURATION_TOL = 0.02      # 视频时长相对差（2%）
VISUAL_SCAN_BATCH = 500         # 每批处理 sha 数，便于进度与中断
VISUAL_MIN_THUMB_EDGE = 32      # 缩略图边长 <32 记 failed（dHash 退化）
# 置信度（仅展示与「高置信一键处理」，不参与判重）：阈值与一键处理护栏
VISUAL_CONF_HIGH = 95           # 高置信阈值（页面上「可一键处理」的门槛）
VISUAL_CONF_MID = 80            # 中置信阈值
# s_hash 分段公式：dmax <= FLAT 记满分，之后线性衰减到 SCALE 处归零。
# SCALE 取「生产库跨组 1 分位（20）× 0.8」= 16，让分数表达「离假重复还有多远」。
VISUAL_HASH_CONF_FLAT = 1       # dmax 0..1 视为同一张图（平台区）
VISUAL_HASH_CONF_SCALE = 16     # s_hash 衰减到 0 的 dmax
VISUAL_STRICT_HAMMING = 1       # strict（可一键处理）允许的组内最大 dmax
VISUAL_AUTO_MAX_MEMBERS = 4     # 一键处理允许的最大单组成员数（防链式聚类误并）
VISUAL_AUTO_MAX_GROUPS = 200    # 单次一键处理的组数上限（防误操作）
# 参与视觉判重的 kind：photo/sticker 只比 dHash；video/animation 追加时长/宽高双闸。
VISUAL_KINDS = ("photo", "sticker", "video", "animation")
VISUAL_TIMED_KINDS = ("video", "animation")

# files 以 path 为主键：同一份内容（相同 sha256）可以由多条消息路径引用，
# 这些路径在磁盘上是同一个 inode 的硬链接，见 index_file()。
#
# A/B 拆库（方案 §2.1）：身份列（下载端一次写入、不可变）归 A；业务列
# （state/archive_id/tags/thumb_*）归 B。B 表 = 全量；A 表只含身份列。
# 判断某连接是 A 还是 B 一律走 _files_has()（有 state 列即 B）。
_FILES_IDENTITY_COLUMNS = ("path", "sha256", "name", "size", "duration", "mime", "kind",
                           "msg_id", "grouped_id", "caption", "date", "mtime", "indexed_at",
                           "width", "height", "forward_from", "forward_from_id", "forward_date",
                           "performer", "title", "remote_unique_id")
_FILES_COLUMNS = _FILES_IDENTITY_COLUMNS + (
    "tags", "state", "archive_id", "source", "thumb_state", "thumb_source", "thumb_error")
# A 库 files 表：仅身份列（无 state/archive_id/tags/thumb_*），不可变下载流水。
# B 库 files 表：全量（身份列 + 业务列）。
_FILES_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS files (
    path        TEXT PRIMARY KEY,
    sha256      TEXT NOT NULL,
    name        TEXT,
    size        INTEGER,
    duration    INTEGER,
    mime        TEXT,
    kind        TEXT,
    msg_id      INTEGER,
    grouped_id  INTEGER,
    caption     TEXT,
    tags        TEXT,
    date        TEXT,
    mtime       REAL,
    indexed_at  TEXT,
    width       INTEGER,
    height      INTEGER,
    forward_from    TEXT,
    forward_from_id INTEGER,
    forward_date    TEXT,
    performer   TEXT,
    title       TEXT,
    state       TEXT DEFAULT 'local',   -- local / cold / restoring
    archive_id  TEXT,                   -- 归档后所属包；同 sha256 的所有路径同值
    source      TEXT DEFAULT 'telegram',-- 内容来源命名空间：telegram / import（B 业务列）
    thumb_state TEXT,                   -- ok / missing / failed（NULL=老库未知）
    thumb_source TEXT,                  -- telegram / local（图的来源）
    thumb_error TEXT,                   -- 补图失败原因（诊断用）
    remote_unique_id TEXT               -- Telegram file_unique_id，判重用（同 sha 多路径同值）
);
"""
# 判重相关索引：依赖 remote_unique_id / (kind,size) 列，老库需先 ALTER 补列再建，
# 故不进 SCHEMA（SCHEMA 在建表后、迁移前执行），统一在 open_db 迁移完成后创建。
_FILES_DEDUP_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_files_ruid ON files(remote_unique_id);\n"
    "CREATE INDEX IF NOT EXISTS idx_files_fingerprint ON files(kind, size);")

# 打标的操作历史：每个版本只记录它改过的 sha 与改动前后的标签（增量），
# 因此「恢复到某个版本」可以从新到旧反向套用 before，存储量与历史长度成正比而非文件数。
TAG_VERSIONS_DDL = """
CREATE TABLE IF NOT EXISTS tag_versions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT,
    action     TEXT,
    added      TEXT,
    removed    TEXT,
    changes    TEXT,
    affected   INTEGER
);
"""

# 标签别名：用户迁级/删除父级后，caption 里的旧标签名再次同步前先映射到新路径，
# 防止平铺旧标签「复活」（方案 §3.5）。B 库独占维护。
TAG_ALIASES_DDL = """
CREATE TABLE IF NOT EXISTS tag_aliases (
    src        TEXT PRIMARY KEY,   -- 原始标签（caption 里写的 / 老的平铺名）
    target     TEXT NOT NULL,      -- 迁移后的路径标签
    created_at TEXT
);
"""

# 归档包账本：文件本体在网盘，这里只记录包的位置与状态
ARCHIVES_DDL = """
CREATE TABLE IF NOT EXISTS archives (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    month       TEXT NOT NULL,
    size        INTEGER,
    sha256      TEXT,
    file_count  INTEGER,
    status      TEXT NOT NULL,      -- staging / uploaded / local
    created_at  TEXT,
    uploaded_at TEXT
);
"""

_DELETED_MESSAGES_DDL = """
-- 已从 Telegram 收藏中删除的消息（本地文件仍保留）。
-- 下载端在 A 记录（产出并用于重跑跳过）；媒体端在 B 记录（浏览页「云端已删」标记），
-- 由 A→B 同步填充。
CREATE TABLE IF NOT EXISTS deleted_messages (
    msg_id     INTEGER PRIMARY KEY,
    deleted_at TEXT
);
"""

# 收藏夹（B 库）：收藏夹是库内的命名集合，成员按内容 sha256 记录。
# 与 file_tags 同口径——按内容生效，同一份内容的多个路径共享同一条收藏关系；
# 删除收藏夹只删关系行，不动 files / 磁盘文件。
COLLECTIONS_DDL = """
CREATE TABLE IF NOT EXISTS collections (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS collection_files (
    collection_id INTEGER NOT NULL,
    sha256        TEXT NOT NULL,
    added_at      TEXT,
    PRIMARY KEY (collection_id, sha256)
);
CREATE INDEX IF NOT EXISTS idx_collection_files_sha ON collection_files(sha256);
"""

# 视觉判重（B 库，方案见 docs/plans/视觉判重方案.md §4.4）。
# 三张表全部在 B 库，A 库零改动；CREATE TABLE IF NOT EXISTS 天然兼容老库。
#   visual_sigs   内容级视觉指纹：一份内容一行，多路径共享
#   dup_groups    一次扫描的聚类结果（重扫整体替换，不含人工决定）
#   dup_decisions 人工决定（隐藏/清理）：跨重扫持久，重扫不得冲掉
VISUAL_SIGS_DDL = """
CREATE TABLE IF NOT EXISTS visual_sigs (
    sha256     TEXT PRIMARY KEY,
    algo       TEXT,              -- dhash64-v1
    sig        BLOB,              -- 8 字节
    kind       TEXT,
    duration   INTEGER,
    width      INTEGER,
    height     INTEGER,
    bitrate    INTEGER,           -- size*8/duration，推荐排序用
    status     TEXT,              -- ok / no_thumb / no_ffmpeg / unsupported / failed
    error      TEXT,
    created_at TEXT
);
"""

# 缩略图判色缓存（B 库 only，方案见 docs/plans/缩略图体检方案.md §3.0）。
# 按 (sha256, thumb_mtime, thumb_size) 记住判色结论：缩略图重抽后 mtime/size 变化，
# 缓存自动失效，无需主动清理。纯加速层：读写失败一律退回重新判色，不影响正确性。
THUMB_CHECKS_DDL = """
CREATE TABLE IF NOT EXISTS thumb_checks (
    sha256      TEXT PRIMARY KEY,
    thumb_mtime REAL NOT NULL,
    thumb_size  INTEGER NOT NULL,
    state       TEXT NOT NULL,      -- solid / ok / na
    mean        REAL,
    diag        TEXT,
    checked_at  TEXT
);
"""

DUP_GROUPS_DDL = """
CREATE TABLE IF NOT EXISTS dup_groups (
    scan_id    TEXT,
    group_id   INTEGER,
    sha256     TEXT,
    hamming    INTEGER,
    created_at TEXT,
    PRIMARY KEY (scan_id, group_id, sha256)
);
CREATE INDEX IF NOT EXISTS idx_dup_groups_sha ON dup_groups(sha256);
"""

DUP_DECISIONS_DDL = """
CREATE TABLE IF NOT EXISTS dup_decisions (
    sha256      TEXT PRIMARY KEY,
    action      TEXT,             -- hidden / trashed
    group_scan  TEXT,
    keep_sha256 TEXT,
    reason      TEXT,             -- manual / auto_trash
    decided_at  TEXT,
    trashed_at  TEXT
);
"""

# 组级「已忽略」：只影响分组页展示，不隐藏、不动文件。按组内 sha 集合摘要记录，
# 重扫后组号会变但成员集合能对上，忽略状态得以保留。本表仅存在于 B 库，
# 由 open_b_db 每次 executescript 补齐，无需升契约版本（A 库结构零改动）。
DUP_IGNORED_DDL = """
CREATE TABLE IF NOT EXISTS dup_ignored_groups (
    group_key  TEXT PRIMARY KEY,
    scan_id    TEXT,
    shas       TEXT,
    reason     TEXT,
    created_at TEXT
);
"""

# 组内「移出成员」：人工审核发现某条与组内其余内容无关，单独移出该组。
# 按「完整组身份摘要 + 被移出的 sha」记录，重扫后组号变化仍能对上；
# 移出后剩余成员 <2 时该组自然消失。仅存在于 B 库，A 库零改动。
DUP_EXCLUDED_DDL = """
CREATE TABLE IF NOT EXISTS dup_excluded_members (
    group_key  TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    created_at TEXT,
    PRIMARY KEY (group_key, sha256)
);
"""

# 判重「标签合并」台账：处置时把组内成员的标签统一成并集，这里逐条记下
# 来源 sha、贡献给保留项的标签，以及该成员处置前的标签快照，取消处置时据此精确撤销
# （只撤合并带来的，保留用户后加的）。仅存在于 B 库，A 库零改动。
DUP_TAG_MERGES_DDL = """
CREATE TABLE IF NOT EXISTS dup_tag_merges (
    keep_sha    TEXT NOT NULL,
    from_sha    TEXT NOT NULL,
    tags        TEXT,              -- 该来源给保留项贡献的标签
    prev_tags   TEXT,              -- 该来源处置前的标签快照
    merged_tags TEXT,              -- 统一后实际写入该来源的并集
    created_at  TEXT,
    PRIMARY KEY (keep_sha, from_sha)
);
"""

# B 库（media.sqlite）：媒体业务全量——身份列 + state/archive_id/tags/缩略图 +
# 打标历史/归档账本/file_tags/收藏夹/deleted_messages + 视觉判重三表。媒体端独占维护。
B_SCHEMA = _FILES_TABLE_DDL + _FILES_INDEX_DDL + ARCHIVES_DDL + """
CREATE TABLE IF NOT EXISTS file_tags (
    sha256 TEXT NOT NULL,
    tag    TEXT NOT NULL,
    PRIMARY KEY (sha256, tag)
);
CREATE INDEX IF NOT EXISTS idx_file_tags_tag ON file_tags(tag);
""" + COLLECTIONS_DDL + _DELETED_MESSAGES_DDL + TAG_VERSIONS_DDL + TAG_ALIASES_DDL \
    + VISUAL_SIGS_DDL + THUMB_CHECKS_DDL + DUP_GROUPS_DDL + DUP_DECISIONS_DDL \
    + DUP_IGNORED_DDL + DUP_EXCLUDED_DDL + DUP_TAG_MERGES_DDL


# 兼容别名：老调用方/单测仍用 SCHEMA（= B 全量）。新代码请用 A_SCHEMA / B_SCHEMA。
SCHEMA = B_SCHEMA

# 跨仓数据契约版本（方案 §10.1）：A/B 库文件是拆仓后两仓唯一共享的可读状态，
# 因此 schema 必须自带版本号，不能只靠「缺列即 ALTER」猜。
#   - 每次改动 A_SCHEMA / B_SCHEMA（新增表/列、语义变更）都要 +1；
#   - 版本号写进 sqlite 的 PRAGMA user_version，A、B 库各自独立记录；
#   - 读到比本常量更高的版本 → 拒绝启动（对方用了更新的契约，继续读写会损坏数据）；
#     读到更低的版本（含 0=未打过版本的老库）→ 走现有 ALTER 迁移后盖上当前版本号。




# --------------------------------------------------------------------------- #
# 配置读写（config.json / libraries.json 的唯一持有者）
# --------------------------------------------------------------------------- #
def _read_json(target: Path) -> dict:
    if target.exists():
        try:
            return json.loads(target.read_text("utf-8"))
        except json.JSONDecodeError:
            raise SystemExit(f"{target.name} 内容损坏，请删除后重试。")
    return {}


def _atomic_write(target: Path, data: dict) -> None:
    """原子写：先写临时文件再 os.replace，避免另一个进程读到写了一半的 JSON。

    直接 write_text 的瞬间，另一进程的读取可能读到截断内容并报「内容损坏」。
    字段级的「后写者赢」仍是已知限制（要彻底解决得把读-改-写整体加锁），
    但至少不会因为并发读而炸掉正在跑的服务。
    """
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, target)


def load_config(path: Path | str | None = None) -> dict:
    """下载端运行配置（凭据 / download / watch / notify / 缩略图策略）。"""
    return _read_json(CONFIG_PATH if path is None else Path(path))


def save_config(cfg: dict, path: Path | str | None = None) -> None:
    _atomic_write(CONFIG_PATH if path is None else Path(path), cfg)


# 媒体端独占配置（libraries.json）：库列表 / 活跃库 / 归档密码。
_MEDIA_CONFIG_KEYS = ("libraries", "active_library", "archive_password",
                      "telegram_source_dir", "vault_idle_seconds",
                      "vault_pause_grace")
_config_split_done = False


def _migrate_config_split() -> None:
    """一次性迁移：把旧 config.json 里属于媒体端的键拆到 libraries.json。

    只在 libraries.json 尚不存在时执行一次；旧键从 config.json 移除并留 .bak。
    """
    global _config_split_done
    if _config_split_done:
        return
    _config_split_done = True
    if LIBRARIES_PATH.exists():
        return
    cfg = _read_json(CONFIG_PATH)
    media = {k: cfg[k] for k in _MEDIA_CONFIG_KEYS if k in cfg}
    if not media:
        return
    bak = CONFIG_PATH.with_name(CONFIG_PATH.name + ".bak")
    if not bak.exists():
        bak.write_text(CONFIG_PATH.read_text("utf-8"), "utf-8")
    _atomic_write(LIBRARIES_PATH, media)
    for k in media:
        cfg.pop(k, None)
    _atomic_write(CONFIG_PATH, cfg)


def load_media_config() -> dict:
    """媒体端独占配置：库列表 / 活跃库 / 归档密码（存 libraries.json）。"""
    _migrate_config_split()
    return _read_json(LIBRARIES_PATH)


def save_media_config(cfg: dict) -> None:
    """写 libraries.json，只落媒体端独占键。

    允许直接传入 service_config() 的合并视图：非媒体端键（凭据 / ffmpeg 路径等）
    会被丢弃，避免媒体端把下载端配置写进自己的文件或覆盖别人。
    """
    _migrate_config_split()
    _atomic_write(LIBRARIES_PATH, {k: cfg[k] for k in _MEDIA_CONFIG_KEYS if k in cfg})


def get_telegram_source_dir() -> str:
    """下载端暂存目录（Telegram 下载 → 媒体库回灌的源目录）；未配置返回空串。"""
    return str(load_media_config().get("telegram_source_dir") or "")


def set_telegram_source_dir(path: str) -> str:
    """保存下载端暂存目录配置（空串表示清除），返回规范化后的路径。"""
    text = str(path or "").strip()
    norm = ""
    if text:
        target = normalize_lib_path(text)
        if not target.is_dir():
            raise ValueError(f"下载目录不存在或不是目录：{target}")
        norm = str(target)
    with _LIB_LOCK:
        cfg = load_media_config()
        if norm:
            cfg["telegram_source_dir"] = norm
        else:
            cfg.pop("telegram_source_dir", None)
        save_media_config(cfg)
    return norm


def service_config() -> dict:
    """媒体端运行时视图 = 下载端运行配置（只读）覆盖上媒体端独占项。

    归档/缩略图需要 ffmpeg_path、no_thumb_policy（下载端配置）与归档密码（媒体端），
    合并后交给 archive/thumbs 使用；写回一律只写 libraries.json。
    """
    cfg = dict(load_config())
    cfg.update(load_media_config())
    return cfg


# --------------------------------------------------------------------------- #
# 路径 / 命名
# --------------------------------------------------------------------------- #




# --------------------------------------------------------------------------- #
# 缩略图路径（读者）
# --------------------------------------------------------------------------- #






# --------------------------------------------------------------------------- #
# 标签提取与相册继承
# --------------------------------------------------------------------------- #
def _norm_tag_segment(raw: str) -> str:
    """单段标签规范化：去 #/＃ 前缀、逗号/换行转空格、压缩空白。"""
    seg = str(raw or "").strip().lstrip("#＃").strip()
    return " ".join(seg.replace(",", " ").replace("\r", " ").replace("\n", " ").split())


def normalize_tag(raw) -> str | None:
    """标签规范化（唯一口径，打标/导入两端共用）。

    不含 `/`：去 #/＃ 前缀、逗号/换行转空格、压缩空白、截断 32 字符（行为与旧版一致）。
    含 `/`：按 `/` 逐段规范化与截断（SEG_MAX），空段视为非法返回 None；
    深度超过 MAX_TAG_DEPTH 只保留前 N 段；总长超 TAG_MAX 时从最深往前丢整段。
    空标签返回 None。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    if TAG_SEP in text:
        segs: list[str] = []
        for part in text.split(TAG_SEP):
            seg = _norm_tag_segment(part)
            if not seg:
                return None  # 空段（A//B、首尾 /）非法，防止写出脏路径
            segs.append(seg[:SEG_MAX])
        segs = segs[:MAX_TAG_DEPTH]
        while segs and len(TAG_SEP.join(segs)) > TAG_MAX:
            segs.pop()
        return TAG_SEP.join(segs) or None
    seg = _norm_tag_segment(text)
    return seg[:SEG_MAX] if seg else None


def tag_lineage(tag: str) -> list[str]:
    """路径标签展开为全祖先：'A/B/C' -> ['A', 'A/B', 'A/B/C']；'A' -> ['A']。"""
    norm = normalize_tag(tag)
    if not norm:
        return []
    parts = norm.split(TAG_SEP)
    return [TAG_SEP.join(parts[:i + 1]) for i in range(len(parts))]


def expand_tags(tags) -> list[str]:
    """对一组标签逐条展开祖先并去重保序。写入 file_tags / files.tags 前统一调用。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        for t in tag_lineage(raw):
            if t not in seen:
                seen.add(t)
                out.append(t)
    return out


def lookup_tag_aliases(conn: sqlite3.Connection, tags) -> list[str]:
    """把一组标签按 tag_aliases 映射（src → target），未命中的原样保留。

    供 A→B 同步 / 导入写 file_tags 前调用：用户迁级后的 caption 旧标签先改到新路径，
    再做 expand_tags，避免平铺旧标签复活（方案 §3.5）。别名表缺失时直接返回原值。
    """
    if not _has_table(conn, "tag_aliases"):
        return list(tags or [])
    mapped: dict[str, str] = {}
    try:
        for src, target in conn.execute("SELECT src, target FROM tag_aliases"):
            mapped[src] = target
    except sqlite3.DatabaseError:
        return list(tags or [])
    return [mapped.get(t, t) for t in (tags or [])]


def write_file_tags(conn: sqlite3.Connection, sha: str, tags) -> list[str]:
    """把一组标签写入 file_tags（展开祖先、去重、INSERT OR IGNORE），并同步 files.tags。

    所有写标签的路径都走这里，保证层级口径一致（方案 §3.2）。返回最终标签列表。
    """
    final = expand_tags(tags)
    for tg in final:
        conn.execute("INSERT OR IGNORE INTO file_tags(sha256, tag) VALUES(?,?)", (sha, tg))
    return final




def resolve_tags(items: list[dict]) -> None:
    """相册（grouped_id 相同）内的所有文件继承该相册的描述与标签。

    收藏里的相册只有首条消息带描述，其余为空，必须按 grouped_id 归组继承。
    没有标签的相册保持空列表，文件依然会被索引，方便后续回填。
    """
    groups: dict[int, dict] = {}
    for it in items:
        gid = it["grouped_id"]
        if gid is None:
            continue
        group = groups.setdefault(gid, {"head": it, "captions": []})
        if it["id"] < group["head"]["id"]:
            group["head"] = it
        if it["caption"]:
            group["captions"].append(it["caption"])

    for group in groups.values():
        texts = list(dict.fromkeys(group["captions"]))
        caption = group["head"]["caption"] or (texts[0] if texts else "")
        tags: list[str] = []
        for text in texts:
            for tag in extract_tags(text):
                if tag not in tags:
                    tags.append(tag)
        group["caption"] = caption
        group["tags"] = tags

    for it in items:
        gid = it["grouped_id"]
        if gid is None:
            it["tags"] = extract_tags(it["caption"])
        else:
            group = groups[gid]
            it["caption"] = group["caption"]
            it["tags"] = list(group["tags"])


# --------------------------------------------------------------------------- #
# 媒体库（下载目录）管理
# 每个库是一个自洽目录：<库路径>/index.sqlite、media/、messages.jsonl。
# 库列表与活跃库保存在 config.json（与 api 凭据同文件，读-改-写不丢字段）。
# --------------------------------------------------------------------------- #
DEFAULT_LIBRARY_NAME = "默认下载"
_LIB_LOCK = threading.Lock()


def default_library_path() -> Path:
    return BASE_DIR / "downloads"


def normalize_lib_path(p: str | Path) -> Path:
    """归一化库路径：展开 ~ 并解析为绝对路径。"""
    return Path(p).expanduser().resolve()


def _seed_libraries(cfg: dict) -> bool:
    """首次使用时，把现有的 ./downloads 注册为默认库，已有数据无缝保留。

    返回是否新建了库——新建必须立刻落盘，否则每次调用都会重新生成一个随机库 id，
    导致同一次运行里 /api/files 与 /thumb/<lib>/... 对不上（缩略图全部 404）。
    """
    seeded = False
    libs = cfg.get("libraries")
    if not libs:
        libs = [{
            "id": uuid.uuid4().hex[:8],
            "name": DEFAULT_LIBRARY_NAME,
            "path": str(default_library_path()),
        }]
        cfg["libraries"] = libs
        seeded = True
    active = cfg.get("active_library")
    if not active or not any(l["id"] == active for l in libs):
        cfg["active_library"] = libs[0]["id"]
    return seeded


def load_libraries() -> tuple[list[dict], str]:
    """返回 (库列表, 活跃库 id)。首次调用自动种子默认库。"""
    with _LIB_LOCK:
        cfg = load_media_config()
        changed = _seed_libraries(cfg)
        # 归一化回写（路径可能是历史相对路径），只在需要时写盘
        for lib in cfg["libraries"]:
            np = str(normalize_lib_path(lib["path"]))
            if lib["path"] != np:
                lib["path"] = np
                changed = True
        if changed or "libraries" not in cfg or "active_library" not in cfg:
            save_media_config(cfg)
        return list(cfg["libraries"]), cfg["active_library"]


def save_libraries(libs: list[dict], active_id: str) -> None:
    with _LIB_LOCK:
        cfg = load_media_config()
        cfg["libraries"] = libs
        cfg["active_library"] = active_id
        save_media_config(cfg)


def get_library(lib_id: str) -> dict | None:
    libs, _ = load_libraries()
    for lib in libs:
        if lib["id"] == lib_id:
            return lib
    return None


def active_library() -> dict:
    libs, active_id = load_libraries()
    for lib in libs:
        if lib["id"] == active_id:
            return lib
    return libs[0]


def library_out_dir(lib: dict) -> Path:
    return normalize_lib_path(lib["path"])


def library_db_path(lib: dict) -> Path:
    """库的 B 库（media.sqlite）路径——媒体端浏览/打标/归档读写此处。"""
    return library_out_dir(lib) / MEDIA_DB_NAME


def library_index_db_path(lib: dict) -> Path:
    """库的 A 库（index.sqlite）路径——下载流水与判重读写此处。"""
    return library_out_dir(lib) / DB_NAME


def library_id_for_dir(out_dir: Path) -> str:
    """按目录反查库 ID（CLI 命名用）；找不到时退回目录名。"""
    target = normalize_lib_path(out_dir)
    libs, _ = load_libraries()
    for lib in libs:
        try:
            if library_out_dir(lib) == target:
                return lib.get("id") or out_dir.name
        except Exception:
            continue
    return out_dir.name


def _ensure_writable(out_dir: Path) -> None:
    """创建目录并写一个临时文件确认可写，失败抛 ValueError。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    probe = out_dir / f".write_test_{uuid.uuid4().hex}.tmp"
    try:
        probe.write_text("ok", encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"目录不可写：{exc}") from exc
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


def add_library(name: str, path: str) -> dict:
    """新增一个库。校验绝对路径、去重、创建并测试可写。返回新库对象。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("请填写库名称")
    if not path or not str(path).strip():
        raise ValueError("请填写下载目录路径")
    out_dir = normalize_lib_path(path)
    if not out_dir.is_absolute():
        raise ValueError("目录必须是绝对路径，例如 D:\\Telegram\\工作")
    with _LIB_LOCK:
        cfg = load_media_config()
        _seed_libraries(cfg)
        existing = {normalize_lib_path(l["path"]) for l in cfg["libraries"]}
        if out_dir in existing:
            raise ValueError("该目录已在库列表中")
        _ensure_writable(out_dir)
        lib = {"id": uuid.uuid4().hex[:8], "name": name, "path": str(out_dir)}
        cfg["libraries"].append(lib)
        save_media_config(cfg)
        return lib


def activate_library(lib_id: str) -> None:
    libs, _ = load_libraries()
    if not any(l["id"] == lib_id for l in libs):
        raise ValueError("库不存在")
    with _LIB_LOCK:
        cfg = load_media_config()
        cfg["active_library"] = lib_id
        save_media_config(cfg)


def remove_library(lib_id: str) -> None:
    """仅从注册表移除（不删磁盘文件）。不允许删活跃库或最后一个库。"""
    with _LIB_LOCK:
        cfg = load_media_config()
        _seed_libraries(cfg)
        libs = cfg["libraries"]
        if len(libs) <= 1:
            raise ValueError("至少保留一个库")
        if cfg.get("active_library") == lib_id:
            raise ValueError("不能删除当前活跃库，请先切换")
        cfg["libraries"] = [l for l in libs if l["id"] != lib_id]
        save_media_config(cfg)


def library_move_conflict(src_dir: Path, dst_dir: Path) -> str | None:
    """换目录前的物理校验：返回冲突原因，可移动时返回 None。

    只校验「不动文件」的前提下能确定的问题；真正的搬移在 move_library_dir 里做。
    """
    src_dir = normalize_lib_path(src_dir)
    dst_dir = normalize_lib_path(dst_dir)
    if src_dir == dst_dir:
        return None
    try:
        src_dir.relative_to(dst_dir)
        return "目标目录不能是当前库目录的上级目录"
    except ValueError:
        pass
    try:
        dst_dir.relative_to(src_dir)
        return "目标目录不能位于当前库目录内部"
    except ValueError:
        pass
    if dst_dir.exists():
        if not dst_dir.is_dir():
            return f"目标路径已存在同名文件：{dst_dir}"
        if any(dst_dir.iterdir()):
            return f"目标目录非空：{dst_dir}（请换一个不存在的目录）"
    return None


def move_library_dir(src_dir: Path, dst_dir: Path) -> None:
    """把库目录整体搬到新位置（同卷 os.replace 秒完，跨卷自动退化为复制+删除）。"""
    src_dir = normalize_lib_path(src_dir)
    dst_dir = normalize_lib_path(dst_dir)
    if src_dir == dst_dir:
        return
    conflict = library_move_conflict(src_dir, dst_dir)
    if conflict:
        raise ValueError(conflict)
    dst_dir.parent.mkdir(parents=True, exist_ok=True)
    # 已存在的空目录先删掉，否则 shutil.move 会退化成 dst/<src 名> 的多套一层
    if dst_dir.exists() and dst_dir.is_dir() and not any(dst_dir.iterdir()):
        try:
            dst_dir.rmdir()
        except OSError:
            pass
    try:
        os.replace(src_dir, dst_dir)
        return
    except OSError:
        pass  # 跨卷 / 目标仍存在等情况，走复制
    try:
        shutil.move(str(src_dir), str(dst_dir))
    except OSError as exc:
        raise ValueError(f"目录移动失败：{exc}") from exc


def update_library(lib_id: str, name: str | None = None, path: str | None = None,
                   move_files: bool = False) -> dict:
    """编辑库：改名和/或换目录。返回更新后的库对象。

    - 只改 name 时不动磁盘。
    - 改 path 但不移动文件：只改登记路径（用于库目录已被手工挪走、或指向另一份同名库）。
    - 改 path 且 move_files=True：先把库目录整体搬到新路径，成功后才改登记。
    改名不影响库 id，因此数据库内的相对路径无需任何改动。
    """
    with _LIB_LOCK:
        cfg = load_media_config()
        _seed_libraries(cfg)
        lib = next((l for l in cfg["libraries"] if l["id"] == lib_id), None)
        if lib is None:
            raise ValueError("库不存在")
        new_name = (name or "").strip() or lib["name"]
        old_dir = normalize_lib_path(lib["path"])
        new_dir = old_dir
        do_move = False
        path_changed = False
        if path is not None and str(path).strip():
            new_dir = normalize_lib_path(path)
            if not new_dir.is_absolute():
                raise ValueError("目录必须是绝对路径，例如 D:\\Telegram\\工作")
            path_changed = new_dir != old_dir
            if path_changed:
                for other in cfg["libraries"]:
                    if other["id"] == lib_id:
                        continue
                    if normalize_lib_path(other["path"]) == new_dir:
                        raise ValueError(f"该目录已被库「{other['name']}」占用")
                do_move = bool(move_files)
                if do_move:
                    conflict = library_move_conflict(old_dir, new_dir)
                    if conflict:
                        raise ValueError(conflict)
                    if not old_dir.exists():
                        raise ValueError(f"当前库目录不存在，无法移动：{old_dir}")
                elif new_dir.exists() and not new_dir.is_dir():
                    raise ValueError(f"目标路径已存在同名文件：{new_dir}")
    # 磁盘操作放在锁外，避免长时间占用库注册表锁
    if do_move:
        move_library_dir(old_dir, new_dir)
    elif path_changed:
        _ensure_writable(new_dir)
    with _LIB_LOCK:
        cfg = load_media_config()
        _seed_libraries(cfg)
        lib = next((l for l in cfg["libraries"] if l["id"] == lib_id), None)
        if lib is None:
            raise ValueError("库不存在")
        lib["name"] = new_name
        lib["path"] = str(new_dir)
        save_media_config(cfg)
        return dict(lib)


# --------------------------------------------------------------------------- #
# 库解析 / 连接 / 日期工具（两端共用；拆仓后下载端只依赖本层）
# --------------------------------------------------------------------------- #
def resolve_library(library_param: str | None) -> tuple[dict | None, bool]:
    """根据请求参数返回 (库, 是否聚合全部库)。'all' 表示聚合。"""
    if library_param == "all":
        return None, True
    if library_param:
        lib = get_library(library_param)
        if lib is not None:
            return lib, False
    return active_library(), False


def online_libraries() -> list[dict]:
    """磁盘上存在的库（聚合查询只遍历这些，离线移动盘自动跳过）。

    正在加密（迁移）中的库也跳过：它此刻媒体与 B 库可能一新一旧，不能参与聚合。
    单库查询不走这里，由 vault 运行时抛 VaultBusy → 423。
    """
    libs, _ = load_libraries()
    return [l for l in libs
            if library_out_dir(l).exists()
            and not (vault_runtime is not None
                     and vault_runtime.is_sealing(library_out_dir(l)))]


def library_snapshot() -> dict:
    """给 /api/libraries 用：带 active / exists 标记。"""
    libs, active_id = load_libraries()
    out = []
    for l in libs:
        d = dict(l)
        d["active"] = (l["id"] == active_id)
        d["exists"] = library_out_dir(l).exists()
        out.append(d)
    return {"libraries": out, "active": active_id}




# 兼容旧名（media_service / server 曾用私有名 _connect，重导出前保留别名）。








def lan_addresses() -> list[str]:
    """返回本机可用的局域网 IPv4 地址，用于启动时提示其他设备访问。"""
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:
        # 不发包，仅让系统选出默认出口网卡的地址（多网卡/主机名解析不全时兜底）
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    ips.discard("127.0.0.1")
    ips = {ip for ip in ips if not ip.startswith("127.")}
    # 169.254.* 是链路本地地址（网线没插好/无 DHCP），有正常地址时不展示。
    routable = sorted(ip for ip in ips if not ip.startswith("169.254."))
    return routable or sorted(ips)


# --------------------------------------------------------------------------- #
# 索引库
# --------------------------------------------------------------------------- #
def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _migrate_files_table(conn: sqlite3.Connection, full: bool = True) -> None:
    """老库升级：files 由「sha256 主键」改为「path 主键」，允许一条内容对应多个路径。

    老版本按内容去重，同一份内容只留一行；新版本每份文件（每条消息的路径）各一行，
    相同内容在磁盘上用硬链接共享。迁移只重建表结构，不动磁盘文件。
    full=True 走 B 全量补齐（含业务列）；full=False 走 A，仅补身份列。
    """
    info = conn.execute("PRAGMA table_info(files)").fetchall()
    existing = {row[1] for row in info}
    # 老库补列：音视频时长、媒体宽高、转发来源、音频元数据（身份列，A/B 都需要）
    identity_cols = (
        ("duration", "INTEGER"),
        ("width", "INTEGER"), ("height", "INTEGER"),
        ("forward_from", "TEXT"), ("forward_from_id", "INTEGER"),
        ("forward_date", "TEXT"), ("performer", "TEXT"), ("title", "TEXT"),
        ("remote_unique_id", "TEXT"),
    )
    # 业务列只补给 B；A 库不补（保持仅身份列，杜绝业务写入）
    business_cols = (
        ("state", "TEXT DEFAULT 'local'"), ("archive_id", "TEXT"),
        ("source", "TEXT DEFAULT 'telegram'"),
        ("thumb_state", "TEXT"), ("thumb_source", "TEXT"), ("thumb_error", "TEXT"),
    )
    for col, decl in identity_cols + (business_cols if full else ()):
        if col not in existing:
            conn.execute(f"ALTER TABLE files ADD COLUMN {col} {decl}")
            existing.add(col)
    if full:
        # 历史行没有 source（老库）或为 NULL：回填为 telegram（下载器写入的历史流水）。
        conn.execute(
            "UPDATE files SET source=? WHERE source IS NULL OR source=''", (SOURCE_TELEGRAM,))
    info = conn.execute("PRAGMA table_info(files)").fetchall()
    pk_cols = [row[1] for row in info if row[5]]
    if pk_cols != ["sha256"]:
        return
    rebuild_cols = [c for c in _FILES_COLUMNS if c in existing]
    columns = ",".join(rebuild_cols)
    ddl = _FILES_TABLE_DDL if full else _A_FILES_TABLE_DDL
    conn.executescript(
        f"""
        ALTER TABLE files RENAME TO files_old;
        {ddl}
        INSERT INTO files({columns}) SELECT {columns} FROM files_old;
        DROP TABLE files_old;
        {_FILES_INDEX_DDL}
        """
    )








def _migrate_dup_tag_merges(conn: sqlite3.Connection) -> None:
    """老库补 dup_tag_merges 的 prev_tags / merged_tags 列（双向标签合并撤销用）。

    表由 B_SCHEMA 的 CREATE TABLE IF NOT EXISTS 建好，老表缺列时 ALTER 补齐。
    只加列不改已有行，无需升 SCHEMA_VERSION（A 库零改动，语义向后兼容）。
    """
    if not _has_table(conn, "dup_tag_merges"):
        return
    cols = {row[1] for row in conn.execute("PRAGMA table_info(dup_tag_merges)")}
    for col in ("prev_tags", "merged_tags"):
        if col not in cols:
            conn.execute(f"ALTER TABLE dup_tag_merges ADD COLUMN {col} TEXT")


def open_a_db(path: Path) -> sqlite3.Connection:
    """打开 A 库（index.sqlite）：下载流水——仅身份列 files + 判重索引 + deleted_messages。

    媒体端在迁移/同步等只读或补齐场景偶尔需要开 A；A 库仍由下载端写入，
    此处只按 A_SCHEMA 结构建库，不涉及任何业务列。

    V-20：只接受 index.sqlite（A 库角色断言）——A 库在加密库内按设计保持明文，
    误传 media.sqlite 会以明文打开加密库路径并触发建表。
    """
    path = Path(path)
    if path.name.lower() != "index.sqlite":
        raise ValueError(f"open_a_db 只接受 index.sqlite，收到: {path.name}")
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.DatabaseError:
        pass
    try:
        _check_schema_version(conn, "index.sqlite(A)")
        conn.executescript(_A_FILES_TABLE_DDL + _FILES_INDEX_DDL + _DELETED_MESSAGES_DDL)
        _migrate_files_table(conn, full=False)
        conn.executescript(_FILES_DEDUP_INDEX_DDL)
        _stamp_schema_version(conn)
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return conn


def open_db(path: Path) -> sqlite3.Connection:
    """打开 B 库（media.sqlite）：全量业务 Schema。

    兼容别名：历史调用方与单测用 open_db 打开单库（=B 全量），行为与拆分前一致。
    新代码：媒体端用 open_b_db，下载端用 open_a_db。
    """
    return open_b_db(path)


def open_b_db(path: Path) -> sqlite3.Connection:
    """打开 B 库（media.sqlite）：files 全量列 + 业务表（file_tags/archives/tag_versions/
    deleted_messages）。媒体端独占维护。

    加密库（库根有 .vault 且文件已 SQLCipher 化）自动走 vault 连接；未解锁抛 VaultLocked，
    绝不回落到明文读取（方案 §6 不可自动降级）。
    """
    if vault_runtime is not None and vault_runtime.is_sealing(path):
        # 加密中的库可能「媒体已密文、B 库还明文」，此时哪条连接都读到不一致数据
        from vault.vaultstore import VaultBusy
        raise VaultBusy(f"媒体库正在加密中: {path}")
    if vault_runtime is not None and vault_runtime.root_of(path) is not None:
        # 方案 §5.8 + V-06：库内 B 库必须先解锁；锁定状态下绝不打开（含迁移中的半状态），
        # 避免「.vault 存在但服务回落明文读」的降级路径。
        conn = vault_runtime.open_db(path, timeout=10)
        try:
            _upgrade_b_schema(conn)
        except BaseException:
            conn.close()
            raise
        return conn
    conn = sqlite3.connect(path, timeout=10)
    try:  # WAL：多进程读时不互相等锁
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.DatabaseError:
        pass  # 网络盘 / 只读介质不支持 WAL，退回默认模式
    try:
        _upgrade_b_schema(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _upgrade_b_schema(conn) -> None:
    """B 库结构升级（明文/加密连接共用；sqlcipher 连接同样支持 executescript）。"""
    _check_schema_version(conn, "media.sqlite(B)")
    conn.executescript(B_SCHEMA)
    _migrate_files_table(conn, full=True)
    _migrate_dup_tag_merges(conn)
    conn.executescript(_FILES_DEDUP_INDEX_DDL)  # 补列后再建判重索引
    _stamp_schema_version(conn)
    conn.commit()


def connect_read(db_path: Path) -> sqlite3.Connection:
    """浏览/查询用的轻连接：加密库走 SQLCipher，明文库与 connect_db 完全等价。

    media_service 里的 `_connect` 指向本函数（连接层按库判定，方案 §2.2）。
    """
    # 加密中的库：媒体与 B 库可能一新一旧，任何查询都必须拒绝（→ 409 sealing）
    if vault_runtime is None:
        return connect_db(db_path)
    # V-20：is_sealing 对新连接也须拒绝；V-06：是否加密库按库根判定（不按文件头）
    if vault_runtime.is_sealing(db_path):
        from vault.vaultstore import VaultBusy
        raise VaultBusy(f"媒体库正在加密中: {db_path}")
    if vault_runtime.root_of(db_path) is not None:
        return vault_runtime.open_db(db_path, timeout=5)
    return connect_db(db_path)




def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone() is not None
    except sqlite3.DatabaseError:
        return False


def _files_columns(conn: sqlite3.Connection) -> set[str]:
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(files)")}
    except sqlite3.DatabaseError:
        return set()


def _link_duplicate(conn: sqlite3.Connection, out_dir: Path, target: Path,
                    rel: str, sha: str, require_sealed: bool = False) -> bool:
    """库内已有同哈希文件时，把 target 换成指向它的硬链接，磁盘只保留一份数据。

    保留规则（借鉴 compress_archive/dedup_clean 的“保留一份”思路）：保留最早入库的
    那条消息路径（msg_id 最小），当前文件改建成它的硬链接。
    先建临时链接再删原文件，任何一步失败都保持独立副本，不会丢数据。
    硬链接只支持同卷（NTFS/ReFS），FAT32/exFAT/网络盘会失败并退化为保留副本。

    require_sealed=True（加密库）：源文件必须已是密文，否则会把明文链进加密库
    （方案 §5.2）。此时拒绝该源，交回调用方走「就地加密」。
    """
    rows = conn.execute(
        "SELECT path FROM files WHERE sha256=? AND path<>? ORDER BY msg_id LIMIT 20",
        (sha, rel),
    ).fetchall()
    for row in rows:
        source = out_dir / row[0]
        tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex[:6]}.link")
        try:
            if not source.is_file():
                continue  # 源文件被手工删掉了，换下一条记录
            if require_sealed and not vault_runtime.is_vault_file(source):
                continue  # 加密库内不可链到明文源
            if target.stat().st_ino == source.stat().st_ino:
                return False  # 已经是同一份数据的硬链接
            os.link(source, tmp)
            target.unlink()
            tmp.replace(target)
            return True
        except OSError:
            tmp.unlink(missing_ok=True)
            return False
    return False



def _files_has(conn: sqlite3.Connection, col: str) -> bool:
    """该 files 表是否有某列——用于区分 A（仅身份列）与 B（全量）。"""
    try:
        return col in {row[1] for row in conn.execute("PRAGMA table_info(files)")}
    except sqlite3.DatabaseError:
        return False


async def index_file(conn: sqlite3.Connection, out_dir: Path, target: Path, rel: str,
                     item: dict, lock: asyncio.Lock | None = None,
                     sha_hint: str | None = None) -> tuple[str, bool] | None:
    """按内容哈希入库，并在库内用硬链接复用相同内容。

    返回 (内容 sha256, 是否判重命中) 或 None（文件读不到/写入失败）；
    调用方可用 sha 生成按内容去重的缩略图文件名，用判重标记统计“重复 vs 有效新增”。
    判重按“库内已有同 sha 的其它 path”计，硬链接建链失败（跨盘/网络盘）也算命中。

    sha_hint：已知内容 sha（判重克隆分支），传了就不必全文件重读哈希。

    自适应 A/B：A 库（无 state 列）只写身份列、不碰 file_tags；B 库写全量并维护
    file_tags/tags/state。下载端连 A，归档/导入端连 B。
    """
    full = _files_has(conn, "state")
    vaulted = vault_runtime is not None and vault_runtime.is_vaulted(target)
    try:
        if vaulted and vault_runtime.is_vault_file(target):
            # 方案 §5.4：加密库的 size/mtime 一律按明文语义取（密文 stat 与 B 库列永不相等，
            # 幂等快路径会永远不命中，进而每次重导都全量重算哈希）
            plain_bytes, plain_mtime = vault_runtime.plain_stat(target)
        else:
            # 尚未加密的明文目标（导入收口前 / 豁免目录）：直接取 stat。
            # V-09 的 plain_stat 对「加密库内明文」fail-closed，这里不能调用它。
            stat = target.stat()
            plain_bytes, plain_mtime = stat.st_size, stat.st_mtime
    except OSError:
        return None

    if full and _files_has(conn, "archive_id"):
        row = conn.execute(
            "SELECT sha256, archive_id FROM files WHERE path=? AND size=? AND mtime=?",
            (rel, plain_bytes, plain_mtime),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT sha256 FROM files WHERE path=? AND size=? AND mtime=?",
            (rel, plain_bytes, plain_mtime),
        ).fetchone()
    if row:
        sha = row[0]
    elif sha_hint:
        sha = sha_hint
    elif vaulted and vault_runtime.is_vault_file(target):
        # 方案 §5.2：绝不对密文求哈希（会污染 sha256 列 → 判重失效、缩略图找不到、
        # 按组删除误判）。没有 sha_hint 时走「解密流求明文 sha」。
        sha = await asyncio.to_thread(vault_runtime.sha256_plain_file, target)
    else:
        # 明文目标（导入收口前 / 豁免目录）：直接按文件求哈希，
        # 加密库内的明文不能走 sha256_plain_file（V-08 fail-closed）。
        sha = await asyncio.to_thread(sha256_file, target)
    # 重新入库意味着本地已有完整文件，状态回归 local；归档包归属保留以便追溯
    archive_id = row[1] if (full and row and len(row) > 1) else None

    # 判重口径：库内已有同 sha 的其它 path，或本 path 已以同 sha 入库过（幂等重导）
    dup = False
    if sha:
        if row is not None and row[0] == sha:
            dup = True
        else:
            dup = conn.execute(
                "SELECT 1 FROM files WHERE sha256=? AND path<>? LIMIT 1", (sha, rel)
            ).fetchone() is not None

    async def write() -> bool:
        # 加密库的 ingest 收口（方案 §4.2、§5.2）：判重命中就链到已有密文对象，
        # 否则就地加密。绝不让明文留在库内，也绝不对密文求哈希。
        # 注意：查库与建链留在当前线程（SQLCipher 连接有线程亲和），只有加密进线程。
        if vaulted:
            linked = _link_duplicate(conn, out_dir, target, rel, sha, True)
            if not linked:
                await asyncio.to_thread(
                    vault_runtime.encrypt_if_vaulted, target, sha_hint=sha)
        else:
            _link_duplicate(conn, out_dir, target, rel, sha)
        try:  # 硬链接后 mtime 变成源文件的，重新取一次用于下次复用哈希
            final = target.stat()
        except OSError:
            return False
        if vaulted and vault_runtime.is_vault_file(target):
            # 方案 §5.4：size/mtime 两列写明文语义值
            size, mtime = vault_runtime.plain_stat(target)
        else:
            # 明文目标（encrypt_if_vaulted 未命中，例如豁免目录）直接取 stat
            size, mtime = final.st_size, final.st_mtime
        # 重试/补缩略图等场景条目可能没带时长，保留索引里已有的值
        duration = item.get("duration")
        if duration is None:
            old = conn.execute("SELECT duration FROM files WHERE path=?", (rel,)).fetchone()
            duration = old[0] if old else None
        if not full:  # A 库：仅身份列，无 tags/state/archive_id/file_tags
            conn.execute(
                "INSERT OR REPLACE INTO files(sha256,path,name,size,duration,mime,kind,msg_id,"
                "grouped_id,caption,date,mtime,indexed_at,width,height,forward_from,"
                "forward_from_id,forward_date,performer,title,remote_unique_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sha, rel, item["file_name"], size, duration,
                    item["mime"], item["kind"],
                    item["id"], item["grouped_id"], item["caption"],
                    item["date"], mtime, datetime.now(timezone.utc).isoformat(),
                    item.get("width"), item.get("height"),
                    item.get("forward_from"), item.get("forward_from_id"),
                    item.get("forward_date"), item.get("performer"), item.get("title"),
                    item.get("remote_unique_id"),
                ),
            )
            return True
        write_file_tags(conn, sha, item["tags"])
        # 以 file_tags 为准确认最终标签，保留浏览页手动打过的标签
        tags = [r[0] for r in conn.execute(
            "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", (sha,))]
        # 同一内容的其它硬链接路径也同步成同一组标签，避免同内容不同标签
        conn.execute("UPDATE files SET tags=? WHERE sha256=?", (",".join(tags), sha))
        conn.execute(
            "INSERT OR REPLACE INTO files(sha256,path,name,size,duration,mime,kind,msg_id,grouped_id,"
            "caption,tags,date,mtime,indexed_at,width,height,forward_from,forward_from_id,"
            "forward_date,performer,title,state,archive_id,source,remote_unique_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                sha, rel, item["file_name"], size, duration,
                item["mime"], item["kind"],
                item["id"], item["grouped_id"], item["caption"], ",".join(tags),
                item["date"], mtime, datetime.now(timezone.utc).isoformat(),
                item.get("width"), item.get("height"),
                item.get("forward_from"), item.get("forward_from_id"),
                item.get("forward_date"), item.get("performer"), item.get("title"),
                FILE_STATE_LOCAL, archive_id, item.get("source") or SOURCE_TELEGRAM,
                item.get("remote_unique_id"),
            ),
        )
        return True

    if lock is None:
        ok = await write()
    else:
        async with lock:
            ok = await write()
    return (sha, dup) if ok else None


def index_text(conn: sqlite3.Connection, item: dict) -> None:
    """把文本消息收录进 files 表（path 用 @text/<msg_id> 占位，不写磁盘文件）。

    下载时勾了 text 的消息在浏览页也能看到，不再出现「下了却看不到」。
    自适应 A/B：A 库（无 state 列）只写身份列、不碰 file_tags；B 库写全量。
    """
    text = item.get("text") or item.get("caption") or ""
    raw = text.encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    full = _files_has(conn, "state")
    if not full:
        conn.execute(
            "INSERT OR REPLACE INTO files(sha256,path,name,size,duration,mime,kind,msg_id,"
            "grouped_id,caption,date,mtime,indexed_at,width,height,forward_from,"
            "forward_from_id,forward_date,performer,title) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sha, f"@text/{item['id']}", None, len(raw), None, "text/plain", "text",
             item["id"], item["grouped_id"], item["caption"],
             item["date"], None, datetime.now(timezone.utc).isoformat(),
             item.get("width"), item.get("height"),
             item.get("forward_from"), item.get("forward_from_id"),
             item.get("forward_date"), item.get("performer"), item.get("title")),
        )
        return
    write_file_tags(conn, sha, item["tags"])
    # 同 index_file：手动打的标签也要保留在 files.tags 里（搜索与展示都读它）
    tags = [r[0] for r in conn.execute(
        "SELECT tag FROM file_tags WHERE sha256=? ORDER BY rowid", (sha,))]
    conn.execute("UPDATE files SET tags=? WHERE sha256=?", (",".join(tags), sha))
    conn.execute(
        "INSERT OR REPLACE INTO files(sha256,path,name,size,duration,mime,kind,msg_id,grouped_id,"
        "caption,tags,date,mtime,indexed_at,width,height,forward_from,forward_from_id,"
        "forward_date,performer,title,state,archive_id,source) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sha, f"@text/{item['id']}", None, len(raw), None, "text/plain", "text",
         item["id"], item["grouped_id"], item["caption"], ",".join(tags),
         item["date"], None, datetime.now(timezone.utc).isoformat(),
         item.get("width"), item.get("height"),
         item.get("forward_from"), item.get("forward_from_id"),
         item.get("forward_date"), item.get("performer"), item.get("title"),
         FILE_STATE_LOCAL, None, item.get("source") or SOURCE_TELEGRAM),
    )


# --------------------------------------------------------------------------- #
# 云端删除（读者）——写入端 mark_remote_deleted 留在下载器
# --------------------------------------------------------------------------- #
def is_remote_deleted(conn: sqlite3.Connection, msg_id: int) -> bool:
    """该消息是否已被我们从 Telegram 收藏里删掉（表不存在时视为未删）。"""
    try:
        row = conn.execute("SELECT 1 FROM deleted_messages WHERE msg_id=?",
                           (int(msg_id),)).fetchone()
        return row is not None
    except sqlite3.DatabaseError:
        return False


# --------------------------------------------------------------------------- #
# 删除（导出 mv / 手动删除共用）——一切以内容 sha256 为单位
# --------------------------------------------------------------------------- #
class DependencyError(Exception):
    """可选依赖缺失（如 Send2Trash）。缺失时一律报错，绝不降级成永久删除。"""


def require_send2trash() -> None:
    """预检 Send2Trash 依赖；缺失直接抛 DependencyError，不做任何动作。"""
    try:
        from send2trash import send2trash  # noqa: F401
    except ImportError as exc:
        raise DependencyError(
            "未安装 Send2Trash，无法移入回收站（请 pip install Send2Trash）。"
            "已拒绝执行，未删除任何文件。") from exc


def send_to_trash(paths: list[str]) -> tuple[list[str], list[dict]]:
    """把路径移入回收站。缺 send2trash 直接报错，绝不回退成 os.remove（永久删除）。

    返回 (已移动路径, 失败明细)；缺依赖抛 DependencyError 且一个文件都不动。
    """
    require_send2trash()
    from send2trash import send2trash  # 可选依赖
    moved: list[str] = []
    failed: list[dict] = []
    for p in paths:
        try:
            send2trash(p)
            moved.append(p)
        except OSError as exc:
            failed.append({"path": p, "error": str(exc)})
    return moved, failed


_RESTORE_VERB_WORDS = ("restore", "还原", "還原", "復元", "wiederherstellen",
                       "restaurer")


def _recycle_item_paths(folder, item) -> list[str]:
    """取回收站条目的「原始路径」候选：Shell 的 Path，以及原位置+文件名。"""
    cands: list[str] = []
    try:
        cands.append(item.Path)
    except Exception:      # COM 取不到 Path 时只靠原位置拼
        pass
    try:
        loc = folder.GetDetailsOf(item, 1)      # 列 1 = 原位置
        name = item.Name
        if loc and name:
            cands.append(os.path.join(loc, name))
    except Exception:
        pass
    return [c for c in cands if c]


def _invoke_restore_verb(item) -> bool:
    """调用回收站条目的「还原」动词；动词名随系统语言变化，按关键词匹配。"""
    try:
        for verb in item.Verbs():
            name = (verb.Name or "").replace("&", "").strip().lower()
            if any(w in name for w in _RESTORE_VERB_WORDS):
                verb.DoIt()
                return True
    except Exception:
        pass
    return False


def restore_from_trash(paths: list[str]) -> tuple[list[str], list[dict]]:
    """把回收站里的指定原始路径还原回原位。仅 Windows，依赖 pywin32。

    返回 (已还原路径, 失败明细)。按原始完整路径精确匹配条目，找不到或没有
    「还原」动作一律计入失败并说明原因，绝不移动无关文件。
    """
    if os.name != "nt":
        raise DependencyError("从回收站还原仅支持 Windows。")
    try:
        import pythoncom
        import win32com.client
    except ImportError as exc:
        raise DependencyError(
            "未安装 pywin32，无法从回收站还原（请 pip install pywin32）。"
            "已拒绝执行，未改动任何文件。") from exc
    wanted = {str(Path(p)).lower(): p for p in paths}
    restored: list[str] = []
    failed: list[dict] = []
    pythoncom.CoInitialize()
    try:
        folder = win32com.client.Dispatch("Shell.Application").Namespace(0x0A)
        if folder is None:
            raise DependencyError("无法打开回收站。")
        pending = dict(wanted)
        for item in folder.Items():
            hit = next((pending[k] for k in
                        (str(Path(c)).lower() for c in _recycle_item_paths(folder, item))
                        if k in pending), None)
            if hit is None:
                continue
            pending.pop(str(Path(hit)).lower(), None)
            if _invoke_restore_verb(item):
                restored.append(hit)
            else:
                failed.append({"path": hit, "error": "该回收站条目没有可用的「还原」动作"})
        for src in pending.values():
            failed.append({"path": src, "error": "回收站中未找到该文件（可能已清空）"})
    finally:
        pythoncom.CoUninitialize()
    return restored, failed


_BUSINESS_TABLES_BY_SHA = ("file_tags", "collection_files", "visual_sigs",
                           "dup_decisions", "dup_groups")


def purge_contents(conn: sqlite3.Connection, lib_root: Path, shas: list[str], *,
                   permanent: bool = False, emit=None) -> dict:
    """按内容 sha 删除：本库全部 path + .thumbs/<sha>.thumb + B 库业务行。

    - 顺序：先删盘（回收站或 unlink）→ 再删 B 行；删盘失败的内容保留行并计入 failed。
    - 只删 B 库；A 库只读不动（删后下载端视为已归档，不会自动重下）。
    - 清 files / file_tags / collection_files / visual_sigs / dup_decisions / dup_groups；
      tag_versions / tag_aliases / archives 保留（属标签体系与归档账本，不在本动作范围）。
    - 不写 dup_decisions、不动标签体系：这是用户主动删除，不是判重决定。
    """
    lib_root = Path(lib_root)
    uniq = [s for s in dict.fromkeys((x or "").strip().lower() for x in shas) if s]
    result = {"removed_paths": 0, "removed_thumbs": 0, "shas": [], "freed": 0,
              "failed": []}
    if not uniq:
        return result
    total = len(uniq)
    for idx, sha in enumerate(uniq, 1):
        if emit:
            emit(idx, total)
        rows = conn.execute("SELECT path, size FROM files WHERE sha256=?", (sha,)).fetchall()
        file_paths: list[str] = []
        freed = 0
        for r in rows:
            fp = lib_root / r["path"]
            if fp.is_file():
                file_paths.append(str(fp))
                freed += int(r["size"] or 0)
        thumb = thumb_path(lib_root, sha)
        thumb_real = str(thumb) if thumb.is_file() else ""

        # 阶段 1：先删盘（含缩略图）。缺 Send2Trash 时在动任何文件前就抛错。
        targets = file_paths + ([thumb_real] if thumb_real else [])
        failed: list[dict] = []
        if targets:
            if permanent:
                for p in targets:
                    try:
                        os.remove(p)
                    except OSError as exc:
                        failed.append({"path": p, "error": str(exc)})
            else:
                _, failed = send_to_trash(targets)
        if failed:
            # 该内容尚有文件未删成功 → 保留 B 行，下次可重试
            result["failed"].extend(failed)
            continue

        # 阶段 2：删 B 行（files + 所有按 sha 关联的业务行）
        conn.execute("DELETE FROM files WHERE sha256=?", (sha,))
        for table in _BUSINESS_TABLES_BY_SHA:
            if _has_table(conn, table):
                conn.execute(f"DELETE FROM {table} WHERE sha256=?", (sha,))
        conn.commit()

        if thumb_real:
            result["removed_thumbs"] += 1
        result["removed_paths"] += len(file_paths)
        result["freed"] += freed
        result["shas"].append(sha)
    return result
