"""Vault 安全审计验收用例（docs/Vault_安全审计待修复项与实施计划.md §9）—— HTTP/进程层。

覆盖：T-01～T-03、T-06、T-19、T-20、T-22、T-26、T-28、T-30～T-32、T-40、T-41、
T-44～T-47、T-56。
单元/集成层（T-04、T-05、T-07～T-18、T-21、T-23～T-25、T-27、T-29、T-33～T-39、
T-42、T-43、T-48～T-55、T-57、T-58）见 tests/test_vault_sec.py。

运行方式：
    python -m unittest tests.test_vault_sec_e2e
真实起 media_service（子进程、临时配置目录），不碰仓库数据。
"""

import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import media_store as ml

PW = b"integration-password-0123456789"
NEW_PW = b"New-Vault-Password-98765"
USER = "e2e"
USER_PW = "E2e-password-1"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def request(port: int, path: str, method="GET", body=None, headers=None,
            cookie="", timeout=30):
    hdrs = dict(headers or {})
    if cookie:
        hdrs["Cookie"] = cookie
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=hdrs)
        r = conn.getresponse()
        data = r.read()
        return r.status, dict(r.getheaders()), data
    finally:
        conn.close()


def jpost(port, path, payload, cookie="", headers=None):
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    return request(port, path, "POST", json.dumps(payload), hdrs, cookie=cookie)


def _service_script(tmp: Path, port: int, extra_argv=None) -> str:
    """生成把配置指向 tmp 的服务启动脚本源码。"""
    return (
        "import sys\n"
        f"sys.path.insert(0, r'{ROOT}')\n"
        "from pathlib import Path\n"
        "import media_store as ml, auth\n"
        f"ml.LIBRARIES_PATH = Path(r'{tmp}') / 'libraries.json'\n"
        f"ml.CONFIG_PATH = Path(r'{tmp}') / 'config.json'\n"
        f"auth.AUTH_PATH = Path(r'{tmp}') / 'auth.json'\n"
        "import media_service\n"
        f"sys.argv = ['media_service.py', '--host', '127.0.0.1', "
        f"'--port', '{port}', '--no-browser'] + {list(extra_argv or [])!r}\n"
        "media_service.main()\n")


class ServiceProc:
    """起一个独立 media_service 子进程，配置指向临时目录。"""

    def __init__(self, tmp: Path, extra_argv=None):
        self.tmp = tmp
        self.port = free_port()
        self.extra_argv = list(extra_argv or [])
        self.proc = None
        self.out_path = tmp / f"service_out_{self.port}.txt"

    def start(self):
        script = self.tmp / f"run_service_{self.port}.py"
        script.write_text(_service_script(self.tmp, self.port, self.extra_argv),
                          encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        self._out = open(self.out_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, str(script)], cwd=str(ROOT), env=env,
            stdout=self._out, stderr=subprocess.STDOUT, text=True)
        for _ in range(200):
            if self.proc.poll() is not None:
                raise RuntimeError("服务提前退出:\n" + self.output())
            try:
                request(self.port, "/login.html", timeout=1)
                return self
            except OSError:
                time.sleep(0.15)
        raise RuntimeError("服务未在 30s 内起来:\n" + self.output())

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.proc = None
        try:
            self._out.close()
        except Exception:
            pass

    def output(self) -> str:
        try:
            return self.out_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""


def _init_sqlcipher_b(lib: Path, db_key_hex: str) -> None:
    """在库根已有 .vault 的前提下把 B 库建成合法 SQLCipher 库（V-06 门禁需要）。"""
    from sqlcipher3 import dbapi2 as sc
    db = lib / ml.MEDIA_DB_NAME
    c = sc.connect(str(db))
    c.execute(f"PRAGMA key = \"x'{db_key_hex}'\"")
    c.execute("CREATE TABLE IF NOT EXISTS _init(x)")
    c.commit()
    c.close()


