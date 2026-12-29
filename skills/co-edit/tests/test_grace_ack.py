#!/usr/bin/env python3
"""Tests for watch_markers.py: removal grace window, self-removal acks,
and **Anchor:** line exclusion (specified by the "Removal grace" and
"Self-removal acks" sections of watch_markers.py's module docstring; the
Anchor rule is `profiles._MD_ANCHOR_LINE_RE`, blanked in the MARKER view by
`profiles._markdown_blank_quoted_spans` — it is not a member of
MARKDOWN_EXCLUSION_RULES, which feeds heading collection only).

Markdown-only by construction — the per-format e2e mirrors of these
scenarios live in test_e2e_typst.py / test_e2e_latex.py.

Style matches test_enrichment.py: plain check() functions, importlib
import of the script, exit 1 on any failure.
"""

import isolated  # (first: temporary config, vault and state)
import contextlib
import json
import tempfile
from unittest.mock import patch
import hashlib
import importlib.util
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/watch_markers.py"
spec = importlib.util.spec_from_file_location("watch_markers", SCRIPT)
wm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wm)

SCRATCH = isolated.ROOT

FAILURES = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def old_id(mtype, text, occ=0):
    return hashlib.sha1(f"{mtype}:{text}:{occ}".encode()).hexdigest()[:8]


# =====================================================================
# Unit checks
# =====================================================================

# --- 1. Anchor-line exclusion ---
anchor_fixture = SCRATCH / "anchor_fixture.md"
anchor_fixture.write_text(
    "# H\n\n**Anchor:** <!-- TODO(robin): should not fire -->\n\n"
    "<!-- TODO(robin): real marker -->\n",
    encoding="utf-8",
)
pattern = wm.build_pattern(None)
markers, locs = wm.extract_markers(anchor_fixture, pattern, None, 0)
rid = old_id("TODO", "real marker")
check(
    "anchor: quoted marker excluded, only real one extracted",
    list(markers) == [rid],
    f"{markers}",
)
check(
    "anchor: line number correct despite blanked anchor line",
    locs.get(rid, (None,))[0] == 5,
    f"{locs.get(rid)}",
)

raw = anchor_fixture.read_text(encoding="utf-8")
# The Anchor rule is a MARKER-view exclusion only (`_markdown_blank_quoted_spans`)
# since the minimized-exclusions change: it is not in MARKDOWN_EXCLUSION_RULES,
# which feeds heading collection only, and an `**Anchor:**` line was never a
# heading anyway. So this characterization runs against the marker view, not
# `strip_excluded_regions`.
cleaned = wm.MARKDOWN.blank_quoted_spans(raw)
check(
    "anchor: line count preserved by blanking", raw.count("\n") == cleaned.count("\n")
)
check(
    "anchor: quoted marker text is gone from the marker view",
    "should not fire" not in cleaned,
)
check(
    "anchor: real marker text still present in the marker view",
    "real marker" in cleaned,
)

# `**Anchor:**` is one of only two markdown marker exclusions (the other is a
# code span) — markers fire inside fences and frontmatter, so this is
# load-bearing precisely because it is narrow.
marker_view = wm.MARKDOWN.blank_quoted_spans(raw)
check(
    "anchor: the marker VIEW blanks the anchor line too",
    "should not fire" not in marker_view,
    repr(marker_view),
)
check(
    "anchor: the marker view leaves the real marker alone",
    "real marker" in marker_view,
)
check(
    "anchor: the marker view is offset-identical to raw",
    len(marker_view) == len(raw)
    and [i for i, c in enumerate(raw) if c == "\n"]
    == [i for i, c in enumerate(marker_view) if c == "\n"],
)
check(
    "anchor: an indented **Anchor:** line is excluded too (sidecar list items)",
    not wm.MARKDOWN.build_pattern(None).search(
        wm.MARKDOWN.blank_quoted_spans(
            "  **Anchor:** <!-- TODO(robin): indented anchor -->\n"
        )
    ),
)

# --- 2. read_acks / consume_acks ---
ack_target = SCRATCH / "acktarget.md"
ack_target.write_text("placeholder\n", encoding="utf-8")
ack_path = wm.ack_path_for(ack_target)
check(
    "ack_path_for: dotfile sidecar naming",
    ack_path.name == ".acktarget.md.coedit-acks",
    ack_path.name,
)

ack_path.unlink(missing_ok=True)
check("read_acks: missing file -> empty set", wm.read_acks(ack_path) == set())

ack_path.write_text(
    "# a leading comment\nid1\n\nid2\n# trailing comment\n", encoding="utf-8"
)
check(
    "read_acks: blank lines and # comments ignored",
    wm.read_acks(ack_path) == {"id1", "id2"},
)
ack_path.unlink(missing_ok=True)

old_time = time.time() - wm.ACK_TTL - 10
ack_path.write_text(f"stale1\t{old_time}\n", encoding="utf-8")
os.utime(ack_path, (old_time, old_time))
check(
    "read_acks: stale entry (age > ACK_TTL) -> empty set", wm.read_acks(ack_path) == set()
)
check("read_acks: stale file deleted as a side effect", not ack_path.exists())

ack_path.write_text("idA\nidB\n", encoding="utf-8")
wm.consume_acks(ack_path, {"idA"})
check(
    "consume_acks: removes only the used id (consume-once)",
    wm.read_acks(ack_path) == {"idB"},
)
wm.consume_acks(ack_path, {"idB"})
check("consume_acks: emptying the file deletes it", not ack_path.exists())

print()
if FAILURES:
    print(f"{len([f for f in FAILURES])} unit FAILURES so far: {FAILURES}")
else:
    print("all unit checks passed")

UNIT_FAILURE_COUNT = len(FAILURES)


# =====================================================================
# E2E scenarios (subprocess watcher, throwaway files in this scratch dir)
# =====================================================================

WATCHERS = []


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

        t = threading.Thread(target=run, daemon=True)
        t.start()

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


def stdout_text(w):
    return [l for _, l in w.stdout_lines]


def stderr_text(w):
    return [l for _, l in w.stderr_lines]


