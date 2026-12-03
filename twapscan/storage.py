"""SQLite-хранилище: TWAP, их исполнения (по минутам), алерты, метки/вотчлист."""
from __future__ import annotations

import json
import os
import sqlite3
import threading

from .config import DATA_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS twaps (
  id INTEGER PRIMARY KEY,
  user TEXT, coin TEXT, side TEXT,
  sz REAL, minutes INTEGER, start_ms INTEGER,
  reduce_only INTEGER, randomize INTEGER, stop_px REAL,
  status TEXT, executed_sz REAL, executed_ntl REAL, est INTEGER,
  first_px REAL, end_ms INTEGER, px_end REAL,
  px_1h REAL, px_4h REAL, px_24h REAL,
  intent TEXT, extra TEXT, updated_ms INTEGER
);
CREATE INDEX IF NOT EXISTS twaps_user ON twaps(user);
CREATE INDEX IF NOT EXISTS twaps_coin ON twaps(coin, start_ms);
CREATE INDEX IF NOT EXISTS twaps_status ON twaps(status);
CREATE TABLE IF NOT EXISTS fills (
  twap_id INTEGER, minute INTEGER, sz REAL, ntl REAL,
  PRIMARY KEY (twap_id, minute)
);
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER, kind TEXT, level TEXT, coin TEXT, side TEXT, user TEXT,
  title TEXT, text TEXT, data TEXT
);
CREATE INDEX IF NOT EXISTS alerts_ts ON alerts(ts);
CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER, base TEXT, coin TEXT, side TEXT, score REAL, stars INTEGER,
  entry REAL, stop REAL, tp REAL, expire_ms INTEGER,
  status TEXT, close_ts INTEGER, close_px REAL, reason TEXT,
  pnl_pct REAL, r_mult REAL, mfe_pct REAL, mae_pct REAL, data TEXT
);
CREATE INDEX IF NOT EXISTS signals_ts ON signals(ts);
CREATE TABLE IF NOT EXISTS tg_chats (
  chat_id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT, mode TEXT, owner INTEGER DEFAULT 0, added_ms INTEGER
);
CREATE TABLE IF NOT EXISTS labels (
  user TEXT PRIMARY KEY, label TEXT, watch INTEGER DEFAULT 0, note TEXT
);
"""

COLS = ["id", "user", "coin", "side", "sz", "minutes", "start_ms", "reduce_only", "randomize", "stop_px",
        "status", "executed_sz", "executed_ntl", "est", "first_px", "end_ms", "px_end", "px_1h", "px_4h",
        "px_24h", "intent", "extra", "updated_ms"]


class Storage:
    def __init__(self, path: str | None = None) -> None:
        path = path or os.path.join(DATA_DIR, "twapscan.db")
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    # --- twaps
    def upsert_twaps(self, rows: list[dict]) -> None:
        if not rows:
            return
        q = f"INSERT OR REPLACE INTO twaps ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})"
        with self.lock:
            self.db.execute("BEGIN")
            self.db.executemany(q, [[r.get(c) for c in COLS] for r in rows])
            self.db.execute("COMMIT")

    def upsert_fills(self, rows: list[tuple]) -> None:
        if not rows:
            return
        with self.lock:
            self.db.execute("BEGIN")
            self.db.executemany("INSERT OR REPLACE INTO fills (twap_id, minute, sz, ntl) VALUES (?,?,?,?)", rows)
            self.db.execute("COMMIT")

    def load_fills(self, twap_id: int) -> list[tuple]:
        with self.lock:
            return self.db.execute("SELECT minute, sz, ntl FROM fills WHERE twap_id=? ORDER BY minute",
                                   (twap_id,)).fetchall()

    def _rows(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            cur = self.db.execute(sql, args)
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    def load_active(self) -> list[dict]:
        return self._rows("SELECT * FROM twaps WHERE status='active'")

    def load_finished_since(self, ms: int) -> list[dict]:
        return self._rows("SELECT * FROM twaps WHERE status!='active' AND end_ms>=? ORDER BY end_ms", (ms,))

    def history(self, coin: str | None = None, user: str | None = None, since_ms: int = 0,
                min_usd: float = 0, limit: int = 500) -> list[dict]:
        sql = "SELECT * FROM twaps WHERE start_ms>=?"
        args: list = [since_ms]
        if coin:
            sql += " AND coin=?"
            args.append(coin)
        if user:
            sql += " AND user=?"
            args.append(user.lower())
        if min_usd:
            sql += " AND (CASE WHEN executed_ntl>0 AND executed_sz>0 THEN sz*executed_ntl/executed_sz ELSE sz*COALESCE(first_px,0) END)>=?"
            args.append(min_usd)
        sql += " ORDER BY start_ms DESC LIMIT ?"
        args.append(limit)
        return self._rows(sql, args)

    def outcome_stats(self, since_ms: int, user: str | None = None) -> list[dict]:
        sql = ("SELECT side, COUNT(*) n, AVG((px_1h/px_end-1)*100) r1, AVG((px_4h/px_end-1)*100) r4, "
               "AVG((px_24h/px_end-1)*100) r24, SUM(executed_ntl) ntl FROM twaps "
               "WHERE status!='active' AND px_end>0 AND end_ms>=? AND executed_ntl>=?")
        args: list = [since_ms, 50_000]
        if user:
            sql += " AND user=?"
            args.append(user)
        sql += " GROUP BY side"
        return self._rows(sql, args)

    # --- alerts
    def add_alert(self, a: dict) -> int:
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO alerts (ts, kind, level, coin, side, user, title, text, data) VALUES (?,?,?,?,?,?,?,?,?)",
                (a["ts"], a["kind"], a["level"], a.get("coin"), a.get("side"), a.get("user"), a["title"],
                 a.get("text", ""), json.dumps(a.get("data") or {}, ensure_ascii=False)))
            return cur.lastrowid

    def alerts(self, limit: int = 300) -> list[dict]:
        rows = self._rows("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            try:
                r["data"] = json.loads(r["data"] or "{}")
            except Exception:
                r["data"] = {}
        return rows

    # --- labels
    def labels(self) -> dict[str, dict]:
        return {r["user"]: r for r in self._rows("SELECT * FROM labels")}

    def set_label(self, user: str, label: str | None, watch: bool | None, note: str | None = None) -> dict:
        user = user.lower()
        cur = self.labels().get(user, {"user": user, "label": "", "watch": 0, "note": ""})
        if label is not None:
            cur["label"] = label
        if watch is not None:
            cur["watch"] = 1 if watch else 0
        if note is not None:
            cur["note"] = note
        with self.lock:
            if not cur["label"] and not cur["watch"] and not cur.get("note"):
                self.db.execute("DELETE FROM labels WHERE user=?", (user,))
            else:
                self.db.execute("INSERT OR REPLACE INTO labels (user, label, watch, note) VALUES (?,?,?,?)",
                                (user, cur["label"], cur["watch"], cur.get("note") or ""))
        return cur

    # --- signals
    SIG_COLS = ["id", "ts", "base", "coin", "side", "score", "stars", "entry", "stop", "tp", "expire_ms", "status",
                "close_ts", "close_px", "reason", "pnl_pct", "r_mult", "mfe_pct", "mae_pct", "data"]

    def save_signal(self, s: dict) -> int:
        row = {k: s.get(k) for k in self.SIG_COLS}
        row["data"] = json.dumps(s.get("data") or {}, ensure_ascii=False)
        with self.lock:
            if row["id"] is None:
                cols = [c for c in self.SIG_COLS if c != "id"]
                cur = self.db.execute(f"INSERT INTO signals ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                      [row[c] for c in cols])
                return cur.lastrowid
            self.db.execute(f"INSERT OR REPLACE INTO signals ({','.join(self.SIG_COLS)}) VALUES "
                            f"({','.join('?' * len(self.SIG_COLS))})", [row[c] for c in self.SIG_COLS])
            return row["id"]

    def signals(self, status: str | None = None, limit: int = 500) -> list[dict]:
        sql = "SELECT * FROM signals"
        args: list = []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        rows = self._rows(sql, args)
        for r in rows:
            try:
                r["data"] = json.loads(r["data"] or "{}")
            except Exception:
                r["data"] = {}
        return rows

    # --- telegram
    def tg_chats(self) -> dict[int, dict]:
        return {r["chat_id"]: r for r in self._rows("SELECT * FROM tg_chats")}

    def tg_save(self, chat: dict) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO tg_chats (chat_id, user_id, name, mode, owner, added_ms) "
                            "VALUES (?,?,?,?,?,?)", (chat["chat_id"], chat.get("user_id"), chat.get("name"),
                                                     chat.get("mode"), chat.get("owner", 0), chat.get("added_ms")))

    def tg_delete(self, chat_id: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM tg_chats WHERE chat_id=?", (chat_id,))
