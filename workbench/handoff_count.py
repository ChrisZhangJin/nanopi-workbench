#!/usr/bin/env python3
"""Run the workbench tests and note how many were discovered and how many ran (the CMD of handoff_round.py).

Usage: python3 -B handoff_count.py --log FILE --cwd DIR

The tests are those of DIR/workbench when that directory exists, else of DIR itself. They are counted by a separate
discovery that runs nothing, then run by `python -m unittest discover`, whose output and exit status are relayed.
One JSON line {handoff_count, discovered, ran, exit} is appended to FILE; `discovered` and `ran` are null if unknown.
Every child stays in this process group, so that the caller's group kill reaches it.
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile
sys.dont_write_bytecode = True

# The count goes through its own pipe: whatever the test modules print cannot change it.
DISCOVER = """
import os, sys, unittest
count = unittest.TestLoader().discover(".", pattern="test_*.py").countTestCases()
os.write(int(sys.argv[1]), b"%d" % count)
"""


def discovered(cwd):
    read_end, write_end = os.pipe()
    try:
        try:
            status = subprocess.run([sys.executable, "-B", "-c", DISCOVER, str(write_end)], cwd=cwd,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    pass_fds=(write_end,)).returncode
        finally:
            os.close(write_end)
        os.set_blocking(read_end, False)  # a process left behind by an import may still hold the pipe
        try:
            data = os.read(read_end, 32)
        except BlockingIOError:
            data = b""
        return int(data) if status == 0 and data.isdigit() else None
    finally:
        os.close(read_end)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log", required=True)
    ap.add_argument("--cwd", required=True)
    args = ap.parse_args(argv)
    cwd = os.path.join(args.cwd, "workbench")
    cwd = cwd if os.path.isdir(cwd) else args.cwd
    count = discovered(cwd)
    with tempfile.TemporaryFile() as err:  # a file, not a pipe: a leftover child cannot keep us waiting
        status = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"],
                                cwd=cwd, stderr=err).returncode
        err.seek(0)
        ran = None
        for line in err:
            found = re.match(rb"(Ran (\d+) tests?) in ", line)
            ran = int(found[2]) if found else ran
        err.seek(0)
        shutil.copyfileobj(err, sys.stderr.buffer)
        sys.stderr.flush()
    status = status if status >= 0 else 128 - status
    summary = None if ran is None else f"Ran {ran} test{'' if ran == 1 else 's'}"
    row = {"handoff_count": 1, "discovered": count, "ran": summary, "exit": status}
    with open(args.log, "ab") as f:
        f.write(json.dumps(row).encode() + b"\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
