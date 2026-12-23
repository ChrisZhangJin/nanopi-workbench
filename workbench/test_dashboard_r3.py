"""Round-3 dashboard regression tests: /ui/tasks, /board, /shared, /content, render.py, page rules and preview.
Expected values come from fixtures/nanopi-workbench/TASK.md; synthetic data only, no docker or browser."""
import hashlib, json, os, re, signal, subprocess, sys, tempfile, time, unittest
from urllib.request import urlopen

import render
import workbench
from test_shared_area import (ALL_ROLES, Env, OLD_SCHEMA, OPEN_SRC, OPEN_TAIL, SEALED_OUTPUT_SHA, SEALED_SRC,
                              SEALED_TAIL, WB_DIR, suite)
from workbench import Ledger

PARTS = ("board", "shared", "content")
SECRETS = ("private-reason-text", SEALED_TAIL, SEALED_OUTPUT_SHA, "test_sealed_case", "SealedEdgeTests",
           "test_empty_input", "sealed expectation 7391", "v-only-title", "v-only-body", "v-only-note")
TABLES = ("runs", "tokens", "events", "inbox", "activity", "idem", "ticket_events")


def dump(value):
    return json.dumps(value, ensure_ascii=False)


class Base(Env):
    def attempt(self, n, verdict="fail", **plan):
        if self.workflow:
            self.plan(n, **plan)
        self.candidate(n)
        seq = self.evidence(n, holdout=suite(int(verdict == "fail"), 4, int(verdict == "fail"),
                                             output_tail=SEALED_TAIL, output_sha256=SEALED_OUTPUT_SHA))
        self.verdict(n, verdict)
        return seq

    def with_tickets(self):
        self.freeze()
        self.attempt(1)
        self.shared_id = self.new("V", title="shared-title", body="| a | b |\n|---|---|\n| 1 | 2 |")
        self.hidden_id = self.new("V", title="v-only-title", body="v-only-body", owner="V", visibility="v_only")
        self.update("V", self.hidden_id, note="v-only-note")

    def board(self, token=None):
        return self.L.dashboard_board(token or self.observer, self.run_id)

    def items(self, reveal=False, token=None):
        got = self.L.dashboard_content(token or self.observer, self.run_id, reveal)["items"]
        self.assertEqual(len({i["id"] for i in got}), len(got))
        return {i["id"]: i for i in got}


class AccessTests(Base, unittest.TestCase):
    def test_who_may_read(self):
        first, observer, tokens, watch = self.run_id, self.observer, self.tok, self.watch
        other = self.start()["run_id"]
        self.serve()
        paths = ["/ui/tasks"] + [f"/ui/runs/{first}/{p}" for p in PARTS]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.http("GET", path, "")[0], 401)
                self.assertEqual(self.http("GET", path, "wrong")[0], 401)
                for token in [*(tokens[r] for r in ALL_ROLES), *watch.values()]:
                    self.assertEqual(self.http("GET", path, token)[0], 403)
                for token in (observer, "adm"):
                    self.assertEqual(self.http("GET", path, token)[0], 200)
                    self.assertEqual(self.http("POST", path, token, {})[0], 404)
        for part in PARTS:
            for token, run in ((observer, other), (observer, "missing"), ("adm", "missing")):
                self.assertEqual(self.http("GET", f"/ui/runs/{run}/{part}", token), (404, {"error": "no such run"}))
            # the role check comes before the run lookup
            self.assertEqual(self.http("GET", f"/ui/runs/missing/{part}", tokens["V"])[0], 403)
        for path in ("/records/task", "/records/experiments", "/tickets"):
            self.assertEqual(self.http("GET", path, observer)[0], 403)

    def test_reading_changes_nothing(self):
        self.with_tickets()
        before = [self.rows(t) for t in TABLES]
        for token in (self.observer, "adm"):
            self.L.dashboard_tasks(token)
            self.board(token)
            for reveal in (False, True):
                self.L.dashboard_shared(token, self.run_id, reveal)
                self.L.dashboard_content(token, self.run_id, reveal)
        self.assertEqual([self.rows(t) for t in TABLES], before)

    def test_task_list(self):
        self.with_tickets()
        first, observer = self.run_id, self.observer
        second = self.start(kind="toy")["run_id"]
        mine = self.L.dashboard_tasks(observer)
        self.assertEqual((mine["scope"], [t["id"] for t in mine["tasks"]]), ("observer", [first]))
        task = mine["tasks"][0]
        self.assertEqual(task["tickets"], {"open": 1, "in_progress": 0, "resolved": 0, "closed": 0})
        self.assertEqual((task["hidden_v_only"], task["state_label"], task["owner"]), (1, "裁决未通过", "E"))
        self.assertAlmostEqual(task["elapsed_s"], mine["now"] - task["state_since"])
        every = self.L.dashboard_tasks("adm")
        self.assertEqual((every["scope"], [t["id"] for t in every["tasks"]]), ("admin", [second, first]))
        self.assertNotIn("tickets", dump(self.L.dashboard_detail(observer, first, False)["run"]))


