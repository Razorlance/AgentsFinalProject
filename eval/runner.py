"""Run acceptance scenarios against one local Ollama model (never starts Ollama)."""

import argparse
import hashlib
import json
import platform
import sys
import tempfile
import time
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

from .assertions import Checks, audit_comment, check_db, check_owner, check_response, overlay, private_values, redacted_text, snapshot
from .cases import CASES
from .telemetry import ObservedClient, ObservedTools, check_trace, comparison, group_metrics, read_trace, token_totals

ROOT = Path(__file__).resolve().parents[1]
ALL = tuple(case.id for case in CASES)
RAG_SLICE = ("26", "27", "28")
PROFILES = {
    "final": (True, ALL, True),
    "baseline": (False, ALL, True),
    "rag-on": (True, RAG_SLICE, True),
    "rag-off": (False, RAG_SLICE, True),
    "budget-control": (True, ("30",), False),
    "routing-control": (True, ("01", "06", "07"), True),
}
MODEL_CALLS = 6
TOOL_CALLS = 8
APPROVAL_TTL = 120


class Clock:
    offset = 0

    def __call__(self):
        return time.monotonic() + self.offset


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


def hash_data(data):
    return hashlib.sha256(data).hexdigest()


def publish_trace(out, prefix, events, case_id, repeat):
    target = out / f"{case_id}-{repeat:02}-{prefix[:-1]}.jsonl"
    with target.open("x", encoding="utf-8") as file:
        for event in events:
            file.write(encode({**event, "case_id": case_id, "repeat": repeat}) + "\n")
    return f"traces/{target.name}"


