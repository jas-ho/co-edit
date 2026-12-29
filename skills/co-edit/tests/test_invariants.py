#!/usr/bin/env python3
"""Invariant tests from the Phase 1 mechanical refactor (EXCLUSION_RULES
table, marker occurrence-ID derivation, composed exclusions, cursor-guard
extension gate).

Self-contained: same importlib pattern and plain-assert style as
test_enrichment.py / test_grace_ack.py. No pytest dependency, no subprocess,
no Obsidian spawn.
"""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import contextlib
import io
import hashlib
from unittest.mock import patch
import importlib.util
import re
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/watch_markers.py"
spec = importlib.util.spec_from_file_location("watch_markers", SCRIPT)
wm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wm)

# watch_markers put its scripts/ dir on sys.path; this is that same module.
import profiles as P

TESTS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = TESTS_DIR / "fixtures"

FAILURES = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def old_id(mtype, text, occ=0):
    return hashlib.sha1(f"{mtype}:{text}:{occ}".encode()).hexdigest()[:8]


# =====================================================================
# (a) every EXCLUSION_RULES rule preserves length and newline positions
# =====================================================================

adversarial_inputs = {
    "fixture: regions-compose.md": (FIXTURES_DIR / "regions-compose.md").read_text(
        encoding="utf-8"
    ),
    "fixture: duplicates.md": (FIXTURES_DIR / "duplicates.md").read_text(
        encoding="utf-8"
    ),
    "fixture: headings.md": (FIXTURES_DIR / "headings.md").read_text(encoding="utf-8"),
    "fixture: edgecases.md": (FIXTURES_DIR / "edgecases.md").read_text(
        encoding="utf-8"
    ),
    "constructed: BOM + frontmatter": "﻿---\ntitle: x\n---\n# H\n<!-- TODO(robin): x -->\n",
    "constructed: CRLF frontmatter": "---\r\ntitle: x\r\n---\r\n# H\r\n<!-- TODO(robin): x -->\r\n",
    "constructed: form feed inside fence": "```\nline one\fline two\n<!-- TODO(robin): in fence -->\n```\n",
    "constructed: nested code+anchor+linkref": (
        '[ref]: http://example.com "title"\n'
        "**Anchor:** <!-- TODO(robin): quoted -->\n"
        "`<!-- TODO(robin): span -->`\n"
        "~~~\n<!-- TODO(robin): tilde fence -->\n~~~\n"
    ),
    "constructed: empty string": "",
    "constructed: no exclusions at all": "just prose, no markers, no fences\nsecond line\n",
}

for label, raw in adversarial_inputs.items():
    text = raw
    # strip_excluded_regions itself also removes a leading BOM before the
    # rule loop runs; account for that one character when comparing lengths
    # against the ORIGINAL raw text (the BOM case is checked separately).
    text_after_bom = text.removeprefix("﻿")
    bom_stripped = len(text) - len(text_after_bom)

    running = text_after_bom
    for name, pattern, flags, count in wm.EXCLUSION_RULES:
        import re as _re

        before = running
        after = _re.sub(pattern, wm._blank, before, count=count, flags=flags)
        check(
            f"rule '{name}' preserves length — {label}",
            len(after) == len(before),
            f"{len(before)} -> {len(after)}",
        )
        check(
            f"rule '{name}' preserves newline positions — {label}",
            [i for i, c in enumerate(before) if c == "\n"]
            == [i for i, c in enumerate(after) if c == "\n"],
        )
        running = after

    # End-to-end: strip_excluded_regions on the ORIGINAL raw text (with BOM,
    # if any) should equal len(raw) exactly (BOM is a single non-newline
    # char, so overall length is preserved too — removeprefix then all rules
    # length-preserving nets to raw length minus the BOM character... but
    # strip_excluded_regions returns text WITHOUT the BOM, so compare against
    # the BOM-stripped original).
    cleaned = wm.strip_excluded_regions(text)
    check(
        f"strip_excluded_regions end-to-end length — {label}",
        len(cleaned) == len(text_after_bom),
        f"{len(cleaned)} vs {len(text_after_bom)} (bom_stripped={bom_stripped})",
    )
    check(
        f"strip_excluded_regions end-to-end newline positions — {label}",
        cleaned.count("\n") == text_after_bom.count("\n"),
    )


# =====================================================================
# (b) duplicate-marker occurrence-ID stability + reindex on removal
# =====================================================================

dup_content = (
    "# Doc\n\n"
    "<!-- TODO(robin): dup marker -->\n\n"
    "<!-- TODO(robin): dup marker -->\n\n"
    "<!-- TODO(robin): dup marker -->\n"
)
# Failure-safe scratch: a fresh TemporaryDirectory (auto-removed on exit,
# including on assertion failure/exception) rather than a stray file left
# behind in the checked-in tests/goldens/ directory.
with tempfile.TemporaryDirectory(prefix="coedit-invariants-") as _scratch:
    dup_file = Path(_scratch) / "_scratch_dup_invariant.md"
    dup_file.write_text(dup_content, encoding="utf-8")
    pattern = wm.build_pattern(None)
    markers, locs = wm.extract_markers(dup_file, pattern, None, 0)

    id0 = old_id("TODO", "dup marker", 0)
    id1 = old_id("TODO", "dup marker", 1)
    id2 = old_id("TODO", "dup marker", 2)
    check(
        "three identical markers yield 3 distinct stable ids in document order",
        list(markers) == [id0, id1, id2],
        f"{list(markers)}",
    )
    check(
        "occurrence 0 line < occurrence 1 line < occurrence 2 line",
        locs[id0][0] < locs[id1][0] < locs[id2][0],
        f"{[locs[i][0] for i in (id0, id1, id2)]}",
    )

    # Remove the MIDDLE occurrence (the second physical marker line) and
    # re-extract: characterize the current reindexing behavior, then assert it.
    # The remaining two markers are, in document order, what *were* occurrences
    # 0 and 2 — after removal they reindex to occurrences 0 and 1 (seen_counts
    # is purely positional/sequential, it doesn't remember prior extractions).
    dup_content_removed = (
        "# Doc\n\n"
        "<!-- TODO(robin): dup marker -->\n\n"
        "<!-- TODO(robin): dup marker -->\n"
    )
    dup_file.write_text(dup_content_removed, encoding="utf-8")
    markers2, locs2 = wm.extract_markers(dup_file, pattern, None, 0)
    check(
        "removing the middle occurrence reindexes survivors to occurrences 0,1",
        list(markers2) == [id0, id1],
        f"{list(markers2)}",
    )


