#!/usr/bin/env python3
"""Get the opinions of a monitored review: one fresh nanopi process for each attempt the server asks for.

Usage: WB_URL=... WB_TOKEN=... python3 -B senate.py [--once] [--nanopi-bin PATH] [--interval SECONDS]

The token is the senator's (ROOT/env/senator.env). The server names the model and writes both texts; each call costs
what that model costs. --once handles at most one job. Exit status: 0 done or
SIGTERM; 1 no WB_URL/WB_TOKEN, 401/403, an answer refused with 400, or (--once) a server that does not answer as it
should; 2 bad arguments. Nothing restarts a program that has ended: its review waits until it is started again.
"""
import argparse, contextlib, json, os, re, signal, subprocess, sys, tempfile, time
sys.dont_write_bytecode = True
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from delegation import clip

FLAGS = ("-p", "--output", "json", "--tools=", "--no-hooks", "--no-watch", "-C", "-S", "-N", "--no-session",
         "--max-turns", "1")
REQUEST_S = 60


class Fatal(Exception):
    """Ends the program in both modes: asking again could not help."""


class Unavailable(Exception):
    """The server cannot be reached or does not answer as it should."""


class Failed(Exception):
    """A failed attempt: its kind, a detail and the model the envelope named."""
    def __init__(self, kind, detail, model=None):
        super().__init__(kind)
        self.kind, self.detail, self.model = kind, detail, model


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # the token goes to the configured server only


def note(text):
    print("senate: " + text, file=sys.stderr, flush=True)


def request(method, path, data=None):
    """The JSON object of a 200 answer; None for 409 senate_stale."""
    try:
        req = Request(os.environ["WB_URL"].rstrip("/") + path, method=method,
                      data=None if data is None else json.dumps(data).encode(),
                      headers={"Content-Type": "application/json",
                               "Authorization": "Bearer " + os.environ["WB_TOKEN"]})
        try:
            with build_opener(NoRedirect()).open(req, timeout=REQUEST_S) as reply:
                out = json.load(reply)
        except HTTPError as e:
            with e:
                if e.code in (401, 403) or e.code == 400 and data is not None:
                    raise Fatal(f"{method} {path}: HTTP {e.code}")
                if e.code == 409 and str(json.load(e).get("error")).startswith("senate_stale"):
                    return None
            raise Unavailable(f"{method} {path}: HTTP {e.code}")
        if not isinstance(out, dict):
            raise ValueError
        return out
    except (HTTPException, OSError, ValueError, AttributeError) as e:  # the text may repeat what was sent
        raise Unavailable(f"{method} {path}: {type(e).__name__}")


def run_nanopi(nanopi_bin, job):
    """(exit status, stdout, stderr) of one process in a new empty directory. Its process group never outlives this."""
    env = {k: v for k, v in os.environ.items() if k == "NANOPI_PROFILE" or not k.startswith(("WB_", "NANOPI_"))}
    argv = [nanopi_bin, *FLAGS, "--model", job["model"], "--system-prompt", job["system"]]
    # a relative path means what it meant where this program was started, not in the new directory
    program = {"executable": os.path.abspath(nanopi_bin)} if os.sep in nanopi_bin else {}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as cwd, \
            tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        stdin.write(job["prompt"].encode("utf-8"))
        stdin.seek(0)
        proc = None
        try:
            proc = subprocess.Popen(argv, stdin=stdin, stdout=stdout, stderr=stderr, cwd=cwd, env=env,
                                    start_new_session=True, **program)
            status = proc.wait(job["timeout_s"])
        except subprocess.TimeoutExpired:
            raise Failed("timeout", f"no result within {job['timeout_s']} s")
        except (OSError, ValueError) as e:
            raise Failed("error", f"cannot run nanopi: {e}")
        finally:
            if proc is not None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        stdout.seek(0)
        stderr.seek(0)
        return status, stdout.read().decode("utf-8", "replace"), stderr.read().decode("utf-8", "replace")


