#!/usr/bin/env python3
"""Export the experience of finished runs as one bundle for a human to review and import into a new run.

Usage: python3 -B handoff.py export --source LEDGER:RUN_ID [--source ...] [--exclude ID ...] --out bundle.json

Run by the human on the host. Source ledgers are opened read-only (never through Ledger, which migrates tables).
The bundle is a whitelist: open shared tickets and retrospective lessons (the run's own and the ones it imported).
--exclude takes lesson or issue ids. On success stdout has {sha256, lessons, issues}; on failure stderr starts
with an error code and the exit status is 1.
"""
import argparse, hashlib, json, os, sqlite3, sys
sys.dont_write_bytecode = True
from urllib.parse import quote

from workbench import (EXPERIENCE_CAP, EXPERIENCE_FORMAT, EXPERIENCE_MAX_ITEMS, canonical_bundle, holdout_leak,
                       run_finished)

LESSON_FIELDS = ("kind", "attempt", "evidence_seq", "verdict", "text")
ISSUE_FIELDS = ("owner", "severity", "status", "title", "body")


class ExportError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"{code}: {msg}")


def lesson_id(source_run, kind, text):
    return hashlib.sha256((source_run + "\n" + kind + "\n" + text).encode("utf-8")).hexdigest()[:16]


def read_source(spec):
    """Everything the export needs from one LEDGER:RUN_ID, in one read transaction on a read-only connection."""
    path, sep, run_id = spec.rpartition(":")
    if not sep or not os.path.isfile(path):
        raise ExportError("source_not_found", f"no ledger file for --source {spec}")
    db = None
    try:
        db = sqlite3.connect("file:" + quote(os.path.abspath(path)) + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        def rows(table, sql, *args):  # a table an old ledger does not have counts as empty
            return db.execute(sql, args).fetchall() if table in tables else []

        found = rows("runs", "SELECT * FROM runs WHERE id=?", run_id)
        if not found:
            raise ExportError("source_not_found", f"no run {run_id} in {path}")
        run = dict(found[0])  # .get below: old ledgers lack some columns
        if not run_finished(run["state"], run.get("human_gate")):
            raise ExportError("run_not_finished", f"run {run_id} has not ended")
        public, private = (json.loads(run[c]) if run.get(c) is not None else None
                           for c in ("acceptance_public", "acceptance_private"))
        evidence = [json.loads(r["payload"]) for r in rows(
            "events", "SELECT payload FROM events WHERE run_id=? AND kind IN ('evidence_ready','supplement_ready') "
                      "ORDER BY seq", run_id)]
        imported = json.loads(run["experience"]) if run.get("experience") else {}
        lessons = list(imported.get("lessons", ()))
        for r in rows("retrospectives", "SELECT lessons FROM retrospectives WHERE run_id=?", run_id):
            lessons += [{"id": lesson_id(run_id, x["kind"], x["text"]), "source_run": run_id,
                         **{k: x[k] for k in LESSON_FIELDS}} for x in json.loads(r["lessons"])]
        tickets = {}
        for r in rows("ticket_events", "SELECT ticket_id,op,actor,payload FROM ticket_events WHERE run_id=? "
                                       "ORDER BY seq", run_id):
            p = json.loads(r["payload"])
            if r["op"] == "create":
                tickets[r["ticket_id"]] = {**p, "status": "open", "author": r["actor"]}
            else:
                t = tickets[r["ticket_id"]]
                t["status"] = p.get("status") or t["status"]
        base = json.loads(run["spec"]) if run.get("spec") else {}
        return {
            "source": {"run_id": run_id, "base_commit": base.get("commit"), "outcome": run["state"],
                       "attempts": run["candidates"]},
            "lessons": lessons, "tickets": tickets, "holdout": (public, private, evidence),
            "tokens": [r["token"].lower() for r in rows("tokens", "SELECT token FROM tokens") if r["token"]],
        }
    except (sqlite3.Error, ValueError, KeyError, TypeError) as e:
        raise ExportError("source_not_found", f"cannot read {path} as a workbench ledger ({type(e).__name__})")
    finally:
        if db is not None:
            db.close()


def merge(sources):
    """({run_id: source}, lessons, {(source_run, id): issue}) of the read sources; shared issues nobody closed."""
    runs, lessons, issues, closed = {}, {}, {}, set()
    for s in sources:
        run_id = s["source"]["run_id"]
        runs[run_id] = s["source"]
        for x in s["lessons"]:
            lessons[x["id"]] = x
        for tid, t in s["tickets"].items():
            origin = t.get("origin") or {"source_run": run_id, "id": tid}
            key = (origin["source_run"], origin["id"])
            if t["status"] == "closed":
                closed.add(key)
            elif t["visibility"] == "shared":
                issues[key] = {"id": key[1], "source_run": key[0], "author": t["author"],
                               **{k: t[k] for k in ISSUE_FIELDS}}
    return runs, list(lessons.values()), {key: x for key, x in issues.items() if key not in closed}


def build(sources, exclude=()):
    """The bundle of the read sources, merged in order, after exclusions, safety checks and caps."""
    runs, lessons, issues = merge(sources)
    exclude = set(exclude)
    kept_lessons = [x for x in lessons if x["id"] not in exclude]
    kept_issues = [x for x in issues.values() if x["id"] not in exclude]

    # (entry id, its texts, whether the holdout check applies: never to what E wrote)
    entries = ([(x["id"], (x["text"],), True) for x in kept_lessons] +
               [(x["id"], (x["title"], x["body"]), x["author"] != "E") for x in kept_issues])
    tokens = {t for s in sources for t in s["tokens"]}
    unsafe = [entry for entry, texts, check in entries
              if any(t in text.lower() for text in texts for t in tokens)
              or check and any(holdout_leak(text, *s["holdout"]) for s in sources for text in texts)]
    if unsafe:
        raise ExportError("export_unsafe", "holdout content or a token in entry " + ", ".join(unsafe) +
                          " (check the source, or leave it out with --exclude)")

    bundle = {"format": EXPERIENCE_FORMAT, "sources": list(runs.values()), "lessons": kept_lessons,
              "issues": kept_issues}
    size = len(canonical_bundle(bundle))
    if len(kept_lessons) > EXPERIENCE_MAX_ITEMS or len(kept_issues) > EXPERIENCE_MAX_ITEMS or size > EXPERIENCE_CAP:
        raise ExportError("bundle_too_large",
                          f"{len(kept_lessons)} lessons, {len(kept_issues)} issues, {size} bytes; the limits are "
                          f"{EXPERIENCE_MAX_ITEMS}, {EXPERIENCE_MAX_ITEMS} and {EXPERIENCE_CAP}. Choose with "
                          "--exclude; lesson ids: " + " ".join(x["id"] for x in kept_lessons) +
                          "; issue ids: " + " ".join(x["id"] for x in kept_issues))
    return bundle


def write_new(path, raw):
    """Create path with mode 600; an existing file (or link) is never touched."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ExportError("out_exists", f"{path} already exists")
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)  # whatever the umask
            f.write(raw)
    except BaseException:
        os.unlink(path)
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ex = ap.add_subparsers(dest="cmd", required=True).add_parser("export")
    ex.add_argument("--source", action="append", required=True, metavar="LEDGER:RUN_ID")
    ex.add_argument("--exclude", action="extend", nargs="+", default=[], metavar="ID")
    ex.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    try:
        if os.path.lexists(args.out):
            raise ExportError("out_exists", f"{args.out} already exists")
        bundle = build([read_source(s) for s in args.source], args.exclude)
        raw = canonical_bundle(bundle)
        write_new(args.out, raw)
    except ExportError as e:
        print(e, file=sys.stderr)
        return 1
    except OSError as e:
        print(f"out_unwritable: {args.out}: {e.strerror}", file=sys.stderr)
        return 1
    print(json.dumps({"sha256": hashlib.sha256(raw).hexdigest(), "lessons": len(bundle["lessons"]),
                      "issues": len(bundle["issues"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
