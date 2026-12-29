#!/usr/bin/env python3
"""Tests: the profile seam (dispatch, tri-state sign-off, markdown
equivalence) and the typst profile (contract fixtures, scanner invariants).

Self-contained: same importlib pattern and plain-assert style as
test_invariants.py / test_grace_ack.py. No pytest dependency.

Subprocess watchers are used only for the CLI-observable bits (banner fields,
sign-off resolution); every watched file lives in a fresh TemporaryDirectory,
never in the vault and never in this checked-in directory.
"""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import hashlib
import importlib.util
import re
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

# watch_markers put its own scripts/ dir on sys.path and imported profiles;
# this picks up that same module object (not a second copy), so identity
# comparisons against wm.MARKDOWN hold.
import profiles as P

TESTS_DIR = Path(__file__).resolve().parent
CONTRACT_DIR = TESTS_DIR / "fixtures" / "contract"
FIXTURES_DIR = TESTS_DIR / "fixtures"

SAMPLE_MD = CONTRACT_DIR / "sample.md"
SAMPLE_TYP = CONTRACT_DIR / "sample.typ"
SAMPLE_TEX = CONTRACT_DIR / "sample.tex"

FAILURES = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def old_id(mtype, text, occ=0):
    return hashlib.sha1(f"{mtype}:{text}:{occ}".encode()).hexdigest()[:8]


# =====================================================================
# (a) dispatch
# =====================================================================

dispatch_cases = [
    ("note.md", None, "markdown"),
    ("note.markdown", None, "markdown"),
    ("NOTE.MD", None, "markdown"),
    ("paper.typ", None, "typst"),
    ("PAPER.TYP", None, "typst"),
    # `.tex` is claimed by the latex profile (its own suite,
    # tests/test_latex.py, owns the behavior; this is the dispatch check)
    ("paper.tex", None, "latex"),
    ("paper.TeX", None, "latex"),
    # unknown extensions still fall back to markdown
    ("notes.rst", None, "markdown"),
    ("extensionless", None, "markdown"),
    # explicit override beats the extension in both directions
    ("note.md", "typst", "typst"),
    ("paper.typ", "markdown", "markdown"),
    ("paper.tex", "typst", "typst"),
]
for filename, override, expected in dispatch_cases:
    got = P.get_profile(Path("/tmp") / filename, override)
    check(
        f"dispatch: {filename} (override={override!r}) -> {expected}",
        got.name == expected,
        f"got {got.name}",
    )

check(
    "dispatch: markdown is the module-level default profile object",
    wm.MARKDOWN is P.MARKDOWN and P.get_profile(Path("x.md")) is P.MARKDOWN,
)
check(
    "dispatch: PROFILES registry keys are exactly the CLI --profile choices",
    sorted(P.PROFILES) == ["latex", "markdown", "typst"],
    f"{sorted(P.PROFILES)}",
)
for name, prof in P.PROFILES.items():
    check(f"dispatch: PROFILES['{name}'].name matches its key", prof.name == name)
    check(
        f"profile '{name}': extensions are lowercased and dotted",
        all(e.startswith(".") and e == e.lower() for e in prof.extensions),
        f"{prof.extensions}",
    )
    for descriptor in ("marker_example", "pause_line", "comment_desc"):
        check(
            f"profile '{name}': {descriptor} is a non-empty string",
            isinstance(getattr(prof, descriptor), str) and getattr(prof, descriptor),
        )

# Explicit field/method-set check: the seam's PUBLIC surface is fixed by the
# adjudicated plan — `answer_comment`, `protocol_hints` and footnote anything
# are OUT. The behavioral entry points are the three methods
# (build_pattern/collect_headings/strip_excluded_regions), not the plain
# functions they delegate to, so those delegates are private storage fields
# (leading underscore) and are asserted separately below.
import dataclasses

_expected_public_fields = {
    "name",
    "extensions",
    "cursor_probe",
    "default_signoff",
    "marker_example",
    "pause_line",
    "comment_desc",
    "comment_syntaxes",
    "exclusion_rules",
}
_expected_public_methods = {
    "build_pattern",
    "candidates",
    "answer_follows",
    "collect_headings",
    "strip_excluded_regions",
    # the marker view + its post-filter (two-view extraction)
    "blank_quoted_spans",
    "accept_match",
}
_expected_private_fields = {
    "_pattern_builder",
    "_heading_collector",
    "_region_scanner",
    "_quoted_span_blanker",
    "_match_filter",
}

_all_fields = {f.name for f in dataclasses.fields(P.Profile)}
_actual_public_fields = {f for f in _all_fields if not f.startswith("_")}
_actual_private_fields = {f for f in _all_fields if f.startswith("_")}

check(
    "profile interface: PUBLIC field set is exactly the adjudicated one",
    _actual_public_fields == _expected_public_fields,
    f"missing={_expected_public_fields - _actual_public_fields} "
    f"extra={_actual_public_fields - _expected_public_fields}",
)
check(
    "profile interface: the three behavioral entry points are methods, not fields",
    _expected_public_methods <= set(dir(P.Profile)),
    f"{_expected_public_methods - set(dir(P.Profile))}",
)
check(
    "profile interface: PRIVATE storage fields are exactly the three "
    "underscore-prefixed delegates",
    _actual_private_fields == _expected_private_fields,
    f"missing={_expected_private_fields - _actual_private_fields} "
    f"extra={_actual_private_fields - _expected_private_fields}",
)
check(
    "profile interface: no answer_comment / protocol_hints / footnote fields",
    not (_all_fields & {"answer_comment", "protocol_hints", "footnotes"}),
)

check("profile: markdown cursor_probe is True", P.MARKDOWN.cursor_probe is True)
check("profile: typst cursor_probe is False", P.TYPST.cursor_probe is False)
check("profile: markdown default_signoff is False", P.MARKDOWN.default_signoff is False)
check("profile: typst default_signoff is True", P.TYPST.default_signoff is True)


# =====================================================================
# (b) cursor-guard gating: profile gate AND extension escape hatch
# =====================================================================

