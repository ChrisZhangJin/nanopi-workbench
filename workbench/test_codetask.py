"""Tests for code-task runs: patch validation, path restrictions, wb checkout/submit-patch, evidence visibility,
runner limits. Stdlib unittest, no model. Docker-backed tests skip cleanly when docker or the image is absent."""
import json, os, shutil, subprocess, sys, tempfile, threading, time, unittest
from http.server import ThreadingHTTPServer
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import codetask, runner_code, workbench
from codetask import PatchError
from workbench import Ledger, WBError, call

FIX = os.path.join(HERE, "fixtures", "textstats")
WB = os.path.join(HERE, "wb")
ALLOWED = ["textstats/"]
DOCKER = runner_code.docker_available()


def read(*parts):
    with open(os.path.join(FIX, *parts)) as f:
        return f.read()


BAD, GOOD = read("scripted", "patch_bad.diff"), read("scripted", "patch_good.diff")
HOLDOUT_TEXT = read("acceptance", "private", "test_holdout_edges.py")


def new_file_diff(path, body="x = 1\n"):
    lines = body.splitlines()
    return (f"diff --git a/{path} b/{path}\nnew file mode 100644\nindex 0000000..1111111\n--- /dev/null\n"
            f"+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{l}\n" for l in lines))


def candidate(patch, attempt, base):
    return {"attempt": attempt, "patch": patch, "sha256": codetask.sha256_text(patch), "base_sha256": base}


class PatchValidationTests(unittest.TestCase):
    def test_scripted_patches_are_valid_and_apply(self):
        base = codetask.load_fixture("textstats")["files"]
        for p in (BAD, GOOD):
            self.assertEqual(codetask.validate_patch(p, ALLOWED), ["textstats/core.py"])
            codetask.check_patch_applies(base, p)

    def test_new_file_inside_allowed_dir_is_ok(self):
        self.assertEqual(codetask.validate_patch(new_file_diff("textstats/util.py"), ALLOWED), ["textstats/util.py"])

    def test_rejections(self):
        cases = {
            "tests": new_file_diff("tests/test_x.py"),
            "test file in src": new_file_diff("textstats/test_core.py"),
            "suffix test": new_file_diff("textstats/core_test.py"),
            "conftest": new_file_diff("textstats/conftest.py"),
            "outside allowed": new_file_diff("setup.py"),
            "readme": BAD.replace("textstats/core.py", "README.md"),
            "dotdot": BAD.replace("a/textstats/core.py", "a/textstats/../../etc/passwd"),
            "dotgit": new_file_diff("textstats/.git/config"),
            "absolute +++": BAD.replace("+++ b/textstats/core.py", "+++ /etc/passwd"),
            "binary": "diff --git a/textstats/x.bin b/textstats/x.bin\nnew file mode 100644\nGIT binary patch\nliteral 1\n",
            "binary2": "diff --git a/textstats/x.bin b/textstats/x.bin\nBinary files /dev/null and b/textstats/x.bin differ\n",
            "symlink": new_file_diff("textstats/l.py").replace("new file mode 100644", "new file mode 120000"),
            "rename to tests": BAD + "diff --git a/textstats/a.py b/textstats/a.py\nrename from textstats/a.py\nrename to tests/a.py\n",
            "not a diff": "--- a/textstats/core.py\n+++ b/textstats/core.py\n",
            "empty": "",
            "too big": new_file_diff("textstats/big.py", "x = 1\n" * 30000),
        }
        for name, patch in cases.items():
            with self.subTest(name), self.assertRaises(PatchError):
                codetask.validate_patch(patch, ALLOWED)

    def test_patch_that_does_not_apply_is_rejected(self):
        base = codetask.load_fixture("textstats")["files"]
        with self.assertRaises(PatchError):
            codetask.check_patch_applies(base, BAD.replace("return text.lower().split", "return TEXT.lower().split"))

    def test_rel_path_and_file_map_caps(self):
        for bad in ("/abs", "a/../b", "./a", "a//b", "a\\b", "~/x", ""):
            with self.subTest(bad), self.assertRaises(PatchError):
                codetask.check_rel_path(bad)
        with self.assertRaises(PatchError):
            codetask.check_file_map({"a.py": "x" * 300_000}, codetask.ACCEPTANCE_CAP, "t")
        with self.assertRaises(PatchError):
            codetask.normalize_acceptance({"public": {"files": {"t.sh": "x"}}, "private": {"files": {"t.py": "x"}}})

    def test_fixture_names_are_restricted(self):
        for bad in ("../fixtures/textstats", "/etc", "nope", "Text Stats"):
            with self.subTest(bad), self.assertRaises(PatchError):
                codetask.load_fixture(bad)


def header_diff(*lines, eol="\n"):
    """A 100% similarity patch of workbench/a -> workbench/b with the given extended header lines."""
    return ("diff --git a/workbench/a b/workbench/b\nsimilarity index 100%\n"
            + "".join(line + eol for line in lines))