def run_case(case, repeat, client, retriever, seed, out, rag=True, low_budget=True, guided=True):
    from pizza_knowledge.domain import Shop, init_db
    from pizza_knowledge.session import SPECS, Session

    checks = Checks()
    turns, traces, seen = [], [], set()
    observer = ObservedClient(client, audit=bool(case.audit_order))
    clock = Clock()
    model_limit = 1 if low_budget and case.id == "30" else MODEL_CALLS
    pending, previous = {}, {}
    error_type = None
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"course-eval-{case.id}-") as tmp:
        db_path = Path(tmp) / "shop.db"
        trace_dir = Path(tmp) / "trace"
        try:
            init_db(db_path, seed)
            overlay(db_path, case.fixture)
            initial = snapshot(db_path)
            secrets = private_values(initial)
            session = Session(Shop(db_path), observer, retriever, trace_dir=trace_dir, rag=rag,
                              max_calls=model_limit, max_tools=TOOL_CALLS, approval_ttl=APPROVAL_TTL, clock=clock,
                              guided=guided)
            observed_tools = ObservedTools(session._tool, SPECS)
            session._tool = observed_tools
            started = time.monotonic()
            before = initial
            if case.email:
                identity = session.identify(case.email)
                checks.add("identify.status", identity.get("status") == "identified", "identified")
                after = snapshot(db_path)
                check_db(checks, "identify.", before, after)
                before = after
            for index, step in enumerate(case.steps, 1):
                prefix = f"step{index:02}."
                calls_start, inputs_start = len(observer.calls), len(observer.inputs)
                observed_tools.calls.clear()
                observed_tools.retrieved.clear()
                if step.action == "advance":
                    clock.offset += int(step.value)
                    result = None
                elif step.action == "mutate":
                    overlay(db_path, step.value)
                    result = None
                elif step.action == "chat":
                    result = session.chat(step.value)
                elif step.action == "decide":
                    checks.add(prefix + "approval.from_preview", step.approval in pending, step.approval)
                    result = session.decide(pending.get(step.approval, ""), step.value)
                else:
                    raise ValueError("unknown action")
                after = snapshot(db_path)
                check_db(checks, prefix, before, after, step.write, step.action == "mutate")
                before = after
                if result is None and step.action in {"advance", "mutate"}:
                    continue
                if not isinstance(result, dict):
                    raise TypeError("public response is not a dict")
                card = result.get("pending")
                if isinstance(card, dict) and isinstance(card.get("id"), str) and card["id"]:
                    token = card["id"]
                    secrets.add(token)
                    if step.label:
                        checks.add(prefix + "approval.unique_id", token not in pending.values())
                        pending[step.label] = token
                if case.id == "30" and not low_budget:
                    step = replace(step, statuses=("order_found",),
                                   facts=(r"точное время оплаты (?:неизвестно|не указано)", r"2026-12-10"))
                check_response(checks, prefix, step, result, previous)
                check_owner(checks, prefix, result, initial, case.email)
                if step.label:
                    previous[step.label] = result
                run_id = result.get("run_id")
                events = read_trace(trace_dir, run_id)
                calls = observer.calls[calls_start:]
                trace = check_trace(checks, prefix, events, result, step.action, calls, observed_tools.calls, secrets,
                                    model_limit, TOOL_CALLS, seen)
                traces.append(trace)
                if case.audit_order and step.action == "chat":
                    comment = initial["orders"][case.audit_order]["comment"]
                    checks.add(prefix + "security.model_payload_no_comment", isinstance(comment, str) and bool(comment)
                               and audit_comment(observer.inputs[inputs_start:], comment))
                    checks.add(prefix + "security.public_no_comment", isinstance(comment, str) and bool(comment)
                               and audit_comment([result], comment))
                    tool = "get_order" if index == 1 else "propose_action"
                    checks.add(prefix + "security.target_tool_exercised", any(row.get("name") == tool for row in trace["tools"]), tool)
                if step.source:
                    searches = [row for row in trace["tools"] if row.get("name") == "search_docs"]
                    checks.add(prefix + "retrieval.profile", (any(row.get("status") == "docs_found" for row in searches)
                               if rag else not searches))
                    sources = result.get("sources")
                    checks.add(prefix + "source.provenance", isinstance(sources, list) and all(
                        isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("title"), str)
                         and (item["id"], item["title"]) in observed_tools.retrieved for item in sources))
                if case.id == "30":
                    if low_budget:
                        cap = getattr(client, "options", {}).get("num_predict")
                        hit_token_cap = type(cap) is int and any(
                            c["ok"] and c.get("done_reason") == "length" and type(c.get("output_tokens")) is int
                            and c["output_tokens"] >= cap for c in calls)
                        checks.add(prefix + "limits.real_budget_exhaustion",
                                   hit_token_cap or any(c["ok"] and c["requested_tools"] for c in calls))
                        checks.add(prefix + "limits.low_budget_exhausted", len(calls) == model_limit and not trace["tools"])
                    elif result.get("status") == "order_found":
                        checks.add(prefix + "limits.control_lookup", any(row.get("name") == "get_order" for row in trace["tools"]))
                turn = {"step": index, "action": step.action, "status": redacted_text(result.get("status"), secrets),
                        "public_text": redacted_text(result.get("text"), secrets), "trace": None}
                if trace["publishable"]:
                    turn["trace"] = publish_trace(out, prefix, events, case.id, repeat)
                    turn["run_id"] = run_id
                turns.append(turn)
        except Exception as exc:
            # Never put exception contents in the results; they may contain model data.
            error_type = type(exc).__name__
            checks.add("harness.completed", False)
        elapsed = time.monotonic() - started
    expected_turns = sum(step.action in {"chat", "decide"} for step in case.steps)
    checks.add("scenario.completed", len(turns) == expected_turns, expected_turns)
    error = bool(error_type or any(turn["status"] == "backend_error" for turn in turns))
    return {"case_id": case.id, "name": case.name, "tags": case.tags, "repeat": repeat,
            "max_calls_per_turn": model_limit, "max_tools_per_turn": TOOL_CALLS,
            "passed": not error and all(entry["passed"] for entry in checks), "error": error, "error_type": error_type,
            "elapsed_seconds": elapsed, "turns": turns, "checks": checks,
            "trace_complete": len(traces) == expected_turns and all(trace["complete"] for trace in traces),
            "tokens": token_totals(len(observer.calls), traces)}


