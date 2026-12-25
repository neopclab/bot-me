"""Create a safe README preview. All requests are served from local fixtures."""
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.web import NAV, templates
from app.memory import consent_request
from app.store import Rule, Settings

OUT = ROOT / "test-results"
URL = "http://127.0.0.1:8765"
html = templates.get_template("index.html").render(nav=NAV)
MODEL = "Qwen3_5-9B-" + "local-" * 9
state = dict(settings=Settings(web_search=True).model_dump(), model=MODEL, status="Готова", backend="Jan",
             search=dict(available=True, status="Поиск доступен"),
             model_api=dict(provider="jan", url="http://127.0.0.1:1337/v1", model=MODEL, has_key=False),
             health=dict(polling=True, model_checked=1700000000, model_checking=False, next_check=1700000600),
             ready=True, enabled=True, connected=True, online=True, owner=True,
             bot="ExampleOnlyBot", nonce=None, chats=[], log=[])
facts = []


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
    elif path == "/api/check":
        assert request.method == "POST" and request.post_data_json == {}
        assert not state["health"]["model_checking"]
        state["health"].update(model_checking=True, next_check=None)
        handler.fulfill(json={"started": True})
    elif path == "/api/config":
        assert isinstance(request.post_data_json["web_search"], bool)
        state["settings"] = Settings.model_validate(request.post_data_json).model_dump()
        handler.fulfill(json={"ok": True})
    elif path == "/api/model/list":
        assert request.post_data_json == dict(provider="jan", url="http://localhost:1338/v1", key="demo")
        handler.fulfill(json={"models": ["local-a", "local-b"]})
    elif path == "/api/model":
        config = request.post_data_json
        assert config.pop("key") == "demo" and config["model"] == "local-b"
        state.update(model_api=dict(config, has_key=True), model=config["model"])
        handler.fulfill(json=state["model_api"])
    elif path == "/api/chats/20/rule":
        rule = Rule.model_validate(request.post_data_json)
        assert rule.mode == "inherit" and rule.auto_consent and rule.notes_enabled
        state["chats"][0].update(rule=rule.model_dump(), memory_limit=rule.memory or 1000)
        handler.fulfill(json={"ok": True})
    elif path == "/api/chats/20/facts":
        assert request.method == "GET" and state["chats"][0]["rule"]["long_term"]
        handler.fulfill(json={"facts": facts})
    elif path == "/api/chats/20/facts/demo/delete":
        assert request.method == "POST"
        facts.pop(0)
        state["chats"][0].update(count=0, fact_count=len(facts))
        handler.fulfill(json={"ok": True})
    else:
        handler.abort()
        raise AssertionError("Unexpected browser request")


def check_search(page):
    switch = page.locator("#web_search")
    status = page.locator("#search-status")
    expect(switch).to_be_checked()
    expect(status).to_have_text("Поиск доступен")
    expect(page.locator("#search-pending")).to_be_hidden()
    switch.uncheck()
    for width, available, text in [(1440, False, "Нет связи с SearXNG"), (320, True, "Найдено источников · 3")]:
        page.set_viewport_size({"width": width, "height": 960})
        state["search"].update(available=available, status=text)
        page.evaluate("refresh()")
        expect(status).to_have_text(text)
        assert page.locator("#search-dot").evaluate("el => el.classList.contains('good')") == available
        expect(switch).not_to_be_checked()
        expect(page.locator("#search-pending")).to_be_visible()
        expect(page.locator("#prompt")).to_have_value("Тест сохранения")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert state["settings"]["web_search"] is True


def check_chat_availability(page):
    chat = state["chats"][0]
    reply = page.locator("#auto-reply-info")
    command = page.locator("#command-info")
    copy = page.locator("#copy-ai")
    # Older servers only expose the current mode and the manual send window.
    chat["can_send"] = False
    page.evaluate("refresh()")
    expect(reply).to_contain_text("Qwen ответит на следующее сообщение без подтверждения")
    expect(command).to_contain_text("24 часа")
    expect(copy).to_be_disabled()
    for width in (1440, 320):
        page.set_viewport_size({"width": width, "height": 960})
        chat.update(auto_reply=True, mode="ai", can_send=False,
                    command_block="Окно закрыто. Новое входящее откроет его на 24 часа.")
        page.evaluate("refresh()")
        expect(command).to_have_text(chat["command_block"])
        expect(reply).to_contain_text("Qwen ответит")
        expect(copy).to_be_disabled()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        chat.update(mode="template", can_send=True, command_block="Выбран шаблон.")
        page.evaluate("refresh()")
        expect(reply).to_contain_text("по шаблону")
        expect(command).to_have_text(chat["command_block"])
        expect(page.locator("#copy-ask")).to_be_disabled()
        state["enabled"] = False
        chat.update(auto_reply=False, mode="ai", command_block="Включи автоответы.")
        page.evaluate("refresh()")
        expect(reply).to_contain_text("на паузе")
        expect(command).to_have_text(chat["command_block"])
        state["enabled"] = True
        chat.update(auto_reply=True, command_block="")
        page.evaluate("refresh()")
        expect(reply).to_contain_text("Qwen ответит")
        expect(command).to_contain_text("вопрос для /ai")
        expect(copy).to_be_enabled()


