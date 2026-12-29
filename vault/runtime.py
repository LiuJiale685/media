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
import time
from pathlib import Path
from typing import Optional

from . import database
from .encrypted_io import (EncryptResult, EncryptedFileReader, encrypt_path,
                           replace_with_retry)
from .format import (HEADER_LEN, MAGIC, VaultFormatError, looks_like_vault_file,
                     unpack_header)
from .vaultstore import (EXEMPT_DIR_NAMES, EXEMPT_SUFFIX_BY_DIR, VAULT_DIR,
                         VaultCorrupt, VaultBusy, VaultLocked, VaultStore,
                         WrongPassword)

_HEADER = Path(VAULT_DIR) / "vault.header"

_stores: dict[str, VaultStore] = {}
_roots: dict[str, Optional[Path]] = {}   # resolved path str -> 所属库根（None=明文）
_roots_checked: dict[str, float] = {}     # V-17：None 判定最近一次复核时间（TTL）
_guard = threading.RLock()
_ROOTS_TTL = 5.0                          # 秒：明文命中超过 TTL 重新 stat 复核
# 正在进程内加密（迁移）的库根（resolved str 小写）。此期间该库的 B 库与媒体可能
# 一新一旧，任何业务读写都必须被拒绝（见 VaultBusy）；其它库不受影响。
_sealing: set[str] = set()
# V-03：每库一把 KDF 锁 + 进程级信号量 1（Argon2id 256MiB × N 并发会瞬时打爆内存）
_kdf_locks: dict[str, threading.Lock] = {}
_kdf_sem = threading.Semaphore(1)
# V-26：空闲自动锁定——每库最近活动时间、在飞播放计数、活跃长任务计数
_last_activity: dict[str, float] = {}
_playing: dict[str, int] = {}
_active_tasks: dict[str, int] = {}
_idle_seconds: float = 1800.0     # 0 = 关闭空闲自动锁定
_idle_grace: float = 1800.0       # 暂停/未播放多久算空闲（默认同 idle）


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

    V-17：结果按目录缓存（同一目录下成千上万个文件只做一次判断），但「None=明文」
    的命中超过 TTL（5s）后会重新向上 stat 复核一次，避免运维在服务运行期用 CLI
    加密某库后本进程仍按明文服务（缓存永远不会失效）。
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
        now = time.monotonic()
        while True:
            key = str(cur)
            if key in _roots:
                cached = _roots[key]
                if cached is not None:
                    found = cached
                    break
                if _roots_checked.get(key, 0.0) + _ROOTS_TTL > now:
                    found = None
                    break
                # 过期 None：当作未命中，继续向上找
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
            _roots_checked[key] = now
    return found


def is_vaulted(path) -> bool:
    return root_of(path) is not None


def is_exempt(path) -> bool:
    """方案 §5.5 + V-07：库根下一层的工具目录不参与加密；archives/ 按后缀白名单。

    只判「相对库根的第一层目录名」（+ archives/ 的后缀白名单），不做深层豁免，
    避免把 media/archives/ 之类的真实媒体目录误豁免。库外路径一律 True。
    """
    root = root_of(path)
    if root is None:
        return True
    path = Path(path)
    try:
        rel = path.resolve().relative_to(root)
    except (OSError, ValueError):
        return True
    parts = rel.parts
    if not parts:
        return True
    head = parts[0].lower()
    if head in EXEMPT_DIR_NAMES:
        return True
    suffixes = EXEMPT_SUFFIX_BY_DIR.get(head)
    if suffixes:
        name = path.name.lower()
        return any(name.endswith(suf) for suf in suffixes)
    return False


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


def unlock(path, password: bytes, *, timeout: float = 15.0) -> VaultStore:
    """解锁 path 所属的库。密码错误抛 WrongPassword（不会短路通过）。

    V-03：同一库串行 + 全进程同一时刻只允许一个 Argon2 在算；等不到抛 VaultBusy。
    """
    root = root_of(path)
    if root is None:
        raise VaultLocked(f"该路径不在任何加密库内: {path}")
    key = _key_of(root)
    with _guard:
        lock = _kdf_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _kdf_locks[key] = lock
    if not lock.acquire(timeout=timeout):
        raise VaultBusy("该库正在解锁，请稍后重试")
    try:
        if not _kdf_sem.acquire(timeout=timeout):
            raise VaultBusy("系统正在处理其他解锁请求，请稍后重试")
        try:
            st = store(root)
            st.unlock(password)     # 已解锁时同样走完整验证（方案 §5.6）
            return st
        finally:
            _kdf_sem.release()
    finally:
        lock.release()


def change_password(path, old: bytes, new: bytes, *, timeout: float = 15.0) -> None:
    """V-27 A 档：更换 path 所属库的口令（只重写 vault.header，不重加密媒体）。

    复用 V-03 的每库 KDF 锁与进程级信号量，避免改密码时并发 Argon2id 打满内存。
    """
    root = root_of(path)
    if root is None:
        raise VaultLocked(f"该路径不在任何加密库内: {path}")
    key = _key_of(root)
    with _guard:
        lock = _kdf_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _kdf_locks[key] = lock
    if not lock.acquire(timeout=timeout):
        raise VaultBusy("该库正在处理密钥操作，请稍后重试")
    try:
        if not _kdf_sem.acquire(timeout=timeout):
            raise VaultBusy("系统正在处理其他密钥操作，请稍后重试")
        try:
            store(root).change_password(old, new)
        finally:
            _kdf_sem.release()
    finally:
        lock.release()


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
    with _guard:
        _last_activity.clear()
        _playing.clear()


