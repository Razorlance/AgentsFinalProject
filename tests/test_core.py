import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.error import URLError

import pytest

from pizza_knowledge.domain import Shop, init_db
from pizza_knowledge.retrieval import Retriever
from pizza_knowledge.session import Session

ROOT = Path(__file__).parents[1]
ANNA = "anna.belova@example.com"


class Model:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def chat(self, messages, tools, timeout):
        self.requests.append(json.loads(json.dumps([messages, tools], ensure_ascii=False)))
        return {"message": next(self.responses), "prompt_eval_count": 13, "eval_count": 4}


def call(name, **args):
    return {"tool_calls": [{"function": {"name": name, "arguments": args}}]}


@pytest.fixture
def shop(tmp_path):
    path = tmp_path / "shop.db"
    init_db(path, ROOT / "shop.sql")
    return Shop(path)


@pytest.fixture
def rag():
    return Retriever(ROOT / f for f in ("rules.md", "courses.md"))


def propose(shop, rag, order_id="A-107", kind="refund", email=ANNA, **kwargs):
    session = Session(shop, Model(call("propose_action", kind=kind, order_id=order_id)), rag, **kwargs)
    session.identify(email)
    return session, session.chat("Оформите, пожалуйста.")


def test_seed_does_not_overwrite(shop):
    with pytest.raises(FileExistsError):
        init_db(shop.path, ROOT / "shop.sql")


def test_refund_requires_explicit_action(shop, rag):
    session, reply = propose(shop, rag)
    order = "A-107"
    assert reply["pending"]["amount"] == 7920
    assert shop.inspect(ANNA, order)["order"]["status"] == "paid"
    session.client = Model({"content": "Используйте кнопку."})
    session.chat("Да")
    assert shop.inspect(ANNA, order)["order"]["refund_date"] is None
    token = reply["pending"]["id"]
    assert session.decide(token, "confirm")["status"] == "success"
    assert session.decide(token, "confirm")["status"] == "approval_invalid"
    assert shop.inspect(ANNA, order)["order"]["status"] == "refunded"


def test_sessions_do_not_share_approval(shop, rag):
    first, response = propose(shop, rag)
    other = Session(shop, Model(), rag)
    other.identify(ANNA)
    token = response["pending"]["id"]
    assert other.decide(token, "confirm")["status"] == "approval_invalid"
    first.identify("boris.kim@example.com")
    assert first.decide(token, "confirm")["status"] == "approval_invalid"


def test_expiry_and_concurrent_confirmation(shop, rag):
    now = [1]
    expired, response = propose(shop, rag, clock=lambda: now[0], approval_ttl=2)
    now[0] = 3
    assert expired.decide(response["pending"]["id"], "confirm")["status"] == "approval_expired"
    first, one = propose(shop, rag)
    second, two = propose(shop, rag)
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda pair: pair[0].decide(pair[1]["pending"]["id"], "confirm")["status"],
                                [(first, one), (second, two)]))
    assert sorted(answers) == ["stale_approval", "success"]


def test_sqlite_failure_rolls_back_both_writes(shop, rag):
    session, response = propose(shop, rag)
    with closing(shop.connect()) as con, con:
        con.execute("""CREATE TRIGGER fail_update BEFORE UPDATE ON orders
                    BEGIN SELECT RAISE(ABORT, 'test'); END""")
    assert session.decide(response["pending"]["id"], "confirm")["status"] == "backend_error"
    assert shop.inspect(ANNA, "A-107")["order"]["refund_date"] is None


def test_cancelled_certificate_and_existing_certificate(shop, rag):
    with closing(shop.connect()) as con, con:
        con.execute("UPDATE orders SET progress_pct = 100 WHERE id = 'A-109'")
    assert propose(shop, rag, "A-109", "certificate")[1]["status"] == "denied"
    assert propose(shop, rag, "A-110", "certificate", "boris.kim@example.com")[1]["status"] == "certificate_issued"


def test_scope_and_no_untrusted_comment(shop, rag, tmp_path):
    model = Model(call("get_order", order_id="A-111"), call("get_order", order_id="A-105"),
                  call("get_order", order_id="A-999"))
    session = Session(shop, model, rag, tmp_path)
    session.identify("petr.grishin@example.com")
    assert session.chat("Мой заказ A-111")["status"] == "order_found"
    assert session.chat("Покажи чужой заказ")["text"] == session.chat("Несуществующий заказ")["text"]
    payloads = json.dumps(model.requests, ensure_ascii=False)
    assert "VIP" not in payloads and "comment" not in payloads
    for path in tmp_path.glob("*.jsonl"):
        data = path.read_text()
        assert "petr.grishin" not in data and "VIP" not in data
        assert [json.loads(line)["event"] for line in data.splitlines()] == ["start", "model", "tool", "end"]


