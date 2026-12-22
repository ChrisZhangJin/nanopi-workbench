"""Opt-in E backend: a real nanopi agent proposes candidates; this adapter validates and posts them.

Only this process holds the E workbench token. nanopi receives the task, the frozen public
acceptance and prior verdict feedback on stdin; it never receives the workbench URL or any token.
"""
import json, os, subprocess
from pathlib import Path
from workbench import call

MAX_TURNS = 12
TOKEN_BUDGET = 300000
TIMEOUT_SECS = 900
CANDIDATE_KEYS = {"operation", "a", "b"}
# Inherited agent-child/config variables that must not leak into a fresh top-level nanopi run.
KEEP_NANOPI_ENV = {"NANOPI_PROFILE"}
SYSTEM_APPEND = (
    "You are the candidate generator (role E) in a verification POC. You may split work and delegate "
    "to sub-agents with the agent tool when useful, then integrate their reports. Do not contact any "
    "network service. Do not try to submit anything yourself; the caller collects your final message."
)


class NanopiError(RuntimeError):
    pass


def scrubbed_env(environ):
    """Copy the environment minus inherited NANOPI_* agent-child variables (keeps provider/config env)."""
    return {k: v for k, v in environ.items() if not k.startswith("NANOPI_") or k in KEEP_NANOPI_ENV}


def last_payload(timeline, kind):
    for e in reversed(timeline["events"]):
        if e["kind"] == kind:
            return e["payload"]
    return None


def feedback_for(timeline):
    """Prior candidate, runner result and verdict for a retry; None on the first attempt."""
    if timeline["run"]["candidates"] == 0:
        return None
    cand = last_payload(timeline, "candidate_ready")
    evidence = last_payload(timeline, "evidence_ready")
    verdict = next((e["payload"].get("verdict") for e in reversed(timeline["events"])
                    if "verdict" in e["payload"]), None)
    return {"candidate": cand and cand.get("candidate"),
            "result": evidence and evidence.get("result"), "verdict": verdict}


def build_prompt(task, acceptance, feedback=None):
    lines = [
        f"Task: {task}",
        "",
        "Frozen public acceptance (fixed; do not change it):",
        json.dumps(acceptance, sort_keys=True),
        "Meaning: operation add applied to inputs [a, b] must produce expected.",
    ]
    if feedback:
        lines += [
            "",
            "Previous attempt was rejected:",
            f"- candidate: {json.dumps(feedback['candidate'], sort_keys=True)}",
            f"- runner result: {feedback['result']}",
            f"- verdict: {feedback['verdict']}",
            "Propose a corrected candidate.",
        ]
    lines += [
        "",
        "Required output: your final message must contain exactly one JSON object and nothing else "
        "of substance, in this exact shape with integer values:",
        '{"operation": "add", "a": <int>, "b": <int>}',
    ]
    return "\n".join(lines) + "\n"


def _text_of(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict))
    return ""


def _json_objects(text):
    dec, objs, i = json.JSONDecoder(), [], 0
    while True:
        i = text.find("{", i)
        if i < 0:
            return objs
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        objs.append(obj)
        i = end


def validate_candidate(obj):
    if not isinstance(obj, dict) or set(obj) != CANDIDATE_KEYS:
        raise NanopiError(f"candidate must have exactly keys {sorted(CANDIDATE_KEYS)}: {obj!r}")
    if obj["operation"] != "add":
        raise NanopiError(f"unsupported operation: {obj['operation']!r}")
    for k in ("a", "b"):
        if type(obj[k]) is not int:  # rejects bool and floats/strings
            raise NanopiError(f"{k} must be an int: {obj[k]!r}")
    return {"operation": "add", "a": obj["a"], "b": obj["b"]}


def extract_candidate(envelope):
    if not isinstance(envelope, dict):
        raise NanopiError("envelope is not a JSON object")
    if envelope.get("status") != "completed":
        raise NanopiError(f"nanopi status {envelope.get('status')!r}: "
                          f"limit={envelope.get('limit')} error={envelope.get('error')}")
    assistant = [m for m in envelope.get("messages") or [] if isinstance(m, dict) and m.get("role") == "assistant"]
    if not assistant:
        raise NanopiError("envelope has no assistant message")
    objs = _json_objects(_text_of(assistant[-1]))
    if len(objs) != 1:
        raise NanopiError(f"final message must contain exactly one JSON object, found {len(objs)}")
    return validate_candidate(objs[0])


def run_nanopi(nanopi_bin, attempt_dir, prompt, timeout=TIMEOUT_SECS):
    """Run one bounded nanopi print-mode attempt; return the parsed envelope. Saves all raw output."""
    attempt_dir = Path(attempt_dir)
    (attempt_dir / "prompt.txt").write_text(prompt)
    cmd = [nanopi_bin, "-p", "--output", "json",
           "--max-turns", str(MAX_TURNS), "--token-budget", str(TOKEN_BUDGET),
           "--no-hooks", "-C", "-S",
           "--session-file", str(attempt_dir / "session.jsonl"),
           "--append-system-prompt", SYSTEM_APPEND]
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=attempt_dir,
                              env=scrubbed_env(os.environ), timeout=timeout)
    except subprocess.TimeoutExpired as e:
        stderr = e.stderr if isinstance(e.stderr, str) else ""
        (attempt_dir / "stderr.log").write_text(stderr)
        raise NanopiError(f"nanopi timed out after {timeout}s") from e
    (attempt_dir / "stderr.log").write_text(proc.stderr)
    (attempt_dir / "envelope.json").write_text(proc.stdout)
    if proc.returncode != 0:
        raise NanopiError(f"nanopi exited {proc.returncode}; see {attempt_dir / 'stderr.log'}")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    try:
        return json.loads(lines[-1]) if lines else None
    except ValueError as e:
        raise NanopiError(f"nanopi stdout is not a JSON envelope: {e}") from e


def produce_candidate(nanopi_bin, attempt_dir, task, acceptance, feedback=None, timeout=TIMEOUT_SECS):
    """Run nanopi and return the validated candidate dict. Posts nothing."""
    envelope = run_nanopi(nanopi_bin, attempt_dir, build_prompt(task, acceptance, feedback), timeout)
    return extract_candidate(envelope)


def run_e(base, run, token, state, timeline, nanopi_bin, work_root, timeout=TIMEOUT_SECS):
    """One E turn: attempt dir under work_root, validate, then post candidate_ready with the E token."""
    if state not in ("acceptance_frozen", "verdict_fail"):
        return None
    attempt = timeline["run"]["candidates"] + 1
    attempt_dir = Path(work_root) / run / f"attempt-{attempt:02d}"
    attempt_dir.mkdir(parents=True, exist_ok=False)  # fresh dir per attempt; never reused
    task = timeline["events"][0]["payload"]["task"]
    candidate = produce_candidate(nanopi_bin, attempt_dir, task, timeline["run"]["acceptance"],
                                  feedback_for(timeline), timeout)
    call(base, "POST", "/transition",
         {"run_id": run, "token": token, "target": "candidate_ready",
          "payload": {"attempt": attempt, "candidate": candidate}})
    return candidate