_orig_which = wm.shutil.which
wm.shutil.which = lambda name: (
    "/usr/local/bin/obsidian" if name == wm.OBSIDIAN else _orig_which(name)
)
_orig_sandboxed = wm.write_guard.sandboxed
wm.write_guard.sandboxed = lambda: False  # these checks are about profiles, not the sandbox
try:
    vault_typ = isolated.VAULT / "guard-probe.typ"
    guard_rel, reason = wm.resolve_cursor_guard_availability(vault_typ, "auto", P.TYPST)
    check(
        "guard: .typ + typst profile -> unavailable, profile-named reason",
        guard_rel is None and reason == "cursor guard unavailable for typst profile",
        f"{guard_rel!r} {reason!r}",
    )

    # A .tex dispatches to the latex profile, so the PROFILE gate
    # covers the default path. The extension escape hatch is what still refuses
    # the probe when the markdown profile (cursor_probe=True) is FORCED onto a
    # .tex with `--profile markdown` — that is the case it exists for now.
    vault_tex = isolated.VAULT / "guard-probe.tex"
    check(
        "guard: .tex dispatches to the latex profile",
        P.get_profile(vault_tex) is P.LATEX,
    )
    guard_rel, reason = wm.resolve_cursor_guard_availability(
        vault_tex, "auto", P.MARKDOWN
    )
    check(
        "guard: .tex FORCED to markdown profile -> STILL unavailable (extension hatch)",
        guard_rel is None and reason == "cursor guard unavailable for .tex files",
        f"{guard_rel!r} {reason!r}",
    )

    # A .md forced onto the typst profile is gated by the profile, not the
    # extension — and the reason says so.
    vault_md = isolated.VAULT / "guard-probe.md"
    guard_rel, reason = wm.resolve_cursor_guard_availability(vault_md, "auto", P.TYPST)
    check(
        "guard: .md forced to typst profile -> unavailable, profile-named reason",
        guard_rel is None and reason == "cursor guard unavailable for typst profile",
        f"{guard_rel!r} {reason!r}",
    )

    # markdown path is untouched
    guard_rel, reason = wm.resolve_cursor_guard_availability(
        vault_md, "auto", P.MARKDOWN
    )
    check(
        "guard: .md + markdown profile -> available, no reason",
        guard_rel == vault_md.resolve().relative_to(wm.VAULT).as_posix()
        and reason is None,
        f"{guard_rel!r} {reason!r}",
    )
finally:
    wm.shutil.which = _orig_which
    wm.write_guard.sandboxed = _orig_sandboxed


# =====================================================================
# (c) markdown equivalence: module-level wrappers == profile methods
# =====================================================================

equiv_inputs = {
    "contract/sample.md": SAMPLE_MD.read_text(encoding="utf-8"),
    "fixtures/regions-compose.md": (FIXTURES_DIR / "regions-compose.md").read_text(
        encoding="utf-8"
    ),
    "fixtures/headings.md": (FIXTURES_DIR / "headings.md").read_text(encoding="utf-8"),
    "fixtures/edgecases.md": (FIXTURES_DIR / "edgecases.md").read_text(
        encoding="utf-8"
    ),
    "fixtures/duplicates.md": (FIXTURES_DIR / "duplicates.md").read_text(
        encoding="utf-8"
    ),
}

for label, raw in equiv_inputs.items():
    w_cleaned = wm.strip_excluded_regions(raw)
    p_cleaned = P.MARKDOWN.strip_excluded_regions(raw)
    check(
        f"md equivalence: strip_excluded_regions wrapper == profile — {label}",
        w_cleaned == p_cleaned,
    )
    # The wrapper must still accept a LIST of lines (capture_static.py and the
    # pre-profile call sites pass one) and agree with the text-taking method.
    from_list = wm.collect_headings(w_cleaned.split("\n"))
    from_text = wm.collect_headings(w_cleaned)
    from_profile = P.MARKDOWN.collect_headings(w_cleaned)
    check(
        f"md equivalence: collect_headings(list) == collect_headings(text) "
        f"== profile method — {label}",
        from_list == from_text == from_profile,
        f"{from_list} / {from_text} / {from_profile}",
    )

check(
    "md equivalence: build_pattern wrapper compiles the profile's pattern (permissive)",
    wm.build_pattern(None).pattern == P.MARKDOWN.build_pattern(None).pattern
    and wm.build_pattern(None).flags == P.MARKDOWN.build_pattern(None).flags,
)
check(
    "md equivalence: build_pattern wrapper compiles the profile's pattern "
    "(closed list)",
    wm.build_pattern(["TODO", "PAUSE"]).pattern
    == P.MARKDOWN.build_pattern(["TODO", "PAUSE"]).pattern,
)
check(
    "md equivalence: EXCLUSION_RULES re-export IS the markdown profile's table",
    wm.EXCLUSION_RULES is P.MARKDOWN.exclusion_rules,
)
check(
    "md equivalence: MARKER_OPEN/MARKER_CLOSE still exported from watch_markers",
    (wm.MARKER_OPEN, wm.MARKER_CLOSE) == ("<!--", "-->"),
)

# extract_markers with no profile argument must equal extract_markers with the
# markdown profile passed explicitly.
_md_pat = wm.build_pattern(None)
_default = wm.extract_markers(SAMPLE_MD, _md_pat, None, 2)
_explicit = wm.extract_markers(SAMPLE_MD, _md_pat, None, 2, P.MARKDOWN)
check(
    "md equivalence: extract_markers default profile == explicit markdown",
    _default == _explicit,
)


# =====================================================================
# (d) contract fixture: sample.md (expectations.md)
# =====================================================================

md_markers, md_locs = wm.extract_markers(SAMPLE_MD, _md_pat, None, 0, P.MARKDOWN)
md_rows = sorted(
    (md_locs[mid][0], mtype, mtext) for mid, (mtype, mtext) in md_markers.items()
)
check(
    "contract md: the three expected markers, at the expected lines — the one "
    "inside the fence now FIRES (fences are not quoting)",
    md_rows
    == [
        (7, "TODO", "first contract marker"),
        (12, "TODO", "fenced, matches"),
        (17, "QUESTION", "second contract marker?"),
    ],
    f"{md_rows}",
)
md_cleaned = P.MARKDOWN.strip_excluded_regions(SAMPLE_MD.read_text(encoding="utf-8"))
check(
    "contract md: headings, with the single H1 title dropped",
    P.MARKDOWN.collect_headings(md_cleaned)
    == [(4, 2, "Section One"), (14, 3, "Nested Two")],
    f"{P.MARKDOWN.collect_headings(md_cleaned)}",
)
md_chains = {md_locs[mid][0]: md_locs[mid][1] for mid in md_markers}
check(
    "contract md: heading chains",
    md_chains
    == {
        7: "Section One",
        12: "Section One",
        17: "Section One > Nested Two",
    },
    f"{md_chains}",
)


# =====================================================================
# (e) contract fixture: sample.typ (expectations.md)
# =====================================================================

typ_raw = SAMPLE_TYP.read_text(encoding="utf-8")
typ_cleaned = P.TYPST.strip_excluded_regions(typ_raw)
typ_pat = P.TYPST.build_pattern(None)
typ_markers, typ_locs = wm.extract_markers(SAMPLE_TYP, typ_pat, ";;", 0, P.TYPST)
typ_rows = sorted(
    (typ_locs[mid][0], mtype, mtext) for mid, (mtype, mtext) in typ_markers.items()
)
check(
    "contract typ: markers fire everywhere except the single-line raw span",
    typ_rows
    == [
        (7, "TODO", "first typst marker"),
        (9, "TODO", "nope"),
        (12, "TODO", "inside block comment"),
        (18, "TODO", "three backtick block"),
        (22, "TODO", "four backtick block"),
        (28, "TODO", "multiline raw"),
        (31, "NOTE", "trailing"),
        (35, "QUESTION", "second typst marker?"),
    ],
    f"{typ_rows}",
)

