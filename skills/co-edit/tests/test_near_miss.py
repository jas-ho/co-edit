#!/usr/bin/env python3
"""Near-miss diagnostics: `find_near_misses` per reason per profile, key
identity, the never-a-candidate rules, a coarse timing bound, and the
stderr-only end-to-end behavior (startup listing, debounce window, forgetting).

Same importlib + plain-`check()` style as the other suites: no pytest, no
Obsidian spawn. Every watched file lives in a fresh TemporaryDirectory, and
every watcher subprocess started here is tracked and stopped by this script.
"""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import importlib.util
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/watch_markers.py"
spec = importlib.util.spec_from_file_location("watch_markers", SCRIPT)
wm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wm)

# watch_markers put its scripts/ dir on sys.path; this is that same module.
import profiles as P

FAILURES = []
WATCHERS = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def near_misses(raw, profile, signoff=None, prefixes=None):
    """{key: (line, line_text)} straight from the pure function."""
    pattern = profile.build_pattern(prefixes)
    relaxed = profile.build_pattern(prefixes, relaxed=True)
    return wm.find_near_misses(
        raw, profile.blank_quoted_spans(raw), profile, pattern, relaxed, signoff
    )


def rows(raw, profile, signoff=None, prefixes=None):
    """[(line, reason, text)] in document order — the assertion shape."""
    found = near_misses(raw, profile, signoff, prefixes)
    return sorted((loc[0], key[0], key[1]) for key, loc in found.items())


def reasons_at(raw, profile, line, signoff=None, prefixes=None):
    return sorted(r for ln, r, _ in rows(raw, profile, signoff, prefixes) if ln == line)


# =====================================================================
# (a) one test per reason, per profile where the reason applies
# =====================================================================

MD_CASES = [
    # (label, line, expected reason)
    (
        "no-author: uppercase type, no parenthetical",
        "<!-- TODO: fix this -->",
        "no-author",
    ),
    ("no-author: empty parenthetical", "<!-- TODO(): fix this -->", "no-author"),
    (
        "no-author: PAUSE without an author is not control",
        "<!-- PAUSE: hold -->",
        "no-author",
    ),
    (
        "lowercase-type: author present, type lowercase",
        "<!-- todo(robin): fix -->",
        "lowercase-type",
    ),
    ("lowercase-type: mixed case", "<!-- Todo(robin): fix -->", "lowercase-type"),
]
for label, line, reason in MD_CASES:
    body = f"# H\n\n{line}\n"
    check(
        f"markdown {label}",
        reasons_at(body, P.MARKDOWN, 3) == [reason],
        rows(body, P.MARKDOWN),
    )

check(
    "markdown quoted: a real marker inside a code span",
    reasons_at("# H\n\n`<!-- TODO(robin): quoted -->`\n", P.MARKDOWN, 3) == ["quoted"],
    rows("# H\n\n`<!-- TODO(robin): quoted -->`\n", P.MARKDOWN),
)
check(
    "markdown no-signoff: only with --require-signoff on",
    reasons_at("# H\n\n<!-- TODO(robin): unsigned -->\n", P.MARKDOWN, 3, ";;")
    == ["no-signoff"]
    and rows("# H\n\n<!-- TODO(robin): unsigned -->\n", P.MARKDOWN) == [],
    rows("# H\n\n<!-- TODO(robin): unsigned -->\n", P.MARKDOWN, ";;"),
)

TYP_CASES = [
    ("no-signoff", "// TODO(robin): unsigned", "no-signoff"),
    ("lowercase-type", "// todo(robin): lower ;;", "lowercase-type"),
    ("no-author", "// TODO: nobody ;;", "no-author"),
    (
        "no-signoff on a trailing comment",
        "= Head // NOTE(robin): unsigned",
        "no-signoff",
    ),
    ("no-signoff on a doc comment", "/// TODO(robin): unsigned", "no-signoff"),
]
for label, line, reason in TYP_CASES:
    body = f"= Doc\n\n{line}\n"
    check(
        f"typst {label}",
        reasons_at(body, P.TYPST, 3, ";;") == [reason],
        rows(body, P.TYPST, ";;"),
    )
