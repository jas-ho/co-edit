#!/usr/bin/env python3
"""Golden capture for watch_markers.py's subprocess (e2e) behavior.

Three small, timing-robust scenarios (add / remove-grace / pause-release).
Watched files live in a FRESH tempdir per run (tempfile.mkdtemp) — never
under the vault. Every watcher subprocess spawned here is tracked and
terminated by this script; nothing is killed by name.

Watcher args (fixed, per spec): --poll 0.3 --debounce 1 --settle 0
--removal-grace 2. Since the tempdir is never under the vault, the
cursor guard auto-disables ("file outside vault") — no Obsidian dependency,
fully deterministic.

Normalization applied before writing goldens:
  1. The tempdir's absolute path is replaced with the literal token {TMP},
     the test vault's with {VAULT}
     everywhere it appears (banner's watched-file path).
  2. diag_log/guard_log timestamps, which look like `[HH:MM:SS] ...`, are
     replaced with `[{TS}]`.
stdout and stderr are captured and reported as two SEPARATE ordered
sections (not merged/interleaved by wall-clock arrival), because only the
within-stream order is a deterministic property of the code; cross-stream
interleaving is a race that byte-identity goldens must not depend on.

Writes tests/goldens/e2e-<scenario>.txt.
"""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/watch_markers.py"
TESTS_DIR = Path(__file__).resolve().parent

TS_RE = re.compile(r"\[\d{2}:\d{2}:\d{2}\]")
TOKEN_RE = re.compile(r"\bt[0-9a-f]{32}\b")  # target tokens hash the note's temp path

WATCHERS = []


def old_id(mtype, text, occ=0):
    return hashlib.sha1(f"{mtype}:{text}:{occ}".encode()).hexdigest()[:8]


class Watcher:
    def __init__(self, file, grace=2.0, extra=None):
        args = [
            sys.executable,
            str(SCRIPT),
            str(file),
            "--poll",
            "0.3",
            "--debounce",
            "1",
            "--settle",
            "0",
            "--removal-grace",
            str(grace),
        ]
        if extra:
            args += extra
        self.proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1
        )
        self.stdout_lines = []
        self.stderr_lines = []
        self._start_reader(self.proc.stdout, self.stdout_lines)
        self._start_reader(self.proc.stderr, self.stderr_lines)
        WATCHERS.append(self)

    def _start_reader(self, stream, sink):
        def run():
            for line in iter(stream.readline, ""):
                sink.append((time.time(), line.rstrip("\n")))

        t = threading.Thread(target=run, daemon=True)
        t.start()

    def wait_for(self, sink, predicate, timeout=10.0, poll=0.05):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for ts, line in sink:
                if predicate(line):
                    return ts, line
            time.sleep(poll)
        return None, None

    def stop(self):
        if self.proc.poll() is not None:
            return
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
                self.proc.wait(timeout=5)
            except Exception:
                pass


def normalize_lines(lines, tmp_dir: str) -> list:
    out = []
    for _, line in lines:
        line = line.replace(os.path.realpath(tmp_dir), "{TMP}").replace(tmp_dir, "{TMP}").replace(str(isolated.VAULT), "{VAULT}")
        # Windows: `--file` must quote its path, or Git Bash drops the backslashes. An
        # unquoted one is left as it is, so the comparison fails.
        line = re.sub(r"--file '\{TMP\}\\([^'\\]+)'", r"--file {TMP}/\1", line)
        line = re.sub(r"(?<!--file )\{TMP\}\\", "{TMP}/", line)
        line = TS_RE.sub("[{TS}]", line)
        line = TOKEN_RE.sub("{TOKEN}", line)
        out.append(line)
    return out


def render_scenario(
    name: str, stdout_lines: list, stderr_lines: list, tmp_dir: str
) -> str:
    norm_out = normalize_lines(stdout_lines, tmp_dir)
    norm_err = normalize_lines(stderr_lines, tmp_dir)
    parts = [f"=== SCENARIO: {name} ==="]
    parts.append("")
    parts.append("--- STDOUT ---")
    parts.extend(norm_out if norm_out else ["(none)"])
    parts.append("")
    parts.append("--- STDERR ---")
    parts.extend(norm_err if norm_err else ["(none)"])
    parts.append("")
    return "\n".join(parts)


