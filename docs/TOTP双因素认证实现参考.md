# TOTP 双因素认证实现参考（交付给另一项目的实现 Agent）

> 目标：在另一个项目中复刻本项目的「用户名 + 密码 + TOTP 动态验证码」登录体系。
> 本文所有引用均给出**完整绝对路径**（指向本仓库 `d:\workspaces\trae\media`），
> 另一个项目请先阅读对应文件，再按第 8 节清单落地。
> 默认**零第三方依赖**，只用 Python 标准库（`hashlib/hmac/base64/secrets/struct`）+ 前端原生 `fetch`。

---

## 1. 总体设计

| 层次 | 做法 |
| --- | --- |
| 口令 | PBKDF2-HMAC-SHA256，随机 16 字节盐，240000 轮；只存 `salt`/`hash`，永不落明文 |
| 动态验证码 | RFC 6238 TOTP：HMAC-SHA1，30 秒时间步，6 位数字，密钥 20 字节随机数 base32 存盘 |
| 抗时钟漂移 | 校验当前步长 ±1（即前后各 30 秒） |
| 抗重放 | 账号记录 `totp_step`（上次成功消费的时间步），`step <= last_step` 直接拒绝 |
| 会话 | 无状态签名 Cookie `media_session`，格式 `用户名.过期时间.会话版本.HMAC-SHA256` |
| 会话失效 | 每个用户有 `session_ver`；改密码/重置账号递增它，旧 Cookie 全部失效 |
| 防爆破 | 同一来源（客户端 IP）连续失败 5 次锁定 300 秒（进程内计数） |
| 存储 | 同目录 `auth.json`（`os.chmod 600`，已 `.gitignore`） |
| 绑定验证器 | 标准 `otpauth://totp/...` URI，可被 Google Authenticator / 1Password / Aegis 扫码 |

### 登录时序

```
浏览器 / 客户端                    服务端
   |  POST /api/auth/login            |
   |  {username, password, code}      |
   |--------------------------------->|  _check_origin() 校验 Origin/Referer
   |                                  |  authenticate():
   |                                  |    1) 限速检查 _locked(source)
   |                                  |    2) 取用户（不存在也计一次失败）
   |                                  |    3) verify_password()  PBKDF2 比对
   |                                  |    4) totp_verify()      6 位码 + 步长 > totp_step
   |                                  |    5) 写 last_login / totp_step，清失败计数
   |                                  |    6) issue_session() 签发 Cookie
   |  Set-Cookie: media_session=...   |
   |<---------------------------------|  200 {"ok": true}
```

---

## 2. 核心文件：认证模块（整份可复用）

**完整路径：`d:\workspaces\trae\media\auth.py`**（343 行，无业务耦合，可直接复制改名）

### 2.1 常量（[auth.py#L30-L46](file:///d:/workspaces/trae/media/auth.py#L30-L46)）

```python
BASE_DIR = Path(__file__).resolve().parent
AUTH_PATH = BASE_DIR / "auth.json"

PBKDF2_ITERATIONS = 240_000
TOTP_STEP = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1            # 允许前后各 1 步（±30 秒）
SESSION_TTL = 12 * 3600    # 会话有效期（秒），登录时可在配置里覆盖
SESSION_COOKIE = "media_session"

MAX_FAILS = 5
LOCK_SECONDS = 300

_ISSUER = "收藏媒体库"
_lock = threading.Lock()
_fails: dict[str, tuple[int, float]] = {}   # 来源 → (失败次数, 最近失败时刻)
```

注意：
- `AUTH_PATH` 是模块级变量，测试里可直接 `auth.AUTH_PATH = tmp / "auth.json"` 指向临时文件
  （见 `d:\workspaces\trae\media\tests\e2e_vault_service.py` 第 52-57 行 `make_account()`）。
- `_fails` 是**进程内字典**，重启清零；若要多进程部署需换共享存储。

### 2.2 账号文件读写（[auth.py#L52-L77](file:///d:/workspaces/trae/media/auth.py#L52-L77)）

