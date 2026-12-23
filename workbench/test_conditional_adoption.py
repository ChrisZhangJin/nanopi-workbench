"""Round-4 regression tests: conditional adoption, human actions, supplements and the read-only audit.
Expected values come from fixtures/nanopi-workbench/TASK.md. Synthetic snapshot and evidence; no docker, no model."""
import difflib, json, unittest

import codetask
import runner_code
import workbench
from test_shared_area import ALL_ROLES, Env, OPEN_SRC, SEALED_OUTPUT_SHA, SEALED_SRC, SEALED_TAIL

README, SERVER = "workbench/README.md", "workbench/workbench.py"
FILES = {README: "# demo\n", "workbench/docs/a.md": "a\n", "workbench/notes.md": "n\n", SERVER: "X = 1\n",
         "workbench/test_base.py": OPEN_SRC}
POLICY = {"mode": "conditional", "allow": [README, "workbench/docs/"], "regression": ["workbench/test_base.py"]}
COUNTS = {"public": 1, "holdout": 1, "regression": 1}
TABLES = ("runs", "tokens", "events", "inbox", "activity", "idem", "ticket_events", "handoff_outbox")
REAL_CHECK = codetask.check_patch_applies


def edit(path, new):
    old = FILES[path]
    body = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}"))
    return f"diff --git a/{path} b/{path}\n{body}"


def delete(path):
    return (f"diff --git a/{path} b/{path}\ndeleted file mode 100644\n--- a/{path}\n+++ /dev/null\n"
            f"@@ -1 +0,0 @@\n-{FILES[path]}")


def rename(old, new):
    return f"diff --git a/{old} b/{new}\nsimilarity index 100%\nrename from {old}\nrename to {new}\n"


def dump(value):
    return json.dumps(value, ensure_ascii=False)


