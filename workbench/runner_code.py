#!/usr/bin/env python3
"""Trusted runner for code runs: apply the candidate patch to a temp copy of the base snapshot and run the public
and holdout unittest suites inside a locked-down docker container. Candidate code never runs on the host.

Used by worker.py (role runner) for runs with kind "code". It reads only through `wb` data (run view, /repo,
timeline) handed in by the worker. If docker (or the local image) is unavailable, evidence is posted with
status "inconclusive" and nothing is executed.

After the suites the repository's own tests run once on the base and once on the candidate (evidence key full_tests,
see fulltests.py). That comparison is information only: it changes neither the status nor the verdict.
"""
import base64, hashlib, hmac, json, os, re, shutil, subprocess, tempfile, time, uuid, zlib
import codetask

RUNNER_VERSION = "runner_code/1"
DISCOVER_CMD = ["python", "-m", "unittest", "discover", "-s", "/work/tests", "-t", "/work/tests", "-v"]
IMAGE = os.environ.get("WB_RUNNER_IMAGE", "python:3.11-slim")
TIMEOUT_S = 60
# Total wall-clock for one freeze's discovery (all suites, cold docker included). Suites that succeed are kept, so
# a retry after a timeout only collects the rest.
DISCOVERY_BUDGET_S = 45
# Total wall-clock for removing the container after one run_container timeout. DISCOVERY_BUDGET_S + this must stay
# below wb's POST /transition timeout (wb.TRANSITION_TIMEOUT_S = 90), so a freeze answers before the client gives up.
CLEANUP_BUDGET_S = 20
CLEANUP_PAUSE_S = 0.2  # between two `docker rm -f` attempts
TAIL_BYTES = 2000
OUTPUT_CAP = 1024 * 1024  # bytes of container output kept for hashing
EVIDENCE_CAP = 64 * 1024  # len(json.dumps(evidence)) the server accepts
PROBE_CAP = 32 * 1024 * 1024  # one unpacked record of the full-test probe
LIMITS = {"cpus": "4", "memory": "256m", "pids": "64"}
# per-process, keyed by the inputs: one collected count per suite (docker), or the whole discover() record (static)
_DISCOVERY_CACHE = {}


class DiscoveryTimeout(codetask.PatchError):
    """A collect container hit its host-side timeout."""


def docker_bin():
    return os.environ.get("WB_DOCKER", "docker")


def settings(runner=None):
    """Effective settings of one run: the defaults, overridden by the fixture's validated runner settings (which
    come from the admin-owned fixture.json through the run's snapshot, never from an agent payload)."""
    cfg = codetask.runner_config(runner)
    return {"image": cfg.get("image", IMAGE), "python_path": cfg.get("python_path", ["."]),
            "timeout_s": cfg.get("timeout_s", TIMEOUT_S),
            "memory": f"{cfg['memory_mb']}m" if "memory_mb" in cfg else LIMITS["memory"],
            "tmpfs_mb": cfg.get("tmpfs_mb", codetask.RUNNER_LIMITS["tmpfs_mb"][0])}


def _available(runner):
    """docker_available for one run; the image is named only when the fixture selects one."""
    return docker_available(runner["image"]) if runner and "image" in runner else docker_available()


def docker_available(image=None):
    """True only if the daemon answers and the image is already local (never pulls)."""
    try:
        for args in (["info", "--format", "{{.ServerVersion}}"],
                     ["image", "inspect", "--format", "{{.Id}}", image or IMAGE]):
            if subprocess.run([docker_bin(), *args], capture_output=True, timeout=20).returncode != 0:
                return False
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


# collect only: load the suite and count tests (import failures are counted apart); no test method runs
COLLECT_CODE = (
    "import json, sys, unittest\n"
    "def _walk(s):\n"
    "    for t in s:\n"
    "        yield from (_walk(t) if isinstance(t, unittest.TestSuite) else [t])\n"
    "loader = unittest.defaultTestLoader\n"
    "tests = list(_walk(loader.loadTestsFromNames(sys.argv[1:]) if sys.argv[1:]\n"
    "                   else loader.discover('/work/tests', top_level_dir='/work/tests')))\n"
    "bad = sum(type(t).__name__ == '_FailedTest' for t in tests)\n"
    "print('WB_COLLECT ' + json.dumps({'collected': len(tests) - bad, 'import_errors': bad}))\n"
)


def docker_argv(name, repo_dir, tests_dir, command=None, runner=None):
    """The exact container command for one suite. Network none, read-only rootfs and mounts, nobody user,
    no capabilities, no new privileges, cpu/memory/pids caps, a small noexec tmpfs, never pulls. --init: PID 1 is
    docker's init, which reaps orphaned processes."""
    cfg = settings(runner)
    python_path = ":".join("/work/repo" if d == "." else f"/work/repo/{d}" for d in cfg["python_path"])
    return [docker_bin(), "run", "--rm", "--init", "--name", name, "--pull", "never",
            "--network", "none", "--read-only", "--tmpfs", f"/tmp:rw,noexec,nosuid,size={cfg['tmpfs_mb']}m",
            "--user", "65534:65534", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--cpus", LIMITS["cpus"], "--memory", cfg["memory"], "--memory-swap", cfg["memory"],
            "--pids-limit", LIMITS["pids"], "--ulimit", "nofile=256:256",
            "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", f"PYTHONPATH={python_path}", "-e", "HOME=/tmp",
            "-v", f"{repo_dir}:/work/repo:ro", "-v", f"{tests_dir}:/work/tests:ro", "-w", "/work/repo",
            cfg["image"], *(command or DISCOVER_CMD)]


