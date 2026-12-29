#!/usr/bin/env python3
"""Check that the documented list of tests that cannot run in the runner matches one full_tests result.

    python3 runner_tests_check.py --doc docs/guides/runner-tests.md --results FILE

Exit 0: every listed id is skipped (S) on the candidate, every other id passes (P), and there is no candidate fixture
error. A listed id with P is `passed`, one absent from the results of both sides `unknown`, one with any other
letter (F, E, N, U, X, or - for a deleted test) `not_skipped`. Exit 1: one finding per line.
Exit 2: unusable input. Reads two files; runs nothing.
"""
import argparse, json, re, sys
import fulltests


class Unusable(Exception):
    pass


def documented(path):
    """The ids of the table rows: lines starting with `|` whose first cell is one backticked text."""
    ids = set()
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            if not line.startswith("|"):
                continue
            # one trailing `|` only, so that an empty last cell stays a cell
            cells = [c.strip() for c in line[1:].rstrip().removesuffix("|").split("|")]
            if not re.fullmatch(r"`[^`]+`", cells[0]):
                continue
            i = cells[0][1:-1]
            if len(cells) != 3:
                raise Unusable(f"line {number}: a row needs exactly three cells")
            if not cells[1] or not cells[2].strip("` \t"):
                raise Unusable(f"line {number}: empty reason or command")
            if i in ids:
                raise Unusable(f"line {number}: duplicate id")
            ids.add(i)
    return ids


def candidate(path):
    """({id: candidate outcome letter}, candidate fixture error names) of a complete, valid full_tests object."""
    with open(path, encoding="utf-8") as f:
        full = json.load(f)
    if isinstance(full, dict) and "full_tests" in full:
        full = full["full_tests"]
    if not isinstance(full, dict):
        raise Unusable("not a full_tests object")
    fulltests.check(full, full.get("candidate_sha256"), full.get("base_sha256"), full.get("isolation"))
    if not full["complete"]:
        raise Unusable("the full_tests object is incomplete")
    results = full["results"]
    letters = {f"{prefix}.{name}": pair[1] for prefix, names in results["tests"].items() for name, pair in names.items()}
    return letters, list(results["fixtures"]["candidate"])


def line(text):
    """text as one printable line that stdout can encode."""
    text = "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)
    encoding = sys.stdout.encoding or "ascii"
    return text.encode(encoding, "backslashreplace").decode(encoding)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--doc", required=True)
    parser.add_argument("--results", required=True)
    args = parser.parse_args(argv)
    path = args.doc
    try:
        listed = documented(path)
        path = args.results
        letters, fixtures = candidate(path)
    except (OSError, ValueError, RecursionError, Unusable) as e:  # ValueError: UTF-8, JSON, fulltests.check
        print(f"runner_tests_check: {path}: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    groups = (("undocumented", {i for i, letter in letters.items() if letter != "P"} - listed),
              ("passed", {i for i in listed if letters.get(i) == "P"}),
              ("unknown", listed - set(letters)),
              ("not_skipped", {i for i in listed if letters.get(i, "S") not in ("S", "P")}),
              ("fixture", fixtures))
    found = [f"{kind}: {line(name)}" for kind, names in groups for name in sorted(names)]
    for finding in found:
        print(finding)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