# =====================================================================
# (c) composed exclusion rules
# =====================================================================

composed = (
    "```\n"
    "fence body with `<!-- TODO(robin): span in fence -->` inline code inside it\n"
    "```\n"
    "\n"
    "A real marker outside everything. <!-- TODO(robin): real one -->\n"
)
composed_cleaned = wm.strip_excluded_regions(composed)
check(
    "fenced block containing an inline-code span containing marker-looking "
    "text: nothing leaks",
    "TODO(robin): span in fence" not in composed_cleaned,
    repr(composed_cleaned),
)
check(
    "the real marker outside the fence survives",
    "TODO(robin): real one" in composed_cleaned,
    repr(composed_cleaned),
)


# =====================================================================
# (c2) positive-exclusion coverage: EVERY rule in EXCLUSION_RULES gets a
# constructed input where a `# fake heading` sitting inside that rule's
# region is read as a heading BEFORE stripping and suppressed AFTER
# strip_excluded_regions/collect_headings. This catches an implementation
# that no-ops a rule (or blanks the wrong region) while still passing
# everything else. Since the minimized-exclusions change this table feeds
# HEADING collection only (see profiles.py's "TWO VIEWS" docstring), so the
# positive fixture is a heading, not a marker — a marker inside any of these
# three regions fires (see (c2b) below).
# =====================================================================

_marker_pattern = wm.build_pattern(None)

per_rule_heading_fixtures = {
    # Level 2 ("##"), not "#": a lone level-1 heading is dropped by
    # `_drop_single_top_level` (it reads as the document title), which would
    # make the BEFORE-stripping assertion meaningless for these single-heading
    # fixtures.
    "yaml-frontmatter": "---\ntitle: x\n## fake heading\n---\n",
    "fenced-code-backtick": "```\n## fake heading\n```\n",
    # The tilde-fence rule was previously completely unexercised by any test.
    "fenced-code-tilde": "~~~\n## fake heading\n~~~\n",
}

_rule_names = {name for name, *_ in wm.EXCLUSION_RULES}
check(
    "every EXCLUSION_RULES rule has a positive heading-suppression fixture",
    set(per_rule_heading_fixtures) == _rule_names,
    f"missing={_rule_names - set(per_rule_heading_fixtures)} "
    f"extra={set(per_rule_heading_fixtures) - _rule_names}",
)


def _has_fake_heading(headings: list) -> bool:
    return any(title == "fake heading" for _, _, title in headings)


for rule_name, raw in per_rule_heading_fixtures.items():
    before_headings = wm.collect_headings(raw)
    cleaned = wm.strip_excluded_regions(raw)
    after_headings = wm.collect_headings(cleaned)
    check(
        f"EXCLUSION_RULES['{rule_name}']: fake heading visible BEFORE stripping",
        _has_fake_heading(before_headings),
        repr(before_headings),
    )
    check(
        f"EXCLUSION_RULES['{rule_name}']: fake heading suppressed AFTER stripping",
        not _has_fake_heading(after_headings),
        repr(after_headings),
    )


# =====================================================================
# (c2a) two INTENTIONAL behavior changes from dropping inline-code-span out
# of the heading view (codex red-team amendment): a heading title's code
# span is no longer blanked before collect_headings ever sees it, so (1) a
# title with a code span keeps it verbatim, and (2) a title that is NOTHING
# BUT a code span — previously blanked to empty and therefore dropped
# entirely — now survives as a real heading. Both are fixes, not
# regressions: the old behavior silently discarded backticked heading text.
# =====================================================================

_mixed_title_cleaned = wm.strip_excluded_regions("## Use `foo` here\n")
check(
    "a heading title's code span is no longer stripped out",
    wm.collect_headings(_mixed_title_cleaned) == [(0, 2, "Use `foo` here")],
    f"{wm.collect_headings(_mixed_title_cleaned)}",
)

_code_only_cleaned = wm.strip_excluded_regions("## `foo`\n")
check(
    "a code-only heading title now survives as a real heading (previously "
    "blanked to empty and dropped)",
    wm.collect_headings(_code_only_cleaned) == [(0, 2, "`foo`")],
    f"{wm.collect_headings(_code_only_cleaned)}",
)

with tempfile.TemporaryDirectory(prefix="coedit-invariants-") as _scratch2:
    _code_heading_file = Path(_scratch2) / "_code_only_heading.md"
    _code_heading_file.write_text(
        "## `foo`\n\n<!-- TODO(robin): under code heading -->\n", encoding="utf-8"
    )
    _pat = wm.build_pattern(None)
    _markers, _locs = wm.extract_markers(_code_heading_file, _pat, None, 0)
    _mid = old_id("TODO", "under code heading")
    check(
        "a marker under a code-only heading gets that heading's chain",
        _locs.get(_mid, (None, None))[1] == "`foo`",
        f"{_locs.get(_mid)}",
    )


# =====================================================================
# (c2b) the COMPLEMENT of (c2), for the MARKER view: of the three regions
# the heading view blanks, none is a marker exclusion — a marker inside
# frontmatter or a fence FIRES. The marker view's own exclusions (single-line
# code spans, `**Anchor:**` lines) come from `_markdown_blank_quoted_spans`
# and are not, and have never needed to be, members of EXCLUSION_RULES at
# all — CommonMark code-span run semantics and the sidecar protocol's Anchor
# lines are both outside what a flat regex table can express. This is the
# invariant that keeps the two views from silently collapsing back into one.
# =====================================================================

_MARKER_VIEW_EXCLUSIONS = {"inline-code-span", "anchor-protocol"}
check(
    "marker-view exclusions are disjoint from the (heading-only) rule table",
    _MARKER_VIEW_EXCLUSIONS.isdisjoint(_rule_names),
    f"{_MARKER_VIEW_EXCLUSIONS} vs {_rule_names}",
)