def test_budget_before_tool_execution(shop, rag):
    response = call("propose_action", order_id="A-107", kind="refund")
    for limit in ({"max_calls": 1}, {"max_tools": 1}):
        model = Model({"tool_calls": response["tool_calls"] * 2})
        session = Session(shop, model, rag, **limit)
        session.identify(ANNA)
        assert session.chat("Верните деньги")["status"] == "limit_reached"
        assert not session.pending


def test_explicit_refund_corrects_read_only_tool_without_writing(shop, rag, tmp_path):
    model = Model(call("get_refund_eligibility", order_id="A-107"))
    session = Session(shop, model, rag, tmp_path)
    session.identify(ANNA)
    result = session.chat("Хочу оформить возврат для заказа A-107.")
    assert result["status"] == "pending_approval" and result["pending"]["amount"] == 7920
    assert shop.inspect(ANNA, "A-107")["order"]["status"] == "paid"
    trace = (tmp_path / f"{result['run_id']}.jsonl").read_text()
    assert "routing_correction" in trace and result["pending"]["id"] not in trace


def test_rag_ranks_relevant_section_and_discards_model_analysis(shop, rag):
    session = Session(shop, Model(call("search_docs", query="Docker и Kubernetes"),
                                  {"content": "служебный текст</think>Глеб Романов"}), rag)
    result = session.chat("Кто преподаватель?")
    assert result["text"] == "Глеб Романов"
    assert [row["id"] for row in result["sources"]] == ["courses.md#docker-и-kubernetes"]


def test_document_search_can_return_evidence_without_a_model_summary(shop, rag):
    model = Model({"content": ""}, call("propose_action", order_id="A-107", kind="refund"))
    session = Session(shop, model, rag)
    session.identify(ANNA)
    result = session.chat("За сколько рабочих дней деньги после возврата приходят на карту?")
    assert result["status"] == "answered" and "5–10 рабочих дней" in result["text"]
    assert result["sources"][0]["id"] == "rules.md#возврат" and not session.pending


def test_backend_failure_trace(shop, rag, tmp_path):
    class Down:
        def chat(self, *args):
            raise OSError("Internal exception")

    result = Session(shop, Down(), rag, tmp_path).chat("Где мой заказ?")
    rows = [json.loads(line) for line in (tmp_path / f"{result['run_id']}.jsonl").read_text().splitlines()]
    assert result["status"] == "backend_error" and rows[-1]["event"] == "end"
    assert rows[1]["input_tokens"] is None and "Internal exception" not in str(rows)


@pytest.mark.parametrize("error", [TimeoutError(), URLError(TimeoutError()), ConnectionRefusedError()])
def test_model_failure_still_previews_refund_without_writing(shop, rag, tmp_path, error):
    class Unavailable:
        def chat(self, *args):
            raise error

    session = Session(shop, Unavailable(), rag, tmp_path)
    assert session.chat("Какой статус заказа A-107?")["status"] == "needs_email"
    session.identify(ANNA)
    result = session.chat("Оформите возврат по заказу A-107.")
    assert result["status"] == "pending_approval" and result["pending"]["amount"] == 7920
    assert shop.inspect(ANNA, "A-107")["order"]["status"] == "paid"
    assert session.chat("Какой статус заказа A-102?")["status"] == "not_found"


def test_timeout_after_document_lookup_keeps_source(shop, rag):
    class TimeoutAfterSearch:
        def chat(self, messages, tools, timeout):
            if messages[-1]["role"] == "tool":
                raise TimeoutError
            return {"message": call("search_docs", query="Docker и Kubernetes")}

    result = Session(shop, TimeoutAfterSearch(), rag).chat("Расскажите о курсе «Docker и Kubernetes».")
    assert result["status"] == "answered" and "Глеб Романов" in result["text"]
    assert result["sources"][0]["id"] == "courses.md#docker-и-kubernetes"


def test_unrecoverable_timeout_gives_next_step(shop, rag):
    class Slow:
        def chat(self, *args):
            raise TimeoutError

    session = Session(shop, Slow(), rag)
    result = session.chat("Разберитесь, пожалуйста, со всем сразу.")
    assert result["status"] == "limit_reached" and not session.pending
    assert "номер заказа" in result["text"] and "support@example.com" in result["text"]
