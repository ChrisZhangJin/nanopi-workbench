#!/usr/bin/env python3
"""Flywheel workflow demo (flywheel-v1): server, admin creates a workflow `code` run from fixtures/durafmt, then the
scripted V, E and runner pull clients (worker.py, only through `wb`) drive it.

Attempt 1 (patch_bad) passes the public suite and fails the holdout -> verdict fail with a public summary. E then
posts a new plan_ready that cites the attempt-1 evidence_seq, and attempt 2 (patch_good) passes both suites ->
verdict pass ("all suites pass"). Every E-visible response is scanned for holdout names and content.
Run: python3 -B demo_durafmt.py   (exit 0 only if every check holds; prints the run dir and database)
"""
import json, os, secrets, subprocess, sys, tempfile
from workbench import call
import runner_code
from demo_code import drain, e_views, secrets_of_holdout

HERE = os.path.dirname(os.path.abspath(__file__))
WORKFLOW = "flywheel-v1"
FIXTURE = "durafmt"
os.environ.pop("WB_LARK_WEBHOOK_URL", None)


def main():
    root = tempfile.mkdtemp(prefix="pull-inbox-durafmt-")
    db = os.path.join(root, "ledger.sqlite")
    admin = secrets.token_hex(16)
    server = subprocess.Popen([sys.executable, "-B", os.path.join(HERE, "workbench.py"), db, "0"],
                              stdout=subprocess.PIPE, text=True, cwd=HERE, env={**os.environ, "WB_ADMIN_TOKEN": admin})
    try:
        base = f"http://127.0.0.1:{int(server.stdout.readline())}"
        created = call(base, "POST", "/runs",
                       {"kind": "code", "fixture": FIXTURE, "max_candidates": 3, "workflow": WORKFLOW}, token=admin)
        run, tokens = created["run_id"], created["tokens"]
        docker = runner_code.docker_available()
        print("run", run, "workflow", WORKFLOW, "docker", "available" if docker else "UNAVAILABLE (evidence will be inconclusive)")
        seen_e = []
        drain(base, tokens, seen_e)
        events = call(base, "GET", "/timeline", token=tokens["human"])["events"]
        view = call(base, "GET", "/timeline", token=tokens["human"])
        kinds = [e["kind"] for e in events]
        print("events", " -> ".join(kinds))

        plans = [e for e in events if e["kind"] == "plan_ready"]
        evidence = [e for e in events if e["kind"] == "evidence_ready"]
        verdicts = [e for e in events if e["kind"] in ("verdict_fail", "awaiting_decision")]
        for p in plans:
            pl = p["payload"]
            print(f"  E plan seq {p['seq']} attempt {pl['attempt']} evidence_seq {pl.get('evidence_seq')}: "
                  f"hypothesis={pl['plan']['hypothesis']!r}")
        for e in evidence:
            p = e["payload"]
            print(f"  evidence seq {e['seq']} attempt {p['attempt']} status {p['status']}: " + ", ".join(
                f"{n} exit={s['exit_code']} run={s['run']} fail={s['failures']}" for n, s in p["suites"].items()))
        verdict_lines = []
        for e in verdicts:
            p = e["payload"]
            ev_seq = p["for_e"]["evidence_seq"]
            attempt = next((x["payload"]["attempt"] for x in evidence if x["seq"] == ev_seq), None)
            line = {"seq": e["seq"], "attempt": attempt, "verdict": p["verdict"], "pass_rule": p.get("pass_rule"),
                    "reasons": p.get("reasons", []), "summary": p.get("summary")}
            verdict_lines.append(line)
            print("verdict", json.dumps(line, ensure_ascii=False, sort_keys=True))
        final = next((e for e in evidence[-1:]), None)
        if final:
            s = final["payload"]["suites"]
            print("all suites pass evidence (final attempt): " + "; ".join(
                f"{n} exit_code={v['exit_code']} run={v['run']}" for n, v in s.items()))

        e_evidence = [e["payload"] for e in call(base, "GET", "/timeline", token=tokens["E"])["events"]
                      if e["kind"] == "evidence_ready"]
        blob = "\n".join(seen_e)
        leaks = sorted(n for n in secrets_of_holdout(FIXTURE) if n in blob)
        print("E-visible responses scanned:", len(seen_e), "bytes:", len(blob), "holdout leaks:", leaks or "none")
        print("run dir", root)
        print("database", db)

        plan_seqs = [p["seq"] for p in plans]
        cand_seqs = [e["seq"] for e in events if e["kind"] == "candidate_ready"]
        checks = {
            "fail_then_pass": [v["verdict"] for v in verdict_lines] == ["fail", "pass"],
            "awaiting_decision": view["run"]["state"] == "awaiting_decision",
            "kinds": kinds == ["task_submitted", "acceptance_frozen", "plan_ready", "candidate_ready", "evidence_ready",
                               "verdict_fail", "plan_ready", "candidate_ready", "evidence_ready", "awaiting_decision"],
            "plans_per_attempt": [p["payload"]["attempt"] for p in plans] == [1, 2],
            "plan_before_candidate": len(plan_seqs) == 2 and plan_seqs[0] < cand_seqs[0] and plan_seqs[1] < cand_seqs[1],
            "retry_cites_evidence": (plans[1]["payload"].get("evidence_seq") == evidence[0]["seq"]
                                     if len(plans) == 2 and evidence else False),
            "plans_differ": len(plans) == 2 and plans[0]["payload"]["plan"] != plans[1]["payload"]["plan"],
            "verdict_pass_rule": all(v["pass_rule"] == "all suites pass" for v in verdict_lines) and bool(verdict_lines),
            "verdict_summaries": all(isinstance(v["summary"], str) and v["summary"] for v in verdict_lines),
            "holdout_counts_for_e": [(h["passed"], h["run"], h["failed"] > 0) for h in
                                     (p["suites"]["holdout"] for p in e_evidence)] == [(False, 4, True), (True, 4, False)],
            "no_holdout_leak": not leaks,
            "scan_control": all(json.dumps(n)[1:-1] in json.dumps(view) for n in secrets_of_holdout(FIXTURE)
                                if '\\' not in n),
        }
        print("checks", json.dumps(checks, sort_keys=True))
        ok = all(checks.values())
        print("expected fail -> new plan -> pass (holdout), pass_rule all suites pass:", "OK" if ok else "MISMATCH")
        return 0 if ok else 1
    finally:
        server.terminate()
        server.wait(timeout=3)


if __name__ == "__main__":
    sys.exit(main())
