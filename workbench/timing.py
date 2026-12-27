#!/usr/bin/env python3
"""Where the time of one run went: each role's recorded stages and the segments between run events.

Usage: python3 -B timing.py show --ledger LEDGER --run RUN [--json]

Run by the human on the host. The ledger is read only: never through Ledger (which migrates tables), and no file is
created next to it. The contract is in tests/test_r18_timing_public.py. Exit status 1 with the reason on stderr for
a missing or unreadable ledger or an unknown run.
"""
import argparse, json, os, shutil, sqlite3, sys, tempfile
sys.dont_write_bytecode = True
from urllib.parse import quote

ROLES = ("E", "V")
STAGE_NAMES = ("读代码", "写测试", "参考实现", "写实现", "跑测试", "返工", "泄漏检查", "其他")  # as in workbench.py
# segment name -> the role accountable for it (candidate_to_evidence is the runner's: nobody's here)
OWNER = {"submit_to_freeze": "V", "evidence_to_verdict": "V", "freeze_to_candidate": "E",
         "rework_to_candidate": "E"}
LABELS = {"submit_to_freeze": "提交任务→验收冻结", "freeze_to_candidate": "验收冻结→候选",
          "rework_to_candidate": "打回→候选", "candidate_to_evidence": "候选→证据",
          "evidence_to_verdict": "证据→判定"}


class TimingError(Exception):
    pass


def _query(path, run, options):
    db = sqlite3.connect("file:" + quote(os.fsencode(path)) + "?" + options, uri=True)
    try:
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"runs", "events"} <= tables:
            raise TimingError("not a workbench ledger")
        if db.execute("SELECT 1 FROM runs WHERE id=?", (run,)).fetchone() is None:
            raise TimingError(f"no run {run} in the ledger")
        events = db.execute("SELECT kind,at FROM events WHERE run_id=? ORDER BY seq", (run,)).fetchall()
        stages = db.execute("SELECT role,op,name,at FROM stage_events WHERE run_id=? ORDER BY seq",
                            (run,)).fetchall() if "stage_events" in tables else []
        return events, stages
    finally:
        db.close()


def read_ledger(path, run):
    """(events, stage rows) of one run. A plain mode=ro open of a WAL database creates -wal and -shm files and
    leaves them behind, so how the file is opened depends on which of them already exist."""
    if not os.path.isfile(path):
        raise TimingError(f"no ledger file {path}")
    path = os.path.realpath(path)  # SQLite keeps -wal and -shm next to the link's target
    wal, shm = path + "-wal", path + "-shm"
    if not os.path.exists(wal):  # nothing outside the main file: immutable creates nothing
        found = _query(path, run, "mode=ro&immutable=1")
        if not os.path.exists(wal):
            return found
        # a writer arrived meanwhile: read again with its log
    if os.path.exists(shm):  # in use (or left by a crash): both files are there already
        return _query(path, run, "mode=ro")
    with tempfile.TemporaryDirectory() as tmp:  # a log without its index: build the index on a copy
        copy = os.path.join(tmp, "ledger")
        shutil.copyfile(path, copy)
        shutil.copyfile(wal, copy + "-wal")
        return _query(copy, run, "mode=ro")


def stage_intervals(rows, latest):
    """{role: [(name, start, end, unfinished)]}. Any later row of the role ends the open stage."""
    out, open_stage = {r: [] for r in ROLES}, {}
    for role, op, name, at in rows:
        if role in open_stage:
            started_name, started = open_stage.pop(role)
            out[role].append((started_name, started, max(started, at), False))
        if op == "start" and role in out:
            open_stage[role] = (name, at)
    for role, (name, started) in open_stage.items():
        out[role].append((name, started, max(started, latest), True))
    return out


