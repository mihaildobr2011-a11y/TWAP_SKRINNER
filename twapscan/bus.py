"""Простая шина событий: трекер публикует, GUI / алерты / (позже) Telegram подписываются."""
from __future__ import annotations

import logging
from typing import Any, Callable

log = logging.getLogger("bus")


class Bus:
    def __init__(self) -> None:
        self._subs: list[Callable[[str, Any], None]] = []

    def sub(self, cb: Callable[[str, Any], None]) -> None:
        self._subs.append(cb)

    def pub(self, kind: str, payload: Any = None) -> None:
        for cb in list(self._subs):
            try:
                cb(kind, payload)
            except Exception:
                log.exception("subscriber failed on %s", kind)
