#!/usr/bin/env python3
"""From "run adopted and next draft approved" to "ready to start": stop the run, land the adopted patch, archive and
install the task file, fast-forward the repository, sync the run directory and write the next start script.

Usage: python3 -B handoff_round.py run --root ROOT --repo DIR --live DIR [--host HOST] [--backup NEWDIR]
                                       [--timeout SECONDS] [--again]
       python3 -B handoff_round.py verify-record --record FILE

Run by the human on the host. RUNS is the parent of ROOT; the ledger is opened read-only; nothing is started.
S3-S5 happen in a temporary clone. HEAD may already be the early landing commit of this run and candidate
(resident_loop.py --land-on-adopt): the patch is not applied again, the tests of that commit are run and counted, and
the rest is as usual. Exit status: 0 done; 1 failed before the fast-forward (repository and run directory
unchanged); 2 failed after it, the run directory restored and a new commit with the base tree added; 3 that recovery
failed too (rollback_failed). On failure stderr starts with an error code. A re-run resumes from the repository's HEAD;
--again lands a recovered run once more. Decisions are appended to RUNS/handoff-record.jsonl.
"""
import argparse, contextlib, fcntl, hashlib, json, os, re, shlex, signal, sqlite3, subprocess, sys, tempfile
sys.dont_write_bytecode = True
from urllib.parse import quote, urlsplit

import codetask
import land
import resident_setup
from land import Refused, git, line, sha256
from landing import commit_of, is_landing

HERE = os.path.dirname(os.path.realpath(__file__))
RECORD = "handoff-record.jsonl"
ZEROS = "0" * 64
# step: (type, constitution clauses, code of an unexpected exception)
STEPS = {"S1": ("precheck", [2], "precondition_failed"), "S2": ("stop", [4, 6], "stop_unconfirmed"),
         "S3": ("land", [1, 2], "unexpected_state"), "S4": ("test_count", [2], "unexpected_state"),
         "S5": ("task_files", [2, 7], "unexpected_state"), "S6": ("fast_forward", [4, 7], "unexpected_state"),
         "S7": ("sync", [2, 4], "sync_failed"), "S8": ("start_script", [6], "unexpected_state")}
QUIET_GIT = ("-c", f"core.hooksPath={os.devnull}", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
             "-c", "merge.autoStash=false", "-c", "merge.verifySignatures=false")


def need(ok, detail, code="precondition_failed"):
    if not ok:
        raise Refused(code, detail)


def inside(path, top):
    return os.path.commonpath([path, top]) == top


def verify(data):
    """(rows, [(line number, problem)]) of the record's bytes; each row holds the hash of the line before it."""
    lines, problems, rows, prev = data.split(b"\n"), [], [], ZEROS
    if lines[-1]:
        problems.append((len(lines), "no newline at the end"))
    else:
        lines.pop()
    for number, text in enumerate(lines, 1):
        try:
            row = json.loads(text)
            if not isinstance(row, dict) or not isinstance(row.get("evidence"), dict):
                raise ValueError
            rows.append(row)
            if row.get("prev_sha256") != prev:
                problems.append((number - 1, "does not match the prev_sha256 of the next line") if number > 1
                                else (1, "the first prev_sha256 is not 64 zeros"))
            if row.get("seq") != number:
                problems.append((number, "wrong seq"))
        except ValueError:
            problems.append((number, "bad JSON"))
        prev = sha256(text)
    return rows, sorted(problems)


