"""Round-9 regressions: the post-adoption wrap-up of flywheel-v3, wrapup.py and the stop guard.
Expected values come from fixtures/nanopi-workbench/TASK.md (cases W01-W28). Synthetic evidence; no docker, no model."""
import copy, hashlib, json, os, shlex, socket, sqlite3, stat, subprocess, sys, unittest

import nexttask
import test_conditional_adoption as conditional
import workbench
from test_shared_area import Env, WB_DIR, fields, suite
from workbench import Ledger, canonical_bundle

SCRIPT = os.path.join(WB_DIR, "wrapup.py")
SETUP = os.path.join(WB_DIR, "resident_setup.py")
START = os.path.join(WB_DIR, "wb-start.sh")
HOLDOUT_NAME = "test_empty_input"
LESSON = {"kind": "test_gap", "attempt": 1, "text": "验收应对照实际改动的文件"}
GOAL = {"title": "下一轮做预算与停止规则", "body": "超出轮数或费用上限就停下来交给我。"}
TABLES = ("runs", "tokens", "events", "inbox", "idem", "ticket_events", "retrospectives", "wrapup_events",
          "handoff_outbox")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def proposal(sources, number=1, text="缩进多两个空格的列表项解析为子列表"):
    return {"format": "wb-proposal/1", "round": number, "title": "修复嵌套列表解析",
            "goal": {"text": "让嵌套缩进的列表按层级解析并有回归用例", "sources": list(sources)},
            "requirements": [{"id": "R1", "text": text, "sources": list(sources), "acceptance": [
                {"id": "A1", "given": "两行列表，第二行缩进两个空格", "when": "调用解析函数处理这两行",
                 "then": "第一项内含一个只有一项的子列表", "sources": list(sources)}]}],
            "out_of_scope": [], "omitted": []}


def clean_env(**extra):
    return {**{k: v for k, v in os.environ.items() if not k.startswith("WB_")}, "PYTHONIOENCODING": "utf-8", **extra}


class Base(Env):
    def start(self, workflow="flywheel-v3", gate="v_relay", cap=3, kind="code"):
        return super().start(workflow, gate, cap, kind)

    # --- the run up to and after the decision
    def judged(self):
        """One passing attempt up to awaiting_decision, with V's finished items acked."""
        self.freeze()
        if self.workflow:
            self.plan(1)
        self.candidate(1)
        self.ev = self.evidence(1, holdout=suite(0, 4))
        self.verdict(1, "pass")
        for item in self.L.inbox(self.tok["V"])["items"]:
            if item["kind"] != "awaiting_decision":
                self.L.ack(self.tok["V"], item["id"])

    def adopt(self):
        self.judged()
        self.adopted_seq = self.decide("adopt")

    def reopen(self):
        self.L.close()
        self.L = Ledger(self.path, admin_token="adm")

    def next(self):
        return self.L.next(self.tok["V"])

    def key(self):
        return self.next()["item"]["key"]

    def show(self):
        return self.L.wrapup(self.tok["V"])

    # --- the three steps
    def record(self, key="wrap-record", **kw):
        return self.L.wrapup_record(self.tok["V"], {"close": [], "new": [], "lessons": [LESSON], **kw, "key": key})

    def propose(self, key=None, **kw):
        items = kw.pop("items", None) or [self.show()["candidates"][0]["source"]]
        request = {"items": items, "exclude": [], "proposal": proposal(items), **kw, "key": key or self.key()}
        return self.L.wrapup_propose(self.tok["V"], request)

    def answer(self, decision, key=None, **kw):
        """The request V sends for the human's answer to the current draft."""
        now = self.show()
        return {"decision": decision, "human_reply": "人的原话", "reason": "" if decision == "approve" else "措辞再短一些",
                "draft_sha256": now["draft_sha256"], "bundle_sha256": now["bundle_sha256"], **kw,
                "key": key or self.key()}

    def relay(self, decision, **kw):
        return self.L.wrapup_decide(self.tok["V"], self.answer(decision, **kw))

    def revise_goal(self, goal=GOAL):
        return self.relay("revise", goal=dict(goal), human_reply=f"修改：{goal['title']}。{goal['body']}")

    def drafting(self, **kw):
        self.adopt()
        return self.record(**kw)

    def proposed(self):
        self.drafting()
        return self.propose()

    # --- checks
    def dump(self):
        self.L.db.commit()  # a pending last-activity marker is best effort and not part of the comparison
        return {t: self.rows(t) for t in TABLES}

    def denied(self, http, code, fn, *args, **kw):
        """Refused with the public code, and nothing written."""
        before = self.dump()
        text = self.refused(http, lambda: fn(*args, **kw))
        self.assertTrue(text.startswith(code), f"{code!r}: {text}")
        self.assertEqual(self.dump(), before)
        return text

    def saved(self):
        """(draft, bundle) of the latest proposal as stored."""
        return self.L.db.execute("SELECT draft,bundle FROM wrapup_events WHERE draft IS NOT NULL "
                                 "ORDER BY seq DESC LIMIT 1").fetchone()


