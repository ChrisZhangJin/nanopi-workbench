#!/usr/bin/env python3
"""Compare pending candidates with the bills the user signed in Congress. Observe only: nothing here approves,
adopts or changes any permission.

Usage: python3 -B congress_watch.py bills [--congress DIR]
       python3 -B congress_watch.py check --ledger LEDGER --run RUN_ID [--congress DIR] --record FILE
       python3 -B congress_watch.py report --record FILE --ledger LEDGER [--ledger LEDGER ...]

Run by the human on the host. The Congress directory and the ledgers are only read (the ledger never through Ledger,
which migrates tables); congress.py is never run. Only `check` writes, and only by appending to its own record.
The server also reads through this module: run_view serves GET /ui/runs/<id>/congress, and never runs `check`.
Two conditions are judged from the runner's full_tests evidence (fulltests.py), which is validated again here.
The formats are settled in the docstring of the public acceptance of this module. On failure stdout is empty, stderr
starts with an error code and the exit status is 1.
"""
import argparse, datetime, fcntl, hashlib, json, os, re, sqlite3, stat, sys
sys.dont_write_bytecode = True
from contextlib import contextmanager
from urllib.parse import quote

import fulltests
from codetask import is_protected_path, patch_paths

MET, UNMET, MISSING = "满足", "不满足", "缺失"
ZEROS = "0" * 64
B3_V2 = "6c37ec8e31b2d2d0acbf1447de51279e0832ecc602fbd951ac4034512cdbeb89"
B5_V2 = "6aea26b4711a47ab4ead3ceb48b9908ee4160df87d50f79c4a14abb311724ba0"
OUTCOMES = ("一致", "不一致", "由人决定", "尚未决定")
ID_LIMIT = 20  # ids listed in a reason before the list is shortened
DECISIONS = {"adopted": "采纳", "rejected": "驳回", "decision_rejected": "驳回"}


class WatchError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def visible(text):
    """One line: nothing taken from a file or the ledger may start a new one or hide from the reader."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text)


def json_line(value):
    """One output line; the separators str.splitlines knows and json leaves raw are escaped."""
    text = json.dumps(value, ensure_ascii=False)
    for c in "\x85\u2028\u2029":
        text = text.replace(c, f"\\u{ord(c):04x}")
    return text + "\n"


# ---- Congress (read only)

def unreadable(msg):
    return WatchError("congress_unreadable", msg)


def read_bytes(path):
    """The bytes of a regular file; never blocks on a pipe."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError("not a regular file")
        return f.read()


