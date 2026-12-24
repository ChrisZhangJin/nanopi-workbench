#!/usr/bin/env python3
"""Read the saved next-task draft of a flywheel-v3 wrap-up, and export it once approved.

Usage: python3 -B wrapup.py show --ledger LEDGER --run RUN_ID
       python3 -B wrapup.py export --ledger LEDGER --run RUN_ID --out DIR

Run by the human on the host. The ledger is opened read-only (never through Ledger, which migrates tables).
`show` prints the draft bytes and the bundle behind them; `export` creates DIR (mode 700) with TASK.next.md and
bundle.json (mode 600), the bytes that were approved. On failure stdout is empty, no directory is left behind,
stderr starts with an error code and the exit status is 1.
"""
import argparse, hashlib, json, os, shutil, sqlite3, sys
sys.dont_write_bytecode = True
from urllib.parse import quote

from handoff import ExportError, write_new
from nexttask import evidence, hidden

SHOWABLE = ("awaiting_approval", "approved", "rejected")


def read(ledger, run_id):
    """The wrap-up of one run from one read transaction: {} without a record (or without the table, as in an old
    ledger). Later payload keys win; draft and bundle are the latest proposal's bytes."""
    if not os.path.isfile(ledger):
        raise ExportError("source_not_found", f"no ledger file {ledger}")
    db = None
    try:
        db = sqlite3.connect("file:" + quote(os.path.abspath(ledger)) + "?mode=ro", uri=True)
        db.execute("BEGIN")
        if db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone() is None:
            raise ExportError("source_not_found", f"no run {run_id} in {ledger}")
        wrap = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wrapup_events'").fetchone():
            for status, payload, draft, bundle in db.execute(
                    "SELECT status,payload,draft,bundle FROM wrapup_events WHERE run_id=? ORDER BY seq", (run_id,)):
                wrap.update(json.loads(payload), status=status)
                if draft is not None:
                    wrap.update(draft=draft, bundle=bundle)
        return wrap
    except (sqlite3.Error, ValueError, TypeError) as e:
        raise ExportError("source_not_found", f"cannot read {ledger} as a workbench ledger ({type(e).__name__})")
    finally:
        if db is not None:
            db.close()


def listed(values):
    """One line: ids come from the ledger, so nothing in them may start a new one or hide from the reader."""
    return ", ".join("".join(f"\\u{ord(c):04x}" if hidden(c) else c for c in v) for v in values) or "无"


def show(wrap):
    draft, bundle = wrap["draft"], json.loads(wrap["bundle"])
    sources = ([f"L:{x['id']}" for x in bundle["lessons"]] +
               [f"I:{x['source_run']}/{x['id']}" for x in bundle["issues"]])
    head = [f"status: {wrap['status']}", f"draft_sha256: {hashlib.sha256(draft).hexdigest()}",
            f"draft_bytes: {len(draft)}", f"bundle_sha256: {hashlib.sha256(wrap['bundle']).hexdigest()}",
            "===== DRAFT =====", ""]
    tail = ["===== BUNDLE =====", "items: " + listed(wrap["items"]),
            "unselected: " + listed(s for s in sources if s not in wrap["items"]),
            "excluded: " + listed(wrap["excluded"]), *evidence(bundle), "===== END =====", ""]
    gap = b"" if draft.endswith(b"\n") else b"\n"
    return "\n".join(head).encode("utf-8") + draft + gap + "\n".join(tail).encode("utf-8")


def export(wrap, out):
    try:
        os.mkdir(out, 0o700)  # fails on anything already there, dangling links included
    except FileExistsError:
        raise ExportError("out_exists", f"{out} already exists")
    try:
        os.chmod(out, 0o700)  # whatever the umask
        write_new(os.path.join(out, "TASK.next.md"), wrap["draft"])
        write_new(os.path.join(out, "bundle.json"), wrap["bundle"])
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise
    return (json.dumps({"task_sha256": hashlib.sha256(wrap["draft"]).hexdigest(),
                        "bundle_sha256": hashlib.sha256(wrap["bundle"]).hexdigest()}) + "\n").encode()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("show", "export"):
        p = sub.add_parser(name)
        p.add_argument("--ledger", required=True)
        p.add_argument("--run", required=True)
        if name == "export":
            p.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    try:
        wrap = read(args.ledger, args.run)
        if args.cmd == "show":
            if wrap.get("status") not in SHOWABLE:
                raise ExportError("wrapup_no_draft", f"run {args.run} has no draft to show")
            output = show(wrap)
        else:
            if wrap.get("status") != "approved":
                raise ExportError("wrapup_not_approved", f"the draft of run {args.run} is not approved")
            output = export(wrap, args.out)
    except ExportError as e:
        print(e, file=sys.stderr)
        return 1
    except OSError as e:
        print(f"out_unwritable: {args.out}: {e.strerror}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
