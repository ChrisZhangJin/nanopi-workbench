"""Flywheel workflow (opt-in, code runs only): registry/contract load, sha freeze, plan_ready gates, /next contract.
stdlib unittest only; no model calls, no docker (the ledger checks payloads; runner evidence is scripted)."""
import hashlib, json, os, shutil, sqlite3, sys, tempfile, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import codetask, workbench
from workbench import Ledger, WBError, load_workflow

SCRIPTED = os.path.join(HERE, "fixtures", "textstats", "scripted")
BAD = open(os.path.join(SCRIPTED, "patch_bad.diff"), encoding="utf-8").read()
GOOD = open(os.path.join(SCRIPTED, "patch_good.diff"), encoding="utf-8").read()
PLAN_V = {"strategy": "public words and holdout edges", "criteria": "all suites exit 0"}
PLAN_1 = {"hypothesis": "split on whitespace", "approach": "re.split", "verification": "public suite"}
PLAN_2 = {**PLAN_1, "changes": "handle multiple spaces via re.split"}


class RegistryTests(unittest.TestCase):
    def test_registry_and_contracts_load_and_sha_is_stable(self):
        wf = load_workflow("flywheel-v1")
        self.assertEqual((wf["id"], wf["version"]), ("flywheel-v1", 1))
        ids = [n["id"] for n in wf["nodes"]]
        self.assertEqual(ids, ["E1", "E2", "E3", "E4", "E5", "V1", "V2", "V3", "V4", "V5", "X", "H"])
        self.assertEqual({n["contract"] for n in wf["nodes"] if n["contract"]},
                         {"contracts/E2-plan.md", "contracts/E3-candidate.md", "contracts/V2-freeze.md",
                          "contracts/V3-runner.md", "contracts/V4-verdict.md"})
        self.assertEqual(wf["sha256"], load_workflow("flywheel-v1")["sha256"])
        for name, md in wf["contracts"].items():
            for section in ("目的", "输入", "必须产出", "完成标准", "禁止事项", "阻塞时如何报告"):
                self.assertIn(section, md, name)
        with self.assertRaises(WBError) as ctx:
            load_workflow("nope")
        self.assertEqual(ctx.exception.code, 400)

    def test_sha_changes_when_registry_or_contract_changes(self):
        tmp = tempfile.mkdtemp()
        try:
            shutil.copytree(workbench.WORKFLOW_DIR, os.path.join(tmp, "workflow"))
            old = workbench.WORKFLOW_DIR
            workbench.WORKFLOW_DIR = os.path.join(tmp, "workflow")
            try:
                before = load_workflow("flywheel-v1")["sha256"]
                with open(os.path.join(workbench.WORKFLOW_DIR, "contracts", "V3-runner.md"), "a",
                          encoding="utf-8") as f:
                    f.write("\n")
                self.assertNotEqual(before, load_workflow("flywheel-v1")["sha256"])
            finally:
                workbench.WORKFLOW_DIR = old
        finally:
            shutil.rmtree(tmp)


class WorkflowLedgerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "w.sqlite"))
        created = self.ledger.create(None, 3, "code", "textstats", workflow="flywheel-v1")
        self.run, self.tok = created["run_id"], created["tokens"]
        self.base = self.ledger.repo(self.tok["E"])["sha256"]

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()

    def submit(self, role, target, payload, key):
        return self.ledger.transition(self.tok[role], target, payload, key)

    def state(self):
        return self.ledger.timeline(self.tok["human"])["run"]["state"]

    def inbox_kinds(self, role):
        return [i["kind"] for i in self.ledger.inbox(self.tok[role])["items"]]

    def freeze(self, plan=PLAN_V):
        payload = {**codetask.fixture_acceptance("textstats"), "plan": plan}
        return self.submit("V", "acceptance_frozen", payload, "f")

    def plan(self, attempt, plan, key, evidence_seq=None):
        payload = {"attempt": attempt, "plan": plan}
        if evidence_seq is not None:
            payload["evidence_seq"] = evidence_seq
        return self.submit("E", "plan_ready", payload, key)

    def candidate(self, attempt, patch, key):
        return self.submit("E", "candidate_ready", {"attempt": attempt, "patch": patch,
                                                    "sha256": codetask.sha256_text(patch),
                                                    "base_sha256": self.base}, key)

    def evidence(self, attempt, key):
        patch = [BAD, GOOD][attempt - 1]
        suite = lambda code, name, mod: {"status": "ok", "exit_code": code, "run": 4, "failures": 3 if code else 0,
                                         "errors": 1 if code else 0, "skipped": 0, "duration_s": 0.5,
                                         "timed_out": False, "output_sha256": "ab" * 32, "output_bytes": 100,
                                         "output_tail": f"FAIL: {name} ({mod})"}
        payload = {"status": "ok", "candidate_sha256": codetask.sha256_text(patch), "attempt": attempt,
                   "base_sha256": self.base, "acceptance_sha256": {"public": "p", "holdout": "h"},
                   "runner_version": "t", "isolation": {"mode": "docker"},
                   "suites": {"public": suite(0, "test_multiple_spaces", "test_public_words.PublicWordTests"),
                              "holdout": suite(1, "test_ties_are_alphabetical",
                                               "test_holdout_edges.HoldoutEdgeTests")}}
        return self.submit("runner", "evidence_ready", payload, key)

    def assert_code(self, code, fn, *args):
        with self.assertRaises(WBError) as ctx:
            fn(*args)
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))

    def test_full_workflow_run_enforces_plan_and_evidence(self):
        self.assert_code(400, self.submit, "V", "acceptance_frozen",
                         codetask.fixture_acceptance("textstats"), "f-noplan")  # workflow needs plan
        self.freeze()
        self.assertEqual(self.state(), "acceptance_frozen")
        self.assertEqual(self.inbox_kinds("E"), ["acceptance_frozen"])

        nxt = self.ledger.next(self.tok["E"])
        self.assertEqual(nxt["contract"]["node"], "E2")
        self.assertIn("plan_ready", [s["target"] for s in nxt["submit"]])
        self.assertNotIn("candidate_ready", [s["target"] for s in nxt["submit"]])

        self.assert_code(400, self.candidate, 1, BAD, "c-early")  # plan_ready first
        self.assert_code(400, self.plan, 2, PLAN_1, "p-wrong-attempt")
        self.assert_code(400, self.plan, 1, {"hypothesis": "x"}, "p-missing")
        self.assert_code(400, self.plan, 1, {**PLAN_1, "extra": "x"}, "p-extra")
        self.assert_code(400, self.plan, 1, {**PLAN_1, "approach": "a" * 2049}, "p-long")
        self.assert_code(403, self.submit, "V", "plan_ready", {"attempt": 1, "plan": PLAN_1}, "p-role")

        self.assertEqual(self.plan(1, PLAN_1, "p1")["state"], "plan_ready")
        self.assertEqual(self.state(), "plan_ready")
        self.assertEqual(self.inbox_kinds("E"), ["acceptance_frozen"])  # plan_ready adds no inbox item
        self.assertEqual(self.ledger.next(self.tok["E"])["contract"]["node"], "E3")
        first = self.plan(1, PLAN_1, "p1")["event_seq"]
        self.assertEqual(self.plan(1, PLAN_1, "p1")["event_seq"], first)  # idempotent replay
        self.assert_code(400, self.plan, 1, {**PLAN_1, "hypothesis": "other"}, "p1")  # key reuse

        cand = self.candidate(1, BAD, "c1")
        self.assertEqual(cand["state"], "candidate_ready")
        stored = self.ledger.timeline(self.tok["human"])["events"]
        last = [e for e in stored if e["kind"] == "candidate_ready"][-1]["payload"]
        self.assertEqual(last["plan"], PLAN_1)
        self.assertEqual(self.candidate(1, BAD, "c1")["event_seq"], cand["event_seq"])  # replay

        self.assertEqual(self.ledger.next(self.tok["runner"])["contract"]["node"], "V3")
        ev1 = self.evidence(1, "ev1")
        self.assertEqual(self.ledger.next(self.tok["V"])["contract"]["node"], "V4")

        self.assert_code(400, self.submit, "V", "verdict", {"verdict": "fail"}, "v-nosum")
        verdict = self.submit("V", "verdict", {"verdict": "fail", "summary": "holdout ties wrong",
                                               "reasons": ["private: ties"]}, "v1")
        self.assertEqual(verdict["state"], "verdict_fail")
        self.assertEqual(self.inbox_kinds("E"), ["acceptance_frozen", "verdict_fail"])
        feedback = self.ledger.timeline(self.tok["E"])["events"]
        self.assertNotIn("private: ties", json.dumps(feedback))
        self.assertIn("holdout ties wrong", json.dumps(feedback))

        nxt = self.ledger.next(self.tok["E"])
        self.assertEqual(nxt["contract"]["node"], "E2")
        self.assertIn("plan_ready", [s["target"] for s in nxt["submit"]])

        self.assert_code(400, self.plan, 2, {**PLAN_2}, "p2-noev")  # evidence_seq missing
        self.assert_code(400, self.plan, 2, PLAN_1, "p2-nochanges")  # changes missing
        self.assert_code(400, self.submit, "E", "plan_ready",
                         {"attempt": 2, "plan": PLAN_2, "evidence_seq": ev1["event_seq"] + 99}, "p2-badseq")
        self.assert_code(400, self.submit, "E", "plan_ready",
                         {"attempt": 2, "plan": PLAN_2, "evidence_seq": ev1["event_seq"], "x": 1}, "p2-extra")
        self.assertEqual(self.plan(2, PLAN_2, "p2", evidence_seq=ev1["event_seq"])["state"], "plan_ready")
        self.assert_code(400, self.candidate, 1, BAD, "c-stale")  # attempt must match plan_ready
        self.assertEqual(self.candidate(2, GOOD, "c2")["state"], "candidate_ready")
        self.evidence(2, "ev2")
        self.assertEqual(self.submit("V", "verdict", {"verdict": "pass", "summary": "all green"}, "v2")["state"],
                         "awaiting_decision")

    def test_verdict_summary_and_strategy_required_only_for_workflow(self):
        bad = {**codetask.fixture_acceptance("textstats"), "plan": {"strategy": "s"}}
        self.assert_code(400, self.submit, "V", "acceptance_frozen", bad, "fb")
        plain = Ledger(os.path.join(self.dir.name, "plain.sqlite"))
        try:
            toks = plain.create(None, 2, "code", "textstats")["tokens"]
            plain.transition(toks["V"], "acceptance_frozen", codetask.fixture_acceptance("textstats"), "f")
            with self.assertRaises(WBError) as ctx:  # plan_ready is refused outside workflow runs
                plain.transition(toks["E"], "plan_ready", {"attempt": 1, "plan": PLAN_1}, "p")
            self.assertEqual(ctx.exception.code, 400)
            nxt = plain.next(toks["E"])
            self.assertNotIn("contract", nxt)
            self.assertNotIn("workflow", plain.task(toks["E"])["run"])
            self.assertNotIn("plan_ready", [s["target"] for s in nxt["submit"]])
        finally:
            plain.close()

    def test_next_contract_per_state(self):
        v = self.ledger.next(self.tok["V"])
        self.assertEqual(v["contract"]["node"], "V2")
        self.assertEqual(v["contract"]["sha256"],
                         hashlib.sha256(v["contract"]["markdown"].encode("utf-8")).hexdigest())
        self.assertEqual(v["run"]["workflow"]["id"], "flywheel-v1")
        self.assertEqual(self.ledger.next(self.tok["runner"]).get("contract"), None)  # nothing pending: no step
        self.freeze()
        self.assertEqual(self.ledger.next(self.tok["E"])["contract"]["node"], "E2")
        self.plan(1, PLAN_1, "p1")
        self.assertEqual(self.ledger.next(self.tok["E"])["contract"]["node"], "E3")
        self.candidate(1, BAD, "c1")
        self.assertEqual(self.ledger.next(self.tok["runner"])["contract"]["node"], "V3")
        self.evidence(1, "ev1")
        self.assertEqual(self.ledger.next(self.tok["V"])["contract"]["node"], "V4")

    def test_contract_refused_when_registry_files_changed(self):
        tmp = tempfile.mkdtemp()
        old = workbench.WORKFLOW_DIR
        try:
            shutil.copytree(old, os.path.join(tmp, "workflow"))
            workbench.WORKFLOW_DIR = os.path.join(tmp, "workflow")
            led = Ledger(os.path.join(tmp, "x.sqlite"))
            tok = led.create(None, 2, "code", "textstats", workflow="flywheel-v1")["tokens"]
            with open(os.path.join(workbench.WORKFLOW_DIR, "contracts", "V2-freeze.md"), "a", encoding="utf-8") as f:
                f.write("\nchanged\n")
            with self.assertRaises(WBError) as ctx:
                led.next(tok["V"])
            self.assertEqual(ctx.exception.code, 409)
            led.close()
        finally:
            workbench.WORKFLOW_DIR = old
            shutil.rmtree(tmp)

    def test_create_rejects_bad_workflow_requests(self):
        for args in ((None, 2, "code", "textstats", "nope"), (None, 2, "toy", None, "flywheel-v1")):
            with self.subTest(args=args), self.assertRaises(WBError) as ctx:
                self.ledger.create(*args)
            self.assertEqual(ctx.exception.code, 400)

    def test_old_db_without_workflow_column_opens(self):
        path = os.path.join(self.dir.name, "old.sqlite")
        db = sqlite3.connect(path)
        db.executescript("""CREATE TABLE runs(id TEXT PRIMARY KEY, task TEXT NOT NULL, state TEXT NOT NULL,
            acceptance_public TEXT, acceptance_private TEXT, candidates INTEGER NOT NULL DEFAULT 0,
            max_candidates INTEGER NOT NULL, created REAL NOT NULL, kind TEXT NOT NULL DEFAULT 'toy', spec TEXT);
            INSERT INTO runs(id,task,state,max_candidates,created,kind) VALUES('old','t','new',2,0,'toy');""")
        db.commit()
        db.close()
        led = Ledger(path)
        try:
            self.assertIn("workflow", [c[1] for c in led.db.execute("PRAGMA table_info(runs)")])
            self.assertIsNone(led.db.execute("SELECT workflow FROM runs WHERE id='old'").fetchone()[0])
            led.create("plain", 2)
        finally:
            led.close()


