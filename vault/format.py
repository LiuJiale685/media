"""PVLT-FILE-V1 文件格式：定长头 + 分块密文。

布局（Big-Endian，方案 §3.1 的落地定版）：

    0    magic        8   b"PVLTF001"
    8    hdr_len      2   120
    10   version      2   1
    12   chunk_size   4   1048576
    16   plain_size   8
    24   object_uuid  16  （每次加密全新随机；重加密必须换新 uuid）
    40   nonce_prefix 16  （每次加密全新随机）
    56   wrapped_dek  48  （DEK 32B 用 WrapKey 封装：密文 32 + tag 16）
    104  header_tag   16  （对 0..103 的 AEAD tag，空明文，AAD=vault_uuid）
    总长 120

分块密文：块 i 位于偏移 `120 + i * (chunk_size + 16)`，每块 = 明文块密文 + 16B tag，
末块长度按 plain_size 截断（无填充）。文件总长 =
    120 + n_full * (C+16) + (last_len + 16)   （plain_size 非 0 时；为 0 时无块）

块 AAD = vault_uuid(16) || object_uuid(16) || version(2)
        || chunk_index(u64) || plain_size(u64) || chunk_size(u32)
块 nonce = nonce_prefix(16) || chunk_index(u64 BE)

与方案文档的偏差说明：方案 §3.1 讨论过 96B/104B 两种头长，均未给 header_tag
留足位置；本实现定为 120B（104B 字段区 + 16B header_tag），字段语义与方案一致。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Optional

MAGIC = b"PVLTF001"
HEADER_LEN = 120
HEADER_BODY_LEN = 104  # 字段区长度（header_tag 的 AAD 覆盖对象）
VERSION = 1
CHUNK_SIZE = 1024 * 1024
# V-23：头字段上界收紧（写入侧只产出 CHUNK_SIZE 分块；plain_size 上界 64 GiB）
ALLOWED_CHUNK_SIZES = (CHUNK_SIZE,)
MAX_PLAIN_SIZE = 64 * 1024 * 1024 * 1024
WRAPPED_DEK_LEN = 48  # 32B DEK 密文 + 16B tag
DEK_LEN = 32
UUID_LEN = 16
TAG_LEN = 16

# 头字段打包格式：magic(8s) hdr_len(H) version(H) chunk_size(I) plain_size(Q)
# object_uuid(16s) nonce_prefix(16s) wrapped_dek(48s)
_HEADER_FMT = ">8sHHIQ16s16s48s"
assert struct.calcsize(_HEADER_FMT) == 104


class VaultFormatError(Exception):
    """文件头不合法 / 不是本格式的文件。"""


@dataclass(frozen=True)
class FileHeader:
    plain_size: int
    chunk_size: int
    version: int
    object_uuid: bytes
    nonce_prefix: bytes
    wrapped_dek: bytes
    header_tag: bytes

    @property
    def n_chunks(self) -> int:
        if self.plain_size == 0:
            return 0
        return (self.plain_size + self.chunk_size - 1) // self.chunk_size

    @property
    def ciphertext_size(self) -> int:
        """含头与全部 tag 的文件总长。"""
        if self.plain_size == 0:
            return HEADER_LEN
        n = self.n_chunks
        last = self.plain_size - (n - 1) * self.chunk_size
        return HEADER_LEN + (n - 1) * (self.chunk_size + TAG_LEN) + (last + TAG_LEN)


def chunk_cipher_offset(header: FileHeader, index: int) -> int:
    """块 index 的密文起始偏移。"""
    return HEADER_LEN + index * (header.chunk_size + TAG_LEN)


def chunk_plain_len(header: FileHeader, index: int) -> int:
    if index < 0 or index >= header.n_chunks:
        raise IndexError(f"chunk index {index} out of range")
    last = header.plain_size - index * header.chunk_size
    return min(last, header.chunk_size)


def pack_header_body(plain_size: int, object_uuid: bytes, nonce_prefix: bytes,
                     wrapped_dek: bytes, chunk_size: int = CHUNK_SIZE,
                     version: int = VERSION) -> bytes:
    """只打包 104B 字段区（header_tag 的覆盖对象，绑进 tag 的 AAD）。"""
    return struct.pack(
        _HEADER_FMT, MAGIC, HEADER_LEN, version, chunk_size, plain_size,
        object_uuid, nonce_prefix, wrapped_dek,
    )


def pack_header(plain_size: int, object_uuid: bytes, nonce_prefix: bytes,
                wrapped_dek: bytes, header_tag: bytes,
                chunk_size: int = CHUNK_SIZE, version: int = VERSION) -> bytes:
    return pack_header_body(plain_size, object_uuid, nonce_prefix, wrapped_dek,
                            chunk_size, version) + header_tag


def unpack_header(data: bytes) -> FileHeader:
    """解析并校验 120B 头。不做认证（tag 校验在 encrypted_io 解密时做）。"""
    if len(data) != HEADER_LEN:
        raise VaultFormatError(f"header must be {HEADER_LEN} bytes, got {len(data)}")
    magic, hdr_len, version, chunk_size, plain_size, object_uuid, nonce_prefix, \
        wrapped_dek = struct.unpack(_HEADER_FMT, data[:104])
    header_tag = data[104:120]
    if magic != MAGIC:
        raise VaultFormatError("not a PVLT file (bad magic)")
    if hdr_len != HEADER_LEN:
        raise VaultFormatError(f"unsupported header length {hdr_len}")
    if version != VERSION:
        raise VaultFormatError(f"unsupported version {version}")
    if chunk_size not in ALLOWED_CHUNK_SIZES:
        raise VaultFormatError(
            f"unsupported chunk_size {chunk_size} (expected {CHUNK_SIZE})")
    if plain_size > MAX_PLAIN_SIZE:
        raise VaultFormatError(f"bad plain_size {plain_size}")
    if len(object_uuid) != UUID_LEN or len(nonce_prefix) != 16:
        raise VaultFormatError("uuid/nonce_prefix length error")
    if len(wrapped_dek) != WRAPPED_DEK_LEN:
        raise VaultFormatError("wrapped_dek length error")
    return FileHeader(
        plain_size=plain_size, chunk_size=chunk_size, version=version,
        object_uuid=object_uuid, nonce_prefix=nonce_prefix,
        wrapped_dek=wrapped_dek, header_tag=header_tag,
    )


def looks_like_vault_file(path) -> bool:
    """快探：文件头 magic 是否 PVLTF001（用于迁移恢复时判定密文/明文）。"""
    try:
        with open(path, "rb") as fh:
            return fh.read(8) == MAGIC
    except OSError:
        return False


def build_chunk_aad(vault_uuid: bytes, header: FileHeader, index: int) -> bytes:
    return b"".join([
        vault_uuid,
        header.object_uuid,
        struct.pack(">H", header.version),
        struct.pack(">Q", index),
        struct.pack(">Q", header.plain_size),
        struct.pack(">I", header.chunk_size),
    ])


def build_chunk_nonce(header: FileHeader, index: int) -> bytes:
    return header.nonce_prefix + struct.pack(">Q", index)
