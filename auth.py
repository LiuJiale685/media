"""媒体服务的用户系统：账号口令（PBKDF2）+ TOTP 双因素 + 签名会话 Cookie。

设计要点（零第三方硬依赖）：
- 口令：PBKDF2-HMAC-SHA256 + 随机盐，只存派生值，永不落明文。
- 双因素：RFC 6238 TOTP（HMAC-SHA1，30 秒步长，6 位），密钥 base32 存盘；
  校验放行前后各 1 个步长容忍时钟漂移，且同一步长只能用一次（防重放）。
- 会话：无状态签名 Cookie「用户名.到期时间.会话版本.HMAC」，密钥存 auth.json，
  服务重启不掉登录；Cookie 为 HttpOnly + SameSite=Strict。改密码会递增用户的
  会话版本，使其它端的旧 Cookie 全部失效。
- 账号数据存同目录 auth.json（已被 .gitignore 排除，切勿提交）。

命令行入口在 media_service.py：--set-user / --del-user / --list-users。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import struct
import threading
import time
from pathlib import Path
from urllib.parse import quote

BASE_DIR = Path(__file__).resolve().parent
AUTH_PATH = BASE_DIR / "auth.json"

PBKDF2_ITERATIONS = 240_000
TOTP_STEP = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1            # 允许前后各 1 步（±30 秒）
SESSION_TTL = 12 * 3600    # 会话有效期（秒），登录时可在配置里覆盖
SESSION_COOKIE = "media_session"

# 同一来源连续失败的口令/TOTP 次数上限与锁定时间（进程内计数，重启清零）
MAX_FAILS = 5
LOCK_SECONDS = 300

_ISSUER = "收藏媒体库"
_lock = threading.Lock()
_fails: dict[str, tuple[int, float]] = {}   # 来源 → (失败次数, 最近失败时刻)


# --------------------------------------------------------------------------- #
# 账号文件读写
# --------------------------------------------------------------------------- #
def _read() -> dict:
    if not AUTH_PATH.exists():
        return {}
    try:
        data = json.loads(AUTH_PATH.read_text("utf-8"))
    except (json.JSONDecodeError, OSError):
        raise SystemExit(f"{AUTH_PATH.name} 内容损坏，请修复或删除后重新创建账号。")
    return data if isinstance(data, dict) else {}


def _write(data: dict) -> None:
    tmp = AUTH_PATH.with_name(AUTH_PATH.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, AUTH_PATH)


def _session_secret(data: dict) -> str:
    """签名密钥：首次使用时生成并落盘，保证重启后已登录会话仍然有效。"""
    if not data.get("session_secret"):
        data["session_secret"] = secrets.token_hex(32)
        _write(data)
    return data["session_secret"]


def has_user() -> bool:
    """是否已配置至少一个可登录账号。"""
    return bool((_read().get("users") or {}))


def users() -> list[dict]:
    """账号概要（不含口令派生值与 TOTP 密钥明文，仅供命令行展示）。"""
    return [{"username": u, "created_at": v.get("created_at", ""),
             "last_login": v.get("last_login", "")}
            for u, v in sorted((_read().get("users") or {}).items())]


# --------------------------------------------------------------------------- #
# 口令
# --------------------------------------------------------------------------- #
def hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                                PBKDF2_ITERATIONS)
    return salt.hex(), digest.hex()


def verify_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    _, calc = hash_password(password, salt)
    return hmac.compare_digest(calc, hash_hex)


def check_password_strength(password: str) -> str | None:
    """返回错误提示；合规返回 None。"""
    if len(password or "") < 8:
        return "密码至少 8 位"
    if len(set(password)) < 4:
        return "密码过于简单（字符种类太少）"
    return None


# --------------------------------------------------------------------------- #
# TOTP（RFC 6238）
# --------------------------------------------------------------------------- #
_B32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _b32decode(secret: str) -> bytes:
    clean = "".join(c for c in (secret or "").upper() if c in _B32_ALPHABET)
    if not clean:
        raise ValueError("TOTP 密钥为空")
    pad = (-len(clean)) % 8
    return base64.b32decode(clean + "=" * pad)


def _hotp(key: bytes, counter: int) -> str:
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF)
    return str(code % (10 ** TOTP_DIGITS)).zfill(TOTP_DIGITS)


def totp_at(secret: str, timestamp: float | None = None) -> str:
    counter = int((timestamp if timestamp is not None else time.time()) // TOTP_STEP)
    return _hotp(_b32decode(secret), counter)


def totp_verify(secret: str, code: str, last_step: int = 0) -> int | None:
    """校验 6 位动态码；通过返回所用步长（用于防重放），否则返回 None。"""
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(code) != TOTP_DIGITS:
        return None
    try:
        key = _b32decode(secret)
    except (ValueError, binascii.Error):
        return None
    now = int(time.time() // TOTP_STEP)
    for step in range(now - TOTP_WINDOW, now + TOTP_WINDOW + 1):
        if step <= last_step:
            continue        # 该步长已用过，拒绝重放
        if hmac.compare_digest(_hotp(key, step), code):
            return step
    return None


def otpauth_uri(username: str, secret: str) -> str:
    """手机验证器（Google Authenticator / 1Password / Aegis…）扫码用的标准 URI。"""
    label = f"{_ISSUER}:{username}"
    return ("otpauth://totp/" + quote(label) + f"?secret={secret}"
            f"&issuer={quote(_ISSUER)}&algorithm=SHA1&digits={TOTP_DIGITS}"
            f"&period={TOTP_STEP}")


# --------------------------------------------------------------------------- #
# 会话 Cookie
# --------------------------------------------------------------------------- #
def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _session_ver(user: dict | None) -> int:
    return int((user or {}).get("session_ver") or 0)


def issue_session(username: str, ttl: int | None = None) -> tuple[str, int]:
    """签发会话令牌，返回 (Cookie 值, 有效秒数)。"""
    data = _read()
    ttl = int(data.get("session_ttl") or SESSION_TTL)
    expires = int(time.time()) + ttl
    ver = _session_ver((data.get("users") or {}).get(username))
    payload = f"{username}.{expires}.{ver}"
    return f"{payload}.{_sign(_session_secret(data), payload)}", ttl


def verify_session(token: str | None) -> str | None:
    """校验 Cookie，通过返回用户名，否则返回 None。"""
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 4:
        return None
    username, expires, ver, sig = parts
    if not expires.isdigit() or int(expires) < time.time():
        return None
    data = _read()
    user = (data.get("users") or {}).get(username)
    if user is None:
        return None
    if ver != str(_session_ver(user)):
        return None          # 改过密码：旧会话版本已失效
    expected = _sign(_session_secret(data), f"{username}.{expires}.{ver}")
    if not hmac.compare_digest(sig, expected):
        return None
    return username


# --------------------------------------------------------------------------- #
# 登录校验（口令 + TOTP）与失败限速
# --------------------------------------------------------------------------- #
def _locked(source: str) -> int:
    count, last = _fails.get(source, (0, 0.0))
    if count < MAX_FAILS:
        return 0
    remain = int(LOCK_SECONDS - (time.time() - last))
    return remain if remain > 0 else 0


def _note_fail(source: str) -> None:
    count, _ = _fails.get(source, (0, 0.0))
    _fails[source] = (count + 1, time.time())


def _clear_fail(source: str) -> None:
    _fails.pop(source, None)


def authenticate(username: str, password: str, code: str,
                 source: str = "") -> tuple[bool, str]:
    """口令 + TOTP 双因素校验；返回 (是否通过, 失败原因)。"""
    with _lock:
        remain = _locked(source)
        if remain:
            return False, f"尝试过于频繁，请 {remain} 秒后再试"

        data = _read()
        user = (data.get("users") or {}).get(username or "")
        if user is None:
            _note_fail(source)
            return False, "账号或密码错误"
        if not verify_password(password or "", user.get("salt", ""),
                               user.get("hash", "")):
            _note_fail(source)
            return False, "账号或密码错误"
        step = totp_verify(user.get("totp_secret", ""), code,
                           int(user.get("totp_step", 0)))
        if step is None:
            _note_fail(source)
            return False, "动态验证码不正确或已使用"

        # 通过：记账最后一次登录与已消费的步长（防同码重放）
        user["last_login"] = time.strftime("%Y-%m-%d %H:%M:%S")
        user["totp_step"] = step
        _write(data)
        _clear_fail(source)
        return True, ""


# --------------------------------------------------------------------------- #
# 账号维护（命令行 / 首次启动网页建档共用）
# --------------------------------------------------------------------------- #
def create_user(username: str, password: str, secret: str | None = None) -> str:
    """新建或重置账号（重置口令时会换新 TOTP 密钥），返回 TOTP 密钥。"""
    username = (username or "").strip()
    if not username or any(c in username for c in "/\\ .:"):
        raise ValueError("用户名不能为空，且不能包含 / \\ 空格 . : 等字符")
    err = check_password_strength(password)
    if err:
        raise ValueError(err)
    salt, digest = hash_password(password)
    secret = secret or new_totp_secret()
    data = _read()
    user_map = data.setdefault("users", {})
    prev_ver = _session_ver(user_map.get(username))
    user_map[username] = {
        "salt": salt,
        "hash": digest,
        "totp_secret": secret,
        "totp_step": 0,
        "session_ver": prev_ver + 1,     # 重置账号使旧会话失效
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "last_login": "",
    }
    _write(data)
    return secret


def change_password(username: str, old_password: str, new_password: str,
                    source: str = "") -> tuple[bool, str, int]:
    """修改登录口令（不换 TOTP 密钥，递增会话版本使其它端 Cookie 失效）。

    返回 (是否成功, 失败原因, 建议的 HTTP 状态码)。
    """
    with _lock:
        remain = _locked(source)
        if remain:
            return False, f"尝试过于频繁，请 {remain} 秒后再试", 429
        data = _read()
        user = (data.get("users") or {}).get(username or "")
        if user is None:
            return False, "账号不存在", 401
        if not verify_password(old_password or "", user.get("salt", ""),
                               user.get("hash", "")):
            _note_fail(source)
            return False, "旧密码错误", 401
        err = check_password_strength(new_password)
        if err:
            return False, err, 400
        if verify_password(new_password, user.get("salt", ""), user.get("hash", "")):
            return False, "新密码不能与旧密码相同", 400
        salt, digest = hash_password(new_password)
        user["salt"] = salt
        user["hash"] = digest
        user["session_ver"] = _session_ver(user) + 1
        _write(data)
        _clear_fail(source)
        return True, "", 200


def delete_user(username: str) -> bool:
    data = _read()
    if username not in (data.get("users") or {}):
        return False
    data["users"].pop(username)
    _write(data)
    return True


def totp_secret_of(username: str) -> str:
    """重新展示某账号的 TOTP 密钥（仅命令行用，便于重新绑定验证器）。"""
    return ((_read().get("users") or {}).get(username) or {}).get("totp_secret", "")