check(
    "typst quoted: a real marker inside a single-line raw span",
    reasons_at("= Doc\n\n`// TODO(robin): quoted ;;`\n", P.TYPST, 3, ";;")
    == ["quoted"],
    rows("= Doc\n\n`// TODO(robin): quoted ;;`\n", P.TYPST, ";;"),
)

TEX_CASES = [
    ("no-signoff", "% TODO(robin): unsigned", "no-signoff"),
    ("lowercase-type", "% todo(robin): lower ;;", "lowercase-type"),
    ("no-author", "% TODO: nobody ;;", "no-author"),
    ("no-signoff on a %% divider comment", "%% TODO(robin): unsigned", "no-signoff"),
    (
        "no-signoff on a trailing comment",
        "\\section{X} % NOTE(robin): unsigned",
        "no-signoff",
    ),
]
for label, line, reason in TEX_CASES:
    body = f"\\documentclass{{article}}\n\n{line}\n"
    check(
        f"latex {label}",
        reasons_at(body, P.LATEX, 3, ";;") == [reason],
        rows(body, P.LATEX, ";;"),
    )
check(
    "latex quoted: a real marker inside \\verb",
    reasons_at(
        "\\documentclass{a}\n\n\\verb|% TODO(robin): quoted ;;|\n", P.LATEX, 3, ";;"
    )
    == ["quoted"],
    rows("\\documentclass{a}\n\n\\verb|% TODO(robin): quoted ;;|\n", P.LATEX, ";;"),
)
check(
    "latex: an ESCAPED percent is not a near-miss either (parity filter is shared)",
    rows("Sales rose 100\\% TODO(robin): nope ;;\n", P.LATEX, ";;") == [],
    rows("Sales rose 100\\% TODO(robin): nope ;;\n", P.LATEX, ";;"),
)
check(
    "typst: `https://TODO(robin)` is not a near-miss (the (?<!:) guard is shared)",
    rows("see https://TODO(robin): x\n", P.TYPST, ";;") == [],
    rows("see https://TODO(robin): x\n", P.TYPST, ";;"),
)


# =====================================================================
# (b) never a candidate / never a near-miss
# =====================================================================

check(
    "reserved prefix: CLAUDE(id) answers are never near-misses",
    rows("# H\n\n<!-- CLAUDE(a1b2c3): my answer -->\n", P.MARKDOWN) == []
    and rows("# H\n\n<!-- CLAUDE: my answer -->\n", P.MARKDOWN) == []
    and rows("# H\n\n`<!-- CLAUDE(a1): quoted answer -->`\n", P.MARKDOWN) == [],
    rows("# H\n\n<!-- CLAUDE(a1b2c3): my answer -->\n", P.MARKDOWN),
)
check(
    "anchor line: a sidecar `**Anchor:**` line is never a near-miss",
    rows("**Anchor:** <!-- TODO(robin): x -->\n", P.MARKDOWN) == []
    and rows("**Anchor:** <!-- TODO: x -->\n", P.MARKDOWN) == []
    and rows("**Anchor:** <!-- todo(robin): x -->\n", P.MARKDOWN) == []
    and rows("﻿**Anchor:** <!-- TODO(robin): x -->\n", P.MARKDOWN) == [],
    rows("**Anchor:** <!-- TODO(robin): x -->\n", P.MARKDOWN),
)
PLAIN = (
    "# H\n\n"
    "<!-- note: just a comment -->\n"
    "<!-- this is prose -->\n"
    "<!--more-->\n"
    "<!--#include virtual='x' -->\n"
    "<!-- see below -->\n"
)
check(
    "plain comments: lowercase AND author-less is not a candidate",
    rows(PLAIN, P.MARKDOWN) == [],
    rows(PLAIN, P.MARKDOWN),
)
check(
    "plain typst/latex comments are not candidates",
    rows("// see the note below\n// step 2: do it\n", P.TYPST, ";;") == []
    and rows("% see the note below\n% step 2: do it\n", P.LATEX, ";;") == [],
    rows("// see the note below\n// step 2: do it\n", P.TYPST, ";;"),
)
check(
    "a real emitted marker is never also a near-miss",
    rows("# H\n\n<!-- TODO(robin): a real one -->\n", P.MARKDOWN) == []
    and rows("= D\n\n// TODO(robin): a real one ;;\n", P.TYPST, ";;") == []
    and rows("\\doc\n\n% TODO(robin): a real one ;;\n", P.LATEX, ";;") == [],
    rows("# H\n\n<!-- TODO(robin): a real one -->\n", P.MARKDOWN),
)
check(
    "closed-list: a marker that fires with a lowercase type is not a near-miss",
    rows(
        "# H\n\n<!-- note(robin): fires under --prefixes note -->\n",
        P.MARKDOWN,
        None,
        ["note", "PAUSE"],
    )
    == [],
    rows("# H\n\n<!-- note(robin): x -->\n", P.MARKDOWN, None, ["note", "PAUSE"]),
)
check(
    "control marker with an author is not a near-miss, and is signoff-exempt",
    rows("= D\n\n// PAUSE(robin): hold\n", P.TYPST, ";;") == [],
    rows("= D\n\n// PAUSE(robin): hold\n", P.TYPST, ";;"),
)


