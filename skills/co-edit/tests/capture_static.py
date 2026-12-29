#!/usr/bin/env python3
"""Golden capture for watch_markers.py's PURE functions (no subprocess).

For each fixture in tests/fixtures/, dumps a deterministic text report
covering:
  (a) the full output of strip_excluded_regions, verbatim, delimited
  (b) every pattern match as (type, text, span, occurrence-id) using the
      same occurrence/ID derivation extract_markers uses internally
  (c) collect_headings output tuples
  (d) the enriched location fields (line, heading chain, context) for each
      marker, exactly as extract_markers/the watcher would compute them

Writes tests/goldens/static-<fixture>.txt. Run directly to (re)write the
goldens; tests/test_goldens.py re-runs this into a tempdir and diffs
against the checked-in files byte-for-byte.

Pure functions only — fully deterministic, no timestamps, no subprocess.
"""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import hashlib
import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/watch_markers.py"
spec = importlib.util.spec_from_file_location("watch_markers", SCRIPT)
wm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wm)

TESTS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = TESTS_DIR / "fixtures"

FIXTURES = [
    "regions-compose.md",
    "duplicates.md",
    "headings.md",
    "edgecases.md",
    "long-context.md",
]

BEGIN = "<<<BEGIN>>>"
END = "<<<END>>>"


def marker_matches(raw: str, pattern, profile=None) -> list:
    """Replicate extract_markers' per-match loop: the pattern runs over the
    MARKER view (`profile.blank_quoted_spans(raw)`), not the heading-cleaned
    text — a marker inside a fence/frontmatter/string-literal is content, not
    an exclusion. Qualification (verbatim text from raw, non-empty text,
    reserved-prefix family, control-marker author requirement, sign-off
    termination) is delegated to `wm._qualified_marker` — the same function
    `extract_markers` itself calls — rather than hand-mirrored here, so this
    capture can never silently drift from the real qualification chain. This
    additionally keeps the match span, which extract_markers itself doesn't
    expose. Same derivation, same order (document order via finditer), same
    skip conditions — just additionally reporting the span."""
    if profile is None:
        profile = wm.MARKDOWN
    marker_view = profile.blank_quoted_spans(raw)
    seen_counts: dict = {}
    out = []
    for match in profile.candidates(raw, marker_view, pattern):
        qualified = wm._qualified_marker(match, signoff=None)
        if qualified is None:
            continue
        marker_type, text = qualified
        key = (marker_type, text)
        occurrence = seen_counts.get(key, 0)
        seen_counts[key] = occurrence + 1
        marker_id = hashlib.sha1(
            f"{marker_type}:{text}:{occurrence}".encode()
        ).hexdigest()[:8]
        out.append((marker_type, text, match.span, occurrence, marker_id))
    return out


def render_fixture(name: str) -> str:
    path = FIXTURES_DIR / name
    # newline="" disables universal-newline translation: a CRLF line ending
    # in the fixture must survive into `raw` untouched, or a CRLF-handling
    # regression in strip_excluded_regions' \r?\n patterns would be invisible
    # to this golden (default read_text() silently collapses \r\n -> \n).
    with path.open(encoding="utf-8", newline="") as f:
        raw = f.read()
    cleaned = wm.strip_excluded_regions(raw)
    pattern = wm.build_pattern(None)

    lines = [f"=== FIXTURE: {name} ==="]

    lines.append("")
    lines.append("--- (a) strip_excluded_regions output (verbatim) ---")
    lines.append(BEGIN)
    lines.append(cleaned)
    lines.append(END)

    lines.append("")
    lines.append(
        "--- (b) pattern matches: (index, type, text, span, occurrence, marker_id) ---"
    )
    matches = marker_matches(raw, pattern)
    if not matches:
        lines.append("(none)")
    for i, (mtype, text, span, occ, mid) in enumerate(matches):
        lines.append(f"{i}: type={mtype} text={text!r} span={span} occ={occ} id={mid}")

    lines.append("")
    lines.append("--- (c) collect_headings: (line_idx0, level, title) ---")
    headings = wm.collect_headings(cleaned.split("\n"))
    if not headings:
        lines.append("(none)")
    for h in headings:
        lines.append(f"{h}")

    lines.append("")
    lines.append(
        "--- (d) enriched locations: marker_id -> (line_1idx, heading_chain, ctx) ---"
    )
    markers, locations = wm.extract_markers(path, pattern, None, 2)
    if not markers:
        lines.append("(none)")
    for mid in sorted(markers):
        mtype, text = markers[mid]
        loc = locations[mid]
        lines.append(f"{mid} [{mtype}] {text!r}: {loc!r}")

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    goldens_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else TESTS_DIR / "goldens"
    goldens_dir.mkdir(parents=True, exist_ok=True)
    for name in FIXTURES:
        report = render_fixture(name)
        out_path = goldens_dir / f"static-{name.replace('.md', '')}.txt"
        out_path.write_text(report, encoding="utf-8")
        print(f"wrote {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
