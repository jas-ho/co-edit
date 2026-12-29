#!/usr/bin/env python3
"""watch_markers.py — file watcher for the co-edit skill.

Polls a file for inline annotation marker comments. Emits delta-only
events (added / removed) when the marker set has been content-stable for
the debounce period. A marker fires wherever its syntax appears on a line —
there is no standalone-comment-line requirement — with exactly two
exclusions, both of them explicit quoting: a single-line quoted/raw span
(markdown and typst backtick spans, LaTeX `\\verb`/`\\lstinline`), and the
sidecar protocol's `**Anchor:**` lines (markdown only). Everything else —
fences, frontmatter, raw blocks, verbatim environments — is a region a user
may legitimately annotate, so markers fire there too; see profiles.py's
"TWO VIEWS, TWO JOBS" section for the full contract.

Per-format profiles (see profiles.py) supply the marker syntax, the
exclusion regions, and the heading grammar; this module owns the event
machine and is format-agnostic. Dispatch is by file extension, with
markdown the default for unknown extensions and `--profile` as an override:

    markdown (.md, .markdown, default)  `<!-- TYPE(author): text -->`
    typst    (.typ)                     `// TYPE(author): text ;;`, firing
                                        anywhere on a line (trailing
                                        comments, doc comments, string
                                        literals, inside raw blocks)
    latex    (.tex)                     `% TYPE(author): text ;;`, same
                                        anywhere-on-a-line rule (trailing
                                        comments, inside verbatim
                                        environments)

Default matching is permissive: any marker comment with an uppercase TYPE
and an author parenthetical. Constrain with `--prefixes` for
project-specific filtering.

Pause control (inline marker):
    Drop a PAUSE marker in the profile's comment syntax anywhere in the
    file to silence emission. The watcher recognizes the PAUSE prefix as a
    control signal (not user content) and enters held mode while the marker
    is present. Remove the PAUSE marker to release; accumulated deltas flush
    as one batch. The watcher boots into held mode if PAUSE is present at
    startup, so pause state survives process restarts naturally.

Why content-stable instead of time-since-write debouncing: Obsidian
autosaves and editors that use atomic-rename on save (Sublime, VS Code)
fire mtime changes that don't represent real content changes. Hashing
the extracted marker set and waiting for it to be unchanged for N seconds
gives a much higher signal-to-noise ratio.

Why hash-based marker IDs: stable under document reordering, and the diff
logic stays simple (added = new ID, removed = missing ID). A "modified"
marker appears as a paired removed+added pair, which is intentional.
Identical markers are the exception: the ID counts occurrences, so adding or
removing a copy renumbers the copies after it and no copy keeps a provable
identity. A changed group of two or more identical markers is therefore
announced as one `* duplicates` event listing every current copy (status,
ID, line) instead of per-ID +/- (a new copy can take an
answered copy's ID and would never be announced). "Answered" for a CriticMarkup
comment means a Claude reply in its thread, which survives renumbering.

Composition guards (why debounce alone is not enough): the debounce only
measures marker-SET stability, so a thinking/dictation pause longer than
the debounce makes a half-composed marker look "stable" and fire with
truncated text. Two guards close this:

  - Cursor guard (default auto): while a delta is pending, ask the running
    Obsidian app where the user's cursor is. Three-tier emission rule:
      * cursor INSIDE a comment (Obsidian focused): still composing — hold
        indefinitely; the cursor leaving is the completion signal.
      * cursor observed OUTSIDE (Obsidian focused): done — emit after the
        short --settle window (default 3s; 0 = next poll). The settle window
        is not a composition heuristic (the cursor rule covers that); it
        coalesces transient states like cut-paste marker moves and undo
        churn that would otherwise emit spurious remove+add pairs.
      * no positive signal (Obsidian unfocused — e.g. the user is editing
        in another app — or eval unavailable, or file outside vault): fall
        back to the full --debounce. The focus check matters: a note left
        open in background Obsidian must not hold the watcher on a stale
        cursor while the user edits the file elsewhere.
    An ACTIVE hold survives a few consecutive no-signal polls before
    degrading: momentary focus loss (dictation overlays,
    cmd-tab flicker) and transient eval failures must not end a hold and
    instantly emit a half-composed marker.
    `--cursor-guard on|off|auto`.

    Guard status lines (hold/release/degrade) go to STDERR: they are
    diagnostics, not events. The host runs this script under a Monitor
    tool where every stdout line becomes a conversation notification
    costing a full model turn; stderr still lands in the task output file
    for debugging. Only marker deltas, the startup banner, and PAUSE
    transitions belong on stdout.

  - Sign-off mode (--require-signoff / --no-require-signoff): a marker is
    invisible until its text contains the sign-off symbol (default `;;`),
    which TERMINATES the body rather than having to end the line — the text
    is cut at the symbol's FIRST occurrence and everything after it (a
    trailing `"` closing a string literal, a stray second `;;`) is discarded.
    The user fully controls firing: dictate at leisure, then close with
    `;;`. This is the only
    guard that works in editors whose cursor we cannot see (Typora etc.),
    so it is the profile default for every non-markdown format; markdown
    defaults to off because the cursor guard covers composition there.

Near-miss diagnostics (why a marker that did not fire is still visible):
marker-shaped text that does not qualify is reported on STDERR as
`# near-miss: L<n> <reason> — <line>`, so a session asked "why didn't my
marker fire?" reads the answer out of the watcher's stderr instead of
guessing. Four reasons, checked in that order: `quoted` (the marker sits in
a backtick span / `\\verb` / `\\lstinline`, so it is documentation),
`no-signoff` (everything is right but the `;;`), `lowercase-type`, and
`no-author`. Candidates come from a RELAXED build of the same profile
pattern, so the carrier rules never drift from the real pass. Each key runs
its own clock: it is reported once it has been continuously present for the
debounce window, forgotten when it disappears, and reported again if it comes
back. At startup the fixable reasons are listed immediately; `quoted` is not
(a pre-existing quoted marker is deliberate documentation). Reported while
PAUSE-held too, and never on stdout — it is diagnosis, not an event.

Removal grace (why `-` events are delayed, --removal-grace): a marker cut
via cmd+X and pasted elsewhere passes through an intermediate "removed"
state; if the editor autosaves it and the journey outlasts the settle
window, that would emit a spurious `- id` + `+ id` pair — harmful
in live mode, where removal means resolved or deleted, not accepted. A
removal that stabilizes WITHOUT any co-stabilizing addition is held in a
tombstone for the grace period: if the same ID reappears, both halves are
cancelled silently (it was a move); otherwise the `-` emits late. Removals
that stabilize in the same batch as additions emit immediately — that
batch shape is a reword/edit episode (`- old` + `+ new` must stay paired,
so the two halves describe the same edit).
Removing a PAUSE marker also bypasses the grace for that flush: the
release is an explicit readiness signal. A tombstoned removal is not yet
announced, so its marker stays in the announced-state set until the
tombstone resolves. In-process only: a watcher restart during the grace
window drops the pending removal — the session-level reconcile at startup
(SKILL.md Session lifecycle step 3) is the safety net.

The user's tracked changes (`{++…++}`, `{--…--}`, `{~~…~>…~~}` not stamped
author="Claude") are markers too, typed by their delimiters (`[++]` etc.), so
Claude reacts to each suggestion. Their removal means the user accepted,
rejected or withdrew the change: it settles on stderr only, on every path
(grace expiry, reword pair, a duplicate group that only lost copies and
whose survivors are all answered).

Self-removal acks (why some `-` events never notify): the writer pre-acks
IDs actually disappearing during edit/resolve. Writer and watcher serialize
ack updates with flock on a lock file in the state folder (write_guard.state_dir). Entries expire individually
after ACK_TTL and are consumed once. A crash between pre-ack and mutation can
suppress one later matching human removal before expiry; failed writes roll
back only their own additions. This can cause a redundant or suppressed
notification, never a lost edit. The writer acks the ids that actually disappear,
so a duplicate-text marker's reindexed removal matches directly.

Location enrichment (why events carry line/heading/context): short or deictic
markers ("wdym?", "fix this") would force the consuming session into a
grep + read round-trip just to locate the marker before it could act. That
context is cheap to compute at emission time, so every event carries the
full untruncated text, the marker's line number, its enclosing heading chain
(in whatever heading grammar the active profile defines), and (for added
markers) a few numbered lines of surrounding file context. Location is
display metadata ONLY: it lives outside the
marker-set stability comparison, so a marker drifting to a different line
(user typing above it) neither resets the debounce clock nor fires a
phantom delta. Marker IDs still hash type:text:occurrence — unchanged
across this feature, so sidecar entries keyed by old IDs stay valid.

Usage:
    python3 watch_markers.py <file> [--prefixes A,B,C] [--debounce 15] [--poll 2]
        [--cursor-guard auto|on|off] [--settle 3] [--profile markdown|typst|latex]
        [--require-signoff | --no-require-signoff] [--signoff ';;'] [--context 2]
        [--removal-grace 30]

Output (one event block per marker on stdout, flushed):
    + <id> [TYPE] L<n> (<heading > chain>): "<full text>"   (marker added)
        <n-2>| <context line>
        <n-1>| <context line>
      > <n>| <the marker's own line>
        <n+1>| <context line>
        <n+2>| <context line>
    - <id> [TYPE] ~L<n> (<heading > chain>): "<full text>"  (marker removed;
                                     ~L = last-known position, no context block)
    # ...                                   (startup banner / PAUSE transitions)
A removed event may arrive up to --removal-grace seconds after the deletion
(the grace window that distinguishes a move from a real removal); removals
suppressed by an ack file or cancelled by a reappearing marker never reach
stdout at all — they surface only as stderr diagnostics.
Cursor-guard status lines (`# cursor-guard: ...`) and near-miss lines
(`# near-miss: ...`) go to stderr — diagnostics only, kept out of the host's
notification stream.
"""

import argparse
import atexit
import bisect
from collections import Counter
import os
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path

