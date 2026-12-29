#!/usr/bin/env python3
"""Tests for watch_markers.py location enrichment (line/heading/context)."""

import isolated  # (first: temporary config, vault and state)
import hashlib
import importlib.util
import sys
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


FIXTURE = """\
---
title: test doc
tags: [x]
---

# Q2. Sample Chapter

Intro paragraph.

## Bullets

- First bullet of prose here.
- Second bullet with inline marker. <!-- QUESTION(robin): wdym? -->
- Third bullet after the marker.

Trailing paragraph.

## Fenced

```
<!-- TODO(robin): inside fence, fires -->
```

Inline `<!-- TODO(robin): in code span -->` stays hidden too.

### Deep > Nest

<!-- TODO(robin): dup -->
<!-- TODO(robin): dup -->

# Part Two ##

Some prose.

<!-- HUNCH(robin): a multi-line
marker that spans
three lines -->
Line after multiline marker.
Second line after.
"""

f = SCRATCH / "fixture.md"
f.write_text(FIXTURE, encoding="utf-8")
pattern = wm.build_pattern(None)
markers, locs = wm.extract_markers(f, pattern, None, 2)


# --- ID stability vs the old implementation (sha1 of type:text:occurrence) ---
def old_id(mtype, text, occ=0):
    return hashlib.sha1(f"{mtype}:{text}:{occ}".encode()).hexdigest()[:8]


qid = old_id("QUESTION", "wdym?")
check("id scheme unchanged (QUESTION)", qid in markers, f"ids={list(markers)}")
check(
    "marker count (fenced marker FIRES, code span excluded, dup x2, hunch)",
    len(markers) == 5,
    f"{len(markers)}: {markers}",
)
fence_id = old_id("TODO", "inside fence, fires")
check(
    "a marker inside a fenced block fires and gets the fence's heading chain",
    fence_id in markers and locs[fence_id][1] == "Q2. Sample Chapter > Fenced",
    f"{locs.get(fence_id)}",
)
check(
    "a marker inside an inline code span is still excluded",
    old_id("TODO", "in code span") not in markers,
    f"{list(markers)}",
)
check(
    "dup occurrence ids",
    old_id("TODO", "dup", 0) in markers and old_id("TODO", "dup", 1) in markers,
)

# --- line numbers ---
lines = FIXTURE.splitlines()
q_line = next(i + 1 for i, l in enumerate(lines) if "wdym?" in l)
check(
    "QUESTION line number", locs[qid][0] == q_line, f"got {locs[qid][0]}, want {q_line}"
)

# --- heading chain ---
check(
    "QUESTION heading chain",
    locs[qid][1] == "Q2. Sample Chapter > Bullets",
    f"got {locs[qid][1]!r}",
)
dup0 = locs[old_id("TODO", "dup", 0)]
check(
    "nested chain w/ closing-hash titles",
    dup0[1] == "Q2. Sample Chapter > Fenced > Deep > Nest",
    f"got {dup0[1]!r}",
)
hid = old_id("HUNCH", "a multi-line marker that spans three lines")
check(
    "HUNCH under Part Two (closing ## stripped)",
    locs[hid][1] == "Part Two",
    f"got {locs[hid][1]!r}",
)

# --- context block ---
ctx = locs[qid][2]
check("ctx has 5 lines (2 before, anchor, 2 after)", len(ctx) == 5, f"{ctx}")
check(
    "ctx anchor flagged and is marker line",
    ctx[2][1] is True and "wdym?" in ctx[2][2],
    f"{ctx[2]}",
)
check("ctx before lines", ctx[0][2] == "" and "First bullet" in ctx[1][2], f"{ctx[:2]}")
check("ctx after lines", "Third bullet" in ctx[3][2] and ctx[4][2] == "", f"{ctx[3:]}")
check(
    "ctx line numbers 1-indexed consecutive around marker",
    [c[0] for c in ctx] == [q_line - 2, q_line - 1, q_line, q_line + 1, q_line + 2],
    f"{[c[0] for c in ctx]}",
)

