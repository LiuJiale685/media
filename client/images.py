"""缩略图 / 原图异步加载（带内存缓存）。

Qt 的 QNetworkAccessManager 不方便复用 requests 的 Cookie 会话，所以统一用
后端线程池下载字节，再在主线程构造 QPixmap。
"""

from __future__ import annotations

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtGui import QPixmap

from .api import ApiSession
from .async_util import run_async

# 缓存上限（张）：缩略图很小，原图只放最近若干张
_MAX_THUMB = 600
_MAX_FULL = 12


class ImageService(QObject):
    ready = Signal()          # 有一张图可用（用于刷新等待中的控件）

    def __init__(self, session: ApiSession, parent=None):
        super().__init__(parent)
        self.session = session
        self._thumbs: dict[str, QPixmap] = {}
        self._full: dict[str, QPixmap] = {}
        self._pending: dict[str, list] = {}

    # -- 内部 -------------------------------------------------------------- #
    def _deliver(self, key: str, url: str, full: bool) -> None:
        callbacks = self._pending.pop(key, [])

        def work():
            return self.session.get_bytes(url)

        def ok(data: bytes):
            pix = QPixmap()
            if not pix.loadFromData(data):
                _fail(RuntimeError("图片解析失败"))
                return
            store = self._full if full else self._thumbs
            if full and len(store) >= _MAX_FULL:
                store.pop(next(iter(store)))
            store[key] = pix
            if not full and len(store) >= _MAX_THUMB:
                store.pop(next(iter(store)))
            for cb in callbacks:
                _invoke(cb, pix)

        def _fail(exc: Exception):
            for cb in callbacks:
                _invoke(cb, None)
        run_async(work, on_ok=ok, on_err=_fail)

    # -- 对外 -------------------------------------------------------------- #
    def thumb(self, url: str, callback=None) -> QPixmap | None:
        return self._get(url, callback, full=False)

    def full(self, url: str, callback=None) -> QPixmap | None:
        return self._get(url, callback, full=True)

    def _get(self, url: str, callback, *, full: bool) -> QPixmap | None:
        if not url:
            return None
        store = self._full if full else self._thumbs
        pix = store.get(url)
        if pix is not None:
            return pix
        key = url
        if key in self._pending:
            if callback is not None:
                self._pending[key].append(callback)
            return None
        self._pending[key] = [callback] if callback is not None else []
        self._deliver(key, url, full)
        return None

    def prefetch(self, url: str) -> None:
        self._get(url, None, full=False)

    def placeholder(self, size: QSize) -> QPixmap:
        pix = QPixmap(size)
        pix.fill(Qt.transparent)
        return pix


def _invoke(cb, value) -> None:
    try:
        cb(value)
    except RuntimeError:
        pass          # 控件已销毁（切页/刷新），忽略
