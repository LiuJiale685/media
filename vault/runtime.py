"""保险箱运行时：把 vault 内核接进媒体服务（方案 §5 的服务集成层）。

设计要点（逐条对应方案原文）：
- **按路径判定**：业务代码拿到的是一个文件/库路径，由本模块向上找 `.vault/vault.header`
  判断该路径属于哪个加密库；明文库原样返回 None，零侵入。
- **锁定即拒绝**：库存在 .vault 但未解锁时，`open_db` / `open_media` 一律抛 VaultLocked，
  绝不回落到明文读取（方案 §6「不可自动降级」）。
- **单一收口**：`encrypt_if_vaulted(path)` 让所有写入路径（ingest / 导入 / 同步 / 缩略图 /
  转移）只需在落盘后调一次，不必各自实现加密。
- **B 库连接**：`open_db(db_path)` 按文件头判断是否 SQLCipher 库，密钥取自当前进程内的
  已解锁 VaultStore；`ensure_row_factory` 处理 sqlite3.Row 与 sqlcipher3 Row 的不兼容。
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Optional

from . import database
from .encrypted_io import (EncryptResult, EncryptedFileReader, encrypt_path,
                           replace_with_retry)
from .format import HEADER_LEN, MAGIC, looks_like_vault_file, unpack_header
from .vaultstore import (EXEMPT_DIR_NAMES, VAULT_DIR, VaultBusy, VaultLocked,
                         VaultStore, WrongPassword)

_HEADER = Path(VAULT_DIR) / "vault.header"

_stores: dict[str, VaultStore] = {}
_roots: dict[str, Optional[Path]] = {}   # resolved path str -> 所属库根（None=明文）
_guard = threading.RLock()
# 正在进程内加密（迁移）的库根（resolved str 小写）。此期间该库的 B 库与媒体可能
# 一新一旧，任何业务读写都必须被拒绝（见 VaultBusy）；其它库不受影响。
_sealing: set[str] = set()


def _key_of(root) -> str:
    try:
        return str(Path(root).resolve()).lower()
    except OSError:
        return str(Path(root).absolute()).lower()


def mark_sealing(root) -> None:
    """标记某库进入「加密中」：此后该库的 open_db / open_media 一律抛 VaultBusy。"""
    with _guard:
        _sealing.add(_key_of(root))


def clear_sealing(root) -> None:
    with _guard:
        _sealing.discard(_key_of(root))


def sealing_roots() -> list[str]:
    with _guard:
        return sorted(_sealing)


def is_sealing(path) -> bool:
    """该路径是否落在「正在加密」的库根下。

    用路径前缀判定而不是 root_of：加密进行中 .vault 可能刚建好或还没建好，
    而 root_of 的缓存仍记着「明文」，靠它判断会漏掉这段窗口。
    """
    if not _sealing:
        return False
    try:
        p = str(Path(path).resolve()).lower()
    except OSError:
        p = str(Path(path).absolute()).lower()
    with _guard:
        roots = list(_sealing)
    for r in roots:
        if p == r or p.startswith(r + os.sep):
            return True
    return False


def require_not_sealing(path) -> None:
    """加密中的库一律拒绝读写。注意：B 库转换是迁移的最后一步，此前 B 库仍是明文，
    因此不能只靠「是否加密库」判断，必须查本注册表。"""
    if is_sealing(path):
        raise VaultBusy(f"媒体库正在加密中，暂不可读写: {path}")


def is_vault_db(db_path) -> bool:
    """B 库文件是否已 SQLCipher 化（加密库的 media.sqlite 头不是明文 SQLite 魔数）。"""
    return database.is_vault_db(db_path)


# --------------------------------------------------------------------------- #
# 库根定位
# --------------------------------------------------------------------------- #
def root_of(path) -> Optional[Path]:
    """向上找最近的、含 .vault/vault.header 的祖先目录；没找到返回 None。

    结果按目录缓存（同一目录下成千上万个文件只做一次判断），逐级回填。
    """
    p = Path(path)
    try:
        p = p.resolve()
    except OSError:
        p = p.absolute()
    chain: list[str] = []
    found: Optional[Path] = None
    with _guard:
        cur = p if p.is_dir() else p.parent
        while True:
            key = str(cur)
            if key in _roots:
                found = _roots[key]
                break
            chain.append(key)
            if (cur / _HEADER).is_file():
                found = cur
                break
            if cur.parent == cur:
                found = None
                break
            cur = cur.parent
        for key in chain:
            _roots[key] = found
    return found


def is_vaulted(path) -> bool:
    return root_of(path) is not None


def is_exempt(path) -> bool:
    """方案 §5.5：库根下一层的敏感/工具目录不参与加密（archives/、restore/ 等）。

    只判「相对库根的第一层目录名」，不做深层豁免，避免把 media/archives/ 之类
    的真实媒体目录误豁免。库外路径一律 True（本来就不加密）。
    """
    root = root_of(path)
    if root is None:
        return True
    try:
        rel = Path(path).resolve().relative_to(root)
    except (OSError, ValueError):
        return True
    parts = rel.parts
    if not parts:
        return True
    return parts[0].lower() in EXEMPT_DIR_NAMES


def should_seal(path) -> bool:
    """该路径是否应当被加密：在加密库内 且 不在豁免目录。"""
    return is_vaulted(path) and not is_exempt(path)


def find_roots(base) -> list[Path]:
    """列出 base 及其一层子目录里所有加密库（库注册表刷新用）。"""
    base = Path(base)
    if not base.is_dir():
        return []
    roots: list[Path] = []
    for cand in [base, *[d for d in base.iterdir() if d.is_dir()]]:
        if (cand / _HEADER).is_file():
            roots.append(cand)
    return roots


def store(root) -> VaultStore:
    root = Path(root)
    try:
        key = str(root.resolve())
    except OSError:
        key = str(root.absolute())
    with _guard:
        st = _stores.get(key)
        if st is None:
            st = VaultStore(root)
            _stores[key] = st
        return st


def store_for_path(path) -> Optional[VaultStore]:
    root = root_of(path)
    return store(root) if root is not None else None


# --------------------------------------------------------------------------- #
# 解锁 / 锁定
# --------------------------------------------------------------------------- #
def is_locked(path) -> bool:
    st = store_for_path(path)
    return st is not None and not st.unlocked


def require_unlocked(path) -> None:
    require_not_sealing(path)      # 加密中优先于锁定：输入密码也进不去
    root = root_of(path)
    if root is None:
        return
    st = store(root)
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {root}")


def unlock(path, password: bytes) -> VaultStore:
    """解锁 path 所属的库。密码错误抛 WrongPassword（不会短路通过）。"""
    root = root_of(path)
    if root is None:
        raise VaultLocked(f"该路径不在任何加密库内: {path}")
    st = store(root)
    st.unlock(password)     # 已解锁时同样走完整验证（方案 §5.6）
    return st


def lock(path) -> None:
    root = root_of(path)
    if root is None:
        return
    store(root).lock()
    _fire_lock(root)


def lock_all() -> None:
    with _guard:
        stores = list(_stores.values())
    for st in stores:
        st.lock()
        _fire_lock(st.root)


# --------------------------------------------------------------------------- #
# 锁定事件：让在飞的后台任务（补图 / 视觉扫描 / 归档打包）立刻停下
# --------------------------------------------------------------------------- #
_lock_listeners: list = []


def on_lock(fn) -> None:
    """注册锁定回调 fn(root: Path)。回调必须是快速、非阻塞的（只置停止标志）。"""
    with _guard:
        _lock_listeners.append(fn)


def _fire_lock(root: Path) -> None:
    with _guard:
        listeners = list(_lock_listeners)
    for fn in listeners:
        try:
            fn(root)
        except Exception:
            pass    # 回调失败不能影响锁定本身


class CancelToken:
    """可传给长任务的取消令牌：锁定发生时置位，任务轮询 should_stop() 退出。

    用法：token = runtime.CancelToken(); ... while not token.stopped: ...
    任务结束时务必 token.close() 注销，避免回调里持有已死的任务对象。
    """

    def __init__(self):
        self._stopped = threading.Event()
        self._closed = False
        runtime_self = self

        def _cb(_root):
            runtime_self._stopped.set()

        self._cb = _cb
        with _guard:
            _lock_listeners.append(_cb)

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    def should_stop(self) -> bool:
        return self._stopped.is_set()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with _guard:
            try:
                _lock_listeners.remove(self._cb)
            except ValueError:
                pass


def forget_paths(root) -> None:
    """只清「路径 → 所属库」缓存，保留已解锁的 store。

    用于进程内就地加密：加密前该目录被缓存成「明文」（_roots 值为 None），加密后
    必须重判；但 store 刚由本次加密 create/unlock 出来，清掉就要用户重新输密码。
    """
    try:
        key = str(Path(root).resolve())
    except OSError:
        key = str(Path(root).absolute())
    prefix = key.lower()
    with _guard:
        for k in list(_roots):
            if str(k).lower().startswith(prefix):
                _roots.pop(k, None)


def forget(root) -> None:
    """清掉该库及其子路径的全部缓存（库被删除/搬走，或**刚在进程内新建 .vault**）。

    缓存值为 None 的「明文」判断也必须清：网页端就地加密时，加密之前的浏览已经
    把这些目录缓存成「不在保险箱内」，不清就会在加密后继续按明文读。
    """
    try:
        key = str(Path(root).resolve())
    except OSError:
        key = str(Path(root).absolute())
    prefix = key.lower()
    with _guard:
        _stores.pop(key, None)
        for k in list(_roots):
            if (str(k).lower().startswith(prefix)
                    or (_roots[k] is not None
                        and str(_roots[k]).lower().startswith(prefix))):
                _roots.pop(k, None)


# --------------------------------------------------------------------------- #
# B 库连接
# --------------------------------------------------------------------------- #
def open_db(db_path, *, timeout: float = 10, row_factory: bool = True):
    """打开 B 库：已 SQLCipher 化的库走加密连接（须已解锁），明文库走普通 sqlite3。

    按**文件头**判定而不是按库根判定：方案 §5.8 明确 A 库 index.sqlite 在加密库内
    仍保持明文，不能因为它在 .vault 下就要求解锁。
    """
    require_not_sealing(db_path)   # 加密中的库：B 库可能还是明文但媒体已是密文
    if not database.is_vault_db(db_path):
        import sqlite3
        conn = sqlite3.connect(str(db_path), timeout=timeout)
        if row_factory:
            conn.row_factory = sqlite3.Row
        return conn
    root = root_of(db_path)
    if root is None:
        raise VaultLocked(f"加密库不在任何保险箱内: {db_path}")
    st = store(root)
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {root}")
    return database.connect(db_path, st.db_key_hex(), timeout=timeout,
                            row_factory=row_factory)


ensure_row_factory = database.ensure_row_factory


# --------------------------------------------------------------------------- #
# 媒体读写
# --------------------------------------------------------------------------- #
def is_vault_file(path) -> bool:
    return looks_like_vault_file(path)


def plain_size(path) -> int:
    """明文大小（加密文件读头，明文文件读 stat）。HEAD/Content-Length 用。"""
    st = store_for_path(path)
    if st is None or not looks_like_vault_file(path):
        return Path(path).stat().st_size
    with open(path, "rb") as fh:
        return unpack_header(fh.read(HEADER_LEN)).plain_size


def plain_stat(path) -> tuple[int, float]:
    """明文语义的 (size, mtime)：加密文件 size 取头里的 plain_size，mtime 已由写入侧回写。

    方案 §5.4：B 库 size/mtime 两列必须保持明文语义，幂等快路径才能命中。
    """
    path = Path(path)
    st = path.stat()
    if not looks_like_vault_file(path):
        return st.st_size, st.st_mtime
    with open(path, "rb") as fh:
        return unpack_header(fh.read(HEADER_LEN)).plain_size, st.st_mtime


def sha256_plain_file(path) -> str:
    """明文内容的 sha256（加密文件解密流计算，明文文件直接读）。"""
    import hashlib
    path = Path(path)
    if not looks_like_vault_file(path):
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    st = store_for_path(path)
    if st is None:
        raise VaultLocked(f"加密文件不在已登记的库内: {path}")
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {st.root}")
    with EncryptedFileReader(path, st) as rd:
        return rd.sha256_plain()


def open_media(path) -> Optional[object]:
    """返回可 read/readinto/seek/tell 的对象；明文库返回普通文件对象。

    加密库未解锁 → VaultLocked；调用方必须 close()。
    """
    require_not_sealing(path)
    st = store_for_path(path)
    if st is None:
        return open(path, "rb")
    if not looks_like_vault_file(path):
        return open(path, "rb")   # 库已加密但该文件仍是明文（迁移未覆盖），按明文读
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {st.root}")
    return EncryptedFileReader(path, st)


def read_bytes(path) -> bytes:
    """整块解密（缩略图、PDF、小文件）。"""
    fh = open_media(path)
    try:
        return fh.read()
    finally:
        fh.close()


def copy_plain_to(src, dst) -> str:
    """解密/直接复制到 dst（明文落盘，导出/转移/归档临时目录用）。返回明文 sha256。"""
    import hashlib
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    fh = open_media(src)
    try:
        with open(dst, "wb") as out:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
                out.write(chunk)
    finally:
        fh.close()
    return h.hexdigest()


def copy_file(src, dst) -> None:
    """跨库复制：任一侧是加密库时按明文语义搬运，两侧都是明文则 copy2（保留 mtime）。

    方案 §5.8：加密库对外必须是明文（导出/转移出去），对内必须是密文（转移进来）。
    """
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_sealed = looks_like_vault_file(src)
    dst_root = root_of(dst)
    dst_sealed = dst_root is not None and not is_exempt(dst)   # 豁免目录不加密
    if not src_sealed and not dst_sealed:
        import shutil
        shutil.copy2(src, dst)
        return
    mtime = src.stat().st_mtime
    if dst_sealed:
        st = store(dst_root)
        if not st.unlocked:
            raise VaultLocked(f"保险箱未解锁: {dst_root}")
        # 明文只落在临时文件里，加密后立刻原子替换（不留明文文件）
        tmp_plain = dst.with_name(dst.name + ".plain.tmp")
        try:
            copy_plain_to(src, tmp_plain)
            tmp_cipher = dst.with_name(dst.name + ".pvlt.tmp")
            encrypt_path(tmp_plain, tmp_cipher, st)
            replace_with_retry(tmp_cipher, dst)
        finally:
            tmp_plain.unlink(missing_ok=True)
    else:
        copy_plain_to(src, dst)   # 从加密库搬到明文库：解密直写
    os.utime(dst, (mtime, mtime))


def move_file(src, dst) -> None:
    """跨库移动：同侧同为明文且同卷时仍走 os.replace 零拷贝，其余一律解密→写→删源。

    加密库内部搬动（src 与 dst 都在同一库）直接 rename，密文无需解密。
    """
    src, dst = Path(src), Path(dst)
    src_root = root_of(src)
    dst_root = root_of(dst)
    if src_root == dst_root and src_root is not None:
        os.replace(src, dst)      # 同库内 rename：密文原样搬，零拷贝
        return
    if src_root is None and dst_root is None:
        try:
            os.replace(src, dst)
            return
        except OSError:
            pass
    copy_file(src, dst)
    src.unlink()


# --------------------------------------------------------------------------- #
# 写入收口
# --------------------------------------------------------------------------- #
def encrypt_if_vaulted(path, *, sha_hint: Optional[str] = None) -> Optional[EncryptResult]:
    """路径在加密库内且当前是明文 → 就地加密（tmp + 校验 + 原子替换 + 回写 mtime）。

    返回 None 表示不需要处理（明文库 / 已是密文 / 命中 §5.5 豁免目录）。
    """
    require_not_sealing(path)   # 该库正在加密：写入会与迁移争抢同一批文件
    st = store_for_path(path)
    if st is None:
        return None
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {st.root}")
    path = Path(path)
    if is_exempt(path):      # archives/、restore/ 等工具目录不加密
        return None
    if looks_like_vault_file(path):
        return None
    return seal_inplace(path, st, sha_hint=sha_hint)


def seal_inplace(path, st: VaultStore, *, sha_hint: Optional[str] = None) -> EncryptResult:
    """明文 → 密文就地替换。方案 §4.2：加密 → 解密回读校验 → replace → 回写 mtime。"""
    path = Path(path)
    mtime = path.stat().st_mtime
    tmp = path.with_name(path.name + ".pvlt.tmp")
    tmp.unlink(missing_ok=True)
    try:
        result = encrypt_path(path, tmp, st)
        if sha_hint is not None and result.sha256_hex != sha_hint:
            raise RuntimeError(
                f"加密前明文 sha 与预期不符: {result.sha256_hex} != {sha_hint}")
        with EncryptedFileReader(tmp, st) as rd:
            back = rd.sha256_plain()
        if back != result.sha256_hex:
            raise RuntimeError("加密回读校验失败")
        replace_with_retry(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.utime(path, (mtime, mtime))   # 方案 §5.4：mtime 保持明文语义
    return result


def seal_group(paths, *, sha_hint: Optional[str] = None) -> Optional[EncryptResult]:
    """硬链接整组就地加密：只加密一份，其余 path 重建为它的硬链接。

    方案 §4.1：同内容的多个 path 是同一 inode。就地加密用 os.replace 换掉一个 path
    会断开链接（其余 path 仍指向明文旧 inode，磁盘也变成两份），因此必须整组处理。
    """
    paths = [Path(p) for p in paths]
    paths = [p for p in paths if p.is_file()]
    if not paths:
        return None
    primary = paths[0]
    if not any(store_for_path(p) is not None for p in paths):
        return None
    if looks_like_vault_file(primary):
        return None
    result = encrypt_if_vaulted(primary, sha_hint=sha_hint)
    if result is None:
        return None
    for others in paths[1:]:
        tmp = others.with_name(f"{others.name}.{os.getpid()}.link")
        try:
            others.unlink()
            os.link(primary, tmp)
            tmp.replace(others)
        except OSError:
            tmp.unlink(missing_ok=True)
    return result


def write_sealed(path, data: bytes) -> None:
    """写一个小的加密文件（缩略图）：内存 → 临时明文 → 加密替换。

    全程不落长期明文：临时文件与目标同目录，加密后立刻删除。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    require_not_sealing(path)
    st = store_for_path(path)
    if st is None or is_exempt(path):
        path.write_bytes(data)
        return
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {st.root}")
    tmp_plain = path.with_name(path.name + ".plain.tmp")
    tmp_cipher = path.with_name(path.name + ".pvlt.tmp")
    tmp_cipher.unlink(missing_ok=True)
    try:
        tmp_plain.write_bytes(data)
        encrypt_path(tmp_plain, tmp_cipher, st)
        replace_with_retry(tmp_cipher, path)   # 先写后换：中途失败仍保留旧文件
    finally:
        tmp_plain.unlink(missing_ok=True)
        tmp_cipher.unlink(missing_ok=True)


def write_thumb(path, data: bytes) -> None:
    """缩略图落盘（按库判定加密）。"""
    write_sealed(path, data)


def seal_thumbnail(path) -> None:
    """已有明文缩略图文件 → 加密（抽帧后的收口）。"""
    encrypt_if_vaulted(path)
