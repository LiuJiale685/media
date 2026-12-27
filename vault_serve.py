"""加密媒体库试用服务（vault_serve）——方案 §5.6 的最小接口面演示。

    python vault_serve.py "H:\\Sky Mirror\\test" [端口，默认 8767]

启动时终端无回显输入密码解锁（自动化可用 --password-stdin）；之后只监听 127.0.0.1：
    GET  /                          缩略图画廊（B 库经 SQLCipher 读取）
    GET  /media/<rel>               解密流式输出（支持 HTTP Range，视频可拖动）
    GET  /thumb/<sha>               解密缩略图（魔数嗅探 Content-Type）
    POST /api/vault/lock            锁定（内存密钥清零，媒体/缩略图接口 423）
    POST /api/vault/unlock          JSON {"password": "..."} 重新解锁
    GET  /api/vault/status          {"locked": bool}

锁定后磁盘上只有密文；不解锁绝不输出任何明文字节。
"""

from __future__ import annotations

import argparse
import getpass
import json
import mimetypes
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

sys.path.insert(0, str(Path(__file__).parent))

from vault.encrypted_io import EncryptedFileReader
from vault.vaultstore import VaultStore

IMAGES_MAGIC = [
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF8", "image/gif"),
]


class VaultRuntime:
    """共享状态：store（锁/解锁）+ B 库连接（锁定时关闭）。"""

    def __init__(self, root: Path):
        self.root = root
        self.store = VaultStore(root)
        self.lock_evt = threading.Event()
        self.db = None
        self._db_lock = threading.Lock()

    def unlock(self, password: bytes) -> bool:
        if self.store.unlocked:  # 已解锁时重新验证：先锁再试，密码始终过 Argon2
            self.lock()
        try:
            self.store.unlock(password)
        except Exception:
            return False
        self.lock_evt.clear()
        return True

    def lock(self) -> None:
        with self._db_lock:
            if self.db is not None:
                try:
                    self.db.close()
                except Exception:
                    pass
                self.db = None
        self.store.lock()
        self.lock_evt.set()

    def open_db(self):
        """当前已解锁时返回 B 库连接（SQLCipher），否则 None。

        ThreadingHTTPServer 每请求一线程：连接以 check_same_thread=False
        创建，所有查询都持 _db_lock 串行化（B 库只读，粗锁足够）。
        """
        if self.lock_evt.is_set() or not self.store.unlocked:
            return None
        with self._db_lock:
            if self.db is None:
                from sqlcipher3 import dbapi2 as sc
                conn = sc.connect(str(self.root / "media.sqlite"),
                                  check_same_thread=False)
                conn.execute(f"PRAGMA key = \"x'{self.store.db_key_hex()}'\"")
                conn.row_factory = sc.Row
                self.db = conn
            return self.db

    def list_files(self):
        db = self.open_db()
        if db is None:
            return None
        with self._db_lock:
            return db.execute(
                "SELECT path, name, kind, sha256, size, duration FROM files "
                "ORDER BY date DESC, path").fetchall()


PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Vault - {title}</title><style>
body{{background:#141418;color:#ddd;font-family:system-ui,Segoe UI,sans-serif;margin:0;padding:16px}}
h1{{font-size:16px;font-weight:600}} .grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:10px}}
.card{{background:#1e1e24;border-radius:8px;overflow:hidden;text-decoration:none;color:#ccc;display:block}}
.card img{{width:100%;height:120px;object-fit:cover;display:block;background:#000}}
.card .cap{{padding:6px 8px;font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.badge{{display:inline-block;margin-left:6px;padding:0 5px;border-radius:4px;background:#333;color:#9cf;font-size:10px}}
.lockbar{{position:fixed;top:0;right:12px;padding:8px}}
button{{background:#333;color:#ddd;border:1px solid #555;border-radius:6px;padding:6px 12px;cursor:pointer}}
</style></head><body>
<div class="lockbar"><button onclick="fetch('/api/vault/lock',{{method:'POST'}}).then(()=>location.reload())">锁定</button></div>
<h1>🔒 {title} — {count} 项</h1>
<div class="grid">{cards}</div>
<script>setInterval(async()=>{{const s=await (await fetch('/api/vault/status')).json();
 if(s.locked) document.body.innerHTML='<h1>🔒 已锁定 — 解锁请重启服务或 POST /api/vault/unlock</h1>'}},5000)</script>
</body></html>"""

CARD = """<a class="card" href="/media/{href}" target="_blank">
<img src="/thumb/{sha}" loading="lazy" onerror="this.style.visibility='hidden'">
<div class="cap">{name}<span class="badge">{kind}</span><span class="badge">{mb}</span></div></a>"""


class Handler(BaseHTTPRequestHandler):
    runtime: VaultRuntime = None  # type: ignore[assignment]
    server_version = "VaultServe/1.0"

    # ------------------------------------------------------------- 工具
    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _locked(self) -> bool:
        return self.runtime.lock_evt.is_set() or not self.runtime.store.unlocked

    def _safe_media_path(self, rel: str):
        """rel = 库内相对路径（含 media/ 前缀，与 B 库 files.path 同构）。"""
        root = self.runtime.root.resolve()
        rel_norm = rel.replace("\\", "/").strip("/")
        if not rel_norm.startswith("media/") or ".." in rel_norm.split("/"):
            return None
        try:
            p = (self.runtime.root / rel_norm).resolve()
            p.relative_to(root)
        except ValueError:
            return None
        return p if p.is_file() else None

    def log_message(self, fmt, *args):  # 不落任何明文路径/密码进默认 stderr 噪音
        pass

    # ------------------------------------------------------------- GET
    def do_GET(self) -> None:
        url = urlparse(self.path)
        path = unquote(url.path)
        if path == "/api/vault/status":
            self._json(200, {"locked": self._locked()})
            return
        if path == "/":
            rows = self.runtime.list_files()
            if rows is None:
                self._json(423, {"locked": True, "error": "vault locked"})
                return
            cards = []
            for r in rows:
                mb = f"{(r['size'] or 0) / 1e6:.1f}MB"
                cards.append(CARD.format(
                    href=r["path"].replace("\\", "/"), sha=r["sha256"],
                    name=(r["name"] or "")[:40].replace("<", "&lt;"),
                    kind=r["kind"] or "?", mb=mb))
            page = PAGE.format(title=self.runtime.root.name, count=len(rows),
                               cards="\n".join(cards))
            body = page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/thumb/"):
            self._serve_thumb(path[len("/thumb/"):])
            return
        if path.startswith("/media/"):
            self._serve_media(path[len("/media/"):])
            return
        self.send_error(404)

    def _serve_thumb(self, sha: str) -> None:
        if self._locked():
            self._json(423, {"locked": True})
            return
        sha = sha.strip().strip("/")
        if not sha.endswith(".thumb"):
            sha += ".thumb"
        if "/" in sha or ".." in sha:
            self.send_error(400)
            return
        p = self.runtime.root / ".thumbs" / sha
        if not p.is_file():
            self.send_error(404)
            return
        try:
            with EncryptedFileReader(p, self.runtime.store) as rd:
                data = rd.read_at(0, min(rd.plain_size, 512 * 1024))
        except Exception:
            self.send_error(500)
            return
        ctype = "application/octet-stream"
        for magic, ct in IMAGES_MAGIC:
            if data[:len(magic)] == magic:
                ctype = ct
                break
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            ctype = "image/webp"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass

    def _serve_media(self, rel: str) -> None:
        """方案 §5.1：plain_size 定 Content-Length；Range/206/416 逻辑与
        media_service.serve_file 同构，读侧换成解密流。"""
        if self._locked():
            self._json(423, {"locked": True})
            return
        p = self._safe_media_path(rel)
        if p is None:
            self.send_error(404)
            return
        try:
            reader = EncryptedFileReader(p, self.runtime.store)
        except Exception:
            self.send_error(500)
            return
        try:
            size = reader.plain_size
            ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            start, end = 0, size - 1
            partial = False
            header = self.headers.get("Range", "")
            if header.startswith("bytes="):
                spec = header[6:].split(",")[0].strip()
                first, _, last = spec.partition("-")
                try:
                    if first:
                        start = int(first)
                        end = int(last) if last else size - 1
                    elif last:
                        start = max(0, size - int(last))
                    partial = True
                except ValueError:
                    partial = False
            start = max(0, min(start, max(size - 1, 0)))
            end = max(start, min(end, size - 1))
            length = end - start + 1 if size else 0

            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self._locked():  # 发头之后被锁定 → 立即停流
                return
            for chunk in reader.iter_range(start, length):
                if self._locked():
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError,
                        ConnectionAbortedError, OSError):
                    return
        finally:
            reader.close()

    # ------------------------------------------------------------- POST
    def do_POST(self) -> None:
        url = urlparse(self.path)
        if url.path == "/api/vault/lock":
            self.runtime.lock()
            self._json(200, {"locked": True})
            return
        if url.path == "/api/vault/unlock":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(n).decode("utf-8"))
                pw = payload.get("password", "")
            except Exception:
                self._json(400, {"error": "bad request"})
                return
            if not pw or not self.runtime.unlock(pw.encode("utf-8")):
                self._json(401, {"error": "wrong password"})
                return
            self._json(200, {"locked": False})
            return
        self.send_error(404)


def main() -> None:
    ap = argparse.ArgumentParser(description="加密媒体库试用服务（仅 127.0.0.1）")
    ap.add_argument("root", help="库根目录")
    ap.add_argument("port", nargs="?", type=int, default=8767)
    ap.add_argument("--password-stdin", action="store_true",
                    help="从 stdin 读解锁密码（自动化用）")
    args = ap.parse_args()

    root = Path(args.root)
    store = VaultStore(root)
    if not store.exists:
        raise SystemExit(f"错误: {root} 没有 .vault（先跑 vault_migrate.py run）")
    if store.state != "READY":
        raise SystemExit(f"错误: vault.state = {store.state}（迁移未完成？）")
    if args.password_stdin:
        pw = sys.stdin.readline().rstrip("\r\n").encode("utf-8")
    else:
        pw = getpass.getpass("解锁密码: ").encode("utf-8")
    rt = VaultRuntime(root)
    if not rt.unlock(pw):
        raise SystemExit("密码错误。")

    Handler.runtime = rt
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"vault_serve 已启动: http://127.0.0.1:{args.port}/ "
          f"（库: {root}；Ctrl+C 退出，退出即锁定）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        rt.lock()
        srv.server_close()


if __name__ == "__main__":
    main()
