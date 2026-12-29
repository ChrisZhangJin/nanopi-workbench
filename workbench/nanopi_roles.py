#!/usr/bin/env python3
"""Real nanopi as both V and E (pull only) on a code run, with the deterministic docker runner.

The harness starts the server, has an admin create one `code` run (fixtures/textstats, max_candidates 3) and then
loops: the scripted runner client (worker.py runner -> runner_code.py, docker-isolated) polls; for each of V and E a
read-only pre-check (`wb inbox --watch` with that role's WATCH token, standing in for the future [[watch]] sidecar)
counts work items; only if count > 0 is `nanopi -p` woken for that role, in its own persistent workspace dir.
Each role's nanopi gets only WB_URL and its own role WB_TOKEN (every other WB_*/NANOPI_* agent variable is scrubbed).
No role token, watch token or admin token ever goes to another role. Nothing here parses nanopi output into a
submission; the agents call `wb` themselves. The human only creates the run.

Bounds: at most 10 wakes in total, stop at awaiting_decision, or after 2 consecutive rounds where neither the runner
nor any role had work. A wake is `nanopi -p --output json --skill skill/workbench -S -C --no-hooks --max-turns 40
--token-budget 600000` with a 900 s timeout; no --tools (E keeps the agent tool).

Usage: python3 -B nanopi_roles.py [--nanopi-bin PATH] [--root DIR] [--model NAME] [--model-e NAME] [--model-v NAME]
(--model sets both roles; --model-e / --model-v override it for that role only)
(exit 0 when awaiting_decision is reached). Artifacts: summary.json, wake-NN-ROLE/{session.jsonl,envelope.json,
stderr.log,prompt.txt}, ws-V/ and ws-E/ (persistent per-role workspaces).
"""
import argparse, json, os, secrets, shutil, subprocess, sys, tempfile, time
from workbench import call
from nanopi_pull import inspect_session

HERE = os.path.dirname(os.path.abspath(__file__))
WB = os.path.join(HERE, "wb")
WORKER = os.path.join(HERE, "worker.py")
SKILL = os.path.join(HERE, "skill", "workbench")
FIXTURE = "textstats"
MAX_CANDIDATES = 3
MAX_WAKES = 10
MAX_TURNS = 40
TOKEN_BUDGET = 600000
WAKE_TIMEOUT = 900
MAX_ROUNDS = 40
IDLE_ROUNDS_STOP = 2
ROLES = ("V", "E")
WAKE_PROMPT = "Check your workbench inbox and handle any work items. Role: {role}."
KEEP_NANOPI_ENV = {"NANOPI_PROFILE"}


def scrubbed(environ, base, token, bindir):
    """Env for one role's process: no WB_* or NANOPI_* agent variables inherited, only WB_URL/WB_TOKEN and wb on PATH."""
    env = {k: v for k, v in environ.items()
           if not k.startswith("WB_") and (not k.startswith("NANOPI_") or k in KEEP_NANOPI_ENV)}
    env.update(WB_URL=base, WB_TOKEN=token, PATH=bindir + os.pathsep + environ.get("PATH", ""))
    return env


def wb_json(base, token, bindir, *args):
    out = subprocess.run([sys.executable, "-B", WB, *args], capture_output=True, text=True,
                         env=scrubbed(os.environ, base, token, bindir))
    if out.returncode != 0:
        raise SystemExit(f"wb {args[0]} failed ({out.returncode}): {out.stderr.strip()}")
    return json.loads(out.stdout)


def run_runner(base, token, bindir):
    """One pass of the scripted runner client (worker.py runner); returns the number of items handled."""
    env = scrubbed(os.environ, base, token, bindir)
    if "WB_DOCKER" in os.environ:  # the runner client only: which docker it calls; role wakes never get it
        env["WB_DOCKER"] = os.environ["WB_DOCKER"]
    out = subprocess.run([sys.executable, "-B", WORKER, "runner"], capture_output=True, text=True, env=env)
    if out.returncode != 0:
        raise SystemExit(f"runner client failed ({out.returncode}): {out.stderr.strip()}")
    return int(out.stdout.strip() or 0)


def role_model(role, args):
    """Effective model for a role: its own --model-X flag, else the shared --model, else None (nanopi default)."""
    own = {"E": args.model_e, "V": args.model_v}[role]
    return own or args.model