# multi-line marker: after-context comes AFTER the marker's last line
hctx = locs[hid][2]
after_texts = [c[2] for c in hctx if c[0] > locs[hid][0]]
check(
    "multiline context includes marker and following prose",
    any("Line after multiline" in t for t in after_texts)
    and any("spans" in t for t in after_texts),
    f"{hctx}",
)
check(
    "multiline anchor is first marker line", "a multi-line" in hctx[2][2], f"{hctx[2]}"
)

for source in ('A {>>first\nsecond\nthird<<} tail',
               '{>>first\nsecond\nthird<<} tail',
               'head {>>first\nsecond\nthird<<}',
               'before\nA {>>first\nsecond\nthird<<} tail\nafter'):
    found, locations = wm.extract_markers(f, pattern, raw=source, context=1)
    mid = next(iter(found))
    ctx = locations[mid][2]
    check('multiline window has every source line with its number',
          [(number, text) for number, _, text in ctx] == list(enumerate(source.split('\n'), 1)), ctx)
    check('all three marker lines are flagged', sum(anchor for _, anchor, _ in ctx) == 3, ctx)
    rendered = wm.format_added_event(mid, *found[mid], locations[mid])
    check('multiline event renders one numbered row per source line',
          rendered.count('\n') == len(source.split('\n')) and 'third<<}' in rendered)
for source in ('{>>top<<}\nnext', 'previous\n{>>end<<}'):
    found, locations = wm.extract_markers(f, pattern, raw=source, context=2)
    check('file-edge marker context stays in bounds',
          [(n, text) for n, _, text in next(iter(locations.values()))[2]] == list(enumerate(source.split('\n'), 1)))

# --- frontmatter is a heading-view exclusion only: markers in it FIRE, and
#     the heading view still blanks it so `x:` can't become a heading ---
f2 = SCRATCH / "fm.md"
f2.write_text(
    "---\nx: <!-- TODO(robin): in fm -->\n---\n# H\n<!-- TODO(robin): real -->\n",
    encoding="utf-8",
)
m2, l2 = wm.extract_markers(f2, pattern, None, 2)
rid = old_id("TODO", "real")
fmid = old_id("TODO", "in fm")
check("frontmatter marker FIRES", sorted(m2) == sorted([fmid, rid]), f"{m2}")
check("frontmatter marker line number", l2[fmid][0] == 2, f"{l2[fmid]}")
check("line number correct despite blanked frontmatter", l2[rid][0] == 5, f"{l2[rid]}")
check("single H1 dropped from chain (doc title)", l2[rid][1] == "", f"{l2[rid]}")

# multi-H1 doc keeps H1s in chains (fixture has two H1s)
check(
    "multi-H1 doc keeps H1 in chain",
    locs[qid][1].startswith("Q2."),
    f"{locs[qid][1]!r}",
)
f5 = SCRATCH / "h1h2.md"
f5.write_text("# Title\n## Sec\n<!-- TODO(robin): under sec -->\n", encoding="utf-8")
m5, l5 = wm.extract_markers(f5, pattern, None, 0)
sid = old_id("TODO", "under sec")
check("single-H1 doc: chain starts at H2", l5[sid][1] == "Sec", f"{l5[sid]}")

# --- BOM does not shift line numbers ---
f3 = SCRATCH / "bom.md"
f3.write_bytes("﻿# H\n\n<!-- TODO(robin): bom -->\n".encode())
m3, l3 = wm.extract_markers(f3, pattern, None, 1)
bid = old_id("TODO", "bom")
check("BOM: line number", l3[bid][0] == 3, f"{l3[bid]}")
check("BOM: anchor text from raw", "bom" in l3[bid][2][1][2], f"{l3[bid][2]}")

# --- context=0 disables block, header loc still present ---
_, l0 = wm.extract_markers(f, pattern, None, 0)
check("context=0 -> empty ctx", l0[qid][2] == [] and l0[qid][0] == q_line)

