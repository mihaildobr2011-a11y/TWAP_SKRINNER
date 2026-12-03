"""Настройки приложения: значения по умолчанию + config.json рядом с проектом."""
from __future__ import annotations

import copy
import json
import os
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.json")
DATA_DIR = os.path.join(ROOT, "data")

DEFAULTS: dict = {
    "host": "127.0.0.1",
    "port": 8765,
    "open_browser": True,
    # что слушать
    "include_hip3": True,
    "include_spot": True,
    # TWAP дешевле этого порога не обогащаются (позиции/бутстрап), но учитываются
    "track_min_usd": 10_000,
    # точное восстановление исполнения через userTwapSliceFills
    "bootstrap_min_usd": 25_000,
    # подтягивать позиции трейдера (clearinghouseState)
    "enrich_min_usd": 50_000,
    "finished_keep_hours": 24,
    # бюджет веса Info API в минуту (лимит Hyperliquid — 1200 на IP)
    "api_weight_per_min": 950,
    "api_weight_ui_per_min": 200,
    "alerts": {
        "enabled": True,
        "new_min_usd": 100_000,
        "new_min_pct_vol": 1.5,
        "new_any_usd": 5_000_000,
        "cancel_min_usd": 500_000,
        "pressure_min_pct_vol": 5.0,
        "pressure_min_usd": 1_000_000,
        "cluster_traders": 3,
        "cluster_min_usd": 50_000,
        "cluster_window_min": 60,
        "watchlist_any": True,
        "alert_on_startup": False,
    },
    # секреты (токен бота, доступы) — только в .env
    "telegram": {
        "mode_default": "signals+hot",   # signals | signals+hot | all | off
    },
    "autotrader": {
        "enabled": False,         # включается в терминале или командой «авто вкл»
        "risk_pct": 1.0,          # риск на сделку, % капитала (до стопа сигнала)
        "max_leverage": 5,
        "max_positions": 5,
        "max_position_pct": 50,   # маржа одной позиции не больше % капитала
        "min_stars": 1,           # минимальная сила сигнала (★)
    },
    "predictor": {
        "enabled": True,          # прогноз цены (вкладка «Прогноз»)
        "coins": 60,              # сколько самых ликвидных перпов прогнозировать
        "min_day_vol": 2_000_000, # и не меньше этого суточного объёма
        "api_per_min": 600,       # бюджет веса API предсказателя (внутри общего лимита программы)
    },
    "signals": {
        "enabled": True,
        "mode": "closes",         # closes — только TWAP-закрытия позиций; all — весь поток
        "min_score": 60,          # порог силы сигнала 0..100
        "min_net_usd": 250_000,   # минимальный чистый остаток TWAP в одну сторону
        "min_day_vol": 1_000_000, # не сигналим по неликвиду
        "min_dominance": 0.65,    # доля доминирующей стороны в общем остатке
        "min_traders": 2,         # минимум независимых трейдеров в одну сторону
        "atr_stop_mult": 1.5,     # стоп = ATR(1ч) × множитель
        "min_stop_pct": 0.8,      # стоп не уже этого %, чтобы не выбивало шумом
        "rr": 2.0,                # тейк = стоп × RR
        "max_hours": 24,          # максимальная жизнь сигнала
        "cooldown_min": 120,      # пауза по монете после закрытия сигнала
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


class Config:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.data = copy.deepcopy(DEFAULTS)
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, encoding="utf-8") as f:
                    self.data = _merge(DEFAULTS, json.load(f))
            except Exception:  # битый файл — работаем на дефолтах
                pass
        os.makedirs(DATA_DIR, exist_ok=True)
        self.save()

    def __getitem__(self, k):
        return self.data[k]

    def get(self, k, d=None):
        return self.data.get(k, d)

    @property
    def alerts(self) -> dict:
        return self.data["alerts"]

    def update(self, patch: dict) -> None:
        with self._lock:
            self.data = _merge(self.data, patch)
        self.save()

    def public(self) -> dict:
        d = copy.deepcopy(self.data)
        return d

    def save(self) -> None:
        with self._lock:
            tmp = CONFIG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, CONFIG_PATH)