class PrivacyTests(Base, unittest.TestCase):
    def test_hidden_without_reveal(self):
        self.with_tickets()
        self.serve()
        for token in (self.observer, "adm"):
            for path in ("/ui/tasks", *(f"/ui/runs/{self.run_id}/{p}" for p in PARTS)):
                for query in ("", "?reveal=0", "?reveal=10"):
                    status, body = self.http("GET", path + query, token)
                    self.assertEqual(status, 200)
                    for secret in (*SECRETS, self.hidden_id):
                        self.assertNotIn(secret, dump(body), path + query)

    def test_reveal_shows_v_material_but_never_holdout_output(self):
        self.with_tickets()
        shared = self.L.dashboard_shared(self.observer, self.run_id, True)
        content = self.items(True)
        self.assertEqual(content["acceptance:private:test_sealed_case.py"]["text"], SEALED_SRC)
        self.assertIn("private-reason-text", content["attempt:1:verdict:reason"]["text"])
        self.assertEqual(content[f"ticket:{self.hidden_id}:body"]["text"], "v-only-body")
        for view in (shared, content):
            self.assertNotIn(SEALED_TAIL, dump(view))
            self.assertNotIn(SEALED_OUTPUT_SHA, dump(view))

    def test_shared_equals_what_the_roles_read(self):
        early = self.new("V", body="mentions test_sealed_case before the freeze")
        self.with_tickets()
        for token in (self.observer, "adm"):
            for reveal, role, hidden in ((False, "E", 1), (True, "V", 0)):
                got = self.L.dashboard_shared(token, self.run_id, reveal)
                self.assertEqual(got["tickets"], [self.get(role, t["id"]) for t in self.listed(role)])
                self.assertEqual(got["task"], self.L.task_record(self.tok["E"])["task"])
                self.assertEqual(got["experiments"], self.L.experiment_records(self.tok["E"])["experiments"])
                self.assertEqual(got["hidden_v_only"], hidden)
                self.assertEqual(sum(got["ticket_counts"].values()), len(got["tickets"]))
                text = {t["id"]: t["body"] for t in got["tickets"]}[early]
                self.assertEqual(text == "[已屏蔽]", not reveal)


