#!/usr/bin/env python3
"""Keep two resident nanopi TUIs (E and V) working round after round: once the current run's next task is approved and
exported, hand it over (handoff_round.py), start the next run and point the TUIs' env files at it.

Usage: python3 -B resident_loop.py init --resident DIR --root ROOT
       python3 -B resident_loop.py run --resident DIR --repo DIR --live DIR [--once] [--interval SECONDS]
       python3 -B resident_loop.py reset --resident DIR

Run by the human on the host, from the LIVE copy: run.sh and the watch use the wb beside this file. init starts
nothing. Adoption and draft approval stay with the human, or with a delegate under monitored delegation; after a
delegate's decision nothing is handed over or started. Exit status: 0 done or nothing to do; 1 failed, busy,
failure_limit or an unreadable state; 128 + signal when interrupted (a running step goes on). Nothing is forced or
pushed. Steps are appended to DIR/loop-record.jsonl.
"""
import argparse, contextlib, datetime, fcntl, json, os, re, shlex, shutil, signal, sqlite3, subprocess, sys, tempfile
import time, urllib.parse, urllib.request
sys.dont_write_bytecode = True

import envfile
import wrapup
from handoff import ExportError
from resident_setup import SCRUB_NANOPI, SKILL, WB, watch_toml, write_private

HERE = os.path.dirname(os.path.realpath(__file__))
RECORD = "loop-record.jsonl"
ROLES = ("E", "V")
KEYS = ("WB_URL", "WB_TOKEN", "WB_WATCH_TOKEN")
DROP = ("WB_URL", "WB_TOKEN", "WB_WATCH_TOKEN", "WB_ENV_FILE", "WB_ADMIN_TOKEN", "WB_LARK_WEBHOOK_URL")
LIMIT = 3  # failed steps of one run before the loop refuses to go on
STEP_WAIT_S, CONFIRM_S, REQUEST_S = 25, 15, 3

step_child = None  # pid of the running handoff or start


class LoopError(Exception):
    """Something cannot be read or used. Not counted."""


def need(ok, detail):
    if not ok:
        raise LoopError(detail)


def say(text):
    print(text, file=sys.stderr, flush=True)


def interrupted(signum, _frame):
    if step_child:
        os.write(2, f"interrupted: the step goes on (pid {step_child}); run again later\n".encode())
    sys.exit(128 + signum)


def read_json(path, *keys):
    """A JSON object holding a non-empty string under each of `keys`."""
    try:
        with open(path, "rb") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise LoopError(f"cannot read {path} ({type(e).__name__})")
    need(isinstance(data, dict) and all(isinstance(data.get(k), str) and data[k] for k in keys),
         f"{path} lacks {' or '.join(keys)}")
    return data


def delegate_decided(ledger, run):
    """True when the run's adoption, or the approval of its draft, was made by the delegate."""
    try:
        db = sqlite3.connect("file:" + urllib.parse.quote(ledger) + "?mode=ro", uri=True)
        try:
            adopted = db.execute("SELECT actor FROM events WHERE run_id=? AND kind='adopted' ORDER BY seq DESC LIMIT 1",
                                 (run,)).fetchone()
            approved = db.execute("SELECT payload FROM wrapup_events WHERE run_id=? AND op='approve' "
                                  "ORDER BY seq DESC LIMIT 1", (run,)).fetchone()
        finally:
            db.close()
        return bool(adopted and adopted[0] == "delegate" or
                    approved and json.loads(approved[0]).get("decided_by") == "delegate")
    except (sqlite3.Error, ValueError, AttributeError) as e:
        raise LoopError(f"cannot read who decided from {ledger} ({type(e).__name__})")


def load_envs(root):
    return {role: envfile.load(os.path.join(root, "env", role + ".env"), KEYS) for role in ROLES}


def env_text(values):
    return "".join(f"{k}={shlex.quote(values[k])}\n" for k in KEYS)


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace(path, text):
    """Atomically put a new mode 600 file at path."""
    temp = path + ".tmp"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(temp)  # left by a killed loop
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(fd, 0o600)
        f.write(text)
        f.flush()
        os.fsync(fd)
    os.replace(temp, path)
    fsync_dir(os.path.dirname(path))


