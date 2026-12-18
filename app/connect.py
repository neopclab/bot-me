"""Interactive alternative to the web token field. Run inside the panel container."""
import getpass
from pathlib import Path
import os

import httpx


def main():
    url = "http://127.0.0.1:8765"
    key = (Path(os.environ["KEY_DIR"]) / "panel.key").read_text(encoding="ascii")
    with httpx.Client(base_url=url, timeout=40, trust_env=False,
                      headers={"origin": url, "x-bot-me": "1"}) as session:
        session.post("/api/login", json={"value": key}).raise_for_status()
        if session.get("/api/state").json().get("bot"):
            print("Уже подключено. Используйте форму в панели.")
            return
        token = getpass.getpass("BotFather token: ")
        result = session.post("/api/attach", json={"value": token.strip()})
        if not result.is_success:
            print(result.json().get("error", "Ошибка проверки подключения"))
            return
        print("Токен сохранён. Подтвердите владельца в панели.")


if __name__ == "__main__":
    main()