class BoardTests(Base, unittest.TestCase):
    def ring(self, *want):
        """current, ring, role, attempt, active edge, completed, next, terminal"""
        r = self.board()["ring"]
        edge = r["active_edge"] and (r["active_edge"]["from"], r["active_edge"]["to"])
        self.assertEqual((r["current"], r["ring"], r["role"], r["attempt"], edge, " ".join(r["completed"]),
                          " ".join(r["next"]), r["terminal"]), want)

    def active(self):
        return [(n["key"], n["attempt"]) for n in self.board()["nodes"] if n["status"] == "active"]

    def test_gated_v2_run_at_every_state(self):
        self.start(cap=2)
        self.ring("V2", "V", "V", None, ("V1", "V2"), "", "E2", False)
        self.assertEqual(self.active(), [("acceptance", None)])
        self.freeze()
        self.ring("E2", "E", "E", 1, ("V2", "E1"), "V1 V2", "E3", False)
        self.plan(1)
        self.ring("E3", "E", "E", 1, ("E2", "E3"), "E2 V1 V2", "V3", False)
        self.candidate(1)
        self.ring("V3", "V", "runner", 1, ("E3", "V3"), "E2 E3 V1 V2", "V4", False)
        ev = self.evidence(1, holdout=suite(0, 4))
        self.ring("V4", "V", "V", 1, ("V3", "V4"), "E2 E3 V1 V2 V3", "E2 H", False)
        self.verdict(1, "pass")
        self.ring("H", "H", "human", 1, ("V4", "H"), "E2 E3 V1 V2 V3 V4", "E2", False)
        self.assertEqual(self.active(), [("review", 1)])
        self.decide("reject", "again")
        self.ring("E2", "E", "E", 2, ("H", "E5"), "E4 E5 V1 V2 H", "E3", False)
        self.assertEqual(self.active(), [("plan", 2)])
        self.plan(2, evidence_seq=ev)
        self.candidate(2)
        self.evidence(2, holdout=suite(0, 4))
        self.ring("V4", "V", "V", 2, ("V3", "V4"), "E2 E3 E4 E5 V1 V2 V3 H", "H", False)
        self.verdict(2, "pass")
        self.ring("H", "H", "human", 2, ("V4", "H"), "E2 E3 E4 E5 V1 V2 V3 V4 H", "", False)
        self.decide("adopt")
        self.ring(None, None, None, 2, None, "E2 E3 E4 E5 V1 V2 V3 V4 H", "", True)
        board = self.board()
        self.assertEqual([(n["key"], n["attempt"], n["status"], n["result"]) for n in board["nodes"]],
                         [("task", None, "done", None), ("acceptance", None, "done", None)]
                         + [(k, a, "done", r) for a, last in ((1, "decision_rejected"), (2, "adopted")) for k, r in
                            (("plan", None), ("candidate", None), ("evidence", "ok"), ("verdict", "pass"),
                             ("review", last))])
        self.assertEqual((len(board["states"]), len(board["edges"])), (10, 11))
        self.assertIsNone(board["run"]["elapsed_s"])

    def test_runs_without_workflow_or_gate(self):
        for kind in ("code", "toy"):
            with self.subTest(kind=kind):
                self.start(workflow=None, gate=None, kind=kind)
                self.workflow = None
                if kind == "toy":
                    self.put("V", "acceptance_frozen", {"public": {"operation": "add"}, "private": {"expected": 42}}, "f")
                else:
                    self.freeze()
                self.ring("E3", "E", "E", 1, ("V2", "E1"), "V1 V2", "V3", False)
                if kind == "toy":
                    self.put("E", "candidate_ready", {"candidate": {"operation": "add", "a": 40, "b": 2}}, "c")
                    self.put("runner", "evidence_ready", {"result": 42, "exit_code": 0}, "e")
                    self.put("V", "verdict", {"verdict": "pass", "reason": "secret toy reason"}, "v")
                else:
                    self.attempt(1, "pass")
                self.ring("H", "H", "human", 1, ("V4", "H"), "E3 V1 V2 V3 V4", "", True)
                board = self.board()
                self.assertEqual((len(board["states"]), len(board["edges"])), (6, 6))
                self.assertTrue(all(s["terminal"] == (s["id"] == "awaiting_decision") for s in board["states"]))
                self.assertIsNone([n for n in board["nodes"] if n["status"] == "active"][0]["duration_s"])
                self.assertNotIn("secret toy reason", dump(self.items()))
                if kind == "toy":
                    self.assertEqual(self.L.dashboard_shared(self.observer, self.run_id, True)["experiments"], [])
                    self.assertNotIn("acceptance:private", self.items())
                    self.assertEqual(json.loads(self.items(True)["acceptance:private"]["text"]), {"expected": 42})

    def test_v1_contract_is_preserved(self):
        self.start(workflow="flywheel-v1", gate=None)
        self.freeze()
        self.attempt(1)
        self.ring("E2", "E", "E", 2, ("V4", "E5"), "E4 E5 V1 V2 V4", "E3", False)
        self.assertEqual(self.board()["run"]["workflow"], "flywheel-v1")
        self.assertNotIn("decisions", self.L.dashboard_detail(self.observer, self.run_id, False))

    def test_times_come_from_the_ledger(self):
        self.freeze()
        self.plan(1)
        self.L.say(self.tok["E"], "chat does not count", "say")
        for i, (seq,) in enumerate(self.L.db.execute("SELECT seq FROM events WHERE run_id=? ORDER BY seq",
                                                     (self.run_id,)).fetchall()):
            self.L.db.execute("UPDATE events SET at=? WHERE seq=?", (100.0 + 10 * i * i, seq))
        self.L.db.commit()
        board = self.board()
        self.assertEqual([(t["from"], t["to"], t["at"], t["attempt"], t["after_s"]) for t in board["transitions"]],
                         [(None, "new", 100.0, None, None), ("new", "acceptance_frozen", 110.0, None, 10.0),
                          ("acceptance_frozen", "plan_ready", 140.0, 1, 30.0)])
        self.assertEqual((board["run"]["updated_at"], board["ring"]["since"]), (140.0, 140.0))
        totals = {s["id"]: s["total_s"] for s in board["states"]}
        self.assertEqual((totals["new"], totals["acceptance_frozen"], totals["candidate_ready"]), (10.0, 30.0, 0))
        self.assertAlmostEqual(totals["plan_ready"], board["now"] - 140.0)

    def test_first_generation_ledger(self):
        import sqlite3
        path = self.path + ".old"
        db = sqlite3.connect(path)
        db.executescript(OLD_SCHEMA)
        db.commit()
        db.close()
        self.L.close()
        self.L = Ledger(path, admin_token="adm")
        self.assertEqual([t["id"] for t in self.L.dashboard_tasks("adm")["tasks"]], ["old1"])
        self.assertEqual(self.L.dashboard_board("adm", "old1")["ring"]["current"], "V2")
        self.assertEqual(self.L.dashboard_shared("adm", "old1", True)["experiments"], [])
        self.assertEqual(self.L.dashboard_content("adm", "old1", True)["items"][0]["id"], "task")


