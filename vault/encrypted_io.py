"""PVLT 文件的流式加密与随机读解密。

- encrypt_path：明文文件 → 密文文件（1 MiB 分块、逐块 AEAD、fsync）
- decrypt_path：密文文件 → 明文文件（迁移回滚用，流式解密并算 sha）
- EncryptedFileReader：密文文件 → 明文随机读（Range 请求、sha 校验、
  read/seek/tell 文件对象接口可直喂 PyAV / Pillow，全程不落明文盘）
"""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from . import crypto
from .format import (
    CHUNK_SIZE, HEADER_LEN, HEADER_BODY_LEN, FileHeader, VaultFormatError,
    build_chunk_aad, build_chunk_nonce, chunk_cipher_offset, chunk_plain_len,
    pack_header, pack_header_body, unpack_header,
)
from .vaultstore import VaultLocked, VaultStore

_READ_BUF = 1024 * 1024


def _wipe(buf) -> None:
    """V-18：原地清零 bytearray（best-effort，Python 不保证物理内存擦除）。"""
    if isinstance(buf, bytearray):
        for i in range(len(buf)):
            buf[i] = 0


def replace_with_retry(src, dst, attempts: int = 6, delay: float = 0.05) -> None:
    """os.replace，但对 Windows 上瞬时占用（杀软扫描/索引器/别的进程刚读完）做重试。

    实测：全量迁移时偶发 PermissionError [WinError 5]，稍等即成功，不能视为数据问题。
    """
    src, dst = Path(src), Path(dst)
    last = None
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:   # WinError 5/32：目标或源被短暂占用
            last = exc
            time.sleep(delay * (i + 1))
    raise last


@dataclass(frozen=True)
class EncryptResult:
    object_uuid: bytes
    plain_size: int
    sha256_hex: str


def encrypt_path(src: Path, dst: Path, store: VaultStore,
                 *, chunk_size: int = CHUNK_SIZE) -> EncryptResult:
    """把 src 明文流式加密写到 dst（dst 必须是尚不存在的新文件）。

    每次调用生成全新 object_uuid / DEK / nonce_prefix —— 确定性 nonce 封装
    的重用前提由此保证（见 vault.crypto.derive_nonce 注释）。

    plain_size 以 src 当前 stat 为准（AAD 绑定最终值，必须在加密前定死）；
    读完若与 stat 不符（源文件在加密期间被改动）则删除半成品并报错。
    """
    src, dst = Path(src), Path(dst)
    if dst.exists():
        raise FileExistsError(f"dst already exists: {dst}")
    if chunk_size != CHUNK_SIZE:
        # V-23：写入侧固定 1 MiB 分块（读侧按白名单校验）
        raise ValueError(f"unsupported chunk_size {chunk_size}")
    keys = store.keys
    plain_size = src.stat().st_size
    object_uuid = crypto.random_bytes(16)
    nonce_prefix = crypto.random_bytes(16)
    dek = bytearray(crypto.random_key())   # V-18：bytearray 便于原地清零
    wrapped_dek = store.wrap_dek(dek, object_uuid)

    header = FileHeader(plain_size=plain_size, chunk_size=chunk_size, version=1,
                        object_uuid=object_uuid, nonce_prefix=nonce_prefix,
                        wrapped_dek=wrapped_dek, header_tag=b"\x00" * 16)
    sha = hashlib.sha256()
    written = 0
    index = 0
    try:
        with open(src, "rb") as fin, open(dst, "xb") as fout:
            # 占位头（tag 最后一回写）
            fout.write(pack_header(plain_size, object_uuid, nonce_prefix,
                                   wrapped_dek, b"\x00" * 16, chunk_size))
            while True:
                chunk = fin.read(chunk_size)
                if not chunk:
                    break
                written += len(chunk)
                sha.update(chunk)
                aad = build_chunk_aad(keys.vault_uuid, header, index)
                nonce = build_chunk_nonce(header, index)
                fout.write(crypto.aead_encrypt(dek, chunk, nonce, aad))
                index += 1
            if written != plain_size:
                raise RuntimeError(
                    f"source changed during encryption: stat={plain_size} "
                    f"read={written}")
            fout.flush()
            os.fsync(fout.fileno())
            # 回写 header tag：写 104B 字段区 + 16B tag（正好覆盖占位头 120B）
            body = pack_header_body(plain_size, object_uuid, nonce_prefix,
                                    wrapped_dek, chunk_size)
            tag = store.compute_header_tag(body, object_uuid)
            fout.seek(0)
            fout.write(body + tag)
            fout.flush()
            os.fsync(fout.fileno())
    except Exception:
        try:
            dst.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        _wipe(dek)   # V-18：DEK 用完即原地清零
    return EncryptResult(object_uuid=object_uuid, plain_size=plain_size,
                         sha256_hex=sha.hexdigest())


