"""深色主题 QSS：贴近 web/app.css 的配色（--bg #0e1116 / --accent #4f8cff）。"""

QSS = """
* { font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; }
QWidget { background: #0e1116; color: #dfe6f2; font-size: 13px; }
QMainWindow, QDialog { background: #0e1116; }

QFrame#TopBar { background: #161b23; border-bottom: 1px solid #2a3341; }
QFrame#SideBar { background: #121820; border-right: 1px solid #2a3341; }

QLabel#Title { font-size: 15px; font-weight: 600; letter-spacing: .5px; }
QLabel#Muted { color: #8b97a8; }
QLabel#Hint { color: #8b97a8; font-size: 12px; }

QPushButton {
  background: #1d2430; border: 1px solid #2a3341; border-radius: 6px;
  padding: 6px 12px; color: #dfe6f2;
}
QPushButton:hover { border-color: #3a4658; background: #222b39; }
QPushButton:pressed { background: #18202b; }
QPushButton:disabled { color: #5c6675; border-color: #232a36; }
QPushButton#Primary {
  background: linear-gradient(135deg, #4f8cff, #7c5cff);
  border: none; font-weight: 600; color: #fff;
}
QPushButton#Primary:hover { background: #5b95ff; }
QPushButton#Ghost { background: transparent; border: 1px solid #2a3341; }
QPushButton#Seg[on="true"] {
  background: #2a3b5c; border-color: #4f8cff; color: #cfe0ff;
}

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QDateEdit {
  background: #0f141b; border: 1px solid #2a3341; border-radius: 6px;
  padding: 5px 8px; selection-background-color: #4f8cff;
}
QLineEdit:focus, QComboBox:focus, QDateEdit:focus { border-color: #4f8cff; }
QComboBox::drop-down { border: none; width: 18px; }
QComboBox QAbstractItemView {
  background: #161b23; border: 1px solid #2a3341;
  selection-background-color: #2a3b5c;
}

QListWidget { background: transparent; border: none; outline: none; }
QListWidget::item { padding: 5px 8px; border-radius: 5px; }
QListWidget::item:hover { background: #1b222d; }
QListWidget::item:selected { background: #2a3b5c; color: #cfe0ff; }

QScrollArea { border: none; background: #0e1116; }
QScrollBar:vertical { background: #0e1116; width: 10px; margin: 0; }
QScrollBar::handle:vertical { background: #2a3341; border-radius: 5px; min-height: 28px; }
QScrollBar::handle:vertical:hover { background: #3a4658; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QScrollBar:horizontal { background: #0e1116; height: 10px; }
QScrollBar::handle:horizontal { background: #2a3341; border-radius: 5px; min-width: 28px; }

QLabel#TileName { color: #dfe6f2; font-size: 12px; }
QLabel#TileMeta { color: #8b97a8; font-size: 11px; }
QFrame#Tile { background: #161b23; border: 1px solid #222a36; border-radius: 8px; }
QFrame#Tile:hover { border-color: #4f8cff; }

QSlider::groove:horizontal { height: 4px; background: #2a3341; border-radius: 2px; }
QSlider::handle:horizontal {
  width: 12px; height: 12px; margin: -5px 0; border-radius: 6px; background: #4f8cff;
}
QSlider::sub-page:horizontal { background: #4f8cff; border-radius: 2px; }

QFrame#OverlayBar { background: rgba(16, 20, 27, 0.88); border: 1px solid #2a3341; border-radius: 10px; }
QGraphicsView#PhotoView { background: #080a0e; border: none; }
QFrame#VideoHost { background: #000; border: none; }
QToolTip { background: #1d2430; color: #dfe6f2; border: 1px solid #2a3341; padding: 4px; }
"""


def apply_theme(app) -> None:
    app.setStyleSheet(QSS)
