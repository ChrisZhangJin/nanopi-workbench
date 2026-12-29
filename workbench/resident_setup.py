#!/usr/bin/env python3
"""Set up one resident E/V code run for two nanopi TUIs with [[watch]] sidecars. Does NOT launch nanopi.

Setup:  python3 -B resident_setup.py --root DIR [--port 0 | --url URL] [--host $WB_HOST] [--fixture textstats]
                                     [--max-candidates 3] [--workflow flywheel-v1] [--model-e NAME] [--model-v NAME] [--nanopi-bin nanopi]
                                     [--adopt-policy FILE] [--import-experience FILE --import-sha256 H]
                                     [--delegation FILE]
  - starts workbench.py (or reuses --url with WB_ADMIN_TOKEN set) and creates one `code` run
    with human_gate=v_relay: the human answers adopt/reject in V's TUI and V records it (relayed, unverified)
  - --workflow flywheel-v1: the run follows the flywheel workflow (E plan_ready before each candidate, V strategy/
    criteria and a public verdict summary); the workflow name is printed in the summary
  - --workflow auto: $WB_WORKFLOW, else "workflow" in the fixture's fixture.json, else flywheel-v1 (what wb-start.sh uses)
  - --adopt-policy FILE: JSON conditional adoption policy, frozen into the run at creation (needs
    --workflow flywheel-v2 or v3; see README). Without it every decision is the human's
  - --import-experience FILE --import-sha256 H: carry a `handoff.py export` bundle into the new run. Giving the
    SHA-256 of the file you have read is the confirmation; both are needed, --workflow flywheel-v2 or v3 too, and every
    check happens before any file is written or process started. Default: nothing is imported
  - --host HOST: bind address of the started server AND the host used in WB_URL, the runner and the dashboard URL
    (default $WB_HOST, else 127.0.0.1). For LAN access pass the machine's concrete LAN IPv4 or hostname (plain, no scheme/port).
    0.0.0.0 is refused (clients cannot connect to it). A non-loopback host prints a warning: tokens travel in
    plaintext HTTP on the LAN. Ignored with --url.
  - ROOT/env/E.env, ROOT/env/V.env (mode 600): WB_URL, WB_TOKEN (role), WB_WATCH_TOKEN (watch), PATH
  - ROOT/observer.token (mode 600): the dashboard observer token
  - ROOT/E/.nanopi/config.toml, ROOT/V/.nanopi/config.toml: one [[watch]] each (wb inbox --watch)
  - starts the scripted runner loop (worker.py runner) in the background
  - --delegation FILE (default $WB_DELEGATION; "" = off): monitored delegation under the table FILE. The server gets it,
    ROOT/env/delegate.env and ROOT/env/senator.env (mode 600: WB_URL, WB_TOKEN) are written, and senate.py runs in the
    background (log ROOT/senate.log). It calls models, which costs money, and is not restarted if it ends. With --url
    the server must have delegation enabled itself
  - ROOT/pids (JSON) records the server URL and the started processes for --stop
  - prints the two TUI launch commands, the trust step, the dashboard URL and the observer token location.
  - prints a `docker run` command per role that starts its TUI in a container, or why there is none, and writes the
    mounts to ROOT/container-mounts.json (container_cmd.py; settings WB_CONTAINER_*, see docs/guides/resident-ev.md)
  Token values are never printed.
Stop:   python3 -B resident_setup.py --stop ROOT [--force]
        Refused (wrapup_pending, nothing signalled) while the run's post-adoption wrap-up is unfinished; --force stops
        anyway with a warning.
        Run it where setup was run. If the processes cannot be verified as stopped, ROOT/pids is kept and the
        exit status is non-zero.
Internal: --runner-loop ROOT (background runner loop, started by setup).

Watch contract (nanopi 0.19.3): name [a-z0-9_-]{1,32} not "all"; interval 5s..1h (default 30s); timeout <= 60s;
notify is required and may only use {count}, {new}, {name}; the command runs with `sh -c` in the session cwd.
Watches in a project's .nanopi/config.toml run only when the project is trusted (`-a` per run, or a saved decision).
"""
import argparse, hashlib, ipaddress, json, os, re, secrets, shlex, signal, socket, sqlite3, subprocess, sys, time
import urllib.parse
import codetask, container_cmd
from workbench import EXPERIENCE_WORKFLOWS, WORKFLOWS, WRAPUP_OPEN, call, experience_problem

