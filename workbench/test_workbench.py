"""Focused tests for the pull-inbox workbench (stdlib unittest only; no model calls)."""
import json, os, sys, tempfile, threading, unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from nanopi_e import NanopiError, extract_candidate, scrubbed_env
import workbench
from workbench import Ledger, WBError, call

ACCEPTANCE = {"public": {"operation": "add", "inputs": [40, 2]}, "private": {"expected": 42}}


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "t.sqlite")
        self.ledger = Ledger(self.path)
        created = self.ledger.create("add two fixed numbers", max_candidates=2)
        self.run, self.tok = created["run_id"], created["tokens"]

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()

    def inbox(self, role):
        return self.ledger.inbox(self.tok[role])["items"]

    def ack_all(self, role):
        for item in self.inbox(role):
            self.ledger.ack(self.tok[role], item["id"])

    def submit(self, role, target, payload, key):
        return self.ledger.transition(self.tok[role], target, payload, key)

    def freeze(self):
        self.submit("V", "acceptance_frozen", ACCEPTANCE, "f")

    def candidate(self, n, b, key=None):
        return self.submit("E", "candidate_ready", {"attempt": n, "candidate": {"operation": "add", "a": 40, "b": b}},
                           key or f"c{n}")

    def evidence(self, result, key="ev"):
        return self.submit("runner", "evidence_ready", {"result": result, "exit_code": 0}, key)

    def state(self):
        return self.ledger.timeline(self.tok["human"])["run"]["state"]

    # --- inbox semantics -------------------------------------------------------------------------
    def test_initial_work_goes_only_to_v_inbox(self):
        self.assertEqual([i["kind"] for i in self.inbox("V")], ["task_submitted"])
        self.assertEqual(self.inbox("E"), [])
        self.assertEqual(self.inbox("runner"), [])

    def test_unacked_items_are_redelivered_and_acked_ones_are_not(self):
        first = self.inbox("V")
        self.assertEqual(self.inbox("V"), first)  # not acked: redelivered on next pull
        self.ledger.ack(self.tok["V"], first[0]["id"])
        self.assertEqual(self.inbox("V"), [])
        self.ledger.ack(self.tok["V"], first[0]["id"])  # repeated ack is harmless
        self.assertEqual(self.inbox("V"), [])

    def test_transition_writes_next_role_item_in_same_commit(self):
        self.ack_all("V")
        self.freeze()
        self.assertEqual([i["kind"] for i in self.inbox("E")], ["acceptance_frozen"])
        self.assertEqual(self.inbox("V"), [])

    def test_ack_of_another_roles_item_is_rejected(self):
        self.freeze()
        item = self.inbox("E")[0]
        with self.assertRaises(WBError) as ctx:
            self.ledger.ack(self.tok["V"], item["id"])
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(len(self.inbox("E")), 1)

    def test_chat_never_creates_work_or_changes_state(self):
        self.ack_all("V")
        self.freeze()
        before_state = self.state()
        work = {r: self.ledger.inbox(self.tok[r], work_only=True) for r in ("V", "E", "runner")}
        self.ledger.say(self.tok["human"], "looks good", "h1")
        self.ledger.say(self.tok["E"], "status: working", "e1")
        self.assertEqual(self.state(), before_state)
        self.assertEqual({r: self.ledger.inbox(self.tok[r], work_only=True) for r in ("V", "E", "runner")}, work)
        self.assertEqual(self.ledger.timeline(self.tok["human"])["events"][-1]["kind"], "chat")

    def test_chat_creates_info_items_for_other_roles_only(self):
        seq = self.ledger.say(self.tok["human"], "hi", "h1")["event_seq"]
        self.ledger.say(self.tok["human"], "hi", "h1")  # idempotent replay adds nothing
        for role in ("E", "V", "runner"):
            chats = [i for i in self.inbox(role) if i["info"]]
            self.assertEqual([(i["kind"], i["event_seq"]) for i in chats], [("chat", seq)])
        self.assertEqual(self.inbox("human"), [])  # never for the sender
        v = self.ledger.inbox(self.tok["V"])
        self.assertEqual((len(v["items"]), v["work"]), (2, 1))
        self.assertEqual([i["kind"] for i in self.ledger.inbox(self.tok["V"], work_only=True)["items"]],
                         ["task_submitted"])
        chat = next(i for i in self.inbox("E") if i["info"])
        self.ledger.ack(self.tok["E"], chat["id"])  # chat items are ackable
        self.assertEqual(self.inbox("E"), [])
        self.assertEqual(self.state(), "new")

    def test_show_item_returns_own_item_with_role_filtered_event(self):
        self.ack_all("V")
        self.freeze()
        item = self.inbox("E")[0]
        shown = self.ledger.item(self.tok["E"], item["id"])
        self.assertEqual(shown["item"]["id"], item["id"])
        self.assertEqual(shown["event"]["kind"], "acceptance_frozen")
        self.assertEqual(shown["event"]["payload"], {"public": ACCEPTANCE["public"]})
        self.assertNotIn("expected", json.dumps(shown))
        for role in ("V", "runner", "human"):  # another role's item: 404 like ack
            with self.assertRaises(WBError) as ctx:
                self.ledger.item(self.tok[role], item["id"])
            self.assertEqual(ctx.exception.code, 404)
        with self.assertRaises(WBError) as ctx:
            self.ledger.item(self.tok["E"], 9999)
        self.assertEqual(ctx.exception.code, 404)

    # --- next ---------------------------------------------------------------------------------------
    def next(self, role):
        return self.ledger.next(self.tok[role])

    def test_next_on_empty_inbox_returns_null_item(self):
        self.ack_all("V")
        out = self.next("V")
        self.assertEqual((out["item"], out["event"], out["submit"], out["chat"]), (None, None, [], []))
        self.assertEqual(out["run"]["id"], self.run)
        self.assertEqual(self.next("E")["item"], None)  # E has nothing yet

    def test_next_returns_work_item_event_run_and_targets_without_acking_it(self):
        first = self.next("V")
        self.assertEqual((first["item"]["kind"], first["item"]["key"]), ("task_submitted", f"item-{first['item']['id']}"))
        self.assertEqual(first["event"]["payload"], {"task": "add two fixed numbers"})
        self.assertEqual([t["target"] for t in first["submit"]], ["acceptance_frozen"])
        self.assertEqual(self.next("V")["item"], first["item"])  # never acked by next: redelivered
        self.assertEqual(len(self.inbox("V")), 1)
        self.ack_all("V")
        self.freeze()
        out = self.next("E")
        self.assertEqual(out["item"]["kind"], "acceptance_frozen")
        self.assertEqual(out["run"]["state"], "acceptance_frozen")
        self.assertEqual([t["target"] for t in out["submit"]], ["candidate_ready"])
        self.assertIn('"attempt":1', out["submit"][0]["payload"])
        self.assertEqual(out["more_work"], 0)
        self.candidate(1, 1)  # E has submitted; state moves on, E has no legal target until verdict_fail
        self.assertEqual(self.next("E")["submit"], [])  # item still unacked, but nothing to submit now
        self.assertEqual(self.next("E")["item"]["id"], out["item"]["id"])

    def test_next_with_two_work_items_returns_first_and_counts_the_rest(self):
        self.ack_all("V")
        self.freeze()
        self.candidate(1, 1)
        self.evidence(41)
        self.submit("V", "verdict", {"verdict": "fail"}, "v1")
        out = self.next("E")  # acceptance_frozen (unacked) then verdict_fail
        self.assertEqual(out["item"]["kind"], "acceptance_frozen")
        self.assertEqual(out["more_work"], 1)
        self.assertEqual([t["target"] for t in out["submit"]], ["candidate_ready"])
        self.assertIn('"attempt":2', out["submit"][0]["payload"])

    def test_next_chat_only_acks_chat_and_returns_null_item(self):
        self.ack_all("V")
        self.ledger.say(self.tok["human"], "please be careful", "h1")
        self.ledger.say(self.tok["V"], "frozen soon", "v1")
        out = self.next("E")
        self.assertIsNone(out["item"])
        self.assertEqual([(c["from"], c["text"]) for c in out["chat"]], [("human", "please be careful"), ("V", "frozen soon")])
        self.assertEqual(self.inbox("E"), [])  # chat acked in the same call
        again = self.next("E")
        self.assertEqual((again["item"], again["chat"]), (None, []))  # delivered once
        self.assertEqual(self.state(), "new")

    def test_next_acks_chat_but_never_the_work_item(self):
        self.ledger.say(self.tok["human"], "hello", "h1")  # V gets chat after its task_submitted work item
        out = self.next("V")
        self.assertEqual(out["item"]["kind"], "task_submitted")
        self.assertEqual([c["text"] for c in out["chat"]], ["hello"])
        left = self.inbox("V")
        self.assertEqual([(i["kind"], i["info"]) for i in left], [("task_submitted", False)])
        self.assertEqual(self.next("V")["chat"], [])

    def test_next_hides_private_acceptance_from_e_but_not_v(self):
        self.ack_all("V")
        self.freeze()
        e = self.next("E")
        self.assertEqual(e["event"]["payload"], {"public": ACCEPTANCE["public"]})
        self.assertEqual(e["run"]["acceptance"], {"public": ACCEPTANCE["public"]})
        self.assertNotIn("expected", json.dumps(e))
        self.candidate(1, 2)
        self.evidence(42)
        v = self.next("V")
        self.assertEqual(v["item"]["kind"], "evidence_ready")
        self.assertEqual(v["run"]["acceptance"], ACCEPTANCE)
        self.assertEqual([t["target"] for t in v["submit"]], ["verdict"])
        self.assertEqual(self.next("runner")["event"]["payload"]["candidate"]["b"], 2)

    def test_next_requires_valid_token_and_only_shows_own_inbox(self):
        with self.assertRaises(WBError) as ctx:
            self.ledger.next("bogus")
        self.assertEqual(ctx.exception.code, 401)
        self.assertEqual(self.next("human")["item"], None)
        self.assertEqual(self.next("runner")["submit"], [])

    def test_human_reads_v_private_acceptance_via_read_all(self):
        self.ack_all("V")
        self.freeze()
        self.assertEqual(self.ledger.task(self.tok["human"])["run"]["acceptance"], ACCEPTANCE)
        frozen = next(e for e in self.ledger.timeline(self.tok["human"])["events"] if e["kind"] == "acceptance_frozen")
        self.assertEqual(frozen["payload"]["private"], ACCEPTANCE["private"])

    # --- idempotency -----------------------------------------------------------------------------
    def test_duplicate_submit_with_same_key_creates_no_second_candidate(self):
        self.ack_all("V")
        self.freeze()
        first = self.candidate(1, 2, key="same")
        second = self.candidate(1, 2, key="same")
        self.assertEqual(first, second)
        view = self.ledger.timeline(self.tok["human"])
        self.assertEqual(view["run"]["candidates"], 1)
        self.assertEqual(sum(e["kind"] == "candidate_ready" for e in view["events"]), 1)
        self.assertEqual(len(self.inbox("runner")), 1)

    def test_same_key_with_different_body_is_rejected(self):
        self.ack_all("V")
        self.freeze()
        self.candidate(1, 2, key="k")
        with self.assertRaises(WBError):
            self.candidate(1, 3, key="k")
        self.assertEqual(self.ledger.timeline(self.tok["human"])["run"]["candidates"], 1)

    def test_rejected_request_is_not_recorded_under_its_key(self):
        with self.assertRaises(WBError):
            self.submit("E", "candidate_ready", {"attempt": 1, "candidate": {}}, "early")  # wrong state
        self.ack_all("V")
        self.freeze()
        self.candidate(1, 2, key="early")  # same key is usable after a rejection
        self.assertEqual(self.ledger.timeline(self.tok["human"])["run"]["candidates"], 1)

    def test_key_is_required(self):
        with self.assertRaises(WBError):
            self.submit("V", "acceptance_frozen", ACCEPTANCE, "")

    # --- authorization and visibility ------------------------------------------------------------
    def test_unknown_token_is_unauthorized(self):
        with self.assertRaises(WBError) as ctx:
            self.ledger.inbox("bogus")
        self.assertEqual(ctx.exception.code, 401)

    def test_e_cannot_freeze_or_verdict(self):
        with self.assertRaises(WBError) as ctx:
            self.submit("E", "acceptance_frozen", ACCEPTANCE, "x")
        self.assertEqual(ctx.exception.code, 403)
        self.ack_all("V")
        self.freeze()
        self.candidate(1, 2)
        self.evidence(42)
        with self.assertRaises(WBError):
            self.submit("E", "verdict", {"verdict": "pass"}, "x")

    def test_e_cannot_read_v_private_acceptance(self):
        self.ack_all("V")
        self.freeze()
        e_task = self.ledger.task(self.tok["E"])["run"]
        self.assertEqual(e_task["acceptance"], {"public": ACCEPTANCE["public"]})
        e_events = self.ledger.timeline(self.tok["E"])["events"]
        frozen = next(e for e in e_events if e["kind"] == "acceptance_frozen")
        self.assertNotIn("private", frozen["payload"])
        self.assertNotIn("expected", json.dumps(e_events))
        v_task = self.ledger.task(self.tok["V"])["run"]
        self.assertEqual(v_task["acceptance"], ACCEPTANCE)

    def test_role_cannot_read_another_roles_inbox(self):
        self.freeze()
        self.assertEqual({i["kind"] for i in self.inbox("E")}, {"acceptance_frozen"})
        self.assertEqual(self.inbox("runner"), [])  # V's and E's items are not visible to runner

    def test_wb_show_item_cli(self):
        """`wb show ID` over real HTTP: own item works (exit 0), another role's item fails (exit 1)."""
        import subprocess
        self.ack_all("V")
        self.freeze()
        item = self.inbox("E")[0]
        workbench.Handler.ledger = self.ledger
        server = ThreadingHTTPServer(("127.0.0.1", 0), workbench.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        wb = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wb")
        try:
            def run(role, *args):
                env = {**os.environ, "WB_URL": f"http://127.0.0.1:{server.server_address[1]}", "WB_TOKEN": self.tok[role]}
                return subprocess.run([sys.executable, "-B", wb, *args], env=env, capture_output=True, text=True)
            ok = run("E", "show", str(item["id"]), "--timeline")
            self.assertEqual(ok.returncode, 0, ok.stderr)
            out = json.loads(ok.stdout)
            self.assertEqual((out["item"]["id"], out["event"]["kind"]), (item["id"], "acceptance_frozen"))
            self.assertNotIn("expected", ok.stdout)
            bad = run("V", "show", str(item["id"]))
            self.assertEqual(bad.returncode, 1)
            self.assertIn("HTTP 404", bad.stderr)
            self.assertEqual(run("E", "inbox", "--work").returncode, 0)
            nxt = run("E", "next")
            self.assertEqual(nxt.returncode, 0, nxt.stderr)
            self.assertEqual(json.loads(nxt.stdout)["item"]["id"], item["id"])
            self.assertNotIn("expected", nxt.stdout)
            self.assertEqual(len(self.inbox("E")), 1)  # work item still unacked after wb next
            self.assertEqual(run("E", "ack", str(item["id"])).returncode, 0)
            self.assertIsNone(json.loads(run("E", "next").stdout)["item"])
        finally:
            server.shutdown()
            server.server_close()

    # --- workflow ---------------------------------------------------------------------------------
    def test_fail_then_pass_retry_under_cap(self):
        self.ack_all("V")
        self.freeze()
        self.candidate(1, 1)
        self.evidence(41)
        self.submit("V", "verdict", {"verdict": "fail", "result": 41}, "v1")
        self.assertEqual(self.state(), "verdict_fail")
        self.assertEqual([i["kind"] for i in self.inbox("E")], ["acceptance_frozen", "verdict_fail"])
        self.candidate(2, 2)
        self.evidence(42, key="ev2")
        self.submit("V", "verdict", {"verdict": "pass", "result": 42}, "v2")
        self.assertEqual(self.state(), "awaiting_decision")

    def test_candidate_cap_ends_in_awaiting_decision(self):
        self.ack_all("V")
        self.freeze()
        self.candidate(1, 1)
        self.evidence(41)
        self.submit("V", "verdict", {"verdict": "fail"}, "v1")
        self.candidate(2, 1)
        self.evidence(41, key="ev2")
        self.submit("V", "verdict", {"verdict": "fail"}, "v2")
        self.assertEqual(self.state(), "awaiting_decision")
        with self.assertRaises(WBError):
            self.candidate(3, 2)

    def test_frozen_acceptance_is_immutable(self):
        self.freeze()
        frozen = self.ledger.timeline(self.tok["V"])["run"]["acceptance"]
        with self.assertRaises(WBError):
            self.submit("V", "acceptance_frozen", {"public": {}, "private": {"expected": 0}}, "again")
        self.assertEqual(self.ledger.timeline(self.tok["V"])["run"]["acceptance"], frozen)

    def test_inbox_and_timeline_survive_reopen(self):
        self.ack_all("V")
        self.freeze()
        self.ledger.say(self.tok["human"], "hello", "h1")
        inbox_before, view_before = self.inbox("E"), self.ledger.timeline(self.tok["human"])
        self.ledger.close()
        self.ledger = Ledger(self.path)
        self.assertEqual(self.inbox("E"), inbox_before)
        self.assertEqual(self.ledger.timeline(self.tok["human"]), view_before)


class HttpTests(unittest.TestCase):
    """End-to-end over loopback: admin run creation, auth failures, and error codes."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.admin = "admin-test-token"
        workbench.Handler.ledger = Ledger(os.path.join(self.dir.name, "h.sqlite"))
        workbench.Handler.admin_token = self.admin
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), workbench.Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        workbench.Handler.ledger.close()
        self.dir.cleanup()

    def http_error(self, *args, **kwargs):
        from urllib.error import HTTPError
        with self.assertRaises(HTTPError) as ctx:
            call(self.base, *args, **kwargs)
        return ctx.exception.code

    def test_create_requires_admin_token(self):
        self.assertEqual(self.http_error("POST", "/runs", {"task": "t"}, token="nope"), 401)
        self.assertEqual(self.http_error("POST", "/runs", {"task": "t"}), 401)

    def test_reads_and_writes_require_role_token(self):
        self.assertEqual(self.http_error("GET", "/inbox"), 401)
        self.assertEqual(self.http_error("GET", "/timeline"), 401)
        self.assertEqual(self.http_error("POST", "/say", {"text": "x", "key": "k"}, token="bogus"), 401)

    def test_next_endpoint_requires_token_and_works_over_http(self):
        self.assertEqual(self.http_error("GET", "/next"), 401)
        tok = call(self.base, "POST", "/runs", {"task": "t"}, token=self.admin)["tokens"]
        out = call(self.base, "GET", "/next", token=tok["V"])
        self.assertEqual((out["item"]["kind"], out["submit"][0]["target"]), ("task_submitted", "acceptance_frozen"))
        self.assertIsNone(call(self.base, "GET", "/next", token=tok["E"])["item"])

    def test_full_http_round(self):
        created = call(self.base, "POST", "/runs", {"task": "t", "max_candidates": 2}, token=self.admin)
        tok = created["tokens"]
        self.assertEqual(call(self.base, "GET", "/whoami", token=tok["V"])["role"], "V")
        items = call(self.base, "GET", "/inbox", token=tok["V"])["items"]
        self.assertEqual(len(items), 1)
        call(self.base, "POST", "/ack", {"id": items[0]["id"]}, token=tok["V"])
        self.assertEqual(call(self.base, "GET", "/inbox", token=tok["V"])["items"], [])
        self.assertEqual(self.http_error("POST", "/transition",
                                         {"target": "candidate_ready", "payload": {}, "key": "k"}, token=tok["V"]), 403)


class ServerProcessRestartTests(unittest.TestCase):
    """Kill the real workbench.py process and start a new one on the same DB file."""

    def start(self, db):
        import subprocess
        proc = subprocess.Popen([sys.executable, "-B", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "workbench.py"), db, "0"], stdout=subprocess.PIPE, text=True,
                                env={**os.environ, "WB_ADMIN_TOKEN": "admin-restart"})
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdout.close()))
        return proc, f"http://127.0.0.1:{int(proc.stdout.readline())}"

    def test_inbox_acks_and_timeline_survive_server_process_restart(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "restart.sqlite")
            proc, base = self.start(db)
            tok = call(base, "POST", "/runs", {"task": "t", "max_candidates": 2}, token="admin-restart")["tokens"]
            v_item = call(base, "GET", "/inbox", token=tok["V"])["items"][0]
            call(base, "POST", "/transition", {"target": "acceptance_frozen", "payload": ACCEPTANCE, "key": "f"},
                 token=tok["V"])
            call(base, "POST", "/ack", {"id": v_item["id"]}, token=tok["V"])
            call(base, "POST", "/say", {"text": "hello", "key": "h1"}, token=tok["human"])
            before = {r: call(base, "GET", "/inbox", token=tok[r]) for r in ("V", "E", "runner")}
            timeline = call(base, "GET", "/timeline", token=tok["human"])
            proc.kill()  # SIGKILL: no clean shutdown
            proc.wait()
            proc2, base2 = self.start(db)
            self.assertNotEqual(proc2.pid, proc.pid)
            after = {r: call(base2, "GET", "/inbox", token=tok[r]) for r in ("V", "E", "runner")}
            self.assertEqual(after, before)
            self.assertEqual([i["kind"] for i in after["E"]["items"]], ["acceptance_frozen", "chat"])
            self.assertNotIn(v_item["id"], [i["id"] for i in after["V"]["items"]])  # ack survived
            shown = call(base2, "GET", f"/inbox/{v_item['id']}", token=tok["V"])
            self.assertTrue(shown["item"]["acked"])
            self.assertEqual(call(base2, "GET", "/timeline", token=tok["human"]), timeline)


class NanopiAdapterTests(unittest.TestCase):
    """Pure tests for the legacy nanopi_e adapter (kept unchanged; not wired into demo or worker)."""

    def envelope(self, message, status="completed"):
        return {"status": status, "messages": [{"role": "assistant", "content": message}]}

    def test_valid_candidate(self):
        self.assertEqual(extract_candidate(self.envelope('answer {"operation":"add","a":40,"b":2}')),
                         {"operation": "add", "a": 40, "b": 2})

    def test_malformed_candidate_rejected(self):
        with self.assertRaises(NanopiError):
            extract_candidate(self.envelope('{"operation":"add","a":40}'))
        with self.assertRaises(NanopiError):
            extract_candidate(self.envelope('{"operation":"add","a":true,"b":2}'))

    def test_failed_status_rejected(self):
        with self.assertRaises(NanopiError):
            extract_candidate(self.envelope('{"operation":"add","a":40,"b":2}', "limit_reached"))

    def test_agent_environment_is_scrubbed_but_provider_config_kept(self):
        env = scrubbed_env({"NANOPI_AGENT_ID": "a6", "NANOPI_PARENT_PID": "1", "NANOPI_ROLE": "worker",
                            "OPENAI_API_KEY": "secret", "HOME": "/home/test"})
        self.assertNotIn("NANOPI_AGENT_ID", env)
        self.assertNotIn("NANOPI_PARENT_PID", env)
        self.assertEqual(env["OPENAI_API_KEY"], "secret")
        self.assertEqual(env["HOME"], "/home/test")


class NanopiPullHarnessTests(unittest.TestCase):
    """nanopi_pull.py with a fake nanopi executable that itself calls `wb` (no model)."""

    def test_fake_nanopi_drives_e_through_wb_only(self):
        import io, contextlib, nanopi_pull
        fake = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", "fake_nanopi")
        with tempfile.TemporaryDirectory() as root:
            saved = dict(os.environ)
            os.environ.update(NANOPI_AGENT_ID="parent", NANOPI_ROLE="worker", WB_ADMIN_TOKEN="leak")
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    code = nanopi_pull.main(["--nanopi-bin", fake, "--root", root,
                                             "--tools", "bash,read", "--model", "fake-model"])
            finally:
                os.environ.clear()
                os.environ.update(saved)
            self.assertEqual(code, 0)
            with open(os.path.join(root, "summary.json")) as f:
                summary = json.load(f)
            self.assertEqual(summary["state"], "awaiting_decision")
            self.assertEqual(len(summary["wakes"]), 2)  # one wake per E item (acceptance_frozen, verdict_fail)
            kinds = [e[1] for e in summary["events"]]
            self.assertEqual(kinds, ["task_submitted", "chat", "acceptance_frozen", "candidate_ready",
                                     "evidence_ready", "verdict_fail", "candidate_ready", "evidence_ready",
                                     "awaiting_decision"])
            self.assertTrue(all(e[2] == "E" for e in summary["events"] if e[1] == "candidate_ready"))
            self.assertEqual(summary["model_calls_total"], 6)
            self.assertEqual((summary["tools"], summary["model_arg"]), ("bash,read", "fake-model"))
            for n, w in enumerate(summary["wakes"]):
                self.assertEqual(w["exit_code"], 0)
                self.assertEqual(w["pending_after"], 0)
                t = w["transcript"]
                # `wb next` acks the human's chat itself: one submit, one ack, two next, nothing else
                self.assertEqual(t["wb"], {"next": 2, "submit": 1, "ack": 1})
                self.assertEqual((t["tool_call_batches"], t["model_calls"]), (2, 3))  # next; submit&&ack&&next; answer
                self.assertEqual(w["cmd"][w["cmd"].index("--tools") + 1], "bash,read")
                with open(os.path.join(w["dir"], "argv.txt")) as f:
                    argv = json.load(f)
                self.assertEqual((argv[argv.index("--tools") + 1], argv[argv.index("--model") + 1]),
                                 ("bash,read", "fake-model"))
                self.assertFalse(t["token_in_transcript"] or t["token_in_envelope"])
                self.assertTrue(os.path.exists(w["session"]))

    def test_default_wake_command_passes_no_tools_or_model(self):
        import io, contextlib, nanopi_pull
        fake = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", "fake_nanopi")
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(nanopi_pull.main(["--nanopi-bin", fake, "--root", root]), 0)
            with open(os.path.join(root, "summary.json")) as f:
                summary = json.load(f)
            for w in summary["wakes"]:
                self.assertNotIn("--tools", w["cmd"])
                self.assertNotIn("--model", w["cmd"])
            self.assertEqual((summary["tools"], summary["model_arg"]), (None, None))

    def test_inspect_session_counts_model_calls_from_batches(self):
        import nanopi_pull
        recs = [{"type": "message", "role": "user", "content": "x"},
                {"type": "tool_call", "tool_name": "read", "arguments": {"path": "a"}},
                {"type": "tool_call", "tool_name": "bash", "arguments": {"command": "wb next"}},  # same batch
                {"type": "tool_result", "content": "r"}, {"type": "tool_result", "content": "r"},
                {"type": "tool_call", "tool_name": "bash", "arguments": {"command": "wb submit x && wb ack 1 && wb next"}},
                {"type": "tool_result", "content": "r"},
                {"type": "message", "role": "assistant", "content": "done"}]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.jsonl")
            with open(path, "w") as f:
                f.write("\n".join(json.dumps(r) for r in recs))
            facts = nanopi_pull.inspect_session(path, "tok")
        self.assertEqual((facts["tool_call_batches"], facts["model_calls"], facts["tool_calls"]), (2, 3, 3))
        self.assertEqual(facts["wb"], {"next": 2, "submit": 1, "ack": 1})

    def test_nanopi_env_scrubs_agent_mode_and_admin_token(self):
        from nanopi_pull import nanopi_env
        env = nanopi_env({"NANOPI_AGENT_ID": "a", "NANOPI_BRIEF": "b", "NANOPI_PROFILE": "p", "HOME": "/h",
                          "PATH": "/usr/bin", "WB_ADMIN_TOKEN": "x", "OPENAI_API_KEY": "k"},
                         "http://127.0.0.1:1", "tok", "/bin-wb")
        self.assertNotIn("NANOPI_AGENT_ID", env)
        self.assertNotIn("NANOPI_BRIEF", env)
        self.assertNotIn("WB_ADMIN_TOKEN", env)
        self.assertEqual((env["NANOPI_PROFILE"], env["HOME"], env["OPENAI_API_KEY"]), ("p", "/h", "k"))
        self.assertEqual((env["WB_URL"], env["WB_TOKEN"]), ("http://127.0.0.1:1", "tok"))
        self.assertTrue(env["PATH"].startswith("/bin-wb" + os.pathsep))


class WatchTokenTests(unittest.TestCase):
    """Per-role watch tokens: summary only (HTTP), 403 everywhere else, run isolation, wb --watch contract."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.dir.name, "w.sqlite")
        workbench.Handler.ledger = Ledger(self.db)
        workbench.Handler.admin_token = "admin-watch"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), workbench.Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.a = call(self.base, "POST", "/runs", {"task": "A"}, token="admin-watch")
        self.b = call(self.base, "POST", "/runs", {"task": "B"}, token="admin-watch")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        workbench.Handler.ledger.close()
        self.dir.cleanup()

    def code(self, method, path, data=None, token=None):
        from urllib.error import HTTPError
        try:
            call(self.base, method, path, data, token=token)
            return 200
        except HTTPError as e:
            return e.code

    def summary(self, token):
        return call(self.base, "GET", "/inbox/summary", token=token)

    def test_watch_tokens_issued_for_agent_roles_only(self):
        self.assertEqual(sorted(self.a["watch_tokens"]), ["E", "V", "runner"])
        self.assertNotIn(self.a["watch_tokens"]["E"], self.a["tokens"].values())

    def test_watch_token_gets_summary_of_work_items_only(self):
        w = self.a["watch_tokens"]
        v_id = call(self.base, "GET", "/inbox", token=self.a["tokens"]["V"])["items"][0]["id"]
        self.assertEqual(self.summary(w["V"]), {"count": 1, "keys": [str(v_id)]})
        self.assertEqual(self.summary(w["E"]), {"count": 0, "keys": []})
        call(self.base, "POST", "/say", {"text": "hi", "key": "h"}, token=self.a["tokens"]["human"])
        self.assertEqual(self.summary(w["E"]), {"count": 0, "keys": []})  # chat is not work
        call(self.base, "POST", "/ack", {"id": v_id}, token=self.a["tokens"]["V"])
        self.assertEqual(self.summary(w["V"]), {"count": 0, "keys": []})  # acked leaves the summary

    def test_role_token_also_gets_summary(self):
        t = self.a["tokens"]
        self.assertEqual(self.summary(t["V"])["count"], 1)
        self.assertEqual(self.code("GET", "/inbox/summary", token=t["human"]), 403)

    def test_watch_token_is_403_on_every_other_endpoint(self):
        w = self.a["watch_tokens"]["V"]
        v_id = call(self.base, "GET", "/inbox", token=self.a["tokens"]["V"])["items"][0]["id"]
        probes = [("GET", "/whoami", None), ("GET", "/next", None), ("GET", "/inbox", None),
                  ("GET", "/inbox?work=1", None), (f"GET", f"/inbox/{v_id}", None), ("GET", "/task", None),
                  ("GET", "/timeline", None), ("POST", "/ack", {"id": v_id}),
                  ("POST", "/say", {"text": "x", "key": "k"}),
                  ("POST", "/transition", {"target": "acceptance_frozen", "payload": {"public": {}, "private": {}},
                                          "key": "k"})]
        for method, path, data in probes:
            self.assertEqual(self.code(method, path, data, token=w), 403, path)
        # and none of those probes changed anything for the role
        self.assertEqual(call(self.base, "GET", "/inbox", token=self.a["tokens"]["V"])["items"][0]["id"], v_id)
        self.assertEqual(self.code("GET", "/inbox/summary", token="nope"), 401)

    def test_watch_token_cannot_cross_runs(self):
        a_item = call(self.base, "GET", "/inbox", token=self.a["tokens"]["V"])["items"][0]["id"]
        b_item = call(self.base, "GET", "/inbox", token=self.b["tokens"]["V"])["items"][0]["id"]
        self.assertEqual(self.summary(self.a["watch_tokens"]["V"]), {"count": 1, "keys": [str(a_item)]})
        self.assertNotIn(str(b_item), self.summary(self.a["watch_tokens"]["V"])["keys"])
        self.assertEqual(self.summary(self.b["watch_tokens"]["V"]), {"count": 1, "keys": [str(b_item)]})

    def test_wb_inbox_watch_prints_exactly_one_compact_json_line(self):
        import subprocess
        wb = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wb")
        env = {**os.environ, "WB_URL": self.base, "WB_TOKEN": self.a["watch_tokens"]["V"]}
        out = subprocess.run([sys.executable, "-B", wb, "inbox", "--watch"], env=env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stderr, "")
        self.assertEqual(out.stdout.count("\n"), 1)
        v_id = str(call(self.base, "GET", "/inbox", token=self.a["tokens"]["V"])["items"][0]["id"])
        self.assertEqual(json.loads(out.stdout), {"count": 1, "keys": [v_id]})
        self.assertNotIn(self.a["watch_tokens"]["V"], out.stdout)
        self.assertEqual(out.stdout.strip(), json.dumps(json.loads(out.stdout), separators=(",", ":"), sort_keys=True))
        # role token works through the same command too
        env["WB_TOKEN"] = self.a["tokens"]["V"]
        again = subprocess.run([sys.executable, "-B", wb, "inbox", "--watch"], env=env, capture_output=True, text=True)
        self.assertEqual(again.stdout, out.stdout)
        # error: non-zero, message on stderr, nothing on stdout, token not echoed
        env["WB_TOKEN"] = self.a["watch_tokens"]["E"] + "x"
        bad = subprocess.run([sys.executable, "-B", wb, "inbox", "--watch"], env=env, capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual(bad.stdout, "")
        self.assertIn("wb: error", bad.stderr)
        self.assertNotIn(env["WB_TOKEN"], bad.stderr)

    def test_old_db_gets_token_kind_column_and_keeps_role_tokens(self):
        import sqlite3
        path = os.path.join(self.dir.name, "old.sqlite")
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE tokens(token TEXT PRIMARY KEY, run_id TEXT NOT NULL, role TEXT NOT NULL);"
                         "INSERT INTO tokens VALUES('old-tok','r1','E');")
        db.commit()
        db.close()
        ledger = Ledger(path)
        self.assertIn("kind", [c[1] for c in ledger.db.execute("PRAGMA table_info(tokens)")])
        self.assertEqual(ledger._auth("old-tok")[1], "E")
        ledger.close()


class WatchRestartTests(unittest.TestCase):
    start = ServerProcessRestartTests.start  # reuse the real-process helper without inheriting its tests

    def test_watch_tokens_and_summary_survive_server_process_restart(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "watch.sqlite")
            proc, base = self.start(db)
            created = call(base, "POST", "/runs", {"task": "t"}, token="admin-restart")
            w = created["watch_tokens"]["V"]
            before = call(base, "GET", "/inbox/summary", token=w)
            proc.kill()
            proc.wait()
            _, base2 = self.start(db)
            self.assertEqual(call(base2, "GET", "/inbox/summary", token=w), before)
            self.assertEqual(before["count"], 1)


if __name__ == "__main__":
    unittest.main()
