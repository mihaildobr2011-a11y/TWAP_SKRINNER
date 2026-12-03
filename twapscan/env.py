"""Загрузка секретов из .env (без внешних зависимостей). Переменные окружения ОС имеют приоритет."""
from __future__ import annotations

import os

from .config import ROOT

ENV_PATH = os.path.join(ROOT, ".env")


def load_env(path: str = ENV_PATH) -> None:
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            elif " #" in v:
                v = v.split(" #", 1)[0].rstrip()
            os.environ.setdefault(k, v)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_ids(name: str) -> set[int]:
    out = set()
    for part in env(name).replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out