def _make_plain_lib(lib: Path) -> tuple[str, str, bytes]:
    """造一个「可迁移」的明文库：A/B 库都有 files 行，media 下有一张 JPEG。"""
    data = b"\xff\xd8\xff\xe0" + b"plainjpeg" * 500
    rel = "media/2026/01/a.jpg"
    p = lib / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    a = sqlite3.connect(lib / ml.DB_NAME)
    try:
        a.executescript(ml._A_FILES_TABLE_DDL)
        a.execute("INSERT OR REPLACE INTO files(sha256,path,name,size,kind,"
                  "msg_id,caption,date,mime) VALUES(?,?,?,?,?,?,?,?,?)",
                  (sha, rel, "a.jpg", len(data), "photo", 1, "",
                   "2026-01-01", "image/jpeg"))
        a.commit()
    finally:
        a.close()
    b = sqlite3.connect(lib / ml.MEDIA_DB_NAME)
    try:
        b.execute("CREATE TABLE IF NOT EXISTS files("
                  "path TEXT PRIMARY KEY, sha256 TEXT, name TEXT, size INTEGER,"
                  "kind TEXT, msg_id INTEGER, mtime REAL, date TEXT)")
        b.execute("INSERT OR REPLACE INTO files(path,sha256,name,size,kind,"
                  "msg_id,date) VALUES(?,?,?,?,?,?,?)",
                  (rel, sha, "a.jpg", len(data), "photo", 1, "2026-01-01"))
        b.commit()
    finally:
        b.close()
    return rel, sha, data