def wake(role, nanopi_bin, wake_dir, workdir, env, model=None):
    """One bounded `nanopi -p` wake for one role. Saves prompt, session, envelope, stderr; returns a record."""
    os.makedirs(wake_dir, exist_ok=True)
    os.makedirs(workdir, exist_ok=True)
    session = os.path.join(wake_dir, "session.jsonl")
    prompt = WAKE_PROMPT.format(role=role)
    cmd = [nanopi_bin, "-p", "--output", "json", "--max-turns", str(MAX_TURNS),
           "--token-budget", str(TOKEN_BUDGET), "--no-hooks", "-C", "-S", "--skill", SKILL,
           "--session-file", session]
    if model:
        cmd += ["--model", model]
    with open(os.path.join(wake_dir, "prompt.txt"), "w") as f:
        f.write(prompt)
    rec = {"role": role, "cmd": cmd[1:], "dir": wake_dir, "workdir": workdir, "session": session,
           "envelope": os.path.join(wake_dir, "envelope.json"), "model_arg": model}
    with open(os.path.join(wake_dir, "env-names.json"), "w") as f:  # names only, never values
        json.dump(sorted(env), f, indent=2)
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=workdir, env=env,
                              timeout=WAKE_TIMEOUT)
        rec["exit_code"], stdout, stderr = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as e:
        rec["exit_code"] = "timeout"
        stdout = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        stderr = e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")
    rec["seconds"] = round(time.time() - t0, 1)
    with open(rec["envelope"], "w") as f:
        f.write(stdout)
    with open(os.path.join(wake_dir, "stderr.log"), "w") as f:
        f.write(stderr)
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    try:
        env_obj = json.loads(lines[-1]) if lines else {}
    except ValueError:
        env_obj = {}
    rec["status"] = env_obj.get("status") or env_obj.get("finish_reason")
    rec["usage"] = env_obj.get("usage") or {}
    rec["model"] = env_obj.get("model")
    return rec


def leak_check(rec, own, others):
    """Tokens found in this wake's transcript or envelope: its own token (expected to be absent too) and any other
    role's/watch token (must never appear)."""
    texts = []
    for path in (rec["session"], rec["envelope"]):
        if os.path.exists(path):
            with open(path) as f:
                texts.append(f.read())
    blob = "\n".join(texts)
    return {"own_token_seen": own in blob, "other_tokens_seen": sorted(n for n, t in others.items() if t in blob)}


