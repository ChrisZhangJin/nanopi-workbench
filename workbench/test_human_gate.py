"""human_gate="v_relay": V relays the human's decision. Real ./wb subprocesses against a loopback server, temp DB.

V/E act through `wb`; the runner's evidence is injected (no Docker, nothing is executed). No Lark, no model.
Set WB_SHOW=1 to print the `wb next` output V and E see (tokens are never part of it)."""
import json, os, sqlite3, subprocess, sys, tempfile, threading, unittest
from http.server import ThreadingHTTPServer

os.environ.pop("WB_LARK_WEBHOOK_URL", None)
import codetask
import runner_code
import workbench

HERE = os.path.dirname(os.path.abspath(__file__))
WB = os.path.join(HERE, "wb")
SCRIPTED = os.path.join(HERE, "fixtures", "textstats", "scripted")


def patch_text(name):
    with open(os.path.join(SCRIPTED, name), encoding="utf-8") as f:
        return f.read()


class HumanGate(unittest.TestCase):
    def setUp(self):
        real = runner_code.docker_available
        runner_code.docker_available = lambda: False  # static discovery: no container
        self.addCleanup(setattr, runner_code, "docker_available", real)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.L = workbench.Ledger(os.path.join(self.tmp.name, "gate.sqlite"), admin_token="adm")
        self.addCleanup(self.L.close)
        handler = type("H", (workbench.Handler,), {"ledger": self.L, "admin_token": "adm"})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def start(self, max_candidates=3, gate="v_relay", workflow=None):
        out = workbench.call(self.base, "POST", "/runs",
                             {"kind": "code", "fixture": "textstats", "max_candidates": max_candidates,
                              "human_gate": gate, "workflow": workflow}, token="adm")
        self.run_id, self.tok, self.obs = out["run_id"], out["tokens"], out["observer_token"]
        acc = codetask.fixture_acceptance("textstats")
        if workflow:
            acc["plan"] = {"strategy": "s", "criteria": "c"}
        item = self.next("V")["item"]["id"]
        self.ok("V", "submit", "acceptance_frozen", "--json", json.dumps(acc), "--key", f"item-{item}")

    def wb(self, role, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("WB_")}
        env.update(WB_URL=self.base, WB_TOKEN=self.tok[role])
        p = subprocess.run([sys.executable, "-B", WB, *args], env=env, capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout, p.stderr

    def ok(self, role, *args):
        code, out, err = self.wb(role, *args)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def next(self, role, label=None):
        out = self.ok(role, "next")
        if label and os.environ.get("WB_SHOW"):
            shown = {k: out[k] for k in ("item", "event", "submit", "decision") if k in out}
            if "decision" in shown:
                shown["decision"] = {**shown["decision"], "patch": "<patch omitted>"}
            print(f"\n--- wb next [{role}] {label}: state={out['run']['state']}\n"
                  + json.dumps(shown, ensure_ascii=False, sort_keys=True))
        return out

    def attempt(self, patch_name, verdict):
        """E submits one candidate, the runner's evidence is injected, V gives the verdict. Returns V's verdict."""
        nxt = self.next("E")
        item, n = nxt["item"]["id"], nxt["run"]["candidates"] + 1
        if nxt["run"].get("workflow"):
            args = ["submit-plan", "--attempt", str(n), "--hypothesis", "h", "--approach", "a",
                    "--verification", "v", "--key", f"item-{item}-plan"]
            if n > 1:
                args += ["--changes", "c", "--evidence-seq", str(nxt["event"]["payload"]["evidence_seq"])]
            self.ok("E", *args)
        patch = patch_text(patch_name)
        self.sha = codetask.sha256_text(patch)
        self.L.transition(self.tok["E"], "candidate_ready", {"attempt": n, "patch": patch, "sha256": self.sha,
                          "base_sha256": self.L.repo(self.tok["E"])["sha256"]}, f"item-{item}")
        suite = {"status": "ok", "exit_code": 0 if verdict == "pass" else 1, "run": 4, "failures": 0, "errors": 0}
        self.L.transition(self.tok["runner"], "evidence_ready",
                          {"status": "ok", "candidate_sha256": self.sha, "attempt": n,
                           "suites": {"public": suite, "holdout": suite}}, f"ev-{n}")
        v_item = self.next("V")["item"]["id"]
        payload = {"verdict": verdict, "reasons": [f"suites {verdict}"], "summary": verdict}
        return self.ok("V", "submit", "verdict", "--json", json.dumps(payload), "--key", f"item-{v_item}")

    def payload(self, decision="adopt", **kw):
        return {"decision": decision, "human_reply": "采纳" if decision == "adopt" else "驳回，撇号处理不对",
                "reason": "" if decision == "adopt" else "撇号处理不对", "candidate_sha256": self.sha, **kw}

    def decide(self, role, payload, key):
        return self.wb(role, "submit", "human_decision", "--json", json.dumps(payload), "--key", key)

    def refused(self, role, payload, key, code):
        rc, _, err = self.decide(role, payload, key)
        self.assertEqual(rc, 1, f"expected refusal {code}")
        self.assertIn(f"HTTP {code}", err)
        if os.environ.get("WB_SHOW"):
            print(f"refused [{role}]: {err.strip()}")

    def state(self):
        return self.L.timeline(self.tok["V"])["run"]["state"]

    def test_adopt_records_relay_and_ends(self):
        self.start()
        self.assertEqual(self.attempt("patch_good.diff", "pass")["state"], "awaiting_decision")
        nxt = self.next("V", "human decision item")
        item = nxt["item"]["id"]
        self.assertEqual(nxt["item"]["kind"], "awaiting_decision")
        self.assertEqual(nxt["decision"]["candidate_sha256"], self.sha)
        self.assertTrue(nxt["decision"]["adopt_allowed"])
        self.assertEqual([s["target"] for s in nxt["submit"]], ["human_decision"])
        # pending: redelivered, listed once by the watch poll under a stable key, and cannot be acked away
        self.assertEqual(self.next("V")["item"]["id"], item)
        self.assertEqual(self.ok("V", "inbox", "--watch"), {"count": 1, "keys": [str(item)]})
        rc, _, err = self.wb("V", "ack", str(item))
        self.assertEqual(rc, 1)
        self.assertIn("不能 ack", err)
        for role in ("E", "runner", "human"):
            self.refused(role, self.payload(), "x", 403)
        self.refused("V", self.payload(candidate_sha256="0" * 64), "x", 409)
        self.refused("V", self.payload(human_reply="  "), "x", 400)
        no_reply = self.payload()
        del no_reply["human_reply"]
        self.refused("V", no_reply, "x", 400)
        self.refused("V", self.payload("reject", reason=" "), "x", 400)
        self.assertEqual(self.state(), "awaiting_decision")
        rc, out, err = self.decide("V", self.payload(), f"item-{item}")
        self.assertEqual(rc, 0, err)
        first = json.loads(out)
        self.assertEqual(first["state"], "adopted")
        self.assertEqual(json.loads(self.decide("V", self.payload(), f"item-{item}")[1]), first)  # replay
        self.refused("V", self.payload(), "second", 400)
        self.assertIsNone(self.next("V", "after adopt")["item"])
        self.assertIsNone(self.next("E")["item"])
        event = self.L.timeline(self.tok["V"])["events"][-1]
        self.assertEqual((event["kind"], event["actor"]), ("adopted", "V"))
        self.assertEqual(event["payload"]["human_reply"], "采纳")
        self.assertEqual((event["payload"]["relayed_by"], event["payload"]["human_verified"]), ("V", False))
        view = self.L.dashboard_detail(self.obs, self.run_id, False)
        self.assertEqual(view["run"]["state"], "adopted")
        self.assertIsNone(view["next_owner"])
        self.assertIn("由 V 转述", view["decisions"][0]["label"])

    def test_reject_returns_to_e_and_a_new_attempt_passes(self):
        self.start(workflow="flywheel-v1")
        self.attempt("patch_bad.diff", "pass")
        item = self.next("V")["item"]["id"]
        rc, out, err = self.decide("V", self.payload("reject"), f"item-{item}")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["state"], "decision_rejected")
        rejected_sha = self.sha
        nxt = self.next("E", "after reject")
        self.assertEqual(nxt["item"]["kind"], "decision_rejected")
        self.assertEqual(nxt["contract"]["node"], "E2")
        self.assertEqual(nxt["event"]["payload"]["reason"], "撇号处理不对")
        self.assertNotIn("human_reply", nxt["event"]["payload"])
        view = self.L.dashboard_detail(self.obs, self.run_id, False)
        self.assertEqual(view["next_owner"], "E")
        self.assertEqual(view["workflow"]["current"], {"attempt": 2, "node": "E2", "owner": "E"})
        # the rejected patch may not come back unchanged
        eid = nxt["item"]["id"]
        self.ok("E", "submit-plan", "--attempt", "2", "--hypothesis", "h", "--approach", "a", "--verification", "v",
                "--changes", "c", "--evidence-seq", str(nxt["event"]["payload"]["evidence_seq"]),
                "--key", f"item-{eid}-plan")
        with self.assertRaisesRegex(workbench.WBError, "duplicate candidate"):
            self.L.transition(self.tok["E"], "candidate_ready",
                              {"attempt": 2, "patch": patch_text("patch_bad.diff"), "sha256": rejected_sha,
                               "base_sha256": self.L.repo(self.tok["E"])["sha256"]}, "dup")
        patch = patch_text("patch_good.diff")
        repo = os.path.join(self.tmp.name, "repo")
        self.ok("E", "checkout", repo)
        codetask.git(repo, "apply", "-", stdin=patch)
        self.sha = self.ok("E", "submit-patch", repo, "--key", f"item-{eid}", "--attempt", "2")["sha256"]
        suite = {"status": "ok", "exit_code": 0, "run": 4, "failures": 0, "errors": 0}
        self.L.transition(self.tok["runner"], "evidence_ready",
                          {"status": "ok", "candidate_sha256": self.sha, "attempt": 2,
                           "suites": {"public": suite, "holdout": suite}}, "ev-2")
        vid = self.next("V")["item"]["id"]
        self.ok("V", "submit", "verdict", "--json", '{"verdict":"pass","summary":"ok","reasons":[]}',
                "--key", f"item-{vid}")
        again = self.next("V", "asked again")
        self.assertEqual((again["item"]["kind"], again["decision"]["attempt"]), ("awaiting_decision", 2))
        self.refused("V", self.payload(candidate_sha256=rejected_sha), "stale", 409)
        rc, out, err = self.decide("V", self.payload(), f"item-{again['item']['id']}")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["state"], "adopted")
        view = self.L.dashboard_detail(self.obs, self.run_id, False)
        self.assertEqual([d["outcome"] for d in view["decisions"]], ["decision_rejected", "adopted"])
        self.assertEqual([a["steps"]["H"]["status"] for a in view["workflow"]["attempts"]], ["done", "done"])

    def test_cap_used_up_cannot_adopt_and_reject_is_terminal(self):
        self.start(max_candidates=1)
        self.assertEqual(self.attempt("patch_bad.diff", "fail")["state"], "awaiting_decision")
        nxt = self.next("V", "cap used up")
        self.assertFalse(nxt["decision"]["adopt_allowed"])
        self.refused("V", self.payload(), "a", 400)
        rc, out, err = self.decide("V", self.payload("reject"), "any-key")  # item closed whatever the key
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["state"], "rejected")
        self.assertIsNone(self.next("V")["item"])
        self.assertIsNone(self.next("E")["item"])

    def test_wrong_state_and_ungated_run_unchanged(self):
        self.start()
        self.sha = "0" * 64
        self.refused("V", self.payload(), "early", 400)
        self.start(gate=None)
        self.assertEqual(self.attempt("patch_good.diff", "pass")["state"], "awaiting_decision")
        nxt = self.next("V")
        self.assertIsNone(nxt["item"])
        self.assertNotIn("human_gate", nxt["run"])
        self.refused("V", self.payload(), "x", 403)
        self.assertNotIn("decisions", self.L.dashboard_detail(self.obs, self.run_id, False))

    def test_lark_handoff_points_to_v_tui(self):
        self.L.notifications = True
        self.start()
        self.attempt("patch_good.diff", "pass")
        self.assertEqual(self.L.outbox_status()["pending"], 1)
        sent = []

        class Opener:  # in-process stand-in: nothing leaves the machine
            def open(self, req, timeout):
                sent.append(json.loads(req.data)["content"]["text"])
                raise OSError("offline")

        url = "https://open.feishu.cn/open-apis/bot/v2/hook/test-only"
        self.assertTrue(workbench.deliver_handoff(self.L, url, opener=Opener()))
        self.assertIn("请在 V 的 nanopi TUI 中回答", sent[0])

    def test_restart_presents_the_item_again(self):
        self.start()
        self.attempt("patch_good.diff", "pass")
        item = self.next("V")["item"]["id"]
        again = workbench.Ledger(os.path.join(self.tmp.name, "gate.sqlite"))
        self.addCleanup(again.close)
        self.assertEqual(again.next(self.tok["V"])["item"]["id"], item)

    def test_scripted_clients_leave_decisions_alone(self):
        self.start()
        self.attempt("patch_good.diff", "pass")
        env = {k: v for k, v in os.environ.items() if not k.startswith("WB_")}

        def worker(role):
            p = subprocess.run([sys.executable, "-B", os.path.join(HERE, "worker.py"), role], timeout=60,
                               env={**env, "WB_URL": self.base, "WB_TOKEN": self.tok[role]},
                               capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stdout.strip()), (0, "0"), p.stderr)

        worker("V")
        self.assertEqual(self.state(), "awaiting_decision")
        item = self.next("V")["item"]["id"]
        self.assertEqual(self.decide("V", self.payload("reject"), f"item-{item}")[0], 0)
        worker("E")
        self.assertEqual(self.state(), "decision_rejected")
        self.assertEqual(self.next("E")["item"]["kind"], "decision_rejected")

    def test_old_database_gains_column_and_stays_terminal(self):
        path = os.path.join(self.tmp.name, "old.sqlite")
        workbench.Ledger(path).close()
        db = sqlite3.connect(path)
        db.execute("ALTER TABLE runs DROP COLUMN human_gate")
        db.commit()
        db.close()
        old = workbench.Ledger(path)
        self.addCleanup(old.close)
        tok = old.create("add", 1)["tokens"]
        self.assertNotIn("human_gate", old.task(tok["V"])["run"])
        self.assertNotIn(workbench.RELAY_SCOPE, old.whoami(tok["V"])["scopes"])


if __name__ == "__main__":
    unittest.main()