class E2EBase(unittest.TestCase):
    """独立临时目录 + 独立服务进程；默认建好登录账号与一个已加密库。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault_sec_e2e_"))
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        self.libid = "sec00001"
        ml.LIBRARIES_PATH = self.tmp / "libraries.json"
        ml.CONFIG_PATH = self.tmp / "config.json"
        ml.save_libraries([{"id": self.libid, "name": "SecE2E",
                            "path": str(self.lib)}], self.libid)
        import auth as auth_mod
        auth_mod.AUTH_PATH = self.tmp / "auth.json"
        self.auth = auth_mod
        self.secret = auth_mod.create_user(USER, USER_PW)
        from vault import runtime
        self.runtime = runtime
        runtime._stores.clear()
        runtime._roots.clear()
        self.store = runtime.store(self.lib)
        self.store.create(PW)
        _init_sqlcipher_b(self.lib, self.store.db_key_hex())
        self.store.lock()
        self.port = None
        self.cookie = ""

    def tearDown(self):
        if getattr(self, "svc", None) is not None:
            self.svc.stop()
        self.runtime._stores.clear()
        self.runtime._roots.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start_service(self, extra_argv=None):
        self.svc = ServiceProc(self.tmp, extra_argv or []).start()
        self.port = self.svc.port
        self.cookie = self.login()
        return self.svc

    def login(self):
        code = self.auth.totp_at(self.secret)
        st, hdrs, body = jpost(self.port, "/api/auth/login",
                               {"username": USER, "password": USER_PW, "code": code})
        self.assertEqual(st, 200, body[:200])
        return (hdrs.get("Set-Cookie") or "").split(";")[0]

    def seed_media(self, rel="media/2026/01/a.jpg", data=None):
        """写入一个加密媒体文件 + 加密缩略图 + B 库行。"""
        data = data or (b"\xff\xd8\xff\xe0" + bytes(range(256)) * 200)
        sha = hashlib.sha256(data).hexdigest()
        p = self.lib / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        self.runtime.unlock(self.lib, PW)
        self.runtime.encrypt_if_vaulted(p, sha_hint=sha)
        thumb = ml.thumb_path(self.lib, sha)
        self.runtime.write_thumb(thumb, b"\xff\xd8\xff\xe0thumbdata")
        conn = ml.open_b_db(self.lib / ml.MEDIA_DB_NAME)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO files(sha256,path,name,size,duration,mime,"
                "kind,msg_id,grouped_id,caption,tags,date,mtime,indexed_at,state,"
                "source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sha, rel, Path(rel).name, len(data), None, "image/jpeg", "photo",
                 1, None, "", "e2e", "2026-01-01", p.stat().st_mtime, "2026-01-01",
                 "local", "telegram"))
            conn.commit()
        finally:
            conn.close()
        self.runtime.lock(self.lib)
        self.runtime.forget(self.lib)
        return rel, sha, data


# --------------------------------------------------------------------------- #
# V-02 四个 vault 接口鉴权（T-01 / T-02）
# --------------------------------------------------------------------------- #
class VaultAuthE2E(E2EBase):
    def test_t01_unauthenticated_vault_endpoints_401(self):
        """T-01：未登录访问四个 vault 接口一律 401，且无任何副作用。"""
        rel, _, _ = self.seed_media()
        self.start_service()
        for path, payload in (
            ("/api/vault/unlock", {"library_id": self.libid, "password": PW.decode()}),
            ("/api/vault/lock", {"library_id": self.libid}),
            ("/api/vault/seal/start", {"library_id": self.libid,
                                       "password": PW.decode(), "confirm": "SEAL"}),
            ("/api/vault/seal/cleanup-links", {"library_id": self.libid,
                                               "entries": []}),
        ):
            st, _, body = jpost(self.port, path, payload)
            self.assertEqual(st, 401, f"{path} 未登录应 401，实际 {st} {body[:120]}")
        # 无副作用：库仍锁定，媒体仍 423，.vault 未被破坏
        st, _, _ = request(self.port, f"/media/{self.libid}/{rel}",
                           cookie=self.cookie)
        self.assertEqual(st, 423)
        self.assertTrue((self.lib / ".vault" / "vault.header").is_file())

    def test_t02_unauthenticated_seal_start_plain_lib_401(self):
        """T-02：未登录 POST seal/start 指向未加密库也必须 401（不是 400）。"""
        plain = self.tmp / "plain"
        plain.mkdir()
        libid2 = "sec00002"
        ml.save_libraries([{"id": self.libid, "name": "SecE2E", "path": str(self.lib)},
                           {"id": libid2, "name": "Plain", "path": str(plain)}],
                          self.libid)
        self.start_service()
        st, _, body = jpost(self.port, "/api/vault/seal/start",
                            {"library_id": libid2, "password": PW.decode(),
                             "confirm": "SEAL"})
        self.assertEqual(st, 401, body[:200])
        self.assertFalse((plain / ".vault").exists(), "未授权请求不得创建 .vault")


# --------------------------------------------------------------------------- #
# V-04 无账号启动门禁（T-03）
# --------------------------------------------------------------------------- #
class NoAccountGateE2E(unittest.TestCase):
    def test_t03_vault_without_account_systemexit(self):
        """T-03：存在 .vault 且 auth.json 无账号 → main() 抛 SystemExit。"""
        tmp = Path(tempfile.mkdtemp(prefix="vault_gate_"))
        try:
            lib = tmp / "lib"
            lib.mkdir()
            ml.LIBRARIES_PATH = tmp / "libraries.json"
            ml.CONFIG_PATH = tmp / "config.json"
            ml.save_libraries([{"id": "gate0001", "name": "Gate",
                                "path": str(lib)}], "gate0001")
            import auth as auth_mod
            auth_mod.AUTH_PATH = tmp / "auth.json"
            from vault import runtime
            runtime._stores.clear()
            runtime._roots.clear()
            st = runtime.store(lib)
            st.create(PW)
            _init_sqlcipher_b(lib, st.db_key_hex())
            st.lock()
            runtime._stores.clear()
            runtime._roots.clear()

            port = free_port()
            script = tmp / "run.py"
            script.write_text(
                "import sys\n"
                f"sys.path.insert(0, r'{ROOT}')\n"
                "from pathlib import Path\n"
                "import media_store as ml, auth\n"
                f"ml.LIBRARIES_PATH = Path(r'{tmp}') / 'libraries.json'\n"
                f"ml.CONFIG_PATH = Path(r'{tmp}') / 'config.json'\n"
                f"auth.AUTH_PATH = Path(r'{tmp}') / 'auth.json'\n"
                "import media_service\n"
                f"sys.argv = ['media_service.py','--host','127.0.0.1','--port','{port}',"
                "'--no-browser']\n"
                "try:\n"
                "    media_service.main()\n"
                "except SystemExit as e:\n"
                "    print('SYSTEMMSG:', e)\n"
                "    sys.exit(42)\n",
                encoding="utf-8")
            proc = subprocess.run([sys.executable, str(script)], cwd=str(ROOT),
                                  capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 42,
                             proc.stdout + "\n" + proc.stderr)
            out = proc.stdout + proc.stderr
            self.assertIn("--set-user", out)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# V-03 解锁限速（T-06）
# --------------------------------------------------------------------------- #
class UnlockThrottleE2E(E2EBase):
    def test_t06_five_failed_unlocks_429_retry_after(self):
        """T-06：连续 5 次错误口令 → 第 6 次 429 + Retry-After。"""
        self.seed_media()
        self.start_service()
        for i in range(5):
            st, _, _ = jpost(self.port, "/api/vault/unlock",
                             {"library_id": self.libid, "password": f"bad-{i}"},
                             self.cookie)
            self.assertEqual(st, 401, f"第 {i+1} 次应 401")
        st, hdrs, body = jpost(self.port, "/api/vault/unlock",
                               {"library_id": self.libid, "password": "still-bad"},
                               self.cookie)
        self.assertEqual(st, 429, body[:200])
        self.assertTrue(hdrs.get("Retry-After"), "必须带 Retry-After 头")


# --------------------------------------------------------------------------- #
# V-08/V-09 HTTP 锁定态拒绝（T-19）
# --------------------------------------------------------------------------- #
class LockedHttpE2E(E2EBase):
    def test_t19_locked_media_and_thumb_423(self):
        """T-19：锁定状态下 GET /media、/thumb 返回 423；/api/status 正常但不泄漏大小。"""
        rel, sha, _ = self.seed_media()
        self.start_service()
        st, _, _ = request(self.port, f"/media/{self.libid}/{rel}", cookie=self.cookie)
        self.assertEqual(st, 423)
        st2, _, _ = request(self.port, f"/thumb/{self.libid}/{sha}",
                            cookie=self.cookie)
        self.assertEqual(st2, 423)
        st3, _, body = request(self.port, "/api/status", cookie=self.cookie)
        self.assertEqual(st3, 200)
        # 锁定态状态接口不返回媒体文件大小明细
        snap = json.loads(body)
        self.assertNotIn("size", json.dumps(snap).lower().replace("total_size", ""))


# --------------------------------------------------------------------------- #
# V-12 缓存头（T-30 / T-31 / T-32）
# --------------------------------------------------------------------------- #
class CacheHeaderE2E(E2EBase):
    def test_t30_vault_media_private_no_store(self):
        """T-30：加密库 GET /media 响应 Cache-Control: private, no-store，无 public/immutable。"""
        rel, _, _ = self.seed_media()
        self.start_service()
        st, _, _ = jpost(self.port, "/api/vault/unlock",
                         {"library_id": self.libid, "password": PW.decode()},
                         self.cookie)
        self.assertEqual(st, 200)
        st, hdrs, _ = request(self.port, f"/media/{self.libid}/{rel}",
                              cookie=self.cookie)
        self.assertEqual(st, 200)
        cc = hdrs.get("Cache-Control", "").lower()
        self.assertIn("private", cc)
        self.assertIn("no-store", cc)
        self.assertNotIn("public", cc)
        self.assertNotIn("immutable", cc)

    def test_t31_plain_media_no_public(self):
        """T-31：非加密库 GET /media 响应不含 public。"""
        plain = self.tmp / "plain2"
        plain.mkdir()
        (plain / "media").mkdir()
        (plain / "media" / "b.jpg").write_bytes(b"\xff\xd8\xff\xe0plain")
        pid = "sec00003"
        ml.save_libraries([{"id": self.libid, "name": "SecE2E", "path": str(self.lib)},
                           {"id": pid, "name": "Plain2", "path": str(plain)}],
                          self.libid)
        self.start_service()
        st, hdrs, _ = request(self.port, f"/media/{pid}/media/b.jpg",
                              cookie=self.cookie)
        self.assertEqual(st, 200)
        cc = hdrs.get("Cache-Control", "").lower()
        self.assertNotIn("public", cc)

    def test_t32_frontend_lock_clears_resources(self):
        """T-32：前端 lock 后清理视频/图片 src 并跳转 ?locked=1（静态断言）。"""
        js = (ROOT / "web" / "app-media.js").read_text(encoding="utf-8")
        self.assertIn("vault/lock", js)
        # lock 清理逻辑：清 src / 跳转 locked=1
        self.assertIn("locked=1", js)
        self.assertRegex(js, r"(removeAttribute\(['\"]src|\.src\s*=\s*['\"]\s*['\"])")
        # 页面里出现可清理的视频/图片元素操作
        self.assertIn("video", js.lower())


# --------------------------------------------------------------------------- #
# V-14 Origin / Content-Type（T-40 / T-41）
# --------------------------------------------------------------------------- #
class OriginContentTypeE2E(E2EBase):
    def test_t40_cross_site_origin_403(self):
        """T-40：POST /api/vault/unlock 带跨站 Origin → 403。"""
        self.seed_media()
        self.start_service()
        st, _, body = jpost(self.port, "/api/vault/unlock",
                            {"library_id": self.libid, "password": PW.decode()},
                            self.cookie,
                            headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403, body[:200])

    def test_t41_text_plain_content_type_415(self):
        """T-41：POST 带 Content-Type: text/plain → 415。"""
        self.seed_media()
        self.start_service()
        st, _, body = jpost(self.port, "/api/vault/unlock",
                            {"library_id": self.libid, "password": PW.decode()},
                            self.cookie,
                            headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 415, body[:200])


# --------------------------------------------------------------------------- #
# V-05 网页端加密（T-20 / T-22）与账本导出（T-28）
# --------------------------------------------------------------------------- #
class WebSealE2E(unittest.TestCase):
    """网页端 seal/start：从明文库加密到 READY；以及账本导出落在库外。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault_seal_"))
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        self.libid = "seal0001"
        ml.LIBRARIES_PATH = self.tmp / "libraries.json"
        ml.CONFIG_PATH = self.tmp / "config.json"
        ml.save_libraries([{"id": self.libid, "name": "Seal",
                            "path": str(self.lib)}], self.libid)
        import auth as auth_mod
        auth_mod.AUTH_PATH = self.tmp / "auth.json"
        self.auth = auth_mod
        self.secret = auth_mod.create_user(USER, USER_PW)
        _make_plain_lib(self.lib)

    def tearDown(self):
        if getattr(self, "svc", None) is not None:
            self.svc.stop()
        from vault import runtime
        runtime._stores.clear()
        runtime._roots.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self, port):
        code = self.auth.totp_at(self.secret)
        st, hdrs, body = jpost(port, "/api/auth/login",
                               {"username": USER, "password": USER_PW, "code": code})
        self.assertEqual(st, 200, body[:200])
        return (hdrs.get("Set-Cookie") or "").split(";")[0]

    def _wait_seal(self, port, cookie, timeout=180):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st, _, body = request(port, "/api/vault/seal/status", cookie=cookie)
            snap = json.loads(body).get("seal", {})
            if snap.get("status") in ("done", "error"):
                return snap
            time.sleep(0.3)
        self.fail("加密任务超时")

    def test_t20_web_seal_to_ready(self):
        """T-20：网页端 seal/start 加密测试库至 READY；无明文 media.sqlite.bak。"""
        svc = ServiceProc(self.tmp, ["--auth"]).start()
        self.svc = svc
        port = svc.port
        cookie = self._login(port)
        st, _, body = request(
            port, f"/api/vault/seal/preflight?library={self.libid}", cookie=cookie)
        self.assertEqual(st, 200, body[:300])
        pf = json.loads(body)
        self.assertTrue(pf.get("ready"), body[:400])
        st, _, body = jpost(port, "/api/vault/seal/start",
                            {"library_id": self.libid, "password": PW.decode(),
                             "confirm": "SEAL"}, cookie)
        self.assertEqual(st, 200, body[:400])
        snap = self._wait_seal(port, cookie)
        self.assertEqual(snap.get("status"), "done", snap)
        va = self.lib / ".vault"
        self.assertTrue((va / "vault.header").is_file())
        self.assertIn("READY", (va / "vault.state").read_text(encoding="utf-8"))
        from vault.format import looks_like_vault_file
        self.assertTrue(looks_like_vault_file(self.lib / "media/2026/01/a.jpg"))
        # V-05：不得存在明文 media.sqlite.bak（只允许 .bak.enc）
        backup = va / "migration" / "backup"
        self.assertFalse((backup / "media.sqlite.bak").exists(),
                         "迁移后仍残留明文 B 库快照")
        self.assertTrue((backup / "media.sqlite.bak.enc").is_file())
        self.assertNotIn("media.sqlite.bak", os.listdir(backup))
        # 解锁后能正常读文件
        st, _, body = jpost(port, "/api/vault/unlock",
                            {"library_id": self.libid, "password": PW.decode()},
                            cookie)
        self.assertEqual(st, 200, body[:200])

    def test_t22_seal_killed_midway_restart_refused_and_resumable(self):
        """T-22：迁移中途强杀（os._exit）→ state=FAILED/MIGRATING，服务拒绝启动；
        重跑校验可续跑至 READY。"""
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        # 用独立脚本走「建 .vault + 标记 MIGRATING + 只加密一部分」后 os._exit
        script = self.tmp / "kill_seal.py"
        script.write_text(
            "import os, sys\n"
            f"sys.path.insert(0, r'{ROOT}')\n"
            "from pathlib import Path\n"
            "import media_store as ml\n"
            f"ml.LIBRARIES_PATH = Path(r'{self.tmp}') / 'libraries.json'\n"
            f"ml.CONFIG_PATH = Path(r'{self.tmp}') / 'config.json'\n"
            "from vault import runtime\n"
            "from vault.vaultstore import VaultStore\n"
            f"root = Path(r'{self.lib}')\n"
            "st = VaultStore(root)\n"
            f"st.create({PW!r})\n"
            f"st.unlock({PW!r})\n"
            "st.set_state('MIGRATING')\n"
            "os._exit(7)\n",
            encoding="utf-8")
        proc = subprocess.run([sys.executable, str(script)], cwd=str(ROOT),
                              capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(proc.returncode, 7, proc.stdout + proc.stderr)
        self.assertIn("MIGRATING",
                      (self.lib / ".vault" / "vault.state").read_text(encoding="utf-8"))
        # 服务见到 MIGRATING 必须拒绝启动
        gate = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, r'%s');"
             "from pathlib import Path;"
             "import media_store as ml;"
             "ml.LIBRARIES_PATH = Path(r'%s') / 'libraries.json';"
             "ml.CONFIG_PATH = Path(r'%s') / 'config.json';"
             "sys.argv=['media_service.py','--host','127.0.0.1','--port','%d','--no-browser'];"
             "import media_service; media_service.main()"
             % (ROOT, self.tmp, self.tmp, free_port())],
            cwd=str(ROOT), capture_output=True, text=True, timeout=120)
        self.assertNotEqual(gate.returncode, 0, gate.stdout + gate.stderr)
        self.assertIn("MIGRATING", gate.stdout + gate.stderr)
        # 续跑：用迁移器从 FAILED/MIGRATING 状态续跑到 READY
        resume = self.tmp / "resume.py"
        resume.write_text(
            "import sys\n"
            f"sys.path.insert(0, r'{ROOT}')\n"
            "from pathlib import Path\n"
            "import media_store as ml\n"
            f"ml.LIBRARIES_PATH = Path(r'{self.tmp}') / 'libraries.json'\n"
            f"ml.CONFIG_PATH = Path(r'{self.tmp}') / 'config.json'\n"
            "from vault import runtime, migrate as vm\n"
            f"root = Path(r'{self.lib}')\n"
            f"st = runtime.store(root)\n"
            f"st.unlock({PW!r})\n"
            "report = vm.preflight(root)\n"
            "assert report.ok, report.problems\n"
            "vm.Migration(root, st).run(report)\n"
            "print('STATE', st.state)\n",
            encoding="utf-8")
        rst = subprocess.run([sys.executable, str(resume)], cwd=str(ROOT),
                             capture_output=True, text=True, timeout=240, env=env)
        self.assertEqual(rst.returncode, 0, rst.stdout + rst.stderr)
        self.assertIn("STATE READY", rst.stdout)
        # 续跑完成后服务可正常启动并解锁
        svc = ServiceProc(self.tmp, ["--auth"]).start()
        try:
            port = svc.port
            cookie = self._login(port)
            st, _, body = jpost(port, "/api/vault/unlock",
                                {"library_id": self.libid, "password": PW.decode()},
                                cookie)
            self.assertEqual(st, 200, body[:200])
        finally:
            svc.stop()

    def test_t28_export_ledger_writes_outside_library(self):
        """T-28：加密库导出账本后，archives/ 下无明文 ledger_*.zip，包在库外目录。"""
        svc = ServiceProc(self.tmp, ["--auth"]).start()
        self.svc = svc
        port = svc.port
        cookie = self._login(port)
        st, _, body = jpost(port, "/api/vault/seal/start",
                            {"library_id": self.libid, "password": PW.decode(),
                             "confirm": "SEAL"}, cookie)
        self.assertEqual(st, 200, body[:300])
        snap = self._wait_seal(port, cookie)
        self.assertEqual(snap.get("status"), "done", snap)
        st, _, body = jpost(port, "/api/ledger/export",
                            {"library_id": self.libid}, cookie)
        self.assertEqual(st, 200, body[:400])
        result = json.loads(body)
        out_path = Path(result["path"])
        self.assertTrue(out_path.is_file())
        # 必须在库外（父目录是 <库名>-ledger-export）
        self.assertNotIn(self.lib.resolve(), out_path.resolve().parents)
        self.assertIn("ledger-export", out_path.parent.name)
        # archives/ 不应出现明文 ledger_*.zip
        arch = self.lib / "archives"
        inside = list(arch.glob("ledger_*.zip")) if arch.exists() else []
        self.assertEqual(inside, [], f"库内 archives 仍有明文账本: {inside}")