def read_record(path):
    try:
        data = land.slurp(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise Refused("record_broken", f"cannot read {path}: {e.strerror}")
    rows, problems = verify(data)
    if problems:
        raise Refused("record_broken", "; ".join(f"line {n}: {what}" for n, what in problems))
    return rows, data


def read_ledger(ledger):
    """(run id, fixture, workflow, approved wrap-up, latest wrap-up status) from one read-only transaction."""
    need(os.path.isfile(ledger), f"no ledger file {ledger}")
    db = sqlite3.connect("file:" + quote(ledger) + "?mode=ro", uri=True)
    try:
        db.execute("BEGIN")
        runs = db.execute("SELECT id,spec,workflow FROM runs WHERE state='adopted'").fetchall()
        need(len(runs) == 1, f"run_ambiguous: {len(runs)} adopted runs, expected exactly one")
        run, spec, workflow = runs[0]
        rows = db.execute("SELECT status,payload,draft,bundle FROM wrapup_events WHERE run_id=? ORDER BY seq",
                          (run,)).fetchall()
    finally:
        db.close()
    approved = [i for i, row in enumerate(rows) if row[0] == "approved"]
    need(approved, "draft: the wrap-up was never approved")
    wrap = {}
    for status, payload, draft, bundle in rows[:approved[-1] + 1]:
        wrap.update(json.loads(payload))
        wrap.update({k: v for k, v in (("draft", draft), ("bundle", bundle)) if v is not None})
    last = json.loads(rows[approved[-1]][1])
    wrap.update(draft_sha256=last.get("draft_sha256"), bundle_sha256=last.get("bundle_sha256"))
    try:  # workbench.py freezes {id, version, sha256}
        workflow = json.loads(workflow)["id"]
    except (ValueError, TypeError, KeyError):
        workflow = None
    need(isinstance(workflow, str), "the run records no readable workflow id")
    return run, json.loads(spec).get("fixture"), workflow, wrap, rows[-1][0]


def child(argv, timeout=None, report=None, group=False):
    """(exit status or None after a timeout, stdout, stderr). The child has its own session. On an exception it gets
    SIGTERM first, so that land.py can restore; with `group` its whole process group is killed, also at the end."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("WB_", "GIT_"))}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                start_new_session=True)

        def kill():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)

        status = None
        try:
            if report is not None:
                land.tell(report, proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                status = proc.wait(timeout)
        except BaseException:
            if not group:
                proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(60)
            raise
        finally:
            if group or proc.poll() is None:
                kill()
            if report is not None:
                land.tell(report, 0)
            proc.wait()
        out.seek(0)
        err.seek(0)
        return status, out.read(), err.read().decode("utf-8", "replace")


def sibling(name, *args):
    return [sys.executable, "-B", os.path.join(HERE, name), *args]


def code_of(err, default):
    found = re.match(r"([a-z_]+):", err)
    return found[1] if found else default


def judge(count, status=0, want=None):
    """None, or (code, why) for what handoff_count.py noted about one test run."""
    ran = re.fullmatch(r"Ran (\d+) tests?", str((count or {}).get("ran")))
    if not ran:
        return "tests_failed", "no unittest summary" + (" (timed out)" if status is None else "")
    n = int(ran[1])
    if n == 0 or count.get("discovered") != n or want not in (None, n):
        return "count_mismatch", f"discovered {count.get('discovered')}, ran {n}, expected {want or 'the same, > 0'}"
    if count.get("exit") or status != 0:  # None: timed out after the row was written
        return "tests_failed", f"exit status {count.get('exit') or status}"
    return None


class Handoff:
    def __init__(self, args, quiet):
        self.args, self.quiet = args, quiet
        self.current = self.synced = None  # the open step; the backup that recovery has to unsync
        self.landed, self.ours, self.counts, self.shadow = False, [], None, None
        self.landing = "again" if args.again else "original"

    # ---- the record ----

    def append(self, step, phase, evidence, ruling="allow"):
        kind, articles, _ = STEPS[step]
        counts = self.counts or [None, False]
        allow = self.shadow["path_class"] != "protected" and counts[0] == counts[1]
        self.shadow["ruling"] = "allow" if allow else "to_human"
        self.shadow["evidence"].update(counts=self.counts)
        undo = {"S2": "start the run again by hand", "S6": f"a new commit with the tree of {self.base}",
                "S7": shlex.join(self.unsync_argv(evidence.get("backup") or self.backup)),
                "S8": shlex.join(["rm", self.start])}.get(step)
        row = {"seq": len(self.rows) + 1, "prev_sha256": self.prev, "run": self.run, "step": step, "phase": phase,
               "landing": self.landing, "type": kind, "evidence": evidence, "articles": articles, "ruling": ruling,
               "undo": undo, "shadow": self.shadow}
        data = json.dumps(row).encode()
        created = not os.path.lexists(self.record)
        fd = os.open(self.record, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            if os.write(fd, data + b"\n") != len(data) + 1:
                raise OSError("short write to the decision record")
            os.fsync(fd)
        finally:
            os.close(fd)
        if created:
            land.fsync_dir(self.runs)
        self.rows.append(json.loads(data))
        self.prev = sha256(data)

    def mine(self, step, attempt=True):
        """This run's rows of a step; with `attempt` only those since its last S3 start."""
        rows = [r for r in self.rows if r.get("run") == self.run]
        if attempt:
            starts = [i for i, r in enumerate(rows) if (r.get("step"), r.get("phase")) == ("S3", "start")]
            rows = rows[starts[-1]:] if starts else rows
        return [r for r in rows if r.get("step") == step]

    def done(self, step, attempt=True):
        """The evidence of the latest successful end row, else None."""
        return next((r["evidence"] for r in reversed(self.mine(step, attempt))
                     if r.get("phase") == "end" and r["evidence"].get("status") == "done"), None)

    def begin(self, step, **evidence):
        self.current = step
        rows = self.mine(step)
        if not (self.state == "Q" and rows and rows[-1].get("phase") == "start"):
            self.append(step, "start", evidence)

    def end(self, **evidence):
        self.append(self.current, "end", {"status": "done", **evidence})
        self.current = None

    # ---- S1, read-only ----

    def check(self):
        """Every S1 check; writes nothing. False when there is nothing left to do."""
        args = self.args
        self.root, self.repo, self.live = map(os.path.realpath, (args.root, args.repo, args.live))
        need(os.path.isdir(self.root), f"no directory {self.root}")
        self.runs = os.path.dirname(self.root)
        self.lock = os.open(self.runs, os.O_RDONLY | os.O_DIRECTORY)  # held until the process exits
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("precondition_failed", f"another handoff holds the lock on {self.runs}")
        self.ledger = os.path.join(self.root, "ledger.sqlite")
        self.run, self.fixture, self.workflow, wrap, status = read_ledger(self.ledger)
        need(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", str(self.run)), "the run id is not a safe file name")
        need(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", str(self.fixture)), f"bad fixture name {self.fixture!r}")
        need(self.workflow in resident_setup.WORKFLOWS, f"workflow {self.workflow!r} is not registered")
        need(status == "approved" or status in resident_setup.WRAPUP_OPEN, f"draft: the wrap-up is {status}")
        patch, self.sha, self.base, allowed = land.read(self.ledger, self.run)
        self.patch, self.allowed = patch, allowed
        need(isinstance(patch, str) and codetask.sha256_text(patch) == self.sha,
             "candidate_mismatch: the adopted sha256 and the patch text do not agree")
        need(self.base, "the run records no base commit")
        files = {}
        for key, name in (("draft", "TASK.next.md"), ("bundle", "bundle.json")):
            path = os.path.join(self.root, "next-task", name)
            need(isinstance(wrap.get(key), bytes) and sha256(wrap[key]) == wrap.get(key + "_sha256"),
                 f"{key}: the ledger bytes do not match the approved hash")
            need(os.path.isfile(path) and land.slurp(path) == wrap[key], f"{key}: {path} differs from the ledger")
            files[key] = path
        self.draft, self.bundle, self.bundle_path = wrap["draft"], wrap["bundle"], files["bundle"]
        need(os.path.isdir(self.live), f"LIVE {self.live} is not a directory")
        need(not inside(self.live, self.repo), f"live_inside_repo: {self.live}")
        need(not os.path.lexists(os.path.join(self.live, ".git")), "LIVE has a .git")
        need(not inside(self.root, self.repo), "ROOT is inside the repository")
        need(not inside(os.path.realpath(tempfile.gettempdir()), self.repo), "TMPDIR is inside the repository")
        self.repo = land.top_level(self.repo)
        self.branch = land.branch_of(self.repo)
        land.check_clean(self.repo)
        self.head = line(self.repo, "rev-parse", "--verify", "HEAD")
        self.base_tree = line(self.repo, "rev-parse", "--verify", self.base + "^{tree}")

        self.record = os.path.join(self.runs, RECORD)
        self.rows, data = read_record(self.record) or ([], b"")
        self.prev = sha256(data[:-1].rsplit(b"\n", 1)[-1]) if data else ZEROS
        self.log = os.path.join(self.runs, "handoff-logs", f"{self.run}.log")
        self.start = os.path.join(self.runs, f"next-start-{self.run}.sh")
        self.backup = self.backup_base = land.backup_path(
            args.backup or os.path.join(self.runs, f"handoff-backup-{self.run}"))
        need(os.path.isdir(os.path.dirname(self.backup)), "the backup's parent directory does not exist")
        need(not inside(self.backup, self.live) and not inside(self.backup, self.repo),
             "the backup is inside LIVE or the repository")
        paths = codetask.patch_paths(patch)
        docs = all(p.endswith(".md") or "docs" in p.split("/")[:-1] for p in paths)
        kind = "protected" if any(map(codetask.is_protected_path, paths)) else "docs" if docs else "code"
        self.shadow = {"path_class": kind, "ruling": "to_human",
                       "evidence": {"paths": sorted(paths), "hashes_verified": True}}
        self.state = self.find_state()
        need(args.again == (self.state == "R"), "--again is only for a recovered run" if args.again else
             "this adoption was landed and recovered; fix the cause, then use --again")
        self.host = self.find_host()
        self.script = self.start_script()

        if self.state == "Q":
            if self.done("S7") and self.done("S8"):
                return False
            count = self.done("S4")
            need(count and isinstance(count.get("count"), int), "the record has no test count for this landing")
            self.counts = [count["count"], count["count"]]
            if os.path.lexists(self.start):
                need(os.path.isfile(self.start) and not os.path.islink(self.start)
                     and land.slurp(self.start) == self.script, f"start_script_exists: {self.start}")
        else:
            need(not os.path.lexists(self.start), f"start_script_exists: {self.start}")
            if self.state in ("P", "L"):
                need(not os.path.lexists(self.backup), f"backup_exists: {self.backup}")
        if not (self.state == "Q" and self.done("S7")):
            with os.scandir(self.runs) as entries:
                tops = [self.runs, *sorted(e.path for e in entries if e.is_dir())]
            for top in tops:
                need((top == self.root and self.state != "Q") or not os.path.lexists(os.path.join(top, "pids")),
                     f"run_active: a run is not stopped: {top}")
        return True

    def find_state(self):
        """P: not landed. L: HEAD is the early landing. Q: HEAD is our install commit. R: HEAD is our recovery."""
        if self.head == self.base:
            return "P"
        if is_landing(self.repo, self.head, self.run, self.sha, self.base, self.patch, self.allowed):
            return "L"
        need(git(self.repo, "merge-base", "--is-ancestor", self.base, self.head, ok=(0, 1))[0] == 0,
             "HEAD does not descend from the run's base commit")

        def recovery(oid):
            tree, _, message = commit_of(self.repo, oid)
            return tree == self.base_tree and f"WB-Rollback-Run: {self.run}" in message

        if recovery(self.head) and any(r.get("phase") == "end" for r in self.mine("S6", False)):
            return "R"
        chain, oid = [], self.head
        for _ in range(3):
            _, parents, message = commit_of(self.repo, oid)
            chain.append(message)
            need(len(parents) == 1, "HEAD is not the base, our install commit or our recovery commit")
            oid = parents[0]
        install, archive, landing = chain
        need(re.fullmatch(r"Install round \d+ task", install[0]) and re.fullmatch(r"Archive round \d+ task", archive[0])
             and f"WB-Run: {self.run}" in landing and f"WB-Candidate: {self.sha}" in landing
             and (oid == self.base or recovery(oid)),
             "HEAD is not the base, our install commit or our recovery commit")
        self.landing = "original" if oid == self.base else "again"
        return "Q"

    def find_host(self):
        host = self.args.host
        if host is None:
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
                host = urlsplit(json.loads(land.slurp(os.path.join(self.root, "pids")))["url"]).hostname
        if host is None:
            host = (self.done("S1", False) or {}).get("host", "127.0.0.1")
        problem = resident_setup.check_host(host)
        need(not problem, str(problem))
        return host

    def start_script(self):
        values = {"WB_WORKFLOW": self.workflow, "WB_HOST": self.host, "WB_RUNS_DIR": self.runs,
                  "WB_EXPERIENCE": self.bundle_path, "WB_EXPERIENCE_SHA256": sha256(self.bundle)}
        env = " ".join(f"{k}={shlex.quote(v)}" for k, v in values.items())
        return os.fsencode(f"#!/usr/bin/env bash\ncd {shlex.quote(self.live)} && {env} "
                           f"./wb-start.sh {shlex.quote(self.fixture)}\n")

    # ---- the steps ----

    def steps(self):
        if self.state == "Q":
            self.landed, self.tip = True, self.head
            self.synced = self.left_backup()  # set before the first write, so that any failure unsyncs with it
            if os.path.lexists(self.start):  # S1 found exactly our bytes: recovery removes it too
                self.ours.append(self.start)
            if not any(r.get("phase") == "end" for r in self.mine("S6")):
                self.current = "S6"
                self.end(old=None, new=self.head, resumed=True)
        else:
            self.begin("S1", state=self.state)
            self.end(state=self.state, candidate_sha256=self.sha, base=self.base, draft_sha256=sha256(self.draft),
                     bundle_sha256=sha256(self.bundle), fixture=self.fixture, workflow=self.workflow, host=self.host)
            self.stop()
            self.land_and_forward()
        self.sync()
        self.write_start()

    def stop(self):
        pids = os.path.join(self.root, "pids")
        present = os.path.lexists(pids)
        pending = resident_setup.pending_wrapup(self.root, self.run)
        rows = self.mine("S2", False)
        killed = bool(rows) and rows[-1].get("phase") == "start" and rows[-1]["evidence"].get("pids_present") is True
        stopped = any(r["evidence"].get("pids_removed") is True for r in rows)
        if not pending and not present and (stopped or killed):
            if killed:
                self.current = "S2"
                self.end(pids_removed=True, resumed=True)
            return
        self.begin("S2", pids_present=present)
        need(not pending, f"the wrap-up is unfinished ({pending}); nothing was stopped", "wrapup_pending")
        need(present, f"no {pids} and no record of a confirmed stop", "stop_unconfirmed")
        status, out, err = child(sibling("resident_setup.py", "--stop", self.root))
        said = (err or out.decode("utf-8", "replace")).strip()
        need(status == 0 and not os.path.lexists(pids), said.removeprefix("wrapup_pending: "),
             "wrapup_pending" if err.startswith("wrapup_pending") else "stop_unconfirmed")
        self.end(exit_code=status, pids_removed=True)

    def run_count(self, cwd):
        return sibling("handoff_count.py", "--log", self.log, "--cwd", cwd)

    def log_size(self):
        os.makedirs(os.path.dirname(self.log), exist_ok=True)
        return os.path.getsize(self.log) if os.path.exists(self.log) else 0

    def counted(self, offset):
        """What handoff_count.py appended to the log since `offset`, else None."""
        found = None
        with contextlib.suppress(FileNotFoundError), open(self.log, "rb") as f:
            f.seek(offset)
            for text in f.read().split(b"\n"):
                with contextlib.suppress(ValueError):
                    row = json.loads(text)
                    found = row if isinstance(row, dict) and row.get("handoff_count") == 1 else found
        return found

    def land_and_forward(self):
        tempdir, prefix = os.path.abspath(tempfile.gettempdir()), f"wb-handoff-{os.urandom(8).hex()}-"
        with land.watcher(tempdir, prefix) as report:
            with tempfile.TemporaryDirectory(prefix=prefix, dir=tempdir, ignore_cleanup_errors=True) as tmp:
                clone = os.path.join(tmp, "clone")
                self.begin("S3", base=self.base, candidate_sha256=self.sha)
                git(self.repo, "clone", "-q", "--shared", "--no-checkout", self.repo, clone)
                early = self.state == "L"
                git(clone, "checkout", "-q", "-B", self.branch.removeprefix("refs/heads/"),
                    self.head if early else self.base)
                if early:
                    landing = self.head
                    self.end(commit=landing, landed_early=True)
                    self.begin("S4")
                    count = self.count_copy(tmp, landing, report)
                else:
                    landing, count = self.apply_in(clone, report)
                    self.begin("S4")
                    bad = judge(count)
                    need(not bad, bad and bad[1], bad and bad[0])
                self.counts = [count["discovered"], count["discovered"]]
                self.end(count=count["discovered"], discovered=count["discovered"], ran=count["ran"])
                self.begin("S5")
                tip, evidence = self.task_commits(clone, tmp, landing)
                if self.state == "R":
                    tip = self.on_top(clone, [landing, evidence["archive"], tip])
                git(clone, "update-ref", self.branch, tip)
                self.end(**evidence, tip=tip)
                self.forward(clone, tip)

    def apply_in(self, clone, report):
        """S3: land.py apply in the clone; (landing commit, what was counted). Ends the step."""
        offset = self.log_size()
        cmd = shlex.join(self.run_count("."))
        status, out, err = child(sibling(
            "land.py", "apply", "--ledger", self.ledger, "--run", self.run, "--repo", clone,
            "--candidate", self.sha, "--test-cmd", cmd, "--timeout", str(self.args.timeout)), report=report)
        count = self.counted(offset)
        if status != 0:
            code = code_of(err, "unexpected_state")
            if code == "tests_failed" and count:
                code = (judge(count) or (code,))[0]
            raise Refused(code, f"land.py apply in the clone failed (exit status {status})", err)
        landing = json.loads(out)["commit"]
        self.end(exit_code=status, commit=landing)
        return landing, count

    def count_copy(self, tmp, landing, report):
        """S4 of an early landing: run and count the tests of its tree in a throwaway checkout of its own."""
        copy = os.path.join(tmp, "copy")
        git(self.repo, "clone", "-q", "--shared", "--no-checkout", self.repo, copy)
        git(copy, "checkout", "-q", "--detach", landing)
        git(copy, "remote", "remove", "origin")
        offset = self.log_size()
        status, out, err = child(self.run_count(copy), self.args.timeout, report, group=True)
        count = self.counted(offset)
        bad = judge(count, status)
        if bad:
            detail = out.decode("utf-8", "replace")[-land.TAIL:] + err[-land.TAIL:]
            raise Refused(bad[0], f"tests of the landed commit: {bad[1]}", detail)
        return count

    def task_commits(self, clone, tmp, landing):
        """Archive the task file and install the next one as two commits on `landing`, from raw blobs."""
        task = f"workbench/fixtures/{self.fixture}/TASK.md"
        entry = git(clone, "ls-tree", "-z", landing, "--", task)[1]
        mode = entry[:6].decode()
        need(mode in ("100644", "100755"), f"{task} is not a file", "unexpected_state")
        old = git(clone, "cat-file", "blob", f"{landing}:{task}")[1]

        def round_of(data):
            found = re.search(r"（第\s*([0-9]+)\s*轮）", data.split(b"\n", 1)[0].decode("utf-8", "replace"))
            return int(found[1]) if found else None

        n = round_of(old)
        need(n is not None, f"the first line of {task} names no round", "unexpected_state")
        need(round_of(self.draft) == n + 1, f"the next task is not round {n + 1}", "unexpected_state")
        archive = f"workbench/fixtures/{self.fixture}/rounds/R{n}-TASK.md"
        need(not git(clone, "ls-tree", "-z", landing, "--", archive)[1], f"{archive} exists", "unexpected_state")
        index = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        git(clone, "read-tree", landing, env=index)
        parent, commits = landing, []
        for path, data, subject in ((archive, old, f"Archive round {n} task"),
                                    (task, self.draft, f"Install round {n + 1} task")):
            oid = line(clone, "hash-object", "-w", "--no-filters", "--stdin", stdin=data)
            git(clone, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}", env=index)
            tree = line(clone, "write-tree", env=index)
            parent = line(clone, "commit-tree", tree, "-p", parent, "-F", "-", stdin=f"{subject}\n".encode(),
                          env=land.IDENTITY)
            need(sha256(git(clone, "cat-file", "blob", f"{parent}:{path}")[1]) == sha256(data),
                 f"the committed bytes of {path} differ", "unexpected_state")
            commits.append(parent)
        return parent, {"archive": commits[0], "old_task_sha256": sha256(old), "task_sha256": sha256(self.draft)}

    def on_top(self, clone, commits):
        """For --again: the same trees and messages as new commits on top of the recovery commit."""
        parent = self.head
        for oid in commits:
            tree, _, message = commit_of(clone, oid)
            parent = line(clone, "commit-tree", tree, "-p", parent, "-F", "-",
                          stdin=os.fsencode("\n".join(message)), env=land.IDENTITY)
        return parent

    def forward(self, clone, tip):
        self.begin("S6", old=self.head, new=tip)
        need(line(self.repo, "rev-parse", "--verify", "HEAD") == self.head
             and land.branch_of(self.repo) == self.branch, "HEAD or the branch changed", "unexpected_state")
        try:
            land.check_clean(self.repo)
        except Refused as e:
            raise Refused("unexpected_state", str(e))
        git(self.repo, *QUIET_GIT, "fetch", "-q", "--no-tags", "--no-recurse-submodules", clone, self.branch)
        try:
            land.in_the_way(self.repo, land.changes_between(self.repo, self.head, tip))
        except Refused as e:  # git merge would overwrite an ignored file
            raise Refused("unexpected_state", str(e))
        try:
            git(self.repo, *QUIET_GIT, "merge", "-q", "--ff-only", tip)
            self.landed, self.tip = True, tip
        except BaseException as e:
            try:
                now = line(self.repo, "rev-parse", "--verify", "HEAD")
                if now == self.head:
                    land.check_clean(self.repo)
                else:
                    need(now == tip, "HEAD is neither the old nor the new commit")
            except Refused as bad:
                raise Refused("rollback_failed", f"the fast-forward left an unknown state: {bad}; {e}")
            if now == tip:
                self.landed, self.tip = True, tip
            if not isinstance(e, Refused):
                raise
            need(self.landed, f"the fast-forward failed: {e}", "unexpected_state")
        self.end(old=self.head, new=tip)

    def unsync_argv(self, backup):
        return sibling("land.py", "unsync", "--target", self.live, "--runs", self.runs, "--backup", backup)

    def unsync(self, backup):
        """Restore LIVE from one backup. An incomplete backup means that its sync never wrote to LIVE."""
        status, _, err = child(self.unsync_argv(backup))
        need(status == 0 or err.startswith("backup_incomplete"), f"unsync with {backup} failed: {err.strip()}",
             code_of(err, "sync_failed"))

    def free_backup(self):
        path, n = self.backup_base, 2
        while os.path.lexists(path):
            path, n = f"{self.backup_base}-{n}", n + 1
        return path

    def left_backup(self):
        """The backup on disk that may hold LIVE's originals of this attempt (state Q), else None."""
        done = self.done("S7")
        if done:
            return done["backup"]

        def recorded(rows):
            return [r["evidence"].get("backup") for r in rows if r.get("phase") == "start"]

        current = recorded(self.mine("S7"))
        if not current:
            if self.backup_base in recorded(self.mine("S7", False)):
                return None  # an earlier attempt's backup, and this one has not started a sync
            current = [self.backup_base]
        self.backup_base = current[0]  # siblings of the recorded path, so that a later re-run finds them all
        # the newest recorded path on disk: a re-run that failed before its sync recorded a path it never made
        old = next((p for p in reversed(current) if os.path.lexists(p)), current[0])
        # later siblings come from re-runs that were killed too; the newest is the one LIVE may hold
        names = [self.backup_base, *(f"{self.backup_base}-{n}" for n in range(2, 100))]
        for path in names[names.index(old) + 1 if old in names else len(names):]:
            if not os.path.lexists(path):
                break
            old = path
        return old if os.path.lexists(old) else None

    def sync(self):
        if self.state == "Q" and self.done("S7"):
            self.backup = self.synced
            return
        old = self.synced
        self.backup = self.free_backup()
        self.begin("S7", backup=self.backup)
        if old:
            self.unsync(old)
        self.synced = self.backup
        status, _, err = child(sibling("land.py", "sync", "--repo", self.repo, "--target", self.live,
                                       "--runs", self.runs, "--backup", self.backup))
        if status != 0:
            raise Refused("interrupted" if err.startswith("interrupted") else code_of(err, "sync_failed"),
                          f"land.py sync failed (exit status {status})", err)
        offset = self.log_size()
        tempdir = os.path.abspath(tempfile.gettempdir())
        with land.watcher(tempdir, f"wb-handoff-live-{os.urandom(8).hex()}-") as report:  # kills the tests if we die
            status, out, err = child(self.run_count(self.live), self.args.timeout, report, group=True)
        count = self.counted(offset)
        bad = judge(count, status, self.counts[0])
        if bad:
            if bad[0] == "count_mismatch":
                self.counts = [self.counts[0], None]  # the shadow ruling must not see equal counts
            detail = out.decode("utf-8", "replace")[-land.TAIL:] + err[-land.TAIL:]
            raise Refused(bad[0], f"tests in LIVE: {bad[1]}", detail)
        self.end(backup=self.backup, discovered=count["discovered"], ran=count["ran"], exit_code=status)

    def write_start(self):
        self.begin("S8")
        if self.start in self.ours:  # state Q: a killed run already wrote it
            os.chmod(self.start, 0o755)
        else:
            temp = os.path.join(self.runs, f".next-start-{self.run}.{os.urandom(8).hex()}.tmp")
            self.ours.append(temp)
            land.create(temp, self.script, 0o755)
            status, _, err = child(["bash", "-n", temp])
            need(status == 0, f"bash -n rejects the start script: {err.strip()}", "unexpected_state")
            self.quiet()  # from the rename on, a signal must not leave a script behind or undo a finished handoff
            os.link(temp, self.start)  # a rename that never overwrites
            self.ours.append(self.start)
            os.unlink(temp)
            land.fsync_dir(self.runs)
        self.quiet()  # a later signal must not undo a finished handoff
        self.end(path=self.start, sha256=sha256(self.script))

    # ---- failure ----

    def recover(self):
        """Undo after the fast-forward: LIVE, then our start script, then a new commit with the base tree."""
        did = []
        try:
            if self.synced and os.path.lexists(self.synced):
                self.unsync(self.synced)
                did.append(f"unsync with {self.synced}")
        finally:  # also when unsync fails: nothing should be started from a half-restored LIVE
            for path in self.ours:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
                    did.append(f"removed {path}")
        need(line(self.repo, "rev-parse", "--verify", "HEAD") == self.tip
             and land.branch_of(self.repo) == self.branch, "HEAD or the branch changed", "unexpected_state")
        message = f"Roll back workbench run {self.run}\n\nWB-Rollback-Run: {self.run}\nWB-Reverts: {self.tip}\n"
        commit = land.commit(self.repo, self.tip, self.base_tree, message, self.branch)["commit"]
        return [*did, f"recovery commit {commit}"]

    def fail(self, e):
        """Report the failure, recover, close the open step; returns the exit status."""
        self.quiet()
        if isinstance(e, Refused):
            code, message, detail = str(e).split(":", 1)[0], str(e), e.detail
        elif isinstance(e, land.Interrupted):
            code, detail = "interrupted", ""
            message = f"interrupted: {signal.Signals(e.args[0]).name}"
        else:
            code, detail = STEPS[self.current or "S6"][2], ""
            message = f"{code}: {type(e).__name__}: {e}"
        status, did, problem = 1, [], None
        if code == "rollback_failed":
            status = 3
        elif self.landed:
            try:
                did, status = self.recover(), 2
            except BaseException as bad:
                status, problem = 3, str(bad)
        if status == 3:
            backup = self.synced or self.backup
            why = problem or message.removeprefix("rollback_failed: ")
            text = [f"rollback_failed: {why}", f"LIVE: {self.live}", f"BACKUP: {backup}", f"DIR: {self.repo}",
                    f"unsync: {shlex.join(self.unsync_argv(backup))}",
                    f"original error: {message}", detail]
        else:
            text = [message, detail, *(f"recovered: {x}" for x in did)]
        land.say("\n".join(t.rstrip() for t in text if t))
        if self.current:
            try:
                self.append(self.current, "end", {"status": "failed", "code": code, "message": message[:1000],
                                                  "exit_code": status, "recovery": did, "problem": problem},
                            "to_human" if status == 3 else "refuse")
            except OSError as bad:
                land.say(f"the decision record could not be written: {bad}")
        return status


def run(args):
    with land.signals() as quiet:
        handoff = Handoff(args, quiet)
        try:
            todo = handoff.check()
        except land.Interrupted as e:
            land.say(f"interrupted: {signal.Signals(e.args[0]).name}")
            return 1
        except Exception as e:
            text = str(e) if isinstance(e, Refused) else f"{type(e).__name__}: {e}"
            known = text.startswith(("precondition_failed:", "record_broken:"))
            land.say(text if known else f"precondition_failed: {text}")
            return 1
        if todo:
            try:
                handoff.steps()
            except BaseException as e:
                return handoff.fail(e)
        quiet()
        with contextlib.suppress(OSError, ValueError):
            print(f"{'handoff done' if todo else 'already done'}: run {handoff.run}\n"
                  f"start script: {handoff.start}\n"
                  f"backup: {(handoff.done('S7') or {}).get('backup')}\nNothing was started.", flush=True)
        return 0


class Parser(argparse.ArgumentParser):
    def error(self, message):  # exit status 1: 2 means "recovered"
        self.exit(1, f"precondition_failed: {message}\n{self.format_usage()}")


def main(argv=None):
    ap = Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    for name in ("--root", "--repo", "--live"):
        p.add_argument(name, required=True)
    p.add_argument("--host")
    p.add_argument("--backup", metavar="NEWDIR")
    p.add_argument("--timeout", type=land.seconds, default=1800)
    p.add_argument("--again", action="store_true", help="land a recovered run once more")
    p = sub.add_parser("verify-record")
    p.add_argument("--record", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "run":
        return run(args)
    try:
        found = read_record(args.record)
        need(found is not None, f"no record file {args.record}", "record_broken")
    except Refused as e:
        print(e, file=sys.stderr)
        return 1
    print(f"ok: {len(found[0])} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
