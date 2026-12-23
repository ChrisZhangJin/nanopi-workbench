"""Code-task helpers shared by the server, `wb` and the trusted runner (stdlib only).

File maps are {relative_path: utf-8 text}. Their sha256 is over a canonical JSON encoding. Patches are git-style
unified diffs, validated by static path checks plus `git apply --check` on a temp copy of the base snapshot.
Nothing here executes candidate code: `git apply` only rewrites files.
"""
import ast, hashlib, json, os, re, subprocess, tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
REPO_CAP = 256 * 1024          # base snapshot, total bytes (default; a fixture may raise it)
REPO_CAP_MAX = 8 * 1024 * 1024  # hard maximum for a fixture's limits.snapshot_bytes
SOURCE_RAW_MAX = 64 * 1024 * 1024  # git source: all blobs together, skipped binaries included
# runner settings a fixture (admin-owned) may raise: name -> (default, hard maximum)
RUNNER_LIMITS = {"timeout_s": (60, 600), "memory_mb": (256, 2048), "tmpfs_mb": (16, 512)}
RUNNER_IMAGES = ("python:3.11-slim", "wb-runner-git:local")  # images a fixture may select
ACCEPTANCE_CAP = 256 * 1024    # public + private test files, total bytes
PATCH_CAP = 128 * 1024         # one candidate diff
MAX_FILES = 200
TESTS_DIR = "tests/"           # where `wb checkout` puts public tests; patches may never touch it
ACCEPTANCE_KEY = re.compile(r"^test_[A-Za-z0-9_]+\.py$")  # acceptance keys: bare file names only
FIXTURE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PLACEHOLDER_MARK = "WB-TASK-PLACEHOLDER"  # a TASK.md carrying this is not a real task; wb-start.sh refuses it
GIT_ID = ["-c", "user.name=workbench", "-c", "user.email=workbench@localhost", "-c", "commit.gpgsign=false",
          # these two default to files under ~/.config/git even without a user config
          "-c", f"core.attributesFile={os.devnull}", "-c", f"core.excludesFile={os.devnull}"]


class PatchError(ValueError):
    pass


def sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def files_sha256(files):
    return sha256_text(json.dumps(files, sort_keys=True, separators=(",", ":")))


def snapshot_sha256(files, exec_paths=()):
    """Base snapshot hash. Without executable files it equals files_sha256, so older snapshots keep their hash."""
    if not exec_paths:
        return files_sha256(files)
    return sha256_text(json.dumps({"exec": sorted(exec_paths), "files": files}, sort_keys=True,
                                  separators=(",", ":")))


def _bounded_int(value, low, high, what):
    if type(value) is not int or not low <= value <= high:
        raise PatchError(f"{what} must be an integer in {low}..{high}, got {value!r}")
    return value


def snapshot_cap(value=None):
    return REPO_CAP if value is None else _bounded_int(value, REPO_CAP, REPO_CAP_MAX, "snapshot_bytes")


