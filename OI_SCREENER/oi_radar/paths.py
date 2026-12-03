"""Где лежат данные.

Одна общая папка %LOCALAPPDATA%\\OI Radar — её используют и запуск через OI_Radar.bat, и собранный .exe,
и она не стирается при пересборке программы. Старые данные (из папки data рядом с программой)
переносятся туда при первом запуске.
"""
from __future__ import annotations

import os
import shutil
import sys

_done = False


def base_dir() -> str:
    if getattr(sys, "frozen", False):          # собранный .exe
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def data_dir() -> str:
    global _done
    root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = os.path.join(root, "OI Radar")
    os.makedirs(d, exist_ok=True)
    if not _done:
        _done = True
        _migrate_settings(d)
    return d


def legacy_dirs() -> list[str]:
    """Старые папки data: рядом с программой, в папке проекта (если .exe лежит в dist\\OI Radar)."""
    b = base_dir()
    out = []
    for c in (os.path.join(b, "data"), os.path.join(b, "..", "..", "data"),
              os.path.join(b, "dist", "OI Radar", "data")):
        c = os.path.normpath(c)
        if c not in out and os.path.exists(os.path.join(c, "oi_radar.db")):
            out.append(c)
    return out


def _migrate_settings(d: str) -> None:
    if os.path.exists(os.path.join(d, "settings.json")):
        return
    for c in legacy_dirs():
        src = os.path.join(c, "settings.json")
        if os.path.exists(src):
            try:
                shutil.copy2(src, os.path.join(d, "settings.json"))
            except OSError:
                pass
            return


def resource(rel: str) -> str:
    """Файлы, упакованные в .exe (иконка)."""
    root = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, rel)
