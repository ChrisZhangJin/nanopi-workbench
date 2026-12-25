#!/usr/bin/env python3
"""Land an adopted patch as one local commit on the current branch, or revert that commit; copy HEAD's workbench/
to a run directory, or undo that copy.

Usage: python3 -B land.py apply --ledger LEDGER --run RUN_ID --repo DIR --candidate SHA --test-cmd CMD [--timeout S]
       python3 -B land.py rollback --repo DIR --run RUN_ID
       python3 -B land.py sync --repo DIR --target DIR --runs DIR --backup DIR [--replace PATH]...
       python3 -B land.py unsync --target DIR --runs DIR --backup DIR

Run by the human on the host. The ledger is opened read-only (never through Ledger, which migrates tables).
`apply` tests the patched tree in a temporary clone and commits only that tree; CMD runs adopted code on the host
with no added isolation. Success prints one JSON line {commit, parent}. On a refusal stdout is empty, stderr starts
with an error code and the exit status is 1. Nothing is pushed. SIGTERM, SIGINT or SIGHUP during `apply` kills the
test process group, removes the temporary directory and exits 128+signum; a watcher process does that after SIGKILL.

`sync` and `unsync` print one JSON line and refuse in the same way. They stop and start no process. A failed or
signalled `sync` restores the target; after SIGKILL or power loss, `unsync` with the same backup does.
"""
import argparse, contextlib, errno, fcntl, hashlib, json, math, os, re, shlex, shutil, signal, sqlite3, stat
import subprocess, sys, tempfile, threading
sys.dont_write_bytecode = True
from urllib.parse import quote

import codetask

GIT_TIMEOUT = 300
TAIL = 4000
BACKUP_FORMAT = "wb-sync-backup-1"
MANIFEST = "manifest.json"
IDENTITY = {f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
            for key, value in (("NAME", "workbench"), ("EMAIL", "workbench@localhost"))}
# Cleans up after apply, on end-of-file of its stdin: also when apply was killed. argv: temp dir, name prefix.
# stdin lines: the test process group to kill, or 0 for none.
WATCHER = """
import os, shutil, signal, stat, sys, time
root, prefix = sys.argv[1:]
lines = sys.stdin.buffer.read().split(b"\\n")[:-1]
if lines and int(lines[-1]):
    try:
        os.killpg(int(lines[-1]), signal.SIGKILL)
    except OSError:
        pass
deadline = time.monotonic() + 45
while time.monotonic() < deadline:
    found = [os.path.join(root, n) for n in os.listdir(root) if n.startswith(prefix)]
    if not found:
        break
    for top in found:
        todo = [top]
        while todo:  # user-writable before removal; symlinks are not followed
            path = todo.pop()
            try:
                mode = os.lstat(path).st_mode
                if stat.S_ISDIR(mode):
                    os.chmod(path, stat.S_IMODE(mode) | 0o700)
                    with os.scandir(path) as entries:
                        todo += [e.path for e in entries if e.is_dir(follow_symlinks=False)]
            except OSError:
                pass
        shutil.rmtree(top, ignore_errors=True)
    time.sleep(0.2)
"""


class Refused(Exception):
    def __init__(self, code, msg, detail=""):
        super().__init__(f"{code}: {msg}")
        self.detail = detail


class Interrupted(BaseException):
    """A handled signal; BaseException so that the cleanup on the way out runs and nothing swallows it."""


@contextlib.contextmanager
def signals():
    """Turn SIGTERM, SIGINT and SIGHUP into Interrupted (main thread only); yields a function that mutes them."""
    old = {}

    def quiet():
        for s in old:
            signal.signal(s, lambda *_: None)  # not SIG_IGN, which children would inherit

    def stop(signum, frame):
        quiet()
        raise Interrupted(signum)

    try:
        if threading.current_thread() is threading.main_thread():
            for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                if signal.getsignal(s) not in (signal.SIG_IGN, None):  # ignored stays ignored (nohup)
                    old[s] = signal.getsignal(s)
                    signal.signal(s, stop)
        yield quiet
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


def tell(fd, group):
    """Tell the watcher which process group to kill (0: none)."""
    try:
        os.write(fd, b"%d\n" % group)
    except OSError:
        pass


