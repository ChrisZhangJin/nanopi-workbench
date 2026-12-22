#!/usr/bin/env python3
"""Real nanopi as E, pull model only: the skill + `wb` on PATH + WB_URL/WB_TOKEN in its environment.

The harness starts the server, creates one run, keeps scripted V and runner pull clients (worker.py) polling,
and on each round does a cheap *pre-check* (`wb inbox --watch` with E's watch token, read-only; counts work items
only, so chat items alone never wake the model) before waking nanopi. The watch token never goes to nanopi.
A wake is `nanopi -p` with a short prompt; nanopi itself must call `wb next`/`wb submit`/`wb ack`.
Nothing here parses nanopi output into a submission. After the run the transcripts are inspected
(read-only) to report which `wb` commands nanopi ran, whether the token leaked, and sub-agent use.

Usage: python3 -B nanopi_pull.py [--nanopi-bin PATH] [--root DIR] [--tools LIST] [--model NAME]
(exit 0 when awaiting_decision is reached). --tools/--model are passed through to nanopi; default: not passed.
"""
import argparse, json, os, re, secrets, subprocess, sys, tempfile, time
from workbench import call

HERE = os.path.dirname(os.path.abspath(__file__))
WB = os.path.join(HERE, "wb")
SKILL = os.path.join(HERE, "skill", "workbench")
MAX_WAKES = 4
MAX_TURNS = 15
TOKEN_BUDGET = 300000
WAKE_TIMEOUT = 600
MAX_ROUNDS = 12
WAKE_PROMPT = "Check your workbench inbox and handle any work items."
KEEP_NANOPI_ENV = {"NANOPI_PROFILE"}
DROP_ENV = {"WB_ADMIN_TOKEN", "WB_URL", "WB_TOKEN"}


def nanopi_env(environ, base, token, bindir):
    """Scrub inherited agent-mode NANOPI_* and any workbench secrets; add only WB_URL/WB_TOKEN and wb on PATH."""
    env = {k: v for k, v in environ.items()
           if (not k.startswith("NANOPI_") or k in KEEP_NANOPI_ENV) and k not in DROP_ENV}
    env.update(WB_URL=base, WB_TOKEN=token, PATH=bindir + os.pathsep + environ.get("PATH", ""))
    return env


def wb_json(base, token, *args):
    env = {**os.environ, "WB_URL": base, "WB_TOKEN": token}
    out = subprocess.run([sys.executable, "-B", WB, *args], env=env, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(f"wb {args[0]} failed ({out.returncode}): {out.stderr.strip()}")
    return json.loads(out.stdout)


def poll_scripted(base, tokens):
    """One poll each for the deterministic V and runner pull clients; returns items handled."""
    handled = 0
    for role in ("V", "runner"):
        env = {**os.environ, "WB_URL": base, "WB_TOKEN": tokens[role]}
        out = subprocess.run([sys.executable, "-B", os.path.join(HERE, "worker.py"), role],
                             env=env, capture_output=True, text=True)
        if out.returncode != 0:
            raise SystemExit(f"{role} client failed ({out.returncode}): {out.stderr.strip()}")
        handled += int(out.stdout.strip() or 0)
    return handled


def wake(nanopi_bin, wake_dir, env, tools=None, model=None):
    """One bounded nanopi print-mode wake. Saves prompt, session, envelope, stderr; returns a record."""
    os.makedirs(wake_dir, exist_ok=True)
    session = os.path.join(wake_dir, "session.jsonl")
    cmd = [nanopi_bin, "-p", "--output", "json", "--max-turns", str(MAX_TURNS),
           "--token-budget", str(TOKEN_BUDGET), "--no-hooks", "-C", "-S", "--skill", SKILL,
           "--session-file", session]
    if tools:
        cmd += ["--tools", tools]
    if model:
        cmd += ["--model", model]
    with open(os.path.join(wake_dir, "prompt.txt"), "w") as f:
        f.write(WAKE_PROMPT)
    rec = {"cmd": cmd[1:], "dir": wake_dir, "session": session, "envelope": os.path.join(wake_dir, "envelope.json")}
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, input=WAKE_PROMPT, capture_output=True, text=True, cwd=wake_dir,
                              env=env, timeout=WAKE_TIMEOUT)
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
    rec["status"] = env_obj.get("status")
    rec["usage"] = env_obj.get("usage")
    rec["model"] = env_obj.get("model")
    return rec


WB_CMD = re.compile(r"(?:^|[\s;&|(/])wb\s+(whoami|next|inbox|show|ack|say|submit)\b")


