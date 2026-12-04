"""Issue #146: lint-no-coauthor-trailers.py fails on a trailer, passes without.

Range-mode tests run the lint from a copy inside a throwaway git repo, so its
REPO resolves to that repo and `origin/main..HEAD` is a range we control. A
stubbed `range_messages()` returning [] would fail them.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

LINT = Path(__file__).resolve().parent / "lint-no-coauthor-trailers.py"
TRAILER = "Co-Authored-By: Someone <s@example.com>"


def _env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.pop("CI", None)
    env.update(
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.com",
    )
    env.update(extra)
    return env


def _run(message: str) -> int:
    return subprocess.run(  # noqa: S603
        [sys.executable, str(LINT), "--stdin"],
        input=message,
        text=True,
        capture_output=True,
        env=_env(),
    ).returncode


class Repo:
    """A throwaway repo holding a copy of the lint at tests/."""

    def __init__(self, with_base: bool = True) -> None:
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "tests").mkdir()
        self.lint = self.dir / "tests" / LINT.name
        shutil.copy(LINT, self.lint)
        self.git("init", "-q", "-b", "main")
        self.commit("base")
        if with_base:
            self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args: str) -> None:
        subprocess.run(  # noqa: S603
            ["git", "-c", "commit.gpgsign=false", *args],  # noqa: S607
            cwd=self.dir,
            check=True,
            capture_output=True,
            env=_env(),
        )

    def commit(self, msg: str) -> None:
        self.git("commit", "-q", "--allow-empty", "-m", msg)

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [sys.executable, str(self.lint), *args],
            cwd=self.dir,
            text=True,
            capture_output=True,
            env=_env(**env),
        )

    def close(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


def test_trailer_fails() -> None:
    assert _run(f"fix: x\n\n{TRAILER}\n") == 1
    assert _run("fix: x\n\nCo-authored-by: Someone <s@example.com>\n") == 1


def test_clean_message_passes() -> None:
    assert _run("fix: x\n\nPlain body.\n") == 0
    assert _run("fix: x\n\nTalks about Co-Authored-By in prose.\n") == 0


def test_leading_whitespace_fails() -> None:
    assert _run(f"fix: x\n\n  {TRAILER}\n") == 1


def test_comment_line_ignored() -> None:
    assert _run(f"fix: x\n\n# {TRAILER}\n") == 0


def test_range_clean_passes() -> None:
    r = Repo()
    try:
        r.commit("feat: one")
        r.commit("feat: two\n\nbody")
        p = r.run()
        assert p.returncode == 0, p.stdout
        assert "2 commit message(s) scanned" in p.stdout
    finally:
        r.close()


def test_range_trailer_fails() -> None:
    r = Repo()
    try:
        r.commit("feat: one")
        r.commit(f"feat: two\n\n{TRAILER}")
        p = r.run()
        assert p.returncode == 1, p.stdout
        assert "FAIL" in p.stdout
    finally:
        r.close()


def test_trailer_before_base_not_rescanned() -> None:
    r = Repo(with_base=False)
    try:
        r.commit(f"old\n\n{TRAILER}")
        r.git("update-ref", "refs/remotes/origin/main", "HEAD")
        r.commit("feat: clean")
        assert r.run().returncode == 0
    finally:
        r.close()


def test_merge_commit_trailer_fails() -> None:
    r = Repo()
    try:
        r.git("checkout", "-q", "-b", "side")
        r.commit("side work")
        r.git("checkout", "-q", "main")
        r.commit("main work")
        r.git("merge", "-q", "--no-ff", "side", "-m", f"Merge side\n\n{TRAILER}")
        p = r.run()
        assert p.returncode == 1, p.stdout
    finally:
        r.close()


def test_missing_base_skips_locally_and_fails_closed_in_ci() -> None:
    r = Repo(with_base=False)
    try:
        p = r.run()
        assert p.returncode == 0 and "SKIP: origin/main not found" in p.stdout
        p = r.run(CI="1")
        assert p.returncode == 2, p.stdout
    finally:
        r.close()


def test_commit_msg_file_mode_with_scissors() -> None:
    r = Repo()
    try:
        scissors = "# ------------------------ >8 ------------------------"
        f = r.dir / "msg"
        f.write_text(f"fix: x\n\n{TRAILER}\n")
        assert r.run("--commit-msg-file", str(f)).returncode == 1
        f.write_text(f"fix: x\n\n{scissors}\ndiff --git\n{TRAILER}\n")
        assert r.run("--commit-msg-file", str(f)).returncode == 0
        f.write_text("fix: x\n")
        assert r.run("--commit-msg-file", str(f)).returncode == 0
    finally:
        r.close()


def _all() -> None:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()


if __name__ == "__main__":
    _all()
    print("ok")