# --- top-of-file marker: no heading, no before-lines ---
f4 = SCRATCH / "top.md"
f4.write_text("<!-- TODO(robin): top -->\nnext line\n", encoding="utf-8")
m4, l4 = wm.extract_markers(f4, pattern, None, 2)
tid = old_id("TODO", "top")
check("top marker: no chain, L1", l4[tid][0] == 1 and l4[tid][1] == "", f"{l4[tid]}")
check(
    "top marker: ctx = anchor + 1 after",
    [c[0] for c in l4[tid][2]] == [1, 2],
    f"{l4[tid][2]}",
)

# --- event_desc formatting ---
d = wm.event_desc(qid, "QUESTION", "wdym?", locs[qid])
check(
    "event_desc format",
    d == f'{qid} [QUESTION] L{q_line} (Q2. Sample Chapter > Bullets): "wdym?"',
    d,
)
d2 = wm.event_desc(tid, "TODO", "top", l4[tid])
check("event_desc no-chain format", d2 == f'{tid} [TODO] L1: "top"', d2)
d3 = wm.event_desc(qid, "QUESTION", "wdym?", locs[qid], last_known=True)
check("event_desc last-known ~L", " ~L" in d3, d3)

# --- edge cases ---
# heading with inline marker: title stripped of the comment; the marker on
# the heading line gets that heading in its own chain
f6 = SCRATCH / "hcomment.md"
f6.write_text(
    "# A\n# B\n## Deployment <!-- NOTE(robin): clarify -->\n\nBody prose.\n<!-- TODO(robin): below -->\n",
    encoding="utf-8",
)
m6, l6 = wm.extract_markers(f6, pattern, None, 0)
nid = old_id("NOTE", "clarify")
bid2 = old_id("TODO", "below")
check(
    "heading title strips inline comment",
    l6[bid2][1] == "B > Deployment",
    f"{l6[bid2]}",
)
check(
    "marker on heading line encloses that heading",
    l6[nid][1] == "B > Deployment",
    f"{l6[nid]}",
)

# \f inside a line must not desync line numbers (split on \n only)
f7 = SCRATCH / "formfeed.md"
f7.write_text("one\ftwo on same line\n<!-- TODO(robin): ff -->\n", encoding="utf-8")
m7, l7 = wm.extract_markers(f7, pattern, None, 1)
fid = old_id("TODO", "ff")
check("form feed: line number", l7[fid][0] == 2, f"{l7[fid]}")
check(
    "form feed: before-ctx is the \\f line",
    "two on same line" in l7[fid][2][0][2],
    f"{l7[fid][2]}",
)

# added-event block is one string (single write/flush)
blk = wm.format_added_event(qid, "QUESTION", "wdym?", locs[qid])
check(
    "added event is one string with 6 lines",
    isinstance(blk, str) and blk.count("\n") == 5,
    f"{blk!r}",
)
check(
    "added event block header + anchor",
    blk.startswith(f"+ {qid}") and "\n  >" in blk,
    f"{blk!r}",
)

# --- text cap guard ---
long_text = "x" * 3000
d4 = wm.event_desc("deadbeef", "TODO", long_text, None)
check("text cap at 1500", len(d4) < 1600, f"len={len(d4)}")

# Marker windows, ignored ancestors (including a single title), and replies.
long_line = 'a' * 600 + '{>>target<<}' + 'b' * 600
_, loc = wm.extract_markers(f, pattern, raw=long_line)
check("context surrounds marker", next(iter(loc.values()))[2][0][2] == long_line)
archived = '# Doc\n## Applied today\n{>>old<<}\n### Nested\n<!-- PAUSE(robin): stop -->\n## Active\n{>>new<<}'
found, _ = wm.extract_markers(f, pattern, raw=archived, ignore_under_heading=['## Applied today'])
check("archived content ignored but PAUSE stays active", list(found.values()) == [('PAUSE', 'stop'), ('CRITIC', 'new')])
check("ignored single title", not wm.extract_markers(f, pattern, raw='# Archived\n{>>old<<}', ignore_under_heading=['Archived'])[0])
for title in ('Applied', 'Appliedness', 'Applied 2026-09-17'):
    for level in ('#', '##', '###'):
        source = level + ' ' + title + '\n{>>request<<}'
        found, _ = wm.extract_markers(f, pattern, raw=source, ignore_under_heading=['## Applied'])
        check('heading filter matches whole title or whitespace suffix at any level', bool(found) == (title == 'Appliedness'))
        check('full dated heading can be excluded', not wm.extract_markers(
            f, pattern, raw=source, ignore_under_heading=[title])[0])
