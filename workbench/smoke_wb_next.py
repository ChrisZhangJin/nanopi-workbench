#!/usr/bin/env python3
"""Isolated wb-next interruption smoke: a temporary DB, a loopback server and real ./wb subprocesses.

No live tokens or services: the admin token is a random local value, the server binds 127.0.0.1:0 and the
temporary directory is removed at the end. Lark is never contacted (no webhook is configured).

Usage: python3 smoke_wb_next.py [--raw] [--fixture NAME]   (default fixture: textstats)
  --raw  after PASS, print the verbatim stdout of every `wb next` call (labelled by stage), plus the stderr of the
         forced 409. Output is checked to contain no admin or role token before it is printed.

Scenario (textstats, workflow flywheel-v1):
  Run A (crash/chat):
  1. V freezes acceptance; E runs `wb next` and gets the E2 contract.
  2. E posts plan_ready (attempt 1); E's item stays open and `wb next` still returns it with the E3 contract.
  3. E submits the final patch with key item-<id> and the process "crashes" before `wb ack`.
     The submit already acknowledged the item, so the next `wb next` never redelivers acceptance_frozen.
  4. Idempotency: replaying the same submit key returns the original result (no second event).
  5. Chat 409 recovery: a chat item plus a contract-lookup failure (409) must leave the chat unacked.
  6. Empty response: with no work and no chat, `wb next` returns item null.
  Run B (retry):
  7. E2 at start; plan attempt 1; bad candidate; V verdict fail -> `wb next` shows item kind verdict_fail with
     the E2 contract (not acceptance_frozen).
  8. E posts plan attempt 2 (cites the latest evidence_ready seq); the verdict_fail item stays open, contract E3.
Exit 0 when every assertion holds.
"""
import json, os, secrets, subprocess, sys, tempfile, threading
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.pop("WB_LARK_WEBHOOK_URL", None)
import codetask  # noqa: E402
import workbench  # noqa: E402
from workbench import Ledger  # noqa: E402
import runner_code  # noqa: E402

# Freeze discovery uses the static (ast) path: no Docker container is started by this smoke.
runner_code.docker_available = lambda: False

WB = os.path.join(HERE, "wb")
FIXTURE = ["textstats"]  # --fixture NAME switches the scenario to another fixture (patches come from its scripted/)
SCRIPTED = os.path.join(HERE, "fixtures", FIXTURE[0], "scripted")
PLAN_1 = {"hypothesis": "h", "approach": "a", "verification": "v"}
PLAN_2 = {**PLAN_1, "changes": "c"}
RAW = []  # (stage, stdout) of each `wb next` call, in order, verbatim
STAGE = ["start"]
SECRETS = []  # admin + role tokens: must never appear in printed output


def stage(name):
    STAGE[0] = name


def wb(env, *args):
    p = subprocess.run([sys.executable, "-B", WB, *args], env=env, capture_output=True, text=True, timeout=60)
    return p.returncode, p.stdout, p.stderr


def wb_json(env, *args):
    code, out, err = wb(env, *args)
    if code != 0:
        raise SystemExit(f"FAIL wb {' '.join(args[:2])}: exit {code}: {err.strip()}")
    if args[0] == "next":
        RAW.append((STAGE[0], out))
    return json.loads(out)


def suite(code, name, mod):
    return {"status": "ok", "exit_code": code, "run": 4, "failures": 3 if code else 0, "errors": 1 if code else 0,
            "skipped": 0, "duration_s": 0.5, "timed_out": False, "output_sha256": "ab" * 32, "output_bytes": 100,
            "output_tail": f"FAIL: {name} ({mod})"}


def evidence(attempt, patch, base):
    """Minimal ok evidence for attempt N (public passes, holdout fails on the bad patch)."""
    return {"status": "ok", "candidate_sha256": codetask.sha256_text(patch), "attempt": attempt,
            "base_sha256": base, "acceptance_sha256": {"public": "p", "holdout": "h"},
            "runner_version": "t", "isolation": {"mode": "docker"},
            "suites": {"public": suite(0, "test_multiple_spaces", "test_public_words.PublicWordTests"),
                       "holdout": suite(1, "test_ties_are_alphabetical", "test_holdout_edges.HoldoutEdgeTests")}}


