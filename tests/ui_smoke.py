"""Проверка уже запущенной панели. Реальная отправка заблокирована в тестовом браузере."""
import subprocess
from playwright.sync_api import sync_playwright

URL = "http://127.0.0.1:8765"
key = subprocess.check_output(["docker", "compose", "exec", "-T", "panel", "cat", "/keys/panel.key"],
                              text=True).strip()
with sync_playwright() as play:
    browser = play.chromium.launch(channel="chrome", headless=True)
    page = browser.new_page(viewport={"width": 1440, "height": 960})
    failures = []
    page.on("pageerror", lambda exc: failures.append(type(exc).__name__))

    def route(r):
        url = r.request.url
        if not url.startswith(URL + "/") or (r.request.method != "GET" and url != URL + "/api/login"):
            r.abort()
        else:
            r.continue_()

    page.route("**/*", route)
    page.goto(URL)
    page.locator("#key").fill(key)
    page.locator("#unlock button").click()
    page.locator("#shell").wait_for()
    print("Модель:", page.locator("#model-status").inner_text())
    assert page.locator("#prompt").input_value()
    switch = page.locator("#active")
    assert switch.get_attribute("aria-checked") in ("true", "false")
    assert switch.is_visible()
    assert page.locator("#model-config").is_visible()
    assert not page.locator("#api-key").input_value()
    assert page.locator("#api-provider").input_value() in ("jan", "ollama")
    print("Автоответы", switch.get_attribute("aria-checked"))
    for width in [1440, 390]:
        page.set_viewport_size({"width": width, "height": 960})
        page.locator('[data-page="settings"]').click()
        for name in ("account", "chats", "write", "log", "settings"):
            page.locator(f'[data-page="{name}"]').click()
            page.locator("#"+name).wait_for()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (name,width)
        print(f"OK {width}px")
    assert not failures, failures
    browser.close()
