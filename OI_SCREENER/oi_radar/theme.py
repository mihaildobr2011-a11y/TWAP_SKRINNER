"""Тёмная тема Qt."""
from PySide6.QtGui import QColor, QPalette

BG = "#0b0e14"
PANEL = "#11161f"
PANEL2 = "#161c27"
LINE = "#222a38"
TEXT = "#e5e9f0"
MUTED = "#8b94a7"
ACCENT = "#50d2c1"
BUY = "#1fd17d"
SELL = "#ff5c6c"
WARN = "#f5b74f"
HOT = "#ff8a3d"

QSS = f"""
* {{ font-family: 'Segoe UI', 'Inter', sans-serif; font-size: 13px; color: {TEXT}; }}
QMainWindow, QWidget#root {{ background: {BG}; }}
QTabWidget::pane {{ border: 0; border-top: 1px solid {LINE}; }}
QTabBar::tab {{ background: transparent; color: {MUTED}; padding: 9px 16px; border: 0; border-bottom: 2px solid transparent; }}
QTabBar::tab:selected {{ color: {TEXT}; border-bottom: 2px solid {ACCENT}; }}
QTabBar::tab:hover {{ color: {TEXT}; }}
QTableView {{ background: {BG}; alternate-background-color: #0e121a; gridline-color: {LINE}; border: 0;
  selection-background-color: #1f2a3a; selection-color: {TEXT}; }}
QHeaderView::section {{ background: {PANEL}; color: {MUTED}; border: 0; border-bottom: 1px solid {LINE};
  padding: 6px 8px; font-weight: 500; }}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{ background: {PANEL2}; border: 1px solid {LINE}; border-radius: 6px;
  padding: 5px 8px; selection-background-color: {ACCENT}; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{ border-color: {ACCENT}; }}
QComboBox QAbstractItemView {{ background: {PANEL}; border: 1px solid {LINE}; selection-background-color: #1f2a3a; }}
QPushButton {{ background: {PANEL2}; border: 1px solid {LINE}; border-radius: 6px; padding: 6px 14px; }}
QPushButton:hover {{ border-color: {ACCENT}; }}
QPushButton:checked {{ background: {ACCENT}; color: #06231f; border-color: {ACCENT}; font-weight: 600; }}
QPushButton#primary {{ background: {ACCENT}; color: #06231f; border: 0; font-weight: 600; }}
QCheckBox {{ color: {MUTED}; spacing: 6px; }}
QCheckBox::indicator {{ width: 15px; height: 15px; border: 1px solid {LINE}; border-radius: 3px; background: {PANEL2}; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QFrame#card {{ background: {PANEL}; border: 1px solid {LINE}; border-radius: 8px; }}
QLabel#cardTitle {{ color: {MUTED}; font-size: 11px; }}
QLabel#cardValue {{ font-size: 17px; font-weight: 650; }}
QLabel#cardSub {{ color: {MUTED}; font-size: 11px; }}
QLabel#muted {{ color: {MUTED}; }}
QGroupBox {{ border: 1px solid {LINE}; border-radius: 8px; margin-top: 14px; padding: 10px; color: {MUTED}; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 4px; }}
QStatusBar {{ background: {PANEL}; color: {MUTED}; border-top: 1px solid {LINE}; }}
QScrollBar:vertical {{ background: {BG}; width: 10px; }}
QScrollBar::handle:vertical {{ background: {LINE}; border-radius: 5px; min-height: 30px; }}
QScrollBar:horizontal {{ background: {BG}; height: 10px; }}
QScrollBar::handle:horizontal {{ background: {LINE}; border-radius: 5px; min-width: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QToolTip {{ background: {PANEL2}; color: {TEXT}; border: 1px solid {LINE}; padding: 6px; }}
QTextBrowser {{ background: {PANEL}; border: 1px solid {LINE}; border-radius: 8px; padding: 8px; }}
"""


def palette() -> QPalette:
    p = QPalette()
    for role, col in ((QPalette.Window, BG), (QPalette.Base, BG), (QPalette.AlternateBase, PANEL),
                      (QPalette.Text, TEXT), (QPalette.WindowText, TEXT), (QPalette.Button, PANEL2),
                      (QPalette.ButtonText, TEXT), (QPalette.Highlight, "#1f2a3a"), (QPalette.ToolTipBase, PANEL2),
                      (QPalette.ToolTipText, TEXT)):
        p.setColor(role, QColor(col))
    return p
