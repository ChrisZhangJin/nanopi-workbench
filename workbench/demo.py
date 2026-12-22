#!/usr/bin/env python3
"""Pull-only demo: server, admin run creation, then V/E/runner poll the inbox through `wb`.

The server never launches anything; this script is only the test harness that starts the server
and then runs each polling client as a subprocess (it stands in for the agents' own schedules).
Run: python3 demo.py   (exit 0 when the run ends in awaiting_decision with fail -> pass)
"""
import os, secrets, subprocess, sys, tempfile
from workbench import call

HERE = os.path.dirname(os.path.abspath(__file__))
WB = os.path.join(HERE, "wb")


def client_env(base, token):
    return {**os.environ, "WB_URL": base, "WB_TOKEN": token}


def drain(base, tokens):
    """Poll each role in turn until no role has work; each poll is one worker subprocess."""
    for _ in range(20):
        progressed = False
        for role in ("V", "E", "runner"):
            out = subprocess.run([sys.executable, "-B", os.path.join(HERE, "worker.py"), role],
                                 env=client_env(base, tokens[role]), capture_output=True, text=True)
            if out.returncode != 0:
                raise SystemExit(f"{role} client failed ({out.returncode}): {out.stderr.strip()}")
            if int(out.stdout.strip() or 0):
                progressed = True
        if not progressed:
            return
    raise SystemExit("demo did not drain within 20 rounds")


def main():
    root = tempfile.mkdtemp(prefix="pull-inbox-")
    admin = secrets.token_hex(16)
    env = {**os.environ, "WB_ADMIN_TOKEN": admin}
    server = subprocess.Popen([sys.executable, "-B", os.path.join(HERE, "workbench.py"),
                               os.path.join(root, "ledger.sqlite"), "0"],
                              stdout=subprocess.PIPE, text=True, cwd=HERE, env=env)
    try:
        port = int(server.stdout.readline())
        base = f"http://127.0.0.1:{port}"
        created = call(base, "POST", "/runs", {"task": "add two fixed numbers", "max_candidates": 2}, token=admin)
        run, tokens = created["run_id"], created["tokens"]
        call(base, "POST", "/say", {"text": "Please verify the fixed-number task.", "key": "h1"},
             token=tokens["human"])
        drain(base, tokens)
        view = call(base, "GET", "/timeline", token=tokens["human"])
        verdicts = [e["payload"]["verdict"] for e in view["events"] if "verdict" in e["payload"]]
        kinds = [e["kind"] for e in view["events"]]
        print("run", run, "state", view["run"]["state"], "candidates", view["run"]["candidates"])
        print("verdicts", " -> ".join(verdicts))
        print("events", " -> ".join(kinds))
        print("database", os.path.join(root, "ledger.sqlite"))
        expected_kinds = ["task_submitted", "chat", "acceptance_frozen", "candidate_ready", "evidence_ready",
                          "verdict_fail", "candidate_ready", "evidence_ready", "awaiting_decision"]
        ok = verdicts == ["fail", "pass"] and kinds == expected_kinds and view["run"]["state"] == "awaiting_decision"
        print("expected fail -> pass, awaiting_decision:", "OK" if ok else "MISMATCH")
        return 0 if ok else 1
    finally:
        server.terminate()
        server.wait(timeout=3)


if __name__ == "__main__":
    sys.exit(main())