def decrypt_path(src: Path, dst: Path, store: VaultStore) -> str:
    """把密文 src 解密写成明文 dst，返回明文 sha256 十六进制（回滚用）。

    一边解密一边算 sha，不额外多读一遍；dst 必须是尚不存在的新文件，
    失败时删除半成品——绝不留下「看起来像明文但被截断」的文件。
    """
    src, dst = Path(src), Path(dst)
    if dst.exists():
        raise FileExistsError(f"dst already exists: {dst}")
    sha = hashlib.sha256()
    written = 0
    try:
        with EncryptedFileReader(src, store) as rd, open(dst, "xb") as fout:
            for piece in rd.iter_plain():
                fout.write(piece)
                sha.update(piece)
                written += len(piece)
            fout.flush()
            os.fsync(fout.fileno())
            if written != rd.plain_size:
                raise VaultFormatError(
                    f"解密长度与头不符: {written} != {rd.plain_size}")
    except Exception:
        try:
            dst.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return sha.hexdigest()


class EncryptedFileReader:
    """密文文件的解密随机读。打开即校验 header_tag 并解封 DEK。

    认证语义：任何一块/头被篡改 → 抛 CryptoFailure，绝不返回部分明文。

    两套读接口：
    - read_at(start, length) / iter_range(...)：显式明文区间（HTTP Range 用）
    - read(size) / seek / tell：标准文件对象语义（PyAV / Pillow 直接可用）
    """

    def __init__(self, path, store: VaultStore):
        self.path = Path(path)
        self.store = store
        self._aborted = False
        keys = store.keys
        self._fh = open(self.path, "rb")
        try:
            raw = self._fh.read(HEADER_LEN)
            self.header = unpack_header(raw)
            h = self.header
            # V-15：文件实际长度必须与头推导出的 ciphertext_size 一致
            # （截断已被短读兜住，但尾部追加/拼接此前会被静默忽略）
            st = os.fstat(self._fh.fileno())
            if st.st_size != h.ciphertext_size:
                raise VaultFormatError(
                    f"ciphertext size mismatch: file={st.st_size} "
                    f"expected={h.ciphertext_size}")
            body = pack_header_body(h.plain_size, h.object_uuid, h.nonce_prefix,
                                    h.wrapped_dek, h.chunk_size, h.version)
            if not store.verify_header_tag(body, h.object_uuid, h.header_tag):
                raise crypto.CryptoFailure("header tag verification failed")
            # V-18：DEK 存 bytearray，close 时原地清零
            self._dek = bytearray(store.unwrap_dek(h.object_uuid, h.wrapped_dek))
            self._pos = 0
            self._keys = keys
            self._epoch = store.epoch   # 方案 §5.6：锁定/重解锁后本流立即失效
        except Exception:
            self._fh.close()
            raise
        store.register_reader(self)   # V-19：登记到 store，lock() 时可立即中止

    # ------------------------------------------------------------ 基本属性
    @property
    def plain_size(self) -> int:
        return self.header.plain_size

    def ciphertext_file_size(self) -> int:
        return self.path.stat().st_size

    # ----------------------------------------------------------- 显式区间 API
    def read_at(self, start: int, length: Optional[int] = None) -> bytes:
        """明文区间 [start, start+length) 整块返回（内存型，适合缩略图）。"""
        return b"".join(self.iter_range(start, length))

    def iter_range(self, start: int, length: Optional[int] = None,
                   out_chunk: int = 256 * 1024) -> Iterator[bytes]:
        """流式迭代明文区间，产出 ≤ out_chunk 的片段（serve_file 用）。

        V-16：out_chunk <= 0 直接抛 ValueError（此前 take=0 会死循环）。
        length<0 按 None 处理（读到明文末尾），length==0 返回空。
        """
        if out_chunk <= 0:
            raise ValueError(f"out_chunk must be positive, got {out_chunk}")
        h = self.header
        size = h.plain_size
        if start < 0:
            raise ValueError("negative start")
        if start >= size or length == 0:
            return
        if length is not None and length < 0:
            length = None
        end = size if length is None else min(start + length, size)
        pos = start
        while pos < end:
            take = min(out_chunk, end - pos)
            chunk = self._read_slice(pos, take)
            # V-19：yield 前再查一次中止标志，尽量压缩返回窗口
            if self._aborted:
                raise VaultLocked("vault locked (reader aborted)")
            yield chunk
            pos += take

    def _abort(self) -> None:
        """V-19：锁定瞬间由 store.lock() 调用：只置标志 + 关句柄，不等待线程。"""
        self._aborted = True
        try:
            self._fh.close()
        except Exception:
            pass

    def _read_slice(self, start: int, length: int) -> bytes:
        # V-16：length<=0 直接返回空，避免无意义解密
        if length <= 0:
            return b""
        if self._aborted:
            raise VaultLocked("vault locked (reader aborted)")
        h = self.header
        idx = start // h.chunk_size
        off_in_chunk = start % h.chunk_size
        out = bytearray()
        remaining = length
        while remaining > 0:
            if idx >= h.n_chunks:
                break
            # 每块校验纪元：锁定时立即中止（已发出的字节无法收回，但不会再吐新的）
            if self._aborted:
                raise VaultLocked("vault locked (reader aborted)")
            self.store.assert_epoch(self._epoch)
            cipher_len = chunk_plain_len(h, idx)
            self._fh.seek(chunk_cipher_offset(h, idx))
            ct = self._fh.read(cipher_len + 16)
            if len(ct) != cipher_len + 16:
                raise VaultFormatError(
                    "file truncated (ciphertext shorter than header)")
            aad = build_chunk_aad(self._keys.vault_uuid, h, idx)
            nonce = build_chunk_nonce(h, idx)
            plain = crypto.aead_decrypt(self._dek, ct, nonce, aad)
            piece = plain[off_in_chunk:off_in_chunk + remaining]
            out += piece
            remaining -= len(piece)
            off_in_chunk = 0
            idx += 1
        if len(out) != length:
            raise VaultFormatError("read past end of plaintext")
        return bytes(out)

    def iter_plain(self, out_chunk: int = _READ_BUF) -> Iterator[bytes]:
        yield from self.iter_range(0, None, out_chunk)

    def sha256_plain(self) -> str:
        d = hashlib.sha256()
        for piece in self.iter_plain():
            d.update(piece)
        return d.hexdigest()

    # -------------------------------------------------- 标准文件对象接口
    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            data = self.read_at(self._pos, None)
        else:
            data = self.read_at(self._pos, size)
        self._pos += len(data)
        return data

    def readinto(self, buffer) -> int:
        """PyAV / Pillow 走缓冲式读取时会调这个（方案 §2.1 要求的四个方法之一）。"""
        data = self.read(len(buffer))
        n = len(data)
        buffer[:n] = data
        return n

    def readall(self) -> bytes:
        return self.read()

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            self._pos = offset
        elif whence == os.SEEK_CUR:
            self._pos += offset
        elif whence == os.SEEK_END:
            self._pos = self.plain_size + offset
        else:
            raise ValueError(f"bad whence {whence}")
        if self._pos < 0:
            self._pos = 0
        return self._pos

    def tell(self) -> int:
        return self._pos

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    # ---------------------------------------------------------------- 收尾
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        self.store.unregister_reader(self)   # V-19：先注销，再关句柄
        if not self._fh.closed:
            self._fh.close()
        # V-18：原地清零（此前 bytearray(self._dek) 只清了副本）
        _wipe(self._dek)
        self._dek = bytearray()