# profiles.py sits next to this script. obs_write.py already imports
# watch_markers this way, so the sys.path dance is the established pattern
# here; it also keeps working when the tests load this file by path via
# importlib (no package context, so a relative import would fail).
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from profiles import (
    # The sidecar protocol's `**Anchor:**` line matcher. Imported rather than
    # re-spelled here so the near-miss pass and the markdown marker view can
    # never drift apart about what an anchor line is.
    _MD_ANCHOR_LINE_RE,
    line_bounds,
    MARKDOWN,
    CRITIC_OPEN,
    CRITIC_PREFIX,
    MARKER_CLOSE,
    MARKER_OPEN,
    NO_CURSOR_PROBE_EXTENSIONS,
    PROFILES,
    QUOTED_SPAN_FILLER,
    TRACKED_MARKS,
    orphaned_replies,
    _MARK_OPEN,
    TRACKED_TYPES,
    Profile,
    critic_thread_answered,
    get_profile,
)
from profiles import _blank as _blank
import state
import targets
import write_guard
from settings import VAULT, VAULT_AS_GIVEN, VAULT_LABEL, vault_relpath

# Markdown's ordered exclusion table, re-exported for the characterization
# tests that walk it rule by rule. The per-format tables live in profiles.py.
EXCLUSION_RULES = MARKDOWN.exclusion_rules

# Common Unicode → ASCII substitutions for stable hashing.
# Without these, autocorrect smart-quote substitutions look like edits.
_UNICODE_FOLD = {
    "‘": "'",
    "’": "'",  # curly singles
    "“": '"',
    "”": '"',  # curly doubles
    "–": "-",
    "—": "-",  # en/em dashes
    "…": "...",  # ellipsis
    " ": " ",  # nbsp
}


def normalize(text: str, collapse: bool = True) -> str:
    """NFC + ASCII-fold common Unicode characters for hash stability."""
    text = unicodedata.normalize("NFC", text)
    for k, v in _UNICODE_FOLD.items():
        text = text.replace(k, v)
    if not collapse:
        return text.replace("\r\n", "\n")
    # Collapse runs of whitespace so trailing-space edits don't trip us.
    text = re.sub(r"\s+", " ", text).strip()
    return text


# --- markdown-bound compat wrappers -----------------------------------------
# The test suites import these module-level names. They are exactly the markdown profile's methods; everything
# format-specific lives in profiles.py.


def strip_excluded_regions(text: str) -> str:
    """Blank markdown exclusion regions with spaces (newlines preserved) so
    every remaining match offset still maps to the raw file's line numbers. We
    do this on a copy of the text; the user's file is never modified.

    This is the HEADING view: it feeds `collect_headings`, so a `# comment` in
    a bash fence or a heading inside frontmatter cannot become "under heading
    X" enrichment. Markers are NOT extracted from it — they come from
    `Profile.blank_quoted_spans`, which blanks quoted spans only. See the
    "two views" section in profiles.py.

    The only offset drift vs the raw file is the stripped UTF-8 BOM (one
    character, no newline), which cannot change line numbers."""
    return MARKDOWN.strip_excluded_regions(text)


def collect_headings(cleaned) -> list:
    """Markdown headings as (line_idx0, level, title).

    Accepts either the full cleaned text (the profile interface) or a list of
    cleaned lines (what this function took before the profile split, and what
    tests/capture_static.py still passes)."""
    if not isinstance(cleaned, str):
        cleaned = "\n".join(cleaned)
    return MARKDOWN.collect_headings(cleaned)


def heading_chain(headings: list, line_idx: int) -> str:
    """'H1 > H2 > H3' chain of headings enclosing line_idx (0-based).
    A heading on line_idx itself counts as enclosing (a marker sitting on a
    heading line is about that heading)."""
    stack: list = []
    for idx, level, title in headings:
        if idx > line_idx:
            break
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
    return " > ".join(title for _, title in stack)


def build_pattern(prefixes: list | None) -> re.Pattern:
    """Compile a regex matching markdown annotation comments (see
    profiles._markdown_build_pattern for the full grammar and rationale)."""
    return MARKDOWN.build_pattern(prefixes)


def _qualified_marker(
    candidate, signoff: str | None
) -> tuple[str, str] | None:
    """Qualify a profile candidate: normalize, suppress replies, then sign off.
    A tracked change keeps its whitespace: `{++ ++}` and a respacing are edits."""
    text = (normalize(candidate.body) if candidate.type not in TRACKED_TYPES
            else normalize(candidate.body, collapse=False))
    if not text:
        return None
    marker_type = candidate.type.upper()
    if _reserved_prefix(marker_type):
        return None
    if marker_type in CONTROL_PREFIXES and not (candidate.author and candidate.author.strip()):
        # A control marker holds the whole watcher, so it must be
        # unmistakably deliberate: see CONTROL_PREFIXES.
        return None
    # A tracked change has no room for a sign-off; the cursor guard covers it.
    if signoff and marker_type not in CONTROL_PREFIXES | TRACKED_TYPES:
        idx = text.find(signoff)
        if idx == -1:
            return None
        text = text[:idx].rstrip()
        if not text:
            return None
    return marker_type, text


# Occurrences a reply to one of several identical marks may name (see marker_answered).
TRACKED_REPLY_FLOOR = 256


def marker_hash(marker_type: str, text: str, occurrence: int) -> str:
    return hashlib.sha1(f"{marker_type}:{text}:{occurrence}".encode()).hexdigest()[:8]


def iter_markers(raw, profile=MARKDOWN, pattern=None, signoff=None):
    """Yield (id, qualified body, candidate) without discarding source spans."""
    pattern = pattern or profile.build_pattern(None)
    seen = {}
    for candidate in profile.candidates(raw, profile.blank_quoted_spans(raw), pattern):
        qualified = _qualified_marker(candidate, signoff)
        if qualified is None:
            continue
        marker_type, text = qualified
        occurrence = seen.get(qualified, 0)
        seen[qualified] = occurrence + 1
        marker_id = marker_hash(marker_type, text, occurrence)
        yield marker_id, qualified, candidate


def ignored_heading_lines(raw, profile, titles):
    """Lines under a title equal to a flag or starting with it plus whitespace."""
    if not titles:
        return set()
    titles = {re.sub(r"^#{1,6}\s+", "", title.strip()) for title in titles}
    headings = profile.collect_headings(profile.strip_excluded_regions(raw), include_title=True)
    ignored, stack = set(), []
    boundaries = headings + [(raw.count("\n") + 1, 0, "")]
    for (start, level, title), (stop, _, _) in zip(boundaries, boundaries[1:]):
        while stack and stack[-1][0] >= level:
            stack.pop()
        matched = any(title == flag or (title.startswith(flag) and title[len(flag):len(flag) + 1].isspace())
                      for flag in titles)
        stack.append((level, matched))
        if any(matched for _, matched in stack):
            ignored.update(range(start, stop))
    return ignored


