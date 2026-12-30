"""保险箱 HTTP 端到端演练：真实起 media_service，验证 423 / 解锁 / Range 206 / 缩略图。

独立进程运行（python tests/e2e_vault_service.py），自带临时库，不碰真实数据。
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="vault_http_"))

import media_store as ml  # noqa: E402

# 关键：必须在任何 ml.save_libraries() 之前把配置指向临时目录，
# 否则会把临时库写进仓库根的 libraries.json（曾经踩过。
ml.LIBRARIES_PATH = _TMP / "libraries.json"
ml.CONFIG_PATH = _TMP / "config.json"

from vault import runtime  # noqa: E402


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def build_library(tmp: Path) -> tuple[Path, str]:
    lib = tmp / "lib"
    lib.mkdir()
    libid = "e2e00001"
    ml.save_libraries([{"id": libid, "name": "E2E", "path": str(lib)}], libid)
    st = runtime.store(lib)
    st.create(b"e2e-http-password-123")
    st.lock()
    runtime.forget(lib)
    return lib, libid


def make_account(tmp: Path) -> tuple[str, str]:
    """建本地账号（库内有加密库时服务强制登录，E2E 必须带会话）。"""
    import auth
    auth.AUTH_PATH = tmp / "auth.json"
    secret = auth.create_user("e2e", "E2e-password-1")
    return "e2e", secret


def login(port: int, user: str, secret: str) -> str:
    import auth as auth_mod
    code = auth_mod.totp_at(secret)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request("POST", "/api/auth/login",
                 body=json.dumps({"username": user, "password": "E2e-password-1",
                                  "code": code}),
                 headers={"Content-Type": "application/json"})
    r = conn.getresponse()
    body = r.read()
    cookie = r.getheader("Set-Cookie") or ""
    conn.close()
    if r.status != 200:
        raise SystemExit(f"登录失败 {r.status} {body!r}")
    return cookie.split(";")[0]


def request(port: int, path: str, method="GET", body=None, headers=None, cookie=""):
    hdrs = dict(headers or {})
    if cookie:
        hdrs["Cookie"] = cookie
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request(method, path, body=body, headers=hdrs)
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, dict(r.getheaders()), data


def seed(lib: Path) -> bytes:
    """造一条 B 库记录 + 一个加密媒体文件 + 一张加密缩略图。"""
    import hashlib
    data = bytes(range(256)) * 8000          # 2 MB
    sha = hashlib.sha256(data).hexdigest()
    rel = "media/2026/01/e2e.jpg"
    p = lib / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    runtime.unlock(lib, b"e2e-http-password-123")
    runtime.encrypt_if_vaulted(p, sha_hint=sha)
    # V-06：库根已有 .vault ⇒ B 库必须是 SQLCipher（先建密文库，再写入行）
    from sqlcipher3 import dbapi2 as sc
    st = runtime.store(lib)
    db = Path(ml.library_db_path({"path": str(lib)}))
    if not db.exists() or db.stat().st_size == 0:
        c = sc.connect(str(db))
        c.execute(f"PRAGMA key = \"x'{st.db_key_hex()}'\"")
        c.execute("CREATE TABLE IF NOT EXISTS _init(x)")
        c.commit()
        c.close()

    from PIL import Image
    import io
    buf = io.BytesIO()
    Image.new("RGB", (320, 240), (200, 60, 60)).save(buf, "JPEG")
    thumb = ml.thumb_path(lib, sha)
    runtime.write_thumb(thumb, buf.getvalue())

    conn = ml.open_b_db(Path(ml.library_db_path({"path": str(lib)})))
    conn.execute(
        "INSERT OR REPLACE INTO files(sha256,path,name,size,duration,mime,kind,msg_id,"
        "grouped_id,caption,tags,date,mtime,indexed_at,state,source) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sha, rel, "e2e.jpg", len(data), None, "image/jpeg", "photo", 1,
         None, "", "e2e", "2026-01-01", p.stat().st_mtime, "2026-01-01", "local",
         "telegram"))
    conn.commit()
    conn.close()
    runtime.lock(lib)
    runtime.forget(lib)
    return sha


def main() -> int:
    tmp = _TMP
    env = dict(os.environ)
    env["VAULT_E2E_TMP"] = str(tmp)
    lib, libid = build_library(tmp)
    sha = seed(lib)
    user, totp_secret = make_account(tmp)
    port = free_port()

    # 服务用子进程起，配置指向临时库；auth.json 也指向临时目录
    script = tmp / "run_service.py"
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, r'{ROOT}')\n"
        "import media_store as ml, auth\n"
        f"ml.LIBRARIES_PATH = __import__('pathlib').Path(r'{tmp}') / 'libraries.json'\n"
        f"ml.CONFIG_PATH = __import__('pathlib').Path(r'{tmp}') / 'config.json'\n"
        f"auth.AUTH_PATH = __import__('pathlib').Path(r'{tmp}') / 'auth.json'\n"
        "import media_service\n"
        f"sys.argv = ['media_service.py', '--host', '127.0.0.1', '--port', '{port}']\n"
        "media_service.main()\n",
        encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(script)], cwd=str(ROOT), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    failed = []
    try:
        for _ in range(120):
            try:
                request(port, "/login.html")
                break
            except OSError:
                time.sleep(0.25)
        else:
            failed.append("服务未在 30s 内起来")
            raise SystemExit(1)

        cookie = login(port, user, totp_secret)
        kw = {"cookie": cookie}

        # 0) 未登录访问媒体必须 401（强制登录门禁生效）
        st_anon, _, _ = request(port, f"/media/{libid}/media/2026/01/e2e.jpg")
        print("anon media", st_anon)
        if st_anon != 401:
            failed.append(f"未登录应 401，实际 {st_anon}")

        # 1) 锁定状态：媒体与缩略图都必须 423
        st, _, body = request(port, "/api/vault/status", **kw)
        print("status", st, body[:120])
        st_media, _, _ = request(port, f"/media/{libid}/media/2026/01/e2e.jpg", **kw)
        st_thumb, _, _ = request(port, f"/thumb/{libid}/{sha}", **kw)
        print("locked media", st_media, "thumb", st_thumb)
        if st_media != 423 or st_thumb != 423:
            failed.append(f"锁定未拦截: media={st_media} thumb={st_thumb}")

        # 2) 错密码 401
        st_bad, _, _ = request(port, "/api/vault/unlock", "POST",
                               json.dumps({"library_id": libid, "password": "wrong"}),
                               {"Content-Type": "application/json"}, **kw)
        print("wrong pwd", st_bad)
        if st_bad != 401:
            failed.append(f"错密码应 401，实际 {st_bad}")

        # 3) 正确密码 200
        st_ok, _, _ = request(port, "/api/vault/unlock", "POST",
                              json.dumps({"library_id": libid,
                                          "password": "e2e-http-password-123"}),
                              {"Content-Type": "application/json"}, **kw)
        print("unlock", st_ok)
        if st_ok != 200:
            failed.append(f"解锁失败 {st_ok}")

        # 4) Range 206 且内容正确
        st_r, hdrs, data = request(port, f"/media/{libid}/media/2026/01/e2e.jpg",
                                   headers={"Range": "bytes=100000-100099"}, **kw)
        print("range", st_r, hdrs.get("Content-Range"), len(data))
        if st_r != 206 or len(data) != 100 or hdrs.get("Content-Range") != "bytes 100000-100099/2048000":
            failed.append(f"Range 不符: {st_r} {hdrs.get('Content-Range')} {len(data)}")
        if data != (bytes(range(256)) * 8000)[100000:100100]:
            failed.append("Range 内容不符")

        # 5) 整文件 GET 的 Content-Length 必须是明文大小
        st_f, hd, fb = request(port, f"/media/{libid}/media/2026/01/e2e.jpg", **kw)
        print("full", st_f, hd.get("Content-Length"), len(fb))
        if hd.get("Content-Length") != "2048000" or len(fb) != 2048000:
            failed.append(f"明文 Content-Length 不符: {hd.get('Content-Length')} / {len(fb)}")
        if fb != bytes(range(256)) * 8000:
            failed.append("整文件内容解密不符")

        # 6) 缩略图解锁后可读
        st_t, hdrs_t, tb = request(port, f"/thumb/{libid}/{sha}", **kw)
        print("thumb", st_t, hdrs_t.get("Content-Type"), len(tb))
        if st_t != 200 or not tb.startswith(b"\xff\xd8"):
            failed.append(f"缩略图异常 {st_t}")

        # 7) 重新锁定后再次 423
        request(port, "/api/vault/lock", "POST",
                json.dumps({"library_id": libid}),
                {"Content-Type": "application/json"}, **kw)
        st_lock, _, _ = request(port, f"/media/{libid}/media/2026/01/e2e.jpg", **kw)
        print("relock media", st_lock)
        if st_lock != 423:
            failed.append(f"重新锁定未生效 {st_lock}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        out = proc.stdout.read() if proc.stdout else ""
        if failed:
            print("---- 服务输出 ----")
            print(out[-4000:])

    if failed:
        print("\nE2E 失败:")
        for f in failed:
            print("  -", f)
        shutil.rmtree(tmp, ignore_errors=True)
        return 1
    print("\nE2E 全部通过")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
