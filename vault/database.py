"""B 库（media.sqlite）的 SQLCipher 连接工厂。

方案 §2.2：`contracts_media.connect_db` 是双端逐字冻结契约，不能改；加密库的连接
一律经由本模块，由业务侧按「库根是否有 .vault」决定走加密连接还是明文连接。

两个必须遵守的实现约束（实测得出，见 docs/vault加密迁移实测报告-test库.md）：
1. `PRAGMA key` 必须在 `journal_mode=WAL` 之前，否则报 file is not a database；
2. `sqlite3.Row` 不能当 sqlcipher 连接的 row_factory（会抛 TypeError），
   必须用 `sqlcipher3.dbapi2.Row`——统一走 ensure_row_factory。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

try:  # 可选依赖：不装 sqlcipher3 时明文库照常工作
    from sqlcipher3 import dbapi2 as _sc
except Exception:  # pragma: no cover - 由 SqlCipherUnavailable 覆盖
    _sc = None

PLAIN_MAGIC = b"SQLite format 3\x00"


class SqlCipherUnavailable(Exception):
    """未安装 sqlcipher3-wheels，无法打开加密库。"""


def available() -> bool:
    return _sc is not None


def cipher_version() -> str | None:
    if _sc is None:
        return None
    conn = _sc.connect(":memory:")
    try:
        return conn.execute("PRAGMA cipher_version").fetchone()[0]
    finally:
        conn.close()


def is_vault_db(path) -> bool:
    """快探：文件头不是明文 SQLite 魔数即为加密库（空/不存在按非加密处理）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(len(PLAIN_MAGIC))
    except OSError:
        return False
    if not head:
        return False
    return head != PLAIN_MAGIC


def _is_sqlcipher_conn(conn) -> bool:
    return type(conn).__module__.split(".")[0] == "sqlcipher3"


def connect(db_path, key_hex: str, *, timeout: float = 5,
            row_factory: bool = True, check_same_thread: bool = False):
    """打开加密 B 库：key → WAL → Row。key_hex 为 db_key 的 hex 串。"""
    if _sc is None:
        raise SqlCipherUnavailable(
            "未安装 sqlcipher3-wheels，无法打开加密库（pip install sqlcipher3-wheels）")
    conn = _sc.connect(str(db_path), timeout=timeout,
                       check_same_thread=check_same_thread)
    try:
        conn.execute(f"PRAGMA key = \"x'{key_hex}'\"")
        try:  # 只读介质/WAL 不支持时不影响打开
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
        # 触发一次真实读，确保 key 正确（错 key 在这里就暴露，不留到业务查询）
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except BaseException:
        conn.close()
        raise
    if row_factory:
        conn.row_factory = _sc.Row
    return conn


def ensure_row_factory(conn) -> None:
    """按连接类型设置对应的 Row 类（sqlite3.Row 用在 sqlcipher 连接上会 TypeError）。"""
    if _is_sqlcipher_conn(conn):
        if _sc is None:  # pragma: no cover
            return
        if conn.row_factory is not _sc.Row:
            conn.row_factory = _sc.Row
    else:
        if conn.row_factory is not sqlite3.Row:
            conn.row_factory = sqlite3.Row


def export_plain(db_path, key_hex: str, dest) -> None:  # pragma: no cover - 迁移/回滚工具
    """把加密库导出成明文库（sqlcipher_export 到 dest）。"""
    if _sc is None:
        raise SqlCipherUnavailable("未安装 sqlcipher3-wheels")
    Path(dest).unlink(missing_ok=True)
    src = _sc.connect(str(db_path))
    try:
        src.execute(f"PRAGMA key = \"x'{key_hex}'\"")
        src.execute("SELECT count(*) FROM sqlite_master").fetchone()
        src.execute(f"ATTACH DATABASE '{Path(dest).as_posix()}' AS plain KEY ''")
        src.execute("SELECT sqlcipher_export('plain')")
        src.execute("DETACH DATABASE plain")
    finally:
        src.close()
