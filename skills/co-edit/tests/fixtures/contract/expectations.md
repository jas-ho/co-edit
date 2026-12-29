# Contract expectations

What a correct profile must extract from each fixture in this directory.
Written BEFORE the Phase 2 implementation, as the seam's acceptance contract;
rewritten for the minimized-exclusions change (markers fire everywhere except
quoted spans), with the fixture files themselves left byte-for-byte unchanged
so every line number quoted below still lines up with `grep -n`.

Conventions:

- **Line** = 1-based physical line in the fixture file (the number the watcher
  prints as `L<n>`), so it lines up with `grep -n`.
- **Heading line idx** = 0-based (what `collect_headings` returns).
- **Occurrence** = the duplicate index that feeds the marker id hash
  (`sha1("TYPE:text:occurrence")[:8]`). All markers here are unique, so every
  occurrence is 0.
- **Text** is post-`normalize()` and post-sign-off-stripping (the string the
  watcher puts in the event), i.e. the trailing ` ;;` is gone when the profile
  runs with sign-off active.

`sample.md` and `sample.typ` are asserted by `tests/test_profiles.py`.
`sample.tex` was written in Phase 2 to pressure-test the interface before the
LaTeX profile existed; since Phase 3 it is asserted by `tests/test_latex.py`,
unchanged and unweakened. Scanner cases the fixture does not carry (minted
`\end` lookalikes, unterminated environments, `\lstinline[opts]`) are asserted
from inline strings in that suite rather than by extending this fixture, so the
line numbers quoted below stay stable.

## The two views

`extract_markers` derives two copies of the raw text, both offset-identical to
it:

| View           | Built by                 | Feeds              | Blanks                                                                          |
| -------------- | ------------------------ | ------------------ | ------------------------------------------------------------------------------- |
| `marker_view`  | `blank_quoted_spans`     | the marker pattern | inline literal spans + markdown `**Anchor:**` lines, with an opaque filler       |
| `heading_view` | `strip_excluded_regions` | `collect_headings` | everything: fences, frontmatter, link-refs, raw, block comments, verbatim envs   |

So a region being in the heading view's exclusion table says **nothing** about
whether a marker inside it fires. A marker fires unless it is *quoted*: inside
a single-line backtick span (markdown, typst), inside
`\verb`/`\verb*`/`\lstinline` (LaTeX), or on a `**Anchor:**` sidecar line.
Marker text is sliced from the RAW file at the match's `text` span, so a quoted
span *inside* a marker survives verbatim, backticks included.

---

## sample.md — markdown profile

### Markers (permissive mode, no sign-off)

| Line | Type     | Text                    | Occurrence |
| ---- | -------- | ----------------------- | ---------- |
| 7    | TODO     | first contract marker   | 0          |
| 12   | TODO     | fenced, matches         | 0          |
| 17   | QUESTION | second contract marker? | 0          |

Line 12's marker matches: a marker inside a ``` fence **does** fire. Fences
are a heading-view exclusion only; a user who types a marker into a code
example means it.

### Headings — `collect_headings` output

| line idx0 | level | title       |
| --------- | ----- | ----------- |
| 4         | 2     | Section One |
| 14        | 3     | Nested Two  |

`# Contract Sample` (idx 0, level 1) is dropped by the single-H1 title-drop
heuristic: a document with exactly one H1 uses it as the document title, not
as a section. Unchanged: heading collection still runs on the fully cleaned
text, so nothing inside the fence can become a heading.

### Heading chains

- line 7 marker → `Section One`
- line 12 marker → `Section One`
- line 17 marker → `Section One > Nested Two`

---

## sample.typ — typst profile

Markers fire **anywhere on any line**: the former `^[ \t]*//` standalone anchor
is gone. Trailing comments, `///` doc comments, string literals, `/* */` block
comments and multi-line raw blocks all carry markers.

### Markers (permissive mode, sign-off `;;` active — the typst default)

| Line | Type     | Text                 | Occurrence |
| ---- | -------- | -------------------- | ---------- |
| 7    | TODO     | first typst marker   | 0          |
| 9    | TODO     | nope                 | 0          |
| 12   | TODO     | inside block comment | 0          |
| 18   | TODO     | three backtick block | 0          |
| 22   | TODO     | four backtick block  | 0          |
| 28   | TODO     | multiline raw        | 0          |
| 31   | NOTE     | trailing             | 0          |
| 35   | QUESTION | second typst marker? | 0          |