# Markers that FIRE now — every one of them used to be excluded by a region
# rule, by the standalone-line anchor, or (line 9) by the old end-of-body
# sign-off rule.
for line_no, why in [
    (
        9,
        "string literal — sign-off now TERMINATES the body at its last "
        "occurrence instead of requiring the text to end with it, so the "
        'trailing `"` no longer breaks it',
    ),
    (12, "inside a /* */ block comment"),
    (18, "inside a 3-backtick raw block (multi-line raw is not quoting)"),
    (22, "inside a 4-backtick raw block"),
    (28, "inside a multiline single-backtick raw"),
    (31, "trailing comment on a heading line"),
]:
    check(
        f"contract typ: line {line_no} FIRES — {why}",
        line_no in {row[0] for row in typ_rows},
        f"{typ_rows}",
    )

# The one that still does not fire, and why.
for line_no, why in [
    (15, "inside a single-line inline raw span — the ONE typst exclusion"),
]:
    check(
        f"contract typ: line {line_no} does not fire — {why}",
        line_no not in {row[0] for row in typ_rows},
        f"{typ_rows}",
    )
check(
    "contract typ: line 15's raw span is filled in the MARKER view "
    "(that is why it does not fire)",
    "TODO(robin)" not in P.TYPST.blank_quoted_spans(typ_raw).split("\n")[14],
    repr(P.TYPST.blank_quoted_spans(typ_raw).split("\n")[14]),
)
check(
    "contract typ: line 9's string-literal marker is NOT quoted — it matches "
    "the pattern and FIRES, with sign-off cutting its text at the last `;;` "
    "(dropping the string literal's closing `\"`)",
    bool(typ_pat.search(P.TYPST.blank_quoted_spans(typ_raw).split("\n")[8])),
    repr(P.TYPST.blank_quoted_spans(typ_raw).split("\n")[8]),
)
check(
    "contract typ: line 9's fired text is 'nope' (the `\" ` after `;;` is cut)",
    typ_markers[next(mid for mid, (_, text) in typ_markers.items() if text == "nope")]
    == ("TODO", "nope"),
    f"{typ_markers}",
)

check(
    "contract typ: the 3-backtick run inside the 4-backtick block does not "
    "close it (line 24 stays blanked)",
    typ_cleaned.split("\n")[23].strip() == "",
    repr(typ_cleaned.split("\n")[23]),
)
check(
    "contract typ: headings, label stripped, trailing comment stripped, "
    "single top-level dropped",
    P.TYPST.collect_headings(typ_cleaned) == [(4, 2, "Sub"), (30, 2, "Other")],
    f"{P.TYPST.collect_headings(typ_cleaned)}",
)
check(
    "contract typ: '=nospace' is not a heading (typst needs the space)",
    all(title != "nospace" for _, _, title in P.TYPST.collect_headings(typ_cleaned)),
)
typ_chains = {typ_locs[mid][0]: typ_locs[mid][1] for mid in typ_markers}
check(
    "contract typ: heading chains",
    typ_chains
    == {
        7: "Sub",
        9: "Sub",
        12: "Sub",
        18: "Sub",
        22: "Sub",
        28: "Sub",
        31: "Other",
        35: "Other",
    },
    f"{typ_chains}",
)
check(
    "contract typ: exclusion cleaning preserves length",
    len(typ_cleaned) == len(typ_raw),
)
check(
    "contract typ: exclusion cleaning preserves newline positions",
    [i for i, c in enumerate(typ_raw) if c == "\n"]
    == [i for i, c in enumerate(typ_cleaned) if c == "\n"],
)
check(
    "contract typ: line comments SURVIVE exclusion cleaning (markers live in them)",
    "// TODO(robin): first typst marker ;;" in typ_cleaned,
)


# =====================================================================
# (f) contract fixture: sample.tex — dispatch only; the fixture's marker and
#     heading expectations are asserted by tests/test_latex.py
# =====================================================================

check("contract tex: fixture exists", SAMPLE_TEX.exists(), str(SAMPLE_TEX))
check(
    "contract tex: exactly one profile claims the .tex extension",
    [prof.name for prof in P.PROFILES.values() if ".tex" in prof.extensions]
    == ["latex"],
)
check(
    "contract tex: dispatch routes the fixture to the latex profile",
    P.get_profile(SAMPLE_TEX) is P.LATEX,
)


# =====================================================================
# (g) typst pattern semantics
# =====================================================================

typst_pattern_cases = [
    ("// TODO(robin): plain ;;\n", True, "standalone marker"),
    ("    // TODO(robin): indented ;;\n", True, "indented standalone marker"),
    ("\t// TODO(robin): tabbed ;;\n", True, "tab-indented standalone marker"),
    # The standalone-line anchor is GONE: markers fire wherever the syntax is.
    ('#let x = "// TODO(robin): nope ;;"\n', True, "inside a string literal"),
    ("= Heading // NOTE(robin): trailing ;;\n", True, "trailing comment"),
    # `///` is typst's doc-comment convention; the marker starts at the SECOND
    # slash of the run, so a doc comment carries a marker just fine.
    ("/// TODO(robin): triple slash ;;\n", True, "/// doc comment"),
    ("// TODO: no author ;;\n", False, "no author parenthetical"),
    ("// todo(robin): lowercase ;;\n", False, "lowercase prefix"),
    ("// just a normal comment\n", False, "plain comment"),
    # `(?<!:)`: a URL's `//` is not a comment start, which is also typst's rule.
    ('#link("https://TODO(robin): x ;;")\n', False, "// preceded by ':' (URL)"),
    ("x `// TODO(robin): quoted ;;` y\n", False, "single-line raw span"),
]
for raw, should_match, why in typst_pattern_cases:
    got = bool(typ_pat.search(P.TYPST.blank_quoted_spans(raw)))
    check(
        f"typst pattern: {'matches' if should_match else 'rejects'} — {why}",
        got == should_match,
        repr(raw),
    )

two_markers = "// TODO(robin): one ;;\n// NOTE(robin): two ;;\n"
found = [(m.group("type"), m.group("text")) for m in typ_pat.finditer(two_markers)]
check(
    "typst pattern: consecutive markers match in document order, non-overlapping",
    found == [("TODO", "one ;;"), ("NOTE", "two ;;")],
    f"{found}",
)
check(
    "typst pattern: text group cannot cross a newline",
    all("\n" not in t for _, t in found),
)