# --------------------------------------------------------------------------- #
# V-26：空闲自动锁定
# --------------------------------------------------------------------------- #
def configure_idle(seconds: float, panic: float | None = None) -> None:
    """设置空闲阈值（0 或负数=关闭）。panic/grace 缺省与 seconds 相同。"""
    global _idle_seconds, _idle_grace
    with _guard:
        _idle_seconds = float(seconds or 0)
        _idle_grace = float(panic if panic is not None else seconds or 0)


def idle_config() -> dict:
    with _guard:
        return {"idle_seconds": _idle_seconds, "grace_seconds": _idle_grace}


def touch(path) -> None:
    """记一次业务活动（只对加密库生效；排除轮询请求由调用方保证）。"""
    root = root_of(path)
    if root is None:
        return
    with _guard:
        _last_activity[_key_of(root)] = time.monotonic()


def begin_play(path) -> None:
    """媒体传输/播放开始：期间不计空闲（serve_file / keepalive）。"""
    root = root_of(path)
    if root is None:
        return
    with _guard:
        k = _key_of(root)
        _playing[k] = _playing.get(k, 0) + 1
        _last_activity[k] = time.monotonic()


def end_play(path) -> None:
    root = root_of(path)
    if root is None:
        return
    with _guard:
        k = _key_of(root)
        n = _playing.get(k, 0)
        if n <= 1:
            _playing.pop(k, None)
        else:
            _playing[k] = n - 1
        _last_activity[k] = time.monotonic()


def begin_task(root) -> None:
    """长任务（归档/补图/视觉/缩略图体检）开始：持有活跃 CancelToken 期间不自动锁定。"""
    if root is None:
        return
    with _guard:
        k = _key_of(root)
        _active_tasks[k] = _active_tasks.get(k, 0) + 1


def end_task(root) -> None:
    if root is None:
        return
    with _guard:
        k = _key_of(root)
        n = _active_tasks.get(k, 0)
        if n <= 1:
            _active_tasks.pop(k, None)
        else:
            _active_tasks[k] = n - 1


def idle_snapshot(path) -> dict:
    """给前端/客户端的状态：limit 与距锁定还剩多少秒。"""
    root = root_of(path)
    with _guard:
        limit = _idle_seconds
        grace = _idle_grace
        if root is None:
            return {"idle_seconds": limit, "idle_limit": limit, "will_lock_in": None}
        k = _key_of(root)
        last = _last_activity.get(k, 0.0)
        playing = _playing.get(k, 0) > 0
    if limit <= 0:
        return {"idle_seconds": limit, "idle_limit": limit, "will_lock_in": None}
    if playing or last <= 0:
        return {"idle_seconds": limit, "idle_limit": limit, "will_lock_in": None}
    remain = int(max(0.0, grace - (time.monotonic() - last)))
    return {"idle_seconds": limit, "idle_limit": limit, "will_lock_in": remain}


def lock_idle(now: float | None = None) -> list[str]:
    """V-26：遍历已解锁且非加密中的库，空闲超过阈值的锁定。返回被锁库根列表。

    跳过：未解锁、正在加密（sealing）或迁移中、有在飞播放、有活跃长任务。
    """
    with _guard:
        limit = _idle_seconds
        grace = _idle_grace
        sealing = set(_sealing)
        stores = list(_stores.items())
    if limit <= 0:
        return []
    now = time.monotonic() if now is None else now
    locked: list[str] = []
    for key, st in stores:
        if not st.unlocked:
            continue
        # _stores 的键是未小写的 resolve 路径，活动/播放/任务计数一律用 _key_of 小写键
        k = _key_of(st.root)
        if k in sealing:
            continue
        if st.state not in (None, "READY"):
            continue
        with _guard:
            if _playing.get(k, 0) > 0:
                continue
            if _active_tasks.get(k, 0) > 0:
                continue
            last = _last_activity.get(k, 0.0)
        if last <= 0:
            # 解锁后没有任何业务活动：以解锁时刻起算
            with _guard:
                _last_activity[k] = now
            continue
        if now - last >= grace:
            st.lock()
            _fire_lock(st.root)
            with _guard:
                _last_activity.pop(k, None)
                _playing.pop(k, None)
            locked.append(str(st.root))
    return locked


_idle_thread: Optional[threading.Thread] = None