# =====================================================================
# (b2) reviewed fixes: closed-list type restriction, empty bodies,
# reserved-prefix family
# =====================================================================

check(
    "closed-list: an unlisted type is never a near-miss even lowercase/authorless"
    " (fixing case/author still wouldn't fire — it's not on the list)",
    rows("# H\n\n<!-- todo(robin): x -->\n", P.MARKDOWN, None, ["NOTE"]) == []
    and rows("# H\n\n<!-- TODO: x -->\n", P.MARKDOWN, None, ["NOTE"]) == [],
    rows("# H\n\n<!-- todo(robin): x -->\n", P.MARKDOWN, None, ["NOTE"])
    + rows("# H\n\n<!-- TODO: x -->\n", P.MARKDOWN, None, ["NOTE"]),
)
check(
    "closed-list: a listed lowercase authorless comment is a REAL marker there,"
    " not a near-miss",
    rows("# H\n\n<!-- note: x -->\n", P.MARKDOWN, None, ["NOTE"]) == [],
    rows("# H\n\n<!-- note: x -->\n", P.MARKDOWN, None, ["NOTE"]),
)
check(
    "empty body: `<!-- TODO: -->` has nothing to fix, so it is never a near-miss",
    rows("# H\n\n<!-- TODO: -->\n", P.MARKDOWN) == [],
    rows("# H\n\n<!-- TODO: -->\n", P.MARKDOWN),
)
check(
    "empty body: `// TODO(robin):` with sign-off on has nothing to fix either",
    rows("= D\n\n// TODO(robin):\n", P.TYPST, ";;") == [],
    rows("= D\n\n// TODO(robin):\n", P.TYPST, ";;"),
)
check(
    "empty body: `// todo(r): ;;` is only the sign-off symbol — even fixing"
    " the case wouldn't make it fire",
    rows("= D\n\n// todo(r): ;;\n", P.TYPST, ";;") == [],
    rows("= D\n\n// todo(r): ;;\n", P.TYPST, ";;"),
)
check(
    "reserved-prefix family: CLAUDE-NOTE / CLAUDE_X are never near-misses either",
    rows("# H\n\n<!-- CLAUDE-NOTE: x -->\n", P.MARKDOWN) == []
    and rows("# H\n\n<!-- CLAUDE_X(id): y -->\n", P.MARKDOWN) == [],
    rows("# H\n\n<!-- CLAUDE-NOTE: x -->\n", P.MARKDOWN)
    + rows("# H\n\n<!-- CLAUDE_X(id): y -->\n", P.MARKDOWN),
)
check("empty body before first sign-off has no fixable near-miss",
      rows("// todo(r): ;; reply ;;\n", P.TYPST, ";;") == [])


# =====================================================================
# (c) key identity: (reason, normalized text, occurrence)
# =====================================================================

