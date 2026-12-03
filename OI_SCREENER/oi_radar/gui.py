"""Окно программы OI Radar (PySide6 + pyqtgraph)."""
from __future__ import annotations

import math
import time

import pyqtgraph as pg
from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout,
                               QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QMainWindow, QMenu, QMessageBox, QPushButton, QSpinBox, QSplitter, QSystemTrayIcon,
                               QTableView, QTableWidget, QTableWidgetItem, QTabWidget, QTextBrowser, QVBoxLayout,
                               QWidget)

from . import APP_NAME, __version__, theme
from .engine import KIND_RU, Engine
from .store import Settings, Store
from .worker import Worker

DISCLAIMER = "Сигналы — инструмент анализа, а не инвестиционная рекомендация. Результат каждого сигнала проверяется рынком."


# ------------------------------------------------------------------ форматирование
def f_usd(v) -> str:
    if v is None:
        return "—"
    a, s = abs(v), "-" if v < 0 else ""
    if a >= 1e9:
        return f"{s}${a / 1e9:.2f}B"
    if a >= 1e6:
        return f"{s}${a / 1e6:.2f}M"
    if a >= 1e3:
        return f"{s}${a / 1e3:.1f}K"
    return f"{s}${a:.0f}"


def f_pct(v, dp: int = 2) -> str:
    if v is None:
        return "—"
    if abs(v) < 0.5 * 10 ** -dp:
        return f"{0:.{dp}f}%"          # без «−0.00%»
    return f"{'+' if v > 0 else ''}{v:.{dp}f}%"


class NumAxis(pg.AxisItem):
    """Подписи оси без «1.954e+06»: 1.95M, 74 500, 0.0012."""

    def tickStrings(self, values, scale, spacing):
        out = []
        for v in values:
            a = abs(v)
            if a >= 1e9:
                dec = max(2, -int(math.floor(math.log10(spacing / 1e9))) if spacing else 2)
                out.append(f"{v / 1e9:.{min(dec, 6)}f}B")
            elif a >= 1e6:
                # точность по шагу сетки: соседние метки не должны совпадать
                dec = max(2, -int(math.floor(math.log10(spacing / 1e6))) if spacing else 2)
                out.append(f"{v / 1e6:.{min(dec, 6)}f}M")
            elif a >= 1e4:
                out.append(f"{v:,.0f}".replace(",", " "))
            elif a >= 1 or a == 0:
                out.append(f"{v:.{max(0, min(4, -int(math.floor(math.log10(spacing))) if spacing else 2))}f}")
            else:
                out.append(f"{v:.6g}")
        return out


def f_px(v) -> str:
    if not v:
        return "—"
    a = abs(v)
    dp = 0 if a >= 10000 else 1 if a >= 1000 else 2 if a >= 100 else 4 if a >= 1 else 6
    return f"{v:,.{dp}f}".replace(",", " ")


def app_icon() -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(pg.mkPen(theme.ACCENT, width=6))
    p.drawEllipse(6, 6, 52, 52)
    p.setBrush(QColor(theme.BUY))
    p.setPen(Qt.NoPen)
    for i, h in enumerate((14, 24, 34)):
        p.drawRect(18 + i * 10, 46 - h, 7, h)
    p.end()
    return QIcon(pm)


GREEN, RED, MUTED, TEXT = QColor(theme.BUY), QColor(theme.SELL), QColor(theme.MUTED), QColor(theme.TEXT)
REGIME_COL = {"long_in": theme.BUY, "short_in": theme.SELL, "short_out": "#7fb2ff", "long_out": theme.WARN,
              "flat": theme.MUTED, "na": "#5d6679"}