class WorkflowTests(unittest.TestCase):
    def test_v3_is_registered_and_v1_v2_hashes_are_unchanged(self):
        v1, v2, v3 = (workbench.load_workflow(f"flywheel-v{n}") for n in (1, 2, 3))
        self.assertEqual(v1["sha256"], "a443bd5e643957df31c6db955247e2a27f49d7d192ad3c3e96a884bf7cfb429f")
        self.assertEqual(v2["sha256"], "20a3bbe4c0457af68cb7e2d0c31fad85f4ee6ff88e65bf5c9b47cd3a3f4b8c36")
        self.assertEqual(v3["version"], 3)
        registry = {}
        for n in (2, 3):
            with open(os.path.join(workbench.WORKFLOW_DIR, f"flywheel-v{n}.json"), encoding="utf-8") as f:
                registry[n] = json.load(f)
        nodes = {n: {x["id"]: x for x in reg["nodes"]} for n, reg in registry.items()}
        self.assertEqual(list(nodes[3]), list(nodes[2]))
        self.assertEqual(registry[3]["edges"], registry[2]["edges"])
        self.assertIs(nodes[2]["V5"]["implemented"], False)
        self.assertIs(nodes[3]["V5"]["implemented"], True)
        self.assertEqual(nodes[3]["V5"]["contract"], "contracts/v3/V5.md")

    def test_contract_and_skill_name_the_steps(self):
        for parts in (("workflow", "contracts", "v3", "V5.md"), ("skill", "workbench", "SKILL.md")):
            with open(os.path.join(WB_DIR, *parts), encoding="utf-8") as f:
                text = f.read()
            for word in ("wb wrapup record", "wb wrapup propose", "wb wrapup decide", "show_command", "git apply",
                         "（未核实）", "source=human", "severity", "一句话", "v_only", "goal", "不执行"):
                with self.subTest(file=parts[-1], word=word):
                    self.assertIn(word, text)

    def test_skill_waits_for_the_human_on_an_approval_item(self):
        with open(os.path.join(WB_DIR, "skill", "workbench", "SKILL.md"), encoding="utf-8") as f:
            text = f.read()
        loop = next(line for line in text.splitlines() if line.startswith("4. `wb next` again"))
        exception = loop.partition("**Exception:**")[2]
        for word in ("`awaiting_decision`", "`wrapup_approval`", "`show_command`", "restart", "end the turn",
                     "do not call `wb next` again until the human has answered"):
            with self.subTest(word=word):
                self.assertIn(word, exception)
        self.assertIn("Never give `wb say` a key of the form `item-<id>`", text)


class OpeningTests(Base, unittest.TestCase):
    def assert_none(self):
        """No wrap-up: no item, no contract, no record, no board key."""
        out = self.next()
        self.assertIsNone(out["item"])
        self.assertIsNone(out.get("contract"))  # a run without workflow has no such key
        self.assertNotIn("wrapup", out)
        self.denied(404, "wrapup_none:", self.show)
        self.denied(404, "wrapup_none:", self.record)
        self.assertNotIn("wrapup", self.L.dashboard_board("adm", self.run_id))
        self.assertEqual(self.rows("wrapup_events"), [])

    def test_human_adoption_opens_the_wrap_up(self):
        self.judged()
        self.assertNotIn("wrapup", self.L.dashboard_board("adm", self.run_id))
        self.assertEqual(self.next()["contract"]["node"], "H")
        self.adopted_seq = self.decide("adopt")
        out = self.next()
        self.assertEqual((out["item"]["kind"], out["submit"], out["contract"]["node"]), ("wrapup", [], "V5"))
        self.assertEqual((out["event"]["seq"], out["event"]["kind"]), (self.adopted_seq, "adopted"))
        self.assertEqual(out["wrapup"], self.show())
        self.assertEqual(out["wrapup"]["status"], "record")
        self.assertEqual(out["wrapup"]["adopted"],
                         {"candidate_sha256": self.sha, "attempt": 1, "evidence_seq": self.ev})
        self.assertEqual(self.L._row(self.run_id)["state"], "adopted")
        kinds = [r[0] for r in self.L.db.execute("SELECT kind FROM events ORDER BY seq")]
        self.assertEqual(kinds[-2:], ["awaiting_decision", "adopted"])

    def test_opening_is_part_of_the_adoption(self):
        self.judged()
        before = self.dump()

        def broken(*a):
            raise RuntimeError("disk")
        self.L._wrap_item = broken
        with self.assertRaises(RuntimeError):
            self.decide("adopt")
        del self.L._wrap_item
        self.assertEqual(self.dump(), before)
        self.decide("adopt")
        self.assertEqual(self.next()["item"]["kind"], "wrapup")

    def test_other_workflows_open_nothing(self):
        for workflow in ("flywheel-v1", "flywheel-v2", None):
            with self.subTest(workflow=workflow):
                self.start(workflow)
                self.adopt()
                self.assertEqual(self.L._row(self.run_id)["state"], "adopted")
                self.assert_none()

    def test_rejection_opens_nothing(self):
        self.start(cap=1)
        self.judged()
        self.decide("reject", "不需要")
        self.assertEqual(self.L._row(self.run_id)["state"], "rejected")
        self.assert_none()

    def test_run_adopted_in_an_older_ledger_stays_without_wrap_up(self):
        self.start("flywheel-v2")
        self.adopt()
        self.L.close()
        db = sqlite3.connect(self.path)
        db.execute("DROP TABLE wrapup_events")  # its triggers go with it
        db.commit()
        db.close()
        p = subprocess.run([sys.executable, "-B", SCRIPT, "show", "--ledger", self.path, "--run", self.run_id],
                           capture_output=True, encoding="utf-8", env=clean_env(), timeout=60)
        self.assertEqual((p.returncode, p.stdout), (1, ""))
        self.assertTrue(p.stderr.startswith("wrapup_no_draft:"), p.stderr)
        self.L = Ledger(self.path, admin_token="adm")
        self.assert_none()