DUPES = (
    "# H\n\n"
    "<!-- TODO: same text -->\n"
    "<!-- TODO: same text -->\n"
    "<!-- TODO:   same    text   -->\n"
    "<!-- TODO: other text -->\n"
)
dupe_keys = near_misses(DUPES, P.MARKDOWN)
check(
    "occurrence: three identical no-author near-misses get occurrences 0,1,2",
    sorted(k[2] for k in dupe_keys if k[1] == "same text") == [0, 1, 2],
    sorted(dupe_keys),
)
check(
    "occurrence: normalization folds whitespace, so the spaced-out one is a duplicate",
    ("no-author", "same text", 2) in dupe_keys
    and dupe_keys[("no-author", "same text", 2)][0] == 5,
    sorted(dupe_keys.items()),
)
check(
    "occurrence: a different text restarts at occurrence 0",
    ("no-author", "other text", 0) in dupe_keys,
    sorted(dupe_keys),
)
MIXED = (
    "# H\n\n"
    "<!-- TODO: no author -->\n"
    "<!-- todo(robin): lowercase -->\n"
    "`<!-- TODO(robin): quoted -->`\n"
    "<!-- NOTE(robin): unsigned -->\n"
)
check(
    "every reported reason comes from the documented NEAR_MISS_REASONS vocabulary",
    {r for _, r, _ in rows(MIXED, P.MARKDOWN, ";;")} == set(wm.NEAR_MISS_REASONS),
    rows(MIXED, P.MARKDOWN, ";;"),
)
check(
    "occurrence: counted per (reason, text), not globally",
    near_misses("<!-- TODO: x -->\n<!-- todo(r): x -->\n", P.MARKDOWN).keys()
    == {("no-author", "x", 0), ("lowercase-type", "x", 0)},
    sorted(near_misses("<!-- TODO: x -->\n<!-- todo(r): x -->\n", P.MARKDOWN)),
)
check(
    "payload: 1-based line number and the raw line truncated to 80 chars",
    near_misses("# H\n" + "<!-- TODO: " + "y" * 200 + " -->\n", P.MARKDOWN)[
        ("no-author", "y" * 200, 0)
    ][0]
    == 2
    and len(
        near_misses("# H\n" + "<!-- TODO: " + "y" * 200 + " -->\n", P.MARKDOWN)[
            ("no-author", "y" * 200, 0)
        ][1]
    )
    == wm.NEAR_MISS_LINE_WIDTH,
    near_misses("# H\n" + "<!-- TODO: " + "y" * 200 + " -->\n", P.MARKDOWN),
)


# =====================================================================
# (d) coarse timing bound on an adversarial file
# =====================================================================

adversarial = []
for i in range(5000):
    adversarial.append(
        f"Line {i} has `code span {i}` and a (parenthetical) plus "
        f"<!-- note (x{i}) about {i} --> and a stray <!-- opener"
    )
adversarial_text = "\n".join(adversarial) + "\n"
t0 = time.perf_counter()
big = near_misses(adversarial_text, P.MARKDOWN)
elapsed = time.perf_counter() - t0
check(
    f"timing: 5k adversarial lines scanned in {elapsed:.2f}s (< 1s)",
    isolated.within(elapsed, 1),
    f"{elapsed:.2f}s, {len(big)} near-misses",
)
check(
    "timing: the adversarial file really does produce 5000 candidates (not vacuous)",
    len(big) == 5000,
    len(big),
)
t0 = time.perf_counter()
big_typ = near_misses(adversarial_text.replace("<!--", "//"), P.TYPST, ";;")
elapsed_typ = time.perf_counter() - t0
check(
    f"timing: the same file through the typst profile in {elapsed_typ:.2f}s (< 1s)",
    elapsed_typ < 1.0,
    f"{elapsed_typ:.2f}s, {len(big_typ)} near-misses",
)

# --- coarse full-path timing: extract_markers + extract_near_misses together,
# on a file shaped like a real document (headings, real markers, prose) ---
fullpath_lines = []
for i in range(5000):
    if i % 50 == 0:
        fullpath_lines.append(f"## Section {i // 50}")
    elif i % 25 == 12:
        fullpath_lines.append(f"<!-- TODO(robin): item {i} -->")
    else:
        fullpath_lines.append(f"Prose line {i} with nothing special.")