# --------------------------------------------------------------------------- #
# V-13 临时目录清扫（T-26）
# --------------------------------------------------------------------------- #
class TempSweepE2E(unittest.TestCase):
    def test_t26_temp_leftovers_cleaned_after_kill(self):
        """T-26：库内 .tmp/ 残留 tg_* 目录在启动清扫后清空（V-13）。"""
        tmp = Path(tempfile.mkdtemp(prefix="vault_tmp_"))
        lib = tmp / "lib"
        lib.mkdir()
        try:
            leftover = lib / ".tmp" / "tg_ledger_old"
            leftover.mkdir(parents=True)
            (leftover / "media.sqlite").write_bytes(b"leftover")
            ml.LIBRARIES_PATH = tmp / "libraries.json"
            ml.CONFIG_PATH = tmp / "config.json"
            ml.save_libraries([{"id": "tmp0001", "name": "T", "path": str(lib)}],
                              "tmp0001")
            import auth as auth_mod
            auth_mod.AUTH_PATH = tmp / "auth.json"
            svc = ServiceProc(tmp, ["--no-auth"]).start()
            try:
                st, _, _ = request(svc.port, "/api/status")
                self.assertEqual(st, 200)
                self.assertFalse(leftover.exists(),
                                 "启动清扫后不应残留 tg_* 临时目录")
            finally:
                svc.stop()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# V-26 空闲自动锁定 HTTP（T-45 / T-46 / T-47）