for request in ('{>>yes<<}', '<!-- NOTE(robin): yes -->'):
    mid, _, candidate = next(wm.iter_markers(request))
    for reply in (f'<!-- CLAUDE({mid}): done -->', f'{{author="Claude">>CLAUDE({mid}): done<<}}'):
        check("answer adjacency", wm.MARKDOWN.answer_follows(request + '\n' + reply, candidate.span[1], mid))
        check("wrong id is unanswered", not wm.MARKDOWN.answer_follows(request + reply, candidate.span[1], 'wrong'))

# Writer tests use the real disk surface and a simulated editor transport.
import contextlib
import io
import tempfile
from unittest.mock import patch
import obs_write as ow


def ins(base, anchor, content, mode, offset=None):
    """Test shim: resolve a unique anchor (or an explicit offset) to the span obs_write now takes."""
    if mode == 'append':
        return ow.insertion_description(base, len(base), len(base), content, mode)
    start = base.index(anchor) if offset is None else offset
    return ow.insertion_description(base, start, start + len(anchor), content, mode)

for request in ('{>>yes<<}', '<!-- NOTE(robin): yes -->'):
    mid, _, candidate = next(wm.iter_markers(request))
    for critic in (False, True):
        answer = ow.build_answer_comment(mid, 'Use `<!-- TODO(robin): x -->` and `{>>example<<}`.', critic=critic)
        source = request + '\n' + answer
        check('quoted marker example in writer answer reconciles',
              wm.MARKDOWN.answer_follows(source, candidate.span[1], mid))
        check('quoted answer adds no user requests',
              [(key, body) for key, body, _ in wm.iter_markers(source)] == [(mid, ('CRITIC' if request.startswith('{') else 'NOTE', 'yes'))])
        check('a quoted answer is not an adjacent answer',
              not wm.MARKDOWN.answer_follows(request + '\n`' + answer + '`', candidate.span[1], mid))
        check('intervening comment breaks answer adjacency',
              not wm.MARKDOWN.answer_follows(request + '<!-- prose -->' + answer, candidate.span[1], mid))
# Hand-authored critic answers retain quoted syntax verbatim in the candidate body.
reply = '{author="Claude">>CLAUDE(x): use `{author="Robin" date="today">>example<<}`<<}'
parsed = list(wm.MARKDOWN.candidates(reply, wm.MARKDOWN.blank_quoted_spans(reply), wm.build_pattern(None)))
check('critic reply candidate retains its raw quoted body', len(parsed) == 1 and parsed[0].body == 'use `{author="Robin" date="today">>example<<}`')
check('critic metadata quote reconciles', wm.MARKDOWN.answer_follows(reply, 0, 'x'))