class RenameHeaderTests(unittest.TestCase):
    """`rename old/new` headers are refused; git's usual headers behave as before (cases A1-A11)."""

    ALLOWED = ["workbench/"]
    OLD_NEW = header_diff("rename old tests/x", "rename new tests/y")

    def assert_rejected(self, patch, message="unsupported rename header"):
        with self.assertRaisesRegex(PatchError, message):
            codetask.validate_patch(patch, self.ALLOWED)

    def test_a1_old_new_rename_of_test_file(self):
        self.assert_rejected(self.OLD_NEW)

    def test_a2_old_new_rename_outside_allowed(self):
        self.assert_rejected(header_diff("rename old docs/x", "rename new docs/y"))

    def test_a3_mixed_with_from_to(self):
        for lines in (("rename old tests/x", "rename to workbench/b"),
                      ("rename from workbench/a", "rename new tests/y")):
            with self.subTest(lines):
                self.assert_rejected(header_diff(*lines))

    def test_a4_crlf_and_later_file(self):
        first = ("diff --git a/workbench/a b/workbench/a\n--- a/workbench/a\n+++ b/workbench/a\n"
                 "@@ -1 +1 @@\n-a\n+b\n")
        for name, patch in (("crlf", header_diff("rename old tests/x", "rename new tests/y", eol="\r\n")),
                            ("later file", first + self.OLD_NEW)):
            with self.subTest(name):
                self.assert_rejected(patch)

    def test_a5_old_new_inside_allowed(self):
        self.assert_rejected(header_diff("rename old workbench/a", "rename new workbench/b"))

    def test_a6_submission_is_400_and_takes_no_attempt(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(os.path.join(d, "c.sqlite"))
            try:
                tok = ledger.create(None, 2, "code", "textstats")["tokens"]
                ledger.transition(tok["V"], "acceptance_frozen", codetask.fixture_acceptance("textstats"), "f")
                patch = ("diff --git a/textstats/a b/textstats/b\nsimilarity index 100%\n"
                         "rename old README.md\nrename new textstats/r.md\n")
                payload = candidate(patch, 1, ledger.repo(tok["E"])["sha256"])
                with self.assertRaisesRegex(WBError, "unsupported rename header") as cm:
                    ledger.transition(tok["E"], "candidate_ready", payload, "c1")
                self.assertEqual(cm.exception.code, 400)
                self.assertEqual(ledger.task(tok["E"])["run"]["candidates"], 0)
                self.assertNotIn("candidate_ready", [e["kind"] for e in ledger.timeline(tok["E"])["events"]])
            finally:
                ledger.close()

    def test_a7_runner_rejects_before_sandbox(self):
        files = {"tests/x": "a\n", "workbench/a": "a\n"}
        repo = {"files": files, "allowed_paths": self.ALLOWED, "sha256": codetask.files_sha256(files)}
        run = {"acceptance": {"public": {}, "private": {}}}
        ev = runner_code.evaluate(run, repo, candidate(self.OLD_NEW, 1, repo["sha256"]), available=False)
        self.assertEqual(ev["status"], "patch_rejected")
        self.assertIn("unsupported rename header", ev["reason"])

    def test_a8_from_to_rename_is_accepted_and_applies(self):
        patch = header_diff("rename from workbench/a", "rename to workbench/b")
        self.assertEqual(codetask.validate_patch(patch, self.ALLOWED), ["workbench/a", "workbench/b"])
        with tempfile.TemporaryDirectory() as d:
            codetask.materialize({"workbench/a": "a\n"}, d)
            codetask.git(d, "init", "-q")
            codetask.apply_patch(d, patch)
            self.assertFalse(os.path.exists(os.path.join(d, "workbench", "a")))
            with open(os.path.join(d, "workbench", "b")) as f:
                self.assertEqual(f.read(), "a\n")

    def test_a9_from_to_and_copy_of_test_file_stay_rejected(self):
        for lines in (("rename from tests/x", "rename to tests/y"), ("copy from tests/x", "copy to workbench/b")):
            with self.subTest(lines):
                self.assert_rejected(header_diff(*lines), "patch touches test path")

    def test_a10_hunk_text_and_new_file_are_accepted(self):
        hunk = ("diff --git a/workbench/a b/workbench/a\n--- a/workbench/a\n+++ b/workbench/a\n"
                "@@ -1 +1,2 @@\n a\n+rename old tests/x\n")
        for path, patch in (("workbench/a", hunk), ("workbench/new.py", new_file_diff("workbench/new.py"))):
            with self.subTest(path):
                self.assertEqual(codetask.validate_patch(patch, self.ALLOWED), [path])
                codetask.check_patch_applies({"workbench/a": "a\n"}, patch)

    def test_a11_inspect_change_still_marks_old_new_unsafe(self):
        paths, unsafe = codetask.inspect_change({"tests/x": "a\n", "workbench/a": "a\n"}, [], self.OLD_NEW)
        self.assertLessEqual({"tests/x", "tests/y"}, set(paths))
        self.assertIs(unsafe, True)


TS = "2026-01-01 00:00:00.000000000 +0000"


def second_section(path, old_suffix="", new_suffix=""):
    """A ---/+++ section without its own `diff --git` line; the suffixes follow the file names."""
    return f"--- a/{path}{old_suffix}\n+++ b/{path}{new_suffix}\n@@ -1 +1 @@\n-a\n+b\n"


class PatchFileNameTests(unittest.TestCase):
    """File names with a CR (any header) or a space (---/+++) are refused, as git would use another path than the
    one checked; git's usual patches behave as before (round 8, cases A1-A16)."""

    ALLOWED = ["workbench/"]
    FILES = {"workbench/a": "a\n", "workbench/c": "a\n", "workbench/x_test.py": "a\n"}
    P0 = "diff --git a/workbench/a b/workbench/a\n" + second_section("workbench/a")
    P1 = header_diff("rename from workbench/a", "rename to workbench/y_test.py\rz")
    P2 = P0 + second_section("workbench/x_test.py", " " + TS, " " + TS)
    P3 = "diff --git a/workbench/a b/workbench/a\n" + second_section("workbench/a", "\t" + TS, "\t" + TS)
    P4 = header_diff("rename from workbench/x_test.py\rz", "rename to workbench/b")
    P5 = header_diff("copy from workbench/x_test.py\rz", "copy to workbench/b")
    P6 = header_diff("copy from workbench/a", "copy to workbench/y_test.py\rz")
    P7 = P0 + "--- a/workbench/x_test.py\rz\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n"
    P8 = P0 + "--- /dev/null\n+++ b/workbench/y_test.py\rz\n@@ -0,0 +1 @@\n+n\n"

    def assert_rejected(self, patch, message="unsupported file name"):
        with self.assertRaisesRegex(PatchError, message):
            codetask.validate_patch(patch, self.ALLOWED)

    def apply(self, files, patch):
        """Apply patch to files in a fresh git directory; return {path: bytes} before and after."""
        def snapshot(root):
            found = {}
            for dirpath, dirnames, names in os.walk(root):
                if ".git" in dirnames:
                    dirnames.remove(".git")
                for name in names:
                    full = os.path.join(dirpath, name)
                    with open(full, "rb") as f:
                        found[os.path.relpath(full, root)] = f.read()
            return found
        with tempfile.TemporaryDirectory() as d:
            codetask.materialize(files, d)
            codetask.git(d, "init", "-q")
            before = snapshot(d)
            codetask.apply_patch(d, patch)
            return before, snapshot(d)

    def test_a1_cr_in_rename_target(self):
        self.assert_rejected(self.P1)

    def test_a2_cr_in_rename_target_wherever_it_points(self):
        for name in ("workbench/y_test.py\r\r", "workbench/b\rz", "docs/y\rz"):
            with self.subTest(name):
                self.assert_rejected(header_diff("rename from workbench/a", "rename to " + name))

    def test_a3_cr_in_rename_source(self):
        self.assert_rejected(self.P4)

    def test_a4_cr_in_copy_source(self):
        self.assert_rejected(self.P5)

    def test_a5_cr_in_copy_target(self):
        self.assert_rejected(self.P6)

    def test_a6_cr_in_old_file_name(self):
        self.assert_rejected(self.P7)

    def test_a7_cr_in_new_file_name(self):
        self.assert_rejected(self.P8)

    def test_a8_cr_in_diff_git_line_keeps_its_message(self):
        for header in ("diff --git a/workbench/a\rz b/workbench/a", "diff --git a/workbench/a b/workbench/a\rz",
                       "diff --git a/workbench/a b/workbench/a\r\r"):
            with self.subTest(header):
                self.assert_rejected(header + "\n" + second_section("workbench/a"), "unsupported diff header")

    def test_a9_space_and_timestamp_after_test_file_name(self):
        self.assert_rejected(self.P2)

    def test_a10_space_on_either_line_even_in_allowed_file(self):
        for args in (("workbench/c", " " + TS, " " + TS), ("workbench/c", " " + TS, ""), ("workbench/c", "", " " + TS),
                     ("workbench/x_test.py", " 2026-01-01", " 2026-01-01")):
            with self.subTest(args):
                self.assert_rejected(self.P0 + second_section(*args))

    def test_a11_submission_is_400_and_takes_no_attempt(self):
        rename = ("diff --git a/textstats/a b/textstats/b\nsimilarity index 100%\n"
                  "rename from textstats/core.py\nrename to textstats/y_test.py\rz\n")
        spaced = (new_file_diff("textstats/n.py")
                  + f"--- /dev/null\n+++ b/textstats/y_test.py {TS}\n@@ -0,0 +1 @@\n+n\n")
        for name, patch in (("rename", rename), ("spaced", spaced)):
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                ledger = Ledger(os.path.join(d, "c.sqlite"))
                try:
                    tok = ledger.create(None, 2, "code", "textstats")["tokens"]
                    ledger.transition(tok["V"], "acceptance_frozen", codetask.fixture_acceptance("textstats"), "f")
                    payload = candidate(patch, 1, ledger.repo(tok["E"])["sha256"])
                    with self.assertRaisesRegex(WBError, "unsupported file name") as cm:
                        ledger.transition(tok["E"], "candidate_ready", payload, "c1")
                    self.assertEqual(cm.exception.code, 400)
                    self.assertEqual(ledger.task(tok["E"])["run"]["candidates"], 0)
                    self.assertNotIn("candidate_ready", [e["kind"] for e in ledger.timeline(tok["E"])["events"]])
                finally:
                    ledger.close()

    def test_a12_runner_rejects_before_sandbox(self):
        repo = {"files": self.FILES, "allowed_paths": self.ALLOWED, "sha256": codetask.files_sha256(self.FILES)}
        run = {"acceptance": {"public": {}, "private": {}}}
        for name, patch in (("P1", self.P1), ("P2", self.P2)):
            with self.subTest(name):
                ev = runner_code.evaluate(run, repo, candidate(patch, 1, repo["sha256"]), available=False)
                self.assertEqual(ev["status"], "patch_rejected")
                self.assertIn("unsupported file name", ev["reason"])

    def test_a13_timestamp_after_tab_is_accepted_and_applies(self):
        self.assertEqual(codetask.validate_patch(self.P3, self.ALLOWED), ["workbench/a"])
        _, after = self.apply(self.FILES, self.P3)
        self.assertEqual(after["workbench/a"], b"b\n")

    def test_a14_crlf_patches_are_accepted_and_apply(self):
        modify = self.P0.replace("\n", "\r\n")
        self.assertEqual(codetask.validate_patch(modify, self.ALLOWED), ["workbench/a"])
        _, after = self.apply({"workbench/a": "a\r\n"}, modify)
        self.assertEqual(after["workbench/a"], b"b\r\n")
        rename = header_diff("rename from workbench/a", "rename to workbench/b").replace("\n", "\r\n")
        self.assertEqual(codetask.validate_patch(rename, self.ALLOWED), ["workbench/a", "workbench/b"])
        _, after = self.apply(self.FILES, rename)
        self.assertNotIn("workbench/a", after)
        self.assertIn("workbench/b", after)

    def test_a15_quoted_names_stay_rejected(self):
        self.assert_rejected('diff --git "a/workbench/\\303\\251" "b/workbench/\\303\\251"\nnew file mode 100644\n',
                             "unsupported diff header")
        self.assert_rejected(self.P0 + '--- "a/workbench/x_test.py"\n+++ "b/workbench/x_test.py"\n'
                             "@@ -1 +1 @@\n-a\n+b\n", "unexpected file name")
        self.assert_rejected(header_diff("rename from workbench/a", 'rename to "workbench/y_test.py"'), "")

    def git_patch(self, change):
        """What git itself writes for change(root) on a commit of FILES."""
        with tempfile.TemporaryDirectory() as d:
            codetask.materialize(self.FILES, d)
            codetask.git(d, "init", "-q")
            codetask.git(d, "add", "-A")
            codetask.git(d, "commit", "-q", "-m", "base")
            change(os.path.join(d, "workbench"))
            codetask.git(d, "add", "-A")
            return codetask.git(d, "diff", "--cached", "-M", "HEAD").stdout

    def test_a16_paths_git_changes_are_among_the_returned_paths(self):
        def write(name, text):
            def change(root):
                with open(os.path.join(root, name), "w") as f:
                    f.write(text)
            return change
        accepted = {
            "modify": (self.git_patch(write("a", "b\n")), {"workbench/a"}),
            "new file": (self.git_patch(write("new.py", "x = 1\n")), {"workbench/new.py"}),
            "rename": (self.git_patch(lambda root: os.rename(os.path.join(root, "a"), os.path.join(root, "b"))),
                       {"workbench/a", "workbench/b"}),
            "P3": (self.P3, {"workbench/a"}),
        }
        for name, (patch, expected) in accepted.items():
            with self.subTest(name):
                paths = codetask.validate_patch(patch, self.ALLOWED)
                before, after = self.apply(self.FILES, patch)
                changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
                self.assertEqual(changed, expected)  # the patch really did something
                self.assertLessEqual(changed, set(paths))
        for name in ("P1", "P2", "P4", "P5", "P6", "P7", "P8"):
            with self.subTest(name):
                self.assert_rejected(getattr(self, name))


class CodeLedgerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "c.sqlite"))
        created = self.ledger.create(None, 2, "code", "textstats")
        self.tok = created["tokens"]
        self.base = self.ledger.repo(self.tok["E"])["sha256"]

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()

    def submit(self, role, target, payload, key):
        return self.ledger.transition(self.tok[role], target, payload, key)

    def freeze(self):
        return self.submit("V", "acceptance_frozen", codetask.fixture_acceptance("textstats"), "f")

    def evidence(self, attempt, holdout_exit=1, cand_sha=None):
        sha = cand_sha or codetask.sha256_text([BAD, GOOD][attempt - 1])
        suite = lambda code, name, mod: {"status": "ok", "exit_code": code, "run": 4, "failures": 3 if code else 0,
                                    "errors": 1 if code else 0, "skipped": 0, "duration_s": 0.5, "timed_out": False,
                                    "output_sha256": "ab" * 32, "output_bytes": 100,
                                    "output_tail": f"FAIL: {name} ({mod})"}
        return {"status": "ok", "candidate_sha256": sha, "attempt": attempt, "base_sha256": self.base,
                "acceptance_sha256": {"public": "p", "holdout": "h"}, "runner_version": "t",
                "isolation": {"mode": "docker"},
                "suites": {"public": suite(0, "test_multiple_spaces", "test_public_words.PublicWordTests"),
                           "holdout": suite(holdout_exit, "test_ties_are_alphabetical",
                                            "test_holdout_edges.HoldoutEdgeTests")}}

    def e_blob(self):
        out = [self.ledger.timeline(self.tok["E"]), self.ledger.next(self.tok["E"]), self.ledger.task(self.tok["E"])]
        out += [self.ledger.item(self.tok["E"], i["id"]) for i in self.ledger.inbox(self.tok["E"])["items"]]
        return json.dumps(out)

    def assert_no_holdout(self, blob):
        for needle in ("test_holdout_edges", "HoldoutEdgeTests", "test_ties_are_alphabetical", "pear apple",
                       "acceptance_sha256", 'Don\'t\\tstop', "believing", "average_word_length(\\\"ab, abcd\\\")"):
            self.assertNotIn(needle, blob)

    def test_create_code_run_and_errors(self):
        run = self.ledger.task(self.tok["E"])["run"]
        self.assertEqual((run["kind"], run["code"]["fixture"], run["code"]["allowed_paths"]),
                         ("code", "textstats", ["textstats/"]))
        self.assertIn("ties are ordered alphabetically", run["task"])
        repo = self.ledger.repo(self.tok["E"])
        self.assertEqual(codetask.files_sha256(repo["files"]), repo["sha256"])
        self.assertNotIn("acceptance/private/test_holdout_edges.py", json.dumps(repo))
        for kind, fixture in (("code", "nope"), ("code", "../x"), ("weird", None)):
            with self.subTest(kind=kind, fixture=fixture), self.assertRaises(WBError):
                self.ledger.create("t", 2, kind, fixture)
        toy = self.ledger.create("add", 2)["tokens"]
        self.assertEqual(self.ledger.task(toy["E"])["run"]["kind"], "toy")
        with self.assertRaises(WBError):
            self.ledger.repo(toy["E"])

    def test_acceptance_public_view_has_summary_but_no_holdout(self):
        self.freeze()
        acc = self.ledger.task(self.tok["E"])["run"]["acceptance"]
        self.assertEqual(set(acc), {"public"})
        self.assertEqual(acc["public"]["holdout"]["files"], 1)
        self.assertIn("test_public_words.py", acc["public"]["files"])
        self.assert_no_holdout(self.e_blob())
        self.assertIn("test_holdout_edges.py", json.dumps(self.ledger.task(self.tok["V"])))
        fresh = self.ledger.create(None, 2, "code", "textstats")["tokens"]
        for bad in ({"public": {"x": 1}, "private": {"y": 2}},
                    {**codetask.fixture_acceptance("textstats"), "pass_rule": "any"}):
            with self.assertRaises(WBError) as ctx:  # code acceptance must be capped .py file maps
                self.ledger.transition(fresh["V"], "acceptance_frozen", bad, "f2")
            self.assertEqual(ctx.exception.code, 400)

    def test_candidate_validation_on_server(self):
        self.freeze()
        bad = {
            "wrong attempt": candidate(BAD, 2, self.base),
            "wrong base": candidate(BAD, 1, "0" * 64),
            "wrong sha": {**candidate(BAD, 1, self.base), "sha256": "0" * 64},
            "touches tests": candidate(new_file_diff("tests/test_public_words.py"), 1, self.base),
            "outside": candidate(new_file_diff("evil.py"), 1, self.base),
            "does not apply": candidate(BAD.replace("split(\" \")", "split(\"X\")"), 1, self.base),
            "extra field": {**candidate(BAD, 1, self.base), "run": "rm -rf /"},
        }
        for name, payload in bad.items():
            with self.subTest(name), self.assertRaises(WBError) as ctx:
                self.submit("E", "candidate_ready", payload, f"k-{name}")
            self.assertEqual(ctx.exception.code, 400)
        out = self.submit("E", "candidate_ready", candidate(BAD, 1, self.base), "c1")
        self.assertEqual(out["state"], "candidate_ready")
        self.assertEqual(self.submit("E", "candidate_ready", candidate(BAD, 1, self.base), "c1"), out)  # idempotent

    def test_evidence_must_reference_current_candidate(self):
        self.freeze()
        self.submit("E", "candidate_ready", candidate(BAD, 1, self.base), "c1")
        with self.assertRaises(WBError):
            self.submit("runner", "evidence_ready", self.evidence(1, cand_sha="f" * 64), "e1")
        with self.assertRaises(WBError):
            ev = self.evidence(1)
            del ev["suites"]["holdout"]
            self.submit("runner", "evidence_ready", ev, "e1")

    def test_e_sees_public_details_and_holdout_counts_only(self):
        self.freeze()
        self.submit("E", "candidate_ready", candidate(BAD, 1, self.base), "c1")
        self.submit("runner", "evidence_ready", self.evidence(1), "e1")
        events = {e["kind"]: e for e in self.ledger.timeline(self.tok["E"])["events"]}
        e_ev = events["evidence_ready"]["payload"]
        self.assertEqual(e_ev["suites"]["holdout"], {"passed": False, "run": 4, "failed": 4})
        self.assertEqual(e_ev["suites"]["public"]["exit_code"], 0)
        self.assertIn("output_tail", e_ev["suites"]["public"])
        self.assertNotIn("acceptance_sha256", e_ev)
        full = {e["kind"]: e for e in self.ledger.timeline(self.tok["V"])["events"]}["evidence_ready"]["payload"]
        self.assertIn("test_ties_are_alphabetical", full["suites"]["holdout"]["output_tail"])  # V sees all
        for role in ("runner", "human"):
            self.assertIn("test_ties_are_alphabetical", json.dumps(self.ledger.timeline(self.tok[role])))
        # verdict feedback to E: counts only, V's reasons not forwarded
        for it in self.ledger.inbox(self.tok["E"])["items"]:
            self.ledger.ack(self.tok["E"], it["id"])
        self.submit("V", "verdict", {"verdict": "fail", "reasons": ["holdout test_ties_are_alphabetical failed"]}, "v1")
        nxt = self.ledger.next(self.tok["E"])
        self.assertEqual(nxt["event"]["kind"], "verdict_fail")
        self.assertEqual(nxt["event"]["payload"]["suites"]["holdout"], {"passed": False, "run": 4, "failed": 4})
        self.assertIn("submit-patch", nxt["submit"][0]["payload"])
        self.assert_no_holdout(self.e_blob())
        self.assertIn("test_ties_are_alphabetical", json.dumps(self.ledger.next(self.tok["human"]) or {}) +
                      json.dumps(self.ledger.timeline(self.tok["human"])))

    def test_fail_then_cap_ends_awaiting_decision(self):
        self.freeze()
        for n, patch in ((1, BAD), (2, GOOD)):
            self.submit("E", "candidate_ready", candidate(patch, n, self.base), f"c{n}")
            self.submit("runner", "evidence_ready", self.evidence(n), f"e{n}")
            out = self.submit("V", "verdict", runner_code.verdict(self.evidence(n)), f"v{n}")
        self.assertEqual(out["state"], "awaiting_decision")
        with self.assertRaises(WBError):
            self.submit("E", "candidate_ready", candidate(GOOD, 3, self.base), "c3")

    def test_old_db_gets_run_kind_column(self):
        import sqlite3
        path = os.path.join(self.dir.name, "old.sqlite")
        db = sqlite3.connect(path)
        db.executescript(workbench.SCHEMA.replace(", kind TEXT NOT NULL DEFAULT 'toy', spec TEXT", ""))
        db.execute("INSERT INTO runs(id,task,state,max_candidates,created) VALUES('r1','t','new',2,0)")
        db.execute("INSERT INTO tokens(token,run_id,role) VALUES('tk','r1','E')")
        db.commit()
        db.close()
        led = Ledger(path)
        self.assertEqual(led.task("tk")["run"]["kind"], "toy")
        led.close()


