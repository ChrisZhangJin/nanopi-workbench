"""`docker run` commands that start the E and V TUIs of a resident run in containers. Only printed, never run.

resident_setup.py calls report() after a successful start. For each role it prints one command or one refusal line, and
writes the same mounts to ROOT/container-mounts.json. No failure here may break the start that has already happened.
Usage, settings (WB_CONTAINER_*) and risks: docs/guides/resident-ev.md.
"""
import csv, io, ipaddress, json, os, shlex, shutil, socket, stat, sys, tempfile, unicodedata
import urllib.parse

ROLES = ("E", "V")
DEFAULT_IMAGE = "claude_sandbox:3.2-rc-rust"
DOCKER_SOCK = "/var/run/docker.sock"
HOME = "/home/nanopi"
MANIFEST = "container-mounts.json"
FORMAT = "wb-container-mounts/1"


class Refused(Exception):
    """Why a command is not generated; never quotes file content."""


def _shown(text):
    """text as one printable line that stdout can encode."""
    text = "".join(c if c.isprintable() else c.encode("unicode_escape", "backslashreplace").decode() for c in text)
    encoding = sys.stdout.encoding or "utf-8"
    return text.encode(encoding, "backslashreplace").decode(encoding)


def _reason(error):
    if isinstance(error, Refused):
        return _shown(str(error))
    if isinstance(error, OSError):
        what = error.strerror or type(error).__name__
        return _shown(f"{os.fsdecode(error.filename)}: {what}" if isinstance(error.filename, (str, bytes)) else what)
    return f"unexpected error ({type(error).__name__})"


def _check_text(what, text):
    """Refuse text that would break the one-line command (line breaks, control characters) or is not valid UTF-8."""
    if any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in text):
        raise Refused(f"{what} contains control characters or is not valid UTF-8: {text}")


def _setting(name):
    return os.environ.get("WB_CONTAINER_" + name) or None


def _abs(path):
    return "/" + os.path.abspath(path).lstrip("/")  # abspath keeps a leading "//"


def _real(path):
    return "/" + os.path.realpath(path).lstrip("/")


def _within(path, top):
    """True when path equals top or lies in it."""
    return path == top or path.startswith(top.rstrip("/") + "/")


def is_loopback(host):
    """localhost, 127.0.0.0/8 (also short forms such as 127.1), ::1 or IPv4-mapped loopback. No name lookup."""
    host = (host or "").lower()
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, ValueError):
            return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def _is_socket(path):
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return False


class Plan:
    """What both roles share. The constructor makes the common checks; a failure refuses both roles."""

    def __init__(self, root, here, image, nanopi_bin):
        self.root, self.here, self.image = root, here, image
        if 0 in (os.getuid(), os.geteuid()):
            raise Refused("started as root (uid 0); start the run as a normal user")
        _check_text("image name", image)
        if image.startswith("-"):
            raise Refused(f"image name starts with '-': {image}")
        program = _setting("NANOPI") or nanopi_bin
        found = shutil.which(program)
        if not found:
            raise Refused(f"nanopi program not found: {program}")
        self.nanopi = _abs(found)
        self.accounts = _abs(_setting("ACCOUNTS") or os.path.expanduser("~/.nanopi"))
        if not os.path.isdir(self.accounts):
            raise Refused(f"accounts directory not found: {self.accounts}")
        if not os.path.isfile(os.path.join(self.accounts, "accounts.toml")):
            raise Refused(f"accounts.toml not found in {self.accounts}")
        self.sock = _abs(_setting("DOCKER_SOCK") or DOCKER_SOCK)
        self.dot = os.path.join(here, ".nanopi")
        try:
            os.mkdir(self.dot)
        except FileExistsError:
            pass
        if not stat.S_ISDIR(os.lstat(self.dot).st_mode):
            raise Refused(f"{self.dot} is not a real directory")

    def private_dirs(self):
        """Every existing HERE/fixtures/*/acceptance/private (listdir: glob would skip dot names)."""
        fixtures = os.path.join(self.here, "fixtures")
        found = (os.path.join(fixtures, name, "acceptance", "private") for name in sorted(os.listdir(fixtures)))
        return [path for path in found if os.path.isdir(path)]

    def binds(self, role):
        """[(source, target, readonly)] of a role."""
        box, dot = os.path.join(self.root, "container", role), HOME + "/.nanopi"
        work, env, tmp = os.path.join(self.root, role), os.path.join(self.root, "env", role + ".env"), box + "/tmp"
        accounts = os.path.join(self.accounts, "accounts")
        out = [(work, work, False), (box + "/home", HOME, False), (tmp, "/tmp" if role == "E" else tmp, False),
               (env, env, True), (self.here, self.here, True), (self.nanopi, self.nanopi, True),
               (accounts + ".toml", dot + "/accounts.toml", True)]
        if os.path.isdir(accounts):
            out.append((accounts, dot + "/accounts", True))
        if role == "V" and _is_socket(self.sock):
            out.append((self.sock, DOCKER_SOCK, False))
        return out

    def check_e(self, binds, config):
        """Refuse E when the real path of a bind source or of its config source leads to something E must not see."""
        dirs = [os.path.join(self.root, *p) for p in (("V",), ("container", "V"))]
        files = [os.path.join(self.root, *p) for p in (("ledger.sqlite",), ("env", "V.env"), ("observer.token",))]
        files += [p for p in dict.fromkeys((self.sock, DOCKER_SOCK)) if _is_socket(p) or not os.path.exists(p)]
        private = self.private_dirs()
        masked = [*private, self.dot]
        parents = [os.path.dirname(self.here), os.path.dirname(_real(self.here))]

        def refuse(source, real, protected):
            raise Refused(f"{source} (real path {real}) conflicts with {protected}, which E must not see")

        for source, _, _ in binds:
            real = _real(source)
            for protected in [*dirs, *files, "/tmp", *(masked if source != self.here else ())]:
                if _within(real, _real(protected)) or _within(_real(protected), real):
                    refuse(source, real, protected)
            for parent in parents:
                if _within(_real(parent), real):
                    refuse(source, real, f"the workspace {parent}")
        if config:  # copied, not mounted: only what it leads to counts
            real = _real(config)
            for protected in [*dirs, *files, *private]:
                if _within(real, _real(protected)):
                    refuse(config, real, protected)


