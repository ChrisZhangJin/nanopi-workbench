"""The early landing commit: what land.py apply makes of an adopted patch on its base. resident_loop.py recognises it
after a restart, handoff_round.py starts from it."""
import os, sys, tempfile
sys.dont_write_bytecode = True

import land


def commit_of(repo, oid):
    """(tree, parents, message lines) of a commit."""
    header, _, message = os.fsdecode(land.git(repo, "cat-file", "commit", oid)[1]).partition("\n\n")
    fields = [h.split(" ", 1) for h in header.split("\n")]
    return fields[0][1], [v for k, v in fields if k == "parent"], message.split("\n")


def is_landing(repo, oid, run, sha, base, patch, allowed_paths):
    """True only if oid is this run's candidate landed on its base. The trailers alone prove nothing about the tree, so
    it is compared with base + patch, built in a shared clone: nothing is written to the repository."""
    tree, parents, message = commit_of(repo, oid)
    if parents != [base] or f"WB-Run: {run}" not in message or f"WB-Candidate: {sha}" not in message:
        return False
    with tempfile.TemporaryDirectory(prefix="wb-landing-", ignore_cleanup_errors=True) as tmp:
        if os.path.commonpath([os.path.realpath(repo), os.path.realpath(tmp)]) == os.path.realpath(repo):
            raise land.Refused("commit_failed", f"the temporary directory {tmp} is inside the repository; set TMPDIR")
        return land.patched_copy(repo, tmp, base, patch, allowed_paths)[1] == tree