class RunnerUnitTests(unittest.TestCase):
    def test_docker_argv_has_isolation_flags(self):
        argv = runner_code.docker_argv("n", "/r", "/t")
        joined = " ".join(argv)
        for flag in ("--network none", "--read-only", "--user 65534:65534", "--cpus 1", "--memory 256m",
                     "--pids-limit 64", "--cap-drop ALL", "--pull never", "/r:/work/repo:ro", "/t:/work/tests:ro",
                     "PYTHONDONTWRITEBYTECODE=1", "no-new-privileges", "--rm"):
            self.assertIn(flag, joined)
        self.assertNotIn("--privileged", joined)
        pre_image = argv[:argv.index(runner_code.IMAGE)]
        self.assertEqual(sum(a == "-v" for a in pre_image), 2)  # only repo and tests are mounted

    def test_parse_unittest_summary(self):
        self.assertEqual(runner_code.parse_unittest("...\nRan 4 tests in 0.01s\n\nFAILED (failures=3, errors=1)\n"),
                         {"run": 4, "failures": 3, "errors": 1, "skipped": 0, "summary": "FAILED"})
        self.assertEqual(runner_code.parse_unittest("Ran 1 test in 0s\n\nOK (skipped=1)\n")["skipped"], 1)
        self.assertEqual(runner_code.parse_unittest("Traceback: boom")["summary"], None)

    def test_verdict_rule(self):
        ok = {"status": "ok", "suites": {"public": {"exit_code": 0, "run": 3}, "holdout": {"exit_code": 0, "run": 4}}}
        self.assertEqual(runner_code.verdict(ok)["verdict"], "pass")
        for bad in ({**ok, "status": "inconclusive"},
                    {**ok, "suites": {**ok["suites"], "holdout": {"exit_code": 1, "run": 4}}},
                    {**ok, "suites": {**ok["suites"], "public": {"exit_code": 0, "run": 0}}}):
            self.assertEqual(runner_code.verdict(bad)["verdict"], "fail")

    def run_view(self):
        acc = codetask.fixture_acceptance("textstats")
        pub, priv = codetask.normalize_acceptance(acc)
        return {"acceptance": {"public": pub, "private": priv}}

    def test_no_docker_means_inconclusive_and_nothing_runs(self):
        repo = codetask.load_fixture("textstats")
        saved = os.environ.get("WB_DOCKER")
        os.environ["WB_DOCKER"] = "/nonexistent/docker"
        try:
            self.assertFalse(runner_code.docker_available())
            ev = runner_code.evaluate(self.run_view(), repo, candidate(GOOD, 1, repo["sha256"]))
        finally:
            os.environ.pop("WB_DOCKER") if saved is None else os.environ.__setitem__("WB_DOCKER", saved)
        self.assertEqual(ev["status"], "inconclusive")
        self.assertEqual({s["status"] for s in ev["suites"].values()}, {"not_run"})
        self.assertEqual(runner_code.verdict(ev)["verdict"], "fail")

    def test_runner_rechecks_patch_independently(self):
        repo = codetask.load_fixture("textstats")
        evil = candidate(new_file_diff("tests/test_public_words.py"), 1, repo["sha256"])
        ev = runner_code.evaluate(self.run_view(), repo, evil, available=True)
        self.assertEqual(ev["status"], "patch_rejected")
        forged = {**candidate(GOOD, 1, repo["sha256"]), "sha256": "0" * 64}
        self.assertEqual(runner_code.evaluate(self.run_view(), repo, forged, available=True)["status"], "patch_rejected")


