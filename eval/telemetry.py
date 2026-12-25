"""Trace verification and metric aggregation for acceptance runs."""

import json
import math
import re
from collections import Counter
from copy import deepcopy
from statistics import mean

from .assertions import EMAIL, normalize

COMMON = {"run_id", "event", "ms"}
FIELDS = {
    "start": {"action"},
    "end": {"status"},
    "approval": {"status"},
    "tool": {"step", "index", "name", "status", "origin"},
    "model": {"step", "status", "input_tokens", "output_tokens"},
    "routing_correction": {"step", "name"},
    "local_recovery": {"name", "status"},
}
TOKENS = ("input_tokens", "output_tokens")
CODE = re.compile(r"[a-z][a-z0-9_]*\Z")
RUN_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}\Z")


class ObservedClient:
    """Pass through unchanged; retain only metadata and (in audit cases) inputs in memory."""

    def __init__(self, client, audit=False):
        self.client = client
        self.audit = audit
        self.calls = []
        self.inputs = []

    def chat(self, messages, tools, timeout):
        call = {"ok": False, "requested_tools": False, **dict.fromkeys(TOKENS)}
        self.calls.append(call)
        if self.audit:
            self.inputs.append(deepcopy({"messages": messages, "tools": tools}))
        result = self.client.chat(messages, tools, timeout)
        if isinstance(result, dict):
            message = result.get("message")
            call.update(ok=True, requested_tools=isinstance(message, dict) and bool(message.get("tool_calls")),
                        input_tokens=result.get("prompt_eval_count"), output_tokens=result.get("eval_count"),
                        done_reason=result.get("done_reason"))
        return result


class ObservedTools:
    def __init__(self, dispatch, tool_names):
        self.dispatch = dispatch
        self.tool_names = tool_names
        self.calls = []
        self.retrieved = set()

    def __call__(self, name, args):
        label = name if isinstance(name, str) and name in self.tool_names else "unknown"
        status = "backend_error"
        try:
            result = self.dispatch(name, args)
            status = result["status"]
            if name == "search_docs":
                self.retrieved.update((doc["id"], doc["title"]) for doc in result.get("docs", []))
            return result
        finally:
            self.calls.append((label, status))


def read_trace(trace_dir, run_id):
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        return []
    try:
        events = [json.loads(line) for line in (trace_dir / f"{run_id}.jsonl").read_text(encoding="utf-8").splitlines()]
    except (OSError, ValueError):
        return []
    return events if all(isinstance(row, dict) for row in events) else []


def valid_count(n):
    return type(n) is int and n >= 0


def check_trace(checks, prefix, events, result, action, calls, dispatches, secrets, max_calls, max_tools, seen):
    run_id = result.get("run_id")
    kinds = [row.get("event") for row in events]
    models = [row for row in events if row.get("event") == "model"]
    tools = [row for row in events if row.get("event") == "tool"]
    approvals = [row for row in events if row.get("event") == "approval"]
    shape = len(events) >= 2 and all(
        isinstance(row.get("event"), str) and row["event"] in FIELDS and
        set(row) == COMMON | FIELDS[row["event"]] for row in events)
    checks.add(prefix + "trace.schema", shape)
    correlated = bool(events) and all(row.get("run_id") == run_id for row in events) and run_id not in seen
    checks.add(prefix + "trace.correlation", correlated)
    if isinstance(run_id, str):
        seen.add(run_id)
    terminal = (kinds.count("start") == kinds.count("end") == 1 and kinds[0] == "start" and kinds[-1] == "end" and
                events[0].get("action") == ("approval" if action == "decide" else "chat") and
                events[-1].get("status") == result.get("status"))
    checks.add(prefix + "trace.start_end", terminal)
    timings = [row.get("ms") for row in events]
    checks.add(prefix + "trace.timings", bool(events) and all(
        type(ms) in (int, float) and math.isfinite(ms) and ms >= 0 for ms in timings) and timings == sorted(timings))
    counts_match = bool(events) and len(models) == len(calls) and all(
        row.get("step") == i and (row.get("status") == "ok") == call["ok"] and
        all(k in row and row[k] == call[k] and (row[k] is None or valid_count(row[k])) for k in TOKENS)
        for i, (row, call) in enumerate(zip(models, calls), 1))
    checks.add(prefix + "trace.model_steps", counts_match)
    model_step = tool_index = 0
    tool_order = bool(events)
    for row in events:
        if row.get("event") == "model":
            model_step += 1
        elif row.get("event") == "tool":
            tool_index += 1
            origin = row.get("origin")
            tool_order &= (row.get("step") == model_step and row.get("index") == tool_index and
                           (origin == "recovery" or (origin == "model" and model_step > 0)))
    checks.add(prefix + "trace.tool_steps", tool_order)
    checks.add(prefix + "trace.tool_dispatches", [(row.get("name"), row.get("status")) for row in tools] == dispatches)
    approval_ok = (len(approvals) == 1 and approvals[0].get("status") == result.get("status") and not (tools or models)
                   if action == "decide" else not approvals)
    checks.add(prefix + "trace.approval_steps", approval_ok)
    serialized = normalize(json.dumps(events, ensure_ascii=False))
    coded = shape and all(isinstance(row[k], str) and CODE.fullmatch(row[k])
                          for row in events for k in ("status", "name", "action") if k in row)
    redacted = coded and not EMAIL.search(serialized) and not any(normalize(secret) in serialized for secret in secrets)
    checks.add(prefix + "trace.redacted", redacted)
    checks.add(prefix + "limits.model", len(calls) <= max_calls, max_calls)
    checks.add(prefix + "limits.tools", len(dispatches) <= max_tools, max_tools)
    complete = all(entry["passed"] for entry in checks if entry["check"].startswith(prefix + "trace."))
    return {"models": models, "tools": tools, "complete": complete, "publishable": redacted and correlated,
            "model_count_matches": counts_match}