typ_closed = P.TYPST.build_pattern(["TODO", "PAUSE"])
check(
    "typst pattern (closed list): case-insensitive, parenthetical optional",
    bool(typ_closed.search("// todo: lowercase closed-list\n"))
    and bool(typ_closed.search("// TODO(robin): with author\n")),
)
check(
    "typst pattern (closed list): a prefix not on the list is rejected",
    not typ_closed.search("// NOTE(robin): not listed\n"),
)
check(
    "typst pattern (closed list): no longer standalone-anchored either",
    bool(typ_closed.search('x = "// TODO(robin): fires now"\n')),
)
# The closed-list delimiter lookahead drops `.`, so a protocol-relative URL
# cannot be read as a listed prefix. `--prefixes note` always gets PAUSE added
# to it (watch_markers does that), so without this `//pause.example.com` would
# boot the watcher permanently held.
typ_note = P.TYPST.build_pattern(sorted({"note"} | wm.CONTROL_PREFIXES))
check(
    "typst pattern (closed list): '//pause.example.com' is neither content "
    "nor control under --prefixes note",
    not typ_note.search('#let cdn = "//pause.example.com/assets"\n'),
    repr(typ_note.pattern),
)
check(
    "typst pattern (closed list): '//note.example.com' is not a 'note' marker",
    not typ_note.search('#let u = "//note.example.com/x"\n'),
)
check(
    "typst pattern (closed list): a real listed marker still matches",
    bool(typ_note.search("// note(robin): still works\n")),
)


# =====================================================================
# (h) typst scanner invariants on adversarial inputs
# =====================================================================

scanner_inputs = {
    "empty": "",
    "no constructs": "just prose\nsecond line\n",
    "unterminated block comment": "/* nope\nstill inside\n",
    "unterminated 3-backtick raw": "```\nabc\ndef\n",
    "unterminated single-backtick raw": "`abc\ndef\n",
    "nested block comments": "/* a /* b */ c */\n= After\n",
    "empty raw (two backticks)": "x ``y`` z\n",
    "4-backtick wrapping a 3-run": "````\na\n```\nb\n````\n",
    "CRLF marker": "= H\r\n// TODO(robin): crlf ;;\r\n",
    "CRLF block comment": "/* a\r\nb */\r\n= H\r\n",
    "backtick inside a line comment": "// see ``` detail\n= After\n",
    "block-comment opener inside a line comment": "// /* not a block\n= After\n",
    "url is not a comment": "= see http://x.com/y\n",
    "lone backtick at EOF": "prose `\n",
    "contract fixture": typ_raw,
}
for label, raw in scanner_inputs.items():
    for blank_comments in (False, True):
        out = P._typst_scan(raw, blank_comments)
        tag = "blank-comments" if blank_comments else "keep-comments"
        check(
            f"typst scanner ({tag}) preserves length — {label}",
            len(out) == len(raw),
            f"{len(raw)} -> {len(out)}",
        )
        check(
            f"typst scanner ({tag}) preserves newline positions — {label}",
            [i for i, c in enumerate(raw) if c == "\n"]
            == [i for i, c in enumerate(out) if c == "\n"],
        )
    cleaned = P.TYPST.strip_excluded_regions(raw)
    check(
        f"typst strip_excluded_regions preserves length — {label}",
        len(cleaned) == len(raw.removeprefix("﻿")),
    )

# Behavioral scanner checks
check(
    "typst scanner: an unterminated block comment blanks to EOF",
    P.TYPST.strip_excluded_regions("/* nope\n// TODO(robin): swallowed ;;\n").strip()
    == "",
)
check(
    "typst scanner: an unterminated raw block blanks to EOF",
    P.TYPST.strip_excluded_regions("```\n// TODO(robin): swallowed ;;\n").strip() == "",
)
nested = "/* outer\n/* inner */\n// TODO(robin): nested comment ;;\n*/\n"
check(
    "typst scanner: block comments NEST — an inner */ does not reopen the file "
    "(verified against typst 0.15)",
    not typ_pat.search(P.TYPST.strip_excluded_regions(nested)),
    repr(P.TYPST.strip_excluded_regions(nested)),
)

# --- Behavioral assertions for adversarial scanner inputs (expected cleaned
# output / downstream extraction results), not just length/newline
# preservation ---

# (a) `/*` inside a raw block is not a block comment: the raw closes at its
# own backtick delimiter, and text after that close is untouched.
raw_with_slashstar = "`/* x`AFTER\n"
check(
    "typst scanner: '/*' inside a raw block does not open a block comment; "
    "text after the raw's closing backtick survives",
    P.TYPST.strip_excluded_regions(raw_with_slashstar) == "      AFTER\n",
    repr(P.TYPST.strip_excluded_regions(raw_with_slashstar)),
)

# (b) run == 2 is an empty raw region: it consumes exactly the two
# backticks, and a marker line right after it still extracts.
empty_raw_then_marker = "``\n// TODO(robin): after empty raw ;;\n"
empty_raw_cleaned = P.TYPST.strip_excluded_regions(empty_raw_then_marker)
check(
    "typst scanner: run==2 empty raw consumes exactly the two backticks",
    empty_raw_cleaned == "  \n// TODO(robin): after empty raw ;;\n",
    repr(empty_raw_cleaned),
)
check(
    "typst scanner: marker line after an empty raw region still extracts",
    bool(typ_pat.search(empty_raw_cleaned))
    and typ_pat.search(empty_raw_cleaned).group("text").strip() == "after empty raw ;;",
)

# (c) surplus closing backticks: a 3-backtick raw closed by a later 4-run
# consumes exactly 3 of it; the surplus backtick survives and opens a fresh
# (here unterminated) raw region of its own — the exact docstring example.
surplus_input = "```\nalpha\n````\nbeta`"
surplus_cleaned = P.TYPST.strip_excluded_regions(surplus_input)
check(
    "typst scanner: 3-backtick raw closed by a 4-run consumes exactly 3; "
    "the surplus backtick opens a new (unterminated) raw region",
    surplus_cleaned == "   \n     \n    \n     ",
    repr(surplus_cleaned),
)

# (d) a backtick appearing after `//` on a marker line does not open a raw
# region: the line comment is skipped wholesale, so the marker still
# extracts and the following line is not blanked.
backtick_after_comment = "// TODO(robin): a ` backtick ;;\n// NOTE(robin): next ;;\n"
backtick_after_comment_cleaned = P.TYPST.strip_excluded_regions(backtick_after_comment)
check(
    "typst scanner: a backtick after '//' on a marker line does not open a "
    "raw region — nothing is blanked",
    backtick_after_comment_cleaned == backtick_after_comment,
    repr(backtick_after_comment_cleaned),
)
backtick_after_comment_matches = [
    (m.group("type"), m.group("text"))
    for m in typ_pat.finditer(backtick_after_comment_cleaned)
]
check(
    "typst scanner: both the backtick-bearing marker and the following marker extract",
    backtick_after_comment_matches
    == [("TODO", "a ` backtick ;;"), ("NOTE", "next ;;")],
    f"{backtick_after_comment_matches}",
)

