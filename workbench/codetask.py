"""Code-task helpers shared by the server, `wb` and the trusted runner (stdlib only).

File maps are {relative_path: utf-8 text}. Their sha256 is over a canonical JSON encoding. Patches are git-style
unified diffs, validated by static path checks plus `git apply --check` on a temp copy of the base snapshot.
Nothing here executes candidate code: `git apply` only rewrites files.
"""
import ast, hashlib, json, os, re, subprocess, tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
REPO_CAP = 256 * 1024          # base snapshot, total bytes
ACCEPTANCE_CAP = 256 * 1024    # public + private test files, total bytes
PATCH_CAP = 128 * 1024         # one candidate diff
MAX_FILES = 200
TESTS_DIR = "tests/"           # where `wb checkout` puts public tests; patches may never touch it
ACCEPTANCE_KEY = re.compile(r"^test_[A-Za-z0-9_]+\.py$")  # acceptance keys: bare file names only
FIXTURE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
GIT_ID = ["-c", "user.name=workbench", "-c", "user.email=workbench@localhost", "-c", "commit.gpgsign=false"]


class PatchError(ValueError):
    pass


def sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def files_sha256(files):
    return sha256_text(json.dumps(files, sort_keys=True, separators=(",", ":")))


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


def load_fixture(name):
    """Base snapshot + task text + allowed dirs of fixtures/<name> (server side, admin-created runs)."""
    if not isinstance(name, str) or not FIXTURE_NAME.match(name):
        raise PatchError("bad fixture name")
    root = os.path.join(FIXTURES, name)
    if not os.path.isdir(os.path.join(root, "repo")):
        raise PatchError(f"unknown fixture {name}")
    with open(os.path.join(root, "TASK.md"), encoding="utf-8") as f:
        task = f.read()
    with open(os.path.join(root, "fixture.json"), encoding="utf-8") as f:
        meta = json.load(f)
    files = read_tree(os.path.join(root, "repo"), REPO_CAP)
    allowed = [check_rel_path(p.rstrip("/")) + "/" for p in meta["allowed_paths"]]
    return {"fixture": name, "task": task, "files": files, "sha256": files_sha256(files),
            "allowed_paths": allowed, "test_cmd": meta.get("test_cmd", "")}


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


def materialize(files, root, mode_dir=0o755, mode_file=0o644):
    """Write a validated file map under root (dirs/files world-readable so the container's nobody can read)."""
    os.makedirs(root, exist_ok=True)
    os.chmod(root, mode_dir)
    for path, text in files.items():
        check_rel_path(path)
        full = os.path.join(root, *path.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(full, mode_file)
    for dirpath, dirnames, _ in os.walk(root):
        for d in dirnames:
            os.chmod(os.path.join(dirpath, d), mode_dir)


def git(cwd, *args, stdin=None, check=True):
    proc = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, input=stdin, capture_output=True, text=True,
                          env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}, timeout=60)
    if check and proc.returncode != 0:
        raise PatchError(f"git {args[0]} failed: {proc.stderr.strip()[:500]}")
    return proc


def apply_patch(repo_dir, patch, check_only=False):
    """`git apply --check` then (unless check_only) `git apply` inside repo_dir (a git repo or plain dir)."""
    git(repo_dir, "apply", "--check", "--whitespace=nowarn", "-", stdin=patch)
    if not check_only:
        git(repo_dir, "apply", "--whitespace=nowarn", "-", stdin=patch)


def check_patch_applies(base_files, patch):
    with tempfile.TemporaryDirectory(prefix="wb-check-") as d:
        materialize(base_files, d)
        git(d, "init", "-q")
        apply_patch(d, patch, check_only=True)
