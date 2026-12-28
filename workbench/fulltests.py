#!/usr/bin/env python3
"""The `full_tests` evidence object: the repository's own tests on the base and on the candidate, compared.

Pure functions, no I/O; nothing is executed. runner_code.py builds the object, the server and congress_watch.py
validate it with check(). Contract: the docstring of tests/test_r21_runner_public.py, items 3, 4 and 6.
"""
import hashlib, json, re

FORMAT = "wb-full-tests/1"
SIDES = ("baseline", "candidate")
REASONS = ("timeout", "exit", "no_results", "unaccounted", "no_tests", "too_large")
CATEGORIES = ("new_failure", "changed_failure", "missing_or_skipped", "same_failure", "baseline_not_run",
              "candidate_not_run")
FAILED = "FEU"  # outcome letters that have an entry in results["failures"]
KEYS = {"format", "candidate_sha256", "base_sha256", "isolation", "complete", "incomplete", "results",
        "results_sha256", "comparison", "comparison_sha256", "sha256"}
_PAIR = re.compile(r"(?!--)[PFESXUN-]{2}")
_TYPE = re.compile(r"[A-Za-z0-9_]{1,100}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_FIXTURE = re.compile(r"(?:setUpClass|tearDownClass) \(.+\..+\)|(?:setUpModule|tearDownModule|import) \(.+\)", re.S)


class FullTestsError(ValueError):
    """The object is not a valid full_tests object. The message is a short code, never text from the object."""


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest(value):
    """sha256 hex of the canonical JSON."""
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def compare(results):
    """The comparison of well-formed results: sorted id lists per category, and their counts."""
    found = {c: set() for c in CATEGORIES}
    before, after = (results["failures"][s] for s in SIDES)
    for prefix, names in results["tests"].items():
        for name, (x, y) in names.items():
            i = f"{prefix}.{name}"
            if y in FAILED:
                found["new_failure" if x not in FAILED else
                      "same_failure" if x == y and before[i] == after[i] else "changed_failure"].add(i)
            if x != "-" and y in "-S":
                found["missing_or_skipped"].add(i)
            if x == "N":
                found["baseline_not_run"].add(i)
            if y == "N":
                found["candidate_not_run"].add(i)
    before, after = (results["fixtures"][s] for s in SIDES)
    for name, value in after.items():
        found["new_failure" if name not in before else
              "same_failure" if before[name] == value else "changed_failure"].add(name)
    lists = {c: sorted(ids) for c, ids in found.items()}
    return {"counts": {c: len(ids) for c, ids in lists.items()}, **lists}


def build(candidate_sha256, base_sha256, isolation, results=None, incomplete=()):
    """A sealed object: complete from results, or incomplete from (side, reason) pairs. Not validated here."""
    comparison = None if incomplete else compare(results)
    full = {"format": FORMAT, "candidate_sha256": candidate_sha256, "base_sha256": base_sha256,
            "isolation": isolation, "complete": not incomplete,
            "incomplete": [{"side": s, "reason": r} for s, r in incomplete],
            "results": None if incomplete else results, "results_sha256": None if incomplete else digest(results),
            "comparison": comparison, "comparison_sha256": None if incomplete else digest(comparison)}
    return {**full, "sha256": digest(full)}


def _need(ok, code):
    if not ok:
        raise FullTestsError(code)


def _keys(value, keys, code):
    _need(isinstance(value, dict) and set(value) == set(keys), code)


def _match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _check_failures(entries, code):
    _need(isinstance(entries, dict), code)
    for value in entries.values():
        _need(isinstance(value, list) and len(value) == 2 and _match(_TYPE, value[0]) and _match(_DIGEST, value[1]),
              code)


def _check_results(results):
    _keys(results, ("tests", "failures", "fixtures"), "results_keys")
    _need(isinstance(results["tests"], dict) and results["tests"], "no_test_ids")
    failed = {s: set() for s in SIDES}
    for prefix, names in results["tests"].items():
        _need(prefix and isinstance(names, dict) and names, "test_ids")
        for name, pair in names.items():
            _need(name and "." not in name, "test_ids")
            _need(_match(_PAIR, pair), "outcome")
            for side, letter in zip(SIDES, pair):
                if letter in FAILED:
                    failed[side].add(f"{prefix}.{name}")
    for key in ("failures", "fixtures"):
        _keys(results[key], SIDES, key + "_keys")
        for side in SIDES:
            _check_failures(results[key][side], key)
    for side in SIDES:
        _need(set(results["failures"][side]) == failed[side], "failure_ids")
        _need(all(_match(_FIXTURE, name) for name in results["fixtures"][side]), "fixture_name")


def _check_incomplete(full):
    entries = full["incomplete"]
    _need(isinstance(entries, list) and entries, "incomplete")
    seen = []
    for entry in entries:
        _keys(entry, ("side", "reason"), "incomplete")
        _need(isinstance(entry["side"], str) and entry["side"] in (*SIDES, "both"), "incomplete_side")
        _need(isinstance(entry["reason"], str) and entry["reason"] in REASONS, "incomplete_reason")
        seen.append(((*SIDES, "both").index(entry["side"]), entry["reason"]))
    _need(len(set(seen)) == len(seen) and [s for s, _ in seen] == sorted(s for s, _ in seen), "incomplete_order")
    for key in ("results", "results_sha256", "comparison", "comparison_sha256"):
        _need(full[key] is None, "incomplete_with_results")


def _check(full, candidate_sha256, base_sha256, isolation):
    _keys(full, KEYS, "keys")
    _need(isinstance(full["format"], str) and full["format"] == FORMAT, "format")
    for key, want in (("candidate_sha256", candidate_sha256), ("base_sha256", base_sha256)):
        _need(isinstance(full[key], str) and full[key] == want, key)
    # canonical text, not ==: True == 1 and 1.0 == 1 in Python
    _need(_canonical(full["isolation"]) == _canonical(isolation), "isolation")
    _need(isinstance(full["complete"], bool), "complete")
    if full["complete"]:
        _need(isinstance(full["incomplete"], list) and not full["incomplete"], "incomplete")
        _check_results(full["results"])
        _need(full["results_sha256"] == digest(full["results"]), "results_sha256")
        _need(_canonical(full["comparison"]) == _canonical(compare(full["results"])), "comparison")
        _need(full["comparison_sha256"] == digest(full["comparison"]), "comparison_sha256")
    else:
        _check_incomplete(full)
    _need(full["sha256"] == digest({k: v for k, v in full.items() if k != "sha256"}), "sha256")


def check(full, candidate_sha256, base_sha256, isolation):
    """Return full if it is exactly valid for this candidate, base and isolation, else raise FullTestsError and
    nothing else, whatever the value is. An incomplete object can be valid: the caller looks at full["complete"]."""
    try:
        _check(full, candidate_sha256, base_sha256, isolation)
    except FullTestsError:
        raise
    except Exception:  # RecursionError, a number json cannot write, a key that is no string, ...
        raise FullTestsError("malformed") from None
    return full
