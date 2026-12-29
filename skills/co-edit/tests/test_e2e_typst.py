#!/usr/bin/env python3
"""End-to-end subprocess scenarios for the typst profile.

Mirrors the markdown e2e scenarios in test_grace_ack.py — add/remove/grace,
ack suppression, PAUSE hold + release flush — plus the one thing that differs
by default on typst: sign-off is ON unless `--no-require-signoff` is passed.

Every watched file lives in a FRESH TemporaryDirectory (never the vault, never
this checked-in directory), and every watcher subprocess spawned here is
tracked and stopped by this script; nothing is killed by name.

Watcher args: --poll 0.3 --debounce 1 --settle 0 --removal-grace 2. The
tempdir is outside the vault and the profile refuses the probe anyway, so the
cursor guard is off and the runs are deterministic.
"""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import hashlib
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/watch_markers.py"

FAILURES = []
WATCHERS = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def mid_of(mtype, text, occ=0):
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
        self._reader(self.proc.stdout, self.stdout_lines)
        self._reader(self.proc.stderr, self.stderr_lines)
        WATCHERS.append(self)

    def _reader(self, stream, sink):
        def run():
            for line in iter(stream.readline, ""):
                sink.append((time.time(), line.rstrip("\n")))

        threading.Thread(target=run, daemon=True).start()

    def wait_for(self, sink, predicate, timeout=6.0, poll=0.05):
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


def out(w):
    return [l for _, l in w.stdout_lines]


def err(w):
    return [l for _, l in w.stderr_lines]


# Two top-level headings would defeat the point; one `= Doc` title is dropped
# by the title-drop heuristic, so the chain a marker under `== Section` gets is
# exactly "Section".
DOC = "= Doc\n\n== Section\n\nProse.\n"


def marked(*lines):
    return DOC + "".join(l + "\n" for l in lines)


