"""handoff_round.py on a ledger written by the server itself, so that every column has its real shape."""
import argparse, json, os, subprocess, tempfile, unittest

import codetask
import handoff_round
import runner_code
from land import Refused
from test_wrapup import Base, proposal
from workbench import Ledger


class LedgerShapeTests(Base, unittest.TestCase):
    def setUp(self):
        self.replace(runner_code, "docker_available", lambda *a, **k: False)  # static discovery
        self.replace(codetask, "check_patch_applies", lambda *a, **k: None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        top = os.path.realpath(tmp.name)
        self.repo, self.live, self.root = (os.path.join(top, p) for p in ("repo", "live", "runs/r1"))
        fixture = os.path.join(top, "fixtures", "demo")
        for path in (os.path.join(self.repo, "textstats"), self.live, self.root, fixture):
            os.makedirs(path)

        def git(*args):
            subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                           check=True, capture_output=True)

        with open(os.path.join(self.repo, "textstats", "a.py"), "w") as f:
            f.write("A = 1\n")
        git("init", "-q")
        git("add", ".")
        git("commit", "-q", "-m", "base")
        with open(os.path.join(fixture, "fixture.json"), "w") as f:
            json.dump({"source": {"git": self.repo}, "allowed_paths": ["textstats"]}, f)
        with open(os.path.join(fixture, "TASK.md"), "w", encoding="utf-8") as f:
            f.write("# 任务（第 1 轮）\n")
        self.replace(codetask, "FIXTURES", os.path.dirname(fixture))
        self.path = os.path.join(self.root, "ledger.sqlite")
        self.L = Ledger(self.path, admin_token="adm")
        self.addCleanup(lambda: self.L.close())
        made = self.L.create(None, 3, "code", "demo", workflow="flywheel-v3", human_gate="v_relay")
        self.workflow, self.run_id, self.tok = "flywheel-v3", made["run_id"], made["tokens"]
        self.drafting()
        source = self.show()["candidates"][0]["source"]
        self.propose(items=[source], proposal=proposal([source], number=self.show()["round"]))
        self.relay("approve")

    def check(self):
        """S1 of the handoff; its lock on RUNS is released again."""
        args = argparse.Namespace(root=self.root, repo=self.repo, live=self.live, host=None, backup=None,
                                  again=False)
        handoff = handoff_round.Handoff(args, lambda: None)
        try:
            self.assertTrue(handoff.check())
        finally:
            if hasattr(handoff, "lock"):
                os.close(handoff.lock)
        return handoff

    def test_accepts_the_workflow_the_server_stored(self):
        handoff = self.check()
        self.assertEqual(handoff.workflow, "flywheel-v3")
        self.assertIn(b"WB_WORKFLOW=flywheel-v3 ", handoff.script)

    def test_refuses_a_malformed_workflow(self):
        for stored in (None, "flywheel-v3", "{", "[]", '"flywheel-v3"', "{}", '{"id": 3}', '{"id": ["x"]}',
                       '{"id": "no-such-flow"}'):
            with self.subTest(stored=stored):
                self.L.db.execute("UPDATE runs SET workflow=?", (stored,))
                self.L.db.commit()
                with self.assertRaises(Refused) as caught:
                    self.check()
                self.assertTrue(str(caught.exception).startswith("precondition_failed:"), str(caught.exception))


if __name__ == "__main__":
    unittest.main()