@unittest.skipUnless(DOCKER, "docker daemon or python:3.11-slim image unavailable")
class DockerRunnerTests(unittest.TestCase):
    def test_bad_and_good_patch_in_container(self):
        repo = codetask.load_fixture("textstats")
        view = RunnerUnitTests.run_view(None)
        bad = runner_code.evaluate(view, repo, candidate(BAD, 1, repo["sha256"]))
        good = runner_code.evaluate(view, repo, candidate(GOOD, 2, repo["sha256"]))
        self.assertEqual((bad["suites"]["public"]["exit_code"], bad["suites"]["holdout"]["exit_code"]), (0, 1))
        self.assertEqual((bad["suites"]["holdout"]["run"], bad["suites"]["holdout"]["failures"]), (4, 3))
        self.assertEqual(runner_code.verdict(bad)["verdict"], "fail")
        self.assertEqual(runner_code.verdict(good)["verdict"], "pass")
        self.assertEqual(len(bad["suites"]["public"]["output_sha256"]), 64)

    def run_probe(self, test_src, timeout=runner_code.TIMEOUT_S):
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o755)
            codetask.materialize({"m.py": "X = 1\n"}, os.path.join(d, "repo"))
            codetask.materialize({"test_probe.py": test_src}, os.path.join(d, "tests"))
            return runner_code.run_suite(os.path.join(d, "repo"), os.path.join(d, "tests"), timeout)

    def test_container_limits(self):
        probe = '''import os, socket, unittest
class P(unittest.TestCase):
    def test_uid(self):
        self.assertEqual((os.getuid(), os.getgid()), (65534, 65534))
    def test_no_network(self):
        with self.assertRaises(OSError):
            socket.create_connection(("1.1.1.1", 53), timeout=3)
        self.assertEqual(sorted(os.listdir("/sys/class/net")), ["lo"])
    def test_readonly(self):
        for path in ("/work/repo/m.py", "/work/tests/x.py", "/usr/x", "/x"):
            with self.assertRaises(OSError):
                open(path, "w")
        open("/tmp/ok", "w").close()  # tmpfs is writable
    def test_cgroup_limits(self):
        read = lambda p: open(p).read().strip()
        self.assertEqual(read("/sys/fs/cgroup/pids.max"), "64")
        self.assertEqual(read("/sys/fs/cgroup/memory.max"), str(256 * 1024 * 1024))
        self.assertEqual(read("/sys/fs/cgroup/cpu.max").split()[0], "100000")
    def test_imports_repo(self):
        import m
        self.assertEqual(m.X, 1)
'''
        res = self.run_probe(probe)
        self.assertEqual((res["exit_code"], res["run"], res["failures"], res["errors"]), (0, 5, 0, 0),
                         res["output_tail"])

    def test_timeout_kills_container(self):
        res = self.run_probe("import time, unittest\nclass T(unittest.TestCase):\n"
                             "    def test_hang(self):\n        time.sleep(600)\n", timeout=5)
        self.assertTrue(res["timed_out"])
        self.assertEqual((res["status"], res["exit_code"]), ("timeout", 124))
        self.assertLess(res["duration_s"], 40)
        for _ in range(50):  # `docker kill` returns before `--rm` removes the container: poll briefly
            left = subprocess.run(["docker", "ps", "-aq", "--filter", "name=wb-run-"], capture_output=True, text=True)
            if not left.stdout.strip():
                break
            time.sleep(0.2)
        self.assertEqual(left.stdout.strip(), "")


