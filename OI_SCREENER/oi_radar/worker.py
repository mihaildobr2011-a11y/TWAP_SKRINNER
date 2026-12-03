"""Фоновый поток: опрос Hyperliquid, аналитика, сигналы — окно не подвисает."""
from __future__ import annotations

import logging
import time
import traceback

from PySide6.QtCore import QThread, Signal

from .engine import Engine
from .hl import HL

log = logging.getLogger("worker")


class Worker(QThread):
    updated = Signal(dict)          # результат цикла
    status = Signal(str, bool)      # текст, ok

    def __init__(self, engine: Engine) -> None:
        super().__init__()
        self.eng = engine
        self.hl = HL()
        self._stop = False
        self._dexes: list[str] = []
        self._hip3_rows: list[dict] = []
        self._hip3_t = time.time() - 50      # HIP-3 — со второго цикла: первые данные появляются быстрее
        self._prune_t = 0.0

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        self._dexes = self.hl.perp_dexs()
        while not self._stop:
            t0 = time.time()
            try:
                rows = self.hl.meta_ctxs("")
                if self.eng.cfg["include_hip3"]:
                    if time.time() - self._hip3_t > 60:
                        hip = []
                        for d in self._dexes:
                            try:
                                hip += [r for r in self.hl.meta_ctxs(d) if r["vol"] > 0]
                            except Exception:
                                pass
                        self._hip3_rows = hip
                        self._hip3_t = time.time()
                    rows += self._hip3_rows
                res = self.eng.ingest(rows)
                res["calls"] = self.hl.calls
                res["errors"] = self.hl.errors
                res["ts"] = time.time()
                self.updated.emit(res)
                self.status.emit(f"Обновлено {time.strftime('%H:%M:%S')} · рынков {len(rows)}", True)
                if time.time() - self._prune_t > 6 * 3600:
                    self._prune_t = time.time()
                    self.eng.prune()
            except Exception as e:
                log.error("cycle failed: %s\n%s", e, traceback.format_exc())
                self.status.emit(f"Нет связи с Hyperliquid: {e}. Повтор…", False)
            wait = max(3.0, self.eng.cfg["poll_sec"] - (time.time() - t0))
            end = time.time() + wait
            while time.time() < end and not self._stop:
                time.sleep(0.2)
