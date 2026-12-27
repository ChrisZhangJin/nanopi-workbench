#!/usr/bin/env python3
"""Check that a set of tests catches known-bad versions of a source tree.

    python3 -B workbench/mutation_check.py --manifest FILE [--jobs N]

The full contract is the docstring of tests/test_r18_mutation_public.py.
"""
import argparse
import concurrent.futures
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

FORMAT = "wb-mutations/1"
EXCLUDED = (".git", "__pycache__")
PREFIX = "wb-mutation-"
# Upper bound on real concurrency, so that a huge --jobs cannot exhaust a small pid limit.
MAX_WORKERS = 16

# Runs inside the copy. argv: spec file, result file.
RUNNER = r'''
import importlib, importlib.util, json, os, sys, unittest

if sys.path and sys.path[0] == "":
    del sys.path[0]
spec_path, result_path = sys.argv[1], sys.argv[2]
del sys.argv[1:]
with open(spec_path, encoding="utf-8") as f:
    spec = json.load(f)
main_pid = os.getpid()
tests_dir, modules = spec["tests_dir"], spec["modules"]


class Finder:
    """Listed test modules always come from the copy's tests/, whatever else is on the path."""

    @staticmethod
    def find_spec(name, path=None, target=None):
        if name in modules:
            return importlib.util.spec_from_file_location(name, os.path.join(tests_dir, name + ".py"))
        return None


sys.meta_path.insert(0, Finder)


class Broken(unittest.TestCase):
    def __init__(self, ident, reason):
        super().__init__("runTest")
        self.ident, self.reason = ident, reason

    def id(self):
        return self.ident

    def runTest(self):
        self.fail(self.reason)


class Result(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.failed, self.passed, self.bad = {}, {}, False

    def record(self, test):
        self.bad = True
        self.failed[test.id()] = None

    def addSuccess(self, test):
        self.passed[test.id()] = None

    def addFailure(self, test, err):
        self.record(test)
        super().addFailure(test, err)

    def addError(self, test, err):
        self.record(test)
        super().addError(test, err)

    def addUnexpectedSuccess(self, test):
        self.record(test)
        super().addUnexpectedSuccess(test)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.record(test)
        super().addSubTest(test, subtest, err)


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def load(name):
    try:
        if name not in modules:
            return unittest.TestSuite()
        module = importlib.import_module(name)
        return unittest.defaultTestLoader.loadTestsFromModule(module)
    except unittest.SkipTest as exc:
        reason = str(exc)

        class ModuleSkipped(unittest.TestCase):
            def id(self):
                return name

            def runTest(self):
                self.skipTest(reason)

        return unittest.TestSuite([ModuleSkipped("runTest")])
    except BaseException as exc:
        return unittest.TestSuite([Broken("import:" + name, "%s: %s" % (type(exc).__name__, exc))])


related = spec["related"]
if related is None:
    suite = unittest.TestSuite([load(name) for name in modules])
else:
    loaded, cases = {}, {}
    for ident in related:
        name = ident.partition(".")[0]
        if name not in loaded:
            loaded[name] = list(flatten(load(name)))
            for case in loaded[name]:
                cases.setdefault(case.id(), []).append(case)
    suite = unittest.TestSuite()
    for ident in related:
        name = ident.partition(".")[0]
        if ident in cases:
            suite.addTests(cases[ident])
            continue
        # a case class imported from elsewhere keeps its own module name: search the other test modules
        found = [c for other in modules for c in flatten(load(other)) if c.id() == ident]
        if found:
            suite.addTests(found[:1])
        else:
            broken = [c for c in loaded[name] if c.id() == "import:" + name]
            suite.addTests(broken or [Broken(ident, "no such test")])

result = Result()
result.failfast = related is not None
suite.run(result)
if os.getpid() != main_pid:
    os._exit(0)
data = {"ran": result.testsRun, "ok": not result.bad, "failed": list(result.failed),
        "passed": [i for i in result.passed if i not in result.failed]}
with open(result_path + ".part", "w", encoding="utf-8") as f:
    json.dump(data, f)
os.replace(result_path + ".part", result_path)
'''


class Refused(Exception):
    """Exit code 2: the reason goes to stderr and nothing to stdout."""


class Interrupted(BaseException):
    pass


class State:
    signum = None
    raise_on_signal = True
    # set on a signal or a fatal error: stop all runs. A plain flag, because a handler must not take locks.
    abort = False


def on_signal(signum, _frame):
    State.signum = signum
    State.abort = True
    if State.raise_on_signal:
        State.raise_on_signal = False
        raise Interrupted()


def check_abort():
    if State.abort:
        raise Interrupted()


