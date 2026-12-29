"""nanopi_roles.py: real-nanopi driver for V and E on a code run, with fake-nanopi (no model).

Checks wake routing per role (pre-check by watch token, only the role with work is woken), per-role env separation
(no other role's token, no watch token, no WB_ADMIN_TOKEN in any wake's env, transcript or envelope), the fixed
wake command (no --tools, bounds), holdout text never reaching E, and the run ending in awaiting_decision.
Docker-backed verdicts are not required: without docker the runner posts inconclusive and the test still checks routing.
"""
import argparse, contextlib, io, json, os, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE = os.path.join(HERE, "testdata", "fake_nanopi_code")


class NanopiRolesTests(unittest.TestCase):
    def run_driver(self, root, *extra):
        import nanopi_roles
        fake = os.path.join(HERE, "testdata", "fake_docker")
        use_fake = os.path.isfile(fake) and os.access(fake, os.X_OK)
        old = os.environ.get("WB_DOCKER")
        try:
            if use_fake:
                os.environ["WB_DOCKER"] = os.path.abspath(fake)
            with contextlib.redirect_stdout(io.StringIO()):
                return nanopi_roles.main(["--nanopi-bin", FAKE, "--root", root, *extra])
        finally:
            if use_fake:
                if old is None:
                    os.environ.pop("WB_DOCKER", None)
                else:
                    os.environ["WB_DOCKER"] = old

    def test_scrubbed_env_keeps_only_own_url_and_token(self):
        from nanopi_roles import scrubbed
        env = scrubbed({"WB_ADMIN_TOKEN": "a", "WB_TOKEN": "x", "WB_WATCH_TOKEN": "w", "NANOPI_AGENT_ID": "p",
                        "NANOPI_PROFILE": "prof", "HOME": "/h", "PATH": "/usr/bin", "OPENAI_API_KEY": "k"},
                       "http://127.0.0.1:1", "mine", "/bin-wb")
        self.assertEqual({k for k in env if k.startswith("WB_")}, {"WB_URL", "WB_TOKEN"})
        self.assertEqual(env["WB_TOKEN"], "mine")
        self.assertNotIn("NANOPI_AGENT_ID", env)
        self.assertEqual((env["NANOPI_PROFILE"], env["HOME"], env["OPENAI_API_KEY"]), ("prof", "/h", "k"))
        self.assertTrue(env["PATH"].startswith("/bin-wb" + os.pathsep))

    def test_round_drives_both_roles_with_routing_and_env_separation(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(self.run_driver(root, "--model", "shared-m", "--model-e", "e-m"), 0)
            with open(os.path.join(root, "summary.json")) as f:
                s = json.load(f)
            self.assertEqual(s["state"], "awaiting_decision")
            roles = [w["role"] for w in s["wakes"]]
            self.assertEqual(roles[0], "V")  # first work item is task_submitted for V
            self.assertIn("E", roles)
            self.assertLessEqual(len(s["wakes"]), 10)
            kinds = [e[1] for e in s["events"]]
            self.assertEqual(kinds[:3], ["task_submitted", "acceptance_frozen", "candidate_ready"])
            self.assertEqual(kinds[-1], "awaiting_decision")
            self.assertIn("verdict_fail", kinds)  # fail -> retry happened
            # --model sets V; --model-e overrides it for E only; the effective model is recorded per role and per wake
            self.assertEqual(s["models"], {"V": "shared-m", "E": "e-m"})
            self.assertEqual((s["per_role"]["V"]["model"], s["per_role"]["E"]["model"]), ("shared-m", "e-m"))
            for w in s["wakes"]:
                self.assertEqual(w["model_arg"], s["models"][w["role"]])
                with open(os.path.join(w["dir"], "argv.json")) as f:
                    got = json.load(f)  # argv as the fake nanopi received it
                arg = got[got.index("--model") + 1] if "--model" in got else None
                self.assertEqual(arg, s["models"][w["role"]])  # the right --model reached each role's nanopi
                self.assertEqual(w["exit_code"], 0)
                self.assertEqual(w["pending_after"], 0)
                self.assertNotIn("--tools", w["cmd"])
                self.assertIn("--max-turns", w["cmd"])
                self.assertEqual(w["cmd"][w["cmd"].index("--max-turns") + 1], "40")
                self.assertEqual(w["cmd"][w["cmd"].index("--token-budget") + 1], "600000")
                self.assertFalse(w["leaks"]["own_token_seen"] or w["leaks"]["other_tokens_seen"])
                with open(os.path.join(w["dir"], "env.json")) as f:
                    env = json.load(f)
                self.assertEqual({k for k in env if k.startswith("WB_")}, {"WB_URL", "WB_TOKEN"})
                # the wake's own workdir is its persistent per-role workspace
                self.assertEqual(os.path.basename(w["workdir"]), f"ws-{w['role']}")
            e_wakes = [w for w in s["wakes"] if w["role"] == "E"]
            self.assertTrue(e_wakes)
            # E's env never contains V's token: the E wake sees exactly the E token (via leak_check own/other)
            self.assertTrue(all(w["transcript"]["token_in_transcript"] is False for w in e_wakes))
            # holdout names/content never in E's wake outputs
            for w in e_wakes:
                with open(w["session"]) as f:
                    text = f.read()
                self.assertNotIn("test_holdout_edges", text)
                self.assertNotIn("HoldoutEdgeTests", text)
            self.assertEqual(s["per_role"]["V"]["wakes"] + s["per_role"]["E"]["wakes"], len(s["wakes"]))

    def test_model_v_only_and_no_model_flags(self):
        import nanopi_roles
        args = argparse.Namespace(model=None, model_e=None, model_v="v-only")
        self.assertEqual((nanopi_roles.role_model("V", args), nanopi_roles.role_model("E", args)), ("v-only", None))
        args = argparse.Namespace(model=None, model_e=None, model_v=None)
        self.assertEqual({nanopi_roles.role_model(r, args) for r in ("V", "E")}, {None})

    def test_wake_cap_stops_run_without_awaiting_decision(self):
        import nanopi_roles
        saved = nanopi_roles.MAX_WAKES
        nanopi_roles.MAX_WAKES = 1
        try:
            with tempfile.TemporaryDirectory() as root:
                self.assertEqual(self.run_driver(root), 1)
                with open(os.path.join(root, "summary.json")) as f:
                    s = json.load(f)
                self.assertEqual(len(s["wakes"]), 1)
                self.assertIn("wake cap", s["stop"])
        finally:
            nanopi_roles.MAX_WAKES = saved


if __name__ == "__main__":
    unittest.main()
