"""后台任务小工具：把阻塞的 HTTP / 解码动作丢进线程池，结果回主线程。

界面里所有网络请求都走这里，避免拉数据时卡住窗口。
"""

from __future__ import annotations

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

_ALIVE: set["_Signals"] = set()


class _Signals(QObject):
    ok = Signal(object)
    err = Signal(object)

    def __init__(self):
        super().__init__()
        _ALIVE.add(self)

    def done(self):
        _ALIVE.discard(self)


class _Task(QRunnable):
    def __init__(self, fn, signals: _Signals):
        super().__init__()
        self.fn = fn
        self.signals = signals

    def run(self):
        try:
            result = self.fn()
        except Exception as exc:          # noqa: BLE001 - 统一转给界面提示
            self.signals.err.emit(exc)
        else:
            self.signals.ok.emit(result)


def run_async(fn, on_ok=None, on_err=None):
    """在后台线程执行 fn，主线程回调 on_ok(result) / on_err(exc)。"""
    signals = _Signals()
    if on_ok is not None:
        signals.ok.connect(on_ok)
    if on_err is not None:
        signals.err.connect(on_err)

    def _cleanup(*_):
        signals.done()

    signals.ok.connect(_cleanup)
    signals.err.connect(_cleanup)
    QThreadPool.globalInstance().start(_Task(fn, signals))
    return signals
