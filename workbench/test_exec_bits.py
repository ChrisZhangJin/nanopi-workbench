"""Executable bits survive patching and `wb checkout`, whatever git config, umask or git version the host has.
Temp repos only; the docker runner itself is replaced, so no container starts."""
import json, os, subprocess, sys, tempfile, threading, unittest
from http.server import ThreadingHTTPServer
from unittest import mock

import codetask, runner_code, workbench
import test_gitsource as gs

WB = os.path.join(gs.HERE, "wb")
RUN_SH = "#!/bin/sh\necho hi\n"
EDIT_SH = ("diff --git a/pkg/run.sh b/pkg/run.sh\nindex 1111111..2222222 100755\n--- a/pkg/run.sh\n+++ b/pkg/run.sh\n"
           "@@ -1,2 +1,2 @@\n #!/bin/sh\n-echo hi\n+echo bye\n")
REAL_GIT = codetask.git


def is_exec(*parts):
    return bool(os.stat(os.path.join(*parts)).st_mode & 0o100)


def lossy_git(cwd, *args, **kw):
    """codetask.git on a host whose `git apply` leaves every file 0644."""
    out = REAL_GIT(cwd, *args, **kw)
    if args[0] == "apply" and "--check" not in args:
        for _, full in codetask._tree_files(cwd):
            os.chmod(full, 0o644)
    return out


def section(old, new, *headers):
    return "\n".join([f"diff --git a/{old} b/{new}", *headers]) + "\n"


class PatchedExecPathsTests(unittest.TestCase):
    def check(self, patch, expected, base=("a.sh", "b.sh")):
        self.assertEqual(codetask.patched_exec_paths(base, patch), sorted(expected))

    def test_headers(self):
        self.check(section("a.sh", "a.sh", "index 1..2 100755"), ["a.sh", "b.sh"])
        self.check(section("c", "c", "index 1..2 100755"), ["a.sh", "b.sh"])  # an index line is not a mode change
        self.check(section("a.sh", "a.sh", "old mode 100755", "new mode 100644"), ["b.sh"])
        self.check(section("c", "c", "old mode 100644", "new mode 100755"), ["a.sh", "b.sh", "c"])
        self.check(section("n", "n", "new file mode 100755"), ["a.sh", "b.sh", "n"])
        self.check(section("n", "n", "new file mode 100644"), ["a.sh", "b.sh"])
        self.check(section("a.sh", "a.sh", "deleted file mode 100755"), ["b.sh"])

    def test_renames_and_copies_use_the_base_mode_of_the_source(self):
        ren = section("a.sh", "z.sh", "similarity index 100%", "rename from a.sh", "rename to z.sh")
        self.check(ren, ["b.sh", "z.sh"])
        self.check(section("a.sh", "z", "old mode 100755", "new mode 100644", "similarity index 90%",
                           "rename from a.sh", "rename to z"), ["b.sh"])
        self.check(section("a.sh", "z.sh", "similarity index 100%", "copy from a.sh", "copy to z.sh"),
                   ["a.sh", "b.sh", "z.sh"])
        swap = (section("a.sh", "t", "similarity index 100%", "rename from a.sh", "rename to t") +
                section("t", "a.sh", "similarity index 100%", "rename from t", "rename to a.sh"))
        self.check(swap, ["b.sh", "t"])

    def test_text_after_the_header_is_not_a_mode(self):
        self.check(section("a.sh", "a.sh", "index 1..2 100755", "--- a/a.sh", "+++ b/a.sh", "@@ -1 +1 @@", "-x", "+y",
                           "new mode 100644"), ["a.sh", "b.sh"])