class ContentTests(Base, unittest.TestCase):
    def test_declared_formats_and_text(self):
        self.with_tickets()
        got = self.items()
        for item_id, fmt, view, attempt in (
                ("task", "markdown", "task", None), ("contract:E2:produce", "markdown", "overview", None),
                ("acceptance:plan:criteria", "markdown", "task", None), ("acceptance:pass_rule", "text", "task", None),
                ("acceptance:public:test_open_words.py", "python", "task", None),
                ("attempt:1:plan:approach", "markdown", "rounds", 1), ("attempt:1:patch", "diff", "rounds", 1),
                ("attempt:1:evidence", "json", "rounds", 1), ("attempt:1:output", "text", "rounds", 1),
                ("attempt:1:verdict:summary", "markdown", "rounds", 1)):
            with self.subTest(item=item_id):
                item = got[item_id]
                self.assertEqual((item["format"], item["view"], item["attempt"]), (fmt, view, attempt))
                self.assertEqual(item["sha256"], hashlib.sha256(item["text"].encode()).hexdigest())
                self.assertFalse(item["truncated"])
                if fmt == "markdown":
                    self.assertEqual(item["doc"], render.render_markdown(item["text"]))
                else:
                    self.assertEqual(item["lines"], render.highlight(item["text"], fmt))
        self.assertEqual(got["acceptance:public:test_open_words.py"]["text"], OPEN_SRC)
        self.assertEqual(got["attempt:1:output"]["text"], OPEN_TAIL)
        self.assertNotIn(OPEN_TAIL, got["attempt:1:evidence"]["text"])
        self.assertEqual(got[f"ticket:{self.shared_id}:body"]["doc"]["blocks"][0]["type"], "table")
        ids = list(got)
        self.assertEqual(ids[0], "task")
        self.assertLess(ids.index("attempt:1:plan:verification"), ids.index("attempt:1:patch"))

    def test_long_text_is_cut_on_a_character(self):
        self.L.db.execute("UPDATE runs SET task=? WHERE id=?", ("a" + "汉" * 100000, self.run_id))
        self.L.db.commit()
        item = self.items()["task"]
        self.assertTrue(item["truncated"])
        self.assertEqual(item["text"], "a" + "汉" * 87381)
        self.assertEqual(item["doc"], {"blocks": [], "fallback": "too_large"})