# --------------------------------------------------------------------------- #
class IdleHttpE2E(unittest.TestCase):
    """极短阈值（2s）起服务，验证轮询/keepalive 语义。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault_idle_"))
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        self.libid = "idle0001"
        ml.LIBRARIES_PATH = self.tmp / "libraries.json"
        ml.CONFIG_PATH = self.tmp / "config.json"
        ml.save_libraries([{"id": self.libid, "name": "Idle",
                            "path": str(self.lib)}], self.libid)
        (self.tmp / "config.json").write_text(
            json.dumps({"vault_idle_seconds": 2, "vault_pause_grace": 2}),
            encoding="utf-8")
        import auth as auth_mod
        auth_mod.AUTH_PATH = self.tmp / "auth.json"
        self.auth = auth_mod
        self.secret = auth_mod.create_user(USER, USER_PW)
        from vault import runtime
        self.runtime = runtime
        runtime._stores.clear()
        runtime._roots.clear()
        st = runtime.store(self.lib)
        st.create(PW)
        _init_sqlcipher_b(self.lib, st.db_key_hex())
        # 放一个加密媒体，供 T-47 断言锁定后媒体 423
        p = self.lib / "media/2026/01/a.jpg"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\xff\xd8\xff\xe0" + b"idlemedia" * 100)
        st.unlock(PW)
        runtime.encrypt_if_vaulted(p)
        st.lock()

    def tearDown(self):
        if getattr(self, "svc", None) is not None:
            self.svc.stop()
        self.runtime._stores.clear()
        self.runtime._roots.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start(self):
        self.svc = ServiceProc(self.tmp, []).start()
        self.port = self.svc.port
        code = self.auth.totp_at(self.secret)
        st, hdrs, body = jpost(self.port, "/api/auth/login",
                               {"username": USER, "password": USER_PW, "code": code})
        self.assertEqual(st, 200, body[:200])
        self.cookie = (hdrs.get("Set-Cookie") or "").split(";")[0]

    def _locked(self) -> bool:
        st, _, body = request(self.port, "/api/vault/status", cookie=self.cookie)
        return bool(json.loads(body).get("locked", True))

    def test_t45_polling_does_not_reset_idle(self):
        """T-45：解锁后只轮询 /api/status 与 /api/vault/status，阈值后自动锁定。

        注意：清扫线程每 20s 一轮，因此需等待 >1 个清扫周期。
        """
        self._start()
        st, _, body = jpost(self.port, "/api/vault/unlock",
                            {"library_id": self.libid, "password": PW.decode()},
                            self.cookie)
        self.assertEqual(st, 200, body[:200])
        self.assertFalse(self._locked())
        # 持续轮询（1.2s 间隔），直到超过空闲阈值 + 一轮清扫窗口
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(1.2)
            request(self.port, "/api/status", cookie=self.cookie)
            request(self.port, "/api/vault/status", cookie=self.cookie)
            if self._locked():
                break
        self.assertTrue(self._locked(), "仅轮询不应续命，应已自动锁定")

    def test_t46_keepalive_keeps_unlocked(self):
        """T-46：持续 /api/vault/keepalive 超过 2× 阈值仍保持解锁。"""
        self._start()
        st, _, _ = jpost(self.port, "/api/vault/unlock",
                         {"library_id": self.libid, "password": PW.decode()},
                         self.cookie)
        self.assertEqual(st, 200)
        # 持续 8 轮（约 10s）心跳：跨过至少一轮清扫周期仍不锁
        for _ in range(8):
            time.sleep(1.2)
            st, _, _ = jpost(self.port, "/api/vault/keepalive",
                             {"library_id": self.libid}, self.cookie)
            self.assertEqual(st, 200)
        self.assertFalse(self._locked(), "keepalive 期间不得自动锁定")

    def test_t47_stop_keepalive_then_idle_locks(self):
        """T-47：停止心跳后满阈值（+清扫周期）自动锁定；媒体请求转 423。"""
        self._start()
        st, _, _ = jpost(self.port, "/api/vault/unlock",
                         {"library_id": self.libid, "password": PW.decode()},
                         self.cookie)
        self.assertEqual(st, 200)
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(1.5)
            if self._locked():
                break
        self.assertTrue(self._locked(), "停止活动后应自动锁定")
        st, _, _ = request(self.port, f"/media/{self.libid}/media/2026/01/a.jpg",
                           cookie=self.cookie)
        self.assertEqual(st, 423)


# --------------------------------------------------------------------------- #
# V-27 修改密码 HTTP（T-56）
# --------------------------------------------------------------------------- #
class ChangePasswordHttpE2E(E2EBase):
    def test_t56_password_endpoint_locked_423_and_unauth_401(self):
        """T-56：锁定态调用 /api/vault/password → 423；未登录 → 401；解锁后成功。"""
        self.seed_media()
        self.start_service()
        payload = {"library_id": self.libid,
                   "old_password": PW.decode(), "new_password": NEW_PW.decode()}
        header_before = (self.lib / ".vault" / "vault.header").read_bytes()
        st, _, body = jpost(self.port, "/api/vault/password", payload)
        self.assertEqual(st, 401, body[:200])
        st, _, body = jpost(self.port, "/api/vault/password", payload, self.cookie)
        self.assertEqual(st, 423, body[:200])
        # 失败路径不得改动 vault.header
        self.assertEqual(
            (self.lib / ".vault" / "vault.header").read_bytes(), header_before)
        st, _, body = jpost(self.port, "/api/vault/unlock",
                            {"library_id": self.libid, "password": PW.decode()},
                            self.cookie)
        self.assertEqual(st, 200, body[:200])
        st, _, body = jpost(self.port, "/api/vault/password", payload, self.cookie)
        self.assertEqual(st, 200, body[:300])
        res = json.loads(body)
        self.assertTrue(res.get("ok"))
        self.assertIn("vault.header", res.get("notice", ""))
        # 锁定后用新密码解锁成功
        jpost(self.port, "/api/vault/lock", {"library_id": self.libid}, self.cookie)
        st, _, body = jpost(self.port, "/api/vault/unlock",
                            {"library_id": self.libid, "password": NEW_PW.decode()},
                            self.cookie)
        self.assertEqual(st, 200, body[:200])


# --------------------------------------------------------------------------- #
# V-01 参数统计脚本（T-44）
# --------------------------------------------------------------------------- #
class HeaderParamStatsE2E(unittest.TestCase):
    def test_t44_header_param_scan(self):
        """T-44：tools/vault_header_stats.py 输出 header 参数分布且全部在允许区间。"""
        tmp = Path(tempfile.mkdtemp(prefix="vault_stats_"))
        try:
            libs = tmp / "libs"
            libs.mkdir()
            from vault import runtime
            runtime._stores.clear()
            runtime._roots.clear()
            for i in range(2):
                r = libs / f"lib{i}"
                r.mkdir()
                st = runtime.store(r)
                st.create(PW)
                # 造一个 PVLT 密文文件，覆盖 chunk_size/plain_size 统计
                p = r / "media" / "x.bin"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"stats" * 100)
                st.unlock(PW)
                runtime.encrypt_if_vaulted(p)
                st.lock()
            proc = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "vault_header_stats.py"),
                 str(libs), "--json"],
                cwd=str(ROOT), capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            res = json.loads(proc.stdout)[0]
            self.assertTrue(res["ok"], res["bad"])
            self.assertEqual(len(res["vault_headers"]), 2, res["vault_headers"])
            self.assertIn("3", res["argon2_ops"])       # 默认 ARGON2_OPS=3
            self.assertIn("256", res["argon2_mem_mib"])  # 默认 256 MiB
            self.assertEqual(res["pvlt_files"], 2)
            self.assertEqual(res["chunk_size"], {"1048576": 2})
            self.assertEqual(res["plain_size_max"], 500)
            self.assertEqual(res["bad"], [])
        finally:
            runtime._stores.clear()
            runtime._roots.clear()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
