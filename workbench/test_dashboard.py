"""Dashboard tests: observer token is read-only (403 on writes, /next, /ack), the /ui endpoints are
observer/admin-only, holdout names/content and V's private verdict reasons are hidden without ?reveal=1
and shown with it, and /ui serves a CSP-protected self-contained page. A scripted code run (worker.py,
docker optional — the runner degrades to inconclusive without docker) drives the run detail view.
Stdlib unittest, no model calls."""
import json, os, subprocess, sys, tempfile, threading, unittest
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import codetask, runner_code
import workbench
from workbench import Ledger, WBError, call

ADMIN = "admin-dashboard"
# Strings that must never appear in the no-reveal observer view: holdout names, test names, content.
HOLDOUT_NEEDLES = ("test_holdout_edges.py", "HoldoutEdgeTests", "test_ties_are_alphabetical",
                   "pear apple", "believing")


def http(method, path, data=None, token=None):
    """Return (status, body) without raising; 401/403/404 come back as statuses."""
    try:
        r = call(f"http://127.0.0.1:{srv_port}", method, path, data, token=token)
        return 200, r
    except HTTPError as e:
        try:
            body = json.load(e)
        except Exception:
            body = {}
        return e.code, body


srv_port = 0


class DashboardHTTP(unittest.TestCase):
    """One shared server for the class; run detail is exercised against a scripted code run."""

    @classmethod
    def setUpClass(cls):
        global srv_port
        fake = os.path.join(HERE, "testdata", "fake_docker")
        if os.path.isfile(fake) and os.access(fake, os.X_OK):
            # class cleanups also run when setUpClass fails part way
            old, cached = os.environ.get("WB_DOCKER"), dict(runner_code._DISCOVERY_CACHE)

            def restore():
                if old is None:
                    os.environ.pop("WB_DOCKER", None)
                else:
                    os.environ["WB_DOCKER"] = old
                runner_code._DISCOVERY_CACHE.clear()
                runner_code._DISCOVERY_CACHE.update(cached)

            cls.addClassCleanup(restore)
            os.environ["WB_DOCKER"] = os.path.abspath(fake)
            runner_code._DISCOVERY_CACHE.clear()
        cls.dir = tempfile.TemporaryDirectory()
        workbench.Handler.ledger = Ledger(os.path.join(cls.dir.name, "d.sqlite"), admin_token=ADMIN)
        workbench.Handler.admin_token = ADMIN
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), workbench.Handler)
        srv_port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{srv_port}"
        # a code run driven by the scripted worker (docker optional; inconclusive evidence is fine)
        cls.created = call(cls.base, "POST", "/runs",
                           {"kind": "code", "fixture": "textstats", "max_candidates": 3}, token=ADMIN)
        cls.run_id, cls.tok = cls.created["run_id"], cls.created["tokens"]
        cls.obs = cls.created["observer_token"]
        cls._drive()
        # a second run for admin list isolation
        cls.other = call(cls.base, "POST", "/runs", {"task": "other run"}, token=ADMIN)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        workbench.Handler.ledger.close()
        cls.dir.cleanup()

    @classmethod
    def _drive(cls):
        """Poll each scripted role until the inbox drains (worker.py through wb only)."""
        for _ in range(30):
            progressed = False
            for role in ("V", "E", "runner"):
                out = subprocess.run([sys.executable, "-B", os.path.join(HERE, "worker.py"), role],
                                     env={**os.environ, "WB_URL": cls.base, "WB_TOKEN": cls.tok[role]},
                                     capture_output=True, text=True)
                if out.returncode != 0:
                    raise AssertionError(f"worker {role} failed: {out.stderr.strip()[:300]}")
                if int(out.stdout.strip().splitlines()[-1] or 0):
                    progressed = True
            if not progressed:
                return
        raise AssertionError("code run did not drain")

    def get(self, path, token=None):
        return http("GET", path, token=token)

    # --- auth --------------------------------------------------------------------------------------------
    def test_observer_403_on_every_write(self):
        probes = [("POST", "/ack", {"id": 1}),
                  ("POST", "/say", {"text": "x", "key": "k"}),
                  ("POST", "/transition", {"target": "acceptance_frozen",
                                           "payload": {"public": {"files": {}}, "private": {"files": {}}},
                                           "key": "k"})]
        for method, path, data in probes:
            with self.subTest(path=path):
                self.assertEqual(http(method, path, data, token=self.obs)[0], 403)

    def test_observer_403_on_next_and_role_inbox(self):
        self.assertEqual(self.get("/next", token=self.obs)[0], 403)          # GET with a side effect
        self.assertEqual(self.get("/inbox", token=self.obs)[0], 403)         # not an observer route
        self.assertEqual(self.get("/task", token=self.obs)[0], 403)          # read_public exists, but /task
        self.assertEqual(self.get("/timeline", token=self.obs)[0], 403)      # is scoped to agent roles

    def test_watch_tokens_are_403_on_ui_endpoints(self):
        for role in ("E", "V", "runner"):
            w = self.created["watch_tokens"][role]
            self.assertEqual(self.get("/ui/runs", token=w)[0], 403)
            self.assertEqual(self.get(f"/ui/runs/{self.run_id}", token=w)[0], 403)

    def test_ui_page_needs_no_token_but_json_endpoints_do(self):
        import urllib.request
        with urllib.request.urlopen(self.base + "/ui") as r:
            self.assertEqual(r.status, 200)
            self.assertIn("Content-Security-Policy", r.headers)
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            page = r.read().decode()
            self.assertIn("<!doctype html>", page.lower())
            self.assertIn("sessionStorage", page)
        self.assertEqual(self.get("/ui/runs")[0], 401)
        self.assertEqual(self.get(f"/ui/runs/{self.run_id}")[0], 401)

    def test_role_tokens_cannot_use_the_dashboard(self):
        for role in ("E", "V", "runner", "human"):
            status, _ = self.get(f"/ui/runs/{self.run_id}", token=self.tok[role])
            self.assertEqual(status, 403, role)

    def test_admin_lists_all_runs_observer_lists_its_own(self):
        status, admin_view = self.get("/ui/runs", token=ADMIN)
        self.assertEqual(status, 200)
        self.assertEqual(admin_view["scope"], "admin")
        self.assertGreaterEqual(len(admin_view["runs"]), 2)
        self.assertIn(self.run_id, [r["id"] for r in admin_view["runs"]])
        self.assertIn(self.other["run_id"], [r["id"] for r in admin_view["runs"]])
        status, obs_view = self.get("/ui/runs", token=self.obs)
        self.assertEqual(obs_view["scope"], "observer")
        self.assertEqual([r["id"] for r in obs_view["runs"]], [self.run_id])
        # observer cannot read the other run's detail
        self.assertEqual(self.get(f"/ui/runs/{self.other['run_id']}", token=self.obs)[0], 404)

    # --- run list/detail shape ---------------------------------------------------------------------------
    def test_run_list_fields(self):
        _, view = self.get("/ui/runs", token=self.obs)
        r = view["runs"][0]
        for field in ("id", "kind", "state", "candidates", "max_candidates", "created", "last_event_at"):
            self.assertIn(field, r)

    def test_run_detail_shape(self):
        _, d = self.get(f"/ui/runs/{self.run_id}", token=self.obs)
        for field in ("timeline", "roles", "candidates", "evidence", "verdicts", "chat"):
            self.assertIn(field, d)
        for role in ("E", "V", "runner"):
            s = d["roles"][role]
            for field in ("work_pending", "info_pending", "unacked", "last_ack_at", "last_submit_at",
                          "seconds_since_activity"):
                self.assertIn(field, s)
        for e in d["timeline"]:
            self.assertEqual(sorted(e), ["actor", "at", "attempt", "kind", "next_owner", "seq", "summary"])

    def test_run_detail_reflects_scripted_code_run(self):
        _, d = self.get(f"/ui/runs/{self.run_id}", token=self.obs)
        kinds = [e["kind"] for e in d["timeline"]]
        self.assertIn("task_submitted", kinds)
        self.assertIn("acceptance_frozen", kinds)
        self.assertIn("candidate_ready", kinds)
        self.assertIn("evidence_ready", kinds)
        # candidates carry attempt, sha and patch size
        cands = [c for c in d["candidates"] if c["sha256"]]
        self.assertTrue(cands)
        self.assertTrue(all(len(c["sha256"]) == 12 and c["size"] > 0 for c in cands))
        # evidence rows reference the candidates' attempts
        self.assertEqual(sorted(e["attempt"] for e in d["evidence"]),
                         sorted(c["attempt"] for c in cands))
        docker = runner_code.docker_available()
        for e in d["evidence"]:
            if docker:
                self.assertIn(e["status"], ("ok", "inconclusive", "patch_rejected"))
                self.assertIn("exit_code", e["public"])
                self.assertIn("passed", e["holdout"])
            else:  # without docker nothing runs: evidence stays inconclusive, still well-formed
                self.assertEqual(e["status"], "inconclusive")
        # the run ends in awaiting_decision (scripted patches pass public+holdout on attempt 2)
        self.assertEqual(d["run"]["state"], "awaiting_decision")
        self.assertEqual(d["run"]["candidates"], 2)
        self.assertEqual(len(d["verdicts"]), 2)
        self.assertEqual([v["verdict"] for v in d["verdicts"]], ["fail", "pass"])
        if docker:
            # holdout counts survive the redaction pass: bad patch fails the holdout (regression:
            # a double-redaction bug used to zero the failed count), good patch passes it
            by_attempt = {e["attempt"]: e for e in d["evidence"]}
            self.assertFalse(by_attempt[1]["holdout"]["passed"])
            self.assertGreater(by_attempt[1]["holdout"]["failed"], 0)
            self.assertTrue(by_attempt[2]["holdout"]["passed"])
            self.assertEqual(by_attempt[2]["holdout"]["failed"], 0)

    # --- redaction ----------------------------------------------------------------------------------------
    def test_no_holdout_or_private_leak_without_reveal(self):
        _, d = self.get(f"/ui/runs/{self.run_id}", token=self.obs)
        blob = json.dumps(d)
        self.assertFalse(d["reveal"])
        for needle in HOLDOUT_NEEDLES:
            self.assertNotIn(needle, blob, needle)
        # V's private verdict reason (worker.py sends reasons via runner_code.verdict -> payload reasons)
        self.assertTrue(all(v.get("reason") is None for v in d["verdicts"]))
        # private acceptance (fixture's private half) hidden in the timeline summary
        self.assertNotIn("private", json.dumps([e["summary"] for e in d["timeline"]
                                                if e["kind"] == "acceptance_frozen"]))

    def test_reveal_shows_holdout_and_private(self):
        _, d = self.get(f"/ui/runs/{self.run_id}?reveal=1", token=self.obs)
        blob = json.dumps(d)
        self.assertTrue(d["reveal"])
        for needle in HOLDOUT_NEEDLES:
            self.assertIn(needle, blob, needle)
        # holdout suite row now carries full detail
        ev = [e for e in d["evidence"] if e["holdout"].get("exit_code") == 0]
        for item in d["evidence"]:
            self.assertIn("passed", item["holdout"])
            self.assertIn("failed", item["holdout"])
        self.assertTrue(ev)

    def test_reveal_is_ignored_for_role_and_watch_tokens(self):
        for role in ("E", "V", "runner", "human"):
            status, _ = self.get(f"/ui/runs/{self.run_id}?reveal=1", token=self.tok[role])
            self.assertEqual(status, 403, role)
        w = self.created["watch_tokens"]["V"]
        self.assertEqual(self.get(f"/ui/runs/{self.run_id}?reveal=1", token=w)[0], 403)


