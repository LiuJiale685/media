"""登录与保险箱解锁对话框（方案 §5.1）。"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel,
                               QLineEdit, QPushButton, QVBoxLayout)

from .api import ApiSession
from .async_util import run_async


class _BaseDialog(QDialog):
    def __init__(self, session: ApiSession, parent=None):
        super().__init__(parent)
        self.session = session
        self.setModal(True)
        self.setMinimumWidth(380)

    def _busy(self, busy: bool, text: str = "") -> None:
        self.ok_btn.setEnabled(not busy)
        self.ok_btn.setText("请稍候…" if busy else (text or self.ok_text))
        self.err.setText("")

    def _fail(self, exc: Exception) -> None:
        self._busy(False)
        msg = str(exc) or "操作失败"
        self.err.setText(msg)


class LoginDialog(_BaseDialog):
    ok_text = "登录"

    def __init__(self, session: ApiSession, parent=None):
        super().__init__(session, parent)
        self.setWindowTitle("登录媒体服务")
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(12)

        title = QLabel("收藏媒体库")
        title.setObjectName("Title")
        root.addWidget(title)
        sub = QLabel(f"服务地址：{session.base}")
        sub.setObjectName("Hint")
        root.addWidget(sub)

        self.user = QLineEdit()
        self.user.setPlaceholderText("用户名")
        self.pwd = QLineEdit()
        self.pwd.setPlaceholderText("密码")
        self.pwd.setEchoMode(QLineEdit.Password)
        self.code = QLineEdit()
        self.code.setPlaceholderText("TOTP 动态码（未开启可留空）")
        for w in (self.user, self.pwd, self.code):
            root.addWidget(w)

        self.err = QLabel("")
        self.err.setStyleSheet("color:#ff7a7a")
        self.err.setWordWrap(True)
        root.addWidget(self.err)

        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        self.ok_btn = QPushButton(self.ok_text)
        self.ok_btn.setObjectName("Primary")
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self.submit)
        row.addWidget(cancel)
        row.addWidget(self.ok_btn)
        root.addLayout(row)

        self.code.returnPressed.connect(self.submit)
        self.pwd.returnPressed.connect(self.submit)
        self.user.setFocus()

    def submit(self) -> None:
        username = self.user.text().strip()
        if not username or not self.pwd.text():
            self.err.setText("请输入用户名与密码")
            return
        password, code = self.pwd.text(), self.code.text().strip()
        self._busy(True)

        def work():
            return self.session.login(username, password, code)

        run_async(work, on_ok=lambda _: self.accept(), on_err=self._fail)


class UnlockDialog(_BaseDialog):
    ok_text = "解锁"

    def __init__(self, session: ApiSession, libraries: list[dict],
                 current: str | None, parent=None):
        super().__init__(session, parent)
        self.setWindowTitle("解锁保险箱")
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(12)

        title = QLabel("加密库已锁定")
        title.setObjectName("Title")
        root.addWidget(title)
        hint = QLabel("密码仅保存在内存中，锁定或退出客户端后即清除。")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.lib = QComboBox()
        for lib in libraries:
            self.lib.addItem(lib.get("name") or lib.get("id"), lib.get("id"))
        if current:
            idx = self.lib.findData(current)
            if idx >= 0:
                self.lib.setCurrentIndex(idx)
        root.addWidget(self.lib)

        self.pwd = QLineEdit()
        self.pwd.setPlaceholderText("保险箱密码")
        self.pwd.setEchoMode(QLineEdit.Password)
        root.addWidget(self.pwd)

        self.err = QLabel("")
        self.err.setStyleSheet("color:#ff7a7a")
        self.err.setWordWrap(True)
        root.addWidget(self.err)

        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        self.ok_btn = QPushButton(self.ok_text)
        self.ok_btn.setObjectName("Primary")
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self.submit)
        row.addWidget(cancel)
        row.addWidget(self.ok_btn)
        root.addLayout(row)

        self.pwd.returnPressed.connect(self.submit)
        QTimer.singleShot(80, self.pwd.setFocus)

    def submit(self) -> None:
        password = self.pwd.text()
        if not password:
            self.err.setText("请输入密码")
            return
        lib_id = self.lib.currentData()
        self._busy(True)

        def work():
            return self.session.vault_unlock(lib_id, password)

        def ok(_):
            self.pwd.clear()
            self.accept()

        run_async(work, on_ok=ok, on_err=self._fail)


class SetupDialog(_BaseDialog):
    """首次启动时选择服务地址（可选，默认 127.0.0.1:8766）。"""

    ok_text = "连接"

    def __init__(self, base: str, parent=None):
        session = ApiSession(base)
        super().__init__(session, parent)
        self.setWindowTitle("连接媒体服务")

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(12)
        title = QLabel("服务地址")
        title.setObjectName("Title")
        root.addWidget(title)

        self.addr = QLineEdit(base)
        root.addWidget(self.addr)

        self.err = QLabel("")
        self.err.setStyleSheet("color:#ff7a7a")
        self.err.setWordWrap(True)
        root.addWidget(self.err)

        row = QHBoxLayout()
        row.addStretch(1)
        self.ok_btn = QPushButton(self.ok_text)
        self.ok_btn.setObjectName("Primary")
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self.accept)
        row.addWidget(self.ok_btn)
        root.addLayout(row)

    def value(self) -> str:
        return self.addr.text().strip().rstrip("/")


def show_connection_error(parent, exc: Exception) -> None:
    from PySide6.QtWidgets import QMessageBox
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("连接失败")
    box.setText(str(exc) or "无法连接媒体服务")
    box.setInformativeText("请确认 media_service.py 已启动，或检查服务地址。")
    box.exec()