def write_cli(path, *args, editor=None, seen=None):
    if args[0] in ow.ID_WRITE_COMMANDS and '--id' in args:  # the event's target token, minted from what the owner saw
        raw = path.read_text() if seen is None else seen
        i = args.index('--id')
        found = [(q, c) for m, q, c in wm.iter_markers(raw) if m == args[i + 1]]
        token = ow.targets.mint_many(raw, ow.MARKDOWN, path, found, lambda c: ow.targets.lines_fit(raw, ow.MARKDOWN, c.span, wm.CTX_LINE_WIDTH))[0][0] if found else 't' + '0' * 32
        args = (*args[:i], '--target', token, *args[i + 2:])
    stdout, stderr = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(sys, 'argv', ['obs_write', *args, '--file', str(path), *([] if args[0] in ('show', 'log') else ['--allow-outside-vault'])]))
        stack.enter_context(patch.object(sys, 'stdin', io.StringIO('answer')))
        stack.enter_context(patch.object(ow, 'JOURNAL', path.with_suffix('.jsonl')))
        stack.enter_context(patch.object(ow.write_guard, 'sandboxed', return_value=False))
        entries = stack.enter_context(patch.object(ow, 'journal'))
        stack.enter_context(patch.object(ow, 'wait_gates', return_value=(ow.Probe('clean', ow.fnv1a32(path.read_text()), path.read_text()) if editor else ow.Probe('no-leaf', None, None), 'quiet')))
        stack.enter_context(patch.object(ow, 'vault_relpath', return_value='note.md' if editor else None))
        sleep = stack.enter_context(patch.object(ow.time, 'sleep'))
        if editor:
            stack.enter_context(patch.object(ow, 'eval_write_with_retry', side_effect=editor))
            stack.enter_context(patch.object(ow, 'obsidian_eval', side_effect=lambda code: (True, ow.json.dumps(path.read_text()), '')))
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                ow.main()
            except SystemExit as e:
                code = e.code
    return code, stdout.getvalue(), stderr.getvalue(), sleep.call_args_list, entries.call_args_list

