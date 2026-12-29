#!/usr/bin/env python3
"""Writer contract tests. Transport is mocked; JS assertions inspect, not execute it."""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import argparse
import contextlib
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import obs_write as ow
import watch_markers as wm

FAILURES = []
STAMP = 'author="Claude" date="2026-10-15"'
real_claude_stamp, ow.claude_stamp = ow.claude_stamp, lambda: STAMP  # deterministic suggestion markup


def unstamp(text):
    """Claude's suggestion with its attribute stamp removed, for comparing markup shape."""
    return text.replace("{" + STAMP, "{")


def check(name, cond, detail=""):
    print(f"[{'ok' if cond else 'FAIL'}] {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)




def token_for(raw, marker_id, path=Path("note.md"), shown=None):
    """Mint the token a watcher event would print for `marker_id` in the snapshot
    `raw` (the one the agent saw). Its line witness follows what the event shows:
    the full line(s) unless one is over the event's 2,000-character cut. `shown`
    True stands for `show --lines`, False for an excerpt. None when the marker is
    missing or gets no token."""
    profile = ow.get_profile(Path(path))
    signoff = ";;" if profile.default_signoff else None
    found = [(q, c) for mid, q, c in ow.iter_markers(raw, profile, signoff=signoff) if mid == marker_id]
    if len(found) != 1:
        return None
    fits = (lambda c: ow.targets.lines_fit(raw, profile, c.span, wm.CTX_LINE_WIDTH)) if shown is None else (lambda c: shown)
    token, _ = ow.targets.mint_many(raw, profile, Path(path), found, fits)[0]
    return token


def cli(path, *args, probe=None, transport=None, sandbox=False, reason="quiet", seen=None, archive=None):
    """Run main(). An ID write given `--id ID` gets the token the watcher would have
    printed for it when the agent saw the note (`seen`, default: the file now)."""
    if args and args[0] in ow.ID_WRITE_COMMANDS and "--id" in args and "--target" not in args:
        i = args.index("--id")
        snapshot = seen if seen is not None else (path.read_text() if path.exists() else "")
        token = token_for(snapshot, args[i + 1], path) or "t" + "0" * 32
        args = (*args[:i], "--target", token, *args[i + 2:])
    stdout, stderr = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(sys, "argv", ["obs_write", *args, "--file", str(path)]))
        stack.enter_context(patch.object(sys, "stdin", io.StringIO("stdin answer\n")))
        stack.enter_context(patch.object(ow, "vault_relpath", return_value="note.md" if probe else None))
        stack.enter_context(patch.object(ow.write_guard, "sandboxed", return_value=sandbox))
        stack.enter_context(patch.object(ow, "write_archive", archive or MagicMock(return_value="ok")))  # tested on its own
        gate = stack.enter_context(patch.object(ow, "wait_gates", return_value=(probe or ow.Probe("no-leaf", None, None), reason)))
        eval_mock = stack.enter_context(patch.object(ow, "obsidian_eval", side_effect=transport or AssertionError("unexpected transport")))
        sleep = stack.enter_context(patch.object(ow.time, "sleep"))
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                ow.main()
            except SystemExit as e:
                code = e.code
    return code, stdout.getvalue(), stderr.getvalue(), gate, eval_mock, sleep


def arguments(command="insert", **kwargs):
    defaults = dict(content="new", marker_id=None, file=Path("note.md"), after_anchor=None, before_anchor=None,
                    replace_anchor=None, target=None, expect_line=None, scope=None, old=None, new=None)
    return argparse.Namespace(command=command, **{**defaults, **kwargs})


def prepare(raw, seen=None, shown=None, **kwargs):
    """prepare_edit on `raw`. An ID write given `marker_id` gets the token minted
    from `seen` (the snapshot the agent saw; default `raw`)."""
    args = arguments()
    for key, value in kwargs.items():
        setattr(args, key, value)
    if args.command in ow.ID_WRITE_COMMANDS and args.target is None:
        args.target = token_for(raw if seen is None else seen, args.marker_id, args.file, shown) or "t" + "0" * 32
        args.marker_id = None
    return ow.prepare_edit(raw, args)


def code_of(fn):
    """The TargetError code `fn` raises, or None."""
    try:
        fn()
    except ow.targets.TargetError as e:
        return e.code
    return None


def refused(raw, **kwargs):
    try:
        prepare(raw, **kwargs)
    except ValueError as e:
        return str(e)
    return None


class Clock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, delay):
        self.now += delay


def gated(path, probes, chain, disk="before", quiet=3):
    path.write_text(disk)
    os.utime(path, (100, 100))
    clock = Clock()
    with patch.dict(os.environ, {"OBS_WRITE_NO_WAIT": ""}), \
         patch.object(ow, "self_write_chain", return_value=chain) as read, \
         patch.object(ow, "leaf_state", side_effect=probes), \
         patch.object(ow.time, "monotonic", side_effect=lambda: clock.now), \
         patch.object(ow.time, "time", side_effect=lambda: 100 + clock.now), \
         patch.object(ow.time, "sleep", side_effect=clock.sleep):
        result = ow.wait_gates(path, "note.md", quiet)
    check("journal_is_read_once_per_gate", read.call_count == 1)
    return result, clock.now


def payload(code):
    """The transaction payload a write eval reads from its temp file."""
    path = json.JSONDecoder().raw_decode(code.split("readFileSync(", 1)[1])[0]
    return json.loads(Path(path).read_text(encoding="utf-8"))