def runner_config(raw):
    """Validate per-fixture runner settings {image, python_path, timeout_s, memory_mb, tmpfs_mb}; all optional.
    Used when a fixture is loaded and again by the runner."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PatchError("runner settings must be an object")
    out = {}
    for key, value in raw.items():
        if key == "image":
            if value not in RUNNER_IMAGES:
                raise PatchError(f"image {value!r} is not allowed; use one of {list(RUNNER_IMAGES)}")
        elif key == "python_path":
            if not isinstance(value, list) or not value:
                raise PatchError("python_path must be a non-empty list of snapshot directories")
            for d in value:
                if d != ".":
                    check_rel_path(d)
                    if ":" in d:
                        raise PatchError(f"python_path entry {d!r} contains ':'")
        elif key in RUNNER_LIMITS:
            _bounded_int(value, *RUNNER_LIMITS[key], key)
        else:
            raise PatchError(f"unknown runner setting {key!r}")
        out[key] = value
    return out


def check_rel_path(path):
    """A safe relative POSIX path: no absolute, no '..', no backslash, no empty/dot parts, no .git."""
    if not isinstance(path, str) or not path or len(path) > 255:
        raise PatchError(f"bad path {path!r}")
    if path.startswith("/") or "\\" in path or "\0" in path or path.startswith("~"):
        raise PatchError(f"absolute or unsafe path {path!r}")
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise PatchError(f"path {path!r} has empty, '.' or '..' components")
    if parts[0] == ".git" or ".git" in parts:
        raise PatchError(f"path {path!r} touches .git")
    return path


def check_file_map(files, cap, what):
    """Validate {path: text} with a total size cap; returns the total byte size."""
    if not isinstance(files, dict) or not files:
        raise PatchError(f"{what}: files must be a non-empty object")
    if len(files) > MAX_FILES:
        raise PatchError(f"{what}: more than {MAX_FILES} files")
    total = 0
    for path, text in files.items():
        check_rel_path(path)
        if not isinstance(text, str):
            raise PatchError(f"{what}: {path} content must be text")
        total += len(text.encode())
    if total > cap:
        raise PatchError(f"{what}: {total} bytes exceeds cap {cap}")
    return total


def read_tree(root, cap):
    files = {}
    for dirpath, dirnames, names in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ("__pycache__", ".git"))
        for name in sorted(names):
            full = os.path.join(dirpath, name)
            if name.endswith(".pyc") or os.path.islink(full):
                continue
            with open(full, encoding="utf-8") as f:
                files[os.path.relpath(full, root).replace(os.sep, "/")] = f.read()
    check_file_map(files, cap, root)
    return files


def _source_git(repo, *args, stdin=None):
    """Read-only git plumbing (rev-parse, ls-tree, cat-file) on a source repo; returns stdout bytes."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0",
               GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:  # safe.directory: the repo may belong to another uid; it is named by the admin-owned fixture
        proc = subprocess.run(["git", "-c", f"safe.directory={repo}", "-C", repo, *args], input=stdin,
                              capture_output=True, env=env, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PatchError(f"git source {repo}: {e}")
    if proc.returncode != 0:
        raise PatchError(f"git source {repo}: git {args[0]} failed: "
                         f"{proc.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return proc.stdout


def read_git_source(repo, ref, cap):
    """Tracked text files of `ref` in a local repo. Returns (commit, files, exec_paths, skipped); binaries,
    symlinks and submodules are skipped and listed. The working tree is never read."""
    if not os.path.isdir(repo):
        raise PatchError(f"git source {repo} is not a directory")
    if not isinstance(ref, str) or not ref or ref.startswith("-"):
        raise PatchError(f"bad git ref {ref!r}")
    commit = _source_git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    blobs, skipped, raw = [], [], 0
    for rec in _source_git(repo, "ls-tree", "-r", "-z", "-l", "--full-tree", commit).split(b"\0"):
        if not rec:
            continue
        meta, _, name = rec.partition(b"\t")
        mode, kind, oid, size = meta.decode().split()
        try:
            path = name.decode("utf-8")
        except UnicodeDecodeError:
            raise PatchError(f"git source: file name {name!r} is not utf-8")
        if kind != "blob" or mode == "120000":
            skipped.append({"path": path, "reason": "submodule" if kind != "blob" else "symlink"})
            continue
        check_rel_path(path)
        if (path + "/").startswith(TESTS_DIR):
            raise PatchError(f"git source: {path} collides with {TESTS_DIR}, where acceptance tests go")
        raw += int(size)
        blobs.append((path, mode, oid))
    if raw > SOURCE_RAW_MAX:
        raise PatchError(f"git source: {raw} bytes of blobs exceeds {SOURCE_RAW_MAX}")
    out = _source_git(repo, "cat-file", "--batch", stdin="".join(o + "\n" for _, _, o in blobs).encode())
    files, exec_paths, pos = {}, [], 0
    for path, mode, oid in blobs:
        end = out.index(b"\n", pos)
        size = int(out[pos:end].split()[2])
        data, pos = out[end + 1:end + 1 + size], end + 2 + size
        try:
            text = None if b"\0" in data else data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None:
            skipped.append({"path": path, "reason": "binary"})
            continue
        files[path] = text
        if mode == "100755":
            exec_paths.append(path)
    check_file_map(files, cap, f"git source {repo}")
    return commit, files, sorted(exec_paths), skipped


def load_fixture(name):
    """Base snapshot + task text + allowed dirs of fixtures/<name> (server side, admin-created runs)."""
    if not isinstance(name, str) or not FIXTURE_NAME.match(name):
        raise PatchError("bad fixture name")
    root = os.path.join(FIXTURES, name)
    repo_dir = os.path.join(root, "repo")
    meta = {}
    if os.path.isfile(os.path.join(root, "fixture.json")):
        with open(os.path.join(root, "fixture.json"), encoding="utf-8") as f:
            meta = json.load(f)
        if not isinstance(meta, dict):
            raise PatchError("fixture.json must be an object")
    source = meta.get("source")
    if source is None and not os.path.isdir(repo_dir):
        raise PatchError(f"unknown fixture {name}")
    with open(os.path.join(root, "TASK.md"), encoding="utf-8") as f:
        task = f.read()
    limits = meta.get("limits", {})
    if not isinstance(limits, dict):
        raise PatchError("limits must be an object")
    limits = dict(limits)
    cap_raw = limits.pop("snapshot_bytes", None)
    cap = snapshot_cap(cap_raw)
    unknown = sorted(set(limits) - set(RUNNER_LIMITS))
    if unknown:
        raise PatchError(f"unknown limits {unknown}")
    for key in ("image", "python_path"):
        if key in meta:
            limits[key] = meta[key]
    runner = runner_config(limits)
    extra = {}
    if source is None:
        files, exec_paths = read_tree(repo_dir, cap), []
    else:
        if os.path.isdir(repo_dir):
            raise PatchError("fixture declares both a git source and repo/")
        if not isinstance(source, dict) or not isinstance(source.get("git"), str) or set(source) - {"git", "ref"}:
            raise PatchError('source must be {"git": "<local repo path>", "ref": "<optional ref>"}')
        path = os.path.realpath(os.path.join(root, source["git"]))
        commit, files, exec_paths, skipped = read_git_source(path, source.get("ref", "HEAD"), cap)
        extra = {"commit": commit, "exec": exec_paths, "skipped": skipped}
    if cap_raw is not None:
        extra["snapshot_cap"] = cap
    if runner:
        extra["runner"] = runner
    allowed = [check_rel_path(p.rstrip("/")) + "/" for p in meta["allowed_paths"]]
    return {"fixture": name, "task": task, "files": files, "sha256": snapshot_sha256(files, exec_paths),
            "allowed_paths": allowed, "test_cmd": meta.get("test_cmd", ""), **extra}


def fixture_acceptance(name):
    """The fixture's acceptance as an acceptance_frozen payload (what a scripted V freezes)."""
    root = os.path.join(FIXTURES, name, "acceptance")
    return {"public": {"files": read_tree(os.path.join(root, "public"), ACCEPTANCE_CAP)},
            "private": {"files": read_tree(os.path.join(root, "private"), ACCEPTANCE_CAP)},
            "pass_rule": "all suites pass"}


def check_acceptance_key(path, half):
    """Acceptance keys are bare file names (test_*.py) with no directory part; `tests/` is added automatically."""
    if not isinstance(path, str) or not ACCEPTANCE_KEY.fullmatch(path):
        raise PatchError(f"acceptance.{half}: key {path!r} is not allowed; use a bare file name matching "
                         f"test_[A-Za-z0-9_]+.py (e.g. test_words.py), no directory part: tests/ is added "
                         f"automatically by wb checkout and the runner")


def _is_testcase_base(node):
    return (isinstance(node, ast.Name) and node.id == "TestCase") or \
        (isinstance(node, ast.Attribute) and node.attr == "TestCase")


def static_test_counts(files, what):
    """Fallback discovery without docker (ast only, nothing executed): every file must define a class deriving from
    TestCase with at least one test_ method. Returns the total number of test_ methods."""
    total = 0
    for path, text in sorted(files.items()):
        try:
            tree = ast.parse(text, filename=path)
        except SyntaxError as e:
            raise PatchError(f"{what}: {path} does not parse (line {e.lineno}: {e.msg})")
        n = 0
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and any(_is_testcase_base(b) for b in node.bases):
                n += sum(1 for f in node.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and f.name.startswith("test_"))
        if n == 0:
            raise PatchError(f"acceptance discovery (static): {what} file {path} defines no TestCase class "
                             f"with a test_ method, so no test would run")
        total += n
    return total


def normalize_acceptance(payload):
    """Validate a code-run acceptance payload; returns (public, private) with sha256 added."""
    parts = {}
    total = 0
    for half in ("public", "private"):
        part = payload.get(half)
        if not isinstance(part, dict):
            raise PatchError(f"acceptance needs a {half} object")
        files = part.get("files")
        total += check_file_map(files, ACCEPTANCE_CAP, f"acceptance.{half}")
        for path in files:
            check_acceptance_key(path, half)
        parts[half] = {"files": files, "sha256": files_sha256(files)}
    collide = sorted(set(parts["public"]["files"]) & set(parts["private"]["files"]))
    if collide:
        raise PatchError(f"acceptance: private key {collide[0]!r} equals a public key; names must be distinct")
    if total > ACCEPTANCE_CAP:
        raise PatchError(f"acceptance: {total} bytes exceeds cap {ACCEPTANCE_CAP}")
    if payload.get("pass_rule", "all suites pass") != "all suites pass":
        raise PatchError("pass_rule must be 'all suites pass'")
    parts["public"]["pass_rule"] = "all suites pass"
    return parts["public"], parts["private"]


_DIFF_HDR = re.compile(r"^diff --git a/(\S+) b/(\S+)$")
_FORBIDDEN_MODES = ("120000", "160000")  # symlinks, submodules


def _is_test_path(path):
    base = path.rsplit("/", 1)[-1]
    return (path + "/").startswith(TESTS_DIR) or "/tests/" in "/" + path or base.startswith("test_") \
        or base.endswith("_test.py") or base == "conftest.py"


def patch_paths(patch):
    """Statically validate a git diff and return the set of paths it touches."""
    if not isinstance(patch, str) or not patch.strip():
        raise PatchError("patch must be a non-empty string")
    if len(patch.encode()) > PATCH_CAP:
        raise PatchError(f"patch exceeds cap {PATCH_CAP} bytes")
    paths = set()
    headers = 0
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            m = _DIFF_HDR.match(line)
            if not m:
                raise PatchError(f"unsupported diff header {line[:80]!r} (quoted or spaced paths)")
            headers += 1
            paths.update(m.groups())
        elif line.startswith("GIT binary patch") or (line.startswith("Binary files ") and line.endswith(" differ")):
            raise PatchError("binary diffs are not allowed")
        elif line.startswith(("--- ", "+++ ")):
            name = line[4:].split("\t")[0]
            if name != "/dev/null":
                if not name.startswith(("a/", "b/")):
                    raise PatchError(f"unexpected file name {name[:80]!r}")
                paths.add(name[2:])
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            paths.add(line.split(" ", 2)[2])
        elif line.startswith(("new file mode ", "deleted file mode ", "old mode ", "new mode ", "index ")):
            if any(m in line.split() for m in _FORBIDDEN_MODES):
                raise PatchError("symlink or submodule entries are not allowed")
    if headers == 0:
        raise PatchError("not a git diff (no 'diff --git' header)")
    return paths


def validate_patch(patch, allowed_paths):
    """Static checks: size, binary, path safety, allowed dirs only, never tests. Returns sorted paths."""
    paths = patch_paths(patch)
    for p in paths:
        check_rel_path(p)
        if _is_test_path(p):
            raise PatchError(f"patch touches test path {p}")
        if not any(p.startswith(a) for a in allowed_paths):
            raise PatchError(f"patch touches {p} outside allowed paths {allowed_paths}")
    return sorted(paths)


def materialize(files, root, mode_dir=0o755, mode_file=0o644, exec_paths=()):
    """Write a validated file map under root (dirs/files world-readable so the container's nobody can read)."""
    os.makedirs(root, exist_ok=True)
    os.chmod(root, mode_dir)
    for path, text in files.items():
        check_rel_path(path)
        full = os.path.join(root, *path.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(full, mode_file | 0o111 if path in exec_paths else mode_file)
    for dirpath, dirnames, _ in os.walk(root):
        for d in dirnames:
            os.chmod(os.path.join(dirpath, d), mode_dir)


def git_env():
    """Environment for git on candidate trees: no inherited GIT_* variable and no system or user config, so host
    settings cannot change the result. (git 2.43 with a global core.fileMode=false makes `git apply` write 100755
    files as 0644.) A checkout's own .git/config still applies: `git init` records there what its filesystem supports."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    return env


def git(cwd, *args, stdin=None, check=True):
    # ceiling: a temp dir inside some other repo must not be taken for a part of it (git apply would skip every file)
    env = {**git_env(), "GIT_CEILING_DIRECTORIES": os.path.dirname(os.path.realpath(cwd))}
    # bytes in and out: text mode would turn CRLF in a diff into LF and the patch would no longer apply
    proc = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, input=None if stdin is None else stdin.encode(),
                          capture_output=True, timeout=60, env=env)
    proc.stdout, proc.stderr = proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8", "replace")
    if check and proc.returncode != 0:
        raise PatchError(f"git {args[0]} failed: {proc.stderr.strip()[:500]}")
    return proc


_EXT_HDR = re.compile(r"^(old mode|new mode|new file mode|deleted file mode|rename from|rename to|copy from|copy to) (.+)$")
_OTHER_HDR = ("index ", "similarity index ", "dissimilarity index ", "--- ", "+++ ")


def patched_exec_paths(exec_paths, patch):
    """Executable paths after `patch`, from the base list and the patch headers alone. As in git, a rename or copy
    takes the base mode of its source unless it states a new one, and the mode on an `index` line changes nothing."""
    base, sections, cur = set(exec_paths), [], None
    for line in patch.splitlines():
        m = _DIFF_HDR.match(line)
        if m:
            cur = {"old": m.group(1), "new": m.group(2)}
            sections.append(cur)
        elif cur is not None:
            h = _EXT_HDR.match(line)
            if h:
                cur[h.group(1)] = h.group(2)
            elif not line.startswith(_OTHER_HDR):
                cur = None  # first hunk or unknown line: the header is over
    removed, result = set(), {}
    for s in sections:
        if "deleted file mode" in s:
            removed.add(s["old"])
            result.pop(s["old"], None)
            continue
        moved = "rename from" in s or "copy from" in s
        src = s.get("rename from") or s.get("copy from") or s["old"]
        dst = s.get("rename to") or s.get("copy to") or s["new"]
        if "rename from" in s:
            removed.add(src)
        mode = s.get("new file mode") or s.get("new mode")
        if mode is not None:
            result[dst] = bool(int(mode, 8) & 0o100)
        elif moved:
            result[dst] = src in base
        else:
            result[dst] = result.get(src, src in base)
    return sorted(((base - removed) - set(result)) | {p for p, x in result.items() if x})


def _tree_files(root):
    for dirpath, dirnames, names in os.walk(root):
        if dirpath == root and ".git" in dirnames:
            dirnames.remove(".git")
        for name in names:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                yield os.path.relpath(full, root).replace(os.sep, "/"), full


def set_exec_modes(root, exec_paths):
    """Give every file under root (except .git) exactly 0755 or 0644, whatever umask or git left there."""
    wanted = set(exec_paths)
    for path, full in _tree_files(root):
        os.chmod(full, 0o755 if path in wanted else 0o644)


def sync_index_modes(repo_dir, exec_paths):
    """Make the index record exactly exec_paths as 100755, also where the filesystem has no usable exec bits."""
    wanted, fix = set(exec_paths), {"+x": [], "-x": []}
    for rec in git(repo_dir, "ls-files", "-s", "-z").stdout.split("\0"):
        if rec:
            meta, _, path = rec.partition("\t")
            if (meta.split()[0] == "100755") != (path in wanted):
                fix["+x" if path in wanted else "-x"].append(path)
    for flag, paths in fix.items():
        if paths:
            git(repo_dir, "update-index", f"--chmod={flag}", "--", *paths)


def apply_patch(repo_dir, patch, check_only=False, exec_paths=None):
    """`git apply --check` then (unless check_only) `git apply` inside repo_dir (a git repo or plain dir). File modes
    are then set explicitly from the base exec list (default: read from the tree before applying) and the patch."""
    git(repo_dir, "apply", "--check", "--whitespace=nowarn", "-", stdin=patch)
    if not check_only:
        if exec_paths is None:
            exec_paths = [p for p, full in _tree_files(repo_dir) if os.stat(full).st_mode & 0o100]
        git(repo_dir, "apply", "--whitespace=nowarn", "-", stdin=patch)
        set_exec_modes(repo_dir, patched_exec_paths(exec_paths, patch))


def check_patch_applies(base_files, patch, exec_paths=()):
    with tempfile.TemporaryDirectory(prefix="wb-check-") as d:
        materialize(base_files, d, exec_paths=exec_paths)
        git(d, "init", "-q")
        apply_patch(d, patch, check_only=True)


def fixture_workflow(name):
    """The optional "workflow" of fixtures/<name>/fixture.json, or None. The caller checks that it is registered."""
    if not isinstance(name, str) or not FIXTURE_NAME.match(name):
        raise PatchError("bad fixture name")
    path = os.path.join(FIXTURES, name, "fixture.json")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        meta = json.load(f)
    return meta.get("workflow") if isinstance(meta, dict) else None