class DashboardProjection(unittest.TestCase):
    """New projection fields (paths, sha256_full, evidence isolation/seq, verdict feedback, public tests, event
    attempts) and their redaction, driven by direct event writes with known payloads (no docker)."""

    HOLD_NAMES = ("test_holdout_secret_edge", "HoldoutSecretTests", "HOLDOUT_OUTPUT_MARK")
    PATCH = "--- a/words.py\n+++ b/words.py\n@@ -1 +1 @@\n-x\n+y\n"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "p.sqlite"), admin_token="adm-p")
        c = self.ledger.create("proj run", 2)
        self.run_id, self.obs = c["run_id"], c["observer_token"]
        L = self.ledger
        pub_src = "import unittest\n\ndef test_public_one(self):\n    pass\n\ndef test_public_two(self):\n    pass\n"
        hold_src = "def test_holdout_secret_edge(self):\n    pass\n"
        suites = {
            "public": {"status": "ok", "exit_code": 1, "run": 3, "failures": 1, "errors": 0, "skipped": 0,
                       "duration_s": 1.5, "timed_out": False, "output_tail": "PUBLIC_TAIL_OUT",
                       "output_sha256": "ab" * 32, "output_bytes": 12},
            "holdout": {"status": "ok", "exit_code": 1, "run": 4, "failures": 2, "errors": 0, "skipped": 0,
                        "duration_s": 2.25, "timed_out": False, "output_tail": "HOLDOUT_OUTPUT_MARK",
                        "output_sha256": "cd" * 32, "output_bytes": 30},
        }
        L._event(self.run_id, "acceptance_frozen", "V", {
            "public": {"files": {"test_words.py": pub_src}, "pass_rule": "all suites pass"},
            "private": {"files": {"test_holdout_edges.py": hold_src}, "sha256": "ee" * 32},
            "pass_rule": "all suites pass",
            "discovery": {"mode": "docker", "public": 2, "holdout": 1}})
        L._event(self.run_id, "candidate_ready", "E", {
            "attempt": 1, "patch": self.PATCH, "sha256": "f1" * 32, "base_sha256": "b0",
            "paths": ["words.py"], "plan": {"approach": "APPROACH"}})
        self.ev_seq = L._event(self.run_id, "evidence_ready", "runner", {
            "attempt": 1, "status": "ok", "candidate_sha256": "f1" * 32, "suites": suites,
            "isolation": {"mode": "docker", "image": "img", "network": "none", "read_only_rootfs": True,
                          "timeout_s": 30, "memory": "256m", "cpus": "1", "user": "65534",
                          "cap_drop": ["ALL"], "pids_limit": 64},
            "runner_version": "rv-test"})
        L._event(self.run_id, "verdict_fail", "V", {
            "verdict": "fail", "reasons": ["HOLDOUT_REASON_MARK"],
            "for_e": {"evidence_seq": self.ev_seq, "status": "ok", "candidate_sha256": "f1" * 32, "attempt": 1,
                      "suites": {"public": {"exit_code": 1, "run": 3, "failures": 1, "errors": 0,
                                           "output_tail": "PUBLIC_TAIL_OUT"},
                                 "holdout": {"passed": False, "run": 4, "failed": 2}}}})
        L.db.commit()
        self.d = L._dashboard_run(self.run_id, reveal=False)
        self.r = L._dashboard_run(self.run_id, reveal=True)

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()

    def test_candidate_paths_and_full_sha(self):
        c = self.d["candidates"][0]
        self.assertEqual(c["paths"], ["words.py"])
        self.assertEqual(c["sha256_full"], "f1" * 32)
        self.assertEqual(c["sha256"], "f1" * 6)  # existing 12-char field unchanged

    def test_evidence_seq_isolation_and_public_fields(self):
        ev = self.d["evidence"][0]
        self.assertEqual(ev["seq"], self.ev_seq)
        self.assertEqual(ev["candidate_sha256"], "f1" * 32)
        self.assertEqual(ev["runner_version"], "rv-test")
        self.assertEqual(ev["isolation"]["network"], "none")
        self.assertEqual(ev["isolation"]["cap_drop"], ["ALL"])
        pub = ev["public"]
        for k in ("status", "skipped", "timed_out", "output_tail", "exit_code", "duration_s"):
            self.assertIn(k, pub)
        self.assertEqual(pub["output_tail"], "PUBLIC_TAIL_OUT")
        self.assertNotIn("output_sha256", pub)

    def test_holdout_counts_only_without_reveal(self):
        h = self.d["evidence"][0]["holdout"]
        self.assertEqual(sorted(h), ["duration_s", "failed", "passed", "run"])
        self.assertEqual((h["run"], h["failed"], h["passed"], h["duration_s"]), (4, 2, False, 2.25))
        blob = json.dumps(self.d)
        for needle in self.HOLD_NAMES + ("HOLDOUT_OUTPUT_MARK", "HOLDOUT_REASON_MARK"):
            self.assertNotIn(needle, blob, needle)

    def test_verdict_feedback_and_attempt_from_for_e(self):
        v = self.d["verdicts"][0]
        self.assertEqual(v["attempt"], 1)
        self.assertEqual(v["evidence_seq"], self.ev_seq)
        self.assertIsNone(v["pass_rule"])
        self.assertEqual(v["feedback"]["output_tail"], "PUBLIC_TAIL_OUT")
        self.assertIsNone(v["reason"])
        self.assertNotIn("holdout", v["feedback"])
        self.assertNotIn("HOLDOUT_REASON_MARK", json.dumps(self.d))

    def test_public_tests_and_discovery(self):
        a = self.d["acceptance"]
        self.assertEqual(a["public_tests"], [{"file": "test_words.py",
                                             "tests": ["test_public_one", "test_public_two"]}])
        self.assertEqual(a["discovery"], {"mode": "docker", "public": 2, "holdout": 1})
        self.assertNotIn("private", a)
        self.assertNotIn("test_holdout_secret_edge", json.dumps(self.d["acceptance"]))

    def test_timeline_attempts(self):
        by_kind = {e["kind"]: e["attempt"] for e in self.d["timeline"]}
        self.assertEqual(by_kind["candidate_ready"], 1)
        self.assertEqual(by_kind["evidence_ready"], 1)
        self.assertEqual(by_kind["verdict_fail"], 1)
        self.assertIsNone(by_kind["acceptance_frozen"])

    def test_reveal_widens_only(self):
        self.assertIn("HOLDOUT_REASON_MARK", json.dumps(self.r))
        self.assertEqual(self.r["verdicts"][0]["reason"], ["HOLDOUT_REASON_MARK"])
        self.assertIn("test_holdout_secret_edge", json.dumps(self.r["acceptance"]))
        self.assertNotIn("output_tail", self.r["evidence"][0]["holdout"])  # holdout output is never projected