# None of the three remaining heading-view rules doubles as a marker
# exclusion: a marker inside frontmatter or a fence still fires in the
# marker view exactly as it does in raw text.
per_rule_marker_fixtures = {
    "yaml-frontmatter": "---\ntitle: x\n<!-- TODO(robin): fm rule marker -->\n---\n",
    "fenced-code-backtick": "```\n<!-- TODO(robin): backtick fence rule marker -->\n```\n",
    "fenced-code-tilde": "~~~\n<!-- TODO(robin): tilde fence rule marker -->\n~~~\n",
}
check(
    "every remaining EXCLUSION_RULES rule has a positive marker-survives fixture",
    set(per_rule_marker_fixtures) == _rule_names,
    f"missing={_rule_names - set(per_rule_marker_fixtures)} "
    f"extra={set(per_rule_marker_fixtures) - _rule_names}",
)
for rule_name, raw in per_rule_marker_fixtures.items():
    view = wm.MARKDOWN.blank_quoted_spans(raw)
    check(
        f"marker view: '{rule_name}' region is NOT a marker exclusion — marker fires",
        bool(_marker_pattern.search(view)),
        repr(view),
    )
    check(
        f"marker view: '{rule_name}' fixture — length and newlines preserved",
        len(view) == len(raw)
        and [i for i, c in enumerate(raw) if c == "\n"]
        == [i for i, c in enumerate(view) if c == "\n"],
    )

# Explicit marker-view tests for the two ACTUAL marker exclusions — a code
# span and an Anchor line — kept here rather than table-driven, since neither
# is (or needs to be) a member of EXCLUSION_RULES any more.
_explicit_marker_view_fixtures = {
    "inline-code-span": (
        "prose `<!-- TODO(robin): inline span rule marker -->` more prose\n"
    ),
    "anchor-protocol": "**Anchor:** <!-- TODO(robin): anchor rule marker -->\n",
}
for label, raw in _explicit_marker_view_fixtures.items():
    view = wm.MARKDOWN.blank_quoted_spans(raw)
    check(
        f"marker view: '{label}' region IS a marker exclusion — marker is hidden",
        not _marker_pattern.search(view),
        repr(view),
    )
    check(
        f"marker view: '{label}' fixture — length and newlines preserved",
        len(view) == len(raw)
        and [i for i, c in enumerate(raw) if c == "\n"]
        == [i for i, c in enumerate(view) if c == "\n"],
    )

for label, raw in adversarial_inputs.items():
    view = wm.MARKDOWN.blank_quoted_spans(raw)
    check(
        f"marker view preserves length (BOM included) — {label}",
        len(view) == len(raw),
        f"{len(raw)} -> {len(view)}",
    )
    check(
        f"marker view preserves newline positions — {label}",
        [i for i, c in enumerate(raw) if c == "\n"]
        == [i for i, c in enumerate(view) if c == "\n"],
    )
    check(
        f"marker view fills with the OPAQUE filler, never whitespace — {label}",
        all(
            v == r or v == P.QUOTED_SPAN_FILLER for r, v in zip(raw, view, strict=True)
        ),
    )


# (c3) [removed]: the order-dependence characterization between
# fenced-code-backtick and inline-code-span no longer applies —
# inline-code-span is no longer a heading-view rule (see C1 in the cleanup
# plan), so there is no rule-order interaction left to guard.


# =====================================================================
# (d) cursor-guard: full (guard_rel, guard_off_reason) invariant across a
# case matrix, with shutil.which monkeypatched in the wm module namespace
# to simulate the obsidian CLI being present/absent — independent of this
# machine's actual PATH/vault contents. Paths under the vault don't need
# to exist: resolve() tolerates nonexistent paths.
# =====================================================================

_orig_which = wm.shutil.which


def _which_present(name):
    return "/usr/local/bin/obsidian" if name == "obsidian" else _orig_which(name)


def _which_absent(_name):
    return None


def _expect_vault_rel(f: Path) -> str:
    return f.resolve().relative_to(wm.VAULT).as_posix()


_vault_md = isolated.VAULT / "cursor-guard-test-note.md"
_vault_markdown = isolated.VAULT / "cursor-guard-test-note.markdown"
_vault_noext = isolated.VAULT / "cursor-guard-test-note"
_outside_md = Path.home() / "Downloads" / "cursor-guard-test-note.md"

try:
    # 1. .md inside vault, cursor_guard="auto", obsidian present
    #    -> (vault-relative posix path, None)
    wm.shutil.which = _which_present
    guard_rel, reason = wm.resolve_cursor_guard_availability(_vault_md, "auto")
    check(
        ".md inside vault + obsidian present -> (vault-relative path, None)",
        guard_rel == _expect_vault_rel(_vault_md) and reason is None,
        f"guard_rel={guard_rel!r} reason={reason!r}",
    )

    # 2. same file, obsidian absent -> (None, "obsidian CLI not on PATH")
    wm.shutil.which = _which_absent
    guard_rel, reason = wm.resolve_cursor_guard_availability(_vault_md, "auto")
    check(
        ".md inside vault + obsidian absent -> (None, 'obsidian CLI not on PATH')",
        guard_rel is None and reason == "obsidian CLI not on PATH",
        f"guard_rel={guard_rel!r} reason={reason!r}",
    )

    # 3. .md outside vault -> (None, reason containing "outside vault")
    #    (obsidian presence is irrelevant here; leave it present)
    wm.shutil.which = _which_present
    guard_rel, reason = wm.resolve_cursor_guard_availability(_outside_md, "auto")
    check(
        ".md outside vault -> (None, reason containing 'outside vault')",
        guard_rel is None and reason is not None and "outside vault" in reason,
        f"guard_rel={guard_rel!r} reason={reason!r}",
    )

    # 4. cursor_guard="off" -> (None, disabled reason), for ANY file
    #    (inside/outside vault, markdown/non-markdown), obsidian present.
    for f in (_vault_md, _outside_md, isolated.VAULT / "note.tex"):
        guard_rel, reason = wm.resolve_cursor_guard_availability(f, "off")
        check(
            f"cursor_guard='off' -> (None, 'disabled by --cursor-guard off') for {f.name}",
            guard_rel is None and reason == "disabled by --cursor-guard off",
            f"guard_rel={guard_rel!r} reason={reason!r}",
        )

    # 5. .tex/.typ/.TEX/.TYP inside vault, obsidian present
    #    -> (None, reason containing "unavailable for")
    wm.shutil.which = _which_present
    for ext in (".tex", ".typ", ".TEX", ".TYP"):
        f = isolated.VAULT / f"cursor-guard-test-note{ext}"
        guard_rel, reason = wm.resolve_cursor_guard_availability(f, "auto")
        check(
            f"{ext} inside vault + obsidian present -> (None, 'unavailable for' reason)",
            guard_rel is None and reason is not None and "unavailable for" in reason,
            f"guard_rel={guard_rel!r} reason={reason!r}",
        )

    # 6. .markdown and extensionless inside vault, obsidian present
    #    -> guard_rel IS the vault-relative path (not None)
    wm.shutil.which = _which_present
    for f in (_vault_markdown, _vault_noext):
        guard_rel, reason = wm.resolve_cursor_guard_availability(f, "auto")
        check(
            f"{f.suffix or '(extensionless)'} inside vault + obsidian present "
            "-> guard_rel is vault-relative path, not None",
            guard_rel == _expect_vault_rel(f) and reason is None,
            f"guard_rel={guard_rel!r} reason={reason!r}",
        )