def retry_run(L, base, env, check):
    """Run B: a fail verdict, then E's retry through the CLI: verdict_fail item, E2 then E3 contracts."""
    created = L.create(None, 3, "code", FIXTURE[0], workflow="flywheel-v1")
    t = created["tokens"]
    SECRETS.extend(t.values())
    env_e = {**env, "WB_URL": base, "WB_TOKEN": t["E"]}
    plan_stub = {"plan": {"strategy": "s", "criteria": "c"}}
    stage("B: E2 before any plan")
    L.transition(t["V"], "acceptance_frozen", {**codetask.fixture_acceptance(FIXTURE[0]), **plan_stub}, "b-freeze")
    nxt = wb_json(env_e, "next")
    check("B: E2 contract before plan", nxt["contract"]["node"] == "E2")
    item = nxt["item"]["id"]
    wb_json(env_e, "submit-plan", "--attempt", "1", "--hypothesis", PLAN_1["hypothesis"],
            "--approach", PLAN_1["approach"], "--verification", PLAN_1["verification"], "--key", f"item-{item}-plan")
    bad = open(os.path.join(SCRIPTED, "patch_bad.diff"), encoding="utf-8").read()
    L.transition(t["E"], "candidate_ready", {"attempt": 1, "patch": bad, "sha256": codetask.sha256_text(bad),
                 "base_sha256": L.repo(t["E"])["sha256"]}, f"item-{item}")
    L.transition(t["runner"], "evidence_ready", evidence(1, bad, L.repo(t["E"])["sha256"]), "b-ev1")
    L.transition(t["V"], "verdict", {"verdict": "fail", "summary": "public ok; holdout ties wrong",
                 "reasons": ["holdout ties wrong"]}, "b-v1")
    stage("B: verdict_fail item after fail verdict")
    nxt = wb_json(env_e, "next")
    check("B: retry item kind is verdict_fail", nxt["item"] and nxt["item"]["kind"] == "verdict_fail")
    check("B: E2 contract after verdict_fail", nxt["contract"]["node"] == "E2")
    seq = [e["seq"] for e in L.timeline(t["E"])["events"] if e["kind"] == "evidence_ready"][-1]
    wb_json(env_e, "submit-plan", "--attempt", "2", "--hypothesis", PLAN_2["hypothesis"],
            "--approach", PLAN_2["approach"], "--verification", PLAN_2["verification"],
            "--changes", PLAN_2["changes"], "--evidence-seq", str(seq), "--key", f"item-{item}-plan2")
    stage("B: after plan_ready attempt 2")
    nxt = wb_json(env_e, "next")
    check("B: verdict_fail item still open after attempt-2 plan", nxt["item"] and nxt["item"]["kind"] == "verdict_fail")
    check("B: E3 contract after attempt-2 plan", nxt["contract"]["node"] == "E3")


