#!/usr/bin/env python3
"""Target-token contract tests: binding, matching and the store.
Numbers refer to the spec's acceptance gate; writer-level tests live in test_obs_write.py."""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import targets as t
import watch_markers as wm
from profiles import LATEX, MARKDOWN, TYPST

FAILURES = []
NOTE = Path(tempfile.mkdtemp()) / "note.md"
MARK = " {>>?<<} "


def check(name, cond, detail=""):
    print(f"[{'ok' if cond else 'FAIL'}] {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def items(raw, profile=MARKDOWN):
    signoff = ";;" if profile.default_signoff else None
    return [(q, c) for _, q, c in wm.iter_markers(raw, profile, signoff=signoff)]


def bind(raw, index=0, profile=MARKDOWN, shown=False):
    q, c = items(raw, profile)[index]
    return t.bind(raw, profile, NOTE, q, c, shown)


def code(fn):
    try:
        fn()
    except t.TargetError as e:
        return e.code
    return None


def lands(raw, binding, profile=MARKDOWN):
    """The span the binding matches in `raw`, or the refusal code."""
    try:
        return t.match(raw, profile, binding, items(raw, profile))[0].span
    except t.TargetError as e:
        return e.code


def nth_span(raw, index, profile=MARKDOWN):
    return items(raw, profile)[index][1].span


def drop(raw, index, profile=MARKDOWN):
    """`raw` with marker `index` removed together with one space before it."""
    a, b = nth_span(raw, index, profile)
    return raw[:a - 1] + raw[b:]


# --- quoted and repeated copies -----------------------------------------

quoted = "A" * 30 + MARK + "B" * 30 + " `" + "L" * 30 + MARK + "R" * 30 + "`"
three = quoted + "\n" + "L" * 30 + MARK + "R" * 30 + "\n" + "C" * 30 + MARK + "D" * 30 + "\n"
b0 = bind(three, 0)
check("4_quoted_frame_neighbour_has_no_token", code(lambda: bind(three, 1)) == "target-not-unique")
check("4_quoted_frame_does_not_take_a_handed_on_target", lands(drop(three, 0), b0) == "target-changed")

repaired = "`" + "x" * 30 + "`" + "A" * 30 + MARK + "B" * 30 + " `" + "L" * 30 + MARK + "R" * 30 + "`"
note = repaired + "\n" + "L" * 30 + MARK + "R" * 30 + "\n" + "C" * 30 + MARK + "D" * 30 + "\n"
check("5_repaired_backticks_deleted_target_refuses", lands(drop(note, 0), bind(note, 0)) == "target-changed")
# The window survives byte-identical but backticks added outside it quote the target: the full parse refuses.
quoting = "Lead " + "Q" * 40 + MARK + "S" * 40 + " end."
bq = bind(quoting)
a, b = nth_span(quoting, 0)
requoted = quoting[:a - 30] + "`" + quoting[a - 30:b + 30] + "`" + quoting[b + 30:]
check("5_target_quoted_outside_its_window_refuses", t.sha(requoted[a + 1 - 20:b + 1 + 20]) == bq["window"]
      and lands(requoted, bq) == "target-changed")

stray = "`{>>`" + "A" * 30 + MARK + "B" * 30 + " `" + "L" * 30 + MARK + "R" * 30 + "`"
note = stray + "\n" + "L" * 30 + MARK + "R" * 30 + "\n" + "C" * 30 + MARK + "D" * 30 + "\n"
check("6_stray_quoted_opener_deleted_target_refuses", lands(drop(note, 0), bind(note, 0)) == "target-changed")
# A stray opener typed outside the window does not swallow the target (the innermost comment wins).
opened = quoting[:a - 30] + "{>> " + quoting[a - 30:]
check("6_stray_opener_outside_window_target_still_lands", lands(opened, bq) == nth_span(opened, 0))

plain = "Intro words here and there " + "P" * 30 + MARK + "Q" * 30 + " closing words follow."
bp = bind(plain)
a, b = nth_span(plain, 0)
wrapped = plain[:a - 25] + "<!-- " + plain[a - 25:b + 25] + " -->" + plain[b + 25:]
check("7_html_wrap_outside_window_refuses", lands(wrapped, bp) == "target-changed")
check("7_html_deleted_target_refuses", lands(drop(plain, 0), bp) == "target-changed")
check("7_unchanged_still_lands", lands(plain, bp) == (a, b))

same = "Pad pad pad pad pad. {>>?<<} Tail tail tail tail. " * 2
check("8_identical_surroundings_get_no_token",
      code(lambda: bind(same, 0)) == code(lambda: bind(same, 1)) == "target-not-unique")
survivor = same.replace("{>>?<<} ", "", 1)
check("8_survivor_gets_a_token", code(lambda: bind(survivor, 0)) is None)

# --- edges ----------------------------------------------------------------------------------

block = "A" * 20 + "{>>?<<}" + "B" * 20 + "\n"
check("9_repeated_blocks_get_no_token", all(code(lambda i=i: bind(block * 3, i)) == "target-not-unique" for i in range(3)))
check("9_after_deleting_a_block_still_none", code(lambda: bind(block * 2, 0)) == "target-not-unique")
near = "Intro{>>?<<}" + "B" * 30 + " and the rest of a sentence."
bn = bind(near)
check("9_at_start_recorded", bn["at_start"] and not bn["at_end"])
check("9_text_before_an_edge_window_refuses", lands("x" + near, bn) == "target-changed")
check("9_text_after_it_does_not_matter", lands(near + " more", bn) == nth_span(near, 0))
exact = "A" * 20 + "{>>?<<}" + "B" * 40
be = bind(exact)
check("9_window_reaching_the_edge_exactly_records_it", be["at_start"] and be["left"] == 20)
check("9_exact_edge_refuses_text_before", lands("z" + exact, be) == "target-changed")
tail = "Intro\n" + "X" * 20 + "{>>?<<}"
bt = bind(tail)
check("9_edge_duplicate_at_end_refuses", bt["at_end"] and lands(tail + "\n" + "X" * 20 + "{>>?<<}", bt) == "target-changed")
head = "{>>?<<}" + "Y" * 20 + "\nTail text of the note."
bh = bind(head)
check("9_edge_duplicate_at_start_refuses", lands("{>>?<<}" + "Y" * 20 + "\n" + head, bh) == "target-changed")
whole = "x {>>?<<} y"
bw = bind(whole)
check("9_whole_note_window_refuses_prepend_and_append",
      bw["at_start"] and bw["at_end"] and lands("a" + whole, bw) == lands(whole + "a", bw) == "target-changed")

# --- repeated comments in one thread -------------------------------------------

thread = "Lead-in text for the thread. {==highlighted words==}{>>?<<}{>>?<<} trailing text here."
m0, m1 = bind(thread, 0), bind(thread, 1)
check("10_thread_members_bind_distinctly", t.token_of(m0) != t.token_of(m1) and m0["window"] == m1["window"])
check("10_thread_members_land_on_themselves", lands(thread, m0) == nth_span(thread, 0) and lands(thread, m1) == nth_span(thread, 1))
gone = thread.replace("{>>?<<}", "", 1)
check("10_deleting_one_member_refuses_both", lands(gone, m0) == lands(gone, m1) == "target-changed")

mpm = "first line of the note, long enough\n{>>?<<} xyz tail of line two\nhead of line three xyz {>>?<<}\nlast line of the note, long enough\n"
p0, p1 = bind(mpm, 0), bind(mpm, 1)
check("11_line_edge_target_deleted_refuses", lands(mpm.replace("{>>?<<} xyz", " xyz", 1), p0) == "target-changed")
check("11_line_edge_neighbour_still_lands", lands(mpm.replace("{>>?<<} xyz", " xyz", 1), p1) == nth_span(mpm.replace("{>>?<<} xyz", " xyz", 1), 0))

two = "Earlier line with " + "{>>?<<}" + " a comment.\nSome words then {>>?<<} middle words then {>>?<<} end.\n"
q1, q2 = bind(two, 1), bind(two, 2)
later = two.replace("{>>?<<} a comment", "a comment", 1)
check("13_unchanged_line_copies_keep_their_tokens",
      lands(later, q1) == nth_span(later, 0) and lands(later, q2) == nth_span(later, 1))

# --- line witness -------------------------------------------------------------------------

line = "A needle far before. " + "W" * 60 + " the target {>>?<<} after it, " + "Z" * 40 + " after it."
check("16_line_hash_only_when_shown", bind(line, shown=False)["lines"] is None and bind(line, shown=True)["lines"])
bl = bind(line, shown=True)
check("16_line_witness_matches_unchanged", t.lines_match(line, MARKDOWN, bl, nth_span(line, 0)))
moved = line.replace("A needle far before.", "A far before.").replace("after it.", "after it needle.")
check("16_line_witness_fails_after_edit", not t.lines_match(moved, MARKDOWN, bl, nth_span(moved, 0))
      and lands(moved, bl) == nth_span(moved, 0))
spanned = "<!--\nneedle --> " + " " * 80 + "{>>?<<}" + " " * 80 + " tail\nnext line\n"
check("16_spanning_markup_keeps_lines_null", bind(spanned, shown=True)["lines"] is None)

# --- formats ---------------------------------------------------------------------------------

typ = "= Title\nSome text here // NOTE(r): check this ;;\nMore text follows on the next line.\n"
bty = bind(typ, profile=TYPST)
check("21_typst_scope_is_the_marker", bty["scope"] == [0, len(bty["src"])])
check("21_typst_lands", lands(typ, bty, TYPST) == nth_span(typ, 0, TYPST))
tex = "\\section{Intro}\nSome text here % NOTE(r): check this ;;\nMore text follows on the next line.\n"
btx = bind(tex, profile=LATEX)
check("21_latex_lands_and_refuses_after_nearby_edit",
      lands(tex, btx, LATEX) == nth_span(tex, 0, LATEX)
      and lands(tex.replace("Some text", "Other text"), btx, LATEX) == "target-changed")

# --- representation ---------------------------------------------------------------------

bom = "\ufeff{>>?<<} text after the comment, enough of it."
check("24_bom_kept_as_a_character", bind(bom)["at_start"] and lands(bom, bind(bom)) == nth_span(bom, 0))
emoji = "\U0001F600" * 3 + " lead text " + MARK + " trailing text that is long enough"
check("24_non_bmp_before_target", lands(emoji, bind(emoji)) == nth_span(emoji, 0))
check("24_overlapping_occurrences_counted", list(t.occurrences("aaaa", "aa")) == [0, 1, 2]
      and not t.occurs_once("aaaa", "aa"))
crlf_note = NOTE.with_name("crlf.md")
crlf_note.write_bytes(b"line one\r\nsome text {>>?<<} more text after\r\nlast line\r\n")
read = crlf_note.read_text(encoding="utf-8")  # universal newlines, as the writer and watcher read
check("24_crlf_note_reads_as_lf_and_matches", "\r" not in read and lands(read, bind(read)) == nth_span(read, 0))

# --- excerpt ---------------------------------------------------------------------------------

odd = 'he said "x"\tand \\n and \u27e6 then\n{>>?<<} after'
ex = json.loads(t.excerpt(odd, nth_span(odd, 0), t.window_of(odd, nth_span(odd, 0))))
check("23_excerpt_is_exact_json", ex == [odd[:nth_span(odd, 0)[0]], "{>>?<<}", " after"])

# --- store ---------------------------------------------------------------------------------

store = t.store_path(NOTE)
tokens = t.save(NOTE, [bp, bp])
check("15_same_binding_twice_one_record", len(set(tokens)) == 1
      and len(json.loads(store.read_text())["records"]) == 1)
check("15_load_round_trips", t.load(NOTE, tokens[0]) == bp)
check("15_store_is_private", isolated.mode_is(store, 0o600)
      and isolated.mode_is(store.parent, 0o700))
check("15_unknown_token", code(lambda: t.load(NOTE, "t" + "0" * 32)) == "target-unknown")
check("15_other_file", code(lambda: t.load(NOTE.with_name("other.md"), tokens[0])) == "target-unknown")
data = json.loads(store.read_text())
data["records"][tokens[0]]["binding"]["left"] += 1
store.write_text(json.dumps(data))
check("15_edited_binding_refuses_on_load", code(lambda: t.load(NOTE, tokens[0])) == "target-store-conflict")
check("15_conflicting_insert_refuses", code(lambda: t.save(NOTE, [bp])) == "target-store-conflict"
      and json.loads(store.read_text()) == data)
store.write_text('{"v": 1, "records": {')
before = store.read_bytes()
check("15_truncated_store_refuses_load_and_save",
      code(lambda: t.load(NOTE, tokens[0])) == code(lambda: t.save(NOTE, [b0])) == "target-store-error"
      and store.read_bytes() == before)
store.unlink()
fresh = t.save(NOTE, [bp])[0]
data = json.loads(store.read_text())
old_token = t.token_of(dict(b0, path=str(NOTE.resolve())))
data["records"][old_token] = {"binding": dict(b0, path=str(NOTE.resolve())), "minted": time.time() - t.RETENTION_S - 10}
store.write_text(json.dumps(data))
t.save(NOTE, [bp])
check("15_old_records_pruned_on_write", old_token not in json.loads(store.read_text())["records"])
check("15_load_is_read_only", (lambda m: (t.load(NOTE, fresh), store.stat().st_mtime_ns == m)[1])(store.stat().st_mtime_ns))
first_minted = json.loads(store.read_text())["records"][fresh]["minted"]
real_time = t.time.time
t.time.time = lambda: real_time() + 100
t.save(NOTE, [bp])
t.time.time = real_time
records = json.loads(store.read_text())["records"]
check("15_reminting_later_refreshes_one_record", list(records) == [fresh] and records[fresh]["minted"] > first_minted + 99)
check("15_lock_and_dir_private", isolated.mode_is(t.lock_path(store), 0o600)
      and isolated.mode_is(store.parent, 0o700))

for name, text in (("empty binding", json.dumps({"v": 1, "records": {fresh: {"binding": {}, "minted": 1}}})),
                   ("NaN time", json.dumps({"v": 1, "records": {fresh: {"binding": bp, "minted": 0}}}).replace(": 0}", ": NaN}")),
                   ("huge time", json.dumps({"v": 1, "records": {fresh: {"binding": bp, "minted": 0}}}).replace(": 0}", ": 1" + "0" * 400 + "}")),
                   ("bool for int", json.dumps({"v": 1, "records": {fresh: {"binding": dict(bp, left=True), "minted": 1}}})),
                   ("bool schema", json.dumps({"v": True, "records": {fresh: {"binding": bp, "minted": 1}}})),
                   ("float schema", json.dumps({"v": 1.0, "records": {fresh: {"binding": bp, "minted": 1}}})),
                   ("float binding schema", json.dumps({"v": 1, "records": {fresh: {"binding": dict(bp, v=1.0), "minted": 1}}})),
                   ("bad token key", json.dumps({"v": 1, "records": {"told": {"binding": bp, "minted": 1}}}))):
    store.write_text(text)
    before = store.read_bytes()
    check(f"15_schema_invalid_refuses_and_is_kept: {name}",
          code(lambda: t.load(NOTE, fresh)) == code(lambda: t.save(NOTE, [b0])) == "target-store-error"
          and store.read_bytes() == before)
store.write_bytes(b'{"v": 1, "records": {"\xff": 1}}')
before = store.read_bytes()
check("15_invalid_utf8_store_refuses", code(lambda: t.load(NOTE, fresh)) == code(lambda: t.save(NOTE, [b0]))
      == "target-store-error" and store.read_bytes() == before)
store.unlink()
t.save(NOTE, [bp])
before = store.read_bytes()
check("15_invalid_incoming_binding_refused", code(lambda: t.save(NOTE, [bp, {}])) == "target-store-error"
      and store.read_bytes() == before)
store.unlink()
saved_state = os.environ["COEDIT_STATE_DIR"]
nested = Path(tempfile.mkdtemp()) / "a" / "b"
os.environ["COEDIT_STATE_DIR"] = str(nested)
old_umask = os.umask(0o022)
t.save(NOTE, [bp])
os.umask(old_umask)
check("15_new_state_ancestors_private", all(isolated.mode_is(p, 0o700)
                                            for p in (nested.parent, nested, nested / "targets")))
blocker = Path(tempfile.mkdtemp()) / "file"
blocker.write_text("not a directory")
os.environ["COEDIT_STATE_DIR"] = str(blocker)
check("15_store_dir_failure_is_a_store_error", code(lambda: t.save(NOTE, [bp])) == "target-store-error")
os.environ["COEDIT_STATE_DIR"] = saved_state

alias_dir = Path(tempfile.mkdtemp())
(alias_dir / "link.md").symlink_to(NOTE)
NOTE.write_text(plain)
alias_token = t.save(alias_dir / "link.md", [t.bind(plain, MARKDOWN, alias_dir / "link.md", *items(plain)[0], False)])[0]
check("15_paths_resolve_at_every_entry_point", t.store_path(alias_dir / "link.md") == t.store_path(NOTE)
      and t.load(NOTE, alias_token)["path"] == str(NOTE.resolve()))


SAVER = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import targets
path, bindings = json.loads(sys.stdin.readline())
print("ready", flush=True)
sys.stdin.readline()
for binding in bindings:
    targets.save(Path(path), [binding])
"""


def save_from_two_processes(first, second):
    """Save one binding at a time in each of two processes that start together."""
    store.unlink()
    workers = [subprocess.Popen([sys.executable, "-B", "-c", SAVER, str(Path(t.__file__).parent)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    for worker, bindings in zip(workers, (first, second)):
        worker.stdin.write(json.dumps([str(NOTE), bindings]) + "\n")
        worker.stdin.flush()
    ready = [worker.stdout.readline().strip() for worker in workers]
    for worker in workers:
        worker.stdin.write("go\n")
        worker.stdin.flush()
    ended = [worker.communicate(timeout=60) and worker.returncode for worker in workers]
    check("25_both_processes_saved", (ready, ended) == (["ready"] * 2, [0, 0]), (ready, ended))
    return json.loads(store.read_text())["records"]


many = [bind(plain.replace("Q" * 30, f"Q{i:03d}" + "Q" * 26)) for i in range(80)]
check("25_concurrent_mints_lose_no_record", len(save_from_two_processes(many[:40], many[40:])) == 80)
check("25_concurrent_same_binding_one_record", list(save_from_two_processes([bp] * 40, [bp] * 40)) == [t.token_of(bp)])

# --- cost ---------------------------------------------------------------------------------

big = "".join(f"A sentence discusses a topic in detail, number {i:05d} {{>>?<<}} and goes on.\n" for i in range(2000))
big += "filler " * ((300_000 - len(big)) // 7)
big_note = NOTE.with_name("big.md")
old = [dict(bp, path=str(big_note), left=i) for i in range(10_000)]
history = {t.token_of(b): {"binding": b, "minted": time.time()} for b in old}
t.store_path(big_note).write_text(json.dumps({"v": 1, "records": history}))
began = time.time()
minted = t.mint_many(big, MARKDOWN, big_note, items(big), lambda c: True)
mint_s = time.time() - began
check("26_mint_2000_copies_with_line_witness_and_10000_records_under_2s",
      isolated.within(mint_s, 2) and all(tok for tok, _ in minted) and t.load(big_note, minted[7][0])["lines"], f"{mint_s:.2f}s")
began = time.time()
binding = t.load(big_note, minted[1500][0])
found = t.match(big, MARKDOWN, binding, items(big))
match_s = time.time() - began
check("26_load_and_match_over_2000_candidates_under_2s", isolated.within(match_s, 2) and found[0].span == items(big)[1500][1].span, f"{match_s:.2f}s")
shared = "Lead. {==" + "h" * 5000 + "==}" + "{>>?<<}" * 200 + " tail text after."
shared_note = NOTE.with_name("shared.md")
t.store_path(shared_note).write_text(json.dumps({"v": 1, "records": {
    t.token_of(b): {"binding": b, "minted": time.time()} for b in (dict(x, path=str(shared_note)) for x in old)}}))
began = time.time()
shared_tokens = t.mint_many(shared, MARKDOWN, shared_note, items(shared), lambda c: True)
check("26_200_comments_on_one_long_thread_with_10000_records", all(tok for tok, _ in shared_tokens)
      and t.match(shared, MARKDOWN, t.load(shared_note, shared_tokens[150][0]), items(shared))[0].span == items(shared)[150][1].span
      and isolated.within(time.time() - began, 2), f"{time.time() - began:.2f}s")
huge = "Lead. {==" + "h" * 30000 + "==}" + "{>>?<<}" * 2000 + " tail."
began = time.time()
over = t.mint_many(huge, MARKDOWN, shared_note, items(huge), lambda c: True)
check("26_over_the_work_limit_gives_no_token_fast", all(r == (None, "target-too-costly") for r in over)
      and isolated.within(time.time() - began, 2), f"{time.time() - began:.2f}s")

# --- renewal (16b): the shift branch and the moved-P evidence case -------------------------
# No writer command inserts before the marker, so the shift branch is exercised directly.
from types import SimpleNamespace as _Edit

ren = "Lead words L" + "l" * 20 + " {>>q<<} " + "r" * 20 + "R trailing words. Elsewhere X" + "x" * 20 + " {>>q<<} " + "r" * 20 + "R end."
r_q, r_c = items(ren)[0]
r_b = bind(ren, 0)
r_window = t.match(ren, MARKDOWN, r_b, items(ren))[1]
p_text = "P" * 30
r_edit = _Edit(start=r_c.span[0], stop=r_c.span[0], insertion=p_text)  # text inserted at the source's start
r_after = ren[:r_c.span[0]] + p_text + ren[r_c.span[0]:]
renewed_b = t.renew(r_after, MARKDOWN, NOTE, r_b, r_c.span, r_window, r_edit, False, items(r_after))
check("16b_shift_branch_renews_at_the_shifted_span", renewed_b is not None
      and lands(r_after, renewed_b) == (r_c.span[0] + len(p_text), r_c.span[1] + len(p_text)))
check("16b_renewed_window_keeps_the_old_left_flank", renewed_b and renewed_b["left"] == r_b["left"] + len(p_text))
# The user moves P before the other copy (same right flank) and edits the target's surroundings.
moved_p = r_after.replace(p_text, "", 1).replace("Lead words L", "Lead wordz L")
moved_p = moved_p.replace("x" * 20 + " {>>q<<}", "x" * 20 + " " + p_text + "{>>q<<}")
check("16b_moved_P_does_not_carry_the_renewed_token", lands(moved_p, renewed_b) == "target-changed")
twice = renewed_b
for _ in range(2):  # successive renewals keep the original flanks
    span = t.match(r_after, MARKDOWN, twice, items(r_after))[0].span
    win = t.match(r_after, MARKDOWN, twice, items(r_after))[1]
    ins = _Edit(start=span[1], stop=span[1], insertion="{>>ans<<}")
    nxt = r_after[:span[1]] + "{>>ans<<}" + r_after[span[1]:]
    twice = t.renew(nxt, MARKDOWN, NOTE, twice, span, win, ins, False, items(nxt))
    r_after = nxt
check("16b_successive_renewals_keep_the_left_flank", twice is not None and twice["left"] == renewed_b["left"])

# --- the binding's profile must be the note's -----------------------------
check("binding_for_another_profile_refuses", code(lambda: t.match(plain, TYPST, bp, items(plain))) == "target-changed")

# --- the work limit at write time -------------------------------------------------------
big_thread = "Lead. {==" + "h" * 30000 + "==}" + "{>>?<<}" * 2000 + " tail."
saved_limit, t.WORK_LIMIT = t.WORK_LIMIT, 10 ** 12  # mint while the limit allows it
costly = bind(big_thread, 1999)
t.WORK_LIMIT = saved_limit
check("26_match_over_the_work_limit_refuses", lands(big_thread, costly) == "target-too-costly")

# --- the complete watcher event on a shared long thread, with retained history ------------
event_note = NOTE.with_name("event.md")
t.store_path(event_note).write_text(json.dumps({"v": 1, "records": {
    t.token_of(b): {"binding": b, "minted": time.time()} for b in (dict(x, path=str(event_note)) for x in old)}}))
shared_raw = wm.Snapshot(shared)
shared_ids = [m for m, _, _ in wm.iter_markers(shared_raw)]
began = time.time()
event_toks = wm.event_tokens(shared_raw, MARKDOWN, wm.build_pattern(None), None, event_note, shared_ids, True)
event_text = wm.format_group_event(("CRITIC", "?"), [(m, "open", None) for m in shared_ids], 199, event_note, event_toks)
event_s = time.time() - began
check("26_watcher_event_on_200_comments_of_one_thread_under_2s", isolated.within(event_s, 2) and event_text.count(" target t") == 200,
      f"{event_s:.2f}s")
huge_raw = wm.Snapshot(huge)
huge_ids = [m for m, _, _ in wm.iter_markers(huge_raw)]
began = time.time()
huge_toks = wm.event_tokens(huge_raw, MARKDOWN, wm.build_pattern(None), None, event_note, huge_ids, True)
huge_text = wm.format_group_event(("CRITIC", "?"), [(m, "open", None) for m in huge_ids], 1999, event_note, huge_toks)
check("26_over_limit_event_prints_the_no_token_hint_fast", isolated.within(time.time() - began, 2)
      and huge_text.split("\n")[-1].startswith("  writer: no copy has a target token (too costly)"), f"{time.time() - began:.2f}s")

print(f"\n{len(FAILURES)} failure(s)" if FAILURES else "\nall target checks passed")
sys.exit(1 if FAILURES else 0)