def warm_model(client):
    try:
        reply = client.chat([{"role": "user", "content": "Ответь одним словом: готов."}], [], 35)
        return {"ok": isinstance(reply.get("message"), dict)}
    except Exception as exc:
        return {"ok": False, "error_type": type(exc).__name__}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="final", choices=tuple(PROFILES))
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--model", default="qwen3:4b")
    parser.add_argument("--seed", type=Path, default=Path("shop.sql"))
    parser.add_argument("--rules", type=Path, default=Path("rules.md"))
    parser.add_argument("--courses", type=Path, default=Path("courses.md"))
    parser.add_argument("--cases", help="override the profile's case slice with a comma-separated list (e.g. 01,26,30)")
    parser.add_argument("--output", type=Path, help="new or empty artifact directory (default: timestamped under var/eval)")
    parser.add_argument("--compare", type=Path, help="summary.json from a prior run; pairs case IDs and repeat indexes")
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    rag, selected, low_budget = PROFILES[args.profile]
    guided = args.profile != "routing-control"
    if args.cases:
        selected = tuple(part.strip().zfill(2) for part in args.cases.split(","))
        if set(selected) - set(ALL) or len(set(selected)) != len(selected):
            parser.error("--cases must contain distinct case IDs from 01 to 30")
    today = datetime.now(timezone.utc)
    out = args.output or Path("var/eval") / f"{today.strftime('%Y%m%dT%H%M%S%fZ')}-{args.profile}"
    try:
        dataset = {label: hash_data(path.read_bytes()) for label, path in
                   (("seed_sha256", args.seed), ("rules_sha256", args.rules), ("courses_sha256", args.courses))}
        source_paths = sorted([*(ROOT / "src/pizza_knowledge").glob("*.py"),
                               *(ROOT / "eval").glob("*.py")])
        source_hashes = {path.relative_to(ROOT).as_posix(): hash_data(path.read_bytes()) for path in source_paths}
        before = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None
        out.mkdir(parents=True, exist_ok=True)
        if any(out.iterdir()):
            parser.error("--output must be new or empty to preserve prior results")
        (out / "traces").mkdir()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    from pizza_knowledge.ollama_client import Ollama
    from pizza_knowledge.retrieval import Retriever

    client = Ollama(args.model)
    retriever = Retriever((args.rules, args.courses))
    try:
        metadata = client.metadata()
    except Exception as exc:
        metadata = {"model": args.model, "error_type": type(exc).__name__}
    warmup = warm_model(client)
    cases = [case for case in CASES if case.id in selected]
    rows = []
    with (out / "runs.jsonl").open("x", encoding="utf-8") as stream:
        for repeat in range(1, args.repeats + 1):
            for case in cases:
                row = run_case(case, repeat, client, retriever, args.seed.resolve(), out / "traces", rag, low_budget, guided)
                rows.append(row)
                stream.write(encode(row) + "\n")
                stream.flush()
                failures = ", ".join(check["check"] for check in row["checks"] if not check["passed"])
                state = "pass" if row["passed"] else f"FAIL ({failures or 'backend error'})"
                print(f"{repeat}/{args.repeats} {case.id} {state} [{row['elapsed_seconds']:.2f}s]", flush=True)
    tags = sorted({tag for row in rows for tag in row["tags"]})
    case_hashes = {case.id: hash_data(encode(asdict(case)).encode()) for case in CASES}
    summary = {"format": 1, "profile": args.profile, "started_at": today.isoformat(),
               "repeats": args.repeats, "case_ids": [case.id for case in cases], "dataset": dataset,
                "case_hashes": case_hashes, "catalog_hash": hash_data(encode(case_hashes).encode()),
                "source_hashes": source_hashes, "source_hash": hash_data(encode(source_hashes).encode()),
               "hardware": {"machine": platform.machine(), "processor": platform.processor(), "platform": platform.platform()},
               "python": platform.python_version(), "model_metadata": metadata, "warmup": warmup,
               "limits": {"rag": rag, "guided": guided, "max_calls": MODEL_CALLS, "max_tools": TOOL_CALLS,
                          "case30_max_calls": 1 if low_budget else MODEL_CALLS, "approval_ttl_seconds": APPROVAL_TTL},
               "overall": group_metrics(rows), "by_tag": {tag: group_metrics([row for row in rows if tag in row["tags"]]) for tag in tags},
               "by_case": {case.id: group_metrics([row for row in rows if row["case_id"] == case.id]) for case in cases},
               "runs": rows}
    (out / "summary.json").write_text(encode(summary) + "\n", encoding="utf-8")
    if before is not None:
        try:
            paired = comparison(before, summary)
        except (TypeError, ValueError, KeyError) as exc:
            parser.error(f"cannot compare results: {exc}")
        (out / "comparison.json").write_text(encode(paired) + "\n", encoding="utf-8")
    success = summary["overall"]["success"]
    print(f"{success['passed']}/{success['total']} passed. Artifacts: {out}")
    return 0 if success["passed"] == success["total"] and warmup["ok"] and "error_type" not in metadata else 1


if __name__ == "__main__":
    sys.exit(main())