# ---------------------------------------------------------------- validation

def require(condition, reason):
    if not condition:
        raise Refused(reason)


def exact_keys(value, keys, where):
    require(isinstance(value, dict), f"{where} must be an object")
    missing, extra = sorted(set(keys) - set(value)), sorted(set(value) - set(keys))
    require(not missing and not extra, f"{where}: missing keys {missing}, unknown keys {extra}")


def string(value, where):
    require(isinstance(value, str), f"{where} must be a string")
    return value


def path_string(value, where):
    string(value, where)
    require(value != "" and "\0" not in value, f"{where} is not a valid path")
    return value


def items(value, where, nonempty=True):
    require(isinstance(value, list), f"{where} must be a list")
    require(value or not nonempty, f"{where} must not be empty")
    return value


def inside(path, root):
    return path == root or path.startswith(os.path.join(root, ""))


def excluded(rel):
    return any(part in EXCLUDED for part in rel.split(os.sep))


def unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        require(key not in out, f"duplicate key {key!r}")
        out[key] = value
    return out


def reject_constant(name):
    raise Refused(f"{name} is not valid JSON")


def apply_edits(source, edits, where):
    """{path relative to source: new bytes}; edits see the result of earlier ones."""
    files = {}
    for number, edit in enumerate(items(edits, f"{where}.edits")):
        at = f"{where}.edits[{number}]"
        exact_keys(edit, ("path", "find", "replace"), at)
        path = path_string(edit["path"], f"{at}.path")
        find = string(edit["find"], f"{at}.find").encode("utf-8")
        replace = string(edit["replace"], f"{at}.replace").encode("utf-8")
        require(not os.path.isabs(path), f"{at}.path must be relative: {path}")
        real = os.path.realpath(os.path.join(source, path))
        require(inside(real, source), f"{at}.path leaves the source: {path}")
        # "file.py/" or "file.py/." must not silently become "file.py"
        require(os.path.isfile(os.path.join(source, path)) and os.path.isfile(real), f"{at}.path is not a file: {path}")
        rel = os.path.relpath(real, source)
        require(not excluded(rel), f"{at}.path is not part of the copy: {path}")
        if rel not in files:
            with open(real, "rb") as f:
                files[rel] = f.read()
        data = files[rel]
        first = data.find(find)
        require(first >= 0, f"{at}: find text does not occur in {path}")
        require(data.find(find, first + 1) < 0, f"{at}: find text occurs more than once in {path}")
        files[rel] = data[:first] + replace + data[first + len(find):]
    return files


def load_manifest(manifest_path):
    with open(manifest_path, "rb") as f:
        raw = f.read()
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    exact_keys(data, ("format", "source", "tests", "pythonpath", "timeout_s", "variants"), "manifest")
    require(data["format"] == FORMAT, f"format must be {FORMAT!r}")
    base = os.path.join(os.getcwd(), os.path.dirname(manifest_path))

    source = os.path.realpath(os.path.join(base, path_string(data["source"], "source")))
    require(os.path.isdir(source), f"source is not a directory: {source}")
    own_tests = os.path.join(source, "tests")
    require(os.path.isdir(own_tests) or not os.path.isfile(own_tests), "source has a file named tests")

    tests = {}
    for entry in items(data["tests"], "tests"):
        directory = os.path.join(base, path_string(entry, "tests[]"))
        require(os.path.isdir(directory), f"tests entry is not a directory: {entry}")
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if name.startswith("test_") and name.endswith(".py") and os.path.isfile(path):
                require(name not in tests, f"duplicate test file name: {name}")
                with open(path, "rb") as f:
                    tests[name] = f.read()

    pythonpath = []
    for entry in items(data["pythonpath"], "pythonpath", nonempty=False):
        path_string(entry, "pythonpath[]")
        require(not os.path.isabs(entry), f"pythonpath must be relative: {entry}")
        real = os.path.realpath(os.path.join(source, entry))
        require(inside(real, source), f"pythonpath leaves the source: {entry}")
        rel = os.path.relpath(real, source)
        require(os.pathsep not in rel and not excluded(rel), f"unusable pythonpath entry: {entry}")
        pythonpath.append(rel)

    timeout = data["timeout_s"]
    require(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0,
            "timeout_s must be a positive finite number")

    variants, names = [], set()
    for number, variant in enumerate(items(data["variants"], "variants")):
        where = f"variants[{number}]"
        exact_keys(variant, ("name", "edits", "related"), where)
        name = string(variant["name"], f"{where}.name")
        require(name not in names, f"duplicate variant name: {name!r}")
        names.add(name)
        related = [string(i, f"{where}.related[]") for i in items(variant["related"], f"{where}.related", False)]
        variants.append({"name": name, "related": related, "files": apply_edits(source, variant["edits"], where)})

    return {"source": source, "tests": tests, "pythonpath": pythonpath, "timeout": float(timeout),
            "variants": variants}