Eight markers. One marker-lookalike still does not surface:

| Line | Why it does not surface                                                                              |
| ---- | ------------------------------------------------------------------------------------------------------ |
| 15   | inside a **single-line** inline raw span — the one typst marker exclusion. Blanked in `marker_view`.    |

Line 9 is worth stating precisely: `#let x = "// TODO(robin): nope ;;"` — the
marker fires; string literals are not an exclusion. Its raw text (to end of
line) is `nope ;;"`, with a trailing `"` closing the typst string. Sign-off
now TERMINATES the body at the sign-off symbol's FIRST occurrence rather than
requiring the text to end with it, so the text is cut at that `;;` and
everything after — the closing `"` included — is discarded and rstripped,
giving the fired text `nope`. With `--no-require-signoff` the same line fires
with the full raw text `nope ;;"` (no cut at all). Either way it is the
sign-off rule shaping the text, not an exclusion.

Lines 18, 22 and 28 are inside raw *blocks*, which span several lines. Only a
raw span that opens and closes on ONE line counts as quoting; a multi-line raw
block is a place a user can legitimately annotate.

Note: a single-line quoted span can still occur INSIDE a multi-line raw block
and remains quoting there — the exclusion is about the SPAN, not about which
region contains it. A line like `` `// TODO(robin): x ;;` `` sitting inside
one of the raw blocks above would still not fire, exactly as a backtick span
embedded inside a Markdown fence does not fire (see `regions-compose.md`
line 13, an inline backtick span inside a ``` fence: the marker view blanks
backtick spans everywhere, fences included, regardless of the surrounding
region's own exclusion status).

Line 23's ` ``` ` run still does not close the 4-backtick block opened on line
21 for the HEADING view (typst closes a run of N≥3 backticks only on a run of
≥N), so line 24 is still blanked there. Verified against `typst 0.15` on this
fixture: `typst eval 'query(raw).map(it => it.text)'` reports exactly four raw
regions (lines 15, 17-19, 21-25, 27-29).

### Headings — `collect_headings` output

| line idx0 | level | title |
| --------- | ----- | ----- |
| 4         | 2     | Sub   |
| 30        | 2     | Other |

- `= Top` (idx 0, level 1) is dropped by the same single-top-level title-drop
  heuristic markdown applies.
- `== Sub <label>` → title `Sub`: a trailing typst label is stripped.
- `== Other // NOTE(robin): trailing ;;` → title `Other`: the trailing line
  comment is not part of the title. (It is now ALSO a marker; the two views
  disagree about that line on purpose.)
- `=nospace` (line 33) is **not** a heading — typst requires whitespace after
  the `=` run.

These match `typst eval 'query(heading).map(it => (it.level, it.body))'`
exactly (Top/1, Sub/2, Other/2), minus the dropped title.

### Heading chains

- lines 7, 12, 18, 22, 28 → `Sub`
- lines 31, 35 → `Other` (a marker on a heading line is about that heading)

### Exclusion cleaning contract

`strip_excluded_regions` on the typst profile blanks `/* */` block comments
and every raw region, is length-preserving, and preserves every newline
position — same contract as the markdown rule table. It does **not** blank
`//` line comments: markers *are* line comments, so they have to survive to
heading collection, which blanks them itself. Since the minimized-exclusions
change this function feeds heading collection ONLY; the marker pass uses
`blank_quoted_spans`.

---

## sample.tex — latex profile

Dispatch: `get_profile(Path("x.tex"))` returns the **latex** profile, whose
`cursor_probe` is False; the `.tex` entry in `NO_CURSOR_PROBE_EXTENSIONS`
remains as the backstop for `--profile markdown` forced onto a `.tex`.

Markers fire **anywhere on any line**: the `^[ \t]*%` standalone anchor is
gone. `%%` dividers and trailing comments after `\section{...}` carry markers.

### Markers (sign-off `;;` active)

| Line | Type     | Text                 | Occurrence |
| ---- | -------- | -------------------- | ---------- |
| 5    | TODO     | first latex marker   | 0          |
| 15   | TODO     | inside verbatim      | 0          |
| 22   | QUESTION | second latex marker? | 0          |

Must NOT match:

| Line | Why                                                                                                           |
| ---- | -------------------------------------------------------------------------------------------------------------- |
| 18   | inside `\verb\|...\|` — the one LaTeX marker exclusion (blanked in `marker_view`)                              |

Line 15 is inside a `verbatim` environment and now **fires**: verbatim
environments are a heading-view exclusion (a `\section` in a listing must not
enter the heading chain), not a marker exclusion.

Note: a single-line `\verb|...|` (or `\lstinline`) span can still occur INSIDE
a verbatim environment's body and remains quoting there — the exclusion is
about the SPAN, not about which region contains it. `\verb|% TODO(robin): x
;;|` sitting inside the `verbatim` block above would still not fire, exactly
as a single-line typst raw span inside a multi-line raw block does not fire
(see the typst section above), and as a Markdown backtick span embedded
inside a fence does not fire (`regions-compose.md` line 13).

Backslash-parity cases that the scanner AND the marker pass must get right:

- line 7: `100\%` — odd backslash run before `%` → escaped, **not** a comment.
  The marker pattern itself has no anchor any more, so it happily matches at
  that `%`; the profile's `accept_match` post-filter
  (`_latex_backslash_run_even` against the raw text) is what rejects it.
- line 9: `\\%` — even backslash run before `%` → a **real** comment starting
  at that `%`. It would be a marker if its text were marker-shaped; here it is
  lowercase prose, so nothing fires. The comment tail must still be excluded
  from any heading/title text.

### Headings — `collect_headings` output

| line idx0 | level | title                               |
| --------- | ----- | ----------------------------------- |
| 10        | 1     | Long \textbf{nested} title continued |
| 19        | 2     | Starred sub                         |

- `\section` → level 1, `\subsection` → level 2 in the 7-macro level map
  (`\part`…`\subparagraph`).
- The optional `[Short {v}]` argument has balanced brackets containing braces
  and is skipped; the *braced* title is the one that counts.
- The title's braces are matched across **line 11 into line 12**, with the
  mid-title `% comment with {` tail skipped by the scanner — the `{` inside
  that comment must not count toward brace depth. This is exactly why
  `collect_headings` takes the full cleaned TEXT, not a list of lines.
- `\subsection*{Starred sub}` — the starred variant maps to the same level.
- The title keeps its LaTeX markup verbatim (`Long \textbf{nested} title
  continued`): the chain is a locator, and rendering `\textbf`/`\cite`/`$…$`
  into plain text has no correct answer. Whitespace across the join is
  collapsed, and the mid-title comment eats its newline and the next line's
  indentation exactly as TeX does.
- **No single-top-level drop for latex** (unlike markdown's lone `#` and
  typst's lone `=`): the lone `\section` above is KEPT. LaTeX documents put
  their title in `\title{}`, which is not a heading, so a lone `\section` is a
  real section rather than a document title.

### Heading chains

- line 5 marker → `` (empty — it precedes every sectioning command)
- line 15 marker → `Long \textbf{nested} title continued`
- line 22 marker → `Long \textbf{nested} title continued > Starred sub`

### Exclusion cleaning contract

`strip_excluded_regions` on the latex profile blanks verbatim-family
environments (whole `\begin`-line through `\end`-line) and inline
`\verb`/`\lstinline` spans, is length-preserving, and preserves every newline
position — same contract as markdown and typst. It does **not** blank `%`
comments: markers *are* comments. Heading collection blanks them itself when
locating sectioning commands, then reads titles from the un-blanked text so
LaTeX's comment-eats-the-newline rule can be honored. Since the
minimized-exclusions change this function feeds heading collection ONLY.

`blank_quoted_spans` (the marker view) implements a strict subset: inline
verbatim COMMANDS only, with the `\lstinline[opts]` option block scanned
brace-aware so `\lstinline[language={[LaTeX]TeX}]{...}` cannot be cut short at
the `]` inside `{[LaTeX]TeX}`. An option block that does not close on its line
blanks through end of line rather than guessing a delimiter.