HERE = os.path.dirname(os.path.abspath(__file__))
WB = os.path.join(HERE, "wb")
WORKER = os.path.join(HERE, "worker.py")
SKILL = os.path.join(HERE, "skill", "workbench")
SERVER = os.path.join(HERE, "workbench.py")
SENATE = os.path.join(HERE, "senate.py")
RUNNER_INTERVAL = 2
WATCH_INTERVAL = "30s"
WATCH_NOTIFY = "Workbench has {count} new work item(s); run `wb next`."
DEFAULT_WORKFLOW = "flywheel-v1"
KEEP_OUT = ("WB_ADMIN_TOKEN",)
SCRUB_NANOPI = ("NANOPI_AGENT_ID", "NANOPI_PARENT_PID", "NANOPI_ROLE", "NANOPI_BRIEF", "WB_ADMIN_TOKEN")


def write_private(path, text):
    """Create/overwrite a file readable only by its owner (mode 600)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(path, 0o600)


def watch_toml(wb_watch_token_var_cmd):
    """One valid [[watch]] block; strings as JSON (valid TOML basic strings)."""
    return (
        "[[watch]]\n"
        f"name     = \"workbench\"\n"
        f"command  = {json.dumps(wb_watch_token_var_cmd)}\n"
        f"interval = \"{WATCH_INTERVAL}\"\n"
        f"timeout  = \"10s\"\n"
        f"cooldown = \"60s\"\n"
        f"max_notices_per_hour = 20\n"
        f"notify   = {json.dumps(WATCH_NOTIFY)}\n"
    )


def proc_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return None


def alive(pid):
    """True if the pid is visible here (also when owned by another user); a zombie counts as gone."""
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            return f.read().rsplit(b")", 1)[1].split()[0] != b"Z"
    except (OSError, IndexError):
        return True


def namespace_info():
    """Boot id and network namespace of this process (None where /proc does not tell)."""
    info = {}
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            info["boot_id"] = f.read().strip()
    except OSError:
        info["boot_id"] = None
    try:
        info["netns"] = os.readlink("/proc/self/ns/net")
    except OSError:
        info["netns"] = None
    return info


def server_up(pids):
    """True: the recorded address accepts connections. False: it is shown to be down (refused). None: unknown."""
    try:
        url = urllib.parse.urlsplit(pids["url"])
        host, port = url.hostname, url.port or (443 if url.scheme == "https" else 80)
        if not host:
            return None
        with socket.create_connection((host, port), timeout=3):
            return True
    except ConnectionRefusedError:
        # a loopback refusal seen from another network namespace of the same boot proves nothing
        here = namespace_info()
        other_ns = (pids.get("netns") and pids["netns"] != here["netns"] and pids.get("boot_id") == here["boot_id"])
        return None if other_ns and is_loopback(host) else False
    except (KeyError, TypeError, AttributeError, ValueError, OSError):
        return None


def scrubbed_env(extra):
    """Inherited env minus WB_* and NANOPI_* agent variables, plus the given vars."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("WB_") and not k.startswith("NANOPI_")}
    env.update(extra)
    return env