finally:
    wm.shutil.which = _orig_which


# =====================================================================
# (e) C4: one file read per poll — `raw=` lets a caller supply an
# already-read snapshot instead of extract_markers/extract_near_misses
# reading the file themselves. Exact semantics (see the cleanup plan's C4
# amendment): `raw` supplied is used AS-IS even past the file's existence;
# `raw` omitted reproduces today's exists-then-read behavior; a file missing
# at snapshot time (what `_read_snapshot` returns for a nonexistent path)
# yields the empty string, which both extractors turn into an empty result
# exactly as their own `exists()` branch would have.
# =====================================================================

with tempfile.TemporaryDirectory(prefix="coedit-invariants-") as _scratch3:
    _c4_file = Path(_scratch3) / "_c4_snapshot.md"
    _c4_file.write_text(
        "# H\n\n<!-- TODO(robin): survives unlink -->\n", encoding="utf-8"
    )
    _c4_pattern = wm.build_pattern(None)
    _c4_raw = wm._read_snapshot(_c4_file)
    _c4_file.unlink()

    _c4_markers, _c4_locs = wm.extract_markers(
        _c4_file, _c4_pattern, None, 0, raw=_c4_raw
    )
    check(
        "raw= supplied: extract_markers still extracts after the file is unlinked",
        list(_c4_markers) == [old_id("TODO", "survives unlink")],
        f"{_c4_markers}",
    )

    _c4_relaxed = wm.MARKDOWN.build_pattern(None, relaxed=True)
    _c4_nm = wm.extract_near_misses(
        _c4_file, _c4_pattern, _c4_relaxed, None, raw=_c4_raw
    )
    check(
        "raw= supplied: extract_near_misses also runs against the snapshot, "
        "not the (now-gone) file",
        _c4_nm == {},
        f"{_c4_nm}",
    )

    check(
        "_read_snapshot: missing path returns the empty string",
        wm._read_snapshot(_c4_file) == "",
    )
    _c4_empty_markers, _c4_empty_locs = wm.extract_markers(
        _c4_file, _c4_pattern, None, 0, raw=wm._read_snapshot(_c4_file)
    )
    check(
        "missing-at-snapshot poll: extract_markers(raw='') yields empty, "
        "same as its own exists()-check path",
        (_c4_empty_markers, _c4_empty_locs) == ({}, {}),
        f"{(_c4_empty_markers, _c4_empty_locs)}",
    )
    _c4_empty_nm = wm.extract_near_misses(
        _c4_file, _c4_pattern, _c4_relaxed, None, raw=wm._read_snapshot(_c4_file)
    )
    check(
        "missing-at-snapshot poll: extract_near_misses(raw='') yields empty too",
        _c4_empty_nm == {},
        f"{_c4_empty_nm}",
    )

    check(
        "raw= omitted still reproduces today's exists-then-read behavior "
        "(no file -> empty)",
        wm.extract_markers(_c4_file, _c4_pattern, None, 0) == ({}, {}),
    )


# =====================================================================
# (f) C6: the CLAUDE-* emission boundary. P2 widened `_reserved_prefix` to
# match the WHOLE `-`/`_`-delimited family (CLAUDE-NOTE, CLAUDE_X, ...), not
# just an exact `CLAUDE` match — this locks in the boundary of that family
# with an explicit emission test (extract_markers itself, not just the
# near-miss pass test_near_miss.py already has).
# =====================================================================

with tempfile.TemporaryDirectory(prefix="coedit-invariants-") as _scratch4:
    _c6_file = Path(_scratch4) / "_c6_reserved_prefix.md"
    _c6_file.write_text(
        "# H\n\n"
        "<!-- CLAUDE-NOTE(robin): a hyphenated CLAUDE-family type -->\n\n"
        "<!-- CLAUDE_X(id): an underscored CLAUDE-family type -->\n\n"
        "<!-- CLAUDEISH(robin): no separator, NOT the CLAUDE family -->\n",
        encoding="utf-8",
    )
    _c6_markers, _ = wm.extract_markers(_c6_file, wm.build_pattern(None), None, 0)
    check(
        "CLAUDE-NOTE(robin) does not emit — reserved family (hyphen)",
        old_id("CLAUDE-NOTE", "a hyphenated CLAUDE-family type") not in _c6_markers,
        f"{_c6_markers}",
    )
    check(
        "CLAUDE_X(id) does not emit — reserved family (underscore)",
        old_id("CLAUDE_X", "an underscored CLAUDE-family type") not in _c6_markers,
        f"{_c6_markers}",
    )
    check(
        "CLAUDEISH(robin) DOES emit — no separator, so it is not in the "
        "CLAUDE-*/CLAUDE_* family (documents the boundary)",
        old_id("CLAUDEISH", "no separator, NOT the CLAUDE family") in _c6_markers,
        f"{_c6_markers}",
    )
    check(
        "exactly one marker survives (CLAUDEISH); the two reserved-family "
        "ones are silently dropped, not merely filtered from a longer list",
        len(_c6_markers) == 1,
        f"{_c6_markers}",
    )