class PolicyOpeningTests(conditional.Base, unittest.TestCase):
    def test_policy_adoption_opens_the_wrap_up(self):
        for workflow in ("flywheel-v3", "flywheel-v2"):
            with self.subTest(workflow=workflow):
                self.start(workflow=workflow)
                self.propose()
                self.assertEqual(self.judge(), "adopted")
                self.assertEqual(self.events()[-1][:2], ("adopted", "policy"))
                item = self.L.next(self.tok["V"])["item"]
                if workflow == "flywheel-v3":
                    self.assertEqual(item["kind"], "wrapup")
                    self.assertEqual(self.L.wrapup(self.tok["V"])["status"], "record")
                else:
                    self.assertIsNone(item)


class FlowTests(Base, unittest.TestCase):
    def board(self):
        return self.L.dashboard_board("adm", self.run_id)["wrapup"]

    def assert_waiting(self, kind, status):
        """The current item cannot be acked, and a reopened ledger hands out the same one."""
        before = self.next()
        self.assertEqual((before["item"]["kind"], before["wrapup"]["status"]), (kind, status))
        self.assertEqual((before["contract"]["node"], before["submit"]), ("V5", []))
        self.denied(400, "wrapup_pending:", self.L.ack, self.tok["V"], before["item"]["id"])
        self.reopen()
        after = self.next()
        for name in ("item", "event", "wrapup", "contract"):
            self.assertEqual(after[name], before[name], name)
        return before["item"]

    def test_record_propose_revise_propose_approve(self):
        self.adopt()
        events, runs = self.rows("events"), len(self.rows("runs"))
        first = self.assert_waiting("wrapup", "record")
        self.assertEqual(self.board(), {"status": "record", "draft_sha256": None})
        self.assertEqual((self.show()["tickets"], self.show()["attempts"]), ([], [1]))

        self.assertEqual(self.record(), {"ok": True, "status": "draft", "closed": 0, "created": [], "lessons": 1})
        self.assertEqual(self.assert_waiting("wrapup", "draft"), first)
        now = self.show()
        self.assertEqual((now["round"], now["revision"], len(now["candidates"])), (1, None, 1))
        self.assertEqual(now["candidates"][0]["data"]["verdict"], "pass")
        source = now["candidates"][0]["source"]

        out = self.propose()
        draft, bundle = self.saved()
        self.assertEqual((out["status"], out["draft_sha256"], out["bundle_sha256"]),
                         ("awaiting_approval", sha(draft), sha(bundle)))
        chosen = nexttask.select(nexttask.load_bundle(bundle, sha(bundle)), sha(bundle), [source])
        self.assertIn(f"selection_sha256: {sha(canonical_bundle(chosen))}", draft.decode())
        approval = self.assert_waiting("wrapup_approval", "awaiting_approval")
        self.assertNotEqual(approval["id"], first["id"])
        self.assertEqual(self.board(), {"status": "awaiting_approval", "draft_sha256": sha(draft)})
        now = self.show()
        self.assertEqual((now["draft"], now["items"], now["unselected"], now["excluded"], now["goal_source"],
                          now["show_command"]), (draft.decode(), [source], [], [], None, out["show_command"]))

        tickets = self.rows("ticket_events")
        self.assertEqual(self.relay("revise"), {"ok": True, "status": "draft", "goal_ticket": None})
        self.assertEqual(self.rows("ticket_events"), tickets)
        again = self.assert_waiting("wrapup", "draft")
        self.assertNotIn(again["id"], (first["id"], approval["id"]))
        self.assertEqual(self.show()["revision"], {"reason": "措辞再短一些", "goal_source": None,
                                                   "previous_draft": draft.decode()})

        second = self.propose(proposal=proposal([source], text="改写后的要求：列表项按缩进解析"))
        self.assertNotEqual(second["draft_sha256"], out["draft_sha256"])
        self.assert_waiting("wrapup_approval", "awaiting_approval")
        self.replace(subprocess, "Popen", lambda *a, **k: self.fail("approval must not start a process"))
        done = self.relay("approve")
        self.assertEqual((done["status"], done["goal_ticket"]), ("approved", None))
        self.assertIn("export_command", done)
        self.reopen()
        out = self.next()
        self.assertEqual((out["item"], out["contract"]), (None, None))
        now = self.show()
        self.assertEqual((now["status"], now["draft_sha256"], now["bundle_sha256"], now["show_command"]),
                         ("approved", second["draft_sha256"], second["bundle_sha256"], second["show_command"]))
        self.assertEqual(self.board(), {"status": "approved", "draft_sha256": second["draft_sha256"]})
        last = json.loads(self.L.db.execute("SELECT payload FROM wrapup_events ORDER BY seq DESC").fetchone()[0])
        self.assertEqual((last["relayed_by"], last["human_verified"], last["label"], last["human_reply"]),
                         ("V", False, workbench.RELAY_LABEL, "人的原话"))
        # the whole wrap-up wrote no event, created no run and left the run state alone
        self.assertEqual((self.rows("events"), len(self.rows("runs"))), (events, runs))
        self.assertEqual(self.L._row(self.run_id)["state"], "adopted")

    def test_reject_ends_it_and_keeps_the_records(self):
        self.drafting(new=[fields(severity="low")])
        self.propose()
        self.assertEqual(self.relay("reject"), {"ok": True, "status": "rejected", "goal_ticket": None})
        self.reopen()
        self.assertIsNone(self.next()["item"])
        self.assertEqual((self.show()["status"], len(self.listed("V")), len(self.rows("retrospectives"))),
                         ("rejected", 1, 1))
        self.assertEqual(self.L._row(self.run_id)["state"], "adopted")

    def test_replay_returns_the_first_result_without_duplicates(self):
        self.adopt()
        note = {"close": [], "new": [fields(severity="low")], "lessons": [LESSON], "key": "r"}
        steps = [(self.L.wrapup_record, note)]
        result = [self.L.wrapup_record(self.tok["V"], note)]
        source = self.show()["candidates"][0]["source"]
        steps.append((self.L.wrapup_propose, {"items": [source], "exclude": [], "proposal": proposal([source]),
                                              "key": self.key()}))
        result.append(self.L.wrapup_propose(self.tok["V"], steps[-1][1]))
        steps.append((self.L.wrapup_decide, self.answer("revise", goal=GOAL, human_reply=GOAL["title"] + GOAL["body"])))
        result.append(self.L.wrapup_decide(self.tok["V"], steps[-1][1]))
        self.reopen()
        before = self.dump()
        for (fn, request), expected in zip(steps, result):  # the state has moved on: replay comes first
            with self.subTest(step=fn.__name__):
                again = getattr(self.L, fn.__name__)
                self.assertEqual(again(self.tok["V"], copy.deepcopy(request)), expected)
                changed = {**request, **({"lessons": [{**LESSON, "text": "另一条教训的文字"}]} if "lessons" in request else
                                         {"exclude": ["x"]} if "exclude" in request else {"reason": "另一个原因"})}
                self.refused(400, again, self.tok["V"], changed)
        self.assertEqual(self.dump(), before)
        self.denied(409, "wrapup_state:", self.record, key="other")

    def test_a_write_that_fails_half_way_leaves_nothing(self):
        def broken(*a, **k):
            raise RuntimeError("disk")

        def attempt(fn, **kw):
            for name in ("_wrap_event", "_remember"):  # in the middle of the step, and its last write
                before = self.dump()
                setattr(self.L, name, broken)
                with self.subTest(step=fn.__name__, fails=name), self.assertRaises(RuntimeError):
                    fn(**kw)
                delattr(self.L, name)
                self.assertEqual(self.dump(), before)
            return fn(**kw)
        self.adopt()
        attempt(self.record, new=[fields()])
        attempt(self.propose)
        attempt(self.revise_goal)
        self.assertEqual(self.show()["status"], "draft")

    def test_steps_out_of_order_and_wrong_keys(self):
        self.adopt()
        item = self.key()
        self.denied(409, "wrapup_state:", self.propose, items=["L:" + "0" * 16])
        self.denied(409, "retro_via_wrapup:", self.L.retrospective, self.tok["V"], {"lessons": [LESSON], "key": "retro"})
        self.denied(400, "wrapup_invalid:", self.record, key=item)
        self.record()
        self.denied(400, "wrapup_invalid:", self.propose, key="item-99999")
        self.propose()
        self.denied(400, "wrapup_invalid:", self.relay, "approve", key="item-99999")
        self.denied(409, "wrapup_state:", self.propose, items=["L:" + "0" * 16])

    def test_the_table_is_append_only(self):
        self.adopt()
        for sql in ("UPDATE wrapup_events SET status='approved'", "DELETE FROM wrapup_events"):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.Error):
                self.L.db.execute(sql)

    def test_round_follows_the_task_heading(self):
        self.adopt()
        self.L.db.execute("UPDATE runs SET task='# 任务（第 8 轮）：x' WHERE id=?", (self.run_id,))
        self.L.db.commit()
        self.record()
        self.assertEqual(self.show()["round"], 9)
        source = self.show()["candidates"][0]["source"]
        self.denied(400, "wrapup_invalid:", self.propose, proposal=proposal([source], 8))
        self.propose(proposal=proposal([source], 9))

    def test_wb_commands_over_http(self):
        self.adopt()
        self.serve()
        self.assertEqual(self.wb_ok("V", "wrapup", "show"), self.show())
        note = {"close": [], "new": [], "lessons": [LESSON]}
        out = self.wb_ok("V", "wrapup", "record", "--json", json.dumps(note), "--key", "r")
        self.assertEqual(out["status"], "draft")
        source = self.show()["candidates"][0]["source"]
        request = {"items": [source], "exclude": [], "proposal": proposal([source])}
        out = self.wb_ok("V", "wrapup", "propose", "--json", json.dumps(request), "--key", self.key())
        self.assertEqual(out["status"], "awaiting_approval")
        request = self.answer("approve")
        key = request.pop("key")
        code, _, err = self.wb("E", "wrapup", "decide", "--json", json.dumps(request), "--key", key)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 403 on POST /wrapup/decide", err)
        self.assertEqual(self.wb_ok("V", "wrapup", "decide", "--json", json.dumps(request), "--key", key)["status"],
                         "approved")