class WorkflowProjectionTests(unittest.TestCase):
    """/ui workflow block for a fail -> retry -> pass run: per-attempt node statuses, public plans and verdict
    summaries visible, holdout names/output and V's private reasons hidden with and without reveal."""

    setUp = WorkflowLedgerTests.setUp
    tearDown = WorkflowLedgerTests.tearDown
    submit = WorkflowLedgerTests.submit
    freeze = WorkflowLedgerTests.freeze
    plan = WorkflowLedgerTests.plan
    candidate = WorkflowLedgerTests.candidate
    evidence = WorkflowLedgerTests.evidence

    def run_fail_retry_pass(self):
        self.freeze()
        self.plan(1, PLAN_1, "p1")
        self.candidate(1, BAD, "c1")
        self.evidence(1, "ev1")
        self.submit("V", "verdict", {"verdict": "fail", "summary": "holdout ties wrong",
                                    "reasons": ["private: ties"]}, "v1")
        ev1_seq = self.ledger._last_event(self.run, "evidence_ready")[0]
        self.plan(2, PLAN_2, "p2", evidence_seq=ev1_seq)
        self.candidate(2, GOOD, "c2")
        self.evidence(2, "ev2")
        self.submit("V", "verdict", {"verdict": "pass", "summary": "all green"}, "v2")

    def wf(self, reveal=False):
        return self.ledger._dashboard_run(self.run, reveal)["workflow"]

    def test_workflow_block_only_for_workflow_runs(self):
        plain = Ledger(os.path.join(self.dir.name, "plain.sqlite"))
        try:
            pid = plain.create("t", 2, "code", "textstats")["run_id"]
            self.assertNotIn("workflow", plain._dashboard_run(pid, False))
        finally:
            plain.close()
        self.assertIn("workflow", self.ledger._dashboard_run(self.run, False))

    def test_registry_nodes_and_contract_sections(self):
        wf = self.wf()
        self.assertEqual((wf["id"], wf["sha256"], wf["stale"]),
                         ("flywheel-v1", load_workflow("flywheel-v1")["sha256"], False))
        nodes = {n["id"]: n for n in wf["nodes"]}
        self.assertEqual(nodes["E2"]["contract"]["path"], "contracts/E2-plan.md")
        self.assertTrue(nodes["E2"]["contract"]["title"].startswith("E2 "))
        self.assertIn("plan_ready", nodes["E2"]["contract"]["produce"])
        self.assertIn("服务端接受", nodes["E2"]["contract"]["done"])
        self.assertIsNone(nodes["V1"]["contract"])
        self.assertFalse(nodes["V5"]["implemented"])
        self.assertEqual(wf["current"], {"attempt": None, "node": "V2", "owner": "V"})

    def test_fail_retry_pass_statuses_per_attempt(self):
        self.run_fail_retry_pass()
        wf = self.wf()
        self.assertEqual(wf["current"], {"attempt": 2, "node": "H", "owner": "human"})
        a1, a2 = wf["attempts"]
        self.assertEqual((a1["attempt"], a2["attempt"]), (1, 2))
        s1, s2 = a1["steps"], a2["steps"]
        for s in (s1, s2):
            for node in ("V1", "V2", "E2", "E3", "V3", "V4"):
                self.assertEqual(s[node]["status"], "done", node)
            self.assertEqual(s["V5"]["status"], "unimplemented")
        self.assertEqual((s1["E4"]["status"], s1["E5"]["status"]), ("done", "done"))
        self.assertEqual(s1["H"]["status"], "waiting")
        self.assertEqual(s2["E4"]["status"], "not_applicable")
        self.assertEqual(s2["H"]["status"], "ready")  # pass: human decides next
        self.assertEqual(s2["E2"]["seq"], a2["plan"]["seq"])
        self.assertEqual(s1["V4"]["seq"], a1["verdict"]["seq"])
        self.assertEqual((a1["verdict"]["verdict"], a2["verdict"]["verdict"]), ("fail", "pass"))
        self.assertEqual(a2["verdict"]["pass_rule"], "all suites pass")
        self.assertEqual((a1["verdict"]["summary"], a2["verdict"]["summary"]), ("holdout ties wrong", "all green"))
        self.assertLess(s1["V4"]["seq"], a2["plan"]["seq"])  # retry plan follows the fail verdict

    def test_plans_public_and_holdout_hidden(self):
        self.run_fail_retry_pass()
        a1, a2 = self.wf()["attempts"]
        self.assertEqual(a1["plan"]["approach"], PLAN_1["approach"])
        self.assertEqual(a2["plan"]["changes"], PLAN_2["changes"])
        self.assertEqual(a2["plan"]["evidence_seq"], a1["verdict"]["seq"] - 1)  # latest evidence_ready
        self.assertEqual(self.wf()["v_plan"], {"strategy": PLAN_V["strategy"], "criteria": PLAN_V["criteria"]})
        for reveal in (False, True):
            blob = json.dumps(self.wf(reveal))
            for needle in ("test_ties_are_alphabetical", "HoldoutEdgeTests", "test_holdout_edges",
                           "private: ties"):
                self.assertNotIn(needle, blob)


