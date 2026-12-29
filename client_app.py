"""桌面播放器客户端入口：登录 → 解锁 → 浏览 → 沉浸播放。

    python client_app.py [--server http://127.0.0.1:8766]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel,
                               QMainWindow, QMessageBox, QPushButton,
                               QStackedWidget, QVBoxLayout, QWidget)

from client.api import ApiError, ApiSession
from client.async_util import run_async
from client.browse import PER_PAGE, BrowseView
from client.images import ImageService
from client.immersive import ImmersiveView
from client.login import (ChangeLoginPasswordDialog, ChangePasswordDialog,
                          LoginDialog, UnlockDialog, show_connection_error)
from client.theme import apply_theme

VAULT_POLL_MS = 5000
KEEPALIVE_MS = 25000   # V-26：播放期心跳间隔（与服务端 25s 节流一致）


class ClientWindow(QMainWindow):
    def __init__(self, session: ApiSession):
        super().__init__()
        self.session = session
        self.setWindowTitle("收藏媒体库 · 桌面播放器")
        self.resize(1440, 900)
        self.setMinimumSize(1000, 640)

        self.images = ImageService(session, self)
        self._vaulted_libs: set[str] = set()
        self._unlocked_vault_libs: set[str] = set()
        self._vault_names: dict[str, str] = {}
        self._locked_ids: set[str] = set()
        self._locked = False
        self._unlock_prompting = False

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.topbar = QFrame()
        self.topbar.setObjectName("TopBar")
        tl = QHBoxLayout(self.topbar)
        tl.setContentsMargins(14, 8, 14, 8)
        brand = QLabel("收藏媒体库")
        brand.setObjectName("Title")
        tl.addWidget(brand)
        self.user_label = QLabel("")
        self.user_label.setObjectName("Muted")
        tl.addWidget(self.user_label)
        tl.addStretch(1)
        self.vault_label = QLabel("")
        self.vault_label.setObjectName("Muted")
        tl.addWidget(self.vault_label)
        # 锁定态下唯一可再次解锁的入口（点「锁定」不能反过来当解锁用）
        self.unlock_btn = QPushButton("解锁")
        self.unlock_btn.setToolTip("输入密码解锁保险箱")
        self.unlock_btn.clicked.connect(self.prompt_unlock_current)
        self.unlock_btn.setVisible(False)
        tl.addWidget(self.unlock_btn)
        self.lock_btn = QPushButton("锁定")
        self.lock_btn.setToolTip("锁定保险箱并断开播放")
        self.lock_btn.clicked.connect(self.lock_vault)
        self.lock_btn.setVisible(False)
        tl.addWidget(self.lock_btn)
        # V-27：修改保险箱密码（需已解锁）
        self.passwd_btn = QPushButton("修改密码")
        self.passwd_btn.setToolTip("修改保险箱密码（只重写 vault.header，不重加密媒体）")
        self.passwd_btn.clicked.connect(self.prompt_change_password)
        self.passwd_btn.setVisible(False)
        tl.addWidget(self.passwd_btn)
        # 修改登录账号密码（当前登录用户）
        self.login_passwd_btn = QPushButton("改登录密码")
        self.login_passwd_btn.setToolTip("修改当前登录账号的密码（不换 TOTP 密钥）")
        self.login_passwd_btn.clicked.connect(self.prompt_change_login_password)
        self.login_passwd_btn.setVisible(False)
        tl.addWidget(self.login_passwd_btn)
        root.addWidget(self.topbar)

        self.stack = QStackedWidget()
        self.browse = BrowseView(session, self.images)
        self.immersive = ImmersiveView(session, self.images)
        self.stack.addWidget(self.browse)
        self.stack.addWidget(self.immersive)
        root.addWidget(self.stack, 1)

        self.setCentralWidget(central)

        # 信号
        self.browse.open_item.connect(self.open_immersive)
        self.browse.open_in_browser.connect(self.open_in_web)
        self.browse.locked.connect(self.on_locked)
        self.browse.open_library_requested.connect(self.unlock_for_library)
        self.immersive.back_requested.connect(self.back_to_browse)
        self.immersive.locked.connect(self.on_locked)

        self._poll = QTimer(self)
        self._poll.setInterval(VAULT_POLL_MS)
        self._poll.timeout.connect(self._check_vault)
        # V-26：播放期 keepalive（仅在确实有媒体在播放时发）
        self._keepalive = QTimer(self)
        self._keepalive.setInterval(KEEPALIVE_MS)
        self._keepalive.timeout.connect(self._send_keepalive)
        self._keepalive.start()

    # -- 流程 -------------------------------------------------------------- #
    def start(self) -> None:
        self.user_label.setText(f"当前用户：{self.session.user or '—'}")
        self.show()
        self.after_login()

    def after_login(self) -> None:
        def work():
            return self.session.vault_status()

        def ok(data: dict):
            locked = self._sync_vault_status(data.get("libraries") or [])
            self.lock_btn.setVisible(bool(self._vaulted_libs))
            self.passwd_btn.setVisible(bool(self._vaulted_libs)
                                       and bool(self._unlocked_vault_libs))
            # 库列表与保险箱状态无关：先加载，避免「取消解锁框」后左侧媒体库一直为空
            self.browse.bootstrap()
            if locked:
                self._enter_locked_state()
                self.prompt_unlock(self._locked_libs())
                return
            self._enter_unlocked_state()
            self._poll.start()

        run_async(work, on_ok=ok, on_err=self._on_error)

    def _sync_vault_status(self, status_libs: list[dict]) -> list[dict]:
        """同步加密库名称与锁定态，返回锁定库列表（带真实名称）。"""
        for lib in self.browse.libraries:
            if lib.get("id"):
                self._vault_names[lib["id"]] = lib.get("name") or lib["id"]
        vaulted = [l for l in status_libs if l.get("vaulted")]
        self._vaulted_libs = {l.get("id") for l in vaulted}
        self._unlocked_vault_libs = {l.get("id") for l in vaulted
                                     if l.get("id") and not l.get("locked")}
        for lib in vaulted:
            if lib.get("id"):
                self._vault_names[lib["id"]] = lib.get("name") or lib["id"]
        locked = [l for l in vaulted if l.get("locked")]
        self._locked_ids = {l.get("id") for l in locked}
        self.browse.set_locked_libraries(self._locked_ids)
        return locked

    def _unlocked_vault_libs_ids(self) -> list[str]:
        """本端已解锁的加密库 id；状态未拉到（集合为空）时退化回当前下拉库。"""
        ids = set(self._unlocked_vault_libs)
        if not ids:
            cur = self.browse.library
            if cur and cur in self._vaulted_libs:
                ids.add(cur)
        return sorted(i for i in ids if i)

    def _locked_libs(self) -> list[dict]:
        ids = self._locked_ids or self._vaulted_libs
        libs = [{"id": lib_id, "name": self._vault_names.get(lib_id) or lib_id}
                for lib_id in ids]
        return libs or [{"id": self.browse.library, "name": "当前库"}]

    def _enter_locked_state(self) -> None:
        """进入锁定态：断流、回浏览页、顶栏显示「已锁定 + 解锁」。不弹框。"""
        self._locked = True
        self.immersive.shutdown()
        self.stack.setCurrentWidget(self.browse)
        self.vault_label.setText(
            f"保险箱：{len(self._locked_ids)} 个库已锁定" if self._locked_ids
            else "保险箱：已锁定")
        self.lock_btn.setVisible(False)
        self.passwd_btn.setVisible(False)
        self.unlock_btn.setVisible(True)
        # 锁定态下继续轮询：对端解锁后可以自动恢复，也用于避免重复弹框
        if not self._poll.isActive():
            self._poll.start()

    def _enter_unlocked_state(self) -> None:
        self._locked = False
        self.vault_label.setText("保险箱：已解锁" if self._vaulted_libs else "无加密库")
        self.unlock_btn.setVisible(False)
        self.lock_btn.setVisible(bool(self._vaulted_libs))
        self.passwd_btn.setVisible(bool(self._vaulted_libs)
                                   and bool(self._unlocked_vault_libs))

    def prompt_unlock(self, locked_libs: list[dict]) -> None:
        """弹解锁框；取消后保持锁定态，仍可用顶栏「解锁」再次尝试。"""
        if self._unlock_prompting:
            return
        self._unlock_prompting = True
        try:
            dlg = UnlockDialog(self.session, locked_libs, self.browse.library, self)
            if dlg.exec() != UnlockDialog.Accepted:
                return
            self._enter_unlocked_state()
            self.browse.bootstrap()
        finally:
            self._unlock_prompting = False
            if not self.browse.libraries:
                self.browse.bootstrap()
        if not self._poll.isActive():
            self._poll.start()

    def prompt_unlock_current(self) -> None:
        self.prompt_unlock(self._locked_libs())

    def unlock_for_library(self, lib_id: str) -> None:
        """左栏选中锁定库：即使已在锁定态也要弹框（用户是明确想打开这个库）。"""
        libs = [{"id": lib_id, "name": self._vault_names.get(lib_id) or lib_id}]
        libs += [x for x in self._locked_libs() if x["id"] != lib_id]
        self.prompt_unlock(libs)

    def _check_vault(self) -> None:
        def work():
            return self.session.vault_status()

        def ok(data: dict):
            locked = self._sync_vault_status(data.get("libraries") or [])
            if locked and not self._locked:
                # 轮询发现被锁定（本端其它入口或对端）：断流并弹一次解锁框
                self._enter_locked_state()
                self.prompt_unlock(self._locked_libs())
            elif not locked and self._locked:
                # 对端已解锁：自动恢复
                self._enter_unlocked_state()
                self.browse.bootstrap()

        run_async(work, on_ok=ok, on_err=lambda _e: None)

    def _media_playing(self) -> bool:
        """V-26：本端是否有媒体在播放（mpv 在跑、未暂停、time-pos 在推进）。"""
        try:
            mpv = getattr(self.immersive, "mpv", None)
            if mpv is not None and mpv.is_playing():
                return True
        except Exception:
            pass
        return False

    def _send_keepalive(self) -> None:
        """V-26：播放中每 25s 报一次心跳，避免空闲自动锁定打断播放。"""
        if not self._media_playing():
            return
        lib = None
        try:
            cur = self.immersive.current_library() if hasattr(
                self.immersive, "current_library") else None
            lib = cur or self.browse.library
        except Exception:
            lib = self.browse.library
        if lib and lib in self._vaulted_libs:
            def work():
                self.session.vault_keepalive(lib)
            run_async(work, on_ok=lambda _d: None, on_err=lambda _e: None)

    def on_locked(self) -> None:
        """保险箱被锁定（对端锁定或 423）：断流、回浏览页并引导解锁一次。"""
        was_locked = self._locked
        self._enter_locked_state()
        if not was_locked:
            # 已在锁定态（用户上次取消了弹框）就不再重复弹，用顶栏「解锁」入口
            self.prompt_unlock(self._locked_libs())

    def lock_vault(self) -> None:
        """本端主动锁定：锁「本端已解锁的所有加密库」，不依赖下拉当前项（下拉与服务端 active 脱钩）。"""
        ids = self._unlocked_vault_libs_ids()
        if not ids:
            QMessageBox.information(self, "无需锁定", "当前没有已解锁的加密库。")
            return

        def work():
            for lib_id in ids:
                self.session.vault_lock(lib_id)
            return len(ids)

        def ok(_n: int):
            self._enter_locked_state()
            self._check_vault()     # 立即同步锁定库标注，不必等下一次轮询

        run_async(work, on_ok=ok, on_err=self._on_error)

    def start(self) -> None:
        self.user_label.setText(f"当前用户：{self.session.user or '—'}")
        self.login_passwd_btn.setVisible(bool(self.session.user)
                                         and not self.session.no_auth)
        self.show()
        self.after_login()

    def prompt_change_login_password(self) -> None:
        """修改当前登录账号的密码（不换 TOTP 密钥；其它端会话失效）。"""
        dlg = ChangeLoginPasswordDialog(self.session, self)
        if dlg.exec() == ChangeLoginPasswordDialog.Accepted:
            QMessageBox.information(
                self, "密码已修改",
                "登录密码已修改，手机验证器（TOTP）保持不变。\n"
                "其它设备上的登录会话已失效，当前客户端保持登录。")

    def prompt_change_password(self) -> None:
        """V-27 A 档：修改保险箱密码对话框（需该库已解锁）。"""
        libs = [{"id": lid, "name": self._vault_names.get(lid) or lid}
                for lid in self._unlocked_vault_libs_ids()]
        if not libs:
            QMessageBox.information(self, "无法修改", "没有已解锁的加密库。")
            return
        dlg = ChangePasswordDialog(self.session, libs, self.browse.library, self)
        if dlg.exec() == ChangePasswordDialog.Accepted:
            QMessageBox.information(
                self, "密码已修改",
                "密码已修改（A 档：只重写 vault.header，媒体与 B 库未变动）。\n"
                "请用新的 vault.header 替换所有异地备份的旧 header；"
                "旧 header 配旧密码仍可解开该库。")

    # -- 视图切换 ---------------------------------------------------------- #
    def open_immersive(self, item: dict, items: list[dict]) -> None:
        filters = {
            "library": self.browse.library, "tag": self.browse.tag,
            "kind": self.browse.kind, "q": self.browse.q,
            "sort": self.browse.sort, "sort_by": self.browse.sort_by,
            "collection": self.browse.collection,
            "per": PER_PAGE,
        }
        self.immersive.open(item, items, filters,
                            page=self.browse.page, pages=self.browse.pages,
                            total=self.browse.total)
        self.stack.setCurrentWidget(self.immersive)
        self.immersive.setFocus()

    def back_to_browse(self) -> None:
        self.immersive.shutdown()
        self.stack.setCurrentWidget(self.browse)

    def open_in_web(self, item: dict) -> None:
        # photo.html 支持 library/msg_id 定位（viewer.html 不读 location.search）
        import webbrowser
        url = (f"{self.session.base}/photo.html?library={self.browse.library}"
               f"&msg_id={item.get('msg_id')}")
        webbrowser.open(url)

    # -- 退出 -------------------------------------------------------------- #
    def closeEvent(self, event):
        self._poll.stop()
        self._keepalive.stop()
        self.immersive.shutdown()
        event.accept()

    def _on_error(self, exc: Exception) -> None:
        if isinstance(exc, ApiError) and exc.status == 401:
            self.relogin()
            return
        QMessageBox.warning(self, "出错了", str(exc) or "操作失败")

    def relogin(self) -> None:
        self._poll.stop()
        self.immersive.shutdown()
        dlg = LoginDialog(self.session, self)
        if dlg.exec() == LoginDialog.Accepted:
            self.user_label.setText(f"当前用户：{self.session.user or '—'}")
            self.login_passwd_btn.setVisible(bool(self.session.user)
                                             and not self.session.no_auth)
            self.after_login()
        else:
            self.close()


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="媒体库桌面播放器客户端")
    parser.add_argument("--server", default=None, help="服务地址，默认 http://127.0.0.1:8766")
    args = parser.parse_args()

    app = QApplication(sys.argv)
    app.setApplicationName("媒体库播放器")
    apply_theme(app)

    session = ApiSession(args.server or "http://127.0.0.1:8766")

    # 探测服务与会话状态：已登录就直接进，未登录先弹登录框
    authenticated = False
    try:
        info = session.session_info()
        authenticated = bool(info.get("authenticated")) or bool(info.get("no_auth"))
        session.no_auth = bool(info.get("no_auth"))
        if authenticated:
            session.user = info.get("user")
    except ApiError as exc:
        if exc.status:
            show_connection_error(None, exc)
            return 1

    if not authenticated:
        dlg = LoginDialog(session)
        if dlg.exec() != LoginDialog.Accepted:
            return 0

    win = ClientWindow(session)
    win.start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