with tempfile.TemporaryDirectory(dir=SCRATCH) as temp:
    path = Path(temp) / 'note.md'
    for base, anchor, mode, offset, expected in [
        ('A tail', 'A', 'after', None, 'A\nB\n tail'),
        ('head A', 'A', 'before', None, 'head \nB\nA'),
        ('A\nrest', 'A', 'after', None, 'A\nB\nrest'),
        ('A\nrest', 'A', 'before', None, 'B\nA\nrest'),
        ('head A tail', 'A', 'replace', None, 'head B tail'),
        ('head A tail', 'A', 'after-inline', None, 'head AB tail'),
        ('A A', 'A', 'after-inline', 2, 'A AB'),
        ('tail', None, 'append', None, 'tail\nB\n'),
        ('tail\n', None, 'append', None, 'tail\nB\n'),
        ('', None, 'append', None, '\nB\n'),
    ]:
        start, stop, inserted, _ = ins(base, anchor, 'B', mode, offset)
        check('shared insertion preserves expected newlines', base[:start] + inserted + base[stop:] == expected)
        check('confirmation agrees with insertion rules',
              ow.text_landed_check(expected, base, ins(base, anchor, 'B', mode, offset))
              and not ow.text_landed_check(base, base, ins(base, anchor, 'B', mode, offset)))
        if mode != 'after-inline':
            path.write_text(base)
            args = ['append'] if mode == 'append' else ['insert', '--' + mode + '-anchor', anchor, '--expect-line', base.split('\n')[0]]
            result = write_cli(path, *args, '--content', 'B')
            check('disk writer uses shared insertion rules', result[0] == 0 and path.read_text() == expected, (base, mode, result))
    marker = '<!-- NOTE(robin): yes -->'
    mid = next(wm.iter_markers(marker))[0]
    for source, extra, expected in [
        ('before ' + marker + ' after', [], 'before ' + marker + f'<!-- CLAUDE({mid}): answer --> after'),
        (marker, [], marker + f'\n<!-- CLAUDE({mid}): answer -->'),
    ]:
        path.write_text(source)
        result = write_cli(path, 'answer', '--id', mid, *extra)
        check("HTML placement on disk", result[0] == 0 and path.read_text() == expected, result)
    path.write_text('befOre ' + marker + ' after')
    result = write_cli(path, 'answer', '--id', mid, seen='before ' + marker + ' after')
    check("stale target token refused", result[0] == 3 and path.read_text() == 'befOre ' + marker + ' after')
    source = '😀 prefix {>>yes<<} middle {>>yes<<} tail'
    path.write_text(source)
    target = list(wm.iter_markers(source))[1][0]
    result = write_cli(path, 'show', '--id', target, '--lines', '0')
    check("show is read-only with numbered lines", result[0] == 0 and '>   1| ' + source in result[1] and path.read_text() == source, result)
    path.write_text('moved\n' + source)
    result = write_cli(path, 'answer', '--id', target, seen=source)
    check("id selects second duplicate after move", result[0] == 0 and path.read_text() == 'moved\n' + source.replace(' middle {>>yes<<}', f' middle {{>>yes<<}}{{author="Claude">>CLAUDE({target}): answer<<}}'), result)
    check("gone id refuses", write_cli(path, 'answer', '--id', 'deadbeef')[0] == 3)
    before = 'A' * 80 + 'Y' + 'B' * 80 + '---' + 'A' * 100 + 'X' + 'B' * 100
    path.write_text(before)
    with patch.object(ow.time, 'sleep'):
        check("replacement cannot confirm pre-existing neighborhood",
              not ow.disk_landed_check(path, before, ins(before, 'X', 'Y', 'replace')))
        path.write_text(before.replace('X', 'Y'))
        check("replacement confirms its selected result",
              ow.disk_landed_check(path, before, ins(before, 'X', 'Y', 'replace')))
    for mode, original, changed in [('after-inline', 'anchor tail', 'anchoranswer tail'),
                                    ('before', 'anchor tail', 'answer\nanchor tail')]:
        check("insert needs new anchor/content adjacency",
              not ow.text_landed_check(original, original, ins(original, 'anchor', 'answer', mode))
              and ow.text_landed_check(changed, original, ins(original, 'anchor', 'answer', mode)))
    for status, lands in [('ok', True), ('ok', False), ('ok-landed', True), ('ok-exact', True)]:
        for persist in (False, True):
            path.write_text(marker)
            def editor(*args):
                if lands:
                    path.write_text(marker + f'\n<!-- CLAUDE({mid}): answer -->')
                return status, 'ok' if status == 'ok' else 'Unable to find helper app', ''
            result = write_cli(path, 'answer', '--id', mid, *(['--wait-persist'] if persist else []), editor=editor)
            # neighbourhood-only recovery leaves the line unverified; exact recovery keeps the receipt
            renewed = result[1].startswith('ok\nrenew: t') and result[1].count('\n') == 2
            check("clean success receipt", result[0] == 0 and result[2] == ''
                  and (result[1] == 'ok\n' if status == 'ok-landed' else renewed), result)
            check('persistence wait is opt-in', any(call.args == (5,) for call in result[3]) == persist)
            check('persistence journal separate from success', result[4][-1].args[0]['disk'] ==
                  (('landed' if lands else 'pending') if persist else 'unchecked'))
    path.write_text('prefix ' + marker + ' tail')
    def edited_neighborhood(*args):
        path.write_text('prefix! ' + marker + f'<!-- CLAUDE({mid}): answer --> tail')
        return 'ok', 'ok', ''
    result = write_cli(path, 'answer', '--id', mid, '--wait-persist', editor=edited_neighborhood)
    check('neighbor edited after write stays successful with uncertain persistence', result[0] == 0 and result[4][-1].args[0]['disk'] == 'pending')
    path.write_text('X')
    with patch.object(ow, 'obsidian_eval', return_value=(True, '"Y"', '')), patch.object(ow, 'eval_write', return_value=('error', 'timeout', '')) as write, patch.object(ow, 'journal'), patch.object(ow.time, 'sleep'):
        result = ow.eval_write_with_retry('note.md', path, 'X', ow.Edit(0, 1, 'Y', 'replace'), 'insert')
        check('transport replacement confirmed in unsaved live buffer', result[0] == 'ok-exact' and write.call_count == 1)
    # Exercise argument parsing and startup output; stop at the first poll.
    path.write_text('# Applied\n{>>old<<}\n## Child\n<!-- PAUSE(robin): hold -->\n'
                    '# Archived\n{>>older<<}\n# Active\n' + marker + '\n' +
                    ow.build_answer_comment(mid, 'Use `<!-- TODO(robin): x -->`.') + '\n{>>still open<<}')
    startup = io.StringIO()
    with patch.object(sys, 'argv', ['watch_markers', str(path), '--cursor-guard', 'off',
                                   '--ignore-under-heading', '## Applied', '--ignore-under-heading', 'Archived']), patch.object(wm.time, 'sleep', side_effect=KeyboardInterrupt), contextlib.redirect_stdout(startup):
        check('repeated heading flags accepted by CLI', wm.main() == 0)
    check('ignored-heading PAUSE holds watcher at startup', '1 control (PAUSE present' in startup.getvalue())
    check('both exact archive headings excluded', '# initial markers: 2 content, 1 answered (not listed), 1 control' in startup.getvalue())
    check('quoted writer answer omitted at startup, open marker listed',
          mid not in startup.getvalue() and '[CRITIC]' in startup.getvalue() and 'still open' in startup.getvalue())
