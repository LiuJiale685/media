"""密码学原语封装：XChaCha20-Poly1305-IETF AEAD、Argon2id、HKDF-SHA256。

全部走已实测的原语（PyNaCl 1.6.2 / cryptography），不自造算法。
"""

from __future__ import annotations

import os
from typing import Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from nacl.bindings import (
    crypto_aead_xchacha20poly1305_ietf_decrypt as _aead_decrypt_raw,
    crypto_aead_xchacha20poly1305_ietf_encrypt as _aead_encrypt_raw,
)
from nacl.exceptions import CryptoError as NaclCryptoError
from nacl.pwhash import argon2id

NONCE_LEN = 24  # XChaCha20-Poly1305-IETF nonce
TAG_LEN = 16
KEY_LEN = 32

# Argon2id 校准（实测 3 轮 / 256 MiB ≈ 0.44 s，落在设计书 0.5–1.5 s 目标带下沿）
ARGON2_OPS = 3
ARGON2_MEM_MIB = 256

# V-10：Argon2id 参数上下限（第二层防御）。vaultstore._read_header_file 是第一层，
# 这里再断言一次，防止绕过 vaultstore 直接调用 derive_kek 时被超大参数打爆内存。
KDF_OPS_MIN, KDF_OPS_MAX = 1, 10
KDF_MEM_MIN_MIB, KDF_MEM_MAX_MIB = 8, 2048


class CryptoFailure(Exception):
    """认证/解密失败（密文被篡改、密钥不对、头损坏）。"""


def random_bytes(n: int) -> bytes:
    return os.urandom(n)


def random_key() -> bytes:
    return random_bytes(KEY_LEN)


def aead_encrypt(key: bytes, plaintext: bytes, nonce: bytes, aad: bytes = b"") -> bytes:
    """返回 ciphertext||tag。key 可为 bytes/bytearray（V-18 原地清零）。"""
    key = bytes(key)
    if len(key) != KEY_LEN:
        raise ValueError("aead key must be 32 bytes")
    if len(nonce) != NONCE_LEN:
        raise ValueError("aead nonce must be 24 bytes")
    return _aead_encrypt_raw(bytes(plaintext), aad, nonce, key)


def aead_decrypt(key: bytes, data: bytes, nonce: bytes, aad: bytes = b"") -> bytes:
    """输入 ciphertext||tag；任何认证失败抛 CryptoFailure，绝不返回部分明文。"""
    key = bytes(key)
    if len(key) != KEY_LEN:
        raise ValueError("aead key must be 32 bytes")
    if len(nonce) != NONCE_LEN:
        raise ValueError("aead nonce must be 24 bytes")
    if len(data) < TAG_LEN:
        raise CryptoFailure("ciphertext shorter than tag")
    try:
        return _aead_decrypt_raw(bytes(data), aad, nonce, key)
    except NaclCryptoError as exc:
        raise CryptoFailure(f"AEAD authentication failed: {exc}") from exc


def derive_kek(password: bytes, salt: bytes, ops: int = ARGON2_OPS,
               mem_mib: int = ARGON2_MEM_MIB) -> bytes:
    """Argon2id(password, salt) → 32B KEK。参数随 salt 一起写进 vault.header。

    ops / mem_mib 来自 vault.header，必须在进 KDF 之前被限制在安全区间内（V-10），
    否则 4 字节篡改即可请求 4 PiB 内存。
    """
    if not (KDF_OPS_MIN <= ops <= KDF_OPS_MAX):
        raise ValueError(f"unsafe argon2 ops: {ops}")
    if not (KDF_MEM_MIN_MIB <= mem_mib <= KDF_MEM_MAX_MIB):
        raise ValueError(f"unsafe argon2 mem_mib: {mem_mib}")
    return argon2id.kdf(KEY_LEN, password, salt, opslimit=ops,
                        memlimit=mem_mib * 1024 * 1024)


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = KEY_LEN) -> bytes:
    ikm = bytes(ikm)
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def derive_nonce(key: bytes, object_uuid: bytes, purpose: bytes) -> bytes:
    """确定性 nonce 派生：HKDF(key, salt=object_uuid, info=purpose)。

    安全前提（代码内必须遵守的不变量）：同一 (key, purpose, object_uuid)
    组合只用于加密一次。每次加密都生成全新 object_uuid，因此重加密绝不重用。
    """
    return hkdf_sha256(key, salt=object_uuid, info=purpose, length=NONCE_LEN)
