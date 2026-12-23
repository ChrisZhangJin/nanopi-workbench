"""Smoke test for resident_setup.py: runs setup in a temp dir (never launches nanopi), checks files and modes,
runs each generated watch command, validates the [[watch]] config against nanopi 0.19.3 rules, and stops cleanly
with no leftover processes. Stdlib unittest; no model calls."""
import json, os, re, signal, socket, sqlite3, subprocess, sys, tempfile, threading, time, tomllib, unittest
from unittest import mock

import runner_code

HERE = os.path.dirname(os.path.abspath(__file__))
SETUP = os.path.join(HERE, "resident_setup.py")
NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
ALLOWED_PLACEHOLDERS = {"count", "new", "name"}


def parse_duration(text):
    m = re.fullmatch(r"(\d+)(s|m|h)", text or "")
    if not m:
        raise ValueError(f"bad duration {text!r}")
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]


def read_env(path):
    out = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                key, _, val = line.partition("=")
                out[key] = val.strip("'")
    return out


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class ResidentSetupSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = os.path.join(cls.tmp.name, "res")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("WB_", "NANOPI_"))}
        cls.setup_out = subprocess.run([sys.executable, "-B", SETUP, "--root", cls.root, "--port", "0"],
                                       capture_output=True, text=True, env=env, timeout=60)
        cls.setup_rc = cls.setup_out.returncode
        cls.pids = {}
        if os.path.exists(os.path.join(cls.root, "pids")):
            with open(os.path.join(cls.root, "pids")) as f:
                cls.pids = json.load(f)

    @classmethod
    def tearDownClass(cls):
        if os.path.exists(os.path.join(cls.root, "pids")):
            subprocess.run([sys.executable, "-B", SETUP, "--stop", cls.root], capture_output=True, text=True)
        cls.tmp.cleanup()

    def test_setup_exits_zero(self):
        self.assertEqual(self.setup_rc, 0, self.setup_out.stderr[-500:])

    def test_run_has_human_gate(self):
        db = sqlite3.connect(os.path.join(self.root, "ledger.sqlite"))
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT human_gate FROM runs").fetchall(), [("v_relay",)])

    def test_setup_prints_no_token_values(self):
        env = {}
        for role in ("E", "V"):
            env.update(read_env(os.path.join(self.root, "env", f"{role}.env")))
        with open(os.path.join(self.root, "observer.token")) as f:
            env["OBS"] = f.read().strip()
        for key in ("WB_TOKEN", "WB_WATCH_TOKEN", "OBS"):
            if key in env and len(env[key]) > 8:
                self.assertNotIn(env[key], self.setup_out.stdout + self.setup_out.stderr, key)

    def test_launch_commands_and_dashboard_printed(self):
        out = self.setup_out.stdout
        self.assertIn("launch E", out)
        self.assertIn("launch V", out)
        self.assertIn("/ui", out)
        self.assertIn("observer.token", out)
        self.assertIn("--stop", out)
        self.assertIn("-a --skill", out)

    def test_files_and_modes(self):
        for rel in ("env/E.env", "env/V.env", "observer.token"):
            path = os.path.join(self.root, rel)
            self.assertTrue(os.path.exists(path), rel)
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), oct(0o600), rel)
        for role in ("E", "V"):
            self.assertTrue(os.path.isdir(os.path.join(self.root, role)))
            cfg = os.path.join(self.root, role, ".nanopi", "config.toml")
            self.assertTrue(os.path.exists(cfg), cfg)

    def test_env_files_contain_expected_keys(self):
        e, v = (read_env(os.path.join(self.root, "env", f"{r}.env")) for r in ("E", "V"))
        for env, role in ((e, "E"), (v, "V")):
            self.assertEqual(sorted(env), ["PATH", "WB_TOKEN", "WB_URL", "WB_WATCH_TOKEN"])
            self.assertNotEqual(env["WB_TOKEN"], env["WB_WATCH_TOKEN"])
            self.assertTrue(env["WB_URL"].startswith("http://127.0.0.1:"))
        self.assertNotEqual(e["WB_TOKEN"], v["WB_TOKEN"])
        self.assertNotEqual(e["WB_WATCH_TOKEN"], v["WB_WATCH_TOKEN"])

    def load_watches(self, role):
        with open(os.path.join(self.root, role, ".nanopi", "config.toml"), "rb") as f:
            cfg = tomllib.load(f)
        return cfg.get("watch", [])

    def test_watch_config_validates_against_nanopi_rules(self):
        for role in ("E", "V"):
            watches = self.load_watches(role)
            self.assertEqual(len(watches), 1, role)
            w = watches[0]
            self.assertRegex(w["name"], NAME_RE)
            self.assertNotEqual(w["name"], "all")
            self.assertTrue(w["command"].strip())
            interval = parse_duration(w.get("interval", "30s"))
            self.assertTrue(5 <= interval <= 3600, interval)
            timeout = parse_duration(w.get("timeout", "10s"))
            self.assertTrue(1 <= timeout <= 60, timeout)
            if "cooldown" in w:
                self.assertTrue(0 <= parse_duration(w["cooldown"]) <= 86400)
            self.assertLessEqual(w.get("max_notices_per_hour", 20), 1000)
            self.assertIn("notify", w)
            self.assertLessEqual(len(w["notify"]), 500)
            self.assertTrue(set(re.findall(r"\{(\w+)\}", w["notify"])) <= ALLOWED_PLACEHOLDERS)
            self.assertIn("WB_WATCH_TOKEN", w["command"])
            self.assertNotIn("WB_ADMIN_TOKEN", w["command"])

    def run_watch(self, role):
        """Run the generated command the way nanopi does (sh -c, session cwd, env from the role env file)."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("WB_", "NANOPI_"))}
        env.update(read_env(os.path.join(self.root, "env", f"{role}.env")))
        cmd = self.load_watches(role)[0]["command"]
        return subprocess.run(["sh", "-c", cmd], cwd=os.path.join(self.root, role), env=env,
                              capture_output=True, text=True, timeout=30)

    def test_each_watch_command_prints_count_and_keys(self):
        for role in ("E", "V"):
            with self.subTest(role=role):
                out = self.run_watch(role)
                self.assertEqual(out.returncode, 0, out.stderr[-300:])
                data = json.loads(out.stdout.strip())
                self.assertIsInstance(data["count"], int)
                self.assertGreaterEqual(data["count"], 0)
                self.assertIsInstance(data["keys"], list)
                self.assertTrue(all(isinstance(k, str) for k in data["keys"]))

    def test_watch_token_is_summary_only(self):
        """The watch token cannot read the role inbox (403 on /inbox), only the summary."""
        import urllib.request, urllib.error
        env = read_env(os.path.join(self.root, "env", "E.env"))
        req = urllib.request.Request(env["WB_URL"] + "/inbox",
                                     headers={"Authorization": f"Bearer {env['WB_WATCH_TOKEN']}"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 403)

    def test_z_processes_running_then_stop_cleanly(self):  # named z_ so it runs after the watch/API tests
        self.assertTrue(alive(self.pids["runner"]))
        self.assertTrue(alive(self.pids["server"]))
        stop = subprocess.run([sys.executable, "-B", SETUP, "--stop", self.root], capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.root, "pids")))
        for name in ("runner", "server"):
            self.assertFalse(alive(self.pids[name]), name)
        # run data kept
        self.assertTrue(os.path.exists(os.path.join(self.root, "observer.token")))


class ResidentSetupHost(unittest.TestCase):
    """--host: explicit loopback is honored end to end; 0.0.0.0 and malformed hosts are refused before anything starts."""

    def run_setup(self, root, host):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("WB_", "NANOPI_"))}
        return subprocess.run([sys.executable, "-B", SETUP, "--root", root, "--host", host],
                              capture_output=True, text=True, env=env, timeout=60)

    def test_explicit_loopback_host_is_honored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "res")
            try:
                out = self.run_setup(root, "127.0.0.1")
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertNotIn("WARNING", out.stdout)  # loopback: no plaintext-LAN warning
                with open(os.path.join(root, "pids")) as f:
                    pids = json.load(f)
                self.assertTrue(pids["url"].startswith("http://127.0.0.1:"), pids["url"])
                for role in ("E", "V"):
                    self.assertTrue(read_env(os.path.join(root, "env", f"{role}.env"))["WB_URL"]
                                    .startswith("http://127.0.0.1:"))
                self.assertIn(pids["url"] + "/ui", out.stdout)
                with socket.create_connection(("127.0.0.1", int(pids["url"].rsplit(":", 1)[1])), timeout=5):
                    pass
            finally:
                if os.path.exists(os.path.join(root, "pids")):
                    subprocess.run([sys.executable, "-B", SETUP, "--stop", root], capture_output=True, timeout=60)

    def test_unspecified_and_malformed_hosts_refused(self):
        for host, needle in (("0.0.0.0", "0.0.0.0"), ("http://192.0.2.10", "plain"), ("192.0.2.10:8080", "plain"),
                             ("999.1.1.1", "valid IPv4")):
            with tempfile.TemporaryDirectory() as tmp:
                root = os.path.join(tmp, "res")
                out = self.run_setup(root, host)
                self.assertNotEqual(out.returncode, 0, host)
                self.assertIn(needle, out.stderr, host)
                self.assertFalse(os.path.exists(os.path.join(root, "pids")), host)
        self.assertIn("concrete LAN IP", self.run_setup("/nonexistent-unused/res", "0.0.0.0").stderr)


class ResidentSetupWorkflow(unittest.TestCase):
    """--workflow flywheel-v1 creates a workflow code run; the summary names it; an unknown name is refused."""

    def run_setup(self, root, *extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("WB_", "NANOPI_"))}
        return subprocess.run([sys.executable, "-B", SETUP, "--root", root, "--host", "127.0.0.1", *extra],
                              capture_output=True, text=True, env=env, timeout=60)

    def stop(self, root):
        if os.path.exists(os.path.join(root, "pids")):
            subprocess.run([sys.executable, "-B", SETUP, "--stop", root], capture_output=True, timeout=60)

    def test_workflow_option_creates_workflow_run_and_is_printed(self):
        import urllib.request
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "res")
            try:
                out = self.run_setup(root, "--workflow", "flywheel-v1")
                self.assertEqual(out.returncode, 0, out.stderr[-500:])
                self.assertIn("workflow flywheel-v1", out.stdout)
                with open(os.path.join(root, "pids")) as f:
                    url = json.load(f)["url"]
                e_env = read_env(os.path.join(root, "env", "E.env"))
                req = urllib.request.Request(url + "/task", headers={"Authorization": f"Bearer {e_env['WB_TOKEN']}"})
                with urllib.request.urlopen(req) as r:
                    run = json.load(r)["run"]
                self.assertEqual(run["workflow"]["id"], "flywheel-v1")
            finally:
                self.stop(root)

    def test_plain_setup_prints_no_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "res")
            try:
                out = self.run_setup(root)
                self.assertEqual(out.returncode, 0, out.stderr[-500:])
                self.assertNotIn("workflow", out.stdout.splitlines()[0])
            finally:
                self.stop(root)

    def test_unknown_workflow_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "res")
            out = self.run_setup(root, "--workflow", "nope")
            self.assertNotEqual(out.returncode, 0)
            self.assertIn("unknown workflow", out.stderr)
            self.assertFalse(os.path.exists(os.path.join(root, "pids")))

    def test_auto_picks_env_then_fixture_then_default(self):
        import resident_setup as rs
        with mock.patch.dict(os.environ):
            os.environ.pop("WB_WORKFLOW", None)
            self.assertEqual(rs.pick_workflow("textstats"), "flywheel-v1")
            self.assertEqual(rs.pick_workflow("durafmt"), "flywheel-v1")
            self.assertEqual(rs.pick_workflow("nanopi-workbench"), "flywheel-v2")
            os.environ["WB_WORKFLOW"] = "flywheel-v1"
            self.assertEqual(rs.pick_workflow("nanopi-workbench"), "flywheel-v1")
            os.environ["WB_WORKFLOW"] = "nope"
            with self.assertRaisesRegex(ValueError, "未知工作流 'nope'.*WB_WORKFLOW.*flywheel-v2"):
                rs.pick_workflow("textstats")
            del os.environ["WB_WORKFLOW"]
            for bad in ("nope", ["flywheel-v2"], ""):
                with mock.patch.object(rs.codetask, "fixture_workflow", return_value=bad), \
                        self.assertRaisesRegex(ValueError, "fixture.json"):
                    rs.pick_workflow("textstats")


class StartScriptWorkflow(unittest.TestCase):
    """wb-start.sh on loopback with a stub nanopi and a temp WB_RUNS_DIR."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runs = os.path.join(tmp.name, "runs")
        os.mkdir(os.path.join(tmp.name, "bin"))
        stub = os.path.join(tmp.name, "bin", "nanopi")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(stub, 0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("WB_", "NANOPI_"))}
        self.env.update(WB_RUNS_DIR=self.runs, WB_HOST="127.0.0.1",
                        PATH=os.path.dirname(stub) + os.pathsep + os.environ["PATH"])

    def script(self, *args, **env):
        return subprocess.run(["bash", os.path.join(HERE, "wb-start.sh"), *args], capture_output=True, text=True,
                              env={**self.env, **env}, timeout=90)

    def test_unknown_workflow_is_refused_before_anything_starts(self):
        out = self.script("textstats", WB_WORKFLOW="nope")
        self.assertEqual(out.returncode, 1)
        self.assertIn("未知工作流 'nope'", out.stderr)
        self.assertFalse(os.path.exists(self.runs))

    @unittest.skipUnless(runner_code.docker_available(), "docker or image unavailable")
    def test_start_and_stop_with_each_workflow(self):
        for name, env in (("flywheel-v1", {}), ("flywheel-v2", {"WB_WORKFLOW": "flywheel-v2"})):
            with self.subTest(workflow=name):
                try:
                    out = self.script("textstats", **env)
                    self.assertEqual(out.returncode, 0, out.stderr)
                    self.assertIn(f"工作流 {name}", out.stdout)
                    root = max(os.path.join(self.runs, d) for d in os.listdir(self.runs))
                    db = sqlite3.connect(os.path.join(root, "ledger.sqlite"))
                    self.addCleanup(db.close)
                    self.assertEqual(json.loads(db.execute("SELECT workflow FROM runs").fetchone()[0])["id"], name)
                finally:
                    stopped = self.script("stop", "textstats")
                self.assertEqual(stopped.returncode, 0, stopped.stderr)


