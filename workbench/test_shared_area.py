"""Shared area of the E and V flywheels: task and experiment records, tickets, holdout guard, wb, templates."""
import ast, hashlib, json, os, re, sqlite3, subprocess, sys, tempfile, threading, unittest
from http.client import HTTPException
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import codetask
import runner_code
import workbench
from workbench import Ledger, WBError


WB_DIR = os.path.dirname(os.path.abspath(workbench.__file__))
WB = os.path.join(WB_DIR, "wb")
OPEN_SRC = '''import unittest


class OpenWordTests(unittest.TestCase):
    def test_plain_words(self):
        self.assertEqual("a b".split(), ["a", "b"])
'''
SEALED_SRC = '''import unittest

SEALED_NOTE = "sealed expectation 7391"


class SealedEdgeTests(unittest.TestCase):
    def test_empty_input(self):
        self.assertEqual("  ".split(), [], SEALED_NOTE)
'''
SEALED_LINE = 'SEALED_NOTE = "sealed expectation 7391"'
OPEN_TAIL = "Ran 3 tests in 0.004s for the open suite"
SEALED_TAIL = "AssertionError: sealed output value 5512 differs"
SEALED_OUTPUT_SHA = hashlib.sha256(b"sealed output").hexdigest()
TICKET_FIELDS = {"id", "run_id", "title", "body", "source", "severity", "owner", "visibility", "attempt", "status",
                 "created_by", "created_at", "updated_at"}
ALL_ROLES = ("E", "V", "human", "runner")


def acceptance(workflow):
    out = {"public": {"files": {"test_open_words.py": OPEN_SRC}},
           "private": {"files": {"test_sealed_case.py": SEALED_SRC}}, "pass_rule": "all suites pass"}
    if workflow:
        out["plan"] = {"strategy": "s", "criteria": "c"}
    return out


def make_patch(n):
    """A new-file patch with non-ASCII text; a different one for each attempt."""
    return (f"diff --git a/textstats/extra{n}.py b/textstats/extra{n}.py\nnew file mode 100644\n"
            f"--- /dev/null\n+++ b/textstats/extra{n}.py\n@@ -0,0 +1 @@\n+# 补丁正文 {n}\n")


def suite(code=0, run=3, failures=0, errors=0, **extra):
    return {"status": "ok", "exit_code": code, "run": run, "failures": failures, "errors": errors, **extra}


def fields(**kw):
    out = {"title": "空输入时报错", "body": "复现步骤：传入空字符串", "source": "experiment", "severity": "high",
           "owner": "E", "visibility": "shared"}
    out.update(kw)
    return {k: v for k, v in out.items() if v is not ...}  # ... drops a field


