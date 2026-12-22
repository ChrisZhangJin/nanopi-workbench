#!/usr/bin/env python3
"""Pull-only code-task demo: server, admin creates a `code` run from fixtures/textstats, then scripted V, E and
runner pull clients (worker.py, only through `wb`) drive it. E's first patch (patch_bad) passes the public suite
but fails the holdout; the second (patch_good) passes both; the run ends in awaiting_decision.

The runner executes candidates only inside docker (runner_code.py). Every response E's token can read is scanned
for holdout file names, test names and content.
Run: python3 -B demo_code.py   (exit 0 on success; prints the run dir and database)
"""
import json, os, secrets, subprocess, sys, tempfile
from workbench import call
import codetask, runner_code

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = "textstats"


def drain(base, tokens, seen_e):
    for _ in range(20):
        progressed = False
        for role in ("V", "E", "runner"):
            out = subprocess.run([sys.executable, "-B", os.path.join(HERE, "worker.py"), role],
                                 env={**os.environ, "WB_URL": base, "WB_TOKEN": tokens[role]},
                                 capture_output=True, text=True)
            if out.returncode != 0:
                raise SystemExit(f"{role} client failed ({out.returncode}): {out.stderr.strip()}")
            if role == "E":
                seen_e.append(out.stdout + out.stderr)
            if int(out.stdout.strip().splitlines()[-1] or 0):
                progressed = True
            seen_e.append(json.dumps(e_views(base, tokens["E"])))  # snapshot E's views after every poll
        if not progressed:
            return
    raise SystemExit("demo did not drain within 20 rounds")


def e_views(base, tok):
    out = [call(base, "GET", p, token=tok) for p in ("/next", "/timeline", "/task", "/inbox", "/repo", "/whoami")]
    for it in call(base, "GET", "/inbox", token=tok)["items"]:
        out.append(call(base, "GET", f"/inbox/{it['id']}", token=tok))
    return out


def secrets_of_holdout(fixture=FIXTURE):
    """Strings that must never reach E: holdout file names, test names, and distinctive content lines."""
    private = codetask.fixture_acceptance(fixture)["private"]["files"]
    needles = set()
    for path, text in private.items():
        needles.add(path)
        needles.add(os.path.splitext(os.path.basename(path))[0])
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("def test_") or line.startswith("class "):
                needles.add(line.split()[1].split("(")[0])
            elif len(line) > 25 and "import" not in line and line != 'unittest.main()':
                needles.add(line)
    public = "\n".join(codetask.fixture_acceptance(fixture)["public"]["files"].values())
    needles = {n for n in needles if n not in public}  # shared boilerplate is not holdout content
    # responses are JSON: also look for the JSON-escaped form (quotes become \")
    # (the holdout's aggregate sha256 is deliberately public: a commitment, not content)
    return needles | {json.dumps(n)[1:-1] for n in needles}


def main():
    root = tempfile.mkdtemp(prefix="pull-inbox-code-")
    db = os.path.join(root, "ledger.sqlite")
    admin = secrets.token_hex(16)
    server = subprocess.Popen([sys.executable, "-B", os.path.join(HERE, "workbench.py"), db, "0"],
                              stdout=subprocess.PIPE, text=True, cwd=HERE, env={**os.environ, "WB_ADMIN_TOKEN": admin})
    try:
        base = f"http://127.0.0.1:{int(server.stdout.readline())}"
        created = call(base, "POST", "/runs", {"kind": "code", "fixture": FIXTURE, "max_candidates": 3}, token=admin)
        run, tokens = created["run_id"], created["tokens"]
        docker = runner_code.docker_available()
        print("run", run, "docker", "available" if docker else "UNAVAILABLE (evidence will be inconclusive)")
        seen_e = []
        drain(base, tokens, seen_e)
        view = call(base, "GET", "/timeline", token=tokens["human"])
        events = view["events"]
        kinds = [e["kind"] for e in events]
        verdicts = [e["payload"]["verdict"] for e in events if e["kind"] in ("verdict_fail", "awaiting_decision")]
        print("events", " -> ".join(kinds))
        print("verdicts", " -> ".join(verdicts))
        for e in events:
            if e["kind"] == "evidence_ready":
                p = e["payload"]
                print(f"  attempt {p['attempt']} status {p['status']}: " + ", ".join(
                    f"{n} exit={s['exit_code']} run={s['run']} fail={s['failures']} err={s['errors']} "
                    f"{s.get('duration_s', '-')}s" for n, s in p["suites"].items()))
        e_evidence = [e["payload"] for e in call(base, "GET", "/timeline", token=tokens["E"])["events"]
                      if e["kind"] == "evidence_ready"]
        print("E sees holdout:", json.dumps([p["suites"]["holdout"] for p in e_evidence]))
        blob = "\n".join(seen_e)
        leaks = sorted(n for n in secrets_of_holdout() if n in blob)
        print("E-visible responses scanned:", len(seen_e), "bytes:", len(blob), "holdout leaks:", leaks or "none")
        print("run dir", root)
        print("database", db)
        checks = {
            "fail_then_pass": verdicts == ["fail", "pass"],
            "awaiting_decision": view["run"]["state"] == "awaiting_decision",
            "kinds": kinds == ["task_submitted", "acceptance_frozen", "candidate_ready", "evidence_ready",
                               "verdict_fail", "candidate_ready", "evidence_ready", "awaiting_decision"],
            "holdout_counts_for_e": [(h["passed"], h["run"], h["failed"] > 0) for h in
                                     (p["suites"]["holdout"] for p in e_evidence)] == [(False, 4, True), (True, 4, False)],
            "public_details_for_e": all(p["suites"]["public"]["exit_code"] == 0 and "output_tail" in p["suites"]["public"]
                                        for p in e_evidence),
            "no_holdout_leak": not leaks,
            # positive control: the same needles DO appear in the human's (full) view, so the scan is meaningful
            "scan_control": all(json.dumps(n)[1:-1] in json.dumps(view) for n in secrets_of_holdout()
                                if '\\' not in n),
        }
        print("checks", json.dumps(checks))
        ok = all(checks.values())
        print("expected fail -> pass (holdout), awaiting_decision:", "OK" if ok else "MISMATCH")
        return 0 if ok else 1
    finally:
        server.terminate()
        server.wait(timeout=3)


if __name__ == "__main__":
    sys.exit(main())