# CriticMarkup scenario table: identity, suppression, ownership and quoting.
legacy = "<!-- NOTE(robin): yes -->"
for source, expected in [
    ("A {>>yes<<} B", [("CRITIC", "yes")]),
    ('{author="Robin" date="2026-09-17">> yes \n <<}', [("CRITIC", "yes")]),
    ('{author="Claude">>hidden<<}{>>CLAUDE(x): hidden<<}{>>yes<<}', [("CRITIC", "yes")]),
    ('{author="" AUTHOR="Claude" author="Robin">>hidden<<}', []),
    ('{date="2026-09-17">>' + legacy + '<<}', [("NOTE", "yes")]),
    ('{>>prefix ' + legacy + ' suffix<<}', [("CRITIC", 'prefix ' + legacy + ' suffix')]),
    ('<!-- NOTE(robin): {>>yes<<} -->', [("NOTE", "{>>yes<<}")]),
    ('`{>>yes<<}`\n**Anchor:** {>>yes<<}', []),
    ('<!-- NOTE(robin): quote `<!-- TODO(robin): example -->` -->', [('NOTE', 'quote `<!-- TODO(robin): example -->`')]),
    # The user's tracked changes are requests (22.10.2026); highlights, AI-added
    # text and Claude's own stamped marks are not.
    ('{++new++}{--old--}{~~old~>new~~}{==highlight==}', [("++", "new"), ("--", "old"), ("~~", "old~>new")]),
    ('{author="Claude" date="2026-10-22"++mine++}{author="claude"~~a~>b~~}{=+ai text+=}', []),
    ('{author="Robin" date="2026-10-22"++new++}', [("++", "new")]),
    ('a {++ ++} b {--\n--}', [("++", " "), ("--", "\n")]),
    ('{++draft {>>why?<<} text++}', [("++", "draft  text"), ("CRITIC", "why?")]),
    # A complete comment inside a mark is opaque: its delimiters neither end nor nest the mark.
    ('{++draft {>>why ++} here?<<} text++}', [("++", "draft  text"), ("CRITIC", "why ++} here?")]),
    ('{++a {>>see {--x--}<<} b++}', [("++", "a  b"), ("CRITIC", "see {--x--}")]),
    ('{~~o {>>c ~> d<<}ld~>new~~}', [("~~", "o ld~>new"), ("CRITIC", "c ~> d")]),
    ('{++draft <!-- NOTE(robin): why? --> text++}', [("++", "draft  text"), ("NOTE", "why?")]),
    # comments are stripped as the body parses them: the HTML comment owns the `{>>` inside it
    ('{++a <!-- NOTE(robin): explain {>> here --> b <<} c++}', [("++", "a  b <<} c"), ("NOTE", "explain {>> here")]),
    ('{++draft {>>why ++} here?<<} text', [("CRITIC", "why ++} here?")]),  # unfinished outer: no mark ends in the comment
    ('{++a {>>unclosed b++}', []),
    ('{>>see {++quoted++}<<} <!-- NOTE(robin): x {--y--} -->', [("CRITIC", "see {++quoted++}"), ("NOTE", "x {--y--}")]),
    ('{++outer {--inner--} rest++}', [("--", "inner")]),
    ('<!-- INSERTION(robin): a comment type, not a mark -->', [("INSERTION", "a comment type, not a mark")]),
    ('{>>yes<<} \t{author="Claude">>CLAUDE(x): reply<<}{>>next<<}', [("CRITIC", "yes"), ("CRITIC", "next")]),
]:
    found = list(wm.iter_markers(source))
    check(f"critic scenario: {source!r}", [(mid, body) for mid, body, _ in found] ==
          [(old_id(kind, body), (kind, body)) for kind, body in expected])
check("critic prefix routing", not list(wm.iter_markers('{>>yes<<}', pattern=wm.build_pattern(['NOTE']))))


def tracked_status(raw):
    """(type, text, answered) per marker, as the startup banner and group events judge it."""
    return [(t, x, wm.marker_answered(raw, c, mid, wm.MARKDOWN)) for mid, (t, x), c in wm.iter_markers(raw)]


reply_to = lambda mid: '{author="Claude">>CLAUDE(' + mid + '): agree<<}'
a_id, b_id = old_id("++", "A"), old_id("++", "B")
check("tracked answered: a reply naming the mark answers it",
      tracked_status("{++A++}" + reply_to(a_id)) == [("++", "A", True)])
check("tracked answered: a reply from before the user revised the mark answers nothing",
      tracked_status("{++A revised++}" + reply_to(a_id)) == [("++", "A revised", False)])
check("tracked answered: a rejected neighbour's reply answers nothing",
      tracked_status("{++A++}" + reply_to(b_id)) == [("++", "A", False)])
check("tracked answered: the user's own comment in the thread does not count",
      tracked_status("{++A++}{>>my note<<}" + reply_to(a_id))[0] == ("++", "A", True)
      and tracked_status("{++A++}{>>my note<<}")[0] == ("++", "A", False))
check("tracked answered: renumbering among identical marks keeps a copy answered",
      tracked_status("x, {++,++}" + reply_to(old_id("++", ",", 1))) == [("++", ",", True)]
      and tracked_status("{++,++} {++,++}" + reply_to(old_id("++", ",", 0)))[1] == ("++", ",", True))
many = "x, " + "{++,++} " * 64 + "{++,++}" + reply_to(old_id("++", ",", 65))  # was copy 65; copy 0 accepted
check("tracked answered: renumbering keeps counting past 64 copies", tracked_status(many)[-1] == ("++", ",", True))
four = "a, b, c, {++,++}" + reply_to(old_id("++", ",", 3))  # three unanswered earlier copies accepted
check("editing a comment inside a mark keeps the mark's ID",
      [m for m, (t, _), _ in wm.iter_markers('{++a <!-- NOTE(robin): explain {>> here --> b <<} c++}') if t == "++"]
      == [m for m, (t, _), _ in wm.iter_markers('{++a <!-- NOTE(robin): other {>> here --> b <<} c++}') if t == "++"])
check("tracked answered: earlier unanswered copies leaving keep the reply counting", tracked_status(four) == [("++", ",", True)])
check("comment answered rule unchanged: any Claude reply in the thread",
      tracked_status("{>>why<<}" + reply_to("deadbeef")) == [("CRITIC", "why", True)])
check("tracked prefix routing follows CRITIC",
      not list(wm.iter_markers('{++x++}', pattern=wm.build_pattern(['NOTE'])))
      and [b for _, b, _ in wm.iter_markers('{++x++}', pattern=wm.build_pattern(['CRITIC']))] == [("++", "x")])
check("whitespace-only tracked text stays visible in events",
      wm.snippet(" ") == " " and wm.snippet("\n\t") == "\\n\\t" and wm.snippet(" a\nb ") == "a b")
check("tracked changes need no sign-off",
      [b for _, b, _ in wm.iter_markers('{~~a~>b~~} {>>no signoff<<}', signoff=';;')] == [("~~", "a~>b")])
check("attributes stay out of a tracked change's ID",
      [m for m, _, _ in wm.iter_markers('{author="Robin" date="2026-10-22"--x--}')] == [old_id("--", "x")])
check("critic signoff", [body for _, body, _ in wm.iter_markers('{>>yes ;; tail<<}', signoff=';;')] == [('CRITIC', 'yes')])