# Writer integration uses the actual CLI in isolated subprocesses on the disk path.
# Faults are injected at the file-write boundary, after real preparation/pre-ack.
WRITER_BOOT = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
import obs_write as ow
from watch_markers import ack_entries, ack_path_for
ow.JOURNAL = Path(sys.argv.pop(1))
fault = sys.argv.pop(1)
if fault:
    original = ow.file_write
    def failed(path, before, after):
        with ack_entries(ack_path_for(path)) as entries:
            entries['concurrent'] = ow.time.time()
        if fault == 'uncertain':
            original(path, before, after)
        return False, 'injected-' + fault
    ow.file_write = failed
ow.main()
"""


import obs_write as ow  # noqa: E402  (scripts/ is on sys.path above)


def token(path, marker_id):
    """The target token the watcher event would print for `marker_id` in the file now."""
    raw = path.read_text()
    profile = ow.get_profile(path)
    found = [(q, c) for m, q, c in ow.iter_markers(raw, profile, signoff=";;" if profile.default_signoff else None)
             if m == marker_id]
    return ow.targets.mint_many(raw, profile, path, found, lambda c: ow.targets.lines_fit(raw, profile, c.span, wm.CTX_LINE_WIDTH))[0][0] if found else "t" + "0" * 32


def writer(path, command, marker_id, *flags, fault=""):
    return subprocess.run([sys.executable, "-B", "-c", WRITER_BOOT, str(SCRIPT.parent),
                           str(path.parent / "journal.jsonl"), fault, command,
                           "--file", str(path), "--target", token(path, marker_id), "--allow-outside-vault", *flags],
                          input="", text=True, capture_output=True, timeout=10,
                          env={**os.environ, "OBS_WRITE_NO_WAIT": "1"})


with tempfile.TemporaryDirectory(prefix="coedit-ack-b-") as tmp:
    path = Path(tmp) / "note.md"
    ack = wm.ack_path_for(path)
    request = "{>>consume this<<}"
    mid = next(wm.iter_markers(request))[0]
    path.write_text(request + "\n")
    with patch.object(wm.time, "time", return_value=1000):
        ack.write_text("old\t600\nfresh\t999\nlegacy\n")
        os.utime(ack, (1, 1))
        check("ack_entries_expire_individually", wm.read_acks(ack) == {"fresh", "legacy"})
        with patch.object(wm.time, "time", return_value=1300):
            check("ack_legacy_timestamp_is_not_refreshed", wm.read_acks(ack) == {"legacy"})
        with patch.object(wm.time, "time", return_value=1301):
            check("ack_lock_ignores_tmpdir_and_sidecar_replacement", wm.ack_lock_path(ack) == wm.ack_lock_path(ack.parent / "." / ack.name)
                  and str(wm.ack_lock_path(ack)).startswith(str(Path.home() / ".cache" / "coedit" / "locks")))
            check("ack_expiry_deletes_empty_file_and_keeps_lock_outside_vault", not wm.read_acks(ack)
                  and not ack.exists() and wm.ack_lock_path(ack).exists() and not Path(str(ack) + ".lock").exists())

    # Hold the watcher critical section while the real writer reaches flock.
    # The writer announces its lock attempt before blocking; no timing guesses.
    lock_boot = WRITER_BOOT.replace("ow.main()", """
import state
original_flock = state.fcntl.flock
def observed_flock(fd, operation):
    print('lock-attempt', flush=True)
    return original_flock(fd, operation)