class RecordTests(Base, unittest.TestCase):
    def test_closes_and_opens_tickets_and_stores_the_lesson(self):
        closing = [self.new(title=state) for state in ("open", "in_progress", "resolved")]
        for tid, state in zip(closing, ("open", "in_progress", "resolved")):
            self.move(tid, state)
        self.adopt()
        self.assertEqual([t["id"] for t in self.show()["tickets"]], closing)
        out = self.record(close=[{"id": tid, "note": "候选 1 已修复"} for tid in closing],
                          new=[fields(severity="low")])
        self.assertEqual((out["closed"], len(out["created"]), out["lessons"]), (3, 1, 1))
        for tid in closing:
            self.assertEqual(self.get("V", tid)["status"], "closed")
            last = self.L.db.execute("SELECT actor,payload FROM ticket_events WHERE ticket_id=? ORDER BY seq DESC",
                                     (tid,)).fetchone()
            self.assertEqual((last[0], json.loads(last[1])),
                             ("V", {"status": "closed", "note": "候选 1 已修复", "evidence_seq": self.ev}))
        stored = json.loads(self.L.db.execute("SELECT lessons FROM retrospectives").fetchone()[0])
        self.assertEqual(stored, [{**LESSON, "evidence_seq": self.ev, "verdict": "pass"}])
        sources = [c["source"] for c in self.show()["candidates"]]
        self.assertEqual(len(sources), len(set(sources)))
        self.assertIn(f"I:{self.run_id}/{out['created'][0]}", sources)
        self.assertFalse([s for s in sources for tid in closing if tid in s])

    def test_one_bad_part_writes_nothing(self):
        good, closed = self.new(), self.new()
        self.move(closed, "closed")
        self.adopt()
        ok = {"id": good, "note": "已修复"}
        for code, change in (
                ("ticket is closed", {"close": [ok, {"id": closed, "note": "n"}]}),
                ("wrapup_invalid:", {"close": [ok, ok]}),
                ("wrapup_invalid:", {"close": [{"id": str(i), "note": "n"} for i in range(21)]}),
                ("title is required", {"close": [ok], "new": [fields(), fields(title=...)]}),
                ("wrapup_invalid:", {"new": [fields()] * 11}),
                ("body", {"close": [ok], "new": [fields(body=f"失败于 {HOLDOUT_NAME}")]}),
                ("note", {"close": [{"id": good, "note": f"见 {HOLDOUT_NAME}"}]}),
                ("retro_holdout:", {"close": [ok], "lessons": [{**LESSON, "text": f"漏了 {HOLDOUT_NAME}"}]}),
                ("retro_invalid:", {"close": [ok], "lessons": [LESSON, {**LESSON, "attempt": 2}]}),
                ("wrapup_invalid:", {"lessons": []}), ("wrapup_invalid:", {"lessons": [LESSON] * 11}),
                ("wrapup_invalid:", {"extra": 1})):
            with self.subTest(code=code, change=list(change)):
                self.denied(400, code, self.record, **change)
        self.denied(404, "no such ticket", self.record, close=[ok, {"id": "0" * 12, "note": "n"}])
        self.record(close=[ok])