# Like the frozen HTML edgecases fixture: an unfinished outer must not
# swallow a complete inner request, including a metadata-bearing opener.
for inner in ('{>>existing<<}', '{author="Robin" date="today">>existing<<}'):
    baseline = [(mid, body) for mid, body, _ in wm.iter_markers(inner)]
    for outer in ('{>>draft\n', '{author="Claude" date="today">>draft\n'):
        for tail in ('', '\n<<}'):
            actual = [(mid, body) for mid, body, _ in wm.iter_markers(outer + inner + tail)]
            check("inner critic keeps its identity while outer is typed", actual == baseline
                  and baseline == [(old_id("CRITIC", "existing"), ("CRITIC", "existing"))])

# Compare IDs to the committed expectations, not a second copy of the parser.
for fixture in sorted(FIXTURES_DIR.glob('*.md')):
    golden = TESTS_DIR / 'goldens' / ('static-' + fixture.stem + '.txt')
    expected = re.findall(r'^\d+: .* id=([0-9a-f]+)$', golden.read_text(), re.M)
    actual = [mid for mid, _, _ in wm.iter_markers(fixture.read_bytes().decode())]
    check("frozen baseline IDs: " + fixture.name, actual == expected)


# Run the real watcher loop with deterministic snapshots, probes, and time.
def flow(snapshots, verdicts, ticks, *, initial="", poll=1, settle=1, debounce=15, grace=30, acks=()):
    class Clock:
        tick = 0
        now = 100.0
        raw = initial

        def sleep(self, seconds):
            self.tick += 1
            if self.tick > ticks:
                raise KeyboardInterrupt
            self.now += seconds
            self.raw = snapshots.get(self.tick, self.raw)

    clock = Clock()
    events, probes = [], []

    class Output(io.StringIO):
        def write(self, text):
            if text.startswith(("+ ", "- ", "* ", "~ ")):
                events.append((clock.tick, text))
            return super().write(text)

    def probe(rel):
        probes.append(clock.tick)
        return verdicts.get(clock.tick, verdicts.get("default", "out"))

    with tempfile.TemporaryDirectory(prefix="coedit-flow-") as tmp:
        path = Path(tmp) / "note.md"
        path.write_text(initial)
        with patch.object(sys, "argv", ["watch", str(path), "--poll", str(poll), "--settle", str(settle),
                                       "--debounce", str(debounce), "--removal-grace", str(grace)]), \
             patch.object(wm, "_read_snapshot", side_effect=lambda path: clock.raw), \
             patch.object(wm, "resolve_cursor_guard_availability", return_value=("note.md", "")), \
             patch.object(wm, "cursor_in_comment", side_effect=probe), \
             patch.object(wm.time, "time", side_effect=lambda: clock.now), \
             patch.object(wm.time, "monotonic", side_effect=lambda: clock.now), \
             patch.object(wm.time, "sleep", side_effect=clock.sleep), \
             patch.object(wm, "read_acks", return_value=set(acks)), patch.object(wm, "consume_acks"), \
             contextlib.redirect_stdout(Output()), contextlib.redirect_stderr(io.StringIO()):
            check("flow_loop_exits_cleanly", wm.main() == 0)
    return events, probes

request = "{>>flow<<}"
events, probes = flow({1: request}, {"default": "in", 26: "out"}, 28)
check("flow_inside_cursor_holds_indefinitely", [tick for tick, _ in events] == [26])
events, probes = flow({1: request}, {"default": "out"}, 4)
check("flow_out_uses_one_second_settle", [tick for tick, _ in events] == [2])
events, probes = flow({1: request}, {"default": "unknown"}, 18)
check("flow_no_positive_signal_keeps_full_debounce", [tick for tick, _ in events] == [16])
events, probes = flow({1: request}, {"default": "nofocus", 2: "in"}, 16, debounce=5)
check("flow_focus_blip_preserves_ten_second_hold", [tick for tick, _ in events] == [13])
events, probes = flow({1: request}, {"default": "unknown", 2: "in"}, 9, poll=4, debounce=1)
check("flow_requires_five_observations_as_well_as_ten_seconds", [tick for tick, _ in events] == [7])
events, probes = flow({1: request}, {"default": "unknown", 2: "in", 8: "in"}, 21, debounce=1)
check("flow_positive_in_resets_signal_loss_timer", [tick for tick, _ in events] == [19])
events, probes = flow({1: request}, {"default": "nofocus", 2: "in", 5: "out"}, 7, debounce=1)
check("flow_positive_out_releases_during_signal_loss", [tick for tick, _ in events] == [5])
events, probes = flow({}, {"default": "in"}, 20)
check("flow_idle_does_not_probe", not probes and not events)
pause = "<!-- PAUSE(robin): wait -->"
events, probes = flow({1: request, 5: request + pause, 8: request, 10: ""},
                      {"default": "unknown", 2: "in"}, 18, debounce=1, grace=3)
check("flow_preserves_pause_and_removal_grace", [(tick, text[0]) for tick, text in events] == [(8, "+"), (14, "-")]
      and not any(5 <= tick < 8 for tick in probes))
events, probes = flow({1: request, 5: "", 6: request}, {"default": "unknown", 2: "in"}, 12, debounce=1)
check("flow_disappearing_delta_resets_hold", [tick for tick, _ in events] == [7])

# The user's tracked changes: announced like requests, settled quietly (22.10.2026).
mark = "a {++x++} b"
events, _ = flow({1: mark}, {"default": "out"}, 4)
check("flow_tracked_change_is_announced", [(tick, text.split(" [")[1][:3]) for tick, text in events] == [(2, "++]")], events)
events, _ = flow({1: "a x b"}, {"default": "out"}, 12, initial=mark, grace=3)
check("flow_accepted_tracked_change_settles_quietly", events == [], events)
events, _ = flow({1: "a x b", 3: mark}, {"default": "out"}, 12, initial=mark, grace=3)
check("flow_tracked_change_move_stays_silent", events == [], events)
events, _ = flow({1: "a x b", 9: mark}, {"default": "out"}, 12, initial=mark, grace=3)
check("flow_tracked_change_back_after_grace_is_new", [text[0] for _, text in events] == ["+"], events)
events, _ = flow({1: "a {++xy++} b"}, {"default": "out"}, 6, initial=mark)
check("flow_revised_tracked_change_shows_only_the_new_text",
      [text.split(":")[0][:2] for _, text in events] == ["+ "] and '"xy"' in events[0][1], events)