class WorkerEContractTests(unittest.TestCase):
    """worker.py workflow E: fresh E2 posts plan_ready then checks out only after the server serves E3 for the same
    item; a resumed E3 item is not re-planned; a missing or mismatched contract stops the worker (no fallback)."""

    def setUp(self):
        import worker
        self.worker = worker
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "w.sqlite"), admin_token="adm")
        created = self.ledger.create(None, 3, "code", "textstats", workflow="flywheel-v1")
        self.run, self.tok = created["run_id"], created["tokens"]
        L, t = self.ledger, self.tok
        L.transition(t["V"], "acceptance_frozen", {**codetask.fixture_acceptance("textstats"),
                     "plan": {"strategy": "s", "criteria": "c"}}, "f")
        self.item = L.next(t["E"])["item"]
        self.calls = []
        self.orig_wb = worker.wb
        worker.wb = self._fake_wb

    def tearDown(self):
        self.worker.wb = self.orig_wb
        self.ledger.close()
        self.dir.cleanup()

    def _fake_wb(self, *args):
        """Routes worker.wb calls to the real ledger as E (no subprocess, no network)."""
        self.calls.append(args[0])
        L, t = self.ledger, self.tok
        if args[0] == "next":
            return L.next(t["E"])
        if args[0] == "submit-plan":
            a = dict(zip(args[1::2], args[2::2]))
            payload = {"attempt": int(a["--attempt"]), "plan": {"hypothesis": a["--hypothesis"],
                       "approach": a["--approach"], "verification": a["--verification"]}}
            return L.transition(t["E"], "plan_ready", payload, a["--key"])
        if args[0] == "checkout":
            raise AssertionError("checkout must not run in these E-contract checks")
        raise AssertionError(f"unexpected wb call {args[0]}")

    def test_fresh_e2_posts_plan_then_serves_e3_for_same_item(self):
        self.worker.ensure_e3(self.item, 1, self.ledger.timeline(self.tok["E"]))
        nxt = self.ledger.next(self.tok["E"])
        self.assertEqual(nxt["contract"]["node"], "E3")
        self.assertEqual(nxt["item"]["id"], self.item["id"])
        self.assertEqual(self.calls, ["next", "submit-plan", "next"])

    def test_resumed_e3_is_not_replanned(self):
        self.ledger.transition(self.tok["E"], "plan_ready", {"attempt": 1, "plan": PLAN_1},
                               f"item-{self.item['id']}-plan")
        self.calls.clear()
        self.worker.ensure_e3(self.item, 1, self.ledger.timeline(self.tok["E"]))
        self.assertEqual(self.calls, ["next"])  # no submit-plan on resume

    def test_missing_contract_stops_the_worker(self):
        real = self.ledger.next
        self.ledger.next = lambda token: {**real(token), "contract": None}
        with self.assertRaises(SystemExit) as cm:
            self.worker.ensure_e3(self.item, 1, self.ledger.timeline(self.tok["E"]))
        self.assertIn("no workflow contract", str(cm.exception))
        self.assertNotIn("submit-plan", self.calls)

    def test_mismatched_contract_stops_before_checkout(self):
        real = self.ledger.next
        self.ledger.next = lambda token: {**real(token), "contract": {**real(token)["contract"], "node": "E4"}}
        with self.assertRaises(SystemExit) as cm:
            self.worker.ensure_e3(self.item, 1, self.ledger.timeline(self.tok["E"]))
        self.assertIn("expected contract E3", str(cm.exception))

    def test_item_not_next_stops_the_worker(self):
        other = dict(self.item, id=self.item["id"] + 99)
        with self.assertRaises(SystemExit):
            self.worker.ensure_e3(other, 1, self.ledger.timeline(self.tok["E"]))