check("critic answers use visible plain substitutes", '&#123;' not in ow.build_answer_comment('x', '{bad<<}', critic=True))


# v4: exercise the real predicate and retry function, mocking only transport.
for current, before, anchor, content, mode, offset, expected in [
    ('AB\nA', 'A\nA', 'A', 'B', 'after-inline', 2, False),
    ('A\nAB', 'A\nA', 'A', 'B', 'after-inline', 2, True),
    ('B\nA\nA', 'A\nA', 'A', 'B', 'before', 2, False),
    ('X\nA', 'A\nA', 'A', 'X', 'replace', 2, False),
    ('', 'X', 'X', '', 'replace', None, True),
    ('unrelated', 'X', 'X', '', 'replace', None, False),
    ('', '', '', '', 'replace', 0, True),
    ('unrelated', '', '', '', 'replace', 0, False),
    ('XX', 'X', 'X', 'XX', 'replace', None, True),
    ('{~~old~>new~~}', 'old', 'old', '{~~old~>new~~}', 'replace', None, True),
    ('prefix! ' + 'a' * 100 + '{~~old~>new~~}', 'prefix ' + 'a' * 100 + 'old',
     'old', '{~~old~>new~~}', 'replace', None, True),
    ('A\nB\nsubsequent edit', 'A', None, 'B', 'append', None, True),
]:
    check('landed proof regression ' + repr((before, current, mode, offset)),
          ow.text_landed_check(current, before, ins(before, anchor, content, mode, offset)) == expected)

twin = ('p' * 80 + 'A' + 'q' * 80 + '\n') * 2
second = twin.rfind('A')
check('identical neighborhoods: write at the wrong twin does not confirm',
      ow.text_landed_check(twin.replace('A', 'AB', 1), twin, ins(twin, 'A', 'B', 'after-inline', second)) is False)
check('identical neighborhoods: exact result still confirms',
      ow.text_landed_check(twin[:second + 1] + 'B' + twin[second + 1:], twin, ins(twin, 'A', 'B', 'after-inline', second)) is True)
rep = '{>>x<<}' * 30
reply = '{>>CLAUDE(id): answer<<}'
check('overlapping neighborhoods: write before the anchor does not confirm',
      ow.text_landed_check(rep[:98] + reply + rep[98:], rep, ins(rep, '{>>x<<}', reply, 'after-inline', 98)) is False)
check('overlapping neighborhoods: exact result confirms',
      ow.text_landed_check(rep[:105] + reply + rep[105:], rep, ins(rep, '{>>x<<}', reply, 'after-inline', 98)) is True)
check('identical neighborhoods plus distant edit stay uncertain',
      ow.text_landed_check(twin[:second + 1] + 'B' + twin[second + 1:] + 'z', twin, ins(twin, 'A', 'B', 'after-inline', second)) is False)