class PermissionTests(Base, unittest.TestCase):
    def test_only_v_may_use_the_wrap_up(self):
        self.adopt()
        others = [self.tok[r] for r in ("human", "E", "runner")] + [self.observer, self.watch["E"], self.watch["V"]]
        for i, token in enumerate(others):
            with self.subTest(token=i):
                self.denied(403, "", self.L.wrapup, token)
                for step in (self.L.wrapup_record, self.L.wrapup_propose, self.L.wrapup_decide):
                    self.denied(403, "", step, token, {"key": "k"})

    def test_scopes_and_rules_are_unchanged(self):
        self.assertEqual(set(workbench.SCOPES["V"]), {"read_public", "read_private", "freeze_acceptance",
                                                      "submit_verdict", "say", "read_inbox_summary", "write_ticket"})
        self.assertEqual(set(workbench.RULES), {"acceptance_frozen", "plan_ready", "candidate_ready", "evidence_ready",
                                                "verdict", "human_decision"})


class ProposalTests(Base, unittest.TestCase):
    def test_refusals_write_nothing(self):
        self.drafting(new=[fields(severity="low")])
        lesson, issue = (c["source"] for c in self.show()["candidates"])
        good = proposal([lesson])
        for code, change in (
                ("wrapup_invalid:", {"proposal": {**good, "selection_sha256": "0" * 64}}),
                ("wrapup_invalid:", {"proposal": {**good, "round": 2}}),
                ("wrapup_invalid:", {"exclude": "x"}), ("wrapup_invalid:", {"extra": 1}),
                ("unknown_source:", {"proposal": proposal([lesson, issue])}),
                ("unknown_item:", {"items": ["L:" + "0" * 16]}),
                ("source_unaccounted:", {"items": [lesson, issue], "proposal": good}),
                ("placeholder_text:", {"proposal": proposal([lesson], text="TODO 之后再补充要求")}),
                ("wrapup_holdout:", {"proposal": proposal([lesson], text=f"让 {HOLDOUT_NAME} 通过")}),
                ("export_unsafe:", {"proposal": proposal([lesson], text=f"使用令牌 {self.tok['E']}")}),
                ("export_unsafe:", {"proposal": proposal([lesson], text=f"使用令牌 {self.observer.upper()}")})):
            with self.subTest(code=code, change=list(change)):
                text = self.denied(400, code, self.propose, **{"items": [lesson], **change})
                self.assertNotIn(HOLDOUT_NAME, text)
                self.assertNotIn(self.tok["E"], text)
        self.denied(400, "wrapup_invalid:", self.L.wrapup_propose, self.tok["V"],
                    {"items": [], "exclude": [], "proposal": good, "key": self.key()})
        self.propose(items=[lesson])

    def test_v_only_tickets_never_leave_the_run(self):
        secret = f"只有 V 可见的说明，涉及 {HOLDOUT_NAME}"
        self.drafting(new=[fields(owner="V", visibility="v_only", title="仅限内部", body=secret)])
        self.assertEqual(len(self.listed("V")), 1)
        view = self.show()
        self.assertEqual([c["source"][:2] for c in view["candidates"]], ["L:"])
        self.propose()
        draft, bundle = self.saved()
        for text in (json.dumps(view, ensure_ascii=False), draft.decode(), bundle.decode()):
            self.assertNotIn("仅限内部", text)
            self.assertNotIn(HOLDOUT_NAME, text)

    def test_too_many_tickets_need_exclusions(self):
        tids = [self.new(title=f"单 {i}", severity="low") for i in range(21)]
        self.drafting()
        lesson = self.show()["candidates"][0]["source"]
        self.denied(400, "bundle_too_large:", self.propose, items=[lesson])
        self.propose(items=[lesson], exclude=[tids[0]])
        now = self.show()
        self.assertEqual(now["excluded"], [tids[0]])
        self.assertEqual(now["unselected"], [f"I:{self.run_id}/{tid}" for tid in tids[1:]])