def segment_intervals(events):
    """[(name, attempt, start, end)] in display order; a segment whose end has not happened is left out."""
    def first(kinds, after=-1):
        return next((i for i in range(after + 1, len(events)) if events[i][0] in kinds), None)

    out = []

    def add(name, attempt, i, j):
        if i is not None and j is not None and i < j:
            out.append((name, attempt, events[i][1], max(events[i][1], events[j][1])))

    frozen = first(("acceptance_frozen",))
    add("submit_to_freeze", None, first(("task_submitted",)), frozen)
    attempt, rework = 0, None
    for i, (kind, _) in enumerate(events):
        if kind in ("verdict_fail", "decision_rejected"):
            rework = i
        if kind != "candidate_ready":
            continue
        attempt += 1
        if attempt == 1:
            add("freeze_to_candidate", 1, frozen, i)
        else:
            add("rework_to_candidate", attempt, rework, i)
        evidence = first(("evidence_ready",), i)
        add("candidate_to_evidence", attempt, i, evidence)
        add("evidence_to_verdict", attempt, evidence, first(("verdict_fail", "awaiting_decision"), i))
    return out


def uncovered(segments, stages):
    """Total length of the segments minus the part of them inside any of the stages; never negative."""
    merged = []
    for start, end in sorted(stages):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    total = 0.0
    for start, end in segments:
        total += end - start - sum(max(0.0, min(end, b) - max(start, a)) for a, b in merged)
    return max(0.0, total)


def report(path, run):
    events, rows = read_ledger(path, run)
    latest = max([at for _, at in events] + [r[3] for r in rows], default=0)
    stages, segments = stage_intervals(rows, latest), segment_intervals(events)
    roles = {}
    for role in ROLES:
        by_name = {}
        for name, start, end, unfinished in stages[role]:
            x = by_name.setdefault(name, {"name": name, "seconds": 0.0, "count": 0, "unfinished": False})
            x["seconds"] += end - start
            x["count"] += 1
            x["unfinished"] = x["unfinished"] or unfinished
        order = {n: i for i, n in enumerate(STAGE_NAMES)}
        roles[role] = {
            "stages": sorted(by_name.values(), key=lambda x: order.get(x["name"], len(order))),
            "unclassified_seconds": uncovered([(a, b) for n, _, a, b in segments if OWNER.get(n) == role],
                                              [(a, b) for _, a, b, _ in stages[role]]),
        }
    return {"run": run, "has_stages": bool(rows), "roles": roles,
            "segments": [{"name": n, "attempt": k, "seconds": b - a} for n, k, a, b in segments]}


def render(data):
    def minutes(seconds):
        return f"{seconds / 60:.1f} 分钟"

    lines = [f"运行 {data['run']} 的耗时"]
    if not data["has_stages"]:
        lines.append("本运行没有阶段记录")
    for role in ROLES:
        info = data["roles"][role]
        lines.append(f"\n角色 {role}")
        for x in info["stages"]:
            lines.append(f"  {x['name']}：{minutes(x['seconds'])}（{x['count']} 次）"
                         + ("，未结束" if x["unfinished"] else ""))
        lines.append(f"  未归类：{minutes(info['unclassified_seconds'])}")
    lines.append("\n分段")
    for s in data["segments"]:
        attempt = "" if s["attempt"] is None else f"第 {s['attempt']} 个候选 "
        lines.append(f"  {attempt}{LABELS[s['name']]}（{s['name']}）：{minutes(s['seconds'])}")
    if not data["segments"]:
        lines.append("  （还没有走完的分段）")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="timing.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    show = ap.add_subparsers(dest="cmd", required=True).add_parser("show", help="stages and segments of one run")
    show.add_argument("--ledger", required=True)
    show.add_argument("--run", required=True)
    show.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        data = report(args.ledger, args.run)
        text = json.dumps(data, ensure_ascii=False) if args.json else render(data)
    except (TimingError, sqlite3.Error, OSError, ValueError, TypeError) as e:
        print(f"timing: error: cannot read {args.ledger}: {e}", file=sys.stderr)
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