def text(value):
    return {"type": "text", "text": value}


class RenderTests(unittest.TestCase):
    def blocks(self, source):
        got = render.render_markdown(source)
        self.assertIsNone(got["fallback"])
        return got["blocks"]

    def test_examples_from_the_task(self):
        self.assertEqual(self.blocks("| 项 | 值 |\n|:--|--:|\n| a | **1** |"), [
            {"type": "table", "align": ["left", "right"], "header": [[text("项")], [text("值")]],
             "rows": [[[text("a")], [{"type": "bold", "inline": [text("1")]}]]]}])
        self.assertEqual(render.highlight('{"a": 1}', "json"),
                         [[["plain", "{"], ["key", '"a"'], ["plain", ": "], ["number", "1"], ["plain", "}"]]])

    def test_untrusted_markup_stays_text(self):
        for source in ("<img src=x onerror=a> [点我](javascript:alert(1))", "[x](data:text/html,a)", "[x](/ui)",
                       "![x](https://example.com/a.png)", "[x](//example.com)"):
            self.assertEqual(self.blocks(source), [{"type": "paragraph", "inline": [text(source)]}])
        self.assertEqual(self.blocks("[x](HTTPS://example.com/a)")[0]["inline"],
                         [{"type": "link", "href": "HTTPS://example.com/a", "inline": [text("x")]}])

    def test_blocks(self):
        got = self.blocks("# T\r\n\r\n3. a\n   - b\n\n> q\n\n```py\nx = 1\n```")
        self.assertEqual([b["type"] for b in got], ["heading", "list", "quote", "code"])
        self.assertEqual((got[1]["ordered"], got[1]["start"]), (True, 3))
        self.assertEqual([b["type"] for b in got[1]["items"][0]["blocks"]], ["paragraph", "list"])
        self.assertEqual((got[3]["lang"], got[3]["text"]), ("py", "x = 1"))
        self.assertEqual(got[3]["lines"], render.highlight("x = 1", "python"))

    def test_limits_and_hostile_input(self):
        self.assertIsNone(render.render_markdown("a" * 65536)["fallback"])
        self.assertEqual(render.render_markdown("汉" * 21846), {"blocks": [], "fallback": "too_large"})
        for unit in ("[", "**", "`a``", "> ", "- ", "|", "\\", "[a](", "![", "|a\n|-\n", "```\n", "((", "*a **"):
            source = (unit * 65536)[:65536]
            started = time.monotonic()
            self.assertIn(render.render_markdown(source)["fallback"], (None, "error"))
            self.assertLess(time.monotonic() - started, 5, repr(unit))

    def test_highlight_keeps_every_line(self):
        for fmt, source in (("json", '{"a": [true, null, "x"]}\n'), ("json", "{bad"), ("python", 'x = """a\nb"""  # c\n'),
                            ("python", "def ("), ("diff", "diff --git a b\n--- a\n+++ b\n@@ -1 +1 @@\n-x\n+y\n z"),
                            ("other", "a\n\nb")):
            lines = render.highlight(source, fmt)
            self.assertEqual(["".join(p[1] for p in line) for line in lines], source.split("\n"))
        self.assertEqual([line[0][0] for line in render.highlight("diff --git a b\n--- a\n+++ b\n@@ x\n-x\n+y\n z", "diff")],
                         ["meta", "meta", "meta", "hunk", "del", "add", "plain"])