fullpath_text = "\n".join(fullpath_lines) + "\n"
with tempfile.TemporaryDirectory(prefix="coedit-nearmiss-fullpath-") as _fp_tmp:
    fp_file = Path(_fp_tmp) / "fullpath.md"
    fp_file.write_text(fullpath_text, encoding="utf-8")
    fp_pattern = P.MARKDOWN.build_pattern(None)
    fp_relaxed = P.MARKDOWN.build_pattern(None, relaxed=True)
    t0 = time.perf_counter()
    fp_markers, _ = wm.extract_markers(fp_file, fp_pattern, None, 2, P.MARKDOWN)
    fp_near = wm.extract_near_misses(fp_file, fp_pattern, fp_relaxed, None, P.MARKDOWN)
    fp_elapsed = time.perf_counter() - t0
    check(
        f"timing: full-path (extract_markers + extract_near_misses) on a 5k-line "
        f"file with ~200 markers and ~100 headings in {fp_elapsed:.2f}s (< 2s)",
        isolated.within(fp_elapsed, 2),
        f"{fp_elapsed:.2f}s, {len(fp_markers)} markers, {len(fp_near)} near-misses",
    )
    check(
        "timing: full-path file really does have 200 real markers (not vacuous)",
        len(fp_markers) == 200,
        len(fp_markers),
    )


# =====================================================================
# (e) end-to-end: stderr only, startup listing, debounce window, forgetting
# =====================================================================


class Watcher:
    def __init__(self, file, extra=None):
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
            "2",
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
    return [line for _, line in w.stdout_lines]


def err(w):
    return [line for _, line in w.stderr_lines]