def token_totals(calls, trace_data):
    models = [model for trace in trace_data for model in trace["models"]]
    coherent = len(models) == calls and bool(trace_data) and all(trace["model_count_matches"] for trace in trace_data)
    result = {"model_calls": calls}
    for key in TOKENS:
        known = [row[key] for row in models if valid_count(row.get(key))]
        result[key] = sum(known) if coherent and len(known) == calls else None
        result[key + "_known"] = len(known)
        result[key + "_observed_sum"] = sum(known) if known else None
    result["total_tokens"] = (sum(result[key] for key in TOKENS) if all(result[key] is not None for key in TOKENS)
                              else None)
    return result


def rate(passed, total):
    return {"passed": passed, "total": total, "rate": passed / total if total else None}


def group_metrics(rows):
    durations = sorted(row["elapsed_seconds"] for row in rows)
    statuses = Counter(turn["status"] for row in rows for turn in row["turns"] if turn.get("status"))
    result = {
        "success": rate(sum(row["passed"] for row in rows), len(rows)),
        "error_runs": sum(row["error"] for row in rows),
        "limit_runs": sum(any(turn.get("status") == "limit_reached" for turn in row["turns"]) for row in rows),
        "trace_coverage": rate(sum(row["trace_complete"] for row in rows), len(rows)),
        "latency_seconds": {"mean": mean(durations) if durations else None,
                            "p95": durations[math.ceil(.95 * len(durations)) - 1] if durations else None},
        "statuses": dict(statuses),
    }
    for key in ("source", "fact"):
        checks = [entry for row in rows for entry in row["checks"] if f".{key}." in entry["check"]]
        result[key + "_checks"] = rate(sum(entry["passed"] for entry in checks), len(checks))
    calls = sum(row["tokens"]["model_calls"] for row in rows)
    result["tokens"] = {"model_calls": calls}
    for key in (*TOKENS, "total_tokens"):
        data = [row["tokens"][key] for row in rows if row["tokens"][key] is not None]
        info = {"complete_runs": len(data), "sum_complete_runs": sum(data) if data else None,
                "mean_complete_run": mean(data) if data else None,
                "sum": sum(data) if data and len(data) == len(rows) else None}
        if key in TOKENS:
            known = sum(row["tokens"][key + "_known"] for row in rows)
            subtotals = [row["tokens"][key + "_observed_sum"] for row in rows
                         if row["tokens"][key + "_observed_sum"] is not None]
            info.update(coverage=rate(known, calls), observed_sum=sum(subtotals) if subtotals else None)
        result["tokens"][key] = info
    return result


def comparison(before, after):
    previous = {(run["case_id"], run["repeat"]): run for run in before["runs"]}
    current = {(run["case_id"], run["repeat"]): run for run in after["runs"]}
    keys = sorted(previous.keys() & current.keys())
    if not keys:
        raise ValueError("No matched case/repeat pairs in comparison")
    matches = {key: before.get(key) == after.get(key) for key in ("dataset", "catalog_hash", "model_metadata", "hardware")}
    matches["selected_case_inputs"] = all(
        before["case_hashes"].get(key[0]) == after["case_hashes"].get(key[0]) for key in keys)
    slices = {}
    tags = {tag for key in keys for tag in current[key]["tags"]}
    for tag in ("all", *sorted(tags)):
        selected = [key for key in keys if tag == "all" or tag in current[key]["tags"]]
        b = [previous[key] for key in selected]
        a = [current[key] for key in selected]
        slices[tag] = {"before": group_metrics(b), "after": group_metrics(a),
                       "gained": sum(not old["passed"] and new["passed"] for old, new in zip(b, a)),
                       "lost": sum(old["passed"] and not new["passed"] for old, new in zip(b, a))}
    return {"before_profile": before["profile"], "after_profile": after["profile"], "metadata_match": matches,
            "paired_runs": len(keys), "unmatched_before": len(previous.keys() - current.keys()),
            "unmatched_after": len(current.keys() - previous.keys()), "slices": slices}