with tempfile.TemporaryDirectory(prefix="coedit-writer-") as tmp, \
     patch.object(ow, "JOURNAL", Path(tmp) / "journal.jsonl"):
    path = Path(tmp) / "note.md"
    path.write_text("before")

    # Parse-time errors must not run gates, transport, stdin, or journal mutations.
    for flags in (("insert", "--replace-anchor", "be", "--expect-line", "14"),
                  ("insert", "--after-anchor", ""),
                  ("answer",), ("answer", "--marker-line", "x"),
                  ("append", "--title", "x"), ("append", "--id", "x"),
                  ("append", "--since", "2026-09-18T00:00:00Z"),
                  ("show", "--id", "x", "--content", "x"),
                  ("log", "--limit", "0"), ("log", "--since", "2026-09-18"),
                  ("append", "--quiet", "0")):
        with patch.object(ow, "journal") as journal, patch.object(sys, "stdin") as stdin:
            result = cli(path, *flags)
        check("incompatible_flags_refuse_before_side_effects " + repr(flags),
              result[0] == 2 and not result[3].called and not result[4].called and not journal.called)
    check("overlapping_anchor_refuses", refused("aaa", after_anchor="aa") == "anchor-ambiguous")
    check("missing_anchor_refuses", refused("abc", before_anchor="z") == "anchor-missing")
    check("multiline_midline_replacement_refuses", refused("x A y", replace_anchor="A", content="B\nC", expect_line="x A y") == "anchor-midline-multiline-content")
    edit = prepare("head\nA\ntail", replace_anchor="A", content="B\nC", expect_line="A")
    check("whole_line_multiline_replacement", ow.apply_edit("head\nA\ntail", edit) == "head\nB\nC\ntail")
    marker = "before {>>question<<} after"
    mid = next(ow.iter_markers(marker))[0]
    check("stale_token_refuses", refused(marker.replace("before", "bef0re"), command="answer", marker_id=mid, seen=marker) == "target-changed")
    check("physical_line_bounds_preserve_form_feed", ow.line_bounds("a\fb\nnext", (2, 3)) == (0, 3))

    # Transport payloads contain full text; JavaScript guard ordering is inspected.
    before = "😀x🦊y"
    edit = ow.Edit(1, 3, "z", "replace")
    seen = {}

    def capture(code):
        seen["payload"] = payload(code)
        return False, "=> OK:abc", "Electron FATAL"
    with patch.object(ow, "obsidian_eval", side_effect=capture) as transport:
        result = ow.eval_write("note.md", before, edit)
    code = transport.call_args.args[0]
    p = seen["payload"]
    check("payload_file_is_removed_after_the_eval", not Path(json.JSONDecoder().raw_decode(code.split("readFileSync(", 1)[1])[0]).exists())
    real_mkstemp = tempfile.mkstemp
    with tempfile.TemporaryDirectory(suffix=",comma") as comma_dir, \
         patch.object(ow.tempfile, "mkstemp", side_effect=lambda **kw: real_mkstemp(dir=comma_dir, **kw)), \
         patch.object(ow, "obsidian_eval", side_effect=capture):
        ow.eval_write("note.md", before, edit)
    check("payload_path_with_comma_round_trips", seen["payload"]["old"] == "x🦊")
    long_rel = "d/" * 511 + "n.md"
    with patch.object(ow.subprocess, "run", return_value=ow.subprocess.CompletedProcess([], 0, "=> NOLEAF", "")) as probe_run:
        ow.leaf_state(long_rel)
        ow.landed_check(long_rel, Path("/nonexistent"), "a", ow.Edit(0, 1, "b", "replace"))
    check("probes_with_max_length_path_stay_under_cap", probe_run.call_count == 2
          and all(len(c.args[0][-1].encode()) <= ow.EVAL_CODE_MAX for c in probe_run.call_args_list))
    big = "x" * 70000 + "\n"
    with patch.object(ow, "obsidian_eval", side_effect=lambda c: (seen.update(code=c, payload=payload(c)), (True, "=> OK:1", ""))[1]):
        ow.eval_write("note.md", big, ow.Edit(0, 1, "y", "replace"))
    # Constant size, whatever the note: a quarter of the CLI cap stays free for growth (a
    # third until the review-panel guard, 23.11.2026, whose code travels in the payload).
    check("large_note_keeps_eval_code_small", len(seen["code"].encode()) < ow.EVAL_CODE_MAX * 3 // 4 and seen["payload"]["snapshot"] == big)
    with patch.object(ow.subprocess, "run") as direct_run:
        oversized = ow.obsidian_eval("1+" * 5000 + "1")
    check("oversized_eval_is_never_sent", not direct_run.called and oversized[0] is False and "eval-code-too-large" in oversized[2])
    probe_state = ow.Probe("clean", None, "before\n")
    with patch.object(ow, "EVAL_CODE_MAX", 10), patch.object(ow.subprocess, "run") as run:
        oversized_cli = cli(path, "append", "--content", "new", probe=probe_state, transport=ow.obsidian_eval)
    check("oversized_write_refuses_once_without_recovery", oversized_cli[0] == 4 and "not sent and nothing was written" in oversized_cli[2]
          and not run.called and not oversized_cli[5].called)
    check("unicode_offsets_use_utf16_for_both_ends", (p["start"], p["stop"], p["old"]) == (2, 5, "x🦊"))
    check("sentinel_wins_over_electron_exit_status", result == ("ok", "Electron FATAL", "abc"))
    check("snapshot_drift_refuses_before_replace", code.index("text !== p.snapshot") < code.index("ed.replaceRange("))
    check("exact_old_span_guard", "text.slice(p.start, p.stop) !== p.old" in code)
    check("divergent_panes_refuse", "l.view.editor.getValue() !== text" in code)
    check("transaction_does_not_refuse_own_dirty_buffer", "view.dirty" not in code)
    check("single_bounded_replaceRange", code.count("ed.replaceRange(") == 1 and "setValue(" not in code)
    check("cursor_in_target_refuses_when_focused", "document.hasFocus() && app.workspace.activeLeaf === leaf" in code
          and "f&&p.focus.some(g=>Math.min(a,b)<g[1]&&Math.max(a,b)>g[0])" in code
          and code.index("ERR:cursor-in-target") < code.index("ed.replaceRange("))
    with patch.object(ow, "obsidian_eval", side_effect=lambda c: (seen.update(payload=payload(c)), (True, "OK:1", ""))[1]):
        ow.eval_write("note.md", "x" * 5000, ow.Edit(0, 5000, "y", "replace"))
    check("payload_old_span_is_not_journal_truncated", len(seen["payload"]["old"]) == 5000)
    check("fnv_utf16_known_vectors", ow.fnv1a32("") == "811c9dc5" and ow.fnv1a32("hello") == "4f9f2cab"
          and ow.fnv1a32("😀") == ow.fnv1a32("\ud83d\ude00") == "cb31c4b8")

    for state in ("clean", "dirty", "no-leaf", "error"):
        data = dict(state=state, fnv="abc" if state in ("clean", "dirty") else None,
                    text="snapshot" if state in ("clean", "dirty") else None)
        with patch.object(ow, "obsidian_eval", return_value=(False, "=> STATE:" + json.dumps(data), "noise")):
            check("probe_sentinel_first_" + state, ow.leaf_state("note.md") == ow.Probe(**data))
    for output in ("clean", "STATE:[]", "STATE:null", "STATE:{}",
                   'STATE:{"state":"clean","fnv":123,"text":"x"}',
                   'STATE:{"state":"clean","fnv":"ABC","text":"x"}',
                   'STATE:{"state":"clean","fnv":"abc","text":null}'):
        with patch.object(ow, "obsidian_eval", return_value=(True, output, "")):
            check("unknown_probe_fails_closed", ow.leaf_state("note.md").state == "error")

    before, after = "before", "after"
    baseline = (ow.fnv1a32(after), ow.fnv1a32(before))
    chain = (baseline[0], set(baseline))
    clean, dirty = ow.Probe("clean", baseline[0], after), ow.Probe("dirty", baseline[0], after)
    for probe in (clean, dirty):
        for disk in (before, after):
            gate, delay = gated(path, [probe], chain, disk)
            check("disk_lag_at_pre_fnv_allows_self_write" if disk == before else "matching_fnv_skips_recent_mtime",
                  gate == (probe, "self-write") and delay == 0)
    gate, delay = gated(path, [clean] * 7, chain, "external")
    check("external_disk_change_disables_self_write", gate == (clean, "quiet") and delay == 3)
    other = ow.Probe("dirty", ow.fnv1a32("typed"), "typed")
    gate, delay = gated(path, [other] * 6 + [clean], chain)
    check("human_dirty_buffer_waits_until_restored", delay == 3 and gate == (clean, "self-write"))
    with patch.object(ow, "GATE_TIMEOUT_S", 2):
        gate, _ = gated(path, [other] * 20, chain)
        check("gate_timeout_returns_last_probe", gate == (other, "timeout") and "unsaved changes" in ow.gate_timeout_detail(gate[0]))
        broken = ow.Probe("error", None, None)
        gate, _ = gated(path, [broken] * 20, None)
        check("gate_timeout_error_names_obsidian", gate == (broken, "timeout") and "no usable answer from Obsidian" in ow.gate_timeout_detail(gate[0]))
    for hash_value in ("different", None):
        probe = ow.Probe("clean", hash_value, "typed")
        gate, delay = gated(path, [probe] * 7, chain)
        check("different_or_missing_fnv_waits_for_quiet", delay == 3 and gate == (probe, "quiet"))

    def row(**fields):
        return {"ts": "2026-09-18T12:00:00.000+00:00", "file": str(path), "cmd": "append",
                "surface": "editor", "result": "ok", "buffer_fnv": baseline[0], "pre_fnv": baseline[1], **fields}

    def history(*rows):
        ow.JOURNAL.write_text("".join(json.dumps(r) + "\n" for r in rows))

    history(row())
    check("last_fnv_is_read_across_separate_invocations", ow.self_write_chain(path) == chain and ow.self_write_chain(path) == chain)
    history(row(), row(file=str(path.with_name("other.md"))))
    check("latest_other_file_does_not_replace_target_baseline", ow.self_write_chain(path) == chain)
    history(row(), row(result="eval-transient-retry"))
    check("retry_diagnostics_do_not_replace_baseline", ow.self_write_chain(path) == chain)
    for invalid in (dict(surface="disk"), dict(result="eval-error"), dict(buffer_fnv=None),
                    dict(buffer_fnv="XYZ"), dict(pre_fnv="XYZ")):
        history(row(), row(**invalid))
        check("newer_terminal_write_invalidates_baseline", ow.self_write_chain(path) is None)
    history(row(pre_fnv=None))
    check("legacy_editor_success_remains_eligible", ow.self_write_chain(path) == (baseline[0], {baseline[0]}))
    for tail in ("{", "{}\n", "[]\n", json.dumps(row())):
        history(row())
        with ow.JOURNAL.open("a") as stream:
            stream.write(tail)
        check("malformed_journal_tail_disables_shortcut", ow.self_write_chain(path) is None)
    ow.JOURNAL.write_text("{torn\n" + json.dumps(row()) + "\n")
    check("older_journal_damage_keeps_shortcut", ow.self_write_chain(path) == chain)
    history(row(), row(result="anchor-old-ambiguous", buffer_fnv=None, pre_fnv=None))
    check("refusals_do_not_break_the_chain", ow.self_write_chain(path) == chain)
    older = ow.fnv1a32("older")
    history(row(buffer_fnv=baseline[1], pre_fnv=older), row())
    check("trailing_chain_collects_every_state", ow.self_write_chain(path) == (baseline[0], {baseline[0], baseline[1], older}))
    gate, delay = gated(path, [dirty], ow.self_write_chain(path), "older")
    check("disk_lagging_two_writes_allows_self_write", gate == (dirty, "self-write") and delay == 0)
    history(row(buffer_fnv=baseline[1], pre_fnv=older), row(surface="disk"), row())
    check("chain_stops_at_a_non_editor_write", ow.self_write_chain(path) == (baseline[0], set(baseline)))
    with patch.object(ow, "read_journal", side_effect=PermissionError):
        check("unreadable_journal_disables_shortcut", ow.self_write_chain(path) is None)

    history()
    path.write_text("before")
    probe = ow.Probe("clean", ow.fnv1a32("before"), "before")
    for response in ((False, "OK:abc", "Electron FATAL"), (True, "ERR:cursor-in-target", ""),
                     (True, "NOLEAF", ""), (False, "ERR:anchor-snapshot-drifted", "Electron FATAL")):
        result = cli(path, "append", "--content", "new", probe=probe, transport=lambda code: response)
        expected = 0 if response[1].startswith("OK:") else (4 if response[1] == "NOLEAF" else 3)
        check("receipt_or_terminal_refusal", result[0] == expected and result[1] == ("ok\n" if expected == 0 else ""))
        check("no_editor_to_disk_fallthrough", path.read_text() == "before")
        check("success_never_waits_for_persistence_by_default", not result[5].called)
        if expected == 0:
            entry = ow.read_journal()[0][-1]
            check("electron_stderr_journaled_not_printed", result[2] == "" and entry["detail"] == "Electron FATAL"
                  and entry["disk"] == "unchecked" and entry["confirmation"] == "sentinel")

    result = cli(path, "append", "--content", "new", probe=probe,
                 transport=lambda code: (False, "", "Electron FATAL transport crash"))
    check("failed_transport_details_are_journal_only", result[0] == 4 and result[1] == ""
          and "FATAL" not in result[2] and "Electron FATAL" in ow.read_journal()[0][-1]["detail"])

    def lost_response(code):
        if "const p = " in code:
            return False, "", "Electron FATAL after write"
        return True, json.dumps("before\nnew\n"), ""
    result = cli(path, "append", "--content", "new", probe=probe, transport=lost_response)
    entry = ow.read_journal()[0][-1]
    check("recovered_success_receipt_and_confirmation", result[:3] == (0, "ok\n", "")
          and entry["confirmation"] == "landed-check" and entry["buffer_fnv"] is None
          and entry["disk"] == "unchecked" and "Electron FATAL" in entry["detail"])

    observed = []
    def drifted(code):
        observed.append(payload(code))
        return True, "ERR:anchor-snapshot-drifted", ""
    # Gate-approved text is deliberately older than disk; no later snapshot read.
    path.write_text("human typed after probe")
    result = cli(path, "append", "--content", "new", probe=probe, transport=drifted)
    check("typing_between_gate_and_snapshot_cannot_be_adopted", result[0] == 3 and observed[0]["snapshot"] == "before")

    replies = iter([(True, "ERR:anchor-snapshot-drifted", ""), (True, "OK:abc", "")])
    result = cli(path, "append", "--content", "new", probe=probe, transport=lambda code: next(replies))
    rows = ow.read_journal()[0]
    check("keystroke_in_write_window_regates_once", result[:2] == (0, "ok\n") and result[3].call_count == 2
          and rows[-2]["result"] == "snapshot-drift-retry" and rows[-1]["result"] == "ok")
    result = cli(path, "append", "--content", "new", probe=probe, transport=lambda code: (True, "ERR:anchor-snapshot-drifted", ""))
    check("second_drift_refuses", result[0] == 3 and result[4].call_count == 2 and ow.read_journal()[0][-1]["result"] == "ERR:anchor-snapshot-drifted")
    replies = iter([(False, "", "lost response"), (True, json.dumps("before"), ""), (True, "ERR:anchor-snapshot-drifted", "")])
    result = cli(path, "append", "--content", "new", probe=probe, transport=lambda code: next(replies))
    check("refusal_after_transport_recovery_does_not_regate", result[0] == 3 and result[3].call_count == 1
          and ow.read_journal()[0][-1]["result"].startswith("ERR:anchor-snapshot-drifted; after transport recovery"))
    check("drift_retry_rows_stay_out_of_log_and_chain", "snapshot-drift-retry" not in cli(path, "log")[1])
    for persist in (False, True):
        path.write_text("before")
        result = cli(path, "append", "--content", "new", *(["--wait-persist"] if persist else []),
                     probe=probe, transport=lambda code: (True, "OK:abc", ""))
        entry = ow.read_journal()[0][-1]
        check("pending_persistence_keeps_clean_receipt", result[:3] == (0, "ok\n", "")
              and entry["disk"] == ("pending" if persist else "unchecked") and result[5].called == persist)

    edit = ow.Edit(0, 1, "XX", "replace")
    path.write_text("X")
    with patch.object(ow, "eval_write", return_value=("error", "lost response", "")) as write, \
         patch.object(ow, "landed_check", return_value="absent"), patch.object(ow.time, "sleep"):
        result = ow.eval_write_with_retry("note.md", path, "X", edit, "insert")
    check("replacement_retaining_anchor_can_retry_unchanged_snapshot", write.call_count == 3
          and all(c.args[:3] == ("note.md", "X", edit) for c in write.call_args_list)
          and len({c.args[3] for c in write.call_args_list}) == 1)
    for checks in (["error", "error", "present"], ["present"], ["error", "error", "error"]):
        with patch.object(ow, "eval_write", return_value=("error", "lost response", "")) as write, \
             patch.object(ow, "landed_check", side_effect=checks), patch.object(ow.time, "sleep"):
            result = ow.eval_write_with_retry("note.md", path, "X", edit, "insert")
        check("uncertain_live_result_never_retries_write", write.call_count == 1)
        check("final_authoritative_recovery_has_no_invented_hash", result[0] == ("ok-landed" if checks[-1] == "present" else "error") and result[2] == "")
    for status in ("refused", "no-leaf"):
        with patch.object(ow, "eval_write", return_value=(status, "ERR:anchor-missing", "")) as write, \
             patch.object(ow, "landed_check") as landed:
            ow.eval_write_with_retry("note.md", path, "X", edit, "insert")
        check("semantic_refusals_never_retry", write.call_count == 1 and not landed.called)

    with patch.object(ow, "eval_write", side_effect=[("error", "Electron FATAL", ""),
                                                    ("refused", "ERR:cursor-in-target", "")]), \
         patch.object(ow, "landed_check", return_value="absent"), patch.object(ow.time, "sleep"):
        result = ow.eval_write_with_retry("note.md", path, "X", edit, "insert")
    check("retry_preserves_semantic_refusal_and_marks_recovery", result == ("refused", "ERR:cursor-in-target; after transport recovery", ""))

    # Terminal journal data describes actual edits on both surfaces.
    for command, raw, flags in (("append", "head\ntail", []),
                                ("insert", "head\nold\ntail", ["--replace-anchor", "old", "--expect-line", "old"]),
                                ("answer", "head\n{>>question<<}\ntail", ["--id", mid])):
        for editor in (False, True):
            path.write_text(raw)
            probe = ow.Probe("clean", ow.fnv1a32(raw), raw) if editor else None
            result = cli(path, command, *flags, "--content", "new", *([] if editor else ["--allow-outside-vault"]),
                         probe=probe, transport=lambda code: (True, "OK:abc", ""))
            entry = ow.read_journal()[0][-1]
            edit = prepare(raw, command=command, content="new", marker_id=mid,
                           replace_anchor="old", expect_line="old" if command == "insert" else None)
            check("all_write_commands_record_actual_old_new_spans", result[0] == 0 and entry["old"] == raw[edit.start:edit.stop]
                  and entry["new"] == edit.insertion and entry["pre_fnv"] == ow.fnv1a32(raw))
            check("journal_line_is_prewrite_span_line", entry["line"] == raw.count("\n", 0, edit.start) + 1)
            check("journal_durations_and_schema", entry["schema"] == 2 and entry["gate_ms"] >= 0 and entry["elapsed_ms"] >= 0)
            if not editor:
                check("disk_write_records_new_text", "disk_new" not in entry and entry["new"] == edit.insertion)
    path.write_text("stale")
    original = ow.prepare_edit
    with patch.object(ow, "prepare_edit", side_effect=lambda raw, args: (path.write_text("drifted"), original(raw, args))[1]):
        result = cli(path, "append", "--content", "new", "--allow-outside-vault")
    check("late_disk_drift_refuses_with_exit_three", result[0] == 3 and path.read_text() == "drifted"
          and ow.read_journal()[0][-1]["result"] == "anchor-snapshot-drifted")
    raw = "😀" * 5000
    path.write_text(raw)
    existing = ow.JOURNAL.read_bytes()
    result = cli(path, "insert", "--replace-anchor", raw, "--expect-line", raw,
                 "--content", "y" * 5001, "--allow-outside-vault")
    entry = ow.read_journal()[0][-1]
    check("span_caps_preserve_lengths_and_truncation_flags", result[0] == 0 and len(entry["old"]) == len(entry["new"]) == 4096
          and (entry["old_chars"], entry["new_chars"]) == (5000, 5001) and entry["old_truncated"] and entry["new_truncated"])
    check("journal_append_keeps_existing_bytes", ow.JOURNAL.read_bytes().startswith(existing))
    ow.journal(row(detail="z" * 9000))
    entry = ow.read_journal()[0][-1]
    check("detail_caps_preserve_truncation_flag", len(entry["detail"]) == 8192 and entry["detail_truncated"])
    with patch.object(ow, "JOURNAL", Path(tmp)):
        result = cli(path, "append", "--content", "new", "--allow-outside-vault")
    check("journal_failure_after_confirmed_write_does_not_invite_retry", result[0] == 0 and result[1] == "ok\n" and "journal write failed" in result[2])

    # Log is read-only, works without a target, filters before limiting, and quotes text.
    path = Path(tmp) / "deleted.md"
    history(row(new="old SHA"), row(schema=2, old="a\nb\x1b", new="c", line=2, new_truncated=True),
            row(file=str(path.with_name("other.md")), schema=2, old="", new="other"),
            row(result="eval-transient-retry"),
            row(schema=2, ts="2026-09-18T13:00:00+00:00", old="d", new="last", line=3))
    original = ow.JOURNAL.read_bytes()
    result = cli(path.parent / "." / path.name, "log", "--since", "2026-09-18T14:00:00+02:00", "--limit", "2")
    check("log_filters_canonical_file_since_inclusive_and_limits_oldest_first", result[0] == 0
          and '"a\\nb\\u001b"' in result[1] and result[1].index('"c"') < result[1].index('"last"')
          and 'other' not in result[1] and 'span unavailable' not in result[1] and '[truncated]' in result[1])
    check("log_works_for_deleted_target_and_never_writes_or_calls_obsidian", not path.exists() and not result[3].called
          and not result[4].called and ow.JOURNAL.read_bytes() == original)
    result = cli(path, "log")
    check("log_reads_legacy_rows_without_inventing_spans", 'span unavailable' in result[1] and 'old SHA' not in result[1])
    with ow.JOURNAL.open("a") as stream:
        stream.write("garbled\n[]\n")
    result = cli(path, "log")
    check("log_skips_corrupt_rows_with_one_warning", result[0] == 0 and result[2].count("WARNING") == 1 and "6, 7" in result[2] and '"last"' in result[1])
    history(row(schema=2, old="a", new="b", line=1), row(result="eval-error", detail="lost"), row(result="anchor-missing"))
    result = cli(path, "log")
    check("log_shows_refused_and_uncertain_outcomes", result[1].count("\n") >= 3 and "eval-error" in result[1] and "anchor-missing" in result[1]
          and result[1].index('"b"') < result[1].index("eval-error"))
    check("log_prints_details_for_unsuccessful_rows", '  detail: "lost"' in result[1] and '  detail: "anchor-missing"' in result[1]
          and " L?" not in result[1] and " ?" not in result[1])
    with patch.object(ow, "JOURNAL", Path(tmp) / "missing.jsonl"):
        result = cli(path, "log")
        check("missing_journal_empty_history_and_no_baseline", result[0] == 0 and "No writes recorded" in result[1] and ow.self_write_chain(path) is None)
    with patch.object(ow, "JOURNAL", Path(tmp)):
        check("unreadable_log_exits_four", cli(path, "log")[0] == 4)

# Agent-facing clarity: an agent once took --expect-line for a line number.
with tempfile.TemporaryDirectory(prefix="coedit-clarity-") as tmp, \
     patch.object(ow, "JOURNAL", Path(tmp) / "journal.jsonl"):
    path = Path(tmp) / "note.md"
    line14 = "- [ ] sample task: a line of text"
    path.write_text(f"head\n{line14}\ntail\n")
    result = cli(path, "insert", "--replace-anchor", line14, "--expect-line", "14", "--allow-outside-vault")
    check("line_number_expect_line_is_an_argument_error", result[0] == 2 and "must contain the anchor exactly" in result[2]
          and result[2].count("\n") == 2 and not result[3].called)
    result = cli(path, "insert", "--replace-anchor", "sample", "--expect-line", "sample task", "--allow-outside-vault")
    check("stale_expect_line_names_current_text", result[0] == 3 and "expect-line-mismatch:" in result[2]
          and "\n" + line14 in result[2] and path.read_text() == f"head\n{line14}\ntail\n")
    number_line = "- [ ] 14"
    path.write_text(f"{number_line}\n")
    result = cli(path, "insert", "--replace-anchor", "14", "--expect-line", "14", "--allow-outside-vault")
    check("digit_expect_line_mismatch_hints_line_text", result[0] == 3 and "not a line number" in result[2])
    result = cli(path, "insert", "--replace-anchor", number_line, "--allow-outside-vault", "--content", "- [x] 14")
    check("whole_line_replace_anchor_needs_no_expect_line", result[0] == 0 and path.read_text() == "- [x] 14\n")
    path.write_text("x A y\n")
    result = cli(path, "insert", "--replace-anchor", "A", "--allow-outside-vault", "--content", "B")
    check("midline_replace_without_expect_line_is_exit_two", result[0] == 2 and "expect-line-required:" in result[2]
          and path.read_text() == "x A y\n" and ow.read_journal()[0][-1]["result"] == "expect-line-required")
    check("whole_line_rule_is_exact", refused("  A\n", replace_anchor="A") == "expect-line-required"
          and refused("A", replace_anchor="A") is None and refused("xA\n", replace_anchor="A") == "expect-line-required"
          and refused("A\n", replace_anchor="A", expect_line="stale") == "expect-line-mismatch")
    result = cli(path, "edit", "--old", "A", "--new", "B")
    check("old_new_on_edit_points_to_suggest", result[0] == 2 and "--old belongs to suggest; edit takes its new text via --content or stdin" in result[2])
    result = cli(path, "append", "--id", "abc")
    check("incompatible_option_uses_typed_flag_and_lists_accepted", result[0] == 2 and "--id is not an option of append" in result[2]
          and "--content" in result[2] and "marker-id" not in result[2])
    result = cli(path, "log", "--since", "2026-09-18")
    check("since_error_keeps_the_reason", result[0] == 2 and "explicit offset or Z" in result[2] and "e.g. 2026-09-25T08:00:00Z" in result[2])
    with patch.object(ow, "journal") as journal:
        result = cli(path, "append", "--content", "x", probe=ow.Probe("clean", None, "x A y\n"), sandbox=True)
    check("sandboxed_editor_write_exits_four_without_probe", result[0] == 4 and "obs-write: sandboxed:" in result[2]
          and not result[3].called and not journal.called)
    result = cli(path, "show", "--id", "deadbeef")
    check("show_missing_id_explains", result[0] == 3 and "no live marker has this ID" in result[2]
          and "Identity cannot be recovered" in result[2])
    check("recovery_suffix_survives_refusal_message",
          ow.refusal_message("ERR:cursor-in-target; after transport recovery", "ERR:cursor-in-target; after transport recovery")
          == "ERR:cursor-in-target; after transport recovery: " + ow.REFUSAL_HELP["cursor-in-target"])
    check("unmapped_outcome_keeps_its_code", ow.refusal_message("outside-vault-refused", "outside vault") == "outside-vault-refused: outside vault")
    check("half_crlf_anchor_is_not_whole_line", refused("A\r\n", replace_anchor="A\r") == "expect-line-required"
          and refused("A\r\n", replace_anchor="A") is None)
    result = cli(path, "resolve", "--id", "deadbeef", "--old", "x")
    check("old_on_contentless_command_lists_options", result[0] == 2 and "--old is not an option of resolve" in result[2] and "--content" not in result[2])
    help_text = io.StringIO()
    with contextlib.redirect_stdout(help_text), patch.object(sys, "argv", ["obs_write", "-h"]):
        try:
            ow.main()
        except SystemExit:
            pass
    check("help_has_an_example_per_command", all(f"obs_write.py {c} " in help_text.getvalue() for c in ow.COMMAND_OPTIONS)
          and "--expect-line TEXT" in help_text.getvalue())

# Spec B: complete context, explicit edit scopes, whitespace and tracked changes.
with tempfile.TemporaryDirectory(prefix="coedit-writer-b-") as tmp, \
     patch.object(ow, "JOURNAL", Path(tmp) / "journal.jsonl"):
    path = Path(tmp) / "note.md"
    request = "{>>tighten<<}"
    mid = next(ow.iter_markers(request))[0]

    def changed(raw, command="edit", **kwargs):
        return unstamp(ow.apply_edit(raw, prepare(raw, command=command, marker_id=mid, **kwargs)))

    raw = "head\n  old " + request + " tail\nend\n"
    check("edit_line_preserves_surrounding_lines", changed(raw, scope="line", content="new") == "head\nnew\nend\n")
    check("edit_line_accepts_multiline_content", changed(raw, scope="line", content="a\nb") == "head\na\nb\nend\n")
    check("edit_line_empty_keeps_newline", changed(raw, scope="line", content="") == "head\n\nend\n")
    check("edit_marker_preserves_prefix_and_suffix", changed(raw, scope="marker", content="new") == raw.replace(request, "new"))
    check("edit_marker_midline_multiline_refuses", refused(raw, command="edit", marker_id=mid, scope="marker", content="a\nb") == "anchor-midline-multiline-content")
    check("edit_line_needs_the_line_witness", refused(raw, command="edit", marker_id=mid, scope="line", shown=False) == "target-line-changed")
    longer = "head\n  old words here, and more of them, " + request + " tail text that goes on for a while\nend\n"
    check("edit_line_refuses_a_line_changed_elsewhere",
          refused(longer.replace("old words", "new words"), command="edit", marker_id=mid, scope="line", seen=longer) == "target-line-changed")
    check("edit_marker_whole_line_allows_multiline", changed(request, scope="marker", content="a\nb") == "a\nb")
    for marker in (request, "{>>tighten\nthis<<}", "<!-- TODO(robin): tighten -->",
                   '{author="Robin">>tighten<<}', '{>><!-- TODO(robin): tighten --><<}'):
        for prefix, suffix, expected in (("", "\nnext", "next"), ("head\n", "\nnext", "head\nnext"),
                                         ("head\n", "", "head\n")):
            source = prefix + "  " + marker + "\t" + suffix
            marker_id = next(ow.iter_markers(source))[0]
            result = ow.apply_edit(source, prepare(source, command="resolve", marker_id=marker_id))
            check("resolve_standalone_first_middle_last_line", result == expected, repr(result))
    for source, expected in (("alpha " + request + " beta", "alpha beta"),
                             ("alpha " + request, "alpha"), (request + " beta", " beta"),
                             ("alpha" + request + "beta", "alphabeta"),
                             ("alpha" + request + " ", "alpha"),
                             ("alpha  " + request + "  ", "alpha   "),
                             ("alpha\t" + request + "\t", "alpha\t\t"),
                             (request + '<!-- CLAUDE(x): answer -->', '<!-- CLAUDE(x): answer -->')):
        check("resolve_removes_at_most_one_adjacent_space_and_preserves_answers", changed(source, "resolve") == expected)

    source = "old " + request + " tail"
    for old, new, expected in ((None, "new", "old " + request + "{++new++} tail"),
                               ("old", "new", "{~~old~>new~~} " + request + " tail"),
                               ("old", "", "{--old--} " + request + " tail")):
        check("suggest_replacement_deletion_and_insertion_have_exact_markup", changed(source, "suggest", old=old, new=new) == expected)
    check("suggest_preserves_old_and_new_unicode", changed("ä😀 " + request, "suggest", old="ä😀", new="ß🦊") == "{~~ä😀~>ß🦊~~} " + request)
    for source, old, reason in (("old " + request, "absent", "anchor-old-missing"),
                                 ("old old " + request, "old", "anchor-old-ambiguous"),
                                 ("aaa " + request, "aa", "anchor-old-ambiguous"),
                                 ("old " + request, "old", "suggestion-empty")):
        check("suggest_missing_duplicate_overlapping_and_noop_refuse", refused(source, command="suggest", marker_id=mid, old=old, new=old) == reason)
    check("suggest_cannot_replace_inside_request_comment", refused(source, command="suggest", marker_id=mid, old="tighten", new="x") == "suggestion-overlaps-comment")
    quoted = 'prose ' + request + '{author="Claude">>CLAUDE(x): prose is fine<<}'
    check("suggest_old_ignores_text_quoted_inside_comments", changed(quoted, "suggest", old="prose", new="wording") == "{~~prose~>wording~~} " + request + '{author="Claude">>CLAUDE(x): prose is fine<<}')
    check("suggest_old_only_inside_comment_names_the_comment", refused(quoted, command="suggest", marker_id=mid, old="fine", new="x") == "suggestion-overlaps-comment")
    check("suggest_line_keeps_request_outside_tracked_block", changed("Old wording. " + request, "suggest", scope="line", new="Tighter.") == "{~~Old wording.~>Tighter.~~}" + request)
    wrapped = "Old wording. {>><!-- TODO(robin): tighten --><<}"
    wrapped_id = next(ow.iter_markers(wrapped))[0]
    check("suggest_line_accepts_html_wrapped_in_critic_request", unstamp(ow.apply_edit(wrapped, prepare(wrapped, command="suggest", marker_id=wrapped_id, scope="line", new="New")))
          == "{~~Old wording.~>New~~}{>><!-- TODO(robin): tighten --><<}")
    crlf = "head\r\nOld wording. " + request + "\r\ntail\r\n"
    check("crlf_line_block_excludes_carriage_return", changed(crlf, "suggest", scope="line", new="New") == "head\r\n{~~Old wording.~>New~~}" + request + "\r\ntail\r\n"
          and changed("head\r\n" + request + "\r\ntail\r\n", "resolve") == "head\r\ntail\r\n")
    tex = Path("x.tex"); typ = Path("x.typ")
    tex_mid = "\\newcommand{\\x}{A}% TODO(robin): check ;;\ntext"
    tex_id = next(ow.iter_markers(tex_mid, ow.LATEX, signoff=";;"))[0]
    check("latex_midline_resolve_keeps_bare_percent", ow.apply_edit(tex_mid, prepare(tex_mid, command="resolve", marker_id=tex_id, file=tex)) == "\\newcommand{\\x}{A}%\ntext")
    tex_own = "text\n% TODO(robin): check ;;\nmore"
    check("latex_whole_line_resolve_deletes_line", ow.apply_edit(tex_own, prepare(tex_own, command="resolve", marker_id=tex_id, file=tex)) == "text\nmore")
    for name, raw, f in (("md_fence", "```\n<!-- TODO(robin): x -->\n```\n", Path("x.md")),
                         ("typ_raw", "```\n// TODO(robin): x ;;\n```\n", typ),
                         ("tex_verbatim", "\\begin{verbatim}\n% TODO(robin): x ;;\n\\end{verbatim}\n", tex)):
        prof = ow.get_profile(f)
        lit_id = next(ow.iter_markers(raw, prof, signoff=";;" if prof.default_signoff else None))[0]
        check("answer_inside_literal_refuses_" + name, refused(raw, command="answer", marker_id=lit_id, file=f) == "answer-inside-literal")
    check("suggest_standalone_line_becomes_insertion", changed("  " + request, "suggest", scope="line", new="New") == "{++New++}" + request)
    for delimiter in ("{++", "++}", "{--", "--}", "{~~", "~>", "~~}", "{==", "==}", "{>>", "<<}", '{author="J">>'):
        check("suggest_nested_delimiters_refuse", refused(request, command="suggest", marker_id=mid, new=delimiter) == "suggestion-nested-delimiter")
    source = "{>>tighten\nthis<<}"
    multi_id = next(ow.iter_markers(source))[0]
    check("suggest_multiline_marker_refuses_explicitly", refused(source, command="suggest", marker_id=multi_id, new="new") == "suggestion-multiline-marker")
    for tracked, old, reason in (("{~~before~>after~~}", "before", "suggestion-inside-tracked-change"),
                                 ("{~~before~>after~~}", "after", "suggestion-inside-tracked-change"),
                                 ("{++insert++}", "insert", "suggestion-inside-tracked-change"),
                                 ("{--delete--}", "delete", "suggestion-inside-tracked-change"),
                                 ("{==highlight==}", "highlight", "suggestion-inside-tracked-change"),
                                 ('{author="Claude">>answer<<}', "answer", "suggestion-overlaps-comment")):
        source = tracked + " " + request
        check("suggest_inside_tracked_change_refuses", refused(source, command="suggest", marker_id=mid, old=old, new="new") == reason)
        check("suggest_line_other_markup_refuses", refused(source, command="suggest", marker_id=mid, scope="line", new="new") == reason)
    source = "<!-- CLAUDE(x): answer --> " + request
    check("suggest_line_other_annotation_refuses", refused(source, command="suggest", marker_id=mid, scope="line", new="new") == "suggestion-overlaps-comment")
    source = "{++" + request + "++}"
    check("suggest_insertion_inside_tracked_change_refuses", refused(source, command="suggest", marker_id=mid, new="new") == "suggestion-inside-tracked-change")

    path.write_text("old " + request)
    result = cli(path, "suggest", "--id", mid, "--old", "old", "--new", "", "--allow-outside-vault")
    check("suggest_new_empty_is_not_treated_as_missing_argument", result[0] == 0 and unstamp(path.read_text()) == "{--old--} " + request)
    entry = ow.read_journal()[0][-1]
    check("suggest_journals_substring_scope_and_never_acks", entry["scope"] == "substring" and entry["acked"] == [] and not wm.ack_path_for(path).exists())
    source = path.read_text()
    probe = ow.Probe("clean", ow.fnv1a32(source), source)
    check("resolve_after_suggestion_can_refuse", cli(path, "resolve", "--id", mid, probe=probe,
          transport=lambda code: (True, "ERR:anchor-snapshot-drifted", ""))[0] == 3)
    check("suggest_inside_tracked_change_refuses_after_failed_resolve", cli(path, "suggest", "--id", mid,
          "--old", "old", "--new", "new", "--allow-outside-vault")[0] == 3 and path.read_text() == source)
    for command, flags in (("edit", ["--scope", "line", "--content", "new"]), ("resolve", []),
                           ("suggest", ["--new", "new"]), ("show", [])):
        extra = [] if command == "show" else ["--allow-outside-vault"]
        check("missing_ids_and_unknown_tokens_exit_three", cli(path, command, "--id", "missing", *flags, *extra)[0] == 3)
    for flags in (("edit", "--id", mid), ("suggest", "--id", mid),
                  ("suggest", "--id", mid, "--old", "", "--new", "x"),
                  ("suggest", "--id", mid, "--old", "a\nb", "--new", "x"),
                  ("suggest", "--id", mid, "--new", "a\nb"),
                  ("suggest", "--id", mid, "--scope", "line", "--old", "old", "--new", "x"),
                  ("suggest", "--id", mid, "--scope", "marker", "--new", "x"),
                  ("resolve", "--id", mid, "--content", "x"),
                  ("show", "--id", mid, "--lines", "-1")):
        with patch.object(ow, "journal") as journal:
            result = cli(path, *flags)
        check("new_flags_validate_before_gates_and_journal", result[0] == 2 and not result[3].called and not journal.called)

    for command, options, flags in (
        ("edit", dict(scope="line", content="new"), ["--scope", "line", "--content", "new"]),
        ("edit", dict(scope="marker", content="new"), ["--scope", "marker", "--content", "new"]),
        ("resolve", {}, []),
        ("suggest", dict(scope="line", new="new"), ["--scope", "line", "--new", "new"]),
        ("suggest", dict(old="old", new="new"), ["--old", "old", "--new", "new"]),
    ):
        for editor in (False, True):
            source = "head\nold " + request + "\ntail"
            path.write_text(source)
            prepared = prepare(source, command=command, marker_id=mid, **options)
            probe = ow.Probe("clean", ow.fnv1a32(source), source) if editor else None
            result = cli(path, command, "--id", mid, *flags, *([] if editor else ["--allow-outside-vault"]),
                         probe=probe, transport=lambda code: (True, "OK:abc", ""))
            entry = ow.read_journal()[0][-1]
            check("all_write_commands_record_actual_old_new_spans", result[0] == 0
                  and entry["old"] == source[prepared.start:prepared.stop] and entry["new"] == prepared.insertion)
            check("new_commands_journal_scope_and_prewrite_line", entry["line"] == 2
                  and entry["scope"] == (options.get("scope") or ("substring" if command == "suggest" else None)))
    source = "old " + request
    expected = ow.apply_edit(source, prepare(source, command="suggest", marker_id=mid, old="old", new="new"))
    path.write_text(source)
    probe = ow.Probe("clean", ow.fnv1a32(source), source)
    result = cli(path, "suggest", "--id", mid, "--old", "old", "--new", "new", probe=probe,
                 transport=lambda code: (False, "", "lost") if "const p = " in code else (True, json.dumps(expected), ""))
    check("retry_of_suggestion_cannot_duplicate_it", result[0] == 0
          and sum("const p = " in call.args[0] for call in result[4].call_args_list) == 1)

    # show lists every live copy of the marker with an excerpt and a fresh token; it never reads stdin.
    import re as _re
    TOKEN = _re.compile(r"t[0-9a-f]{32}")
    four = "alpha one {>>?<<} beta two {>>?<<} gamma three {>>?<<} delta four {>>?<<} end\n"
    path.write_text(four)
    four_ids = [m for m, _, _ in ow.iter_markers(four)]
    result = cli(path, "show", "--id", four_ids[2])
    copies = [line for line in result[1].split("\n") if line.startswith("copy ")]
    excerpts = [line for line in result[1].split("\n") if line.startswith("  excerpt: ")]
    check("show_four_copies_on_one_line_distinct", result[0] == 0 and len(copies) == 4
          and len({c.split()[2] for c in copies}) == 4 and len(set(excerpts)) == 4
          and all(TOKEN.search(c) for c in copies), result[1])
    check("show_columns_are_one_based", copies[0].split()[2] == "L1:" + str(four.index("{>>") + 1))
    check("show_excerpt_is_exact_json", json.loads(excerpts[0].removeprefix("  excerpt: "))[1] == "{>>?<<}")
    tok = token_for(four, four_ids[1], path)
    result = cli(path, "show", "--target", tok)
    check("show_target_marks_the_same_target", "the token still matches" in result[1]
          and [c for c in result[1].split("\n") if " same target " in c][0].startswith("copy " + four_ids[1]))
    para = "lead words " * 8 + "beta two {>>?<<} " + "more words " * 8  # longer than the excerpt
    one_para = "Intro.\n\n" + para + "\n\nOutro.\n"
    tok_para = token_for(one_para, next(ow.iter_markers(one_para))[0], path)
    path.write_text("Intro.\n\n" + para + "\n\n" + para + "\n\nOutro.\n")  # the user pastes the paragraph again
    result = cli(path, "show", "--target", tok_para)
    check("show_pasted_copy_marks_both_indistinguishable", result[0] == 0 and "no longer matches" in result[1]
          and sum(" indistinguishable " in c for c in result[1].split("\n")) == 2, result[1])
    pair = "Intro words here.\n\nfirst paragraph of words {>>?<<} with its own tail\n\nsecond paragraph, other words {>>?<<} different tail\n"
    tok_pair = token_for(pair, next(ow.iter_markers(pair))[0], path)
    path.write_text(pair.replace("first paragraph of words {>>?<<} with its own tail\n\n", ""))
    result = cli(path, "show", "--target", tok_pair)
    check("show_sole_survivor_is_not_marked", result[0] == 0 and result[1].startswith("1 copy of")
          and "indistinguishable" not in result[1] and "same target" not in result[1], result[1])
    # A renewed (wider) token: show compares and displays with the token's own window (final review).
    para2 = "lead words " * 8 + "gamma two {>>?<<} " + "more words " * 8
    one2 = "Intro.\n\n" + para2 + "\n\nOutro.\n"
    path.write_text(one2)
    result = cli(path, "answer", "--target", token_for(one2, next(ow.iter_markers(one2))[0], path),
                 "--content", "a reply long enough to widen the window", "--allow-outside-vault")
    renewed_tok = TOKEN.findall(result[1])[-1] if "renew:" in result[1] else "t" + "0" * 32
    answered_para = path.read_text().split("\n\n")[1]
    path.write_text("Intro.\n\n" + answered_para + "\n\n" + answered_para + "\n\nOutro.\n")
    result = cli(path, "show", "--target", renewed_tok)
    excerpts2 = [json.loads(l.removeprefix("  excerpt: ")) for l in result[1].split("\n") if l.startswith("  excerpt: ")]
    check("show_renewed_token_pasted_copy_marks_both_indistinguishable", result[0] == 0
          and sum(" indistinguishable " in l for l in result[1].split("\n")) == 2
          and all("a reply long enough to widen the window" in e[2] for e in excerpts2), result[1])
    # An HTML answer goes outside the marker's scope, so its renewed window is wider than the fixed one.
    para3 = "lead words " * 8 + "delta <!-- TODO(robin): why --> " + "more words " * 8
    one3 = "Intro.\n\n" + para3 + "\n\nOutro.\n"
    path.write_text(one3)
    result = cli(path, "answer", "--target", token_for(one3, next(ow.iter_markers(one3))[0], path),
                 "--content", "a reply long enough to widen the window well past the fixed one", "--allow-outside-vault")
    wide_tok = TOKEN.findall(result[1])[-1] if "renew:" in result[1] else "t" + "0" * 32
    wide_b = ow.targets.load(path, wide_tok) if "renew:" in result[1] else None
    check("html_answer_renewal_has_a_wider_window", wide_b is not None and wide_b["right"] > 60, wide_b)
    answered3 = path.read_text().split("\n\n")[1]
    path.write_text("Intro.\n\n" + answered3 + "\n\n" + answered3 + "\n\nOutro.\n")
    result = cli(path, "show", "--target", wide_tok)
    excerpts3 = [json.loads(l.removeprefix("  excerpt: ")) for l in result[1].split("\n") if l.startswith("  excerpt: ")]
    check("show_wider_renewed_token_marks_pasted_copies_indistinguishable", result[0] == 0
          and sum(" indistinguishable " in l for l in result[1].split("\n")) == 2
          and all("well past the fixed one" in e[2] for e in excerpts3), result[1])
    # An old token after the thread grew by a long reply: the excerpt still shows the whole current thread.
    grown = "Intro words.\n\nSome words before it {>>why?<<} and words after it.\n"
    path.write_text(grown)
    old_tok = token_for(grown, next(ow.iter_markers(grown))[0], path)
    long_reply = "{>>" + "a long reply from the user " * 8 + "<<}"
    path.write_text(grown.replace("{>>why?<<}", "{>>why?<<}" + long_reply))
    result = cli(path, "show", "--target", old_tok)
    excerpt_g = [json.loads(l.removeprefix("  excerpt: ")) for l in result[1].split("\n") if l.startswith("  excerpt: ")]
    check("show_old_token_excerpt_covers_the_grown_thread", result[0] == 0 and "no longer matches" in result[1]
          and bool(excerpt_g) and long_reply in excerpt_g[0][2], result[1])
    # show --lines says when markup spanning lines withholds the line witness (final review).
    spanned_note = "Lead {++open\nmiddle words {>>?<<} and some more\nclose++} tail\n"
    path.write_text(spanned_note)
    comment_id = next(m for m, q, _ in ow.iter_markers(spanned_note) if q[0] == "CRITIC")
    result = cli(path, "show", "--id", comment_id, "--lines", "0")
    check("show_lines_flags_a_withheld_witness", result[0] == 0 and "no line witness: markup spanning lines touches it" in result[1],
          result[1])
    check("show_unknown_token_exits_three", cli(path, "show", "--target", "t" + "1" * 32)[0] == 3)
    odd = 'say "x"\tand \\n and ⟦ then {>>?<<} after\n'
    path.write_text(odd)
    result = cli(path, "show", "--id", next(ow.iter_markers(odd))[0])
    check("show_excerpt_escapes_unambiguously", 'excerpt: ["say \\"x\\"\\tand \\\\n and \\u27e6 then ", "{>>?<<}", " after\\n"]' in result[1], result[1])
    source = "first\n  " + "a" * 1800 + "\n" + request + "\nform\ffeed\nlast\n"
    path.write_text(source)
    result = cli(path, "show", "--id", mid, "--lines", "1")
    check("show_lines_prints_full_lines_marked", result[0] == 0 and ("     2|   " + "a" * 1800) in result[1]
          and ">   3| " + request in result[1] and "     4| form\ffeed" in result[1], result[1])
    result = cli(path, "show", "--id", mid, "--lines", "100")
    check("show_lines_clamps_at_file_edges", "     1| first" in result[1] and "     5| last" in result[1] and "6|" not in result[1])
    check("show_window_flag_is_gone", cli(path, "show", "--id", mid, "--window", "2")[0] == 2)
    check("show_takes_exactly_one_of_target_and_id", cli(path, "show")[0] == 2
          and cli(path, "show", "--id", mid, "--target", "t" + "1" * 32)[0] == 2)
    crowd = "".join(f"line {i:04d} {{>>?<<}} words\n" for i in range(3000))
    path.write_text(crowd)
    result = cli(path, "show", "--id", next(ow.iter_markers(crowd))[0])
    check("show_too_much_output_refuses", result[0] == 3 and result[2].startswith("show: too much output (3000 copies"), result[2][:200])
    shared_big = "Lead. {==" + "h" * 30000 + "==}" + "{>>?<<}" * 2000 + " tail.\n"
    path.write_text(shared_big)
    began = ow.time.monotonic()
    result = cli(path, "show", "--id", next(ow.iter_markers(shared_big))[0])
    check("26_show_on_2000_copies_of_a_30000_character_thread", result[0] == 3 and result[1] == ""
          and len(result[2]) < 200 and ow.time.monotonic() - began < 2, (result[2][:200], ow.time.monotonic() - began))
    wide_note = "short words {>>?<<} here\n" + "w" * 300_000 + "\n"
    path.write_text(wide_note)
    store = ow.targets.store_path(path)
    store_before = store.read_bytes() if store.exists() else None
    result = cli(path, "show", "--id", next(ow.iter_markers(wide_note))[0], "--lines", "1")
    check("show_lines_context_counts_in_the_cap", result[0] == 3 and result[1] == ""
          and result[2].startswith("show: too much output (1 copy") and len(result[2]) < 200
          and (store.read_bytes() if store.exists() else None) == store_before, result[2][:200])
    with patch.object(ow.sys, "stdin") as stdin, patch.object(ow, "wait_gates") as gates, \
         patch.object(ow, "journal") as journal, patch.object(sys, "argv", ["obs_write", "show", "--file", str(path), "--id", mid]), \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            ow.main()
        except SystemExit:
            pass
    check("show_never_reads_stdin_or_runs_gates", not stdin.read.called and not gates.called and not journal.called)
    ow.targets.store_path(path).write_text("{")
    path.write_text(four)
    check("show_store_error_exits_four", cli(path, "show", "--id", four_ids[0])[0] == 4)
    ow.targets.store_path(path).unlink()
    # An open note: show reads the live editor text, not the disk that lags until Obsidian saves
    # (show tokens right after an editor write refused the next answer).
    disk_note = "Lead words of the line before it {>>?<<} and the words after it.\n"
    live_note = disk_note.replace("Lead words", "Lead words {++just suggested++}")
    path.write_text(disk_note)
    live_id = next(ow.iter_markers(live_note))[0]
    live_probe = ow.Probe("dirty", ow.fnv1a32(live_note), live_note)
    with patch.object(ow, "leaf_state", return_value=live_probe) as probed:
        result = cli(path, "show", "--id", live_id, probe=live_probe)
    live_tok = TOKEN.search(result[1]).group(0) if TOKEN.search(result[1]) else "t" + "0" * 32
    found_live = [(q, c) for _, q, c in ow.iter_markers(live_note)]
    check("show_reads_the_live_editor_text", result[0] == 0 and probed.called and "just suggested" in result[1]
          and code_of(lambda: ow.targets.match(live_note, ow.MARKDOWN, ow.targets.load(path, live_tok), found_live)) is None,
          result[:3])
    for state in ("diverged", "error", "reading-dirty"):
        with patch.object(ow, "leaf_state", return_value=ow.Probe(state, None, None, 2 if state == "diverged" else None)):
            result = cli(path, "show", "--id", live_id, probe=live_probe)
        check(f"show_refuses_an_unsettled_editor ({state})", result[0] == 4 and "editor state" in result[2], result[:3])
    with patch.object(ow, "leaf_state", side_effect=AssertionError("no probe when sandboxed")):
        result = cli(path, "show", "--id", next(ow.iter_markers(disk_note))[0], probe=live_probe, sandbox=True)
    check("show_sandboxed_reads_disk", result[0] == 0 and "just suggested" not in result[1], result[:3])
    with patch.object(ow, "leaf_state", return_value=ow.Probe("no-leaf", None, None)):
        result = cli(path, "show", "--id", next(ow.iter_markers(disk_note))[0], probe=live_probe)
    check("show_closed_note_reads_disk", result[0] == 0 and "just suggested" not in result[1], result[:3])

    def context(raw):
        return next(iter(wm.extract_markers(path, wm.build_pattern(None), raw=raw)[1].values()))[2]

    rows = context("  " + "x" * 1798 + "\n" + request)
    check("context_preserves_1800_character_neighbor", rows[0][2] == "  " + "x" * 1798)
    check("context_preserves_indentation", rows[0][2].startswith("  ") and context("  " + request)[0][2] == "  " + request)
    rows = context("x" * 2500 + "\n" + request)
    check("context_caps_neighbor_at_2000_with_ellipsis", len(rows[0][2]) == 2000 and rows[0][2].endswith("…"))
    source = "a" * 600 + request + "b" * 600
    check("context_preserves_whole_marker_line_below_cap", context(source)[0][2] == source)
    rows = context("a" * 2000 + request + "b" * 2000)
    check("context_overlong_marker_line_keeps_marker", request in rows[0][2] and len(rows[0][2]) == 2000 and rows[0][2].startswith("…") and rows[0][2].endswith("…"))
    source = "before\n  {>>multi\n  middle\nend<<} tail\nafter\n"
    rows = context(source)
    check("context_multiline_numbers_remain_correct", rows == [(i, 2 <= i <= 4, row) for i, row in enumerate(source.split("\n")[:-1], 1)])
    huge = "{>>" + "z" * 2200 + "<<}"
    check("context_never_truncates_marker_to_fit_budget", huge in context("prefix" + huge + "suffix")[0][2])

# ID writes take a target token; the window, the full-note parse
# and, for prose edits, the line witness decide. Numbers refer to the spec's acceptance gate.
with tempfile.TemporaryDirectory(prefix="coedit-target-") as tmp, \
     patch.object(ow, "JOURNAL", Path(tmp) / "journal.jsonl"):
    import re as _re
    TOKEN = _re.compile(r"t[0-9a-f]{32}")
    path = Path(tmp) / "note.md"
    request = "{>>tighten<<}"
    mid = next(ow.iter_markers(request))[0]
    seen = "old words " + request + " tail words\n"
    path.write_text(seen)
    for command, flags in (("answer", ["--content", "x"]), ("edit", ["--scope", "line", "--content", "x"]),
                           ("suggest", ["--new", "x"]), ("resolve", [])):
        with patch.object(ow, "journal") as journal:
            result = cli(path, command, *flags, "--allow-outside-vault")
        check("2_id_write_requires_target " + command, result[0] == 2 and "requires --target" in result[2]
              and not result[3].called and not journal.called)
        with patch.object(ow, "journal") as journal:
            result = cli(path, command, "--id", mid, *flags, "--expect-line", seen.strip(), "--allow-outside-vault")
        check("2_expect_line_on_id_write_is_retired " + command, result[0] == 2 and "expect-line-retired" in result[2]
              and not result[3].called and not journal.called)
        stale = refused("older words " + request + " tail words", command=command, marker_id=mid, seen=seen,
                        scope="line" if command == "edit" else None, new="x" if command == "suggest" else None)
        check("2_stale_token_refuses " + command, stale == "target-changed", stale)
    result = cli(path, "answer", "--target", token_for(seen, mid, path), "--id", mid, "--content", "x", "--allow-outside-vault")
    check("22_id_on_an_id_write_exits_two", result[0] == 2 and "--id is retired" in result[2])
    for flags in (("insert", "--after-anchor", "old", "--target", "t" + "1" * 32, "--content", "x"),
                  ("append", "--target", "t" + "1" * 32, "--content", "x"),
                  ("tidy", "--id", mid, "--expect-line", "x", "--target", "t" + "1" * 32)):
        check("22_target_on_a_non_id_write_exits_two " + flags[0], cli(path, *flags, "--allow-outside-vault")[0] == 2)
    result = cli(path, "answer", "--target", "t" + "1" * 32, "--content", "x", "--allow-outside-vault")
    check("22_unknown_token_refuses", result[0] == 3 and "target-unknown" in result[2] and path.read_text() == seen)

    # 12: a refusal names no token and lists no copies.
    path.write_text("older words " + request + " tail words\n")
    result = cli(path, "answer", "--id", mid, "--content", "x", "--allow-outside-vault", seen=seen)
    check("12_refusal_prints_no_token_and_no_copies", result[0] == 3 and "target-changed" in result[2]
          and not TOKEN.search(result[1] + result[2]) and "copy " not in result[2], result[2])

    # 14: table padding inside the window refuses; elsewhere it does not matter; anchors compare exactly.
    row = "| " + "x" * 40 + " | old " + request + " | b |"
    padded = "| " + "x" * 40 + " |  old " + request + "   |\tb |"
    check("14_padding_inside_window_refuses", refused(padded, command="answer", marker_id=mid, seen=row) == "target-changed")
    far = "|   " + "x" * 40 + " | old " + request + " | b |"  # the first cell's padding, beyond 20 characters
    check("14_padding_outside_window_lands", refused(far, command="answer", marker_id=mid, seen=row) is None)
    check("14_anchor_expectation_is_exact", refused(row, replace_anchor="old", expect_line=padded) == "expect-line-mismatch")

    # 13: an identical comment deleted on an earlier line; the two copies on an unchanged line keep their tokens.
    note = "a {>>why<<} alpha and a long tail of words\nfirst words {>>why<<} middle words {>>why<<} end words\n"
    ids = [m for m, _, _ in ow.iter_markers(note)]
    later = note.replace("a {>>why<<} alpha", "a alpha")  # outside the copies' windows
    spans = [c.span for _, _, c in ow.iter_markers(later)]
    for k in (1, 2):
        edit = prepare(later, command="answer", marker_id=ids[k], seen=note, content="x")
        check(f"13_unchanged_line_copy_{k}_keeps_its_target", edit.start == spans[k - 1][1], edit)
    # The deleted copy's ID moves to the survivor; its token does not.
    both = "| x {>>why<<} | y {>>why<<} |"
    survivor = "| x | y {>>why<<} |"
    first = next(ow.iter_markers(both))[0]
    check("2_deleted_duplicate_id_moves_to_survivor", next(ow.iter_markers(survivor))[0] == first)
    check("2_token_refuses_the_inherited_id", refused(survivor, command="answer", marker_id=first, seen=both) == "target-changed")

    # 17, 18: renumbering never moves a token; the ack names the ID that left the set.
    three = ("alpha a {>>why<<} one with a long tail of words\nbeta line long enough b {>>why<<} two\n"
             "gamma line long enough c {>>why<<} three\n")
    ids = [m for m, _, _ in ow.iter_markers(three)]
    tokens = [token_for(three, i) for i in ids]
    after = ow.apply_edit(three, prepare(three, command="resolve", target=tokens[0]))
    spans = [c.span for _, _, c in ow.iter_markers(after)]
    for k in (1, 2):
        edit = prepare(after, command="answer", target=tokens[k], content="x")
        check(f"17_renumbered_copy_{k}_keeps_its_target", edit.start == spans[k - 1][1])
    check("18_ack_names_the_id_that_left_the_set", ow.removed_marker_ids(three, after) == {ids[2]})
    args = arguments(command="answer", target=tokens[1], content="x")
    edit = ow.prepare_edit(after, args)
    check("18_answer_label_uses_the_current_id", f"CLAUDE({ids[0]})" in edit.insertion and args.marker_id == ids[0])

    # 1, 16b: answer on a long line with an event token, then resolve with the renewed token.
    long = " ".join(f"Sentence {i} discusses topic number {i} in some detail."
                    + (" {>>?<<}" if i in (5, 20, 35, 50) else "") for i in range(56))
    qs = [m for m, _, _ in ow.iter_markers(long)]
    event = token_for(long, qs[1], path)  # the long line is over 2,000 characters: no line witness
    check("1_long_line_event_token_has_no_line_witness", ow.targets.load(path, event)["lines"] is None)
    busy = long.replace("topic number 40", "topic number forty") + " {>>new thought<<}"
    path.write_text(busy)
    result = cli(path, "answer", "--target", event, "--content", "yes", "--allow-outside-vault")
    renew = [line for line in result[1].split("\n") if line.startswith("renew: ")]
    check("1_long_line_answer_one_call", result[0] == 0 and f"CLAUDE({qs[1]}): yes" in path.read_text()
          and path.read_text().split("{>>?<<}")[2].startswith('{author="Claude">>CLAUDE('), result[:3])
    check("16b_answer_prints_a_renewal", len(renew) == 1 and renew[0].startswith(f"renew: {event} -> t"), result[1])
    renewed = renew[0].rsplit(" ", 1)[1] if renew else "t" + "0" * 32
    check("16b_renewal_of_a_witnessless_token_has_none", renew and ow.targets.load(path, renewed)["lines"] is None)
    result = cli(path, "suggest", "--target", renewed, "--old", "topic number 21", "--new", "x", "--allow-outside-vault")
    check("16b_renewed_witnessless_token_refuses_suggest_old", result[0] == 3 and "target-line-changed" in result[2])
    result = cli(path, "resolve", "--target", event, "--allow-outside-vault")
    check("1_old_token_refuses_after_the_answer", result[0] == 3 and "target-changed" in result[2])
    result = cli(path, "resolve", "--target", renewed, "--allow-outside-vault")
    check("1_renewed_token_resolves_in_one_call", result[0] == 0 and path.read_text().count("{>>?<<}") == 3
          and "CLAUDE(" not in path.read_text(), result[:3])
    check("16b_resolve_prints_no_renewal", "renew:" not in result[1])
    # Renewal at the note's end, and three successive renewals keep the original flanks.
    tail = "Lead text for the note. Final words {>>q<<}"
    path.write_text(tail)
    tok = token_for(tail, next(ow.iter_markers(tail))[0], path)
    original = ow.targets.load(path, tok)
    for round_ in range(3):
        result = cli(path, "answer", "--target", tok, "--content", f"a{round_}", "--allow-outside-vault")
        renew = [line for line in result[1].split("\n") if line.startswith("renew: ")]
        check(f"16b_renewal_at_note_end_round_{round_}", result[0] == 0 and len(renew) == 1, result[:3])
        tok = renew[0].rsplit(" ", 1)[1] if renew else tok
    b = ow.targets.load(path, tok)
    check("16b_renewals_keep_the_original_flanks", b["left"] == original["left"] and b["at_end"]
          and b["right"] > original["right"])
    # No renewal for an edit that touches the source or needs the line check.
    single = "plain words before " + request + " plain words after\n"
    sid = next(ow.iter_markers(single))[0]
    path.write_text(single)
    result = cli(path, "suggest", "--id", sid, "--scope", "line", "--new", "changed words", "--allow-outside-vault")
    check("16b_suggest_line_prints_no_renewal", result[0] == 0 and "renew:" not in result[1], result[:3])
    path.write_text(single)
    result = cli(path, "suggest", "--id", sid, "--old", "plain words before", "--new", "new", "--allow-outside-vault")
    check("16b_suggest_old_prints_no_renewal", result[0] == 0 and "renew:" not in result[1], result[:3])
    # A renewed window that is not unique gives no renewal (another copy already carries the same reply).
    base = "A" * 20 + "{>>q<<}" + " " + "B" * 20 + "\n"
    id0 = next(ow.iter_markers(base))[0]
    answered_twin = base + "A" * 20 + "{>>q<<}" + ow.build_answer_comment(id0, "same", critic=True) + " " + "B" * 20 + "\n"
    for content, renews in (("same", False), ("other", True)):
        args = arguments(command="answer", target=token_for(answered_twin, id0), content=content)
        edit = ow.prepare_edit(answered_twin, args)
        check(f"16b_renewal_needs_a_unique_mapped_window ({content})",
              (ow.renewal(answered_twin, edit, args, ow.MARKDOWN) is not None) is renews)
    # A store failure after the write: ok, exit 0, the note changed, journaled.
    path.write_text(single)
    tok = token_for(single, sid, path)
    with patch.object(ow.targets, "save", side_effect=ow.targets.TargetError("target-store-error", "disk full")):
        result = cli(path, "answer", "--target", tok, "--content", "x", "--allow-outside-vault")
    entry = json.loads((Path(tmp) / "journal.jsonl").read_text().strip().split("\n")[-1])
    check("22_store_failure_after_write_is_ok", result[0] == 0 and result[1] == "ok\nrenew: unavailable (store error)\n"
          and "CLAUDE(" in path.read_text() and entry["renewed"].startswith("store-error"), result[:3])
    # Recovery-confirmed editor writes print only ok (no renewal on a neighbourhood confirmation).
    path.write_text(three)
    probe = ow.Probe("clean", ow.fnv1a32(three), three)
    with patch.object(ow, "eval_write_with_retry", return_value=("ok-landed", "confirmed by landed-check", "")):
        result = cli(path, "answer", "--id", ow.iter_markers(three).__next__()[0], "--content", "x", probe=probe)
    check("recovery_confirmed_write_prints_only_ok", result[:3] == (0, "ok\n", ""), result[:3])
    # A re-padded editor result is success but not the predicted note: no renewal (final review).
    for status, renews in (("ok-padded", False), ("ok", True), ("ok-exact", True)):
        path.write_text(three)
        probe = ow.Probe("clean", ow.fnv1a32(three), three)
        with patch.object(ow, "eval_write_with_retry", return_value=(status, "detail", "")):
            result = cli(path, "answer", "--id", ow.iter_markers(three).__next__()[0], "--content", "x", probe=probe)
        check(f"renewal_only_after_an_exact_result ({status})", result[0] == 0 and ("renew: " in result[1]) is renews, result[:3])
    # Spanning markup that now touches the line refuses highlight and line replacements too (final review).
    hl_line = "First line.\nSome lead words {==foo==}{>>tighten<<} and the rest of it.\nLast line.\n"
    hl_id = next(ow.iter_markers(hl_line))[0]
    wrapped_hl = hl_line.replace("First line.\n", "First {++line.\n").replace("\nLast line.", "\nLast++} line.")  # outside the window
    check("spanning_insertion_now_touching_the_line_refuses_highlight",
          refused(wrapped_hl, command="suggest", marker_id=hl_id, scope="highlight", new="bar", seen=hl_line, shown=True)
          == "target-line-changed")
    check("spanning_insertion_now_touching_the_line_refuses_line_edit",
          refused(wrapped_hl, command="edit", marker_id=hl_id, scope="line", content="x", seen=hl_line, shown=True)
          == "target-line-changed")
    # The stale-line refusal explains only a failed --old search; other refusals keep their own code.
    row_note = "| a {>>why<<} | b long enough cell text here |\n"
    check("non_search_refusal_keeps_its_code_without_a_witness",
          refused(row_note, command="suggest", marker_id=next(ow.iter_markers(row_note))[0], scope="line", new="x",
                  shown=False) == "suggestion-table-row"
          and refused(row_note, command="suggest", marker_id=next(ow.iter_markers(row_note))[0], scope="line", new="x",
                      shown=True) == "suggestion-table-row")

    # 16, 20: the line witness for edits that replace prose or search the line.
    line = "A needle far before. " + "W" * 60 + " the target {>>?<<} after it, " + "Z" * 40 + " after it."
    lid = next(ow.iter_markers(line))[0]
    check("20_suggest_old_lands_on_an_unchanged_line", refused(line, command="suggest", marker_id=lid, old="needle", new="pin") is None)
    moved = line.replace("A needle far before.", "A far before.").replace("Z after it.", "Z after it needle.")
    check("16_moved_needle_refuses", refused(moved, command="suggest", marker_id=lid, old="needle", new="pin", seen=line)
          == "target-line-changed")
    check("16_excerpt_token_refuses_suggest_old", refused(line, command="suggest", marker_id=lid, old="needle", new="pin",
                                                          shown=False) == "target-line-changed")
    gone = line.replace("A needle far before.", "A far before.")
    check("16_deleted_needle_is_target_line_changed", refused(gone, command="suggest", marker_id=lid, old="needle", new="pin",
                                                              seen=line) == "target-line-changed")
    check("20_edit_line_needs_an_unchanged_line", refused(moved, command="edit", marker_id=lid, scope="line", content="x",
                                                          seen=line) == "target-line-changed")
    check("20_suggest_line_needs_an_unchanged_line", refused(moved, command="suggest", marker_id=lid, scope="line", new="x",
                                                             seen=line) == "target-line-changed")
    check("20_answer_needs_no_line_witness", refused(moved, command="answer", marker_id=lid, content="x", seen=line,
                                                     shown=False) is None)
    hl = "Lead. {==" + "long highlighted words " * 100 + "==}{>>shorter?<<} tail"
    hid = next(ow.iter_markers(hl))[0]
    check("20_highlight_over_the_event_cut_refuses_with_the_event_token",
          refused(hl, command="suggest", marker_id=hid, scope="highlight", new="x") == "target-line-changed"
          and refused(hl, command="suggest", marker_id=hid, scope="highlight", new="x", shown=False) == "target-line-changed")
    check("20_highlight_replacement_lands_with_a_show_lines_token",
          refused(hl, command="suggest", marker_id=hid, scope="highlight", new="x", shown=True) is None)
    # The recovery path itself: refusal, show --target --lines 0, retry with the token it lists.
    path.write_text(hl)
    event_hl = token_for(hl, hid, path)
    result = cli(path, "suggest", "--target", event_hl, "--scope", "highlight", "--new", "x", "--allow-outside-vault")
    refused_first = result[0] == 3 and "target-line-changed" in result[2]
    result = cli(path, "show", "--target", event_hl, "--lines", "0")
    listed = [line for line in result[1].split("\n") if " same target " in line]
    fresh = TOKEN.search(listed[0]).group(0) if listed else "t" + "0" * 32
    result = cli(path, "suggest", "--target", fresh, "--scope", "highlight", "--new", "x", "--allow-outside-vault")
    check("20_refusal_then_show_lines_then_retry_lands", refused_first and len(listed) == 1 and result[0] == 0
          and "~>x~~}{>>shorter?<<}" in path.read_text(), result[:3])
    # Eligibility switch: the needle near the target was inside an HTML comment when shown.
    switch = "A needle far before. " + "<!-- TODO(robin): " + "p" * 60 + " needle --> {>>?<<} tail words\n"
    sw = [m for m, _, _ in ow.iter_markers(switch)][-1]
    flipped = switch.replace("A needle far before. ", "A far before. ").replace("<!-- TODO(robin): ", "TODO(robin): ")
    check("16_eligibility_switch_refuses", refused(flipped, command="suggest", marker_id=sw, old="needle", new="pin",
                                                   seen=switch) == "target-line-changed")
    # Cross-line switch: spanning markup touches the line now; at minting it made the witness null.
    cross = "<!--\nneedle --> " + " " * 80 + "{>>?<<}" + " " * 80 + "{++ needle\nfiller line\n"
    cid = next(ow.iter_markers(cross))[0]
    crossed = cross.replace("<!--\n", "\n").replace("filler line", "++} filler line")
    check("16_cross_line_switch_refuses", refused(crossed, command="suggest", marker_id=cid, old="needle", new="pin",
                                                  seen=cross) == "target-line-changed")
    zero = "<!--\nneedle --> " + " " * 80 + "{>>?<<}" + " " * 80 + " tail\n"
    zid = next(ow.iter_markers(zero))[0]
    check("16_zero_to_one_eligible_refuses", refused(zero.replace("<!--\n", "\n"), command="suggest", marker_id=zid,
                                                     old="needle", new="pin", seen=zero) == "target-line-changed")

    # 19: a reply appended to the target's thread refuses, also at the note's end.
    th = "Words before it " + request + " words after it"
    tid = next(ow.iter_markers(th))[0]
    check("19_reply_appended_refuses", refused(th.replace(request, request + "{>>also<<}"), command="answer", marker_id=tid,
                                               seen=th) == "target-changed")
    end = "Words before it " + request
    check("19_reply_at_note_end_refuses", refused(end + "{>>also<<}", command="answer", marker_id=tid, seen=end) == "target-changed")

    # 21: Typst and LaTeX targets. The answer goes on its own line after the marker's line; text after
    # the sign-off reaching past the window puts that insertion beyond it, so it needs the line.
    tail_words = " and then " + "more words " * 5
    for name, text in (("typ", "= T\nSome long text here first // NOTE(j): check this ;;" + tail_words + "\n"),
                       ("tex", "\\section{T}\nSome long text here first % NOTE(j): check this ;;" + tail_words + "\n")):
        note_path = Path(tmp) / f"note.{name}"
        profile = ow.get_profile(note_path)
        nid = next(ow.iter_markers(text, profile, signoff=";;"))[0]
        args = arguments(command="answer", file=note_path, content="ok", target=token_for(text, nid, note_path))
        check(f"21_{name}_answer_lands", ow.apply_edit(text, ow.prepare_edit(text, args)).count("CLAUDE(") == 1)
        args = arguments(command="answer", file=note_path, content="ok", target=token_for(text, nid, note_path, shown=False))
        try:
            ow.prepare_edit(text, args)
            outcome = None
        except ValueError as e:
            outcome = str(e)
        check(f"21_{name}_answer_needs_no_line_witness", outcome is None, outcome)  # the comment runs to the line end
        args = arguments(command="edit", scope="line", file=note_path, content="new", target=token_for(text, nid, note_path, shown=False))
        try:
            ow.prepare_edit(text, args)
            outcome = None
        except ValueError as e:
            outcome = str(e)
        check(f"21_{name}_line_edit_without_line_witness_refuses", outcome == "target-line-changed", outcome)

    # Pre-existing bugs fixed on this branch: a leading BOM shifted the literal-region check by one
    # (answer refused answer-inside-literal), and the disk writer turned CRLF notes into LF.
    for name, data in (("bom.md", "﻿First line words {>>q1?<<} tail here\nSecond line {>>q2?<<} more\n"),
                       ("bom.typ", "﻿First line words // NOTE(j): q1 ;;\nSecond line // NOTE(j): q2 ;;\n")):
        bom_path = Path(tmp) / name
        bom_path.write_bytes(data.encode("utf-8"))
        prof = ow.get_profile(bom_path)
        for k in (0, 1):
            raw_now = bom_path.read_text(encoding="utf-8")
            mid_k = [m for m, _, _ in ow.iter_markers(raw_now, prof, signoff=";;" if prof.default_signoff else None)][k]
            result = cli(bom_path, "answer", "--target", token_for(raw_now, mid_k, bom_path), "--content", f"a{k}", "--allow-outside-vault")
            check(f"bom_note_answer_lands ({name}, marker {k})", result[0] == 0 and f"a{k}" in bom_path.read_text(encoding="utf-8")
                  and bom_path.read_bytes().startswith(b"\xef\xbb\xbf"), result[:3])
    check("bom_table_row_offsets", ow.table_rows("﻿| a {>>q<<} | b |\nnext\n", ow.Edit(5, 5, "x", "replace")) == (0, 18))
    crlf_path = Path(tmp) / "crlf.md"
    crlf_path.write_bytes(b"First line.\r\nSome words before it {>>q?<<} and after it\r\nLast line.\r\n")
    raw_now = crlf_path.read_text(encoding="utf-8")
    result = cli(crlf_path, "answer", "--target", token_for(raw_now, next(ow.iter_markers(raw_now))[0], crlf_path),
                 "--content", "kept", "--allow-outside-vault")
    data = crlf_path.read_bytes()
    check("crlf_note_keeps_crlf", result[0] == 0 and b"kept" in data and data.count(b"\r\n") == data.count(b"\n") == 3, (result[:3], data))
    mixed = b"First line.\r\nSome words before it {>>q?<<} and after it\nLast line.\r\n"
    crlf_path.write_bytes(mixed)
    raw_now = crlf_path.read_text(encoding="utf-8")
    result = cli(crlf_path, "answer", "--target", token_for(raw_now, next(ow.iter_markers(raw_now))[0], crlf_path),
                 "--content", "x", "--allow-outside-vault")
    check("mixed_line_endings_refuse_unchanged", result[0] == 3 and "mixed-line-endings" in result[2]
          and crlf_path.read_bytes() == mixed, result[:3])
    # Coverage from the commit review: exact placement, a literal region in a BOM note, an embedded CR.
    bom_md = Path(tmp) / "bom.md"
    after_bom = bom_md.read_bytes().decode("utf-8")
    ids_bom = [m for m, _, _ in ow.iter_markers(after_bom)]
    check("bom_note_answers_placed_exactly", after_bom ==
          f'﻿First line words {{>>q1?<<}}{{author="Claude">>CLAUDE({ids_bom[0]}): a0<<}} tail here\n'
          f'Second line {{>>q2?<<}}{{author="Claude">>CLAUDE({ids_bom[1]}): a1<<}} more\n', repr(after_bom))
    fenced = Path(tmp) / "bom-fence.md"
    fenced_text = "﻿```\ncode {>>inside?<<} here, long enough\n```\nAfter the fence.\n"
    fenced.write_bytes(fenced_text.encode("utf-8"))
    result = cli(fenced, "answer", "--target", token_for(fenced_text, next(ow.iter_markers(fenced_text))[0], fenced),
                 "--content", "x", "--allow-outside-vault")
    check("bom_note_marker_in_a_fence_still_refuses_literal", result[0] == 3 and "answer-inside-literal" in result[2]
          and fenced.read_bytes() == fenced_text.encode("utf-8"), result[:3])
    embedded = b"First line.\r\nSome words before it {>>q?<<} and \rafter it\r\nLast line.\r\n"
    crlf_path.write_bytes(embedded)
    raw_now = crlf_path.read_text(encoding="utf-8")
    result = cli(crlf_path, "answer", "--target", token_for(raw_now, next(ow.iter_markers(raw_now))[0], crlf_path),
                 "--content", "x", "--allow-outside-vault")
    check("crlf_with_an_embedded_cr_refuses_unchanged", result[0] == 3 and "mixed-line-endings" in result[2]
          and crlf_path.read_bytes() == embedded, result[:3])

    # Every refusal through the real writer leaves the note, acks, archive and store byte-identical:
    # mint first, apply the user's edit, snapshot, then write with --target.
    def state_of(note):
        files = (note, wm.ack_path_for(note), ow.archive_path(note), ow.targets.store_path(note))
        return [f.read_bytes() if f.exists() else None for f in files]

    def refuses_cleanly(name, note, args, expected, exit_code=3, **kwargs):
        before = state_of(note)
        result = cli(note, *args, **kwargs)
        last = json.loads((Path(tmp) / "journal.jsonl").read_text().strip().split("\n")[-1])
        check(name, result[0] == exit_code and expected in result[2] and state_of(note) == before
              and last["result"] != "ok" and "renew:" not in result[1], (result[:3], last["result"]))

    shown_note = "First line of the note, long enough.\nSome words lead to it {>>why<<} and words follow it here.\n"
    sid2 = next(ow.iter_markers(shown_note))[0]
    path.write_text(shown_note)
    tok = token_for(shown_note, sid2, path, shown=True)
    path.write_text(shown_note.replace("lead to it", "lead to It"))
    refuses_cleanly("refusal_side_effects_target_changed", path, ("resolve", "--target", tok, "--allow-outside-vault"),
                    "target-changed")
    path.write_text(shown_note.replace("and words follow it here.", "and words follow it here, now edited."))
    refuses_cleanly("refusal_side_effects_target_line_changed", path,
                    ("suggest", "--target", tok, "--old", "Some words", "--new", "x", "--allow-outside-vault"),
                    "target-line-changed")
    path.write_text(shown_note)
    store = ow.targets.store_path(path)
    store.write_text("{")
    refuses_cleanly("refusal_side_effects_store_error", path, ("resolve", "--target", tok, "--allow-outside-vault"),
                    "target-store-error", exit_code=4)
    store.unlink()
    tok = token_for(shown_note, sid2, path, shown=True)
    probe = ow.Probe("clean", ow.fnv1a32(shown_note), shown_note)
    refuses_cleanly("refusal_side_effects_snapshot_drift", path, ("resolve", "--target", tok), "snapshot-drifted",
                    probe=probe, transport=lambda code: (True, "ERR:anchor-snapshot-drifted", ""))

    gone = wm.format_removed_event("aaaa1111", "CRITIC", "why", (3, "", []), {"bbbb2222": ("CRITIC", "why"), "cccc3333": ("CRITIC", "no")})
    check("removal_with_live_twin_flags_ambiguity", gone.endswith("(same text still live as bbbb2222: which copy went is ambiguous; check pending work before dropping it)"))
    check("removal_without_twin_is_plain", "ambiguous" not in wm.format_removed_event("aaaa1111", "CRITIC", "why", None, {}))

# P3: the plugin's attribute-stamped marks count as markup everywhere.
request = "{>>tighten<<}"
pid = next(ow.iter_markers(request))[0]
for mark, inner in (('{date="2026-10-15"++new words++}', "new words"), ('{author="Robin" date="2026-10-15"--old words--}', "old words"),
                    ('{date="2026-10-15"~~old words~>new~~}', "old words"), ('{date="2026-10-15"==old words==}', "old words"),
                    ('{author="AI"=+old words+=}', "old words")):
    source = "lead " + mark + " " + request
    for kwargs, reason in ((dict(old=inner), "suggestion-inside-tracked-change"),
                           (dict(old=inner.split()[-1]), "suggestion-inside-tracked-change"),
                           (dict(scope="line"), "suggestion-inside-tracked-change")):
        check("stamped_mark_refuses " + mark[:12] + repr(kwargs), refused(source, command="suggest", marker_id=pid, new="x", **kwargs) == reason)
    check("stamped_mark_partial_overlap_refuses " + mark[:12], refused(source, command="suggest", marker_id=pid, old="lead " + mark[:8], new="x")
          == "suggestion-inside-tracked-change")
    inside = mark.replace(inner, inner + " " + request)
    check("stamped_mark_insertion_point_refuses " + mark[:12], refused(inside, command="suggest", marker_id=pid, new="x") == "suggestion-inside-tracked-change")
for opener, closer in (('{date="2026-10-15"--', "--}"), ('{date="2026-10-15"++', "++}"), ('{date="2026-10-15"==', "==}"),
                       ('{date="2026-10-15"~~', "~>x~~}"), ('{=+', "+=}")):
    source = opener + "first line\nold words " + request + "\nlast line" + closer
    for kwargs in (dict(old="old words"), dict(scope="line"), {}):
        check("multiline_mark_enclosing_the_line_refuses " + opener[-3:] + repr(kwargs),
              refused(source, command="suggest", marker_id=pid, new="x", **kwargs) == "suggestion-inside-tracked-change")
# A mark spanning lines decides --old eligibility from outside the line, so a target token has no
# line witness there and suggest --old refuses.
for source in ('{date="2026-10-15"--first\nold--} old ' + request, '{date="2026-10-15"--first\nline--} old words ' + request):
    check("multiline_mark_touching_the_line_refuses_suggest_old " + source[19:30],
          refused(source, command="suggest", marker_id=pid, old="old", new="new") == "target-line-changed")
for delimiter in ('{date="x"++', '{date="x"--', '{author="J" date="x"~~', '{date="x"==', '{=+', '{date="x"=+', "+=}"):
    check("stamped_opener_in_new_refuses " + delimiter, refused("old " + request, command="suggest", marker_id=pid, old="old", new="a " + delimiter) == "suggestion-nested-delimiter")
for kwargs, expected in ((dict(old="old", new="new"), '{author="Claude" date="2026-10-15"~~old~>new~~} ' + request),
                         (dict(old="old", new=""), '{author="Claude" date="2026-10-15"--old--} ' + request),
                         (dict(new="new"), 'old ' + request + '{author="Claude" date="2026-10-15"++new++}')):
    result = ow.apply_edit("old " + request, prepare("old " + request, command="suggest", marker_id=pid, **kwargs))
    check("suggestion_stamp_exact " + repr(kwargs), result == expected, result)
    check("stamped_suggestion_emits_no_event " + repr(kwargs), [m for m, _, _ in ow.iter_markers(result)] == [pid])
check("claude_stamp_is_author_and_local_date", real_claude_stamp() == f'author="Claude" date="{ow.datetime.now().date().isoformat()}"')

# P4: resolve consumes a CriticMarkup thread and unwraps its anchor; suggest can replace the anchor.
def ids_of(raw):
    return [m for m, _, _ in ow.iter_markers(raw)]


def op(raw, marker_id, command="resolve", **kwargs):
    return unstamp(ow.apply_edit(raw, prepare(raw, command=command, marker_id=marker_id, **kwargs)))


claude = '{author="Claude">>CLAUDE(1a2b3c4d): because<<}'
for source, pick, expected in (
        ("x {==span==}{>>why<<} y", 0, "x span y"),
        ('x {date="2026-10-15"==span==}\t{date="2026-10-15">>why<<} y', 0, "x span y"),
        ("x {==span==} {>>why<<} y", 0, "x span y"),
        ("{==alpha==} {>>done<<}beta", 0, "alpha beta"),
        ("{==alpha==}\t{>>done<<}{>>ok<<}beta", 0, "alpha\tbeta"),
        ("{==alpha==} {>>done<<}", 0, "alpha"),
        ("{==alpha==} {>>done<<}\nnext", 0, "alpha\nnext"),
        ("{==span==}\n{>>why<<}\nnext", 0, "{==span==}\nnext"),
        ("x {==span==}{>>why<<}" + claude + " y", 0, "x span y"),
        ("x {==span==}{>>why<<} {>>do it<<} y", 1, "x span y"),
        ("x {>>why<<} {>>do it<<} y", 1, "x y"),
        ("{>>keep<<} a {==span==}{>>why<<} b\n{>>also keep<<}", 1, "{>>keep<<} a span b\n{>>also keep<<}"),
        ("<!-- TODO(robin): x --> {==span==}", 0, " {==span==}")):  # HTML markers resolve alone, as before
    marker_id = ids_of(source)[pick]
    result = op(source, marker_id)
    check("resolve_thread_exact " + repr(source), result == expected, repr(result))
source = "x {==span==}{>>why<<} {>>do it<<}" + claude + " y"
check("resolve_thread_acks_every_user_comment", ow.removed_marker_ids(source, op(source, ids_of(source)[0])) == set(ids_of(source)))
source = "x {>>why<<} {>>line one\nline two<<} y"
check("thread_beyond_marker_lines_resolves_whole", op(source, ids_of(source)[0]) == "x y"
      and refused(source.replace("line two", "line 2"), command="resolve", marker_id=ids_of(source)[0], seen=source) == "target-changed")
for source, new, expected in (
        ("x {==span==}{>>why<<} y", "word", "x {~~span~>word~~}{>>why<<} y"),
        ("x {==span==}{>>why<<} y", "", "x {--span--}{>>why<<} y"),
        ('x {date="2026-10-15"==span==}\t{>>why<<} y', "word", "x {~~span~>word~~}\t{>>why<<} y"),
        ("x {==span==}{>>why<<}" + claude + " y", "word", "x {~~span~>word~~}{>>why<<}" + claude + " y"),
        ("| a {==b==}{>>why<<} | c |", "x|y", r"| a {~~b~>x\|y~~}{>>why<<} | c |")):
    result = op(source, ids_of(source)[0], command="suggest", scope="highlight", new=new)
    check("suggest_highlight_exact " + repr((source, new)), result == expected, repr(result))
    stamped = result.replace("{~~", "{" + STAMP + "~~").replace("{--", "{" + STAMP + "--")  # Claude's mark again
    check("suggest_highlight_keeps_comment_ids " + repr(new), ids_of(stamped) == ids_of(source))
wide = "x {==sp\nan==}{>>why<<} y"
check("multiline_highlight_suggest", op(wide, ids_of(wide)[0], command="suggest", scope="highlight", new="w") == "x {~~sp\nan~>w~~}{>>why<<} y"
      and refused(wide.replace("sp\n", "sP\n"), command="suggest", marker_id=ids_of(wide)[0], scope="highlight", new="w", seen=wide)
      == "target-changed")
reply = "x {==span==}{>>why<<} {>>shorter?<<} y"
check("suggest_highlight_from_a_reply_uses_the_root_anchor", op(reply, ids_of(reply)[1], command="suggest", scope="highlight", new="s")
      == "x {~~span~>s~~}{>>why<<} {>>shorter?<<} y")
for source, new, reason in (("x span {>>why<<}", "w", "no-highlight-anchor"),
                            ("{==span==}\n{>>why<<}", "w", "no-highlight-anchor"),
                            ("{==span==} x {>>why<<}", "w", "no-highlight-anchor"),
                            ("x {==span==}{>>why<<}", "span", "suggestion-empty"),
                            ("x {==span==}{>>why<<}", "a {++", "suggestion-nested-delimiter"),
                            ("| {==a | b==}{>>why<<} |", "w", "suggestion-crosses-cell"),
                            ("| \\{==old==}{>>why<<} |", "|", "suggestion-table-escape")):
    check("suggest_highlight_refuses " + repr((source, reason)), refused(source, command="suggest", marker_id=ids_of(source)[0], scope="highlight", new=new) == reason)
with tempfile.TemporaryDirectory(prefix="coedit-highlight-") as tmp:
    path = Path(tmp) / "note.md"
    path.write_text("x {==span==}{>>why<<} y")
    for flags in (("edit", "--scope", "highlight", "--content", "x"), ("suggest", "--scope", "highlight", "--old", "span", "--new", "x")):
        with patch.object(ow, "journal") as journal:
            result = cli(path, *flags[:1], "--id", ids_of(path.read_text())[0], *flags[1:], "--allow-outside-vault")
        check("highlight_scope_validated_per_command " + flags[0], result[0] == 2 and not result[3].called and not journal.called)

# Archive on resolve: a readable copy of what resolve removed, beside the note.
check("archive_path_keeps_the_full_name", ow.archive_path(Path("/v/note.md")) == Path("/v/note.md.coedit-archive.md")
      and ow.archive_path(Path("/v/note.tex")) != ow.archive_path(Path("/v/note.md")))
source = ('top\n| Anna {date="2026-10-15"==why her==}{author="Robin" date="2026-10-15">>why  her?<<}'
          '{author="Claude">>CLAUDE(1a2b3c4d): she runs Q3<<} {>>ok, `x`<<} | Q3 |\nend\n')
marker_ = ow.locate_marker(source, ids_of(source)[0])
edit = prepare(source, command="resolve", marker_id=ids_of(source)[0], expect_line=source.split("\n")[1])
with patch.object(ow, "datetime") as clock:
    clock.now.return_value.strftime.return_value = "2026-10-16 09:30"
    written = ow.archive_block(source, edit, marker_, Path("/v/intro.md"))
check("archive_block_exact", written == "\n".join([
    "## 2026-10-16 09:30 · intro\\.md · L2", "",
    "- Highlighted: `why her`",
    "- Robin (2026\\-10\\-15): `why her?`",
    "- Claude: `she runs Q3`",
    "- unattributed: `` ok, `x` ``", "",
    "```text", source.split("\n")[1], "```", ""]), written)
ticks = "x {>>why<<} ````code````"
edit = prepare(ticks, command="resolve", marker_id=ids_of(ticks)[0], expect_line=ticks)
check("archive_fence_outlasts_backtick_runs", "\n`````text\n" + ticks + "\n`````\n" in ow.archive_block(ticks, edit, ow.locate_marker(ticks, ids_of(ticks)[0]), Path("n.md")))
html = "a <!-- TODO(robin): drop this --> b"
edit = prepare(html, command="resolve", marker_id=ids_of(html)[0], expect_line=html)
check("archive_html_marker_keeps_the_raw_line", ow.archive_block(html, edit, ow.locate_marker(html, ids_of(html)[0]), Path("n.md")).endswith("\n\n```text\n" + html + "\n```\n"))
two = "a <!-- TODO(robin): first --> b <!-- TODO(robin): second -->"
blocks = [ow.archive_block(two, prepare(two, command="resolve", marker_id=m, expect_line=two), ow.locate_marker(two, m), Path("n.md")) for m in ids_of(two)]
meta = '{author="__Robin__" date="<b>">>why<<}'
edit = prepare(meta, command="resolve", marker_id=ids_of(meta)[0], expect_line=meta)
written = ow.archive_block(meta, edit, ow.locate_marker(meta, ids_of(meta)[0]), Path("/v/notes-<b>.md"))
check("archive_metadata_is_escaped", "· notes\\-\\<b\\>\\.md ·" in written and "- \\_\\_Robin\\_\\_ (\\<b\\>): `why`" in written, written)
check("archive_names_which_marker_went", "- Resolved: `<!-- TODO(robin): first -->`" in blocks[0] and "- Resolved: `<!-- TODO(robin): second -->`" in blocks[1])
for body, shown in (("see <!-- hidden -->", "`see <!-- hidden -->`"), ("![[other-note]]", "`![[other-note]]`"),
                    ("`tick` here", "`` `tick` here ``"), ("x ``y``", "``` x ``y`` ```")):
    raw_ = "a {>>" + body + "<<}"
    edit = prepare(raw_, command="resolve", marker_id=ids_of(raw_)[0], expect_line=raw_)
    check("archive_summary_is_inert " + repr(body), "- unattributed: " + shown + "\n" in ow.archive_block(raw_, edit, ow.locate_marker(raw_, ids_of(raw_)[0]), Path("n.md")))
with tempfile.TemporaryDirectory(prefix="coedit-archive-") as tmp, \
     patch.object(ow, "JOURNAL", Path(tmp) / "journal.jsonl"), patch.dict(os.environ, {"OBS_WRITE_NO_WAIT": "1"}):
    note = Path(tmp) / "note.md"
    note.write_text("x")
    first = ow.write_archive(note, "## one\n", True)
    second = ow.write_archive(note, "## two\n", True)
    text = ow.archive_path(note).read_text()
    check("archive_is_created_then_appended_by_a_guarded_writer", (first, second) == ("ok", "ok")
          and text == "# Co-edit archive: note\\.md\n\nThreads resolved by the co-edit writer, oldest first.\n## one\n## two\n", repr(text))
    check("archive_append_journals_beside_its_parent", [e["cmd"] for e in ow.read_journal()[0]] == ["append", "append"])
    with patch.dict(os.environ, {"PYTHONIOENCODING": "latin-1"}):
        check("archive_child_reads_utf8_whatever_it_inherits", ow.write_archive(note, "## café 😀\n", True) == "ok"
              and ow.archive_path(note).read_text(encoding="utf-8").endswith("## café 😀\n"))
    with patch.object(ow.subprocess, "run", return_value=ow.subprocess.CompletedProcess([], 3, "", "obs-write: gate-timeout")):
        check("archive_failure_is_reported_not_raised", ow.write_archive(note, "## three\n", True).startswith("failed: exit 3"))
    with patch.object(ow.subprocess, "run", side_effect=UnicodeEncodeError("ascii", "😀", 0, 1, "locale")) as run:
        check("archive_encoding_failure_is_contained", ow.write_archive(note, "## 😀\n", True).startswith("failed:"))
    with patch.object(ow.subprocess, "run", return_value=ow.subprocess.CompletedProcess([], 0, "ok", "")) as run:
        ow.write_archive(note, "## four\n", True)
    check("archive_subprocess_io_is_utf8", run.call_args.kwargs["encoding"] == "utf-8")
    path = Path(tmp) / "resolve.md"
    path.write_text("x {==span==}{>>why<<} y\n")
    archive = MagicMock(return_value="failed: exit 3: gate-timeout")
    result = cli(path, "resolve", "--id", ids_of(path.read_text())[0], "--allow-outside-vault", archive=archive)
    entry = ow.read_journal()[0][-1]
    check("archive_failure_keeps_resolve_ok", result[0] == 0 and result[1].startswith("ok") and "WARNING: resolved, but the archive copy failed" in result[2]
          and path.read_text() == "x span y\n" and entry["archive"].startswith("failed") and "{==span==}{>>why<<}" in entry["archive_block"])
    check("archive_receives_the_block", archive.call_args.args[:2] == (path.resolve(), entry["archive_block"]))
    path.write_text("x {>>why<<} y\n")
    probe = ow.Probe("clean", ow.fnv1a32(path.read_text()), path.read_text())
    for transport, label in ((lambda code: (True, "APPLIED:boom", ""), "eval-applied"), (lambda code: (True, "ERR:cursor-in-target", ""), "refusal")):
        archive = MagicMock(return_value="ok")
        cli(path, "resolve", "--id", ids_of(path.read_text())[0], probe=probe, transport=transport, archive=archive)
        check("no_archive_after_" + label, not archive.called)
    archive = MagicMock(return_value="ok")
    cli(path, "answer", "--id", ids_of(path.read_text())[0], "--content", "a", "--allow-outside-vault", archive=archive)
    check("only_resolve_archives", not archive.called)
    path.write_text("x {>>why<<} y\n")
    archive = MagicMock(return_value="ok")
    cli(path, "resolve", "--id", ids_of(path.read_text())[0], probe=ow.Probe("clean", ow.fnv1a32(path.read_text()), path.read_text()),
        transport=lambda code: (True, "OK:abc", ""), archive=archive)
    check("editor_resolve_archives", archive.called and ow.read_journal()[0][-1]["archive"] == "ok")

# P2: nothing answer or suggest writes may cross a table cell.
def settle(text, accept):
    """The plugin's accept/reject of tracked changes, comments left in place."""
    text = ow.re.sub(r"\{~~(.*?)~>(.*?)~~\}", lambda m: m[2] if accept else m[1], text)
    text = ow.re.sub(r"\{\+\+(.*?)\+\+\}", lambda m: m[1] if accept else "", text)
    return ow.re.sub(r"\{--(.*?)--\}", lambda m: "" if accept else m[1], text)


def cells(row):
    return [row[a:b] for a, b in ow.cell_spans(row)]


row = "| Anna | old words {>>why<<} | Q3 |"
rid = next(ow.iter_markers(row))[0]


def suggested(raw, **kwargs):
    return unstamp(ow.apply_edit(raw, prepare(raw, command="suggest", marker_id=rid, expect_line=raw, **kwargs)))


check("table_suggest_line_refuses_whole_row", refused(row, command="suggest", marker_id=rid, scope="line", new="x") == "suggestion-table-row")
span_row = "| a {>>why<<} tail | Q3 |"
check("table_old_spanning_a_pipe_refuses", refused(span_row, command="suggest", marker_id=rid, old="tail | Q3", new="x") == "suggestion-crosses-cell")
for old in ("Anna", "words {>>", "| Q3"):
    check("table_suggest_outside_marker_cell_refuses " + old, refused(row, command="suggest", marker_id=rid, old=old, new="x")
          in ("suggestion-crosses-cell", "suggestion-overlaps-comment"))
check("table_old_in_other_cell_names_the_cell", refused(row, command="suggest", marker_id=rid, old="Q3", new="x") == "suggestion-crosses-cell")
dup = "| old | old {>>why<<} | x |"
check("table_old_counts_only_the_marker_cell", unstamp(ow.apply_edit(dup, prepare(dup, command="suggest", marker_id=rid, expect_line=dup, old="old", new="new")))
      == "| old | {~~old~>new~~} {>>why<<} | x |")
for old, new, expected in (("old", "new", "| Anna | {~~old~>new~~} words {>>why<<} | Q3 |"),
                           ("old", "a|b", r"| Anna | {~~old~>a\|b~~} words {>>why<<} | Q3 |"),
                           ("old", r"a\|b", r"| Anna | {~~old~>a\|b~~} words {>>why<<} | Q3 |"),
                           ("old", "[[Note|alias]]", r"| Anna | {~~old~>[[Note\|alias]]~~} words {>>why<<} | Q3 |"),
                           ("old", "a\\\\b", "| Anna | {~~old~>a\\\\b~~} words {>>why<<} | Q3 |"),
                           ("old", "", "| Anna | {--old--} words {>>why<<} | Q3 |"),
                           (None, "x|y", r"| Anna | old words {>>why<<}{++x\|y++} | Q3 |")):
    result = suggested(row, old=old, new=new)
    check("table_suggest_exact_markup " + repr(new), result == expected, result)
    for accept in (True, False):
        settled = cells(settle(result, accept))
        check("table_neighbour_cells_unchanged " + repr((new, accept)), len(settled) == 5
              and settled[:2] == cells(row)[:2] and settled[3:] == cells(row)[3:])
check("plain_prose_keeps_raw_pipes", unstamp(ow.apply_edit("old " + "{>>why<<}", prepare("old {>>why<<}", command="suggest", marker_id=rid, expect_line="old {>>why<<}", old="old", new="a|b"))) == "{~~old~>a|b~~} {>>why<<}")
escaped = r"| a\|b {>>why<<} | c |"
for old, new in (("a\\", "x"), ("|b", "x"), ("a", "x\\")):
    check("table_suggest_refuses_split_escape " + repr((old, new)), refused(escaped, command="suggest", marker_id=rid, old=old, new=new) == "suggestion-table-escape")
check("table_noop_after_escaping_is_empty", refused(escaped, command="suggest", marker_id=rid, old=r"a\|b", new="a|b") == "suggestion-empty")
split_comment = "| left {>>why | here<<} right | last |"
split_id = next(ow.iter_markers(split_comment))[0]
for kwargs in (dict(new="x"), dict(old="left", new="x")):
    check("table_comment_spanning_a_pipe_refuses " + repr(kwargs), refused(split_comment, command="suggest", marker_id=split_id, **kwargs) == "suggestion-crosses-cell")
check("table_row_detection_matches_spec", refused("\u00a0" + row, command="suggest", marker_id=rid, scope="line", new="x") == "suggestion-table-row")
for new, expected in (("a\\\\|b", "a\\\\\\|b"), ("a\\\\\\|b", "a\\\\\\|b")):
    result = suggested(row, old="old", new=new)
    check("table_new_backslash_parity_before_pipe " + repr(new), result == "| Anna | {~~old~>" + expected + "~~} words {>>why<<} | Q3 |", result)
    for accept in (True, False):
        settled = cells(settle(result, accept))
        check("table_parity_neighbours_unchanged " + repr((new, accept)), len(settled) == 5
              and settled[:2] == cells(row)[:2] and settled[3:] == cells(row)[3:])
check("table_suggest_whole_escape_is_fine", unstamp(ow.apply_edit(escaped, prepare(escaped, command="suggest", marker_id=rid, expect_line=escaped, old=r"a\|b", new="z")))
      == r"| {~~a\|b~>z~~} {>>why<<} | c |")


def answered(raw, content):
    mid_ = next(ow.iter_markers(raw))[0]
    return ow.apply_edit(raw, prepare(raw, command="answer", marker_id=mid_, expect_line=raw, content=content)), mid_


result, aid = answered(row, "two | options\nhere, see [[Note|alias]]")
check("table_critic_answer_flattened_and_escaped", result == "| Anna | old words {>>why<<}" + '{author="Claude">>CLAUDE(' + aid
      + r'): two \| options here, see [[Note\|alias]]<<} | Q3 |', result)
html_row = "| a <!-- TODO(robin): x --> | b |"
result, aid = answered(html_row, "one|two\n\nthree")
check("table_html_answer_flattened_and_escaped", result == "| a <!-- TODO(robin): x --><!-- CLAUDE(" + aid + r"): one\|two three --> | b |", result)
for content, expected in (("a\\\\|b", "a\\\\\\|b"), ("a\\\\\\|b", "a\\\\\\|b"), ("a\\|b", "a\\|b")):
    result, aid = answered(row, content)
    check("table_answer_backslash_parity " + repr(content), result == "| Anna | old words {>>why<<}" + '{author="Claude">>CLAUDE(' + aid + "): " + expected + "<<} | Q3 |", result)
    check("table_answer_keeps_cell_count " + repr(content), len(cells(result)) == 5)
result, aid = answered("prose {>>why<<}", "a|b")
check("prose_answer_keeps_raw_pipes", result.endswith("a|b<<}"), result)

with tempfile.TemporaryDirectory(prefix="coedit-line-writer-") as tmp, \
     patch.object(ow, "JOURNAL", Path(tmp) / "journal.jsonl"):
    for extension, carrier in ((".typ", "//"), (".tex", "%")):
        path = Path(tmp) / ("note" + extension)
        profile = ow.get_profile(path)
        request = f"{carrier} TODO(robin): x ;;"
        mid = next(wm.iter_markers(request, profile, signoff=";;"))[0]
        check("line_profile_id_requires_signoff_stripping " + extension,
              mid != next(wm.iter_markers(request, profile))[0])
        for prefix, ending in (("", "\ntail\n"), ("prose ", "\ntail\n"), ("prose ", "")):
            source = prefix + request + ending
            path.write_text(source)
            # Even inside the vault these formats must bypass Markdown leaves.
            result = cli(path, "answer", "--id", mid, "--content", "one\n two\tthree",
                         probe=ow.Probe("no-leaf", None, None))
            expected = prefix + request + f"\n{carrier} CLAUDE({mid}): one two three" + ending
            written = path.read_text()
            check("line_answer_is_own_next_line " + extension + repr(prefix + ending),
                  result[0] == 0 and result[1].startswith("ok\nrenew: ") and not result[2] and written == expected, result[:3])
            check("line_answer_uses_disk_gates " + extension,
                  result[3].call_args.args[1] is None and not result[4].called
                  and ow.read_journal()[0][-1]["surface"] == "disk")
            marker = ow.locate_marker(written, mid, profile)
            check("line_answer_is_recognized " + extension,
                  profile.answer_follows(written, marker.span[1], mid))
        source = "head\nprose " + request + " // CLAUDE(id): reply ;;\ntail\n"
        for command, flags, expected in (
            ("resolve", [], "head\nprose%\ntail\n" if profile is ow.LATEX else "head\nprose\ntail\n"),  # LaTeX keeps the line-break suppressor
            ("edit", ["--scope", "marker", "--content", "new"], "head\nprose new\ntail\n"),
            ("edit", ["--scope", "line", "--content", "new\nlines"], "head\nnew\nlines\ntail\n"),
        ):
            path.write_text(source)
            with wm.ack_entries(wm.ack_path_for(path)) as entries:
                entries.clear()
            result = cli(path, command, "--id", mid, *flags, "--allow-outside-vault")
            check("line_command_resolves_watcher_id " + extension + command + repr(flags),
                  result[0] == 0 and result[1].startswith("ok\n") and not result[2] and path.read_text() == expected)
            with wm.ack_entries(wm.ack_path_for(path)) as entries:
                check("line_command_acks_watcher_id " + extension + command, set(entries) == {mid})
        path.write_text(source)
        result = cli(path, "show", "--id", mid, "--lines", "0")
        check("line_show_uses_watcher_id " + extension, result[0] == 0 and f"copy {mid} L2:" in result[1]
              and ">   2| " + source.split("\n")[1] in result[1] and not result[3].called, result[:3])
        result = cli(path, "suggest", "--id", mid, "--new", "new", "--allow-outside-vault")
        check("line_suggest_refuses_before_gates " + extension,
              result[0] == 2 and "suggest is Markdown-only" in result[2]
              and not result[3].called and path.read_text() == source)
    for extension in (".markdown", ".unknown", ".MD"):
        path = Path(tmp) / ("note" + extension)
        source = "<!-- TODO(robin): x -->"
        path.write_text(source)
        mid = next(wm.iter_markers(source))[0]
        check("writer_uses_markdown_extension_fallback " + extension,
              cli(path, "resolve", "--id", mid, "--allow-outside-vault")[0] == 0
              and path.read_text() == "")

# Refold after an editor write (Creases folds reopen when the editor writes into them).
seen = []
with patch.object(ow, "obsidian_eval", side_effect=lambda c: (seen.append(c), (True, "=> REFOLD:dispatched", ""))[1]):
    check("refold_runs_for_creased_note", ow.refold("daily/x.md", "## Log %% fold %%\n") == "dispatched"
          and seen[-1] == ow.refold_code("daily/x.md"))
with patch.object(ow, "obsidian_eval", side_effect=AssertionError("no eval without a crease")):
    check("refold_skips_without_crease", ow.refold("a.md", "## Log\n") == "skipped-no-crease")
with patch.object(ow, "obsidian_eval", side_effect=RuntimeError("boom")):
    check("refold_never_raises", ow.refold("a.md", "## Log %% fold %%").startswith("error"))
with patch.object(ow, "obsidian_eval", return_value=(False, "=> REFOLD:dispatched", "helper noise")):
    check("refold_failed_eval_is_error", ow.refold("a.md", "%% fold %%").startswith("error"))
with patch.object(ow, "refold_code", side_effect=ValueError("bad")):
    check("refold_guard_covers_construction", ow.refold("a.md", "%% fold %%").startswith("error"))
# Execute the generated JS against a stubbed app: dispatch only for the active file.
import shutil, subprocess
node = shutil.which("node")
if node:
    for active, want in (("daily/x.md", "REFOLD:dispatched"), ("other.md", "REFOLD:not-active"), (None, "REFOLD:not-active")):
        stub = ("let calls = 0; const app = {workspace: {getActiveFile: () => (" + json.dumps({"path": active} if active else None)
                + ")}, commands: {executeCommandById: (id) => { calls++; return id === 'creases:fold'; }}};"
                + " const r = " + ow.refold_code("daily/x.md") + "; console.log(r + '|' + calls);")
        out = subprocess.run([node, "-e", stub], capture_output=True, text=True).stdout.strip()
        check(f"refold_js_active={active}", out == want + "|" + ("1" if want.endswith("dispatched") else "0"), out)
else:
    print("[skip] node not found: refold JS not executed")

# Panes: a second pane must not block writes. A reading-view
# pane's hidden editor goes stale and a deferred tab has no buffer; neither holds typing,
# so only editable panes form the snapshot and can diverge. The probe, transaction and
# recovery JS run in node against stubbed panes (real Obsidian also syncs the others).
for output in ('STATE:{"state":"diverged","fnv":null,"text":null,"panes":1}',
               'STATE:{"state":"diverged","fnv":null,"text":null,"panes":true}',
               'STATE:{"state":"diverged","fnv":"abc","text":"x","panes":2}',
               'STATE:{"state":"reading","fnv":null,"text":null,"panes":2}',
               'STATE:{"state":"clean","fnv":"abc","text":"x","panes":2}'):
    with patch.object(ow, "obsidian_eval", return_value=(True, output, "")):
        check("malformed_pane_probe_fails_closed", ow.leaf_state("note.md") == ow.Probe("error", None, None))
diverged = ow.Probe("diverged", None, None, 2)
with patch.object(ow, "obsidian_eval", return_value=(True, "=> " + 'STATE:{"state":"diverged","fnv":null,"text":null,"panes":2}', "")):
    check("diverged_probe_carries_pane_count", ow.leaf_state("note.md") == diverged)
check("diverged_timeout_names_the_panes", "open in 2 editable panes with different text" in ow.gate_timeout_detail(diverged)
      and "safe place outside the note" in ow.gate_timeout_detail(diverged))
check("reading_dirty_timeout_names_unsaved_changes", "unsaved changes" in ow.gate_timeout_detail(ow.Probe("reading-dirty", None, None)))

# Pane flags: repad (text the editor holds right after the change, like Obsidian's table
# editor re-padding a table), throws ('before': throw without applying; 'after': apply, then CodeMirror's stale
# decoration error; 'other': apply, then another error; 'garbled': apply plus extra text, then
# the decoration error), throwsOnSync (the same for a pane
# receiving the sync), deaf (never receives the sync), composing / compositionStarted (IME),
# viewportFrom (the pane is scrolled below that offset), breaks (names of repair steps that
# throw), missing (names of capabilities the pane lacks). As in Obsidian, the broadcast of
# onInternalDataChange swallows the receivers' exceptions.
PANE_STUB = """
const spec = %s;
globalThis.__coeditApplied = spec.applied || {};
const known = 'Decorations that replace line breaks may not be specified via plugins';
const count = (s, key) => { s[key] = (s[key] || 0) + 1; };
const failure = (kind) => new RangeError(kind === 'other' ? 'other failure' : known);
const step = (s, name, fn) => (s.missing || []).includes(name) ? undefined : (...args) => {
  if ((s.breaks || []).includes(name)) throw new Error(name + ' failed'); return fn(...args); };
const editor = (s) => ({getValue: () => s.text, offsetToPos: (o) => o, posToOffset: (o) => o,
  listSelections: () => s.selections || [],
  cm: {state: {}, composing: s.composing === undefined ? false : s.composing,
       compositionStarted: s.compositionStarted === undefined ? false : s.compositionStarted,
       viewport: {from: s.viewportFrom || 0, to: 1e9}, scrollSnapshot: step(s, 'scrollSnapshot', () => ({})),
       setState: step(s, 'setState', () => count(s, 'rebuilds')), dispatch: step(s, 'dispatch', () => {})},
  replaceRange: (ins, a, b) => { count(s, 'calls'); if (s.throws === 'before') throw failure();
    s.text = s.text.slice(0, a) + ins + s.text.slice(b) + (s.throws === 'garbled' ? 'extra' : ''); count(s, 'writes');
    if (s.repad !== undefined) s.text = s.repad;
    if (s.throws) throw failure(s.throws); }});
const leaves = spec.panes.map(s => s.deferred
  ? {isDeferred: true, activeTime: 0, view: {file: {path: 'note.md'}}}
  : {isDeferred: false, activeTime: s.time || 0, view: {file: {path: 'note.md'}, dirty: s.dirty || false,
     getMode: () => s.mode || 'source', editor: s.editor === false ? undefined : editor(s),
     requestSave: step(s, 'requestSave', () => count(s, 'saves')),
     editMode: {requestSaveFolds: step(s, 'requestSaveFolds', () => count(s, 'folds'))},
     onInternalDataChange: step(s, 'onInternalDataChange', () => { count(s, 'syncs');
       for (const l of leaves) if (l.view.onExternalDataChange && spec.panes[leaves.indexOf(l)] !== s)
         try { l.view.onExternalDataChange(null, s.text); } catch (e) {} }),
     // Obsidian's setData: (this.data !== e) && (this.data = e, this.setViewData(e)); view.data
     // is what the pane last received or broadcast, separate from its editor text.
     onExternalDataChange: step(s, 'onExternalDataChange', (file, data) => {
       if (s.deaf || (s.data === undefined ? s.text : s.data) === data) return;
       s.data = data; s.text = data; count(s, 'received'); if (s.throwsOnSync) throw failure(s.throwsOnSync); })}});
globalThis.document = {hasFocus: () => spec.focus};
// Track Changes review panels: {path, source (default: the first pane's text), boxes: [{card
// ('thread', 'suggestion' or null), offset, anchor, value, focused}], throws, windowFocus}; each
// panel is its own document, as in a popout window, whose window has focus unless windowFocus
// is false; `repainted` records refreshFromSource's text.
const panels = (spec.panels || []).map(pn => { const doc = {activeElement: null, hasFocus: () => pn.windowFocus !== false};
  const boxes = (pn.boxes || []).map(b => { const attrs = {'data-tc-card-offset': b.offset, 'data-tc-card-anchor': b.anchor};
    const card = b.card === null ? null : {classList: {contains: c => c === 'tc-card-' + (b.card || 'thread')},
      hasAttribute: a => attrs[a] !== undefined, getAttribute: a => attrs[a] === undefined ? null : String(attrs[a])};
    const ta = {value: b.value || '', ownerDocument: doc, closest: () => card}; if (b.focused) doc.activeElement = ta; return ta; });
  return {view: {getCurrentFile: () => ({path: pn.path || 'note.md'}),
    currentSource: pn.source === undefined ? spec.panes[0].text : pn.source,
    refreshFromSource: (file, now) => { if (pn.throws) throw new Error('panel failed'); pn.repainted = now; },
    contentEl: {querySelectorAll: sel => sel === 'textarea.tc-reply-input' ? boxes : []}}}; });
const app = {workspace: {getLeavesOfType: (t) => t === 'markdown' ? leaves : t === 'tc-review-panel' ? panels : [],
  activeLeaf: leaves[spec.active] || null}};
console.log(JSON.stringify({value: %s, panes: spec.panes, panels: spec.panels || [], applied: globalThis.__coeditApplied}));
"""


def pane_transport(spec):
    """obsidian_eval stand-in: run the code against spec's panes and keep their new state."""
    def run(code):
        out = subprocess.run([node, "-e", PANE_STUB % (json.dumps(spec), code)], capture_output=True, text=True)
        assert out.returncode == 0, out.stderr[-800:]
        result = json.loads(out.stdout)
        spec["panes"], spec["panels"], spec["applied"] = result["panes"], result["panels"], result["applied"]
        return True, "=> " + result["value"], ""
    return run


def pane_spec(*panes, active=None, focus=False, panels=()):
    return {"panes": [dict(p) for p in panes], "active": active, "focus": focus, "panels": [dict(p) for p in panels]}


def pane_probe(spec):
    with patch.object(ow, "obsidian_eval", side_effect=pane_transport(spec)):
        return ow.leaf_state("note.md")


def pane_write(spec, before, edit=None):
    """(eval_write result, text per pane, replaceRange calls per pane)."""
    edit = edit or ow.Edit(len(before), len(before), "new\n", "append")
    with patch.object(ow, "obsidian_eval", side_effect=pane_transport(spec)):
        result = ow.eval_write("note.md", before, edit)
    return result, [p["text"] for p in spec["panes"] if "text" in p], [p.get("writes", 0) for p in spec["panes"]]


if node:  # Obsidian's table editor re-pads inside the change (smoke test 16.10.2026)
    table = "| a | b |\n| - | - |\n| x | y |\n"
    edit = ow.Edit(table.index("x") + 1, table.index("x") + 1, " longer", "replace")
    expected = ow.apply_edit(table, edit)
    padded = "| a        | b   |\n| -------- | --- |\n| x longer | y   |\n"
    for repad, status in ((padded, "ok-padded"), (padded.replace("y", "z"), "applied"), (padded + "tail", "applied")):
        spec = pane_spec(dict(text=table, mode="source", time=1, repad=repad), active=0)
        result, texts, _ = pane_write(spec, table, edit)
        check("table_repad_by_editor " + status + repr(repad[-6:]), result[0] == status
              and (status != "ok-padded" or (result[1].startswith("the editor re-padded") and result[2] == ow.fnv1a32(padded))), result)
    spec = pane_spec(dict(text=table, mode="source", time=1), active=0)
    check("exact_write_still_plain_ok", pane_write(spec, table, edit)[0] == ("ok", "ok", ow.fnv1a32(expected)))
    spec = pane_spec(dict(text=table, mode="source", time=1, repad="| x |\n"), active=0)
    check("repad_that_drops_rows_is_not_padding", pane_write(spec, table, edit)[0][0] == "applied")
    # Two panes: the other one receives the target's re-padded text; a pane that misses it diverges.
    spec = pane_spec(dict(text=table, mode="source", time=2, repad=padded), dict(text=table, mode="source", time=1), active=0)
    result, texts, _ = pane_write(spec, table, edit)
    check("repad_syncs_the_padded_text_to_other_panes", result[0] == "ok-padded" and texts == [padded, padded], (result, texts))
    spec = pane_spec(dict(text=table, mode="source", time=2, repad=padded), dict(text=table, mode="source", time=1, deaf=True), active=0)
    check("repad_with_a_diverging_pane_is_applied", pane_write(spec, table, edit)[0][0] == "applied")
    for name, before_, repad in (
            ("inline_code_whitespace", "| `a  b` | c |\n| - | - |\n| x | y |\n", "| `a b`  | c   |\n| ---- | --- |\n| x longer | y |\n"),
            ("dash_only_body_row", "| a | b |\n| - | - |\n| --- | --- |\n| x | y |\n", "| a | b |\n| - | - |\n| - | - |\n| x longer | y |\n"),
            ("row_replaced_by_its_key", "| x | y |\n", '["",["x longer","y"],""]\n'),
            ("row_replaced_by_nul_key", "| x | y |\n", '\x00["",["x longer","y"],""]\n'),
            ("frontmatter_block_scalar", "---\nexample: |\n  | a |\n---\n| x | y |\n", "---\nexample: |\n  |  a  |\n---\n| x longer | y |\n"),
            ("short_fence_inside_long_one", "````\n```\n| a |\n````\n| x | y |\n", "````\n```\n|  a  |\n````\n| x longer | y |\n"),
            ("fence_line_with_info_does_not_close", "```\n```py\n| a |\n```\n| x | y |\n", "```\n```py\n|  a  |\n```\n| x longer | y |\n"),
            ("indented_code_pipe_line", "text\n\n    | a |\n\n| x | y |\n", "text\n\n    |  a  |\n\n| x longer | y |\n"),
            ("pipe_line_in_fence", "```\n| a |\n```\n| x | y |\n", "```\n|  a  |\n```\n| x longer | y |\n")):
        at = before_.rindex("x") + 1
        spec = pane_spec(dict(text=before_, mode="source", time=1, repad=repad), active=0)
        check("repad_rejects_" + name, pane_write(spec, before_, ow.Edit(at, at, " longer", "replace"))[0][0] == "applied")
    for throws, status in (("after", "ok-padded"), ("other", "applied")):  # decoration error after a re-padded write
        spec = pane_spec(dict(text=table, mode="source", time=2, repad=padded, throws=throws), dict(text=table, mode="source", time=1), active=0)
        result, texts, _ = pane_write(spec, table, edit)
        check("repad_with_target_exception_" + throws, result[0] == status and (status != "ok-padded" or (
              texts == [padded, padded] and result[2] == ow.fnv1a32(padded)
              and "1 view(s) rebuilt" in result[1] and "re-padded" in result[1])), (result, texts))
    # A cursor anywhere in the table row being written refuses; elsewhere it writes.
    at_y, at_a = table.index("y"), table.index("a")
    for text_, cursor, status in ((table, at_y, "refused"), (table, at_a, "ok"),
                                  ("x y z\n", 4, "ok")):
        at = text_.index("x") + 1
        spec = pane_spec(dict(text=text_, mode="source", time=1, selections=[dict(anchor=cursor, head=cursor)]), active=0, focus=True)
        result = pane_write(spec, text_, ow.Edit(at, at, " longer", "replace"))[0]
        check("cursor_row_guard " + repr((text_[:5], cursor, status)), result[0] == status
              and (status != "refused" or result[1] == "ERR:cursor-in-target"), result)
    for text_, cursor, status in ((table, at_y, "refused"), ("x y z\n", 2, "ok")):  # Obsidian not focused
        at = text_.index("x")
        spec = pane_spec(dict(text=text_, mode="source", time=1, selections=[dict(anchor=cursor, head=cursor)]), active=0, focus=False)
        stop = at + 1 if text_ is table else at + 5  # prose: the cursor sits strictly inside the target
        check("unfocused_cursor_guard " + repr((text_[:5], status)), pane_write(spec, text_, ow.Edit(at, stop, "w", "replace"))[0][0] == status)
    # An ID write's thread guard: a focused cursor strictly inside the thread refuses, its end writes.
    line = "a {==b==}{>>q<<} c\n"
    at = line.index("<<}") + 3
    for cursor, status in ((line.index("b"), "refused"), (at, "ok"), (0, "ok")):
        spec = pane_spec(dict(text=line, mode="source", time=1, selections=[dict(anchor=cursor, head=cursor)]), active=0, focus=True)
        with patch.object(ow, "obsidian_eval", side_effect=pane_transport(spec)):
            result = ow.eval_write("note.md", line, ow.Edit(at, at, "{>>r<<}", "after-inline"), guard=[(2, at), (at, at)])
        check("thread_cursor_guard " + repr((cursor, status)), result[0] == status, result)
    far_line = "Ask {>>q<<} then a long middle stretch and old words here.\n"
    old_at = far_line.index("old")
    for cursor, status in ((far_line.index("middle"), "ok"), (old_at + 1, "refused"), (far_line.index("q"), "refused")):
        spec = pane_spec(dict(text=far_line, mode="source", time=1, selections=[dict(anchor=cursor, head=cursor)]), active=0, focus=True)
        with patch.object(ow, "obsidian_eval", side_effect=pane_transport(spec)):
            result = ow.eval_write("note.md", far_line, ow.Edit(old_at, old_at + 3, "new", "replace"),
                                   guard=[(4, far_line.index(" then")), (old_at, old_at + 3)])
        check("separate_cursor_guards " + repr((cursor, status)), result[0] == status, result)
    mixed = "prose\n| x | y |\n"
    spec = pane_spec(dict(text=mixed, mode="source", time=1, selections=[dict(anchor=mixed.index("y"), head=mixed.index("y"))]), active=0, focus=True)
    check("cursor_row_guard_covers_mixed_prose_table_span", pane_write(spec, mixed, ow.Edit(2, mixed.index("x") + 1, "z", "replace"))[0][1] == "ERR:cursor-in-target")
    spec = pane_spec(dict(text=mixed, mode="source", time=1, selections=[dict(anchor=0, head=0)]), active=0, focus=True)
    check("cursor_in_untouched_prose_writes", pane_write(spec, mixed, ow.Edit(2, mixed.index("x") + 1, "z", "replace"))[0][0] == "ok")
    # Track Changes review panel (23.11.2026): a save rebuilds it, so a focused box loses focus
    # and a draft keyed at or after the edit's start detaches; drafts on marks that end
    # before the edit survive.
    note = "Above.\n\nA {==fox==}{>>right animal?<<} jumps.\n\nB {++new++} and C {--old--}{>>why?<<} end.\n\nBelow.\n"
    thread, thread_end = note.index("{>>"), note.index("<<}") + 3
    sugg, sugg_end = note.index("{++"), note.index("++}") + 3
    c_mark, c_comment = note.index("{--"), note.index("{>>why")
    c_end = note.index("<<}", c_comment) + 3
    below = note.index("Below")

    def panel_write(at, *boxes, panels=None):
        spec = pane_spec(dict(text=note, mode="source", time=1), active=0, focus=True,
                         panels=panels if panels is not None else [dict(boxes=list(boxes))])
        with patch.object(ow, "obsidian_eval", side_effect=pane_transport(spec)):
            result = ow.eval_write("note.md", note, ow.Edit(at, at, "z", "after-inline"))
        return result, spec

    draft = dict(card="thread", offset=thread, anchor=note.index("{=="), value="half a reply")
    for name, at, box, status in (
            ("no_box", below, None, "ok"),
            ("empty_unfocused_box", 0, dict(draft, value=""), "ok"),
            ("whitespace_draft", 0, dict(draft, value=" \n"), "ok"),
            ("focused_empty_box_below", below, dict(draft, value="", focused=True), "refused"),
            ("draft_edit_above", 0, draft, "refused"),
            ("draft_edit_at_key", thread, draft, "refused"),
            ("draft_edit_inside_root", thread + 4, draft, "refused"),
            ("draft_edit_at_root_end", thread_end, draft, "ok"),
            ("draft_edit_below", below, draft, "ok"),
            ("comment_draft_on_suggestion_edit_before", sugg - 2, dict(card="suggestion", offset=sugg, value="x"), "refused"),
            ("comment_draft_on_suggestion_edit_after", sugg_end, dict(card="suggestion", offset=sugg, value="x"), "ok"),
            ("suggestion_reply_keyed_by_its_thread", c_comment, dict(card="suggestion", offset=c_mark, anchor=c_comment, value="x"), "refused"),
            ("suggestion_reply_edit_after_thread", c_end, dict(card="suggestion", offset=c_mark, anchor=c_comment, value="x"), "ok"),
            ("unknown_card", below, dict(card=None, value="x"), "refused"),
            ("key_out_of_range", below, dict(draft, offset=len(note) + 5), "refused")):
        result, spec = panel_write(at, *([box] if box else []))
        check("reply_guard " + name, result[0] == status and (status == "ok") == (spec["panes"][0]["text"] != note)
              and (status != "refused" or result[1].startswith("ERR:reply-in-progress")), result)
    # The mark's own closer, not any closer (commit review 23.11.2026): a comment quoting `++}`
    # ends at its `<<}`; a stamped opener counts; a key on no opener is at risk.
    for name, text_, at_of, status in (
            ("quoted_closer_inside_comment", "x {>>the literal ++} here<<} y\n", lambda t: t.index("++}") + 3, "refused"),
            ("quoted_closer_past_real_end", "x {>>the literal ++} here<<} y\n", lambda t: t.index("<<}") + 3, "ok"),
            ("stamped_opener", 'x {author="Robin" date="2026-11-23">>q<<} y\n', lambda t: t.index("<<}"), "refused"),
            ("stamped_opener_past_end", 'x {author="Robin" date="2026-11-23">>q<<} y\n', lambda t: t.index("<<}") + 3, "ok"),
            ("key_on_no_opener", "x {>>q<<} y\n", lambda t: len(t) - 2, "refused")):
        key = text_.index("{") if name != "key_on_no_opener" else 0
        spec = pane_spec(dict(text=text_, mode="source", time=1), active=0, focus=True,
                         panels=[dict(boxes=[dict(card="thread", offset=key, value="half a reply")])])
        at = at_of(text_)
        with patch.object(ow, "obsidian_eval", side_effect=pane_transport(spec)):
            result = ow.eval_write("note.md", text_, ow.Edit(at, at, "z", "after-inline"))
        check("reply_guard " + name, result[0] == status, result)
    result, _ = panel_write(0, draft)
    check("reply_guard_names_the_line",result[1] == 'ERR:reply-in-progress; its thread or suggestion starts on line 3 ("right animal?")', result)
    # Several threads share a line (02.12.2026): the refusal quotes the blocking mark's first
    # six words, without the stamp.
    shared = 'x {>>one two three four five six seven<<} y {author="Robin" date="2026-12-02">>put in\nthe dates<<} z\n'
    for name, key, quote in (("long_comment_truncated", shared.index("{>>"), "one two three four five six…"),
                             ("stamped_comment_on_same_line", shared.index('{author'), "put in the dates")):
        spec = pane_spec(dict(text=shared, mode="source", time=1), active=0, focus=True,
                         panels=[dict(boxes=[dict(card="thread", offset=key, value="", focused=True)])])
        with patch.object(ow, "obsidian_eval", side_effect=pane_transport(spec)):
            result = ow.eval_write("note.md", shared, ow.Edit(len(shared), len(shared), "z", "after-inline"))
        check("reply_guard_quotes " + name, result[1] == 'ERR:reply-in-progress; its thread or suggestion starts on line 1 ("' + quote + '")', result)
    result, _ = panel_write(below, draft, panels=[dict(boxes=[draft], source="older text")])
    check("reply_guard_stale_panel_is_at_risk", result[1] == "ERR:reply-in-progress", result)
    result, _ = panel_write(0, panels=[dict(path="other.md", boxes=[dict(draft, focused=True)])])
    check("reply_guard_ignores_other_notes", result[0] == "ok", result)
    result, _ = panel_write(below, panels=[dict(boxes=[draft]), dict(boxes=[dict(draft, value="", focused=True)])])
    check("reply_guard_checks_every_panel_document", result[0] == "refused", result)
    # A box stays its document's activeElement after the user moves to another app or window
    # (02.12.2026: an empty Reply box in a popout blocked every write); only a box in a focused
    # window takes keystrokes, while a draft is at risk either way.
    result, _ = panel_write(below, panels=[dict(boxes=[dict(draft, value="", focused=True)], windowFocus=False)])
    check("reply_guard_ignores_focus_in_an_unfocused_window", result[0] == "ok", result)
    result, _ = panel_write(0, panels=[dict(boxes=[dict(draft, focused=True)], windowFocus=False)])
    check("reply_guard_keeps_a_draft_in_an_unfocused_window", result[0] == "refused", result)
    result, spec = panel_write(below, draft, panels=[dict(boxes=[draft]), dict(path="other.md")])
    check("write_repaints_the_note_panels_at_once", result[0] == "ok" and spec["panels"][0].get("repainted") == spec["panes"][0]["text"]
          and "repainted" not in spec["panels"][1], spec["panels"])
    result, _ = panel_write(below, panels=[dict(throws=True)])
    check("failed_repaint_keeps_the_write", result[0] == "ok", result)
    # A note open only in reading view goes to disk: the same check runs as its own eval first.
    for box, expected in ((draft, None), (dict(draft, focused=True), 'ERR:reply-in-progress; its thread or suggestion starts on line 3 ("right animal?")')):
        spec = pane_spec(dict(text=note, mode="preview", time=1), panels=[dict(boxes=[box])])
        with patch.object(ow, "obsidian_eval", side_effect=pane_transport(spec)):
            check("disk_reply_guard " + str(expected is None), ow.reply_guard("note.md", note, below) == expected)
    with patch.object(ow, "obsidian_eval", return_value=(False, "", "eval-unavailable: x")):
        check("disk_reply_guard_fails_open", ow.reply_guard("note.md", note, 0) is None)
    with tempfile.TemporaryDirectory(prefix="coedit-reply-") as tmp, patch.object(ow, "JOURNAL", Path(tmp) / "journal.jsonl"):
        path = Path(tmp) / "note.md"
        path.write_text("x y\n")
        busy = "ERR:reply-in-progress; its thread or suggestion starts on line 1"
        code, _, err, *_ = cli(path, "append", "--content", "new", probe=ow.Probe("reading", None, None),
                               transport=lambda code: (True, "=> " + busy, ""))
        check("reading_view_reply_refusal_end_to_end", code == 3 and path.read_text() == "x y\n"
              and busy + ": " + ow.REFUSAL_HELP["reply-in-progress"] in err, err)
        clean = ow.Probe("clean", ow.fnv1a32("x y\n"), "x y\n")
        for detail, exit_code in ((busy, 3), ("ERR:reply-in-progress; after transport recovery", 4)):
            code, _, err, *_ = cli(path, "append", "--content", "new", probe=clean,
                                   transport=lambda code, d=detail: (True, "=> " + d, ""))
            check("editor_reply_refusal_exit " + str(exit_code), code == exit_code and "reply-in-progress" in err, (code, err))
    check("pipe_without_closing_pipe_is_not_a_row",ow.table_rows("| ordinary prose\n", ow.Edit(3, 3, "z", "replace")) is None
          and ow.table_rows("| a \\|\n", ow.Edit(3, 3, "z", "replace")) is None)
    check("closing_pipe_after_even_backslashes_is_a_row", ow.table_rows("| x | y \\\\|\n", ow.Edit(3, 3, "z", "replace")) == (0, 11))
    crlf_row = "| x | y |\r\n"
    check("crlf_row_is_guarded", ow.table_rows(crlf_row, ow.Edit(3, len(crlf_row), "", "replace")) is not None)
    two = crlf_row + "| a | b |\r\n"
    check("crlf_rows_are_each_recognised", ow.table_rows(two, ow.Edit(3, len(crlf_row) + 3, "", "replace")) == (0, len(two) - 2))
    rows_then_heading = table + "## Notes\n"
    start_, stop_ = rows_then_heading.index("| x"), rows_then_heading.index("## N")
    check("row_deletion_does_not_guard_the_next_line", ow.table_rows(rows_then_heading, ow.Edit(start_, stop_, "", "replace")) == (start_, stop_ - 1))
    for name, text_ in (("fenced", "```\n| x | y |\n```\n"), ("indented", "text\n\n    | x | y |\n")):
        at = text_.index("x")
        check("pipe_line_in_code_is_not_a_table_row " + name, ow.table_rows(text_, ow.Edit(at, at, "z", "replace")) is None)
    creased_table = table + "## Log %% fold %%\n"
    spec = pane_spec(dict(text=creased_table, mode="source", time=1, viewportFrom=len(table), repad=padded + "## Log %% fold %%\n"), active=0)
    result = pane_write(spec, creased_table, edit)[0]
    check("repad_and_rebuild_both_journaled", result[0] == "ok-padded" and "1 view(s) rebuilt" in result[1] and "re-padded" in result[1], result)
    prose = "plain words\n"
    spec = pane_spec(dict(text=prose, mode="source", time=1, repad="plain  words x\n"), active=0)
    check("whitespace_change_outside_tables_is_not_padding", pane_write(spec, prose, ow.Edit(11, 11, " x", "replace"))[0][0] == "applied")

TEXT, STALE = "line\n", "older\n"
SOURCE = dict(text=TEXT, mode="source", time=2)
READING = dict(text=STALE, mode="preview", time=3)  # used more recently, but its buffer is stale
clean = ow.Probe("clean", ow.fnv1a32(TEXT), TEXT)
if node:
    with tempfile.TemporaryDirectory(prefix="coedit-panes-") as tmp, \
         patch.object(ow, "JOURNAL", Path(tmp) / "journal.jsonl"):
        path = Path(tmp) / "note.md"
        path.write_text(TEXT)

        # One loaded pane plus a deferred tab (given a file path, the worst case): writes.
        spec = pane_spec(SOURCE, dict(deferred=True))
        check("deferred_tab_is_ignored_by_the_probe", pane_probe(spec) == clean)
        result = pane_write(spec, TEXT)
        check("deferred_tab_is_ignored_by_the_write", result == (("ok", "ok", ow.fnv1a32(TEXT + "new\n")), [TEXT + "new\n"], [1, 0]), result)
        spec = pane_spec(SOURCE, dict(deferred=True))
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=pane_probe(spec), transport=pane_transport(spec))
        check("deferred_tab_end_to_end", (code, out, spec["panes"][0]["text"]) == (0, "ok\n", TEXT + "new\n"), err)

        # One editing pane plus a reading-view pane with a stale hidden buffer: writes.
        spec = pane_spec(SOURCE, READING)
        check("reading_pane_is_ignored_by_the_probe", pane_probe(spec) == clean)
        result = pane_write(spec, TEXT)
        check("reading_pane_is_never_written_through", result[0][0] == "ok" and result[1:] == ([TEXT + "new\n", STALE], [1, 0]), result)
        spec = pane_spec(SOURCE, READING, active=1, focus=True)
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=pane_probe(spec), transport=pane_transport(spec))
        check("reading_pane_end_to_end", (code, out, spec["panes"][0]["text"]) == (0, "ok\n", TEXT + "new\n"), err)
        check("dirty_reading_pane_still_holds_the_gate", pane_probe(pane_spec(SOURCE, dict(READING, dirty=True))).state == "dirty")

        # Two editing panes with identical text: write through the focused pane, else the latest.
        twin = dict(SOURCE, time=5)
        check("identical_panes_pass_the_probe", pane_probe(pane_spec(SOURCE, twin)) == clean)
        expected = (("ok", "ok", ow.fnv1a32(TEXT + "new\n")), [TEXT + "new\n"] * 2)
        result = pane_write(pane_spec(SOURCE, twin), TEXT)
        check("identical_panes_write_through_the_latest_and_sync", result == (*expected, [0, 1]), result)
        result = pane_write(pane_spec(SOURCE, twin, active=0), TEXT)
        check("identical_panes_write_through_the_active_and_sync", result == (*expected, [1, 0]), result)
        guard = pane_spec(dict(SOURCE, selections=[{"anchor": 1, "head": 2}]), twin, active=0, focus=True)
        check("cursor_guard_follows_focus_not_recency", pane_write(guard, TEXT, ow.Edit(0, 4, "LINE", "replace"))
              == (("refused", "ERR:cursor-in-target", ""), [TEXT, TEXT], [0, 0]))

        # Two editing panes with different text: refuse, naming the panes.
        spec = pane_spec(SOURCE, dict(SOURCE, text="typed\n"), READING)
        check("differing_panes_probe_diverged", pane_probe(spec) == diverged)
        check("differing_panes_refuse_the_write", pane_write(spec, TEXT) == (("refused", "ERR:anchor-buffer-diverged", ""), [TEXT, "typed\n", STALE], [0, 0, 0]))
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=clean, transport=pane_transport(spec))
        check("diverged_write_refusal_is_explicit", code == 3 and "ERR:anchor-buffer-diverged" in err
              and "safe place outside the note" in err, err)
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=diverged, reason="timeout")
        check("diverged_gate_timeout_names_the_panes", code == 2 and "gate-timeout" in err
              and "2 editable panes with different text" in err, err)

        # Reading view only, odd panes, and changes between the gate and the write.
        spec = pane_spec(READING)
        check("reading_only_probe", pane_probe(spec) == ow.Probe("reading", None, None))
        check("reading_only_refuses_the_write", pane_write(spec, STALE) == (("refused", "ERR:editor-unavailable", ""), [STALE], [0]))
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=clean, transport=pane_transport(pane_spec(READING)))
        check("switch_to_reading_view_after_the_gate_refuses", code == 4 and "ERR:editor-unavailable" in err and "reading view" in err, err)
        check("reading_only_dirty_probe", pane_probe(pane_spec(dict(READING, dirty=True))) == ow.Probe("reading-dirty", None, None))
        path.write_text(TEXT)
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=ow.Probe("reading", None, None),
                                 transport=pane_transport(pane_spec(READING)))
        row = ow.read_journal()[0][-1]
        check("reading_only_note_is_written_on_disk", (code, out, path.read_text(), row["surface"], row["result"])
              == (0, "ok\n", TEXT + "new\n", "disk", "ok"), err)
        for odd in (dict(mode="source", editor=False, text=None), dict(SOURCE, mode="canvas")):
            spec = pane_spec(SOURCE, odd)
            check("odd_pane_fails_closed", pane_probe(spec) == ow.Probe("error", None, None)
                  and pane_write(spec, TEXT)[0] == ("refused", "ERR:editor-unavailable", ""))
        spec = pane_spec(dict(SOURCE, text="typed\n"), dict(SOURCE, text="typed\n"))
        check("typing_in_agreeing_panes_after_the_gate_drifts", pane_write(spec, TEXT)[0] == ("refused", "ERR:anchor-snapshot-drifted", ""))

        # Recovery reads the editable panes only, and only when they agree.
        edit = ow.Edit(len(TEXT), len(TEXT), "new\n", "append")
        path.write_text(TEXT + "new\n")  # disk holds the result; only a NOLEAF may trust it

        def landed(*panes):
            with patch.object(ow, "obsidian_eval", side_effect=pane_transport(pane_spec(*panes))):
                return ow.landed_check("note.md", path, TEXT, edit)
        check("landed_check_skips_a_stale_reading_pane", landed(dict(READING, time=0), dict(SOURCE, text=TEXT + "new\n")) == "exact")
        check("landed_check_neighbourhood_only_is_present",
              landed(dict(SOURCE, text="typed " + TEXT + "new\n")) == "present")
        check("landed_check_absent_ignores_reading_pane", landed(READING, SOURCE) == "absent")
        check("landed_check_diverged_is_uncertain", landed(dict(SOURCE, text=TEXT + "new\n"), SOURCE) == "error")
        check("landed_check_reading_only_is_uncertain", landed(dict(READING, text=TEXT + "new\n")) == "error")
        check("landed_check_odd_pane_is_uncertain", landed(dict(SOURCE, text=TEXT + "new\n"), dict(mode="source", editor=False)) == "error")

        # Obsidian's own debounced broadcast from the written pane may fire after the writer
        # returned, by which time the user may have typed in the receiving pane. The direct sync
        # set the receiver's view.data to the written text, so that late broadcast is a no-op.
        spec = pane_spec(SOURCE, dict(SOURCE, time=1), active=0)
        result = pane_write(spec, TEXT)
        spec["panes"][1]["text"] += "typed\n"  # the user types in the receiving pane
        late = pane_transport(spec)("(() => { leaves[0].view.onInternalDataChange(); return 'broadcast'; })()")
        check("late_obsidian_broadcast_keeps_typing_in_the_receiver", result[0][0] == "ok" and late[1] == "=> broadcast"
              and spec["panes"][1]["text"] == TEXT + "new\ntyped\n", (result, spec["panes"]))

        # Lost responses, simulated: the transaction ran (its mutations are kept) but its answer
        # is replaced by a transport error. Panes the transaction synced confirm the write; a
        # pane it could not sync keeps recovery uncertain, and no second write follows.
        def lost(spec):
            run = pane_transport(spec)
            return lambda code: (run(code), (False, "", "Electron FATAL"))[1] if "const p = " in code else run(code)
        for deaf in (False, True):
            spec = pane_spec(SOURCE, dict(SOURCE, time=1, deaf=deaf), active=0)
            code, out, err, *_ = cli(path, "append", "--content", "new", probe=clean, transport=lost(spec))
            calls = sum(p.get("calls", 0) for p in spec["panes"])
            texts = [p["text"] for p in spec["panes"]]
            if deaf:
                check("lost_response_with_an_unsynced_pane_stays_unfinished", code == 4 and "eval-applied" in err
                      and calls == 1 and texts == [TEXT + "new\n", TEXT], (code, err, calls))
            else:
                check("lost_response_after_sync_is_confirmed", (code, out, calls, texts) == (0, "ok\n", 1, [TEXT + "new\n"] * 2), err)

        # CodeMirror throwing after the change entered the editor state (07.10.2026: Creases'
        # stale widgets): the known error is repaired, anything else is reported unfinished.
        def outcome(*panes, **kw):
            spec = pane_spec(*panes, **kw)
            return pane_write(spec, TEXT)[0], spec["panes"]
        result, panes = outcome(dict(SOURCE, throws="after"))
        check("known_editor_exception_is_repaired", result[0] == "ok" and result[2] == ow.fnv1a32(TEXT + "new\n")
              and result[1].startswith("stale editor decorations: 1 view(s) rebuilt after RangeError: Decorations")
              and [panes[0].get(k) for k in ("writes", "rebuilds", "saves", "folds", "syncs")] == [1, 1, 1, 1, 1], (result, panes))
        result, panes = outcome(dict(SOURCE, throws="after"), dict(SOURCE, time=1), active=0)
        check("repair_syncs_the_other_pane", result[0] == "ok" and panes[1]["text"] == TEXT + "new\n"
              and not panes[1].get("rebuilds"), (result, panes))
        result, panes = outcome(SOURCE, dict(SOURCE, time=1, throwsOnSync="after"), active=0)
        check("receiving_pane_exception_is_repaired", result[0] == "ok" and "after RangeError" in result[1]
              and panes[1].get("rebuilds") == 1 and not panes[0].get("rebuilds"), (result, panes))
        for name, panes_in in (("other_exception", (dict(SOURCE, throws="other"),)),
                               ("composing_pane", (dict(SOURCE, throws="after", composing=True),)),
                               ("other_exception_in_receiving_pane", (SOURCE, dict(SOURCE, time=1, throwsOnSync="other")))):
            result, panes = outcome(*panes_in, active=0)
            check(name + "_is_applied_not_repaired", result[0] == "applied" and result[1].startswith("APPLIED:")
                  and not any(p.get("rebuilds") for p in panes), (result, panes))
        # Without an exception: a write above a pane's viewport with a crease below it leaves
        # Creases' widgets misplaced (smoke test 08.10.2026), so that pane is rebuilt too.
        creased = dict(SOURCE, text=TEXT + "## Log %% fold %%\n")
        def above(*panes, at=0, **kw):
            spec = pane_spec(*panes, **kw)
            return pane_write(spec, panes[0]["text"], ow.Edit(at, at, "new\n", "before"))[0], spec["panes"]
        result, panes = above(dict(creased, viewportFrom=6), dict(creased, time=1), active=0)
        check("write_above_the_viewport_rebuilds_that_pane", result[0] == "ok" and result[1] == "stale editor decorations: 1 view(s) rebuilt"
              and [p.get("rebuilds") for p in panes] == [1, None], (result, panes))
        result, panes = above(creased, dict(creased, time=1, viewportFrom=6), active=0)
        check("receiving_pane_scrolled_below_is_rebuilt", result[0] == "ok" and [p.get("rebuilds") for p in panes] == [None, 1], (result, panes))
        for name, kw in (("in_view", {}), ("below_the_change_only", {"at": len(creased["text"])})):
            result, panes = above(dict(creased, viewportFrom=0 if name == "in_view" else 6), **kw)
            check("no_rebuild_for_a_write_" + name, result[:2] == ("ok", "ok") and not panes[0].get("rebuilds"), (result, panes))
        for flag, value in (("composing", True), ("compositionStarted", True), ("composing", None)):
            result, panes = above(dict(creased, viewportFrom=6), dict(creased, time=1, viewportFrom=6, **{flag: value}), active=0)
            check(f"pane_to_redraw_mid_ime_refuses_before_writing_{flag}={value}", result == ("refused", "ERR:pane-composing", "")
                  and not any(p.get("calls") or p.get("rebuilds") for p in panes), (result, panes))
        result, panes = above(dict(SOURCE, viewportFrom=6))
        check("no_rebuild_without_a_crease", result[:2] == ("ok", "ok") and not panes[0].get("rebuilds"), (result, panes))

        result, panes = outcome(dict(SOURCE, throws="after"), dict(SOURCE, time=1, throwsOnSync="after"), active=0)
        check("receivers_are_synced_before_obsidians_swallowing_broadcast", result[0] == "ok"
              and [p.get("rebuilds") for p in panes] == [1, 1] and panes[1]["text"] == TEXT + "new\n", (result, panes))
        result, panes = outcome(dict(SOURCE, throws="after", compositionStarted=True))
        check("composition_started_alone_blocks_a_rebuild", result[0] == "applied" and not panes[0].get("rebuilds"), (result, panes))

        result, panes = outcome(SOURCE, dict(SOURCE, time=1, deaf=True), active=0)
        check("unsynced_pane_after_write_is_applied", result[:2] == ("applied", "APPLIED:Error: panes differ after the write"), result)
        result, panes = outcome(dict(SOURCE, throws="before"))
        check("exception_before_the_change_is_uncertain", result[0] == "error" and "UNCERTAIN:" in result[1], result)

        spec = pane_spec(dict(SOURCE, throws="after"))
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=clean, transport=pane_transport(spec))
        row = ow.read_journal()[0][-1]
        check("repaired_write_end_to_end", (code, out, err, row["result"], row["confirmation"], row["buffer_fnv"])
              == (0, "ok\n", "", "ok", "sentinel", ow.fnv1a32(TEXT + "new\n")) and "rebuilt after RangeError" in row["detail"], (code, err, row))
        spec = pane_spec(dict(SOURCE, throws="other"))
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=clean, transport=pane_transport(spec))
        check("unfinished_write_end_to_end_never_retries", code == 4 and out == "" and "eval-applied" in err
              and "do not retry" in err and spec["panes"][0]["calls"] == 1 and ow.read_journal()[0][-1]["result"] == "eval-applied", err)
        spec = pane_spec(dict(SOURCE, throws="garbled"))
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=clean, transport=pane_transport(spec))
        check("unexpected_text_after_an_exception_is_unfinished", (code, out, spec["panes"][0]["calls"]) == (4, "", 1)
              and "eval-applied" in err and "unexpected editor text" in err, (code, err))
        spec = pane_spec(dict(SOURCE, throws="before"))
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=clean, transport=pane_transport(spec))
        check("exception_before_the_change_retries_at_most_three_times", code == 4 and out == ""
              and spec["panes"][0]["calls"] == 3 and spec["panes"][0]["text"] == TEXT, (code, err, spec))
        spec = pane_spec(dict(SOURCE, throws="after"))
        code, out, *_ = cli(path, "append", "--content", "new", probe=clean, transport=lost(spec))
        check("lost_response_after_a_repair_is_confirmed", (code, out, spec["panes"][0]["calls"]) == (0, "ok\n", 1))
        spec = pane_spec(dict(SOURCE, throws="after", composing=True))
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=clean, transport=lost(spec))
        check("lost_response_after_an_unfinished_write_stays_unfinished", (code, out, spec["panes"][0]["calls"]) == (4, "", 1)
              and "eval-applied" in err and "unfinished transaction found by landed-check" in ow.read_journal()[0][-1]["detail"], err)
        # Every repair step can fail or be missing: the outcome is unfinished, never ok, never retried.
        faults = [dict(breaks=[name]) for name in ("scrollSnapshot", "setState", "dispatch", "requestSave",
                                                    "requestSaveFolds", "onInternalDataChange")]
        faults += [dict(missing=["scrollSnapshot"]), dict(missing=["onInternalDataChange"])]
        for fault in faults:
            spec = pane_spec(dict(SOURCE, throws="after", **fault))
            code, out, err, *_ = cli(path, "append", "--content", "new", probe=clean, transport=pane_transport(spec))
            check("repair_fault_is_unfinished " + json.dumps(fault), (code, out, spec["panes"][0]["calls"]) == (4, "", 1)
                  and "eval-applied" in err, (code, err))
        for fault in (dict(breaks=["onExternalDataChange"]), dict(missing=["onExternalDataChange"])):
            spec = pane_spec(SOURCE, dict(SOURCE, time=1, **fault), active=0)
            code, out, err, *_ = cli(path, "append", "--content", "new", probe=clean, transport=pane_transport(spec))
            check("sync_fault_is_unfinished " + json.dumps(fault), (code, out, spec["panes"][0]["calls"]) == (4, "", 1)
                  and "eval-applied" in err, (code, err))

        # The gate fails fast on panes whose text keeps differing, and passes a reading-only note.
        gate, delay = gated(path, [diverged] * 20, None)
        check("persistent_divergence_fails_fast", gate == (diverged, "panes") and delay == ow.PANES_PERSIST_S)
        busy = ow.Probe("dirty", "abc", "typed")
        gate, delay = gated(path, [diverged] * 4 + [busy] + [diverged] * 20, None)
        check("interrupted_divergence_restarts_the_clock", gate == (diverged, "panes") and delay == 2.5 + ow.PANES_PERSIST_S)
        with patch.object(ow, "GATE_TIMEOUT_S", 2):
            gate, delay = gated(path, [diverged] * 20, None)
        check("short_gate_times_out_before_failing_fast", gate == (diverged, "timeout") and delay == 2)
        reading = ow.Probe("reading", None, None)
        gate, delay = gated(path, [reading] * 20, None)
        check("reading_only_passes_the_quiet_gate", gate == (reading, "quiet") and delay == 3)
        with patch.object(ow, "GATE_TIMEOUT_S", 2):
            gate, _ = gated(path, [ow.Probe("reading-dirty", None, None)] * 20, None)
        check("reading_only_unsaved_waits", gate[1] == "timeout")
        code, out, err, *_ = cli(path, "append", "--content", "new", probe=diverged, reason="panes")
        check("persistent_divergence_refusal_end_to_end", code == 3 and "ERR:anchor-buffer-diverged" in err
              and "2 editable panes, text differing for 3 s" in err and "retry once" in err
              and ow.read_journal()[0][-1]["result"] == "ERR:anchor-buffer-diverged", err)
