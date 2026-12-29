"""沉浸视图（方案 §5.3）：图片缩放/拖拽/上下翻 + 视频 mpv 嵌入播放 + 组内缩略图条。"""

from __future__ import annotations

import time

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import (QApplication, QComboBox, QFrame,
                               QGraphicsPixmapItem, QGraphicsScene,
                               QGraphicsView, QHBoxLayout, QLabel, QPushButton,
                               QScrollArea, QSizePolicy, QSlider,
                               QStackedLayout, QVBoxLayout, QWidget)

from .api import ApiError, ApiSession, VaultLocked
from .async_util import run_async
from .images import ImageService
from .mpvctl import MpvController
from .textutil import elide, fmt_duration, kind_label

SPEEDS = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0]
STRIP_THUMB = 78


class PhotoView(QGraphicsView):
    """沉浸看图：滚轮缩放、放大后拖拽平移、双击逐档放大。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("PhotoView")
        self.scene_ = QGraphicsScene(self)
        self.setScene(self.scene_)
        self.pix_item = QGraphicsPixmapItem()
        self.pix_item.setTransformationMode(Qt.SmoothTransformation)
        self.scene_.addItem(self.pix_item)
        self.setRenderHints(self.renderHints())
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self._zoom = 1.0
        self._pix: QPixmap | None = None
        # 点击缩略图打开后，双击手势的第二下会落到这里：该时间前忽略双击
        self._ignore_dclick_until = 0.0

    def suppress_double_click(self) -> None:
        """屏蔽「刚打开」紧接的一次双击（跨视图手势的落点），不影响之后的双击缩放。"""
        self._ignore_dclick_until = (time.monotonic()
                                     + max(0, QApplication.doubleClickInterval()) / 1000.0)

    def set_pixmap(self, pix: QPixmap | None) -> None:
        self._pix = pix
        if pix is None or pix.isNull():
            self.pix_item.setPixmap(QPixmap())
            return
        self.pix_item.setPixmap(pix)
        self.reset_zoom()

    def reset_zoom(self) -> None:
        self._zoom = 1.0
        self.resetTransform()
        self.fit()

    def fit(self) -> None:
        if self._pix is None or self._pix.isNull():
            return
        self.pix_item.setPixmap(self._pix)
        self.scene_.setSceneRect(QRectF(self._pix.rect()))
        self.fitInView(self.scene_.sceneRect(), Qt.KeepAspectRatio)
        self._zoom = 1.0
        self.setDragMode(QGraphicsView.NoDrag)
        self.centerOn(self.pix_item)

    def zoom_by(self, factor: float, anchor: QPointF | None = None) -> None:
        if self._pix is None or self._pix.isNull():
            return
        target = self._zoom * factor
        # 上限：原图 1:1 再放宽到 4 倍，避免放大成马赛克
        fit_scale = self._fit_scale()
        max_zoom = max(1.0, min(20.0, (1.0 / fit_scale if fit_scale else 6.0) * 4))
        target = max(1.0, min(max_zoom, target))
        if abs(target - self._zoom) < 1e-6:
            return
        ratio = target / self._zoom
        self._zoom = target
        if anchor is not None:
            self.setTransformationAnchor(QGraphicsView.NoAnchor)
            old = self.mapToScene(anchor)
            self.scale(ratio, ratio)
            new = self.mapToScene(anchor)
            delta = new - old
            self.translate(delta.x(), delta.y())
            self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        else:
            self.scale(ratio, ratio)
        self.setDragMode(QGraphicsView.ScrollHandDrag if self._zoom > 1.0001
                         else QGraphicsView.NoDrag)

    def _fit_scale(self) -> float:
        if self._pix is None or self._pix.isNull():
            return 0.0
        vw = max(1, self.viewport().width())
        vh = max(1, self.viewport().height())
        return min(vw / self._pix.width(), vh / self._pix.height())

    def wheelEvent(self, event):
        if self._pix is not None and not self._pix.isNull():
            delta = event.angleDelta().y()
            if delta:
                self.zoom_by(1.18 if delta > 0 else 1 / 1.18,
                             event.position().toPoint())
                event.accept()
                return
        super().wheelEvent(event)

    def mouseDoubleClickEvent(self, event):
        if time.monotonic() < self._ignore_dclick_until:
            event.accept()
            return
        if self._pix is not None and not self._pix.isNull():
            if self._zoom > 1.0001:
                self.reset_zoom()
                self.fit()
            else:
                self.zoom_by(2.0, event.position().toPoint())
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class VideoBar(QFrame):
    """视频控制条：播放/暂停、进度、时间、静音、倍速、上下一个。"""

    play_clicked = Signal()
    seek_requested = Signal(float)     # 0..1
    mute_clicked = Signal()
    volume_changed = Signal(int)       # 0..130
    speed_changed = Signal(float)
    prev_clicked = Signal()
    next_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("OverlayBar")
        root = QHBoxLayout(self)
        root.setContentsMargins(10, 6, 10, 6)
        root.setSpacing(8)

        self.play_btn = QPushButton("▶")
        self.play_btn.setFixedWidth(38)
        self.play_btn.clicked.connect(self.play_clicked)
        root.addWidget(self.play_btn)

        self.seek = QSlider(Qt.Horizontal)
        self.seek.setRange(0, 1000)
        self.seek.sliderPressed.connect(lambda: setattr(self, "_dragging", True))
        self.seek.sliderReleased.connect(self._on_seek_released)
        root.addWidget(self.seek, 1)

        self.time_label = QLabel("0:00 / 0:00")
        self.time_label.setObjectName("Muted")
        self.time_label.setFixedWidth(96)
        root.addWidget(self.time_label)

        self.mute_btn = QPushButton("🔇")
        self.mute_btn.setFixedWidth(38)
        self.mute_btn.clicked.connect(self.mute_clicked)
        root.addWidget(self.mute_btn)

        self.volume = QSlider(Qt.Horizontal)
        self.volume.setRange(0, 130)
        self.volume.setFixedWidth(84)
        self.volume.setValue(80)
        self.volume.setToolTip("音量")
        self.volume.valueChanged.connect(lambda v: self.volume_changed.emit(v))
        root.addWidget(self.volume)

        self.speed = QComboBox()
        for s in SPEEDS:
            self.speed.addItem(f"{s:g}×", s)
        self.speed.setCurrentIndex(SPEEDS.index(1.0))
        self.speed.currentIndexChanged.connect(
            lambda _: self.speed_changed.emit(float(self.speed.currentData())))
        root.addWidget(self.speed)

        prev_btn = QPushButton("↑")
        prev_btn.setFixedWidth(32)
        prev_btn.setToolTip("上一部")
        prev_btn.clicked.connect(self.prev_clicked)
        root.addWidget(prev_btn)
        next_btn = QPushButton("↓")
        next_btn.setFixedWidth(32)
        next_btn.setToolTip("下一部")
        next_btn.clicked.connect(self.next_clicked)
        root.addWidget(next_btn)

        self._dragging = False
        self.duration = 0.0

    def _on_seek_released(self) -> None:
        self._dragging = False
        self.seek_requested.emit(self.seek.value() / 1000.0)

    def update_time(self, pos: float, dur: float) -> None:
        self.duration = dur
        if not self._dragging and dur > 0:
            self.seek.setValue(int(pos / dur * 1000))
        self.time_label.setText(f"{fmt_duration(pos)} / {fmt_duration(dur)}")

    def set_playing(self, playing: bool) -> None:
        self.play_btn.setText("❚❚" if playing else "▶")

    def set_muted(self, muted: bool) -> None:
        self.mute_btn.setText("🔇" if muted else "🔊")


class ImmersiveView(QWidget):
    back_requested = Signal()
    locked = Signal()

    def __init__(self, session: ApiSession, images: ImageService, parent=None):
        super().__init__(parent)
        self.session = session
        self.images = images
        self.items: list[dict] = []
        self.index = -1
        self.filters: dict = {}
        self.page = 1
        self.pages = 1
        self.total = 0
        self._gen = 0
        self._muted = True
        self._volume = 80
        self._current_kind = ""
        self._strip_widgets: list[QWidget] = []
        self._strip_sig: tuple | None = None
        self._pending_seek: float | None = None
        self._expect_exit = False
        # 个别 GPU 驱动下 --wid 嵌入会黑屏；置 True 则 mpv 自建窗口（共用同一条 IPC）
        self.standalone_window = False
        # 硬解默认 auto；个别驱动花屏/黑屏时切 "no" 走软解兜底
        self.hwdec = "auto"

        self.mpv = MpvController(self)
        self.mpv.time_pos.connect(self._on_time_pos)
        self.mpv.duration.connect(self._on_duration)
        self.mpv.paused.connect(lambda p: self.bar.set_playing(not p))
        self.mpv.ended.connect(lambda: self.step(1))
        self.mpv.failed.connect(lambda msg: self.toast(msg))
        self.mpv.exited.connect(self._on_mpv_exited)

        self._build()

    # -- 界面 -------------------------------------------------------------- #
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        top = QFrame()
        top.setObjectName("TopBar")
        tl = QHBoxLayout(top)
        tl.setContentsMargins(10, 6, 10, 6)
        self.back_btn = QPushButton("← 返回")
        self.back_btn.clicked.connect(self.back_requested)
        tl.addWidget(self.back_btn)
        self.title_label = QLabel("")
        self.title_label.setObjectName("Title")
        tl.addWidget(self.title_label, 1)
        self.pos_label = QLabel("")
        self.pos_label.setObjectName("Muted")
        tl.addWidget(self.pos_label)
        # 嵌入黑屏兜底：切到 mpv 独立窗口（下次打开视频生效）
        self.win_mode_btn = QPushButton("独立窗口")
        self.win_mode_btn.setToolTip("嵌入画面黑屏时切换：由 mpv 自建窗口播放")
        self.win_mode_btn.setCheckable(True)
        self.win_mode_btn.clicked.connect(self._toggle_window_mode)
        tl.addWidget(self.win_mode_btn)
        # 硬解兜底：驱动花屏/黑屏时走软解
        self.hwdec_btn = QPushButton("硬解")
        self.hwdec_btn.setToolTip("画面异常时关闭硬件解码（软解兜底）")
        self.hwdec_btn.setCheckable(True)
        self.hwdec_btn.setChecked(True)
        self.hwdec_btn.clicked.connect(self._toggle_hwdec)
        tl.addWidget(self.hwdec_btn)
        self.fs_btn = QPushButton("⛶ 全屏")
        self.fs_btn.clicked.connect(self.toggle_fullscreen)
        tl.addWidget(self.fs_btn)
        root.addWidget(top)

        self.stage = QWidget()
        self.stage_layout = QStackedLayout(self.stage)
        self.stage_layout.setContentsMargins(0, 0, 0, 0)

        self.photo = PhotoView()
        self.stage_layout.addWidget(self.photo)

        # mpv --wid 需要真正的原生窗口句柄：QFrame 开 WA_NativeWindow 后 winId()
        # 拿到的是可被子进程绘制的原生 HWND（用 createWindowContainer 会把布局压到
        # 默认尺寸，反而更不可靠）
        self.video_host = QFrame()
        self.video_host.setObjectName("VideoHost")
        self.video_host.setAttribute(Qt.WA_NativeWindow, True)
        self.video_host.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.video_host.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.video_host.setMinimumSize(320, 240)
        self.stage_layout.addWidget(self.video_host)

        self.note = QLabel("")
        self.note.setAlignment(Qt.AlignCenter)
        self.note.setStyleSheet("color:#8b97a8;font-size:14px")
        self.note.setWordWrap(True)
        self.stage_layout.addWidget(self.note)
        root.addWidget(self.stage, 1)

        # 视频控制条浮在舞台下方（不遮挡画面主体）
        self.bar = VideoBar()
        self.bar.play_clicked.connect(self.mpv.toggle_pause)
        self.bar.seek_requested.connect(self._on_seek)
        self.bar.mute_clicked.connect(self._toggle_mute)
        self.bar.volume_changed.connect(self._on_volume_changed)
        self.bar.speed_changed.connect(self.mpv.set_speed)
        self.bar.prev_clicked.connect(lambda: self.step(-1))
        self.bar.next_clicked.connect(lambda: self.step(1))
        self.bar.setVisible(False)
        root.addWidget(self.bar)

        self.strip_area = QScrollArea()
        self.strip_area.setWidgetResizable(True)
        self.strip_area.setFixedHeight(STRIP_THUMB + 22)
        self.strip_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.strip_area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        strip_host = QWidget()
        self.strip_layout = QHBoxLayout(strip_host)
        self.strip_layout.setContentsMargins(8, 4, 8, 4)
        self.strip_layout.setSpacing(6)
        self.strip_layout.addStretch(1)
        self.strip_area.setWidget(strip_host)
        self.strip_host = strip_host
        self.strip_area.setVisible(False)
        root.addWidget(self.strip_area)

        self.toast_label = QLabel("", self)
        self.toast_label.setStyleSheet(
            "background:rgba(30,36,46,.94);border:1px solid #2a3341;border-radius:8px;"
            "padding:6px 14px;color:#dfe6f2")
        self.toast_label.hide()
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.setInterval(2200)
        self._toast_timer.timeout.connect(self.toast_label.hide)

    # -- 上下文 ------------------------------------------------------------ #
    def open(self, item: dict, items: list[dict], filters: dict,
             page: int = 1, pages: int = 1, total: int = 0) -> None:
        self.items = list(items)
        self.filters = dict(filters)
        self.page = page
        self.pages = pages
        self.total = int(total or len(self.items))
        # 新页的组下标集合可能与上一页相同，必须重置缩略图条，否则会复用旧图
        self._reset_strip()
        key = _key(item)
        self.index = next((i for i, it in enumerate(self.items)
                           if _key(it) == key), -1)
        if self.index < 0:
            self.index = 0
            self.toast("未在列表中定位到该项")
        self._gen += 1
        self.photo.suppress_double_click()
        self.show_current()

    def step(self, delta: int) -> None:
        target = self.index + delta
        if target < 0:
            self.toast("已经是第一个")
            return
        if target >= len(self.items):
            if self.page >= self.pages:
                self.toast("已经是最后一个")
                return
            self._load_more(lambda: self.step(delta))
            return
        self.index = target
        self.show_current()

    def step_group(self, delta: int) -> None:
        groups = self._group_starts()
        if not groups:
            if delta > 0:
                self.step(1)
            elif delta < 0:
                self.step(-1)
            return
        cur = self._group_index(groups)
        target = cur + delta
        if target < 0:
            if self._step_group_remote(delta):
                return
            self.toast("已经是第一组")
            return
        if target >= len(groups):
            if self.page < self.pages:
                self._load_more(lambda: self.step_group(delta))
                return
            # 已加载列表到头：用 /api/group-neighbors 取真实前后组，保持与网页端顺序一致
            if self._step_group_remote(delta):
                return
            self.toast("已经是最后一组")
            return
        self.index = groups[target]
        self.show_current()

    def _step_group_remote(self, delta: int) -> bool:
        """越界时向服务端要前后组，并用 msg_id 定位过去；拿不到返回 False。"""
        if not (0 <= self.index < len(self.items)):
            return False
        it = self.items[self.index]
        msg_id = it.get("msg_id")
        if msg_id is None:
            return False
        gid = it.get("grouped_id")
        filters = dict(self.filters)
        filters.pop("collection", None)   # group-neighbors 不支持收藏夹筛选
        filters.pop("sort_by", None)      # group-neighbors 只按时间排序
        if filters.get("library") == "all":
            # 聚合视图下 group-neighbors 只认真实库，跨库顺序无法保证，交给分页追加
            return False

        def work():
            # per 必须和列表页一致，否则返回的页码对不上
            return self.session.group_neighbors(
                grouped_id=str(gid) if gid else None, msg_id=int(msg_id), **filters)

        gen = self._gen

        def ok(data: dict):
            if gen != self._gen:
                return
            neighbor = data.get("next" if delta > 0 else "prev")
            if not neighbor:
                self.toast("已经是最后一组" if delta > 0 else "已经是第一组")
                return
            self._open_neighbor(int(neighbor.get("msg_id")),
                                int(neighbor.get("page") or 1))

        run_async(work, on_ok=ok, on_err=self._on_error)
        return True

    def _open_neighbor(self, msg_id: int, page: int) -> None:
        """按页码拉一页，再用 msg_id 在页内定位到目标组。"""
        filters = dict(self.filters)
        page = max(1, page)

        def work():
            return self.session.files(page=page, **filters)

        gen = self._gen

        def ok(data: dict):
            if gen != self._gen:
                return
            items = data.get("items") or []
            self.items = items
            self.page = int(data.get("page") or page)
            self.pages = int(data.get("pages") or self.pages)
            self.total = int(data.get("total") or self.total)
            self._reset_strip()
            idx = next((i for i, x in enumerate(items)
                        if x.get("msg_id") == msg_id), -1)
            if idx < 0:
                self.toast("未在列表中定位到该项")
                self.index = 0
            else:
                self.index = idx
            self.show_current()

        run_async(work, on_ok=ok, on_err=self._on_error)

    def _group_starts(self) -> list[int]:
        starts: list[int] = []
        seen: set[str] = set()
        for i, it in enumerate(self.items):
            k = _group_key(it)
            if k in seen:
                continue
            seen.add(k)
            starts.append(i)
        return starts

    def _group_index(self, starts: list[int]) -> int:
        idx = 0
        for n, start in enumerate(starts):
            if start <= self.index:
                idx = n
        return idx

    def _load_more(self, then) -> None:
        gen = self._gen
        page = self.page + 1
        filters = dict(self.filters)

        def work():
            return self.session.files(page=page, **filters)

        def ok(data):
            if gen != self._gen:
                return
            extra = data.get("items") or []
            if not extra:
                self.toast("没有更多内容")
                return
            self.items.extend(extra)
            self.page = int(data.get("page") or page)
            self.pages = int(data.get("pages") or self.pages)
            self.total = int(data.get("total") or self.total)
            then()

        run_async(work, on_ok=ok, on_err=self._on_error)

    # -- 当前项 ------------------------------------------------------------ #
    def current_library(self) -> str | None:
        """V-26：当前正在放映条目所属的库 id（供播放期 keepalive 精准报库）。"""
        if 0 <= self.index < len(self.items):
            it = self.items[self.index] or {}
            lib = it.get("library_id") or (it.get("library") or {}).get("id")
            if lib:
                return str(lib)
        lib = (getattr(self, "filters", None) or {}).get("library")
        return None if lib in (None, "", "all") else str(lib)

    def show_current(self) -> None:
        if not (0 <= self.index < len(self.items)):
            self.stage_layout.setCurrentWidget(self.note)
            self.note.setText("这里没有可浏览的内容")
            return
        it = self.items[self.index]
        kind = it.get("kind") or ""
        self._current_kind = kind
        self.title_label.setText(elide(it.get("name") or "(文本)", 60))
        self.pos_label.setText(f"{self.index + 1} / {self.total or len(self.items)}")
        self._render_strip()

        if kind in ("video", "animation"):
            self._show_video(it)
            return
        if kind in ("photo", "sticker"):
            self._show_photo(it)
            return
        if kind == "text":
            self._stop_video()
            self.stage_layout.setCurrentWidget(self.note)
            self.note.setText(it.get("caption") or "（空文本）")
            return
        self._stop_video()
        self.stage_layout.setCurrentWidget(self.note)
        self.note.setText(f"{kind_label(kind)}（{it.get('name') or ''}）\n"
                          "该类型请在网页端查看")

    def _show_photo(self, it: dict) -> None:
        self._stop_video()
        if it.get("state") in ("cold", "restoring") or it.get("exists") is False:
            why = {"cold": "原文件已归档到网盘，这里只有缩略图",
                   "restoring": "正在从归档包还原…"}.get(
                it.get("state"), "本地文件缺失，这里只有缩略图")
            self.stage_layout.setCurrentWidget(self.note)
            self.note.setText(why)
            return
        self.stage_layout.setCurrentWidget(self.photo)
        url = self.session.media_url(it)
        gen = self._gen
        pix = self.images.full(url, lambda p: self._photo_ready(p, gen))
        if pix is not None:
            self._photo_ready(pix, gen)
        else:
            # 先显示缩略图占位，原图到货后替换
            thumb = self.images.thumb(self.session.thumb_url(it))
            self.photo.set_pixmap(thumb)

    def _photo_ready(self, pix: QPixmap | None, gen: int) -> None:
        if gen != self._gen:
            return
        if self.stage_layout.currentWidget() is not self.photo:
            return
        if pix is None:
            self.toast("原图加载失败")
            return
        self.photo.set_pixmap(pix)
        self.photo.fit()

    def _show_video(self, it: dict) -> None:
        if it.get("state") in ("cold", "restoring") or it.get("exists") is False:
            self._stop_video()
            self.stage_layout.setCurrentWidget(self.note)
            self.note.setText({"cold": "原文件已归档到网盘，请在网页端还原后观看",
                               "restoring": "正在从归档包还原…"}.get(
                                   it.get("state"), "本地文件缺失，请在网页端还原或重新下载"))
            return
        self.stage_layout.setCurrentWidget(self.video_host)
        self.bar.setVisible(True)
        self.bar.set_muted(self._muted)
        self.bar.volume.blockSignals(True)
        self.bar.volume.setValue(self._volume)
        self.bar.volume.blockSignals(False)
        if not self._ensure_mpv():
            return
        self.mpv.set_mute(self._muted)
        self.mpv.set_volume(self._volume)
        self.mpv.set_speed(float(self.bar.speed.currentData() or 1.0))
        self.mpv.load(self.session.media_url(it))

    def _stop_video(self) -> None:
        self.bar.setVisible(False)
        if self.mpv.running():
            self.mpv.stop_playback()

    # -- mpv --------------------------------------------------------------- #
    def _ensure_mpv(self) -> bool:
        if self.mpv.running():
            return True
        # 独立窗口模式不传 wid，由 mpv 自建窗口；IPC 控制链路完全一致
        hwnd = None if self.standalone_window else int(self.video_host.winId())
        ok = self.mpv.start(hwnd=hwnd, cookie=self.session.cookie_header(),
                            hwdec=self.hwdec,
                            mute=self._muted, volume=self._volume)
        if not ok:
            self.stage_layout.setCurrentWidget(self.note)
            self.note.setText("mpv 启动失败，请检查 tools/mpv/mpv.exe 是否存在")
        return ok

    def _on_time_pos(self, pos: float) -> None:
        dur = self.bar.duration
        self.bar.update_time(pos, dur)

    def _on_duration(self, dur: float) -> None:
        self.bar.update_time(0.0, dur)
        if self._pending_seek is not None and dur > 0:
            self.mpv.seek_abs(self._pending_seek * dur)
            self._pending_seek = None

    def _on_seek(self, ratio: float) -> None:
        if self.bar.duration > 0:
            self.mpv.seek_abs(ratio * self.bar.duration)
        else:
            self._pending_seek = ratio

    def _toggle_mute(self) -> None:
        self._muted = not self._muted
        self.bar.set_muted(self._muted)
        self.mpv.set_mute(self._muted)

    def _on_volume_changed(self, value: int) -> None:
        self._volume = int(value)
        self.mpv.set_volume(self._volume)

    def _on_mpv_exited(self) -> None:
        # mpv 崩溃/被外部关闭：控制条与画面停在最后状态，这里给出提示（不自动重启）
        expected, self._expect_exit = self._expect_exit, False
        if expected or self._current_kind not in ("video", "animation"):
            return
        self.toast("播放器已退出，重新打开该视频可恢复播放")

    # -- 组内缩略图条 ------------------------------------------------------ #
    def _reset_strip(self) -> None:
        """换页/换组时彻底清空缩略图条，避免跨页复用旧缩略图。"""
        self._strip_sig = None
        for w in self._strip_widgets:
            w.setParent(None)
            w.deleteLater()
        self._strip_widgets.clear()
        while self.strip_layout.count():
            self.strip_layout.takeAt(0)

    def _render_strip(self) -> None:
        group = [i for i in range(len(self.items))
                 if _group_key(self.items[i]) == _group_key(self.items[self.index])]
        if len(group) <= 1:
            self.strip_area.setVisible(False)
            return
        self.strip_area.setVisible(True)
        # 签名用内容键而不是下标：跨页时同为 [0,1] 的两组必须是不同内容才重建
        signature = tuple(_key(self.items[i]) for i in group)
        if self._strip_sig == signature:
            self._mark_strip(group)
            return
        self._strip_sig = signature
        for w in self._strip_widgets:
            w.setParent(None)
            w.deleteLater()
        self._strip_widgets.clear()

        # 清掉旧的 stretch 之后重建
        while self.strip_layout.count():
            item = self.strip_layout.takeAt(0)
            if item.widget() is None:
                continue
        for i in group:
            self._strip_widgets.append(self._make_strip_cell(i))
        self.strip_layout.addStretch(1)
        self._mark_strip(group)

    def _make_strip_cell(self, index: int) -> QWidget:
        it = self.items[index]
        cell = QLabel()
        cell.setFixedSize(STRIP_THUMB, STRIP_THUMB)
        cell.setAlignment(Qt.AlignCenter)
        cell.setCursor(Qt.PointingHandCursor)
        cell.setStyleSheet("border:1px solid #2a3341;border-radius:5px;"
                           "background:#0b0f14;color:#4c5666;font-size:10px")
        cell.mousePressEvent = lambda _e, i=index: self._jump(i)  # type: ignore[assignment]
        url = self.session.thumb_url(it) if it.get("thumb") else ""
        if url:
            pix = self.images.thumb(url)
            if pix is not None:
                cell.setPixmap(self._strip_pix(pix))
            else:
                self.images.thumb(url, lambda p, lb=cell: self._fill_strip(lb, p))
        else:
            cell.setText(kind_label(it.get("kind")))
        cell.setToolTip(elide(it.get("name") or "", 40))
        self.strip_layout.addWidget(cell)
        return cell

    def _strip_pix(self, pix: QPixmap) -> QPixmap:
        return pix.scaled(STRIP_THUMB - 2, STRIP_THUMB - 2, Qt.KeepAspectRatio,
                          Qt.SmoothTransformation)

    def _fill_strip(self, label: QLabel, pix: QPixmap | None) -> None:
        try:
            if pix is None:
                return
            label.setPixmap(self._strip_pix(pix))
        except RuntimeError:
            pass

    def _jump(self, index: int) -> None:
        if index == self.index:
            return
        self.index = index
        self.show_current()

    def _mark_strip(self, group: list[int]) -> None:
        for n, i in enumerate(group):
            if n >= len(self._strip_widgets):
                break
            cell = self._strip_widgets[n]
            on = i == self.index
            cell.setStyleSheet(
                "border:1px solid %s;border-radius:5px;background:#0b0f14;"
                "color:#4c5666;font-size:10px" % ("#4f8cff" if on else "#2a3341"))
            if on:
                self.strip_area.ensureWidgetVisible(cell, 120, 0)

    # -- 其它 -------------------------------------------------------------- #
    def _toggle_window_mode(self) -> None:
        self.standalone_window = self.win_mode_btn.isChecked()
        was_video = self._current_kind in ("video", "animation") and self.mpv.running()
        if was_video:
            # 换宿主必须重启 mpv；直接重开当前项，避免用户对着一块黑屏
            self._expect_exit = True
        self.mpv.stop()
        if was_video:
            # 换宿主必须重启 mpv；直接重开当前项，避免用户对着一块黑屏
            self._gen += 1
            self.show_current()
        self.toast("已切换为 mpv 独立窗口" if self.standalone_window
                   else "已切回嵌入播放")

    def _toggle_hwdec(self) -> None:
        self.hwdec = "auto" if self.hwdec_btn.isChecked() else "no"
        if self.mpv.running():
            self.mpv.set_hwdec(self.hwdec)
        self.toast(f"硬件解码：{'开' if self.hwdec == 'auto' else '关（软解）'}")

    def toggle_fullscreen(self) -> None:
        win = self.window()
        if win.isFullScreen():
            win.showNormal()
            self.fs_btn.setText("⛶ 全屏")
        else:
            win.showFullScreen()
            self.fs_btn.setText("⛶ 退出全屏")

    def toast(self, message: str) -> None:
        self.toast_label.setText(message)
        self.toast_label.adjustSize()
        self.toast_label.move((self.width() - self.toast_label.width()) // 2,
                              self.height() - self.toast_label.height() - 90)
        self.toast_label.show()
        self.toast_label.raise_()
        self._toast_timer.start()

    def shutdown(self) -> None:
        if self.mpv.running():
            self._expect_exit = True
        self.mpv.stop()

    def _on_error(self, exc: Exception) -> None:
        if isinstance(exc, VaultLocked) or getattr(exc, "status", 0) in (401, 423):
            self.locked.emit()
            return
        self.toast(str(exc) or "加载失败")

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_Space:
            # 视频播放中空格暂停/继续，其它情况向下翻页
            if self.mpv.running() and self._current_kind in ("video", "animation"):
                self.mpv.toggle_pause()
            else:
                self.step(1)
        elif key == Qt.Key_Down:
            self.step(1)
        elif key == Qt.Key_Up:
            self.step(-1)
        elif key in (Qt.Key_Right, Qt.Key_PageDown):
            self.step_group(1)
        elif key in (Qt.Key_Left, Qt.Key_PageUp):
            self.step_group(-1)
        elif key == Qt.Key_F:
            self.toggle_fullscreen()
        elif key in (Qt.Key_Plus, Qt.Key_Equal):
            self.photo.zoom_by(1.25)
        elif key == Qt.Key_Minus:
            self.photo.zoom_by(1 / 1.25)
        elif key == Qt.Key_0:
            self.photo.reset_zoom()
            self.photo.fit()
        elif key == Qt.Key_Escape:
            if self.window().isFullScreen():
                self.toggle_fullscreen()
            else:
                self.back_requested.emit()
        else:
            super().keyPressEvent(event)
            return
        event.accept()


def _group_key(item: dict) -> str:
    gid = item.get("grouped_id")
    if gid:
        return f"g:{gid}"
    return f"m:{item.get('msg_id')}:{item.get('library_id')}"


def _key(item: dict) -> tuple:
    return (item.get("library_id"), item.get("sha256"), item.get("msg_id"))