if __name__ == "__main__":
    unittest.main()


class WbNextRecoveryTests(unittest.TestCase):
    """Interrupted-handoff recovery at the ledger level: receipts, 409 chat rollback, malformed payloads."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "r.sqlite"))
        created = self.ledger.create(None, 3, "code", "textstats", workflow="flywheel-v1")
        self.run, self.tok = created["run_id"], created["tokens"]

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()

    def test_malformed_payload_is_400_not_attribute_error(self):
        for bad in ([], "x", 3, ["a"]):
            with self.assertRaises(WBError) as cm:
                self.ledger.transition(self.tok["V"], "acceptance_frozen", bad, f"bad-{type(bad).__name__}")
            self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(WBError) as cm:
            self.ledger.transition(self.tok["V"], 7, {}, "bad-target")
        self.assertEqual(cm.exception.code, 400)

    def test_legacy_stale_item_reconciled_by_receipt_key(self):
        # simulate a DB written before receipts were atomic: accepted item-<id> submit, item still unacked
        L = self.ledger
        L.transition(self.tok["V"], "acceptance_frozen", {**codetask.fixture_acceptance("textstats"),
                     "plan": {"strategy": "s", "criteria": "c"}}, "f")
        item = L.next(self.tok["E"])["item"]
        L.db.execute("INSERT INTO idem(run_id,role,key,fingerprint,result) VALUES(?,?,?,?,?)",
                     (self.run, "E", f"item-{item['id']}", "[]", "{}"))
        L.db.execute("UPDATE inbox SET acked=0 WHERE id=?", (item["id"],))
        L.db.commit()
        nxt = L.next(self.tok["E"])
        self.assertTrue(nxt["item"] is None or nxt["item"]["id"] != item["id"])

    def test_chat_not_lost_when_response_build_fails(self):
        L = self.ledger
        L.say(self.tok["V"], "hello", "chat-1")
        real = L._contract_for
        def boom(row, role):
            raise WBError(409, "workflow files changed")
        L._contract_for = boom
        try:
            with self.assertRaises(WBError) as cm:
                L.next(self.tok["E"])
            self.assertEqual(cm.exception.code, 409)
        finally:
            L._contract_for = real
        self.assertEqual(L.db.execute("SELECT COUNT(*) FROM inbox WHERE role='E' AND info=1 AND acked=0").fetchone()[0], 1)
        self.assertEqual(len(L.next(self.tok["E"])["chat"]), 1)


def _suite_evidence(attempt, patch, base):
    """Minimal ok evidence for attempt N (public passes, holdout fails on the bad patch)."""
    suite = lambda code, name, mod: {"status": "ok", "exit_code": code, "run": 4, "failures": 3 if code else 0,
                                     "errors": 1 if code else 0, "skipped": 0, "duration_s": 0.5,
                                     "timed_out": False, "output_sha256": "ab" * 32, "output_bytes": 100,
                                     "output_tail": f"FAIL: {name} ({mod})"}
    return {"status": "ok", "candidate_sha256": codetask.sha256_text(patch), "attempt": attempt,
            "base_sha256": base, "acceptance_sha256": {"public": "p", "holdout": "h"},
            "runner_version": "t", "isolation": {"mode": "docker"},
            "suites": {"public": suite(0, "test_multiple_spaces", "test_public_words.PublicWordTests"),
                       "holdout": suite(1, "test_ties_are_alphabetical", "test_holdout_edges.HoldoutEdgeTests")}}


class StaleAcceptanceAfterVerdictFailTests(unittest.TestCase):
    """After verdict_fail, E's pending work is the verdict_fail item; an already-accepted acceptance item (acked by
    its submit receipt) must not be redelivered ahead of it, and E's plan resumes at E3."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "s.sqlite"))
        created = self.ledger.create(None, 3, "code", "textstats", workflow="flywheel-v1")
        self.run, self.tok = created["run_id"], created["tokens"]
        self.base = self.ledger.repo(self.tok["E"])["sha256"]

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()

    def test_verdict_fail_precedes_and_plan_resumes_at_e3(self):
        L, t = self.ledger, self.tok
        L.transition(t["V"], "acceptance_frozen", {**codetask.fixture_acceptance("textstats"),
                     "plan": {"strategy": "s", "criteria": "c"}}, "f")
        acc = L.next(t["E"])["item"]
        L.transition(t["E"], "plan_ready", {"attempt": 1, "plan": PLAN_1}, f"item-{acc['id']}-plan")
        self.assertEqual(L.next(t["E"])["contract"]["node"], "E3")
        L.transition(t["E"], "candidate_ready", {"attempt": 1, "patch": BAD,
                     "sha256": codetask.sha256_text(BAD), "base_sha256": self.base}, f"item-{acc['id']}")
        L.transition(t["runner"], "evidence_ready", _suite_evidence(1, BAD, self.base), "ev1")
        L.transition(t["V"], "verdict", {"verdict": "fail", "summary": "x", "reasons": ["r"]}, "v1")
        nxt = L.next(t["E"])
        self.assertEqual(nxt["item"]["kind"], "verdict_fail")  # not the accepted acceptance_frozen item
        self.assertEqual(nxt["contract"]["node"], "E2")
        self.assertNotIn("acceptance_frozen", [i["kind"] for i in L.inbox(t["E"], True)["items"]])