def _read_source(path):
    """Bytes of a config source; regular files only (O_NONBLOCK: a FIFO must not hang the start)."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(f"{path} is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read()
    except OSError as e:
        raise Refused(f"{path}: {e.strerror}")
    finally:
        os.close(fd)


def _open_dir(fds, path, parent=None, mode=None):
    """Open a real directory, created if missing. With parent (a descriptor) no link in the last part is followed."""
    name = path if parent is None else os.path.basename(path)
    try:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | (os.O_NOFOLLOW if parent is not None else 0),
                     dir_fd=parent)
        fds.append(fd)
        if mode is not None:
            os.fchmod(fd, mode)  # whatever the umask
        return fd
    except OSError as e:
        raise Refused(f"{path} is not usable as a real directory: {e.strerror}")


def _create(name, parent, data, shown):
    """Write a new mode-600 file. False if any entry of that name exists, also a dangling link: it is left alone."""
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
    except FileExistsError:
        return False
    except OSError as e:
        raise Refused(f"{shown}: {e.strerror}")
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(fd, 0o600)
            f.write(data)
    except OSError as e:
        os.unlink(name, dir_fd=parent)  # half a config must not count as existing next time
        raise Refused(f"{shown}: {e.strerror}")
    return True


def _prepare(root, role, configs):
    """Create the role's home and tmp with the mount points, then copy configs {name: bytes}. A reused ROOT may hold
    links planted by the role in its own home, so every step works on descriptors and follows none."""
    box, fds = os.path.join(root, "container", role), []
    try:
        top = _open_dir(fds, box, _open_dir(fds, os.path.dirname(box)))
        home = _open_dir(fds, box + "/home", top, 0o700)
        _open_dir(fds, box + "/tmp", top, 0o700)
        dot = _open_dir(fds, box + "/home/.nanopi", home)
        _open_dir(fds, box + "/home/.nanopi/accounts", dot)
        toml = box + "/home/.nanopi/accounts.toml"
        if (not _create("accounts.toml", dot, b"", toml) and
                not stat.S_ISREG(os.stat("accounts.toml", dir_fd=dot, follow_symlinks=False).st_mode)):
            raise Refused(f"{toml} is not a regular file")
        for name, data in configs.items():
            _create(name, dot, data, f"{box}/home/.nanopi/{name}")
    finally:
        for fd in fds:
            os.close(fd)


def _mount_option(mount):
    """docker's CSV mount syntax; the csv module quotes a comma or quote in a path."""
    fields = [f"type={mount['type']}", *([f"source={mount['source']}"] if mount["source"] else []),
              f"target={mount['target']}", *(["readonly"] if mount["readonly"] else [])]
    out = io.StringIO()
    csv.writer(out, lineterminator="").writerow(fields)
    return out.getvalue()


def _check_secret(sources, secret):
    """Refuse a role when one of its sources is, or contains, a file of the user's or the delegate's."""
    for source in sources:
        for path in secret:
            if _within(_real(path), _real(source)):
                raise Refused(f"{source} (real path {_real(source)}) leads to {path}, which a container must not see")