class DecisionTests(Base, unittest.TestCase):
    def test_stale_hashes(self):
        self.proposed()
        for name in ("draft_sha256", "bundle_sha256"):
            good = self.show()[name]
            for decision in ("approve", "reject", "revise"):
                with self.subTest(name=name, decision=decision):
                    self.denied(409, "wrapup_stale:", self.relay, decision,
                                **{name: ("1" if good[0] == "0" else "0") + good[1:]})

    def test_the_hash_of_an_earlier_draft_is_stale(self):
        old = self.proposed()["draft_sha256"]
        self.relay("revise")
        source = self.show()["candidates"][0]["source"]
        self.propose(proposal=proposal([source], text="改写后的要求：列表项按缩进解析"))
        self.denied(409, "wrapup_stale:", self.relay, "approve", draft_sha256=old)

    def test_malformed_answers(self):
        self.proposed()
        for decision, change in (("revise", {"reason": ""}), ("reject", {"reason": " "}), ("approve", {"goal": GOAL}),
                                 ("reject", {"goal": GOAL}), ("approve", {"human_reply": ""}),
                                 ("approve", {"human_reply": "x" * 4097}), ("reject", {"reason": "x" * 2049}),
                                 ("adopt", {}), ("approve", {"extra": 1})):
            with self.subTest(decision=decision, change=list(change)):
                self.denied(400, "wrapup_invalid:", self.relay, decision, **change)
        self.assertEqual(self.relay("approve")["status"], "approved")