class ApplyTests(unittest.TestCase):
    """The computed modes agree with git's own, and a lossy apply is repaired."""
    FILES = {"a.sh": RUN_SH * 5, "b.sh": "b\n" * 9, "c.txt": "c\n" * 9, "d.sh": "d\n" * 9}
    EXEC = ["a.sh", "b.sh", "d.sh"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def make_patch(self):
        """Edit, mode changes both ways, delete, rename and new files, written by git; returns (patch, exec after)."""
        d = os.path.join(self.tmp, "src")
        codetask.materialize(self.FILES, d, exec_paths=self.EXEC)
        gs.git(d, "init", "-q")
        gs.git(d, "add", "-A")
        gs.git(d, "commit", "-q", "-m", "base")
        with open(os.path.join(d, "a.sh"), "a") as f:
            f.write("echo more\n")
        os.chmod(os.path.join(d, "c.txt"), 0o755)
        os.unlink(os.path.join(d, "d.sh"))
        os.rename(os.path.join(d, "b.sh"), os.path.join(d, "moved.sh"))
        gs.write(d, "new.sh", "n1\n", 0o755)
        gs.write(d, "plain.txt", "p1\n")
        gs.git(d, "add", "-A")
        patch = gs.git(d, "diff", "--cached", "-M")
        self.assertIn("rename from b.sh", patch)
        modes = gs.git(d, "ls-files", "-s").splitlines()
        return patch, sorted(m.split("\t")[1] for m in modes if m.startswith("100755"))

    def apply(self, name, patch, **kw):
        d = os.path.join(self.tmp, name)
        codetask.materialize(self.FILES, d, exec_paths=self.EXEC)
        codetask.apply_patch(d, patch, **kw)
        return sorted(p for p, full in codetask._tree_files(d) if os.stat(full).st_mode & 0o100)

    def test_modes_match_git_also_when_apply_loses_them(self):
        patch, expected = self.make_patch()
        self.assertEqual(expected, ["a.sh", "c.txt", "moved.sh", "new.sh"])
        self.assertEqual(self.apply("plain", patch, exec_paths=self.EXEC), expected)
        self.assertEqual(self.apply("from-disk", patch), expected)  # base modes read from the tree
        with mock.patch.object(codetask, "git", lossy_git):
            self.assertEqual(self.apply("lossy", patch, exec_paths=self.EXEC), expected)
            self.assertEqual(self.apply("lossy-from-disk", patch), expected)

    def test_umask_does_not_change_modes(self):
        patch, expected = self.make_patch()
        for umask in (0o077, 0o111, 0o002):
            old = os.umask(umask)
            try:
                self.assertEqual(self.apply(f"u{umask}", patch, exec_paths=self.EXEC), expected)
            finally:
                os.umask(old)
            self.assertEqual(os.stat(os.path.join(self.tmp, f"u{umask}", "plain.txt")).st_mode & 0o777, 0o644)

    def test_directory_inside_another_repo_is_still_patched(self):
        gs.git(self.tmp, "init", "-q")
        patch, expected = self.make_patch()
        self.assertEqual(self.apply("inner", patch, exec_paths=self.EXEC), expected)


class HostileHostTests(gs.Base):
    """User git config that would change modes, diffs or ignored files has no effect on the runner or on `wb`."""

    def setUp(self):
        super().setUp()
        home = os.path.join(self.tmp, "home")
        gs.write(home, ".gitconfig", "[core]\n\tfileMode = false\n\tautocrlf = true\n\texcludesFile = ~/ignore\n"
                                     "[diff]\n\tnoprefix = true\n")
        gs.write(home, "ignore", "*.new\n")
        gs.write(home, ".config/git/ignore", "*.new\n")
        gs.write(home, ".config/git/attributes", "*.sh binary\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "XDG_CONFIG"))}
        env.update(HOME=home, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.fileMode", GIT_CONFIG_VALUE_0="false")
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def modes_seen_by_runner(self, spec, patch):
        pub, priv = codetask.normalize_acceptance(gs.ACCEPTANCE)
        seen = []

        def fake_suite(repo_dir, tests_dir, timeout=0, runner=None):
            seen.append({p: oct(os.stat(full).st_mode & 0o777) for p, full in codetask._tree_files(repo_dir)})
            return {"status": "ok", "exit_code": 0, "run": 1}
        cand = {"patch": patch, "sha256": codetask.sha256_text(patch), "attempt": 1}
        with mock.patch.object(runner_code, "run_suite", fake_suite):
            ev = runner_code.evaluate({"acceptance": {"public": pub, "private": priv}}, spec, cand, available=True)
        self.assertEqual(ev["status"], "ok", ev)
        self.assertEqual(len(seen), 2)
        return seen[0]

    def test_runner_tree_keeps_exec_bit(self):
        spec = self.fixture()
        for git in (codetask.git, lossy_git):
            with self.subTest(git=git.__name__), mock.patch.object(codetask, "git", git):
                modes = self.modes_seen_by_runner(spec, EDIT_SH)
                self.assertEqual((modes["pkg/run.sh"], modes["pkg/mod.py"]), ("0o755", "0o644"))

    def serve(self):
        self.fixture()
        ledger = workbench.Ledger(os.path.join(self.tmp, "l.sqlite"))
        self.addCleanup(ledger.close)
        for name, value in (("ledger", ledger), ("admin_token", "adm")):
            p = mock.patch.object(workbench.Handler, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), workbench.Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.tok = ledger.create(None, 3, "code", "g")["tokens"]
        with mock.patch.object(runner_code, "docker_available", lambda *a: False):
            ledger.transition(self.tok["V"], "acceptance_frozen", gs.ACCEPTANCE, "f")
        self.env = {**os.environ, "WB_URL": f"http://127.0.0.1:{server.server_address[1]}", "WB_TOKEN": self.tok["E"]}
        return ledger

    def wb(self, *args, umask=0o022):
        out = subprocess.run([sys.executable, "-B", WB, *args], capture_output=True, text=True, env=self.env,
                             umask=umask, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_checkout_and_submit_patch(self):
        ledger = self.serve()
        for n, umask in enumerate((0o022, 0o077)):
            with self.subTest(umask=oct(umask)):
                d = os.path.join(self.tmp, f"co{n}")
                self.wb("checkout", d, umask=umask)
                self.assertTrue(is_exec(d, "pkg/run.sh"))
                self.assertFalse(is_exec(d, "pkg/mod.py"))
                index = {l.split("\t")[1]: l.split()[0] for l in codetask.git(d, "ls-files", "-s").stdout.splitlines()}
                self.assertEqual([p for p, m in index.items() if m == "100755"], ["pkg/run.sh"])
                self.assertEqual(codetask.git(d, "status", "--porcelain").stdout, "")
                gs.write(d, "pkg/run.sh", f"#!/bin/sh\necho bye {n}\n", 0o755)
                gs.write(d, "pkg/extra.new", "x\n")
                sub = self.wb("submit-patch", d, "--key", f"k{n}", "--attempt", "1") if n == 0 else None
                if sub:
                    self.assertEqual(sub["paths"], ["pkg/extra.new", "pkg/run.sh"])
                    self.assertEqual(sub["mode_changes"], 0)
        patch = [e for e in ledger.timeline(self.tok["runner"])["events"]
                 if e["kind"] == "candidate_ready"][0]["payload"]["patch"]
        self.assertNotIn("old mode", patch)
        self.assertIn("diff --git a/pkg/run.sh b/pkg/run.sh", patch)

    def test_index_modes_without_filesystem_support(self):
        d = os.path.join(self.tmp, "nofs")
        codetask.materialize({"run.sh": RUN_SH, "mod.py": "x\n"}, d)  # nothing executable on disk
        codetask.git(d, "init", "-q")
        codetask.git(d, "config", "core.fileMode", "false")
        codetask.git(d, "add", "-A")
        codetask.sync_index_modes(d, ["run.sh"])
        codetask.git(d, "commit", "-q", "-m", "base")
        self.assertTrue(codetask.git(d, "ls-files", "-s", "run.sh").stdout.startswith("100755"))
        gs.write(d, "run.sh", RUN_SH + "echo 2\n")
        codetask.git(d, "add", "-A")
        patch = codetask.git(d, "diff", "--cached").stdout
        self.assertIn("100755", patch)
        self.assertNotIn("old mode", patch)


if __name__ == "__main__":
    unittest.main()