def context_line(line, start=None, stop=None):
    """Cap a row without stripping indentation or truncating its marker."""
    if len(line) <= CTX_LINE_WIDTH:
        return line
    if start is None:
        return line[:CTX_LINE_WIDTH - 1] + "…"
    budget = max(0, CTX_LINE_WIDTH - (stop - start) - 2)
    left = min(start, budget // 2)
    right = min(len(line) - stop, budget - left)
    left = min(start, budget - right)
    lo, hi = start - left, stop + right
    return ("…" if lo else "") + line[lo:hi] + ("…" if hi < len(line) else "")


def marker_context(raw, span):
    """Every containing physical line, retaining the whole marker and numbering."""
    start, end = span
    left = raw.rfind("\n", 0, start) + 1
    right = raw.find("\n", end)
    if right < 0:
        right = len(raw)
    rows = []
    offset = left
    for row in raw[left:right].split("\n"):
        line = row.rstrip("\r")
        rows.append(context_line(line, max(0, start - offset), min(len(line), end - offset)))
        offset += len(row) + 1
    return "\n".join(rows)


def extract_markers(
    file_path: Path,
    pattern: re.Pattern,
    signoff: str | None = None,
    context: int = 2,
    profile: Profile | None = None,
    raw: str | None = None,
    ignore_under_heading: tuple = (),
) -> tuple[dict, dict]:
    """Return (markers, locations) for all matching comments.

    ``markers`` is {marker_id: (marker_type, marker_text)} — this dict alone
    drives all diff/stability logic, exactly as before this function grew a
    second return value.

    ``locations`` is {marker_id: (line_no_1idx, heading_chain, ctx_lines)}
    where ctx_lines is a list of (line_no_1idx, is_anchor, line_text) around
    the marker: up to ``context`` lines before its first line, all marker
    lines (anchors), and up to ``context`` lines after its last line. Display
    metadata only — callers must keep it out of stability comparisons so a
    marker shifting lines doesn't reset the debounce clock or fire deltas.

    Identical comments (same type + text) get distinct IDs by appending an
    occurrence index. Two `<!-- TODO: cite -->` lines produce two entries,
    not one collapsed entry — so adding/removing a duplicate produces a
    real delta and each occupies its own sidecar section.

    With ``signoff`` set, markers whose text does not CONTAIN the symbol are
    invisible (still being composed). The sign-off TERMINATES the body rather
    than requiring the text to end with it: the text is cut at the FIRST
    occurrence of the symbol and everything after it (including further
    ``;;``-closed clauses, or a carrier's own trailing syntax like a closing
    string quote) is discarded, then the cut point is rstripped. Control
    markers (PAUSE) are exempt — pausing must not itself require a sign-off.

    ``profile`` selects the format's exclusion/heading behavior; it defaults
    to markdown so pre-profile callers keep their exact behavior. ``pattern``
    must be the one that profile built.

    ``raw`` lets a caller supply an already-read snapshot instead of this
    function reading the file itself — `main()`'s poll loop reads the file
    ONCE per poll and passes the same snapshot to both this function and
    `extract_near_misses`, rather than each independently re-reading it a
    poll apart. When ``raw`` is given (including an empty string) it is used
    AS-IS, even if ``file_path`` no longer exists — the caller already made
    the existence decision when it took the snapshot. When omitted, this
    function reproduces exactly today's behavior: a missing file returns
    ``({}, {})`` without reading.

    TWO VIEWS (see profiles.py's module docstring):

      marker_view   quoted spans filled opaquely; the pattern runs on THIS
      heading_view  the full exclusion cleaning; headings come from THIS

    ``marker_view`` is offset-identical to ``raw`` (a leading BOM survives as
    one opaque filler char), so match offsets ARE raw offsets and marker text
    is sliced from ``raw`` at the match's ``text`` span — verbatim, backticks
    and all. ``heading_view`` may be ONE CHARACTER SHORTER than ``raw`` (it
    strips a leading BOM rather than filling it), but that never desyncs
    heading line indices from marker line numbers: the BOM contains no
    newline, so every line's index is identical whether or not it was
    stripped.
    """
    if profile is None:
        profile = MARKDOWN
    if raw is None:
        if not file_path.exists():
            return {}, {}
        raw = file_path.read_text(encoding="utf-8", errors="replace")
    ignored = ignored_heading_lines(raw, profile, ignore_under_heading)
    heading_view = profile.strip_excluded_regions(raw)
    # split on "\n" only — NOT splitlines(), which also splits on \f, \v,
    # NEL, U+2028 etc. and would desync these arrays from the "\n"-counted
    # line numbers below
    raw_lines = [line.rstrip("\r") for line in raw.removeprefix("﻿").split("\n")]
    # a trailing newline produces a phantom empty last element — drop it so
    # after-context never shows a line number past the file's real last line
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()
    headings = profile.collect_headings(heading_view)
    markers = {}
    locations = {}
    for marker_id, (marker_type, text), candidate in iter_markers(raw, profile, pattern, signoff):
        # marker_view is offset-identical to raw, so match offsets (matches
        # come from marker_view) are raw offsets and counting newlines in raw
        # gives the raw line number
        start_idx = raw.count("\n", 0, candidate.span[0])
        if start_idx in ignored and marker_type not in CONTROL_PREFIXES:
            continue
        markers[marker_id] = (marker_type, text)
        end_idx = raw.count("\n", 0, candidate.span[1])
        ctx = []
        if context > 0 and start_idx < len(raw_lines):
            for i in range(max(0, start_idx - context), start_idx):
                ctx.append((i + 1, False, context_line(raw_lines[i])))
            excerpt = marker_context(raw.removeprefix("﻿"),
                (candidate.span[0] - int(raw.startswith("﻿")),
                 candidate.span[1] - int(raw.startswith("﻿"))))
            ctx.extend((start_idx + i + 1, True, line)
                       for i, line in enumerate(excerpt.split("\n")))
            for i in range(end_idx + 1, min(len(raw_lines), end_idx + 1 + context)):
                ctx.append((i + 1, False, context_line(raw_lines[i])))
        locations[marker_id] = (start_idx + 1, heading_chain(headings, start_idx), ctx)
    return markers, locations


# Near-miss reasons, in the order they are checked. Also the vocabulary the
# session quotes back to the user ("it didn't fire because ...").
NEAR_MISS_REASONS = ("quoted", "no-signoff", "lowercase-type", "no-author")

# How much of the offending line a near-miss report shows.
NEAR_MISS_LINE_WIDTH = 80


def find_near_misses(
    raw: str,
    marker_view: str,
    profile: Profile,
    pattern: re.Pattern,
    relaxed_pattern: re.Pattern,
    signoff: str | None,
) -> dict:
    """Marker-SHAPED text that did not become a marker: {key: (line, text)}.

    Pure (no file I/O, no clock) so it is unit-testable and cheap to call from
    the poll loop. `key` is `(reason, normalized text, occurrence)` — the same
    identity shape marker IDs use, so a duplicated near-miss is two keys and a
    marker that moves down the page keeps its key. The value is display-only:
    the 1-based line number and the raw line, truncated.

    Candidates come from `relaxed_pattern` (the profile's own grammar with the
    case and author requirements relaxed — see `Profile.build_pattern`), so
    every carrier check is shared with the real pass rather than reimplemented:
    the typst `(?<!:)` guard is in the regex, the LaTeX backslash parity is in
    `profile.accept_match`, and the text group stays line-bounded.

    Reasons, checked in this order:

      quoted          the REAL pattern matches on `raw` here, but the position
                      is inside a filled span of the marker view: the marker
                      is quoted (a backtick span, `\\verb`, `\\lstinline`) and
                      is therefore documentation, not an instruction
      no-signoff      a real match that fails only the sign-off requirement
      lowercase-type  has an author parenthetical, but the type is not
                      all-uppercase (`<!-- todo(robin): x -->`)
      no-author       all-uppercase type, no (or empty) author parenthetical
                      (`<!-- TODO: x -->`, and `<!-- PAUSE: x -->`)

    Never a near-miss: a position that IS an emitted marker; a reserved
    prefix (`CLAUDE(id)`, Claude's own inline answers — and the whole
    `CLAUDE-*`/`CLAUDE_*` family, e.g. `CLAUDE-NOTE`, matched by first
    `-`/`_` segment via `_reserved_prefix`); a sidecar `**Anchor:**` line
    (quoted marker syntax by protocol, filled in the marker view for exactly
    that reason); a plain comment that is both lowercase and author-less
    (`<!-- note: x -->`), which never becomes a candidate; an empty body
    (nothing between the delimiter and the terminator, or nothing left once
    the sign-off symbol and everything after its first occurrence is cut —
    see `_signoff_would_empty`), because no case/author fix would ever make
    an empty marker fire; and, under a closed `--prefixes` list, a
    shape-valid type outside that list, in every case regardless of which
    reason would otherwise apply.
    """
    lines = raw.split("\n")
    # Line starts + bisect rather than `raw.count("\n", 0, pos)` per hit: the
    # relaxed grammar can produce a candidate on every line of a large file,
    # and counting from the top each time is quadratic.
    line_starts = [0]
    for line in lines[:-1]:
        line_starts.append(line_starts[-1] + len(line) + 1)

    def _line_idx(pos: int) -> int:
        return bisect.bisect_right(line_starts, pos) - 1

    def _anchor_line(pos: int) -> bool:
        return bool(_MD_ANCHOR_LINE_RE.match(lines[_line_idx(pos)]))

    # Every real-pattern match in the MARKER view, and which of them qualify
    # as emitted markers. `real_starts` makes `no-signoff` precise (in
    # closed-list mode a shape-valid but unlisted type is not a sign-off
    # problem); `emitted_starts` is what keeps a marker that DID fire from
    # also being reported as a near-miss.
    real_starts = set()
    emitted_starts = set()
    for m in profile.candidates(raw, marker_view, pattern):
        real_starts.add(m.span[0])
        if _qualified_marker(m, signoff) is not None:
            emitted_starts.add(m.span[0])

    candidates: list[tuple[int, str, str]] = []  # (position, reason, text)

    # Pass A — `quoted`. These positions cannot come from the relaxed pass:
    # the quoted span is filled in the marker view, so nothing matches there.
    # The real pattern is therefore run against `raw`.
    for m in profile.candidates(raw, raw, pattern):
        pos = m.span[0]
        if pos in real_starts or marker_view[pos] != QUOTED_SPAN_FILLER:
            continue
        mtype = m.type
        if _reserved_prefix(mtype.upper()) or _anchor_line(pos):
            continue
        text = normalize(m.body)
        if not text or _signoff_would_empty(text, mtype, signoff):
            continue
        candidates.append((pos, "quoted", text))

    # Pass B — everything else, from the relaxed grammar.
    for m in profile.candidates(raw, marker_view, relaxed_pattern):
        pos = m.span[0]
        if pos in emitted_starts:
            continue
        mtype = m.type
        if _reserved_prefix(mtype.upper()) or _anchor_line(pos):
            continue
        text = normalize(m.body)
        if not text or _signoff_would_empty(text, mtype, signoff):
            continue
        author = m.author
        has_author = bool(author and author.strip())
        if (
            pos in real_starts
            and signoff
            and mtype.isupper()
            and _qualified_marker(m, None) is not None
            and mtype.upper() not in CONTROL_PREFIXES
            and signoff not in text
        ):
            reason = "no-signoff"
        elif has_author and not mtype.isupper():
            reason = "lowercase-type"
        elif mtype.isupper() and not has_author:
            reason = "no-author"
        else:
            # Lowercase AND author-less: an ordinary comment, not a candidate.
            # (Also lands here for a shape-valid match that is simply not in a
            # `--prefixes` closed list — a routing decision, not a mistake.)
            continue
        candidates.append((pos, reason, text))

    out = {}
    seen_counts: dict[tuple[str, str], int] = {}
    for pos, reason, text in sorted(candidates):
        occurrence = seen_counts.get((reason, text), 0)
        seen_counts[(reason, text)] = occurrence + 1
        line_idx = _line_idx(pos)
        out[(reason, text, occurrence)] = (
            line_idx + 1,
            snippet(lines[line_idx], NEAR_MISS_LINE_WIDTH),
        )
    return out


def extract_near_misses(
    file_path: Path,
    pattern: re.Pattern,
    relaxed_pattern: re.Pattern,
    signoff: str | None = None,
    profile: Profile | None = None,
    raw: str | None = None,
    ignore_under_heading: tuple = (),
) -> dict:
    """`find_near_misses` for a file on disk — the sibling of
    `extract_markers`, kept separate so that function's `(markers, locations)`
    contract (and every caller and test of it) is untouched. Diagnostics are
    stderr-only, so a read that races an editor's save costs nothing.

    ``raw`` has the same contract as `extract_markers`': supply an
    already-read snapshot (used as-is, even past-existence) to avoid a
    second independent read of the same poll's file state; omit it to
    reproduce today's exists-then-read behavior."""
    if profile is None:
        profile = MARKDOWN
    if raw is None:
        if not file_path.exists():
            return {}
        raw = file_path.read_text(encoding="utf-8", errors="replace")
    ignored = ignored_heading_lines(raw, profile, ignore_under_heading)
    return {key: value for key, value in find_near_misses(
        raw, profile.blank_quoted_spans(raw), profile, pattern, relaxed_pattern, signoff
    ).items() if value[0] - 1 not in ignored}


def _read_snapshot(path: Path) -> str:
    """One read per poll: `main()` calls this once and passes the result to
    both `extract_markers` and `extract_near_misses` as their `raw`, rather
    than each independently re-reading the file a poll apart. Missing at
    snapshot time yields the empty string — exactly the empty document each
    extractor's own `exists()` check would have produced on its own. A
    FileNotFoundError raised BETWEEN the `exists()` check and the read (the
    file vanishes mid-poll) is not caught here — it propagates to the poll
    loop's own catch-all, so that poll is skipped exactly as an unhandled
    read failure was before this function existed."""
    if not path.exists():
        return Snapshot("")
    data = path.read_bytes()
    try:
        text, decodes = data.decode("utf-8"), True
    except UnicodeDecodeError:
        text, decodes = data.decode("utf-8", errors="replace"), False
    # Universal newlines, exactly as read_text() (and the writer) reads the note.
    snapshot = Snapshot(text.replace("\r\n", "\n").replace("\r", "\n"))
    snapshot.decodes = decodes
    return snapshot


class Snapshot(str):
    """A poll's note text; `decodes` is False when its bytes were not valid UTF-8
    (replacement characters stand in), so no target token is minted from it."""
    decodes = True


def snippet(text: str, limit: int = 120) -> str:
    """Truncate for one-line display. Whitespace-only text (a tracked `{++ ++}`)
    stays visible, newlines and tabs escaped."""
    if not text.strip():
        text = text.replace("\n", "\\n").replace("\t", "\\t")
    else:
        text = text.replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


# Per-event size caps. TEXT_CAP is a pathology guard only — the point of the
# location-enriched events is FULL marker text (no more grep round-trip for
# truncated snippets), so it should never bite on real dictated markers.
TEXT_CAP = 1500
# Measured on Obsidian 1.12.7 (app package 1.13.7): `obsidian eval`
# code above ~8.1k characters is silently dropped, and around 40k+ the running
# Obsidian was gone afterwards (a failed process-singleton handoff that starts
# a second instance is the likely mechanism, not proven). Eval code therefore
# stays small; bulk data (the write snapshot) goes via a file. The probes embed
# only the vault-relative path (at most PATH_MAX, 1024 bytes, on macOS), so
# they stay far below this cap.
EVAL_CODE_MAX = 7000
# On Windows Obsidian.exe is the app; the command that answers is Obsidian.com, in UTF-8.
OBSIDIAN = "obsidian.com" if write_guard.WINDOWS else "obsidian"
EVAL_OUTPUT = {"encoding": "utf-8", "errors": "replace"} if write_guard.WINDOWS else {"text": True}


def eval_argv(code: str) -> list[str]:
    """argv that evaluates the JS expression `code` in the configured vault only.
    `vault=` must precede the command (after it, the CLI silently uses the active
    vault), and it selects by folder name, which two vaults can share; so the code
    itself compares the vault's path and answers WRONG-VAULT, which no caller
    accepts as an answer."""
    ours = json.dumps(sorted({unicodedata.normalize("NFC", str(v)) for v in (VAULT, VAULT_AS_GIVEN)}))
    return [OBSIDIAN, f"vault={VAULT_AS_GIVEN.name}", "eval",
            f"code={ours}.includes(app.vault.adapter.basePath.normalize('NFC')) ? ({code}) : 'WRONG-VAULT'"]


CTX_LINE_WIDTH = 2000
NO_SIGNAL_HOLD_S = 10.0


def event_desc(
    mid: str, mtype: str, text: str, loc: tuple | None, last_known: bool = False
) -> str:
    """Header line for one marker event: id, type, location, full text.
    ``~L`` marks a last-known (removal-time) position. ``loc`` may be None
    only defensively — every extracted marker gets a location."""
    desc = f"{mid} [{mtype}]"
    if loc:
        line_no, chain, _ = loc
        line_disp = f"~L{line_no}" if last_known else f"L{line_no}"
        desc += f" {line_disp} ({chain})" if chain else f" {line_disp}"
    return f'{desc}: "{snippet(text, TEXT_CAP)}"'


NO_TOKEN = {"target-not-unique": "identical surroundings", "target-too-costly": "too costly"}


def event_tokens(raw: str, profile: Profile, pattern, signoff, note: Path, mids, printed: bool,
                 context: int = 0) -> dict:
    """{mid: (token, None) or (None, reason)} for the markers one event shows,
    minted from the poll's snapshot with one store update. The line witness holds
    when the event printed the thread's full line(s): lines are `printed` at all
    (not at --context 0), the thread's lines lie within the marker's lines plus
    `context` lines each side, and none is cut at CTX_LINE_WIDTH."""
    if not getattr(raw, "decodes", True):
        return {mid: (None, "invalid UTF-8") for mid in mids}
    wanted = set(mids)
    found = {mid: (q, c) for mid, q, c in iter_markers(raw, profile, pattern, signoff) if mid in wanted}
    scopes: dict = {}  # one thread walk serves all its members

    def shown(candidate) -> bool:
        if not printed:
            return False
        lo, hi = line_bounds(raw, targets.scope_of(raw, profile, candidate.span, scopes))
        if lo == 0 and raw.startswith("\ufeff"):
            return False  # events print the first line without its BOM: not the hashed text
        first, last = raw.count("\n", 0, candidate.span[0]), raw.count("\n", 0, candidate.span[1])
        return (raw.count("\n", 0, lo) >= first - context and raw.count("\n", 0, hi) <= last + context
                and targets.lines_fit(raw, profile, candidate.span, CTX_LINE_WIDTH, scopes))
    try:
        minted = targets.mint_many(raw, profile, note, list(found.values()), shown)
    except targets.TargetError:
        return {mid: (None, "store error") for mid in mids}
    tokens = dict(zip(found, minted))
    return {mid: tokens.get(mid, (None, "marker not found")) for mid in mids}


def writer_hint(note: Path, mid: str, token: tuple | None) -> str:
    """The event's last line: the writer's target token, or why there is none."""
    tok, reason = token or (None, "store error")
    head = (f"writer: --file {shlex.quote(str(note))} --target {tok}" if tok else
            f"writer: no target token ({NO_TOKEN.get(reason, reason)}); use show --file {shlex.quote(str(note))} --id {mid}")
    return f"  {head} (commands and examples: {write_guard.WRITER} -h)"


def format_added_event(
    mid: str, mtype: str, text: str, loc: tuple | None, note: Path | None = None, token: tuple | None = None
) -> str:
    """Full `+` event — header plus numbered context block (marker's own
    line flagged `>`) — as ONE string, so the caller writes it in a single
    print/flush. The Monitor host must see the block as one atomic stdout
    record, never as N separate per-line notifications. With `note`, a last
    line names the writer's arguments, the target token (`token`: (token, None)
    or (None, reason)) and help: events arrive fresh after a context
    compaction, when the skill text may be gone."""
    lines = [f"+ {event_desc(mid, mtype, text, loc)}"]
    if loc:
        for line_no, is_anchor, line_text in loc[2]:
            lines.append(f"  {'>' if is_anchor else ' '}{line_no:>4}| {line_text}")
    if note is not None:
        lines.append(writer_hint(note, mid, token))
    return "\n".join(lines)


def format_removed_event(mid: str, mtype: str, text: str, loc: tuple | None, current: dict) -> str:
    """`-` event line. Duplicate texts share IDs by occurrence, so when the same
    text is still live the removed ID may name the surviving copy's request."""
    line = f"- {event_desc(mid, mtype, text, loc, last_known=True)}"
    twins = sorted(m for m, marker in current.items() if marker == (mtype, text))
    if twins:
        line += (f" (same text still live as {', '.join(twins)}: which copy went is "
                 "ambiguous; check pending work before dropping it)")
    return line


def same_text_ids(raw: str, marker_type: str, text: str) -> set:
    """Every occurrence ID a reply to a tracked change of this text may name (see
    marker_answered for the bound)."""
    closer = next(c for kind, _, c in TRACKED_MARKS if kind == marker_type)
    bound = max(TRACKED_REPLY_FLOOR, raw.count(closer) + len(re.findall(r"CLAUDE\(", raw, re.I)) + 1)
    return {marker_hash(marker_type, text, k) for k in range(bound)}


def format_tidy_event(marker: tuple, orphans: list, raw: str, note: Path | None = None) -> str:
    """`~ tidy`: Claude's replies to a suggestion the user settled, to remove."""
    mtype, text = marker
    lines = [f'~ tidy [{mtype}] "{snippet(text, TEXT_CAP)}": the suggestion left (accepted, rejected or '
             f"withdrawn); remove Claude's orphaned repl{'y' if len(orphans) == 1 else 'ies'}, send nothing"]
    for rid, span in orphans:
        line_no = raw.count("\n", 0, span[0]) + 1
        lines.append(f"  reply {rid} L{line_no}")
        for i, row in enumerate(marker_context(raw.removeprefix("\ufeff"), (span[0] - int(raw.startswith("\ufeff")),
                                                                            span[1] - int(raw.startswith("\ufeff")))).split("\n")):
            lines.append(f"    >{line_no + i:>4}| {row}")
    if note is not None:
        lines.append(f"  writer: tidy --file {shlex.quote(str(note))} --id REPLY --expect-line '<the > line>' "
                     f"(commands and examples: {write_guard.WRITER} -h)")
    return "\n".join(lines)


def settle_tracked(marker: tuple, raw: str, note: Path | None, what: str, tidy: set) -> None:
    """A tracked change that left needs no reply; Claude's own replies to it that
    outlived it are announced for removal, once per text per poll (`tidy`)."""
    if marker in tidy:
        return
    tidy.add(marker)
    orphans = orphaned_replies(raw, same_text_ids(raw, *marker))
    if orphans:
        print(format_tidy_event(marker, orphans, raw, note), flush=True)
    else:
        diag_log(f"# settled: {what} [{marker[0]}] accepted, rejected or withdrawn (quiet)")


def announce_removed(mid: str, mtype: str, text: str, loc: tuple | None, current: dict,
                     raw: str = "", note: Path | None = None, tidy: set | None = None) -> None:
    """A `-` event on stdout; a tracked change that left (the user accepted or
    rejected it) settles without one (see settle_tracked)."""
    if mtype in TRACKED_TYPES:
        settle_tracked((mtype, text), raw, note, mid, set() if tidy is None else tidy)
    else:
        print(format_removed_event(mid, mtype, text, loc, current), flush=True)


def marker_answered(raw: str, candidate, mid: str, profile: Profile) -> bool:
    """A canonical same-ID answer right after the marker, or, for a CriticMarkup
    comment, a Claude reply anywhere later in its thread; for a tracked change,
    a reply in its thread naming an ID of the same text: removing or adding an
    earlier identical copy renumbers the rest, and their replies must keep
    counting. The occurrences tried are at least TRACKED_REPLY_FLOOR and grow
    with the note (marks of this kind plus Claude replies). Residuals: a reply
    left beside an unanswered twin by a rejected neighbour counts for the twin,
    and a reply whose copy sat beyond that range stops counting (each a missed
    or repeated reaction to the same text)."""
    reply_ids = same_text_ids(raw, *_qualified_marker(candidate, None)) if candidate.type in TRACKED_TYPES else None
    return (profile.answer_follows(raw, candidate.span[1], mid)
            or (profile is MARKDOWN and raw.startswith("{", candidate.span[0])
                and critic_thread_answered(raw, candidate.span[1], reply_ids)))


def duplicate_groups(added: dict, removed: dict, emitted: dict, pending: dict) -> set:
    """(type, text) groups whose change cannot be pinned to one copy: two or more
    identical markers before or after it, at least one still present. IDs count
    occurrences, so an added or removed copy renumbers the copies after it."""
    before, after = Counter(emitted.values()), Counter(pending.values())
    return {m for m in {*added.values(), *removed.values()}
            if after[m] and max(before[m], after[m]) >= 2}


def format_group_event(marker: tuple, copies: list, was: int, note: Path | None = None,
                       tokens: dict | None = None) -> str:
    """One event for a changed group of identical markers: every current copy with
    its status, ID, target token and line(s), because no copy keeps a provable
    identity by ID; each copy's token pins it by its surroundings."""
    mtype, text = marker
    tokens = tokens or {}
    lines = [f'* duplicates [{mtype}] "{snippet(text, TEXT_CAP)}": {len(copies)} cop{"y" if len(copies) == 1 else "ies"} '
             f"(was {was}); identical requests share IDs by position, so check each copy"]
    for mid, status, loc in copies:
        tok, reason = tokens.get(mid, (None, "store error"))
        target = f" target {tok}" if tok else f" no target token ({NO_TOKEN.get(reason, reason)})"
        lines.append(f"  {status:<8} {mid} L{loc[0] if loc else '?'}{target if note is not None else ''}")
        for line_no, is_anchor, line_text in (loc[2] if loc else ()):
            if is_anchor:
                lines.append(f"    >{line_no:>4}| {line_text}")
    if note is not None:
        reasons = [tokens.get(mid, (None, "store error")) for mid, _, _ in copies]
        if any(tok for tok, _ in reasons) or not copies:
            lines.append(f"  writer: --file {shlex.quote(str(note))} --target <the copy's token> "
                         f"(commands and examples: {write_guard.WRITER} -h)")
        else:
            lines.append(writer_hint(note, copies[0][0], reasons[0]).replace(
                "writer: no target token (", "writer: no copy has a target token (", 1))
    return "\n".join(lines)


# Control marker prefixes. These are recognized in the file but treated as
# protocol signals rather than user-authored content: they drive watcher mode
# transitions and are filtered out of every emit/initial-banner stream so they
# never surface to Claude as triagable markers.
#
# Currently just PAUSE. Adding others (e.g., RELEASE as an explicit flush
# trigger) is straightforward: add the type here, then handle in the loop.
#
# AUTHOR REQUIREMENT: a control marker must carry a NON-EMPTY author
# parenthetical in every mode and every profile — `<!-- PAUSE: x -->` and
# `// PAUSE(): x` are not control markers, and not content markers either.
# Permissive mode already requires the parenthetical in the pattern; CLOSED-LIST
# mode makes it optional (and is case-insensitive, and auto-adds PAUSE to every
# user prefix list), so without this rule `--prefixes note` on a file containing
# `//pause.example.com/assets` would boot the watcher permanently held. Content
# markers keep the looser closed-list grammar: a spurious content marker costs
# one glance at triage, a spurious control marker silences the watcher.
# Enforced by the shared candidate qualification step.
CONTROL_PREFIXES = frozenset({"PAUSE"})


# Reserved prefixes that never surface as markers at all: CLAUDE(id) comments
# are Claude's own inline answers (written below a kept marker by obs_write
# answer). They match the permissive uppercase+parenthetical pattern, so
# without this filter every answer would echo back as a phantom user marker.
IGNORED_PREFIXES = frozenset({"CLAUDE"})


def _reserved_prefix(marker_type: str) -> bool:
    """True when `marker_type`'s first `-`/`_`-delimited segment is a
    reserved prefix (see IGNORED_PREFIXES) — covers the whole family
    (`CLAUDE-NOTE`, `CLAUDE_X`, ...), Claude's own boilerplate, not just an
    exact `CLAUDE` match. `marker_type` must already be uppercased by the
    caller, matching every existing call site's convention."""
    return re.split(r"[-_]", marker_type, maxsplit=1)[0] in IGNORED_PREFIXES


def _signoff_would_empty(text: str, mtype: str, signoff: str | None) -> bool:
    """True when applying the SAME sign-off termination `_qualified_marker`
    uses (cut at the FIRST occurrence of the symbol, then rstrip) would leave
    nothing: the candidate's only content is the sign-off symbol itself, so
    no case/author fix would ever make it fire. A no-op (never True) when
    the symbol is absent from `text` — that absence is what makes a
    `no-signoff` reason meaningful in the first place — or when `mtype` is a
    control prefix (sign-off exempt, same as `_qualified_marker`)."""
    if not (signoff and mtype.upper() not in CONTROL_PREFIXES):
        return False
    idx = text.find(signoff)
    if idx == -1:
        return False
    return not text[:idx].rstrip()


def cursor_in_comment(rel: str) -> str:
    """Ask the running Obsidian app whether the cursor sits inside an HTML or CriticMarkup
    comment in the watched note. Returns 'in', 'out', 'nofocus', or 'unknown'.

    'out' is a POSITIVE observation (Obsidian focused, cursor demonstrably
    outside any comment) — callers may treat it as a completion signal.
    'nofocus' means Obsidian doesn't have keyboard focus or the watched note
    isn't the active file: the cursor tells us nothing about the user's
    editing (they may be typing in another app) — callers must fall back to
    time-based debounce, never to the fast path. Any transport/parse problem
    is 'unknown' (same fallback) so the watcher keeps working without Obsidian.
    """
    open_js = json.dumps(MARKER_OPEN)
    close_js = json.dumps(MARKER_CLOSE)
    # Cursor position within the closing delimiter itself still counts as
    # "inside": off <= close + (len(delimiter) - 1).
    close_slack = len(MARKER_CLOSE) - 1
    code = (
        f"(() => {{ const rel = {json.dumps(rel)}; if (!document.hasFocus()) return 'NOFOCUS'; "
        "const af = app.workspace.getActiveFile(); "
        "if (!af || af.path !== rel) return 'NOFOCUS'; "
        "const leaves = app.workspace.getLeavesOfType('markdown')"
        ".filter(l => l.view.file?.path === rel); "
        # note may be open in several panes: prefer the active one's cursor
        "const leaf = leaves.find(l => l === app.workspace.activeLeaf) || leaves[0]; "
        # no editor to inspect = no positive observation, not a completion signal
        "if (!leaf || !leaf.view.editor) return 'NOFOCUS'; "
        "const ed = leaf.view.editor; "
        # window focus is not editor focus: sidebar/palette leave a stale cursor;
        # no hasFocus API = no positive observation (fail closed to NOFOCUS)
        "if (typeof ed.hasFocus !== 'function' || !ed.hasFocus()) return 'NOFOCUS'; "
        "const t = ed.getValue(); "
        "const off = ed.posToOffset(ed.getCursor()); "
        f"const open = off === 0 ? -1 : t.lastIndexOf({open_js}, off - 1); "
        "if (open !== -1) { "
        f"const close = t.indexOf({close_js}, open); "
        f"if (close === -1 || off <= close + {close_slack}) return 'IN'; }} "
        # Include metadata openers and unfinished bodies; raw buffer offsets
        # work for mid-line comments and comments rewrapped across lines.
        f"const critic = new RegExp({json.dumps(CRITIC_OPEN)}, 'g'); "
        "for (const m of t.matchAll(critic)) { "
        "if (m.index >= off) break; "
        "const close = t.indexOf('<<}', m.index + m[0].length); "
        "if (close === -1 || off <= close + 2) return 'IN'; } "
        # A tracked change being typed holds too, its opening `{` included
        # (backspace-deletion leaves the cursor at the mark's start). Its closer
        # is searched past complete comments inside it (opaque, as in the parser);
        # an unclosed one inside it means still composing.
        "const closeOf = (p, c) => { for (;;) { const k = t.indexOf(c, p); if (k === -1) return -1; "
        "critic.lastIndex = p; const m = critic.exec(t); const h = t.indexOf('<!--', p); "
        "const nested = []; if (m && m.index < k) nested.push([m.index, m.index + m[0].length, '<<}']); "
        "if (h !== -1 && h < k) nested.push([h, h + 4, '-->']); "
        # as in the parser, a mark body holds no other mark opener: one before the
        # closer means this opener is unclosed, never borrowing a later mark's end
        f"const mo = new RegExp({json.dumps(_MARK_OPEN)}, 'g'); mo.lastIndex = p; const n = mo.exec(t); "
        "if (n && n.index < k && !(nested.length && nested.some(([a]) => a < n.index))) return -1; "
        "if (!nested.length) return k; "
        "const [, body, cl] = nested.sort((a, b) => a[0] - b[0])[0]; "
        "const e = t.indexOf(cl, body); if (e === -1) return -1; p = e + cl.length; } }; "
        # A mark opener inside a comment (or after an unclosed one), a code span or a
        # fence is quoted text: it must never hold the comments' delivery.
        "const spans = []; for (const m of t.matchAll(critic)) { const e = t.indexOf('<<}', m.index + m[0].length); "
        "spans.push([m.index, e === -1 ? t.length : e + 3]); } "
        # (a backtick fence's info string has no backticks; `**Anchor:**` lines are
        # the sidecar protocol's quoted markers, as in the parser's marker view)
        "for (const m of t.matchAll(/^ {0,3}(?:(`{3,})(?=[^`\\n]*$)[\\s\\S]*?(?:\\n {0,3}\\1`*[ \\t]*$|(?![\\s\\S]))"
        "|(~{3,})[\\s\\S]*?(?:\\n {0,3}\\2~*[ \\t]*$|(?![\\s\\S])))"
        "|^\\s*\\*\\*Anchor:\\*\\*.*$|(?<!`)(`+)(?!`)[^\\n]*?(?<!`)\\3(?!`)/gm)) "
        "spans.push([m.index, m.index + m[0].length]); "
        "for (let p = 0, h; (h = t.indexOf('<!--', p)) !== -1; ) { const e = t.indexOf('-->', h + 4); "
        "spans.push([h, e === -1 ? t.length : e + 3]); if (e === -1) break; p = e + 3; } "
        "const quoted = (i) => spans.some(([a, b]) => a < i && i < b); "
        f"for (const [o, c] of {json.dumps([[CRITIC_PREFIX + o, c] for _, o, c in TRACKED_MARKS])}) {{ "
        "for (const m of t.matchAll(new RegExp(o, 'g'))) { "
        "if (m.index > off) break; "
        "if (quoted(m.index)) continue; "
        "const close = closeOf(m.index + m[0].length, c); "
        # A mark holds only from the cursor's own paragraph (the plugin refuses marks
        # spanning blocks): a stray opener elsewhere, however quoted and whatever
        # closer it finds, never holds the whole note.
        "if (/\\n[ \\t]*\\n/.test(t.slice(m.index, off))) continue; "
        "if (close === -1 || off < close + c.length) return 'IN'; } } "
        "return 'OUT'; })()"
    )
    argv = eval_argv(code)
    if len(argv[-1].encode("utf-8")) > EVAL_CODE_MAX:
        return "unknown"  # never sent: see EVAL_CODE_MAX
    try:
        r = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            **EVAL_OUTPUT,
            timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return "unknown"
    val = r.stdout.strip().removeprefix("=> ")
    if val in ("IN", "OUT", "NOFOCUS"):
        return val.lower()
    return "unknown"


def diag_log(msg: str) -> None:
    """All watcher diagnostics go to stderr only: under the Monitor tool
    every stdout line costs the host a full model turn, and internal state is
    not host-actionable. Stderr lands in the
    task output file; the timestamp makes incident reconstruction possible
    there. Callers supply their own `# <channel>: ` prefix."""
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def guard_log(msg: str) -> None:
    """Cursor-guard diagnostics (see diag_log)."""
    diag_log(f"# cursor-guard: {msg}")


# Per-entry expiry bounds stale pre-acks, including the pre-mutation crash window.
ACK_TTL = 300.0


def ack_path_for(file: Path) -> Path:
    """Sidecar ack file next to the watched file: `.<filename>.coedit-acks`.
    Resolved, so a writer and a watcher given different spellings agree."""
    file = file.resolve()
    return file.parent / f".{file.name}.coedit-acks"


def ack_lock_path(path: Path) -> Path:
    """Lock inode for an ack file: out of the vault, at a location every process of
    this user computes identically (no TMPDIR dependence), keyed by the canonical
    parent plus the sidecar's own name so replacing the sidecar keeps the lock."""
    locks = write_guard.state_dir() / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    key = str(path.parent.resolve() / path.name)
    return locks / (hashlib.sha1(key.encode()).hexdigest()[:16] + ".lock")


@contextmanager
def ack_entries(path: Path):
    """Locked read/modify/write of live entries.

    Legacy bare IDs acquire a timestamp on their first read. Errors propagate
    so the writer can refuse before mutation; watcher wrappers log and continue.
    """
    with state.locked_text(path, ack_lock_path(path)) as contents:
        now = time.time()
        entries = {}
        for line in (contents.text or "").split("\n"):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = line.strip().split("\t")
            try:
                stamp = float(parts[1]) if len(parts) == 2 else now
            except ValueError:
                continue
            if len(parts) <= 2 and now - ACK_TTL <= stamp <= now:
                entries[parts[0]] = stamp
        yield entries
        contents.text = "".join(f"{mid}\t{stamp}\n" for mid, stamp in sorted(entries.items())) or None


def read_acks(path: Path) -> set[str]:
    """Read and expire entries under the shared lock; tolerate watcher I/O errors."""
    if not path.exists():
        return set()  # nothing to consume and no reason to create a lock file
    try:
        with ack_entries(path) as entries:
            return set(entries)
    except (OSError, UnicodeError) as e:
        diag_log(f"# ack: unreadable ack file ({e}) — ignoring")
        return set()


def consume_acks(path: Path, used: set[str]) -> None:
    """Consume only honored IDs under the lock, preserving concurrent additions."""
    try:
        with ack_entries(path) as entries:
            for mid in used:
                entries.pop(mid, None)
    except (OSError, UnicodeError) as e:
        diag_log(f"# ack: could not update ack file ({e})")


def split_content_and_control(markers: dict) -> tuple[dict, dict]:
    """Partition a marker dict into (content, control) by type prefix."""
    content = {}
    control = {}
    for mid, (mtype, mtext) in markers.items():
        if mtype.upper() in CONTROL_PREFIXES:
            control[mid] = (mtype, mtext)
        else:
            content[mid] = (mtype, mtext)
    return content, control


def resolve_cursor_guard_availability(
    file: Path, cursor_guard: str, profile: Profile | None = None
) -> tuple[str | None, str | None]:
    """Decide whether the cursor guard is available for this watch session.

    Returns (guard_rel, guard_off_reason): ``guard_rel`` is the file's
    vault-relative POSIX path (what gets passed to ``cursor_in_comment``)
    when the guard is available, else None with ``guard_off_reason`` set to
    a human-readable explanation. Pure decision logic — no Obsidian probe is
    spawned; ``shutil.which`` only checks PATH.

    Two independent gates keep the Obsidian probe away from non-markdown
    files, and both are needed:

      - ``profile.cursor_probe`` is False (typst, latex, and every later
        profile).
      - the extension escape hatch ``NO_CURSOR_PROBE_EXTENSIONS`` (.tex/.typ),
        which still matters when a profile is FORCED onto one of those files:
        ``--profile markdown ~/Notes/paper.tex`` would otherwise pass the
        first gate (markdown's cursor_probe is True) and probe Obsidian for a
        file Obsidian does not edit.

    Every other extension (.md, .markdown, .MD, extensionless, anything
    unknown) falls through to the vault-relative + obsidian-on-PATH checks,
    unchanged. ``profile`` defaults to None (no profile gate)."""
    guard_off_reason = None
    file_suffix = file.suffix.lower()
    if profile is not None and not profile.cursor_probe:
        guard_rel = None
        guard_off_reason = f"cursor guard unavailable for {profile.name} profile"
    elif file_suffix in NO_CURSOR_PROBE_EXTENSIONS:
        guard_rel = None
        guard_off_reason = f"cursor guard unavailable for {file_suffix} files"
    else:
        guard_rel = vault_relpath(file)
        if guard_rel is None:
            guard_off_reason = f"file outside vault ({VAULT_LABEL})"
    if cursor_guard == "off":
        guard_rel = None
        guard_off_reason = "disabled by --cursor-guard off"
    elif guard_rel is not None and not shutil.which(OBSIDIAN):
        guard_rel = None
        guard_off_reason = "obsidian CLI not on PATH"
    elif guard_rel is not None and write_guard.sandboxed():
        guard_rel = None
        guard_off_reason = "sandboxed: the obsidian CLI cannot run here"
    return guard_rel, guard_off_reason


def main() -> int:
    write_guard.utf8_streams()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="File to watch")
    parser.add_argument(
        "--prefixes", metavar="LIST",
        default=None,
        help="Comma-separated marker prefixes to restrict to. "
        "Default is permissive: any uppercase prefix.",
    )
    parser.add_argument(
        "--debounce", metavar="SECONDS",
        type=float,
        default=15.0,
        help="Content-stable seconds before emitting (default: 15). "
        "Also the window a near-miss must persist before it is "
        "reported on stderr",
    )
    parser.add_argument(
        "--poll", metavar="SECONDS", type=float, default=2.0, help="Poll interval seconds (default: 2)"
    )
    parser.add_argument(
        "--cursor-guard",
        choices=["auto", "on", "off"],
        default="auto",
        help="Hold emission while the user's cursor is inside "
        "a marker comment in the watched note (needs the "
        "obsidian CLI + note inside the vault; markdown only). "
        "auto = on when available (default)",
    )
    parser.add_argument(
        "--settle", metavar="SECONDS",
        type=float,
        default=3.0,
        help="Stability seconds before emitting when the "
        "cursor guard positively observes the cursor "
        "outside a comment (default: 3; 0 = next poll). "
        "Coalesces cut-paste/undo churn; NOT a "
        "composition heuristic",
    )
    parser.add_argument(
        "--removal-grace", metavar="SECONDS",
        type=float,
        default=30.0,
        help="Seconds a LONE removal is held before emitting "
        "(default: 30; 0 = emit immediately). If the marker "
        "reappears within the window the removal is cancelled "
        "silently — that shape is a cut-paste move",
    )
    parser.add_argument(
        "--profile",
        choices=sorted(PROFILES),
        default=None,
        # argparse %-formats help strings, so a literal `%` in a profile's
        # comment_desc (latex: "a % line comment") must be doubled or
        # add_argument raises "badly formed help string" at import time.
        help=(
            "Override the marker/exclusion/heading profile "
            "(default: by file extension, markdown for unknown). "
            + ", ".join(f"{p.name} = {p.comment_desc}" for p in PROFILES.values())
        ).replace("%", "%%"),
    )
    parser.add_argument(
        "--require-signoff",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Markers are invisible until their text contains "
        "the sign-off symbol (see --signoff); its first occurrence ends the body. Default "
        "depends on the profile: off for markdown (the cursor "
        "guard covers composition there), on otherwise",
    )
    parser.add_argument(
        "--signoff", metavar="SYMBOL",
        default=";;",
        help="Sign-off symbol for --require-signoff "
        "(default: ';;'; stripped from emitted text; can "
        "be a speakable word for dictation, e.g. 'over over')",
    )
    parser.add_argument(
        "--context", metavar="N",
        type=int,
        default=2,
        help="Lines of surrounding file context printed under "
        "each added-marker event (N before / N after; "
        "default: 2; 0 = header line only)",
    )
    parser.add_argument("--ignore-under-heading", action="append", default=[], metavar="TITLE",
                        help="Ignore content under headings equal to TITLE or starting with TITLE "
                             "plus whitespace (any level, optional # prefix; repeatable); PAUSE stays active")
    args = parser.parse_args()

    if args.context < 0:
        print("!! --context must be >= 0", file=sys.stderr, flush=True)
        return 1

    # Profile dispatch happens before the remaining validation because the
    # sign-off default is a profile property (tri-state flag: None means
    # "whatever this format wants").
    profile = get_profile(args.file, args.profile)
    require_signoff = (
        profile.default_signoff
        if args.require_signoff is None
        else args.require_signoff
    )

    if require_signoff and not args.signoff.strip():
        print("!! --signoff must be a non-empty symbol", file=sys.stderr, flush=True)
        return 1
    if not (0 <= args.settle < float("inf")):
        print(
            "!! --settle must be a non-negative finite number of seconds",
            file=sys.stderr,
            flush=True,
        )
        return 1
    if not (0 <= args.removal_grace < float("inf")):
        print(
            "!! --removal-grace must be a non-negative finite number of seconds",
            file=sys.stderr,
            flush=True,
        )
        return 1

    if not args.file.exists():
        print(f"!! File not found: {args.file}", file=sys.stderr, flush=True)
        return 1

    args.file = write_guard.real_path(args.file)
    signoff = args.signoff if require_signoff else None

    # Register for the write guard hook (write_guard.py) before announcing
    # anything: the note is protected from direct writes exactly while this
    # process holds the entry's lock, which the kernel releases on any exit.
    try:
        guard_handle = write_guard.register(args.file)
    except OSError as e:
        hint = (" (sandboxed: run the watcher outside the sandbox; in Claude Code launch it exactly as "
                "`python3 -u ~/.claude/skills/co-edit/scripts/watch_markers.py ...`, which the settings "
                "exclude from the sandbox)" if write_guard.sandboxed() else "")
        print(f"!! cannot register with the write guard: {e}{hint}", file=sys.stderr, flush=True)
        return 1
    atexit.register(write_guard.unregister, guard_handle)
    note_path = args.file

    # Cursor guard: resolve availability once at startup.
    guard_rel, guard_off_reason = resolve_cursor_guard_availability(
        args.file, args.cursor_guard, profile
    )
    if args.cursor_guard == "on" and guard_rel is None:
        print(
            f"!! --cursor-guard on requested but unavailable: {guard_off_reason}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    if args.prefixes:
        user_prefixes = [p.strip() for p in args.prefixes.split(",") if p.strip()]
        # Always include control prefixes (PAUSE, ...) so the pause mechanism
        # works regardless of how the caller restricts content prefixes.
        # Without this, `--prefixes NOTE,TODO` would silently disable PAUSE
        # detection because the regex wouldn't match PAUSE markers at all.
        prefixes = sorted(set(user_prefixes) | CONTROL_PREFIXES)
    else:
        prefixes = None  # permissive default — already matches any uppercase prefix
    pattern = profile.build_pattern(prefixes)
    relaxed_pattern = profile.build_pattern(prefixes, relaxed=True)

    # State:
    #   emitted = the set of CONTENT markers we've already announced (last stable state)
    #   pending = the set of CONTENT markers we currently see in the file
    #   stable_since = wall time when `pending` last changed
    #   held = whether a PAUSE control marker is currently present
    #   last_locs = last-seen location per marker id — display metadata only,
    #               never part of any stability/delta comparison; entries
    #               survive marker removal so `-` events can report the
    #               last-known line + heading
    #   tombstones = removals held in the grace window, id -> {deadline,
    #               marker, loc}. A tombstoned removal has NOT been announced,
    #               so its id STAYS in `emitted` (which is by definition what
    #               the consumer believes exists) until the tombstone resolves.
    #   release_flush = a PAUSE release happened; the next emission pass emits
    #               removals immediately (explicit readiness signal)
    # Marker dict shape: {id: (type, text)}
    initial_raw = _read_snapshot(args.file)
    initial_all, last_locs = extract_markers(
        args.file, pattern, signoff, args.context, profile, raw=initial_raw, ignore_under_heading=args.ignore_under_heading
    )
    initial_content, initial_control = split_content_and_control(initial_all)
    emitted = initial_content
    pending = dict(emitted)
    stable_since = time.time()
    held = bool(
        initial_control
    )  # boot into held mode if PAUSE marker present at startup
    tombstones: dict[str, dict] = {}
    tidy: set[tuple] = set()
    release_flush = False
    ack_path = ack_path_for(args.file)
    cursor_holding = False  # an active cursor hold is in effect
    guard_degraded = False  # for transition logging only
    no_signal_since = None
    no_signal_streak = 0  # consecutive no-signal polls (nofocus/unknown) while holding
    # An active hold must survive transient signal loss — eval flakes
    # (Electron spawns fail now and then) AND
    # momentary focus loss (a dictation overlay steals focus
    # mid-composition; cmd-tab flicker) — otherwise one bad poll converts
    # "hold until the cursor leaves" into debounce-from-stale-stable_since,
    # which emits a half-composed marker immediately if the user had been
    # thinking for longer than the debounce.
    # But not forever: if the user genuinely left Obsidian to edit elsewhere
    # (or Obsidian quit), the hold must degrade to plain debounce.
    NO_SIGNAL_STREAK_LIMIT = 5

    # Initial banner
    prefix_display = ",".join(prefixes) if prefixes else "(permissive)"
    guard_display = "on" if guard_rel else f"off ({guard_off_reason})"
    signoff_display = f" signoff={args.signoff!r}" if signoff else ""
    # The `profile=` field appears ONLY for non-markdown profiles: markdown
    # banners leave it out, which keeps their format stable for readers.
    profile_display = f" profile={profile.name}" if profile is not MARKDOWN else ""
    print(
        f"# watch_markers: {args.file} prefixes={prefix_display} "
        f"debounce={args.debounce}s poll={args.poll}s "
        f"cursor-guard={guard_display}{signoff_display} "
        f"removal-grace={args.removal_grace:g}s{profile_display}",
        flush=True,
    )
    print(
        f"# pause control: drop a {profile.pause_line} marker in the "
        "file to hold emission; remove it to flush",
        flush=True,
    )
    answered = {mid for mid, _, candidate in iter_markers(initial_raw, profile, pattern, signoff)
                if mid in emitted and marker_answered(initial_raw, candidate, mid, profile)}
    print(
        f"# initial markers: {len(emitted)} content"
        f"{f', {len(answered)} answered (not listed)' if answered else ''}"
        f"{f', {len(initial_control)} control (PAUSE present — booting held)' if initial_control else ''}",
        flush=True,
    )
    listed = [mid for mid in sorted(emitted) if mid not in answered]
    # One store update for the whole listing; no lines are printed, so no line witness.
    startup_tokens = event_tokens(initial_raw, profile, pattern, signoff, note_path, listed, False) if listed else {}
    for mid in listed:
        mtype, text = emitted[mid]
        # location-enriched like `+` events, but no context block: startup
        # lists can be long and arrive as one batch anyway
        tok, reason = startup_tokens.get(mid, (None, "store error"))
        target = f" target {tok}" if tok else f" no target token ({NO_TOKEN.get(reason, reason)})"
        print(f"  {event_desc(mid, mtype, text, last_locs.get(mid))}{target}", flush=True)

    def regroup(marker, live, raw):
        """Replace the announced state of a group of identical markers with its live
        copies; return (copies, announced count before, every ID the group held)."""
        known = ({k for k, m in emitted.items() if m == marker}
                 | {k for k, t in tombstones.items() if t["marker"] == marker})
        was = sum(1 for m in emitted.values() if m == marker)
        for k in known:
            emitted.pop(k, None)
            tombstones.pop(k, None)
        found = {mid: c for mid, _, c in iter_markers(raw, profile, pattern, signoff)}
        copies = sorted(((k, "answered" if k in found and marker_answered(raw, found[k], k, profile) else "open",
                          last_locs.get(k)) for k, m in live.items() if m == marker),
                        key=lambda c: c[2][0] if c[2] else 0)
        emitted.update((k, marker) for k, _, _ in copies)
        return copies, was, known | {k for k, _, _ in copies}

    # Near-miss diagnostics (stderr only). Per key: when it was first seen,
    # and whether it has been reported. A key is reported once it has been
    # continuously present for the debounce window — mid-dictation `;;`-less
    # text must not be announced on every poll — and forgotten as soon as it
    # is absent, so a genuinely reappearing near-miss reports again.
    # Independent of the marker stability hash and of the cursor guard, and
    # reported while PAUSE-held too: this is diagnosis, not emission.
    near_miss_state: dict[tuple, dict] = {}
    startup_near_misses = extract_near_misses(
        args.file, pattern, relaxed_pattern, signoff, profile, raw=initial_raw, ignore_under_heading=args.ignore_under_heading
    )
    boot_time = time.time()
    for key, (line_no, line_text) in startup_near_misses.items():
        # Everything present at startup is marked reported. The fixable
        # reasons are announced now (the user is being told about a file they
        # just handed us); `quoted` is not — a pre-existing quoted marker is
        # documentation about the protocol, and only becomes interesting when
        # someone writes one DURING the session.
        near_miss_state[key] = {
            "first_seen": boot_time,
            "reported": True,
            "loc": (line_no, line_text),
        }
        if key[0] != "quoted":
            diag_log(f"# near-miss: L{line_no} {key[0]} — {line_text}")

    while True:
        try:
            time.sleep(args.poll)

            # One read per poll: both extractors see the identical snapshot
            # rather than each independently re-reading the file (a torn read
            # apart, on a file mid-save, could otherwise show the two passes
            # slightly different content).
            poll_raw = _read_snapshot(args.file)

            all_markers, locs_now = extract_markers(
                args.file, pattern, signoff, args.context, profile, raw=poll_raw, ignore_under_heading=args.ignore_under_heading
            )
            last_locs.update(locs_now)

            # Near-misses first, before any `continue` below can skip them:
            # they must be reported while a delta is in flight and while
            # PAUSE-held, on their own per-key clock.
            near_misses_now = extract_near_misses(
                args.file, pattern, relaxed_pattern, signoff, profile, raw=poll_raw, ignore_under_heading=args.ignore_under_heading
            )
            now_nm = time.time()
            for key, loc in near_misses_now.items():
                state = near_miss_state.get(key)
                if state is None:
                    state = {"first_seen": now_nm, "reported": False, "loc": loc}
                    near_miss_state[key] = state
                else:
                    state["loc"] = loc
                if not state["reported"] and now_nm - state["first_seen"] >= (
                    args.debounce
                ):
                    line_no, line_text = state["loc"]
                    diag_log(f"# near-miss: L{line_no} {key[0]} — {line_text}")
                    state["reported"] = True
            for key in list(near_miss_state):
                if key not in near_misses_now:
                    near_miss_state.pop(key)

            current, control = split_content_and_control(all_markers)
            paused = bool(control)

            # Mode transitions driven by PAUSE marker presence/absence.
            if paused:
                cursor_holding = False
                no_signal_streak = 0
                no_signal_since = None
            if paused and not held:
                print(
                    "# held: PAUSE marker detected in file — emission paused "
                    "(remove the PAUSE comment to flush)",
                    flush=True,
                )
                held = True
            elif not paused and held:
                print(
                    "# released: PAUSE marker removed — flushing accumulated deltas",
                    flush=True,
                )
                held = False
                # Bypass debounce on release — the user signaled readiness by
                # removing the marker, so emit on the next stable-state pass
                # without waiting another debounce window.
                stable_since = 0
                # ...and bypass the removal grace for that flush: the release
                # is an explicit "I'm done editing" signal, so a lone removal
                # accumulated during the pause is a real removal, not a move
                # in progress.
                release_flush = True
                # Pre-existing tombstones flush too: zero their deadlines so
                # the resolution block below emits them this same poll (a
                # marker restored during the pause still cancels first — the
                # presence check runs before the deadline check).
                for ts in tombstones.values():
                    ts["deadline"] = 0.0

            tidy.clear()  # settled texts announced this poll

            if tombstones and not held:
                # Resolve on every un-held poll, including polls where content
                # is still in flight: a marker pasted back mid-typing must
                # cancel its tombstone before the deadline can fire. While
                # held, tombstones are frozen — deadlines that lapse during a
                # pause resolve on the first un-held poll, presence checked
                # first so a marker restored during the pause cancels cleanly.
                now = time.time()
                for tid in list(tombstones):
                    if tid not in tombstones:  # retired with its group above
                        continue
                    if tid in current:
                        diag_log(
                            f"# removal-grace: {tid} reappeared — "
                            "removal cancelled (move)"
                        )
                        tombstones.pop(tid)  # id never left `emitted`
                    elif now >= tombstones[tid]["deadline"]:
                        mtype, text = tombstones[tid]["marker"]
                        loc = tombstones[tid]["loc"]
                        if (mtype, text) in current.values():
                            # An identical copy survives (e.g. two deleted, one restored):
                            # the ID stays announced as an outstanding removal, so the
                            # gated emission below announces the group (acks included).
                            tombstones.pop(tid)
                            continue
                        announce_removed(tid, mtype, text, loc, current, poll_raw, note_path, tidy)
                        emitted.pop(tid, None)
                        tombstones.pop(tid)

            if current != pending:
                # In-flight change. Reset the stability clock.
                # (Runs in held mode too: pending keeps tracking; we just
                # won't emit until released.)
                # cursor_holding deliberately survives this branch: the hold
                # spans the whole composition episode, not one stable stretch
                # between typing bursts.
                pending = current
                stable_since = time.time()
                if not (pending.keys() - emitted.keys() or
                        emitted.keys() - pending.keys() - tombstones.keys()):
                    cursor_holding = False
                    no_signal_streak = 0
                    no_signal_since = None
                continue

            if held:
                # Held: don't emit, don't update `emitted`. Pending stays in
                # sync with the file; emission catches up on release.
                continue

            outstanding_added = pending.keys() - emitted.keys()
            outstanding_removed = emitted.keys() - pending.keys() - tombstones.keys()
            if not outstanding_added and not outstanding_removed:
                # No actionable delta vs last emission: any remaining
                # difference is a tombstoned removal still awaiting
                # resolution. Bailing here also keeps the cursor-guard
                # subprocess from running every poll for a tombstone's
                # whole lifetime.
                cursor_holding = False  # delta collapsed; nothing being held
                no_signal_streak = 0
                no_signal_since = None
                # A PAUSE release with nothing to flush must not leave the
                # grace bypass armed for some unrelated removal minutes later.
                release_flush = False
                continue

            # Three-tier emission gate (see module docstring):
            #   cursor IN a comment  -> hold indefinitely (leaving = done)
            #   cursor observed OUT  -> short --settle window
            #   no positive signal   -> full --debounce (Obsidian unfocused /
            #                           note not active / eval unavailable /
            #                           guard off)
            # Guard status lines go through guard_log (stderr, timestamped) —
            # see its docstring for why they must never touch stdout.
            window = args.debounce
            if guard_rel is not None:
                verdict = cursor_in_comment(guard_rel)
                if verdict != "unknown":
                    # any successful eval (nofocus included) clears the
                    # degraded flag; only positive cursor observations
                    # reset the hold-tolerance streak
                    guard_degraded = False
                if verdict in ("in", "out"):
                    no_signal_streak = 0
                    no_signal_since = None
                if verdict == "in":
                    if not cursor_holding:
                        guard_log(
                            "cursor inside a comment — holding emission until it leaves"
                        )
                        cursor_holding = True
                    continue
                if cursor_holding and verdict in ("nofocus", "unknown"):
                    # transient signal loss (focus blip, eval flake) must not
                    # end an active hold and instantly emit. The streak counts
                    # guard OBSERVATIONS, not wall-clock polls: content-change
                    # polls skip the guard entirely, so a hold can outlive
                    # LIMIT*poll seconds while the file is actively changing —
                    # extra delay, never premature emission.
                    no_signal_streak += 1
                    if no_signal_since is None:
                        no_signal_since = time.monotonic()
                    if (no_signal_streak < NO_SIGNAL_STREAK_LIMIT
                            or time.monotonic() - no_signal_since < NO_SIGNAL_HOLD_S):
                        continue
                if verdict == "unknown" and not guard_degraded:
                    guard_log(
                        "check failed (obsidian eval unavailable?) — "
                        "falling back to plain debounce"
                    )
                    guard_degraded = True
                if cursor_holding:
                    # only an observed 'out' counts as the completion gesture;
                    # sustained nofocus/unknown ends the hold and falls back to time
                    guard_log(
                        "released"
                        if verdict == "out"
                        else "signal lost — reverting to debounce"
                    )
                    cursor_holding = False
                    no_signal_streak = 0
                    no_signal_since = None
                if verdict == "out":
                    window = args.settle

            if time.time() - stable_since < window:
                # Not stable long enough for the applicable window yet.
                continue

            # Stable + different = emit deltas. Tombstoned ids are excluded
            # from `removed`: they are already in flight through the grace
            # window and must not be re-announced each poll.
            added = {k: pending[k] for k in sorted(pending.keys() - emitted.keys())}
            removed = {
                k: emitted[k]
                for k in sorted(emitted.keys() - pending.keys() - tombstones.keys())
            }

            # Identical markers: a changed group is announced as a whole, never as
            # per-ID +/- that may name the wrong copy. A group that only lost copies,
            # every one acked by the writer, stays quiet (the writer printed the
            # renumbering); an ack is spent on its group either way.
            had_added = bool(added)  # a removal co-stabilized with an addition skips grace
            groups = duplicate_groups(added, removed, emitted, pending)
            acks = read_acks(ack_path) if removed or groups else set()
            used_acks: set[str] = set()
            for marker in sorted(groups):
                gone = [k for k, m in removed.items() if m == marker]
                missing = [k for k, m in emitted.items() if m == marker and k not in pending]  # tombstoned too
                new = [k for k, m in added.items() if m == marker]
                copies, was, known = regroup(marker, pending, poll_raw)
                hits = known & acks  # IDs get reused within a group: no stale ack may outlive it
                used_acks |= hits
                acks -= known
                for k in gone + new:
                    added.pop(k, None)
                    removed.pop(k, None)
                if marker[0] in TRACKED_TYPES and not new and not (missing and all(k in hits for k in missing)):
                    # A copy the user settled needs no reply (its orphaned replies go);
                    # an open survivor is re-listed, since its ID may have moved.
                    if not all(c[1] == "answered" for c in copies):
                        print(format_group_event(marker, copies, was, note_path, event_tokens(
                        poll_raw, profile, pattern, signoff, note_path, [c[0] for c in copies], args.context > 0)), flush=True)
                    settle_tracked(marker, poll_raw, note_path, "duplicates", tidy)
                elif new or not missing or not all(k in hits for k in missing):
                    print(format_group_event(marker, copies, was, note_path, event_tokens(
                        poll_raw, profile, pattern, signoff, note_path, [c[0] for c in copies], args.context > 0)), flush=True)
                else:
                    diag_log(f"# ack: suppressed self-change of duplicates [{marker[0]}] {marker[1]!r}")

            # Emission happens on the same poll as the last extraction, so
            # last_locs reflects the exact file state being announced.
            for mid, (mtype, text) in added.items():
                print(
                    format_added_event(mid, mtype, text, last_locs.get(mid), note_path, event_tokens(
                        poll_raw, profile, pattern, signoff, note_path, [mid], args.context > 0, args.context)[mid]),
                    flush=True,
                )
            emitted.update(added)

            now = time.time()
            for mid, (mtype, text) in removed.items():
                # last-known locations have served their purpose once the
                # removal is resolved; pop so a long-running watcher doesn't
                # accumulate stale context strings (a re-added marker gets a
                # fresh location from extraction before it can be emitted
                # again). A tombstone carries its own snapshot from here.
                loc = last_locs.pop(mid, None)
                hit = mid if mid in acks else None
                if hit is not None:
                    diag_log(f"# ack: suppressed self-removal {mid} [{mtype}]")
                    used_acks.add(hit)
                    # One ack suppresses ONE removal. Without this, a single
                    # acked duplicate would swallow every same-text removal in
                    # the batch — including a genuine user deletion.
                    acks.discard(hit)
                    emitted.pop(mid, None)
                elif had_added or release_flush or args.removal_grace <= 0:
                    # Co-stabilized with an addition (a reword episode, whose
                    # `- old` / `+ new` pair must stay together), a PAUSE-release
                    # flush, or grace disabled: emit immediately.
                    announce_removed(mid, mtype, text, loc, current, poll_raw, note_path, tidy)
                    emitted.pop(mid, None)
                else:
                    tombstones[mid] = {
                        "deadline": now + args.removal_grace,
                        "marker": (mtype, text),
                        "loc": loc,
                    }
                    diag_log(
                        f"# removal-grace: {mid} [{mtype}] held {args.removal_grace:g}s"
                    )
            if used_acks:
                consume_acks(ack_path, used_acks)
            release_flush = False

        except FileNotFoundError:
            # File got deleted; wait and retry rather than crashing.
            time.sleep(args.poll)
        except KeyboardInterrupt:
            print("# stopped", flush=True)
            return 0
        except Exception as e:
            print(f"!! watch error: {e}", file=sys.stderr, flush=True)
            time.sleep(args.poll)


if __name__ == "__main__":
    sys.exit(main())
