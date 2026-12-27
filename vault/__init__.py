"""媒体库加密保险箱（PrivateVault）运行时包。

实现《媒体库加密保险箱方案》（docs/plans/媒体库加密保险箱方案.md）的：
- PVLT-FILE-V1 分块加密格式（XChaCha20-Poly1305-IETF，1 MiB 块）
- Argon2id 密码派生 + 三层密钥（KEK → VMK → WrapKey/HeaderKey/DbKey → 每对象 DEK）
- vault.header 库级密钥容器（.vault/vault.header）
- 流式加密 / 随机读解密（EncryptedFileReader）
- 迁移引擎（vault.migrate，硬链接整组事务 + 断点恢复 + SQLCipher B 库转换）

依赖：PyNaCl（>=1.5，argon2id + XChaCha20-Poly1305-IETF）、cryptography（HKDF）、
sqlcipher3-wheels（仅 B 库加密与 vault_serve 需要）。
"""

from .format import HEADER_LEN, CHUNK_SIZE, MAGIC, VaultFormatError
from .vaultstore import VaultStore, VaultLocked, WrongPassword, VaultCorrupt
from .encrypted_io import EncryptedFileReader, encrypt_path, EncryptResult

__all__ = [
    "HEADER_LEN", "CHUNK_SIZE", "MAGIC", "VaultFormatError",
    "VaultStore", "VaultLocked", "WrongPassword", "VaultCorrupt",
    "EncryptedFileReader", "encrypt_path", "EncryptResult",
]