class GoalTests(Base, unittest.TestCase):
    def test_a_goal_becomes_the_humans_ticket(self):
        self.proposed()
        out = self.revise_goal()
        tid = out["goal_ticket"]
        ticket = self.get("V", tid)
        for name, value in {**GOAL, "source": "human", "owner": "E", "severity": "high", "visibility": "shared",
                            "attempt": None, "status": "open", "created_by": "human"}.items():
            self.assertEqual(ticket[name], value, name)
        self.assertEqual([(h["op"], h["actor"], h["note"]) for h in ticket["history"]],
                         [("create", "human", None), ("update", "V", workbench.RELAY_LABEL)])
        source, now = f"I:{self.run_id}/{tid}", self.show()
        self.assertEqual(now["revision"]["goal_source"], source)
        self.assertEqual({c["source"]: c["data"] for c in now["candidates"]}[source]["author"], "human")

    def test_bad_goals(self):
        self.proposed()
        long = "长" * 2731  # 8193 bytes
        for code, goal in (("wrapup_invalid:", {**GOAL, "severity": "low"}), ("title", {**GOAL, "title": ""}),
                           ("body", {**GOAL, "body": long}),
                           ("wrapup_holdout:", {**GOAL, "body": f"让 {HOLDOUT_NAME} 通过"}),
                           ("export_unsafe:", {**GOAL, "title": f"用 {self.tok['runner']}"})):
            with self.subTest(code=code):
                reply = f"{goal['title']} {goal['body']}"
                if goal["body"] == long:  # too long to be quoted in full: a reply has at most 4096 bytes
                    reply = goal["title"]
                self.denied(400, code, self.relay, "revise", goal=goal, human_reply=reply)
        for name in GOAL:
            with self.subTest(not_quoted=name):
                self.denied(400, "wrapup_invalid:", self.relay, "revise", goal=GOAL,
                            human_reply="".join(v for k, v in GOAL.items() if k != name))
        self.assertEqual(self.show()["status"], "awaiting_approval")

    def test_the_next_proposal_must_serve_the_goal(self):
        self.proposed()
        tid = self.revise_goal()["goal_ticket"]
        goal = f"I:{self.run_id}/{tid}"
        lesson = self.show()["candidates"][0]["source"]
        elsewhere = proposal([lesson, goal])
        elsewhere["goal"]["sources"] = [lesson]
        for change in ({"items": [lesson]}, {"items": [lesson, goal], "proposal": elsewhere},
                       {"items": [lesson, goal], "exclude": [tid]}):
            with self.subTest(change=list(change)):
                self.denied(400, "wrapup_invalid:", self.propose, **change)
        self.propose(items=[goal])
        issues = json.loads(self.saved()[1])["issues"]
        self.assertEqual([(x["id"], x["author"], x["severity"]) for x in issues], [(tid, "human", "high")])
        self.assertEqual(self.show()["goal_source"], goal)

    def test_v_cannot_move_the_goal_ticket_before_the_end(self):
        self.proposed()
        first = self.revise_goal()["goal_ticket"]
        source = f"I:{self.run_id}/{first}"

        def locked(tid):
            self.denied(409, "wrapup_state:", self.L.update_ticket, self.tok["V"], tid,
                        {"status": "closed", "note": "n"}, "lock")
        locked(first)
        self.update("V", first, note="只加备注")
        self.propose(items=[source])
        locked(first)
        count = len(self.listed("V"))
        self.relay("revise")  # wording only: same goal, no new ticket
        self.assertEqual((self.show()["revision"]["goal_source"], len(self.listed("V"))), (source, count))
        self.reopen()
        locked(first)
        self.propose(items=[source])
        second = self.revise_goal({"title": "先做看板提醒", "body": "收尾等待批准时在看板上提醒我"})["goal_ticket"]
        self.assertEqual(self.show()["revision"]["goal_source"], f"I:{self.run_id}/{second}")
        self.assertEqual(self.get("V", first)["status"], "open")
        locked(second)
        self.propose(items=[f"I:{self.run_id}/{second}"])
        self.relay("approve")
        self.update("V", second, status="closed", note="收尾已结束")

    def test_an_approved_bundle_starts_the_next_run(self):
        done = self.new(title="已修复的单")
        self.drafting(close=[{"id": done, "note": "已修复"}])
        self.propose()
        tid = self.revise_goal()["goal_ticket"]
        old = self.run_id
        self.propose(items=[f"I:{old}/{tid}"])
        self.relay("approve")
        made = self.L.create(None, 3, "code", "textstats", workflow="flywheel-v3", human_gate="v_relay",
                             experience=json.loads(self.saved()[1]))
        carried = self.L.tickets(made["tokens"]["V"])["tickets"]
        self.assertEqual([(t["title"], t["severity"]) for t in carried], [(GOAL["title"], "high")])
        self.assertEqual(carried[0]["origin"], {"source_run": old, "id": tid})


class ScriptTests(Base, unittest.TestCase):
    def script(self, *args, cwd=None):
        """(exit code, stdout bytes, stderr text)."""
        p = subprocess.run(args, capture_output=True, env=clean_env(), cwd=cwd, timeout=60)
        return p.returncode, p.stdout, p.stderr.decode()

    def call(self, command, *extra, ledger=None, run=None):
        return self.script(sys.executable, "-B", SCRIPT, command, "--ledger", ledger or self.path,
                           "--run", run or self.run_id, *extra)

    def assert_fails(self, code, out):
        self.assertEqual(out[:2], (1, b""), out[2])
        self.assertTrue(out[2].startswith(code), out[2])

    def assert_shown(self, status, out):
        code, raw, err = self.script(*shlex.split(out["show_command"]), cwd="/")
        self.assertEqual(code, 0, err)
        draft, bundle = self.saved()
        head, rest = raw.split(b"===== DRAFT =====\n", 1)
        self.assertEqual(head.decode().splitlines(), [
            f"status: {status}", f"draft_sha256: {sha(draft)}", f"draft_bytes: {len(draft)}",
            f"bundle_sha256: {sha(bundle)}"])
        self.assertEqual(rest[:len(draft)], draft)
        self.assertEqual(sha(draft), out["draft_sha256"])
        tail = rest[len(draft):].decode()
        self.assertTrue(tail.startswith("===== BUNDLE =====\n"), tail[:80])
        self.assertTrue(tail.endswith("===== END =====\n"), tail[-80:])
        return tail

    def test_show_prints_the_stored_bytes_in_every_state_with_a_draft(self):
        self.L.close()
        folder = os.path.join(os.path.dirname(self.path), "with space")
        os.mkdir(folder)
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(folder)
        self.path = os.path.join(folder, "ledger.sqlite")
        self.L = Ledger("ledger.sqlite", admin_token="adm")  # a relative path: the commands must still be absolute
        for decision, status in (("approve", "approved"), ("reject", "rejected")):
            with self.subTest(decision=decision):
                self.start()
                self.drafting(new=[fields(body="反向\u202e文字"), fields(title="留下的单")])
                lesson, chosen, dropped = (c["source"] for c in self.show()["candidates"])
                out = self.propose(items=[lesson], exclude=[dropped.rpartition("/")[2]])
                before = self.dump()
                tail = self.assert_shown("awaiting_approval", out)
                self.assertEqual(self.dump(), before)
                self.assertEqual(tail.splitlines()[1:4], [f"items: {lesson}", f"unselected: {chosen}",
                                                          f"excluded: {dropped.rpartition('/')[2]}"])
                self.assertIn("反向\\u202e文字", tail)
                self.assertNotIn("\u202e", tail)
                self.relay(decision)
                self.assert_shown(status, out)

    def test_show_without_a_draft(self):
        self.adopt()
        self.assert_fails("wrapup_no_draft:", self.call("show"))
        self.record()
        self.assert_fails("wrapup_no_draft:", self.call("show"))
        self.assert_fails("source_not_found:", self.call("show", run="0" * 12))
        self.assert_fails("source_not_found:", self.call("show", ledger=self.path + ".none"))
        self.assertFalse(os.path.exists(self.path + ".none"))

    def test_export_only_after_approval(self):
        base = os.path.dirname(self.path)
        out = os.path.join(base, "next-task")
        self.proposed()
        self.assert_fails("wrapup_not_approved:", self.call("export", "--out", out))
        self.assertFalse(os.path.exists(out))
        done = self.relay("approve")
        self.assert_fails("source_not_found:", self.call("export", "--out", out, ledger=self.path + ".none"))
        self.assert_fails("out_unwritable:", self.call("export", "--out", os.path.join(base, "none", "x")))
        before = self.dump()
        code, raw, err = self.script(*shlex.split(done["export_command"]), cwd="/")
        self.assertEqual(code, 0, err)
        draft, bundle = self.saved()
        self.assertEqual(raw.count(b"\n"), 1)
        self.assertEqual(json.loads(raw), {"task_sha256": sha(draft), "bundle_sha256": sha(bundle)})
        self.assertEqual(sorted(os.listdir(out)), ["TASK.next.md", "bundle.json"])
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o700)
        for name, expected in (("TASK.next.md", draft), ("bundle.json", bundle)):
            path = os.path.join(out, name)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), expected)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(self.dump(), before)
        self.assert_fails("out_exists:", self.call("export", "--out", out))
        link = os.path.join(base, "dangling")
        os.symlink(os.path.join(base, "nowhere"), link)
        self.assert_fails("out_exists:", self.call("export", "--out", link))
        self.assertFalse(os.path.exists(os.path.join(base, "nowhere")))