# ------------------------------------------------------------------ таблица рынка
class MarketModel(QAbstractTableModel):
    COLS = [
        ("display", "Монета"), ("px", "Цена"), ("chg24", "24ч"), ("oi_usd", "OI, $"),
        ("doi5", "ΔOI 5м"), ("doi15", "ΔOI 15м"), ("z15", "z 15м"), ("doi60", "ΔOI 1ч"), ("doi240", "ΔOI 4ч"),
        ("doi1440", "ΔOI 24ч"), ("dpx15", "Цена 15м"), ("dpx60", "Цена 1ч"), ("regime_ru", "Режим (15м)"),
        ("funding", "Фандинг/ч"), ("apr", "Годовых"), ("oi_vol", "OI/Объём"), ("vol", "Объём 24ч"),
        ("oi_pos24", "OI в сут. диапазоне"),
    ]
    PCT = {"chg24", "doi5", "doi15", "doi60", "doi240", "doi1440", "dpx15", "dpx60"}

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[dict] = []
        self.open_coins: set[str] = set()

    def set_rows(self, rows: list[dict], open_coins: set[str]) -> None:
        self.layoutAboutToBeChanged.emit()
        self.rows = rows
        self.open_coins = open_coins
        self.layoutChanged.emit()

    def rowCount(self, parent=QModelIndex()) -> int:
        return len(self.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(self.COLS)

    def headerData(self, section, orient, role=Qt.DisplayRole):
        if orient == Qt.Horizontal and role == Qt.DisplayRole:
            return self.COLS[section][1]
        if orient == Qt.Horizontal and role == Qt.ToolTipRole:
            tips = {"z15": "Насколько изменение OI за 15 минут необычно для этой монеты (в сигмах)",
                    "oi_vol": "Открытый интерес / суточный объём: высоко — позиции «засиделись»",
                    "oi_pos24": "0% — OI на суточном минимуме, 100% — на максимуме",
                    "regime_ru": "OI↑ цена↑ лонги заходят · OI↑ цена↓ шорты заходят · OI↓ цена↑ шорты закрываются · OI↓ цена↓ лонги закрываются"}
            return tips.get(self.COLS[section][0])
        return None

    def data(self, idx, role=Qt.DisplayRole):
        r = self.rows[idx.row()]
        key = self.COLS[idx.column()][0]
        v = r.get(key)
        if role == Qt.UserRole:
            if key == "regime_ru":
                return r.get("regime")
            if v is None:
                return float("-inf")
            return v.lower() if isinstance(v, str) else v
        if role == Qt.DisplayRole:
            if key == "display":
                return ("● " if r["coin"] in self.open_coins else "") + v
            if key == "px":
                return f_px(v)
            if key in self.PCT:
                return f_pct(v)
            if key in ("oi_usd", "vol"):
                return f_usd(v)
            if key == "z15":
                return "—" if v is None else f"{v:+.1f}σ"
            if key == "funding":
                return "—" if v is None else f"{v * 100:.4f}%"
            if key == "apr":
                return f_pct(v, 0)
            if key == "oi_vol":
                return "—" if v is None else f"{v:.2f}"
            if key == "oi_pos24":
                return "—" if v is None else f"{v:.0f}%"
            return v
        if role == Qt.ForegroundRole:
            if key in self.PCT or key in ("apr", "funding"):
                if v is None:
                    return MUTED
                return GREEN if v > 0 else RED if v < 0 else MUTED
            if key == "z15" and v is not None:
                return QColor(theme.HOT) if abs(v) >= 3 else QColor(theme.WARN) if abs(v) >= 2 else MUTED
            if key == "regime_ru":
                return QColor(REGIME_COL.get(r.get("regime"), theme.MUTED))
            if key == "display" and r["coin"] in self.open_coins:
                return QColor(theme.ACCENT)
        if role == Qt.BackgroundRole and key in ("doi15", "doi60") and v is not None:
            a = min(110, int(abs(v) * 25))
            if a > 8:
                c = QColor(theme.BUY if v > 0 else theme.SELL)
                c.setAlpha(a)
                return QBrush(c)
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignLeft | Qt.AlignVCenter) if key in ("display", "regime_ru") else int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.FontRole and key == "display":
            f = QFont()
            f.setBold(True)
            return f
        return None


class MarketFilter(QSortFilterProxyModel):
    def __init__(self) -> None:
        super().__init__()
        self.q = ""
        self.min_vol = 0.0
        self.kind = "all"
        self.regime = "all"
        self.setSortRole(Qt.UserRole)

    def filterAcceptsRow(self, row, parent) -> bool:
        r = self.sourceModel().rows[row]
        if self.q and self.q not in r["coin"].lower() and self.q not in r["display"].lower():
            return False
        if r["vol"] < self.min_vol:
            return False
        if self.kind == "main" and r["dex"]:
            return False
        if self.kind == "hip3" and not r["dex"]:
            return False
        if self.regime != "all" and r.get("regime") != self.regime:
            return False
        return True


# ------------------------------------------------------------------ загрузка графика в фоне
class ChartLoader(QThread):
    done = Signal(str, int, list, list)

    IV = {60: "1m", 240: "5m", 1440: "15m", 2880: "30m"}

    def __init__(self, coin: str, rng: int) -> None:
        super().__init__()
        self.coin, self.rng = coin, rng

    def run(self) -> None:
        from .hl import HL
        hl = HL()
        end = int(time.time() * 1000)
        start = end - self.rng * 60_000
        candles, funding = [], []
        try:
            for c in hl.candles(self.coin, self.IV.get(self.rng, "15m"), start, end) or []:
                candles.append((c["t"] / 1000 + 30, float(c["c"])))
        except Exception:
            pass
        try:
            for r in hl.funding_history(self.coin, start - 3600_000) or []:
                funding.append((r["time"] / 1000, float(r["fundingRate"])))
        except Exception:
            pass
        self.done.emit(self.coin, self.rng, candles, funding)


# ------------------------------------------------------------------ карточка
class Card(QFrame):
    def __init__(self, title: str) -> None:
        super().__init__()
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(2)
        t = QLabel(title)
        t.setObjectName("cardTitle")
        self.v = QLabel("—")
        self.v.setObjectName("cardValue")
        self.s = QLabel("")
        self.s.setObjectName("cardSub")
        lay.addWidget(t)
        lay.addWidget(self.v)
        lay.addWidget(self.s)

    def set(self, value: str, sub: str = "", color: str | None = None) -> None:
        self.v.setText(value)
        self.v.setStyleSheet(f"color: {color};" if color else "")
        self.s.setText(sub)