def start_idle_watcher(interval: float = 20.0) -> None:
    """启动后台空闲清扫线程（daemon，一次创建；异常不外抛）。"""
    global _idle_thread
    with _guard:
        if _idle_thread is not None and _idle_thread.is_alive():
            return
        def _loop():
            while True:
                try:
                    time.sleep(interval)
                    if _idle_seconds > 0:
                        lock_idle()
                except Exception:
                    pass
        _idle_thread = threading.Thread(target=_loop, daemon=True,
                                        name="vault-idle-watcher")
        _idle_thread.start()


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

    def __init__(self, root=None):
        self._stopped = threading.Event()
        self._closed = False
        self._root = root
        runtime_self = self

        def _cb(_root):
            runtime_self._stopped.set()

        self._cb = _cb
        with _guard:
            _lock_listeners.append(_cb)
        # V-26：有活跃长任务的库在任务期间不被自动锁定
        if root is not None:
            begin_task(root)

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
        if self._root is not None:
            end_task(self._root)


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
                _roots_checked.pop(k, None)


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
                _roots_checked.pop(k, None)


# --------------------------------------------------------------------------- #
# B 库连接
# --------------------------------------------------------------------------- #
def _plain_connect(db_path, *, timeout: float = 10, row_factory: bool = True):
    import sqlite3
    conn = sqlite3.connect(str(db_path), timeout=timeout)
    if row_factory:
        conn.row_factory = sqlite3.Row
    return conn


def open_db(db_path, *, timeout: float = 10, row_factory: bool = True):
    """打开 B 库：V-06 改为「库根事实 + 角色白名单」，不再用文件头嗅探降级。

    - 库根无 .vault → 明文库，普通 sqlite3；
    - 库根有 .vault → 只有 A 库 index.sqlite（按文件名白名单）允许明文；
      B 库必须是 SQLCipher。缺失/空文件/被换成明文 SQLite 一律抛 VaultCorrupt，
      绝不回落明文打开（否则 _upgrade_b_schema 会建出明文 B 库）。
    """
    require_not_sealing(db_path)   # 加密中的库：B 库可能还是明文但媒体已是密文
    root = root_of(db_path)
    if root is None:
        return _plain_connect(db_path, timeout=timeout, row_factory=row_factory)
    # 方案 §5.8：A 库 index.sqlite 在加密库内保持明文——按文件名白名单放行
    if Path(db_path).name.lower() == "index.sqlite":
        return _plain_connect(db_path, timeout=timeout, row_factory=row_factory)
    if not database.is_vault_db(db_path):
        raise VaultCorrupt(
            f"B 库缺失或已被替换为明文库：{db_path}\n"
            "拒绝降级打开。请从备份恢复，或运行 python db_check.py 排查。")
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
    """明文大小（加密文件读头，明文文件读 stat）。HEAD/Content-Length 用。

    V-09：先解锁后读头；加密库内非豁免、非 PVLT 文件抛 VaultFormatError。
    """
    require_not_sealing(path)
    st = store_for_path(path)
    if st is None or is_exempt(path):
        return Path(path).stat().st_size
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {st.root}")
    if not looks_like_vault_file(path):
        raise VaultFormatError(f"加密库内非密文文件: {path}")
    with open(path, "rb") as fh:
        return unpack_header(fh.read(HEADER_LEN)).plain_size


def plain_stat(path) -> tuple[int, float]:
    """明文语义的 (size, mtime)：加密文件 size 取头里的 plain_size，mtime 已由写入侧回写。

    方案 §5.4：B 库 size/mtime 两列必须保持明文语义，幂等快路径才能命中。
    V-09：同 plain_size，锁定状态不得旁路读头元数据。
    """
    path = Path(path)
    require_not_sealing(path)
    st = store_for_path(path)
    stat = path.stat()
    if st is None or is_exempt(path):
        return stat.st_size, stat.st_mtime
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {st.root}")
    if not looks_like_vault_file(path):
        raise VaultFormatError(f"加密库内非密文文件: {path}")
    with open(path, "rb") as fh:
        return unpack_header(fh.read(HEADER_LEN)).plain_size, stat.st_mtime


def sha256_plain_file(path) -> str:
    """明文内容的 sha256（加密文件解密流计算，明文文件直接读）。

    V-08：加密库内非豁免明文 → fail-closed（先判解锁再判格式）。
    """
    import hashlib
    path = Path(path)
    require_not_sealing(path)
    st = store_for_path(path)
    if st is None or is_exempt(path):
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {st.root}")
    if not looks_like_vault_file(path):
        raise VaultFormatError(
            f"加密库内发现非密文文件（拒绝明文降级读取）: {path}")
    with EncryptedFileReader(path, st) as rd:
        return rd.sha256_plain()


def open_media(path) -> Optional[object]:
    """返回可 read/readinto/seek/tell 的对象；明文库返回普通文件对象。

    加密库未解锁 → VaultLocked；加密库内非豁免明文 → VaultFormatError
    （V-08：先判解锁，再判格式，绝不把库内明文按明文返回）。调用方必须 close()。
    """
    require_not_sealing(path)
    st = store_for_path(path)
    if st is None or is_exempt(path):
        return open(path, "rb")
    if not st.unlocked:
        raise VaultLocked(f"保险箱未解锁: {st.root}")
    if not looks_like_vault_file(path):
        raise VaultFormatError(
            f"加密库内发现非密文文件（拒绝明文降级读取）: {path}")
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