else:
    print("[skip] node not found: pane JS not executed")

# The user's tracked changes (22.10.2026): Claude answers beside them, never edits them.
for source in ("a {++new words++} b", '| x {author="Robin" date="2026-10-22"~~old~>new~~} | y |'):
    result, tid = answered(source, "agree")
    reply = '{author="Claude">>CLAUDE(' + tid + '): agree<<}'
    mark = source[source.index("{"):source.index("}") + 1]
    check("tracked_answer_joins_the_mark " + repr(source), mark + reply in result, result)
    found = next(c for m, _, c in ow.iter_markers(result) if m == tid)
    check("tracked_answer_counts_as_answered " + repr(source), wm.marker_answered(result, found, tid, wm.MARKDOWN))
    for command, extra in (("edit", {}), ("resolve", {}), ("suggest", {"new": "z"}), ("suggest", {"new": "z", "scope": "line"})):
        check(f"tracked_{command}_refuses {extra}", refused(source, command=command, marker_id=tid, expect_line=source, **extra)
              == "tracked-change-is-users")
inner = "a {++draft {>>why?<<} text++} b"
ins_id = next(m for m, (t, _), _ in ow.iter_markers(inner) if t == "++")
why_id = next(m for m, (t, _), _ in ow.iter_markers(inner) if t == "CRITIC")
after = ow.apply_edit(inner, prepare(inner, command="answer", marker_id=why_id, expect_line=inner, content="because"))
check("answer_inside_a_mark_keeps_its_id", ins_id in [m for m, _, _ in ow.iter_markers(after)]
      and "{>>why?<<}" + '{author="Claude">>CLAUDE(' + why_id + "): because<<}" in after, after)