with tempfile.TemporaryDirectory(prefix="coedit-typst-e2e-") as _tmp:
    TMP = Path(_tmp)
    try:
        # --- Scenario 1: add -> '+' with heading chain and context block ---
        f1 = TMP / "s1.typ"
        f1.write_text(DOC, encoding="utf-8")
        w1 = Watcher(f1)
        ts, banner_line = w1.wait_for(
            w1.stdout_lines, lambda l: l.startswith("# watch_markers:"), timeout=6
        )
        check("s1: startup banner", ts is not None)
        check(
            "s1: banner announces the typst profile",
            banner_line is not None and banner_line.endswith(" profile=typst"),
            f"{banner_line}",
        )

        m1 = mid_of("TODO", "typst add me")
        f1.write_text(marked("// TODO(robin): typst add me ;;"), encoding="utf-8")
        ts_add, add_line = w1.wait_for(
            w1.stdout_lines, lambda l: l.startswith(f"+ {m1}"), timeout=8
        )
        check("s1: '+' fires on add", ts_add is not None, f"stdout={out(w1)}")
        check(
            "s1: event carries line, heading chain, and sign-off-stripped text",
            add_line == f'+ {m1} [TODO] L6 (Section): "typst add me"',
            f"{add_line!r}",
        )
        ctx = [l for l in out(w1) if l.lstrip().startswith(">")]
        check(
            "s1: context block marks the marker's own line",
            any("// TODO(robin): typst add me ;;" in l for l in ctx),
            f"{ctx}",
        )
        w1.stop()

        # --- Scenario 2: remove -> grace -> late '-' ---
        f2 = TMP / "s2.typ"
        m2 = mid_of("TODO", "typst remove me")
        f2.write_text(marked("// TODO(robin): typst remove me ;;"), encoding="utf-8")
        w2 = Watcher(f2)
        ts_b, _ = w2.wait_for(
            w2.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=6
        )
        check("s2: startup lists the initial typst marker", ts_b is not None)
        ts_listed, _ = w2.wait_for(
            w2.stdout_lines, lambda l: f"{m2} [TODO] L6 (Section)" in l, timeout=6
        )
        check(
            "s2: initial listing is location-enriched",
            ts_listed is not None,
            f"{out(w2)}",
        )

        time.sleep(0.5)
        f2.write_text(DOC, encoding="utf-8")
        ts_tomb, _ = w2.wait_for(
            w2.stderr_lines,
            lambda l: f"removal-grace: {m2}" in l and "held" in l,
            timeout=8,
        )
        check(
            "s2: tombstone created (stderr)", ts_tomb is not None, f"stderr={err(w2)}"
        )
        if ts_tomb:
            # Check at ~50% of the grace window rather than a fixed margin
            # before the deadline — a slow test process waking late could
            # overshoot a tight fixed margin and produce a spurious failure.
            time.sleep(max(0.0, (ts_tomb + 1.0) - time.time()))
            check(
                "s2: no '-' before the grace window elapses",
                not any(l.startswith(f"- {m2}") for l in out(w2)),
                f"stdout={out(w2)}",
            )
        ts_dash, dash_line = w2.wait_for(
            w2.stdout_lines, lambda l: l.startswith(f"- {m2}"), timeout=8
        )
        check("s2: '-' fires after the grace window", ts_dash is not None)
        check(
            "s2: removal reports the last-known position with ~L",
            dash_line == f'- {m2} [TODO] ~L6 (Section): "typst remove me"',
            f"{dash_line!r}",
        )
        w2.stop()

        # --- Scenario 3: ack file suppresses the self-removal ---
        f3 = TMP / "s3.typ"
        m3 = mid_of("TODO", "typst acked")
        f3.write_text(marked("// TODO(robin): typst acked ;;"), encoding="utf-8")
        w3 = Watcher(f3)
        w3.wait_for(
            w3.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=6
        )
        time.sleep(0.5)
        ack = f3.parent / f".{f3.name}.coedit-acks"
        ack.write_text(m3 + "\n", encoding="utf-8")
        f3.write_text(DOC, encoding="utf-8")
        ts_ack, _ = w3.wait_for(
            w3.stderr_lines,
            lambda l: f"suppressed self-removal {m3}" in l,
            timeout=8,
        )
        check("s3: ack suppression logged to stderr", ts_ack is not None, f"{err(w3)}")
        time.sleep(2.5)  # well past the grace window
        check(
            "s3: no '-' event ever reaches stdout",
            not any(l.startswith(f"- {m3}") for l in out(w3)),
            f"stdout={out(w3)}",
        )
        check("s3: ack file consumed and deleted", not ack.exists())
        w3.stop()

        # --- Scenario 4: typst PAUSE line holds, removing it flushes ---
        f4 = TMP / "s4.typ"
        f4.write_text(DOC, encoding="utf-8")
        w4 = Watcher(f4)
        w4.wait_for(
            w4.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=6
        )

        # exactly the profile's pause_line descriptor, as the banner advertises
        f4.write_text(marked("// PAUSE(robin): ..."), encoding="utf-8")
        ts_held, _ = w4.wait_for(
            w4.stdout_lines, lambda l: l.startswith("# held:"), timeout=8
        )
        check(
            "s4: the typst PAUSE line holds emission",
            ts_held is not None,
            f"stdout={out(w4)}",
        )

        m4 = mid_of("TODO", "typst paused target")
        f4.write_text(
            marked(
                "// PAUSE(robin): ...",
                "// TODO(robin): typst paused target ;;",
            ),
            encoding="utf-8",
        )
        time.sleep(1.5)
        check(
            "s4: nothing emitted while held",
            not any(l.startswith(f"+ {m4}") for l in out(w4)),
            f"stdout={out(w4)}",
        )

        f4.write_text(
            marked("// TODO(robin): typst paused target ;;"), encoding="utf-8"
        )
        ts_rel, _ = w4.wait_for(
            w4.stdout_lines, lambda l: l.startswith("# released:"), timeout=8
        )
        check("s4: PAUSE removal releases", ts_rel is not None, f"stdout={out(w4)}")
        ts_flush, _ = w4.wait_for(
            w4.stdout_lines, lambda l: l.startswith(f"+ {m4}"), timeout=8
        )
        check("s4: the held marker flushes on release", ts_flush is not None)
        check(
            "s4: the PAUSE marker itself never surfaces as a content event",
            not any("[PAUSE]" in l for l in out(w4)),
            f"stdout={out(w4)}",
        )
        w4.stop()

        # --- Scenario 5: sign-off is ON by default for typst ---
        f5 = TMP / "s5.typ"
        m5 = mid_of("TODO", "typst signed at last")
        f5.write_text(DOC, encoding="utf-8")
        w5 = Watcher(f5)
        w5.wait_for(
            w5.stdout_lines, lambda l: l.startswith("# watch_markers:"), timeout=6
        )
        f5.write_text(marked("// TODO(robin): typst signed at last"), encoding="utf-8")
        time.sleep(2.5)  # well past debounce
        check(
            "s5: an unsigned marker does not fire (sign-off on by default)",
            not any(l.startswith("+ ") for l in out(w5)),
            f"stdout={out(w5)}",
        )
        f5.write_text(
            marked("// TODO(robin): typst signed at last ;;"), encoding="utf-8"
        )
        ts_signed, signed_line = w5.wait_for(
            w5.stdout_lines, lambda l: l.startswith(f"+ {m5}"), timeout=8
        )
        check(
            "s5: the marker fires once signed off",
            ts_signed is not None,
            f"stdout={out(w5)}",
        )
        check(
            "s5: the ';;' symbol is stripped from the emitted text",
            signed_line is not None and signed_line.endswith('"typst signed at last"'),
            f"{signed_line!r}",
        )
        w5.stop()

        # --- Scenario 6: --no-require-signoff turns it off for typst ---
        f6 = TMP / "s6.typ"
        m6 = mid_of("TODO", "typst unsigned ok")
        f6.write_text(DOC, encoding="utf-8")
        w6 = Watcher(f6, extra=["--no-require-signoff"])
        w6.wait_for(
            w6.stdout_lines, lambda l: l.startswith("# watch_markers:"), timeout=6
        )
        f6.write_text(marked("// TODO(robin): typst unsigned ok"), encoding="utf-8")
        ts6, _ = w6.wait_for(
            w6.stdout_lines, lambda l: l.startswith(f"+ {m6}"), timeout=8
        )
        check(
            "s6: --no-require-signoff lets an unsigned typst marker fire",
            ts6 is not None,
            f"stdout={out(w6)}",
        )
        w6.stop()

        # --- Scenario 7: the minimized exclusions hold end-to-end. A marker in
        #     a raw block, a block comment, a string literal and a trailing
        #     comment all FIRE; the single-line raw span stays silent. ---
        f7 = TMP / "s7.typ"
        m_raw = mid_of("TODO", "in a raw block")
        m_block = mid_of("TODO", "in a block comment")
        m_trail = mid_of("NOTE", "trailing on a heading")
        f7.write_text(DOC, encoding="utf-8")
        w7 = Watcher(f7)
        w7.wait_for(
            w7.stdout_lines, lambda l: l.startswith("# watch_markers:"), timeout=6
        )
        f7.write_text(
            marked(
                "```",
                "// TODO(robin): in a raw block ;;",
                "```",
                "/*",
                "// TODO(robin): in a block comment ;;",
                "*/",
                "Inline `// TODO(robin): in a raw span ;;` end.",
                "== Other // NOTE(robin): trailing on a heading ;;",
            ),
            encoding="utf-8",
        )
        for mid, why in [
            (m_raw, "raw block"),
            (m_block, "block comment"),
            (m_trail, "trailing comment on a heading line"),
        ]:
            ts, _ = w7.wait_for(
                w7.stdout_lines, lambda l, mid=mid: l.startswith(f"+ {mid}"), timeout=8
            )
            check(f"s7: the marker in a {why} fires", ts is not None, f"{out(w7)}")
        plus7 = [l for l in out(w7) if l.startswith("+ ")]
        check(
            "s7: the single-line raw SPAN produces no event (the one exclusion)",
            len(plus7) == 3 and not any("in a raw span" in l for l in plus7),
            f"{plus7}",
        )
        w7.stop()
    finally:
        for w in WATCHERS:
            w.stop()

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("all typst e2e checks passed")