state.fcntl.flock = observed_flock
ow.main()
""")
    real_entries = wm.ack_entries
    for consume in (False, True):
        path.write_text(request + "\n")
        tok = token(path, mid)
        ack.write_text("used\n")
        children = []

        @contextlib.contextmanager
        def interleave(target):
            with real_entries(target) as entries:
                child = subprocess.Popen([sys.executable, "-B", "-c", lock_boot, str(SCRIPT.parent),
                    str(path.parent / "journal.jsonl"), "", "resolve", "--file", str(path),
                    "--target", tok, "--allow-outside-vault"], stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    env={**os.environ, "OBS_WRITE_NO_WAIT": "1"})
                children.append(child)
                check("ack_writer_reaches_shared_lock", child.stdout.readline().strip() == "lock-attempt")
                check("ack_writer_cannot_mutate_while_watcher_holds_lock", path.read_text() == request + "\n")
                yield entries

        with patch.object(wm, "ack_entries", interleave):
            if consume:
                wm.consume_acks(ack, {"used"})  # empty-file delete under lock
            else:
                wm.read_acks(ack)  # read/expiry rewrite under lock
        output, errors = children[0].communicate(timeout=10)
        check("ack_lock_serializes_writer_and_watcher", children[0].returncode == 0
              and wm.read_acks(ack) == ({mid} if consume else {mid, "used"}), errors)
        wm.consume_acks(ack, {mid, "used"})

    for fault in ("refused", "uncertain"):
        path.write_text(request + "\n")
        ack.write_text("unrelated\n")
        result = writer(path, "resolve", mid, fault=fault)
        check("refused_resolve_rolls_back_only_new_acks" if fault == "refused" else "uncertain_resolve_rolls_back_preack",
              result.returncode == 4 and result.stdout == "" and wm.read_acks(ack) == {"unrelated", "concurrent"}, result.stderr)
        check("ack_failure_document_outcome", path.read_text() == (request + "\n" if fault == "refused" else ""))
    path.write_text(request)
    ack.write_text(mid + "\nunrelated\n")
    result = writer(path, "resolve", mid, fault="refused")
    check("rollback_preserves_preexisting_same_id", result.returncode == 4 and wm.read_acks(ack) == {mid, "unrelated", "concurrent"})
    wm.consume_acks(ack, wm.read_acks(ack))
    # Ack path as a directory fails preparation before any document mutation.
    ack.mkdir()
    result = writer(path, "resolve", mid)
    check("ack_prepare_failure_prevents_document_write", result.returncode == 4 and path.read_text() == request
          and json.loads((path.parent / "journal.jsonl").read_text().splitlines()[-1])["result"] == "ack-prepare-failed")
    ack.rmdir()

    for command, flags in (("resolve", []), ("edit", ["--scope", "line", "--content", "replacement"])):
        path.write_text(request + "\n")
        ack.write_text("unrelated\n")
        watcher = Watcher(path, grace=0)
        try:
            watcher.wait_for(watcher.stdout_lines, lambda line: line.startswith("# initial markers:"))
            result = writer(path, command, mid, *flags)
            _, suppressed = watcher.wait_for(watcher.stderr_lines, lambda line: "suppressed self-removal" in line)
            check("resolve_suppresses_its_removal_event" if command == "resolve" else "edit_line_acknowledges_removed_marker",
                  result.returncode == 0 and suppressed is not None and not any(line.startswith("- ") for line in stdout_text(watcher)))
            check("resolve_preserves_unrelated_ack_ids", wm.read_acks(ack) == {"unrelated"})
            record = json.loads((path.parent / "journal.jsonl").read_text().splitlines()[-1])
            check("writer_journals_actual_disappearing_ids", record["acked"] == [mid])
            path.write_text(request + "\n")
            watcher.wait_for(watcher.stdout_lines, lambda line: line.startswith("+ "))
            path.write_text("")
            _, removed = watcher.wait_for(watcher.stdout_lines, lambda line: line.startswith("- "))
            check("user_removal_after_consumed_ack_is_not_suppressed", removed is not None)
        finally:
            watcher.stop()

    path.write_text(request + "\n" + request + "\n")
    before_ids = {i for i, _, _ in wm.iter_markers(path.read_text())}
    result1 = writer(path, "resolve", mid)
    first_acks = wm.read_acks(ack) - {"unrelated"}
    result2 = writer(path, "resolve", mid)
    check("duplicate_resolves_use_distinct_disappearing_ids", result1.returncode == result2.returncode == 0
          and first_acks == before_ids - {mid} and wm.read_acks(ack) == before_ids | {"unrelated"})


try:
    # --- Scenario 1: add -> + fires; delete -> - fires only after grace ---
    f1 = SCRATCH / "e2e_s1.md"
    f1.write_text("# Doc\n", encoding="utf-8")
    w1 = Watcher(f1, grace=2.0)
    ts, _ = w1.wait_for(
        w1.stdout_lines, lambda l: l.startswith("# watch_markers:"), timeout=5
    )
    check("s1: startup banner", ts is not None)

    mid1a = old_id("CRITIC", "hello world")
    f1.write_text("# Doc\n\n{>>hello world<<}\n", encoding="utf-8")
    ts_add, _ = w1.wait_for(
        w1.stdout_lines, lambda l: l.startswith(f"+ {mid1a}"), timeout=6
    )
    check("s1: '+' fires on add", ts_add is not None, f"stdout={stdout_text(w1)}")

    f1.write_text("# Doc\n", encoding="utf-8")
    ts_tomb, _ = w1.wait_for(
        w1.stderr_lines,
        lambda l: f"removal-grace: {mid1a}" in l and "held" in l,
        timeout=6,
    )
    check(
        "s1: tombstone created (stderr)",
        ts_tomb is not None,
        f"stderr={stderr_text(w1)}",
    )

    if ts_tomb:
        # Check shortly before the deadline that nothing has emitted yet.
        wait_s = max(0.0, (ts_tomb + 2.0) - time.time() - 0.5)
        time.sleep(wait_s)
        early = any(l.startswith(f"- {mid1a}") for l in stdout_text(w1))
        check("s1: no '-' before grace elapses", not early, f"stdout={stdout_text(w1)}")

    ts_dash, _ = w1.wait_for(
        w1.stdout_lines, lambda l: l.startswith(f"- {mid1a}"), timeout=6
    )
    check("s1: '-' fires after grace", ts_dash is not None, f"stdout={stdout_text(w1)}")
    if ts_dash and ts_tomb:
        delta = ts_dash - ts_tomb
        check(
            "s1: delay is roughly the grace window (>=1.6s)",
            delta >= 1.6,
            f"delta={delta:.2f}s",
        )
    w1.stop()

    # --- Scenario 2: delete then restore within grace -> no '-', no dup '+' ---
    f2 = SCRATCH / "e2e_s2.md"
    mid2 = old_id("CRITIC", "move me")
    f2.write_text("# Doc\n\n{>>move me<<}\n", encoding="utf-8")
    w2 = Watcher(f2, grace=2.0)
    ts_b2, _ = w2.wait_for(
        w2.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5
    )
    check("s2: startup banner lists initial marker", ts_b2 is not None)

    f2.write_text("# Doc\n", encoding="utf-8")
    ts_tomb2, _ = w2.wait_for(
        w2.stderr_lines,
        lambda l: f"removal-grace: {mid2}" in l and "held" in l,
        timeout=6,
    )
    check("s2: tombstone created", ts_tomb2 is not None, f"stderr={stderr_text(w2)}")

    time.sleep(0.5)
    f2.write_text("# Doc\n\n{>>move me<<}\n", encoding="utf-8")
    ts_cancel, _ = w2.wait_for(
        w2.stderr_lines, lambda l: f"{mid2} reappeared" in l, timeout=4
    )
    check(
        "s2: reappearance cancels tombstone (stderr)",
        ts_cancel is not None,
        f"stderr={stderr_text(w2)}",
    )

    time.sleep(2.5)  # past the original deadline + buffer
    no_plus2 = not any(l.startswith(f"+ {mid2}") for l in stdout_text(w2))
    no_minus2 = not any(l.startswith(f"- {mid2}") for l in stdout_text(w2))
    check(
        "s2: no '+' ever emitted for the moved marker",
        no_plus2,
        f"stdout={stdout_text(w2)}",
    )
    check(
        "s2: no '-' ever emitted for the moved marker",
        no_minus2,
        f"stdout={stdout_text(w2)}",
    )
    w2.stop()

    # --- Scenario 3: reword in one batch -> paired -/+ immediately, no grace delay ---
    f3 = SCRATCH / "e2e_s3.md"
    midA3 = old_id("CRITIC", "old text")
    midB3 = old_id("CRITIC", "new text")
    f3.write_text("# Doc\n\n{>>old text<<}\n", encoding="utf-8")
    w3 = Watcher(f3, grace=2.0)
    w3.wait_for(
        w3.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5
    )

    f3.write_text("# Doc\n\n{>>new text<<}\n", encoding="utf-8")
    ts_plus3, _ = w3.wait_for(
        w3.stdout_lines, lambda l: l.startswith(f"+ {midB3}"), timeout=6
    )
    ts_minus3, _ = w3.wait_for(
        w3.stdout_lines, lambda l: l.startswith(f"- {midA3}"), timeout=6
    )
    check("s3: '+' new fires", ts_plus3 is not None, f"stdout={stdout_text(w3)}")
    check("s3: '-' old fires", ts_minus3 is not None, f"stdout={stdout_text(w3)}")
    if ts_plus3 and ts_minus3:
        check(
            "s3: paired in the same batch (no grace gap)",
            abs(ts_plus3 - ts_minus3) < 1.0,
            f"+ at {ts_plus3}, - at {ts_minus3}",
        )
    no_tomb3 = not any(
        f"removal-grace: {midA3}" in l and "held" in l for l in stderr_text(w3)
    )
    check(
        "s3: no grace tombstone for the reworded id",
        no_tomb3,
        f"stderr={stderr_text(w3)}",
    )
    w3.stop()

    # --- Scenario 4: ack file suppresses self-removal ---
    f4 = SCRATCH / "e2e_s4.md"
    mid4 = old_id("TODO", "consumed by session")
    f4.write_text(
        "# Doc\n\n<!-- TODO(robin): consumed by session -->\n", encoding="utf-8"
    )
    w4 = Watcher(f4, grace=2.0)
    w4.wait_for(
        w4.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5
    )

    ack_path4 = wm.ack_path_for(f4)
    ack_path4.write_text(f"{mid4}\n", encoding="utf-8")
    f4.write_text("# Doc\n", encoding="utf-8")

    ts_sup4, _ = w4.wait_for(
        w4.stderr_lines, lambda l: f"suppressed self-removal {mid4}" in l, timeout=6
    )
    check(
        "s4: suppression logged on stderr",
        ts_sup4 is not None,
        f"stderr={stderr_text(w4)}",
    )

    time.sleep(3.0)  # past the grace window, confirm no delayed emission either
    no_dash4 = not any(l.startswith(f"- {mid4}") for l in stdout_text(w4))
    check("s4: no '-' on stdout at all", no_dash4, f"stdout={stdout_text(w4)}")
    check("s4: ack file deleted after consumption", not ack_path4.exists())
    w4.stop()

    # --- Scenario 5: --removal-grace 0 -> immediate '-' (legacy behavior) ---
    f5 = SCRATCH / "e2e_s5.md"
    mid5 = old_id("TODO", "instant removal")
    f5.write_text("# Doc\n\n<!-- TODO(robin): instant removal -->\n", encoding="utf-8")
    w5 = Watcher(f5, grace=0.0)
    w5.wait_for(
        w5.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5
    )

    t_edit5 = time.time()
    f5.write_text("# Doc\n", encoding="utf-8")
    ts_dash5, _ = w5.wait_for(
        w5.stdout_lines, lambda l: l.startswith(f"- {mid5}"), timeout=5
    )
    check(
        "s5: '-' fires immediately with grace=0",
        ts_dash5 is not None,
        f"stdout={stdout_text(w5)}",
    )
    if ts_dash5:
        check(
            "s5: fires well within debounce, no 2s+ grace delay",
            ts_dash5 - t_edit5 < 3.0,
            f"{ts_dash5 - t_edit5:.2f}s",
        )
    no_tomb5 = not any("removal-grace:" in l and "held" in l for l in stderr_text(w5))
    check(
        "s5: no tombstone diagnostics with grace=0",
        no_tomb5,
        f"stderr={stderr_text(w5)}",
    )
    w5.stop()

    # --- Scenario 6: PAUSE flush bypasses/freezes grace correctly ---
    f6 = SCRATCH / "e2e_s6.md"
    midP6 = old_id("TODO", "pause target")
    f6.write_text("# Doc\n\n<!-- TODO(robin): pause target -->\n", encoding="utf-8")
    w6 = Watcher(f6, grace=2.0)
    w6.wait_for(
        w6.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5
    )

    f6.write_text("# Doc\n", encoding="utf-8")
    ts_tomb6, _ = w6.wait_for(
        w6.stderr_lines,
        lambda l: f"removal-grace: {midP6}" in l and "held" in l,
        timeout=6,
    )
    check(
        "s6: tombstone created before pause",
        ts_tomb6 is not None,
        f"stderr={stderr_text(w6)}",
    )

    f6.write_text("# Doc\n\n<!-- PAUSE(robin): hold -->\n", encoding="utf-8")
    ts_held6, _ = w6.wait_for(
        w6.stdout_lines, lambda l: l.startswith("# held:"), timeout=4
    )
    check(
        "s6: held transition on stdout",
        ts_held6 is not None,
        f"stdout={stdout_text(w6)}",
    )

    f6.write_text(
        "# Doc\n\n<!-- PAUSE(robin): hold -->\n<!-- TODO(robin): pause target -->\n",
        encoding="utf-8",
    )
    time.sleep(1.0)  # let the watcher see the restore while still held (frozen)

    f6.write_text("# Doc\n\n<!-- TODO(robin): pause target -->\n", encoding="utf-8")
    ts_released6, _ = w6.wait_for(
        w6.stdout_lines, lambda l: l.startswith("# released:"), timeout=4
    )
    check(
        "s6: released transition on stdout",
        ts_released6 is not None,
        f"stdout={stdout_text(w6)}",
    )

    ts_cancel6, _ = w6.wait_for(
        w6.stderr_lines, lambda l: f"{midP6} reappeared" in l, timeout=4
    )
    check(
        "s6: tombstone cancelled on the first un-held poll",
        ts_cancel6 is not None,
        f"stderr={stderr_text(w6)}",
    )

    time.sleep(2.0)  # ensure nothing further ever emits
    extra6 = [l for l in stdout_text(w6) if l.startswith("+") or l.startswith("-")]
    check(
        "s6: nothing on stdout beyond the PAUSE transition lines",
        extra6 == [],
        f"{extra6}",
    )
    w6.stop()

    # --- Scenario 7: duplicate-text markers, the writer acks the id that disappears ---
    f7 = SCRATCH / "e2e_s7.md"
    mid0_7 = old_id("TODO", "dup content", 0)
    mid1_7 = old_id("TODO", "dup content", 1)
    f7.write_text(
        "# Doc\n\n<!-- TODO(robin): dup content -->\n<!-- TODO(robin): dup content -->\n",
        encoding="utf-8",
    )
    w7 = Watcher(f7, grace=2.0)
    w7.wait_for(
        w7.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5
    )

    ack_path7 = wm.ack_path_for(f7)
    # Removing the FIRST occurrence line leaves the second, which reindexes to
    # occurrence 0: the id that disappears (and that the writer acks) is mid1_7.
    ack_path7.write_text(f"{mid1_7}\n", encoding="utf-8")
    f7.write_text("# Doc\n\n<!-- TODO(robin): dup content -->\n", encoding="utf-8")

    ts_sup7, _ = w7.wait_for(
        w7.stderr_lines, lambda l: "suppressed self-change of duplicates [TODO] 'dup content'" in l, timeout=6
    )
    check(
        "s7: a writer-acked duplicate removal stays quiet (the writer printed the renumbering)",
        ts_sup7 is not None,
        f"stderr={stderr_text(w7)}",
    )

    time.sleep(3.0)
    noise7 = [l for l in stdout_text(w7) if l[:2] in ("- ", "+ ", "* ")]
    check(
        "s7: no '-', '+' or group event on stdout",
        noise7 == [],
        f"stdout={stdout_text(w7)}",
    )
    check("s7: ack file deleted after consumption", not ack_path7.exists())
    w7.stop()

    # --- Scenario 8: ack budget is one-suppression-per-ack ---
    # Three identical markers; ack one disappearing id; delete TWO of the
    # three in one edit. Exactly one removal may be suppressed by that ack:
    # the other is a genuine deletion and must not be swallowed too.
    f8 = SCRATCH / "e2e_s8.md"
    mid8_0 = old_id("TODO", "triple dup", 0)
    mid8_1 = old_id("TODO", "triple dup", 1)
    mid8_2 = old_id("TODO", "triple dup", 2)
    f8.write_text(
        "# Doc\n\n"
        "<!-- TODO(robin): triple dup -->\n"
        "<!-- TODO(robin): triple dup -->\n"
        "<!-- TODO(robin): triple dup -->\n",
        encoding="utf-8",
    )
    w8 = Watcher(f8, grace=2.0)
    w8.wait_for(
        w8.stdout_lines,
        lambda l: l.startswith("# initial markers: 3 content"),
        timeout=5,
    )

    ack_path8 = wm.ack_path_for(f8)
    ack_path8.write_text(f"{mid8_1}\n", encoding="utf-8")
    # Delete two of the three (leaving one physical marker line). The
    # survivor reindexes to occurrence 0 (mid8_0); the differ reports
    # mid8_1 and mid8_2 as removed, and only mid8_1 is acked.
    f8.write_text("# Doc\n\n<!-- TODO(robin): triple dup -->\n", encoding="utf-8")

    # One ack covers one of the two removed copies: the change is not the writer's
    # alone, so the group is announced with its survivor, never as a guessed '-'.
    ts_group8, line8 = w8.wait_for(w8.stdout_lines, lambda l: l.startswith('* duplicates [TODO] "triple dup"'), timeout=6)
    check(
        "s8: a partly acked duplicate change is announced as a group event",
        ts_group8 is not None and "1 copy (was 3)" in (line8 or ""),
        f"stdout={stdout_text(w8)}",
    )
    check(
        "s8: the group lists the surviving copy with its current id and line",
        any(l.strip().startswith(f"open     {mid8_0} L3") for l in stdout_text(w8)),
        f"stdout={stdout_text(w8)}",
    )
    time.sleep(3.0)
    check(
        "s8: no per-id '-' for any copy (grace or not)",
        not any(l.startswith("- ") for l in stdout_text(w8)),
        f"stdout={stdout_text(w8)}",
    )
    check("s8: ack file deleted after consumption", not ack_path8.exists())
    w8.stop()

    # --- Scenario 8b: a new duplicate added before an answered one (smoke test 16.10.2026) ---
    f8b = SCRATCH / "e2e_s8b.md"
    claude8b = '{author="Claude">>CLAUDE(x): because<<}'
    f8b.write_text("| Anna | a |\n| --- | --- |\n| Clara | b {>>wdym?<<}" + claude8b + " |\n", encoding="utf-8")
    w8b = Watcher(f8b, grace=2.0)
    w8b.wait_for(w8b.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5)
    check("s8b: startup counts the thread-answered copy as answered",
          any("1 content, 1 answered" in l for l in stdout_text(w8b)), f"stdout={stdout_text(w8b)}")
    f8b.write_text("| Anna | a {>>wdym?<<} |\n| --- | --- |\n| Clara | b {>>wdym?<<}" + claude8b + " |\n", encoding="utf-8")
    ts8b, _ = w8b.wait_for(w8b.stdout_lines, lambda l: l.startswith('* duplicates [CRITIC] "wdym?": 2 copies (was 1)'), timeout=6)
    out8b = stdout_text(w8b)
    first, second = old_id("CRITIC", "wdym?", 0), old_id("CRITIC", "wdym?", 1)
    check("s8b: adding an earlier duplicate raises one group event", ts8b is not None, f"stdout={out8b}")
    check("s8b: the new copy is listed open at its own line, the old one answered at its line",
          any(re.fullmatch(f"open     {first} L1 target t[0-9a-f]{{32}}", l.strip()) for l in out8b)
          and any(re.fullmatch(f"answered {second} L3 target t[0-9a-f]{{32}}", l.strip()) for l in out8b),
          f"stdout={out8b}")
    check("s8b: no misattributed '+' event", not any(l.startswith("+ ") for l in out8b), f"stdout={out8b}")
    # The user then deletes the new copy again: the survivor is announced, nothing is guessed.
    f8b.write_text("| Anna | a |\n| --- | --- |\n| Clara | b {>>wdym?<<}" + claude8b + " |\n", encoding="utf-8")
    ts8b2, _ = w8b.wait_for(w8b.stdout_lines, lambda l: l.startswith('* duplicates [CRITIC] "wdym?": 1 copy (was 2)'), timeout=6)
    check("s8b: deleting one of two copies raises a group event naming the survivor",
          ts8b2 is not None and any(re.fullmatch(f"answered {first} L3 target t[0-9a-f]{{32}}", l.strip()) for l in stdout_text(w8b)),
          f"stdout={stdout_text(w8b)}")
    time.sleep(3.0)
    check("s8b: no per-id '-' after grace", not any(l.startswith("- ") for l in stdout_text(w8b)), f"stdout={stdout_text(w8b)}")
    w8b.stop()

    # --- Scenario 8c: two copies deleted, one restored within grace (review 16.10.2026) ---
    f8c = SCRATCH / "e2e_s8c.md"
    two8c = "<!-- TODO(robin): twin -->\n<!-- TODO(robin): twin -->\n"
    f8c.write_text(two8c, encoding="utf-8")
    w8c = Watcher(f8c, grace=2.0)
    w8c.wait_for(w8c.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5)
    f8c.write_text("nothing\n", encoding="utf-8")
    w8c.wait_for(w8c.stderr_lines, lambda l: "removal-grace" in l and "held" in l, timeout=6)
    f8c.write_text("<!-- TODO(robin): twin -->\n", encoding="utf-8")
    ts8c, _ = w8c.wait_for(w8c.stdout_lines, lambda l: l.startswith('* duplicates [TODO] "twin": 1 copy'), timeout=8)
    check("s8c: a restore during grace announces the surviving copy as a group", ts8c is not None, f"stdout={stdout_text(w8c)}")
    time.sleep(1.0)
    check("s8c: no per-id '-' while an identical copy survives", not any(l.startswith("- ") for l in stdout_text(w8c)), f"stdout={stdout_text(w8c)}")
    w8c.stop()

    # Same, but the restore keeps changing until after expiry: the group waits for stability.
    f8c.write_text(two8c, encoding="utf-8")
    w8c = Watcher(f8c, grace=1.0)
    w8c.wait_for(w8c.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5)
    f8c.write_text("nothing\n", encoding="utf-8")
    w8c.wait_for(w8c.stderr_lines, lambda l: "removal-grace" in l and "held" in l, timeout=6)
    f8c.write_text("<!-- TODO(robin): twin -->\n", encoding="utf-8")
    stop8c = time.time() + 2.5  # keep the file changing past the grace deadline
    i = 0
    while time.time() < stop8c:
        i += 1
        f8c.write_text(f"<!-- TODO(robin): twin -->\n<!-- TODO(robin): typing {i} -->\n", encoding="utf-8")
        time.sleep(0.3)
    early = [ts for ts, l in w8c.stdout_lines if l.startswith("* duplicates")]
    check("s8c: an expiring tombstone does not announce the group while the file is still changing",
          not early or min(early) >= stop8c, f"stdout={stdout_text(w8c)}")
    ts8c3, _ = w8c.wait_for(w8c.stdout_lines, lambda l: l.startswith('* duplicates [TODO] "twin": 1 copy'), timeout=8)
    check("s8c: once stable, the group is announced", ts8c3 is not None, f"stdout={stdout_text(w8c)}")
    w8c.stop()

    # --- Scenario 8c2: an acked removal must not hide a tombstoned one (3 -> 0 -> 2 -> 1) ---
    f8c2 = SCRATCH / "e2e_s8c2.md"
    line8c2 = "<!-- TODO(robin): tri -->\n"
    f8c2.write_text(line8c2 * 3, encoding="utf-8")
    w8c2 = Watcher(f8c2, grace=30.0)
    w8c2.wait_for(w8c2.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5)
    f8c2.write_text("nothing\n", encoding="utf-8")
    w8c2.wait_for(w8c2.stderr_lines, lambda l: "removal-grace" in l and old_id("TODO", "tri", 2) in l, timeout=6)
    f8c2.write_text(line8c2 * 2, encoding="utf-8")
    time.sleep(1.5)
    wm.ack_path_for(f8c2).write_text(old_id("TODO", "tri", 1) + "\n", encoding="utf-8")  # the writer removes one restored copy
    f8c2.write_text(line8c2, encoding="utf-8")
    ts8c2, _ = w8c2.wait_for(w8c2.stdout_lines, lambda l: l.startswith('* duplicates [TODO] "tri": 1 copy (was 3)'), timeout=6)
    check("s8c2: the unacked tombstoned copy keeps the group event", ts8c2 is not None, f"stdout={stdout_text(w8c2)}")
    w8c2.stop()

    # --- Scenario 8d: a writer ack must not outlive a regrouping (review 16.10.2026) ---
    f8d = SCRATCH / "e2e_s8d.md"
    line8d = "<!-- TODO(robin): trio -->\n"
    f8d.write_text(line8d * 2, encoding="utf-8")
    w8d = Watcher(f8d, grace=0.0)
    w8d.wait_for(w8d.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5)
    ack_path8d = wm.ack_path_for(f8d)
    ack_path8d.write_text(old_id("TODO", "trio", 1) + "\n", encoding="utf-8")   # the writer removed one copy...
    f8d.write_text(line8d * 3, encoding="utf-8")                                 # ...and the user added two before emission
    w8d.wait_for(w8d.stdout_lines, lambda l: "3 copies (was 2)" in l, timeout=6)
    deadline8d = time.time() + 3
    while time.time() < deadline8d and ack_path8d.exists() and ack_path8d.read_text().strip():
        time.sleep(0.05)
    check("s8d: the regrouping consumed the ack of the reused id", not ack_path8d.exists() or not ack_path8d.read_text().strip())
    for count, was in ((2, 3), (1, 2)):                                           # genuine user removals, down to the reused id
        f8d.write_text(line8d * count, encoding="utf-8")
        ts8d, _ = w8d.wait_for(w8d.stdout_lines, lambda l, c=count, w=was: f"{c} cop" in l and f"(was {w})" in l, timeout=6)
        check(f"s8d: user removal {was}->{count} is announced, not swallowed by a stale ack", ts8d is not None, f"stdout={stdout_text(w8d)}")
    w8d.stop()

    # --- Scenario 8e: a unique marker reworded into a duplicate keeps its immediate '-' (review) ---
    f8e = SCRATCH / "e2e_s8e.md"
    f8e.write_text("<!-- TODO(robin): alpha -->\n<!-- TODO(robin): beta -->\n", encoding="utf-8")
    w8e = Watcher(f8e, grace=30.0)
    w8e.wait_for(w8e.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5)
    f8e.write_text("<!-- TODO(robin): beta -->\n<!-- TODO(robin): beta -->\n", encoding="utf-8")
    ts8e, _ = w8e.wait_for(w8e.stdout_lines, lambda l: l.startswith("- ") and '"alpha"' in l, timeout=6)
    check("s8e: the reworded unique marker's '-' is not held for grace", ts8e is not None, f"stdout={stdout_text(w8e)}")
    check("s8e: the new duplicate is announced as a group", any(l.startswith('* duplicates [TODO] "beta": 2 copies (was 1)') for l in stdout_text(w8e)),
          f"stdout={stdout_text(w8e)}")
    w8e.stop()

    # --- Scenario 9: PAUSE release flushes an unexpired tombstone ---
    # Long grace (30s) so the tombstone cannot expire on its own within the
    # test window; the PAUSE release must flush it immediately regardless.
    f9 = SCRATCH / "e2e_s9.md"
    mid9 = old_id("TODO", "long grace target")
    f9.write_text(
        "# Doc\n\n<!-- TODO(robin): long grace target -->\n", encoding="utf-8"
    )
    w9 = Watcher(f9, grace=30.0)
    w9.wait_for(
        w9.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5
    )

    f9.write_text("# Doc\n", encoding="utf-8")
    ts_tomb9, _ = w9.wait_for(
        w9.stderr_lines,
        lambda l: f"removal-grace: {mid9}" in l and "held 30s" in l,
        timeout=6,
    )
    check(
        "s9: tombstone created with long (30s) grace",
        ts_tomb9 is not None,
        f"stderr={stderr_text(w9)}",
    )

    f9.write_text("# Doc\n\n<!-- PAUSE(robin): hold -->\n", encoding="utf-8")
    ts_held9, _ = w9.wait_for(
        w9.stdout_lines, lambda l: l.startswith("# held:"), timeout=4
    )
    check(
        "s9: held transition on stdout",
        ts_held9 is not None,
        f"stdout={stdout_text(w9)}",
    )

    # Remove PAUSE; the deleted marker stays absent throughout.
    f9.write_text("# Doc\n", encoding="utf-8")
    ts_released9, _ = w9.wait_for(
        w9.stdout_lines, lambda l: l.startswith("# released:"), timeout=4
    )
    check(
        "s9: released transition on stdout",
        ts_released9 is not None,
        f"stdout={stdout_text(w9)}",
    )

    ts_dash9, _ = w9.wait_for(
        w9.stdout_lines, lambda l: l.startswith(f"- {mid9}"), timeout=5
    )
    check(
        "s9: PAUSE release flushes the unexpired tombstone promptly, not after 30s",
        ts_dash9 is not None,
        f"stdout={stdout_text(w9)}",
    )
    if ts_dash9 and ts_released9:
        delay9 = ts_dash9 - ts_released9
        check(
            "s9: '-' arrives within a few polls of release (<5s), nowhere near the 30s grace",
            delay9 < 5.0,
            f"delay={delay9:.2f}s",
        )
    w9.stop()

    # --- Scenario T: target tokens from real events ---
    import targets as _targets
    TOKEN_LINE = re.compile(r"writer: --file \S+ --target (t[0-9a-f]{32}) ")
    tdir = Path(tempfile.mkdtemp(prefix="coedit-tokens-"))
    ft = tdir / "note.md"
    base = "Lead paragraph text, long enough here.\n\nSome words before the question {>>why this?<<} and some after it.\n"
    ft.write_text(base, encoding="utf-8")
    wt = Watcher(ft, grace=2.0)
    wt.wait_for(wt.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5)
    added = base + "\nAnother paragraph with more words {>>and this?<<} and a tail.\n"
    ft.write_text(added, encoding="utf-8")
    _, hint = wt.wait_for(wt.stdout_lines, lambda l: TOKEN_LINE.search(l) is not None, timeout=6)
    tok = TOKEN_LINE.search(hint).group(1) if hint else "t" + "0" * 32
    check("T: a + event carries a target token on its writer line", hint is not None, f"stdout={stdout_text(wt)}")
    check("T: the event token carries the line witness for a short line",
          hint is not None and _targets.load(ft, tok)["lines"] is not None)
    ft.write_text(added.replace("Lead paragraph", "Leading paragraph"), encoding="utf-8")  # the user keeps typing elsewhere
    run = subprocess.run([sys.executable, "-B", "-c", WRITER_BOOT, str(SCRIPT.parent), str(tdir / "journal.jsonl"), "",
                          "answer", "--file", str(ft), "--target", tok, "--content", "because", "--allow-outside-vault"],
                         input="", text=True, capture_output=True, timeout=10, env={**os.environ, "OBS_WRITE_NO_WAIT": "1"})
    now = ft.read_text(encoding="utf-8")
    check("T: the writer lands the event's token on the event's marker after an edit elsewhere",
          run.returncode == 0 and "{>>and this?<<}{author=\"Claude\">>CLAUDE(" in now and "why this?<<}{" not in now,
          f"{run.returncode} {run.stdout} {run.stderr}")
    # A duplicate copy: the group event lists a token per copy and the hint names the copy's token.
    dup = now + "\nA third paragraph, different words {>>why this?<<} with its own tail.\n"
    ft.write_text(dup, encoding="utf-8")
    _, head = wt.wait_for(wt.stdout_lines, lambda l: l.startswith('* duplicates [CRITIC] "why this?": 2 copies'), timeout=6)
    wt.wait_for(wt.stdout_lines, lambda l: "--target <the copy's token>" in l, timeout=6)  # the event's last line
    lines_t = stdout_text(wt)
    copies_t = [l.strip() for l in lines_t if re.fullmatch(r"(open|answered) +[0-9a-f]{8} L\d+ target t[0-9a-f]{32}", l.strip())]
    check("T: the duplicates event gives each copy its token", head is not None and len(copies_t) >= 2, f"stdout={lines_t}")
    check("T: the duplicates hint asks for a copy's token", any("--target <the copy's token>" in l for l in lines_t))
    third = [c for c in copies_t if c.split()[2] == "L7"]
    if third:
        run = subprocess.run([sys.executable, "-B", "-c", WRITER_BOOT, str(SCRIPT.parent), str(tdir / "journal.jsonl"), "",
                              "answer", "--file", str(ft), "--target", third[-1].split()[-1], "--content", "third",
                              "--allow-outside-vault"],
                             input="", text=True, capture_output=True, timeout=10, env={**os.environ, "OBS_WRITE_NO_WAIT": "1"})
    check("T: a copy's token from the group event lands on that copy", bool(third) and run.returncode == 0
          and "different words {>>why this?<<}{author=\"Claude\">>CLAUDE(" in ft.read_text(encoding="utf-8"), f"{third} {run.stderr}")
    wt.stop()
    # A fresh session: the startup listing gives each pending request its token (no line witness).
    fs = tdir / "startup.md"
    fs.write_text("Lead line of the note.\n\nWords before the pending question {>>pending?<<} and after it.\n", encoding="utf-8")
    ws = Watcher(fs, grace=2.0)
    _, listed = ws.wait_for(ws.stdout_lines, lambda l: '"pending?" target t' in l, timeout=5)
    ws.stop()
    stok = re.search(r"target (t[0-9a-f]{32})", listed).group(1) if listed else "t" + "0" * 32
    run = subprocess.run([sys.executable, "-B", "-c", WRITER_BOOT, str(SCRIPT.parent), str(tdir / "journal.jsonl"), "",
                          "answer", "--file", str(fs), "--target", stok, "--content", "later", "--allow-outside-vault"],
                         input="", text=True, capture_output=True, timeout=10, env={**os.environ, "OBS_WRITE_NO_WAIT": "1"})
    check("T: the startup listing's token answers a pending request",
          listed is not None and _targets.load(fs, stok)["lines"] is None and run.returncode == 0
          and "{>>pending?<<}{author=\"Claude\">>CLAUDE(" in fs.read_text(encoding="utf-8"), f"{listed} {run.stderr}")
    # Events print the first line without its BOM, so a scope starting there gets no witness.
    bom_raw = wm.Snapshot("\ufeffProse words lead to {>>why?<<} and a tail\nSecond line {>>other?<<} more words\n")
    bom_ids = [m for m, _, _ in wm.iter_markers(bom_raw)]
    bom_tokens = wm.event_tokens(bom_raw, wm.MARKDOWN, wm.build_pattern(None), None, tdir / "bom.md", bom_ids, True, 2)
    check("T: a BOM first line mints no witness; a later line does",
          _targets.load(tdir / "bom.md", bom_tokens[bom_ids[0]][0])["lines"] is None
          and _targets.load(tdir / "bom.md", bom_tokens[bom_ids[1]][0])["lines"] is not None)
    # A group event in which no copy has a token ends with the no-token line, not an unusable command.
    group = wm.format_group_event(("CRITIC", "q"), [("aaaa1111", "open", None), ("bbbb2222", "open", None)], 1,
                                  tdir / "g.md", {"aaaa1111": (None, "invalid UTF-8"), "bbbb2222": (None, "invalid UTF-8")})
    check("T: a group without any token ends with the no-token hint",
          group.split("\n")[-1].startswith("  writer: no copy has a target token (invalid UTF-8); use show --file ")
          and "--target" not in group, group)
    # A line over the event's 2,000-character cut: the token has no line witness.
    fl = tdir / "long.md"
    fl.write_text("Intro line.\n", encoding="utf-8")
    wl = Watcher(fl, grace=2.0)
    wl.wait_for(wl.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5)
    fl.write_text("Intro line.\n" + "x" * 2500 + " near the end {>>long?<<} tail words\n", encoding="utf-8")
    _, hint = wl.wait_for(wl.stdout_lines, lambda l: TOKEN_LINE.search(l) is not None, timeout=6)
    check("T: an event cut at 2,000 characters mints no line witness",
          hint is not None and _targets.load(fl, TOKEN_LINE.search(hint).group(1))["lines"] is None, f"stdout={stdout_text(wl)}")
    wl.stop()
    # Invalid UTF-8 mints nothing; a literal U+FFFD in valid UTF-8 mints normally.
    fu = tdir / "bytes.md"
    fu.write_text("Intro line.\n", encoding="utf-8")
    wu = Watcher(fu, grace=2.0)
    wu.wait_for(wu.stdout_lines, lambda l: l.startswith("# initial markers:"), timeout=5)
    fu.write_bytes(b"Intro line.\nbad \xff byte here, words {>>check?<<} tail\n")
    _, bad = wu.wait_for(wu.stdout_lines, lambda l: "writer: " in l, timeout=6)
    check("T: invalid UTF-8 gives the no-token hint", bad is not None and "no target token (invalid UTF-8); use show" in bad,
          f"stdout={stdout_text(wu)}")
    fu.write_text("Intro line.\nliteral � char here, words {>>other?<<} tail\n", encoding="utf-8")
    _, good = wu.wait_for(wu.stdout_lines, lambda l: TOKEN_LINE.search(l) is not None, timeout=6)
    check("T: a literal U+FFFD in valid UTF-8 still mints", good is not None, f"stdout={stdout_text(wu)}")
    wu.stop()

finally:
    for w in WATCHERS:
        w.stop()


print()
E2E_FAILURE_COUNT = len(FAILURES) - UNIT_FAILURE_COUNT
print(f"unit: {UNIT_FAILURE_COUNT} failures; e2e: {E2E_FAILURE_COUNT} failures")

if FAILURES:
    print(f"{len(FAILURES)} TOTAL FAILURES: {FAILURES}")
    sys.exit(1)
print("all grace/ack/anchor checks passed")
