"""Запуск установленной программы. Если TWAP Radar уже работает — просто открывает его в браузере."""
import json
import os
import socket
import sys
import webbrowser

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

port = 8765
try:
    with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
        port = int(json.load(f).get("port") or port)
except Exception:
    pass

try:
    socket.create_connection(("127.0.0.1", port), timeout=1).close()
    print(f"TWAP Radar уже запущен — открываю http://127.0.0.1:{port}/")
    webbrowser.open(f"http://127.0.0.1:{port}/")
    sys.exit(0)
except OSError:
    pass

print("TWAP Radar запускается. Не закрывайте это окно, пока пользуетесь программой —")
print("закрытие окна останавливает программу. Интерфейс откроется в браузере.\n")
from twapscan.app import run  # noqa: E402

run()