def _unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


def opinion(status, out, err):
    """{vote, reason, model, account} from the result of a process; the server judges the values."""
    lines = [x for x in out.split("\n") if x.strip()]
    envelope = None
    with contextlib.suppress(ValueError, RecursionError, IndexError):
        envelope = json.loads(lines[-1])
    if not isinstance(envelope, dict):
        envelope = None
    model = envelope and envelope.get("model")
    if status:
        raise Failed("error", f"exit status {status}: {err.strip()[-1000:]}", model)
    if envelope is None:
        raise Failed("format", "the last line of the output is not a JSON object")
    if envelope.get("status") != "completed":
        raise Failed("error", f"nanopi status {envelope.get('status')!r}: {envelope.get('error')}", model)
    try:
        content = [m for m in envelope["messages"] if m.get("role") == "assistant"][-1]["content"]
        if isinstance(content, list):
            content = "".join(block.get("text", "") for block in content)
        text = content.strip()
        fenced = re.fullmatch(r"```[A-Za-z0-9_-]*[ \t]*\r?\n(.*?)```", text, re.S)
        answer = json.loads(fenced[1] if fenced else text, object_pairs_hook=_unique)
        if not isinstance(answer, dict) or set(answer) != {"vote", "reason"}:
            raise ValueError
    except (LookupError, TypeError, AttributeError, ValueError, RecursionError):
        raise Failed("format", "the final message is not a JSON object of exactly vote and reason", model)
    return {**answer, "model": model, "account": envelope.get("account")}


def step(args):
    """Handle the job that is waiting. False when there is none."""
    reply = request("GET", "/senate/next")
    if not isinstance(reply, dict) or "job" not in reply:
        raise Unavailable("GET /senate/next: no job field")
    job = reply["job"]
    if job is None:
        return False
    if not (isinstance(job, dict) and type(job.get("job_id")) is int and type(job.get("timeout_s")) is int
            and all(isinstance(job.get(k), str) for k in ("model", "system", "prompt"))):
        raise Unavailable("GET /senate/next: unusable job")
    try:
        try:
            path, body = "/senate/opinion", opinion(*run_nanopi(args.nanopi_bin, job))
        except OSError as e:  # from the temporary files
            if signal.getsignal(signal.SIGTERM) == signal.SIG_IGN:  # it took the place of terminate()'s exit
                sys.exit(0)
            raise Failed("error", f"temporary files: {e}")
    except Failed as e:
        path, body = "/senate/failure", {"kind": e.kind, "detail": clip(e.detail, 2000),
                                         **({"model": e.model} if isinstance(e.model, str) else {})}
    body = {"job_id": job["job_id"], **body}
    while True:  # the same body again is answered as before: never ask the model twice for one job
        try:
            result = request("POST", path, body)
            break
        except Unavailable as e:
            if args.once:
                raise
            note(f"{e}; sending again")
            time.sleep(args.interval)
    done = "stale" if result is None else f"{result.get('failure') or 'opinion'}, review {result.get('review_status')}"
    note(f"job {job['job_id']}: {done}")
    return True


def terminate(*_):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # let the cleanup finish
    sys.exit(0)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="handle at most one job, then exit")
    ap.add_argument("--nanopi-bin", default="nanopi")
    ap.add_argument("--interval", type=float, default=5, help="seconds between checks without a job (default 5)")
    args = ap.parse_args(argv)
    if not 0 < args.interval <= 86400:
        ap.error("--interval must be above 0 and at most 86400")
    signal.signal(signal.SIGTERM, terminate)
    missing = [name for name in ("WB_URL", "WB_TOKEN") if not os.environ.get(name)]
    if missing:
        note(f"{' and '.join(missing)} not set")
        return 1
    while True:
        try:
            worked = step(args)
        except Fatal as e:
            note(str(e))
            return 1
        except Unavailable as e:
            note(str(e))
            if args.once:
                return 1
            worked = False
        if args.once:
            return 0
        if not worked:
            time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