class StopGuardTests(Base, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.dirname(self.path)
        self.pids = os.path.join(self.root, "pids")

    def write_pids(self):
        """As left by a setup whose processes are gone and whose port refuses connections."""
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))  # bound, not listening
        with open(self.pids, "w") as f:
            json.dump({"run": self.run_id, "server": gone.pid, "runner": gone.pid,
                       "url": f"http://127.0.0.1:{s.getsockname()[1]}"}, f)

    def run_stop(self, *args, **env):
        self.L.db.commit()
        return subprocess.run(args, capture_output=True, encoding="utf-8", env=clean_env(**env), timeout=60)

    def stop(self, *extra):
        self.write_pids()
        return self.run_stop(sys.executable, "-B", SETUP, "--stop", self.root, *extra)

    def assert_refused(self, status, out):
        self.assertNotEqual(out.returncode, 0, out.stdout)
        self.assertIn(f"wrapup_pending: {status}", out.stderr)
        self.assertTrue(os.path.exists(self.pids))

    def assert_stopped(self, out, warned=False):
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse(os.path.exists(self.pids))
        self.assertEqual("wrapup_pending" in out.stdout + out.stderr, warned, out.stdout)

    def test_unfinished_wrap_up_needs_force(self):
        self.assert_stopped(self.stop())  # no wrap-up yet
        self.adopt()
        for status, step in (("record", self.record), ("draft", self.propose),
                             ("awaiting_approval", lambda: self.relay("approve"))):
            with self.subTest(status=status):
                self.assert_refused(status, self.stop())
                self.assert_stopped(self.stop("--force"), warned=True)
                step()
        self.assert_stopped(self.stop())
        self.assert_stopped(self.stop("--force"))

    def test_nothing_is_signalled_before_the_refusal(self):
        self.adopt()
        self.write_pids()
        # the marker in argv makes this process look like the setup's own runner loop
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "--runner-loop"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        with open(self.pids) as f:
            pids = json.load(f)
        with open(self.pids, "w") as f:
            json.dump({**pids, "runner": live.pid}, f)
        self.assert_refused("record", self.run_stop(sys.executable, "-B", SETUP, "--stop", self.root))
        self.assertIsNone(live.poll())

    def test_ledgers_without_a_wrap_up_stop_as_before(self):
        self.start("flywheel-v2")
        self.adopt()
        self.assert_stopped(self.stop())
        self.L.db.execute("DROP TABLE wrapup_events")
        self.assert_stopped(self.stop())
        self.L.close()
        os.rename(self.path, self.path + ".away")
        self.write_pids()
        self.assert_stopped(subprocess.run([sys.executable, "-B", SETUP, "--stop", self.root], capture_output=True,
                                           encoding="utf-8", env=clean_env(), timeout=60))
        os.rename(self.path + ".away", self.path)

    def test_wb_start_forwards_force(self):
        self.adopt()
        runs = os.path.join(self.root, "runs")
        os.mkdir(runs)
        os.symlink(self.root, os.path.join(runs, "textstats"))
        self.write_pids()
        command = ("bash", START, "stop", "textstats")
        self.assert_refused("record", self.run_stop(*command, WB_RUNS_DIR=runs))
        out = self.run_stop(*command, "--other", WB_RUNS_DIR=runs)
        self.assertNotEqual(out.returncode, 0)
        self.assertTrue(os.path.exists(self.pids))
        self.assert_stopped(self.run_stop(*command, "--force", WB_RUNS_DIR=runs), warned=True)


if __name__ == "__main__":
    unittest.main()
