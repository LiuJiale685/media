"""库级密钥容器（.vault/vault.header）与解锁/锁定状态管理。

密钥层次（方案 §0 冻结项「每库独立 VMK + 每对象随机 DEK」的实现）：

    password --Argon2id(salt)--> KEK(32)
    VMK(32, 每库随机) --AEAD(KEK)--> vault.header 里的 wrapped_vmk
    WrapKey   = HKDF(VMK, salt=vault_uuid, info="pvlt-wrap-v1")    封装每对象 DEK
    HeaderKey = HKDF(VMK, salt=vault_uuid, info="pvlt-header-v1")  头完整性 tag
    DbKey     = HKDF(VMK, salt=vault_uuid, info="pvlt-db-v1")      B 库 SQLCipher 密钥

vault.header 布局（122B，Big-Endian）：
    0   magic      8  b"PVLTVAULT"
    8   version    2  1
    10  salt      16
    26  ops       4
    30  mem_mib   4
    34  vault_uuid 16
    50  wrapped_vmk 72  (nonce24 + VMK密文32 + tag16)
"""

from __future__ import annotations

import json
import os
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import crypto

VAULT_DIR = ".vault"
HEADER_MAGIC = b"PVLTVA01"  # 8 字节，与 _HEADER_FMT 的 8s 严格对齐
HEADER_VERSION = 1
HEADER_FILE_LEN = 122
STATE_FILE = "vault.state"
MIGRATION_DIR = "migration"

_INFO_WRAP = b"pvlt-wrap-v1"
_INFO_HEADER = b"pvlt-header-v1"
_INFO_DB = b"pvlt-db-v1"
_PURPOSE_DEK_NONCE = b"pvlt-dek-nonce"
_PURPOSE_HDR_NONCE = b"pvlt-hdr-nonce"

_HEADER_FMT = ">8sH16sII16s72s"  # magic, ver, salt, ops, mem_mib, uuid, wrapped_vmk
assert struct.calcsize(_HEADER_FMT) == HEADER_FILE_LEN

# 方案 §5.5：库根下**不参与加密**的目录（免登记即豁免）。
#
# 判据：这些目录里的字节流不是媒体内容，加密它们只会让工具链（bz.exe 归档、
# 网盘同步、用户手动拷包）无法工作，且本身不含隐私：
#   media/      媒体正文 —— 必须加密
#   .thumbs/    缩略图 —— 必须加密（会泄露内容）
#   .vault/     保险箱自身元数据 —— 本身不加密（header 是密钥封装体）
#   archives/   待上传的归档包（已由 bz 加密过）+ .sha256 —— 无需再加密
#   restore/    用户从网盘下载的包（已加密），还原中转 —— 无需再加密
#   .tmp/       迁移/打包中间件 —— 不入库
EXEMPT_DIR_NAMES = frozenset({
    "archives", "restore", ".tmp", ".cache", "logs",
})


class VaultError(Exception):
    pass


class VaultLocked(VaultError):
    """保险箱处于锁定状态（密钥不在内存）。"""


class VaultBusy(VaultError):
    """该库正在迁移（加密/回滚）中：媒体与 B 库可能一新一旧，一律拒绝读写。

    与 VaultLocked 的区别：锁定是「有密钥但不给」，加密中是「根本没有一致可读的
    数据」，因此不能靠输入密码绕过——只能等任务结束。
    """


class WrongPassword(VaultError):
    """解锁密码错误（wrapped_vmk 认证失败）。"""


class VaultCorrupt(VaultError):
    """vault.header 损坏或不合法。"""


@dataclass(frozen=True)
class VaultKeys:
    """解锁后驻留内存的派生密钥集合。lock() 时清零。"""
    vault_uuid: bytes
    wrap_key: bytes
    header_key: bytes
    db_key: bytes

    def _zero(self) -> None:
        for name in ("wrap_key", "header_key", "db_key"):
            b = bytearray(getattr(self, name))
            for i in range(len(b)):
                b[i] = 0


