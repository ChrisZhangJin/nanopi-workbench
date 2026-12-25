#!/usr/bin/env python3
"""Land an adopted patch as one local commit on the current branch, or revert that commit.

Usage: python3 -B land.py apply --ledger LEDGER --run RUN_ID --repo DIR --candidate SHA --test-cmd CMD [--timeout S]
       python3 -B land.py rollback --repo DIR --run RUN_ID

Run by the human on the host. The ledger is opened read-only (never through Ledger, which migrates tables).
`apply` tests the patched tree in a temporary clone and commits only that tree; CMD runs adopted code on the host
with no added isolation. Success prints one JSON line {commit, parent}. On a refusal stdout is empty, stderr starts
with an error code and the exit status is 1. Nothing is pushed. SIGTERM, SIGINT or SIGHUP during `apply` kills the
test process group, removes the temporary directory and exits 128+signum; a watcher process does that after SIGKILL.
"""
import argparse, contextlib, json, math, os, re, shlex, signal, sqlite3, stat, subprocess, sys, tempfile, threading
sys.dont_write_bytecode = True
from urllib.parse import quote

import codetask

GIT_TIMEOUT = 300
TAIL = 4000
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
    args = ap.parse_args(argv)
    result = None
    try:
        with signals() if args.cmd == "apply" else contextlib.nullcontext() as quiet:
            result = apply(args, quiet) if args.cmd == "apply" else rollback(args)
            print(json.dumps(result), flush=True)  # still inside: a signal after landing stays muted
    except Interrupted as e:
        print(f"interrupted by {signal.Signals(e.args[0]).name}", file=sys.stderr)
        return 128 + e.args[0]
    except Refused as e:
        print(e, file=sys.stderr)
        if e.detail:
            print(e.detail, file=sys.stderr)
        return 1
    except OSError as e:
        if result is not None:
            raise  # printing the result failed: the commit exists, so this is not commit_failed
        print(f"commit_failed: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