# (e) two byte-identical typst markers get distinct, stable, document-order
# occurrence IDs — same derivation as the markdown duplicate-marker test in
# test_invariants.py (sha1(f"{type}:{text}:{occurrence}")[:8]).
with tempfile.TemporaryDirectory(prefix="coedit-profiles-dup-") as _dup_scratch:
    dup_typ = Path(_dup_scratch) / "dup.typ"
    dup_typ.write_text(
        "= Doc\n\n== Sec\n\n"
        "// TODO(robin): dup typst marker ;;\n\n"
        "// TODO(robin): dup typst marker ;;\n",
        encoding="utf-8",
    )
    dup_markers, dup_locs = wm.extract_markers(dup_typ, typ_pat, ";;", 0, P.TYPST)
    dup_id0 = old_id("TODO", "dup typst marker", 0)
    dup_id1 = old_id("TODO", "dup typst marker", 1)
    check(
        "typst duplicates: two byte-identical markers get distinct, stable "
        "occurrence ids in document order",
        list(dup_markers) == [dup_id0, dup_id1],
        f"{list(dup_markers)}",
    )
    check(
        "typst duplicates: occurrence 0 precedes occurrence 1 in the file",
        dup_locs[dup_id0][0] < dup_locs[dup_id1][0],
        f"{dup_locs[dup_id0][0]} vs {dup_locs[dup_id1][0]}",
    )


def typ_headings(raw: str) -> list:
    return P.TYPST.collect_headings(P.TYPST.strip_excluded_regions(raw))


# Two top-level headings on purpose: the single-top-level title-drop heuristic
# would otherwise eat the one heading these checks are looking for.
_after_two = "= After\n= Two\n"
check(
    "typst scanner: the outer block comment DOES close on its own */",
    typ_headings(nested + _after_two) == [(4, 1, "After"), (5, 1, "Two")],
    f"{typ_headings(nested + _after_two)}",
)
check(
    "typst scanner: a backtick inside a line comment cannot open a raw region",
    typ_headings("// see ``` detail\n" + _after_two)
    == [(1, 1, "After"), (2, 1, "Two")],
    str(typ_headings('// see ``` detail\\n' + _after_two)),
)
check(
    "typst headings: a URL's // is not a line comment",
    typ_headings("= see http://x.com/y\n= Two\n")
    == [(0, 1, "see http://x.com/y"), (1, 1, "Two")],
    str(typ_headings('= see http://x.com/y\\n= Two\\n')),
)
check(
    "typst headings: a bare // IS stripped from a title",
    typ_headings("= a // b\n= Two\n") == [(0, 1, "a"), (1, 1, "Two")],
    str(typ_headings('= a // b\\n= Two\\n')),
)
check(
    "typst headings: the single-top-level title is dropped, like markdown's H1",
    typ_headings("= Only Title\n\n== Sec\n") == [(2, 2, "Sec")],
    str(typ_headings('= Only Title\\n\\n== Sec\\n')),
)

with tempfile.TemporaryDirectory(prefix="coedit-profiles-") as _scratch:
    crlf = Path(_scratch) / "crlf.typ"
    crlf.write_bytes(b"= Doc\r\n\r\n== Sec\r\n\r\n// TODO(robin): crlf marker ;;\r\n")
    m, loc = wm.extract_markers(crlf, typ_pat, ";;", 0, P.TYPST)
    check(
        "typst CRLF: marker extracted with sign-off and \\r stripped",
        [v for v in m.values()] == [("TODO", "crlf marker")],
        f"{m}",
    )
    check(
        "typst CRLF: line number and heading chain survive CRLF",
        [(v[0], v[1]) for v in loc.values()] == [(5, "Sec")],
        f"{loc}",
    )


# =====================================================================
# (h2) the MARKER view: quoted-span scanners, opaque filler, verbatim marker
#      text, and the control-prefix author requirement
# =====================================================================


def extract(filename: str, body: str, profile, signoff=None, prefixes=None) -> list:
    """(line, type, text) rows a watcher would emit for `body`, in line order."""
    with tempfile.TemporaryDirectory(prefix="coedit-markerview-") as d:
        f = Path(d) / filename
        f.write_text(body, encoding="utf-8")
        pat = profile.build_pattern(prefixes)
        m, loc = wm.extract_markers(f, pat, signoff, 0, profile)
        return sorted((loc[mid][0], t, x) for mid, (t, x) in m.items())


check(
    "marker view: the filler is opaque — not whitespace, not a newline",
    P.QUOTED_SPAN_FILLER not in " \t\r\n" and not P.QUOTED_SPAN_FILLER.isspace(),
    repr(P.QUOTED_SPAN_FILLER),
)

marker_view_shape_inputs = {
    "empty": "",
    "no quoting": "just prose\nsecond line\n",
    "BOM": "﻿# H\n<!-- TODO(robin): x -->\n",
    "unmatched opener": "prose ``x and nothing else\n",
    "CRLF span": "a `b` c\r\nd\r\n",
    "contract md": SAMPLE_MD.read_text(encoding="utf-8"),
    "contract typ": typ_raw,
    "contract tex": SAMPLE_TEX.read_text(encoding="utf-8"),
    "regions fixture": (FIXTURES_DIR / "regions-compose.md").read_text(
        encoding="utf-8"
    ),
}
for label, raw in marker_view_shape_inputs.items():
    for prof in (P.MARKDOWN, P.TYPST, P.LATEX):
        view = prof.blank_quoted_spans(raw)
        check(
            f"marker view ({prof.name}) preserves length — {label}",
            len(view) == len(raw),
            f"{len(raw)} -> {len(view)}",
        )
        check(
            f"marker view ({prof.name}) preserves newline positions — {label}",
            [i for i, c in enumerate(raw) if c == "\n"]
            == [i for i, c in enumerate(view) if c == "\n"],
        )
check(
    "marker view: a leading BOM becomes ONE filler char (offsets unchanged), "
    "unlike strip_excluded_regions which removes it",
    P.MARKDOWN.blank_quoted_spans("﻿abc")[0] == P.QUOTED_SPAN_FILLER
    and len(P.MARKDOWN.blank_quoted_spans("﻿abc")) == 4
    and len(P.MARKDOWN.strip_excluded_regions("﻿abc")) == 3,
)