for inner in ("a {++draft {>>why ++} here?<<} text++} b", "a {++draft <!-- NOTE(robin): why? --> text++} b"):
    found = list(ow.iter_markers(inner))
    ins_id = next(m for m, (t, _), _ in found if t == "++")
    req_id = next(m for m, (t, _), _ in found if t != "++")
    after = ow.apply_edit(inner, prepare(inner, command="answer", marker_id=req_id, expect_line=inner, content="because"))
    check("answering a comment inside a mark keeps the mark's id " + repr(inner), ins_id in [m for m, _, _ in ow.iter_markers(after)], after)
    mark_answer = ow.apply_edit(inner, prepare(inner, command="answer", marker_id=ins_id, expect_line=inner, content="agree"))
    check("answering the mark lands after its real end " + repr(inner),
          "text++}" + '{author="Claude">>CLAUDE(' + ins_id + "): agree<<} b" in mark_answer, mark_answer)
# tidy: Claude's reply to a suggestion the user settled goes, exactly its span.
def journal_answers(*replies, file=Path("note.md")):
    """Journal entries as the writer leaves them after placing each reply."""
    ow.JOURNAL.write_text("".join(json.dumps({"cmd": "answer", "file": str(file.expanduser().resolve()), "result": "ok",
                                              "ts": "2026-10-22T12:00:00+00:00", "marker_id": rid, "new": text}) + "\n"
                                  for rid, text in replies))