class Base(Env):
    mode = "docker"

    def setUp(self):
        self.replace(codetask, "load_fixture", lambda name: {
            "fixture": name, "task": "# synthetic", "files": dict(FILES), "sha256": codetask.snapshot_sha256(FILES, []),
            "allowed_paths": ["workbench/"], "test_cmd": "", "runner": {"python_path": ["workbench"]}})
        self.replace(runner_code, "discover", lambda *a, regression=None, **k: {
            "mode": self.mode, **{n: c for n, c in COUNTS.items() if n != "regression" or regression}})
        super().setUp()
        codetask.check_patch_applies = REAL_CHECK  # Env stubs it; its cleanup restores it
        self.L.notifications = True

    def start(self, policy=POLICY, workflow="flywheel-v2", gate="v_relay", cap=3, kind="code"):
        toy = kind == "toy"
        made = self.L.create("t" if toy else None, cap, kind, None if toy else "demo", workflow=workflow,
                             human_gate=gate, adopt_policy=policy)
        self.workflow, self.run_id, self.tok = workflow, made["run_id"], made["tokens"]
        self.watch, self.observer, self.n, self.ev = made["watch_tokens"], made["observer_token"], 0, None
        return made

    def act(self, role, target, payload, key=None):
        """Submit, then ack the role's finished work as a client does. Items of the human and supplement steps are
        left alone: closing those is the server's job."""
        self.count = getattr(self, "count", 0) + 1
        done = [i["id"] for i in self.L.inbox(self.tok[role])["items"] if target != "plan_ready" and i["kind"] in
                ("task_submitted", "acceptance_frozen", "candidate_ready", "evidence_ready", "verdict_fail",
                 "decision_rejected")]
        out = self.L.transition(self.tok[role], target, payload, key or f"act-{self.count}")
        for item in done:
            self.L.ack(self.tok[role], item)
        return out

    def make(self, damage=None):
        """Correct evidence for the current candidate; `damage` edits it in place."""
        row = self.L._row(self.run_id)
        out = {"status": "ok", "candidate_sha256": self.sha, "attempt": self.n,
               "base_sha256": json.loads(row["spec"])["sha256"],
               "acceptance_sha256": {"public": json.loads(row["acceptance_public"])["sha256"],
                                     "holdout": json.loads(row["acceptance_private"])["sha256"]},
               "suites": {n: {"status": "ok", "exit_code": 0, "run": c, "failures": 0, "errors": 0, "skipped": 0,
                              "timed_out": False, "output_tail": SEALED_TAIL if n == "holdout" else "OK",
                              "output_sha256": SEALED_OUTPUT_SHA if n == "holdout" else "0" * 64}
                          for n, c in COUNTS.items() if n != "regression" or row["adopt_policy"]}}
        if damage:
            damage(out)
        return out

    def propose(self, patch=None, damage=None):
        """Next attempt up to evidence_ready; freezes first when needed."""
        if not self.n:
            self.act("V", "acceptance_frozen", {
                "public": {"files": {"test_open_words.py": OPEN_SRC}}, "plan": {"strategy": "s", "criteria": "c"},
                "private": {"files": {"test_sealed_case.py": SEALED_SRC}}, "pass_rule": "all suites pass"})
        self.n += 1
        plan = {"hypothesis": "h", "approach": "a", "verification": "v", **({"changes": "c"} if self.n > 1 else {})}
        self.act("E", "plan_ready", {"attempt": self.n, "plan": plan,
                                     **({"evidence_seq": self.ev} if self.n > 1 else {})})
        patch = patch or edit(README, f"# demo {self.n}\n")
        self.sha = codetask.sha256_text(patch)
        self.act("E", "candidate_ready", {"attempt": self.n, "patch": patch, "sha256": self.sha,
                                          "base_sha256": self.L.repo(self.tok["E"])["sha256"]})
        self.ev = self.act("runner", "evidence_ready", self.make(damage))["event_seq"]

    def judge(self, verdict="pass", key=None, **extra):
        return self.act("V", "verdict", {"verdict": verdict, "reasons": ["private-reason"], "summary": "s", **extra},
                        key)["state"]

    def human(self, decision, **extra):
        return self.act("V", "human_decision", {"decision": decision, "human_reply": "verbatim-reply",
                                                "candidate_sha256": self.sha, **extra})

    def raw(self):
        return [tuple(r) for r in self.L.db.execute("SELECT * FROM events WHERE run_id=? ORDER BY seq", (self.run_id,))]

    def events(self):
        return [(e["kind"], e["actor"], json.loads(e["payload"])) for e in self.L.db.execute(
            "SELECT kind,actor,payload FROM events WHERE run_id=? ORDER BY seq", (self.run_id,))]

    def state(self):
        return self.L._row(self.run_id)["state"]

    def checks(self):
        return [p for k, _, p in self.events() if k == "awaiting_decision"][-1]["policy"]["checks"]

    def outcome(self, patch=None, damage=None, **verdict):
        """The failed checks of the next attempt; [] means adopted. The state must agree."""
        self.propose(patch, damage)
        state = self.judge(**verdict)
        found = self.checks()
        self.assertEqual((state, self.state()), ("awaiting_decision" if found else "adopted",) * 2)
        return found

    def denied(self, http, code, fn, *args, **kw):
        """Refused with the public code, and nothing written."""
        self.L.db.commit()  # the last-activity marker of the previous call is best effort and may still be pending
        before = [self.rows(t) for t in TABLES]
        text = self.refused(http, lambda: fn(*args, **kw))
        self.assertTrue(text.startswith(code), text)
        self.assertEqual([self.rows(t) for t in TABLES], before)

    def items(self, role):
        return [i["kind"] for i in self.L.inbox(self.tok[role])["items"] if not i.get("info")]