twins = "a{++,++} b{++,++} c"
events, _ = flow({1: "a, b{++,++} c"}, {"default": "out"}, 12, initial=twins, grace=3)
check("flow_tracked_duplicate_losing_a_copy_relists_an_open_survivor",
      [text.split(" [")[0] for _, text in events] == ["* duplicates"], events)
c0, c1 = old_id("++", ",", 0), old_id("++", ",", 1)
answered_twins = "a{++,++}" + reply_to(c0) + " b{++,++}" + reply_to(c1) + " c"
events, _ = flow({1: "a," + reply_to(c0) + " b{++,++}" + reply_to(c1) + " c"}, {"default": "out"}, 12,
                 initial=answered_twins, grace=3)
check("flow_tracked_duplicate_losing_a_copy_with_answered_survivors_only_tidies",
      [text.split(" [")[0] for _, text in events] == ["~ tidy"], events)
events, _ = flow({1: twins + "{++,++}"}, {"default": "out"}, 4, initial=twins)
check("flow_tracked_duplicate_gaining_a_copy_is_announced",
      [text.split(" [")[0] for _, text in events] == ["* duplicates"], events)

# Orphaned replies: a settled suggestion's reply is announced for removal (22.10.2026).
x_id = old_id("++", "x")
answered_mark = "a {++x++}" + reply_to(x_id) + " b"
events, _ = flow({1: "a x" + reply_to(x_id) + " b"}, {"default": "out"}, 12, initial=answered_mark, grace=3)
check("flow_accepted_answered_suggestion_announces_one_tidy",
      [text.split(" [")[0] for _, text in events] == ["~ tidy"] and f"reply {x_id} L1" in events[0][1], events)
events, _ = flow({1: "a " + reply_to(x_id) + " b"}, {"default": "out"}, 12, initial=answered_mark, grace=3)
check("flow_rejected_answered_suggestion_announces_one_tidy", [text.split(" [")[0] for _, text in events] == ["~ tidy"], events)
events, _ = flow({1: "a x" + reply_to(x_id) + " b", 3: answered_mark}, {"default": "out"}, 12, initial=answered_mark, grace=3)
check("flow_restored_suggestion_tidies_nothing", events == [], events)
events, _ = flow({1: "a {++x" + reply_to(x_id) + " b"}, {"default": "out"}, 12, initial=answered_mark, grace=3)
check("flow_broken_mark_being_retyped_tidies_nothing", events == [], events)
c0, c1 = old_id("++", ",", 0), old_id("++", ",", 1)
events, _ = flow({1: "a," + reply_to(c0) + " b{++,++}" + reply_to(c1) + " c"}, {"default": "out"}, 12,
                 initial="a{++,++}" + reply_to(c0) + " b{++,++}" + reply_to(c1) + " c", grace=3)
check("flow_settled_duplicate_tidies_its_own_reply_only",
      [text.split(" [")[0] for _, text in events] == ["~ tidy"] and f"reply {c0} L1" in events[0][1]
      and f"reply {c1}" not in events[0][1], events)
events, _ = flow({1: "a, b," + reply_to(c1) + " c"}, {"default": "out"}, 12,
                 initial="a, b{++,++}" + reply_to(c1) + " c", grace=3)
check("flow_renumbered_survivor_reply_is_tidied_when_it_settles",
      [text.split(" [")[0] for _, text in events] == ["~ tidy"] and f"reply {c1} L1" in events[0][1], events)
events, _ = flow({1: "a {++x" + reply_to(x_id) + " b", 8: "a x" + reply_to(x_id) + " b"}, {"default": "out"}, 14,
                 initial=answered_mark, grace=3)
check("flow_reply_kept_while_mark_broken_stays_kept",  # residual by design: clutter, never a wrong deletion
      events == [], events)
events, _ = flow({1: "a {++x" + reply_to(x_id) + " b", 8: answered_mark}, {"default": "out"}, 14, initial=answered_mark, grace=3)
check("flow_held_tidy_is_dropped_when_the_mark_is_back",  # back after grace: announced afresh, never tidied
      [text[0] for _, text in events] == ["+"], events)
events, _ = flow({1: "a," + reply_to(c0) + " b," + reply_to(c1) + " c"}, {"default": "out"}, 12,
                 initial="a{++,++}" + reply_to(c0) + " b{++,++}" + reply_to(c1) + " c", grace=3)
check("flow_twins_settled_together_give_one_tidy_listing_each_reply_once",
      len(events) == 1 and events[0][1].count(f"reply {c0} ") == 1 and events[0][1].count(f"reply {c1} ") == 1, events)
for initial, settled, label in (("a {--x--}" + reply_to(old_id("--", "x")) + " b", "a " + reply_to(old_id("--", "x")) + " b", "deletion"),
                                ("a {~~x~>y~~}" + reply_to(old_id("~~", "x~>y")) + " b", "a y" + reply_to(old_id("~~", "x~>y")) + " b", "substitution")):
    events, _ = flow({1: settled}, {"default": "out"}, 12, initial=initial, grace=3)
    check(f"flow_settled_{label}_announces_tidy", [text.split(" [")[0] for _, text in events] == ["~ tidy"], events)
twins_paras = "a {++,++}" + reply_to(c0) + "\n\nb {++,++}" + reply_to(c1)
events, _ = flow({1: "a {++," + reply_to(c0) + "\n\nb {++,++}" + reply_to(c1),
                  8: "a ," + reply_to(c0) + "\n\nb {++,++}" + reply_to(c1)}, {"default": "out"}, 14, initial=twins_paras, grace=3)
check("flow_broken_twin_keeps_its_reply", not any(text.startswith("~") for _, text in events), events)
mixed = "a {++,++}" + reply_to(c0) + " b {++,++}" + reply_to(c1)
events, _ = flow({1: "a ," + reply_to(c0) + " b {++," + reply_to(c1), 8: "a ," + reply_to(c0) + " b ," + reply_to(c1)},
                 {"default": "out"}, 14, initial=mixed, grace=3)
tidies = [text for _, text in events if text.startswith("~ tidy")]
check("flow_mixed_orphaned_and_held_replies_announce_the_orphan_once",
      len(tidies) == 1 and tidies[0].count(f"reply {c0} ") == 1 and f"reply {c1} " not in tidies[0], events)
