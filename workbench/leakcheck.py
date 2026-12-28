"""`wb tmpdir` and `wb leakcheck` (contract: tests/test_r19_leakcheck_public.py).

request and fail are wb's own helpers. The matching rules are those of workbench.py (_text_lines, _identifier,
_holdout_markers), replicated here because importing the server module is not cheap.
Nothing that was matched is ever printed, and neither is the name of a private file in a refusal.
"""
import errno, os, re, stat, time
from collections import Counter

ROLE_DIRS = ("E", "V", "runner")
MARGIN_S = 2.0  # files changed this long before the submission are checked too (coarse file clocks)
CHUNK = 1 << 20
EDGE = 1024  # raw bytes kept between an occurrence and an artificial chunk edge
GUARD = 64  # a name closer than this to such an edge is judged in the neighbouring window
EXPAND = 14  # most bytes one needle character can take after two rounds of JSON escaping
GONE = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENXIO)
WORD = re.compile(r"[A-Za-z0-9_]+")
ESCAPE = re.compile(r'\\(u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|["\\/bfnrt])')
SIMPLE = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def temp_root():
    root = os.environ.get("WB_TMP_ROOT")
    return "/tmp" if root is None else os.path.abspath(root)


def reason(e):
    return e.strerror or type(e).__name__


def tmpdir(request, fail):
    """The private directory of this run and role, created on first use."""
    who = request("GET", "/whoami")
    if who["role"] not in ROLE_DIRS:
        fail(f"tmpdir is for E, V and runner, not {who['role']}")
    path = os.path.join(temp_root(), f"wb-{who['run_id']}-{who['role']}")
    try:
        old = os.umask(0)
        try:
            os.mkdir(path, 0o700)
        finally:
            os.umask(old)
    except FileExistsError:
        try:
            st = os.lstat(path)
        except OSError as e:
            fail(f"{path}: {reason(e)}")
        if not stat.S_ISDIR(st.st_mode):
            fail(f"{path} exists and is not a real directory")
        if st.st_uid != os.geteuid():
            fail(f"{path} belongs to another user")
        if stat.S_IMODE(st.st_mode) != 0o700:
            fail(f"{path} has mode {stat.S_IMODE(st.st_mode):o}, not 700")
    except OSError as e:
        fail(f"cannot create {path}: {reason(e)}")
    else:
        try:
            if stat.S_IMODE(os.lstat(path).st_mode) != 0o700:  # setgid inherited from the root
                os.chmod(path, 0o700)
        except OSError as e:
            fail(f"{path}: {reason(e)}")
    return path


def unescape_one(match):
    body = match.group(1)
    if body[0] != "u":
        return SIMPLE[body]
    if len(body) == 5:
        return chr(int(body[1:], 16))
    high, low = int(body[1:5], 16), int(body[7:], 16)
    return chr(0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00))


def variants(text):
    """The text itself and the text after undoing JSON escapes once and twice."""
    yield text
    for _ in range(2):
        if "\\" not in text:
            return
        plain = ESCAPE.sub(unescape_one, text)
        if plain == text:
            return
        text = plain
        yield text


def identifier(name):
    """Whole-identifier pattern: only ASCII letters, digits and _ extend a name."""
    return re.compile(r"(?<![A-Za-z0-9_])(?i:" + re.escape(name) + r")(?![A-Za-z0-9_])")


def text_lines(text):
    """Stripped lines of 20+ characters with a letter or digit."""
    lines = (line.strip() for line in re.split(r"[\r\n]+", text))
    return {line for line in lines if len(line) >= 20 and any(c.isalnum() for c in line)}


