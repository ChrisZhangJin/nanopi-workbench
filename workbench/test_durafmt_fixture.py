"""Second code fixture (fixtures/durafmt): it loads, its scripted patches are valid and apply to the base, and the
patches have the intended effect (bad: public pass / holdout fail, good: both pass). The repo files are our own
trusted fixture data, so the suites run here in a plain subprocess in a temp dir (fast, no docker). Also checks that
worker.py's per-fixture workflow plan text has no holdout names and that textstats is unchanged. Stdlib only."""
import os, re, subprocess, sys, tempfile, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import codetask, worker
import demo_code

NAME = "durafmt"
FIX = os.path.join(HERE, "fixtures", NAME)


def read(*parts):
    with open(os.path.join(FIX, *parts)) as f:
        return f.read()


def run_suite(patch, suite):
    """Apply patch (or None) to a temp copy of the base, put one suite's tests in tests/, run unittest discover."""
    spec = codetask.load_fixture(NAME)
    with tempfile.TemporaryDirectory() as d:
        codetask.materialize(spec["files"], d)
        if patch:
            codetask.apply_patch(d, patch)
        codetask.materialize(codetask.fixture_acceptance(NAME)[suite]["files"], os.path.join(d, "tests"))
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PYTHONPATH"] = d
        p = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-t", "tests"],
                           cwd=d, env=env, capture_output=True, text=True, timeout=60)
        return p.returncode


class DurafmtFixtureTests(unittest.TestCase):
    def test_fixture_loads(self):
        spec = codetask.load_fixture(NAME)
        self.assertEqual(spec["allowed_paths"], ["durafmt/"])
        self.assertIn("unittest discover", spec["test_cmd"])
        self.assertEqual(sorted(spec["files"]), ["README.md", "durafmt/__init__.py", "durafmt/core.py"])
        pub, priv = codetask.normalize_acceptance(codetask.fixture_acceptance(NAME))
        self.assertEqual(sorted(pub["files"]), ["test_public_basics.py"])
        self.assertEqual(sorted(priv["files"]), ["test_holdout_limits.py"])

    def test_patches_validate_and_apply(self):
        base = codetask.load_fixture(NAME)["files"]
        for name in ("patch_bad.diff", "patch_good.diff"):
            patch = read("scripted", name)
            self.assertEqual(codetask.validate_patch(patch, ["durafmt/"]), ["durafmt/core.py"])
            codetask.check_patch_applies(base, patch)

    def test_base_fails_public_bad_passes_public_only_good_passes_both(self):
        bad, good = read("scripted", "patch_bad.diff"), read("scripted", "patch_good.diff")
        self.assertNotEqual(run_suite(None, "public"), 0)
        self.assertEqual(run_suite(bad, "public"), 0)
        self.assertNotEqual(run_suite(bad, "private"), 0)
        self.assertEqual(run_suite(good, "public"), 0)
        self.assertEqual(run_suite(good, "private"), 0)

    def test_static_discovery_counts(self):
        pub, priv = codetask.normalize_acceptance(codetask.fixture_acceptance(NAME))
        self.assertEqual(codetask.static_test_counts(pub["files"], "public"), 3)
        self.assertEqual(codetask.static_test_counts(priv["files"], "holdout"), 4)

    def test_holdout_needles_do_not_overlap_public_and_plan_text_is_clean(self):
        needles = demo_code.secrets_of_holdout(NAME)
        self.assertTrue(needles)
        public = "\n".join(codetask.fixture_acceptance(NAME)["public"]["files"].values())
        cfg = worker.wf_cfg(NAME)
        text = cfg["strategy"] + cfg["criteria"] + "".join(v for p in cfg["plans"] for v in p.values())
        self.assertEqual([n for n in needles if n in public], [])
        self.assertEqual([n for n in needles if n in text], [])
        # default stays textstats, and its plans are untouched
        self.assertEqual(demo_code.secrets_of_holdout(), demo_code.secrets_of_holdout("textstats"))
        self.assertEqual(sorted(worker.WF), ["durafmt", "textstats"])
        self.assertEqual(len(worker.WF["textstats"]["plans"]), 2)


class TaskMarkdownLineGuard(unittest.TestCase):
    """Guard for the dashboard's line-by-line task renderer: renderTask() renders each physical line of TASK.md on
    its own, so a **bold** or `code` span that wraps across a line break shows dangling markers on both lines."""

    def test_task_md_markers_balanced_on_every_physical_line(self):
        for name in ("durafmt", "textstats"):
            with open(os.path.join(HERE, "fixtures", name, "TASK.md"), encoding="utf-8") as f:
                lines = f.read().splitlines()
            for n, line in enumerate(lines, 1):
                with self.subTest(fixture=name, line=n):
                    self.assertEqual(line.count("`") % 2, 0, f"{name}/TASK.md:{n}: odd number of backticks: {line!r}")
                    outside = re.sub(r"`[^`]*`", "", line)  # ** inside a code span is literal text
                    self.assertEqual(outside.count("**") % 2, 0,
                                     f"{name}/TASK.md:{n}: unbalanced ** outside code spans: {line!r}")


if __name__ == "__main__":
    unittest.main()