with tempfile.TemporaryDirectory() as jtmp, patch.object(ow, "JOURNAL", Path(jtmp) / "journal.jsonl"):
    R = lambda rid: '{author="Claude">>CLAUDE(' + rid + '): agree<<}'
    journal_answers(("aa11", R("aa11")), ("bb22", R("bb22")))
    for before_tidy, after_tidy in (("x new" + R("aa11") + " y", "x new y"),
                                    ("x" + R("aa11") + " y", "x y"),
                                    ("x  " + R("aa11") + "y", "x  y"),  # an accepted {++ ++}: its spaces stay
                                    ("| a new" + R("aa11") + " | b |", "| a new | b |"),
                                    ("x new" + R("aa11") + "{>>my note<<} y", "x new{>>my note<<} y")):
        result = ow.apply_edit(before_tidy, prepare(before_tidy, command="tidy", marker_id="aa11", expect_line=before_tidy))
        check("tidy_removes_exactly_the_reply " + repr(before_tidy), result == after_tidy, result)
    for source, code in (("x {++new++}" + R("aa11") + " y", "no-orphaned-reply"),  # the mark is back
                         ("x {++new" + R("aa11") + " y", "no-orphaned-reply"),     # being retyped
                         ("x new" + R("bb22") + " y", "no-orphaned-reply"),
                         ("{>>see " + R("aa11") + " here<<} y", "no-orphaned-reply"),  # quoted in the user's comment
                         ("<!-- " + R("aa11") + " --> y", "no-orphaned-reply"),
                         ("{>>e.g. " + R("bb22") + " and " + R("aa11") + " end<<} y", "no-orphaned-reply"),
                         ("x new" + R("aa11") + " y R" + R("aa11"), "orphaned-reply-ambiguous")):
        check("tidy_refuses " + code + " " + repr(source), refused(source, command="tidy", marker_id="aa11", expect_line=source) == code)
    check("tidy_checks_the_line", refused("x new" + R("aa11") + " y", command="tidy", marker_id="aa11", expect_line="stale") == "expect-line-mismatch")
    two = "a" + R("aa11") + " b" + R("bb22") + " c"
    first = ow.apply_edit(two, prepare(two, command="tidy", marker_id="aa11", expect_line=two))
    second = ow.apply_edit(first, prepare(first, command="tidy", marker_id="bb22", expect_line=first))
    check("tidy_two_on_one_line_chain_via_the_receipt", second == "a b c", second)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "note.md"
        path.write_text(two)
        journal_answers(("aa11", R("aa11")), ("bb22", R("bb22")), file=path)
        code, out, err, *_ = cli(path, "tidy", "--id", "aa11", "--expect-line", two, "--allow-outside-vault")
        check("tidy_cli_prints_the_next_expect_line", code == 0 and out.splitlines()[-1] == "expect-line: " + first
              and path.read_text() == first, (code, out, err))
    with tempfile.TemporaryDirectory() as tmp:  # the real round trip: answer, the user accepts, tidy
        path = Path(tmp) / "note.md"
        path.write_text("x {++new++} y\n")
        mid = next(ow.iter_markers(path.read_text()))[0]
        code, out, err, *_ = cli(path, "answer", "--id", mid, "--content", "agree", "--allow-outside-vault")
        answered_text = path.read_text()
        path.write_text(answered_text.replace("{++new++}", "new"))
        code2, out2, err2, *_ = cli(path, "tidy", "--id", mid, "--expect-line", path.read_text().rstrip("\n"), "--allow-outside-vault")
        check("tidy_round_trip_after_a_real_answer", code == 0 and code2 == 0 and path.read_text() == "x new y\n",
              (code, err, code2, err2, path.read_text()))
    edited = "x new" + R("aa11").replace("agree", "agree, but keep my caveat") + " y"
    journal_answers(("aa11", R("aa11")))
    check("tidy_keeps_a_reply_the_user_edited", refused(edited, command="tidy", marker_id="aa11", expect_line=edited) == "reply-not-as-written")
    journal_answers()
    check("tidy_keeps_an_unjournaled_reply", refused("x new" + R("aa11") + " y", command="tidy", marker_id="aa11",
                                                    expect_line="x new" + R("aa11") + " y") == "reply-not-as-written")