class Needles:
    """(kind, text) entries, indexed by one word that any text containing the entry must have as a whole word."""

    def __init__(self, entries):
        self.entries = set(entries)
        self.index, self.always, self.patterns = {}, [], {}
        whole, uses = {}, Counter()
        for entry in self.entries:
            kind, needle = entry
            words = WORD.finditer(needle)
            if kind == "code_line":  # a word at either end of a line may be glued to other text
                words = (m for m in words if m.start() > 0 and m.end() < len(needle))
            else:
                self.patterns[entry] = identifier(needle)
            whole[entry] = {m.group().lower() for m in words}
            uses.update(whole[entry])
        for entry, words in whole.items():
            if words:  # the rarest word keeps the buckets small
                word = min(words, key=lambda w: (uses[w], -len(w), w))
                self.index.setdefault(word, []).append(entry)
            else:
                self.always.append(entry)
        width = max((len(n) for _, n in self.entries), default=0)
        self.overlap = width * EXPAND + 2 * EDGE
        self.chunk = max(CHUNK, 4 * self.overlap)

    def search(self, text, first, last, found, key):
        """Add key(entry) to found for each entry in text. first/last: the text starts/ends where its source does."""
        for variant in variants(text):
            words = {w.lower() for w in set(WORD.findall(variant))}
            candidates = [self.always]
            candidates += [self.index[w] for w in words & self.index.keys()]
            for bucket in candidates:
                for entry in bucket:
                    mark = key(entry)
                    if mark in found:
                        continue
                    if entry[0] == "code_line":
                        if entry[1] in variant:
                            found.add(mark)
                        continue
                    low = 0 if first else GUARD
                    high = len(variant) if last else len(variant) - GUARD
                    for m in self.patterns[entry].finditer(variant):
                        if m.start() >= low and m.end() <= high:
                            found.add(mark)
                            break

    def search_file(self, fd, size, found, key, enough=None):
        """search() over an open file in bounded, overlapping chunks."""
        tail, first, left = b"", True, size + CHUNK  # a file that keeps growing must not keep us here
        block = self.read_block(fd, min(self.chunk, left))
        while True:
            left -= len(block)
            following = self.read_block(fd, min(self.chunk, left)) if block else b""
            window = tail + block
            self.search(window.decode("utf-8", "surrogateescape"), first, not following, found, key)
            if not following or (enough is not None and len(found) >= enough):
                return
            tail, block = window[-self.overlap:], following
            first = first and len(window) <= self.overlap

    @staticmethod
    def read_block(fd, size):
        parts = []
        while size > 0:
            part = os.read(fd, size)
            if not part:
                break
            parts.append(part)
            size -= len(part)
        return b"".join(parts)


def open_regular(path, flags=0):
    """(fd, stat) of a regular file, or (None, None) for anything else. Never blocks on a fifo."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | flags)
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        return None, None
    return fd, st


def tree_files(top):
    """Every non-directory below top; an unreadable directory raises."""
    def refuse(e):
        raise e
    for folder, _, names in os.walk(top, onerror=refuse):
        for name in names:
            yield os.path.join(folder, name)


def private_needles(private, fail):
    entries, count = set(), 0
    try:
        for path in tree_files(private):
            if not path.endswith(".py"):
                continue
            fd, st = open_regular(path)
            if fd is None:
                fail("a .py file under --private is not a regular file")
            try:
                raw = Needles.read_block(fd, st.st_size)
            finally:
                os.close(fd)
            count += 1
            source = raw.decode("utf-8", "surrogateescape").removeprefix("\ufeff")
            name = os.path.basename(path)
            entries |= {("file_name", n) for n in (name, name[:-3]) if n.strip()}
            entries |= {("case_name", n) for n in re.findall(r"(?<!\w)def\s+(test_\w*)", source)}
            entries |= {("case_name", c) for c in re.findall(r"(?<!\w)class\s+(\w+)\s*[(:\[]", source)
                        if "test" in c.lower()}
            entries |= {("code_line", line) for line in text_lines(source)}
    except OSError as e:
        fail(f"cannot read everything under --private: {reason(e)}")
    if not count:
        fail("--private has no .py file")
    return Needles(entries)


def public_entries(needles, public, base, fail):
    """The entries that occur in the public directory or the base snapshot."""
    found, key = set(), lambda entry: entry

    def text(value):
        needles.search(value, True, True, found, key)

    for path, content in base.items():
        text(path)
        text(content)

    def refuse(e):
        raise e

    try:
        for folder, dirs, files in os.walk(public, onerror=refuse):
            rel = os.path.relpath(folder, public)
            for name in ([rel] if rel != "." else []) + dirs + files:
                text(name)  # directory names too, symlinks to directories included: those names are not leaks
            for name in files:
                fd, st = open_regular(os.path.join(folder, name))
                if fd is None:
                    continue
                try:
                    needles.search_file(fd, st.st_size, found, key)
                finally:
                    os.close(fd)
    except OSError as e:
        fail(f"cannot read everything under --public: {reason(e)}")
    return found


class Scan:
    def __init__(self, needles, since, excluded, role_dirs):
        self.needles, self.since, self.excluded, self.role_dirs = needles, since, excluded, role_dirs
        self.kinds = len({kind for kind, _ in needles.entries})
        self.checked = self.older = 0
        self.leaks, self.unchecked, self.sockets = [], [], []

    def skip(self, path, why):
        self.unchecked.append({"path": path, "reason": why})

    def walk(self, root):
        """Every directory below root, without following symlinks."""
        stack = [(root, False)]
        while stack:
            folder, own = stack.pop()
            for path, st in self.entries(folder):
                if path == self.excluded:
                    continue  # --private itself and everything below it, its own name included
                mine = own or path in self.role_dirs
                fresh = mine or max(st.st_mtime, st.st_ctime) >= self.since
                if stat.S_ISDIR(st.st_mode):
                    if fresh:
                        self.name_leak(path)
                    stack.append((path, mine))  # an expired directory is still descended into
                elif stat.S_ISLNK(st.st_mode):
                    if path in self.role_dirs:
                        self.skip(path, "role directory is a symbolic link")
                    elif fresh:
                        self.name_leak(path)  # never opened or followed, dangling or not
                elif stat.S_ISREG(st.st_mode):
                    if fresh:
                        self.check(path)
                    else:
                        self.older += 1
                elif fresh:
                    if stat.S_ISSOCK(st.st_mode):
                        self.sockets.append(path)  # has no content to read: listed, but not unchecked
                    else:
                        kind = ("fifo" if stat.S_ISFIFO(st.st_mode) else "device" if stat.S_ISBLK(st.st_mode)
                                or stat.S_ISCHR(st.st_mode) else "special file")
                        self.skip(path, kind)  # never opened
                    self.name_leak(path)
                else:
                    self.older += 1

    def entries(self, folder):
        out = []
        try:
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                with os.scandir(fd) as listing:
                    for entry in listing:
                        try:
                            out.append((os.path.join(folder, entry.name), entry.stat(follow_symlinks=False)))
                        except FileNotFoundError:
                            pass
            finally:
                os.close(fd)
        except OSError as e:
            if e.errno not in GONE:
                self.skip(folder, reason(e))
        return out

    def name_hit(self, path):
        """True when the entry's own name matches a private file name or its stem."""
        named, key = set(), lambda entry: entry[0]
        self.needles.search(os.path.basename(path), True, True, named, key)
        return bool(named & {"file_name"})

    def name_leak(self, path):
        """A name hit is a leak with kinds ["file_name"] only."""
        if self.name_hit(path):
            self.leaks.append({"path": path, "kinds": ["file_name"]})

    def check(self, path):
        found, key = set(), lambda entry: entry[0]
        if self.name_hit(path):
            found.add("file_name")  # the name is visible even when the content cannot be read
        try:
            fd, st = open_regular(path, os.O_NOFOLLOW)
            if fd is None:
                self.skip(path, "not a regular file")  # swapped while scanning; a name hit above stays
            else:
                try:
                    self.needles.search_file(fd, st.st_size, found, key, self.kinds)
                finally:
                    os.close(fd)
                self.checked += 1
        except OSError as e:
            if e.errno in GONE:
                return
            self.skip(path, reason(e))
        if found:
            self.leaks.append({"path": path, "kinds": sorted(found)})


