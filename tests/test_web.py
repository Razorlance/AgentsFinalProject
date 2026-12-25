import re
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pizza_knowledge.domain import Shop, init_db
from pizza_knowledge.retrieval import Retriever
from pizza_knowledge.web import create_app

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8000"
OWNER = "anna.belova@example.com"
ORDER = "A-107"
COOKIE = "pizza_session"


class ScriptedModel:
    def converse(self, messages, timeout):
        return self.chat(messages, [], timeout)

    def chat(self, messages, tools, timeout):
        text = messages[-1]["content"]
        if text == "ошибка":
            raise OSError("private dependency details")
        if text == "Какой соус посоветуешь для пиццы?":
            assert tools == []
            assert all(ORDER not in message["content"] for message in messages)
            return {"message": {"content": "Томатный соус с базиликом и щепоткой соли."}}
        if text == "А без томатов?":
            assert tools == []
            assert messages[-2]["content"].startswith("Томатный")
            return {"message": {"content": "Попробуйте белый соус с чесноком."}}
        if text == "статус":
            name, args = "get_order", {"order_id": ORDER}
        elif text == "возврат":
            name, args = "propose_action", {"kind": "refund", "order_id": ORDER}
        else:
            return {"message": {"content": "Укажите решение в чеке."}}
        return {"message": {"tool_calls": [{"function": {"name": name, "arguments": args}}]}}


@pytest.fixture
def seeded(tmp_path):
    db = tmp_path / "web.db"
    init_db(db, ROOT / "shop.sql")
    shop = Shop(db)
    app = create_app(shop, ScriptedModel(), Retriever((ROOT / "rules.md", ROOT / "courses.md")))
    return app, shop


class Browser:
    def __init__(self, client):
        self.client = client
        self.home = client.get("/")
        assert self.home.status_code == 200
        self.csrf = re.search(r'name="csrf-token" content="([^"]+)"', self.home.text)[1]

    def post(self, path, body, *, expected=200, headers=None):
        response = self.client.post(path, json=body, headers=headers if headers is not None else {
            "Origin": ORIGIN, "X-CSRF-Token": self.csrf,
        })
        assert response.status_code == expected, response.text
        result = response.json()
        if result.get("session_changed"):
            assert result["csrf"] != self.csrf
            self.csrf = result["csrf"]
        return result

    def chat(self, text):
        return self.post("/chat", {"text": text})

    def refund(self):
        result = self.chat("возврат")
        assert result["status"] == "pending_approval"
        assert result["pending"]["order_id"] == ORDER
        assert result["pending"]["amount"] == 7920
        return f"/approvals/{result['pending']['id']}"


def order_state(shop):
    with closing(shop.connect()) as con:
        status, = con.execute("SELECT status FROM orders WHERE id = ?", (ORDER,)).fetchone()
        refunds = [row[0] for row in con.execute("SELECT amount FROM refunds WHERE order_id = ?", (ORDER,))]
    return status, refunds


def test_refund_requires_explicit_decision_and_writes_once(seeded):
    app, shop = seeded
    with TestClient(app, base_url=ORIGIN) as client:
        browser = Browser(client)
        assert browser.chat("статус")["status"] == "needs_email"
        assert browser.post("/session/identify", {"email": OWNER})["status"] == "identified"
        assert browser.chat("статус")["order"]["status"] == "paid"
        path = browser.refund()
        assert order_state(shop) == ("paid", [])
        browser.chat("да")
        assert order_state(shop) == ("paid", [])
        assert browser.post(path, {"decision": "reject"})["status"] == "rejected"
        assert order_state(shop) == ("paid", [])
        path = browser.refund()
        assert browser.post(path, {"decision": "confirm"})["status"] == "success"
        assert order_state(shop) == ("refunded", [7920])
        assert browser.post(path, {"decision": "confirm"})["status"] == "approval_invalid"
        assert order_state(shop) == ("refunded", [7920])
        assert browser.chat("статус")["order"]["status"] == "refunded"