@contextlib.contextmanager
def watcher(tempdir, prefix):
    """Run WATCHER; yields the write end of its pipe, which only this process holds."""
    read_end, write_end = os.pipe()
    proc = None
    try:
        try:
            env = {k: v for k, v in os.environ.items() if not k.startswith("WB_")}
            proc = subprocess.Popen([sys.executable, "-I", "-S", "-c", WATCHER, tempdir, prefix], cwd="/", env=env,
                                    stdin=read_end, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
        finally:
            os.close(read_end)
        yield write_end
    finally:
        os.close(write_end)
        if proc:
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def git(cwd, *args, code="commit_failed", stdin=None, env=None, ok=(0,)):
    """(exit status, stdout bytes). A status outside `ok`, a timeout or an OSError is a Refused with `code`."""
    env = {**codetask.git_env(), "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", **(env or {})}
    try:
        with subprocess.Popen(["git", *codetask.GIT_ID, *args], cwd=cwd, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE,
                              stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE) as proc:
            try:
                out, err = proc.communicate(stdin, timeout=GIT_TIMEOUT)
            except BaseException:
                proc.terminate()  # not kill: git removes its own lock files on SIGTERM
                try:
                    proc.communicate(timeout=10)
                finally:
                    proc.kill()
                raise
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(code, f"git {args[0]}: {e}")
    if proc.returncode not in ok:
        raise Refused(code, f"git {args[0]} failed: {err.decode('utf-8', 'replace').strip()[:500]}")
    return proc.returncode, out


def line(cwd, *args, **kw):
    return os.fsdecode(git(cwd, *args, **kw)[1]).rstrip("\n")


def read(ledger, run_id):
    """(patch, sha256, base commit or None, allowed_paths) of an adopted run, from one read transaction."""
    if not os.path.isfile(ledger):
        raise Refused("source_not_found", f"no ledger file {ledger}")
    db = None
    try:
        db = sqlite3.connect("file:" + quote(os.path.abspath(ledger)) + "?mode=ro", uri=True)
        db.execute("BEGIN")
        run = db.execute("SELECT state,spec FROM runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            raise Refused("source_not_found", f"no run {run_id} in {ledger}")

        def payloads(kind):  # latest first
            return [json.loads(p) for p, in db.execute(
                "SELECT payload FROM events WHERE run_id=? AND kind=? ORDER BY seq DESC", (run_id, kind))]

        adopted = payloads("adopted")
        if run[0] != "adopted" or not adopted:
            raise Refused("not_adopted", f"run {run_id} is {run[0]}")
        sha = adopted[0].get("candidate_sha256")
        patch = next((c.get("patch") for c in payloads("candidate_ready") if c.get("sha256") == sha), None)
        base = next((t.get("commit") for t in payloads("task_submitted")), None)
        return patch, sha, base, json.loads(run[1])["allowed_paths"]
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as e:
        raise Refused("source_not_found", f"cannot read {ledger} as a workbench ledger ({type(e).__name__})")
    finally:
        if db is not None:
            db.close()


def top_level(repo):
    top = line(repo, "rev-parse", "--show-toplevel", code="source_not_found")
    if os.path.realpath(top) != os.path.realpath(repo):
        raise Refused("source_not_found", f"{repo} is not the top level of a git work tree")
    return os.path.realpath(repo)


def branch_of(repo):
    ref = line(repo, "symbolic-ref", "-q", "HEAD", ok=(0, 1))
    if not ref:
        raise Refused("commit_failed", "HEAD is detached; check out a branch first")
    return ref


def check_clean(repo):
    if git(repo, "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none",
           code="repo_dirty")[1]:
        raise Refused("repo_dirty", "uncommitted changes or untracked files")
    entries = git(repo, "ls-files", "-v", "-z", code="repo_dirty")[1].split(b"\0")
    if any(e[:1].islower() or e[:1] == b"S" for e in entries):
        raise Refused("repo_dirty", "assume-unchanged or skip-worktree entries can hide edits")


def check_repo(repo, base, branch=None):
    if line(repo, "rev-parse", "--verify", "HEAD", code="base_mismatch") != base:
        raise Refused("base_mismatch", f"HEAD is not the run's base commit {base}")
    ref = branch_of(repo)
    if branch and ref != branch:
        raise Refused("base_mismatch", f"the current branch changed from {branch} to {ref}")
    check_clean(repo)
    return ref


def patched_copy(repo, tmp, base, patch, allowed_paths):
    """(copy root, tree id) of the base commit with the patch applied, in a clone under tmp."""
    copy = os.path.join(tmp, "copy")
    git(repo, "clone", "-q", "--shared", "--no-checkout", repo, copy, code="source_not_found")
    git(copy, "checkout", "-q", "--detach", base, code="source_not_found")
    git(copy, "remote", "remove", "origin", code="source_not_found")
    try:
        paths = codetask.validate_patch(patch, allowed_paths)
    except codetask.PatchError as e:
        raise Refused("patch_rejected", str(e))
    git(copy, "apply", "--index", "--whitespace=nowarn", stdin=patch.encode(), code="patch_rejected")
    out = git(copy, "diff", "--cached", "--name-only", "--no-renames", "-z", base, code="paths_mismatch")[1]
    changed = {os.fsdecode(p) for p in out.split(b"\0") if p}
    if changed != set(paths):
        raise Refused("paths_mismatch", f"git changed {sorted(changed)}, validate_patch listed {sorted(paths)}")
    return copy, line(copy, "write-tree", code="patch_rejected")


def run_tests(command, root, timeout, report=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("WB_", "GIT_"))}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            argv = shlex.split(command)
            if not argv:
                raise ValueError("empty command")
            proc = subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                    start_new_session=True,
                                    preexec_fn=None if report is None else lambda: tell(report, os.getpid()))
        except (OSError, ValueError) as e:
            if report is not None:
                tell(report, 0)  # a child that failed to exec has registered and is already reaped
            raise Refused("tests_failed", f"cannot run the test command: {e}")
        try:
            status = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            status = None
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # leftover children too
            except (ProcessLookupError, PermissionError):
                pass
            if report is not None:
                tell(report, 0)  # before the reap below, so that a reused id is never killed
            proc.wait()
        out.seek(0)
        err.seek(0)
        stdout, stderr = out.read(), err.read()
    ran = re.findall(rb"^Ran (\d+) tests? in ", stderr, re.M)
    if status == 0 and ran and int(ran[-1]) > 0:
        return
    why = (f"timed out after {timeout:g} s" if status is None else f"exit status {status}" if status else
           "no unittest summary with at least one test")
    raise Refused("tests_failed", why, "".join(t[-TAIL:].decode("utf-8", "replace") for t in (stdout, stderr)))