def public_events(view):
    """Timeline events for the summary. Private acceptance file bodies are dropped (names and sha256 only are kept)."""
    out = []
    for e in view["events"]:
        payload = e["payload"]
        if e["kind"] == "acceptance_frozen":
            payload = {half: {k: v for k, v in payload[half].items() if k != "files"}
                       | {"files": sorted(payload[half].get("files", {}))}
                       for half in ("public", "private") if half in payload}
        out.append([e["seq"], e["kind"], e["actor"], payload])
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--nanopi-bin", default="nanopi")
    ap.add_argument("--root", default=None, help="run dir (default: new temp dir)")
    ap.add_argument("--model", default=None, help="nanopi --model for both roles (default: not passed)")
    ap.add_argument("--model-e", default=None, help="nanopi --model for E only (overrides --model)")
    ap.add_argument("--model-v", default=None, help="nanopi --model for V only (overrides --model)")
    args = ap.parse_args(argv)
    if "WB_DOCKER" in os.environ:  # a substitute docker may not isolate: no real model's code goes near it
        found = shutil.which(args.nanopi_bin)
        found = found and os.path.realpath(found)
        fakes = [os.path.realpath(os.path.join(HERE, "testdata", n)) for n in ("fake_nanopi", "fake_nanopi_code")]
        if found not in fakes:
            raise SystemExit("WB_DOCKER is set: only the fake nanopi of testdata/ may run with it; unset WB_DOCKER")
        args.nanopi_bin = found  # wakes run in another directory
    root = args.root or tempfile.mkdtemp(prefix="nanopi-roles-")
    os.makedirs(root, exist_ok=True)
    bindir = os.path.join(root, "bin")
    os.makedirs(bindir, exist_ok=True)
    if not os.path.exists(os.path.join(bindir, "wb")):
        os.symlink(WB, os.path.join(bindir, "wb"))
    admin = secrets.token_hex(16)
    server = subprocess.Popen([sys.executable, "-B", os.path.join(HERE, "workbench.py"),
                               os.path.join(root, "ledger.sqlite"), "0"], stdout=subprocess.PIPE, text=True,
                              cwd=HERE, env={**os.environ, "WB_ADMIN_TOKEN": admin})
    wakes, stop, idle = [], None, 0
    try:
        base = f"http://127.0.0.1:{int(server.stdout.readline())}"
        created = call(base, "POST", "/runs", {"kind": "code", "fixture": FIXTURE,
                                              "max_candidates": MAX_CANDIDATES}, token=admin)
        run, tokens, watch = created["run_id"], created["tokens"], created["watch_tokens"]
        secrets_by_role = {f"role:{r}": t for r, t in tokens.items()} | {f"watch:{r}": t for r, t in watch.items()}
        print("run", run, "root", root, flush=True)
        envs = {r: scrubbed(os.environ, base, tokens[r], bindir) for r in ROLES}
        for rnd in range(MAX_ROUNDS):
            handled = run_runner(base, tokens["runner"], bindir)
            if call(base, "GET", "/task", token=tokens["human"])["run"]["state"] == "awaiting_decision":
                stop = "awaiting_decision"
                break
            did = False
            for role in ROLES:  # pre-check with the watch token; the role token is only given to nanopi
                pending = wb_json(base, watch[role], bindir, "inbox", "--watch")["count"]
                if not pending:
                    continue
                if len(wakes) >= MAX_WAKES:
                    stop = f"wake cap {MAX_WAKES} reached with {role} item(s) pending"
                    break
                wake_dir = os.path.join(root, f"wake-{len(wakes) + 1:02d}-{role}")
                rec = wake(role, args.nanopi_bin, wake_dir, os.path.join(root, f"ws-{role}"), envs[role],
                           role_model(role, args))
                rec["pending_before"] = pending
                rec["pending_after"] = wb_json(base, watch[role], bindir, "inbox", "--watch")["count"]
                rec["transcript"] = inspect_session(rec["session"], tokens[role])
                rec["leaks"] = leak_check(rec, tokens[role],
                                          {k: v for k, v in secrets_by_role.items() if v != tokens[role]})
                wakes.append(rec)
                did = True
                print(f"wake {len(wakes)} {role}: exit {rec['exit_code']} status {rec['status']} {rec['seconds']}s "
                      f"pending {pending}->{rec['pending_after']} session {rec['session']}", flush=True)
            if stop:  # wake cap hit
                break
            idle = 0 if (handled or did) else idle + 1
            if idle >= IDLE_ROUNDS_STOP:
                stop = f"no work for {IDLE_ROUNDS_STOP} consecutive rounds"
                break
        else:
            stop = f"round cap {MAX_ROUNDS} reached"
        view = call(base, "GET", "/timeline", token=tokens["human"])
        per_role = {}
        for r in ROLES:
            ws = [w for w in wakes if w["role"] == r]
            usage = {k: sum(int((w["usage"] or {}).get(k) or 0) for w in ws)
                     for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")}
            per_role[r] = {"model": role_model(r, args), "wakes": len(ws), "model_calls": sum(w["transcript"]["model_calls"] for w in ws),
                           "agent_calls": sum(w["transcript"]["agent_calls"] for w in ws), "usage": usage}
        summary = {"run": run, "root": root, "stop": stop, "model_arg": args.model,
                   "models": {r: role_model(r, args) for r in ROLES}, "rounds": rnd + 1,
                   "state": view["run"]["state"], "candidates": view["run"]["candidates"], "per_role": per_role,
                   "events": public_events(view), "wakes": wakes}
        with open(os.path.join(root, "summary.json"), "w") as f:
            json.dump(summary, f, indent=2, sort_keys=True)
        print("events", " -> ".join(f"{k}({a})" for _, k, a, _ in summary["events"]))
        print("state", summary["state"], "stop", stop, "wakes", len(wakes), "per_role", json.dumps(per_role))
        print("summary", os.path.join(root, "summary.json"))
        return 0 if summary["state"] == "awaiting_decision" else 1
    finally:
        server.terminate()
        server.wait(timeout=3)
        server.stdout.close()


if __name__ == "__main__":
    sys.exit(main())