```python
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
```

写入要点：**临时文件 + `os.replace` 原子替换**，避免并发写坏 JSON。

### 2.3 口令（[auth.py#L95-L117](file:///d:/workspaces/trae/media/auth.py#L95-L117)）

```python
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
```

比对一律用 `hmac.compare_digest`，不要用 `==`。

### 2.4 TOTP（[auth.py#L123-L173](file:///d:/workspaces/trae/media/auth.py#L123-L173)）

```python
_B32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"

def new_totp_secret() -> str:
    # 20 字节随机数 → base32 无填充（与 RFC 6238 推荐密钥长度一致）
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
```

实现注意点（容易踩坑）：
1. **动态截断**（offset = `digest[-1] & 0x0F`），取 4 字节后 `& 0x7FFFFFFF` 去符号位。
2. `struct.pack(">Q", counter)` 必须大端 8 字节无符号。
3. 用户输入可能带空格/非数字，先过滤 `isdigit()`。
4. `totp_verify` 返回值是**命中的步长**，不是 bool —— 调用方要把它写回 `totp_step` 才能防重放。
5. `secret` 存盘是 base32 明文；若另一项目已有加密存储（如 KMS），可对字段加密后再存。

### 2.5 会话 Cookie 签名（[auth.py#L179-L217](file:///d:/workspaces/trae/media/auth.py#L179-L217)）

```python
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
```