# Target tokens on a busy line (formerly the scoped expectation, 31.10.2026 live run): the user keeps
# adding comments elsewhere on the line while Claude answers earlier ones; `seen` is what the event showed.
para = "Alpha {==first==}{>>q1<<} beta {==second==}{>>q2<<} gamma one. Delta two."
q1, q2 = [m for m, _, _ in ow.iter_markers(para)]
later = para.replace("Delta two.", "Delta {==two==}{>>q3<<}.")
edit = prepare(later, command="answer", marker_id=q1, content="yes", seen=para)
check("scoped_answer_lands_despite_comment_elsewhere",
      ow.apply_edit(later, edit).startswith(f'Alpha {{==first==}}{{>>q1<<}}{{author="Claude">>CLAUDE({q1}): yes<<}} beta'))
check("token_refuses_a_comment_added_within_20_characters",
      refused(later, command="answer", marker_id=q2, content="yes", seen=para) == "target-changed")  # q3 is 17 chars away
reworded = later.replace("{==first==}", "{==first words==}")
check("scoped_answer_refuses_changed_highlight",
      refused(reworded, command="answer", marker_id=q1, content="yes", seen=para) == "target-changed")
replied = later.replace("{>>q1<<}", "{>>q1<<} {>>and also<<}")
check("scoped_answer_refuses_new_reply_in_thread",
      refused(replied, command="answer", marker_id=q1, content="yes", seen=para) == "target-changed")