events, _ = flow({1: "a, b{++,++} c"}, {"default": "out"}, 12, initial=twins, grace=3, acks=(c0, c1))
check("flow_acked_tracked_copy_loss_stays_quiet", events == [], events)
why_id = old_id("CRITIC", "why")
events, _ = flow({1: "a " + reply_to(why_id) + " b"}, {"default": "out"}, 12, initial="a {>>why<<}" + reply_to(why_id) + " b", grace=3)
check("flow_deleted_comment_reply_is_not_tidied", [text[0] for _, text in events] == ["-"], events)

# The detector: only real, unquoted, unnested replies after no mark count.
real = reply_to("abc")
for raw, want, label in (
        ("x a" + real + " y", [3], "after prose"),
        ("<!-- " + real + " --> a" + real, [len("<!-- " + real + " --> a")], "inside an HTML comment"),
        ("`" + real + "` a" + real, [len("`" + real + "` a")], "inside inline code"),
        ("{>>see " + real + " here<<} a" + real, [len("{>>see " + real + " here<<} a")], "nested in a user comment"),
        ("`{++` a" + real, [7], "quoted opener does not hold"),
        ("x {++a\n \t\nb" + real, [11], "whitespace-only blank line ends the paragraph"),
        ("x {++a" + real, [], "unclosed opener holds"),
        ('```\na{author="Claude">>CLAUDE(abc): agree<<}\n```\na' + real, [len('```\na{author="Claude">>CLAUDE(abc): agree<<}\n```\na')], "inside a fence"),
        ("`{>>` a" + real, [7], "quoted comment opener does not nest"),
        ("<!-- {>> --> a" + real, [14], "comment opener inside an HTML comment does not nest"),
        ("{>>Examples: " + real + " and " + real + " end<<} a" + real,
         [len("{>>Examples: " + real + " and " + real + " end<<} a")], "every reply nested in a comment is its text"),
        ("{>>still typing " + real + " and " + real, [], "replies inside an unclosed comment are its text")):
    got = [span[0] for _, span in P.orphaned_replies(raw, {"abc"})]
    check("orphaned replies: " + label, got == want, got)

# The cursor probe itself, run in node against a stubbed focused editor.
import json, shutil, subprocess as sp  # noqa: E402
node = shutil.which("node")
if node:
    sent = {}
    with patch.object(wm.subprocess, "run", side_effect=lambda argv, **kw: sent.update(code=argv[-1].removeprefix('code='))
                      or type("R", (), {"stdout": "=> OUT"})()):
        wm.cursor_in_comment("note.md")
    stub = """const t = %s, off = %d;
globalThis.document = {hasFocus: () => true};
const ed = {hasFocus: () => true, getValue: () => t, getCursor: () => off, posToOffset: (o) => o};
const leaf = {view: {file: {path: 'note.md'}, editor: ed}};
const app = {vault: {adapter: {basePath: VAULT}},
  workspace: {getActiveFile: () => ({path: 'note.md'}), activeLeaf: leaf, getLeavesOfType: () => [leaf]}};
console.log(%s);""".replace("VAULT", json.dumps(str(isolated.VAULT)))
    mark = "{++abc++} tail"
    for text, off, want in (
            (mark, 0, "IN"), (mark, 3, "IN"), (mark, mark.index("++}") + 2, "IN"), (mark, mark.index("}") + 1, "OUT"),
            ("x {--gone--}", 2, "IN"), ("x {--gone--}", 12, "OUT"),
            ('x {author="Robin" date="2026-10-22"~~old~>new~~} y', 30, "IN"),
            ("x {~~old~>ne", 12, "IN"), ("ab {++x++}", 1, "OUT"), ("plain text", 0, "OUT"), ("plain text", 4, "OUT"),
            # comments inside a mark are opaque; an unclosed one means still composing
            ('{++draft {>>why ++} here?<<} text++} end', 31, "IN"), ('{++draft {>>why ++} here?<<} text++} end', 37, "OUT"),
            ("{++a <!-- x ++} --> b++} c", 22, "IN"), ("{++a {>>open ++} b", 15, "IN"),
            ("{>>What does {++ mean?<<} trailing", 30, "OUT"), ("<!-- NOTE(robin): {-- here --> trailing", 36, "OUT"),
            ('Use `{++` to start.\n{>>Please clarify.<<}\nCursor here.', 54, "OUT"), ('```\n{~~ example\n```\n{>>ok<<}\nCursor here.', 41, "OUT"), ('```\n{++ open fence', 18, "OUT"), ("`code` {++live", 12, "IN"), ('A stray {++ in old prose.\n\n{>>Please clarify.<<}\nCursor here.\n\nThe closing delimiter is `++}`.', 61, "OUT"), ('A stray {++ in old prose.\n\n{>>Please clarify.<<}\nCursor here.\n\n{++A later insertion++}', 61, "OUT"), ('{++outer {>>c ++} x<<} still typing', 35, "IN"), ('Use ``{++literal\ncontinued`` as an example.\n{>>Please clarify.<<}\n\nCursor here.', 79, "OUT"), ('A stray {++ in old prose.\n\n{>>Please clarify.<<}\nCursor here.', 61, "OUT"), ('{++typing a long insertion\nacross lines', 39, "IN"), ('Use ``{++literal`` as an example.\n{>>Please clarify.<<}\nCursor here.', 68, "OUT"), ('Use ```{++a ` b``` here.\n{>>ok<<}\nCursor here.', 46, "OUT"), ("``code`` {++live", 16, "IN"), ('```\n```~\n{++literal\n```\n{>>Please clarify.<<}\nCursor here.', 58, "OUT"), ('~~~\n~~~`\n{++literal\n~~~~\n{>>Please clarify.<<}\nCursor here.', 59, "OUT"), ('```\n```example\n{++literal\n```\n{>>Please clarify.<<}\nCursor here.', 64, "OUT"), ('```code``` {++draft++}', 16, "IN"), ('**Anchor:** {++example\n{>>Please clarify.<<}\nCursor here.', 57, "OUT"),
            ("a {>>c<<} b", 5, "IN"), ("a {>>c<<} b", 10, "OUT"), ("<!-- x --> y", 3, "IN"), ("<!-- x --> y", 11, "OUT")):
        out = sp.run([node, "-e", stub % (json.dumps(text), off, sent["code"])], capture_output=True, text=True)
        check(f"cursor probe {text!r}@{off} -> {want}", out.stdout.strip() == want, out.stdout + out.stderr[-300:])
else:
    print("[skip] node not found: cursor probe JS not executed")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("all invariant checks passed")