# ---------------------------------------------------------------- copies

def copy_file(src, dst):
    shutil.copyfile(src, dst)
    os.chmod(dst, (os.stat(src).st_mode & 0o777) | 0o600)


def copy_tree(src, dst, source, copy_root, temp_base, seen):
    os.mkdir(dst)
    with os.scandir(src) as scan:
        entries = list(scan)
    for entry in entries:
        check_abort()
        if entry.name in EXCLUDED or (src == temp_base and entry.name.startswith(PREFIX)):
            continue
        target = os.path.join(dst, entry.name)
        if entry.is_symlink():
            real = os.path.realpath(entry.path)
            if inside(real, source):
                # keep it a link, but pointing into the copy
                rel = os.path.relpath(real, source)
                if not excluded(rel):
                    os.symlink(os.path.relpath(os.path.join(copy_root, rel), dst), target)
            elif os.path.isdir(real):
                # outside the source: copy the content, so tests cannot write through the link
                if not inside(source, real) and real not in seen:
                    copy_tree(real, target, source, copy_root, temp_base, seen | {real})
            elif os.path.isfile(real):
                copy_file(real, target)
        elif entry.is_dir():
            copy_tree(entry.path, target, source, copy_root, temp_base, seen)
        elif entry.is_file():
            copy_file(entry.path, target)


def make_copy(manifest, files, root, temp_base):
    source = manifest["source"]
    copy_tree(source, root, source, root, temp_base, frozenset())
    for rel, data in files.items():
        with open(os.path.join(root, rel), "wb") as f:
            f.write(data)
    tests = os.path.join(root, "tests")
    if os.path.islink(tests) and not os.path.isdir(tests):
        os.unlink(tests)
    os.makedirs(tests, exist_ok=True)
    for name, data in manifest["tests"].items():
        path = os.path.join(tests, name)
        if os.path.lexists(path):
            os.unlink(path)
        with open(path, "wb") as f:
            f.write(data)


def remove_tree(path):
    for _attempt in range(5):
        for directory, _dirs, _files in os.walk(path):
            try:
                os.chmod(directory, 0o700)  # tests may have removed write permission
            except OSError:
                pass
        shutil.rmtree(path, ignore_errors=True)  # files may vanish underneath
        if not os.path.lexists(path):
            return
        time.sleep(0.05)
    print(f"mutation_check: could not remove {path}", file=sys.stderr)


# ---------------------------------------------------------------- running

def group_running(pgid):
    """Whether any member of the group is still not dead (zombies do not count)."""
    try:
        names = os.listdir("/proc")
    except OSError:
        return False
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as f:
                fields = f.read().rpartition(b")")[2].split()
        except OSError:
            continue
        if int(fields[2]) == pgid and fields[0] not in (b"Z", b"X"):
            return True
    return False


def spawn(command, **options):
    for attempt in range(20):
        check_abort()
        try:
            return subprocess.Popen(command, **options)
        except BlockingIOError:  # pid limit: give other runs a moment to finish
            if attempt == 19:
                raise
            time.sleep(0.1)


def supervise(proc, deadline):
    """Wait for the direct child only, then kill its group. True if it timed out."""
    try:
        delay = 0.001
        while True:
            check_abort()
            # WNOWAIT leaves the child unreaped, so its group id cannot be reused before killpg
            done = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if time.monotonic() >= deadline:
                return True
            if done is not None:
                return False
            time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(delay * 2, 0.02)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.kill()
        proc.wait()
        # SIGKILL is asynchronous: give the rest of the group a bounded time to die
        limit = time.monotonic() + 2
        while group_running(proc.pid) and time.monotonic() < limit:
            time.sleep(0.005)


