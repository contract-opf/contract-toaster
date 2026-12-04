"""Issue #146: lint-no-coauthor-trailers.py fails on a trailer, passes without."""

import subprocess
import sys
from pathlib import Path

LINT = Path(__file__).resolve().parent / "lint-no-coauthor-trailers.py"


def _run(message: str) -> int:
    return subprocess.run(  # noqa: S603
        [sys.executable, str(LINT), "--stdin"],
        input=message,
        text=True,
        capture_output=True,
    ).returncode


def test_trailer_fails() -> None:
    assert _run("fix: x\n\nCo-Authored-By: Someone <s@example.com>\n") == 1
    assert _run("fix: x\n\nCo-authored-by: Someone <s@example.com>\n") == 1


def test_clean_message_passes() -> None:
    assert _run("fix: x\n\nPlain body.\n") == 0
    assert _run("fix: x\n\nTalks about Co-Authored-By in prose.\n") == 0


if __name__ == "__main__":
    test_trailer_fails()
    test_clean_message_passes()
    print("ok")