class ResidentStopUnverified(unittest.TestCase):
    """--stop on hand-written pids files: never claim success while the server may still be running."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.path = os.path.join(self.root, "pids")

    def port(self, listening):
        """A loopback port that accepts connections, or (bound, not listening) one that refuses them."""
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        if listening:
            s.listen(8)
        return s.getsockname()[1]

    def dead_pid(self):
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        return p.pid

    def stop(self, **pids):
        with open(self.path, "w") as f:
            json.dump(pids, f)
        return subprocess.run([sys.executable, "-B", SETUP, "--stop", self.root], capture_output=True, text=True,
                              timeout=60)

    def assert_kept(self, out):
        self.assertNotEqual(out.returncode, 0, out.stdout)
        self.assertTrue(os.path.exists(self.path))
        self.assertIn("启动它的终端环境", out.stderr)
        self.assertNotIn("resident setup stopped", out.stdout)

    def assert_cleaned(self, out):
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse(os.path.exists(self.path))

    def test_invisible_pids_with_live_port_keeps_file(self):
        url = f"http://127.0.0.1:{self.port(True)}"
        self.assert_kept(self.stop(url=url, server=self.dead_pid(), runner=self.dead_pid()))

    def test_dead_pids_with_closed_port_are_cleaned(self):
        url = f"http://127.0.0.1:{self.port(False)}"
        out = self.stop(url=url, server=self.dead_pid(), runner=self.dead_pid())
        self.assert_cleaned(out)
        self.assertIn("进程已不存在", out.stdout)
        self.assertIn("警告", out.stdout)

    def test_old_file_without_address_is_kept(self):
        self.assert_kept(self.stop(server=self.dead_pid(), runner=self.dead_pid()))

    def test_loopback_refusal_from_another_network_namespace_keeps_file(self):
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        url = f"http://127.0.0.1:{self.port(False)}"
        self.assert_kept(self.stop(url=url, server=self.dead_pid(), runner=self.dead_pid(),
                                   boot_id=boot, netns="net:[1]"))

    def test_foreign_pid_is_not_signalled(self):
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        url = f"http://127.0.0.1:{self.port(False)}"
        self.assert_kept(self.stop(url=url, server=other.pid, runner=None))
        self.assertIsNone(other.poll())

    def test_url_mode(self):
        url = f"http://127.0.0.1:{self.port(True)}"
        pids = {"url": url, "server": None, "started_by_setup": False}
        self.assert_kept(self.stop(runner=self.dead_pid(), **pids))
        runner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "--runner-loop"])
        self.addCleanup(runner.wait)
        self.addCleanup(runner.kill)
        threading.Thread(target=runner.wait, daemon=True).start()  # reap, as init does for a real runner
        out = self.stop(runner=runner.pid, **pids)
        self.assert_cleaned(out)
        self.assertIn("未停止", out.stdout)


if __name__ == "__main__":
    unittest.main()
