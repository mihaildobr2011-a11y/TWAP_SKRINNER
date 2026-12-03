"""Сборка и запуск всех компонентов."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import webbrowser

from aiohttp import web

from .alerts import Alerts
from .bus import Bus
from .config import DATA_DIR, Config
from .env import env, load_env
from .hl import Info, RateLimiter, TradeFeed, make_session
from .markets import Markets
from .predictor import Predictor
from .server import Server
from .signals import SignalEngine
from .storage import Storage
from .tracker import Tracker
from .autotrader import AutoTrader
from .console import Console
from .demo import DemoEngine, DemoFeed
from .demo_server import DemoRoutes
from .telegram import TelegramBot
from .traders import Traders

log = logging.getLogger("app")


def setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)-8s %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    fh = logging.FileHandler(os.path.join(DATA_DIR, "twapscan.log"), encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(sh)
    root.addHandler(fh)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


async def main() -> None:
    load_env()
    cfg = Config()
    setup_logging()
    session = make_session()
    limiter = RateLimiter(int(cfg["api_weight_per_min"]))
    info = Info(session, limiter)
    # отдельный бюджет для запросов из GUI (свечи, профиль) — интерфейс не ждёт фоновую очередь
    info_ui = Info(session, RateLimiter(int(cfg["api_weight_ui_per_min"])))
    storage = Storage()
    bus = Bus()
    markets = Markets(info, cfg["include_hip3"], cfg["include_spot"])
    traders = Traders(info)
    tracker = Tracker(cfg, info, markets, traders, storage, bus)
    tracker.restore()
    alerts = Alerts(cfg, tracker, markets, storage, bus)
    signals = SignalEngine(cfg, tracker, markets, info, storage, bus)
    feed_ref: dict = {}
    server = Server(cfg, info, limiter, info_ui, markets, tracker, alerts, storage, bus, feed_ref, signals)
    predictor = Predictor(cfg, info, markets, storage, bus, tracker)
    server.predictor = predictor

    # демо-биржа: реальные цены и стакан, виртуальные деньги; автотрейдер по сигналам
    demo_feed = DemoFeed(session, markets)
    demo = DemoEngine(markets, demo_feed, info_ui, storage, bus)
    auto = AutoTrader(cfg, demo, signals, bus)
    DemoRoutes(server.app, demo, auto, Console(demo, auto), bus)

    runner = web.AppRunner(server.app)
    await runner.setup()
    host = cfg["host"]
    port = int(os.environ.get("TWAPSCAN_PORT") or cfg["port"])
    site = web.TCPSite(runner, host, port)
    await site.start()
    url = f"http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}/"
    log.info("GUI: %s", url)

    log.info("загрузка рынков…")
    for attempt in range(10):
        try:
            await markets.bootstrap()
            break
        except Exception as e:
            log.warning("markets bootstrap failed (%s), retry", e)
            await asyncio.sleep(3 + attempt * 2)
    coins = markets.subscribable()
    log.info("рынков: %d, подписок на сделки: %d", len(markets.m), len(coins))

    def on_trades(trades):
        tracker.on_trades(trades)
        demo.on_trades(trades)

    feed = TradeFeed(session, on_trades, tracker.on_gap)
    feed_ref["feed"] = feed
    feed.add_coins(coins)
    sub_ok = set(coins)

    def on_new(new):
        add = [c for c in markets.subscribable() if c not in sub_ok]
        sub_ok.update(add)
        if add:
            log.info("новые рынки: %s", add[:10])
            feed.add_coins(add)

    markets.on_new_coins = on_new

    tasks = [asyncio.create_task(x) for x in (
        markets.loop(), tracker.worker(0), tracker.worker(1), tracker.watchdog(), tracker.trader_loop(),
        tracker.persist_loop(), alerts.loop(), server.push_loop(), signals.loop(), predictor.loop(),
        demo_feed.run(), demo.tick_loop())]
    token = env("TELEGRAM_BOT_TOKEN")
    if token and os.environ.get("TWAPSCAN_NO_TELEGRAM"):
        log.info("Telegram отключён флагом TWAPSCAN_NO_TELEGRAM (бот работает в другом экземпляре)")
    elif token:
        bot = TelegramBot(cfg, token, set(), storage, tracker, markets, signals, alerts, bus)
        server.bot = bot
        tasks.append(asyncio.create_task(bot.run()))
    else:
        log.info("Telegram выключен: впишите TELEGRAM_BOT_TOKEN в файл .env")
    if cfg["open_browser"] and not os.environ.get("TWAPSCAN_NO_BROWSER") and host in ("127.0.0.1", "localhost"):
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        await asyncio.gather(*tasks)
    finally:
        tracker.flush()
        await feed.close()
        await runner.cleanup()
        await session.close()


def run() -> None:
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("остановлено")