_RAN = re.compile(r"^Ran (\d+) tests? in ", re.M)
_RESULT = re.compile(r"^(OK|FAILED)(?: \(([^)]*)\))?\s*$", re.M)


def parse_unittest(output):
    """Counts from the unittest summary ('Ran N tests', 'OK'/'FAILED (failures=a, errors=b, skipped=c)')."""
    ran = _RAN.findall(output)
    counts = {"run": int(ran[-1]) if ran else 0, "failures": 0, "errors": 0, "skipped": 0}
    res = _RESULT.findall(output)
    if res:
        for part in (res[-1][1] or "").split(","):
            k, _, v = part.strip().partition("=")
            if k in ("failures", "errors", "skipped") and v.isdigit():
                counts[k] = int(v)
    counts["summary"] = res[-1][0] if res else None
    return counts


def _reap(proc, deadline):
    """Read a child's output and reap it, waiting no later than deadline; a child not done by then is killed.
    A grandchild may still hold a pipe open, so the pipes are closed rather than read to EOF. Returns (out, err)."""
    try:
        return proc.communicate(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as e:
        proc.kill()
        for pipe in (proc.stdout, proc.stderr):
            if pipe:
                pipe.close()
        try:
            proc.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            pass
        return e.stdout, e.stderr


def _remove_container(name, deadline):
    """Repeat `docker rm -f` until it confirms the removal or the deadline passes. Exit code 0 proves nothing (it is
    also the answer for a container that does not exist yet, and may still appear). Never raises for a docker
    command that fails, hangs or cannot start."""
    while time.monotonic() < deadline:
        try:
            proc = subprocess.Popen([docker_bin(), "rm", "-f", name], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out, err = _reap(proc, deadline)
            if name.encode() in (out or b"").splitlines() or b"already in progress" in (err or b""):
                return
        except OSError:
            pass
        time.sleep(max(0, min(CLEANUP_PAUSE_S, deadline - time.monotonic())))


def run_container(argv, name, timeout):
    """Run one container with a host-side timeout. On expiry the client is killed, then the container is force-removed,
    all within CLEANUP_BUDGET_S. Returns (output bytes, exit code, timed_out, duration_s)."""
    start = time.monotonic()
    timed_out = False
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        timed_out = True
        deadline = time.monotonic() + CLEANUP_BUDGET_S
        proc.kill()  # first, so the client cannot go on to create or start the container
        # only a short wait for the output, so that a held pipe leaves the rest of the budget for the removal
        out = _reap(proc, time.monotonic() + min(1, CLEANUP_BUDGET_S / 4))[0] or e.stdout
        _remove_container(name, deadline)
    return (out or b"")[:OUTPUT_CAP], proc.returncode, timed_out, round(time.monotonic() - start, 3)


def collect_suite(repo_dir, tests_dir, timeout=TIMEOUT_S, runner=None, modules=()):
    """Dry discovery of one suite in the runner's container settings: {collected, import_errors}."""
    name = f"wb-collect-{uuid.uuid4().hex[:12]}"
    out, code, timed_out, _ = run_container(
        docker_argv(name, repo_dir, tests_dir, command=["python", "-c", COLLECT_CODE, *modules], runner=runner), name, timeout)
    if timed_out:
        raise DiscoveryTimeout("acceptance discovery timed out")
    text = out.decode("utf-8", "replace")
    m = re.search(r"^WB_COLLECT (\{.*\})\s*$", text, re.M)
    if not m:
        raise codetask.PatchError(f"acceptance discovery failed (exit {code}): {text[-300:]}")
    return json.loads(m.group(1))


def discover(base_files, public_files, private_files, available=None, budget=None, exec_paths=(), runner=None,
             regression=None):
    """Freeze-time check: each acceptance suite must import cleanly and collect >0 tests. Docker: dry collect-only
    on the BASE repo (no candidate, nothing runs). Without docker: ast-only static check. Returns the record.
    Results are cached per process by the inputs (deterministic), so a repeat freeze is fast. In docker mode each
    successful suite is cached on its own: a retry after a timeout collects only the remaining ones.
    regression (conditional runs): base-snapshot test files, collected as one more suite."""
    start = time.monotonic()
    deadline = start + (DISCOVERY_BUDGET_S if budget is None else budget)
    suites = (("public", public_files), ("holdout", private_files))
    kw = {"runner": runner} if runner else {}
    if available is None:
        available = _available(runner)
    inputs = (codetask.snapshot_sha256(base_files, exec_paths), json.dumps(runner or {}, sort_keys=True))
    if not available:
        key = ("static", *inputs, codetask.files_sha256(public_files), codetask.files_sha256(private_files),
               tuple(regression or ()))
        if key not in _DISCOVERY_CACHE:
            out = {"mode": "static", **{n: codetask.static_test_counts(f, n) for n, f in suites}}
            if regression:
                out["regression"] = codetask.static_test_counts({p: base_files[p] for p in regression}, "regression")
            _DISCOVERY_CACHE[key] = out
        return dict(_DISCOVERY_CACHE[key])
    if regression:
        suites += (("regression", {}),)
    effective = json.dumps(settings(runner), sort_keys=True)
    out, todo = {"mode": "docker"}, []
    for name, files in suites:
        key = ("docker", *inputs, effective, name, codetask.files_sha256(files),
               tuple(regression) if name == "regression" else ())
        out[name] = _DISCOVERY_CACHE.get(key)
        if out[name] is None:
            todo.append((name, files, key))
    if not todo:
        return out
    work = tempfile.mkdtemp(prefix="wb-discover-")
    try:
        os.chmod(work, 0o755)
        repo_dir = os.path.join(work, "repo")
        codetask.materialize(base_files, repo_dir, exec_paths=exec_paths)
        for name, files, key in todo:
            left = deadline - time.monotonic()
            if left <= 0:
                raise _timed_out(name, start)
            tests_dir = os.path.join(work, f"tests-{name}")
            codetask.materialize(files, tests_dir)
            modules = _modules(regression, runner) if name == "regression" else ()
            try:
                res = collect_suite(repo_dir, tests_dir, timeout=left, **kw,
                                    **({"modules": modules} if modules else {}))
            except DiscoveryTimeout:
                raise _timed_out(name, start) from None
            if res["import_errors"]:
                raise codetask.PatchError(f"acceptance discovery: {name} suite fails to import "
                                          f"({res['import_errors']} import error(s)); nothing was frozen")
            if res["collected"] == 0:
                raise codetask.PatchError(f"acceptance discovery: {name} suite collected 0 tests; files must be "
                                          f"bare test_*.py with unittest TestCase classes and test_ methods")
            out[name] = _DISCOVERY_CACHE[key] = res["collected"]
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _timed_out(name, start):
    """The one timeout error of discover(); names the suite only, never its files."""
    return codetask.PatchError(f"acceptance discovery timed out: {name} suite, {time.monotonic() - start:.1f}s after "
                               f"the start; nothing was frozen, retry with the same key")


def _modules(paths, runner):
    """Module names of the regression files; PatchError if one has none."""
    names = [codetask.module_name(p, settings(runner)["python_path"]) for p in paths]
    if None in names:
        raise codetask.PatchError("regression file is not importable from python_path")
    return names


def run_suite(repo_dir, tests_dir, timeout=TIMEOUT_S, runner=None, modules=()):
    """Run one suite in a container with a host-side timeout (container removed on expiry)."""
    name = f"wb-run-{uuid.uuid4().hex[:12]}"
    out, exit_code, timed_out, duration = run_container(
        docker_argv(name, repo_dir, tests_dir, command=["python", "-m", "unittest", *modules] if modules else None,
                    runner=runner), name, timeout)
    text = out.decode("utf-8", "replace")
    counts = parse_unittest(text)
    exit_code = exit_code if not timed_out else 124
    status = "timeout" if timed_out else ("ok" if counts["summary"] is not None or exit_code == 0 else "error")
    return {"status": status, "exit_code": exit_code, "run": counts["run"], "failures": counts["failures"],
            "errors": counts["errors"], "skipped": counts["skipped"], "duration_s": duration,
            "timed_out": timed_out, "output_sha256": hashlib.sha256(out).hexdigest(), "output_bytes": len(out),
            "output_tail": text[-TAIL_BYTES:]}


def not_run(reason):
    return {"status": "not_run", "exit_code": None, "run": 0, "failures": 0, "errors": 0, "reason": reason}


def isolation(runner=None, timeout=TIMEOUT_S):
    cfg = settings(runner)
    extra = {"tmpfs_mb": cfg["tmpfs_mb"], "python_path": cfg["python_path"]} if runner else {}
    return {**extra, "mode": "docker", "image": cfg["image"], "network": "none", "read_only_rootfs": True, "user": "65534:65534",
            "cap_drop": "ALL", "cpus": LIMITS["cpus"], "memory": cfg["memory"], "pids_limit": LIMITS["pids"],
            "timeout_s": timeout, "mounts": {"/work/repo": "ro", "/work/tests": "ro"}}


# The full tests are recorded by one process and run by another. RECORDER_CODE (python -I, never imports repository
# code) names a random output key on the container's stdout, waits until that line is drained, and only then starts
# PROBE_CODE as its child, with a pipe for records and another random key. It relays START, LIST, RESULT, each once and
# in this order, only with a valid MAC, signed again with the output key. It is not dumpable, so code of the same uid
# cannot reach its memory or descriptors. Neither code string may contain the container paths of the mounts.
RECORDER_CODE = r'''
import ctypes, fcntl, hashlib, hmac, os, select, signal, sys, termios, time

libc = ctypes.CDLL(None, use_errno=True)


def prctl(option, value):
    if libc.prctl(option, *map(ctypes.c_ulong, (value, 0, 0, 0))):
        raise OSError(ctypes.get_errno(), "prctl")


def pending(fd):
    return int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, bytes(4)), sys.byteorder)


def mac(key, text):
    return hashlib.blake2b(text, key=key, digest_size=32).hexdigest().encode()


def write(fd, data):
    while data:
        data = data[os.write(fd, data):]


prctl(4, 0)  # PR_SET_DUMPABLE
key = os.urandom(32)
write(1, b"WB_FULL_KEY %s\n" % key.hex().encode())
while pending(1):  # code of the same uid could read undrained pipe data back through /proc/1/fd/1
    time.sleep(0.001)
data_r, data_w = os.pipe()
key_r, key_w = os.pipe()
probe_key = os.urandom(32)
env = dict(os.environ)
path = env.pop("PYTHONPATH", None)  # the probe adds it itself, after it has read its key
if sys.flags.utf8_mode:  # C locale, for which this interpreter has set LC_CTYPE: the probe is to start as it did
    env.pop("LC_CTYPE", None)
# no -I, -S or -E here: children of the tests would get them too
argv = [sys.executable, "-c", sys.argv[1], str(key_r), str(data_w), "" if path is None else "=" + path, *sys.argv[2:]]
parent = os.getpid()
child = os.fork()
if not child:
    try:
        prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG: no probe survives a client killed on timeout
        if os.getppid() == parent:  # else the recorder died before that
            os.setpgid(0, 0)  # as under docker's init: a test that signals its group does not reach the recorder
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, 1)
            os.dup2(null, 2)
            os.set_inheritable(key_r, True)
            os.set_inheritable(data_w, True)
            os.execve(sys.executable, argv, env)
    finally:
        os._exit(127)
os.close(key_r)
os.close(data_w)
write(key_w, probe_key)
os.close(key_w)
expected, buf, overlong = [b"START", b"LIST", b"RESULT"], bytearray(), False


def take(line):
    parts = line.split(b" ")
    if len(parts) == 3 and expected and parts[0] == expected[0]:
        text = parts[0] + b" " + parts[1]
        if hmac.compare_digest(parts[2], mac(probe_key, text)):
            del expected[0]
            write(1, b"\nWB_FULL_%s %s\n" % (text, mac(key, text)))


def feed(chunk):
    global overlong
    *lines, rest = chunk.split(b"\n")
    for line in lines:
        if not overlong:
            take(bytes(buf + line))
        buf.clear()
        overlong = False
    if not overlong:
        buf.extend(rest)
    if len(buf) > 1 << 20:  # no record is that long
        buf.clear()
        overlong = True


eof = exited = False
while not exited:  # until the probe has gone, not until EOF: processes it left behind may hold the pipe
    try:
        while pid := os.waitpid(-1, os.WNOHANG)[0]:
            exited |= pid == child
    except ChildProcessError:
        pass
    if exited:
        break
    if eof:
        time.sleep(0.01)
    elif select.select([data_r], [], [], 0.01)[0]:
        chunk = os.read(data_r, 65536)
        eof = not chunk
        feed(chunk)
left = pending(data_r)  # what is there now: a process left behind may go on writing
while left > 0 and (chunk := os.read(data_r, min(left, 65536))):
    left -= len(chunk)
    feed(chunk)
'''

# Runs all tests of the directories in argv, once. Three records go to the recorder's pipe, everything the tests print
# goes to /dev/null: START, LIST (all ids, before any test runs), RESULT. A test may leave things patched, so whatever
# is needed while tests run is bound beforehand. Repository code that alters the test framework, or reads the key from
# this process's memory, is not prevented.
PROBE_CODE = r'''
import sys, posix  # builtin: nothing of the repository can stand in for them

# The key is read and its pipe closed before any repository code runs. PYTHONPATH was held back until now, or a
# sitecustomize.py, or a module that shadows the standard library, would run first and could read the key.
key_fd, DATA = int(sys.argv[1]), int(sys.argv[2])
KEY = b""
while part := posix.read(key_fd, 64):
    KEY += part
posix.close(key_fd)
posix.set_inheritable(DATA, False)
pythonpath, DIRS = sys.argv[3], sys.argv[4:]
del sys.argv[1:]

import os, site  # both loaded at startup
from _frozen_importlib_external import PathFinder

# What emit and exit need is bound now, from the standard library alone ('' is the repository), and the modules are
# forgotten again, so that later imports find what they would have found.
first, loaded = sys.path.pop(0), set(sys.modules)
import base64, hashlib, json, zlib

getpid, write, leave, dumps = posix.getpid, posix.write, posix._exit, json.dumps
b64encode, compress, blake2b = base64.b64encode, zlib.compress, hashlib.blake2b
for name in set(sys.modules) - loaded:
    del sys.modules[name]
sys.path.insert(0, first)

if pythonpath:  # make this a start with PYTHONPATH
    os.environ["PYTHONPATH"] = pythonpath[1:]
if pythonpath[1:]:
    entries = [os.path.abspath(p) for p in pythonpath[1:].split(os.pathsep)]
    sys.path[1:] = dict.fromkeys([*entries, *sys.path[1:]])  # after '', without duplicates, as site leaves it
    for name, enabled in (("sitecustomize", True), ("usercustomize", site.ENABLE_USER_SITE)):
        if enabled and PathFinder.find_spec(name, entries):
            sys.modules.pop(name, None)  # the repository's comes before one found at startup
            getattr(site, "exec" + name)()

import ast, base64, hashlib, json, os, re, sys, tempfile, unittest, warnings, zlib
from unittest.util import strclass

sha256 = hashlib.sha256
PID, sent = getpid(), 0


def emit(tag, value):
    global sent
    data = b64encode(compress(dumps(value).encode()))
    sent += len(data)
    if sent > 1000000:  # the host keeps 1 MiB of output: say that there is no result rather than send a cut one
        data = b"-"
    text = tag.encode() + b" " + data
    line = b"\n" + text + b" " + blake2b(text, key=KEY, digest_size=32).hexdigest().encode() + b"\n"
    while line and getpid() == PID:  # a forked child that comes back here stays silent
        line = line[write(DATA, line):]


# what may stand before a word: also an escaped newline, as in the repr of some output
START, WORD = r"(?:(?<![\w.-])|(?<=\\[nrt]))", r"(?:(?<!\w)|(?<=\\[nrt]))"
END = r"/\s'\"`:,;()\[\]{}<>|\\"  # ends a path component inside a message
RULES = [(re.compile(a, re.A), b) for a, b in (
    (f"({START}{re.escape(tempfile.gettempdir().rstrip('/'))}/[^{END}]*?)[a-z0-9_]{{8}}(?=\\.|[{END}]|$)",
     r"\1<random>"),
    (START + r"(127\.0\.0\.1:|localhost:|\[::1\]:)[0-9]+", r"\1<port>"),
    (WORD + r"(port(?:: |[ :=]))[0-9]+", r"\1<port>"),
    (WORD + r"0x[0-9a-fA-F]+", "<address>"),
    (r"(?:(?<![\w.])|(?<=\\[nrt]))[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?(?= ?(?:seconds|second|sec|ms|s)\b)", "<time>"))]
LINE = re.compile(r" \(detected at line [0-9]+\)| on line [0-9]+")


def normal(text):
    for pattern, new in RULES:
        text = pattern.sub(new, text)
    return text


def problem(exc, where=""):
    """(TYPE, normalized 'TYPE: message', normalized subTest description)"""
    kind = re.sub("[^A-Za-z0-9_]", "_", type(exc).__name__)[:100] or "_"
    try:
        msg = getattr(exc, "msg", None) if isinstance(exc, SyntaxError) else None
        msg = LINE.sub("", msg) if isinstance(msg, str) else str(exc)
    except Exception:
        msg = "<no message>"
    return kind, normal(f"{kind}: {msg}"), normal(where)


def summary(problems):
    """[TYPE, DIGEST]: of the text of one problem without a subTest description, else of all texts and descriptions"""
    text = problems[0][1] if len(problems) == 1 and not problems[0][2] else repr([p[1:] for p in problems])
    return [problems[0][0], sha256(text.encode("utf-8", "surrogatepass")).hexdigest()]


def walk(suite):
    try:
        tests = iter(suite)
    except TypeError:
        return [suite]
    return [t for s in tests for t in walk(s)]


class Loader(unittest.TestLoader):
    def __init__(self):
        super().__init__()
        self.origin, self.failed, self.kept = {}, {}, []

    def _get_module_from_name(self, name):
        try:
            return super()._get_module_from_name(name)
        except unittest.SkipTest:
            raise
        except BaseException as e:  # unittest keeps it only as text with a traceback
            self.failed[name] = problem(e)
            raise

    def loadTestsFromModule(self, module, *, pattern=None):
        suite = super().loadTestsFromModule(module, pattern=pattern)
        for t in walk(suite):
            self.kept.append(t)  # keeps id(t) unique
            self.origin.setdefault(id(t), module.__name__)
        return suite


def source_ids(top, name):
    """test* methods in the source of a module, or of a package and the test modules below it"""
    base, found = os.path.join(top, *name.split(".")), set()
    files = [(name, base + ".py")]
    if os.path.isdir(base):
        files = [(name, os.path.join(base, "__init__.py"))]
        for d, dirs, names in os.walk(base):
            dirs[:] = [n for n in dirs if os.path.isfile(os.path.join(d, n, "__init__.py"))]
            files += [(os.path.relpath(os.path.join(d, n[:-3]), top).replace(os.sep, "."), os.path.join(d, n))
                      for n in names if n.startswith("test") and n.endswith(".py")]
    for module, path in files:
        try:
            with open(path, "rb") as f:
                tree = ast.parse(f.read())
        except Exception:
            continue
        found.update(f"{module}.{c.name}.{m.name}" for c in tree.body if isinstance(c, ast.ClassDef) for m in c.body
                     if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test"))
    return sorted(found)


class Result(unittest.TestResult):
    def __init__(self, ids):
        super().__init__()
        self.ids, self.letters, self.problems, self.fixtures, self.unrun = ids, {}, {}, {}, {}

    def key(self, test):
        test = getattr(test, "test_case", test)  # a _SubTest
        return self.ids.get(id(test)) or test.id()

    def bad(self, test, letter, exc, where=""):
        if type(test).__name__ == "_ErrorHolder":
            self.unrun.setdefault(test.description, "N")
            self.fixtures.setdefault(test.description, []).append(problem(exc))
        elif type(test).__module__ != "unittest.loader":  # else a failed import, listed as such
            self.problems.setdefault(self.key(test), []).append((letter, problem(exc, where)))

    def addError(self, test, err):
        self.bad(test, "E", err[1])

    def addFailure(self, test, err):
        self.bad(test, "F", err[1])

    def addSubTest(self, test, subtest, err):
        if err is not None:
            try:
                where = subtest._subDescription()
            except Exception:
                where = "<no description>"
            self.bad(test, "F" if issubclass(err[0], test.failureException) else "E", err[1], where)

    def addSkip(self, test, reason):
        if type(test).__name__ == "_ErrorHolder":
            self.unrun.setdefault(test.description, "S")
        elif type(test).__module__ != "unittest.loader":
            self.letters[self.key(test)] = "S"

    def addSuccess(self, test):
        self.letters[self.key(test)] = "P"

    def addExpectedFailure(self, test, err):
        self.letters[self.key(test)] = "X"

    def addUnexpectedSuccess(self, test):
        self.letters[self.key(test)] = "U"

    def outcomes(self, tests):
        out = {i: [letter] for i, letter in self.letters.items()}
        for i, letter in self.letters.items():
            if letter == "U":
                out[i] += summary([("UnexpectedSuccess", "UnexpectedSuccess: ", "")])
        for i, found in self.problems.items():
            out[i] = ["E" if any(letter == "E" for letter, _ in found) else "F", *summary([p for _, p in found])]
        for t in tests:
            letter = (self.unrun.get(f"setUpModule ({type(t).__module__})")
                      or self.unrun.get(f"setUpClass ({strclass(type(t))})")
                      # unittest passes over a skipped class whose base class failed in setUpClass
                      or ("S" if getattr(type(t), "__unittest_skip__", False) else None))
            if letter:
                out.setdefault(self.ids[id(t)], [letter])
        return out


def main():
    emit("START", None)
    suites, tests, ids, modules, lost = [], [], {}, {}, False
    entry = lambda name: modules.setdefault(name, {"ids": [], "source": [], "unrun": None, "error": None})
    for top in filter(os.path.isdir, DIRS):
        loader, errors, before = Loader(), {}, set(modules)
        try:
            suites.append(loader.discover(top, pattern="test*.py", top_level_dir=top))
        except Exception:  # such as one module name in two directories
            lost = True
            break
        for t in walk(suites[-1]):
            name = loader.origin.get(id(t), type(t).__module__)
            if type(t).__module__ != "unittest.loader":
                tests.append(t)
                ids[id(t)] = i = str(t.id())
                entry(name)["ids"].append(i)
                lost |= not all(i.rpartition(".")[::2])
            elif type(t).__name__ == "ModuleSkipped":
                entry(t._testMethodName).update(unrun="S", source=source_ids(top, t._testMethodName))
            else:  # _FailedTest: the import, or load_tests, or a name that load_tests asked for
                found = loader.failed.get(t._testMethodName)
                if found:
                    name = t._testMethodName
                else:
                    name, found = loader.origin.get(id(t), t._testMethodName), problem(t._exception)
                    if "\nTraceback (most recent call last):\n" in str(t._exception):
                        found = (found[0], normal(str(t._exception).strip().rpartition("\n")[2]), "")
                errors.setdefault(name, []).append(found)
        for name, found in errors.items():
            entry(name).update(unrun="N", error=summary(found), source=source_ids(top, name))
        lost |= any(name in before for name in {*loader.origin.values(), *errors})
    lost |= len(set(ids.values())) != len(tests)
    emit("LIST", {"modules": modules, "lost": lost})
    if not lost:
        result = Result(ids)
        warnings.simplefilter("default")  # as python -m unittest does
        unittest.TestSuite(suites).run(result)
        fixtures = {name: summary(found) for name, found in result.fixtures.items()}
        emit("RESULT", {"tests": result.outcomes(tests), "fixtures": fixtures})


code = 1
try:
    main()
    code = 0
finally:
    leave(code)  # not sys.exit: a thread left behind by a test must not keep the process alive
'''
_KEY = re.compile(rb"^WB_FULL_KEY ([0-9a-f]{64})$", re.M)
_RECORD = re.compile(rb"^WB_FULL_(START|LIST|RESULT) ([A-Za-z0-9+/=-]+) ([0-9a-f]{64})$", re.M)


def _unpack(data):
    z = zlib.decompressobj()
    text = z.decompress(base64.b64decode(data, validate=True), PROBE_CAP)
    if not z.eof:
        raise ValueError("record is cut off or too long")
    return json.loads(text)


def _records(out):
    """{tag: value} of the records signed with the one key the output names; ValueError if there is no such reading."""
    keys = _KEY.findall(out)
    if len(keys) != 1:
        raise ValueError("not exactly one key")
    key, records = bytes.fromhex(keys[0].decode()), {}
    for tag, data, mac in _RECORD.findall(out):
        want = hashlib.blake2b(tag + b" " + data, key=key, digest_size=32).hexdigest().encode()
        if hmac.compare_digest(mac, want):
            if tag.decode() in records:
                raise ValueError("record repeated")
            records[tag.decode()] = _unpack(data)
    return records


def _probe(repo_dir, tests_dir, timeout, runner):
    """Run the repository's own tests once: (listing, result), or the reason (a str) why there is no result."""
    dirs = ["/work/repo" if d == "." else f"/work/repo/{d}" for d in settings(runner)["python_path"]]
    name = f"wb-full-{uuid.uuid4().hex[:12]}"
    try:
        command = ["python", "-I", "-B", "-c", RECORDER_CODE, PROBE_CODE, *dirs]
        out, _, timed_out, _ = run_container(
            docker_argv(name, repo_dir, tests_dir, command=command, runner=runner), name, timeout)
        if timed_out:
            return "timeout"
        records = _records(out)
        if "START" not in records:
            return "no_results"
        if "LIST" in records and records["LIST"]["lost"]:
            return "unaccounted"
        if "RESULT" not in records:
            return "exit"
        modules = records["LIST"]["modules"]
        if not any(m["ids"] or m["unrun"] for m in modules.values()):
            return "no_tests"
        return modules, records["RESULT"]
    except Exception:  # docker cannot be started, or the output is not what the probe writes
        return "no_results"


def _side(own, other):
    """({id: [letter] or [letter, TYPE, DIGEST]}, {fixture: [TYPE, DIGEST]}) of one side, or a reason. A module that
    was not loaded takes its ids from its source and from the other side."""
    if isinstance(own, str):
        return own
    modules, result = own
    others = {} if isinstance(other, str) else other[0]
    listed = [i for m in modules.values() for i in m["ids"]]
    tests = dict(result["tests"])
    if set(listed) != set(tests):
        return "unaccounted"
    for name, m in modules.items():
        if m["unrun"]:
            for i in m["source"] + [i for n, o in others.items() if n == name or n.startswith(name + ".")
                                    for i in o["ids"]]:
                tests.setdefault(i, [m["unrun"]])
    errors = {f"import ({name})": m["error"] for name, m in modules.items() if m["error"]}
    return (tests, {**result["fixtures"], **errors}) if tests else "no_tests"


def _full_results(sides):
    """fulltests results from the two (tests, fixtures) pairs."""
    import fulltests
    results = {"tests": {}, "failures": {}, "fixtures": {}}
    for n, (side, (tests, fixtures)) in enumerate(zip(fulltests.SIDES, sides)):
        results["fixtures"][side] = fixtures
        results["failures"][side] = {i: value for i, (_, *value) in tests.items() if value}
        for i, (letter, *_) in tests.items():
            prefix, _, name = i.rpartition(".")
            pair = results["tests"].setdefault(prefix, {}).get(name, "--")
            results["tests"][prefix][name] = letter + pair[1] if n == 0 else pair[0] + letter
    return results


def with_full_tests(ev, repo, exec_paths, repo_dir, timeout, runner=None):
    """ev plus full_tests: the repository's own tests on the untouched base, then on the patched repo_dir. Whatever
    goes wrong makes full_tests incomplete; it never raises and leaves the rest of ev alone."""
    import fulltests  # here, not at the top: wb-start.sh needs only this module's settings

    def build(*incomplete, results=None):
        return fulltests.build(ev["candidate_sha256"], ev["base_sha256"], ev["isolation"], results, incomplete)

    full, work = None, None
    try:
        # laid out like evaluate()'s own directory, so that paths in messages differ in the random part only
        work = tempfile.mkdtemp(prefix="wb-runner-")
        os.chmod(work, 0o755)
        base_dir, tests_dir = os.path.join(work, "repo"), os.path.join(work, "tests-full")
        codetask.materialize(repo["files"], base_dir, exec_paths=exec_paths)
        codetask.materialize({}, tests_dir)
        sides = [_probe(d, tests_dir, timeout, runner) for d in (base_dir, repo_dir)]
        sides = [_side(sides[0], sides[1]), _side(sides[1], sides[0])]
        failed = [(side, s) for side, s in zip(fulltests.SIDES, sides) if isinstance(s, str)]
        full = build(*failed) if failed else build(results=_full_results(sides))
        fulltests.check(full, ev["candidate_sha256"], ev["base_sha256"], ev["isolation"])
    except Exception:
        full = build(("both", "no_results"))
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)
    if len(json.dumps({**ev, "full_tests": full})) > EVIDENCE_CAP:
        full = build(("both", "too_large"))
    return {**ev, "full_tests": full}


def evaluate(run, repo, candidate, timeout=TIMEOUT_S, available=None):
    """Build the evidence_ready payload for one candidate. run: runner's run view (includes private)."""
    acc = run["acceptance"]
    runner, exec_paths = repo.get("runner"), repo.get("exec", [])
    cfg = settings(runner)  # revalidated: an out-of-range value raises instead of running
    if runner and "timeout_s" in runner:
        timeout = runner["timeout_s"]
    kw = {"runner": runner} if runner else {}
    ev = {"candidate_sha256": candidate.get("sha256"), "attempt": candidate.get("attempt"),
          "base_sha256": repo["sha256"], "runner_version": RUNNER_VERSION, "isolation": isolation(runner, timeout),
          "acceptance_sha256": {"public": acc["public"].get("sha256"), "holdout": acc["private"].get("sha256")}}
    patch = candidate.get("patch")
    regression = acc["public"].get("regression")  # conditional runs only
    names = ("public", "holdout") + (("regression",) if regression else ())
    try:  # independent re-check: never trust the server's earlier validation alone
        if codetask.snapshot_sha256(repo["files"], exec_paths) != repo["sha256"]:
            raise codetask.PatchError("base snapshot sha256 mismatch")
        if codetask.sha256_text(patch or "") != candidate.get("sha256"):
            raise codetask.PatchError("candidate sha256 mismatch")
        codetask.validate_patch(patch, repo["allowed_paths"])
    except codetask.PatchError as e:
        return {**ev, "status": "patch_rejected", "reason": str(e)[:300],
                "suites": {n: not_run("patch rejected") for n in names}}
    if available is None:
        available = _available(runner)
    if not available:
        return {**ev, "status": "inconclusive", "reason": "docker or image unavailable; candidate not executed",
                "suites": {n: not_run("no sandbox") for n in names}}
    work = tempfile.mkdtemp(prefix="wb-runner-")
    try:
        os.chmod(work, 0o755)
        repo_dir = os.path.join(work, "repo")
        codetask.materialize(repo["files"], repo_dir, exec_paths=exec_paths)
        try:
            # git apply --check, then apply (file rewrite only); sets each file to 0755/0644 from exec list + patch
            codetask.apply_patch(repo_dir, patch, exec_paths=exec_paths)
        except codetask.PatchError as e:
            return {**ev, "status": "patch_rejected", "reason": str(e)[:300],
                    "suites": {n: not_run("patch rejected") for n in names}}
        for dirpath, dirnames, _ in os.walk(repo_dir):  # world-readable for uid 65534, read-only mount
            for n in dirnames:
                os.chmod(os.path.join(dirpath, n), 0o755)
        suites = {}
        for name, files in (("public", acc["public"]["files"]), ("holdout", acc["private"]["files"])):
            tests_dir = os.path.join(work, f"tests-{name}")
            codetask.materialize(files, tests_dir)
            suites[name] = run_suite(repo_dir, tests_dir, timeout, **kw)
        if regression:
            tests_dir = os.path.join(work, "tests-regression")
            codetask.materialize({}, tests_dir)
            suites["regression"] = run_suite(repo_dir, tests_dir, timeout, **kw,
                                             modules=_modules(regression["files"], runner))
        status = "ok" if all(s["status"] != "error" for s in suites.values()) else "inconclusive"
        empty = sorted(n for n, s in suites.items() if not s.get("run"))
        if empty:  # a suite that ran no tests proves nothing, whatever its exit code
            for n in empty:
                suites[n]["reason"] = "no tests ran"
            ev.update(status="inconclusive", reason="no tests ran")
        else:
            ev["status"] = status
        return with_full_tests({**ev, "suites": suites}, repo, exec_paths, repo_dir, timeout, runner)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def verdict(evidence):
    """pass_rule 'all suites pass': status ok and every suite exit_code 0 (and at least one test run)."""
    suites = evidence.get("suites") or {}
    reasons = [f"{n}: exit_code {s.get('exit_code')} ({s.get('status')})" for n, s in sorted(suites.items())
               if s.get("exit_code") != 0 or not s.get("run")]
    if evidence.get("status") != "ok":
        reasons.insert(0, f"evidence status {evidence.get('status')}")
    return {"verdict": "fail" if reasons else "pass", "reasons": reasons, "pass_rule": "all suites pass"}
