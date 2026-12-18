"""Create a safe README preview. All requests are served from local fixtures."""
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.web import NAV, templates
from app.store import Rule, Settings

OUT = ROOT / "test-results"
URL = "http://127.0.0.1:8765"
html = templates.get_template("index.html").render(nav=NAV)
state = dict(settings=Settings().model_dump(), model="qwen3.5:9b", status="Готова",
             ready=True, enabled=True, connected=True, online=True, owner=True,
             bot="ExampleOnlyBot", nonce=None, chats=[], log=[])


def route(handler):
    request = handler.request
    path = urlsplit(request.url).path
    if not request.url.startswith(URL + "/"):
        handler.abort()
    elif path == "/":
        handler.fulfill(content_type="text/html; charset=utf-8", body=html)
    elif path.startswith("/static/"):
        handler.fulfill(path=ROOT / "app" / "static" / Path(path).name)
    elif path == "/api/state":
        handler.fulfill(json=state)
    elif path == "/api/config":
        state["settings"] = Settings.model_validate(request.post_data_json).model_dump()
        handler.fulfill(json={"ok": True})
    elif path == "/api/generate":
        assert request.post_data_json["text"].startswith("/ask ")
        handler.fulfill(json={"text": "Во сколько встретимся?"})
    else:
        handler.abort()
        raise AssertionError("Unexpected browser request")


def main():
    OUT.mkdir(exist_ok=True)
    with sync_playwright() as play:
        browser = play.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 960}, service_workers="block")
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", route)
        page.goto(URL)
        page.locator("#shell").wait_for()
        page.locator("#empty img").evaluate("(img) => img.decode()")
        for width in (1440, 1050, 810, 390, 320):
            page.set_viewport_size({"width": width, "height": 960})
            if width in (1440, 390):
                page.screenshot(path=OUT / f"preview-{width}.png", full_page=True)
            for tab in ("account", "chats", "write", "log", "settings"):
                page.locator(f'[data-page="{tab}"]').click()
                page.locator("#" + tab).wait_for()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, tab)
            print("OK", width)
        page.locator("#owner_commands").uncheck()
        page.locator("#prompt").fill("Тест сохранения")
        page.locator(".save").click()
        page.locator("#toast").wait_for()
        assert not state["settings"]["owner_commands"] and state["settings"]["prompt"] == "Тест сохранения"
        page.locator("#command-help").click()
        page.locator("#try-command").click()
        page.locator("#question").press("Enter")
        page.get_by_text("Во сколько встретимся?").wait_for()
        state["settings"]["owner_commands"] = True
        state["chats"] = [dict(peer=20, name="Тест", username="", last=1000, seen=5, can_send=True,
                               mode="ai", rule=Rule().model_dump(), memory_limit=100, count=1)]
        page.add_init_script("""Object.defineProperty(navigator, "clipboard", {value: {
          writeText: async text => { window.copiedText = text; }
        }});""")
        page.reload()
        page.locator('[data-page="chats"]').click()
        for verb in ("ask", "ai"):
            page.locator("#copy-" + verb).click()
            assert page.evaluate("window.copiedText") == "/" + verb + " #20 "
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