with tempfile.TemporaryDirectory() as temp:
    path = Path(temp) / 'note.md'
    for disk in ('A', 'A\nB\n'):
        path.write_text(disk)
        for reply in ((False, '', 'timeout'), (False, 'NOLEAF', 'transport failure'),
                      (False, '"A"', 'transport failure'), (True, 'garbled', ''),
                      (True, 'null', ''), (True, '{}', '')):
            with patch.object(ow, 'obsidian_eval', return_value=reply):
                check('failed live read stays uncertain regardless of disk',
                      ow.landed_check('note.md', path, 'A', ins('A', None, 'B', 'append')) == 'error')
        with patch.object(ow, 'obsidian_eval', return_value=(True, '=> NOLEAF', '')):
            check('successful NOLEAF makes disk authoritative',
                  ow.landed_check('note.md', path, 'A', ins('A', None, 'B', 'append')) ==
                  ('absent' if disk == 'A' else 'exact'))
    with patch.object(ow, 'obsidian_eval', return_value=(True, '"A"', '')):
        check('successful live read without write proves absence despite stale disk',
              ow.landed_check('note.md', path, 'A', ins('A', None, 'B', 'append')) == 'absent')
    for readable in (False, True):
        path.write_text('A')
        live = ['A']
        appends = []
        def transport(code):
            if 'const p = ' in code:
                path = ow.json.JSONDecoder().raw_decode(code.split('readFileSync(', 1)[1])[0]
                payload = ow.json.loads(Path(path).read_text(encoding='utf-8'))
                appends.append(payload['insertion'])
                live[0] = live[0][:payload['start']] + payload['insertion'] + live[0][payload['stop']:]
                return False, '', 'timeout after unsaved editor append'
            return (True, ow.json.dumps(live[0]), '') if readable else (False, '', 'timeout reading buffer')
        with patch.object(ow, 'obsidian_eval', side_effect=transport), patch.object(ow, 'journal'), patch.object(ow.time, 'sleep'):
            result = ow.eval_write_with_retry('note.md', path, 'A', ow.Edit(1, 1, '\nB\n', 'append'), 'append')
        check('lost response produces exactly one unsaved append',
              appends == ['\nB\n'] and live[0] == 'A\nB\n' and path.read_text() == 'A')
        check('real retry confirms readable success or blocks unreadable buffer',
              result[0] == ('ok-exact' if readable else 'error'))

for annotation in ('{>>x<<}', '{author="robin" date="today">>x<<}', '<!-- NOTE(robin): x -->'):
    for title in ('Applied', 'Applied 2026-09-17', 'Applied\ttoday', 'Appliedness'):
        source = '## ' + title + ' ' + annotation + '\n{>>y<<}'
        found, _ = wm.extract_markers(f, pattern, raw=source, ignore_under_heading=['Applied'])
        check('heading annotations cannot reactivate an archive', bool(found) == (title == 'Appliedness'))
    source = '## Applied ' + annotation + '\n<!-- note: diagnostic -->'
    check('annotated archive suppresses near misses', not wm.extract_near_misses(
        f, pattern, wm.MARKDOWN.build_pattern(None, relaxed=True), None, wm.MARKDOWN,
        raw=source, ignore_under_heading=['Applied']))

source = 'before\r\n{>>one\r\ntwo<<}\r\nafter\r\n'
mid, _, candidate = next(wm.iter_markers(source))
_, locations = wm.extract_markers(f, pattern, raw=source)
check('CRLF display strips trailing carriage returns from every context row',
      locations[mid][2] == [(1, False, 'before'), (2, True, '{>>one'),
                            (3, True, 'two<<}'), (4, False, 'after')])
check('CRLF display leaves source spans and IDs intact',
      source[slice(*candidate.span)] == '{>>one\r\ntwo<<}'
      and next(wm.iter_markers(source.replace('\r\n', '\n')))[0] == mid)

import time
source = '\n'.join('{>>q%d<<}' % i for i in range(1600))
wm.MARKDOWN._answer_positions.cache_clear()
started = time.perf_counter()
answers = [wm.MARKDOWN.answer_follows(source, candidate.span[1], mid)
           for mid, _, candidate in wm.iter_markers(source)]
elapsed = time.perf_counter() - started
check('1600-marker reconciliation timing sanity (1s bound)',
      len(answers) == 1600 and not any(answers) and isolated.within(elapsed, 1), f'{elapsed:.3f}s')
print(f'1600-marker reconciliation: {elapsed:.4f}s')


print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("all unit checks passed")