# ------------------------------------------------------------------ главное окно
class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.cfg = Settings()
        self.store = Store()
        self.eng = Engine(self.cfg, self.store)
        self.last: dict = {}
        self.setWindowTitle(f"{APP_NAME} — открытый интерес Hyperliquid")
        self.setWindowIcon(app_icon())
        self.resize(1500, 900)
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(12, 10, 12, 0)
        lay.setSpacing(8)

        # верхняя панель
        top = QHBoxLayout()
        title = QLabel(f"<b style='font-size:17px'>{APP_NAME}</b> <span style='color:{theme.MUTED}'>· открытый интерес Hyperliquid</span>")
        top.addWidget(title)
        top.addStretch(1)
        self.q = QLineEdit()
        self.q.setPlaceholderText("Поиск монеты…")
        self.q.setFixedWidth(200)
        self.minvol = QComboBox()
        for label, v in (("объём от $0", 0), ("от $100K", 1e5), ("от $1M", 1e6), ("от $10M", 1e7), ("от $100M", 1e8)):
            self.minvol.addItem(label, v)
        self.minvol.setCurrentIndex(2)
        self.kind = QComboBox()
        for label, v in (("Все рынки", "all"), ("Основные перпы", "main"), ("HIP-3 (акции, индексы)", "hip3")):
            self.kind.addItem(label, v)
        self.regime = QComboBox()
        for label, v in (("Любой режим", "all"), ("Лонги заходят", "long_in"), ("Шорты заходят", "short_in"),
                         ("Шорты закрываются", "short_out"), ("Лонги закрываются", "long_out")):
            self.regime.addItem(label, v)
        for w in (self.q, self.minvol, self.kind, self.regime):
            top.addWidget(w)
        lay.addLayout(top)

        # карточки
        cards = QHBoxLayout()
        self.c_oi = Card("Открытый интерес, всего")
        self.c_d15 = Card("Изменение OI за 15 мин")
        self.c_d1h = Card("Изменение OI за 1 час")
        self.c_reg = Card("Режимы рынков (15 мин)")
        self.c_sig = Card("Сигналы")
        self.c_hist = Card("История")
        for c in (self.c_oi, self.c_d15, self.c_d1h, self.c_reg, self.c_sig, self.c_hist):
            cards.addWidget(c, 1)
        lay.addLayout(cards)

        self.tabs = QTabWidget()
        lay.addWidget(self.tabs, 1)
        self._build_market()
        self._build_signals()
        self._build_chart()
        self._build_settings()
        self._build_help()
        self.tabs.currentChanged.connect(self._on_tab)

        self.statusBar().showMessage("Подключение к Hyperliquid…")
        self.tray = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(app_icon(), self)
            menu = QMenu()
            act = QAction("Открыть", self)
            act.triggered.connect(self.showNormal)
            menu.addAction(act)
            q = QAction("Выход", self)
            q.triggered.connect(QApplication.quit)
            menu.addAction(q)
            self.tray.setContextMenu(menu)
            self.tray.setToolTip(APP_NAME)
            self.tray.activated.connect(lambda r: self.showNormal() if r == QSystemTrayIcon.Trigger else None)
            self.tray.show()

        self.worker = Worker(self.eng)
        self.worker.updated.connect(self.on_update)
        self.worker.status.connect(self.on_status)
        self.worker.start()
        self.ticker = QTimer(self)
        self.ticker.timeout.connect(self._tick)
        self.ticker.start(1000)

    # ------------------------------------------------------------------ вкладка «Рынок»
    def _build_market(self) -> None:
        self.model = MarketModel()
        self.proxy = MarketFilter()
        self.proxy.setSourceModel(self.model)
        tv = QTableView()
        tv.setModel(self.proxy)
        tv.setSortingEnabled(True)
        tv.sortByColumn(3, Qt.DescendingOrder)          # по размеру OI — пока история не накопилась
        tv.setAlternatingRowColors(True)
        tv.setSelectionBehavior(QAbstractItemView.SelectRows)
        tv.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tv.verticalHeader().setVisible(False)
        tv.verticalHeader().setDefaultSectionSize(28)
        tv.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        tv.horizontalHeader().setStretchLastSection(True)
        tv.setShowGrid(False)
        tv.doubleClicked.connect(self._open_chart_from_table)
        self.table = tv
        self.q.textChanged.connect(self._refilter)
        self.minvol.currentIndexChanged.connect(self._refilter)
        self.kind.currentIndexChanged.connect(self._refilter)
        self.regime.currentIndexChanged.connect(self._refilter)
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 6, 0, 0)
        hint = QLabel("Двойной клик по монете — график цены и открытого интереса. ΔOI считается в контрактах (без влияния цены). "
                      "z — насколько изменение необычно для этой монеты.")
        hint.setObjectName("muted")
        self.warm = QLabel("")
        self.warm.hide()
        self.warm.setWordWrap(True)
        self.warm.setStyleSheet(f"background:{theme.PANEL2}; border:1px solid {theme.LINE}; border-radius:6px;"
                                f" padding:7px 10px; color:{theme.TEXT};")
        v.addWidget(self.warm)
        v.addWidget(hint)
        v.addWidget(tv, 1)
        self.tabs.addTab(w, "Рынок")
        self._refilter()

    def _refilter(self) -> None:
        self.proxy.q = self.q.text().strip().lower()
        self.proxy.min_vol = float(self.minvol.currentData())
        self.proxy.kind = self.kind.currentData()
        self.proxy.regime = self.regime.currentData()
        self.proxy.invalidateFilter()

    def _open_chart_from_table(self, idx) -> None:
        r = self.model.rows[self.proxy.mapToSource(idx).row()]
        self.show_chart(r["coin"])

    # ------------------------------------------------------------------ вкладка «Сигналы»
    def _build_signals(self) -> None:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 8, 0, 0)
        row = QHBoxLayout()
        self.s_cards = {}
        for k, t in (("all", "Все сигналы (30 дн.)"),) + tuple(KIND_RU.items()):
            c = Card(t)
            self.s_cards[k] = c
            row.addWidget(c, 1)
        v.addLayout(row)
        self.sig_table = QTableWidget(0, 12)
        self.sig_table.setHorizontalHeaderLabels(["Время", "Монета", "Тип", "Сторона", "Сила", "Вход", "Стоп", "Тейк",
                                                  "Результат", "Лучшее / худшее", "Статус", "Почему"])
        self.sig_table.verticalHeader().setVisible(False)
        self.sig_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.sig_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.sig_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.sig_table.horizontalHeader().setStretchLastSection(True)
        self.sig_table.setShowGrid(False)
        self.sig_table.setAlternatingRowColors(True)
        self.sig_table.cellDoubleClicked.connect(lambda r, c: self.show_chart(self.sig_table.item(r, 1).data(Qt.UserRole)))
        self.sig_empty = QLabel("")
        self.sig_empty.setAlignment(Qt.AlignCenter)
        self.sig_empty.setWordWrap(True)
        self.sig_empty.setStyleSheet(f"color:{theme.MUTED}; font-size:14px; padding:40px;")
        v.addWidget(self.sig_empty, 1)
        v.addWidget(self.sig_table, 1)
        note = QLabel(DISCLAIMER + " Комиссии и проскальзывание не учитываются.")
        note.setObjectName("muted")
        v.addWidget(note)
        self.tabs.addTab(w, "Сигналы")

    def _render_signals(self) -> None:
        st = self.eng.stats(30)
        for k, c in self.s_cards.items():
            a = st.get(k, {"n": 0})
            if not a["n"]:
                c.set("—", "закрытых пока нет")
            else:
                c.set(f"{a['winrate']:.0f}% в плюс", f"{a['n']} шт · {a['avg_r']:+.2f}R в среднем · всего {a['sum_r']:+.1f}R",
                      theme.BUY if a["sum_r"] > 0 else theme.SELL)
        rows = list(self.eng.open.values()) + self.store.signals(300, "closed")
        t = self.sig_table
        hist = self._hist_min()
        if not rows:
            wait = max(0, 16 - hist)
            self.sig_empty.setText(
                "Сигналов пока нет.\n\nПрограмма проверяет все рынки каждые 15 секунд. Сигнал появится, когда открытый интерес "
                "какой-то монеты резко изменится — это бывает несколько раз в день.\n\n"
                + (f"Для сигналов нужно 15 минут истории — осталось примерно {wait} мин." if wait
                   else "История для сигналов уже есть — ждём сильного движения OI.")
                + "\nПри новом сигнале будет звук и уведомление Windows.")
        self.sig_empty.setVisible(not rows)
        t.setVisible(bool(rows))
        t.setRowCount(len(rows))
        for i, s in enumerate(rows):
            info = s.get("info") or {}
            sgn = 1 if s["side"] == "B" else -1
            open_ = s["status"] == "open"
            res = s.get("cur_pct") if open_ else s.get("pnl_pct")
            vals = [
                time.strftime("%d.%m %H:%M", time.localtime(s["ts"] / 1000)), info.get("display", s["coin"]),
                KIND_RU.get(s["kind"], s["kind"]), "ПОКУПКА" if sgn > 0 else "ПРОДАЖА", f"{s['score']:.0f}",
                f_px(s["entry"]), f_px(s["stop"]), f_px(s["tp"]),
                (f_pct(res) + ("" if open_ else f" ({(s.get('r_mult') or 0):+.2f}R)")) if res is not None else "—",
                f"{f_pct(s.get('mfe'))} / {f_pct(s.get('mae'))}",
                "открыт до " + time.strftime("%H:%M", time.localtime(s["expire_ms"] / 1000)) if open_ else (s.get("reason") or ""),
                info.get("why", ""),
            ]
            for j, val in enumerate(vals):
                it = QTableWidgetItem(str(val))
                if j == 1:
                    it.setData(Qt.UserRole, s["coin"])
                    f = QFont()
                    f.setBold(True)
                    it.setFont(f)
                if j == 3:
                    it.setForeground(GREEN if sgn > 0 else RED)
                if j == 8 and res is not None:
                    it.setForeground(GREEN if res > 0 else RED if res < 0 else MUTED)
                if j == 10 and open_:
                    it.setForeground(QColor(theme.ACCENT))
                if j == 11:
                    it.setToolTip(str(val))
                t.setItem(i, j, it)

    # ------------------------------------------------------------------ вкладка «График»
    def _build_chart(self) -> None:
        pg.setConfigOptions(antialias=True, background=theme.BG, foreground=theme.MUTED)
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 8, 0, 0)
        bar = QHBoxLayout()
        self.ch_coin = QComboBox()
        self.ch_coin.setEditable(True)
        self.ch_coin.setMinimumWidth(180)
        self.ch_coin.activated.connect(lambda _: self._draw_chart())
        bar.addWidget(QLabel("Монета:"))
        bar.addWidget(self.ch_coin)
        self.ch_range = 240
        self.rng_btns = []
        for label, m in (("1 час", 60), ("4 часа", 240), ("24 часа", 1440), ("48 часов", 2880)):
            b = QPushButton(label)
            b.setCheckable(True)
            b.setChecked(m == self.ch_range)
            b.clicked.connect(lambda _, mm=m, bb=b: self._set_range(mm, bb))
            self.rng_btns.append(b)
            bar.addWidget(b)
        bar.addStretch(1)
        self.ch_info = QLabel("")
        self.ch_info.setObjectName("muted")
        bar.addWidget(self.ch_info)
        v.addLayout(bar)
        axis = lambda: pg.DateAxisItem(orientation="bottom")  # noqa: E731
        self.glw = pg.GraphicsLayoutWidget()
        self.p_px = self.glw.addPlot(row=0, col=0, axisItems={"bottom": axis(), "left": NumAxis("left")})
        self.p_oi = self.glw.addPlot(row=1, col=0, axisItems={"bottom": axis(), "left": NumAxis("left")})
        self.p_f = self.glw.addPlot(row=2, col=0, axisItems={"bottom": axis(), "left": NumAxis("left")})
        for p, name in ((self.p_px, "Цена"), (self.p_oi, "OI, контракты"), (self.p_f, "Фандинг %/ч")):
            p.showGrid(x=True, y=True, alpha=0.12)
            p.setLabel("left", name)
            p.getAxis("left").setWidth(78)
            p.getAxis("left").enableAutoSIPrefix(False)
        self.p_oi.setXLink(self.p_px)
        self.p_f.setXLink(self.p_px)
        self.glw.ci.layout.setRowStretchFactor(0, 3)
        self.glw.ci.layout.setRowStretchFactor(1, 2)
        self.glw.ci.layout.setRowStretchFactor(2, 1)
        self.ln_px = self.p_px.plot(pen=pg.mkPen(theme.TEXT, width=1.6))
        self.ln_oi = self.p_oi.plot(pen=pg.mkPen(theme.ACCENT, width=1.6), fillLevel=0,
                                   brush=pg.mkBrush(80, 210, 193, 40))
        self.ln_f = pg.BarGraphItem(x=[], height=[], width=50, brush=theme.WARN)
        self.p_f.addItem(self.ln_f)
        self.sig_marks = pg.ScatterPlotItem()
        self.p_px.addItem(self.sig_marks)
        self.oi_note = pg.TextItem("", color=theme.MUTED, anchor=(0, 0.5))
        self.p_oi.addItem(self.oi_note, ignoreBounds=True)
        self._chart_cache: dict = {}
        self._chart_loader = None
        self._chart_pending = False
        v.addWidget(self.glw, 1)
        self.tabs.addTab(w, "График")

    def _set_range(self, m: int, btn) -> None:
        self.ch_range = m
        for b in self.rng_btns:
            b.setChecked(b is btn)
        self._draw_chart()

    def show_chart(self, coin: str) -> None:
        i = self.ch_coin.findData(coin)
        if i < 0:
            disp = next((r["display"] for r in self.model.rows if r["coin"] == coin), coin)
            self.ch_coin.addItem(disp, coin)
            i = self.ch_coin.count() - 1
        self.ch_coin.setCurrentIndex(i)
        self.tabs.setCurrentIndex(2)
        self._draw_chart()

    def _draw_chart(self, force: bool = False) -> None:
        """Цена и фандинг — сразу с биржи (свечи, история фандинга); OI — из накопленной истории."""
        coin = self.ch_coin.currentData() or self.ch_coin.currentText()
        if not coin:
            return
        key = (coin, self.ch_range)
        hit = self._chart_cache.get(key)
        if hit and time.time() - hit[0] < 30 and not force:
            self._render_chart(coin, hit[1], hit[2])
            return
        if self._chart_loader is not None and self._chart_loader.isRunning():
            self._chart_pending = True
            return
        self.ch_info.setText("Загружаю цену и фандинг с Hyperliquid…")
        self._chart_loader = ChartLoader(coin, self.ch_range)
        self._chart_loader.done.connect(self._on_chart_data)
        self._chart_loader.start()

    def _on_chart_data(self, coin: str, rng: int, candles: list, funding: list) -> None:
        self._chart_cache[(coin, rng)] = (time.time(), candles, funding)
        if self._chart_pending:
            self._chart_pending = False
            self._draw_chart()
            return
        if coin == (self.ch_coin.currentData() or self.ch_coin.currentText()) and rng == self.ch_range:
            self._render_chart(coin, candles, funding)

    def _render_chart(self, coin: str, candles: list, funding: list) -> None:
        now = time.time()
        x0 = now - self.ch_range * 60
        # цена
        if candles:
            cx = [c[0] for c in candles]
            self.ln_px.setData(cx, [c[1] for c in candles])
        else:
            self.ln_px.setData([], [])
        # OI — только то, что программа успела накопить
        m, oi, px, f = self.eng.coin_history(coin, self.ch_range)
        if len(m) >= 2:
            self.ln_oi.setData([mm * 60 for mm in m], oi)
            lo, hi = min(oi), max(oi)
            pad = max((hi - lo) * 0.15, hi * 0.0005)
            self.p_oi.setYRange(lo - pad, hi + pad)
            self.oi_note.setText("")
        else:
            self.ln_oi.setData([], [])
            self.p_oi.setYRange(0, 1)
            self.oi_note.setText("Открытый интерес копится с момента запуска программы — линия появится через минуту-две")
        self.oi_note.setPos(x0 + self.ch_range * 60 * 0.02, 0.5 if len(m) < 2 else lo + pad)
        # фандинг (часовые выплаты)
        if funding:
            fx = [t for t, _ in funding]
            fy = [v * 100 for _, v in funding]
            self.ln_f.setOpts(x=fx, height=fy, width=3600 * 0.7,
                              brushes=[pg.mkBrush(theme.BUY if v >= 0 else theme.SELL) for v in fy])
        else:
            self.ln_f.setOpts(x=[], height=[])
        spots = []
        for s in list(self.eng.open.values()) + self.store.signals(300, "closed"):
            if s["coin"] == coin and s["ts"] / 1000 >= x0:
                spots.append({"pos": (s["ts"] / 1000, s["entry"]), "size": 13,
                              "symbol": "t1" if s["side"] == "B" else "t",
                              "brush": theme.BUY if s["side"] == "B" else theme.SELL})
        self.sig_marks.setData(spots)
        self.p_px.setXRange(x0, now, padding=0.01)
        self.p_px.enableAutoRange(axis="y")
        self.p_f.enableAutoRange(axis="y")
        parts = []
        if candles:
            parts.append(f"цена за период {(candles[-1][1] / candles[0][1] - 1) * 100:+.2f}%")
        if len(m) >= 2 and oi[0]:
            parts.append(f"OI {(oi[-1] / oi[0] - 1) * 100:+.2f}% (накоплено {len(m)} мин)")
        if funding:
            parts.append(f"фандинг сейчас {funding[-1][1] * 100:.4f}%/ч")
        self.ch_info.setText(" · ".join(parts) or "Нет данных")

    # ------------------------------------------------------------------ вкладка «Настройки»
    def _build_settings(self) -> None:
        w = QWidget()
        outer = QHBoxLayout(w)
        g1 = QGroupBox("Сбор данных и уведомления")
        f1 = QFormLayout(g1)
        self.set_poll = QSpinBox()
        self.set_poll.setRange(5, 120)
        self.set_poll.setSuffix(" с")
        self.set_hip3 = QCheckBox("Следить за HIP-3 рынками (акции, индексы, сырьё)")
        self.set_minvol = QDoubleSpinBox()
        self.set_minvol.setRange(0, 1e10)
        self.set_minvol.setDecimals(0)
        self.set_minvol.setSingleStep(100000)
        self.set_minvol.setPrefix("$ ")
        self.set_sound = QCheckBox("Звук при новом сигнале")
        self.set_tray = QCheckBox("Всплывающее уведомление Windows")
        f1.addRow("Опрос биржи каждые", self.set_poll)
        f1.addRow("", self.set_hip3)
        f1.addRow("Сигналы только при объёме от", self.set_minvol)
        f1.addRow("", self.set_sound)
        f1.addRow("", self.set_tray)
        g2 = QGroupBox("Правила сигналов")
        f2 = QFormLayout(g2)
        self.sg = {}
        for key, label, lo, hi, step, dec in (
                ("oi_min_pct", "Тренд: рост OI за 15 мин от, %", 0.1, 50, 0.1, 2),
                ("z_min", "…и не меньше, σ от нормы монеты", 0, 10, 0.1, 1),
                ("px_trend_pct", "Тренд: движение цены за 15 мин от, %", 0, 20, 0.1, 2),
                ("flush_oi_pct", "Ликвидации/сквиз: падение OI за 15 мин от, %", 0.1, 50, 0.1, 2),
                ("flush_px_pct", "…и движение цены от, %", 0.1, 50, 0.1, 2),
                ("crowded_funding", "Перегрев: фандинг в час от", 0.00001, 0.01, 0.00005, 5),
                ("stop_sigma", "Стоп = часовая волатильность ×", 0.1, 10, 0.1, 1),
                ("min_stop_pct", "Минимальный стоп, %", 0.1, 20, 0.1, 1),
                ("rr", "Тейк = стоп × (RR)", 0.5, 10, 0.1, 1),
                ("cooldown_min", "Пауза по монете после сигнала, мин", 1, 1440, 5, 0)):
            sp = QDoubleSpinBox()
            sp.setRange(lo, hi)
            sp.setSingleStep(step)
            sp.setDecimals(dec)
            self.sg[key] = sp
            f2.addRow(label, sp)
        self.sg_kind = {}
        for k, t in KIND_RU.items():
            cb = QCheckBox(f"Сигналы «{t}»")
            self.sg_kind[k] = cb
            f2.addRow("", cb)
        btns = QHBoxLayout()
        save = QPushButton("Сохранить")
        save.setObjectName("primary")
        save.clicked.connect(self._save_settings)
        reset = QPushButton("По умолчанию")
        reset.clicked.connect(self._reset_settings)
        btns.addWidget(reset)
        btns.addWidget(save)
        left = QVBoxLayout()
        left.addWidget(g1)
        left.addStretch(1)
        left.addLayout(btns)
        outer.addLayout(left, 1)
        outer.addWidget(g2, 1)
        self.tabs.addTab(w, "Настройки")
        self._load_settings()

    def _load_settings(self) -> None:
        c = self.cfg.data
        self.set_poll.setValue(int(c["poll_sec"]))
        self.set_hip3.setChecked(bool(c["include_hip3"]))
        self.set_minvol.setValue(float(c["min_vol"]))
        self.set_sound.setChecked(bool(c["sound"]))
        self.set_tray.setChecked(bool(c["tray_notify"]))
        for k, sp in self.sg.items():
            sp.setValue(float(c["signals"][k]))
        for k, cb in self.sg_kind.items():
            cb.setChecked(bool(c["signals"].get(k, True)))

    def _save_settings(self) -> None:
        self.cfg.update({"poll_sec": self.set_poll.value(), "include_hip3": self.set_hip3.isChecked(),
                         "min_vol": self.set_minvol.value(), "sound": self.set_sound.isChecked(),
                         "tray_notify": self.set_tray.isChecked(),
                         "signals": {**{k: sp.value() for k, sp in self.sg.items()},
                                     **{k: cb.isChecked() for k, cb in self.sg_kind.items()}}})
        self.statusBar().showMessage("Настройки сохранены", 4000)

    def _reset_settings(self) -> None:
        from .store import DEFAULT_SETTINGS
        self.cfg.data = {**DEFAULT_SETTINGS}
        self.cfg.save()
        self._load_settings()
        self.statusBar().showMessage("Настройки сброшены", 4000)

    # ------------------------------------------------------------------ вкладка «Как читать»
    def _build_help(self) -> None:
        tb = QTextBrowser()
        tb.setOpenExternalLinks(True)
        tb.setHtml(f"""
<h2>Как читать открытый интерес</h2>
<p><b>Открытый интерес (OI)</b> — сколько контрактов сейчас открыто. Растёт, когда открываются новые позиции,
падает, когда их закрывают или ликвидируют. Цена показывает направление, OI — есть ли за движением новые деньги.</p>
<table cellpadding="6">
<tr><td style="color:{theme.BUY}"><b>OI ↑ цена ↑</b></td><td>открываются лонги — рост подкреплён новыми деньгами</td></tr>
<tr><td style="color:{theme.SELL}"><b>OI ↑ цена ↓</b></td><td>открываются шорты — падение подкреплено новыми деньгами</td></tr>
<tr><td style="color:#7fb2ff"><b>OI ↓ цена ↑</b></td><td>закрываются шорты (шорт-сквиз) — рост на закрытиях, а не на новых покупках</td></tr>
<tr><td style="color:{theme.WARN}"><b>OI ↓ цена ↓</b></td><td>закрываются лонги (ликвидации) — падение на закрытиях</td></tr>
</table>
<h3>Сигналы</h3>
<ul>
<li><b>Тренд по OI</b> — OI за 15 минут вырос заметно сильнее обычного для монеты (порог в % и в σ), цена двигается
в ту же сторону. Сигнал в сторону цены. Слабее, если фандинг уже перегрет в эту же сторону.</li>
<li><b>Ликвидации лонгов</b> — OI резко упал вместе с обвалом цены: каскад ликвидаций. Часто дальше следует отскок — сигнал ПОКУПКА.</li>
<li><b>Шорт-сквиз</b> — OI резко упал при рывке цены вверх: шорты выбиты, топлива для роста меньше — сигнал ПРОДАЖА на откат.</li>
<li><b>Перегрев</b> — OI на суточном максимуме, фандинг высокий, а цена стоит: толпа в одну сторону. Сигнал против толпы.</li>
</ul>
<p>У каждого сигнала есть вход (текущая цена), стоп (по часовой волатильности монеты), тейк (стоп × RR) и срок.
Программа сама закрывает сигнал по стопу, тейку или времени и ведёт статистику во вкладке «Сигналы».</p>
<h3>Важно</h3>
<p>Hyperliquid не отдаёт историю OI, поэтому программа копит её сама: окна 5 и 15 минут заработают через несколько минут,
1 час — через час, 24 часа — через сутки работы. История сохраняется между запусками в папке <code>data</code>.</p>
<p><i>{DISCLAIMER}</i></p>
<p style="color:{theme.MUTED}">{APP_NAME} {__version__} · данные: публичный API Hyperliquid</p>
""")
        self.tabs.addTab(tb, "Как читать")

    # ------------------------------------------------------------------ обновления
    def on_status(self, text: str, ok: bool) -> None:
        self.statusBar().showMessage(text)
        self.statusBar().setStyleSheet("" if ok else f"color: {theme.SELL};")

    def on_update(self, res: dict) -> None:
        self.last = res
        rows = res["rows"]
        self.model.set_rows(rows, set(self.eng.open))
        first = self.ch_coin.count() == 0
        have = {self.ch_coin.itemData(i) for i in range(self.ch_coin.count())}
        for r in sorted(rows, key=lambda r: -r["vol"]):
            if r["coin"] not in have:                  # HIP-3 рынки приходят со второго цикла
                self.ch_coin.addItem(r["display"], r["coin"])
        if first:
            i = self.ch_coin.findData("BTC")
            if i >= 0:
                self.ch_coin.setCurrentIndex(i)
        t = res["totals"]
        self.c_oi.set(f_usd(t["oi_usd"]), f"{t['markets']} рынков")
        self.c_d15.set(f_usd(t["d15"]) if t["with_hist"] else "—", "в долларах, все рынки" if t["with_hist"] else "копим историю…",
                       theme.BUY if t["d15"] > 0 else theme.SELL if t["d15"] < 0 else None)
        self.c_d1h.set(f_usd(t["d1h"]) if any(r.get("doi60") is not None for r in rows) else "—",
                       "в долларах, все рынки", theme.BUY if t["d1h"] > 0 else theme.SELL if t["d1h"] < 0 else None)
        rg = t["regimes"]
        self.c_reg.set(f"▲{rg['long_in']}  ▼{rg['short_in']}",
                       f"лонги/шорты заходят · закрываются ш {rg['short_out']} / л {rg['long_out']}")
        st = self.eng.stats(30)["all"]
        self.c_sig.set(f"{len(self.eng.open)} открыто",
                       f"закрыто {st['n']}" + (f" · {st['winrate']:.0f}% в плюс · {st['sum_r']:+.1f}R" if st["n"] else ""))
        hist = self._hist_min()
        self.c_hist.set(f"{hist // 60} ч {hist % 60} мин" if hist >= 60 else f"{hist} мин",
                        "24ч-окна готовы" if hist >= 1440 else "окна заполняются по мере работы")
        self._render_warm(hist)
        if res["new"] or res["closed"] or self.tabs.currentIndex() == 1:
            self._render_signals()
        for s in res["new"]:
            self._notify(s)
        if self.tabs.currentIndex() == 2:
            self._draw_chart()

    def _on_tab(self, i: int) -> None:
        if i == 1:
            self._render_signals()
        elif i == 2:
            self._draw_chart()

    def _hist_min(self) -> int:
        """Сколько минут истории накоплено (по самой длинной ряду, у ликвидных монет)."""
        rows = (self.last or {}).get("rows") or []
        vals = sorted((r.get("hist_min") or 0 for r in rows if r["vol"] >= 1e6), reverse=True)
        return vals[len(vals) // 2] if vals else 0

    def _render_warm(self, hist: int) -> None:
        if hist >= 1440:
            self.warm.hide()
            return
        parts = []
        for w, name in ((5, "5 мин"), (15, "15 мин"), (60, "1 час"), (240, "4 часа"), (1440, "24 часа")):
            left = w - hist
            if left <= 0:
                parts.append(f"<span style='color:{theme.BUY}'>✓ {name}</span>")
            elif left < 60:
                parts.append(f"{name} — через {left} мин")
            else:
                parts.append(f"{name} — через {left // 60} ч {left % 60} мин")
        self.warm.setText("<b>Накопление истории открытого интереса.</b> Hyperliquid не хранит историю OI, "
                          "поэтому программа собирает её сама и помнит между запусками. Готовность окон: "
                          + " &nbsp;·&nbsp; ".join(parts))
        self.warm.show()

    def _notify(self, s: dict) -> None:
        info = s.get("info") or {}
        title = f"{'ПОКУПКА' if s['side'] == 'B' else 'ПРОДАЖА'} {info.get('display', s['coin'])} · {KIND_RU.get(s['kind'])}"
        body = f"Сила {s['score']:.0f} · вход {f_px(s['entry'])} · стоп {f_px(s['stop'])} · тейк {f_px(s['tp'])}\n{info.get('why', '')}"
        if self.cfg["tray_notify"] and self.tray:
            self.tray.showMessage(title, body, app_icon(), 10000)
        if self.cfg["sound"]:
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except Exception:
                QApplication.beep()

    def _tick(self) -> None:
        ts = self.last.get("ts")
        if ts and time.time() - ts > self.cfg["poll_sec"] * 4:
            self.statusBar().setStyleSheet(f"color: {theme.WARN};")

    def closeEvent(self, e) -> None:
        try:
            from PySide6.QtCore import QSettings
            QSettings("OI Radar", "OI Radar").setValue("geometry", self.saveGeometry())
        except Exception:
            pass
        self.worker.stop()
        self.worker.wait(5000)
        if self.tray:
            self.tray.hide()
        e.accept()


def _place_window(w: "MainWindow", app: QApplication) -> None:
    """Открыть окно там, где его закрыли в прошлый раз; OI_RADAR_SCREEN=N — на мониторе N (0, 1, …)."""
    from PySide6.QtCore import QSettings
    import os
    st = QSettings("OI Radar", "OI Radar")
    screens = app.screens()
    want = os.environ.get("OI_RADAR_SCREEN")
    if want is not None and want.isdigit() and int(want) < len(screens):
        g = screens[int(want)].availableGeometry()
        w.setGeometry(g.x() + 40, g.y() + 40, min(1500, g.width() - 80), min(900, g.height() - 80))
        return
    geo = st.value("geometry")
    if geo is not None:
        w.restoreGeometry(geo)
    w._qsettings = st


def run() -> int:
    import logging
    import os
    import sys

    from .paths import data_dir
    logging.basicConfig(filename=os.path.join(data_dir(), "oi_radar.log"), level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s", encoding="utf-8")
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    app.setPalette(theme.palette())
    app.setStyleSheet(theme.QSS)
    app.setWindowIcon(app_icon())
    try:
        w = MainWindow()
    except Exception as e:  # понятная ошибка вместо молчаливого падения .exe
        QMessageBox.critical(None, APP_NAME, f"Не удалось запустить программу:\n{e}")
        raise
    _place_window(w, app)
    w.show()
    snap = os.environ.get("OI_RADAR_SNAPSHOT")   # самопроверка: скриншот окна и выход
    if snap:
        after = int(os.environ.get("OI_RADAR_SNAPSHOT_SEC", "40"))
        tab = int(os.environ.get("OI_RADAR_SNAPSHOT_TAB", "0"))

        def _grab():
            w.tabs.setCurrentIndex(tab)
            if tab == 2:
                w.show_chart(os.environ.get("OI_RADAR_SNAPSHOT_COIN", "BTC"))
            QTimer.singleShot(1500, lambda: (w.grab().save(snap), app.quit()))

        QTimer.singleShot(after * 1000, _grab)
    return app.exec()