Cookie 载荷用 `.` 分隔，所以**用户名禁止包含 `.` `/` `\` 空格 `:`**（见 `create_user` 的校验）。
`session_ttl` 支持在 `auth.json` 顶层覆盖（默认 43200 秒）。

### 2.6 登录校验 + 失败限速（[auth.py#L223-L268](file:///d:/workspaces/trae/media/auth.py#L223-L268)）

```python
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
```

要点：用户不存在时**不区分提示**（统一「账号或密码错误」），但同样计入失败次数；
整个函数持模块级锁，防止并发写 `auth.json` 与计数竞争。

### 2.7 账号维护：[create_user / change_password / delete_user](file:///d:/workspaces/trae/media/auth.py#L274-L343)

```python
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
    返回 (是否成功, 失败原因, 建议的 HTTP 状态码)。"""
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
```

其他导出函数：
- `has_user() -> bool`（[auth.py#L80-L82](file:///d:/workspaces/trae/media/auth.py#L80-L82)）
- `users() -> list[dict]`（[auth.py#L85-L89](file:///d:/workspaces/trae/media/auth.py#L85-L89)，只返回 username/created_at/last_login，**不返回密钥**）
- `delete_user(username) -> bool`（[auth.py#L332-L338](file:///d:/workspaces/trae/media/auth.py#L332-L338)）
- `totp_secret_of(username) -> str`（[auth.py#L341-L343](file:///d:/workspaces/trae/media/auth.py#L341-L343)，仅命令行重新展示用）

### 2.8 `auth.json` 实际结构（参考格式，勿照抄密钥）

```json
{
  "users": {
    "<用户名>": {
      "salt": "<32 位十六进制，16 字节>",
      "hash": "<64 位十六进制，PBKDF2 派生值>",
      "totp_secret": "<base32 字符串，20 字节随机数无填充>",
      "totp_step": 0,
      "session_ver": 1,
      "created_at": "2026-01-01 00:00:00",
      "last_login": ""
    }
  },
  "session_secret": "<64 位十六进制，secrets.token_hex(32)>",
  "session_ttl": 43200
}
```
（`session_ttl` 为可选顶层字段，不写则用默认 12 小时。以上为字段格式示例，**不要照抄真实密钥**；
字段名与顺序与实际文件一致。）

---

## 3. HTTP 服务端接入

**完整路径：`d:\workspaces\trae\media\media_service.py`**（约 6000 行，`Handler(BaseHTTPRequestHandler)`）

### 3.1 鉴权总开关

- 常量：`AUTH_DISABLED_BY_DEFAULT = False`（[media_service.py#L3875-L3885](file:///d:/workspaces/trae/media/media_service.py#L3875-L3885)）
  默认**需要登录**；注释块里写明了「加密库存在时绝不能免鉴权」。
- 类属性：`Handler.AUTH_DISABLED` / `Handler.HTTPS_ENABLED`（[media_service.py#L3891-L3893](file:///d:/workspaces/trae/media/media_service.py#L3891-L3893)）
- 命令行覆盖：`--auth` / `--no-auth` 互斥组（[media_service.py#L5834-L5838](file:///d:/workspaces/trae/media/media_service.py#L5834-L5838)），
  启动时在 `main()` 里写入 `Handler.AUTH_DISABLED`（[media_service.py#L5973-L5999](file:///d:/workspaces/trae/media/media_service.py#L5973-L5999)）。
  - 若存在加密库，`--no-auth` 会被强制忽略（[media_service.py#L5937-L5944](file:///d:/workspaces/trae/media/media_service.py#L5937-L5944)），
    且无账号时拒绝启动（[media_service.py#L5945-L5950](file:///d:/workspaces/trae/media/media_service.py#L5945-L5950)）。

### 3.2 会话识别与拦截（[media_service.py#L3978-L4016](file:///d:/workspaces/trae/media/media_service.py#L3978-L4016)）

```python
PUBLIC_PATHS = {"/login.html", "/login.js", "/app.css", "/app-common.js",
                "/favicon.ico"}

def _cookie_token(self) -> str | None:
    raw = self.headers.get("Cookie")
    if not raw:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:
        return None
    morsel = jar.get(auth_mod.SESSION_COOKIE)
    return morsel.value if morsel else None

def current_user(self) -> str | None:
    if Handler.AUTH_DISABLED:
        return NO_AUTH_USER        # "(免鉴权)"
    return auth_mod.verify_session(self._cookie_token())

def _deny(self, path: str) -> bool:
    """未登录拦截。返回 True 表示已给出响应，调用方应立即 return。"""
    if Handler.AUTH_DISABLED:
        return False
    if path in self.PUBLIC_PATHS or path.startswith("/api/auth/"):
        return False            # 登录/登出/改密接口自身免拦截
    if self.current_user():
        return False
    if (path.startswith("/api/") or path.startswith("/thumb/")
            or path.startswith("/media/")):
        self.send_error_json("未登录或登录已过期", 401)
    else:
        nxt = urllib.parse.quote(self.path or "/viewer.html", safe="")
        self.redirect(f"/login.html?next={nxt}")
    return True
```

注意：`/api/auth/` 前缀整体放行，所以 **`/api/auth/password` 必须在 handler 内部自己再查 `current_user()`**
（见 [media_service.py#L4416-L4424](file:///d:/workspaces/trae/media/media_service.py#L4416-L4424)）。

### 3.3 Cookie 写入（[media_service.py#L4018-L4029](file:///d:/workspaces/trae/media/media_service.py#L4018-L4029)）

```python
def _set_session_cookie(self, token: str, ttl: int) -> list[tuple[str, str]]:
    # 仅 --https 部署时加 Secure（HTTP 下强制加会让登录完全失效）
    secure = "; Secure" if Handler.HTTPS_ENABLED else ""
    return [("Set-Cookie",
             f"{auth_mod.SESSION_COOKIE}={token}; Path=/; Max-Age={ttl}; "
             f"HttpOnly; SameSite=Strict{secure}")]

def _clear_session_cookie(self) -> list[tuple[str, str]]:
    secure = "; Secure" if Handler.HTTPS_ENABLED else ""
    return [("Set-Cookie",
             f"{auth_mod.SESSION_COOKIE}=; Path=/; Max-Age=0; "
             f"HttpOnly; SameSite=Strict{secure}")]
```

### 3.4 路由接入点

| 路由 | 方法 | 位置 | 行为 |
| --- | --- | --- | --- |
| `/api/auth/login` | POST | [media_service.py#L4389-L4406](file:///d:/workspaces/trae/media/media_service.py#L4389-L4406) | 读 JSON 三个字段 → `authenticate()` → 成功 `issue_session()` 并写 Cookie |
| `/api/auth/logout` | POST | [media_service.py#L4407-L4409](file:///d:/workspaces/trae/media/media_service.py#L4407-L4409) | 清 Cookie |
| `/api/auth/session` | GET | [media_service.py#L4067-L4071](file:///d:/workspaces/trae/media/media_service.py#L4067-L4071) | 返回 `{ok, authenticated, user, no_auth}` |
| `/api/auth/password` | POST | [media_service.py#L4416-L4447](file:///d:/workspaces/trae/media/media_service.py#L4416-L4447) | 改密；成功后给当前端换发新 Cookie |
| 全部 POST 前置 | — | [media_service.py#L4384-L4387](file:///d:/workspaces/trae/media/media_service.py#L4384-L4387) | `_check_origin()`：Origin/Referer 的 netloc 必须等于 Host，否则 403 |

登录 handler 原文（HTML 前端与桌面客户端共用的入口）：

```python
if path == "/api/auth/login":
    body = self.read_json()
    try:
        ok, reason = auth_mod.authenticate(
            str(body.get("username") or "").strip(),
            str(body.get("password") or ""),
            str(body.get("code") or ""),
            source=self._client())
    except SystemExit as exc:
        self.send_error_json(str(exc), 500)
        return
    if not ok:
        self.send_error_json(reason, 401)
        return
    token, ttl = auth_mod.issue_session(
        str(body.get("username") or "").strip())
    self.send_json({"ok": True}, headers=self._set_session_cookie(token, ttl))
    return
```

其他相关 helper：
- `_check_origin()`（[media_service.py#L3959-L3968](file:///d:/workspaces/trae/media/media_service.py#L3959-L3968)）：防跨站 POST
- `read_json()`（[media_service.py#L3919-L3933](file:///d:/workspaces/trae/media/media_service.py#L3919-L3933)）：带请求体的 POST 必须 `Content-Type: application/json`，否则 415
- `_client()`（[media_service.py#L3999-L4000](file:///d:/workspaces/trae/media/media_service.py#L3999-L4000)）：限速用的来源 IP
- GET 与 POST 入口都在业务处理前调用 `if self._deny(path): return`（GET 在 [L4062-L4063](file:///d:/workspaces/trae/media/media_service.py#L4062-L4063)，POST 在 [L4411-L4412](file:///d:/workspaces/trae/media/media_service.py#L4411-L4412)）

---

## 4. Web 前端接入

| 文件 | 完整路径 | 说明 |
| --- | --- | --- |
| 登录页 | `d:\workspaces\trae\media\web\login.html` | 三个输入框（username / password / code）+ 错误提示区 |
| 登录脚本 | `d:\workspaces\trae\media\web\login.js` | 提交 `/api/auth/login`，成功后跳 `next`（仅允许站内相对路径，防开放重定向） |
| 公共请求封装 | `d:\workspaces\trae\media\web\app-media.js` | 全局 fetch 拦截 401 → `location.replace("/login.html?next=...")`（见第 12-19 行）；侧栏 `initUserBadge()`（第 555-569 行）读 `/api/auth/session`，`no_auth` 时只展示 `(免鉴权)` 不显示退出 |

登录页关键表单字段（`d:\workspaces\trae\media\web\login.html` 第 16-29 行）：

```html
<input id="username" type="text" autocomplete="username" required autofocus>
<input id="password" type="password" autocomplete="current-password" required>
<input id="code" type="text" inputmode="numeric" pattern="[0-9]*" maxlength="6"
       autocomplete="one-time-code" placeholder="000000" required>
```

提交逻辑（`d:\workspaces\trae\media\web\login.js` 第 16-44 行）：前端只校验非空，**验证码格式校验留给服务端**
（服务端 `totp_verify` 过滤非数字并校验 6 位）。`autocomplete="one-time-code"` 让手机短信/验证器自动填充。

`targetAfterLogin()`（`d:\workspaces\trae\media\web\login.js` 第 3-8 行）：只接受 `startsWith("/") && !startsWith("//")` 的 `next`。

---

## 5. 桌面客户端接入（PySide6，可选）

| 文件 | 完整路径 | 说明 |
| --- | --- | --- |
| API 封装 | `d:\workspaces\trae\media\client\api.py` | `SESSION_COOKIE`（第 15 行）、`session_info()`（第 110-111）、`login()`（第 113-119）、`logout()`（第 121-127）、`change_password()`（第 129-135） |
| 登录对话框 | `d:\workspaces\trae\media\client\login.py` | `LoginDialog`（第 31-90 行）：用户名/密码/动态码三输入 + `run_async` 异步登录；`UnlockDialog`（保险箱密码，另一套） |
| 启动流程 | `d:\workspaces\trae\media\client_app.py` | 第 390-406 行：先 `session_info()`，未登录弹 `LoginDialog`，已登录直接进主窗口 |
| 修改密码 | `d:\workspaces\trae\media\client_app.py` 第 85 行（按钮 tooltip）、第 302-307 行 | 调 `session.change_password()` |

客户端 `ApiSession.login(username, password, code)` 直接 POST 同三个字段；
Cookie 由 `requests.Session` 自动保存（`client/api.py` 第 99-104 行有 cookie 同步逻辑）。

---

## 6. 命令行账号维护

都在 `d:\workspaces\trae\media\media_service.py`：

| 命令 | 实现位置 | 行为 |
| --- | --- | --- |
| `python media_service.py --set-user [NAME]` | [L5461-L5480](file:///d:/workspaces/trae/media/media_service.py#L5461-L5480) `add_user_cli()` | 交互输入密码两遍 → `create_user()` → 打印 base32 密钥 + `otpauth://` URI |
| `--list-users` | [L5483-L5491](file:///d:/workspaces/trae/media/media_service.py#L5483-L5491) `list_users_cli()` | 列用户名/创建时间/最近登录 |
| `--del-user NAME` | [L5494](file:///d:/workspaces/trae/media/media_service.py#L5494) 起 `delete_user_cli()` | 删除账号 |
| `--show-totp NAME` | [L5744-L5751](file:///d:/workspaces/trae/media/media_service.py#L5744-L5751) | 重新打印密钥、URI、当前动态码（换手机重绑用） |

参数定义见 [media_service.py#L5839-L5846](file:///d:/workspaces/trae/media/media_service.py#L5839-L5846)。
`_prompt_secret()` 用于隐藏密码输入（同文件内，搜索 `def _prompt_secret`）。

---

## 7. 测试参考

**完整路径：`d:\workspaces\trae\media\tests\e2e_vault_service.py`**

- `make_account(tmp)`（第 52-57 行）：把 `auth.AUTH_PATH` 指向临时目录，创建账号，返回 `(user, totp_secret)`。
- `login(port, user, secret)`（第 60-74 行）：`auth_mod.totp_at(secret)` 生成当前码 → POST `/api/auth/login` → 从 `Set-Cookie` 截出 `media_session=...` 供后续请求 `Cookie` 头使用。

另一项目做自动化测试时照这个模式即可，无需真实手机。

补充：`.gitignore`（`d:\workspaces\trae\media\.gitignore` 第 9-10 行）已排除 `auth.json` / `auth.json.tmp`，
另一项目建同名文件时确保同样忽略。

---

## 8. 在另一个项目落地的实现清单

1. **拷/写认证模块**（对应第 2 节）
   - [ ] 常量：PBKDF2 迭代数、TOTP 步长/位数/窗口、会话 TTL、Cookie 名、限速参数
   - [ ] `auth.json` 原子读写（tmp + `os.replace` + chmod 600）
   - [ ] `hash_password` / `verify_password` / `check_password_strength`
   - [ ] `new_totp_secret` / `_b32decode` / `_hotp` / `totp_at` / `totp_verify` / `otpauth_uri`
   - [ ] `issue_session` / `verify_session` / `_sign` / `_session_secret`
   - [ ] `authenticate`（含 `_locked` / `_note_fail` / `_clear_fail`）
   - [ ] `create_user` / `change_password` / `delete_user` / `has_user` / `users` / `totp_secret_of`
2. **HTTP 层**
   - [ ] `PUBLIC_PATHS` 白名单 + 登录页/静态资源放行
   - [ ] `current_user()` 从 Cookie 取 token 调 `verify_session`
   - [ ] 统一拦截：API/受保护资源返回 401，HTML 页面 302 到 `/login.html?next=...`
   - [ ] `POST /api/auth/login`（读三字段 → authenticate → issue_session → Set-Cookie）
   - [ ] `POST /api/auth/logout` 清 Cookie
   - [ ] `GET /api/auth/session` 返回 authenticated/user
   - [ ] `POST /api/auth/password`（内部再查登录态，改密后换发当前端 Cookie）
   - [ ] 所有 POST 校验 Origin/Referer（或至少 SameSite + CSRF token，二选一）
   - [ ] Cookie：`HttpOnly; SameSite=Strict; Path=/; Max-Age=ttl`，HTTPS 时加 `Secure`
   - [ ] 登录门禁默认开启（若另一项目有加密/敏感数据，禁止默认免鉴权）
3. **前端**
   - [ ] `/login.html` 三输入框（动态码 `inputmode="numeric" maxlength="6" autocomplete="one-time-code"`）
   - [ ] 登录成功后跳 `next`，但限制为站内相对路径
   - [ ] 全局 401 拦截跳登录页
4. **CLI**
   - [ ] `--set-user` / `--list-users` / `--del-user` / `--show-totp`
5. **安全与工程**
   - [ ] `auth.json` 加 `.gitignore`，启动/日志不打印密钥与口令
   - [ ] 用户名不允许 `.` `/` `\` 空格 `:`（会话载荷分隔符）
   - [ ] 登录响应统一错误文案，不泄露用户名是否存在
   - [ ] 写一条使用 `totp_at(secret)` 的登录测试

---

## 9. 设计取舍与已知注意点

- **为什么不用图片验证码**：本项目是内网/个人媒体库，图片验证码防的是机器批量注册/撞库；
  TOTP 提供的是**更强的账号级双因素**（即使密码泄露也无法登录），且无第三方依赖、无图形库依赖。
- **为什么用无状态 Cookie 而非服务端 session 表**：重启不掉登录、多进程可共享（只要同一 `auth.json`），
  代价是**无法单条吊销某次登录**，只能通过递增 `session_ver` 吊销该用户全部会话（改密码/重置账号即发生）。
- **`totp_step` 防重放是全局每用户一个值**：如果两台设备用同一个动态码先后登录，后一次会被拒（提示「动态验证码不正确或已使用」），
  这是预期行为；等下一个 30 秒窗口即可。
- **时钟必须同步**：TOTP 依赖服务端与手机验证器时钟一致；已给 ±30s 容忍，但若偏差超过 30s 需校准系统时间。
- **限速是进程内的**：`_fails` 重启清零；若项目有多进程/多实例，请换成共享存储（如 Redis / 数据库表）。
- **don't trust 前端**：动态码长度/数字校验在服务端做；前端 `pattern` 只是体验。
- **文档时效提醒**：同仓库 `d:\workspaces\trae\media\docs\免鉴权开关与恢复登录说明.md` 写于「默认免鉴权」时期，
  其中「状态：当前默认免鉴权」已过时；当前代码 `AUTH_DISABLED_BY_DEFAULT = False`（默认需登录），
  以 `d:\workspaces\trae\media\media_service.py` 第 3875-3885 行为准。
