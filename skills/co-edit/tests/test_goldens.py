#!/usr/bin/env python3
"""Stop-the-line golden check: renders static reports in memory and captures e2e into a
fresh tempdir and asserts byte-identity against tests/goldens/.

If ANY golden diverges after a refactor, the refactor changed observable
markdown-watcher behavior (the goldens cover only the markdown profile) —
fix the refactor, never the golden (unless the
change is an intentional, reviewed behavior change, in which case the
golden is recaptured deliberately, not silently).

Style matches test_enrichment.py / test_grace_ack.py: plain check(), no
pytest dependency, exit 1 on any failure.
"""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import difflib
import subprocess
import sys
import tempfile
from pathlib import Path

from capture_static import FIXTURES, render_fixture

TESTS_DIR = Path(__file__).resolve().parent
GOLDENS_DIR = TESTS_DIR / "goldens"

FAILURES = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def run_capture(script_name: str, out_dir: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(TESTS_DIR / script_name), str(out_dir)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(result.stdout)
        print(result.stderr, file=sys.stderr)
        raise RuntimeError(f"{script_name} exited {result.returncode}")


def compare_dir(fresh_dir: Path, static_reports: dict) -> None:
    golden_files = sorted(GOLDENS_DIR.glob("*.txt"))
    check(f"goldens dir has files ({len(golden_files)} found)", len(golden_files) > 0)
    for golden_path in golden_files:
        fresh_path = fresh_dir / golden_path.name
        name = f"byte-identical: {golden_path.name}"
        if golden_path.name not in static_reports and not fresh_path.exists():
            check(name, False, "fresh capture did not produce this file")
            continue
        golden_bytes = golden_path.read_bytes()
        fresh_bytes = static_reports[golden_path.name] if golden_path.name in static_reports else fresh_path.read_bytes()
        check(name, golden_bytes == fresh_bytes, "\n" + "\n".join(difflib.unified_diff(
            [str(line) for line in golden_bytes.splitlines(keepends=True)],
            [str(line) for line in fresh_bytes.splitlines(keepends=True)], "golden", "now", lineterm="", n=0)))

    # Also make sure the fresh run didn't produce anything the golden dir
    # doesn't know about (a new fixture/scenario added without a golden).
    fresh_names = {p.name for p in fresh_dir.glob("*.txt")} | static_reports.keys()
    extra = sorted(name for name in fresh_names if not (GOLDENS_DIR / name).exists())
    check("no fresh-capture files missing a checked-in golden", extra == [], f"{extra}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="coedit-goldens-") as tmp:
        tmp_dir = Path(tmp)
        static_reports = {f"static-{Path(name).stem}.txt": render_fixture(name).encode("utf-8")
                          for name in FIXTURES}
        run_capture("capture_e2e.py", tmp_dir)
        compare_dir(tmp_dir, static_reports)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURES: {FAILURES}")
        return 1
    print("all goldens byte-identical")
    return 0


if __name__ == "__main__":
    sys.exit(main())