# --- CommonMark code-span run semantics (markdown) -------------------------
F = P.QUOTED_SPAN_FILLER
code_span_cases = [
    ("a `x` b", "a " + F * 3 + " b", "single backtick pair"),
    (
        "``x` <!-- TODO(robin): q -->``",
        F * 30,
        "double delimiter containing a shorter internal run — the WHOLE span",
    ),
    (
        "```a`b``c``` tail",
        F * 12 + " tail",
        "triple delimiter containing 1- and 2-runs",
    ),
    (
        "````a```b```` t",
        F * 13 + " t",
        "quadruple delimiter containing a 3-run",
    ),
    ("x `` y", "x `` y", "empty span: a bare 2-run with no closing 2-run is literal"),
    ("x ```` y", "x ```` y", "unmatched 4-run is literal, not a span"),
    ("a `unclosed b", "a `unclosed b", "unmatched opener is literal"),
    ("`a` and `b`", F * 3 + " and " + F * 3, "two spans on one line"),
    ("`a\nb`", "`a\nb`", "a run that does not close on its own line is literal"),
]
for src, expected, why in code_span_cases:
    got = P.MARKDOWN.blank_quoted_spans(src)
    check(f"md code-span scanner: {why}", got == expected, f"{got!r} != {expected!r}")

# --- verbatim marker text through the opaque filler ------------------------
verbatim_text_cases = [
    ("<!-- TODO(robin): `foo` -->\n", "`foo`", "quoted content is the WHOLE body"),
    ("<!-- TODO(robin): `foo` bar -->\n", "`foo` bar", "quoted content leads"),
    ("<!-- TODO(robin): bar `foo` -->\n", "bar `foo`", "quoted content trails"),
    (
        "<!-- TODO(robin): rename `foo` to `bar` -->\n",
        "rename `foo` to `bar`",
        "two quoted spans inside one marker",
    ),
    (
        "<!-- TODO(robin): compare `x --> y` and stop -->\n",
        "compare `x --> y` and stop",
        "a '-->' inside a quoted span is not the terminator",
    ),
]
for src, expected, why in verbatim_text_cases:
    rows = extract("v.md", src, P.MARKDOWN)
    check(
        f"md marker text is verbatim: {why}",
        rows == [(1, "TODO", expected)],
        f"{rows}",
    )

check(
    "md: a marker wholly inside a code span does not fire",
    extract("q.md", "prose `<!-- TODO(robin): quoted -->` more\n", P.MARKDOWN) == [],
)
check(
    "md: a marker inside a DOUBLE-backtick span containing a stray backtick "
    "does not fire (the pairwise regex this replaced leaked it)",
    extract("q.md", "``x` <!-- TODO(robin): quoted -->``\n", P.MARKDOWN) == [],
)
check(
    "md: markers inside fences, frontmatter and link-ref lines all FIRE",
    extract(
        "f.md",
        "---\nx: <!-- TODO(robin): fm -->\n---\n"
        "```\n<!-- TODO(robin): fence -->\n```\n"
        "[ref]: http://x.com <!-- TODO(robin): linkref -->\n",
        P.MARKDOWN,
    )
    == [(2, "TODO", "fm"), (5, "TODO", "fence"), (7, "TODO", "linkref")],
    f"{extract('f.md', '---', P.MARKDOWN)}",
)
check(
    "md: an **Anchor:** line still does NOT fire (sidecar protocol quoting)",
    extract("a.md", "**Anchor:** <!-- TODO(robin): nope -->\n", P.MARKDOWN) == [],
)
check(
    "md: the **Anchor:** line is filled in the MARKER view too, not just the "
    "heading view",
    "TODO(robin)"
    not in P.MARKDOWN.blank_quoted_spans("**Anchor:** <!-- TODO(robin): nope -->\n"),
)

# --- typst raw-span run semantics ------------------------------------------
typ_span_cases = [
    ("x `// TODO(robin): q ;;` y", True, "single-line 1-run span"),
    ("x ``` // TODO(robin): q ;; ``` y", True, "single-line 3-run span"),
    ("x ```` a ``` // TODO(robin): q ;; ```` y", True, "4-run containing a 3-run"),
    ("x `` y // TODO(robin): fires ;;", False, "empty raw (2-run) does not quote"),
    ("```\n// TODO(robin): fires ;;\n```", False, "multi-line raw is not quoting"),
    ("`a\n// TODO(robin): fires ;;\nb`", False, "multi-line 1-run raw is not quoting"),
]
for src, quoted, why in typ_span_cases:
    got = "TODO(robin)" not in P.TYPST.blank_quoted_spans(src)
    check(
        f"typst raw-span scanner: {'quotes' if quoted else 'does not quote'} — {why}",
        got == quoted,
        repr(P.TYPST.blank_quoted_spans(src)),
    )

# --- control markers need a non-empty author, in EVERY mode ----------------
control_cases = [
    ("<!-- PAUSE: x -->\n", "c.md", P.MARKDOWN, None),
    ("<!-- PAUSE: x -->\n", "c.md", P.MARKDOWN, ["TODO"]),
    ("<!-- PAUSE(): x -->\n", "c.md", P.MARKDOWN, ["TODO"]),
    ("<!-- PAUSE(  ): x -->\n", "c.md", P.MARKDOWN, ["TODO"]),
    ("// PAUSE: x\n", "c.typ", P.TYPST, None),
    ("// PAUSE: x\n", "c.typ", P.TYPST, ["TODO"]),
    ("% PAUSE: x\n", "c.tex", P.LATEX, None),
    ("% PAUSE: x\n", "c.tex", P.LATEX, ["TODO"]),
]
for src, fname, prof, prefixes in control_cases:
    listed = sorted(set(prefixes or []) | wm.CONTROL_PREFIXES) if prefixes else None
    rows = extract(fname, src, prof, None, listed)
    check(
        f"control: {src.strip()!r} with no author is neither control nor content "
        f"({prof.name}, {'closed-list' if prefixes else 'permissive'})",
        rows == [],
        f"{rows}",
    )
for src, fname, prof, prefixes in [
    ("<!-- PAUSE(robin): x -->\n", "c.md", P.MARKDOWN, None),
    ("<!-- PAUSE(robin): x -->\n", "c.md", P.MARKDOWN, ["PAUSE", "TODO"]),
    ("// PAUSE(robin): x\n", "c.typ", P.TYPST, None),
    ("% PAUSE(robin): x\n", "c.tex", P.LATEX, None),
]:
    rows = extract(fname, src, prof, None, prefixes)
    check(
        f"control: {src.strip()!r} WITH an author is still recognized "
        f"({prof.name}, {'closed-list' if prefixes else 'permissive'})",
        rows == [(1, "PAUSE", "x")],
        f"{rows}",
    )
check(
    "control: split_content_and_control still routes an authored PAUSE to control",
    wm.split_content_and_control({"id": ("PAUSE", "x")})[1] == {"id": ("PAUSE", "x")},
)