bare = "One claim here {>>source?<<} and more, and then some more. Next."
bid = next(ow.iter_markers(bare))[0]
check("scoped_bare_comment_keeps_its_sentence",
      refused(bare.replace("One claim", "One bold claim"), command="answer", marker_id=bid, content="x", seen=bare)
      == "target-changed"
      and refused(bare.replace("Next.", "Next {>>hm<<}."), command="answer", marker_id=bid, content="x", seen=bare) is None)
dup = "A {>>why<<} B {>>why<<} C."
check("scoped_check_is_strict_with_identical_comments",
      refused(dup + " D", command="answer", marker_id=next(ow.iter_markers(dup))[0], content="x", seen=dup)
      == "target-changed")
check("scoped_resolve_lands_despite_comment_elsewhere",
      ow.apply_edit(later, prepare(later, command="resolve", marker_id=q1, seen=para)).startswith(
          "Alpha first beta {==second==}")
      and refused(later, command="resolve", marker_id=q2, seen=para) == "target-changed")
check("suggest_old_needs_the_line_unchanged_since_shown",
      refused(later, command="suggest", marker_id=q1, old="Alpha", new="Alfa", seen=para) == "target-line-changed"
      and ow.apply_edit(later, prepare(later, command="suggest", marker_id=q1, old="Alpha", new="Alfa")).count("~~Alpha~>Alfa~~") == 1)