with tempfile.TemporaryDirectory(prefix="coedit-nearmiss-e2e-") as _tmp:
    TMP = Path(_tmp)
    try:
        # --- (a) startup: pre-existing no-author IS reported, quoted is NOT ---
        f1 = TMP / "s1.typ"
        f1.write_text(
            "= Doc\n\n== Section\n\n"
            "// TODO: nobody signed this ;;\n"
            "`// TODO(robin): quoted at startup ;;`\n",
            encoding="utf-8",
        )
        w1 = Watcher(f1)
        ts, line = w1.wait_for(
            w1.stderr_lines, lambda ln: "near-miss" in ln and "no-author" in ln, 6.0
        )
        check(
            "e2e s1: a pre-existing no-author near-miss is reported at startup",
            line is not None and "L5" in line and "nobody signed this" in line,
            line,
        )
        time.sleep(2.0)  # well past the 1s debounce window
        check(
            "e2e s1: a pre-existing QUOTED near-miss is never reported at startup",
            not [ln for ln in err(w1) if "near-miss" in ln and "quoted" in ln],
            [ln for ln in err(w1) if "near-miss" in ln],
        )
        check(
            "e2e s1: the startup near-miss is reported exactly once",
            len([ln for ln in err(w1) if "near-miss" in ln]) == 1,
            [ln for ln in err(w1) if "near-miss" in ln],
        )
        check(
            "e2e s1: no near-miss text ever reaches stdout",
            not [ln for ln in out(w1) if "near-miss" in ln],
            out(w1),
        )
        w1.stop()

        # --- (b) added after startup: reported only after the debounce window ---
        f2 = TMP / "s2.typ"
        f2.write_text("= Doc\n\n== Section\n\nProse.\n", encoding="utf-8")
        w2 = Watcher(f2)
        w2.wait_for(w2.stdout_lines, lambda ln: ln.startswith("# initial markers"), 6.0)
        t_write = time.time()
        f2.write_text(
            "= Doc\n\n== Section\n\nProse.\n// NOTE(robin): still dictating\n",
            encoding="utf-8",
        )
        ts_nm, line_nm = w2.wait_for(
            w2.stderr_lines, lambda ln: "near-miss" in ln and "no-signoff" in ln, 6.0
        )
        check(
            "e2e s2: a no-signoff marker added after startup is reported on stderr",
            line_nm is not None and "L6" in line_nm and "still dictating" in line_nm,
            line_nm,
        )
        check(
            "e2e s2: ...and not before the debounce window has elapsed",
            ts_nm is not None and ts_nm - t_write >= 0.95,
            f"{(ts_nm - t_write) if ts_nm else None}",
        )
        # complete it: the marker fires, and the near-miss key is forgotten
        f2.write_text(
            "= Doc\n\n== Section\n\nProse.\n// NOTE(robin): still dictating ;;\n",
            encoding="utf-8",
        )
        _, added = w2.wait_for(
            w2.stdout_lines, lambda ln: ln.startswith("+ ") and "dictating" in ln, 8.0
        )
        check(
            "e2e s2: completing the marker with ';;' yields a '+' event on stdout",
            added is not None and "[NOTE]" in added,
            added,
        )
        before = len([ln for ln in err(w2) if "near-miss" in ln])
        # the key was forgotten while absent, so removing ';;' reports it again
        f2.write_text(
            "= Doc\n\n== Section\n\nProse.\n// NOTE(robin): still dictating\n",
            encoding="utf-8",
        )
        deadline = time.time() + 8.0
        while (
            time.time() < deadline
            and len([ln for ln in err(w2) if "near-miss" in ln]) <= before
        ):
            time.sleep(0.05)
        check(
            "e2e s2: the key is forgotten on absence — it re-reports when it returns",
            len([ln for ln in err(w2) if "near-miss" in ln]) == before + 1,
            [ln for ln in err(w2) if "near-miss" in ln],
        )
        check(
            "e2e s2: no near-miss text ever reaches stdout",
            not [ln for ln in out(w2) if "near-miss" in ln],
            out(w2),
        )
        w2.stop()

        # --- (c) markdown, PAUSE-held: diagnostics keep flowing ---
        f3 = TMP / "s3.md"
        f3.write_text("# Doc\n\n<!-- PAUSE(robin): hold -->\n", encoding="utf-8")
        w3 = Watcher(f3)
        w3.wait_for(w3.stdout_lines, lambda ln: ln.startswith("# initial markers"), 6.0)
        f3.write_text(
            "# Doc\n\n<!-- PAUSE(robin): hold -->\n<!-- TODO: no author -->\n",
            encoding="utf-8",
        )
        _, held_nm = w3.wait_for(
            w3.stderr_lines, lambda ln: "near-miss" in ln and "no-author" in ln, 8.0
        )
        check(
            "e2e s3: near-misses are reported while the watcher is PAUSE-held",
            held_nm is not None and "L4" in held_nm,
            held_nm,
        )
        check(
            "e2e s3: no near-miss text ever reaches stdout",
            not [ln for ln in out(w3) if "near-miss" in ln],
            out(w3),
        )
        w3.stop()

        # --- (d) a `quoted` near-miss introduced AFTER startup: unlike a
        # pre-existing one, it IS reported, once stable for the debounce
        # window ---
        f4 = TMP / "s4.md"
        f4.write_text("# Doc\n\nProse.\n", encoding="utf-8")
        w4 = Watcher(f4)
        w4.wait_for(w4.stdout_lines, lambda ln: ln.startswith("# initial markers"), 6.0)
        t_write4 = time.time()
        f4.write_text(
            "# Doc\n\nProse.\n`<!-- TODO(robin): quoted after startup -->`\n",
            encoding="utf-8",
        )
        ts_q, line_q = w4.wait_for(
            w4.stderr_lines, lambda ln: "near-miss" in ln and "quoted" in ln, 6.0
        )
        check(
            "e2e s4: a `quoted` near-miss introduced after startup is reported "
            "on stderr",
            line_q is not None and "L4" in line_q and "quoted after startup" in line_q,
            line_q,
        )
        check(
            "e2e s4: ...and not before the debounce window has elapsed",
            ts_q is not None and ts_q - t_write4 >= 0.95,
            f"{(ts_q - t_write4) if ts_q else None}",
        )
        check(
            "e2e s4: no near-miss text ever reaches stdout",
            not [ln for ln in out(w4) if "near-miss" in ln],
            out(w4),
        )
        w4.stop()
    finally:
        for w in WATCHERS:
            w.stop()

check("critic missing signoff diagnosed", rows('{>>yes<<}', P.MARKDOWN, ';;') == [(1, 'no-signoff', 'yes')])
check("assistant embedded HTML has no diagnostics", rows('{author="Claude">><!-- TODO: example --><<}', P.MARKDOWN) == [])
check("quoted critic diagnosed", rows('`{>>yes<<}`', P.MARKDOWN) == [(1, 'quoted', 'yes')])


print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("all near-miss checks passed")
