#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# ///
"""obs-write: guarded span writes into Obsidian notes for the co-edit skill.

Open notes use one synchronous Editor API replaceRange, verifying the exact
snapshot returned by the gate probe and the prepared old span. Editable panes
of the note with different text (immediately once it persists for 3 s), snapshot
drift, and a focused cursor/selection in the target refuse the write;
reading-view panes and deferred (not yet loaded) tabs hold no typed text and are
ignored, and a note open only in reading view is written like a closed note.
Other editable panes are synced inside the transaction. Obsidian's Live Preview table
editor may re-pad a table inside the change; a result that differs only by
table-row padding is success (journal: "the editor re-padded the table"). CM6's MatchDecorator
leaves plugin decorations unmapped after an edit above the viewport (Creases'
`%% fold %%` widgets then hide other text or make the update throw after the
change entered the editor state); such views are rebuilt with their state (a
pane mid-IME refuses the write first), and after that exception Obsidian's save
is requested and the other panes are synced. Anything else left unfinished after
the change landed is `eval-applied`, remembered in Obsidian for recovery, and
never retried.
There is no editor-to-disk fallback. Closed notes (or explicitly allowed files
outside the configured vault) use a last-moment reread, tmp + fsync + atomic rename.
The no-leaf-probe-to-disk-write and reread-to-rename races remain.

Gates normally require a clean buffer plus mtime quiet (1s). A buffer
matching our last journaled editor result skips both waits only if disk is at
some state of our trailing write chain. The passing probe's text IS the snapshot;
no later read can adopt intervening typing; a keystroke that lands inside the
write window refuses the transaction and the writer re-gates once. FNV is an advisory timing shortcut,
not proof of authorship; exact snapshot equality still guards every editor write.
OBS_WRITE_NO_WAIT=1 is for tests only.

The write transaction reads its snapshot and edit from a temp file: the obsidian
CLI dropped eval code above ~8k characters and larger calls took the running
Obsidian down, so no eval code may exceed EVAL_CODE_MAX.

Transport failures get at most three writes with two-second recovery backoffs.
A particular edit's exact result or unique neighborhood confirms recovery;
only authoritative unchanged text permits another attempt. Unknown live state
blocks writes, even when disk contains the result. Known limitation: a user undo
within the two-second backoff after a lost response can restore the pre-write
text and cause the retry to reapply the edit.

Successful writes print only `ok`. --wait-persist optionally waits five seconds
for disk evidence; pending persistence never overrides editor-confirmed success.
Electron stderr and recovery details go to the append-only schema-2 journal.
Journal failure warns but cannot undo a confirmed write; this log is not atomic
with document mutations. `log --file F [--since ISO] [--limit N]` prints every
terminal outcome for the file, refusals and uncertain writes included (a
`sandboxed` refusal is not journaled: the sandbox denies the journal write).

Commands: answer --target TOKEN, insert with exactly one of --after-anchor,
--before-anchor, --replace-anchor, append, edit --target TOKEN --scope line|marker,
resolve --target TOKEN, suggest --target TOKEN [--old TEXT | --scope line|highlight]
--new TEXT, tidy --id REPLY, show --target TOKEN | --id ID [--lines N], and log.
All require --file. Answer/insert/append/edit accept --content or stdin and
remove one final newline. Suggest arguments are single-line and kept verbatim.
Answer retains the request: standalone HTML gets an answer below, mid-line HTML
and critic comments get an adjacent answer. In a table row (a line starting with `|`)
answers are flattened and `|` escaped; suggestions stay in the comment's cell. Typst/LaTeX answers get their own
comment line below; a marker inside a fence, raw block or verbatim region refuses
`answer-inside-literal`. Resolving a mid-line LaTeX marker keeps a bare `%`;
resolving a CriticMarkup comment removes its whole thread and unwraps the
root's highlight (the Track Changes plugin's "Delete thread"). After a confirmed
resolve, the removed thread is appended to `<note>.coedit-archive.md` through a
guarded `append` of this writer (best effort: a failure warns; the journal entry
keeps the block as `archive_block`). IDs use extension profiles and their default sign-off;
custom watcher --signoff symbols are outside this interface. Suggest is Markdown-only.
Hand anchors must be nonempty and unique (including overlapping occurrences).
A replace anchor that does not cover whole lines requires --expect-line: the
exact current text of the line(s) containing it, without the final newline and
without a line-number prefix (never a line number); tidy takes the event's line
the same way. Both compare exactly, table padding included.
ID writes (answer, edit, suggest, resolve) take --target TOKEN instead
(see targets.py): the watcher event's token pins the marker by its
thread plus 20 raw characters each side, unique in the note when shown; the
write finds that text exactly once now and a full-note parse confirms a live
marker of the same type and text there. Edits that replace prose or search the
line (suggest --old, --scope highlight, line scopes) also need the full line
unchanged since it was shown in full (show --lines). After an edit inside the
window the target's token is renewed (`renew: OLD -> NEW` after `ok`); other
tokens stay valid exactly while their windows are untouched. `show --target
TOKEN` or `show --id ID` lists the current copies with fresh tokens.
Multiline replacement requires a whole-line anchor. Snapshot verification guards
concurrency, not stale drafting intent; pass caller expectations where needed.

Exit codes: 0 success, 2 argument error/gate timeout, 3 target/snapshot/cursor
refusal or differing panes, 4 I/O failure, unavailable editor, uncertain or
unfinished (`eval-applied`) outcome, `sandboxed`, or
`ERR:eval-code-too-large` (not sent, nothing written).
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from profiles import (CRITIC_COMMENT_RE, CRITIC_OPEN, CRITIC_PREFIX, HIGHLIGHT_RE, HTML_COMMENT_RE, LATEX,
                      MARKDOWN, MARKS, MARKUP_REFUSALS, TRACKED_CHANGE_RE, TRACKED_TYPES, Thread,
                      critic_thread, get_profile, line_bounds, markup_refusal, orphaned_replies,
                      spanning_marks, thread_scope, touches)
from watch_markers import EVAL_CODE_MAX, EVAL_OUTPUT, ack_entries, ack_path_for, eval_argv, iter_markers
import targets
import write_guard
from settings import CONFIG, VAULT_LABEL, vault_relpath
from state import replace as replace_file

# OBS_WRITE_JOURNAL lets a child writer (the archive append) journal where its parent does.
JOURNAL = Path(os.environ.get("OBS_WRITE_JOURNAL") or write_guard.state_dir() / "journal.jsonl")
QUIESCENCE_S = 1.0
GATE_TIMEOUT_S = 120.0
PANES_PERSIST_S = 3.0
EVAL_WRITE_ATTEMPTS = 3
EVAL_RETRY_DELAY_S = 2.0

# One-line cause and next step for each refusal code an agent can see. The
# journal keeps the bare code; stderr prints "obs-write: CODE: help".
REFUSAL_HELP = {
    "anchor-missing": "the anchor text is not in the note; it must match exactly (whitespace included), so re-read the lines and copy them",
    "anchor-ambiguous": "the anchor occurs more than once; extend it until it is unique",
    "expect-line-mismatch": "--expect-line differs from the current text of the line(s) at the anchor or reply; re-read them and retry with the exact text",
    "expect-line-required": "a replace anchor that is not whole lines, and tidy, need --expect-line with the exact text of the containing line(s)",
    "expect-line-retired": "answer, edit, suggest and resolve take --target TOKEN instead of --id and --expect-line: the token on the watcher event's writer line, a renew: line after ok, or show --file F --id ID (choose a copy by its surroundings, never by ID or order)",
    "target-unknown": "the token is not stored for this note (another note's, pruned after 14 days, or mistyped); get a current one with show --id ID from the event",
    "target-changed": "the target's thread or the 20 characters around it changed, it is no longer a live comment, or its surroundings now occur twice; nothing was written. List the current copies with show --target and choose only by surroundings; if none fits, the request was edited or deleted",
    "target-line-changed": "this edit replaces prose or searches the line, so the full line must be unchanged since it was shown, and the token must carry the line witness; nothing was written. Re-read with show --target TOKEN --lines 0 and retry with its token; if markup spanning lines touches the line, ask in chat instead",
    "target-store-error": "the target store could not be read or written; nothing was written. Report it; show --id ID mints new tokens once the store works",
    "target-store-conflict": "the stored record does not match its token; nothing was written. Report it and get a fresh token with show --id ID",
    "target-too-costly": "matching this target would scan too much repeated text; answer in chat",
    "anchor-midline-multiline-content": "multi-line content can only replace whole lines; use a single-line replacement, a whole-line anchor, or edit --scope line",
    "marker-id-missing": "no marker with this ID in the file; it may have been resolved, removed or reworded (a reword gets a new ID: use the newest + event), or the file or watcher settings differ",
    "marker-id-ambiguous": "several markers share this ID; use a hand-built anchor with --expect-line",
    "answer-inside-literal": "the marker sits in a fence, raw block or verbatim region, where a reply would render; answer in chat",
    "no-orphaned-reply": "no orphaned Claude reply names this ID: the user's mark is back or the reply is already gone; drop it and send nothing",
    "reply-not-as-written": "the reply differs from the answer the writer journaled (the user may have edited it), or no journal entry shows it; leave it and send nothing",
    "orphaned-reply-ambiguous": "several orphaned replies name this ID on that line; remove them by hand-built anchor with --expect-line",
    "tracked-change-is-users": "this ID is the user's own tracked change; never accept, reject or rewrite it: react beside it with answer (agreement, a refinement or a concern)",
    "suggestion-multiline-marker": "suggest needs a marker on one line; use edit or a hand-built anchor",
    "suggestion-inside-tracked-change": "--old falls inside an existing tracked change; pick text outside it",
    "suggestion-overlaps-comment": "--old overlaps a comment; pick prose outside comments",
    "anchor-old-missing": "--old is not on the marker's line (text inside comments or tracked changes does not count); copy the exact words from the line",
    "anchor-old-ambiguous": "--old occurs more than once on the marker's line; extend it until it is unique",
    "suggestion-nested-delimiter": "the text contains CriticMarkup delimiters; rephrase without {++ ++} {-- --} {~~ ~> ~~} {== ==} {=+ +=} {>> <<}",
    "suggestion-empty": "the suggestion would change nothing; give a different --new or skip the suggestion",
    "no-claude-mark": "the comment's thread is not attached to a pending suggestion of Claude's (an insertion, deletion or substitution stamped author=\"Claude\" directly before it); use --old, --scope highlight or answer instead",
    "no-highlight-anchor": "the comment's thread has no highlight directly before it (spaces/tabs only); use --old or --scope line",
    "suggestion-table-row": "--scope line would wrap a whole table row, pipes included; name the words with --old instead",
    "suggestion-crosses-cell": "--old occurs in this table row only outside the comment's own cell; suggest from a comment in that cell, or answer instead",
    "suggestion-table-escape": "in a table row --old must not start right after a backslash, and --old/--new must not end in one: that would split or create a \\| escape; widen or shorten the text",
    "mixed-line-endings": "the note mixes CRLF and LF (or has lone CR) line endings; the disk writer would rewrite every line, so it refuses: ask the user to normalize the file's line endings",
    "anchor-snapshot-drifted": "the note changed while writing; re-read the affected lines and retry",
    "anchor-buffer-diverged": "the note is open in several editable panes with different text, so either may hold edits the other lacks; ask the user to copy anything they need from the pane(s) they will close to a safe place outside the note (pasting into the note syncs over the other panes), close them, then retry",
    "anchor-span-drifted": "the target text changed just before the write; re-read and retry",
    "cursor-in-target": "the user's cursor is inside the target, or in the table row being written; wait for them to move on, then retry",
    "reply-in-progress": "the user has a reply or comment box open in the Track Changes review panel for this note (focused in the window in front, or holding text the write would detach), and the write would make the panel rebuild and drop that text or its focus; nothing was written; wait until they send or clear it and click out of the box, then retry (a draft whose thread or suggestion ends before the edit does not block)",
    "editor-unavailable":"the note has no pane to write through safely: a pane switched to reading view after the check (retry: a note open only in reading view is written on disk), or a pane is in an unexpected state (ask the user to save anything it holds and close it, then retry)",
    "eval-applied": "the write changed the editor, but redrawing a pane, requesting Obsidian's save or syncing the other panes did not finish; do not retry the write; ask the user to check the note in every open pane and save anything one pane shows that another lacks",
    "pane-composing": "the user is composing text (IME) in a pane the write would have to redraw; retry in a moment",
    "gate-timeout": "the note did not pass the quiet gate within 120 s",
    "eval-code-too-large": "the Obsidian command would exceed the CLI's size limit, so it was not sent and nothing was written",
    "sandboxed": "this call ran inside a sandbox, where the Obsidian CLI cannot run; rerun it outside the sandbox (Claude Code: run the writer as its own Bash call so the co-edit hook routes it, or set dangerouslyDisableSandbox: true; Codex: request escalated permissions)",
    "buffer-state-unknown": "Obsidian's state for the note could not be read; check that Obsidian is running and that `vault` in the co-edit config is the folder it opened (same spelling), then retry",
}
LINE_NUMBER_RE = re.compile(r"\s*\d+(?:\s*[-,:]\s*\d+)*\s*")


class Refusal(ValueError):
    """A refusal code plus an optional detail for the message and journal."""

    def __init__(self, code: str, detail: str | None = None):
        super().__init__(code)
        self.detail = detail


def refusal_message(result: str, detail: str | None) -> str:
    """`RESULT: help` for a known refusal (the literal result, including an
    ERR: prefix and a `; after transport recovery` suffix, is kept), else
    `RESULT: detail`."""
    hint = REFUSAL_HELP.get(result.partition(";")[0].removeprefix("ERR:"))
    if hint is None:
        return f"{result}: {detail}" if detail and detail != result else result
    return f"{result}: {hint}" + (f"; {detail}" if detail and detail != result else "")


def preview(text: str, limit: int = 300) -> str:
    shown = json.dumps(text[:limit], ensure_ascii=True)
    return shown + (" [truncated]" if len(text) > limit else "")


def journal(entry: dict) -> None:
    entry = {"schema": 2, **entry}
    detail = entry.get("detail")
    if isinstance(detail, str):
        entry["detail"] = detail[:8192]
        entry["detail_truncated"] = len(detail) > 8192
    entry["ts"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    try:
        JOURNAL.parent.mkdir(parents=True, exist_ok=True)
        # Owner only: it holds text from the user's documents. fchmod covers an existing file.
        with open(JOURNAL, "a", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
            if not write_guard.WINDOWS:  # no permission bits there
                os.fchmod(f.fileno(), 0o600)
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"obs-write: WARNING: journal write failed: {e}", file=sys.stderr)


def obsidian_eval(code: str) -> tuple[bool, str, str]:
    """(rc_ok, stdout, stderr). Gate and write probes accept a valid sentinel on stdout
    even when rc_ok is False (transient Electron helper noise can fail the exit code
    after the eval ran); recovery reads require rc_ok."""
    argv = eval_argv(code)
    size = len(argv[-1].encode("utf-8"))
    if size > EVAL_CODE_MAX:  # never sent: see EVAL_CODE_MAX
        return False, "", f"eval-code-too-large: {size} bytes (limit {EVAL_CODE_MAX})"
    try:
        r = subprocess.run(
            argv,
            capture_output=True,
            **EVAL_OUTPUT,
            timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        return False, "", f"eval-unavailable: {e}"
    return r.returncode == 0, r.stdout.strip(), r.stderr.strip()


CREASE_RE = re.compile(r"%%\s+fold\s+%%")


def refold_code(rel: str) -> str:
    """JS that dispatches `creases:fold` only when `rel` is the active file."""
    return (
        "(() => { if (app.workspace.getActiveFile()?.path !== "
        + json.dumps(rel)
        + ") return 'REFOLD:not-active'; "
        "return 'REFOLD:' + (app.commands.executeCommandById('creases:fold') ? 'dispatched' : 'no-command'); })()"
    )


def refold(rel: str, text: str) -> str:
    """Re-fold Creases sections after an editor write, which unfolds the section it
    touches. Only for the active file containing a crease;
    best effort: never raises, and the write's result does not depend on it."""
    try:
        if not CREASE_RE.search(text):
            return "skipped-no-crease"
        ok, sout, serr = obsidian_eval(refold_code(rel))
        value = sout.removeprefix("=> ")
        if ok and value.startswith("REFOLD:"):
            return value[7:]
        return f"error: {serr or value or 'eval failed'}"[:200]
    except Exception as e:  # noqa: BLE001 - a refold must never fail the write
        return f"error: {e}"[:200]


