#!/usr/bin/env python3
"""Trusted runner for code runs: apply the candidate patch to a temp copy of the base snapshot and run the public
and holdout unittest suites inside a locked-down docker container. Candidate code never runs on the host.

Used by worker.py (role runner) for runs with kind "code". It reads only through `wb` data (run view, /repo,
timeline) handed in by the worker. If docker (or the local image) is unavailable, evidence is posted with
status "inconclusive" and nothing is executed.
"""
import hashlib, json, os, re, shutil, subprocess, tempfile, time, uuid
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
LIMITS = {"cpus": "1", "memory": "256m", "pids": "64"}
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
    no capabilities, no new privileges, cpu/memory/pids caps, a small noexec tmpfs, never pulls."""
    cfg = settings(runner)
    python_path = ":".join("/work/repo" if d == "." else f"/work/repo/{d}" for d in cfg["python_path"])
    return [docker_bin(), "run", "--rm", "--name", name, "--pull", "never",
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
            return {**ev, "status": "inconclusive", "reason": "no tests ran", "suites": suites}
        return {**ev, "status": status, "suites": suites}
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
