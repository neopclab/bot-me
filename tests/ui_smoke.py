"""Проверка уже запущенной панели. Реальная отправка заблокирована в тестовом браузере."""
from pathlib import Path
import subprocess
from playwright.sync_api import sync_playwright

URL = "http://127.0.0.1:8765"
OUT = Path("test-results")
OUT.mkdir(exist_ok=True)
key = subprocess.check_output(["docker", "compose", "exec", "-T", "panel", "cat", "/keys/panel.key"],
                              text=True).strip()
with sync_playwright() as play:
    browser = play.chromium.launch(channel="chrome", headless=True)
    page = browser.new_page(viewport={"width": 1440, "height": 960})
    failures = []
    page.on("pageerror", lambda exc: failures.append(type(exc).__name__))

    def route(r):
        url = r.request.url
        if not url.startswith(URL + "/") or (r.request.method != "GET" and url.split("/")[-1] not in ("login", "generate")):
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
    print("Автоответы:", page.locator("#active-label").inner_text())
    for width in [1440, 390]:
        page.set_viewport_size({"width": width, "height": 960})
        page.locator('[data-page="settings"]').click()
        page.screenshot(path=OUT / f"settings-{width}.png", full_page=True,
                        mask=[page.locator("#prompt"), page.locator("#template")])
        for name in ("account", "chats", "write", "log", "settings"):
            page.locator(f'[data-page="{name}"]').click()
            page.locator("#"+name).wait_for()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (name,width)
        print(f"OK {width}px")
    if page.locator("#model-status").inner_text() == "Готова":
        page.locator("#prompt").fill("Отвечай коротко, на русском языке.")
        page.locator("#question").fill("Какое число получится, если к 17 прибавить 5? Напиши только число.")
        page.locator("#question").press("Enter")
        page.wait_for_function("""() => {
          const answer = document.querySelector('.bubble.assistant');
          return answer && !answer.textContent.includes('отвечает…');
        }""", timeout=245000)
        answer = page.locator(".bubble.assistant").last.inner_text()
        assert "22" in answer, answer
        print("Ответ Qwen проверен")
    assert not failures, failures
    browser.close()
