#!/usr/bin/env python3
"""Synthetic isolated dashboard server for the Playwright check: temp DB, loopback only, no Lark, no real tokens."""
import json, os, secrets, sys, tempfile, threading, time
from http.server import ThreadingHTTPServer
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
os.environ.pop("WB_LARK_WEBHOOK_URL", None)
import codetask, runner_code, workbench  # noqa: E402
from workbench import Ledger  # noqa: E402
runner_code.docker_available = lambda: False
PATCH_BAD = open(os.path.join(HERE, "fixtures/textstats/scripted/patch_bad.diff")).read()
PLAN = {"hypothesis": "h", "approach": "a", "verification": "v"}

def evidence(attempt, patch, base, verdict):
    def suite(run, failures):
        return {"status": "ok", "exit_code": int(bool(failures)), "run": run, "failures": failures,
                "errors": 0, "skipped": 0, "duration_s": 0.5, "timed_out": False,
                "output_sha256": "ab" * 32, "output_bytes": 100,
                "output_tail": "FAIL: test_ties_are_alphabetical (test_holdout_edges)" if failures else "OK"}
    return {"status": "ok", "candidate_sha256": codetask.sha256_text(patch), "attempt": attempt,
            "base_sha256": base, "acceptance_sha256": {"public": "p", "holdout": "h"},
            "runner_version": "t", "isolation": {"mode": "docker"},
            # Multiple subtests can fail in a single case.
            "suites": {"public": suite(3, 0), "holdout": suite(4, 9 if verdict == "fail" else 0)}}

REPLY = '<img src=x onerror="window.__xss=1">'  # must reach the page as plain text

def gated_run(L, label, decision, cap, workflow):
    c = L.create(None, cap, "code", "textstats", workflow=workflow, human_gate="v_relay")
    t, key = c["tokens"], f"gate-{label}"
    acc_payload = codetask.fixture_acceptance("textstats")
    if workflow:
        acc_payload["plan"] = {"strategy": "s", "criteria": "c"}
    L.transition(t["V"], "acceptance_frozen", acc_payload, f"{key}-f")
    item = L.next(t["E"])["item"]["id"]
    if workflow:
        L.transition(t["E"], "plan_ready", {"attempt": 1, "plan": PLAN}, f"item-{item}-plan")
    b, sha = L.repo(t["E"])["sha256"], codetask.sha256_text(PATCH_BAD)
    L.transition(t["E"], "candidate_ready", {"attempt": 1, "patch": PATCH_BAD, "sha256": sha,
                 "base_sha256": b}, f"item-{item}")
    L.transition(t["runner"], "evidence_ready", evidence(1, PATCH_BAD, b, "pass"), f"{key}-ev")
    L.transition(t["V"], "verdict", {"verdict": "pass", "summary": "public ok", "reasons": []}, f"{key}-v")
    if decision:
        L.transition(t["V"], "human_decision", {"decision": decision, "human_reply": f"{label} {REPLY}",
                     "reason": "" if decision == "adopt" else f"原因-{label}", "candidate_sha256": sha}, f"{key}-d")
    return {"run": c["run_id"], "observer": c["observer_token"]}

def main():
    d = tempfile.mkdtemp(prefix="a19-ui-")
    admin = secrets.token_urlsafe(24)
    L = Ledger(os.path.join(d, "u.sqlite"), admin_token=admin)
    workbench.Handler.ledger = L
    workbench.Handler.admin_token = admin
    srv = ThreadingHTTPServer(("127.0.0.1", 0), workbench.Handler)
    out = {"admin": admin, "base": f"http://127.0.0.1:{srv.server_address[1]}", "runs": {}}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for label, verdict in (("fail_pending", "fail"), ("fail_planned", "fail"), ("pass_round", "pass")):
        c = L.create(None, 3, "code", "textstats", workflow="flywheel-v1")
        t = c["tokens"]
        L.transition(t["V"], "acceptance_frozen", {**codetask.fixture_acceptance("textstats"),
                     "plan": {"strategy": "s", "criteria": "c"}}, f"{label}-f")
        acc = L.next(t["E"])["item"]
        L.transition(t["E"], "plan_ready", {"attempt": 1, "plan": PLAN}, f"item-{acc['id']}-plan")
        b = L.repo(t["E"])["sha256"]
        L.transition(t["E"], "candidate_ready", {"attempt": 1, "patch": PATCH_BAD,
                     "sha256": codetask.sha256_text(PATCH_BAD), "base_sha256": b}, f"item-{acc['id']}")
        L.transition(t["runner"], "evidence_ready", evidence(1, PATCH_BAD, b, verdict), f"{label}-ev1")
        L.transition(t["V"], "verdict", {"verdict": verdict, "summary": "public ok",
                     "reasons": ["holdout ties wrong"] if verdict == "fail" else []}, f"{label}-v1")
        if label == "fail_planned":  # attempt-2 plan cites the latest evidence_ready seq: retry edge goes live
            seq = [e["seq"] for e in L.timeline(t["E"])["events"] if e["kind"] == "evidence_ready"][-1]
            L.transition(t["E"], "plan_ready", {"attempt": 2, "plan": {**PLAN, "changes": "c"}, "evidence_seq": seq},
                         f"{label}-plan2")
        out["runs"][label] = {"run": c["run_id"], "observer": c["observer_token"]}
    # human_gate runs, kept apart from "runs" (dashboard_privacy_check.js iterates that map)
    out["gated"] = {label: gated_run(L, label, *cfg) for label, cfg in {
        "pending": (None, 3, "flywheel-v1"), "adopted": ("adopt", 3, "flywheel-v1"),
        "rejected": ("reject", 1, None), "decision_rejected": ("reject", 3, "flywheel-v1")}.items()}
    path = "/tmp/ui-synth-tokens.json"
    with open(path, "w") as f:
        json.dump(out, f)
    os.chmod(path, 0o600)
    print(json.dumps({"base": out["base"], "runs": list(out["runs"])}), flush=True)
    while True:
        time.sleep(3600)

if __name__ == "__main__":
    main()