class Edit(NamedTuple):
    start: int
    stop: int
    insertion: str
    mode: str


class Probe(NamedTuple):
    state: str
    fnv: str | None
    text: str | None
    panes: int | None = None  # editable panes, for `diverged` only


FNV = (
    "let h = 0x811c9dc5; for (let i = 0; i < t.length; i++) "
    "{ h ^= t.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; } "
)


def fnv1a32(text: str) -> str:
    data = text.encode("utf-16-le", errors="surrogatepass")
    h = 0x811c9dc5
    for i in range(0, len(data), 2):
        h = ((h ^ (data[i] | data[i + 1] << 8)) * 0x01000193) & 0xffffffff
    return format(h, "x")


def valid_fnv(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{1,8}", value) is not None


def panes_js(rel_js: str) -> str:
    """JS declaring the note's panes for every eval: `loaded` (deferred tabs, which
    have no buffer, excluded), `editable` (editing view: source or live preview) and
    `odd` (a pane that is neither reading view nor editing view with an editor; fail
    closed). A reading-view pane's hidden editor goes stale, because Obsidian syncs
    only a view's current mode (API 1.14.4), and the user cannot type there, so it
    never counts towards the snapshot or divergence."""
    return ("const loaded = app.workspace.getLeavesOfType('markdown')"
            f".filter(l => !l.isDeferred && l.view.file?.path === {rel_js}); "
            "const paneMode = l => l.view.getMode?.(); "
            "const editable = loaded.filter(l => paneMode(l) === 'source'); "
            "const odd = loaded.some(l => paneMode(l) !== 'preview' && !(paneMode(l) === 'source' && l.view.editor)); ")


def leaf_state(rel: str) -> Probe:
    """One authoritative (state, fnv, text) probe; unknown output fails closed.
    `reading` (only reading-view panes, nothing unsaved) takes the closed-note disk
    path; `reading-dirty` waits for Obsidian's save; `diverged` (editable panes differ)
    never passes and fails fast once it persists."""
    code = (
        "(() => { " + panes_js(json.dumps(rel)) +
        "const result = (state, fnv = null, text = null, panes = null) => "
        "'STATE:' + JSON.stringify({state, fnv, text, panes}); "
        "if (!loaded.length) return result('no-leaf'); "
        "if (odd || loaded.some(l => typeof l.view.dirty !== 'boolean')) return result('error'); "
        "if (!editable.length) return result(loaded.some(l => l.view.dirty) ? 'reading-dirty' : 'reading'); "
        "const t = editable[0].view.editor.getValue(); "
        "if (editable.some(l => l.view.editor.getValue() !== t)) return result('diverged', null, null, editable.length); "
        + FNV +
        "return result(loaded.some(l => l.view.dirty) ? 'dirty' : 'clean', h.toString(16), t); })()"
    )
    ok, sout, serr = obsidian_eval(code)
    value = sout.removeprefix("=> ")
    if value.startswith("STATE:"):
        try:
            data = json.loads(value[6:])
            state, fnv, text, panes = data["state"], data["fnv"], data["text"], data.get("panes")
            if state in ("clean", "dirty") and valid_fnv(fnv) and isinstance(text, str) and panes is None:
                return Probe(state, fnv, text)
            if state in ("no-leaf", "error", "reading", "reading-dirty") and fnv is None and text is None and panes is None:
                return Probe(state, None, None)
            if state == "diverged" and fnv is None and text is None and type(panes) is int and panes >= 2:
                return Probe(state, None, None, panes)
        except (ValueError, KeyError, TypeError):
            pass
        return Probe("error", None, None)
    state = "no-app" if not ok and "eval-unavailable" in serr else "error"
    return Probe(state, None, None)


def self_write_chain(path: Path) -> tuple[str, set[str]] | None:
    """(last buffer_fnv, every buffer state of the trailing run of our editor writes).

    Disk may lag several of our writes behind (autosave runs every few seconds), so
    any state in the chain is acceptable disk evidence. Refusals are skipped; an
    uncertain eval result, a disk write, an unconfirmed hash or a torn journal tail
    ends eligibility."""
    try:
        entries, malformed, total = read_journal()
    except (OSError, UnicodeError):
        return None
    if malformed and malformed[-1] == total:
        return None  # the last write may be the unreadable one; older damage is history
    ours = []
    path = path.resolve()
    for entry in entries:
        try:
            target = Path(entry["file"]).expanduser().resolve()
        except (OSError, ValueError, RuntimeError):
            return None
        if target == path and not entry["result"].endswith("-retry"):
            ours.append(entry)
    hashes: set[str] = set()
    last = None
    for entry in reversed(ours):
        result = str(entry.get("result"))
        if result != "ok" and not result.startswith("eval-"):
            continue  # a refusal never touched the buffer
        pre = entry.get("pre_fnv")
        if (result != "ok" or entry.get("surface") != "editor"
                or not valid_fnv(entry.get("buffer_fnv")) or (pre is not None and not valid_fnv(pre))):
            break  # uncertain, disk-surface or landed-only writes end the known chain
        last = last or entry["buffer_fnv"]
        hashes.add(entry["buffer_fnv"])
        if pre is not None:
            hashes.add(pre)
    return (last, hashes) if last else None


def wait_gates(path: Path, rel: str | None, quiet_s: float) -> tuple[Probe, str]:
    """Return (passing probe, reason), carrying its text unchanged to execution;
    on timeout (last probe, "timeout"); for editable panes whose text keeps
    differing (probe, "panes") after PANES_PERSIST_S. A probe in flight can overrun the
    deadline by its own timeout."""
    chain = self_write_chain(path)
    probe = Probe("error", None, None)  # reported if the loop never runs
    deadline = time.monotonic() + GATE_TIMEOUT_S
    diverged_since = None
    while time.monotonic() < deadline:
        probe = leaf_state(rel) if rel else Probe("no-leaf", None, None)
        state, fnv = probe.state, probe.fnv
        if os.environ.get("OBS_WRITE_NO_WAIT") == "1":
            return probe, "test-bypass"
        # Obsidian syncs panes within 10 ms, so text that differs for PANES_PERSIST_S is
        # treated as real divergence: a conservative threshold, since a background window's
        # throttled timers can delay the sync longer.
        if state != "diverged":
            diverged_since = None
        elif diverged_since is None:
            diverged_since = time.monotonic()
        if diverged_since is not None and time.monotonic() - diverged_since >= PANES_PERSIST_S:
            return probe, "panes"
        if state in ("clean", "dirty") and chain and fnv == chain[0]:
            try:
                disk_fnv = fnv1a32(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                disk_fnv = None
            if disk_fnv in chain[1]:
                return probe, "self-write"
        mtime_age = time.time() - path.stat().st_mtime
        quiet_state = state in ("clean", "no-leaf", "no-app", "reading")
        if quiet_state and mtime_age >= quiet_s:
            return probe, "quiet"
        time.sleep(max(0.05, min(0.5, quiet_s - mtime_age)) if quiet_state else 0.5)
    return probe, "timeout"


def gate_timeout_detail(probe: Probe) -> str:
    """What the last probe of a timed-out gate observed."""
    if probe.state in ("dirty", "reading-dirty"):
        return "the last probe saw unsaved changes in Obsidian; retry when the user pauses"
    if probe.state == "diverged":
        return (f"the last probe found the note open in {probe.panes} editable panes with different text, "
                "so either may hold edits the other lacks; ask the user to copy anything they need from "
                "the pane(s) they will close to a safe place outside the note (pasting into the note "
                "syncs over the other panes), close them, then retry")
    if probe.state == "error":
        return ("the last probe got no usable answer from Obsidian (not running, crashed, or a pane "
                "in an unexpected state); check Obsidian, then retry")
    return "the last modification-time check did not satisfy the quiet interval; retry when the file is quiet"


def utf16_offset(raw: str, offset: int) -> int:
    return len(raw[:offset].encode("utf-16-le", errors="surrogatepass")) // 2


def literal_view(profile, raw: str) -> str:
    """The profile's literal-region view of `raw`, offset-aligned with it: the view
    drops a leading BOM, which would shift every offset by one."""
    view = profile.strip_excluded_regions(raw)
    return "\ufeff" + view if raw.startswith("\ufeff") and len(view) == len(raw) - 1 else view


def table_rows(before: str, edit: Edit) -> tuple[int, int] | None:
    """The span of the table rows among the lines an edit touches (a consumed final newline
    does not reach the next line): rows outside code, at most 3 spaces of indent, with an
    opening and an unescaped closing pipe."""
    stop = edit.stop - (edit.stop > edit.start and before[edit.stop - 1] == "\n")
    left, right = line_bounds(before, (edit.start, stop))
    plain = literal_view(MARKDOWN, before)  # code blanked, offsets kept
    rows, at = [], left
    for line in plain[left:right].split("\n"):
        body = line.rstrip(" \t\r")
        if re.match(r"﻿? {0,3}\|.", body) and body.endswith("|") and not odd_backslashes(body[:-1]):
            rows.append((at, at + len(line)))
        at += len(line) + 1
    return (rows[0][0], rows[-1][1]) if rows else None


def eval_write(rel: str, before: str, edit: Edit, txid: str | None = None,
               guard: list[tuple[int, int]] | None = None) -> tuple[str, str, str]:
    """One synchronous guarded replaceRange. Return (status, detail, buffer_fnv).
    `txid` names the logical write; an unfinished (`applied`) transaction leaves it
    in Obsidian for landed_check.

    The cursor guard refuses a focused selection strictly overlapping the target;
    a cursor resting exactly at an insertion point (the common "typed a marker,
    paused" case) is fine because replaceRange maps it to before the insertion.
    `guard` (an ID write's thread_scope and the edit span) replaces the target
    there: a focused cursor or selection strictly inside any of them refuses."""
    # Live Preview edits a table row holding the cursor through its own cell editor, which
    # rewrites the row in steps: a cursor anywhere in that row refuses.
    row = table_rows(before, edit)
    row = [utf16_offset(before, row[0]), utf16_offset(before, row[1])] if row else None
    payload = json.dumps({"rel": rel, "id": txid or uuid.uuid4().hex, "snapshot": before,
                          "start": utf16_offset(before, edit.start),
                          "stop": utf16_offset(before, edit.stop), "row": row,
                          "focus": [[utf16_offset(before, a), utf16_offset(before, b)]
                                    for a, b in guard or [(edit.start, edit.stop)]],
                          "old": before[edit.start:edit.stop], "insertion": edit.insertion,
                          "guard": REPLY_GUARD_JS})
    fd, payload_path = tempfile.mkstemp(prefix="coedit-payload-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
        return _eval_write(payload_path)
    finally:
        try:
            os.unlink(payload_path)
        except OSError as e:
            print(f"obs-write: WARNING: could not remove {payload_path}: {e}", file=sys.stderr)


# The editor landed-check (not an expectation: those compare exactly): line by line, a line matches exactly or is a table
# row in both texts (at most 3 spaces of indent, outside fenced code and frontmatter) that keeps the text around its outer
# pipes exactly and ignore spaces/tabs at inner cell edges; a table's delimiter row (the
# row after its first) also ignores dash counts. Obsidian's Live Preview table editor
# re-pads a table inside the same change, which is not an edit.
PAD_JS = re.sub(r"\s*\n\s*", "", r"""const cs=r=>{const o=[];let c='',e=!1;for(const h of r){if(h==='|'&&!e){o.push(c);c=''}else c+=h;e=h==='\\'&&!e}
  o.push(c);return o};
const ks=R=>{const iR=r=>/^ {0,3}\|/.test(r),eg=x=>x.replace(/^[ \t]+|[ \t]+$/g,'');let fc='',fm=R[0]==='---';
  return R.map((r,i)=>{if(fm){fm=!i||!/^(---|\.\.\.)$/.test(r);return null}
  const f=/^ {0,3}(`{3,}|~{3,})(.*)$/.exec(r);if(f&&!fc){fc=f[1];return null}
  if(f&&f[1][0]===fc[0]&&f[1].length>=fc.length&&!f[2].trim()){fc='';return null}
  const c=cs(r),m=c.slice(1,-1);if(fc||!iR(r)||!m.length)return null;
  const d=i&&iR(R[i-1])&&!(i>1&&iR(R[i-2]))&&m.every(x=>/^[ \t]*:?-+:?[ \t]*$/.test(x));
  return JSON.stringify([c[0],m.map(x=>d?eg(x).replace(/-+/g,'-'):eg(x)),c[c.length-1]])})};
const same=(a,b)=>{const A=a.split('\n'),B=b.split('\n'),x=ks(A),y=ks(B);
  return A.length===B.length&&A.every((r,i)=>r===B[i]||(x[i]!==null&&x[i]===y[i]))}; """)

def reply_guard(rel: str, before: str, start: int) -> str | None:
    """The panel check for a note open only in reading view, which is written on disk. A
    separate eval just before the disk write, so not atomic with it, and no repaint: the
    save-triggered refresh still follows. None when clear or when Obsidian gives no usable
    answer (fails open: the panel is a convenience, the note itself stays guarded); the
    refusal string otherwise."""
    payload = json.dumps({"rel": rel, "start": utf16_offset(before, start), "snapshot": before, "guard": REPLY_GUARD_JS})
    fd, payload_path = tempfile.mkstemp(prefix="coedit-payload-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
        ok, sout, _ = obsidian_eval(
            "(() => { const p = JSON.parse(require('fs').readFileSync(" + json.dumps(payload_path) + ", 'utf8')); "
            + TC_JS + "return tc.replyBusy(p, p.snapshot) || 'CLEAR'; })()")
    finally:
        try:
            os.unlink(payload_path)
        except OSError as e:
            print(f"obs-write: WARNING: could not remove {payload_path}: {e}", file=sys.stderr)
    value = sout.removeprefix("=> ")
    return value if value.startswith("ERR:reply-in-progress") else None




def _eval_write(payload_path: str) -> tuple[str, str, str]:
    code = (
        "(() => { const p = JSON.parse(require('fs').readFileSync("
        + json.dumps(payload_path) + ", 'utf8')); "
        + panes_js("p.rel") + PAD_JS +
        "if (!loaded.length) return 'NOLEAF'; "
        "if (odd || !editable.length) return 'ERR:editor-unavailable'; "
        # The focused pane keeps the cursor guard; otherwise the pane used last, whose undo
        # history the user reaches first. Obsidian syncs the change to the other panes.
        "const leaf = editable.find(l => l === app.workspace.activeLeaf) || "
        "editable.reduce((a, b) => (b.activeTime || 0) > (a.activeTime || 0) ? b : a); "
        "const ed = leaf.view.editor; const text = ed.getValue(); "
        "if (editable.some(l => l.view.editor.getValue() !== text)) return 'ERR:anchor-buffer-diverged'; "
        "if (text !== p.snapshot) return 'ERR:anchor-snapshot-drifted'; "
        "if (!Number.isInteger(p.start) || !Number.isInteger(p.stop) || "
        "p.start < 0 || p.stop < p.start || p.stop > text.length || "
        "text.slice(p.start, p.stop) !== p.old) return 'ERR:anchor-span-drifted'; "
        # A focused selection overlapping the target (an ID write's thread) refuses; a cursor in the table row being
        # written refuses with or without focus (Live Preview's cell editor rewrites that row).
        "const f = document.hasFocus() && app.workspace.activeLeaf === leaf; "
        "if (ed.listSelections().some(s => { const a = ed.posToOffset(s.anchor), b = ed.posToOffset(s.head); "
        "  return f&&p.focus.some(g=>Math.min(a,b)<g[1]&&Math.max(a,b)>g[0])||p.row&&Math.max(a,b)>=p.row[0]&&Math.min(a,b)<=p.row[1]; })) "
        "  return 'ERR:cursor-in-target'; "
        + TC_JS +
        "const tcB = tc.replyBusy(p, text); if (tcB) return tcB; "
        "const expected = text.slice(0, p.start) + p.insertion + text.slice(p.stop); "
        # CM6's MatchDecorator keeps a plugin's decorations unmapped when an edit ends before the
        # viewport. Creases' `%% fold %%` widgets (atomic replace ranges) then hide other text, or,
        # across a line break, the view update throws this error after the change entered the
        # editor state, so Obsidian never saves or syncs it. setState(state) recreates plugins and
        # DOM, keeping text, selection and history; never during IME composition (unknown counts
        # as composing). Whatever stays unfinished after the change landed is `APPLIED`.
        "const known = 'Decorations that replace line breaks may not be specified via plugins'; "
        "const busy = cm => cm.composing !== false || cm.compositionStarted !== false; "
        "const stale = /%%\\s+fold\\s+%%/.test(text.slice(p.stop)) ? "
        "editable.filter(l => p.stop < l.view.editor.cm.viewport.from) : []; "
        "if (stale.some(l => busy(l.view.editor.cm))) return 'ERR:pane-composing'; "
        "const rebuilt = []; "
        "const rebuild = l => { const cm = l.view.editor.cm; "
        "  if (busy(cm)) throw new Error('IME composition in a pane to redraw'); "
        "  const snap = cm.scrollSnapshot(); cm.setState(cm.state); cm.dispatch({effects: snap}); rebuilt.push(l); }; "
        "const recover = (l, e) => { if (!String(e).includes(known)) throw e; rebuild(l); return e; }; "
        "let thrown = null, targetThrew = false; "
        "try { "
        "  try { ed.replaceRange(p.insertion, ed.offsetToPos(p.start), ed.offsetToPos(p.stop)); } "
        "  catch (e) { const now = ed.getValue(); if (now === text) return 'UNCERTAIN:' + e; "
        "    if (!same(now, expected)) throw new Error('unexpected editor text after ' + e); "
        "    thrown = recover(leaf, e); targetThrew = true; } "
        # The target's own text, re-padded or not, is what the other panes receive.
        "  const now = ed.getValue(); "
        "  if (!same(now, expected)) throw new Error('the editor changed the text beyond table padding'); "
        # Sync the other editable panes now, not after Obsidian's 10 ms debounce, so that their
        # own exceptions reach us instead of Obsidian's swallowing event trigger.
        "  for (const l of editable) if (l !== leaf && l.view.editor.getValue() !== now) { "
        "    try { l.view.onExternalDataChange(leaf.view.file, now); } catch (e) { const r = recover(l, e); thrown = thrown || r; } } "
        # A throwing target skipped Obsidian's update listener: request what it would have
        # (save, fold save, broadcast), after the direct sync above.
        "  if (targetThrew) { leaf.view.requestSave(); leaf.view.editMode.requestSaveFolds(); leaf.view.onInternalDataChange(); } "
        "  for (const l of stale) if (!rebuilt.includes(l)) rebuild(l); "
        "  if (editable.some(l => l.view.editor.getValue() !== now)) throw new Error('panes differ after the write'); "
        "} catch (e) { (globalThis.__coeditApplied = globalThis.__coeditApplied || {})[p.id] = String(e); return 'APPLIED:' + e; } "
        "const t = ed.getValue(); tc.repaint(leaf.view.file, t); " + FNV +
        "if (!rebuilt.length) return (t === expected ? 'OK:' : 'OKP:') + h.toString(16); "
        "return 'OKR:' + h.toString(16) + ' ' + rebuilt.length + ' view(s) rebuilt' + (thrown ? ' after ' + thrown : '') "
        "  + (t === expected ? '' : '; the editor re-padded the table'); })()"
    )
    ok, sout, serr = obsidian_eval(code)
    if serr.startswith("eval-code-too-large"):
        return "refused", "ERR:eval-code-too-large", ""  # never sent: nothing to recover
    value = sout.removeprefix("=> ")
    if value == "NOLEAF":
        return "no-leaf", value, ""
    if value.startswith("ERR:"):
        return "refused", value, ""
    if value.startswith("OK:") and valid_fnv(value[3:]):
        return "ok", serr or "ok", value[3:]
    if value.startswith("OKP:") and valid_fnv(value[4:]):
        return "ok-padded", "the editor re-padded the table" + (f"; {serr}" if serr else ""), value[4:]
    fnv, _, repairs = value.removeprefix("OKR:").partition(" ")
    if value.startswith("OKR:") and valid_fnv(fnv) and repairs:
        detail = f"stale editor decorations: {repairs}"
        padded = repairs.endswith("; the editor re-padded the table")
        return ("ok-padded" if padded else "ok"), detail + (f"; {serr}" if serr else ""), fnv
    if value.startswith("APPLIED:"):
        return "applied", value + (f"; {serr}" if serr else ""), ""
    if not ok:
        return ("no-app" if "eval-unavailable" in serr else "error"), (serr or sout), ""
    return "error", sout or serr, ""


def landed_check(rel, path, before, edit, txid=None):
    """Check the live buffer, which every editable pane must agree on; disk is
    authoritative only after a successful NOLEAF. An unfinished transaction `txid`
    is `applied` whatever the text says. `exact` (the expected note) and `present`
    (the edit's unique neighbourhood only) both confirm the write."""
    unfinished = (f"const store = globalThis.__coeditApplied || {{}}, id = {json.dumps(txid)}; "
                  "if (Object.hasOwn(store, id)) return 'APPLIED:' + store[id]; ") if txid else ""
    code = ("(() => { " + unfinished + panes_js(json.dumps(rel)) +
            "if (!loaded.length) return 'NOLEAF'; "
            "if (odd || !editable.length) return 'UNKNOWN'; "
            "const t = editable[0].view.editor.getValue(); "
            "return editable.every(l => l.view.editor.getValue() === t) ? JSON.stringify(t) : 'UNKNOWN'; })()")
    ok, sout, _ = obsidian_eval(code)
    value = sout.removeprefix("=> ")
    if not ok or value == "UNKNOWN":  # reading view only, an odd pane, or diverged panes
        return "error"
    if value.startswith("APPLIED:"):
        return "applied"
    try:
        current = path.read_text(encoding="utf-8") if value == "NOLEAF" else json.loads(value)
    except (OSError, ValueError, TypeError):
        return "error"
    if not isinstance(current, str):
        return "error"
    if current == apply_edit(before, edit):
        return "exact"  # the whole note is the expected result: receipts hold
    if text_landed_check(current, before, edit):
        return "present"
    return "absent" if current == before else "error"


def eval_write_with_retry(
    rel: str, path: Path, before: str, edit: Edit, cmd: str,
    marker_id: str | None = None, guard: list[tuple[int, int]] | None = None,
) -> tuple[str, str, str]:
    """Own all recovery; only unchanged authoritative text permits another write."""
    txid = uuid.uuid4().hex  # one id for every attempt: recovery finds an unfinished outcome
    status, detail, fnv = eval_write(rel, before, edit, txid, guard)
    for attempt in range(2, EVAL_WRITE_ATTEMPTS + 1):
        if status not in ("error", "no-app"):
            return status, detail, fnv
        journal({"cmd": cmd, "file": str(path), "marker_id": marker_id, "result": "eval-transient-retry",
                 "attempt": attempt, "detail": detail})
        time.sleep(EVAL_RETRY_DELAY_S)
        seen = landed_check(rel, path, before, edit, txid)
        if seen == "applied":
            return "applied", detail + "; unfinished transaction found by landed-check", ""
        if seen in ("exact", "present"):
            return ("ok-exact" if seen == "exact" else "ok-landed"), detail + "; confirmed by landed-check", ""
        if seen == "error":
            detail += "; retry blocked: landed-check uncertain"
            continue
        status, next_detail, fnv = eval_write(rel, before, edit, txid, guard)
        if status in ("refused", "no-leaf"):
            # Keep the uncertainty visible: a refusal after a lost response must not
            # be mistaken for a clean first refusal by the caller's re-gate.
            return status, next_detail + "; after transport recovery", fnv
        detail += "; " + next_detail
    if status in ("error", "no-app"):
        seen = landed_check(rel, path, before, edit, txid)
        if seen == "applied":
            return "applied", detail + "; unfinished transaction found by final landed-check", ""
        if seen in ("exact", "present"):
            return ("ok-exact" if seen == "exact" else "ok-landed"), detail + "; confirmed by final landed-check", ""
    return status, detail, fnv


def disk_landed_check(path: Path, before: str, edit: Edit) -> bool:
    """Optional persistence evidence; never overrides editor success."""
    time.sleep(5)
    try:
        disk = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return text_landed_check(disk, before, edit)


def insertion_description(base, start, end, content, mode):
    """Prepare the placement/newline rules once, for every surface."""
    if mode == "append":
        return Edit(len(base), len(base), ("" if base.endswith("\n") else "\n") + content + "\n", mode)
    if mode == "replace":
        return Edit(start, end, content, mode)
    if mode == "before":
        return Edit(start, start, ("" if start == 0 or base[start - 1] == "\n" else "\n") + content + "\n", mode)
    insertion = content if mode == "after-inline" else "\n" + content + (
        "" if end == len(base) or base[end] == "\n" else "\n")
    return Edit(end, end, insertion, mode)


def text_landed_check(current, before, edit):
    """Prove a new anchored write, never a pre-existing confirmation string."""
    start, stop, insertion, _ = edit
    expected = apply_edit(before, edit)
    if current == expected:
        return True
    head, tail = before[max(0, start - 80):start], before[stop:stop + 80]
    if occurrences(before, head + before[start:stop] + tail) != 1:
        return False  # ambiguous neighborhood: only the exact result above can confirm
    needle = head + insertion + tail
    return bool(needle) and occurrences(current, needle) > occurrences(before, needle)


def occurrences(text, needle):
    """Overlap-aware occurrence count (str.count skips overlapping matches)."""
    return len(re.findall("(?=" + re.escape(needle) + ")", text))


def file_write(path: Path, base: str, new: str) -> tuple[bool, str]:
    """Closed-note disk write: last-moment reread, tmp + fsync + atomic rename, mode preserved.
    The writer works on universal-newline text; a note whose line endings are all CRLF is
    written back with CRLF, and one with mixed or lone-CR endings refuses rather than
    have every line rewritten."""
    data = path.read_bytes()
    if data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n") != base:
        raise ValueError("anchor-snapshot-drifted")

    def unchanged():
        if path.read_bytes() != data:
            raise OSError("the file changed while another program had it open")
    crlf, cr, lf = data.count(b"\r\n"), data.count(b"\r"), data.count(b"\n")
    if cr and not (crlf == cr == lf):
        raise ValueError("mixed-line-endings")
    if crlf:
        new = new.replace("\n", "\r\n")
    st = path.stat()
    fd, tmp = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".obswrite"
    )
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:  # line endings exactly as `new` has them
            f.write(new)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, st.st_mode)
        replace_file(tmp, path, unchanged)
        replaced = True
        if write_guard.WINDOWS:  # a folder cannot be opened, so not synced, there
            return True, "file-write-ok"
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError as e:
        if replaced:
            # the write IS on disk; a dir-fsync failure is a durability warning, not a
            # failure — reporting failure would invite the caller to retry and duplicate
            print(
                f"obs-write: WARNING: dir fsync failed after successful replace: {e}",
                file=sys.stderr,
            )
            return True, "file-write-ok-dirfsync-warn"
        Path(tmp).unlink(missing_ok=True)
        return False, f"write-failed: {e}"
    return True, "file-write-ok"


ANSWER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
ID_WRITE_COMMANDS = ("answer", "edit", "resolve", "suggest")


def build_answer_comment(marker_id: str, body: str, critic: bool = False, table: bool = False) -> str:
    """<!-- CLAUDE(id): body --> — body may span lines; '-->' (and Chromium's
    bogus-comment terminator '--!>') inside the body would end the comment
    early and dump the tail as visible text, so both are defused. In a table
    row the answer stays on the row and its pipes are escaped."""
    if table:
        body = escape_pipes(" ".join(body.split()))
    if critic:
        # Flatten only the answer, preserving the exact anchor and prose tail.
        # Defuse nested openers and early terminators, including metadata ones.
        body = " ".join(body.split()).replace("{", "(").replace("<<}", "<< }")
        return f'{{author="Claude">>CLAUDE({marker_id}): {body}<<}}'
    body = body.replace("-->", "-- >").replace("--!>", "-- !>").strip()
    return f"<!-- CLAUDE({marker_id}): {body} -->"


def locate_marker(raw: str, marker_id: str, profile=MARKDOWN):
    signoff = ";;" if profile.default_signoff else None
    matches = [candidate for mid, _, candidate in iter_markers(raw, profile, signoff=signoff)
               if mid == marker_id]
    if len(matches) != 1:
        raise Refusal("marker-id-missing" if not matches else "marker-id-ambiguous")
    return matches[0]


def marker_lines(raw: str, span: tuple[int, int], lines: int = 2):
    rows = raw.split("\n")
    if rows[-1] == "":
        rows.pop()
    first = max(0, raw.count("\n", 0, span[0]) - lines)
    stop = min(len(rows), raw.count("\n", 0, span[1]) + lines + 1)
    return first + 1, "\n".join(rows[first:stop])


TABLE_ROW_RE = re.compile(r"\s*\|")


def cell_spans(row: str) -> list[tuple[int, int]]:
    """Spans between the row's unescaped pipes (a pipe after an odd backslash run
    is literal), outer cells included; GFM splits code spans the same way."""
    cuts, escaped = [], False
    for i, ch in enumerate(row):
        if ch == "|" and not escaped:
            cuts.append(i)
        escaped = ch == "\\" and not escaped
    edges = [-1, *cuts, len(row)]
    return [(a + 1, b) for a, b in zip(edges, edges[1:])]


def escape_pipes(text: str) -> str:
    """`|` -> `\\|` unless already escaped (odd backslash run); `[[a|b]]` included,
    since a table needs `[[a\\|b]]`."""
    return re.sub(r"(?<!\\)((?:\\\\)*)\|", r"\1\\|", text)


def odd_backslashes(text: str) -> bool:
    """True when `text` ends in an odd backslash run, which escapes what follows."""
    return (len(text) - len(text.rstrip("\\"))) % 2 == 1


def check_expectation(raw: str, bounds: tuple[int, int], expected: str | None) -> None:
    """--expect-line for hand-built anchors and tidy: the exact current line(s)."""
    current = raw[slice(*bounds)]
    if expected is not None and current != expected:
        hint = " (--expect-line takes line text, not a line number)" if LINE_NUMBER_RE.fullmatch(expected) else ""
        raise Refusal("expect-line-mismatch", f"current text (use it as --expect-line if the request still applies){hint}:\n{current}")


class Target(NamedTuple):
    """An ID write's matched target (see targets.py)."""
    binding: dict
    marker: object  # the live candidate in the snapshot
    window: tuple[int, int]  # the matched window in the snapshot
    lines_ok: bool  # the line witness holds in the snapshot


def target_refusal(code: str, binding: dict | None, token: str) -> Refusal:
    named = f' [{binding["type"]}] "{binding["text"][:80]}"' if binding else ""
    hint = ("; run show with --target and the same token to list the current copies" if binding
            else "; use show --file F --id ID with the ID from the event")
    return Refusal(code, f"target{named}{hint}")


def match_target(raw: str, path: Path, token: str, profile) -> Target:
    """Write-rule steps 1 to 3: the token's live marker in `raw`, or a refusal."""
    binding = None
    try:
        binding = targets.load(path, token)
        signoff = ";;" if profile.default_signoff else None
        found = [(q, c) for _, q, c in iter_markers(raw, profile, signoff=signoff)]
        marker, window = targets.match(raw, profile, binding, found)
    except targets.TargetError as e:
        raise target_refusal(e.code, binding, token) from None
    return Target(binding, marker, window, targets.lines_match(raw, profile, binding, marker.span))


def marker_positioned(args: argparse.Namespace) -> bool:
    """Edits placed by the marker alone that replace no prose: the window suffices.
    The rest (`suggest --old`, `--scope highlight`, line scopes) need the line witness."""
    return (args.command in ("answer", "resolve") or (args.command == "edit" and args.scope == "marker")
            or (args.command == "suggest" and args.old is None and args.scope in (None, "mark")))


def check_target(raw: str, target: Target, edit: Edit, args: argparse.Namespace) -> bool:
    """Write-rule step 4; True when the edit passed by the window alone (renewable)."""
    lo, hi = target.window
    if marker_positioned(args) and lo <= edit.start <= edit.stop <= hi:
        return True
    lines = line_bounds(raw, targets.scope_of(raw, get_profile(args.file), target.marker.span))
    if not target.lines_ok or targets.spanning_touch(raw, lines):
        raise target_refusal("target-line-changed", target.binding, args.target)
    return False


def resolve_edit(raw: str, span: tuple[int, int], keep: str = "") -> Edit:
    """Delete the marker with minimal whitespace cleanup; `keep` (a bare LaTeX `%`)
    replaces a mid-line marker whose comment character also suppressed a line break."""
    left, right = line_bounds(raw, span)
    start, stop = span
    prefix, suffix = raw[left:start], raw[stop:right]
    if not (prefix + suffix).strip(" \t"):
        newline = raw.find("\n", right)
        return Edit(left, len(raw) if newline < 0 else newline + 1, "", "replace")
    if prefix.endswith(" ") and suffix.startswith(" "):
        stop += 1
    elif not suffix and prefix.endswith(" "):
        start -= 1
    elif suffix == " ":
        stop += 1
    return Edit(start, stop, keep, "replace")


CRITIC_DELIMITER_RE = re.compile(
    "|".join([CRITIC_OPEN, "<<\\}", "~>", *(CRITIC_PREFIX + o + "|" + c for o, c in MARKS)]), re.ASCII)

# Track Changes (2.3.0) rebuilds its review panel from scratch on every save of the note
# shown there: each Reply/Comment textarea is recreated without focus, and refilled from a
# draft keyed by the absolute offset of its thread (a suggestion's Comment box: of the
# suggestion), so any length change before that offset renders it empty.
# `replyBusy(p, text)` names a box the write would cost: a focused one in a focused window
# (later keystrokes would be dropped; a box stays its document's activeElement after the
# user switches to another window or app, and every thread card mounts an empty Reply box,
# so an idle one there must not block every write), or one holding text unless the edit starts at or after the end of
# the mark its key opens (the thread's root comment, or the suggestion: its own opener at
# the key, read with the writer's CriticMarkup grammar, and that opener's closer), which keeps the
# key and the mark. An unknown key, or a panel showing other text than `text`, is at
# risk. Read from the DOM, not the plugin's draft map, which is never pruned. A known key
# names its line and the mark's first six words: several threads can share a line.
# `repaint(file, now)` has each panel rebuild from the written text at once, while no box
# is at risk, so the save-triggered refresh finds nothing changed instead of rebuilding a
# box the user entered in the meantime; best effort, never fails a write. The code travels
# in the payload file as a function body returning both (TC_JS runs it as `tc`), keeping the
# eval argument under EVAL_CODE_MAX.
TC_JS = "const tc = new Function(p.guard)(); "
REPLY_GUARD_JS = re.sub(r"\s*\n\s*", " ", r"""
const TC_MARKS = TC_MARKS_JSON;
const tcPanels = rel => app.workspace.getLeavesOfType('tc-review-panel').map(l => l.view)
  .filter(v => v && v.contentEl && v.getCurrentFile?.()?.path === rel);
const replyBusy = (p, text) => { for (const v of tcPanels(p.rel)) for (const ta of v.contentEl.querySelectorAll('textarea.tc-reply-input')) {
  const card = ta.closest('[data-tc-card-offset]');
  const attr = card && card.classList.contains('tc-card-suggestion') && card.hasAttribute('data-tc-card-anchor') ? 'data-tc-card-anchor' : 'data-tc-card-offset';
  const key = card ? Number(card.getAttribute(attr)) : NaN;
  const known = v.currentSource === text && Number.isInteger(key) && key >= 0 && key < text.length;
  let end = null, words = []; if (known) for (const [o, c] of TC_MARKS) { const m = new RegExp(o, 'y'); m.lastIndex = key;
    if (m.test(text)) { const at = text.indexOf(c, m.lastIndex);
      if (at >= 0) { end = at + c.length; words = text.slice(m.lastIndex, at).split(/\s+/).filter(Boolean); } break; } }
  const quote = words.length ? ' (' + JSON.stringify(words.slice(0, 6).join(' ') + (words.length > 6 ? '…' : '')) + ')' : '';
  if (ta.ownerDocument.activeElement === ta && ta.ownerDocument.hasFocus() || ta.value.trim() && !(end !== null && p.start >= end))
    return 'ERR:reply-in-progress' + (known ? '; its thread or suggestion starts on line ' + text.slice(0, key).split('\n').length + quote : ''); }
  return null; };
const repaint = (file, now) => { for (const v of tcPanels(file.path)) try { v.refreshFromSource(file, now); } catch (e) {} };
return {replyBusy, repaint};
""").strip().replace("TC_MARKS_JSON", json.dumps(
    [[CRITIC_OPEN, "<<}"], *([CRITIC_PREFIX + o, c.replace("\\", "")] for o, c in MARKS)]))



def claude_stamp() -> str:
    """The plugin's mark attributes for Claude: author plus local calendar date."""
    return f'author="Claude" date="{datetime.now().date().isoformat()}"'



def highlight_edit(raw: str, marker, new: str) -> Edit:
    """Replace the thread's anchor highlight with Claude's substitution (or deletion,
    for an empty `new`); the comments stay adjacent, no longer linked to a highlight."""
    thread = critic_thread(raw, marker.span)
    anchor = thread.anchor if thread else None
    if anchor is None:
        raise ValueError("no-highlight-anchor")
    span = anchor.group("text")  # may span lines: the caller's expectation must then cover them
    left, right = line_bounds(raw, marker.span)
    line = raw[left:right]
    if TABLE_ROW_RE.match(line):
        a, b = anchor.start() - left, marker.span[1] - left
        if not any(lo <= a and b <= hi for lo, hi in cell_spans(line)):
            raise ValueError("suggestion-crosses-cell")
        if odd_backslashes(raw[left:anchor.start()]) or odd_backslashes(span) or odd_backslashes(new):
            raise ValueError("suggestion-table-escape")
        new = escape_pipes(new)
    if any(CRITIC_DELIMITER_RE.search(text) for text in (span, new)):
        raise ValueError("suggestion-nested-delimiter")
    if not span or span == new:
        raise ValueError("suggestion-empty")
    body = "--" + span + "--}" if not new else "~~" + span + "~>" + new + "~~}"
    return Edit(anchor.start(), anchor.end(), "{" + claude_stamp() + body, "replace")


# Claude's own pending suggestion, kind by kind, with its attribute prefix.
OWN_MARK_RE = re.compile(r"(?P<prefix>" + CRITIC_PREFIX + r")(?:\+\+(?P<ins>[\s\S]*?)\+\+\}|--(?P<dele>[\s\S]*?)--\}"
                         r"|~~(?P<old>[\s\S]*?)~>(?P<new>[\s\S]*?)~~\})", re.ASCII)


def mark_edit(raw: str, marker, new: str | None, withdraw: bool) -> Edit:
    """Revise the NEW side of, or withdraw, Claude's own pending suggestion that the
    comment's thread is attached to (spaces/tabs between, the parent thread_scope
    includes). The attribute prefix and OLD side stay byte-identical."""
    thread = critic_thread(raw, marker.span)
    if thread is None:
        raise ValueError("no-claude-mark")
    root = thread.comments[0].start()
    parent = [m for m in TRACKED_CHANGE_RE.finditer(raw, 0, root) if not raw[m.end():root].strip(" \t")]
    mark = OWN_MARK_RE.fullmatch(raw, *parent[-1].span()) if parent else None
    if mark is None:  # no tracked change before the thread, or a highlight or AI text
        raise ValueError("no-claude-mark")
    # The effective author is the last author attribute, as the watcher's tracked-change parser reads it.
    authors = [v.strip() for k, v in re.findall(r'([A-Za-z][\w-]*)="([^"{}\n]*)"', mark["prefix"])
               if k.lower() == "author" and v.strip()]
    if not authors or authors[-1].casefold() != "claude":
        raise ValueError("tracked-change-is-users")
    lo, hi = mark.span()
    sides = [part for part in (mark["ins"], mark["dele"], mark["old"], mark["new"]) if part]
    if any(CRITIC_DELIMITER_RE.search(part) or "<!--" in part or "-->" in part for part in sides):
        raise ValueError("suggestion-inside-tracked-change")  # a nested mark or comment, the user's perhaps
    for pattern, refusal in MARKUP_REFUSALS:  # nothing else may overlap or enclose the mark
        if any(m.span() != (lo, hi) and m.start() < hi and m.end() > lo for m in pattern.finditer(raw)):
            raise ValueError(refusal)
    left, right = line_bounds(raw, (lo, thread.comments[-1].end()))
    line = raw[left:right]
    table = TABLE_ROW_RE.match(line) is not None
    if table:
        if not any(a <= lo - left and thread.comments[-1].end() - left <= b for a, b in cell_spans(line)):
            raise ValueError("suggestion-crosses-cell")
        if odd_backslashes(raw[left:lo]) or (new is not None and odd_backslashes(new)):
            raise ValueError("suggestion-table-escape")
    old_side = mark["old"] if mark["old"] is not None else mark["dele"]
    if withdraw:
        return Edit(lo, hi, old_side or "", "replace")  # an insertion leaves nothing
    if CRITIC_DELIMITER_RE.search(new):
        raise ValueError("suggestion-nested-delimiter")
    if table:
        new = escape_pipes(new)
    current = mark["ins"] if mark["ins"] is not None else mark["new"]
    if new == current or (old_side is not None and new == old_side) or (not new and old_side is None) \
            or (not new and mark["dele"] is not None):
        raise ValueError("suggestion-empty")
    if old_side is None:
        body = "++" + new + "++}"
    else:
        body = "--" + old_side + "--}" if not new else "~~" + old_side + "~>" + new + "~~}"
    return Edit(lo, hi, mark["prefix"] + body, "replace")


def suggestion_edit(raw: str, marker, old: str | None, new: str, scope: str | None, withdraw: bool = False) -> Edit:
    if scope == "mark":
        return mark_edit(raw, marker, new, withdraw)
    if scope == "highlight":
        return highlight_edit(raw, marker, new)
    start, stop = marker.span
    if "\n" in raw[start:stop]:
        raise ValueError("suggestion-multiline-marker")
    left, right = line_bounds(raw, marker.span)
    line = raw[left:right]
    # A mark or comment spanning lines can enclose the target although the line shows no delimiter.
    spanning = [(lo - left, hi - left, refusal) for lo, hi, refusal in spanning_marks(raw)]
    table = TABLE_ROW_RE.match(line) is not None
    if table and scope == "line":
        raise ValueError("suggestion-table-row")
    cell = next(((a, b) for a, b in cell_spans(line) if a <= start - left and stop - left <= b), None) if table else None
    if table and cell is None:  # a pipe inside the comment already splits the cell
        raise ValueError("suggestion-crosses-cell")
    if scope == "line":
        # The request alone (including an HTML marker wrapped inside a critic
        # comment) is allowed; other markup must never be nested.
        for pattern, refusal in MARKUP_REFUSALS:
            if any(left + m.start() < start or left + m.end() > stop for m in pattern.finditer(line)):
                raise ValueError(refusal)
        refusal = markup_refusal("", 0, right - left, spanning)
        if refusal:
            raise ValueError(refusal)
        old = apply_edit(line, resolve_edit(line, (start - left, stop - left)))
        target = (left, right)
    elif old is None:
        refusal = markup_refusal(line, stop - left, stop - left, spanning)
        if refusal:
            raise ValueError(refusal)
        target = (stop, stop)
    else:
        # Occurrences inside comments or tracked changes (an answer quoting the
        # prose, say) neither count as the target nor make the prose ambiguous.
        clean, inside = [], []
        for match in re.finditer("(?=" + re.escape(old) + ")", line):
            refusal = markup_refusal(line, match.start(), match.start() + len(old), spanning)
            (inside if refusal else clean).append(refusal or match.start())
        if table:  # only the marker's own cell: neighbouring cells stay byte-identical
            outside = [i for i in clean if not (cell[0] <= i and i + len(old) <= cell[1])]
            clean = [i for i in clean if i not in outside]
            if outside and not clean:
                raise ValueError("suggestion-crosses-cell")
        if len(clean) != 1:
            raise ValueError(inside[0] if inside and not clean else
                             "anchor-old-missing" if not clean else "anchor-old-ambiguous")
        target = (left + clean[0], left + clean[0] + len(old))
        if table and (odd_backslashes(raw[left:target[0]]) or odd_backslashes(old)):
            raise ValueError("suggestion-table-escape")
    if any(CRITIC_DELIMITER_RE.search(text) for text in (old or "", new)):
        raise ValueError("suggestion-nested-delimiter")
    if table:
        if odd_backslashes(new):
            raise ValueError("suggestion-table-escape")
        new = escape_pipes(new)
    if old == new or (not old and not new):
        raise ValueError("suggestion-empty")
    stamp = "{" + claude_stamp()
    if not old:
        tracked = stamp + "++" + new + "++}"
    elif not new:
        tracked = stamp + "--" + old + "--}"
    else:
        tracked = stamp + "~~" + old + "~>" + new + "~~}"
    if scope == "line":
        tracked += raw[start:stop]
    return Edit(*target, tracked, "replace")


def resolve_command_edit(raw: str, marker, profile, bounds: tuple[int, int]) -> Edit:
    """A CriticMarkup comment consumes its whole thread and unwraps the anchor
    highlight, like the plugin's "Delete thread"; other markers go alone."""
    thread = critic_thread(raw, marker.span) if profile is MARKDOWN else None
    if thread is None:
        trailing = profile is LATEX and raw[bounds[0]:marker.span[0]].strip(" \t") != ""
        return resolve_edit(raw, marker.span, "%" if trailing else "")
    stop = thread.comments[-1].end()
    if thread.anchor is not None:
        # The anchor-to-comment gap survives only as the sole separator before following text.
        gap = raw[thread.anchor.end():thread.comments[0].start()]
        keep = gap if raw[stop:stop + 1] not in ("", " ", "\t", "\r", "\n") else ""
        return Edit(thread.anchor.start(), stop, thread.anchor.group("text") + keep, "replace")
    return resolve_edit(raw, (thread.comments[0].start(), stop))


ARCHIVE_SUFFIX = ".coedit-archive.md"


def archive_path(path: Path) -> Path:
    """`note.md` -> `note.md.coedit-archive.md`, beside it (the full name keeps
    note.md, note.typ and note.tex apart)."""
    return path.with_name(path.name + ARCHIVE_SUFFIX)


def inert(text: str) -> str:
    """Inline code wide enough for any backtick run in `text`: comments, embeds and
    markup copied into the archive stay visible and inactive."""
    text = " ".join(text.split())
    ticks = "`" * (1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{pad}{text}{pad}{ticks}" if text else "(empty)"


def md_escape(text: str) -> str:
    """Backslash-escape Markdown and HTML punctuation in short metadata (file name,
    author, date): it reads the same and renders as written."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!<>|~=&])", r"\\\1", text)


def archive_block(before: str, edit: Edit, marker, path: Path, profile=MARKDOWN) -> str:
    """A readable record of what a resolve removed: when, where, the highlighted
    span, each comment with its author, and the line(s) as they stood."""
    left, right = line_bounds(before, (min(edit.start, marker.span[0]),
                                       max(edit.stop - (before[edit.stop - 1:edit.stop] == "\n"), marker.span[1])))
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [f"## {stamp} · {md_escape(path.name)} · L{before.count(chr(10), 0, marker.span[0]) + 1}", ""]
    thread = critic_thread(before, marker.span) if profile is MARKDOWN else None
    if thread is not None:
        if thread.anchor is not None:
            lines.append("- Highlighted: " + inert(thread.anchor.group("text")))
        for comment in thread.comments:
            attrs = dict(re.findall(r'([A-Za-z][\w-]*)="([^"{}\n]*)"', before[comment.start():comment.start("text")]))
            text = " ".join(comment.group("text").split())
            reply = re.match(r"CLAUDE\([^)]*\):\s*", text, re.I)
            author = md_escape(attrs.get("author", "")) or ("Claude" if reply else "unattributed")
            when = md_escape(attrs.get("date", ""))
            lines.append(f"- {author}{f' ({when})' if when else ''}: " + inert(text[reply.end():] if reply else text))
    else:
        lines.append("- Resolved: " + inert(before[slice(*marker.span)]))
    lines.append("")
    source = before[left:right]
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", source)), default=0))
    return "\n".join([*lines, fence + "text", source, fence, ""])


def write_archive(path: Path, block: str, allow_outside: bool) -> str:
    """Append `block` to the note's archive through this writer's own guarded
    append, so an archive open in Obsidian keeps its unsaved edits. Best effort:
    the outcome is returned for the journal, never raised."""
    target = archive_path(path)
    try:
        try:
            with open(target, "x", encoding="utf-8") as stream:
                stream.write(f"# Co-edit archive: {md_escape(path.name)}\n\nThreads resolved by the co-edit writer, oldest first.\n")
        except FileExistsError:
            pass
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "append", "--file", str(target),
             *(["--allow-outside-vault"] if allow_outside else [])],
            input=block, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=GATE_TIMEOUT_S + 30, env={**os.environ, "OBS_WRITE_JOURNAL": str(JOURNAL), "PYTHONIOENCODING": "utf-8"})
    except (OSError, ValueError, subprocess.SubprocessError) as e:  # ValueError: encoding
        return f"failed: {e}"[:300]
    if result.returncode != 0:
        return f"failed: exit {result.returncode}: {result.stderr.strip()}"[:300]
    return "ok"


def removed_marker_ids(before: str, after: str, profile=MARKDOWN) -> set[str]:
    signoff = ";;" if profile.default_signoff else None
    return ({mid for mid, _, _ in iter_markers(before, profile, signoff=signoff)}
            - {mid for mid, _, _ in iter_markers(after, profile, signoff=signoff)})


def map_offset(offset: int, edit: Edit) -> int | None:
    """Where an offset outside the edited span lands after the edit (None inside it)."""
    if offset < edit.start:
        return offset
    if offset >= edit.stop and (offset > edit.start or edit.start == edit.stop):
        return offset + len(edit.insertion) - (edit.stop - edit.start)
    return None


def renewal(before: str, edit: Edit, args: argparse.Namespace, profile) -> dict | None:
    """The renewed binding for the written target (spec: renewal of the written
    target), or None: only after an edit that passed by the window alone."""
    if not getattr(args, "renewable", False):
        return None
    target = args.matched
    after = apply_edit(before, edit)
    signoff = ";;" if profile.default_signoff else None
    found = [(q, c) for _, q, c in iter_markers(after, profile, signoff=signoff)]
    return targets.renew(after, profile, args.file.expanduser().resolve(), target.binding,
                         target.marker.span, target.window, edit, target.lines_ok, found)


def add_acks(path: Path, ids: set[str]) -> set[str]:
    if not ids:
        return set()
    with ack_entries(ack_path_for(path)) as entries:
        added = ids - entries.keys()
        entries.update((mid, time.time()) for mid in added)
    return added


def rollback_acks(path: Path, added: set[str]) -> None:
    if added:
        with ack_entries(ack_path_for(path)) as entries:
            for mid in added:
                entries.pop(mid, None)


def journaled_answer(path: Path, reply_id: str, text: str) -> bool:
    """The writer placed exactly `text` as its answer to `reply_id` in this note."""
    entries, _, _ = read_journal()
    return any(e.get("cmd") == "answer" and e.get("result") == "ok" and e.get("file") == str(path)
               and (e.get("marker_id") or "").lower() == reply_id.lower()
               and not e.get("new_truncated") and e.get("new") == text for e in entries)


def id_write_edit(raw: str, args: argparse.Namespace, marker, profile, bounds: tuple[int, int],
                  critic: bool, content: str) -> Edit:
    """The edit of an ID write, before its expectation is checked."""
    start, stop = marker.span
    if args.command == "resolve":
        return resolve_command_edit(raw, marker, profile, bounds)
    if args.command == "suggest":
        return suggestion_edit(raw, marker, args.old, args.new, args.scope, getattr(args, "withdraw", False))
    if args.command == "edit":
        if args.scope == "line":
            start, stop = bounds
        if "\n" in content and bounds != (start, stop):
            raise ValueError("anchor-midline-multiline-content")
        return insertion_description(raw, start, stop, content, "replace")
    if literal_view(profile, raw)[start:stop] != raw[start:stop]:
        raise ValueError("answer-inside-literal")  # a fence, raw block or verbatim: answer in chat
    if profile is MARKDOWN:
        mode = "after-inline" if critic or bounds != marker.span else "after"
        table = TABLE_ROW_RE.match(raw[slice(*bounds)]) is not None
        content = build_answer_comment(args.marker_id, content, critic, table)
    else:
        mode, stop = "after", bounds[1]
        carrier = "//" if profile.name == "typst" else "%"
        content = f"{carrier} CLAUDE({args.marker_id}): {' '.join(content.split())}"
    return insertion_description(raw, start, stop, content, mode)


def prepare_edit(raw: str, args: argparse.Namespace) -> Edit:
    """Resolve and validate one operation against the exact passing snapshot."""
    content = args.content
    if args.command == "append":
        return insertion_description(raw, len(raw), len(raw), content, "append")
    if args.command == "tidy":
        # Claude's own reply to a suggestion the user settled: exactly its span, so
        # whitespace the user accepted stays; re-detected on this snapshot.
        orphans = [span for _, span in orphaned_replies(raw, {args.marker_id.lower()})]
        if not orphans:
            raise Refusal("no-orphaned-reply")
        here = [span for span in orphans if raw[slice(*line_bounds(raw, span))] == args.expect_line]
        if not here:
            check_expectation(raw, line_bounds(raw, orphans[0]), args.expect_line)
        if len(here) > 1:
            raise Refusal("orphaned-reply-ambiguous")
        if not journaled_answer(args.file.expanduser().resolve(), args.marker_id, raw[slice(*here[0])]):
            raise Refusal("reply-not-as-written")  # the user may have added to it: it stays
        return Edit(*here[0], "", "replace")
    if args.command in ID_WRITE_COMMANDS:
        profile = get_profile(args.file)
        target = match_target(raw, args.file.expanduser().resolve(), args.target, profile)
        marker = target.marker
        # The marker's ID in this snapshot labels the answer and the journal entry.
        signoff = ";;" if profile.default_signoff else None
        args.marker_id = next(mid for mid, _, c in iter_markers(raw, profile, signoff=signoff) if c.span == marker.span)
        args.matched = target
        start, stop = marker.span
        anchor = raw[start:stop]
        tracked = marker.type in TRACKED_TYPES
        if tracked and args.command != "answer":
            raise Refusal("tracked-change-is-users")
        # A reply to a tracked change joins the thread right after the mark.
        critic = tracked or CRITIC_COMMENT_RE.fullmatch(anchor) is not None
        bounds = line_bounds(raw, marker.span)
        try:
            edit = id_write_edit(raw, args, marker, profile, bounds, critic, content)
        except ValueError as error:
            # A stale line explains a failed text search better than its symptom, unless
            # markup spanning lines touches the line now: then rereading cannot help and
            # the edit's own refusal (inside a tracked change, say) says why.
            lines = line_bounds(raw, targets.scope_of(raw, profile, marker.span))
            if (str(error) in ("anchor-old-missing", "anchor-old-ambiguous") and not target.lines_ok
                    and not targets.spanning_touch(raw, lines)):
                raise target_refusal("target-line-changed", target.binding, args.target) from None
            raise
        args.renewable = check_target(raw, target, edit, args)
        return edit
    anchor, mode = next((a, m) for a, m in (
        (args.after_anchor, "after"), (args.before_anchor, "before"),
        (args.replace_anchor, "replace")) if a is not None)
    count = occurrences(raw, anchor)
    if count != 1:
        raise ValueError("anchor-missing" if count == 0 else "anchor-ambiguous")
    start = raw.index(anchor)
    stop = start + len(anchor)
    bounds = line_bounds(raw, (start, stop))
    whole_lines = bounds == (start, stop) and not anchor.endswith("\r")  # half a CRLF is not a line
    if args.expect_line is None and args.command == "insert" and mode == "replace" and not whole_lines:
        raise Refusal("expect-line-required")
    check_expectation(raw, bounds, args.expect_line)
    if mode == "replace" and "\n" in content and bounds != (start, stop):
        raise ValueError("anchor-midline-multiline-content")
    return insertion_description(raw, start, stop, content, mode)


def apply_edit(raw: str, edit: Edit) -> str:
    return raw[:edit.start] + edit.insertion + raw[edit.stop:]


def read_journal() -> tuple[list[dict], list[int], int]:
    """(entries, malformed line numbers, total rows); a partial tail counts as malformed."""
    try:
        with JOURNAL.open(encoding="utf-8") as stream:
            rows = stream.readlines()
    except FileNotFoundError:
        return [], [], 0
    entries, malformed = [], []
    for number, row in enumerate(rows, 1):
        try:
            entry = json.loads(row)
            if not isinstance(entry, dict) or not row.endswith("\n"):
                raise ValueError("invalid record")
            if not all(isinstance(entry.get(k), str) and entry[k] for k in ("file", "cmd", "result", "ts")):
                raise ValueError("invalid record fields")
            parse_since(entry["ts"])
            entries.append(entry)
        except ValueError:
            malformed.append(number)
    return entries, malformed, len(rows)


def parse_since(value: str) -> datetime:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("ISO datetime requires an explicit offset or Z")
    return stamp


def since_arg(value: str) -> datetime:
    try:
        return parse_since(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"{e}; e.g. 2026-09-25T08:00:00Z") from None


def print_log(path: Path, since: datetime | None, limit: int) -> None:
    entries, malformed, _ = read_journal()
    matching = []
    for entry in entries:
        try:
            stamp = parse_since(entry["ts"])
            target = Path(entry["file"]).expanduser().resolve()
        except (KeyError, ValueError, TypeError):
            continue
        if target == path and not entry["result"].endswith("-retry") and (since is None or stamp >= since):
            matching.append(entry)
    if malformed:
        print("obs-write: WARNING: skipped malformed journal records: " +
              ", ".join(map(str, malformed)), file=sys.stderr)
    if not matching:
        print(f"No writes recorded for {path}")
    for entry in matching[-limit:]:
        # Escape even legacy metadata: no terminal-control bytes from the journal.
        header = f"{entry['ts']} {entry['cmd']}"
        if entry.get("surface") or entry.get("path"):
            header += f" {entry.get('surface') or entry.get('path')}"
        if entry["result"] != "ok":
            header += f" {entry['result']}"
        if entry.get("schema") == 2:
            if entry.get("line") is not None:
                header += f" L{entry['line']}"
                if entry.get("scope"):
                    header += f"/{entry['scope']}"
            if entry.get("marker_id"):
                header += f" id={entry['marker_id']}"
        print(json.dumps(header, ensure_ascii=True)[1:-1])
        if entry["result"] != "ok":
            print(f"  detail: {preview(str(entry.get('detail') or entry['result']))}")
        if entry.get("schema") != 2 or not all(isinstance(entry.get(k), str) for k in ("old", "new")):
            if entry["result"] == "ok":
                print("  span unavailable")
            continue
        for label, key in (("-", "old"), ("+", "new")):
            suffix = " [truncated]" if entry.get(key + "_truncated") else ""
            print(f"  {label} {json.dumps(entry[key])}{suffix}")


NO_TOKEN = {"target-not-unique": "identical surroundings; answer in chat or ask which copy",
            "target-too-costly": "too costly"}


def show_copies(raw: str, path: Path, profile, token: str | None, marker_id: str | None,
                lines: int | None) -> tuple[int, str]:
    """`show`: (exit code, text). Every live copy of the token's (or ID's) marker
    type and text, each with its ID, line and column, an excerpt covering its whole
    window and a fresh token (with the line witness under --lines)."""
    signoff = ";;" if profile.default_signoff else None
    found = list(iter_markers(raw, profile, signoff=signoff))
    binding = same = None
    if token:
        try:
            binding = targets.load(path, token)
        except targets.TargetError as e:
            return (4 if e.code == "target-store-error" else 3), f"obs-write: {refusal_message(e.code, e.detail)}"
        wanted = (binding["type"], binding["text"])
        try:
            same = targets.match(raw, profile, binding, [(q, c) for _, q, c in found])[0].span
        except targets.TargetError:
            same = None
    else:
        wanted = next((tuple(q) for mid, q, _ in found if mid == marker_id), None)
        if wanted is None:
            return 3, ("obs-write: no live marker has this ID. Identity cannot be recovered from it: the request "
                       "may still be there under a renumbered ID; wait for the watcher's next event or ask in chat")
    copies = [(mid, q, c) for mid, q, c in found if tuple(q) == wanted]
    starts = [0] + [i + 1 for i, ch in enumerate(raw) if ch == "\n"]  # line n starts at starts[n]
    plans = []  # per copy: (mid, span, window, printed line range); sized from offsets before rendering
    scopes = {}  # one thread walk serves all its members
    for mid, _, c in copies:
        scope = targets.scope_of(raw, profile, c.span, scopes)
        rows = None
        if lines is not None:
            lo, hi = line_bounds(raw, scope)
            first, last = raw.count("\n", 0, lo), raw.count("\n", 0, hi)
            stop = min(len(starts), last + lines + 1)
            if stop - 1 > last and starts[stop - 1] == len(raw):
                stop -= 1  # the empty piece after a final newline is not a line
            rows = (first, last, max(0, first - lines), stop)
        window = compared = targets.window_of(raw, scope)
        if binding:  # the token's own window lengths (wider after renewal) decide `indistinguishable`;
            compared = (max(0, c.span[0] - binding["left"]), min(len(raw), c.span[1] + binding["right"]))
            window = (min(window[0], compared[0]), max(window[1], compared[1]))  # display covers both
        plans.append((mid, c.span, window, rows, compared))

    def extent(window, rows):
        lo, hi = max(0, window[0] - targets.EXCERPT_EXTRA), min(len(raw), window[1] + targets.EXCERPT_EXTRA)
        body = (starts[rows[3]] if rows[3] < len(starts) else len(raw)) - starts[rows[2]] if rows else 0
        return (hi - lo) + body
    size = sum(extent(window, rows) for _, _, window, rows, _ in plans)  # raw characters, before escaping
    if size <= targets.SHOW_LIMIT:
        shown = []
        for mid, span, window, rows, compared in plans:
            printed = [] if rows is None else [
                f"  {'>' if rows[0] <= n <= rows[1] else ' '}{n + 1:>4}| "
                + raw[starts[n]:(starts[n + 1] - 1 if n + 1 < len(starts) else len(raw))].rstrip("\r")
                for n in range(rows[2], rows[3])]
            shown.append((mid, span, targets.excerpt(raw, span, window), printed,
                          targets.sha(targets.excerpt(raw, span, compared))))
        size = sum(len(excerpt) + sum(len(row) + 1 for row in printed) for _, _, excerpt, printed, _ in shown)
    if size > targets.SHOW_LIMIT:
        noun = "copy" if len(copies) == 1 else "copies"
        return 3, f"show: too much output ({len(copies)} {noun}, {size} characters); answer in chat or ask"
    try:
        minted = targets.mint_many(raw, profile, path, [(q, c) for _, q, c in copies], lambda c: lines is not None)
    except targets.TargetError as e:
        return 4, f"obs-write: {refusal_message(e.code, e.detail)}"
    kind, text = wanted
    out = [f'{len(copies)} cop{"y" if len(copies) == 1 else "ies"} of [{kind}] "{text[:120]}"' + (
        "" if not token else "; the token still matches the copy marked same target" if same
        else "; the token no longer matches (see SKILL.md before choosing a copy)")]
    for (mid, span, excerpt, printed, compared_sha), (tok, reason) in zip(shown, minted):
        line_no = raw.count("\n", 0, span[0]) + 1
        column = span[0] - (raw.rfind("\n", 0, span[0]) + 1) + 1
        mark = (" same target" if same == span else " indistinguishable"
                if binding and compared_sha == binding["shown"] else "")
        witness = ""
        if tok and lines is not None and targets.spanning_touch(raw, line_bounds(raw, targets.scope_of(raw, profile, span, scopes))):
            witness = " (no line witness: markup spanning lines touches it; ask in chat before a prose edit)"
        out.append(f"copy {mid} L{line_no}:{column}{mark} " + (f"target {tok}{witness}" if tok else f"no target token ({NO_TOKEN.get(reason, reason)})"))
        out.append("  excerpt: " + excerpt)
        out.extend(printed)
    return 0, "\n".join(out)


EXAMPLES = """\
Examples (content on stdin; TOKEN is t plus 32 hex digits, from the event's writer line):
python3 ~/.claude/skills/co-edit/scripts/obs_write.py answer --file /abs/note.md --target TOKEN <<'CONTENT'
Answer text.
CONTENT
python3 ~/.claude/skills/co-edit/scripts/obs_write.py resolve --file /abs/note.md --target TOKEN   # the renew: token after answering
python3 ~/.claude/skills/co-edit/scripts/obs_write.py show --file /abs/note.md --target TOKEN --lines 0   # full line + line witness
python3 ~/.claude/skills/co-edit/scripts/obs_write.py suggest --file /abs/note.md --target TOKEN --old 'old words' --new 'new words'
python3 ~/.claude/skills/co-edit/scripts/obs_write.py suggest --file /abs/note.md --target TOKEN --scope highlight --new 'tighter'
python3 ~/.claude/skills/co-edit/scripts/obs_write.py suggest --file /abs/note.md --target TOKEN --scope mark --new 'shorter'   # revise Claude's own mark the comment is on
python3 ~/.claude/skills/co-edit/scripts/obs_write.py suggest --file /abs/note.md --target TOKEN --scope mark --withdraw
python3 ~/.claude/skills/co-edit/scripts/obs_write.py edit --file /abs/note.md --target TOKEN --scope line <<'CONTENT'
- [ ] the whole replacement line
CONTENT
python3 ~/.claude/skills/co-edit/scripts/obs_write.py show --file /abs/note.md --id 1a2b3c4d   # copies of an event's marker
python3 ~/.claude/skills/co-edit/scripts/obs_write.py tidy --file /abs/note.md --id 5e6f7a8b \\
  --expect-line 'The pilot begins{author="Claude">>CLAUDE(5e6f7a8b): agree<<} in Q3.'   # from a ~ tidy event
python3 ~/.claude/skills/co-edit/scripts/obs_write.py insert --file /abs/note.md --replace-anchor 'old words' \\
  --expect-line '- [ ] a line with old words in it' <<'CONTENT'
new words
CONTENT
python3 ~/.claude/skills/co-edit/scripts/obs_write.py append --file /abs/note.md <<'CONTENT'
A new paragraph.
CONTENT
python3 ~/.claude/skills/co-edit/scripts/obs_write.py log --file /abs/note.md --since 2026-09-25T08:00:00Z --limit 5
suggest --old, --scope highlight and line scopes need a token minted with the full line
shown: from an event whose line was not cut, or show --target TOKEN --lines 0.
--expect-line (insert, tidy) is line TEXT (no "14|" prefix), never a line number;
a replace anchor covering whole lines needs no --expect-line.
"""

WRITE_OPTIONS = {"allow_outside_vault", "wait_persist"}
COMMAND_OPTIONS = {
    "answer": {"target", "content"} | WRITE_OPTIONS,
    "edit": {"target", "scope", "content"} | WRITE_OPTIONS,
    "suggest": {"target", "old", "new", "scope", "withdraw"} | WRITE_OPTIONS,
    "resolve": {"target"} | WRITE_OPTIONS,
    "tidy": {"marker_id", "expect_line"} | WRITE_OPTIONS,
    "insert": {"after_anchor", "before_anchor", "replace_anchor", "content", "expect_line"} | WRITE_OPTIONS,
    "append": {"content"} | WRITE_OPTIONS,
    "show": {"marker_id", "target", "lines"},
    "log": {"since", "limit"},
}


def flag(name: str) -> str:
    return "--id" if name == "marker_id" else "--" + name.replace("_", "-")


class Parser(argparse.ArgumentParser):
    def error(self, message: str):
        self.exit(2, f"obs-write: error: {message}\n"
                     "usage: obs_write.py COMMAND --file PATH [options]; "
                     "-h lists every option with an example per command\n")


def main() -> None:
    started = time.monotonic()
    write_guard.utf8_streams()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # unwind: removes the payload file
    ap = Parser(description=__doc__, epilog=EXAMPLES, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=list(COMMAND_OPTIONS))
    ap.add_argument("--file", required=True, type=Path, metavar="PATH", help="absolute path of the note")
    ap.add_argument("--content", metavar="TEXT", help="answer/edit/insert/append: new text (default: stdin, one final newline removed)")
    ap.add_argument("--lines", type=int, metavar="N", help="show: print each copy's full line(s) plus N lines each side, and mint tokens that carry the line witness (needed for suggest --old, --scope highlight and line scopes)")
    ap.add_argument("--scope", choices=["line", "marker", "highlight", "mark"], help="edit: required, line = the whole containing line block, marker = the marker span; suggest: line = the line's prose, highlight = the text the comment's thread highlights, mark = Claude's own pending suggestion the comment's thread is attached to (revise its new side with --new, or --withdraw it)")
    ap.add_argument("--withdraw", action="store_true", help="suggest --scope mark: withdraw Claude's own pending suggestion, restoring the text as it was")
    ap.add_argument("--old", metavar="TEXT", help="suggest: unique old text on the marker's line")
    ap.add_argument("--new", metavar="TEXT", help="suggest: replacement text (empty means deletion)")
    ap.add_argument("--after-anchor", metavar="TEXT", help="insert: write after this exact, unique text")
    ap.add_argument("--before-anchor", metavar="TEXT", help="insert: write before this exact, unique text")
    ap.add_argument("--replace-anchor", metavar="TEXT", help="insert: replace this exact, unique text")
    ap.add_argument("--expect-line", metavar="TEXT", help="insert/tidy: exact current text of the whole line(s) containing the anchor or reply, as last read (not a line number); required for a replace anchor that is not whole lines")
    ap.add_argument("--target", metavar="TOKEN", help="answer/edit/suggest/resolve: the target token from the watcher event's writer line, a renew: line or show; show: list the current copies of that token's marker")
    ap.add_argument("--id", dest="marker_id", metavar="ID", help="show: list the copies of the marker with this ID; tidy: the reply ID a ~ tidy event lists")
    ap.add_argument("--allow-outside-vault", action="store_true", help="permit a file outside the configured vault")
    ap.add_argument("--wait-persist", action="store_true", help="after editor success wait 5s for disk evidence; success remains exit 0")
    ap.add_argument("--since", type=since_arg, metavar="ISO", help="log: inclusive ISO datetime with offset or Z")
    ap.add_argument("--limit", type=int, metavar="N", help="log: number of writes (default 20)")
    args = ap.parse_args()
    allowed = {"file", "command"} | COMMAND_OPTIONS[args.command]
    if args.command in ID_WRITE_COMMANDS and args.expect_line is not None:
        ap.error(f"expect-line-retired: {REFUSAL_HELP['expect-line-retired']}")
    if args.command in ID_WRITE_COMMANDS and args.marker_id is not None:
        ap.error(f"--id is retired for {args.command}: {REFUSAL_HELP['expect-line-retired']}")
    for name, value in vars(args).items():
        if name not in allowed and value is not None and value is not False:
            if name in ("old", "new") and "content" in allowed:
                ap.error(f"{flag(name)} belongs to suggest; {args.command} takes its new text via --content or stdin")
            accepted = ", ".join(sorted(flag(n) for n in allowed - {"file", "command"}))
            ap.error(f"{flag(name)} is not an option of {args.command}; it accepts {accepted}")
    if args.command in ID_WRITE_COMMANDS and not args.target:
        ap.error(f"{args.command} requires --target TOKEN (the watcher event's writer line, a renew: line, or show)")
    if args.command == "show" and (args.marker_id is None) == (args.target is None):
        ap.error("show takes exactly one of --target TOKEN and --id ID")
    if args.target is not None and not targets.TOKEN_RE.fullmatch(args.target):
        ap.error("--target is a token: t plus 32 hex digits, as the event, a renew: line or show prints it")
    if args.marker_id is not None and not ANSWER_ID_RE.fullmatch(args.marker_id):
        ap.error(f"--id must match {ANSWER_ID_RE.pattern}")
    if args.command == "tidy":
        if not args.marker_id:
            ap.error("tidy requires --id")
        if args.expect_line is None:
            ap.error("expect-line-required: tidy needs --expect-line, the exact text of the ~ tidy event's '>' line(s)")
    if args.command == "edit" and args.scope not in ("line", "marker"):
        ap.error("edit requires --scope line|marker")
    if args.command == "suggest":
        if args.withdraw and args.scope != "mark":
            ap.error("--withdraw belongs to suggest --scope mark")
        if args.scope == "mark" and (args.new is None) == (not args.withdraw):
            ap.error("suggest --scope mark takes exactly one of --new TEXT (revise) and --withdraw")
        if args.new is None and not args.withdraw:
            ap.error("suggest requires --new")
        if args.scope not in (None, "line", "highlight", "mark") or (args.scope and args.old is not None):
            ap.error("suggest accepts --old or --scope line|highlight|mark, exclusively")
        if args.old == "" or any("\n" in t or "\r" in t for t in (args.old or "", args.new or "")):
            ap.error("suggest requires single-line text and nonempty --old")
    if args.command == "insert":
        anchors = [a for a in (args.after_anchor, args.before_anchor, args.replace_anchor) if a is not None]
        if len(anchors) != 1 or not anchors[0]:
            ap.error("insert requires exactly one nonempty anchor")
        if args.expect_line is not None and anchors[0] not in args.expect_line:
            ap.error("--expect-line is the full text of the line(s) containing the anchor, so it must contain the anchor exactly")
    if args.lines is not None and args.lines < 0:
        ap.error("--lines must be >= 0")
    if args.limit is not None and args.limit < 1:
        ap.error("--limit must be >= 1")
    path = args.file = write_guard.real_path(args.file)
    profile = get_profile(args.file)
    if args.command in ("suggest", "tidy") and profile is not MARKDOWN:
        ap.error(f"{args.command} is Markdown-only; Typst and LaTeX do not support CriticMarkup")
    if args.command == "log":
        try:
            print_log(path, args.since, args.limit or 20)
        except (OSError, UnicodeError) as e:
            ap.exit(4, f"obs-write: journal read failed: {e}\n")
        return
    if args.command == "show":
        # The live editor text when the note is open in Obsidian: right after an editor write
        # disk lags until Obsidian saves, and a token minted from it would refuse the next write.
        rel = vault_relpath(path) if profile is MARKDOWN else None
        probe = leaf_state(rel) if rel is not None and not write_guard.sandboxed() else Probe("no-leaf", None, None)
        if probe.state in ("diverged", "error", "reading-dirty"):
            ap.exit(4, f"obs-write: show: the note's editor state is {probe.state}; retry in a moment "
                       "(diverged panes: see anchor-buffer-diverged)\n")
        try:
            snapshot = probe.text if probe.state in ("clean", "dirty") else path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as e:
            ap.exit(4, f"obs-write: {e}\n")
        code, text = show_copies(snapshot, path, profile, args.target, args.marker_id, args.lines)
        print(text, file=sys.stderr if code else sys.stdout)
        if code:
            sys.exit(code)
        return

    entry = {"cmd": args.command, "file": str(path), "marker_id": args.marker_id, "scope": ((args.scope or "substring") + ("-withdraw" if args.withdraw else "")) if args.command == "suggest" else args.scope, "acked": []}

    added_acks = set()
    notes: list[str] = []

    def finish(result, detail=None, code=0, *, message=None, **fields):
        if code and added_acks:
            try:
                rollback_acks(path, added_acks)
                added_acks.clear()
            except (OSError, UnicodeError) as e:
                detail = (detail or result) + f"; ack rollback failed: {e}"
                print(f"obs-write: WARNING: ack rollback failed: {e}", file=sys.stderr)
        journal({**entry, **fields, "result": result, "detail": detail,
                 "elapsed_ms": round((time.monotonic() - started) * 1000)})
        if code:
            print(f"obs-write: {message or refusal_message(result, detail)}", file=sys.stderr)
            sys.exit(code)
        print("\n".join(["ok", *notes]))

    def renew(renewed):
        """After a confirmed write: store the target's renewed binding, then name it."""
        if renewed is None:
            return
        try:
            notes[:] = [f"renew: {args.target} -> {targets.save(path, [renewed])[0]}"]
            entry["renewed"] = notes[0].rsplit(" ", 1)[1]
        except targets.TargetError as e:
            notes[:] = ["renew: unavailable (store error)"]
            entry["renewed"] = f"store-error: {e.detail or e.code}"

    def archived(entry):
        """After a confirmed resolve: copy the removed thread to the archive, warn on failure."""
        if "archive_block" in entry:
            entry["archive"] = write_archive(path, entry["archive_block"], args.allow_outside_vault)
            if entry["archive"] != "ok":
                print(f"obs-write: WARNING: resolved, but the archive copy {entry['archive']}; "
                      "the journal entry keeps it (archive_block)", file=sys.stderr)

    if not path.exists():
        finish("no-such-file", f"no such file: {path}", 4)
    rel = vault_relpath(path)
    if rel is None and not args.allow_outside_vault:
        finish("outside-vault-refused", f"outside vault ({VAULT_LABEL}); set vault in {CONFIG}, or pass --allow-outside-vault to override", 4)
    if profile is not MARKDOWN:
        rel = None  # Typst/LaTeX have no Markdown editor leaf; retain the disk gates.
    if rel is not None and write_guard.sandboxed():
        # Nothing journaled: the sandbox also denies the journal write.
        ap.exit(4, f"obs-write: sandboxed: {REFUSAL_HELP['sandboxed']}\n")
    if args.command in ("answer", "insert", "append", "edit"):
        args.content = (args.content if args.content is not None else sys.stdin.read()).removesuffix("\n")
    base_entry = dict(entry)
    try:
        for attempt in (1, 2):  # a keystroke inside the write window earns one re-gate
            entry.clear()
            entry.update(base_entry)  # no field of a drifted attempt leaks into the next one's record
            notes.clear()
            gate_started = time.monotonic()
            gate = wait_gates(path, rel, QUIESCENCE_S)
            entry["gate_ms"] = round((time.monotonic() - gate_started) * 1000)
            probe, entry["gate"] = gate
            if entry["gate"] == "timeout":
                finish("gate-timeout", gate_timeout_detail(probe), 2)
            if entry["gate"] == "panes":
                finish("ERR:anchor-buffer-diverged",
                       f"{probe.panes} editable panes, text differing for {PANES_PERSIST_S:g} s; "
                       "if Obsidian was in the background, retry once before asking the user", 3)
            if probe.state not in ("clean", "dirty", "no-leaf", "reading"):
                finish("buffer-state-unknown", "cannot determine buffer state", 4)
            editor = rel is not None and probe.state in ("clean", "dirty")
            before = probe.text if editor else path.read_text(encoding="utf-8")
            if before is None:
                finish("buffer-state-unknown", "missing gate snapshot", 4)
            edit = prepare_edit(before, args)
            old = before[edit.start:edit.stop]
            entry.update(mode=edit.mode, line=before.count("\n", 0, edit.start) + 1,
                         old=old[:4096], new=edit.insertion[:4096],
                         old_chars=len(old), new_chars=len(edit.insertion),
                         old_truncated=len(old) > 4096, new_truncated=len(edit.insertion) > 4096,
                         pre_fnv=fnv1a32(before), buffer_fnv=None,
                         surface="editor" if editor else "disk")
            new = apply_edit(before, edit)
            if args.command == "resolve":  # rebuilt per attempt from the snapshot actually written
                entry["archive_block"] = archive_block(before, edit, args.matched.marker, path, profile)
            renewed = None
            if args.command in ID_WRITE_COMMANDS:
                entry.update(marker_id=args.marker_id, target=args.target)
                renewed = renewal(before, edit, args, profile)
            elif args.command == "tidy":  # the next tidy on this line needs the line as it now reads
                bounds = line_bounds(new, (edit.start, edit.start))
                notes[:] = ["expect-line: " + new[slice(*bounds)]]
            if args.command in ("resolve", "edit"):
                entry["acked"] = sorted(removed_marker_ids(before, new, profile))
                try:
                    added_acks = add_acks(path, set(entry["acked"]))
                except (OSError, UnicodeError) as e:
                    finish("ack-prepare-failed", str(e), 4)
            if not editor:
                # The panel follows the active note, so only a reading-view pane can leave it here.
                busy = reply_guard(rel, before, edit.start) if rel is not None and probe.state == "reading" else None
                if busy:
                    finish(busy, busy, 3)
                ok, detail = file_write(path, before, new)
                if not ok:
                    finish("file-write-failed", detail, 4)
                archived(entry)
                renew(renewed)
                finish("ok", None if detail == "file-write-ok" else detail, confirmation="file-write", disk="landed")
                return
            guard = None
            if args.command in ID_WRITE_COMMANDS:  # the thread and the edit, apart
                guard = [thread_scope(before, args.matched.marker.span), (edit.start, edit.stop)]
            status, detail, fnv = eval_write_with_retry(rel, path, before, edit, args.command, args.marker_id, guard)
            if status in ("ok", "ok-exact", "ok-padded", "ok-landed"):
                # Renew only when the editor produced exactly the predicted note: a re-padded
                # table, or a neighbourhood-only confirmation, may differ from it.
                if status in ("ok", "ok-exact"):
                    renew(renewed)
                entry["refold"] = refold(rel, new)
                archived(entry)
                persistence = ("landed" if disk_landed_check(path, before, edit) else "pending") if args.wait_persist else "unchecked"
                finish("ok", None if detail == "ok" else detail,
                       confirmation="sentinel" if status in ("ok", "ok-padded") else "landed-check",
                       buffer_fnv=fnv or None, disk=persistence)
                return
            if status == "refused" and detail == "ERR:anchor-snapshot-drifted" and attempt == 1:
                rollback_acks(path, added_acks)
                added_acks = set()
                journal({**entry, "result": "snapshot-drift-retry", "detail": "buffer changed during the write; re-gating once"})
                continue
            if status == "refused":
                reply = detail.startswith("ERR:reply-in-progress") and "after transport recovery" not in detail
                finish(detail, detail, 3 if reply or "anchor" in detail
                       or detail in ("ERR:cursor-in-target", "ERR:pane-composing") else 4)
            if status == "applied":
                finish("eval-applied", detail, 4)
            finish("eval-" + status, detail, 4,
                   message="editor write unconfirmed; inspect the journal before retrying")
    except UnicodeError as e:
        finish("io-error", str(e), 4)
    except ValueError as e:
        code = str(e)  # expect-line-required is an argument error found after the read
        finish(code, getattr(e, "detail", None) or code,
               2 if code == "expect-line-required" else 4 if code == "target-store-error" else 3)
    except OSError as e:
        finish("io-error", str(e), 4)


if __name__ == "__main__":
    main()