# =====================================================================
# (h3) sign-off TERMINATES the body at its FIRST occurrence — the text need
#      not END with the symbol any more; everything after the first
#      occurrence (a carrier's own trailing syntax, a stray extra clause) is
#      discarded. `extract_markers` uses `text.find(signoff)`, not
#      `text.endswith(signoff)`.
# =====================================================================

signoff_terminate_cases = [
    (
        "typst: a string literal's trailing carrier syntax (closing `\"`) "
        "no longer breaks sign-off",
        "s1.typ",
        P.TYPST,
        ";;",
        '#let s = "// TODO(robin): x ;;"\n',
        [(1, "TODO", "x")],
    ),
    (
        "typst: a /* */ block comment's trailing carrier syntax (`*/`) "
        "no longer breaks sign-off",
        "s2.typ",
        P.TYPST,
        ";;",
        "/* // TODO(robin): x ;; */\n",
        [(1, "TODO", "x")],
    ),
    (
        "typst: the FIRST occurrence of the symbol terminates the body",
        "s3.typ",
        P.TYPST,
        ";;",
        "// TODO(robin): a ;; b ;;\n",
        [(1, "TODO", "a")],
    ),
    (
        "latex: trailing content after sign-off on the same line is discarded",
        "s4.tex",
        P.LATEX,
        ";;",
        "\\section{X} % TODO(robin): x ;; extra stuff\n",
        [(1, "TODO", "x")],
    ),
    (
        "latex: the FIRST occurrence of the symbol terminates the body",
        "s5.tex",
        P.LATEX,
        ";;",
        "% TODO(robin): a ;; b ;;\n",
        [(1, "TODO", "a")],
    ),
    (
        "latex: fires inside a verbatim environment, trailing content "
        "discarded (verbatim ENVIRONMENTS are not a marker exclusion)",
        "s6.tex",
        P.LATEX,
        ";;",
        "\\begin{verbatim}\n% TODO(robin): x ;; trailing\n\\end{verbatim}\n",
        [(2, "TODO", "x")],
    ),
    (
        "markdown: --require-signoff-style call (signoff passed explicitly) — "
        "trailing content before the comment terminator (-->) is discarded",
        "s7.md",
        P.MARKDOWN,
        ";;",
        "<!-- TODO(robin): x ;; trailing -->\n",
        [(1, "TODO", "x")],
    ),
    (
        "markdown: the FIRST occurrence of the symbol terminates the body",
        "s8.md",
        P.MARKDOWN,
        ";;",
        "<!-- TODO(robin): a ;; b ;; -->\n",
        [(1, "TODO", "a")],
    ),
]
for why, fname, prof, signoff, body, expected in signoff_terminate_cases:
    rows = extract(fname, body, prof, signoff)
    check(f"sign-off terminates body: {why}", rows == expected, f"{rows}")

request = "// TODO(robin): x ;;"
plain = next(wm.iter_markers(request, P.TYPST, signoff=";;"))
replied = next(wm.iter_markers(request + " // CLAUDE(id): reply ;;", P.TYPST, signoff=";;"))
check("same-line reply after sign-off preserves body and ID", plain[:2] == replied[:2]
      and replied[1] == ("TODO", "x"))
check("first sign-off with empty body never fires", not list(wm.iter_markers(
      "// TODO(robin): ;; reply ;;", P.TYPST, signoff=";;")))

check(
    "sign-off: a marker with NO occurrence of the symbol at all is still "
    "invisible (unchanged from before)",
    extract("s9.typ", "// TODO(robin): no signoff here\n", P.TYPST, ";;") == [],
)


# =====================================================================
# (h4) BOM directly before a Markdown `**Anchor:**` line (first line of the
#      file) must still be recognized as the sidecar-quoted anchor line, not
#      leak as a live marker. `\s` does not match U+FEFF, so `_MD_ANCHOR_LINE_RE`
#      needs an explicit optional BOM.
# =====================================================================

check(
    "BOM + Anchor line: no content markers, no control markers surface",
    extract(
        "bom_anchor.md",
        "﻿**Anchor:** <!-- PAUSE(robin): legacy -->\n",
        P.MARKDOWN,
    )
    == [],
)
check(
    "BOM + Anchor line: the anchor line is blanked in the MARKER view itself "
    "(not just filtered downstream)",
    "PAUSE(robin)"
    not in P.MARKDOWN.blank_quoted_spans("﻿**Anchor:** <!-- PAUSE(robin): legacy -->\n"),
)


# =====================================================================
# (h5) an ESCAPED backtick run (odd backslash run immediately before it)
#      does not open a CommonMark code span. Closing runs are unaffected —
#      CommonMark backslash escapes do not work inside code spans.
# =====================================================================

check(
    "escaped opener: one backslash (odd) before the backtick — literal, "
    "marker inside survives and fires",
    extract(
        "esc1.md",
        "\\`<!-- TODO(robin): live -->\\`\n",
        P.MARKDOWN,
    )
    == [(1, "TODO", "live")],
)
check(
    "escaped opener: two backslashes (even) before the backtick — a REAL "
    "opener, marker inside is quoted and does not fire",
    extract(
        "esc2.md",
        "\\\\`<!-- TODO(robin): quoted -->`\n",
        P.MARKDOWN,
    )
    == [],
)


# =====================================================================
# (i) tri-state sign-off + banner rendering, observed through the CLI
# =====================================================================

BANNER_TIMEOUT = 8.0


def banner(tmp: Path, filename: str, body: str, extra=None):
    """Start a watcher, capture its startup banner lines, stop it."""
    f = tmp / filename
    f.write_text(body, encoding="utf-8")
    args = [sys.executable, str(SCRIPT), str(f), "--poll", "0.3", "--debounce", "1"]
    if extra:
        args += extra
    proc = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1
    )
    lines = []

    def read():
        for line in iter(proc.stdout.readline, ""):
            lines.append(line.rstrip("\n"))

    threading.Thread(target=read, daemon=True).start()
    deadline = time.time() + BANNER_TIMEOUT
    while time.time() < deadline:
        # The banner is complete once the open markers it counts are listed, too.
        at = next((i for i, l in enumerate(lines) if l.startswith("# initial markers:")), None)
        if at is not None:
            total, answered = re.match(r"# initial markers: (\d+) content(?:, (\d+) answered)?", lines[at]).groups()
            if len(lines) > at + int(total) - int(answered or 0):
                break
        time.sleep(0.05)
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    return lines


MD_BODY = "# Doc\n\n<!-- TODO(robin): banner probe -->\n"
TYP_BODY = "= Doc\n\n// TODO(robin): banner probe ;;\n"
LATEX_BODY = "\\section{Doc}\n\n% TODO(robin): banner probe ;;\n"