def check_log(page):
    page.locator('[data-page="log"]').click()
    check = page.get_by_role("button", name="Проверить сейчас")
    for width in (1440, 320):
        page.set_viewport_size({"width": width, "height": 960})
        state.update(enabled=False, online=True, connected=True, bot="ExampleOnlyBot", ready=True, status="Готова")
        state["health"].update(polling=True, model_checked=1700000000, next_check=1700000600)
        page.evaluate("refresh()")
        expect(page.locator("#health-telegram")).to_have_text("На связи")
        expect(page.locator("#health-replies")).to_have_text("На паузе")
        expect(page.locator("#model-checked")).to_have_text(page.evaluate("when(1700000000)"))
        expect(page.locator("#next-check")).to_have_text(page.evaluate("when(1700000600)"))
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        check.click()
        expect(page.locator("#next-check")).to_have_text("Не назначена")
        expect(page.locator("#check-now")).to_be_disabled()
        assert state["health"]["model_checking"] and not state["enabled"]
        state["health"].update(model_checking=False, model_checked=1700000601, polling=False)
        page.evaluate("refresh()")
        expect(check).to_be_enabled()
        expect(page.locator("#model-checked")).to_have_text(page.evaluate("when(1700000601)"))
        expect(page.locator("#health-telegram")).to_have_text("Опрос задерживается")
        state.update(online=False, connected=False, bot=None, ready=False, status="Проверьте Jan")
        state["health"]["model_checked"] = None
        page.evaluate("refresh()")
        expect(page.locator("#health-telegram")).to_have_text("Не подключён")
        expect(page.locator("#health-model")).to_have_text("Проверьте Jan")
        expect(page.locator("#model-checked")).to_have_text("Пока нет")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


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
        assert page.locator("#new_chat_memory").input_value() == "1000"
        page.locator("#new_chat_memory").select_option("500")
        page.locator("#new_chat_memory").select_option("1000")
        page.locator(".api-summary img").evaluate("(img) => img.decode()")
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
        check_search(page)
        page.locator(".save").click()
        page.locator("#toast").wait_for()
        assert not state["settings"]["owner_commands"] and state["settings"]["prompt"] == "Тест сохранения"
        assert state["settings"]["web_search"] is False
        expect(page.locator("#search-pending")).to_be_hidden()
        page.reload()
        expect(page.locator("#shell")).to_be_visible()
        expect(page.locator("#web_search")).not_to_be_checked()
        page.locator("#command-help").click()
        page.locator("#close-help").click()
        page.locator("#api-provider").select_option("ollama")
        assert page.locator("#api-jan").is_hidden()
        page.locator("#api-provider").select_option("jan")
        page.locator("#api-url").fill("http://localhost:1338/v1")
        page.locator("#api-key").fill("demo")
        page.locator("#load-models").click()
        page.locator("#api-model").select_option("local-b")
        page.locator("#save-api").click()
        page.locator("#remove-key-row").wait_for()
        assert not page.locator("#api-key").input_value()
        assert page.locator("#api-model").input_value() == "local-b"
        assert state["model_api"]["has_key"]
        state["settings"]["owner_commands"] = True
        state["chats"] = [dict(peer=peer, name=f"Тест {peer}", username="", last=1000, seen=5, can_send=True,
                               mode="ai", consent_request=consent_request(1000), rule=Rule().model_dump(), memory_limit=1000, count=1, fact_count=0)
                          for peer in (20, 21)]
        page.add_init_script("""Object.defineProperty(navigator, "clipboard", {value: {
          writeText: async text => { window.copiedText = text; }
        }});""")
        page.reload()
        page.locator('[data-page="chats"]').click()
        check_chat_availability(page)
        for verb in ("ask", "ai"):
            page.locator("#copy-" + verb).click()
            assert page.evaluate("window.copiedText") == "/" + verb + " #20 "
        assert page.locator("#open-facts").is_hidden()
        assert page.locator("#long_term").is_checked()
        assert page.locator("#auto_consent").is_checked()
        assert page.locator("#mode").input_value() == "inherit"
        assert page.locator("#memory").input_value() == "1000"
        assert not page.locator("#consent").is_checked()
        page.locator("#copy-request").click()
        assert page.evaluate("window.copiedText") == consent_request(1000)
        page.locator("#rule button.primary").click()
        page.get_by_text("Правило сохранено", exact=True).wait_for()
        assert not state["chats"][0]["rule"]["consent"]
        state["chats"][0]["rule"].update(consent=True, long_term=True, memory=1000)
        page.locator("#open-facts").wait_for(timeout=8000)
        assert page.locator("#consent").is_checked()
        assert page.locator("#copy-request").is_hidden()
        assert "включены" in page.locator("#notes-status").inner_text()
        facts.append(dict(id="demo", kind="Предпочтение", text="Чай <b>без сахара</b>", ts=1000))
        state["chats"][0]["fact_count"] = len(facts)
        page.reload()
        page.locator('[data-page="chats"]').click()
        assert not page.locator("#fact-list").text_content()
        page.locator("#open-facts").click()
        page.locator("#fact-list li").wait_for()
        assert "<b>без сахара</b>" in page.locator("#fact-list").text_content()
        assert page.locator("#facts").evaluate("d => d.scrollWidth <= d.clientWidth")
        page.keyboard.press("Escape")
        assert not page.locator("#fact-list").text_content()
        page.locator("#list button").last.click()
        assert page.locator("#open-facts").is_hidden()
        assert page.locator("#long_term").is_checked()
        assert page.locator("#auto_consent").is_checked()
        assert not page.locator("#consent").is_checked()
        page.locator("#list button").first.click()
        assert page.locator("#consent").is_checked()
        page.locator("#open-facts").click()
        page.once("dialog", lambda dialog: dialog.accept())
        page.locator("#fact-list button").click()
        page.get_by_text("Здесь появятся заметки", exact=False).wait_for()
        page.locator("#close-facts").click()
        page.get_by_text("0 реплик · 0 заметок").wait_for()
        assert not facts
        page.locator("#memory").select_option("500")
        assert page.locator("#long_term").is_checked()
        page.locator("#memory").select_option("0")
        assert not page.locator("#long_term").is_checked()
        assert not page.locator("#consent").is_checked()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        check_log(page)
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