class Env:
    """Temporary ledger, optional loopback server. Mixed into unittest.TestCase classes."""

    def setUp(self):
        self.replace(runner_code, "docker_available", lambda *a, **k: False)  # static discovery
        self.replace(codetask, "check_patch_applies", lambda *a, **k: None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "ledger.sqlite")
        self.L = Ledger(self.path, admin_token="adm")
        self.addCleanup(lambda: self.L.close())
        self.start()

    def replace(self, obj, name, value):
        self.addCleanup(setattr, obj, name, getattr(obj, name))
        setattr(obj, name, value)

    def start(self, workflow="flywheel-v2", gate="v_relay", cap=3, kind="code"):
        if kind == "toy":
            made = self.L.create("add two numbers", cap)
        else:
            made = self.L.create(None, cap, "code", "textstats", workflow=workflow, human_gate=gate)
        self.workflow, self.run_id, self.tok = workflow, made["run_id"], made["tokens"]
        self.watch, self.observer = made["watch_tokens"], made["observer_token"]
        return made

    # --- run transitions
    def put(self, role, target, payload, key):
        return self.L.transition(self.tok[role], target, payload, key)["event_seq"]

    def freeze(self):
        return self.put("V", "acceptance_frozen", acceptance(self.workflow), "f")

    def plan(self, n, **extra):
        plan = {"hypothesis": f"h{n}", "approach": f"a{n}", "verification": f"v{n}"}
        payload = {"attempt": n, "plan": plan, **extra}
        if n > 1:
            plan["changes"] = f"c{n}"
        return self.put("E", "plan_ready", payload, f"p{n}")

    def candidate(self, n, **extra):
        patch = make_patch(n)
        self.sha = codetask.sha256_text(patch)
        return self.put("E", "candidate_ready", {"attempt": n, "patch": patch, "sha256": self.sha,
                        "base_sha256": self.L.repo(self.tok["E"])["sha256"], **extra}, f"c{n}")

    def evidence(self, n, public=None, holdout=None, **extra):
        public = suite(output_tail=OPEN_TAIL) if public is None else public
        holdout = suite(1, 4, 1, output_tail=SEALED_TAIL,
                        output_sha256=SEALED_OUTPUT_SHA) if holdout is None else holdout
        return self.put("runner", "evidence_ready", {"status": "ok", "candidate_sha256": self.sha, "attempt": n,
                        "suites": {"public": public, "holdout": holdout}, **extra}, f"ev{n}")

    def verdict(self, n, verdict="fail", **extra):
        payload = {"verdict": verdict, "reasons": ["private-reason-text"], **extra}
        if self.workflow:
            payload.setdefault("summary", f"summary {n}")
        return self.put("V", "verdict", payload, f"vd{n}")

    def decide(self, decision, reason=""):
        return self.put("V", "human_decision", {"decision": decision, "reason": reason,
                        "human_reply": "verbatim-human-reply", "candidate_sha256": self.sha}, f"d{self.sha[:8]}")

    # --- tickets
    def new(self, role="V", key=None, **kw):
        self.count = getattr(self, "count", 0) + 1
        return self.L.create_ticket(self.tok[role], fields(**kw), key or f"new-{self.count}")["id"]

    def update(self, role, tid, key=None, **kw):
        self.count = getattr(self, "count", 0) + 1
        return self.L.update_ticket(self.tok[role], tid, kw, key or f"upd-{self.count}")

    def get(self, role, tid):
        return self.L.ticket(self.tok[role], tid)["ticket"]

    def listed(self, role, status=None):
        return self.L.tickets(self.tok[role], status)["tickets"]

    def move(self, tid, state):
        """The human walks an open ticket to `state`."""
        for step in {"open": (), "in_progress": ("in_progress",), "resolved": ("in_progress", "resolved"),
                     "closed": ("closed",)}[state]:
            self.update("human", tid, status=step, note="n")

    def refused(self, code, fn, *args):
        with self.assertRaises(WBError) as ctx:
            fn(*args)
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))
        return str(ctx.exception)

    def rows(self, table):
        return [tuple(r) for r in self.L.db.execute(f"SELECT * FROM {table}")]

    # --- HTTP and wb
    def serve(self):
        handler = type("H", (workbench.Handler,), {"ledger": self.L, "admin_token": "adm"})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.handle_error = lambda *a: None
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def http(self, method, path, token, data=None, raw=None):
        """(status, JSON body); status 0 when the server drops the connection."""
        body = raw if raw is not None else None if data is None else json.dumps(data).encode()
        req = Request(self.base + path, method=method, data=body,
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        try:
            with urlopen(req, timeout=30) as r:
                return r.status, json.load(r)
        except HTTPError as e:
            with e:
                return e.code, json.load(e)
        except (HTTPException, OSError) as e:
            return 0, {"error": type(e).__name__}

    def wb(self, role, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("WB_")}
        env.update(WB_URL=self.base, WB_TOKEN=self.tok[role], PYTHONIOENCODING="utf-8")
        p = subprocess.run([sys.executable, "-B", WB, *args], env=env, capture_output=True, encoding="utf-8",
                           timeout=60)
        return p.returncode, p.stdout, p.stderr

    def wb_ok(self, role, *args):
        code, out, err = self.wb(role, *args)
        self.assertEqual(code, 0, err)
        value = json.loads(out)
        self.assertEqual(out, json.dumps(value, indent=2, sort_keys=True) + "\n")
        return value


class PermissionTests(Env, unittest.TestCase):
    def test_write_ticket_scope(self):
        for role in ("E", "V", "human"):
            self.assertIn("write_ticket", workbench.SCOPES[role], role)
        self.assertNotIn("write_ticket", workbench.SCOPES["runner"])

    def test_all_four_roles_read_the_same_records(self):
        self.freeze()
        self.plan(1)
        for read in (self.L.task_record, self.L.experiment_records):
            views = [read(self.tok[r]) for r in ALL_ROLES]
            for view in views[1:]:
                self.assertEqual(view, views[0])

    def test_observer_and_watch_tokens_are_refused(self):
        for token in (self.observer, self.watch["E"], self.watch["V"]):
            self.refused(403, self.L.task_record, token)
            self.refused(403, self.L.experiment_records, token)
            self.refused(403, self.L.tickets, token)
            self.refused(403, self.L.create_ticket, token, fields(), "k")

    def test_invalid_token_is_401(self):
        self.refused(401, self.L.task_record, "nope")
        self.refused(401, self.L.experiment_records, "nope")
        self.refused(401, self.L.tickets, "nope")

    def test_runner_reads_all_tickets_but_writes_none(self):
        tid = self.new("V", owner="V", visibility="v_only")
        self.assertEqual([t["id"] for t in self.listed("runner")], [tid])
        self.assertEqual(self.get("runner", tid)["id"], tid)
        self.refused(403, self.L.create_ticket, self.tok["runner"], fields(), "k")
        self.refused(403, self.L.update_ticket, self.tok["runner"], tid, {"note": "n"}, "k")


class TaskRecordTests(Env, unittest.TestCase):
    def test_new_workflow_run(self):
        rec = self.L.task_record(self.tok["E"])["task"]
        row = self.L.db.execute("SELECT * FROM runs WHERE id=?", (self.run_id,)).fetchone()
        self.assertEqual(set(rec), {"run_id", "kind", "task", "state", "fixture", "base_sha256", "workflow",
                                    "human_gate", "candidates", "max_candidates", "created_at", "updated_at", "history"})
        self.assertEqual((rec["run_id"], rec["kind"], rec["task"], rec["state"]),
                         (self.run_id, "code", row["task"], "new"))
        self.assertEqual((rec["fixture"], rec["base_sha256"]),
                         ("textstats", self.L.repo(self.tok["E"])["sha256"]))
        self.assertEqual((rec["workflow"], rec["human_gate"]), ("flywheel-v2", "v_relay"))
        self.assertEqual((rec["candidates"], rec["max_candidates"]), (0, 3))
        self.assertEqual(rec["created_at"], row["created"])
        self.assertEqual([(h["kind"], h["actor"]) for h in rec["history"]], [("task_submitted", "human")])

    def test_history_lists_events_without_payload_or_chat(self):
        self.freeze()
        self.L.say(self.tok["E"], "hello", "s1")
        self.plan(1)
        self.L.say(self.tok["V"], "hello again", "s2")
        rec = self.L.task_record(self.tok["V"])["task"]
        events = self.L.db.execute("SELECT seq,kind,actor,at FROM events WHERE run_id=? AND kind<>'chat' "
                                   "ORDER BY seq", (self.run_id,)).fetchall()
        self.assertEqual(rec["history"], [dict(e) for e in events])
        self.assertEqual([h["kind"] for h in rec["history"]], ["task_submitted", "acceptance_frozen", "plan_ready"])
        self.assertEqual(rec["updated_at"], rec["history"][-1]["at"])
        self.assertEqual(rec["state"], "plan_ready")

    def test_route(self):
        self.serve()
        self.assertEqual(self.http("GET", "/records/task", self.tok["E"]), (200, self.L.task_record(self.tok["E"])))
        self.assertEqual(self.http("GET", "/records/task", self.observer)[0], 403)


class ExperimentRecordTests(Env, unittest.TestCase):
    def records(self, role="E"):
        return self.L.experiment_records(self.tok[role])["experiments"]

    def test_record_grows_with_the_attempt(self):
        self.assertEqual(self.records(), [])
        self.freeze()
        self.assertEqual(self.records(), [])
        self.plan(1)
        expected = {"attempt": 1, "plan": {"hypothesis": "h1", "approach": "a1", "verification": "v1"},
                    "change": None, "evidence": None, "verdict": None, "decision": None}
        self.assertEqual(self.records(), [expected])
        seq = self.candidate(1)
        expected["change"] = {"seq": seq, "sha256": self.sha, "paths": ["textstats/extra1.py"],
                              "bytes": len(make_patch(1).encode("utf-8"))}
        self.assertEqual(self.records(), [expected])
        seq = self.evidence(1)
        expected["evidence"] = {"seq": seq, "status": "ok",
                                "public": {"exit_code": 0, "run": 3, "failures": 0, "errors": 0},
                                "holdout": {"passed": False, "run": 4, "failed": 1}}
        self.assertEqual(self.records(), [expected])
        seq = self.verdict(1)
        expected["verdict"] = {"seq": seq, "verdict": "fail", "summary": "summary 1"}
        self.assertEqual(self.records(), [expected])

    def test_attempts_are_ordered_and_adoption_is_recorded(self):
        self.freeze()
        self.plan(1)
        self.candidate(1)
        ev = self.evidence(1)
        self.verdict(1)
        self.plan(2, evidence_seq=ev)
        self.candidate(2)
        self.evidence(2, holdout=suite(0, 4))
        self.verdict(2, "pass")
        seq = self.decide("adopt")
        first, second = self.records()
        self.assertEqual((first["attempt"], second["attempt"]), (1, 2))
        self.assertIsNone(first["decision"])
        self.assertEqual(second["evidence"]["holdout"], {"passed": True, "run": 4, "failed": 0})
        self.assertEqual(second["decision"], {"seq": seq, "outcome": "adopted", "reason": ""})

    def test_run_without_workflow_starts_at_the_candidate(self):
        self.start(workflow=None, gate=None)
        self.freeze()
        self.assertEqual(self.records(), [])
        self.candidate(1)
        rec = self.records()
        self.assertEqual([r["attempt"] for r in rec], [1])
        self.assertIsNone(rec[0]["plan"])
        self.assertIsNone(rec[0]["evidence"])

    def test_route(self):
        self.freeze()
        self.plan(1)
        self.serve()
        self.assertEqual(self.http("GET", "/records/experiments", self.tok["runner"]),
                         (200, self.L.experiment_records(self.tok["runner"])))


class HoldoutLeakTests(Env, unittest.TestCase):
    def leak(self, text, evidence=()):
        public = {"files": {"test_open_words.py": OPEN_SRC}}
        files = {"test_sealed_case.py": SEALED_SRC}
        private = {"files": files, "sha256": codetask.files_sha256(files)}
        return workbench.holdout_leak(text, public, private, list(evidence))

    def test_names(self):
        for text in ("失败于test_empty_input用例", "see test_sealed_case.py", "module test_sealed_case fails",
                     "class SealedEdgeTests", "TEST_EMPTY_INPUT"):
            with self.subTest(text=text):
                self.assertIs(self.leak(text), True)
        for text in ("空输入未处理", "test_empty_input_extra", "test_plain_words", "OpenWordTests"):
            with self.subTest(text=text):
                self.assertIs(self.leak(text), False)

    def test_hashes(self):
        whole = codetask.files_sha256({"test_sealed_case.py": SEALED_SRC})
        one = hashlib.sha256(SEALED_SRC.encode()).hexdigest()
        evidence = [{"status": "ok", "suites": {"public": suite(), "holdout": suite(output_sha256=SEALED_OUTPUT_SHA)}}]
        for digest in (whole, one, SEALED_OUTPUT_SHA):
            self.assertIs(self.leak(f"哈希 {digest}", evidence), True)
            self.assertIs(self.leak(f"哈希 {digest[:12]}", evidence), True)
        self.assertIs(self.leak("哈希 " + hashlib.sha256(b"unrelated").hexdigest(), evidence), False)

    def test_copied_lines(self):
        evidence = [{"status": "ok", "suites": {"public": suite(output_tail=OPEN_TAIL),
                                                "holdout": suite(output_tail=SEALED_TAIL + "\n" + OPEN_TAIL)}}]
        self.assertIs(self.leak("看这行：" + SEALED_LINE), True)
        self.assertIs(self.leak("输出为 " + SEALED_TAIL, evidence), True)
        self.assertIs(self.leak("输出为 " + OPEN_TAIL, evidence), False)

    def test_nothing_frozen(self):
        self.assertIs(workbench.holdout_leak("test_empty_input", None, None, []), False)


class HoldoutTicketTests(Env, unittest.TestCase):
    def test_shared_fields_written_by_v_or_human_are_checked(self):
        self.freeze()
        for role in ("V", "human"):
            for name in ("title", "body"):
                with self.subTest(role=role, field=name):
                    text = self.refused(400, self.L.create_ticket, self.tok[role],
                                        fields(**{name: "失败于 test_empty_input"}), "k")
                    self.assertIn(name, text)
                    self.assertIn("holdout", text)
                    self.assertNotIn("test_empty_input", text)
        self.assertEqual(self.listed("V"), [])
        tid = self.new("V")
        text = self.refused(400, self.L.update_ticket, self.tok["V"], tid, {"note": "见 test_empty_input"}, "k")
        self.assertIn("note", text)
        self.assertIn("holdout", text)
        self.assertNotIn("test_empty_input", text)

    def test_v_only_tickets_may_name_the_holdout(self):
        self.freeze()
        tid = self.new("V", owner="V", visibility="v_only", body="test_empty_input 失败")
        self.assertEqual(self.get("V", tid)["body"], "test_empty_input 失败")

    def test_text_written_before_the_freeze_is_masked_for_e(self):
        tid = self.new("V", body="计划加入 test_empty_input")
        self.freeze()
        seen = self.get("E", tid)
        self.assertEqual(seen["body"], "[已屏蔽]")
        self.assertEqual(seen["title"], fields()["title"])
        self.assertEqual(self.listed("E")[0]["body"], "[已屏蔽]")
        self.assertEqual(self.get("V", tid)["body"], "计划加入 test_empty_input")

    def test_text_written_by_e_is_neither_refused_nor_masked(self):
        self.freeze()
        tid = self.new("E", body="我猜有 test_empty_input")
        self.assertEqual(self.get("E", tid)["body"], "我猜有 test_empty_input")


class WbTests(Env, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.serve()

    def test_records(self):
        self.freeze()
        self.plan(1)
        self.assertEqual(self.wb_ok("E", "record", "task"), self.L.task_record(self.tok["E"]))
        self.assertEqual(self.wb_ok("E", "record", "experiments"), self.L.experiment_records(self.tok["E"]))

    def test_ticket_commands(self):
        self.freeze()
        self.plan(1)
        out = self.wb_ok("V", "ticket", "new", "--title", "标题", "--body", "正文", "--source", "review", "--severity",
                         "low", "--owner", "E", "--visibility", "shared", "--attempt", "1", "--key", "t-1")
        tid = out["id"]
        self.assertEqual(out, {"ok": True, "id": tid, "status": "open"})
        self.assertEqual(self.get("V", tid)["attempt"], 1)
        out = self.wb_ok("E", "ticket", "update", tid, "--status", "in_progress", "--note", "开始", "--key", "t-2")
        self.assertEqual(out, {"ok": True, "id": tid, "status": "in_progress"})
        self.assertEqual(self.wb_ok("E", "ticket", "show", tid), self.L.ticket(self.tok["E"], tid))
        self.assertEqual(self.wb_ok("E", "ticket", "list"), self.L.tickets(self.tok["E"]))
        self.assertEqual(self.wb_ok("E", "ticket", "list", "--status", "open"), {"tickets": []})

    def test_server_refusals(self):
        for args, prefix in ((("ticket", "show", "nope"), "wb: error: HTTP 404 on GET /tickets/nope: "),
                             (("ticket", "new", "--title", "t", "--body", "b", "--source", "task", "--severity", "urgent",
                               "--owner", "E", "--key", "k"), "wb: error: HTTP 400 on POST /tickets: ")):
            with self.subTest(args=args[:2]):
                code, out, err = self.wb("E", *args)
                self.assertEqual((code, out), (1, ""), err)
                self.assertTrue(err.startswith(prefix), err)

    def test_commands_are_described_at_the_top_of_wb(self):
        with open(WB, encoding="utf-8") as f:
            doc = ast.get_docstring(ast.parse(f.read()))
        for words in ("wb record", "experiments", "wb ticket"):
            self.assertIn(words, doc)


class DocumentTests(unittest.TestCase):
    def read(self, *parts):
        with open(os.path.join(WB_DIR, *parts), encoding="utf-8") as f:
            return f.read()

    def test_templates_name_the_commands(self):
        for node, words in {"E1": ("wb ticket list", "wb record experiments"),
                            "E4": ("wb ticket list", "wb record experiments"),
                            "V4": ("wb ticket new", "v_only"), "V5": ("wb ticket new", "v_only")}.items():
            text = self.read("workflow", "contracts", "v2", node + ".md")
            self.assertEqual(workbench.validate_contract(text), [], node)
            for word in words:
                with self.subTest(node=node, word=word):
                    self.assertIn(word, text)

    def test_guide(self):
        text = self.read("docs", "guides", "shared-area.md")
        for word in ("任务记录", "实验记录", "问题单", "holdout", "shared", "v_only", "运行",
                     "human", "runner", "observer", "watch", "open", "in_progress", "resolved", "closed"):
            with self.subTest(word=word):
                self.assertIn(word, text)


class CreateTests(Env, unittest.TestCase):
    def test_create_and_read_back(self):
        self.freeze()
        self.plan(1)
        out = self.L.create_ticket(self.tok["V"], fields(attempt=1), "t-1")
        self.assertEqual(out, {"ok": True, "id": out["id"], "status": "open"})
        self.assertIsInstance(out["id"], str)
        ticket = self.get("E", out["id"])
        self.assertEqual(set(ticket), TICKET_FIELDS | {"history"})
        for name, value in fields(attempt=1, status="open", created_by="V", run_id=self.run_id).items():
            self.assertEqual(ticket[name], value, name)
        self.assertEqual(ticket["history"], [{"op": "create", "actor": "V", "at": ticket["created_at"],
                                              "status": "open", "note": None}])
        self.assertEqual(ticket["updated_at"], ticket["created_at"])

    def test_required_and_unknown_fields(self):
        for name in ("title", "body", "source", "severity", "owner"):
            with self.subTest(missing=name):
                self.refused(400, self.L.create_ticket, self.tok["V"], fields(**{name: ...}), "k")
        for name in ("status", "id", "note"):
            with self.subTest(extra=name):
                self.refused(400, self.L.create_ticket, self.tok["V"], fields(**{name: "open"}), "k")

    def test_values_are_validated(self):
        bad = {"title": ("", " \n", 5, "x" * 201), "body": ("", "\t ", None, "x" * 8193), "source": ("chat", None),
               "severity": ("urgent", 1), "owner": ("human", "runner"), "visibility": ("private", 1)}
        for name, values in bad.items():
            for value in values:
                with self.subTest(field=name, value=str(value)[:10]):
                    self.refused(400, self.L.create_ticket, self.tok["V"], fields(**{name: value}), "k")
        self.assertEqual(self.listed("V"), [])

    def test_every_listed_value_is_accepted(self):
        for name, values in {"source": ("task", "experiment", "review", "human", "other"),
                             "severity": ("low", "medium", "high", "critical"), "owner": ("E", "V")}.items():
            for value in values:
                self.assertEqual(self.get("V", self.new("V", **{name: value}))[name], value)

    def test_visibility_default_depends_on_the_creator(self):
        self.assertEqual(self.get("V", self.new("E", visibility=...))["visibility"], "shared")
        self.assertEqual(self.get("V", self.new("V", owner="V", visibility=...))["visibility"], "v_only")
        self.assertEqual(self.get("V", self.new("human", owner="V", visibility=...))["visibility"], "v_only")

    def test_v_only_restrictions(self):
        self.refused(403, self.L.create_ticket, self.tok["E"], fields(owner="V", visibility="v_only"), "k")
        self.refused(400, self.L.create_ticket, self.tok["V"], fields(owner="E", visibility="v_only"), "k")

    def test_attempt_must_exist(self):
        self.refused(400, self.L.create_ticket, self.tok["V"], fields(attempt=1), "k")
        self.assertIsNone(self.get("V", self.new(attempt=None))["attempt"])
        self.freeze()
        self.plan(1)
        self.assertEqual(self.get("V", self.new(attempt=1))["attempt"], 1)
        self.refused(400, self.L.create_ticket, self.tok["V"], fields(attempt=2), "k")
        self.refused(400, self.L.create_ticket, self.tok["V"], fields(attempt="1"), "k")


class ReadTests(Env, unittest.TestCase):
    def test_list_order_filter_and_visibility(self):
        a = self.new("E", title="A")
        b = self.new("V", title="B", owner="V", visibility="v_only")
        c = self.new("human", title="C")
        self.move(c, "in_progress")
        for role in ("V", "human", "runner"):
            self.assertEqual([t["id"] for t in self.listed(role)], [a, b, c])
        self.assertEqual([t["id"] for t in self.listed("E")], [a, c])
        self.assertEqual([t["id"] for t in self.listed("V", "open")], [a, b])
        self.assertEqual([t["id"] for t in self.listed("E", "in_progress")], [c])
        self.assertEqual(self.listed("V", "closed"), [])
        for ticket in self.listed("V"):
            self.assertEqual(set(ticket), TICKET_FIELDS)
        self.refused(400, self.L.tickets, self.tok["V"], "done")

    def test_hidden_and_missing_tickets_look_the_same_to_e(self):
        tid = self.new("V", owner="V", visibility="v_only")
        self.assertEqual(self.refused(404, self.L.ticket, self.tok["E"], tid),
                         self.refused(404, self.L.ticket, self.tok["E"], "nope"))
        self.assertEqual(self.refused(404, self.L.update_ticket, self.tok["E"], tid, {"note": "n"}, "k1"),
                         self.refused(404, self.L.update_ticket, self.tok["E"], "nope", {"note": "n"}, "k2"))


class UpdateTests(Env, unittest.TestCase):
    def test_life_cycle_and_history(self):
        tid = self.new("V")
        out = self.update("E", tid, status="in_progress", note="开始处理")
        self.assertEqual(out, {"ok": True, "id": tid, "status": "in_progress"})
        self.assertEqual(self.update("E", tid, note="评论")["status"], "in_progress")
        self.update("E", tid, status="resolved", note="已处理")
        self.update("V", tid, status="closed", note="已确认")
        ticket = self.get("V", tid)
        self.assertEqual([(h["op"], h["actor"], h["status"], h["note"]) for h in ticket["history"]],
                         [("create", "V", "open", None), ("update", "E", "in_progress", "开始处理"),
                          ("update", "E", "in_progress", "评论"), ("update", "E", "resolved", "已处理"),
                          ("update", "V", "closed", "已确认")])
        for item in ticket["history"]:
            self.assertEqual(set(item), {"op", "actor", "at", "status", "note"})
        self.assertEqual(ticket["status"], "closed")
        self.assertEqual(ticket["updated_at"], ticket["history"][-1]["at"])
        self.refused(400, self.L.update_ticket, self.tok["V"], tid, {"note": "n"}, "k")

    def test_bad_requests(self):
        tid = self.new("V")
        for bad in ({}, {"status": "done"}, {"note": " "}, {"note": 1}, {"note": "x" * 4097},
                    {"note": "n", "title": "new title"}, {"status": "closed"}):
            with self.subTest(fields=str(bad)[:40]):
                self.refused(400, self.L.update_ticket, self.tok["V"], tid, bad, "k")
        self.assertEqual(len(self.get("V", tid)["history"]), 1)

    def test_transition_rules(self):
        """Owner is E: E acts as the owning ring, V as the other one."""
        legal = {("open", "in_progress"): ("E", "human"), ("in_progress", "open"): ("E", "human"),
                 ("in_progress", "resolved"): ("E", "human"), ("open", "closed"): ("V", "human"),
                 ("resolved", "closed"): ("V", "human"), ("resolved", "in_progress"): ("V", "human")}
        for (old, new), allowed in legal.items():
            for role in ("E", "V", "human"):
                with self.subTest(old=old, new=new, role=role):
                    tid = self.new("V")
                    self.move(tid, old)
                    if role in allowed:
                        self.assertEqual(self.update(role, tid, status=new, note="n")["status"], new)
                    else:
                        self.refused(403, self.L.update_ticket, self.tok[role], tid, {"status": new, "note": "n"}, "k")
        for old, new in (("open", "open"), ("open", "resolved"), ("resolved", "open"), ("closed", "open")):
            with self.subTest(old=old, new=new):
                tid = self.new("V")
                self.move(tid, old)
                self.refused(400, self.L.update_ticket, self.tok["human"], tid, {"status": new, "note": "n"}, "k")


class StorageTests(Env, unittest.TestCase):
    def test_table_is_append_only(self):
        columns = [r[1] for r in self.L.db.execute("PRAGMA table_info(ticket_events)")]
        self.assertEqual(set(columns), {"seq", "run_id", "ticket_id", "op", "actor", "payload", "at"})
        self.new("V")
        for sql in ("UPDATE ticket_events SET actor='E'", "DELETE FROM ticket_events"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.L.db.execute(sql)
            self.L.db.rollback()
        self.assertEqual(len(self.rows("ticket_events")), 1)

    def test_key_replays_the_first_result(self):
        first = self.L.create_ticket(self.tok["V"], fields(), "t-1")
        self.assertEqual(self.L.create_ticket(self.tok["V"], fields(), "t-1"), first)
        self.refused(400, self.L.create_ticket, self.tok["V"], fields(title="other"), "t-1")
        step = self.L.update_ticket(self.tok["E"], first["id"], {"status": "in_progress"}, "t-2")
        self.assertEqual(self.L.update_ticket(self.tok["E"], first["id"], {"status": "in_progress"}, "t-2"), step)
        self.assertEqual(len(self.listed("V")), 1)
        self.assertEqual(len(self.get("V", first["id"])["history"]), 2)

    def test_bad_keys(self):
        tid = self.new("V")
        for key in (None, "", "item-1", "item-x"):
            with self.subTest(key=key):
                self.refused(400, self.L.create_ticket, self.tok["V"], fields(), key)
                self.refused(400, self.L.update_ticket, self.tok["V"], tid, {"note": "n"}, key)


class RouteTests(Env, unittest.TestCase):
    def test_ticket_routes(self):
        self.serve()
        code, out = self.http("POST", "/tickets", self.tok["V"], {**fields(), "key": "t-1"})
        self.assertEqual((code, out), (200, {"ok": True, "id": out.get("id"), "status": "open"}))
        path = "/tickets/" + out["id"]
        self.assertEqual(self.http("POST", path, self.tok["E"], {"status": "in_progress", "key": "t-2"}),
                         (200, {"ok": True, "id": out["id"], "status": "in_progress"}))
        self.assertEqual(self.http("GET", path, self.tok["E"]), (200, self.L.ticket(self.tok["E"], out["id"])))
        self.assertEqual(self.http("GET", "/tickets", self.tok["E"]), (200, self.L.tickets(self.tok["E"])))
        self.assertEqual(self.http("GET", "/tickets?status=open", self.tok["E"]), (200, {"tickets": []}))
        self.assertEqual(len(self.http("GET", "/tickets?status=in_progress", self.tok["E"])[1]["tickets"]), 1)

    def test_error_codes(self):
        self.serve()
        good = {**fields(), "key": "k"}
        for want, method, path, token, data in (
                (401, "GET", "/tickets", "nope", None), (403, "GET", "/tickets", self.observer, None),
                (403, "POST", "/tickets", self.tok["runner"], good), (400, "GET", "/tickets?status=x", self.tok["V"], None),
                (400, "POST", "/tickets", self.tok["V"], {**good, "severity": "urgent"}),
                (400, "POST", "/tickets", self.tok["V"], fields()),
                (404, "GET", "/tickets/nope", self.tok["V"], None)):
            with self.subTest(path=path, want=want):
                code, out = self.http(method, path, token, data)
                self.assertEqual((code, set(out)), (want, {"error"}))

MASK = "[已屏蔽]"


def leak(text, private_src="", public_src="", evidence=(), **private):
    files = {"test_sealed_case.py": private_src}
    part = {"files": files, "sha256": codetask.files_sha256(files), **private}
    return workbench.holdout_leak(text, {"files": {"test_open_words.py": public_src}}, part, list(evidence))


def ev(public=None, holdout=None):
    return {"status": "ok", "suites": {"public": public or suite(), "holdout": holdout or suite()}}


class LeakNames(unittest.TestCase):
    def test_identifier_boundaries(self):
        for text, want in (("(test_empty_input)", True), ("测试test_empty_input，失败", True), ("Test_Empty_Input", True),
                           ("x.test_empty_input()", True), ("mytest_empty_input", False), ("test_empty_input2", False),
                           ("_test_empty_input", False), ("test_empty", False), ("test_sealed_case", True),
                           ("中test_sealed_case.py中", True), ("test_sealed_cases", False),
                           ("SEALEDEDGETESTS", True), ("SealedEdgeTestsX", False)):
            with self.subTest(text=text):
                self.assertIs(leak(text, SEALED_SRC), want)

    def test_only_test_like_names_count(self):
        src = ("import unittest\n\n\nclass Helper:\n    def prepare(self):\n        pass\n\n\n"
               "class MyTESTBox(unittest.TestCase):\n    def test_one_thing(self):\n        pass\n")
        for text, want in (("Helper", False), ("prepare", False), ("MyTestBox", True), ("test_one_thing", True)):
            with self.subTest(text=text):
                self.assertIs(leak(text, src), want)

    def test_names_that_are_also_public_do_not_count(self):
        public = SEALED_SRC.replace("SealedEdgeTests", "OtherTests")
        self.assertIs(leak("test_empty_input", SEALED_SRC, public), False)
        self.assertIs(leak("SealedEdgeTests", SEALED_SRC, public), True)


class LeakHashes(unittest.TestCase):
    def test_length_case_and_position(self):
        digest = hashlib.sha256(SEALED_SRC.encode()).hexdigest()
        for text, want in ((digest[20:32], True), (digest[20:31], False), (digest.upper(), True),
                           ("哈希" + digest[-12:] + "结尾", True), (digest[:12] + " " + "0" * 12, True)):
            with self.subTest(text=text):
                self.assertIs(leak(text, SEALED_SRC), want)

    def test_every_evidence_counts_but_public_output_does_not(self):
        shas = [hashlib.sha256(x).hexdigest() for x in (b"one", b"two", b"open")]
        evidence = [ev(suite(output_sha256=shas[2]), suite(output_sha256=shas[0])), ev(None, suite(output_sha256=shas[1]))]
        self.assertEqual([leak(s, SEALED_SRC, evidence=evidence) for s in shas], [True, True, False])


class LeakLines(unittest.TestCase):
    def test_length_and_content_of_the_line(self):
        for line, want in (("value = 'abcdefghij'", True), ("v" * 20, True), ("v" * 19, False), ("# " + "=" * 40, False),
                           ("- - - - - - - - - - - 1", True)):
            with self.subTest(line=line):
                self.assertIs(leak(f"原文：{line}。", f"\n{line}\n"), want)
                self.assertIs(leak(f"原文：{line}。", evidence=[ev(None, suite(output_tail=f"x\n{line}\n"))]), want)

    def test_part_of_a_line_is_not_a_copy(self):
        self.assertIs(leak("value = compute(1, 2)", "value = compute(1, 2) + remaining_terms\n"), False)

    def test_lines_that_are_also_public_do_not_count(self):
        line = "value = compute(1, 2) + remaining_terms"
        for text, kw in ((line, {"public_src": f"{line}\n"}),
                         (line, {"evidence": [ev(suite(output_tail=f"{line}\n"), suite(output_tail=line))]})):
            self.assertIs(leak(text, line + "\n", **kw), False)
        self.assertIs(leak(line, line + "\n"), True)


class LeakMissingParts(unittest.TestCase):
    def test_incomplete_input_never_raises(self):
        check = lambda *a: workbench.holdout_leak(*a)
        toy = {"result": 42, "exit_code": 0}
        for public in (None, {}, {"operation": "add"}):
            for private in (None, {}, {"expected": 42}):
                for evidence in ([], [toy], [{"suites": {}}], [{"suites": {"public": suite()}}], [ev()]):
                    self.assertIs(check("普通文字 42 test_x " + "ab" * 20, public, private, evidence), False)

    def test_remaining_checks_still_apply(self):
        whole = hashlib.sha256(b"whole").hexdigest()
        self.assertIs(workbench.holdout_leak(whole, None, {"sha256": whole}, []), True)
        self.assertIs(workbench.holdout_leak("test_empty_input", None, {"files": {"test_a.py": SEALED_SRC}}, []), True)
        self.assertIs(workbench.holdout_leak(SEALED_TAIL, None, {}, [ev(None, suite(output_tail=SEALED_TAIL))]), True)


class TicketGuard(Env, unittest.TestCase):
    def test_evidence_content_is_refused(self):
        self.freeze()
        self.plan(1)
        self.candidate(1)
        self.evidence(1)
        tid = self.new("E")
        for text in (SEALED_TAIL, SEALED_OUTPUT_SHA[:16], SEALED_LINE):
            for role in ("V", "human"):
                with self.subTest(text=text, role=role):
                    msg = self.refused(400, self.L.create_ticket, self.tok[role], fields(body=text), "k")
                    self.assertIn("body", msg)
                    self.assertIn("holdout", msg)
                    self.assertNotIn(text, msg)
                    msg = self.refused(400, self.L.update_ticket, self.tok[role], tid, {"note": text}, "k")
                    self.assertIn("note", msg)
                    self.assertNotIn(text, msg)
        self.new("V", body=OPEN_TAIL)  # public output may be quoted

    def test_notes_on_v_only_tickets_are_not_checked(self):
        self.freeze()
        tid = self.new("V", owner="V", visibility="v_only", title="test_sealed_case")
        self.update("human", tid, note="test_empty_input")
        self.assertEqual(self.get("runner", tid)["history"][-1]["note"], "test_empty_input")
        self.assertEqual(self.listed("E", "open"), [])

    def test_masking_is_per_field_and_only_for_e(self):
        tid = self.new("human", title="关于 test_empty_input", body="普通正文")
        self.update("V", tid, note="见 SealedEdgeTests")
        self.update("V", tid, note="普通备注")
        self.update("E", tid, note="猜测 test_empty_input")
        raw = self.get("V", tid)
        stored = self.rows("ticket_events")
        self.assertEqual(self.get("E", tid), raw)  # nothing frozen yet
        self.freeze()
        seen = self.get("E", tid)
        self.assertEqual((seen["title"], seen["body"]), (MASK, "普通正文"))
        self.assertEqual([h["note"] for h in seen["history"]], [None, MASK, "普通备注", "猜测 test_empty_input"])
        self.assertEqual({k: v for k, v in seen.items() if k not in ("title", "history")},
                         {k: v for k, v in raw.items() if k not in ("title", "history")})
        self.assertEqual(self.listed("E")[0]["title"], MASK)
        for role in ("V", "human", "runner"):
            self.assertEqual(self.get(role, tid), raw)
        self.assertEqual(self.rows("ticket_events"), stored)

    def test_later_evidence_masks_older_text(self):
        self.freeze()
        tid = self.new("V", body=SEALED_TAIL)
        self.assertEqual(self.get("E", tid)["body"], SEALED_TAIL)
        self.plan(1)
        self.candidate(1)
        self.evidence(1)
        self.assertEqual(self.get("E", tid)["body"], MASK)

    def test_e_learns_nothing_from_its_own_text(self):
        self.freeze()
        tid = self.new("E", title="test_sealed_case", body=SEALED_LINE)
        self.assertEqual(self.update("E", tid, status="in_progress", note="SealedEdgeTests")["status"], "in_progress")
        for view in (self.get("E", tid), self.get("V", tid)):
            self.assertEqual((view["title"], view["body"], view["history"][-1]["note"]),
                             ("test_sealed_case", SEALED_LINE, "SealedEdgeTests"))


class WbEdges(Env, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.serve()

    def test_values_are_left_to_the_server(self):
        tid = self.new("V")
        new = ("ticket", "new", "--title", "t", "--body", "b", "--key", "k")
        for args, prefix in (
                (("ticket", "list", "--status", "bogus"), "wb: error: HTTP 400 on GET /tickets"),
                (("ticket", "update", tid, "--status", "bogus", "--key", "k"), f"wb: error: HTTP 400 on POST /tickets/{tid}: "),
                ((*new, "--source", "bogus", "--severity", "low", "--owner", "E"), "wb: error: HTTP 400 on POST /tickets: "),
                ((*new, "--source", "task", "--severity", "low", "--owner", "X"), "wb: error: HTTP 400 on POST /tickets: "),
                ((*new, "--source", "task", "--severity", "low", "--owner", "V", "--visibility", "v_only"),
                 "wb: error: HTTP 403 on POST /tickets: ")):
            with self.subTest(args=args):
                code, out, err = self.wb("E", *args)
                self.assertEqual((code, out), (1, ""), err)
                self.assertTrue(err.startswith(prefix), err)
        self.assertEqual(len(self.rows("ticket_events")), 1)

    def test_omitted_options_use_the_server_defaults(self):
        out = self.wb_ok("V", "ticket", "new", "--title", "t", "--body", "b", "--source", "task", "--severity", "low",
                         "--owner", "V", "--key", "k")
        ticket = self.get("V", out["id"])
        self.assertEqual((ticket["visibility"], ticket["attempt"]), ("v_only", None))
        self.assertEqual(self.wb_ok("E", "ticket", "list"), {"tickets": []})
        self.wb_ok("V", "ticket", "update", out["id"], "--note", "只评论", "--key", "k2")
        self.assertEqual(self.wb_ok("V", "ticket", "show", out["id"])["ticket"]["history"][-1]["note"], "只评论")


class Unchanged(unittest.TestCase):
    def read(self, *parts):
        with open(os.path.join(WB_DIR, *parts), "rb") as f:
            return f.read()

    def test_v2_still_loads_without_new_events(self):
        wf = workbench.load_workflow("flywheel-v2")
        self.assertIs(next(n for n in wf["nodes"] if n["id"] == "V5")["implemented"], False)
        self.assertEqual(set(workbench.RULES), {"acceptance_frozen", "plan_ready", "candidate_ready", "evidence_ready",
                                                "verdict", "human_decision"})

    def test_guide_names_the_rules(self):
        text = self.read("docs", "guides", "shared-area.md").decode("utf-8")
        for word in ("任务记录", "实验记录", "问题单", "holdout", "v_only", "in_progress", "resolved", "closed"):
            self.assertIn(word, text)

OLD_SCHEMA = """
CREATE TABLE runs(id TEXT PRIMARY KEY, task TEXT NOT NULL, state TEXT NOT NULL, acceptance_public TEXT,
  acceptance_private TEXT, candidates INTEGER NOT NULL DEFAULT 0, max_candidates INTEGER NOT NULL, created REAL NOT NULL);
CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, kind TEXT NOT NULL,
  actor TEXT NOT NULL, payload TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE inbox(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, role TEXT NOT NULL,
  event_seq INTEGER NOT NULL, kind TEXT NOT NULL, acked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE tokens(token TEXT PRIMARY KEY, run_id TEXT NOT NULL, role TEXT NOT NULL);
CREATE TABLE idem(run_id TEXT NOT NULL, role TEXT NOT NULL, key TEXT NOT NULL, fingerprint TEXT NOT NULL,
  result TEXT NOT NULL, PRIMARY KEY(run_id, role, key));
INSERT INTO runs(id,task,state,max_candidates,created) VALUES('old1','add numbers','new',2,5.0);
INSERT INTO events(run_id,kind,actor,payload,at) VALUES('old1','task_submitted','human','{"task": "add numbers"}',6.0);
INSERT INTO inbox(run_id,role,event_seq,kind) VALUES('old1','V',1,'task_submitted');
INSERT INTO tokens VALUES('tokE','old1','E'),('tokV','old1','V'),('tokH','old1','human'),('tokR','old1','runner');
"""


class RecordEdges(Env, unittest.TestCase):
    def records(self, role="E"):
        return self.L.experiment_records(self.tok[role])["experiments"]

    def task_rec(self):
        return self.L.task_record(self.tok["E"])["task"]

    def toy_to_evidence(self):
        self.put("V", "acceptance_frozen", {"public": {"operation": "add"}, "private": {"expected": 42}}, "f")
        self.put("E", "candidate_ready", {"attempt": 1, "candidate": {"operation": "add", "a": 40, "b": 2}}, "c")
        self.put("runner", "evidence_ready", {"result": 42, "exit_code": 0}, "e")

    def test_toy_run(self):
        self.start(kind="toy")
        self.toy_to_evidence()
        rec = self.task_rec()
        self.assertEqual((rec["kind"], rec["task"]), ("toy", "add two numbers"))
        for name in ("fixture", "base_sha256", "workflow", "human_gate"):
            self.assertIsNone(rec[name], name)
        for role in ALL_ROLES:
            self.assertEqual(self.records(role), [])
        self.refused(400, self.L.create_ticket, self.tok["V"], fields(attempt=1), "k")
        tid = self.new("V", body="shared text 42")
        self.assertEqual(self.get("E", tid)["body"], "shared text 42")

    def test_plain_code_run_takes_the_plan_from_the_candidate(self):
        self.start(workflow=None, gate=None)
        self.assertIsNone(self.task_rec()["workflow"])
        self.assertIsNone(self.task_rec()["human_gate"])
        self.freeze()
        self.candidate(1, plan={"approach": "use a regex"})
        self.assertEqual(self.records()[0]["plan"], {"approach": "use a regex"})
        self.evidence(1)
        seq = self.verdict(1)
        self.assertEqual(self.records()[0]["verdict"], {"seq": seq, "verdict": "fail", "summary": None})
        self.candidate(2)
        self.assertEqual([(r["attempt"], r["plan"]) for r in self.records()], [(1, {"approach": "use a regex"}), (2, None)])

    def test_v1_workflow_run(self):
        self.start(workflow="flywheel-v1", gate=None)
        self.freeze()
        self.plan(1)
        self.assertEqual(self.task_rec()["workflow"], "flywheel-v1")
        self.assertIsNone(self.task_rec()["human_gate"])
        self.assertEqual(self.records()[0]["plan"]["hypothesis"], "h1")

    def test_missing_evidence_values(self):
        self.freeze()
        self.plan(1)
        self.candidate(1)
        seq = self.evidence(1, public={"exit_code": None, "run": 2}, holdout={}, status="inconclusive")
        self.assertEqual(self.records()[0]["evidence"],
                         {"seq": seq, "status": "inconclusive",
                          "public": {"exit_code": None, "run": 2, "failures": None, "errors": None},
                          "holdout": {"passed": False, "run": 0, "failed": 0}})

    def test_holdout_that_ran_nothing_is_not_passed(self):
        self.freeze()
        self.plan(1)
        self.candidate(1)
        self.evidence(1, holdout=suite(0, 0))
        self.assertEqual(self.records()[0]["evidence"]["holdout"], {"passed": False, "run": 0, "failed": 0})

    def test_decisions_belong_to_their_attempt(self):
        self.start(cap=2)
        self.freeze()
        self.plan(1)
        self.candidate(1)
        ev = self.evidence(1, holdout=suite(0, 4))
        self.verdict(1, "pass")
        self.assertIsNone(self.records()[0]["decision"])
        self.assertEqual(self.records()[0]["verdict"]["verdict"], "pass")
        first = self.decide("reject", "撇号处理不对")
        self.plan(2, evidence_seq=ev)
        self.candidate(2)
        self.evidence(2)
        self.verdict(2)
        second = self.decide("reject", "仍然不对")
        self.assertEqual([r["decision"] for r in self.records()],
                         [{"seq": first, "outcome": "decision_rejected", "reason": "撇号处理不对"},
                          {"seq": second, "outcome": "rejected", "reason": "仍然不对"}])
        self.assertEqual([r["plan"]["approach"] for r in self.records()], ["a1", "a2"])

    def test_nothing_private_in_the_records(self):
        self.freeze()
        self.plan(1)
        self.candidate(1)
        open_sha = hashlib.sha256(b"open output").hexdigest()
        self.evidence(1, public=suite(output_tail=OPEN_TAIL, output_sha256=open_sha), holdout=suite(
            0, 4, output_tail=SEALED_TAIL, output_sha256=SEALED_OUTPUT_SHA))
        self.verdict(1, "pass")
        self.decide("adopt")
        for role in ALL_ROLES:
            for view in (self.L.task_record(self.tok[role]), self.L.experiment_records(self.tok[role])):
                text = json.dumps(view, ensure_ascii=False)
                for secret in ("private-reason-text", "verbatim-human-reply", OPEN_TAIL, SEALED_TAIL, open_sha,
                               SEALED_OUTPUT_SHA, "test_sealed_case", "test_empty_input", "SealedEdgeTests", "补丁正文"):
                    self.assertNotIn(secret, text)

    def test_records_cover_only_the_own_run(self):
        self.freeze()
        self.plan(1)
        first = (self.L.task_record(self.tok["E"]), self.L.experiment_records(self.tok["E"]))
        old = self.tok["E"]
        self.start()
        self.freeze()
        self.assertEqual(self.records(), [])
        self.assertEqual(len(self.task_rec()["history"]), 2)
        self.assertEqual((self.L.task_record(old), self.L.experiment_records(old)), first)

    def test_reading_records_writes_nothing(self):
        self.freeze()
        self.plan(1)
        tables = ("runs", "events", "inbox", "activity", "idem")
        before = [self.rows(t) for t in tables]
        self.L.task_record(self.tok["E"])
        self.L.experiment_records(self.tok["E"])
        self.assertEqual([self.rows(t) for t in tables], before)


class OldLedgers(Env, unittest.TestCase):
    def test_ledger_without_the_table(self):
        self.freeze()
        self.plan(1)
        before = (self.L.task_record(self.tok["E"]), self.L.experiment_records(self.tok["E"]))
        self.L.db.execute("DROP TABLE IF EXISTS ticket_events")
        self.L.db.commit()
        self.L.close()
        self.L = Ledger(self.path)
        self.assertEqual((self.L.task_record(self.tok["E"]), self.L.experiment_records(self.tok["E"])), before)
        tid = self.new("V", attempt=1)
        self.assertEqual(self.get("E", tid)["attempt"], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.L.db.execute("DELETE FROM ticket_events")
        self.L.db.rollback()

    def test_tickets_survive_reopening(self):
        tid = self.new("V")
        self.update("E", tid, status="in_progress", note="n")
        before = self.L.ticket(self.tok["V"], tid)
        self.L.close()
        self.L = Ledger(self.path)
        self.assertEqual(self.L.ticket(self.tok["V"], tid), before)

    def test_first_generation_toy_ledger(self):
        path = self.path + ".old"
        db = sqlite3.connect(path)
        db.executescript(OLD_SCHEMA)
        db.commit()
        db.close()
        self.L.close()
        self.L = Ledger(path)
        rec = self.L.task_record("tokE")["task"]
        self.assertEqual((rec["run_id"], rec["kind"], rec["created_at"], rec["updated_at"]), ("old1", "toy", 5.0, 6.0))
        self.assertIsNone(rec["workflow"])
        self.assertEqual(rec["history"], [{"seq": 1, "kind": "task_submitted", "actor": "human", "at": 6.0}])
        self.assertEqual(self.L.experiment_records("tokR"), {"experiments": []})
        tid = self.L.create_ticket("tokV", fields(), "k")["id"]
        self.assertEqual([t["id"] for t in self.L.tickets("tokE")["tickets"]], [tid])

STATES = ("open", "in_progress", "resolved", "closed")
OWNER_MOVES = {("open", "in_progress"), ("in_progress", "open"), ("in_progress", "resolved")}
CONFIRM_MOVES = {("open", "closed"), ("resolved", "closed"), ("resolved", "in_progress")}


class ValidationEdges(Env, unittest.TestCase):
    def test_limits_count_utf8_bytes(self):
        for name, limit in (("title", 200), ("body", 8192)):
            exact = "中" * (limit // 3) + "a" * (limit % 3)
            self.assertEqual(len(exact.encode("utf-8")), limit)
            self.assertEqual(self.get("V", self.new("V", **{name: exact}))[name], exact)
            self.refused(400, self.L.create_ticket, self.tok["V"], fields(**{name: exact + "a"}), "k")
        tid = self.new("V")
        exact = "中" * 1365 + "a"
        self.update("V", tid, note=exact)
        self.assertEqual(self.get("V", tid)["history"][-1]["note"], exact)
        self.refused(400, self.L.update_ticket, self.tok["V"], tid, {"note": exact + "a"}, "k")

    def test_text_is_stored_verbatim(self):
        tid = self.new("V", title="  标题 ", body="\n正文\n\n")
        self.update("V", tid, note=" 备注\n")
        ticket = self.get("E", tid)
        self.assertEqual((ticket["title"], ticket["body"], ticket["history"][-1]["note"]),
                         ("  标题 ", "\n正文\n\n", " 备注\n"))

    def test_attempt_type_and_range(self):
        self.freeze()
        self.plan(1)
        for value in (True, False, 0, -1, 2, "1", [1]):
            with self.subTest(value=value):
                self.refused(400, self.L.create_ticket, self.tok["V"], fields(attempt=value), "k")
        self.assertIsNone(self.get("V", self.new("V"))["attempt"])

    def test_attempt_without_workflow_exists_from_the_candidate(self):
        self.start(workflow=None, gate=None)
        self.freeze()
        self.refused(400, self.L.create_ticket, self.tok["V"], fields(attempt=1), "k")
        self.candidate(1)
        self.assertEqual(self.get("V", self.new("V", attempt=1))["attempt"], 1)

    def test_containers_are_not_values(self):
        for name in ("title", "body", "source", "severity", "owner", "visibility"):
            for value in ([], {}, ["E"]):
                with self.subTest(field=name, value=value):
                    self.refused(400, self.L.create_ticket, self.tok["V"], fields(**{name: value}), "k")
        tid = self.new("V")
        for bad in ({"status": ["open"]}, {"note": ["n"]}):
            self.refused(400, self.L.update_ticket, self.tok["V"], tid, bad, "k")

    def test_created_by_is_the_token_role(self):
        for role in ("E", "V", "human"):
            ticket = self.get("V", self.new(role))
            self.assertEqual((ticket["created_by"], ticket["history"][0]["actor"]), (role, role))
        self.refused(400, self.L.create_ticket, self.tok["E"], fields(created_by="V"), "k")

    def test_every_pair_of_states(self):
        for owner in ("E", "V"):
            for old in STATES:
                for new in STATES:
                    allowed = {(old, new) in OWNER_MOVES: {owner, "human"},
                               (old, new) in CONFIRM_MOVES: {"V", "human"}}.get(True)
                    for role in ("E", "V", "human"):
                        with self.subTest(owner=owner, old=old, new=new, role=role):
                            tid = self.new("V", owner=owner)
                            self.move(tid, old)
                            if allowed and role in allowed:
                                self.assertEqual(self.update(role, tid, status=new, note="n")["status"], new)
                            else:
                                self.refused(403 if allowed else 400, self.L.update_ticket, self.tok[role], tid,
                                             {"status": new, "note": "n"}, "k")
                                self.assertEqual(self.get("V", tid)["status"], old)

    def test_note_is_required_only_to_resolve_or_close(self):
        tid = self.new("V")
        self.update("E", tid, status="in_progress")
        self.refused(400, self.L.update_ticket, self.tok["E"], tid, {"status": "resolved"}, "k")
        self.update("E", tid, status="resolved", note="n")
        self.refused(400, self.L.update_ticket, self.tok["V"], tid, {"status": "closed"}, "k")
        self.update("V", tid, status="in_progress")

    def test_anyone_who_sees_an_unclosed_ticket_may_comment(self):
        for owner in ("E", "V"):
            tid = self.new("human", owner=owner)
            for state in ("open", "in_progress", "resolved"):
                if state != "open":
                    self.update("human", tid, status=state, note="n")
                for role in ("E", "V", "human"):
                    self.assertEqual(self.update(role, tid, note="n")["status"], state)
            self.update("human", tid, status="closed", note="n")
            for role in ("E", "V", "human"):
                self.refused(400, self.L.update_ticket, self.tok[role], tid, {"note": "n"}, "k")


class OrderOfChecks(Env, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.freeze()

    def test_token_then_role_then_fields(self):
        tid = self.new("V")
        bad = {"nonsense": 1}
        for code, token in ((401, "nope"), (403, self.tok["runner"]), (403, self.observer), (403, self.watch["V"]),
                            (400, self.tok["V"])):
            with self.subTest(code=code):
                self.refused(code, self.L.create_ticket, token, bad, None)
                self.refused(code, self.L.update_ticket, token, tid, bad, None)
        for code, token in ((401, "nope"), (403, self.observer), (403, self.watch["E"]), (400, self.tok["runner"])):
            self.refused(code, self.L.tickets, token, "bad")

    def test_fields_and_key_before_ticket_lookup(self):
        self.refused(400, self.L.update_ticket, self.tok["V"], "nope", {"nonsense": 1}, "k")
        self.refused(400, self.L.update_ticket, self.tok["V"], "nope", {"note": "n"}, "item-3")
        self.L.create_ticket(self.tok["V"], fields(), "used")
        self.refused(400, self.L.update_ticket, self.tok["V"], "nope", {"note": "n"}, "used")
        self.refused(404, self.L.update_ticket, self.tok["V"], "nope", {"note": "n"}, "fresh")

    def test_lookup_before_the_holdout_check(self):
        self.refused(404, self.L.update_ticket, self.tok["V"], "nope", {"note": "test_empty_input"}, "k")

    def test_hidden_closed_ticket_is_still_404_for_e(self):
        tid = self.new("V", owner="V", visibility="v_only")
        self.move(tid, "closed")
        self.assertEqual(self.refused(404, self.L.update_ticket, self.tok["E"], tid, {"status": "open"}, "k"),
                         self.refused(404, self.L.update_ticket, self.tok["E"], "nope", {"status": "open"}, "k"))

    def test_transition_before_role_before_holdout(self):
        tid = self.new("V", owner="V")
        self.refused(400, self.L.update_ticket, self.tok["E"], tid, {"status": "resolved", "note": "n"}, "k")
        self.refused(403, self.L.update_ticket, self.tok["E"], tid, {"status": "closed", "note": "n"}, "k")
        tid = self.new("V", owner="E")
        self.refused(403, self.L.update_ticket, self.tok["V"], tid,
                     {"status": "in_progress", "note": "test_empty_input"}, "k")

    def test_http_bodies_that_are_not_objects(self):
        self.serve()
        tid = self.new("V")
        for path in ("/tickets", "/tickets/" + tid):
            for raw in (b"[]", b"null", b"5", b'"text"'):
                with self.subTest(path=path, raw=raw):
                    self.assertEqual(self.http("POST", path, "nope", raw=raw)[0], 401)
                    self.assertEqual(self.http("POST", path, self.tok["runner"], raw=raw)[0], 403)
                    self.assertEqual(self.http("POST", path, self.tok["V"], raw=raw)[0], 400)
            self.assertEqual(self.http("POST", path, "nope", raw=b"{not json")[0], 400)

    def test_http_observer_and_watch(self):
        self.serve()
        tid = self.new("V")
        for token in (self.observer, self.watch["E"], self.watch["V"], self.watch["runner"]):
            for path in ("/records/task", "/records/experiments", "/tickets", "/tickets/" + tid):
                self.assertEqual(self.http("GET", path, token)[0], 403, path)
            self.assertEqual(self.http("POST", "/tickets", token, {**fields(), "key": "k"})[0], 403)
            self.assertEqual(self.http("POST", "/tickets/" + tid, token, {"note": "n", "key": "k"})[0], 403)


class Idempotency(Env, unittest.TestCase):
    def test_replay_after_close(self):
        made = self.L.create_ticket(self.tok["V"], fields(), "a")
        step = self.L.update_ticket(self.tok["E"], made["id"], {"status": "in_progress", "note": "n"}, "b")
        self.update("human", made["id"], status="resolved", note="n")
        done = self.L.update_ticket(self.tok["V"], made["id"], {"status": "closed", "note": "n"}, "c")
        before = self.rows("ticket_events")
        self.assertEqual(self.L.create_ticket(self.tok["V"], fields(), "a"), made)
        self.assertEqual(self.L.update_ticket(self.tok["E"], made["id"], {"status": "in_progress", "note": "n"}, "b"),
                         step)
        self.assertEqual(self.L.update_ticket(self.tok["V"], made["id"], {"status": "closed", "note": "n"}, "c"), done)
        self.assertEqual(done["status"], "closed")
        self.assertEqual(self.rows("ticket_events"), before)

    def test_replay_comes_before_the_holdout_check(self):
        made = self.L.create_ticket(self.tok["V"], fields(body="test_empty_input"), "a")
        self.freeze()
        self.assertEqual(self.L.create_ticket(self.tok["V"], fields(body="test_empty_input"), "a"), made)
        self.assertEqual(len(self.listed("V")), 1)

    def test_key_belongs_to_one_request(self):
        one, two = self.new("V"), self.new("V")
        self.L.update_ticket(self.tok["V"], one, {"note": "n"}, "a")
        self.refused(400, self.L.update_ticket, self.tok["V"], two, {"note": "n"}, "a")
        self.refused(400, self.L.update_ticket, self.tok["V"], one, {"note": "m"}, "a")
        self.refused(400, self.L.create_ticket, self.tok["V"], fields(), "a")
        self.L.say(self.tok["V"], "hi", "chat-1")
        self.refused(400, self.L.create_ticket, self.tok["V"], fields(), "chat-1")

    def test_key_is_per_role_and_per_run(self):
        ids = [self.L.create_ticket(self.tok[r], fields(), "same")["id"] for r in ("E", "V", "human")]
        self.start()
        ids.append(self.L.create_ticket(self.tok["V"], fields(), "same")["id"])
        self.assertEqual(len(set(ids)), 4)


class StorageEdges(Env, unittest.TestCase):
    SIDE = ("runs", "events", "inbox", "activity")

    def committed(self):
        db = sqlite3.connect(self.path)
        try:
            return [db.execute(f"SELECT * FROM {t}").fetchall() for t in ("ticket_events", "idem")]
        finally:
            db.close()

    def test_failed_requests_store_nothing(self):
        self.freeze()
        hidden = self.new("V", owner="V", visibility="v_only")
        tid = self.new("V")
        shut = self.new("V")
        self.move(shut, "closed")
        before = self.committed()
        make, change = self.L.create_ticket, self.L.update_ticket
        for code, fn, args in (
                (403, make, (self.tok["runner"], fields(), "k")), (400, make, (self.tok["V"], fields(severity="x"), "k")),
                (403, make, (self.tok["E"], fields(owner="V", visibility="v_only"), "k")),
                (400, make, (self.tok["V"], fields(body="test_empty_input"), "k")),
                (404, change, (self.tok["E"], hidden, {"note": "n"}, "k")),
                (400, change, (self.tok["V"], shut, {"note": "n"}, "k")),
                (400, change, (self.tok["V"], tid, {"status": "resolved", "note": "n"}, "k")),
                (403, change, (self.tok["V"], tid, {"status": "in_progress"}, "k")),
                (400, change, (self.tok["V"], tid, {"note": "test_empty_input"}, "k"))):
            self.refused(code, fn, *args)
            self.assertEqual(self.committed(), before)
        self.assertTrue(make(self.tok["V"], fields(), "k")["ok"])  # the key was never used up

    def test_history_and_replay_result_are_one_commit(self):
        tid = self.new("V")
        before = self.committed()
        for table in ("idem", "ticket_events"):
            with self.subTest(blocked=table):
                self.L.db.execute(f"CREATE TRIGGER block_it BEFORE INSERT ON {table} "
                                  "BEGIN SELECT RAISE(ABORT, 'blocked'); END")
                self.L.db.commit()
                with self.assertRaises(Exception):
                    self.L.create_ticket(self.tok["V"], fields(), "k")
                with self.assertRaises(Exception):
                    self.L.update_ticket(self.tok["V"], tid, {"note": "n"}, "k")
                self.L.db.execute("DROP TRIGGER block_it")
                self.L.db.commit()
                self.assertEqual(self.committed(), before)

    def test_other_connections_cannot_rewrite_history(self):
        self.new("V")
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        for sql in ("UPDATE ticket_events SET payload='{}'", "UPDATE ticket_events SET at=0 WHERE seq=1",
                    "DELETE FROM ticket_events WHERE seq=1"):
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(sql)
            db.rollback()

    def views(self):
        out = [self.L.next(self.tok[r]) for r in ALL_ROLES] + [self.L.timeline(self.tok[r]) for r in ALL_ROLES]
        detail = self.L.dashboard_detail(self.observer, self.run_id, False)
        for status in detail["roles"].values():
            status.pop("seconds_since_activity")  # depends on the clock
        return out + [detail, self.L.dashboard_runs(self.observer)]

    def test_tickets_leave_the_run_alone(self):
        self.freeze()
        self.plan(1)
        before, views = [self.rows(t) for t in self.SIDE], self.views()
        tid = self.new("V", attempt=1)
        self.move(tid, "resolved")
        self.update("V", tid, status="closed", note="n")
        self.listed("E")
        self.get("E", tid)
        self.assertEqual([self.rows(t) for t in self.SIDE], before)
        self.assertEqual(self.views(), views)

    def test_usable_after_the_run_has_ended(self):
        self.freeze()
        self.plan(1)
        self.candidate(1)
        self.evidence(1, holdout=suite(0, 4))
        self.verdict(1, "pass")
        self.decide("adopt")
        tid = self.new("V", attempt=1)
        self.update("E", tid, status="in_progress")
        self.assertEqual(self.get("E", tid)["status"], "in_progress")
        self.assertEqual(self.L.task_record(self.tok["V"])["task"]["state"], "adopted")

    def test_order_does_not_depend_on_the_clock_or_updates(self):
        self.replace(workbench.time, "time", lambda: 1000.0)
        ids = [self.new("V", title=f"t{i}") for i in range(6)]
        self.move(ids[0], "resolved")
        self.assertEqual([t["id"] for t in self.listed("E")], ids)
        self.assertEqual([h["status"] for h in self.get("E", ids[0])["history"]], ["open", "in_progress", "resolved"])

    def test_ids_do_not_count_up(self):
        ids = [self.new("V", owner="V", visibility="v_only") for _ in range(8)]
        self.assertEqual(len(set(ids)), 8)
        for base in (10, 16):
            try:
                numbers = [int(i, base) for i in ids]
            except ValueError:
                continue
            self.assertNotEqual(numbers, list(range(numbers[0], numbers[0] + 8)))


class RunIsolation(Env, unittest.TestCase):
    def test_other_runs_tickets_do_not_exist(self):
        tid = self.new("V")
        before = self.rows("ticket_events")
        self.start()
        for role in ("E", "V", "human"):
            self.assertEqual(self.listed(role), [])
            self.assertEqual(self.refused(404, self.L.ticket, self.tok[role], tid),
                             self.refused(404, self.L.ticket, self.tok[role], "nope"))
            self.assertEqual(self.refused(404, self.L.update_ticket, self.tok[role], tid, {"note": "n"}, "k"),
                             self.refused(404, self.L.update_ticket, self.tok[role], "nope", {"note": "n"}, "k"))
        self.assertEqual(self.rows("ticket_events"), before)

    def test_attempts_of_other_runs_do_not_count(self):
        self.freeze()
        self.plan(1)
        self.start()
        self.refused(400, self.L.create_ticket, self.tok["V"], fields(attempt=1), "k")


class VerdictSummaryPrivacy(Env, unittest.TestCase):
    def test_summary_of_a_run_without_workflow_is_not_forwarded(self):
        self.start(workflow=None, gate=None)
        self.freeze()
        self.candidate(1)
        self.evidence(1)
        seq = self.verdict(1, summary="test_empty_input fails")
        for role in ALL_ROLES:
            with self.subTest(role=role):
                self.assertEqual(self.L.experiment_records(self.tok[role])["experiments"][0]["verdict"],
                                 {"seq": seq, "verdict": "fail", "summary": None})
        self.assertNotIn("test_empty_input", json.dumps(self.L.timeline(self.tok["E"])))


if __name__ == "__main__":
    unittest.main()