class VaultStore:
    """一个媒体库根目录下的保险箱。

    用法：
        store = VaultStore(lib_root)
        store.create(password)            # 首次初始化（.vault/vault.header）
        store.unlock(password)            → keys 就绪
        reader = store.open_media(rel)    → EncryptedFileReader
        store.lock()                      → 密钥清零
    """

    def __init__(self, root: Path):
        self.root = Path(root)
        self.vault_dir = self.root / VAULT_DIR
        self._keys: Optional[VaultKeys] = None
        self._header: Optional[dict] = None  # salt/ops/mem/uuid（解锁后可用）
        # 会话纪元：每次 lock()/unlock() 递增。已打开的 EncryptedFileReader 记录自己的
        # 纪元，锁定时下一块就抛 VaultLocked —— 方案 §5.6「锁定时取消在飞请求」。
        # 没有它，已经 unwrap 过 DEK 的 reader 在锁定后仍能继续吐明文。
        self._epoch = 0

    # ------------------------------------------------------------------ 状态
    @property
    def exists(self) -> bool:
        return (self.vault_dir / "vault.header").is_file()

    @property
    def unlocked(self) -> bool:
        return self._keys is not None

    @property
    def epoch(self) -> int:
        """会话纪元：lock/unlock 都会 +1，供在飞读取判断自己是否已过期。"""
        return self._epoch

    def assert_epoch(self, epoch: int) -> None:
        """读取流每块调用：纪元变了（锁定或重新解锁）→ 立刻中止，不再吐明文。"""
        if self._keys is None:
            raise VaultLocked("vault is locked")
        if epoch != self._epoch:
            raise VaultLocked("vault was re-keyed mid-stream")

    @property
    def state(self) -> Optional[str]:
        p = self.vault_dir / STATE_FILE
        if not p.is_file():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8")).get("state")
        except (OSError, ValueError):
            return None

    @property
    def keys(self) -> VaultKeys:
        if self._keys is None:
            raise VaultLocked("vault is locked")
        return self._keys

    @property
    def vault_uuid(self) -> bytes:
        if self._header is None:
            raise VaultLocked("vault is locked")
        return self._header["vault_uuid"]

    # ------------------------------------------------------------- 初始化/解锁
    def create(self, password: bytes, *, ops: int = crypto.ARGON2_OPS,
               mem_mib: int = crypto.ARGON2_MEM_MIB) -> None:
        """初始化 .vault/vault.header。已存在时拒绝（不可静默重置）。"""
        header_path = self.vault_dir / "vault.header"
        if self.exists:
            raise VaultError(f"vault already exists: {header_path}")
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        salt = crypto.random_bytes(16)
        vault_uuid = crypto.random_bytes(16)
        vmk = crypto.random_key()
        kek = crypto.derive_kek(password, salt, ops, mem_mib)
        nonce = crypto.random_bytes(crypto.NONCE_LEN)
        aad = HEADER_MAGIC + vault_uuid
        wrapped = crypto.aead_encrypt(kek, vmk, nonce, aad)
        data = struct.pack(
            _HEADER_FMT, HEADER_MAGIC, HEADER_VERSION, salt, ops, mem_mib,
            vault_uuid, nonce + wrapped,
        )
        tmp = header_path.with_suffix(".header.tmp")
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, header_path)
        # 密钥缓存 + 顺带完成解锁
        self._header = {"salt": salt, "ops": ops, "mem_mib": mem_mib,
                        "vault_uuid": vault_uuid}
        self._keys = self._derive_keys(vmk)
        # 立刻用错误密码验证一次：确保 header 自洽
        self._verify_selftest()

    def _verify_selftest(self) -> None:
        """create 后自检：锁上再用正确密码解锁必须成功。"""
        header = self._read_header_file()
        kek = crypto.derive_kek(b"\x00selftest-not-the-password\x00",
                                header["salt"], header["ops"], header["mem_mib"])
        try:
            crypto.aead_decrypt(kek, header["wrapped_vmk"][24:],
                                header["wrapped_vmk"][:24],
                                HEADER_MAGIC + header["vault_uuid"])
        except crypto.CryptoFailure:
            return  # 错误密码被拒 = 自洽
        raise VaultCorrupt("self-test failed: wrong password accepted")

    def _read_header_file(self) -> dict:
        path = self.vault_dir / "vault.header"
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise VaultCorrupt(f"cannot read vault.header: {exc}") from exc
        if len(data) != HEADER_FILE_LEN:
            raise VaultCorrupt(f"vault.header must be {HEADER_FILE_LEN} bytes")
        magic, ver, salt, ops, mem_mib, vault_uuid, blob = struct.unpack(
            _HEADER_FMT, data)
        if magic != HEADER_MAGIC:
            raise VaultCorrupt("bad vault.header magic")
        if ver != HEADER_VERSION:
            raise VaultCorrupt(f"unsupported vault.header version {ver}")
        if ops <= 0 or mem_mib <= 0:
            raise VaultCorrupt("bad argon2 parameters")
        return {"salt": salt, "ops": ops, "mem_mib": mem_mib,
                "vault_uuid": vault_uuid, "wrapped_vmk": blob}

    def unlock(self, password: bytes) -> None:
        """Argon2id + 解包 VMK → 派生密钥。密码错误抛 WrongPassword。

        已解锁状态下再次解锁也走完整验证（方案 §5.6：错密码不得短路通过）。
        验证失败时保持原状态不变（已解锁则维持解锁），成功才替换密钥。
        """
        if not self.exists:
            raise VaultError(f"no vault at {self.vault_dir}")
        header = self._read_header_file()
        kek = crypto.derive_kek(password, header["salt"], header["ops"],
                                header["mem_mib"])
        blob = header["wrapped_vmk"]
        nonce, wrapped = blob[:24], blob[24:]
        try:
            vmk = crypto.aead_decrypt(kek, wrapped, nonce,
                                      HEADER_MAGIC + header["vault_uuid"])
        except crypto.CryptoFailure as exc:
            raise WrongPassword("unlock failed: wrong password or corrupt header") from exc
        # 验证通过才替换：先把旧密钥清零，避免两套密钥同时在内存
        if self._keys is not None:
            self._keys._zero()
        self._header = header
        self._keys = self._derive_keys(vmk)
        self._epoch += 1     # 新会话：旧的在飞读取立即失效

    def lock(self) -> None:
        """清零内存密钥（VMK 已在 unlock 后丢弃，这里清派生密钥）。"""
        if self._keys is not None:
            self._keys._zero()
        self._keys = None
        self._header = None
        self._epoch += 1     # 方案 §5.6：锁定即让在飞读取流下一块就抛 VaultLocked

    def _derive_keys(self, vmk: bytes) -> VaultKeys:
        uuid = self._header["vault_uuid"]
        return VaultKeys(
            vault_uuid=uuid,
            wrap_key=crypto.hkdf_sha256(vmk, uuid, _INFO_WRAP),
            header_key=crypto.hkdf_sha256(vmk, uuid, _INFO_HEADER),
            db_key=crypto.hkdf_sha256(vmk, uuid, _INFO_DB),
        )

    # ------------------------------------------------------------ 对象密钥封装
    def wrap_dek(self, dek: bytes, object_uuid: bytes) -> bytes:
        """DEK 封装进文件头（确定性 nonce，见 crypto.derive_nonce 不变量）。"""
        nonce = crypto.derive_nonce(self.keys.wrap_key, object_uuid, _PURPOSE_DEK_NONCE)
        aad = self.keys.vault_uuid + object_uuid
        return crypto.aead_encrypt(self.keys.wrap_key, dek, nonce, aad)

    def unwrap_dek(self, object_uuid: bytes, wrapped_dek: bytes) -> bytes:
        nonce = crypto.derive_nonce(self.keys.wrap_key, object_uuid, _PURPOSE_DEK_NONCE)
        aad = self.keys.vault_uuid + object_uuid
        return crypto.aead_decrypt(self.keys.wrap_key, wrapped_dek, nonce, aad)

    def compute_header_tag(self, header_body: bytes, object_uuid: bytes) -> bytes:
        """对头字段区（104B）计算 AEAD tag：字段绑进 AAD，篡改任一字段即失效。"""
        if len(header_body) != 104:
            raise ValueError("header_body must be 104 bytes")
        nonce = crypto.derive_nonce(self.keys.header_key, object_uuid, _PURPOSE_HDR_NONCE)
        aad = self.keys.vault_uuid + object_uuid + header_body
        out = crypto.aead_encrypt(self.keys.header_key, b"", nonce, aad)
        return out[-crypto.TAG_LEN:]  # 空明文 → 只有 tag

    def verify_header_tag(self, header_body: bytes, object_uuid: bytes,
                          tag: bytes) -> bool:
        if len(header_body) != 104:
            return False
        nonce = crypto.derive_nonce(self.keys.header_key, object_uuid, _PURPOSE_HDR_NONCE)
        aad = self.keys.vault_uuid + object_uuid + header_body
        try:
            crypto.aead_decrypt(self.keys.header_key, tag, nonce, aad)
            return True
        except crypto.CryptoFailure:
            return False

    def db_key_hex(self) -> str:
        """B 库 SQLCipher PRAGMA key 用的 hex 字符串（x'...' 里的部分）。"""
        return self.keys.db_key.hex()

    def set_state(self, state: str, **extra) -> None:
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        payload = {"state": state, **extra}
        (self.vault_dir / STATE_FILE).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
