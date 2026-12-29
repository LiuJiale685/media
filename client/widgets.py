"""通用控件：流式布局、媒体卡片。"""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QFrame, QLabel, QLayout, QSizePolicy, QVBoxLayout,
                               QWidget)

from .images import ImageService
from .textutil import fmt_size, kind_label


class FlowLayout(QLayout):
    """自动换行布局（Qt 官方示例的轻量实现）。"""

    def __init__(self, parent=None, margin: int = 0, hspacing: int = 12,
                 vspacing: int = 12):
        super().__init__(parent)
        self._items: list = []
        self._h = hspacing
        self._v = vspacing
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        margins = self.contentsMargins()
        effective = rect.adjusted(margins.left(), margins.top(),
                                  -margins.right(), -margins.bottom())
        x, y = effective.x(), effective.y()
        line_height = 0
        for item in self._items:
            hint = item.sizeHint()
            next_x = x + hint.width() + self._h
            if next_x - self._h > effective.right() and line_height > 0:
                x = effective.x()
                y = y + line_height + self._v
                next_x = x + hint.width() + self._h
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())
        return y + line_height - rect.y() + margins.bottom()


class MediaTile(QFrame):
    """网格卡片：缩略图 + 名称 + 元信息。单击进入沉浸视图。"""

    activated = Signal(dict)
    context_requested = Signal(dict, QPoint)

    THUMB_W = 208
    THUMB_H = 132
    DRAG_THRESHOLD = 4        # 按下后位移超过该像素数视为拖动，不触发打开

    def __init__(self, item: dict, images: ImageService, parent=None):
        super().__init__(parent)
        self.item = item
        self.images = images
        self._press_pos: QPoint | None = None
        self.setObjectName("Tile")
        self.setFixedWidth(self.THUMB_W + 12)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(self._tooltip())

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        self.thumb = QLabel()
        self.thumb.setFixedSize(self.THUMB_W, self.THUMB_H)
        self.thumb.setAlignment(Qt.AlignCenter)
        self.thumb.setStyleSheet("background:#0b0f14;border-radius:5px;color:#4c5666")
        root.addWidget(self.thumb)

        name = QLabel(item.get("name") or "(文本)")
        name.setObjectName("TileName")
        name.setMaximumWidth(self.THUMB_W)
        name.setText(_elide(name.text(), 26))
        root.addWidget(name)

        meta = QLabel(self._meta_text())
        meta.setObjectName("TileMeta")
        root.addWidget(meta)

        self._load_thumb()

    def _meta_text(self) -> str:
        it = self.item
        bits = [kind_label(it.get("kind"))]
        if it.get("duration"):
            bits.append(fmt_size(it.get("size")) + " · " + _fmt_dur(it["duration"]))
        elif it.get("size"):
            bits.append(fmt_size(it.get("size")))
        if it.get("state") == "cold":
            bits.append("冷")
        elif it.get("state") == "restoring":
            bits.append("还原中")
        elif it.get("exists") is False and it.get("kind") != "text":
            bits.append("本地缺失")
        if it.get("collection_ids"):
            bits.append("★")
        return " · ".join(bits)

    def _tooltip(self) -> str:
        it = self.item
        tags = "、".join(it.get("tags") or [])
        lines = [it.get("name") or "", f"库：{it.get('library_name') or ''}"]
        if tags:
            lines.append("标签：" + tags)
        return "\n".join(lines)

    def _load_thumb(self) -> None:
        it = self.item
        kind = it.get("kind")
        if kind == "text":
            self.thumb.setText("文本")
            return
        url = _thumb_url(self.images.session, it)
        if not url:
            # 没有缩略图：只显示类型文字占位，不下载原图
            self.thumb.setText(kind_label(kind))
            return
        pix = self.images.thumb(url, self._set_pixmap)
        if pix is not None:
            self._set_pixmap(pix)

    def _set_pixmap(self, pix: QPixmap | None) -> None:
        if pix is None or pix.isNull():
            self.thumb.setText(kind_label(self.item.get("kind")))
            return
        self.thumb.setPixmap(pix.scaled(self.THUMB_W, self.THUMB_H,
                                        Qt.KeepAspectRatioByExpanding,
                                        Qt.SmoothTransformation))

    # -- 交互 -------------------------------------------------------------- #
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_pos = event.position().toPoint()
        else:
            self._press_pos = None
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._press_pos is not None:
            delta = event.position().toPoint() - self._press_pos
            if (abs(delta.x()) <= self.DRAG_THRESHOLD
                    and abs(delta.y()) <= self.DRAG_THRESHOLD):
                self.activated.emit(self.item)
        self._press_pos = None
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        self.context_requested.emit(self.item, event.globalPos())
        event.accept()


def _thumb_url(session, item: dict) -> str:
    # 没有缩略图时不回退到原图：208×132 的格子没必要拉 4K 原图，也用占位类型文字
    return session.thumb_url(item) if item.get("thumb") else ""


def _elide(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fmt_dur(sec) -> str:
    sec = int(sec or 0)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"
