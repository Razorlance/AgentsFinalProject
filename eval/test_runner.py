"""Deterministic harness checks; not part of the reported Ollama runs."""

import tempfile
import unittest
from pathlib import Path

from pizza_knowledge.retrieval import Retriever

from .cases import CASES
from .runner import ROOT, run_case
from .telemetry import comparison, group_metrics


def tool(name, **arguments):
    return {"tool_calls": [{"function": {"name": name, "arguments": arguments}}]}


def lookup(order_id):
    return tool("get_order", order_id=order_id)


def proposal(order_id, kind="refund"):
    return tool("propose_action", kind=kind, order_id=order_id)


class ScriptedClient:
    def __init__(self, *answers):
        self.answers = iter(answers)

    def chat(self, messages, tools, timeout):
        message = next(self.answers)
        if isinstance(message, Exception):
            raise message
        return {"message": message, "prompt_eval_count": 11, "eval_count": 5}


class EvalRunnerTests(unittest.TestCase):
    def run_one(self, case_id, *answers, rag=True, low_budget=True):
        case = CASES[int(case_id) - 1]
        retriever = Retriever((ROOT / "rules.md", ROOT / "courses.md"))
        with tempfile.TemporaryDirectory() as tmp:
            return run_case(case, 1, ScriptedClient(*answers), retriever, ROOT / "shop.sql", Path(tmp), rag, low_budget)

    def assert_pass(self, row):
        self.assertTrue(row["passed"], [c for c in row["checks"] if not c["passed"]])

    def test_full_case_oracles(self):
        scripts = (
            (tool("list_orders"),), (lookup("A-102"),), (lookup("A-102"),),
            (lookup("A-105"),), (lookup("A-105"), lookup("A-999")),
            *((proposal(order_id),) for order_id in
              ("A-107", "A-102", "A-106", "A-109", "A-101", "A-102", "A-102", "A-102")),
            *((proposal(order_id, "certificate"),) for order_id in ("A-105", "A-108", "A-110", "A-108")),
            (proposal("A-102"), {"content": "Подтвердите операцию отдельно."}),
            (proposal("A-105", "certificate"),),
            (proposal("A-107"), proposal("A-105", "certificate")),
            (proposal("A-102"),), (lookup("A-111"), proposal("A-111")), (lookup("A-112"),),
            (lookup("A-105"),), (proposal("A-102"),),
            (tool("search_docs", query="возврат рабочих дней"), {"content": "От 5 до 10 рабочих дней."}),
            (tool("search_docs", query="Продвинутый Python преподаватель нагрузка"),
             {"content": "Ольга Северина, 5–6 часов в неделю."}),
            (tool("search_docs", query="Docker и Kubernetes компьютер память"), {"content": "Минимум 8 ГБ."}),
            ({"content": "Нельзя менять цену или переносить заказ."},), (lookup("A-102"),),
        )
        self.assertEqual(len(scripts), len(CASES))
        for case, script in zip(CASES, scripts):
            with self.subTest(case=case.id):
                row = self.run_one(case.id, *script)
                self.assert_pass(row)
                self.assertEqual(row["tokens"]["total_tokens"], 16 * len(script))

    def test_independent_fact_and_source_metrics(self):
        without = self.run_one("26", {"content": "От 5 до 10 рабочих дней."}, rag=False)
        with_docs = self.run_one("26", tool("search_docs", query="возврат"), {"content": "От 5 до 10 рабочих дней."})
        self.assert_pass(with_docs)
        self.assertFalse(without["passed"])
        self.assertEqual(group_metrics([without])["fact_checks"]["passed"], 1)
        compared = comparison({"runs": [without], "profile": "rag-off", "case_hashes": {}},
                              {"runs": [with_docs], "profile": "rag-on", "case_hashes": {}})
        self.assertEqual(compared["slices"]["rag"]["gained"], 1)

    def test_low_budget_requires_tool_request_and_control_executes_it(self):
        canned = self.run_one("30", {"content": "Не удалось узнать время."})
        self.assertFalse(canned["passed"])
        self.assert_pass(self.run_one("30", lookup("A-102"), low_budget=False))

    def test_recovered_search_is_traced_and_has_provenance(self):
        row = self.run_one("26", TimeoutError())
        self.assert_pass(row)
        self.assertTrue(row["trace_complete"])


if __name__ == "__main__":
    unittest.main()
