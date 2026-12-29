"""API 会话层：登录 / 解锁 / Cookie 管理 / REST 读取（方案 §5.1）。

一个 ``ApiSession`` 对应一个 8766 服务会话；Cookie 同时供本模块的 HTTP 请求
与 mpv 的 ``--http-header-fields`` 使用，保证两个通道是同一条登录态。
"""

from __future__ import annotations

import threading
import urllib.parse

import requests

DEFAULT_BASE = "http://127.0.0.1:8766"
SESSION_COOKIE = "media_session"
TIMEOUT = 15


class ApiError(Exception):
    """接口调用失败；status 用于区分 401（会话失效）与 423（保险箱锁定）。"""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class VaultLocked(ApiError):
    pass


class ApiSession:
    def __init__(self, base: str = DEFAULT_BASE):
        self.base = base.rstrip("/")
        self.http = requests.Session()
        # 缩略图/原图下载走线程本地会话：不再和翻页、轮询等 API 请求抢同一把锁
        self._tls = threading.local()
        self._cookie_gen = 0          # 登录态变化时自增，下载会话据此重建
        self.user: str | None = None
        self.no_auth = False          # 服务端处于免鉴权模式
        # requests.Session 不是线程安全的；界面里会多线程拉数据，统一串行化
        self._lock = threading.RLock()

    # -- 基础请求 ---------------------------------------------------------- #
    def url(self, path: str) -> str:
        return self.base + path

    def cookie_header(self) -> str:
        """给 mpv 用的 Cookie 请求头；未登录时返回空串。"""
        parts = [f"{c.name}={c.value}" for c in self.http.cookies]
        return "; ".join(parts)

    def _request(self, method: str, path: str, *, params=None, json=None):
        try:
            with self._lock:
                resp = self.http.request(method, self.url(path), params=params,
                                         json=json, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise ApiError(f"连接服务失败：{exc}") from exc
        if resp.status_code == 423:
            raise VaultLocked(_error_text(resp) or "保险箱已锁定，请先解锁", 423)
        if resp.status_code == 401:
            raise ApiError(_error_text(resp) or "未登录或登录已过期", 401)
        if resp.status_code >= 400:
            raise ApiError(_error_text(resp) or f"请求失败（{resp.status_code}）",
                           resp.status_code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise ApiError("服务返回了非 JSON 响应") from exc
        if isinstance(data, dict) and data.get("ok") is False:
            raise ApiError(str(data.get("error") or "请求失败"), resp.status_code)
        return data

    def get(self, path: str, **params):
        return self._request("GET", path, params=params or None)

    def get_bytes(self, url: str) -> bytes:
        """取二进制内容（缩略图、原图）；url 为绝对地址。

        每个下载线程各自持有一个 requests.Session（Cookie 与主会话同步），
        避免大量图片下载和列表/轮询请求抢同一把锁。
        """
        try:
            resp = self._download_session().get(url, timeout=60)
        except requests.RequestException as exc:
            raise ApiError(f"连接服务失败：{exc}") from exc
        if resp.status_code == 423:
            raise VaultLocked("保险箱已锁定，请先解锁", 423)
        if resp.status_code >= 400:
            raise ApiError(f"下载失败（{resp.status_code}）", resp.status_code)
        return resp.content

    def _download_session(self) -> requests.Session:
        sess = getattr(self._tls, "session", None)
        if sess is not None and getattr(self._tls, "gen", -1) == self._cookie_gen:
            return sess
        sess = requests.Session()
        with self._lock:
            pairs = [(c.name, c.value, c.domain, c.path) for c in self.http.cookies]
        for name, value, domain, path in pairs:
            sess.cookies.set(name, value, domain=domain, path=path)
        self._tls.session = sess
        self._tls.gen = self._cookie_gen
        return sess

    def post(self, path: str, body: dict | None = None):
        return self._request("POST", path, json=body or {})

    # -- 认证 -------------------------------------------------------------- #
    def session_info(self) -> dict:
        return self.get("/api/auth/session")

    def login(self, username: str, password: str, code: str = "") -> str:
        data = self.post("/api/auth/login", {"username": username,
                                             "password": password, "code": code})
        self.user = str(data.get("user") or username)
        self.no_auth = False
        self._cookie_gen += 1
        return self.user

    def logout(self) -> None:
        try:
            self.post("/api/auth/logout")
        finally:
            self.http.cookies.clear()
            self.user = None
            self._cookie_gen += 1

    def change_password(self, old_password: str, new_password: str) -> dict:
        """修改当前登录账号的口令；成功后服务端会换发当前端的会话 Cookie。"""
        data = self.post("/api/auth/password",
                         {"old_password": old_password,
                          "new_password": new_password})
        self._cookie_gen += 1
        return data

    # -- 保险箱 ------------------------------------------------------------ #
    def vault_status(self, library_id: str | None = None) -> dict:
        params = {"library": library_id} if library_id else None
        return self.get("/api/vault/status", **(params or {}))

    def vault_unlock(self, library_id: str | None, password: str) -> dict:
        return self.post("/api/vault/unlock", {"library_id": library_id,
                                               "password": password})

    def vault_lock(self, library_id: str | None) -> None:
        self.post("/api/vault/lock", {"library_id": library_id})

    def vault_keepalive(self, library_id: str | None = None) -> dict:
        """V-26：播放期心跳（防止空闲自动锁定打断正在播放的媒体）。"""
        return self.post("/api/vault/keepalive",
                         {"library_id": library_id}) or {"ok": True}

    def vault_change_password(self, library_id: str | None, old_password: str,
                              new_password: str) -> dict:
        """V-27 A 档：修改保险箱密码（只重写 vault.header）。"""
        return self.post("/api/vault/password",
                         {"library_id": library_id,
                          "old_password": old_password,
                          "new_password": new_password})

    # -- 浏览数据 ---------------------------------------------------------- #
    def libraries(self) -> dict:
        return self.get("/api/libraries")

    def tags(self, library: str | None) -> list[dict]:
        return self.get("/api/tags", library=library or "").get("tags") or []

    def collections(self, library: str | None) -> list[dict]:
        return self.get("/api/collections",
                        library=library or "").get("collections") or []

    def stats(self, library: str | None, tag: str = "") -> dict:
        return self.get("/api/stats", library=library or "", tag=tag or "").get("stats") or {}

    def files(self, *, library: str | None, page: int = 1, per: int = 24,
              tag: str = "", kind: str = "", q: str = "", sort: str = "desc",
              sort_by: str = "date",
              collection: str = "", seed: int | None = None,
              since: str = "", until: str = "") -> dict:
        params = {
            "library": library or "", "page": page, "per": per,
            "tag": tag or "", "kind": kind or "", "q": q or "", "sort": sort,
            "sort_by": sort_by or "date",
            "collection": collection or "", "include_hidden": "0",
            "since": since or "", "until": until or "",
        }
        if seed is not None:
            params["seed"] = seed
        return self.get("/api/files", **params)

    def group_neighbors(self, *, library: str | None, grouped_id: str | None,
                        msg_id: int, sort: str = "desc", tag: str = "",
                        kind: str = "", q: str = "", per: int = 48,
                        since: str = "", until: str = "") -> dict:
        return self.get("/api/group-neighbors", library=library or "",
                        grouped_id=grouped_id or "", msg_id=msg_id, sort=sort,
                        tag=tag or "", kind=kind or "", q=q or "", per=per,
                        since=since or "", until=until or "")

    # -- 媒体 URL ---------------------------------------------------------- #
    def media_url(self, item: dict) -> str:
        """/media/<库>/<路径>；item['url'] 已是服务端拼好的相对路径。"""
        rel = item.get("url") or ""
        if rel:
            return self.url(rel)
        lib = item.get("library_id") or ""
        path = urllib.parse.quote(str(item.get("path") or "").replace("\\", "/"))
        return self.url(f"/media/{lib}/{path}")

    def thumb_url(self, item: dict) -> str:
        return self.url(item.get("thumb") or "")


def _error_text(resp) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            return str(data.get("error") or "")
    except ValueError:
        pass
    return ""
