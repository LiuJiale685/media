"""mpv 播放内核控制（方案 §5.4）。

以子进程方式启动 ``tools/mpv/mpv.exe``，通过 Windows 命名管道 JSON IPC 控制：
加载/暂停/进度/音量/倍速/退出，并把进度、时长、播放结束等事件回传给界面。

两种窗口模式共用同一条 IPC 控制链路：
  · 嵌入模式：``--wid=<hwnd>`` 渲染到 Qt 控件里（默认）；
  · 独立窗口模式：不传 ``--wid``，mpv 自建窗口（个别 GPU 驱动黑屏时兜底）。
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from PySide6.QtCore import QObject, Signal

ROOT = Path(__file__).resolve().parent.parent
MPV_EXE = ROOT / "tools" / "mpv" / "mpv.exe"


def mpv_available() -> bool:
    return MPV_EXE.is_file()


class MpvController(QObject):
    time_pos = Signal(float)        # 当前位置（秒）
    duration = Signal(float)        # 总时长（秒）
    paused = Signal(bool)
    file_loaded = Signal()
    ended = Signal()                # 播放到结尾（自然结束）
    failed = Signal(str)            # 启动/IPC 错误
    exited = Signal()               # mpv 进程退出

    def __init__(self, parent=None):
        super().__init__(parent)
        self.proc: subprocess.Popen | None = None
        self._pipe = None
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._req_id = 0
        self._pipe_path = ""
        self._conf_path = ""
        self._embedded = True
        # V-26：最新播放状态（time-pos/paused 事件驱动，心跳判定是否真的在播）
        self._paused = True
        self._last_pos: float | None = None

    # -- 生命周期 ---------------------------------------------------------- #
    def available(self) -> bool:
        return mpv_available()

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def is_playing(self) -> bool:
        """V-26：是否真的在播（mpv 在跑、未暂停、且最近有 time-pos 推进）。"""
        if not self.running() or self._paused:
            return False
        return self._last_pos is not None

    def start(self, *, hwnd: int | None = None, cookie: str = "",
              hwdec: str = "auto", mute: bool = True, volume: int = 80) -> bool:
        """启动 mpv。hwnd 为空则走独立窗口模式。"""
        if self.running():
            return True
        if not mpv_available():
            self.failed.emit(f"未找到 mpv：{MPV_EXE}")
            return False

        self._embedded = bool(hwnd)
        self._pipe_path = "\\\\.\\pipe\\media-player-" + uuid.uuid4().hex[:12]
        self._conf_path = ""
        self._pipe = None

        args = [str(MPV_EXE), "--no-terminal", "--idle=yes", "--keep-open=no",
                "--force-window=yes", "--osc=no", "--input-default-bindings=no",
                "--input-vo-keyboard=no", "--no-config",
                "--input-ipc-server=" + self._pipe_path,
                "--cache=yes", "--demuxer-max-bytes=256MiB"]
        if hwnd:
            args.append(f"--wid={int(hwnd)}")
        if hwdec:
            args.append(f"--hwdec={hwdec}")
        if cookie:
            # Cookie 不放进命令行（同机任意进程都能从命令行读到），
            # 而是写进临时配置文件，用 --include 引入，进程退出时删除
            conf = self._write_include_file(cookie)
            if conf:
                args.append("--include=" + conf)
        args += [f"--mute={'yes' if mute else 'no'}", f"--volume={int(volume)}"]

        try:
            self.proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            self.failed.emit(f"启动 mpv 失败：{exc}")
            self.proc = None
            return False

        if not self._connect_pipe():
            self.failed.emit("mpv IPC 连接超时")
            self.stop()
            return False

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._observe_all()
        return True

    def stop(self) -> None:
        self._last_pos = None   # V-26
        self._paused = True
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            try:
                self._send({"command": ["quit"]}, expect_reply=False)
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        try:
            if self._pipe is not None:
                self._pipe.close()
        except Exception:
            pass
        self._pipe = None
        self._remove_include_file()

    # -- 临时配置（Cookie 不落命令行） ------------------------------------ #
    def _write_include_file(self, cookie: str) -> str:
        try:
            fd, path = tempfile.mkstemp(prefix="media-mpv-", suffix=".conf")
            safe = cookie.replace("\\", "\\\\").replace('"', '\\"')
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f'http-header-fields="Cookie: {safe}"\n')
        except OSError:
            return ""
        self._conf_path = path
        return path

    def _remove_include_file(self) -> None:
        path, self._conf_path = self._conf_path, ""
        if not path:
            return
        for _ in range(20):
            try:
                os.remove(path)
                return
            except FileNotFoundError:
                return
            except OSError:
                # mpv 可能还开着该文件，稍等再删
                time.sleep(0.05)

    # -- IPC 底层 ---------------------------------------------------------- #
    def _connect_pipe(self, timeout: float = 15.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if self.proc is not None and self.proc.poll() is not None:
                return False
            try:
                self._pipe = open(self._pipe_path, "r+b", buffering=0)
                return True
            except OSError:
                time.sleep(0.15)
        return False

    def _send(self, payload: dict, *, expect_reply: bool = True):
        if self._pipe is None:
            return None
        with self._lock:
            self._req_id += 1
            rid = self._req_id
            payload = dict(payload)
            payload["request_id"] = rid
            try:
                self._pipe.write((json.dumps(payload) + "\n").encode("utf-8"))
            except (OSError, ValueError):
                return None
        return rid if expect_reply else None

    def _command(self, *args) -> None:
        self._send({"command": list(args)}, expect_reply=False)

    def _set_prop(self, name: str, value) -> None:
        self._command("set_property", name, value)

    def _observe_all(self) -> None:
        for i, name in enumerate(("time-pos", "duration", "pause",
                                  "eof-reached", "idle-active", "volume", "mute"), start=1):
            self._command("observe_property", i, name)

    def _read_loop(self) -> None:
        pipe = self._pipe
        buf = b""
        while pipe is not None:
            try:
                chunk = pipe.read(65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if line:
                    self._dispatch(line)
        self.exited.emit()

    def _dispatch(self, line: bytes) -> None:
        try:
            msg = json.loads(line.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return
        if "event" not in msg:
            err = msg.get("error")
            if err and err != "success":
                self.failed.emit(f"mpv 拒绝命令：{err}")
            return
        event = msg.get("event")
        if event == "property-change":
            name = msg.get("name")
            data = msg.get("data")
            if name == "time-pos" and isinstance(data, (int, float)):
                self._last_pos = float(data)
                self.time_pos.emit(float(data))
            elif name == "duration" and isinstance(data, (int, float)):
                self.duration.emit(float(data))
            elif name == "pause" and isinstance(data, bool):
                self._paused = data
                if data:
                    self._last_pos = None
                self.paused.emit(data)
        elif event == "file-loaded":
            self.file_loaded.emit()
        elif event == "end-file":
            self._last_pos = None   # V-26：播完/停止后不再视为在播
            # eof 是正常播完；stop/quit 不算连播结束
            if msg.get("reason") == "eof":
                self.ended.emit()

    # -- 播放控制 ---------------------------------------------------------- #
    def load(self, url: str, *, start: float | None = None) -> None:
        if start and start > 0:
            self._command("loadfile", url, "replace", f"start={start:.3f}")
        else:
            # 第三参数是「加载选项」，传空串会被 mpv 判为 invalid parameter
            self._command("loadfile", url, "replace")

    def play(self) -> None:
        self._set_prop("pause", False)

    def pause(self) -> None:
        self._set_prop("pause", True)

    def toggle_pause(self) -> None:
        self._command("cycle", "pause")

    def seek_abs(self, seconds: float) -> None:
        self._command("seek", f"{max(0.0, seconds):.3f}", "absolute+exact")

    def seek_rel(self, delta: float) -> None:
        self._command("seek", f"{delta:.3f}", "relative")

    def set_volume(self, volume: int) -> None:
        self._set_prop("volume", max(0, min(int(volume), 130)))

    def set_mute(self, muted: bool) -> None:
        self._set_prop("mute", bool(muted))

    def set_speed(self, speed: float) -> None:
        self._set_prop("speed", float(speed))

    def set_hwdec(self, mode: str) -> None:
        self._set_prop("hwdec", mode)

    def stop_playback(self) -> None:
        self._command("stop")
        self._last_pos = None   # V-26：已停播，心跳据此判为未播放