def init(args):
    root = os.path.realpath(args.root)
    run = read_json(os.path.join(root, "pids"), "run")["run"]
    need(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", run), "the run id is not a safe file name")
    envs = load_envs(root)
    try:
        os.mkdir(args.resident, 0o700)  # fails on anything already there, dangling links included
    except FileExistsError:
        raise LoopError(f"{args.resident} already exists")
    try:
        top = os.path.realpath(args.resident)
        os.chmod(top, 0o700)
        for role in ROLES:
            home = os.path.join(top, role)
            env_file, script = os.path.join(home, "wb.env"), os.path.join(home, "run.sh")
            os.makedirs(os.path.join(home, ".nanopi"))
            replace(env_file, env_text(envs[role]))
            with open(os.path.join(home, ".nanopi", "config.toml"), "w") as f:
                f.write(watch_toml(f"{shlex.quote(WB)} inbox --watch"))
            with open(script, "w") as f:
                f.write(f"#!/usr/bin/env bash\ncd {shlex.quote(home)} || exit 1\n"
                        f"export WB_ENV_FILE={shlex.quote(env_file)}\n"
                        f"export PATH={shlex.quote(os.path.dirname(WB))}:\"$PATH\"\n"
                        f"unset {' '.join((*SCRUB_NANOPI, 'WB_URL', 'WB_TOKEN', 'WB_WATCH_TOKEN'))}\n"
                        f"exec nanopi -a --skill {shlex.quote(SKILL)} -S -C \"$@\"\n")
            os.chmod(script, 0o755)
        write_private(os.path.join(top, "step.lock"), "")
        replace(os.path.join(top, "current"), json.dumps({"run": run, "root": root}) + "\n")
    except BaseException:
        shutil.rmtree(args.resident, ignore_errors=True)
        raise
    for role in ROLES:
        print(os.path.join(top, role, "run.sh"))
    return 0


def lock_resident(top):
    """One loop per DIR. The descriptor is not inheritable and stays open until the process exits."""
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise LoopError(f"busy: another loop holds {top}")


class Loop:
    def __init__(self, top, repo=None, live=None):
        self.top, self.repo, self.live = top, repo, live
        self.record = os.path.join(top, RECORD)
        self.said = None  # the last idle status printed

    # ---- the record ----

    def rows(self):
        try:
            with open(self.record, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            return []
        rows = []
        for number, text in enumerate(data.split(b"\n"), 1):
            if not text:
                continue
            try:
                row = json.loads(text)
                if not isinstance(row, dict):
                    raise ValueError
                rows.append(row)
            except ValueError:
                say(f"note: {self.record} line {number} cannot be parsed; skipped")
        return rows

    def append(self, event, run, step=None, **more):
        row = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "event": event,
               **({"step": step} if step else {}), "run": run, **more}
        data = (json.dumps(row) + "\n").encode()
        created = not os.path.lexists(self.record)
        fd = os.open(self.record, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                data = b"\n" + data  # a torn line stays a line of its own
            if os.write(fd, data) != len(data):
                raise OSError("short write to the loop record")
            os.fsync(fd)
        finally:
            os.close(fd)
        if created:
            fsync_dir(self.top)

    def end(self, run, step, error=None, **more):
        result = {"result": "failed", "error": error} if error else {"result": "ok"}
        self.append("end", run, step, **result, **more)

    def fail(self, run, step, code, detail, **more):
        say(f"{code}: {detail}")
        self.end(run, step, error=code, **more)
        return 1

    # ---- locks and children ----

    @contextlib.contextmanager
    def step_lock(self):
        """Yield the descriptor of the step lock, or None if a child of an earlier loop still holds it."""
        fd = os.open(os.path.join(self.top, "step.lock"), os.O_RDWR)
        try:
            deadline = time.monotonic() + STEP_WAIT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        say("busy: a step of an earlier loop is still running")
                        yield None
                        return
                    time.sleep(0.1)
            yield fd
        finally:
            os.close(fd)  # no unlock here: a child that is still running keeps the lock

    def child(self, argv, lock):
        """(exit status, stderr). Never timed out or killed; files, not pipes, so that it survives this process."""
        global step_child
        env = {k: v for k, v in os.environ.items() if not k.startswith("NANOPI_") and k not in DROP}
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                    start_new_session=True, pass_fds=(lock,))
            step_child = proc.pid
            status = proc.wait()
            step_child = None
            fcntl.flock(lock, fcntl.LOCK_UN)  # the step is over, even if it left a process holding the descriptor
            err.seek(0)
            text = err.read().decode("utf-8", "replace")
        if status:
            sys.stderr.write(text)
        return status, text

    def step(self, run, name, argv, lock):
        """Run one child and record its start and, on failure, its end. The exit status."""
        self.append("start", run, name)
        status, err = self.child(argv, lock)
        if status:
            found = re.match(r"([a-z_]+):", err)
            self.end(run, name, error=found[1] if found else name + "_failed", exit_code=status)
        return status

    # ---- one check ----

    def active(self, current):
        """{root: run id} of the runs beside the current one that have a pids file."""
        found = {}
        with os.scandir(os.path.dirname(current["root"])) as entries:
            for entry in entries:
                pids = os.path.join(entry.path, "pids")
                if entry.is_dir(follow_symlinks=False) and os.path.lexists(pids):
                    run = read_json(pids, "run")["run"]
                    if run != current["run"]:
                        found[entry.path] = run
        return found

    def scan(self, current, step):
        """active(), or None after recording why the runs could not be scanned."""
        try:
            return self.active(current)
        except (LoopError, OSError) as e:
            self.fail(current["run"], step, "scan_failed", str(e))
            return None

    def idle(self, run, status):
        text = f"run {run}: wrap-up {status}; nothing to do"
        if text != self.said:
            print(text, flush=True)
            self.said = text

    def handed_over(self, run):
        """The ok end row of the run's handoff, else None."""
        want = ("end", "handoff", "ok", run)
        return next((r for r in reversed(self.rows())
                     if (r.get("event"), r.get("step"), r.get("result"), r.get("run")) == want), None)

    def check(self):
        """0 nothing to do or switched, 1 failed or busy; None when the failure limit ends the loop."""
        current = read_json(os.path.join(self.top, "current"), "run", "root")
        run, root = current["run"], current["root"]
        rows = self.rows()
        resets = [i for i, r in enumerate(rows) if r.get("event") == "reset"]
        failed = sum(r.get("event") == "end" and r.get("result") == "failed" and r.get("run") == run
                     for r in rows[resets[-1] + 1 if resets else 0:])
        if failed >= LIMIT:
            command = [sys.executable, "-B", os.path.abspath(__file__), "reset", "--resident", self.top]
            say(f"failure_limit: {failed} failed steps for run {run}; fix the cause, then: {shlex.join(command)}")
            return None
        status = wrapup.read(os.path.join(root, "ledger.sqlite"), run).get("status", "none")
        exported = all(os.path.isfile(p) and not os.path.islink(p) for p in
                       (os.path.join(root, "next-task", n) for n in ("TASK.next.md", "bundle.json")))
        if status == "approved" and delegate_decided(os.path.join(root, "ledger.sqlite"), run):
            text = (f"delegate_decided: run {run}: the delegate adopted or approved, so nothing is handed over or "
                    f"started; to go on, run handoff_round.py or land.py yourself"
                    + ("" if exported else "; the approved draft is not exported yet: run wrapup.py export first"))
            if text != self.said:
                print(text, flush=True)
                self.said = text
            return 0
        if status != "approved" or not exported:
            self.idle(run, "approved but not exported" if status == "approved" else status)
            return 0
        self.said = None

        if not self.handed_over(run):
            with self.step_lock() as lock:
                if lock is None:
                    return 1
                if self.step(run, "handoff", [sys.executable, "-B", os.path.join(HERE, "handoff_round.py"), "run",
                                              "--root", root, "--repo", self.repo, "--live", self.live], lock):
                    return 1
                # these runs exist before the loop has started anything: none of them is ever the new run
                found = self.scan(current, "handoff")
                if found is None:
                    return 1
                self.end(run, "handoff", exit_code=0, others=sorted(found.values()))
        others = (self.handed_over(run) or {}).get("others")
        need(isinstance(others, list), "the record's handoff row is unusable")

        def new_runs():
            found = self.scan(current, "start")
            return None if found is None else {path: i for path, i in found.items() if i not in others}

        with self.step_lock() as lock:
            if lock is None:
                return 1
            new = new_runs()
            if new == {}:
                script = os.path.join(os.path.dirname(root), f"next-start-{run}.sh")
                if self.step(run, "start", ["bash", script], lock):
                    return 1
                new = new_runs()
                if new == {}:
                    return self.fail(run, "start", "no_new_run", "the start script made no new run", exit_code=0)
                if new is not None:
                    self.end(run, "start", exit_code=0)
        if new is None:
            return 1
        if len(new) > 1:
            return self.fail(run, "confirm", "run_ambiguous", f"more than one new run: {', '.join(sorted(new))}")
        [(path, new_run)] = new.items()
        path = os.path.realpath(path)
        envs, why = self.confirm(path)
        if not envs:
            return self.fail(run, "confirm", "new_run_unconfirmed", f"{path}: {why}")
        for role in ROLES:
            replace(os.path.join(self.top, role, "wb.env"), env_text(envs[role]))
        replace(os.path.join(self.top, "current"), json.dumps({"run": new_run, "root": path}) + "\n")
        self.end(run, "switch")
        print(f"switched from run {run} to run {new_run} ({path})", flush=True)
        return 0

    def confirm(self, root):
        """(env values, None) once both roles' watch tokens get a 200, else (None, the last problem)."""
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
        deadline, why = time.monotonic() + CONFIRM_S, "no answer"
        while time.monotonic() < deadline:
            try:
                envs = load_envs(root)
                for role in ROLES:
                    request = urllib.request.Request(
                        envs[role]["WB_URL"].rstrip("/") + "/inbox/summary",
                        headers={"Authorization": f"Bearer {envs[role]['WB_WATCH_TOKEN']}"})
                    left = max(0.1, min(REQUEST_S, deadline - time.monotonic()))
                    with opener.open(request, timeout=left) as reply:
                        need(reply.status == 200, "not 200")
                return envs, None
            except envfile.EnvFileError as e:
                why = str(e)
            except Exception as e:  # the text of an error may repeat what was sent: name the type only
                why = f"the server did not answer 200 ({type(e).__name__})"
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        return None, why

    def run(self, once, interval):
        while True:
            try:
                status = self.check()
            except (LoopError, ExportError, OSError, ValueError) as e:
                say(f"error: {e}")
                status = 1
            if status is None:
                return 1
            if once:
                return status
            time.sleep(interval)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("init", "run", "reset"):
        p = sub.add_parser(name)
        p.add_argument("--resident", required=True)
        if name == "init":
            p.add_argument("--root", required=True)
        if name == "run":
            p.add_argument("--repo", required=True)
            p.add_argument("--live", required=True)
            p.add_argument("--once", action="store_true", help="one check, then exit")
            p.add_argument("--interval", type=float, default=30, help="seconds between checks (default 30)")
    args = ap.parse_args(argv)
    if args.cmd == "run" and not 0 < args.interval <= 86400:
        ap.error("--interval must be above 0 and at most 86400")
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, interrupted)
    try:
        if args.cmd == "init":
            return init(args)
        top = os.path.realpath(args.resident)
        need(os.path.isdir(top), f"{top} is not a resident directory")
        lock_resident(top)
        need(os.path.lexists(os.path.join(top, "current")), f"{top} is not a resident directory (no current)")
        if args.cmd == "run":
            return Loop(top, os.path.abspath(args.repo), os.path.abspath(args.live)).run(args.once, args.interval)
        run = None
        with contextlib.suppress(LoopError):
            run = read_json(os.path.join(top, "current"), "run")["run"]
        Loop(top).append("reset", run)
        return 0
    except LoopError as e:
        say(str(e) if str(e).startswith("busy:") else f"error: {e}")
    except (envfile.EnvFileError, OSError) as e:
        say(f"error: {e}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