def changes_between(repo, old, new):
    """{path: (status, old mode, new mode, old id, new id)}"""
    fields = git(repo, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", old, new)[1].split(b"\0")
    changes = {}
    for meta, path in zip(fields[::2], fields[1::2]):
        old_mode, new_mode, old_id, new_id, status = meta.decode()[1:].split()
        changes[os.fsdecode(path)] = (status, old_mode, new_mode, old_id, new_id)
    return changes


def in_the_way(repo, changes):
    """Refuse when writing an added path would overwrite something; return the directories that will be new."""
    removed = {p for p, c in changes.items() if c[0] in "DT"}
    new_dirs = set()
    for path in (p for p, c in changes.items() if c[0] == "A"):
        parts = path.split("/")
        for i in range(1, len(parts)):
            prefix = "/".join(parts[:i])
            full = os.path.join(repo, prefix)
            if os.path.isdir(full) and not os.path.islink(full):
                continue
            if os.path.lexists(full) and prefix not in removed:
                raise Refused("commit_failed", f"{prefix} is in the way of the added {path}")
            new_dirs.update("/".join(parts[:j]) for j in range(i, len(parts)))
            break
        else:
            full = os.path.join(repo, path)
            if os.path.isdir(full) and not os.path.islink(full):  # a directory that this change turns into a file
                inside = [os.path.relpath(os.path.join(d, n), repo) for d, dirs, names in os.walk(full)
                          for n in names + [x for x in dirs if os.path.islink(os.path.join(d, x))]]
                if not inside or any(n not in removed for n in inside):
                    raise Refused("commit_failed", f"the added {path} already exists in the work tree")
            elif os.path.lexists(full):
                raise Refused("commit_failed", f"the added {path} already exists in the work tree")
    return new_dirs


def holds(repo, path, mode, oid, filemode):
    """Whether the work tree has this version of path (mode 000000: nothing there)."""
    full = os.path.join(repo, path)
    try:
        st = os.lstat(full)
    except (FileNotFoundError, NotADirectoryError):
        return mode == "000000"
    if stat.S_ISLNK(st.st_mode):
        return mode == "120000" and line(repo, "hash-object", "--no-filters", "--stdin",
                                         stdin=os.fsencode(os.readlink(full))) == oid
    if not stat.S_ISREG(st.st_mode) or mode not in ("100644", "100755"):
        return False
    if filemode and bool(st.st_mode & stat.S_IXUSR) != (mode == "100755"):
        return False
    return line(repo, "hash-object", f"--path={path}", "--", full) == oid


def blocked(repo, path):
    """Whether a parent of path is a symlink or not a directory, so path does not name something inside the tree."""
    parts = path.split("/")
    parents = (os.path.join(repo, *parts[:i]) for i in range(1, len(parts)))
    return any(os.path.lexists(p) and (os.path.islink(p) or not os.path.isdir(p)) for p in parents)


def put_back(repo, changes, new_dirs):
    """After a read-tree that failed before writing the index (still the old one): undo the files it did write.
    Content that is neither the old nor the new version is left alone; returns those paths."""
    filemode = line(repo, "config", "--bool", "core.filemode", ok=(0, 1)) != "false"
    left = []
    for path, (status, _, new_mode, _, new_id) in changes.items():
        if status == "A" and not blocked(repo, path) and os.path.lexists(os.path.join(repo, path)):
            if holds(repo, path, new_mode, new_id, filemode):
                os.remove(os.path.join(repo, path))
            elif not os.path.isdir(os.path.join(repo, path)):  # a directory: the old one, not yet replaced
                left.append(path)
    for directory in sorted(new_dirs, key=len, reverse=True):
        try:
            os.rmdir(os.path.join(repo, directory))
        except OSError:
            pass  # not created, or not empty
    for path, (status, old_mode, new_mode, old_id, new_id) in changes.items():
        if status == "A" or holds(repo, path, old_mode, old_id, filemode):
            continue
        absent = not os.path.lexists(os.path.join(repo, path))
        if blocked(repo, path) or not (absent or holds(repo, path, new_mode, new_id, filemode)):
            left.append(path)
        elif git(repo, "checkout-index", "-f", "--", path, ok=(0, 1, 128))[0]:
            left.append(path)  # keep going: the other paths can still be restored
    return left


def restore(repo, old, new, ref, changes, new_dirs):
    """Return "" once the repository is back at `old`, else a note for the error message."""
    try:
        if line(repo, "rev-parse", "--verify", ref) == new:
            git(repo, "update-ref", ref, old, new)
        if git(repo, "diff-index", "--cached", "--quiet", new, "--", ok=(0, 1))[0] == 0:  # the index was written
            git(repo, "update-index", "-q", "--refresh", ok=(0, 1))
            git(repo, "read-tree", "-m", "-u", new, old)
        else:
            left = put_back(repo, changes, new_dirs)
            if left:
                return f"; RESTORE INCOMPLETE, check by hand: {', '.join(left)}"
    except (Refused, OSError) as e:
        return f"; RESTORE FAILED, check the repository by hand: {e}"
    return ""


def commit(repo, old, tree, message, ref):
    """Commit `tree` on top of `old`, update index and work tree, then move `ref` from `old`; undo on failure."""
    new = line(repo, "commit-tree", tree, "-p", old, "-F", "-", stdin=message.encode(), env=IDENTITY)
    changes = changes_between(repo, old, new)
    new_dirs = in_the_way(repo, changes)
    git(repo, "update-index", "-q", "--refresh", ok=(0, 1))
    try:
        git(repo, "read-tree", "-m", "-u", old, new)
        git(repo, "update-ref", ref, new, old)
    except BaseException as e:
        note = restore(repo, old, new, ref, changes, new_dirs)
        if isinstance(e, Refused):
            raise Refused("commit_failed", str(e).removeprefix("commit_failed: ") + note)
        if note:
            print(f"commit_failed: interrupted{note}", file=sys.stderr)
        raise
    return {"commit": new, "parent": old}


def apply(args, landed=lambda: None):
    patch, sha, base, allowed_paths = read(args.ledger, args.run)
    if args.candidate != sha or not isinstance(patch, str) or codetask.sha256_text(patch) != sha:
        raise Refused("candidate_mismatch", "--candidate, the adopted sha256 and the patch text do not all agree")
    if not base:
        raise Refused("base_mismatch", "the run records no base commit")
    repo = top_level(args.repo)
    branch = check_repo(repo, base)
    tempdir, prefix = os.path.abspath(tempfile.gettempdir()), f"wb-land-{os.urandom(8).hex()}-"
    with watcher(tempdir, prefix) as report:  # started before the directory exists; waits for it after its removal
        with tempfile.TemporaryDirectory(prefix=prefix, dir=tempdir, ignore_cleanup_errors=True) as tmp:
            if os.path.commonpath([repo, os.path.realpath(tmp)]) == repo:
                raise Refused("commit_failed", f"the temporary directory {tmp} is inside the repository; set TMPDIR")
            copy, tree = patched_copy(repo, tmp, base, patch, allowed_paths)
            run_tests(args.test_cmd, copy, args.timeout, report)
            check_repo(repo, base, branch)
            index = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
            git(repo, "read-tree", base, env=index)
            git(repo, "apply", "--cached", "--whitespace=nowarn", stdin=patch.encode(), env=index)
            if line(repo, "write-tree", env=index) != tree:
                raise Refused("commit_failed", "the tree built in the repository differs from the tested tree")
            message = f"Land workbench run {args.run}\n\nWB-Run: {args.run}\nWB-Candidate: {sha}\n"
            result = commit(repo, base, tree, message, branch)
            landed()  # from here on a signal must not turn a landed commit into a failure
            return result


def rollback(args):
    repo = top_level(args.repo)
    head = line(repo, "rev-parse", "--verify", "HEAD", code="not_landed")
    header, _, message = os.fsdecode(git(repo, "cat-file", "commit", head, code="not_landed")[1]).partition("\n\n")
    parents = [h.split()[1] for h in header.split("\n") if h.startswith("parent ")]
    lines = message.split("\n")
    if len(parents) != 1 or f"WB-Run: {args.run}" not in lines or not any(
            x.startswith("WB-Candidate: ") for x in lines):
        raise Refused("not_landed", f"HEAD is not the commit that landed run {args.run}")
    branch = branch_of(repo)
    check_clean(repo)
    tree = line(repo, "rev-parse", "--verify", parents[0] + "^{tree}")
    message = f"Roll back workbench run {args.run}\n\nWB-Rollback-Run: {args.run}\nWB-Reverts: {head}\n"
    return commit(repo, head, tree, message, branch)


class Reported(Exception):
    """A failure that is already described on stderr."""


def say(text):
    """Print to stderr; a closed terminal (SIGHUP) must not stop a restore."""
    with contextlib.suppress(OSError, ValueError):
        print(text, file=sys.stderr, flush=True)


@contextlib.contextmanager
def recorded():
    """For sync/unsync: SIGTERM, SIGINT and SIGHUP are only recorded; yields check(), which raises Interrupted."""
    got, old = [], {}

    def check():
        if got:
            raise Interrupted(got[0])

    try:
        if threading.current_thread() is threading.main_thread():
            for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                if signal.getsignal(s) not in (signal.SIG_IGN, None):
                    old[s] = signal.signal(s, lambda signum, frame: got.append(signum))
        try:
            yield check
        except Refused:
            check()  # e.g. git was killed by the same signal
            raise
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


@contextlib.contextmanager
def locked(target):
    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("target_busy", f"another sync or unsync holds the lock on {target}")
        yield
    finally:
        os.close(fd)


def roots(args):
    """Real paths of --target and --runs."""
    target, runs = os.path.realpath(args.target), os.path.realpath(args.runs)
    if not os.path.isdir(target):
        raise Refused("target_unsafe", f"the target {target} is not an existing directory")
    if not os.path.isdir(runs):
        raise Refused("source_not_found", f"no runs directory {runs}")
    return target, runs


def backup_path(path):
    """--backup with its parent resolved; the last component is kept, so that a link there counts as existing."""
    head, name = os.path.split(path.rstrip("/") or "/")
    return os.path.join(os.path.realpath(head or "."), name)


def check_idle(runs):
    """Refuse when --runs or a direct subdirectory has a `pids` entry, or when that cannot be told."""
    path = runs
    try:
        with os.scandir(runs) as entries:
            found = [e.path for e in entries if e.is_dir()]
        for path in [runs, *sorted(found)]:
            try:
                os.lstat(os.path.join(path, "pids"))
            except (FileNotFoundError, NotADirectoryError):
                continue
            raise Refused("run_active", f"a run is not stopped: {path}")
    except OSError as e:
        raise Refused("run_active", f"cannot check {path}: {e}")


def safe_name(path):
    return isinstance(path, str) and "\0" not in path and all(x not in ("", ".", "..") for x in path.split("/"))


def slurp(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        return f.read()


def current(target, path):
    """(bytes, permission bits) of a target file, None if absent; anything else there is target_unsafe."""
    if blocked(target, path):
        raise Refused("target_unsafe", f"a parent of {path} is a symlink or not a directory")
    full = os.path.join(target, path)
    try:
        st = os.lstat(full)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise Refused("target_unsafe", f"{path} is not a regular file")
    return slurp(full), stat.S_IMODE(st.st_mode)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create(path, data, mode):
    """Write a new file with exactly these permission bits and make it durable; removed again on failure."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise


def temp_path(target, path, token, index):
    return os.path.join(target, os.path.dirname(path), f".wb-sync-{token}-{index}.tmp")


def replace_file(target, path, temp, data, mode, expected):
    """Atomically put (data, mode) at path, which must still be `expected` (see current())."""
    create(temp, data, mode)
    try:
        if current(target, path) != expected:
            raise Refused("local_changes", f"{path} changed meanwhile")
        os.replace(temp, os.path.join(target, path))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def head_files(repo, commit):
    """{path under workbench/: (executable, bytes)} of the commit, raw blobs."""
    out = git(repo, "ls-tree", "-r", "-z", "--full-tree", commit, "--", "workbench/", code="source_not_found")[1]
    entries = []
    for record in out.split(b"\0")[:-1]:
        meta, name = record.split(b"\t", 1)
        mode, _, oid = meta.split()
        path = os.fsdecode(name).removeprefix("workbench/")
        if mode not in (b"100644", b"100755") or not safe_name(path):
            raise Refused("target_unsafe", f"HEAD's workbench/{path} is not a plain file")
        entries.append((path, mode == b"100755", oid))
    if not entries:
        raise Refused("source_not_found", "HEAD has no files under workbench/")
    out = git(repo, "cat-file", "--batch", stdin=b"".join(e[2] + b"\n" for e in entries), code="sync_failed")[1]
    files, at = {}, 0
    for path, executable, oid in entries:
        end = out.index(b"\n", at)
        header = out[at:end].split()
        if header[:2] != [oid, b"blob"]:
            raise Refused("sync_failed", f"cannot read the blob of {path}")
        at = end + 1 + int(header[2])
        files[path] = (executable, out[end + 1:at])
        at += 1
    return files


def history(repo, commit):
    """{path under workbench/: ids of the file contents it had in the commit or any ancestor}"""
    out = git(repo, "log", "--full-history", "-m", "--diff-merges=separate", "--root", "--raw", "-z", "--no-renames",
              "--no-abbrev", "--no-show-signature", "--format=", commit, "--", "workbench/", code="sync_failed")[1]
    found, fields = {}, iter(out.split(b"\0"))
    for meta in fields:
        meta = meta.lstrip(b"\n")
        if not meta.startswith(b":"):
            continue
        old_mode, new_mode, old_id, new_id, _ = meta[1:].decode().split()
        ids = found.setdefault(os.fsdecode(next(fields)).removeprefix("workbench/"), set())
        ids.update(oid for mode, oid in ((old_mode, old_id), (new_mode, new_id))
                   if mode not in ("000000", "160000"))  # absent, or a submodule commit
    return found


def plan(target, head, past, replace):
    """(changes, stale): changes lists (path, original or None, new bytes, new mode) for every file to write."""
    umask = os.umask(0)
    os.umask(umask)
    changes, local = [], []
    for path, (executable, data) in sorted(head.items()):
        old = current(target, path)
        if old is None:
            changes.append((path, None, data, (0o755 if executable else 0o644) & ~umask))
            continue
        if old[0] == data and bool(old[1] & stat.S_IXUSR) == executable:
            continue
        if old[0] != data and path not in replace:
            ids = past.get(path, ())
            algorithm = hashlib.sha1 if any(len(i) == 40 for i in ids) else hashlib.sha256
            if algorithm(b"blob %d\0" % len(old[0]) + old[0]).hexdigest() not in ids:
                local.append(path)
        rw = old[1] & 0o666
        changes.append((path, old, data, rw | ((rw & 0o444) >> 2 if executable else 0)))
    if local:
        raise Refused("local_changes", f"not a version from history (see --replace): {', '.join(local)}")
    stale = []
    for path in sorted(set(past) - set(head)):
        if safe_name(path) and not blocked(target, path):
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                if not stat.S_ISDIR(os.lstat(os.path.join(target, path)).st_mode):
                    stale.append(path)
    return changes, stale


def build_backup(backup, manifest, originals, check):
    """Fill the new directory `backup`: the originals, then the manifest; all durable, its own entry included."""
    directories = [backup]

    def make(path):
        os.mkdir(path, 0o700)
        os.chmod(path, 0o700)  # whatever the umask
        directories.append(path)

    os.chmod(backup, 0o700)
    for path, data in originals.items():
        check()
        parts = ["files", *path.split("/")]
        for i in range(1, len(parts)):
            parent = os.path.join(backup, *parts[:i])
            if parent not in directories:
                make(parent)
        create(os.path.join(backup, *parts), data, 0o600)
    temp = os.path.join(backup, MANIFEST + ".tmp")
    create(temp, json.dumps(manifest).encode(), 0o600)
    os.rename(temp, os.path.join(backup, MANIFEST))
    for directory in reversed(directories):
        fsync_dir(directory)
    fsync_dir(os.path.dirname(backup))
    check()


def restore_target(target, manifest, originals):
    """Bring the target back to its state before the sync, judged by what the files hold now. Goes on after errors;
    returns (restored, removed, notes on what could not be restored)."""
    restored, removed, left = [], [], []
    token = manifest["token"]
    for index, entry in enumerate(manifest["files"]):
        path = entry["path"]
        try:
            if blocked(target, path):
                left.append(f"{path} (a parent is a symlink or not a directory)")
                continue
            temp = temp_path(target, path, token, index)
            if os.path.lexists(temp):
                os.unlink(temp)
            now = current(target, path)
            if "old_sha256" not in entry:
                if now is None:
                    continue
                if sha256(now[0]) == entry["new_sha256"]:
                    os.unlink(os.path.join(target, path))
                    removed.append(path)
                    continue
            else:
                old = (originals[path], entry["old_mode"])
                if now == old:
                    continue
                if now is not None and sha256(now[0]) in (entry["old_sha256"], entry["new_sha256"]):
                    replace_file(target, path, temp, *old, now)
                    restored.append(path)
                    continue
            left.append(f"{path} (changed by someone else)")
        except (OSError, Refused) as e:
            left.append(f"{path} ({e})")
    for directory in reversed(manifest["dirs"]):
        try:
            if not blocked(target, directory):
                os.rmdir(os.path.join(target, directory))
        except FileNotFoundError:
            pass
        except OSError as e:
            if e.errno != errno.ENOTEMPTY:
                left.append(f"{directory} ({e})")
    # all of them, not only those changed now: an earlier, killed run may not have got this far
    for directory in sorted({os.path.dirname(p) for p in [e["path"] for e in manifest["files"]] + manifest["dirs"]}):
        try:
            full = os.path.join(target, directory)
            if not (directory and blocked(target, directory + "/x")) and os.path.isdir(full):
                fsync_dir(full)
        except OSError as e:
            left.append(f"{directory or '.'} ({e})")
    return restored, removed, left


def sync(args, check):
    repo = top_level(args.repo)
    target, runs = roots(args)
    if os.path.commonpath([repo, target]) == repo:
        raise Refused("target_unsafe", f"the target {target} is inside the repository")
    with locked(target):
        check_idle(runs)
        commit = line(repo, "rev-parse", "--verify", "HEAD^{commit}", code="source_not_found")
        check_clean(repo)
        head = head_files(repo, commit)
        check()
        changes, stale = plan(target, head, history(repo, commit), set(args.replace))
        check()
        backup = backup_path(args.backup)
        if os.path.lexists(backup):
            raise Refused("backup_exists", f"{backup} exists")
        if not os.path.isdir(os.path.dirname(backup)) or any(
                os.path.commonpath([root, backup]) == root for root in (target, repo)):
            raise Refused("backup_unsafe", f"{backup} is inside the target or the repository, or has no parent")
        directories = set()
        for path, *_ in changes:
            parts = path.split("/")
            directories.update(d for d in ("/".join(parts[:i]) for i in range(1, len(parts)))
                               if not os.path.lexists(os.path.join(target, d)))
        files, originals = [], {}
        for path, old, data, mode in changes:
            files.append({"path": path, "new_sha256": sha256(data), "new_mode": mode})
            if old is None:
                files[-1]["added"] = True
            else:
                files[-1].update(old_sha256=sha256(old[0]), old_mode=old[1])
                originals[path] = old[0]
        manifest = {"format": BACKUP_FORMAT, "commit": commit, "target": target, "token": os.urandom(8).hex(),
                    "files": files, "dirs": sorted(directories)}
        try:
            os.mkdir(backup, 0o700)
        except FileExistsError:
            raise Refused("backup_exists", f"{backup} exists")
        try:
            build_backup(backup, manifest, originals, check)
            check_idle(runs)
        except BaseException:
            shutil.rmtree(backup, ignore_errors=True)  # the target is untouched
            raise
        try:
            for directory in manifest["dirs"]:
                check()
                if blocked(target, directory):
                    raise Refused("target_unsafe", f"a parent of {directory} is a symlink or not a directory")
                os.mkdir(os.path.join(target, directory))
            for index, (path, old, data, mode) in enumerate(changes):
                check()
                replace_file(target, path, temp_path(target, path, manifest["token"], index), data, mode, old)
            for directory in sorted({os.path.dirname(p) for p in [c[0] for c in changes] + manifest["dirs"]}):
                fsync_dir(os.path.join(target, directory))
            check()  # the last one: a later signal does not undo a finished sync
        except BaseException as e:
            signalled = isinstance(e, Interrupted)
            if not signalled:  # main() names the signal
                say(f"sync_failed: {e}")
            left = restore_target(target, manifest, originals)[2]
            if left:
                undo = shlex.join(["python3", "-B", os.path.abspath(__file__), "unsync", "--target", target,
                                   "--runs", runs, "--backup", backup])
                say(f"RESTORE INCOMPLETE: {', '.join(left)}\nThe backup is kept; after fixing the cause run: {undo}")
            else:
                say(f"the target is restored; the backup is kept at {backup}")
            if signalled or not isinstance(e, Exception):
                raise
            raise Reported
    return {"commit": commit, "written": [c[0] for c in changes], "stale": stale, "backup": backup}


def load_backup(backup, target):
    """(manifest, {path: original bytes}) of a complete backup made for this target."""
    try:
        manifest = json.loads(slurp(os.path.join(backup, MANIFEST)))
        if manifest["format"] != BACKUP_FORMAT or not re.fullmatch("[0-9a-f]+", manifest["token"]):
            raise ValueError("not a sync backup manifest")
        if manifest["target"] != target:
            raise Refused("target_unsafe", f"the backup was made for the target {manifest['target']}")
        files = manifest["files"]
        if not all(safe_name(p) for p in [e["path"] for e in files] + manifest["dirs"]):
            raise Refused("target_unsafe", "the manifest has a path that leaves the target")
        originals = {}
        for entry in files:
            str(entry["new_sha256"])
            if "old_sha256" in entry:
                data = slurp(os.path.join(backup, "files", entry["path"]))
                if sha256(data) != entry["old_sha256"] or not isinstance(entry["old_mode"], int):
                    raise ValueError(f"the original of {entry['path']} is damaged")
                originals[entry["path"]] = data
            elif entry["added"] is not True:
                raise ValueError("bad manifest entry")
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Refused("backup_incomplete", f"{backup}: {e}")
    return manifest, originals


def unsync(args, check):
    target, runs = roots(args)
    backup = backup_path(args.backup)
    with locked(target):
        check_idle(runs)
        manifest, originals = load_backup(backup, target)
        local = []
        for entry in manifest["files"]:  # everything is checked before the first write
            now = current(target, entry["path"])
            known = [entry["new_sha256"], entry.get("old_sha256")]
            if (now is None and "old_sha256" in entry) or (now is not None and sha256(now[0]) not in known):
                local.append(entry["path"])
        for directory in manifest["dirs"]:
            if blocked(target, directory + "/x") and os.path.lexists(os.path.join(target, directory)):
                raise Refused("target_unsafe", f"{directory} or a parent is a symlink or not a directory")
        if local:
            raise Refused("local_changes", f"changed since the sync: {', '.join(local)}")
        check_idle(runs)
        check()  # the last one: from here on unsync finishes
        restored, removed, left = restore_target(target, manifest, originals)
        if left:  # not a Refused: a recorded signal must not replace this message
            say(f"unsync_failed: could not restore: {', '.join(left)}")
            raise Reported
    return {"restored": restored, "removed": removed, "backup": backup}


def seconds(text):
    value = float(text)
    if not (math.isfinite(value) and 0 < value <= 1e9):
        raise argparse.ArgumentTypeError("must be a number of seconds > 0")
    return value


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("apply")
    for name in ("--ledger", "--run", "--repo", "--candidate", "--test-cmd"):
        p.add_argument(name, required=True)
    p.add_argument("--timeout", type=seconds, default=1800)
    p = sub.add_parser("rollback")
    p.add_argument("--repo", required=True)
    p.add_argument("--run", required=True)
    p = sub.add_parser("sync")
    for name in ("--repo", "--target", "--runs", "--backup"):
        p.add_argument(name, required=True)
    p.add_argument("--replace", action="append", default=[], metavar="PATH")
    p = sub.add_parser("unsync")
    for name in ("--target", "--runs", "--backup"):
        p.add_argument(name, required=True)
    args = ap.parse_args(argv)
    result = None
    try:
        mirror = {"sync": sync, "unsync": unsync}.get(args.cmd)
        with signals() if args.cmd == "apply" else recorded() if mirror else contextlib.nullcontext() as hook:
            result = (apply(args, hook) if args.cmd == "apply" else mirror(args, hook) if mirror
                      else rollback(args))
            print(json.dumps(result), flush=True)  # still inside: a signal after landing stays muted
    except Interrupted as e:
        text = f"interrupted by {signal.Signals(e.args[0]).name}"
        if args.cmd == "apply":
            print(text, file=sys.stderr)
        else:
            say(text)
        return 128 + e.args[0]
    except Reported:
        return 1
    except Refused as e:
        print(e, file=sys.stderr)
        if e.detail:
            print(e.detail, file=sys.stderr)
        return 1
    except OSError as e:
        if result is not None:
            raise  # printing the result failed: the commit exists, so this is not commit_failed
        code = {"sync": "sync_failed", "unsync": "unsync_failed"}.get(args.cmd, "commit_failed")
        print(f"{code}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
