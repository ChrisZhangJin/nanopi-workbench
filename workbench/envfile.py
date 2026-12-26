"""Read selected KEY=VALUE entries from a private env file (the resident_setup.py format). Parsed, never executed."""
import os, re, stat


class EnvFileError(ValueError):
    """The env file cannot be used. The text names the path, a reason and key names, never file content."""


# one piece of a word, or a gap between words; an unclosed quote or a trailing backslash matches nothing
PIECE = re.compile(r"""(?P<gap>[ \t\n]+)|(?P<join>\\\n)|\\(?P<esc>.)|'(?P<single>[^']*)'|"(?P<double>(?:[^"\\]|\\.)*)"
                       |(?P<plain>[^ \t\n\\'"]+)""", re.S | re.X)


def split(text):
    """The words of `text` under shell quoting, without any expansion. Raises ValueError."""
    words, word, i = [], None, 0
    while i < len(text):
        if word is None and text[i] == "#":  # a comment only at the start of a word
            i = text.find("\n", i)
            if i < 0:
                break
            continue
        m = PIECE.match(text, i)
        if not m:
            raise ValueError
        i, kind = m.end(), m.lastgroup
        if kind == "gap":
            if word is not None:
                words.append(word)
            word = None
        elif kind != "join":
            piece = m[kind]
            if kind == "double":  # backslash escapes only $ ` " \ and newline
                piece = re.sub(r'\\([$`"\\\n])', lambda e: "" if e[1] == "\n" else e[1], piece)
            word = (word or "") + piece
    return words if word is None else words + [word]


def load(path, keys):
    """Return {key: value} for exactly `keys`. The file must be a regular file of this user with mode 600, made of
    KEY=VALUE words under shell quoting (see split; nothing is expanded or executed); other keys are ignored, the last
    of repeated keys wins. Every requested value must be non-empty. Raises EnvFileError."""
    def bad(reason):
        raise EnvFileError(f"env file {path!r}: {reason}") from None

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)  # O_NONBLOCK: opening a FIFO must not hang
        try:
            st = os.fstat(fd)  # judge the file that was opened, not whatever the path names later
            if not stat.S_ISREG(st.st_mode):
                bad("not a regular file")
            if st.st_uid != os.geteuid():
                bad("not owned by the current user")
            if stat.S_IMODE(st.st_mode) != 0o600:
                bad(f"mode must be 600, found {stat.S_IMODE(st.st_mode):o}")
            with os.fdopen(fd, "rb", closefd=False) as f:
                raw = f.read()
        finally:
            os.close(fd)
    except OSError as e:
        bad(f"cannot read: {e.strerror}")
    try:
        words = split(raw.decode("utf-8"))
    except UnicodeDecodeError:
        bad("not UTF-8 text")
    except ValueError:
        bad("bad shell quoting")
    values = {}
    for word in words:
        key, sep, value = word.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            bad("every entry must be KEY=VALUE")
        values[key] = value
    out = {}
    for key in keys:
        value = values.get(key)
        if not value:
            bad(f"{key} is missing or empty")
        out[key] = value
    return out
