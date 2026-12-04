#!/usr/bin/env python3
"""CI gate (issue #146): no commit message may carry a Co-Authored-By trailer.

CLAUDE.md's hard rule "No co-author trailers in commit messages" was enforced
by nothing. This gate makes the next one fail before it lands.

Modes
-----
  (no args)              Scan every commit message on `origin/main..HEAD`.
  --stdin                Scan one message read from stdin.
  --commit-msg-file PATH Scan one message file (for a commit-msg hook); text
                         from the `git commit -v` scissors line on is ignored.

A trailer is a line that, after optional leading whitespace, starts with
`Co-Authored-By:` (any case). `#` comment lines are ignored. Commits already
on main are never rescanned, so the offenders in history stay out of scope.

If `origin/main` does not exist the range cannot be computed: locally that
prints SKIP and exits 0; with the `CI` environment variable set it exits 2, so
a misconfigured CI checkout fails closed.

Exit codes: 0 = clean (or skipped locally), 1 = a trailer was found (or the
self-test failed), 2 = the commit range could not be read.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TRAILER_RE = re.compile(r"^[ \t]*co-authored-by[ \t]*:", re.IGNORECASE)
SCISSORS = "# ------------------------ >8 ------------------------"


def find_trailers(message: str) -> list[int]:
    """1-based line numbers of Co-Authored-By trailers in one message."""
    hits = []
    for n, line in enumerate(message.splitlines(), 1):
        if line.rstrip() == SCISSORS:
            break
        if not line.lstrip().startswith("#") and TRAILER_RE.match(line):
            hits.append(n)
    return hits


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=REPO,
        capture_output=True,
        text=True,
    )


def range_messages() -> list[tuple[str, str]] | None:
    """(sha, message) for origin/main..HEAD, [] if empty, None if unreadable."""
    shas = _git("rev-list", "origin/main..HEAD")
    if shas.returncode != 0:
        return None
    out = []
    for sha in shas.stdout.split():
        body = _git("log", "--format=%B", "-1", sha)
        if body.returncode != 0:
            return None
        out.append((sha, body.stdout))
    return out


def has_base() -> bool:
    return _git("rev-parse", "--verify", "--quiet", "origin/main").returncode == 0


def self_test() -> bool:
    bad = "fix: x\n\nCo-Authored-By: A <a@b.c>\n"
    ok = "fix: x\n\nMentions Co-Authored-By in prose, not as a trailer.\n"
    return (
        find_trailers(bad) == [3]
        and find_trailers("x\n\nco-authored-by: A <a@b.c>") == [3]
        and find_trailers(ok) == []
        and find_trailers("# Co-Authored-By: template comment\n") == []
        and find_trailers(f"x\n{SCISSORS}\nCo-Authored-By: A <a@b.c>\n") == []
    )


def main(argv: list[str]) -> int:
    if not self_test():
        print("FAIL: scanner self-test (a matcher that matches nothing cannot pass)")
        return 1
    if "--stdin" in argv:
        hits = find_trailers(sys.stdin.read())
        if hits:
            print(f"FAIL: Co-Authored-By trailer on line(s) {hits}")
            return 1
        print("PASS: no Co-Authored-By trailer")
        return 0
    if "--commit-msg-file" in argv:
        i = argv.index("--commit-msg-file")
        if i + 1 >= len(argv):
            print("ERROR: --commit-msg-file needs a PATH")
            return 2
        text = Path(argv[i + 1]).read_text(errors="replace")
        hits = find_trailers(text)
        if hits:
            print(f"FAIL: Co-Authored-By trailer on line(s) {hits}")
            return 1
        print("PASS: no Co-Authored-By trailer")
        return 0

    if not has_base():
        if os.environ.get("CI"):
            print("ERROR: origin/main not found in CI (shallow or misconfigured checkout)")
            return 2
        print("SKIP: origin/main not found")
        return 0
    msgs = range_messages()
    if msgs is None:
        print("ERROR: could not read origin/main..HEAD")
        return 2
    failures = [sha[:12] for sha, text in msgs if find_trailers(text)]
    if failures:
        for f in failures:
            print(
                f"FAIL: commit {f} carries a Co-Authored-By trailer "
                "(CLAUDE.md hard rule); amend the message"
            )
        return 1
    print(f"PASS: {len(msgs)} commit message(s) scanned, no Co-Authored-By trailer")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