class DashboardLedger(unittest.TestCase):
    """Ledger-level checks that do not need HTTP."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "l.sqlite"), admin_token="adm-l")
        c = self.ledger.create("toy run", 2)
        self.run_id, self.tok, self.obs = c["run_id"], c["tokens"], c["observer_token"]

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()

    def test_create_returns_observer_token_with_stable_fields(self):
        self.assertNotIn(self.obs, self.tok.values())
        self.assertEqual(self.ledger.whoami(self.obs)["role"], "observer")
        self.assertEqual(sorted(self.ledger.whoami(self.obs)["scopes"]), ["read_public", "reveal_private"])

    def test_observer_writes_are_refused_at_ledger_level(self):
        with self.assertRaises(WBError) as ctx:
            self.ledger.ack(self.obs, 1)
        self.assertEqual(ctx.exception.code, 403)
        with self.assertRaises(WBError) as ctx:
            self.ledger.next(self.obs)
        self.assertEqual(ctx.exception.code, 403)
        with self.assertRaises(WBError) as ctx:
            self.ledger.say(self.obs, "hi", "k")
        self.assertEqual(ctx.exception.code, 403)
        with self.assertRaises(WBError) as ctx:
            self.ledger.transition(self.obs, "acceptance_frozen",
                                   {"public": {"operation": "add", "inputs": [40, 2]},
                                    "private": {"expected": 42}}, "k")
        self.assertEqual(ctx.exception.code, 403)

    def test_role_tokens_still_work_after_observer_addition(self):
        self.assertEqual(self.ledger.whoami(self.tok["V"])["role"], "V")
        self.assertEqual(self.ledger.inbox(self.tok["V"])["work"], 1)

    def test_per_role_status_and_activity(self):
        for it in self.ledger.inbox(self.tok["V"])["items"]:
            self.ledger.ack(self.tok["V"], it["id"])
        self.ledger.transition(self.tok["V"], "acceptance_frozen",
                               {"public": {"operation": "add", "inputs": [40, 2]},
                                "private": {"expected": 42}}, "f")
        d = self.ledger.dashboard_detail(self.obs, self.run_id, reveal=False)
        v = d["roles"]["V"]
        self.assertIsNotNone(v["last_ack_at"])
        self.assertIsNotNone(v["last_submit_at"])
        self.assertIsNotNone(v["seconds_since_activity"])
        self.assertEqual(d["roles"]["E"]["work_pending"], 1)  # acceptance_frozen routed to E
        self.assertEqual(d["roles"]["E"]["unacked"], 1)

    def test_toy_run_redacts_private_acceptance(self):
        self.ledger.transition(self.tok["V"], "acceptance_frozen",
                               {"public": {"operation": "add", "inputs": [40, 2]},
                                "private": {"expected": 42}}, "f")
        plain = json.dumps(self.ledger.dashboard_detail(self.obs, self.run_id, reveal=False))
        revealed = json.dumps(self.ledger.dashboard_detail(self.obs, self.run_id, reveal=True))
        self.assertNotIn('"expected"', plain)
        self.assertIn('"expected"', revealed)

    def test_admin_views_every_run_observer_only_its_own(self):
        c2 = self.ledger.create("second", 2)
        admin_view = self.ledger.dashboard_runs("adm-l")
        self.assertEqual(admin_view["scope"], "admin")
        self.assertEqual({r["id"] for r in admin_view["runs"]}, {self.run_id, c2["run_id"]})
        obs_view = self.ledger.dashboard_runs(self.obs)
        self.assertEqual([r["id"] for r in obs_view["runs"]], [self.run_id])

    def test_plan_projection_and_validation(self):
        with self.assertRaises(WBError):
            self.ledger.transition(self.tok["V"], "acceptance_frozen",
                                   {"public": {}, "private": {}, "plan": {"strategy": "x" * 2049}}, "bad")
        self.ledger.transition(self.tok["V"], "acceptance_frozen",
                               {"public": {}, "private": {"secret": "PRIVATE_VALUE"},
                                "plan": {"strategy": "public strategy", "criteria": "public criteria"}}, "f")
        self.ledger.transition(self.tok["E"], "candidate_ready",
                               {"attempt": 1, "plan": {"approach": "change algorithm"}}, "c")
        view = self.ledger.dashboard_detail(self.obs, self.run_id, False)
        self.assertEqual(view["acceptance"]["plan"]["strategy"], "public strategy")
        self.assertEqual(view["candidates"][0]["plan"]["approach"], "change algorithm")
        self.assertEqual(view["next_owner"], "runner")
        self.assertNotIn("PRIVATE_VALUE", json.dumps(view))

    def test_handoff_outbox_pass_and_cap(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, n): return b'{"code":0}'
        class Opener:
            def __init__(self): self.requests = []
            def open(self, req, timeout):
                self.requests.append(json.loads(req.data))
                return Response()
        self.ledger.notifications = True
        opener = Opener()
        for verdict in ("pass", "fail"):
            run = self.ledger.create("task secret", 1)
            t = run["tokens"]
            self.ledger.transition(t["V"], "acceptance_frozen", {"public": {}, "private": {"secret": "PRIVATE_VALUE"}}, "a")
            self.ledger.transition(t["E"], "candidate_ready", {"attempt": 1}, "b")
            self.ledger.transition(t["runner"], "evidence_ready", {"result": 1}, "c")
            payload = {"verdict": verdict, "reason": "PRIVATE_VALUE"}
            first = self.ledger.transition(t["V"], "verdict", payload, "d")
            self.assertEqual(first, self.ledger.transition(t["V"], "verdict", payload, "d"))
            self.assertTrue(workbench.deliver_handoff(self.ledger, "https://open.larksuite.com/open-apis/bot/v2/hook/test", "https://dashboard.example", opener))
        self.assertFalse(workbench.deliver_handoff(self.ledger, "https://open.larksuite.com/open-apis/bot/v2/hook/test", opener=opener))
        self.assertEqual(len(opener.requests), 2)
        body = json.dumps(opener.requests)
        self.assertNotIn("PRIVATE_VALUE", body)
        self.assertNotIn("task secret", body)
        self.assertIn("candidate cap exhausted", body)
        self.assertFalse(workbench.valid_lark_url("https://open.larksuite.com.evil.test/open-apis/bot/v2/hook/x"))

    def test_dashboard_survives_reopen(self):
        self.ledger.transition(self.tok["V"], "acceptance_frozen",
                               {"public": {"operation": "add", "inputs": [40, 2]},
                                "private": {"expected": 42}}, "f")
        before = self.ledger.dashboard_detail(self.obs, self.run_id, reveal=False)
        self.ledger.close()
        reopened = Ledger(os.path.join(self.dir.name, "l.sqlite"), admin_token="adm-l")
        after = reopened.dashboard_detail(self.obs, self.run_id, reveal=False)
        self.assertEqual(before["run"]["state"], after["run"]["state"])
        self.assertEqual(len(before["timeline"]), len(after["timeline"]))
        reopened.close()


if __name__ == "__main__":
    unittest.main()


class HandoffOutboxDiagnosticsTests(unittest.TestCase):
    """Failure is visible and bounded; a disabled restart keeps the backlog visible; no secrets in logs."""

    HOOK = "https://open.larksuite.com/open-apis/bot/v2/hook/test"

    def setUp(self):
        import tempfile
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "o.sqlite"), notifications=True)

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()

    def _pending_fail(self):
        run = self.ledger.create("task secret", 1)
        t = run["tokens"]
        self.ledger.transition(t["V"], "acceptance_frozen", {"public": {}, "private": {"s": "PRIV"}}, "a")
        self.ledger.transition(t["E"], "candidate_ready", {"attempt": 1}, "b")
        self.ledger.transition(t["runner"], "evidence_ready", {"result": 1}, "c")
        self.ledger.transition(t["V"], "verdict", {"verdict": "fail", "reason": "PRIV"}, "d")
        return run

    def test_failures_bounded_visible_and_logged_without_secrets(self):
        import io, contextlib
        self._pending_fail()
        self.assertEqual(self.ledger.outbox_status()["pending"], 1)
        class Boom:
            def open(self, req, timeout): raise OSError("tcp reset to webhook")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            for _ in range(workbench.HANDOFF_MAX_TRIES + 3):
                self.ledger.db.execute("UPDATE handoff_outbox SET next_try=0")
                self.ledger.db.commit()
                workbench.deliver_handoff(self.ledger, self.HOOK, opener=Boom())
        st = self.ledger.outbox_status()
        self.assertEqual((st["failed"], st["sent"], st["pending"]), (1, 0, 0))
        self.assertEqual(self.ledger.db.execute("SELECT tries FROM handoff_outbox").fetchone()[0],
                         workbench.HANDOFF_MAX_TRIES)
        self.assertIn("OSError", err.getvalue())
        self.assertNotIn("hook", err.getvalue())
        self.assertNotIn("PRIV", err.getvalue())

    def test_disabled_restart_keeps_backlog_and_sends_nothing(self):
        self._pending_fail()
        class Opener:
            called = False
            def open(self, req, timeout):
                Opener.called = True
                raise AssertionError("must not send")
        self.ledger.notifications = False
        self.assertFalse(workbench.deliver_handoff(self.ledger, self.HOOK, opener=Opener()))
        self.assertFalse(Opener.called)
        self.assertEqual(self.ledger.outbox_status()["pending"], 1)
        self.assertFalse(self.ledger.outbox_status()["enabled"])

    def test_notice_text_is_chinese_with_source_verdict_reason_attempt_time(self):
        self._pending_fail()
        sent = []
        class Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self, n): return b'{"code":0}'
        class Opener:
            def open(self, req, timeout):
                sent.append(json.loads(req.data)["content"]["text"])
                return Resp()
        workbench.deliver_handoff(self.ledger, self.HOOK, "https://dash.example", opener=Opener())
        text = sent[0]
        for part in ("人工审核提醒", "来源 Source", "结论 Verdict: fail", "原因 Reason", "尝试 Attempt: 1", "时间 Time",
                     "https://dash.example/ui#run="):
            self.assertIn(part, text)
        self.assertNotIn("PRIV", text)
        self.assertNotIn("task secret", text)


class HandoffRestartRecoveryTests(unittest.TestCase):
    """Mocked failure -> server restart -> recovery: backlog survives reopen, retries stay bounded, and a
    successful send after restart is recorded once (stable event_seq identity)."""

    HOOK = "https://open.larksuite.com/open-apis/bot/v2/hook/test"

    def test_failure_restart_then_recovery_is_bounded_and_single(self):
        import tempfile
        d = tempfile.TemporaryDirectory()
        try:
            path = os.path.join(d.name, "r.sqlite")
            L = Ledger(path, notifications=True)
            run = L.create("t", 1)
            t = run["tokens"]
            L.transition(t["V"], "acceptance_frozen", {"public": {}, "private": {}}, "a")
            L.transition(t["E"], "candidate_ready", {"attempt": 1}, "b")
            L.transition(t["runner"], "evidence_ready", {"result": 1}, "c")
            L.transition(t["V"], "verdict", {"verdict": "fail"}, "d")
            class Boom:
                def open(self, req, timeout): raise OSError("down")
            for _ in range(2):
                L.db.execute("UPDATE handoff_outbox SET next_try=0"); L.db.commit()
                workbench.deliver_handoff(L, self.HOOK, opener=Boom())
            self.assertEqual(L.outbox_status()["pending"], 1)
            L.close()

            L2 = Ledger(path, notifications=False)  # restart with the webhook disabled: backlog stays visible
            self.assertEqual(L2.outbox_status()["pending"], 1)
            self.assertFalse(L2.outbox_status()["enabled"])
            L2.close()

            L3 = Ledger(path, notifications=True)  # restart with the webhook enabled: one successful send
            sent = []
            class Resp:
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): pass
                def read(self, n): return b'{"code":0}'
            class Ok:
                def open(self, req, timeout):
                    sent.append(1)
                    return Resp()
            L3.db.execute("UPDATE handoff_outbox SET next_try=0"); L3.db.commit()
            self.assertTrue(workbench.deliver_handoff(L3, self.HOOK, opener=Ok()))
            st = L3.outbox_status()
            self.assertEqual((st["sent"], st["pending"], st["failed"]), (1, 0, 0))
            self.assertFalse(workbench.deliver_handoff(L3, self.HOOK, opener=Ok()))  # nothing left: no duplicate
            self.assertEqual(len(sent), 1)
            L3.close()
        finally:
            d.cleanup()