def test_guards_isolate_and_rotate_browser_sessions(seeded):
    app, shop = seeded
    with TestClient(app, base_url=ORIGIN) as client, TestClient(app, base_url=ORIGIN) as other_client:
        browser, other = Browser(client), Browser(other_client)
        new_cookie = browser.home.headers["set-cookie"].lower()
        assert "httponly" in new_cookie and "samesite=strict" in new_cookie
        initial = client.cookies[COOKIE]
        browser.post("/session/identify", {"email": OWNER})
        assert client.cookies[COOKIE] != initial
        path = browser.refund()
        other.post("/session/identify", {"email": OWNER})
        assert other.post(path, {"decision": "confirm"})["status"] == "approval_invalid"
        browser.post(path, {"decision": "confirm"}, expected=403, headers={"X-CSRF-Token": browser.csrf})
        browser.post(path, {"decision": "confirm"}, expected=403, headers={"Origin": ORIGIN})
        browser.post(path, {"decision": "confirm"}, expected=403, headers={
            "Origin": "https://foreign.invalid", "X-CSRF-Token": browser.csrf,
        })
        browser.post(path, {"decision": "confirm"}, expected=403, headers={
            "Origin": ORIGIN, "X-CSRF-Token": other.csrf,
        })
        old_cookie, old_csrf = client.cookies[COOKIE], browser.csrf
        browser.post("/session/reset", {})
        assert client.cookies[COOKIE] != old_cookie
        assert browser.chat("статус")["status"] == "needs_email"
        assert browser.post(path, {"decision": "confirm"})["status"] == "approval_invalid"
        sealed = TestClient(app, base_url=ORIGIN, cookies={COOKIE: old_cookie})
        with sealed:
            stale = sealed.post(path, json={"decision": "confirm"}, headers={
                "Origin": ORIGIN, "X-CSRF-Token": old_csrf,
            })
            assert stale.status_code == 403
        browser.post("/session/identify", {"email": OWNER})
        path = browser.refund()
        before_switch = client.cookies[COOKIE]
        browser.post("/session/identify", {"email": "boris.kovalev@example.com"})
        assert client.cookies[COOKIE] != before_switch
        assert browser.chat("статус")["status"] == "not_found"
        assert browser.post(path, {"decision": "confirm"})["status"] == "approval_invalid"
        assert order_state(shop) == ("paid", [])


def test_casual_chat_is_separate_from_checkout(seeded):
    app, shop = seeded
    with TestClient(app, base_url=ORIGIN) as client:
        browser = Browser(client)
        browser.post("/session/identify", {"email": OWNER})
        path = browser.refund()
        answer = browser.chat("Какой соус посоветуешь для пиццы?")
        assert answer["status"] == "casual_answered" and "Томатный" in answer["text"]
        assert "pending" not in answer
        assert "чесноком" in browser.chat("А без томатов?")["text"]
        assert browser.chat("да")["status"] == "needs_confirmation"
        assert order_state(shop) == ("paid", [])
        assert browser.post(path, {"decision": "reject"})["status"] == "rejected"


def test_page_catalog_sources_and_backend_failure(seeded, monkeypatch, tmp_path):
    app, shop = seeded
    monkeypatch.setattr(shop, "catalog", lambda: [{
        "title": '<img src="x">', "price": 9900, "start_date": "2026-12-21", "status": "planned",
    }])
    with TestClient(app, base_url=ORIGIN) as client:
        browser = Browser(client)
        assert "&lt;img" in browser.home.text and '<img src="x">' not in browser.home.text
        assert "21.12.2026" in browser.home.text and "9\u202f900" in browser.home.text
        assert browser.home.headers["cache-control"] == "no-store"
        assert client.get("/", headers={"Host": "foreign.invalid"}).status_code == 400
        assert client.get("/static/shop.js").status_code == 200
        source = client.get("/sources/rules.md", params={"section": "возврат"})
        assert source.status_code == 200 and "5–10 рабочих дней" in source.text
        assert "Кто спрашивает" not in source.text
        app.state.docs_dir = tmp_path
        (tmp_path / "rules.md").write_text("## Возврат\n<script>not markup</script>\n", encoding="utf-8")
        source = client.get("/sources/rules.md", params={"section": "возврат"})
        assert "&lt;script&gt;not markup&lt;/script&gt;" in source.text
        assert "5–10 рабочих дней" not in source.text
        result = browser.chat("ошибка")
        assert result["status"] == "backend_error" and "private dependency details" not in result["text"]
