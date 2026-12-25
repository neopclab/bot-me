"""Container liveness independent of the panel's asyncio event loop."""
from http.client import HTTPConnection, HTTPException
import json
import os
import signal
import subprocess
import sys


STARTUP_SECONDS = 30
INTERVAL_SECONDS = 10
FAILURE_LIMIT = 6


def healthy():
    # A direct connection never consults proxy settings or follows redirects.
    conn = HTTPConnection("127.0.0.1", 8765, timeout=2)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        if response.status != 200:
            return False
        body = json.loads(response.read(256))
        return isinstance(body, dict) and body.get("ok") is True
    except (OSError, HTTPException, ValueError):
        return False
    finally:
        conn.close()


def monitor(child):
    """Exit on child failure or sustained loss of liveness. Docker restarts the service."""
    failures = 0
    delay = STARTUP_SECONDS
    while True:
        try:
            return child.wait(timeout=delay)
        except subprocess.TimeoutExpired:
            pass
        delay = INTERVAL_SECONDS
        failures = 0 if healthy() else failures + 1
        if failures >= FAILURE_LIMIT:
            print("Панель не отвечает на проверки. Запрошен перезапуск Bot Me.", flush=True)
            return 1


def supervise():
    if os.getpid() != 1 and os.getenv("BOT_ME_DOCKER") != "1":
        raise SystemExit("Запускайте контроллер панели в контейнере Bot Me.")

    def stop(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    child = subprocess.Popen([
        sys.executable, "-m", "uvicorn", "app.web:app", "--host", "0.0.0.0", "--port", "8765",
        "--no-access-log", "--no-proxy-headers",
    ])
    try:
        return monitor(child)
    finally:
        # Address only this subprocess. A frozen loop may not handle SIGTERM.
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    if sys.argv[1:] == ["--supervise"]:
        sys.exit(supervise())
    sys.exit(0 if healthy() else 1)