def runner_loop(root):
    """Background runner: repeatedly run the scripted runner pass (worker.py runner) through wb with the runner token."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    while True:
        out = subprocess.run([sys.executable, "-B", WORKER, "runner"], capture_output=True, text=True,
                             env=os.environ)
        if out.returncode:
            print(f"runner pass failed ({out.returncode}): {out.stderr.strip()[:300]}", flush=True)
        time.sleep(RUNNER_INTERVAL)


HOST_LABEL = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")


def check_host(host):
    """Return an error message for an unusable --host, else None. Plain IPv4 address or hostname only."""
    if re.fullmatch(r"[0-9.]+", host):
        try:
            ip = ipaddress.IPv4Address(host)
        except ValueError:
            return f"--host {host!r} is not a valid IPv4 address"
        if ip.is_unspecified:
            return ("--host 0.0.0.0 is refused: it is a bind-all address that clients cannot connect to. "
                    "Pass the concrete LAN IP of this machine (e.g. --host \"$WB_HOST\")")
        return None
    if len(host) > 253 or not all(HOST_LABEL.match(part) for part in host.split(".")):
        return f"--host {host!r} must be a plain IPv4 address or hostname (no scheme, port or path)"
    return None


def is_loopback(host):
    return host == "localhost" or host.startswith("127.")


def pick_workflow(fixture):
    """Workflow of a run: $WB_WORKFLOW, else the fixture's "workflow", else the default. Raises ValueError (message in
    Chinese, shown by wb-start.sh) when the chosen name is not registered in workbench.WORKFLOWS."""
    name, source = os.environ.get("WB_WORKFLOW"), "环境变量 WB_WORKFLOW"
    if not name:
        name, source = codetask.fixture_workflow(fixture), f"fixtures/{fixture}/fixture.json 的 workflow"
        if name is None:
            return DEFAULT_WORKFLOW
    if name not in WORKFLOWS:
        raise ValueError(f"未知工作流 {name!r}（来自{source}）；可用: {', '.join(WORKFLOWS)}")
    return name


def load_experience(path, sha256):
    """The bundle of a confirmed import. Raises ValueError: unreadable, another hash than confirmed, or invalid."""
    def unique(pairs):
        out = dict(pairs)
        if len(out) != len(pairs):  # what the reviewer read must be what is imported
            raise ValueError("duplicate JSON key")
        return out
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise ValueError(f"cannot read {path}: {e.strerror}")
    if hashlib.sha256(raw).hexdigest() != sha256.lower():  # the hash of the file is not offered for copying
        raise ValueError("--import-sha256 does not match the file; review it, then take its sha256")
    bundle = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    problem = experience_problem(bundle)
    if problem:
        raise ValueError(problem)
    return bundle


def setup(args):
    root = os.path.abspath(args.root)
    if os.path.exists(os.path.join(root, "pids")):
        sys.exit(f"{root} already has a resident setup (pids file). Stop it first: "
                 f"python3 -B {__file__} --stop {root}")
    if not args.url:
        problem = check_host(args.host)
        if problem:
            sys.exit(problem)
    fixture = os.path.join(HERE, "fixtures", args.fixture)
    if not os.path.isdir(fixture):
        sys.exit(f"unknown fixture: {args.fixture}")
    if args.workflow == "auto":
        try:
            args.workflow = pick_workflow(args.fixture)
        except ValueError as e:
            sys.exit(str(e))
    if args.workflow and args.workflow not in WORKFLOWS:
        sys.exit(f"unknown workflow: {args.workflow} (known: {', '.join(WORKFLOWS)})")
    policy = None
    if args.adopt_policy:  # read before anything starts; the server validates the content
        try:
            with open(args.adopt_policy, encoding="utf-8") as f:
                policy = json.load(f)
        except (OSError, ValueError) as e:
            sys.exit(f"--adopt-policy: {e}")
        if policy is None or args.workflow not in EXPERIENCE_WORKFLOWS:
            sys.exit("--adopt-policy needs a policy object and --workflow flywheel-v2 or flywheel-v3")
    experience = None
    if args.import_experience is not None or args.import_sha256 is not None:  # checked before anything starts
        if args.import_experience is None or args.import_sha256 is None:
            sys.exit("--import-experience and --import-sha256 must be given together")
        if args.workflow not in EXPERIENCE_WORKFLOWS:
            sys.exit("experience_unsupported_run: --import-experience needs --workflow flywheel-v2 or flywheel-v3")
        try:
            experience = load_experience(args.import_experience, args.import_sha256)
        except (ValueError, RecursionError) as e:
            sys.exit(f"experience_invalid: {e}")
    delegation = os.environ.get("WB_DELEGATION", "") if args.delegation is None else args.delegation
    delegation = delegation and os.path.abspath(delegation)
    for d in ("env", "E", "V"):
        os.makedirs(os.path.join(root, d), exist_ok=True)
    os.chmod(os.path.join(root, "env"), 0o700)

    if args.url:
        admin = os.environ.get("WB_ADMIN_TOKEN", "")
        if not admin:
            sys.exit("--url needs WB_ADMIN_TOKEN in the environment (used only for POST /runs)")
        base, server, server_pid = args.url.rstrip("/"), None, None
    else:
        admin = secrets.token_hex(16)
        server = subprocess.Popen([sys.executable, "-B", SERVER, os.path.join(root, "ledger.sqlite"), str(args.port), args.host],
                                  stdout=subprocess.PIPE, stderr=open(os.path.join(root, "server.log"), "w"),
                                  text=True, cwd=HERE, start_new_session=True,
                                  env={**{k: v for k, v in os.environ.items() if k != "WB_DOCKER"},
                                       "WB_ADMIN_TOKEN": admin,
                                       **({"WB_DELEGATION": delegation}
                                          if delegation or "WB_DELEGATION" in os.environ else {})})
        port = server.stdout.readline().strip()
        if not port.isdigit():
            server.kill()
            sys.exit(f"workbench server did not start; see {os.path.join(root, 'server.log')}")
        base, server_pid = f"http://{args.host}:{port}", server.pid

    runner = senate = None
    try:
        created = call(base, "POST", "/runs",
                       {"kind": "code", "fixture": args.fixture, "max_candidates": args.max_candidates,
                        "human_gate": "v_relay",
                        **({} if policy is None else {"adopt_policy": policy}),
                        **({} if experience is None else {"experience": experience}),
                        **({"workflow": args.workflow} if args.workflow else {})}, token=admin)
        run_id, tokens, watch = created["run_id"], created["tokens"], created["watch_tokens"]
        observer = created["observer_token"]
        extra = {role: created.get(role + "_token") for role in ("delegate", "senator")} if delegation else {}
        if not all(extra.values()):
            if server is not None:
                server.kill()
            sys.exit("delegation: the server's response has no delegate_token and senator_token; "
                     "is WB_DELEGATION set for that server?")

        path_value = f"{HERE}{os.pathsep}{os.environ.get('PATH', '')}"  # expanded now: readable without a shell
        for role in ("E", "V"):
            write_private(os.path.join(root, "env", f"{role}.env"),
                          f"WB_URL={shlex.quote(base)}\n"
                          f"WB_TOKEN={shlex.quote(tokens[role])}\n"
                          f"WB_WATCH_TOKEN={shlex.quote(watch[role])}\n"
                          f"PATH={shlex.quote(path_value)}\n")
            workdir = os.path.join(root, role, ".nanopi")
            os.makedirs(workdir, exist_ok=True)
            with open(os.path.join(workdir, "config.toml"), "w") as f:
                # the watch token is read from the env file at launch; the command only names it
                f.write(watch_toml(f"WB_TOKEN=$WB_WATCH_TOKEN {shlex.quote(WB)} inbox --watch"))
        write_private(os.path.join(root, "observer.token"), observer + "\n")

        runner_env = scrubbed_env({"WB_URL": base, "WB_TOKEN": tokens["runner"]})
        runner = subprocess.Popen([sys.executable, "-B", os.path.abspath(__file__), "--runner-loop", root],
                                  stdin=subprocess.DEVNULL, stdout=open(os.path.join(root, "runner.log"), "w"),
                                  stderr=subprocess.STDOUT, env=runner_env, start_new_session=True)
        if delegation:
            for role, token in extra.items():
                write_private(os.path.join(root, "env", f"{role}.env"),
                              f"WB_URL={shlex.quote(base)}\nWB_TOKEN={shlex.quote(token)}\n")
            senate_env = scrubbed_env({"WB_URL": base, "WB_TOKEN": extra["senator"],
                                       **{k: v for k, v in os.environ.items() if k == "NANOPI_PROFILE"}})
            # in the caller's directory: a relative --nanopi-bin means the same to both
            senate = subprocess.Popen([sys.executable, "-B", SENATE, f"--nanopi-bin={args.nanopi_bin}"],
                                      stdin=subprocess.DEVNULL, stdout=open(os.path.join(root, "senate.log"), "w"),
                                      stderr=subprocess.STDOUT, env=senate_env, start_new_session=True)
        with open(os.path.join(root, "pids"), "w") as f:
            json.dump({"url": base, "run": run_id, "server": server_pid, "runner": runner.pid,
                       **({"senate": senate.pid} if senate else {}),
                       "started_by_setup": server_pid is not None, **namespace_info()}, f, indent=2)
    except Exception:
        for p in (senate, runner, server):
            if p is not None and p.poll() is None:
                p.kill()
        raise

    def launch(role, model, program=args.nanopi_bin):
        cmd = (f"cd {shlex.quote(os.path.join(root, role))} && set -a && . {shlex.quote(os.path.join(root, 'env', role + '.env'))} "
               f"&& set +a && unset {' '.join(SCRUB_NANOPI)} && "
               f'TMPDIR="$({shlex.quote(WB)} tmpdir)" && export TMPDIR && '  # `export X=$(...)` would hide a failure
               f"{program} -a --skill {shlex.quote(SKILL)} -S -C")
        return cmd + (f" --model {shlex.quote(model)}" if model else "")

    print(f"run {run_id}  root {root}  url {base}" + (f"  workflow {args.workflow}" if args.workflow else ""))
    print(f"env files:  {root}/env/E.env, {root}/env/V.env (mode 600)")
    print(f"workdirs:   {root}/E, {root}/V (each .nanopi/config.toml with one [[watch]])")
    print(f"runner:     pid {runner.pid} (log {root}/runner.log)")
    if delegation:
        print(f"delegation: table {delegation}; {root}/env/delegate.env, {root}/env/senator.env (mode 600)")
        print(f"senators:   pid {senate.pid} (log {root}/senate.log); not restarted if it ends")
    print()
    print("launch E (terminal 1):")
    print("  " + launch("E", args.model_e))
    print("launch V (terminal 2):")
    print("  " + launch("V", args.model_v))
    print()
    print("trust: the launch uses -a, which trusts this project's .nanopi/ for that run only, so the watch runs.")
    print("       To trust it permanently, see the trust section of the nanopi README (saved under ~/.nanopi/trust/).")
    print(f"dashboard:  {base}/ui")
    print("人工决定：候选到达 awaiting_decision 后，在 V 的 TUI 里回答“采纳”或“驳回+原因”（记录为由 V 转述）。")
    if not args.url and not is_loopback(args.host):
        print(f"WARNING: server bound to {args.host}: tokens travel in plaintext HTTP on the LAN; use only on a trusted network.")
    print(f"observer token: {root}/observer.token (mode 600) - paste it into the page")
    print(f"stop:       python3 -B {os.path.abspath(__file__)} --stop {root}")
    models = {"E": args.model_e, "V": args.model_v}
    container_cmd.report(root, HERE, base, args.nanopi_bin,
                         lambda role, program: launch(role, models[role], shlex.quote(program)),
                         secret=[delegation, *(os.path.join(root, "env", r + ".env") for r in ("delegate", "senator"))]
                         if delegation else [])
    return 0


def pending_wrapup(root, run_id):
    """The status of the run's unfinished wrap-up in ROOT/ledger.sqlite, else None (no ledger, table or record).
    Read-only. A ledger that exists but cannot be read raises sqlite3.Error."""
    path = os.path.join(root, "ledger.sqlite")
    if not os.path.isfile(path):
        return None
    db = sqlite3.connect("file:" + urllib.parse.quote(path) + "?mode=ro", uri=True)
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wrapup_events'").fetchone():
            return None
        r = db.execute("SELECT status FROM wrapup_events WHERE run_id=? ORDER BY seq DESC LIMIT 1",
                       (run_id,)).fetchone()
        return r[0] if r and r[0] in WRAPUP_OPEN else None
    finally:
        db.close()


def stop(root, force=False):
    root = os.path.abspath(root)
    path = os.path.join(root, "pids")
    if not os.path.exists(path):
        sys.exit(f"no pids file in {root}: nothing to stop")
    with open(path) as f:
        pids = json.load(f)
    try:  # before any signal
        status = pending_wrapup(root, pids.get("run"))
        problem = status and f"wrapup_pending: {status}（运行 {pids.get('run')} 的收尾未结束）"
    except sqlite3.Error as e:
        problem = f"无法读取账本，不能确认收尾是否结束（{e}）"
    if problem:
        if not force:
            sys.exit(f"{problem}；未发送任何信号，保留 pids 文件。确要停止请加 --force。")
        print(f"警告: {problem}；因 --force 仍然停止。")
    targets = [("senate", pids.get("senate"), SENATE), ("runner", pids.get("runner"), "--runner-loop"),
               ("server", pids.get("server"), SERVER)]
    state = {}  # name -> "stopped" | "foreign" (alive, not ours) | "missing" (not visible here)
    for name, pid, marker in targets:
        if not pid:
            continue
        if not alive(pid):
            state[name] = "missing"
            continue
        cmd = proc_cmdline(pid) or ""
        if marker not in cmd:
            state[name] = "foreign"
            print(f"skip {name} pid {pid}: not our process")
            continue
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            if not alive(pid):
                break
            time.sleep(0.1)
        if alive(pid):
            os.kill(pid, signal.SIGKILL)
        state[name] = "stopped"
        print(f"stopped {name} pid {pid}")

    own_server = bool(pids.get("server"))  # false with --url: that server is not ours and may stay up
    # senate.py may have ended by itself; only without a runner found here may it be running elsewhere
    lost = [n for n in ("runner", "senate") if state.get(n) == "missing" and state.get("runner") != "stopped"]
    up = server_up(pids) if own_server or state.get("runner") != "stopped" else None
    problems = [f"{name} pid {pids[name]} 存活但不是本次启动的进程（未发送任何信号）"
                for name, what in state.items() if what == "foreign"]
    if own_server:
        if up:
            problems.append(f"服务地址 {pids.get('url')} 仍可连接")
        if state.get("server") == "missing" and up is not False:
            problems.append(f"本环境找不到 server pid {pids['server']}，且无法确认服务已停止")
        # a stopped server of ours shows the server is down even without a recorded address
        down = up is False or (up is None and state.get("server") == "stopped")
    else:
        down = up is False
    if not down:
        problems += [f"本环境找不到 {n} pid {pids[n]}，无法确认它已停止" for n in lost]
    if problems:
        sys.exit("未能确认已停止，保留 pids 文件: " + path + "\n  - " + "\n  - ".join(problems) +
                 "\n进程可能是在宿主机或另一个容器中启动的：请在启动它的终端环境中执行 stop。")

    if state.get("runner") == "missing":
        print(f"警告: 本环境找不到 runner pid {pids['runner']}，无法核实；若它在其他环境中运行，请到该环境结束它。")
    if state.get("senate") == "missing":
        print(f"警告: 本环境找不到 senate pid {pids['senate']}（可能已自行结束）。")
    os.remove(path)
    if "stopped" not in state.values():
        print("进程已不存在，已清理 pids 文件（run data kept in " + root + ")")
    else:
        print("resident setup stopped (run data kept in " + root + ")")
    if not own_server:
        print(f"--url 模式: 外部服务 {pids.get('url')} 不由本脚本启动，未停止。")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help="setup directory (created)")
    ap.add_argument("--port", type=int, default=0, help="server port (0 = ephemeral)")
    ap.add_argument("--host", default=os.environ.get("WB_HOST") or "127.0.0.1", metavar="$WB_HOST",
                    help="bind address and URL host for the started server (default $WB_HOST, else 127.0.0.1; "
                         "IPv4/hostname, not 0.0.0.0; non-loopback = plaintext HTTP on the LAN; ignored with --url)")
    ap.add_argument("--url", default=None, help="reuse a running workbench server (needs WB_ADMIN_TOKEN)")
    ap.add_argument("--fixture", default="textstats")
    ap.add_argument("--max-candidates", type=int, default=3)
    ap.add_argument("--workflow", default=None, help="opt-in workflow for the code run: a registered name (e.g. flywheel-v1), or auto "
                         "($WB_WORKFLOW, else the fixture's \"workflow\", else flywheel-v1); default: plain run")
    ap.add_argument("--adopt-policy", default=None, metavar="FILE",
                    help="JSON conditional adoption policy for the run (needs --workflow flywheel-v2 or v3)")
    ap.add_argument("--import-experience", default=None, metavar="FILE",
                    help="reviewed `handoff.py export` bundle for the new run (needs --workflow flywheel-v2 or v3)")
    ap.add_argument("--import-sha256", default=None, metavar="HEX",
                    help="SHA-256 of that file: the confirmation that you have read it")
    ap.add_argument("--model-e", default=None, help="nanopi --model for the E TUI")
    ap.add_argument("--model-v", default=None, help="nanopi --model for the V TUI")
    ap.add_argument("--nanopi-bin", default="nanopi")
    ap.add_argument("--delegation", default=None, metavar="FILE",
                    help="permission table for monitored delegation (default $WB_DELEGATION; \"\" = off)")
    ap.add_argument("--stop", metavar="ROOT", help="stop the processes of a setup")
    ap.add_argument("--force", action="store_true", help="with --stop: stop even while a wrap-up is unfinished")
    ap.add_argument("--runner-loop", metavar="ROOT", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.runner_loop:
        runner_loop(args.runner_loop)
        return 0
    if args.stop:
        return stop(args.stop, args.force)
    if not args.root:
        ap.error("--root DIR is required")
    return setup(args)


if __name__ == "__main__":
    sys.exit(main())
