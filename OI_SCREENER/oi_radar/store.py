"""SQLite: поминутная история OI/цены/фандинга, сигналы; настройки — JSON."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading

from .paths import data_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS hist (
  coin TEXT, minute INTEGER, oi REAL, px REAL, funding REAL, vol REAL,
  PRIMARY KEY (coin, minute)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER, coin TEXT, kind TEXT, side TEXT, score REAL, entry REAL, stop REAL, tp REAL,
  expire_ms INTEGER, status TEXT, close_ts INTEGER, close_px REAL, reason TEXT,
  pnl_pct REAL, r_mult REAL, mfe REAL, mae REAL, info TEXT
);
CREATE INDEX IF NOT EXISTS signals_ts ON signals(ts);
"""

DEFAULT_SETTINGS = {
    "poll_sec": 15,
    "include_hip3": True,
    "min_vol": 1_000_000,          # минимальный суточный объём для сигналов
    "sound": True,
    "tray_notify": True,
    "signals": {
        "trend": True, "flush": True, "squeeze": True, "crowded": True,
        "oi_min_pct": 1.5,         # минимальный рост OI за 15 мин, %
        "z_min": 2.5,              # и не меньше N сигм от нормы монеты
        "px_trend_pct": 0.5,       # цена в ту же сторону за 15 мин, %
        "flush_oi_pct": 2.0,       # падение OI за 15 мин для «ликвидаций», %
        "flush_px_pct": 1.5,       # и движение цены, %
        "crowded_funding": 0.0003, # фандинг в час (0.03% ≈ 26% годовых)
        "stop_sigma": 1.5,         # стоп = σ(1ч) × множитель
        "min_stop_pct": 0.8,
        "rr": 2.0,
        "cooldown_min": 60,
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Settings:
    def __init__(self) -> None:
        self.path = os.path.join(data_dir(), "settings.json")
        self.data = copy.deepcopy(DEFAULT_SETTINGS)
        try:
            with open(self.path, encoding="utf-8") as f:
                self.data = _merge(DEFAULT_SETTINGS, json.load(f))
        except Exception:
            pass
        self.save()

    def __getitem__(self, k):
        return self.data[k]

    def update(self, patch: dict) -> None:
        self.data = _merge(self.data, patch)
        self.save()

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)


class Store:
    def __init__(self) -> None:
        self.db = sqlite3.connect(os.path.join(data_dir(), "oi_radar.db"), check_same_thread=False,
                                  isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.db.execute("CREATE TABLE IF NOT EXISTS merged (path TEXT PRIMARY KEY)")
        self.lock = threading.Lock()
        self._merge_legacy()

    def _merge_legacy(self) -> None:
        """Однократно слить историю из старых папок data (до переезда в %LOCALAPPDATA%)."""
        from .paths import legacy_dirs
        for d in legacy_dirs():
            src = os.path.join(d, "oi_radar.db")
            key = os.path.normcase(os.path.abspath(src))
            if self.db.execute("SELECT 1 FROM merged WHERE path=?", (key,)).fetchone():
                continue
            try:
                self.db.execute("ATTACH DATABASE ? AS old", (src,))
                self.db.execute("BEGIN")
                self.db.execute("INSERT OR IGNORE INTO hist SELECT coin, minute, oi, px, funding, vol FROM old.hist")
                self.db.execute("INSERT INTO signals (ts, coin, kind, side, score, entry, stop, tp, expire_ms, status,"
                                " close_ts, close_px, reason, pnl_pct, r_mult, mfe, mae, info) SELECT ts, coin, kind, side,"
                                " score, entry, stop, tp, expire_ms, status, close_ts, close_px, reason, pnl_pct, r_mult,"
                                " mfe, mae, info FROM old.signals WHERE ts NOT IN (SELECT ts FROM signals)")
                self.db.execute("INSERT OR IGNORE INTO merged (path) VALUES (?)", (key,))
                self.db.execute("COMMIT")
            except sqlite3.Error:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            finally:
                try:
                    self.db.execute("DETACH DATABASE old")
                except sqlite3.Error:
                    pass

    def save_minutes(self, rows: list[tuple]) -> None:
        if not rows:
            return
        with self.lock:
            self.db.execute("BEGIN")
            self.db.executemany("INSERT OR REPLACE INTO hist (coin, minute, oi, px, funding, vol) VALUES (?,?,?,?,?,?)",
                                rows)
            self.db.execute("COMMIT")

    def load_since(self, minute: int) -> list[tuple]:
        with self.lock:
            return self.db.execute("SELECT coin, minute, oi, px, funding, vol FROM hist WHERE minute>=? "
                                   "ORDER BY coin, minute", (minute,)).fetchall()

    def coin_history(self, coin: str, since_minute: int) -> list[tuple]:
        with self.lock:
            return self.db.execute("SELECT minute, oi, px, funding FROM hist WHERE coin=? AND minute>=? ORDER BY minute",
                                   (coin, since_minute)).fetchall()

    def prune(self, before_minute: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM hist WHERE minute<?", (before_minute,))

    # --- сигналы
    COLS = ["id", "ts", "coin", "kind", "side", "score", "entry", "stop", "tp", "expire_ms", "status", "close_ts",
            "close_px", "reason", "pnl_pct", "r_mult", "mfe", "mae", "info"]

    def save_signal(self, s: dict) -> int:
        row = {k: s.get(k) for k in self.COLS}
        row["info"] = json.dumps(s.get("info") or {}, ensure_ascii=False)
        with self.lock:
            if row["id"] is None:
                cols = self.COLS[1:]
                cur = self.db.execute(f"INSERT INTO signals ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                      [row[c] for c in cols])
                return cur.lastrowid
            self.db.execute(f"INSERT OR REPLACE INTO signals ({','.join(self.COLS)}) VALUES "
                            f"({','.join('?' * len(self.COLS))})", [row[c] for c in self.COLS])
            return row["id"]

    def signals(self, limit: int = 500, status: str | None = None) -> list[dict]:
        sql = "SELECT * FROM signals"
        args: list = []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self.lock:
            cur = self.db.execute(sql, args)
            names = [d[0] for d in cur.description]
            rows = [dict(zip(names, r)) for r in cur.fetchall()]
        for r in rows:
            try:
                r["info"] = json.loads(r["info"] or "{}")
            except Exception:
                r["info"] = {}
        return rows