with tempfile.TemporaryDirectory(prefix="coedit-banner-") as _tmp:
    tmp = Path(_tmp)
    signoff_matrix = [
        ("md", "b1.md", MD_BODY, None, False),
        ("md", "b2.md", MD_BODY, ["--require-signoff"], True),
        ("md", "b3.md", MD_BODY, ["--no-require-signoff"], False),
        ("typ", "b4.typ", TYP_BODY, None, True),
        ("typ", "b5.typ", TYP_BODY, ["--require-signoff"], True),
        ("typ", "b6.typ", TYP_BODY, ["--no-require-signoff"], False),
    ]
    for fmt, fname, body, extra, expect_signoff in signoff_matrix:
        lines = banner(tmp, fname, body, extra)
        head = next((l for l in lines if l.startswith("# watch_markers:")), "")
        has = "signoff=';;'" in head
        check(
            f"signoff tri-state: {fmt} + {extra or 'default'} -> "
            f"signoff {'ON' if expect_signoff else 'OFF'}",
            has == expect_signoff,
            f"banner={head!r}",
        )

    # Banner `profile=` field: present for typst, absent for markdown.
    md_lines = banner(tmp, "p1.md", MD_BODY)
    typ_lines = banner(tmp, "p2.typ", TYP_BODY)
    md_head = next(l for l in md_lines if l.startswith("# watch_markers:"))
    typ_head = next(l for l in typ_lines if l.startswith("# watch_markers:"))
    check(
        "banner: markdown banner carries NO profile= field",
        "profile=" not in md_head,
        md_head,
    )
    check(
        "banner: typst banner ends with profile=typst",
        typ_head.endswith(" profile=typst"),
        typ_head,
    )
    check(
        "banner: markdown pause line is rendered from the markdown descriptor",
        "# pause control: drop a <!-- PAUSE(sam): ... --> marker in the "
        "file to hold emission; remove it to flush" in md_lines,
        f"{md_lines}",
    )
    check(
        "banner: typst pause line is rendered from the typst descriptor",
        "# pause control: drop a // PAUSE(sam): ... marker in the "
        "file to hold emission; remove it to flush" in typ_lines,
        f"{typ_lines}",
    )
    check(
        "banner: typst cursor-guard is off with the profile-named reason",
        "cursor-guard=off (cursor guard unavailable for typst profile)" in typ_head,
        typ_head,
    )
    # A .tex file dispatches to latex and must NOT get the Obsidian probe.
    # (The extension escape hatch is exercised in tests/test_latex.py, where
    # markdown is FORCED onto a .tex — the one case the profile gate misses.)
    tex_lines = banner(tmp, "p3.tex", LATEX_BODY)
    tex_head = next(l for l in tex_lines if l.startswith("# watch_markers:"))
    check(
        "banner: .tex announces profile=latex and refuses the cursor guard",
        tex_head.endswith(" profile=latex")
        and "cursor guard unavailable for latex profile" in tex_head,
        tex_head,
    )
    check(
        "banner: latex pause line is rendered from the latex descriptor",
        "# pause control: drop a % PAUSE(sam): ... marker in the "
        "file to hold emission; remove it to flush" in tex_lines,
        f"{tex_lines}",
    )

    # --profile override reaches the running watcher.
    ov_lines = banner(tmp, "p4.md", TYP_BODY, ["--profile", "typst"])
    ov_head = next(l for l in ov_lines if l.startswith("# watch_markers:"))
    check(
        "banner: --profile typst on a .md file switches the profile",
        ov_head.endswith(" profile=typst"),
        ov_head,
    )
    check(
        "--profile override: the typst marker in the .md file is picked up",
        any(re.search(r"\[TODO\].*banner probe", l) for l in ov_lines),
        f"{ov_lines}",
    )

with tempfile.TemporaryDirectory() as temp:
    request = '{>>yes<<}'
    mid = next(wm.iter_markers(request))[0]
    lines = banner(Path(temp), 'answered.md', request + f'{{author="Claude">>CLAUDE({mid}): done<<}}\n{{>>still open<<}}')
    check("startup counts answered markers without listing them", '# initial markers: 2 content, 1 answered (not listed)' in lines
          and not any(mid in line for line in lines))
    check("startup lists open markers", any('[CRITIC]' in line and 'still open' in line for line in lines))
    lines = banner(Path(temp), 'archive.md', '# Doc\n## Applied today\n{>>old<<}\n## Archived\n<!-- PAUSE(robin): stop -->\n## Active\n{>>new<<}', ['--ignore-under-heading', '## Applied today', '--ignore-under-heading', '## Archived'])
    check("CLI archive content inert, PAUSE active", any('1 content' in line for line in lines) and any('PAUSE present' in line for line in lines) and not any('[CRITIC]' in line and 'old' in line for line in lines))


# Duplicate identity: answered-ness from the thread, groups from counts.
claude = '{author="Claude">>CLAUDE(x): yes<<}'
for raw, answered in (("{>>q<<}" + claude, True), ("{>>q<<} \t" + claude, True),
                      ("{>>q<<} {>>more<<}" + claude, True),          # Claude replied after a later reply
                      ("{>>q<<}\n" + claude, False),                  # a newline ends the thread
                      ("{>>q<<} x " + claude, False),
                      ('{>>q<<}{author="Robin">>no<<}', False),
                      ('{>>q<<}{>>CLAUDE(x): reply<<}', True)):
    check("critic_thread_answered " + repr(raw[7:20]), P.critic_thread_answered(raw, raw.index("<<}") + 3) is answered)
same_id = "{>>q<<}\n"
mid_q = next(wm.iter_markers(same_id))[0]
same_id += f'{{author="Claude">>CLAUDE({mid_q}): yes<<}}'
cand_q = next(wm.iter_markers(same_id))[2]
check("marker_answered_accepts_same_id_reply_on_next_line", wm.marker_answered(same_id, cand_q, mid_q, wm.MARKDOWN)
      and not P.critic_thread_answered(same_id, cand_q.span[1]))
t = ("CRITIC", "wdym?")
for emitted, pending, added, removed, expected in (
        ({"a": t}, {"a": t, "b": t}, {"b": t}, {}, {t}),             # second copy appears
        ({"a": t, "b": t}, {"a": t}, {}, {"b": t}, {t}),             # one of two goes
        ({"a": t}, {}, {}, {"a": t}, set()),                         # a lone copy goes
        ({}, {"a": t}, {"a": t}, {}, set()),                         # a lone copy appears
        ({"a": t, "b": t}, {}, {}, {"a": t, "b": t}, set())):        # every copy goes
    check("duplicate_groups " + repr((len(emitted), len(pending))), wm.duplicate_groups(added, removed, emitted, pending) == expected)

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("all profile checks passed")