def inspect_session(path, token):
    """Read-only transcript facts: tool calls, wb subcommands nanopi ran, token leak, sub-agent use."""
    facts = {"tool_calls": 0, "tools": {}, "wb": {}, "agent_calls": 0, "token_in_transcript": False,
             "model_calls": 0, "tool_call_batches": 0, "assistant_messages": 0}
    if not os.path.exists(path):
        facts["missing"] = True
        return facts
    with open(path) as f:
        text = f.read()
    facts["token_in_transcript"] = token in text
    prev = None  # previous record's role-ish tag: "tool_call", "assistant", or the record type
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        kind = rec.get("type")
        tag = "assistant" if kind == "message" and rec.get("role") == "assistant" else kind
        if tag in ("tool_call", "assistant") and prev not in ("tool_call", "assistant"):
            # a model response starts after a user message / tool result; parallel tool_calls and text that
            # precedes them belong to the same response
            facts["model_calls"] += 1
        if tag == "assistant":
            facts["assistant_messages"] += 1
        if tag == "tool_call" and prev != "tool_call":
            facts["tool_call_batches"] += 1
        prev = tag
        if kind != "tool_call":
            continue
        name = rec.get("tool_name", "")
        facts["tool_calls"] += 1
        facts["tools"][name] = facts["tools"].get(name, 0) + 1
        if name in ("agent", "dispatch", "spawn", "task"):
            facts["agent_calls"] += 1
        if name == "bash":
            for sub in WB_CMD.findall(str((rec.get("arguments") or {}).get("command", ""))):
                facts["wb"][sub] = facts["wb"].get(sub, 0) + 1
    return facts


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--nanopi-bin", default="nanopi")
    ap.add_argument("--root", default=None, help="run dir (default: new temp dir)")
    ap.add_argument("--tools", default=None, help="comma-separated nanopi --tools allowlist (default: not passed)")
    ap.add_argument("--model", default=None, help="nanopi --model (default: not passed)")
    args = ap.parse_args(argv)
    root = args.root or tempfile.mkdtemp(prefix="nanopi-pull-")
    os.makedirs(root, exist_ok=True)
    bindir = os.path.join(root, "bin")
    os.makedirs(bindir, exist_ok=True)
    if not os.path.exists(os.path.join(bindir, "wb")):
        os.symlink(WB, os.path.join(bindir, "wb"))
    admin = secrets.token_hex(16)
    server = subprocess.Popen([sys.executable, "-B", os.path.join(HERE, "workbench.py"),
                               os.path.join(root, "ledger.sqlite"), "0"], stdout=subprocess.PIPE, text=True,
                              cwd=HERE, env={**os.environ, "WB_ADMIN_TOKEN": admin})
    wakes, stop = [], None
    try:
        base = f"http://127.0.0.1:{int(server.stdout.readline())}"
        created = call(base, "POST", "/runs", {"task": "add two fixed numbers", "max_candidates": 2}, token=admin)
        run, tokens, watch = created["run_id"], created["tokens"], created["watch_tokens"]
        call(base, "POST", "/say", {"text": "Please verify the fixed-number task.", "key": "h1"},
             token=tokens["human"])
        print("run", run, "root", root, flush=True)
        env = nanopi_env(os.environ, base, tokens["E"], bindir)
        for rnd in range(MAX_ROUNDS):
            poll_scripted(base, tokens)
            if call(base, "GET", "/task", token=tokens["human"])["run"]["state"] == "awaiting_decision":
                stop = "awaiting_decision"
                break
            pending = wb_json(base, watch["E"], "inbox", "--watch")["count"]  # pre-check: chat alone never wakes
            if not pending:
                continue
            if len(wakes) >= MAX_WAKES:
                stop = f"wake cap {MAX_WAKES} reached with {pending} E item(s) pending"
                break
            rec = wake(args.nanopi_bin, os.path.join(root, f"wake-{len(wakes) + 1:02d}"), env, args.tools, args.model)
            rec["pending_before"] = pending
            rec["pending_after"] = wb_json(base, watch["E"], "inbox", "--watch")["count"]
            wakes.append(rec)
            print(f"wake {len(wakes)}: exit {rec['exit_code']} status {rec['status']} {rec['seconds']}s "
                  f"pending {pending}->{rec['pending_after']} session {rec['session']} envelope {rec['envelope']}",
                  flush=True)
        else:
            stop = f"round cap {MAX_ROUNDS} reached"
        view = call(base, "GET", "/timeline", token=tokens["human"])
        for rec in wakes:
            rec["transcript"] = inspect_session(rec["session"], tokens["E"])
            with open(rec["envelope"]) as f:
                rec["transcript"]["token_in_envelope"] = tokens["E"] in f.read()
        summary = {"run": run, "root": root, "stop": stop, "tools": args.tools, "model_arg": args.model,
                   "model_calls_total": sum(w["transcript"]["model_calls"] for w in wakes), "state": view["run"]["state"],
                   "candidates": view["run"]["candidates"],
                   "events": [[e["seq"], e["kind"], e["actor"], e["payload"]] for e in view["events"]],
                   "wakes": wakes}
        with open(os.path.join(root, "summary.json"), "w") as f:
            json.dump(summary, f, indent=2, sort_keys=True)
        print("events", " -> ".join(f"{k}({a})" for _, k, a, _ in summary["events"]))
        print("state", summary["state"], "stop", stop, "wakes", len(wakes), "model_calls", summary["model_calls_total"])
        print("summary", os.path.join(root, "summary.json"))
        return 0 if summary["state"] == "awaiting_decision" else 1
    finally:
        server.terminate()
        server.wait(timeout=3)
        server.stdout.close()


if __name__ == "__main__":
    sys.exit(main())
