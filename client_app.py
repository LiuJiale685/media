"""桌面播放器客户端入口：登录 → 解锁 → 浏览 → 沉浸播放。

    python client_app.py [--server http://127.0.0.1:8766]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel,
                               QMainWindow, QMessageBox, QPushButton,
                               QStackedWidget, QVBoxLayout, QWidget)

from client.api import ApiError, ApiSession, VaultLocked
from client.async_util import run_async
from client.browse import PER_PAGE, BrowseView
from client.images import ImageService
from client.immersive import ImmersiveView
from client.login import LoginDialog, UnlockDialog, show_connection_error
from client.theme import apply_theme

VAULT_POLL_MS = 5000


class ClientWindow(QMainWindow):
    def __init__(self, session: ApiSession):
        super().__init__()
        self.session = session
        self.setWindowTitle("收藏媒体库 · 桌面播放器")
        self.resize(1440, 900)
        self.setMinimumSize(1000, 640)

        self.images = ImageService(session, self)
        self._vaulted_libs: set[str] = set()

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
        self.lock_btn = QPushButton("锁定")
        self.lock_btn.setToolTip("锁定保险箱并断开播放")
        self.lock_btn.clicked.connect(self.lock_vault)
        self.lock_btn.setVisible(False)
        tl.addWidget(self.lock_btn)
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
        self.immersive.back_requested.connect(self.back_to_browse)
        self.immersive.locked.connect(self.on_locked)
        self.immersive.installEventFilter(self)

        menubar = self.menuBar()
        file_menu = menubar.addMenu("文件")
        act_web = QAction("在浏览器中打开", self)
        act_web.triggered.connect(self.open_browser_root)
        file_menu.addAction(act_web)
        file_menu.addSeparator()
        act_quit = QAction("退出", self)
        act_quit.triggered.connect(self.close)
        file_menu.addAction(act_quit)
        view_menu = menubar.addMenu("视图")
        act_back = QAction("返回浏览", self)
        act_back.setShortcut("Alt+Left")
        act_back.triggered.connect(self.back_to_browse)
        view_menu.addAction(act_back)

        self._poll = QTimer(self)
        self._poll.setInterval(VAULT_POLL_MS)
        self._poll.timeout.connect(self._check_vault)

    # -- 流程 -------------------------------------------------------------- #
    def start(self) -> None:
        self.user_label.setText(f"当前用户：{self.session.user or '—'}")
        self.show()
        self.after_login()

    def after_login(self) -> None:
        def work():
            return self.session.vault_status()

        def ok(data: dict):
            libs = [l for l in data.get("libraries") or [] if l.get("vaulted")]
            self._vaulted_libs = {l.get("id") for l in libs}
            locked = [l for l in libs if l.get("locked")]
            self.lock_btn.setVisible(bool(libs))
            self.vault_label.setText(
                "保险箱：已解锁" if libs and not locked else
                ("保险箱：已锁定" if locked else "无加密库"))
            if locked:
                self.prompt_unlock([l for l in libs if l.get("locked")])
                return
            self.browse.bootstrap()
            self._poll.start()

        run_async(work, on_ok=ok, on_err=self._on_error)

    def prompt_unlock(self, locked_libs: list[dict]) -> None:
        self._poll.stop()
        self.stack.setCurrentWidget(self.browse)
        dlg = UnlockDialog(self.session, locked_libs, self.browse.library, self)
        if dlg.exec() != UnlockDialog.Accepted:
            self.vault_label.setText("保险箱：已锁定")
            return
        self.vault_label.setText("保险箱：已解锁")
        self.browse.bootstrap()
        self._poll.start()

    def _check_vault(self) -> None:
        def work():
            return self.session.vault_status()

        def ok(data: dict):
            locked = [l for l in data.get("libraries") or []
                      if l.get("vaulted") and l.get("locked")]
            if locked:
                self.on_locked()

        run_async(work, on_ok=ok, on_err=lambda _e: None)

    def on_locked(self) -> None:
        """保险箱被锁定（本端操作、对端锁定或 423）：立即断流并回解锁页。"""
        self._poll.stop()
        self.immersive.shutdown()
        self.stack.setCurrentWidget(self.browse)
        self.vault_label.setText("保险箱：已锁定")
        locked_libs = [{"id": lib_id, "name": lib_id} for lib_id in self._vaulted_libs]
        if not locked_libs:
            locked_libs = [{"id": self.browse.library, "name": "当前库"}]
        dlg = UnlockDialog(self.session, locked_libs, self.browse.library, self)
        if dlg.exec() == UnlockDialog.Accepted:
            self.vault_label.setText("保险箱：已解锁")
            self.browse.bootstrap()
            self._poll.start()

    def lock_vault(self) -> None:
        lib_id = self.browse.library or None

        def work():
            self.session.vault_lock(lib_id)
            return True

        def ok(_):
            self.on_locked()

        run_async(work, on_ok=ok, on_err=self._on_error)

    # -- 视图切换 ---------------------------------------------------------- #
    def open_immersive(self, item: dict, items: list[dict]) -> None:
        filters = {
            "library": self.browse.library, "tag": self.browse.tag,
            "kind": self.browse.kind, "q": self.browse.q,
            "sort": self.browse.sort, "collection": self.browse.collection,
            "per": PER_PAGE,
        }
        self.immersive.open(item, items, filters,
                            page=self.browse.page, pages=self.browse.pages)
        self.stack.setCurrentWidget(self.immersive)
        self.immersive.setFocus()

    def back_to_browse(self) -> None:
        self.immersive.shutdown()
        self.stack.setCurrentWidget(self.browse)

    def open_in_web(self, item: dict) -> None:
        import webbrowser
        url = (f"{self.session.base}/viewer.html?library={self.browse.library}"
               f"&msg_id={item.get('msg_id')}")
        webbrowser.open(url)

    def open_browser_root(self) -> None:
        import webbrowser
        webbrowser.open(f"{self.session.base}/viewer.html")

    # -- 退出 -------------------------------------------------------------- #
    def closeEvent(self, event):
        self._poll.stop()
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