class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(WB_DIR, "dashboard.html"), encoding="utf-8") as f:
            cls.page = f.read()

    def test_containers_and_names(self):
        order = [self.page.index(f'id="{i}"') for i in ("board-tasks", "tabs", "panel-overview", "flow", "board-nodes",
                                                        "board-states", "panel-task", "panel-rounds", "board-shared",
                                                        "panel-events")]
        self.assertEqual(order, sorted(order))
        self.assertEqual(self.page.count('role="tab"'), 4)
        for name in ("data-run", "data-state", "data-step", "data-status", "data-from", "data-to", "data-ticket-id",
                     "data-format", "data-copy", "data-item", "data-node", "data-ring-state", "data-active",
                     "/ui/tasks", "/board", "/shared", "/content", "prefers-reduced-motion", "noopener noreferrer"):
            self.assertIn(name, self.page)

    def test_private_views_are_cleared(self):
        body = self.page[self.page.index("function clearPrivate()"):][:1200]
        for name in ("board-tasks", "board-nodes", "board-states", "board-shared", "chat"):
            self.assertIn(f"'{name}'", body)
        self.assertIn("viewGen++", body)

    def test_no_html_injection_or_external_resources(self):
        for name in ("insertAdjacentHTML", "outerHTML", "document.write", "eval(", "new Function", "<script src=", "<link"):
            self.assertNotIn(name, self.page)
        self.assertLessEqual(self.page.count("innerHTML"), 1)
        self.assertEqual(set(re.findall(r"https?://[^'\"\s]*", self.page)), {"http://www.w3.org/2000/svg"})


class PreviewTests(unittest.TestCase):
    def preview(self, stop, *args):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "TMPDIR": tmp, "WB_ADMIN_TOKEN": "must-be-ignored"}
            env.pop("WB_LARK_WEBHOOK_URL", None)
            p = subprocess.Popen([sys.executable, "-B", os.path.join(WB_DIR, "preview_dashboard.py"), *args], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                info = json.loads(p.stdout.readline())
                self.assertTrue(info["url"].startswith("http://127.0.0.1:"))
                self.assertNotEqual(info["admin_token"], "must-be-ignored")
                with urlopen(info["url"], timeout=30) as r:
                    self.assertIn("default-src 'none'", r.headers["Content-Security-Policy"])
                req = workbench.call(info["url"][:-3], "GET", "/ui/tasks", token=info["admin_token"])
                states = {t["id"]: t["state"] for t in req["tasks"]}
                self.assertEqual({k: states[v["run_id"]] for k, v in info["runs"].items()},
                                 {"awaiting": "awaiting_decision", "retry": "verdict_fail", "adopted": "adopted"})
                p.send_signal(stop)
                _, err = p.communicate(timeout=30)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.communicate()
            self.assertEqual(p.returncode, 0)
            self.assertEqual(os.listdir(tmp), [])
            for token in (info["admin_token"], *(r["observer_token"] for r in info["runs"].values())):
                self.assertNotIn(token, err)
            return err

    def test_loopback(self):
        self.assertEqual(self.preview(signal.SIGTERM), "")

    def test_all_interfaces_warns(self):
        self.assertIn("WARNING", self.preview(signal.SIGINT, "--host", "0.0.0.0"))


if __name__ == "__main__":
    unittest.main()