def inside(path, folder):
    """path is folder or lies below it (both real paths)."""
    return path == folder or path.startswith(os.path.join(folder, ""))


def check(request, fail, private, public):
    """(report, exit status). A refusal goes through fail(), so stdout stays empty."""
    started = time.monotonic()
    who = request("GET", "/whoami")
    for option, folder in (("--private", private), ("--public", public), ("the temporary root", temp_root())):
        if not os.path.isdir(folder):
            fail(f"{option} is not an existing directory")
    private, public, root = map(os.path.realpath, (private, public, temp_root()))
    role_dirs = {os.path.join(root, f"wb-{who['run_id']}-{role}") for role in ROLE_DIRS}
    if any(inside(os.path.realpath(path), private) for path in (root, *role_dirs)):
        fail("--private must not contain the temporary root or a role directory of this run")
    if inside(private, public) or inside(public, private):
        fail("--private and --public must not contain each other")
    needles = private_needles(private, fail)
    submitted = [e["at"] for e in request("GET", "/timeline")["events"] if e["kind"] == "task_submitted"]
    if not submitted:
        fail("the run has no task_submitted event")
    base = request("GET", "/repo")["files"]
    needles = Needles(needles.entries - public_entries(needles, public, base, fail))
    scan = Scan(needles, submitted[0] - MARGIN_S, private, role_dirs)
    scan.walk(root)
    code = 1 if scan.leaks else 2 if scan.unchecked else 0
    report = {"ok": code == 0, "submitted_at": submitted[0], "roots": [root], "excluded": private,
              "checked_files": scan.checked, "older_files": scan.older,
              "seconds": round(time.monotonic() - started, 3),
              "leaks": sorted(scan.leaks, key=lambda x: x["path"]),
              "unchecked": sorted(scan.unchecked, key=lambda x: x["path"]),
              "sockets": sorted(scan.sockets)}
    return report, code