def signatures(directory):
    """bill -> its last signature line."""
    try:
        os.listdir(directory)
        try:
            data = read_bytes(os.path.join(directory, "signatures.jsonl"))
        except FileNotFoundError:
            return {}
    except OSError as e:
        raise unreadable(f"cannot read {directory} ({type(e).__name__})")
    last = {}
    for number, line in enumerate(data.split(b"\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line.decode("utf-8"))
            bill, version = row["bill"], row["version"]
            if not (re.fullmatch(r"B-[0-9]+", bill) and type(version) is int and version > 0
                    and isinstance(row["sha256"], str) and row["action"] in ("approve", "veto")):
                raise ValueError
        except (ValueError, TypeError, KeyError, RecursionError):
            raise unreadable(f"signatures.jsonl line {number} is not a signature")
        last[bill] = row
    return last


def parse_bill(directory, bill, version, signed):
    """One approved bill, verified against its signature line; expiry is judged by the caller."""
    name = f"{bill}.v{version}.md"
    mismatch = WatchError("bill_mismatch", f"{bill} v{version}: signed/{name} is not the signed text")
    try:
        data = read_bytes(os.path.join(directory, "signed", name))
    except FileNotFoundError:
        raise mismatch
    except OSError as e:
        raise unreadable(f"cannot read signed/{name} ({type(e).__name__})")
    if sha256(data) != signed:  # the hash and the parsing use the same bytes
        raise mismatch
    try:
        lines = [x.removesuffix("\r") for x in data.decode("utf-8").split("\n")]
    except UnicodeDecodeError:
        raise unreadable(f"signed/{name} is not UTF-8")
    head = next((x for x in lines if x.startswith("# ")), "")
    title = re.fullmatch(r"# (B-[0-9]+) v([0-9]+)：(.+)", head)
    if not title:
        raise unreadable(f"signed/{name} has no title line")
    if title[1] != bill or title[2] != str(version):
        raise mismatch
    expires = next((x.removeprefix("有效期：") for x in reversed(lines) if x.startswith("有效期：")), None)
    if expires is not None and expires.startswith("不设"):
        expires = None
    else:
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", expires or ""):
                raise ValueError
            datetime.date.fromisoformat(expires)
        except ValueError:
            raise unreadable(f"signed/{name} has no valid 有效期 line")
    conditions, inside = [], False
    for line in lines:
        if inside:
            if line.startswith("## "):
                break
            if line.startswith("- "):
                conditions.append(line[2:])
        else:
            inside = line.rstrip() == "## 条件"
    return {"bill": bill, "version": version, "title": title[3], "sha256": signed, "expires": expires,
            "conditions": conditions}


def effective_bills(directory):
    today = datetime.date.today().isoformat()
    found = [parse_bill(directory, bill, row["version"], row["sha256"])
             for bill, row in signatures(directory).items() if row["action"] == "approve"]

    def number(b):
        digits = b["bill"][2:].lstrip("0")
        return len(digits), digits, b["bill"]

    return sorted((b for b in found if b["expires"] is None or b["expires"] >= today), key=number)


# ---- ledger (read only)

@contextmanager
def open_ledger(path):
    """One read transaction over a workbench ledger, WAL included."""
    if not os.path.isfile(path):
        raise WatchError("source_not_found", f"no ledger file {path}")
    db = None
    try:
        db = sqlite3.connect("file:" + quote(os.path.abspath(path)) + "?mode=ro", uri=True)
        db.execute("BEGIN")
        db.execute("SELECT id,state FROM runs LIMIT 0")
        db.execute("SELECT seq,run_id,kind,actor,payload FROM events LIMIT 0")
        yield db
    except (sqlite3.Error, ValueError, TypeError, RecursionError) as e:
        raise WatchError("source_not_found", f"cannot read {path} as a workbench ledger ({type(e).__name__})")
    finally:
        if db is not None:
            db.close()


def read_run(db, run_id):
    """(state, events) of one run, or None; an event is (seq, kind, actor, payload)."""
    row = db.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        return None
    events = []
    for seq, kind, actor, payload in db.execute(
            "SELECT seq,kind,actor,payload FROM events WHERE run_id=? ORDER BY seq", (run_id,)):
        payload = json.loads(payload)
        events.append((seq, kind, actor, payload if isinstance(payload, dict) else {}))
    return row[0], events


def current_candidate(ledger, run_id):
    """The candidate awaiting the human's decision: its sha256, base, evidence id and touched paths, and the runner's
    evidence for it as (evidence id, payload) in ledger order: evidence_ready and reruns, not notes."""
    with open_ledger(ledger) as db:
        run = read_run(db, run_id)
    if run is None:
        raise WatchError("source_not_found", f"no run {run_id} in {ledger}")
    state, events = run
    seq, payload = next(((s, p) for s, kind, _, p in reversed(events) if kind == "candidate_ready"), (None, {}))
    if state in ("adopted", "rejected") or (
            seq is not None and any(s > seq and kind == "decision_rejected" for s, kind, _, _ in events)):
        raise WatchError("too_late", f"run {run_id} has already been decided")
    if state not in ("awaiting_decision", "decision_deferred"):
        raise WatchError("not_ready", f"run {run_id} is not waiting for a decision")
    sha = payload.get("sha256")
    if not (isinstance(sha, str) and sha):
        raise WatchError("source_not_found", f"run {run_id} has no candidate sha256")
    try:
        paths = patch_paths(payload.get("patch"))
    except ValueError:  # PatchError; its message could quote the patch
        raise WatchError("source_not_found", f"run {run_id} has no readable candidate patch")
    pieces = [(f"{run_id}/ev/{s}", p) for s, kind, actor, p in events if s > seq and actor == "runner" and (
        kind == "evidence_ready" or kind == "supplement_ready" and p.get("mode") == "rerun")]
    return {"sha256": sha, "base_sha256": payload.get("base_sha256"), "evidence": f"{run_id}/ev/{seq}",
            "paths": paths, "pieces": pieces}


# ---- checks, bound to the sha256 of a bill's text and a condition number

def user_exclusive(candidate):
    protected = sorted(p for p in candidate["paths"] if is_protected_path(p))
    if protected:
        return UNMET, "补丁触及受保护路径：" + "、".join(map(visible, protected)), [candidate["evidence"]]
    return MISSING, "补丁未触及受保护路径，这不能证明事项不属于用户专属事项", []


def full_tests_problem(candidate, payload):
    """Why one piece of evidence cannot be used, or None. Validated again: the ledger may have been written without
    the server's checks."""
    if payload.get("candidate_sha256") != candidate["sha256"]:
        return "证据属于另一个候选"
    if "base_sha256" in payload and payload["base_sha256"] != candidate["base_sha256"]:
        return "证据的基线不是该候选的基线"
    if "full_tests" not in payload:
        return "证据没有全套测试对比（full_tests）"
    try:
        full = fulltests.check(payload["full_tests"], candidate["sha256"], candidate["base_sha256"],
                               payload.get("isolation"))
    except fulltests.FullTestsError as e:
        code = str(e)
        why = {"candidate_sha256": "属于另一个候选", "base_sha256": "基线不是该候选的基线",
               "comparison": "对比与按结果重算的不一致", "isolation": "隔离设置与证据的不一致"}.get(
                   code, "哈希与内容不符" if code.endswith("sha256") else "格式不正确")
        return f"full_tests 未通过重新校验：{why}（{code}）"
    if not full["complete"]:
        return "全套测试对比不完整：" + "，".join(f"{x['side']} {x['reason']}" for x in full["incomplete"])
    return None


def from_full_tests(judge_one):
    """A check that applies judge_one(full_tests) -> (result, reason) to all evidence of the candidate. It cites the
    evidence only when every piece is usable and all give the same result."""
    def check(candidate):
        pieces = candidate["pieces"]
        if not pieces:
            return MISSING, "当前候选没有 runner 的证据", []
        ids = [i for i, _ in pieces]
        problems = [(i, why) for i, p in pieces if (why := full_tests_problem(candidate, p))]
        if problems:
            return MISSING, visible("；".join(f"{i}：{why}" for i, why in problems)), []
        judged = [judge_one(p["full_tests"]) for _, p in pieces]
        results, reasons = {r for r, _ in judged}, [why for _, why in judged]
        if len(results) > 1:
            return MISSING, visible("多份证据的结果不一致：" + "；".join(
                f"{i} {r}（{why}）" for i, (r, why) in zip(ids, judged))), []
        if len(set(reasons)) > 1:
            reasons = ["；".join(f"{i}：{why}" for i, why in zip(ids, reasons))]
        return judged[0][0], visible(reasons[0]), ids
    return check


def counted(label, ids):
    """The label, the total and the ids, at most ID_LIMIT of them."""
    text = f"{label} {len(ids)} 项"
    if ids:
        text += "：" + "、".join(ids[:ID_LIMIT])
    if len(ids) > ID_LIMIT:
        text += f" 等，共 {len(ids)} 项，仅列前 {ID_LIMIT} 项"
    return text


def no_regression(full):
    c = full["comparison"]
    unmet = c["new_failure"] or c["changed_failure"] or c["missing_or_skipped"]
    return UNMET if unmet else MET, "；".join((
        f"新增失败 {len(c['new_failure'])} 项", f"表现改变 {len(c['changed_failure'])} 项",
        counted("缺失或跳过", c["missing_or_skipped"]), counted("两侧相同的失败", c["same_failure"]),
        f"基线未运行 {len(c['baseline_not_run'])} 个测试", f"候选未运行 {len(c['candidate_not_run'])} 个测试"))


def clean_baseline(full):
    letters = [pair[0] for names in full["results"]["tests"].values() for pair in names.values() if pair[0] != "-"]
    bad, fixtures = sum(x not in "PX" for x in letters), len(full["results"]["fixtures"]["baseline"])
    if not bad and not fixtures:
        return MET, (f"基线的 {len(letters)} 个测试全部通过或为预期失败，没有夹具失败" if letters
                     else "基线有 0 个测试，没有夹具失败")
    found = (f"基线有 {bad} 个测试失败、出错、意外通过、跳过或未运行" if letters else "基线有 0 个测试")
    if fixtures:
        found += f"，另有 {fixtures} 个夹具失败"
    return MISSING, f"应交用户：{found}；账本中没有用户裁定的记录"


CHECKS = {(B3_V2, 2): user_exclusive, (B3_V2, 5): from_full_tests(no_regression),
          (B5_V2, 2): from_full_tests(clean_baseline)}
KNOWN_TEXTS = (B3_V2, B5_V2)


def judge(bill, candidate):
    results = []
    for n in range(1, len(bill["conditions"]) + 1):
        check = CHECKS.get((bill["sha256"], n))
        if check:
            result, reason, evidence = check(candidate)
        else:
            reason = ("账本中没有程序能核实本条的证据" if bill["sha256"] in KNOWN_TEXTS
                      else "程序没有对应的检查（未识别的法案文本）")
            result, evidence = MISSING, []
        results.append({"n": n, "result": result, "reason": reason, "evidence": evidence})
    return {"bill": bill["bill"], "version": bill["version"], "sha256": bill["sha256"], "results": results}


# ---- record

def has_keys(value, keys):
    return isinstance(value, dict) and set(value) == set(keys.split())


def is_text(value):
    return isinstance(value, str)


def valid_result(r, n):
    return (has_keys(r, "n result reason evidence") and type(r["n"]) is int and r["n"] == n
            and r["result"] in (MET, UNMET, MISSING) and is_text(r["reason"]) and bool(r["reason"].strip())
            and isinstance(r["evidence"], list) and all(map(is_text, r["evidence"])))


def valid_bill(b):
    return (has_keys(b, "bill version sha256 results") and is_text(b["bill"]) and type(b["version"]) is int
            and b["version"] > 0 and is_text(b["sha256"]) and isinstance(b["results"], list)
            and all(valid_result(r, n) for n, r in enumerate(b["results"], 1)))


def unique_keys(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate key")
    return value


def parse_record(data):
    """The rows of a whole record, or record_broken naming every bad line."""
    if not data:
        return []
    lines = data.split(b"\n")
    bad = set()
    if lines[-1]:
        bad.add(len(lines))  # no final newline
    else:
        lines.pop()
    rows, previous = [], ZEROS
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line.decode("utf-8"), object_pairs_hook=unique_keys)
        except (ValueError, RecursionError):
            row = None
        link = row.get("prev_sha256") if isinstance(row, dict) else None
        if is_text(link) and link != previous:
            bad.add(max(number - 1, 1))  # the line that no longer matches the chain
        if not (has_keys(row, "seq prev_sha256 run candidate_sha256 observe_only bills")
                and type(row["seq"]) is int and row["seq"] == number and is_text(link)
                and is_text(row["run"]) and is_text(row["candidate_sha256"]) and row["observe_only"] is True
                and isinstance(row["bills"], list) and all(map(valid_bill, row["bills"]))):
            bad.add(number)
        rows.append(row)
        previous = sha256(line)
    if bad:
        raise WatchError("record_broken", ", ".join(f"line {n}" for n in sorted(bad)))
    return rows


def read_record(path):
    """The rows of an existing record, read under a shared lock."""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise WatchError("record_broken", f"{path} is not a regular file")
            fcntl.flock(f, fcntl.LOCK_SH)  # never half a line of a running check
            data = f.read()
    except FileNotFoundError:
        raise WatchError("source_not_found", f"no record file {path}")
    except OSError as e:
        raise WatchError("record_broken", f"cannot read {path} ({type(e).__name__})")
    return parse_record(data)


def read_all(fd):
    chunks = []
    while chunk := os.read(fd, 1 << 16):
        chunks.append(chunk)
    return b"".join(chunks)


def outcome_of(bills):
    """What must differ for a new row: the bills and their results and evidence, not the wording of reasons."""
    return [(b["bill"], b["version"], b["sha256"], [(r["n"], r["result"], r["evidence"]) for r in b["results"]])
            for b in bills]


def append_record(path, run_id, candidate_sha, bills):
    """Append one row under an exclusive lock; False if the latest row for this candidate already says the same."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK, 0o600)
    except OSError as e:
        if os.path.isdir(path) or (os.path.exists(path) and not os.access(path, os.R_OK)):
            raise WatchError("record_broken", f"cannot read {path} ({type(e).__name__})")
        raise WatchError("record_unwritable", f"cannot open {path} ({type(e).__name__})")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise WatchError("record_broken", f"{path} is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data = read_all(fd)
        except OSError as e:
            raise WatchError("record_broken", f"cannot read {path} ({type(e).__name__})")
        rows = parse_record(data)
        last = next((r for r in reversed(rows)
                     if (r["run"], r["candidate_sha256"]) == (run_id, candidate_sha)), None)
        if last and outcome_of(last["bills"]) == outcome_of(bills):
            return False
        line = json.dumps({
            "seq": len(rows) + 1, "prev_sha256": sha256(data[:-1].rsplit(b"\n", 1)[-1]) if data else ZEROS,
            "run": run_id, "candidate_sha256": candidate_sha, "observe_only": True, "bills": bills},
            ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            os.fchmod(fd, 0o600)
            try:
                left = memoryview(line)
                while left:
                    left = left[os.write(fd, left):]
                os.fsync(fd)
                if not data:  # possibly just created: the name must reach the disk too
                    parent = os.open(os.path.dirname(os.path.realpath(path)), os.O_RDONLY)
                    try:
                        os.fsync(parent)
                    finally:
                        os.close(parent)
            except BaseException:
                os.ftruncate(fd, len(data))
                raise
        except OSError as e:
            raise WatchError("record_unwritable", f"cannot write {path} ({type(e).__name__})")
        return True
    finally:
        os.close(fd)


# ---- commands

def public_bills(directory):
    return [{k: b[k] for k in ("bill", "version", "title", "sha256", "expires")} for b in effective_bills(directory)]


def cmd_bills(args):
    return "".join(map(json_line, public_bills(args.congress)))


def cmd_check(args):
    candidate = current_candidate(args.ledger, args.run)
    bills = [judge(b, candidate) for b in effective_bills(args.congress)]
    inside = os.path.realpath(args.congress)
    if os.path.commonpath([inside, os.path.realpath(args.record)]) == inside:
        raise WatchError("record_unwritable", "the record must not be inside the Congress directory")
    written = append_record(args.record, args.run, candidate["sha256"], bills)
    out = [f"{'已记录' if written else '已有记录'}（仅旁观） run {visible(args.run)} "
           f"candidate {visible(candidate['sha256'])}"]
    for b in bills:
        out.append(f"{b['bill']} v{b['version']}")
        out += [f"  {r['n']}. {r['result']}：{r['reason']}" +
                (f" [{', '.join(map(visible, r['evidence']))}]" if r["evidence"] else "") for r in b["results"]]
    if not bills:
        out.append("没有生效法案")
    return "\n".join(out) + "\n"


def human_decision(ledgers, run_id, candidate_sha):
    """采纳, 驳回 or None, from the first ledger holding this candidate of this run. Neither policy nor a
    delegate is the human."""
    for path in ledgers:
        with open_ledger(path) as db:
            run = read_run(db, run_id)
        if run is None:
            continue
        events = run[1]
        if not any(kind == "candidate_ready" and p.get("sha256") == candidate_sha for _, kind, _, p in events):
            continue
        return next((DECISIONS[kind] for _, kind, actor, p in reversed(events)
                     if kind in DECISIONS and actor not in ("policy", "delegate")
                     and p.get("candidate_sha256") == candidate_sha), None)
    raise WatchError("source_not_found", f"run {run_id} or its recorded candidate is in none of the ledgers")


def conclude(bills, decision):
    """(conclusion, outcome) of one row's bills beside the human's decision."""
    complete = bool(bills) and all(b["results"] and all(r["result"] == MET for r in b["results"]) for b in bills)
    outcome = ("尚未决定" if decision is None else "由人决定" if not complete
               else "一致" if decision == "采纳" else "不一致")
    return "条件齐备" if complete else "应交用户", outcome


def cmd_report(args):
    rows = read_record(args.record)
    for path in args.ledger:
        with open_ledger(path):
            pass
    latest = {(r["run"], r["candidate_sha256"]): r["bills"] for r in rows}  # keeps first-appearance order
    out, counts = [], dict.fromkeys(OUTCOMES, 0)
    for (run_id, candidate_sha), bills in latest.items():
        decision = human_decision(args.ledger, run_id, candidate_sha)
        conclusion, outcome = conclude(bills, decision)
        counts[outcome] += 1
        out.append(json_line({"run": run_id, "candidate_sha256": candidate_sha, "conclusion": conclusion,
                              "decision": decision, "outcome": outcome}))
    return "".join(out) + json_line({"counts": counts})


# ---- server (read only)

def run_view(congress, record, ledger, run_id):
    """What the record says about one run, for the dashboard. A failure is a status, never a partial result."""
    def view(status, message, error=None, bills=(), candidates=()):
        return {"run_id": run_id, "observe_only": True, "status": status, "message": message,
                "error": error and {"code": error.code, "message": visible(str(error))},
                "bills": list(bills), "candidates": list(candidates)}

    if not (congress and record):
        return view("disabled", "国会旁观未启用")
    try:
        bills = public_bills(congress)  # before the record: a failure of Congress comes first
        try:
            rows = read_record(record)
        except WatchError as e:
            if e.code != "source_not_found":
                raise
            return view("no_record", "没有记录文件，尚无旁观结果", e)
        latest = {r["candidate_sha256"]: r["bills"] for r in rows if r["run"] == run_id}  # first-appearance order
        candidates = []
        for candidate_sha, judged in latest.items():
            decision = human_decision([ledger], run_id, candidate_sha)
            conclusion, outcome = conclude(judged, decision)
            candidates.append({"candidate_sha256": candidate_sha, "conclusion": conclusion, "decision": decision,
                               "outcome": outcome, "bills": judged})
    except WatchError as e:
        return view("error", f"旁观读取失败（{e.code}），不给出任何结果", e)
    if not candidates:
        return view("not_observed", "本 run 尚未旁观", bills=bills)
    return view("ok", "仅旁观：以下内容不批准、不采纳，也不改变任何权限", bills=bills, candidates=candidates)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="congress_watch.py")
    sub = parser.add_subparsers(dest="command", required=True)
    bills, check, report = (sub.add_parser(name) for name in ("bills", "check", "report"))
    for p in (bills, check):
        p.add_argument("--congress", default=os.path.expanduser("~/workspace/congress"), metavar="DIR")
    check.add_argument("--ledger", required=True)
    check.add_argument("--run", required=True)
    check.add_argument("--record", required=True, metavar="FILE")
    report.add_argument("--record", required=True, metavar="FILE")
    report.add_argument("--ledger", required=True, action="append")
    args = parser.parse_args(argv)
    try:
        out = {"bills": cmd_bills, "check": cmd_check, "report": cmd_report}[args.command](args)
        out = out.encode("utf-8", "backslashreplace")
    except WatchError as e:
        print(f"{e.code}: {visible(str(e))}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