class OptInTests(Base, unittest.TestCase):
    def test_default_stays_manual(self):
        self.start(policy=None)
        self.propose()
        self.assertEqual(self.judge(policy={"outcome": "adopted"}, adopt_policy=POLICY), "awaiting_decision")
        self.assertNotIn("adopted", [k for k, _, _ in self.events()])
        self.assertNotIn("supplement", self.L.next(self.tok["V"])["decision"])
        audit = self.L.dashboard_audit("adm", self.run_id, True)
        self.assertEqual((audit["policy"], audit["evaluation"], audit["actions"]), (None, None, []))
        self.start(policy=None)
        self.propose()
        self.judge()
        self.assertNotIn("policy", self.events()[-1][2])
        self.assertEqual(self.items("V"), ["awaiting_decision"])
        board = self.L.dashboard_board("adm", self.run_id)
        self.assertEqual((len(board["states"]), len(board["edges"])), (10, 11))

    def test_only_the_admin_route_sets_a_policy(self):
        self.serve()
        body = {"kind": "code", "fixture": "demo", "workflow": "flywheel-v2", "human_gate": "v_relay",
                "adopt_policy": POLICY}
        before = len(self.rows("runs"))
        for token in (*(self.tok[r] for r in ALL_ROLES), self.observer, *self.watch.values(), ""):
            self.assertEqual(self.http("POST", "/runs", token, body)[0], 401)
        self.assertEqual(len(self.rows("runs")), before)
        self.assertEqual(self.http("POST", "/runs", "adm", body)[0], 200)
        self.propose()
        frozen = self.L._row(self.run_id)["adopt_policy"]
        for key in ("adopt_policy", "policy"):
            self.denied(400, "policy_field_forbidden:", self.judge, **{key: {}})
        self.assertEqual(self.L._row(self.run_id)["adopt_policy"], frozen)

    def test_unsupported_runs_and_bad_policies(self):
        for kw in ({"kind": "toy", "workflow": None, "gate": None}, {"gate": None}, {"workflow": "flywheel-v1"},
                   {"workflow": None}):
            self.denied(400, "policy_unsupported_run:", self.start, **kw)
        for change in ({"mode": "auto"}, {"allow": []}, {"allow": ["/etc/"]}, {"allow": ["workbench/../x"]},
                       {"allow": ["workbench/*.md"]}, {"regression": []}, {"regression": ["workbench/test_none.py"]},
                       {"regression": [README]}, {"manual_checks": ["x"] * 21}, {"manual_checks": ["x" * 201]},
                       {"manual_checks": "x"}, {"extra": 1}):
            self.denied(400, "policy_invalid:", self.start, {**POLICY, **change})
        self.denied(400, "policy_invalid:", self.start, {"mode": "conditional", "allow": [README]})

    def test_allow_may_not_cover_protected_paths(self):
        for entry in (*codetask.PROTECTED_PATHS, "workbench/", "workbench/render.py", "workbench/new.py",
                      "workbench/workflow/contracts/", "workbench/test_x.py", "workbench/docs/tests/",
                      "workbench/docs/conftest.py", "workbench/docs/.gitignore", "tests/"):
            with self.subTest(entry=entry):
                self.denied(400, "policy_allows_protected:", self.start, {**POLICY, "allow": [entry]})