def _build(plan, role, entry, launch, secret):
    """(command, mounts, warnings) of one role; creates its directories and config copies. Raises when refused."""
    config, mcp = _setting("CONFIG_" + role), _setting("MCP_V") if role == "V" else None
    config, mcp = config and _abs(config), mcp and _abs(mcp)
    binds = plan.binds(role)
    if role == "E":
        plan.check_e(binds, config)
    _check_secret([*(s for s, _, _ in binds), *filter(None, (config, mcp))], secret)
    masks = [*(plan.private_dirs() if role == "E" else ()), plan.dot]
    mounts = [{"type": "bind", "source": s, "target": t, "readonly": ro} for s, t, ro in binds]
    mounts += [{"type": "tmpfs", "source": None, "target": t, "readonly": True} for t in masks]
    for mount in mounts:
        _check_text("path", mount["source"] or mount["target"])

    words = ["docker", "run", "--rm", "-it", "--pull", "never", "--user", entry["user"], "--cap-drop", "ALL",
             "--security-opt", "no-new-privileges", "--network", entry["network"],
             "--workdir", os.path.join(plan.root, role), "--env", "HOME=" + HOME]
    warnings = []
    if role == "V":
        words += ["--env", "WB_TMP_ROOT=" + os.path.join(plan.root, "container", "V", "tmp")]
        if any(target == DOCKER_SOCK for _, target, _ in binds):
            words += ["--group-add", str(os.stat(plan.sock).st_gid)]
        else:
            warnings.append(f"docker: no socket at {plan.sock}; V cannot use docker in the container")
    elif entry["network"] == "host":
        warnings.append("network: the server is on loopback, so E shares the host network and can reach every "
                        "loopback service of the host; start with a LAN WB_HOST to use the bridge network")
    if not config:
        warnings.append(f"config: WB_CONTAINER_CONFIG_{role} is not set; no config.toml is copied into the "
                        f"container home")
    for mount in mounts:
        words += ["--mount", _mount_option(mount)]
    command = shlex.join([*words, plan.image, "bash", "-c", launch(role, plan.nanopi)])
    _check_text("command", command)
    command.encode(sys.stdout.encoding or "utf-8")  # fail here rather than while printing

    sources = {"config.toml": config, "mcp.json": mcp}
    _prepare(plan.root, role, {name: _read_source(path) for name, path in sources.items() if path})
    return command, mounts, [_shown(f"WARNING: container {role} {w}") for w in warnings]


def _write_manifest(root, entries):
    """Replace ROOT/container-mounts.json in one step; after a failure no older manifest is left to mislead."""
    path, tmp = os.path.join(root, MANIFEST), None
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".{MANIFEST}.", dir=root)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"format": FORMAT, "roles": entries}, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        for leftover in (tmp, path):
            try:
                os.unlink(leftover)
            except (OSError, TypeError):
                pass
        raise


def report(root, here, url, nanopi_bin, launch, secret=()):
    """Print the command or the refusal of each role and write the manifest. launch(role, program) is the role's
    launch line with the program word replaced by the quoted path `program`. No source of either role may lead to a
    path in `secret`. Refusals never raise."""
    try:
        loopback = is_loopback(urllib.parse.urlsplit(url).hostname)
    except ValueError:
        loopback = False
    image, user = _setting("IMAGE") or DEFAULT_IMAGE, f"{os.getuid()}:{os.getgid()}"
    entries = {role: {"generated": False, "reason": None, "image": image,
                      "network": "host" if role == "V" or loopback else "bridge", "user": user, "mounts": []}
               for role in ROLES}
    commands, warnings = {}, {}

    def refuse(role, error):
        commands.pop(role, None)
        entries[role].update(generated=False, reason=_reason(error), mounts=[])

    try:
        plan = Plan(root, here, image, nanopi_bin)
    except Exception as e:
        for role in ROLES:
            refuse(role, e)
    else:
        for role in ROLES:
            try:
                commands[role], mounts, warnings[role] = _build(plan, role, entries[role], launch, secret)
                entries[role].update(generated=True, mounts=mounts)
            except Exception as e:
                refuse(role, e)
    try:
        _write_manifest(root, entries)
    except Exception as e:
        problem = Refused(f"cannot write {os.path.join(root, MANIFEST)}: "
                          f"{(isinstance(e, OSError) and e.strerror) or type(e).__name__}")
        for role in ROLES:
            refuse(role, problem)

    for role in ROLES:
        if role in commands:
            print(f"container {role} (docker run):\n  {commands[role]}")
        else:
            print(f"container {role}: not generated: {entries[role]['reason']}")
    sys.stdout.flush()  # wb-start.sh merges both streams: a warning must not split a buffered line
    for role in commands:
        for line in warnings[role]:
            print(line, file=sys.stderr)