def scenario_add(tmp_dir: Path) -> str:
    """add two markers -> both '+' events emitted."""
    f = tmp_dir / "add.md"
    f.write_text("# Doc\n", encoding="utf-8")
    w = Watcher(f, grace=2.0)
    w.wait_for(w.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=6)

    mid_a = old_id("TODO", "first marker")
    mid_b = old_id("QUESTION", "second marker?")
    f.write_text(
        "# Doc\n\n<!-- TODO(robin): first marker -->\n"
        "<!-- QUESTION(robin): second marker? -->\n",
        encoding="utf-8",
    )
    w.wait_for(w.stdout_lines, lambda l: l.startswith(f"+ {mid_a}"), timeout=8)
    w.wait_for(w.stdout_lines, lambda l: l.startswith(f"+ {mid_b}"), timeout=8)
    time.sleep(1.5)  # buffer: confirm nothing further arrives
    w.stop()
    return render_scenario(
        "add-two-markers", w.stdout_lines, w.stderr_lines, str(tmp_dir)
    )


def scenario_remove(tmp_dir: Path) -> str:
    """remove a marker -> removal grace -> expiry '-' event."""
    f = tmp_dir / "remove.md"
    mid = old_id("TODO", "remove me")
    f.write_text("# Doc\n\n<!-- TODO(robin): remove me -->\n", encoding="utf-8")
    w = Watcher(f, grace=2.0)
    w.wait_for(w.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=6)
    time.sleep(0.5)  # let the initial-marker listing line land before the edit

    f.write_text("# Doc\n", encoding="utf-8")
    w.wait_for(
        w.stderr_lines,
        lambda l: f"removal-grace: {mid}" in l and "held" in l,
        timeout=8,
    )
    w.wait_for(w.stdout_lines, lambda l: l.startswith(f"- {mid}"), timeout=8)
    time.sleep(1.5)  # buffer
    w.stop()
    return render_scenario(
        "remove-then-grace-expiry", w.stdout_lines, w.stderr_lines, str(tmp_dir)
    )


def scenario_pause(tmp_dir: Path) -> str:
    """PAUSE marker added -> held; PAUSE removed -> flush (of a marker added
    while paused, so the release produces a visible '+' event)."""
    f = tmp_dir / "pause.md"
    f.write_text("# Doc\n", encoding="utf-8")
    w = Watcher(f, grace=2.0)
    w.wait_for(w.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=6)

    f.write_text("# Doc\n\n<!-- PAUSE(robin): hold -->\n", encoding="utf-8")
    w.wait_for(w.stdout_lines, lambda l: l.startswith("# held:"), timeout=8)

    f.write_text(
        "# Doc\n\n<!-- PAUSE(robin): hold -->\n<!-- TODO(robin): pause target -->\n",
        encoding="utf-8",
    )
    time.sleep(1.5)  # let the watcher see it while still held (must not emit)

    mid = old_id("TODO", "pause target")
    f.write_text("# Doc\n\n<!-- TODO(robin): pause target -->\n", encoding="utf-8")
    w.wait_for(w.stdout_lines, lambda l: l.startswith("# released:"), timeout=8)
    w.wait_for(w.stdout_lines, lambda l: l.startswith(f"+ {mid}"), timeout=8)
    time.sleep(1.5)  # buffer
    w.stop()
    return render_scenario(
        "pause-then-release-flush", w.stdout_lines, w.stderr_lines, str(tmp_dir)
    )


def main() -> int:
    goldens_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else TESTS_DIR / "goldens"
    goldens_dir.mkdir(parents=True, exist_ok=True)

    scenarios = [
        ("add", scenario_add),
        ("remove", scenario_remove),
        ("pause", scenario_pause),
    ]
    try:
        for slug, fn in scenarios:
            tmp_dir = Path(tempfile.mkdtemp(prefix="coedit-e2e-"))
            try:
                report = fn(tmp_dir)
            finally:
                # The tempdir's absolute path is normalized to the literal
                # {TMP} token in every golden (see NORMALIZATION above), so
                # removing it here cannot change golden bytes — verified by
                # re-running tests/test_goldens.py. Leaving these behind was
                # pure debris: nothing reads them after the run.
                shutil.rmtree(tmp_dir, ignore_errors=True)
            out_path = goldens_dir / f"e2e-{slug}.txt"
            out_path.write_text(report, encoding="utf-8", newline="\n")
            print(f"wrote {out_path}")
    finally:
        for w in WATCHERS:
            w.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