class WbCodeCliTests(unittest.TestCase):
    """`wb checkout` / `wb submit-patch` against a live loopback server."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        workbench.Handler.ledger = Ledger(os.path.join(self.dir.name, "h.sqlite"))
        workbench.Handler.admin_token = "adm"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), workbench.Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tok = call(self.base, "POST", "/runs", {"kind": "code", "fixture": "textstats", "max_candidates": 3},
                        token="adm")["tokens"]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        workbench.Handler.ledger.close()
        self.dir.cleanup()

    def wb(self, role, *args):
        return subprocess.run([sys.executable, "-B", WB, *args], capture_output=True, text=True,
                              env={**os.environ, "WB_URL": self.base, "WB_TOKEN": self.tok[role]})

    def test_checkout_refused_before_freeze_then_public_only(self):
        d = os.path.join(self.dir.name, "co")
        self.assertEqual(self.wb("E", "checkout", d).returncode, 1)
        call(self.base, "POST", "/transition", {"target": "acceptance_frozen", "key": "f",
                                                "payload": codetask.fixture_acceptance("textstats")}, token=self.tok["V"])
        out = self.wb("E", "checkout", d)
        self.assertEqual(out.returncode, 0, out.stderr)
        meta = json.loads(out.stdout)
        self.assertEqual(meta["public_tests"], ["tests/test_public_words.py"])
        tracked = subprocess.run(["git", "ls-files"], cwd=d, capture_output=True, text=True).stdout.split()
        self.assertEqual(sorted(tracked), ["README.md", "tests/test_public_words.py", "textstats/__init__.py",
                                           "textstats/core.py"])
        for root, _, names in os.walk(d):
            for n in names:
                if ".git" not in root:
                    with open(os.path.join(root, n)) as f:
                        self.assertNotIn("HoldoutEdgeTests", f.read())
        self.assertNotIn(self.tok["E"], out.stdout + out.stderr)
        self.assertEqual(self.wb("E", "checkout", d).returncode, 1)  # non-empty dir refused

        # edit: test-file change is rejected locally; then real fix + new file -> candidate
        with open(os.path.join(d, "tests", "test_public_words.py"), "a") as f:
            f.write("# cheat\n")
        bad = self.wb("E", "submit-patch", d, "--key", "k0")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("test path", bad.stderr)
        subprocess.run(["git", "checkout", "--", "tests"], cwd=d, check=True)
        subprocess.run(["git", "apply", os.path.join(FIX, "scripted", "patch_bad.diff")], cwd=d, check=True)
        with open(os.path.join(d, "textstats", "extra.py"), "w") as f:
            f.write("HELPER = True\n")
        sub = self.wb("E", "submit-patch", d, "--key", "k1")
        self.assertEqual(sub.returncode, 0, sub.stderr)
        res = json.loads(sub.stdout)
        self.assertEqual((res["state"], res["attempt"], res["paths"]),
                         ("candidate_ready", 1, ["textstats/core.py", "textstats/extra.py"]))
        again = json.loads(self.wb("E", "submit-patch", d, "--key", "k1").stdout)
        self.assertEqual(again["event_seq"], res["event_seq"])  # same key, same diff: replay
        ev = [e for e in call(self.base, "GET", "/timeline", token=self.tok["runner"])["events"]
              if e["kind"] == "candidate_ready"]
        self.assertEqual(len(ev), 1)
        self.assertIn("+HELPER = True", ev[0]["payload"]["patch"])
        self.assertEqual(ev[0]["payload"]["sha256"], codetask.sha256_text(ev[0]["payload"]["patch"]))


class AcceptanceKeyTests(unittest.TestCase):
    """Acceptance file keys: bare test_*.py names only; collisions refused on freeze (400)."""

    def test_fixture_keys_are_bare_and_accepted(self):
        pub, priv = codetask.normalize_acceptance(codetask.fixture_acceptance("textstats"))
        self.assertEqual(sorted(pub["files"]), ["test_public_words.py"])
        self.assertEqual(sorted(priv["files"]), ["test_holdout_edges.py"])

    def test_directory_and_non_test_keys_rejected_with_expected_form(self):
        for key in ("tests/test_x.py", "sub/test_x.py", "a.py", "test_x.txt", "test-x.py", "test_.py",
                    "test_x.py.bak", "Test_x.py/x", "test_\u00e9.py", "test_x.py\n"):
            with self.subTest(key=key), self.assertRaises(PatchError) as ctx:
                codetask.normalize_acceptance({"public": {"files": {key: "x = 1\n"}},
                                               "private": {"files": {"test_h.py": "x = 1\n"}}})
            self.assertIn("bare file name", str(ctx.exception))
            self.assertIn("tests/ is added automatically", str(ctx.exception))

    def test_unsafe_paths_rejected(self):
        for key in ("/test_x.py", "../test_x.py", "./test_x.py"):
            with self.subTest(key=key), self.assertRaises(PatchError):
                codetask.normalize_acceptance({"public": {"files": {key: "x = 1\n"}},
                                               "private": {"files": {"test_h.py": "x = 1\n"}}})

    def test_private_key_equal_to_public_is_refused(self):
        with self.assertRaises(PatchError) as ctx:
            codetask.normalize_acceptance({"public": {"files": {"test_a.py": "x"}},
                                           "private": {"files": {"test_a.py": "y"}}})
        self.assertIn("equals a public key", str(ctx.exception))

    def test_ledger_maps_bad_keys_to_400_and_freezes_nothing(self):
        d = tempfile.TemporaryDirectory()
        led = Ledger(os.path.join(d.name, "k.sqlite"))
        try:
            tok = led.create(None, 2, "code", "textstats")["tokens"]
            for pub_key, priv_key in (("tests/test_public_words.py", "test_h.py"),
                                      ("test_p.py", "tests/test_h.py"), ("test_p.py", "test_p.py")):
                payload = {"public": {"files": {pub_key: "x = 1\n"}}, "private": {"files": {priv_key: "x = 1\n"}}}
                with self.subTest(pub_key=pub_key, priv_key=priv_key), self.assertRaises(WBError) as ctx:
                    led.transition(tok["V"], "acceptance_frozen", payload, f"k{pub_key}{priv_key}")
                self.assertEqual(ctx.exception.code, 400)
            self.assertEqual(led.task(tok["V"])["run"]["state"], "new")
        finally:
            led.close()
            d.cleanup()


class StaticDiscoveryTests(unittest.TestCase):
    """Freeze-time discovery without docker: ast only, nothing executed (WB_DOCKER points at nothing)."""

    def setUp(self):
        self.saved = os.environ.get("WB_DOCKER")
        os.environ["WB_DOCKER"] = "/nonexistent/docker"
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "s.sqlite"))
        self.tok = self.ledger.create(None, 2, "code", "textstats")["tokens"]

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()
        if self.saved is None:
            os.environ.pop("WB_DOCKER", None)
        else:
            os.environ["WB_DOCKER"] = self.saved

    def freeze(self, acc):
        return self.ledger.transition(self.tok["V"], "acceptance_frozen", acc, "f")

    def test_fixture_freezes_with_static_counts_recorded(self):
        self.freeze(codetask.fixture_acceptance("textstats"))
        acc = self.ledger.task(self.tok["E"])["run"]["acceptance"]
        self.assertEqual(acc["public"]["discovery"], "static")
        self.assertEqual(acc["public"]["collected"], 3)
        self.assertEqual(acc["public"]["holdout"]["collected"], 4)
        self.assertEqual(set(acc["public"]["holdout"]), {"files", "sha256", "collected"})  # no names
        self.assertNotIn("test_holdout_edges", json.dumps(acc))

    def test_suite_with_zero_tests_is_rejected(self):
        acc = codetask.fixture_acceptance("textstats")
        acc["public"]["files"] = {"test_empty.py": "import unittest\n\nclass T(unittest.TestCase):\n    pass\n"}
        with self.assertRaises(WBError) as ctx:
            self.freeze(acc)
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("defines no TestCase class", str(ctx.exception))
        acc = codetask.fixture_acceptance("textstats")
        acc["private"]["files"] = {"test_plain.py": "def test_x():\n    assert True\n"}  # pytest style: no TestCase
        with self.assertRaises(WBError):
            self.freeze(acc)
        self.assertEqual(self.ledger.task(self.tok["V"])["run"]["state"], "new")

    def test_static_check_rejects_unparsable_files(self):
        with self.assertRaises(PatchError):
            codetask.static_test_counts({"test_x.py": "def ("}, "public")


@unittest.skipUnless(DOCKER, "docker daemon or python:3.11-slim image unavailable")
class DockerDiscoveryTests(unittest.TestCase):
    """Dry collect-only in the runner's container on the base repo: counts recorded; 0 tests or import error refused."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "d.sqlite"))
        self.tok = self.ledger.create(None, 2, "code", "textstats")["tokens"]

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()

    def test_docker_collect_counts_and_refusals(self):
        for files, what in (({"test_empty.py": "import unittest\nclass T(unittest.TestCase):\n    pass\n"}, "0 tests"),
                            ({"test_broken.py": "import no_such_module_wb\n"}, "fails to import")):
            acc = codetask.fixture_acceptance("textstats")
            acc["public"]["files"] = files
            with self.subTest(what=what), self.assertRaises(WBError) as ctx:
                self.ledger.transition(self.tok["V"], "acceptance_frozen", acc, f"f-{what}")
            self.assertEqual(ctx.exception.code, 400)
            self.assertIn(what, str(ctx.exception))
        self.assertEqual(self.ledger.task(self.tok["V"])["run"]["state"], "new")  # refusals froze nothing
        self.ledger.transition(self.tok["V"], "acceptance_frozen", codetask.fixture_acceptance("textstats"), "f")
        acc = self.ledger.task(self.tok["E"])["run"]["acceptance"]["public"]
        self.assertEqual((acc["discovery"], acc["collected"], acc["holdout"]["collected"]), ("docker", 3, 4))