# Codex review findings (31.10.2026): each change below must still refuse.
twins = "A {==claim==}{>>why<<} first.\nB {==claim==}{>>why<<} second.\n"
twin = next(ow.iter_markers(twins))[0]
survivor = twins.split("\n", 1)[1]
check("scoped_check_refuses_id_handed_on_from_another_line",
      refused(survivor, command="answer", marker_id=twin, content="x", seen=twins)
      == "target-changed")
followed = "A {==claim==}{>>q<<} {>>follow-up<<} tail."
qid = next(ow.iter_markers(followed))[0]
for name, now in (("deleted_reply", "A {==claim==}{>>q<<} tail. {>>new<<}"),
                  ("removed_highlight", "A claim{>>q<<} {>>follow-up<<} tail. {>>new<<}"),
                  ("detached_reply", "A {==claim==}{>>q<<} x {>>follow-up<<} tail. {>>new<<}")):
    check("scoped_check_refuses_" + name,
          refused(now, command="resolve", marker_id=qid, seen=followed) == "target-changed")
wrapped = "{==old\nclaim==}{>>q<<} rest"
wid = next(ow.iter_markers(wrapped))[0]
check("scoped_check_refuses_multiline_thread_change",
      refused(wrapped.replace("old", "new"), command="answer", marker_id=wid, content="x",
              seen=wrapped) == "target-changed")
change = 'A {++added++} {author="Claude">>CLAUDE(ab12): fine<<} tail that runs on for a while.'
cid = next(m for m, q, c in ow.iter_markers(change) if c.type in ow.TRACKED_TYPES)
check("scoped_check_covers_tracked_change_replies",
      refused(change.replace("fine", "fine!") + " {>>new<<}", command="answer", marker_id=cid, content="x",
              seen=change) == "target-changed"
      and refused(change + " {>>new<<}", command="answer", marker_id=cid, content="x", seen=change) is None
      and ow.thread_scope(change, next(c.span for _, _, c in ow.iter_markers(change) if c.type in ow.TRACKED_TYPES))
      == (2, change.index(" tail")))
check("scoped_check_allows_prose_edit_far_away",
      refused(later.replace("Delta", "Delta!"), command="answer", marker_id=q1, content="x", seen=para) is None)
check("scoped_check_refuses_prose_edit_next_to_the_thread",
      refused("This is nowhere {>>correct?<<}. And then a long tail follows.", command="answer",
              marker_id=next(ow.iter_markers("{>>correct?<<}"))[0], content="x",
              seen="This is now here {>>correct?<<}. And then a long tail follows.") == "target-changed")
annotated = "Claim {==x==}{>>why<<}. Other {>>first<<}\nClaim {==x==}{>>why<<}. Other {>>second<<}\n"
aid = next(ow.iter_markers(annotated))[0]
check("scoped_check_refuses_id_handed_on_between_annotated_twins",
      refused(annotated.split("\n", 1)[1], command="answer", marker_id=aid, content="x",
              seen=annotated) == "target-changed")
moved = "Ask {>>q<<} {--foo--} and foo. And a long enough tail."
check("scoped_suggest_refuses_a_moved_destination",
      refused(moved, command="suggest", marker_id=next(ow.iter_markers("{>>q<<}"))[0], old="foo", new="bar",
              seen="Ask {>>q<<} foo and {--foo--}. And a long enough tail.") in ("target-changed", "target-line-changed"))

parent = "{++a long insertion that goes on and on++}{>>please check<<} tail that runs on for a while."
pid = next(m for m, q, c in ow.iter_markers(parent) if c.type not in ow.TRACKED_TYPES)
check("comment_scope_includes_its_tracked_change",
      ow.thread_scope(parent, next(c.span for m, _, c in ow.iter_markers(parent) if m == pid))[0] == 0
      and refused(parent.replace("long", "short"), command="answer", marker_id=pid, content="x", seen=parent)
      == "target-changed")
html = "<!-- NOTE(robin): q --> {>>a sufficiently long separate comment<<} tail."
hspan = next(c.span for _, _, c in ow.iter_markers(html) if html[c.span[0]] == "<")
check("html_marker_scope_stays_alone", ow.thread_scope(html, hspan) == hspan)
spaced = "{>>q<<}" + " " * 31
for content in ("x", ""):
    check("line_edit_needs_the_whole_line_despite_whitespace " + repr(content),
          refused("{>>q<<}" + " " * 30, command="edit", marker_id=next(ow.iter_markers(spaced))[0], scope="line",
                  content=content, seen=spaced) == "target-line-changed")
check("resolve_cleanup_beyond_the_window_needs_the_line",  # its whitespace cleanup reaches past the window
      refused("{>>q<<}" + " " * 30, command="resolve", marker_id=next(ow.iter_markers(spaced))[0],
              seen="{>>q<<}" + " " * 31) == "target-line-changed")
prefix = "Ask {>>q<<} " + "z" * 30
block = "b" * 30 + " foo " + "c" * 30
check("scoped_suggest_refuses_a_destination_that_was_inside_markup",
      refused(prefix + " {--foo--} near A. " + block + " tail.", command="suggest",
              marker_id=next(ow.iter_markers("{>>q<<}"))[0], old="foo", new="bar",
              seen=prefix + " foo near A. {--" + block + "--} tail.") == "target-line-changed")

claude_mark = '{author="Claude" date="2026-10-22"++mine++}'
check("claude_marks_have_no_id", not list(ow.iter_markers(claude_mark)))

# suggest --scope mark: revise or withdraw Claude's own pending mark.
OWN = '{author="Claude" date="2026-10-20"'


def on_mark(mark, comment="{>>too detailed?<<}", before="Lead words of the sentence ", after=" and the tail words go on."):
    note = before + mark + comment + after
    cid = next(m for m, q, c in ow.iter_markers(note) if q[0] == "CRITIC")
    return note, cid


def marked(note, cid, **kwargs):
    return ow.apply_edit(note, prepare(note, command="suggest", marker_id=cid, scope="mark", **kwargs))


for mark, new, expected in (
        (OWN + "~~old words~>new words~~}", "fewer words", OWN + "~~old words~>fewer words~~}"),
        (OWN + "~~old words~>new words~~}", "", OWN + "--old words--}"),
        (OWN + "++added words++}", "other words", OWN + "++other words++}"),
        (OWN + "--cut words--}", "kept words", OWN + "~~cut words~>kept words~~}")):
    note, cid = on_mark(mark)
    result = marked(note, cid, new=new)
    check("mark_revise " + repr((mark[-24:], new)), result == note.replace(mark, expected), result)
for mark, restored in ((OWN + "~~old words~>new words~~}", "old words"), (OWN + "++added words++}", ""),
                       (OWN + "--cut words--}", "cut words")):
    note, cid = on_mark(mark)
    result = marked(note, cid, withdraw=True)
    check("mark_withdraw " + repr(mark[-24:]), result == note.replace(mark, restored), result)
for mark, new in ((OWN + "~~old words~>new words~~}", "new words"), (OWN + "~~old words~>new words~~}", "old words"),
                  (OWN + "++added words++}", ""), (OWN + "--cut words--}", ""), (OWN + "--cut words--}", "cut words")):
    note, cid = on_mark(mark)
    check("mark_noop_refuses " + repr((mark[-20:], new)), refused(note, command="suggest", marker_id=cid, scope="mark", new=new)
          == "suggestion-empty")
for name, mark, code in (("users_mark", '{author="Robin"~~old~>new~~}', "tracked-change-is-users"),
                         ("unattributed_mark", "{~~old~>new~~}", "tracked-change-is-users"),
                         ("highlight", "{==some words==}", "no-claude-mark"),
                         ("ai_text", '{author="Claude"=+ai words+=}', "no-claude-mark"),
                         ("plain_text", "", "no-claude-mark")):
    note, cid = on_mark(mark)
    check("mark_refuses_" + name, refused(note, command="suggest", marker_id=cid, scope="mark", new="x") == code)
# A reply in the thread is a valid token too; the comments stay byte-identical.
note, cid = on_mark(OWN + "~~old~>new~~}", comment="{>>too detailed?<<} {>>and this?<<}")
reply = [m for m, q, c in ow.iter_markers(note) if q[0] == "CRITIC"][1]
check("mark_revise_from_a_reply", marked(note, reply, new="newer") == note.replace("~>new~~", "~>newer~~"))
# A user edit inside Claude's mark since the event refuses (the window hashes the whole thread).
seen, cid = on_mark(OWN + "~~old words~>new words~~}")
check("mark_user_edit_since_event_refuses",
      refused(seen.replace("new words", "new wordz"), command="suggest", marker_id=cid, scope="mark", new="x", seen=seen)
      == "target-changed")
# Enclosing or overlapping markup refuses; unrelated spanning markup elsewhere does not.
inner = "{++outer start " + OWN + "~~old~>new~~}{>>q?<<} outer end++} tail words here."
cid_in = next(m for m, q, c in ow.iter_markers(inner) if q[0] == "CRITIC")
check("mark_inside_a_users_mark_refuses", refused(inner, command="suggest", marker_id=cid_in, scope="mark", new="x")
      in ("suggestion-inside-tracked-change", "suggestion-overlaps-comment"))
far_span = "First {++multi\nline++} words.\n" + "Lead words of the sentence " + OWN + "~~old~>new~~}{>>q?<<} tail words go on.\n"
cid_far = next(m for m, q, c in ow.iter_markers(far_span) if q[0] == "CRITIC")
check("mark_with_unrelated_spanning_markup_lands", refused(far_span, command="suggest", marker_id=cid_far, scope="mark", new="x") is None)
# Table row: pipes in the new text are escaped; a parent in another cell than the comment refuses.
row = "| a | lead " + OWN + "~~old~>new~~}{>>q?<<} | b |"
cid_row = next(m for m, q, c in ow.iter_markers(row) if q[0] == "CRITIC")
check("mark_table_escapes_pipes", marked(row, cid_row, new="x|y") == row.replace("~>new~~", r"~>x\|y~~"))
check("mark_table_equal_after_escaping_refuses",
      refused(row.replace("~>new~~", r"~>x\|y~~"), command="suggest", marker_id=cid_row, scope="mark", new="x|y") == "suggestion-empty")
# A user mark nested inside Claude's mark refuses revise and withdraw (commit review).
nested, cid_n = on_mark(OWN + "++keep {--user words--} tail++}", comment="{>>shorter?<<}")
for kwargs in (dict(new="shorter"), dict(withdraw=True)):
    check("mark_with_a_nested_user_mark_refuses " + repr(kwargs),
          refused(nested, command="suggest", marker_id=cid_n, scope="mark", **kwargs) == "suggestion-inside-tracked-change")
# Each side is checked on its own: OLD and NEW joined must not invent a delimiter (review round 2).
split_sides, cid_s = on_mark(OWN + "~~keep <!~>--literal~~}", comment="{>>revise?<<}")
check("mark_sides_checked_separately", refused(split_sides, command="suggest", marker_id=cid_s, scope="mark", new="x") is None
      and refused(split_sides, command="suggest", marker_id=cid_s, scope="mark", withdraw=True) is None)
# The effective author is the last author attribute.
conflict, cid_c = on_mark('{author="Claude" author="Robin"~~old~>new~~}')
check("mark_conflicting_authors_use_the_last", refused(conflict, command="suggest", marker_id=cid_c, scope="mark", new="x")
      == "tracked-change-is-users")
# Unrelated spanning markup touching the target's own line, outside its window: still lands.
touching = ("First {++multi\nline insertion that ends here++} and then many more words go on before " + OWN
            + "~~old~>new~~}{>>q?<<} tail words go on.\n")
cid_t = next(m for m, q, c in ow.iter_markers(touching) if q[0] == "CRITIC")
check("mark_with_spanning_markup_on_its_line_lands",
      refused(touching, command="suggest", marker_id=cid_t, scope="mark", new="x") is None)
# A token without a line witness is enough (window branch).
note_w, cid_w = on_mark(OWN + "~~old~>new~~}")
check("mark_needs_no_line_witness", refused(note_w, command="suggest", marker_id=cid_w, scope="mark", new="x", shown=False) is None
      and refused(note_w, command="suggest", marker_id=cid_w, scope="mark", withdraw=True, shown=False) is None)
# Table cells and escapes, withdraw included.
crossing = "| a | lead " + OWN + "~~old | cell~>new~~}{>>q?<<} | b |"
cid_x = next(m for m, q, c in ow.iter_markers(crossing) if q[0] == "CRITIC")
for kwargs in (dict(new="x"), dict(withdraw=True)):
    check("mark_crossing_cells_refuses " + repr(kwargs),
          refused(crossing, command="suggest", marker_id=cid_x, scope="mark", **kwargs) == "suggestion-crosses-cell")
escaped = "| a | lead \\" + OWN + "~~old~>new~~}{>>q?<<} | b |"
cid_e = next(m for m, q, c in ow.iter_markers(escaped) if q[0] == "CRITIC")
for kwargs in (dict(new="x"), dict(withdraw=True)):
    check("mark_after_a_backslash_refuses " + repr(kwargs),
          refused(escaped, command="suggest", marker_id=cid_e, scope="mark", **kwargs) == "suggestion-table-escape")
old_pipe = "| a | lead " + OWN + r"~~x\|y~>z~~}" + "{>>q?<<} | b |"
cid_o = next(m for m, q, c in ow.iter_markers(old_pipe) if q[0] == "CRITIC")
check("mark_new_equal_to_escaped_old_refuses",
      refused(old_pipe, command="suggest", marker_id=cid_o, scope="mark", new="x|y") == "suggestion-empty")
# Only the mark's span changes (whole-document comparison).
note, cid = on_mark(OWN + "~~old~>new~~}")
edit = prepare(note, command="suggest", marker_id=cid, scope="mark", new="newer")
check("mark_edit_is_exactly_the_mark", note[edit.start:edit.stop] == OWN + "~~old~>new~~}"
      and ow.apply_edit(note, edit).replace(OWN + "~~old~>newer~~}", OWN + "~~old~>new~~}") == note)
# Through the CLI: argument errors, then revise, withdraw and renewal.
with tempfile.TemporaryDirectory(prefix="coedit-mark-") as tmp, patch.object(ow, "JOURNAL", Path(tmp) / "journal.jsonl"):
    path = Path(tmp) / "note.md"
    note, cid = on_mark(OWN + "~~old words~>new words~~}")
    path.write_text(note)
    tok = token_for(note, cid, path)
    for flags in (("--scope", "mark"), ("--scope", "mark", "--new", "x", "--withdraw"), ("--withdraw", "--new", "x"),
                  ("--scope", "mark", "--old", "old", "--new", "x"), ("--scope", "highlight", "--withdraw", "--new", "x")):
        check("mark_argument_error_leaves_the_note " + repr(flags),
              cli(path, "suggest", "--target", tok, *flags, "--allow-outside-vault")[0] == 2 and path.read_text() == note)
    result = cli(path, "suggest", "--target", tok, "--scope", "mark", "--new", "", "--allow-outside-vault")
    check("mark_revise_to_deletion_via_cli", result[0] == 0 and OWN + "--old words--}" in path.read_text(), result[:3])
    renewed = re.findall(r"t[0-9a-f]{32}", result[1])[-1] if "renew:" in result[1] else "t" + "0" * 32
    result = cli(path, "suggest", "--target", renewed, "--scope", "mark", "--new", "a much longer replacement here", "--allow-outside-vault")
    check("mark_revise_again_with_the_renewed_token", result[0] == 0
          and OWN + "~~old words~>a much longer replacement here~~}" in path.read_text(), result[:3])
    renewed = re.findall(r"t[0-9a-f]{32}", result[1])[-1] if "renew:" in result[1] else "t" + "0" * 32
    result = cli(path, "suggest", "--target", renewed, "--scope", "mark", "--withdraw", "--allow-outside-vault")
    check("mark_withdraw_via_cli_keeps_the_comment", result[0] == 0
          and path.read_text() == "Lead words of the sentence old words{>>too detailed?<<} and the tail words go on.", result[:3])
    renewed = re.findall(r"t[0-9a-f]{32}", result[1])[-1] if "renew:" in result[1] else "t" + "0" * 32
    result = cli(path, "resolve", "--target", renewed, "--allow-outside-vault")
    check("mark_renewed_token_resolves_the_thread", result[0] == 0
          and path.read_text() == "Lead words of the sentence old words and the tail words go on.", result[:3])
    entry = json.loads((Path(tmp) / "journal.jsonl").read_text().strip().split("\n")[-2])
    check("mark_withdraw_journaled", entry["scope"] == "mark-withdraw", entry.get("scope"))

if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("all writer checks passed")
