"""浏览视图（方案 §5.2）：左侧筛选栏 + 缩略图网格 + 分页。"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMenu, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from .api import ApiError, ApiSession, VaultLocked
from .async_util import run_async
from .images import ImageService
from .textutil import elide, fmt_size
from .widgets import FlowLayout, MediaTile

PER_PAGE = 60
KINDS = [("", "全部"), ("photo", "图片"), ("video", "视频"),
         ("animation", "动图")]
SORTS = [("desc", "最新在前"), ("asc", "最早在前")]


class BrowseView(QWidget):
    open_item = Signal(dict, list)      # (item, 当前页 items)
    open_in_browser = Signal(dict)
    locked = Signal()                   # 保险箱被锁定 / 会话失效

    def __init__(self, session: ApiSession, images: ImageService, parent=None):
        super().__init__(parent)
        self.session = session
        self.images = images

        self.library = ""
        self.kind = ""
        self.tag = ""
        self.collection = ""
        self.q = ""
        self.sort = "desc"
        self.page = 1
        self.pages = 0
        self.total = 0
        self.items: list[dict] = []
        self.libraries: list[dict] = []
        self._gen = 0
        self._tiles: list[MediaTile] = []

        self._build()
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(350)
        self._search_timer.timeout.connect(self.reload)

    # -- 界面 -------------------------------------------------------------- #
    def _build(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 左侧栏
        side = QFrame()
        side.setObjectName("SideBar")
        side.setFixedWidth(226)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(12, 12, 12, 12)
        sl.setSpacing(8)

        sl.addWidget(_label("媒体库", "Muted"))
        self.lib_combo = QComboBox()
        self.lib_combo.currentIndexChanged.connect(self._on_library_changed)
        sl.addWidget(self.lib_combo)

        sl.addSpacing(6)
        sl.addWidget(_label("类型", "Muted"))
        kind_row = QHBoxLayout()
        kind_row.setSpacing(4)
        self._kind_btns: list[QPushButton] = []
        for value, text in KINDS:
            btn = QPushButton(text)
            btn.setObjectName("Seg")
            btn.setCheckable(True)
            btn.setProperty("on", value == "")
            btn.setChecked(value == "")
            btn.clicked.connect(lambda _=False, v=value: self._set_kind(v))
            kind_row.addWidget(btn)
            self._kind_btns.append(btn)
        sl.addLayout(kind_row)

        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索名称 / 标题…")
        self.search.textChanged.connect(lambda _: self._search_timer.start())
        sl.addWidget(self.search)

        sl.addWidget(_label("标签", "Muted"))
        self.tag_list = QListWidget()
        self.tag_list.itemClicked.connect(self._on_tag_clicked)
        sl.addWidget(self.tag_list, 1)

        sl.addWidget(_label("收藏夹", "Muted"))
        self.coll_list = QListWidget()
        self.coll_list.setMaximumHeight(150)
        self.coll_list.itemClicked.connect(self._on_coll_clicked)
        sl.addWidget(self.coll_list)

        sort_row = QHBoxLayout()
        self.sort_combo = QComboBox()
        for value, text in SORTS:
            self.sort_combo.addItem(text, value)
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        sort_row.addWidget(self.sort_combo, 1)
        sl.addLayout(sort_row)

        root.addWidget(side)

        # 主区
        main = QWidget()
        ml = QVBoxLayout(main)
        ml.setContentsMargins(16, 12, 16, 10)
        ml.setSpacing(8)

        bar = QHBoxLayout()
        self.count_label = QLabel("")
        self.count_label.setObjectName("Muted")
        bar.addWidget(self.count_label)
        bar.addStretch(1)
        self.reset_btn = QPushButton("清除筛选")
        self.reset_btn.setObjectName("Ghost")
        self.reset_btn.clicked.connect(self.clear_filters)
        bar.addWidget(self.reset_btn)
        sl_refresh = QPushButton("↻")
        sl_refresh.setToolTip("重新加载")
        sl_refresh.clicked.connect(self.reload)
        bar.addWidget(sl_refresh)
        ml.addLayout(bar)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.grid_host = QWidget()
        self.grid = FlowLayout(self.grid_host, margin=4, hspacing=12, vspacing=12)
        self.scroll.setWidget(self.grid_host)
        ml.addWidget(self.scroll, 1)

        pager = QHBoxLayout()
        self.prev_btn = QPushButton("上一页")
        self.prev_btn.clicked.connect(lambda: self.goto_page(self.page - 1))
        self.next_btn = QPushButton("下一页")
        self.next_btn.clicked.connect(lambda: self.goto_page(self.page + 1))
        self.page_label = QLabel("")
        self.page_label.setObjectName("Muted")
        pager.addStretch(1)
        pager.addWidget(self.prev_btn)
        pager.addWidget(self.page_label)
        pager.addWidget(self.next_btn)
        pager.addStretch(1)
        ml.addLayout(pager)

        root.addWidget(main, 1)

    # -- 数据 -------------------------------------------------------------- #
    def bootstrap(self) -> None:
        """首次进入：拉库列表，再拉当前库的标签/收藏与第一页内容。"""
        def work():
            return self.session.libraries()

        run_async(work, on_ok=self._fill_libraries, on_err=self._on_error)

    def _fill_libraries(self, data: dict) -> None:
        self.libraries = [l for l in data.get("libraries") or []]
        cur = self.library or data.get("active") or ""
        self.lib_combo.blockSignals(True)
        self.lib_combo.clear()
        online = [l for l in self.libraries if l.get("exists", True)]
        for lib in online:
            self.lib_combo.addItem(lib.get("name") or lib.get("id"), lib.get("id"))
        if cur:
            idx = self.lib_combo.findData(cur)
            if idx >= 0:
                self.lib_combo.setCurrentIndex(idx)
        self.lib_combo.blockSignals(False)
        self.library = self.lib_combo.currentData() or ""
        self.refresh_side_lists()
        self.goto_page(1)

    def refresh_side_lists(self) -> None:
        lib = self.library

        def work():
            return (self.session.tags(lib), self.session.collections(lib))

        run_async(work, on_ok=self._fill_side, on_err=self._on_error)

    def _fill_side(self, data) -> None:
        tags, colls = data
        self.tag_list.clear()
        item = QListWidgetItem("全部标签")
        item.setData(Qt.UserRole, "")
        self.tag_list.addItem(item)
        for t in tags:
            it = QListWidgetItem(f"{t['tag']}  ({t['count']})")
            it.setData(Qt.UserRole, t["tag"])
            self.tag_list.addItem(it)

        self.coll_list.clear()
        it_any = QListWidgetItem("★ 全部收藏")
        it_any.setData(Qt.UserRole, "__any__")
        self.coll_list.addItem(it_any)
        for c in colls:
            it = QListWidgetItem(f"★ {c['name']}  ({c.get('count', 0)})")
            it.setData(Qt.UserRole, str(c["id"]))
            self.coll_list.addItem(it)

    def goto_page(self, page: int) -> None:
        page = max(1, page)
        self._gen += 1
        gen = self._gen
        self.page = page
        lib = self.library

        def work():
            return self.session.files(library=lib, page=page, per=PER_PAGE,
                                      tag=self.tag, kind=self.kind, q=self.q,
                                      sort=self.sort, collection=self.collection)

        def ok(data):
            if gen != self._gen:
                return
            self.items = data.get("items") or []
            self.page = int(data.get("page") or 1)
            self.pages = int(data.get("pages") or 0)
            self.total = int(data.get("total") or 0)
            self.render_grid()

        run_async(work, on_ok=ok, on_err=lambda e: gen == self._gen and self._on_error(e))

    def reload(self) -> None:
        self.goto_page(1)

    # -- 渲染 -------------------------------------------------------------- #
    def render_grid(self) -> None:
        for tile in self._tiles:
            tile.setParent(None)
            tile.deleteLater()
        self._tiles.clear()

        if not self.items:
            self.count_label.setText("没有匹配的文件")
        else:
            self.count_label.setText(
                f"共 {self.total} 项 · 第 {self.page}/{self.pages or 1} 页")

        self.scroll.verticalScrollBar().setValue(0)
        for item in self.items:
            tile = MediaTile(item, self.images)
            tile.activated.connect(lambda it: self.open_item.emit(it, self.items))
            tile.context_requested.connect(self._show_menu)
            self.grid.addWidget(tile)
            self._tiles.append(tile)
        self.grid.invalidate()
        self.grid_host.updateGeometry()
        self._sync_grid_height()

        self.prev_btn.setEnabled(self.page > 1)
        self.next_btn.setEnabled(self.page < self.pages)
        self.page_label.setText(f"{self.page} / {self.pages or 1}")

    # -- 交互 -------------------------------------------------------------- #
    def _set_kind(self, kind: str) -> None:
        self.kind = kind
        for btn, (value, _) in zip(self._kind_btns, KINDS):
            on = value == kind
            btn.setProperty("on", on)
            btn.setChecked(on)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self.reload()

    def _on_library_changed(self, _index: int) -> None:
        self.library = self.lib_combo.currentData() or ""
        self.tag = ""
        self.collection = ""
        self.refresh_side_lists()
        self.reload()

    def _on_tag_clicked(self, item: QListWidgetItem) -> None:
        self.tag = item.data(Qt.UserRole) or ""
        self.reload()

    def _on_coll_clicked(self, item: QListWidgetItem) -> None:
        self.collection = item.data(Qt.UserRole) or ""
        self.reload()

    def _on_sort_changed(self, _index: int) -> None:
        self.sort = self.sort_combo.currentData() or "desc"
        self.reload()

    def clear_filters(self) -> None:
        self.kind = ""
        self.tag = ""
        self.collection = ""
        self.q = ""
        self.search.clear()
        self.tag_list.clearSelection()
        self.coll_list.clearSelection()
        self._set_kind("")

    def _show_menu(self, item: dict, pos) -> None:
        menu = QMenu(self)
        act_open = QAction("沉浸查看", menu)
        act_open.triggered.connect(lambda: self.open_item.emit(item, self.items))
        menu.addAction(act_open)
        act_web = QAction("在网页中打开（管理操作）", menu)
        act_web.triggered.connect(lambda: self.open_in_browser.emit(item))
        menu.addAction(act_web)
        menu.addSeparator()
        info = QAction(f"{elide(item.get('name') or '', 28)} · "
                       f"{fmt_size(item.get('size'))}", menu)
        info.setEnabled(False)
        menu.addAction(info)
        menu.exec(pos)

    # -- 错误 -------------------------------------------------------------- #
    def _on_error(self, exc: Exception) -> None:
        if isinstance(exc, VaultLocked) or getattr(exc, "status", 0) in (401, 423):
            self.locked.emit()
            return
        self.count_label.setText(str(exc) or "加载失败")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # QScrollArea(widgetResizable) 不会按 FlowLayout 的 heightForWidth 给高度，
        # 这里手动把容器撑到内容实际高度，否则超出一屏的卡片会被裁掉、无法滚动
        self._sync_grid_height()

    def _sync_grid_height(self) -> None:
        width = self.scroll.viewport().width() - 8
        if width <= 0:
            return
        height = self.grid.heightForWidth(width)
        if height > 0:
            self.grid_host.setMinimumHeight(height + 8)


def _label(text: str, name: str) -> QLabel:
    lab = QLabel(text)
    lab.setObjectName(name)
    return lab