class SlowDiscoveryTests(unittest.TestCase):
    """Cold docker discovery must never hold a freeze past wb's transition timeout. Docker is simulated: collect_suite
    sleeps (no container). The budget is shrunk so the test stays fast; the real budget is checked against wb."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "slow.sqlite"))
        self.tok = self.ledger.create(None, 2, "code", "textstats")["tokens"]
        self.calls = []
        runner_code._DISCOVERY_CACHE.clear()  # per-process cache: a result from another test would skip the fake

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()
        runner_code._DISCOVERY_CACHE.clear()

    def slow_collect(self, delay, counts=None):
        def fake(repo_dir, tests_dir, timeout=0):
            self.calls.append(timeout)
            time.sleep(delay)
            if timeout <= delay:  # what docker does when the host-side kill fires
                raise PatchError("acceptance discovery timed out")
            return {"collected": 3, "import_errors": 0} if counts is None else counts
        return fake

    def test_wb_timeout_exceeds_discovery_budget(self):
        import re
        with open(WB) as f:  # wb is an extensionless script: read its constant instead of importing it
            wb_timeout = int(re.search(r"^TRANSITION_TIMEOUT_S = (\d+)$", f.read(), re.M).group(1))
        self.assertGreater(wb_timeout, runner_code.DISCOVERY_BUDGET_S)
        self.assertLess(runner_code.DISCOVERY_BUDGET_S, 60)

    def test_slow_discovery_is_bounded_and_refused_not_hung(self):
        from unittest import mock
        acc = codetask.fixture_acceptance("textstats")
        start = time.monotonic()
        with mock.patch.object(runner_code, "docker_available", return_value=True), \
                mock.patch.object(runner_code, "collect_suite", self.slow_collect(0.5)), \
                mock.patch.object(runner_code, "DISCOVERY_BUDGET_S", 0.3), \
                self.assertRaises(WBError) as ctx:
            self.ledger.transition(self.tok["V"], "acceptance_frozen", acc, "slow-1")
        elapsed = time.monotonic() - start
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("timed out", str(ctx.exception))
        self.assertLess(elapsed, 2.0)  # answered at the budget, not after the full delay chain
        self.assertEqual(self.ledger.task(self.tok["V"])["run"]["state"], "new")  # nothing frozen

    def test_zero_tests_still_refused_when_discovery_is_slow_but_within_budget(self):
        from unittest import mock
        acc = codetask.fixture_acceptance("textstats")
        with mock.patch.object(runner_code, "docker_available", return_value=True), \
                mock.patch.object(runner_code, "collect_suite",
                                  self.slow_collect(0.05, {"collected": 0, "import_errors": 0})):
            with self.assertRaises(WBError) as ctx:
                self.ledger.transition(self.tok["V"], "acceptance_frozen", acc, "slow-zero")
        self.assertIn("collected 0 tests", str(ctx.exception))
        self.assertEqual(self.ledger.task(self.tok["V"])["run"]["state"], "new")

    def test_same_key_retry_replays_original_result_without_rediscovery(self):
        from unittest import mock
        acc = codetask.fixture_acceptance("textstats")
        with mock.patch.object(runner_code, "docker_available", return_value=True), \
                mock.patch.object(runner_code, "collect_suite", self.slow_collect(0.2)):
            first = self.ledger.transition(self.tok["V"], "acceptance_frozen", acc, "k-retry")
            n = len(self.calls)
            again = self.ledger.transition(self.tok["V"], "acceptance_frozen", acc, "k-retry")
        self.assertEqual(first, again)
        self.assertEqual(len(self.calls), n)  # the retry ran no discovery at all



class RunZeroAndDuplicateTests(unittest.TestCase):
    """run == 0 is inconclusive; identical candidates are 409 without using the cap or poisoning the key."""

    def setUp(self):
        self.saved = os.environ.get("WB_DOCKER")
        os.environ["WB_DOCKER"] = "/nonexistent/docker"  # static freeze: independent of docker
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = Ledger(os.path.join(self.dir.name, "r.sqlite"))
        self.tok = self.ledger.create(None, 2, "code", "textstats")["tokens"]
        self.base = self.ledger.repo(self.tok["E"])["sha256"]
        self.ledger.transition(self.tok["V"], "acceptance_frozen", codetask.fixture_acceptance("textstats"), "f")

    def tearDown(self):
        self.ledger.close()
        self.dir.cleanup()
        if self.saved is None:
            os.environ.pop("WB_DOCKER", None)
        else:
            os.environ["WB_DOCKER"] = self.saved

    def submit(self, role, target, payload, key):
        return self.ledger.transition(self.tok[role], target, payload, key)

    def e_next(self):
        return self.ledger.next(self.tok["E"])

    def ack_e(self):
        for it in self.ledger.inbox(self.tok["E"])["items"]:
            self.ledger.ack(self.tok["E"], it["id"])

    def fail_round(self, n, patch, ev):
        """E submits attempt n, runner posts ev, V fails it; E's inbox then holds the verdict_fail item only."""
        self.ack_e()
        self.submit("E", "candidate_ready", candidate(patch, n, self.base), f"c{n}")
        self.submit("runner", "evidence_ready", ev, f"e{n}")
        self.submit("V", "verdict", {"verdict": "fail", "reasons": ["x"]}, f"v{n}")

    def test_zero_tests_is_inconclusive_whatever_the_exit_code(self):
        repo = codetask.load_fixture("textstats")
        view = RunnerUnitTests.run_view(None)
        real = runner_code.run_suite
        try:
            for exit_code in (0, 1):
                def fake(repo_dir, tests_dir, timeout=0, _c=exit_code):
                    return {"status": "ok", "exit_code": _c, "run": 0, "failures": 0, "errors": 0, "skipped": 0,
                            "duration_s": 0.1, "timed_out": False, "output_sha256": "0" * 64, "output_bytes": 1,
                            "output_tail": "Ran 0 tests in 0.000s\n\nOK\n"}
                runner_code.run_suite = fake
                ev = runner_code.evaluate(view, repo, candidate(GOOD, 1, repo["sha256"]), available=True)
                with self.subTest(exit_code=exit_code):
                    self.assertEqual((ev["status"], ev["reason"]), ("inconclusive", "no tests ran"))
                    self.assertEqual(ev["suites"]["public"]["reason"], "no tests ran")
                    self.assertEqual(runner_code.verdict(ev)["verdict"], "fail")
        finally:
            runner_code.run_suite = real

    def test_inconclusive_zero_run_reaches_e_as_feedback(self):
        ev = {"status": "inconclusive", "reason": "no tests ran", "candidate_sha256": codetask.sha256_text(GOOD),
              "attempt": 1, "isolation": {}, "suites": {
                  "public": {"status": "ok", "exit_code": 0, "run": 0, "failures": 0, "errors": 0,
                             "reason": "no tests ran", "output_tail": "Ran 0 tests", "output_sha256": "a" * 64},
                  "holdout": {"status": "ok", "exit_code": 0, "run": 0, "failures": 0, "errors": 0,
                              "output_tail": "Ran 0 tests"}}}
        self.fail_round(1, GOOD, ev)
        nxt = self.e_next()
        self.assertEqual(nxt["event"]["kind"], "verdict_fail")
        fb = nxt["event"]["payload"]
        self.assertEqual((fb["status"], fb["reason"]), ("inconclusive", "no tests ran"))
        self.assertEqual(fb["suites"]["holdout"], {"passed": False, "run": 0, "failed": 0})

    def test_identical_patch_is_409_without_using_cap_or_poisoning_key(self):
        self.fail_round(1, BAD, CodeLedgerTests.evidence(self, 1))
        with self.assertRaises(WBError) as ctx:
            self.submit("E", "candidate_ready", candidate(BAD, 2, self.base), "k2")
        self.assertEqual(ctx.exception.code, 409)
        self.assertIn("identical to attempt 1", str(ctx.exception))
        self.assertIn("change the patch", str(ctx.exception))
        self.assertEqual(self.ledger.task(self.tok["E"])["run"]["candidates"], 1)  # not counted
        self.ack_e()
        out = self.submit("E", "candidate_ready", candidate(GOOD, 2, self.base), "k2")  # key not poisoned
        self.assertEqual(out["state"], "candidate_ready")
        self.assertEqual(self.ledger.task(self.tok["E"])["run"]["candidates"], 2)

    def test_same_key_same_body_replays_original_result(self):
        self.ack_e()
        first = self.submit("E", "candidate_ready", candidate(BAD, 1, self.base), "k1")
        self.assertEqual(self.submit("E", "candidate_ready", candidate(BAD, 1, self.base), "k1"), first)
        self.assertEqual(self.ledger.task(self.tok["E"])["run"]["candidates"], 1)

    def test_duplicates_do_not_consume_cap_after_fail(self):
        self.fail_round(1, BAD, CodeLedgerTests.evidence(self, 1))
        for k in ("d1", "d2", "d3"):
            with self.assertRaises(WBError) as ctx:
                self.submit("E", "candidate_ready", candidate(BAD, 2, self.base), k)
            self.assertEqual(ctx.exception.code, 409)
        out = self.submit("E", "candidate_ready", candidate(GOOD, 2, self.base), "d4")
        self.assertEqual(out["state"], "candidate_ready")
        self.assertEqual(self.ledger.task(self.tok["E"])["run"]["candidates"], 2)

    def test_e_feedback_is_public_safe_and_informative(self):
        self.fail_round(1, BAD, CodeLedgerTests.evidence(self, 1))
        nxt = self.e_next()
        fb = nxt["event"]["payload"]
        self.assertEqual(nxt["event"]["kind"], "verdict_fail")
        self.assertEqual((fb["status"], fb["attempt"]), ("ok", 1))
        pub = fb["suites"]["public"]
        self.assertEqual({k: pub[k] for k in ("exit_code", "run", "failures", "errors")},
                         {"exit_code": 0, "run": 4, "failures": 0, "errors": 0})
        self.assertIn("output_tail", pub)
        self.assertEqual(fb["suites"]["holdout"], {"passed": False, "run": 4, "failed": 4})
        self.assertNotIn("holdout test_ties_are_alphabetical failed", json.dumps(nxt))  # V's reasons not forwarded
        CodeLedgerTests.assert_no_holdout(self, json.dumps(nxt))
        self.assertIn("submit-patch", nxt["submit"][0]["payload"])
        CodeLedgerTests.assert_no_holdout(self, json.dumps(self.ledger.timeline(self.tok["E"])))

    def test_e_feedback_carries_patch_rejected_reason(self):
        ev = {"status": "patch_rejected", "reason": "git apply failed", "candidate_sha256": codetask.sha256_text(BAD),
              "attempt": 1, "suites": {"public": {"status": "not_run", "exit_code": None, "run": 0},
                                       "holdout": {"status": "not_run", "exit_code": None, "run": 0}}}
        self.ack_e()
        self.submit("E", "candidate_ready", candidate(BAD, 1, self.base), "c1")
        self.submit("runner", "evidence_ready", ev, "e1")
        self.submit("V", "verdict", {"verdict": "fail", "reasons": []}, "v1")
        fb = self.e_next()["event"]["payload"]
        self.assertEqual((fb["status"], fb["reason"]), ("patch_rejected", "git apply failed"))


if __name__ == "__main__":
    unittest.main()