def read_result(path):
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read())
        if (type(data["ran"]) is int and type(data["ok"]) is bool
                and all(isinstance(data[k], list) and all(isinstance(i, str) for i in data[k])
                        for k in ("failed", "passed"))
                and data["ok"] == (not data["failed"])):
            return data
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def run_tests(manifest, files, related):
    """One run in a fresh copy. None means timeout; otherwise the runner's result."""
    check_abort()
    temp_base = os.path.realpath(tempfile.gettempdir())
    private = tempfile.mkdtemp(prefix=PREFIX, dir=temp_base)
    try:
        root = os.path.join(private, "copy")
        make_copy(manifest, files, root, temp_base)
        child_tmp = os.path.join(private, "tmp")
        os.mkdir(child_tmp)
        tests = os.path.join(root, "tests")
        spec_path, result_path = os.path.join(private, "spec.json"), os.path.join(private, "result.json")
        modules = sorted(n[:-3] for n in manifest["tests"] if n[:-3].isidentifier())
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump({"tests_dir": tests, "modules": modules, "related": related}, f)
        search = [os.path.normpath(os.path.join(root, p)) for p in manifest["pythonpath"]] + [tests]
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(search), "PYTHONDONTWRITEBYTECODE": "1",
               "TMPDIR": child_tmp}
        proc = spawn([sys.executable, "-B", "-c", RUNNER, spec_path, result_path], cwd=root, env=env,
                     start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
        if supervise(proc, time.monotonic() + manifest["timeout"]):
            return None
        result = read_result(result_path)
        if result is None:
            reason = f"<test process ended without a result: exit status {proc.returncode}>"
            result = {"ran": 0, "ok": False, "failed": [reason], "passed": []}
        return result
    finally:
        remove_tree(private)


def run_variant(manifest, variant):
    started = time.monotonic()
    stages = [("related", variant["related"])] if variant["related"] else []
    stages.append(("full", None))
    for stage, related in stages:
        outcome = run_tests(manifest, variant["files"], related)
        if outcome is None:
            result, by = "timeout", []
        elif not outcome["ok"]:
            result, by = "caught", outcome["failed"]
        else:
            result, by = "survived", []
            continue
        break
    return {"name": variant["name"], "result": result, "stage": stage, "by": by,
            "seconds": round(time.monotonic() - started, 3)}


def check_reference(manifest):
    outcome = run_tests(manifest, {}, None)
    require(outcome is not None, "reference run timed out")
    require(outcome["ok"], "reference run failed: " + ", ".join(outcome["failed"][:20]))
    require(outcome["ran"] > 0, "reference run ran no tests")
    passed = set(outcome["passed"])
    missing = sorted({i for v in manifest["variants"] for i in v["related"]} - passed)
    require(not missing, "related ids that do not exist or did not pass in the reference: " + ", ".join(missing[:20]))
    return outcome["ran"]


def collect(futures):
    """Results in submission order. Polls, so that the main thread handles signals promptly."""
    pending = set(futures)
    while pending:
        done, pending = concurrent.futures.wait(pending, timeout=0.05,
                                                return_when=concurrent.futures.FIRST_COMPLETED)
        check_abort()
        for future in done:
            future.result()  # raise the first fatal error at once
    return [future.result() for future in futures]


def execute(manifest, jobs):
    workers = min(jobs, len(manifest["variants"]), MAX_WORKERS)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    try:
        reference = collect([pool.submit(check_reference, manifest)])[0]
        results = collect([pool.submit(run_variant, manifest, v) for v in manifest["variants"]])
    except BaseException:
        State.abort = True  # running workers kill their groups and remove their copies
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return reference, results


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def main():
    started = time.monotonic()
    try:
        signal.signal(signal.SIGINT, on_signal)
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)  # an inherited SIG_IGN would break waiting
        parser = argparse.ArgumentParser(prog="mutation_check.py", add_help=False, allow_abbrev=False)
        parser.add_argument("--manifest", required=True)
        parser.add_argument("--jobs", type=positive_int, default=min(4, os.cpu_count() or 1))
        args = parser.parse_args()
        try:
            manifest = load_manifest(args.manifest)
        except Refused:
            raise
        except Exception as exc:
            raise Refused(f"cannot use manifest: {type(exc).__name__}: {exc}") from None
        # from here on a signal only sets a flag, which every run polls: nothing is torn down halfway
        State.raise_on_signal = False
        check_abort()
        reference, results = execute(manifest, args.jobs)
        check_abort()
        ok = all(r["result"] == "caught" for r in results)
        report = {"ok": ok, "jobs": args.jobs, "seconds": round(time.monotonic() - started, 3),
                  "reference": {"tests": reference}, "variants": results}
        # no children or copies are left: a signal may now simply end the process
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        check_abort()
        print(json.dumps(report), flush=True)
        return 0 if ok else 1
    except Interrupted:
        return 128 + (State.signum or signal.SIGTERM)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Refused) else f"{type(exc).__name__}: {exc}"
        reason = f"mutation_check: {reason}".encode("utf-8", "backslashreplace").decode("utf-8")
        print(reason, file=sys.stderr)
        return 128 + State.signum if State.signum else 2


if __name__ == "__main__":
    sys.exit(main())