def main(argv):
    global SCRIPTED
    show_raw = "--raw" in argv
    if "--fixture" in argv:
        FIXTURE[0] = argv[argv.index("--fixture") + 1]
        SCRIPTED = os.path.join(HERE, "fixtures", FIXTURE[0], "scripted")
    tmp = tempfile.TemporaryDirectory()
    admin = secrets.token_urlsafe(24)
    SECRETS.append(admin)
    workbench.Handler.ledger = Ledger(os.path.join(tmp.name, "smoke.sqlite"), admin_token=admin)
    workbench.Handler.admin_token = admin
    server = ThreadingHTTPServer(("127.0.0.1", 0), workbench.Handler)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    L = workbench.Handler.ledger
    try:
        created = L.create(None, 3, "code", FIXTURE[0], workflow="flywheel-v1")
        run, tok = created["run_id"], created["tokens"]
        SECRETS.extend(tok.values())
        env = {k: v for k, v in os.environ.items() if not k.startswith("WB_")}
        env_e = {**env, "WB_URL": base, "WB_TOKEN": tok["E"]}
        env_v = {**env, "WB_URL": base, "WB_TOKEN": tok["V"]}
        checks = []
        forced_err = []

        def check(name, cond):
            checks.append((name, bool(cond)))
            if not cond:
                raise SystemExit(f"FAIL {name}")

        # 1. V freezes acceptance (via the server ledger directly: the freeze payload is large).
        stage("A1: E2 after freeze")
        L.transition(tok["V"], "acceptance_frozen", {**codetask.fixture_acceptance(FIXTURE[0]),
                     "plan": {"strategy": "s", "criteria": "c"}}, "freeze")
        nxt = wb_json(env_e, "next")
        check("E item is acceptance_frozen", nxt["item"] and nxt["item"]["kind"] == "acceptance_frozen")
        check("E contract is E2", nxt["contract"]["node"] == "E2")
        item_id = nxt["item"]["id"]

        # 2. plan_ready keeps the same item open; E3 contract is served.
        wb_json(env_e, "submit-plan", "--attempt", "1", "--hypothesis", "h", "--approach", "a",
                "--verification", "v", "--key", f"item-{item_id}-plan")
        stage("A2: E3 after plan_ready")
        nxt = wb_json(env_e, "next")
        check("plan_ready keeps E item open", nxt["item"] and nxt["item"]["id"] == item_id)
        check("plan_ready serves E3 contract", nxt["contract"]["node"] == "E3")

        # 3. crash window: patch submitted with item key; no ack follows (simulated crash).
        patch_file = os.path.join(SCRIPTED, "patch_good.diff")
        repo = os.path.join(tmp.name, "repo")
        wb_json(env_e, "checkout", repo)
        codetask.git(repo, "apply", "-", stdin=open(patch_file).read())
        sub = wb_json(env_e, "submit-patch", repo, "--key", f"item-{item_id}", "--attempt", "1")
        check("candidate accepted", sub.get("ok") is True)
        stage("A3: after submit, before ack (crash window)")
        nxt = wb_json(env_e, "next")
        check("stale acceptance item not redelivered after submit", nxt["item"] is None or nxt["item"]["id"] != item_id)
        check("E item after submit is not acceptance_frozen",
              nxt["item"] is None or nxt["item"]["kind"] != "acceptance_frozen")

        # 4. idempotent replay: same key, same answer, no second candidate event
        seq_before = L.timeline(tok["E"])["events"][-1]["seq"]
        replay = wb_json(env_e, "submit-patch", repo, "--key", f"item-{item_id}", "--attempt", "1")
        check("replay returns the original result", replay.get("event_seq") == sub.get("event_seq"))
        check("replay writes no new event", L.timeline(tok["E"])["events"][-1]["seq"] == seq_before)

        # 4b. the candidate event is the latest, and E's last-submitted patch sha is the one stored
        cands = [e for e in L.timeline(tok["E"])["events"] if e["kind"] == "candidate_ready"]
        check("stored candidate matches submitted patch", cands and cands[-1]["payload"]["sha256"] == sub["sha256"])

        # 5. chat + 409 recovery: chat is acked only with a complete response; a failing response keeps it
        wb_json(env_v, "say", "smoke chat", "--key", "smoke-chat-1")
        before = L.db.execute("SELECT COUNT(*) FROM inbox WHERE run_id=? AND role='E' AND info=1 AND acked=0",
                              (run,)).fetchone()[0]
        check("chat pending for E", before == 1)
        # forced 409 on the response build (contract refused): the chat ack must roll back
        real = L._contract_for
        L._contract_for = lambda row, role: (_ for _ in ()).throw(workbench.WBError(409, "forced"))
        stage("A5: forced 409 (exit 1, chat kept)")
        code, out, err = wb(env_e, "next")
        L._contract_for = real
        forced_err.append(err.strip())
        check("forced 409 is exit 1 for wb next", code == 1 and "409" in err)
        check("chat survives a 409 (not acked)", L.db.execute(
            "SELECT COUNT(*) FROM inbox WHERE run_id=? AND role='E' AND info=1 AND acked=0", (run,)).fetchone()[0] == 1)
        stage("A5b: chat delivered once on the complete response")
        final = wb_json(env_e, "next")
        check("chat delivered once on the complete response", len(final["chat"]) == 1)
        # 6. empty response: no work item, no chat
        stage("A6: empty response (no work, no chat)")
        again = wb_json(env_e, "next")
        check("chat not redelivered", again["chat"] == [])
        check("empty response: item null", again["item"] is None)

        # Run B: retry after verdict_fail (its own run, same server)
        retry_run(L, base, env, check)

        leaked = [s for s in SECRETS if s and any(s in out for _, out in RAW)]
        check("no token in any wb next stdout", not leaked)

        for name, ok in checks:
            print(f"ok  {name}")
        if show_raw:
            for label, out in RAW:
                print(f"--- wb next [{label}] stdout ---")
                print(out.rstrip())
            for err in forced_err:
                print("--- wb next [A5 forced 409] stderr ---")
                print(err)
        print("SMOKE PASS")
        return 0
    finally:
        server.shutdown()
        server.server_close()
        L.close()
        tmp.cleanup()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