class EvaluationTests(Base, unittest.TestCase):
    def test_low_risk_pass_is_recorded_once_by_the_policy(self):
        self.propose()
        self.assertEqual(self.judge(key="same"), "adopted")
        before = self.raw()
        self.assertEqual((self.judge(key="same"), self.raw()), ("adopted", before))
        (k1, a1, p1), (k2, a2, p2) = self.events()[-2:]
        sha = json.loads(self.L._row(self.run_id)["adopt_policy"])["sha256"]
        self.assertEqual((k1, a1, k2, a2), ("awaiting_decision", "V", "adopted", "policy"))
        self.assertEqual(p1["policy"], {"sha256": sha, "outcome": "adopted", "checks": []})
        self.assertEqual(p2, {"decision": "adopt", "decided_by": "policy", "policy_sha256": sha, "attempt": 1,
                              "candidate_sha256": self.sha, "evidence_seq": self.ev,
                              "label": "策略自动记录的采纳（无人审核；未应用、未合并、未推送）"})
        self.assertNotIn("awaiting_decision", self.items("V"))
        self.assertEqual(self.rows("handoff_outbox"), [])
        record = self.L.experiment_records(self.tok["E"])["experiments"][-1]["decision"]
        self.assertEqual((record["outcome"], record["decided_by"]), ("adopted", "policy"))
        board = self.L.dashboard_board("adm", self.run_id)
        review = [n for n in board["nodes"] if n["key"] == "review"][-1]
        self.assertEqual((review["label"], review["owner"]), ("策略采纳", "policy"))
        self.assertNotIn("H", board["ring"]["completed"])
        self.assertEqual(self.L.dashboard_detail("adm", self.run_id, True)["decisions"], [])

    def test_adoption_is_atomic(self):
        self.propose()
        self.L.db.commit()
        before, real = [self.rows(t) for t in TABLES], self.L._event

        def broken(run, kind, *a):
            if kind == "adopted":
                raise RuntimeError("disk")
            return real(run, kind, *a)
        self.L._event = broken
        with self.assertRaises(RuntimeError):
            self.judge()
        self.L._event = real
        self.assertEqual([self.rows(t) for t in TABLES], before)
        self.assertEqual(self.judge(), "adopted")

    def test_missing_or_wrong_evidence_goes_to_the_human(self):
        def suite(name, **kw):
            return lambda e: e["suites"][name].update(kw)

        def drop(*path):
            def go(e):
                for p in path[:-1]:
                    e = e[p]
                del e[path[-1]]
            return go
        cases = [("evidence_mismatch", lambda e: e["acceptance_sha256"].update(holdout="0")),
                 ("evidence_mismatch", lambda e: e["acceptance_sha256"].update(public="0")),
                 ("evidence_mismatch", drop("acceptance_sha256")), ("evidence_mismatch", drop("base_sha256")),
                 ("evidence_mismatch", lambda e: e.update(attempt=True)),
                 ("evidence_not_ok", lambda e: e.update(status="inconclusive")),
                 ("public_failed", suite("public", run=2)), ("holdout_failed", suite("holdout", run=0)),
                 ("holdout_failed", suite("holdout", failures=1, exit_code=1)),
                 ("regression_failed", suite("regression", errors=1)),
                 ("public_failed", drop("suites", "public", "exit_code")),
                 ("regression_missing", drop("suites", "regression")),
                 ("skipped_tests", suite("public", skipped=1)), ("skipped_tests", drop("suites", "holdout", "skipped")),
                 ("timed_out", suite("regression", timed_out=True)),
                 ("timed_out", drop("suites", "public", "timed_out"))]
        for i, (code, damage) in enumerate(cases):
            with self.subTest(case=i, code=code):
                self.start()
                self.assertEqual(self.outcome(damage=damage), [code])
                self.assertEqual(self.items("V"), ["awaiting_decision"])
        for name, code in (("public", "public_failed"), ("holdout", "holdout_failed")):
            self.start()  # "skipped/timed_out missing" may also be reported for an absent suite
            self.assertIn(code, self.outcome(damage=drop("suites", name)))
        for value in (None, [], "x", 1):  # malformed suites: never a 500, never adopted
            self.start()
            self.assertIn("regression_failed", self.outcome(damage=lambda e: e["suites"].update(regression=value)))
        self.mode = "static"
        self.start()
        self.assertEqual(self.outcome(), ["evidence_not_ok"])

    def test_paths_and_change_types(self):
        new = "diff --git a/{0} b/{0}\nnew file mode {1}\n--- /dev/null\n+++ b/{0}\n@@ -0,0 +1 @@\n+x\n"
        refused = []
        for patch, want in (
                (edit("workbench/docs/a.md", "b\n"), []), (new.format("workbench/docs/b.md", "100644"), []),
                (edit(SERVER, "X = 2\n"), ["protected_path", "path_not_allowed"]),
                (edit(README, "# x\n") + edit(SERVER, "X = 2\n"), ["protected_path", "path_not_allowed"]),
                (new.format("workbench/added.py", "100644"), ["protected_path", "path_not_allowed"]),
                (new.format("workbench/docs/.gitignore", "100644"), ["protected_path"]),
                (new.format("workbench/docs/conftest.py", "100644"), ["protected_path"]),
                (edit("workbench/notes.md", "m\n"), ["path_not_allowed"]),
                (new.format("workbench/docs/run.sh", "100755"), ["unsafe_change"]),
                (delete("workbench/docs/a.md"), ["unsafe_change"]),
                (rename("workbench/docs/a.md", "workbench/docs/z.md"), ["unsafe_change"]),
                (rename("workbench/notes.md", "workbench/docs/z.md"), ["path_not_allowed", "unsafe_change"])):
            with self.subTest(patch=patch[:70]):
                self.start()
                try:
                    self.assertEqual(self.outcome(patch), want)
                except workbench.WBError as e:  # test files are already refused at submission
                    self.assertEqual(e.code, 400, str(e))
                    refused.append(patch)
        self.assertEqual(refused, [new.format("workbench/docs/conftest.py", "100644")])

    def test_tickets_manual_checks_verdict_and_order(self):
        for steps, want in (((), ["open_severe_issue"]), (("in_progress", "resolved"), ["open_severe_issue"]),
                            (("closed",), [])):
            self.start()
            tid = self.new("V", severity="high", visibility="v_only", owner="V")
            for status in steps:
                self.update("human", tid, status=status, note="n")
            self.assertEqual(self.outcome(), want)
        self.start({**POLICY, "manual_checks": ["look"]})
        self.assertEqual(self.outcome(), ["manual_check_required"])
        self.start()
        self.propose()
        self.denied(400, "policy_invalid:", self.judge, manual_checks="look")
        self.assertEqual(self.judge(manual_checks=["look"]), "awaiting_decision")
        self.assertEqual(self.checks(), ["manual_check_required"])
        self.start(cap=1)
        self.assertEqual(self.outcome(edit(SERVER, "X = 2\n"), lambda e: e["suites"]["public"].update(skipped=1),
                                      verdict="fail"),
                         ["verdict_not_pass", "skipped_tests", "protected_path", "path_not_allowed"])
        self.start()
        self.propose()
        self.assertEqual(self.judge("fail"), "verdict_fail")
        self.assertNotIn("policy", self.events()[-1][2])
        self.assertEqual(self.outcome(), [])  # a failed attempt is not a human action

    def test_internal_errors_never_adopt(self):
        real = codetask.inspect_change
        codetask.inspect_change = lambda *a: 1 / 0
        try:
            self.assertEqual(self.outcome(), ["policy_error"])
        finally:
            codetask.inspect_change = real
        self.start()
        self.propose()
        self.L.db.execute("UPDATE runs SET adopt_policy=replace(adopt_policy,'workbench/docs/','workbench/') "
                          "WHERE id=?", (self.run_id,))
        self.L.db.commit()
        self.assertEqual((self.judge(), self.checks()), ("awaiting_decision", ["policy_error"]))

    def test_prior_human_action_rules_out_the_policy(self):
        self.assertEqual(self.outcome(manual_checks=["look"]), ["manual_check_required"])
        self.human("reject", reason="again")
        self.assertEqual(self.outcome(), ["prior_human_action"])


