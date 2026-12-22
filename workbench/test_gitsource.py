"""Git-source snapshots, per-fixture caps and runner limits, exec bits, and the wb-start.sh placeholder refusal.
Temp repos and temp fixtures only. The container test runs only if docker and wb-runner-git:local exist."""
import json, os, shutil, stat, subprocess, tempfile, unittest
from unittest import mock

import codetask, runner_code
from workbench import Ledger

HERE = os.path.dirname(os.path.realpath(__file__))
GIT_IMAGE = "wb-runner-git:local"
PUBLIC = """import os, subprocess, tempfile, unittest
import mod

class T(unittest.TestCase):
    def test_value(self):
        self.assertEqual(mod.VALUE, 2)

    def test_git_in_tmp(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                            "--allow-empty", "-m", "x"], check=True)

    def test_exec_bit(self):
        self.assertTrue(os.access("/work/repo/pkg/run.sh", os.X_OK))
        self.assertFalse(os.access("/work/repo/pkg/mod.py", os.X_OK))
"""
ACCEPTANCE = {"public": {"files": {"test_public.py": PUBLIC}},
              "private": {"files": {"test_holdout.py": "import unittest, mod\n\nclass H(unittest.TestCase):\n"
                                                       "    def test_h(self):\n        self.assertGreater(mod.VALUE, 1)\n"}},
              "pass_rule": "all suites pass"}
PATCH = ("diff --git a/pkg/mod.py b/pkg/mod.py\n--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@ -1 +1 @@\n"
         "-VALUE = 1\n+VALUE = 2\n")


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout


def write(root, path, data, mode=0o644):
    full = os.path.join(root, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as f:
        f.write(data.encode() if isinstance(data, str) else data)
    os.chmod(full, mode)


def tree_state(root):
    out = {}
    for dirpath, _, names in os.walk(root):
        for n in names:
            st = os.lstat(os.path.join(dirpath, n))
            out[os.path.join(dirpath, n)] = (st.st_mtime_ns, st.st_size, st.st_mode)
    return out


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.src = os.path.join(self.tmp, "src")
        self.fixtures = os.path.join(self.tmp, "fixtures")
        write(self.src, "pkg/mod.py", "VALUE = 1\n")
        write(self.src, "pkg/run.sh", "#!/bin/sh\necho hi\n", 0o755)
        write(self.src, "pkg/crlf.txt", "a\r\nb\r\n")
        write(self.src, "pkg/blob.bin", b"\x00\x01")
        write(self.src, ".gitignore", "ignored.txt\n")
        write(self.src, "ignored.txt", "tracked although ignored\n")
        os.symlink("mod.py", os.path.join(self.src, "pkg/link"))
        git(self.src, "init", "-q")
        git(self.src, "add", "-A", "-f")
        git(self.src, "commit", "-q", "-m", "base")
        self.commit = git(self.src, "rev-parse", "HEAD").strip()
        write(self.src, "pkg/mod.py", "VALUE = 'uncommitted'\n")
        patcher = mock.patch.object(codetask, "FIXTURES", self.fixtures)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fixture(self, task="do it\n", **meta):
        meta = {"source": {"git": self.src}, "allowed_paths": ["pkg/"], **meta}
        write(self.fixtures, "g/fixture.json", json.dumps(meta))
        write(self.fixtures, "g/TASK.md", task)
        return codetask.load_fixture("g")


class SnapshotTests(Base):
    def test_snapshot_of_commit_and_source_untouched(self):
        before = tree_state(self.src)
        spec = self.fixture()
        self.assertEqual(tree_state(self.src), before)
        self.assertEqual(spec["commit"], self.commit)
        self.assertEqual(spec["files"]["pkg/mod.py"], "VALUE = 1\n")
        self.assertEqual(spec["files"]["pkg/crlf.txt"], "a\r\nb\r\n")
        self.assertEqual(spec["exec"], ["pkg/run.sh"])
        self.assertEqual({s["path"]: s["reason"] for s in spec["skipped"]},
                         {"pkg/blob.bin": "binary", "pkg/link": "symlink"})
        self.assertNotEqual(spec["sha256"], codetask.files_sha256(spec["files"]))

    def test_cap_default_raised_and_hard_max(self):
        write(self.src, "pkg/big.txt", "x" * (codetask.REPO_CAP + 1))
        git(self.src, "add", "pkg/big.txt")
        git(self.src, "commit", "-q", "-m", "big")
        with self.assertRaisesRegex(codetask.PatchError, "exceeds cap"):
            self.fixture()
        self.assertIn("pkg/big.txt", self.fixture(limits={"snapshot_bytes": 1024 * 1024})["files"])
        for bad in ({"snapshot_bytes": codetask.REPO_CAP_MAX + 1}, {"timeout_s": 601}, {"memory_mb": 4096},
                    {"tmpfs_mb": 513}, {"timeout_s": True}, {"cpus": 4}):
            with self.subTest(bad=bad), self.assertRaises(codetask.PatchError):
                self.fixture(limits=bad)
        for meta in ({"image": "alpine"}, {"python_path": ["../x"]}, {"source": {"git": self.src, "ref": "-x"}},
                     {"source": {"git": self.src, "ref": "nope"}}):
            with self.subTest(meta=meta), self.assertRaises(codetask.PatchError):
                self.fixture(**meta)

    def test_runner_settings_in_argv_keep_isolation(self):
        runner = {"image": GIT_IMAGE, "python_path": ["pkg"], "memory_mb": 512, "tmpfs_mb": 64}
        argv = runner_code.docker_argv("n", "/r", "/t", runner=runner)
        joined = " ".join(argv)
        for flag in ("--network none", "--read-only", "--user 65534:65534", "--cap-drop ALL", "--pull never",
                     "/tmp:rw,noexec,nosuid,size=64m", "--memory 512m --memory-swap 512m",
                     "PYTHONPATH=/work/repo/pkg", "/r:/work/repo:ro"):
            self.assertIn(flag, joined)
        self.assertIn(GIT_IMAGE, argv)
        self.assertNotIn("docker.sock", joined)
        with self.assertRaises(codetask.PatchError):
            runner_code.docker_argv("n", "/r", "/t", runner={"image": "evil"})

    def test_ledger_records_commit_and_checkout_fields(self):
        self.fixture(image=GIT_IMAGE, limits={"snapshot_bytes": 1024 * 1024})
        ledger = Ledger(os.path.join(self.tmp, "l.sqlite"))
        self.addCleanup(ledger.close)
        tok = ledger.create(None, 2, "code", "g")["tokens"]["E"]
        code = ledger.task(tok)["run"]["code"]
        repo = ledger.repo(tok)
        self.assertEqual((code["commit"], repo["commit"]), (self.commit, self.commit))
        self.assertEqual((repo["exec"], repo["snapshot_cap"]), (["pkg/run.sh"], 1024 * 1024))
        self.assertEqual(repo["runner"], {"image": GIT_IMAGE})
        dest = os.path.join(self.tmp, "co")
        codetask.materialize(repo["files"], dest, exec_paths=repo["exec"])
        self.assertTrue(os.stat(os.path.join(dest, "pkg/run.sh")).st_mode & stat.S_IXUSR)
        codetask.check_patch_applies(repo["files"], PATCH, repo["exec"])


@unittest.skipUnless(runner_code.docker_available(GIT_IMAGE), f"docker or {GIT_IMAGE} unavailable")
class GitImageTests(Base):
    def test_freeze_patch_and_run(self):
        spec = self.fixture(image=GIT_IMAGE, python_path=["pkg"], limits={"timeout_s": 90})
        pub, priv = codetask.normalize_acceptance(ACCEPTANCE)
        disc = runner_code.discover(spec["files"], pub["files"], priv["files"], exec_paths=spec["exec"],
                                    runner=spec["runner"])
        self.assertEqual((disc["mode"], disc["public"], disc["holdout"]), ("docker", 3, 1))
        cand = {"patch": PATCH, "sha256": codetask.sha256_text(PATCH), "attempt": 1}
        ev = runner_code.evaluate({"acceptance": {"public": pub, "private": priv}}, spec, cand)
        self.assertEqual(runner_code.verdict(ev)["verdict"], "pass", ev)
        self.assertEqual((ev["isolation"]["image"], ev["isolation"]["timeout_s"]), (GIT_IMAGE, 90))


class StartScriptTests(unittest.TestCase):
    def test_placeholder_task_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            for f in ("wb-start.sh", "codetask.py", "runner_code.py", "resident_setup.py"):
                shutil.copy2(os.path.join(HERE, f), d)
            shutil.copytree(os.path.join(HERE, "fixtures", "textstats"), os.path.join(d, "fixtures", "ph"))
            write(d, "fixtures/ph/TASK.md", f"<!-- {codetask.PLACEHOLDER_MARK} -->\n# todo\n")
            write(d, "bin/nanopi", "#!/bin/sh\nexit 1\n", 0o755)
            runs = os.path.join(d, "runs")
            proc = subprocess.run(["bash", os.path.join(d, "wb-start.sh"), "ph"], capture_output=True, text=True,
                                  env={**os.environ, "WB_RUNS_DIR": runs, "WB_HOST": "127.0.0.1",
                                       "PATH": os.path.join(d, "bin") + os.pathsep + os.environ["PATH"]}, timeout=60)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(codetask.PLACEHOLDER_MARK, proc.stderr)
            self.assertFalse(os.path.exists(runs))


if __name__ == "__main__":
    unittest.main()