class HumanActionTests(Base, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.outcome(manual_checks=["look"])
        self.old = self.raw()

    def tearDown(self):
        self.assertEqual(self.raw()[:len(self.old)], self.old)  # history is append-only
        self.assertEqual(self.L._row(self.run_id)["candidates"], 1)

    def rerun(self, damage=None):
        self.assertEqual(self.human("supplement", mode="rerun")["state"], "supplement_running")
        self.assertEqual((self.items("runner"), self.items("V")), (["supplement_requested"], []))
        self.assertEqual(self.act("runner", "supplement_evidence", self.make(damage))["state"], "awaiting_decision")
        self.assertEqual((self.items("runner"), self.items("V")), ([], ["awaiting_decision"]))

    def test_defer_and_resume(self):
        self.denied(400, "", self.human, "defer")
        self.human("defer", reason="later")
        self.assertEqual((self.state(), self.items("V")), ("decision_deferred", ["decision_deferred"]))
        self.denied(409, "decision_deferred:", self.human, "adopt")
        self.human("resume")
        self.assertEqual((self.state(), self.items("V")), ("awaiting_decision", ["awaiting_decision"]))
        self.assertEqual(self.human("adopt")["state"], "adopted")
        _, actor, p = self.events()[-1]
        self.assertEqual((actor, p["relayed_by"], p["human_verified"], p["human_reply"]),
                         ("V", "V", False, "verbatim-reply"))
        self.assertEqual(len(self.rows("handoff_outbox")), 1)  # only the original handoff

    def test_reject_while_waiting(self):
        self.human("supplement", mode="rerun")
        self.denied(409, "supplement_pending:", self.human, "adopt")
        self.assertEqual(self.human("reject", reason="stop")["state"], "decision_rejected")
        self.assertEqual(self.items("runner"), [])
        self.denied(400, "", self.act, "runner", "supplement_evidence", self.make())

    def test_reruns_gate_adoption_and_are_limited(self):
        for damage in (lambda e: e["suites"]["holdout"].update(failures=1, exit_code=1),
                       lambda e: e["suites"].pop("regression")):
            self.rerun(damage)
            self.denied(409, "supplement_failed:", self.human, "adopt")
        self.human("supplement", mode="note", reason="checked by hand")
        self.denied(409, "supplement_failed:", self.human, "adopt")  # a note is not test evidence
        self.rerun()
        self.assertEqual(self.state(), "awaiting_decision")  # never evaluated again
        self.denied(400, "supplement_limit:", self.human, "supplement", mode="rerun")
        self.assertEqual(self.human("adopt")["state"], "adopted")
        self.assertEqual(self.events()[-1][1], "V")

    def test_only_the_right_role_acts(self):
        body = {"decision": "adopt", "human_reply": "r", "candidate_sha256": self.sha}
        for role in ("E", "runner", "human"):
            self.denied(403, "", self.act, role, "human_decision", body)
        self.denied(409, "", self.act, "V", "human_decision", {**body, "candidate_sha256": "0" * 64})
        self.denied(400, "", self.act, "V", "human_decision", {**body, "human_reply": " "})
        self.human("supplement", mode="rerun")
        for role in ("E", "V", "human"):
            self.denied(403, "", self.act, role, "supplement_evidence", self.make())


class AuditTests(Base, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.outcome(manual_checks=["secret-manual-check"])
        self.human("defer", reason="secret-defer-reason")
        self.human("resume", reason="secret-resume-reason")
        self.human("supplement", mode="rerun", reason="secret-rerun-reason")
        self.act("runner", "supplement_evidence", self.make())
        self.human("supplement", mode="note", reason="secret-note-reason")

    def test_audit_contents(self):
        before = [self.rows(t) for t in TABLES]
        for token in ("adm", self.observer):
            closed = self.L.dashboard_audit(token, self.run_id, False)
            opened = self.L.dashboard_audit(token, self.run_id, True)
            self.assertEqual((closed["evaluation"]["outcome"], closed["evaluation"]["checks"]), ("manual", []))
            self.assertEqual(opened["evaluation"]["checks"], ["manual_check_required"])
            self.assertEqual([(a["kind"], a["decided_by"]) for a in closed["actions"]],
                             [("decision_deferred", "human_relayed"), ("decision_resumed", "human_relayed"),
                              ("supplement_requested", "human_relayed"), ("supplement_ready", "runner"),
                              ("supplement_ready", "human_relayed")])
            self.assertTrue(all(set(a) == {"seq", "kind", "at", "actor", "decided_by"} for a in closed["actions"]))
            self.assertIn("secret-defer-reason", dump(opened))
            for text in ("secret-", "verbatim-reply"):
                self.assertNotIn(text, dump(closed))
            for text in (SEALED_TAIL, SEALED_OUTPUT_SHA, "test_sealed_case", "SealedEdgeTests", "secret-manual-check"):
                self.assertNotIn(text, dump([closed, opened]))
        self.assertEqual([self.rows(t) for t in TABLES], before)

    def test_nothing_reaches_e_or_the_other_views(self):
        e = self.tok["E"]
        views = [self.L.next(e), self.L.timeline(e), self.L.task_record(e), self.L.experiment_records(e),
                 self.L.tickets(e, None), self.L.dashboard_board(self.observer, self.run_id)]
        for fn in (self.L.dashboard_detail, self.L.dashboard_shared, self.L.dashboard_content):
            views.append(fn(self.observer, self.run_id, False))
        for text in ("secret-", "verbatim-reply", "manual_check", SEALED_TAIL):
            for i, view in enumerate(views):
                self.assertNotIn(text, dump(view), i)

    def test_access(self):
        run, observer, tokens, watch = self.run_id, self.observer, self.tok, self.watch
        other = self.start()["run_id"]
        self.serve()
        path = f"/ui/runs/{run}/audit"
        for token in ("", "wrong"):
            self.assertEqual(self.http("GET", path, token)[0], 401)
        for token in (*(tokens[r] for r in ALL_ROLES), *watch.values()):
            self.assertEqual(self.http("GET", path, token)[0], 403)
        for token in ("adm", observer):
            self.assertEqual(self.http("GET", path, token)[0], 200)
            self.assertEqual(self.http("POST", path, token, {})[0], 404)
            self.assertEqual(self.http("GET", "/ui/runs/missing/audit", token)[0], 404)
        self.assertEqual(self.http("GET", f"/ui/runs/{other}/audit", observer)[0], 404)


if __name__ == "__main__":
    unittest.main()
