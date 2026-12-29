---
name: co-edit
description: Collaborative editing of long-form Markdown, Typst, or LaTeX in OMP or Claude Code. The user gives instructions through chat and annotation markers; the assistant answers and edits in context. Markdown prose changes use CriticMarkup by default; sidecar notes are opt-in. Use for "co-edit this", "watch this file", "draft alongside me", "monitor for my comments", or sustained annotation-driven drafting. Skip short messages, source code, and one-shot copy-editing.
---

# Co-edit

Work in the main document by default, with one watcher. Markers and chat are both command channels. Markdown in Obsidian gets tracked prose changes and adjacent answers; Typst, LaTeX, and other editors use the saved-and-paused path described under Writer reference.

## Harness integration

This is one shared workflow, usable with OMP or with Claude Code. "Claude" below names the assistant role, not a required model. Keep the `CLAUDE(id)` answer marker unchanged: it is a reserved protocol identifier that prevents feedback loops.

- **OMP:** load with `read("skill://co-edit")` or invoke `/skill:co-edit <file>`. Use `monitor` for event-driven watchers, `ask` for discrete choices, and `task`/`hub` for delegated work. `AskUserQuestion` references below mean OMP's `ask` here. A supervised `hub` process alone is not a replacement for monitor output waking the agent.
- **Claude Code:** `/co-edit <file>`, `Monitor`, `AskUserQuestion`, and `Agent`/`SendMessage` are the corresponding surfaces.
- Resolve bundled `scripts/` relative to this skill's directory. The existing `~/.claude/skills/co-edit/` commands below refer to shared local Python scripts; they do not launch Claude Code or require a Claude model.
- Start watchers only in the session owning the co-edit loop. Subagents may research or draft, but the owner alone writes to the watched documents. Keep one co-edit owner per target file.

## Settings

`~/.config/co-edit/config.toml` (or the file named by `$COEDIT_CONFIG`) holds the user's `vault` (the Obsidian vault folder) and `name` (used in the marker examples the watcher prints; markers with any name work). If `~/.config/co-edit/local.md` exists, read it once per session: it holds the user's own additions to this file, such as shortcuts, style guides and project rules. Examples below use the name `robin`.

## Session lifecycle

1. Identify the target from the user's request or the current document context; ask only if the target remains unclear. Open a Markdown vault note in Obsidian. Do not open `.typ` or `.tex` targets there.
2. List this session's monitors, avoid duplicate watchers on the same path, and start the main-file watcher through the harness monitor. Use `--poll 1 --settle 1` for Obsidian Markdown. Start no sidecar watcher unless the user has requested the sidecar. Wait for each requested watcher's startup banner before announcing readiness.
3. On startup or resume, reconcile the initial markers against successful writes in `log --file`. The banner counts answered requests without listing them (a same-ID `CLAUDE(id)` answer right after the marker, or a Claude reply anywhere later in a CriticMarkup comment's thread; for the user's tracked change, a reply in its thread naming an ID of that same text, any copy's, so a mark the user revised after Claude's reply is open again); an answer does not prove a command part was done, so check the journal, and read the note itself when an omitted answered marker may hold an unfinished command. Read an existing sidecar if needed to recover prior work, without automatically enabling it. Skip represented work; inspect uncertain partial results before continuing. Each listed request ends in its target token, minted from the startup snapshot: use it for the first write to that request. It carries no line witness (the listing prints no lines), so for a prose edit there first run `show --target TOKEN --lines 0` and take the `same target` copy's token. A journaled suggestion means the suggestion was placed, not accepted. Check each part of a mixed request: an adjacent answer does not prove the edit succeeded, and a journaled edit does not prove the question was answered.
4. Announce the watched file, outstanding work, and any PAUSE state in one message: "Watching `<file>`; edits are tracked, answers stay beside questions. N requests pending. Sidecar only on request." State the saved-and-paused write path instead for non-Obsidian targets.

A startup listing is reconciliation data, not delivery of new work. If the watcher boots held, do not execute newly discovered requests until PAUSE is removed. Work received before the hold remains authorized unless the user deferred it.

Keep the owner available for the co-edit loop. Handle a marker pasted into chat as the same request, not a second job. If work will take time, give one short batch acknowledgement naming what is pending; do not let open requests disappear behind unrelated work.

When work moves to another file, stop the old watchers unless the user asked to keep those files watched. On "stop co-edit", stop all owned co-edit monitors and report the files no longer watched. Preserve documents, archives, and the write journal. Retire this session's private diagnostic directory only after its watchers stop and no failure needs inspection. Resume by checking monitor liveness and reconciling again.

## Authorization and response loop

**Channels and scope.** A command or critique authorizes work on the attached line, bullet, or paragraph, or the span it explicitly names. Chat can name the same scope without a marker. For "I edited this, take a look", read the changed section and compare with the previous view when available. Do not extend a local request into a document-wide sweep. For a markerless review request, give the requested assessment and place concrete edit suggestions in the named scope. For a requested in-file note without a marker, use guarded `insert` with a plain `<!-- CLAUDE-NOTE: ... -->` comment; do not invent a request marker or ID.

**Policies.** Follow scoped style, channel, and direct-write instructions until the user changes them. Acknowledge a policy once, honor later corrections, and list current policies on request. "Live" or "in the main file" selects the working surface; it does not by itself request untracked prose changes.

**Write shape.** Use CriticMarkup for Markdown prose changes, including revisions to Claude-drafted text and added links, citations, and supporting details. Write plain prose for an explicit request to draft or fill an identified new passage, such as "draft section X" or "fill in the takeaways," or when the user requests direct application. Answers and explanatory comments are plain comments.

**Ownership and voice.** Treat text as the user's unless Claude wrote it this session or the user identified it as Claude-drafted; the structural-deletion rule follows that ownership. When the user asks to keep their wording alongside an alternative, insert the alternative beside it; do not propose replacing the original. Before drafting on the user's behalf, read any style guide their `local.md` names, preserve wording that already works, and follow the user's stated style and output budget.

**Questions.** When the user comments on Claude's own pending suggestion ("too detailed?"), revise that suggestion in place with `suggest --target TOKEN --scope mark --new TEXT` (or `--withdraw` it), never ask the user to reject it first. Answer beside the question with `answer --target` (the event's token); research when the question needs it. When an answer produces concrete replacement or addition text within the request's scope, place it as a tracked suggestion in the same pass rather than waiting for another apply instruction; place it before the answer when both go on the same line, because `suggest --scope line` refuses a line that already carries another comment, and a suggestion inserted after an answered comment (neither `--old` nor `--scope`) would sit between the comment and its answer and split the thread; prefer `--old` or `--scope highlight` there.

**Commands.** Execute commands and critiques at their scope; placing the requested tracked change counts as execution, while acceptance remains the user's choice. Consume the command marker with `resolve` once the work succeeds and leave no other in-document trace; the write journal and the per-note archive are the log. For a CriticMarkup comment this removes the whole thread, so first make sure no reply in it holds an open request. A marker containing both a command and a question is executed and answered adjacent, and retained.

**User suggestions.** The user's own tracked changes (`{++…++}`, `{--…--}`, `{~~old~>new~~}` not stamped `author="Claude"`) are requests for feedback: react to each with `answer` beside it, briefly agreeing, or giving a refinement or a concern. Put a refinement's wording in the answer; never accept, reject or rewrite the user's mark (`edit`, `suggest` and `resolve` refuse `tracked-change-is-users` on it). The user edits untracked when they want no feedback. A mark that disappears was accepted, rejected or withdrawn: it settles quietly and needs no reply. Accepting or rejecting replaces only the mark, so Claude's reply to it would stay behind: the watcher then emits `~ tidy` (format under Watcher reference); run `tidy --id REPLY --expect-line` for each listed reply, in order, using each `ok`'s `expect-line:` for the next one on the same line, and send nothing. `no-orphaned-reply` (the mark came back, the reply is gone) and `reply-not-as-written` (the user edited the reply) mean leave it: drop it, send nothing. Tidy nothing else; replies orphaned by a deleted comment stay.

**Choices and deletions.** Before a structural deletion of the user's text, ask one AskUserQuestion with the exact resulting text in preview. This includes removing a section or substantive block as part of a restructure, even during a sweep. Use the same one-question pattern for a genuine choice among variants. State whether the selected result will be tracked or applied directly; the pick authorizes that result. Do not ask again for a result already approved through such a preview. Use ordinary chat for open-ended clarification.

**Deferred work.** Leave self-notes and explicitly deferred claims for later; do not turn them into research tasks. An explicit request to verify is actionable regardless of its prefix. A completion note may indicate that the user has finished editing a region; it does not authorize extra changes.

**Recommendation ledger.** Put recommendations not yet placed in the document on a numbered chat ledger with their scope and proposed change. Keep the numbers stable and mark completed items. "Apply all" lands the outstanding ledger using the current write-shape policy; "apply all directly" authorizes plain writes. Do not silently include new recommendations. Handle unresolved choices or structural-deletion previews separately and complete the independent authorized items.

**Removal and reporting.** Marker removal alone means resolved or deleted, never acceptance of a suggestion. Removal and acknowledgement events need no reply; send nothing (a user suggestion's removal does not even emit one). On a `* duplicates` event (identical requests; format under Watcher reference), work each `open` copy at its own ID and `>` line and drop pending work on that text that no listed copy still needs; `answered` only means a Claude reply exists, not that a requested edit was placed, so check a command copy against `log --file`. After a plain removal event, `marker-id-missing` on that request means it was withdrawn: do not retry and send nothing. Leave other orphaned answers unless cleanup is authorized. After a batch, send one line such as "Answered 2 questions, placed 3 tracked edits; 1 choice pending." Do not echo answers in chat. Do not narrate idle waiting or append routine invitations to authorize work already covered by these rules.

## Optional sidecar

Create `<file>.notes.md` and start its watcher only when the user asks to use it for variants, long research, or an archive of its own entries. Resolved requests need no sidecar: `resolve` archives them to `<file>.coedit-archive.md` (see its command row); that writer-only, unwatched file does not replace the sidecar's `## Applied`/`## Archived` sections, which hold sidecar entries. Length alone does not trigger a sidecar. Without that request, keep the useful answer in the main document and continue substantial discussion in chat.

Use `## Active` for pending work, `## Applied YYYY-MM-DD` for work placed in the main document, and `## Archived YYYY-MM-DD` for other closed material. Each entry has a short heading and one `**Anchor:**` line containing the verbatim source marker line, or `No anchor; cross-cutting`. These anchor lines are excluded from watcher events. Add variants or sources only when the work needs them.

The sidecar is bidirectional. Read the user's current wording before using an entry; the user's edits are authoritative. A selection in chat, the main document, or the sidecar has the same force. The sidecar does not add an approval step or change the tracked-change default.

Use guarded writer operations for the sidecar too. Archive completed entries without copying consumed command markers into the archive. Preserve an archive copy before removing its active entry; if interrupted, reconcile the duplicate and journal without replaying the main-file write. Existing archives remain intact. Watch the sidecar with both archive-heading exclusions.

## Pause mechanism

**Pause notifications: silence the watcher via an inline PAUSE marker** (no Claude involvement): drop a `<!-- PAUSE(robin): ... -->` marker anywhere in the file. The watcher recognizes `PAUSE` as a control prefix (not user content): while a PAUSE marker is present, the watcher keeps tracking marker state internally but does not emit events. When the PAUSE marker is removed (editor undo, manual delete), running removal graces end at once (see Removal grace) and the other accumulated deltas flush as one batch once the marker set is stable and the cursor guard does not hold.

The marker text is intentionally self-explanatory so any agent reading the file understands the protocol. The canonical form:

```
<!-- PAUSE(robin): co-edit watcher held; markers added while this comment is
     present will not surface to Claude; remove this comment to flush queued
     markers as one batch. (Mechanism: ~/.claude/skills/co-edit/SKILL.md) -->
```

Each watcher tracks its own file's PAUSE state independently.

In a `.typ` file the PAUSE marker is a `//` line comment instead (`// PAUSE(robin): ...`), and in a `.tex` file a `%` one, `% PAUSE(robin): ...`; the startup banner prints the exact form the running profile expects. PAUSE never needs a sign-off in any format.

The watcher's startup banner shows whether it booted into held mode (`PAUSE present` and `booting held`), so a fresh Claude session resuming the watcher correctly reflects pre-existing pause state.

Use when: Claude is working on something else and you want to drop markers without each one pinging. Or you want to batch up a session's worth of annotations and surface them all at once.

PAUSE controls watcher notifications, not authorization or work already received. Honor an ordinary chat instruction to stop or defer writing within its stated scope; no separate apply-control protocol is needed.

## Markers

Annotation comments in the watched file's comment syntax: `<!-- TYPE(robin): text -->` in Markdown, `// TYPE(robin): text ;;` in `.typ`, `% TYPE(robin): text ;;` in `.tex`. **The classifier reads the comment content for routing; the type prefix is the user's organizational tag, not a routing signal.** Don't dispatch a research subagent just because a marker is prefixed `QUESTION`; read what it actually says.

The watcher matches any uppercase prefix by default; `--prefixes` restricts the list. `CLAUDE` (Claude's own answers, `<!-- CLAUDE(id): ... -->`) and the whole `CLAUDE-*`/`CLAUDE_*` family (`<!-- CLAUDE-NOTE: ... -->`) are reserved: they produce neither events nor near-miss diagnostics. Other uppercase authorless comments (`<!-- NOTE: ... -->`) do not emit but show up as `no-author` near-misses on stderr.

### CriticMarkup comments (Markdown)

- **Default channel in Obsidian.** For Markdown notes in Obsidian, requests are CriticMarkup comments; the prefixed-marker protocol (`<!-- TYPE(robin): … -->`, and its `//`/`%` carriers in Typst/LaTeX) stays fully supported for PAUSE, Typst/LaTeX, editors outside Obsidian, and by the user's choice.
- **Plugin settings** (the user sets them in Settings > Track Changes; never edit `.obsidian` files): "Your name" = their name, so their marks show by name rather than "You" (the parser treats any author other than Claude as the user). Under "Finalize for publish: defaults", Deletions = "Accept (remove)" and Substitutions = "Accept (use new)", so Finalize keeps tracked changes instead of rejecting them; additions already default to accept.
- Markdown prose changes use `{++insert++}`, `{--delete--}`, or `{~~old~>new~~}` by default. `{==highlight==}` marks text for attention. Keep explanatory comments adjacent to suggestions, not inside them; use `suggest --target` when the change is marker-relative.
- Claude's suggestions carry the plugin's stamp, `{author="Claude" date="YYYY-MM-DD"~~old~>new~~}` (local date), so the review panel shows them as Claude's. Marks of every kind count with or without such attributes, `{=+…+=}` (the plugin's AI-added text) included: `suggest` never nests inside or overlaps them.
- **Obsidian entry points (Track Changes 2.3.0 or later).** The plugin's `insert-comment` command is the request entry: it inserts a dated comment, wrapping a selection in a highlight first. Its substitution, deletion and insertion commands make tracked changes, which summon Claude's reaction (see User suggestions); highlight summons nothing. The user can bind hotkeys to them in Obsidian. The plugin refuses marks that overlap other marks, sit in code, or span blocks or table rows.
- The user can type `{>>request<<}` or use Track Changes' comment/reply UI. Metadata such as `{date="2026-09-17">>request<<}` is supported. Nonempty comments become `CRITIC` markers (include `CRITIC` if using `--prefixes`); a complete HTML marker wrapped inside one retains its legacy type/id. Plain critic prose does not control PAUSE; use the existing explicit PAUSE marker.
- Every CriticMarkup answer must start with `CLAUDE(id):`; canonical output is `{author="Claude">>CLAUDE(id): answer<<}`. Both that prefix (case-insensitive) and explicit `author="Claude"` suppress events. Other metadata is excluded from identity; unattributed comments are assumed to be the user's. Reconcile pre-existing, unlabelled assistant comments and marks (suggestions without an `author="Claude"` stamp) before enabling this parser; do not triage them as new user requests.
- Critic answers stay adjacent on the same line; the writer flattens their whitespace and replaces delimiter characters with plain substitutes.
- **Tables.** In a table row, requests are CriticMarkup comments, never HTML markers (an HTML comment breaks the table in Obsidian). The writer keeps answers and suggestions inside the comment's own cell: answers (HTML too) are flattened onto the row, and unescaped `|` in answers and `--new` becomes `\|`, `[[a|b]]` aliases included. `suggest --scope line` refuses on a table row (`suggestion-table-row`), `--old` outside the comment's cell refuses (`suggestion-crosses-cell`), and text that would split or create a `\|` escape refuses (`suggestion-table-escape`). While the user's cursor sits in the table row being written, the write refuses `cursor-in-target`, even with Obsidian in the background (Live Preview's cell editor rewrites that row in steps); retry once they move on, and if the cursor stays there, ask them to click elsewhere. A table the editor re-pads during a write still counts as success. Only rows with outer pipes count as table rows; tables without them are unsupported. `edit` and `insert` write the given text verbatim, so table structure there is the caller's responsibility.
- The user's reply is another adjacent comment, with zero or more spaces/tabs between comments, never nested. The plugin's Reply button already does this. Each user reply gets its own event/id (identical replies are reported as a group); thread association comes from adjacent source context, not a new event field. On startup, a request with a Claude reply later in its thread has its question represented; reconcile each requested part before triaging initial events.
- After `suggest --scope highlight` the plugin no longer links the comment to a highlight; the comment stays adjacent to the suggestion. A target token covers the whole thread, whatever lines it spans.
- The user's tracked changes emit events as types `[++]`, `[--]` and `[~~]` (text `old~>new`); highlights, `{=+…+=}` and marks stamped `author="Claude"` emit none, nor does a mark inside a comment. A complete comment inside the user's mark is opaque to the mark, fires on its own and stays out of the mark's identity, so answering it keeps the mark's ID. A mark's text keeps its whitespace, so `{++ ++}` is a change. Rewrap/date-only edits preserve comment IDs; text edits emit events as described under Watcher reference.

### Profile reference

The watcher dispatches marker syntax, quoted-span exclusions, and heading grammar per file format (`scripts/profiles.py`). One row per profile:

| Extension(s) | Marker example | PAUSE line | Composition guard | Write path |
| --- | --- | --- | --- | --- |
| `.md`, `.markdown` (and any unrecognized extension) | `<!-- TODO(robin): text -->` | `<!-- PAUSE(robin): ... -->` | Obsidian cursor guard when available; sign-off off by default | Guarded Obsidian writes with CriticMarkup for Markdown vault notes; otherwise saved-and-paused disk writes |
| `.typ` | `// TODO(robin): text ;;` | `// PAUSE(robin): ...` | Sign-off on by default; no Obsidian cursor guard | Chat-authorized, saved-and-paused disk writes; no CriticMarkup |
| `.tex` | `% TODO(robin): text ;;` | `% PAUSE(robin): ...` | Sign-off on by default; no Obsidian cursor guard | Chat-authorized, saved-and-paused disk writes; no CriticMarkup |

**The sidecar file is always `.md`** (`brief.md.notes.md`, `paper.typ.notes.md`, `paper.tex.notes.md`), watched with the markdown profile, so its markers are always the Markdown `<!-- TYPE(robin): ... -->` form whatever the main file's format.

### Typst files (`.typ`)

- Markers fire anywhere on a line, including inside block comments and raw blocks; carrier and heading grammar are in `scripts/README.md`.

### LaTeX files (`.tex`)

- Markers fire anywhere on a line, including inside verbatim environments; `\%` is not a comment. Carrier, verbatim and heading grammar are in `scripts/README.md`.

**Overleaf-hosted projects:** local watchers see changes only after a pull, not while the user types on Overleaf. State that this is batch review, follow the project's sync rules, and reconcile after pulling. Apply chat-authorized changes during a saved-and-paused editing window, then synchronize through the project's prescribed push workflow.

## Writer reference

Use `scripts/obs_write.py` for all Obsidian main-file and sidecar writes. Its live-buffer, snapshot, and anchor checks preserve concurrent human edits; missing or unreachable Obsidian does not authorize bypassing them.

### Commands

All commands take `--file <absolute-path>`. Marker-relative writes take the target token from the event's writer line (or a `renew:` line or `show`), never an ID.

| Command | Use |
| --- | --- |
| `answer --target TOKEN` | Keep the question and add a canonical `CLAUDE(id)` answer from stdin, labelled with the marker's current ID. An HTML marker that exactly occupies its line block gets the answer on the next line; any other HTML or CriticMarkup marker, and the user's tracked change, gets it immediately after the marker. |
| `edit --target TOKEN --scope line\|marker` | Make an authorized direct edit to the explicit scope, with content on stdin. `marker` targets the marker span; `line` needs a token with the line witness (Safety and recovery). |
| `suggest --target TOKEN [--old TEXT \| --scope line\|highlight] --new TEXT` | Place a CriticMarkup insertion, deletion, or replacement: `--old` names a unique prose substring on the marker's line, `--scope line` replaces that line's prose, `--scope highlight` replaces the text the comment's thread highlights (`{==span==}{>>request<<}`, spaces/tabs between; refuses `no-highlight-anchor` without one), and omitting all three inserts after the marker. `--old`, `--scope line` and `--scope highlight` need a token with the line witness. `--scope mark` acts on Claude's own pending suggestion that the comment's thread is attached to (an insertion, deletion or substitution stamped `author="Claude"` directly before the comment): `--new TEXT` replaces its new side, keeping its stamp and old side (empty TEXT turns a substitution into a deletion), and `--withdraw` restores the text as it was; it needs no line witness, refuses `tracked-change-is-users` on the user's mark and `no-claude-mark` when there is none. Arguments are single-line; an empty `--new` deletes. Text quoted inside comments or tracked changes never matches. |
| `tidy --id REPLY --expect-line TEXT` | Remove Claude's own reply to a suggestion the user settled, as a `~ tidy` event lists it: exactly the reply's span, so whitespace the user accepted stays. Re-checked on the current text: the reply must name REPLY, sit on the expected line (compared exactly), not be quoted or nested in another comment, and no longer follow a complete mark, with no unclosed mark opener before it in its paragraph; and it must be byte-identical to the answer the writer journaled (a reply the user edited stays); otherwise it refuses (`no-orphaned-reply`, `reply-not-as-written`, `orphaned-reply-ambiguous`, `expect-line-mismatch`). Markdown only. |
| `resolve --target TOKEN` | Consume completed work without an in-document trace. A CriticMarkup comment takes its whole thread (comments joined to it by spaces/tabs, Claude's answers and the user's replies included) and unwraps the root's highlight, like the plugin's "Delete thread" plus the writer's whitespace cleanup (a line left empty is removed, so a paragraph is never split); use it only when every request in the thread is done. HTML, Typst and LaTeX markers go alone. A readable record (time, file, line, highlighted span, each comment with its author, the line as it stood) is appended to `<file>.coedit-archive.md`, created on first use; best effort: a failure warns, keeps the resolve, and leaves the block in the journal as `archive_block`. Never use it to accept a prose suggestion. |
| `show --target TOKEN \| --id ID [--lines N]` | List every live copy of the marker's type and text: current ID, `L<line>:<column>`, an `excerpt:` (JSON `[before, source, after]` over the copy's window plus 40 characters each side) and a fresh token. `--target` marks the copy the token still matches `same target` and, if it no longer matches, copies that look exactly as the target did `indistinguishable`. `--lines N` also prints each copy's full line(s) plus N lines each side and mints tokens with the line witness. Over 200,000 characters of output it refuses. |
| `insert --replace-anchor\|--after-anchor\|--before-anchor TEXT [--expect-line TEXT]` | Write against a hand-built exact anchor, including markerless chat requests. Pass content on stdin, with CriticMarkup when required by the write-shape rule. `--expect-line` is the exact current text of the line(s) containing the anchor, never a line number; a replace anchor that is not whole lines requires it. |
| `append` | Append authorized content from stdin; the same tracked-change rule applies. |
| `log --file FILE [--since ISO] [--limit N]` | Show the latest outcomes for the file (default 20, oldest first), refusals and uncertain writes included, with old span, new span, line, and marker ID. `--since` needs an offset or Z; long spans are marked truncated. |

Token-addressed commands work for `.md`, `.typ` and `.tex` (`suggest` is Markdown only), using extension profiles and their default sign-off (`;;` for Typst/LaTeX); a custom watcher `--signoff` symbol, sign-off override or closed `--prefixes` list is outside this interface, so use hand-built anchors instead. On the user's tracked change only `answer` works; `edit`, `suggest` and `resolve` refuse `tracked-change-is-users`. `suggest` retains the request marker; `edit` replaces exactly the supplied scope with the supplied content and acknowledges any marker that disappears. Call `resolve` after successful command work when the marker is still present, except for mixed question/command markers, which remain. Whole-line suggestions keep the marker adjacent outside the tracked block. `edit --scope line` replaces the whole containing line block and accepts multiline content.

Act from the event's full context. Do not routinely call `show` before a token-addressed write. After a `-`/`+` pair, use the new `+` event's token and context; discard work based on the old request where its meaning changed.

### Invocation

The Obsidian CLI cannot run inside a sandbox. In Claude Code, a hook runs a Bash call outside the sandbox when every command in it is `python3` running the bundled writer or watcher (its path written out, or a short uppercase variable such as `$W` assigned at the start of the call, before any command), `cd`, a variable assignment, or `echo`, joined by `;`, `&&` or newlines, with content from a quoted heredoc: no pipes, `$(...)`, backticks, file redirections or other programs. Set `dangerouslyDisableSandbox: true` on these calls yourself: when the hook has to add it, auto mode's classifier review no longer covers the call and the user gets a prompt. Give each writer call its own Bash call; a writer that still finds itself sandboxed exits 4 with `sandboxed`. Pass plain argv with content on stdin through a quoted heredoc; use short spans on argv for `suggest --old/--new`. Escape a single quote inside single-quoted argv by closing the quote, inserting `"'"`, and reopening it, as in `'user'"'"'s wording'`. Do not create per-edit helper files or shell arrays.

```bash
python3 ~/.claude/skills/co-edit/scripts/obs_write.py answer \
    --file '/absolute/path/note.md' --target 'TOKEN_FROM_THE_EVENT' <<'CONTENT'
Answer text.
CONTENT
python3 ~/.claude/skills/co-edit/scripts/obs_write.py insert --file '/absolute/path/note.md' \
    --replace-anchor 'old words' --expect-line '- [ ] a line with old words in it' <<'CONTENT'
new words
CONTENT
```

`python3 ~/.claude/skills/co-edit/scripts/obs_write.py -h` lists every option with an example per command.

### Safety and recovery

ID writes (`answer`, `edit`, `suggest`, `resolve`) take `--target TOKEN`, never an ID or line text. The event's writer line carries the token. It pins the marker by its thread (highlight, comment, replies and answers joined by spaces/tabs; for a tracked change, the change and the comments joined to it) plus the 20 raw characters on each side, newlines included, which occurred exactly once in the note when it was shown. A write lands only if that text still occurs exactly once and a full-note parse finds a live marker of the same type and text at the same place in it, so the user can keep annotating elsewhere, on the same long line too, while Claude answers. IDs count occurrences and move when an identical comment is added or deleted; tokens do not. Edits that replace prose or search the line (`suggest --old`, `--scope highlight`, `edit` and `suggest --scope line`) also need the line witness: the full line(s) unchanged since they were shown in full, by an event whose line was not cut at 2,000 characters or by `show --target TOKEN --lines 0`. Where markup spanning lines touches the line, no token carries the witness (rereading does not help): ask in chat instead. A marker whose 20-character surroundings equal another copy's gets no token (`no target token (identical surroundings)`): answer in chat or ask which copy.

A target refusal (`target-changed`, `target-line-changed`) writes nothing and prints no replacement token. Run `show --target TOKEN`. A copy listed `same target` is the target; take its fresh token (with `--lines 0` when the edit needs the line witness). Otherwise choose a copy only if the difference between the event you acted on and the copy's current surroundings is visible and is a user edit near the request; never choose by ID, column or order, and a sole surviving copy proves nothing by itself. A copy marked `indistinguishable`, several fitting copies, or none fitting (the request was edited or deleted) means stop: ask in chat or wait for the watcher's next event. `show --id ID` serves events from a watcher without tokens; it has no history to compare, so the same rule applies, with extra care. `target-unknown` (token from another note, mistyped, or pruned after 14 days) also goes through `show --id`. Residual risk: another identical comment that comes to sit in exactly the target's old surroundings, thread included, takes the token.

During an ID write a focused cursor or selection strictly inside the thread refuses `cursor-in-target`; a cursor right after the thread does not, so the answer lands after it. Any write also refuses `reply-in-progress` (exit 3, nothing written) while a Reply or Comment box in the Track Changes review panel for the note is focused in the window in front, or holds text and the edit starts before the end of that box's thread root or suggestion: the plugin rebuilds the panel on every save, dropping the box's focus and any draft whose offset shifts. For a note open only in reading view this check is best effort: if Obsidian does not answer it, the write goes ahead. Say in chat that a write is waiting on the open reply (the refusal names its line and quotes the first words of its comment or suggestion when known) and retry once the user has sent or cleared it and clicked out; a draft above the edit does not block. Obsidian's Live Preview table editor re-pads a table while the cursor is in it; a token whose window includes re-padded cells refuses, and `show` gives a fresh one. For a hand-built anchor, supply `--expect-line` with the complete current line or lines from a fresh read: the line text without its `14|` context prefix, never a line number, compared exactly. It is required when a replace anchor is not whole lines; a whole-line replace anchor already carries the check. Anchors must match exactly and uniquely; never fuzzy-match. The legacy `insert --replace-anchor` path requires a whole-line anchor for multiline replacement.

Run dependent writes sequentially. Consume a command marker only after its requested edit or suggestion succeeds; if cleanup fails, retry cleanup after reconciliation, not the edit.

Trust exit-0 `ok`: the writer confirmed the write. When an ID write keeps the target and its edit stayed inside the target's window (an answer, a suggestion inserted right after the marker), `ok` is followed by `renew: OLD -> NEW`: use NEW for the next write to the same marker (answer, then resolve). No `renew:` line means that marker's next write needs `show` first. `renew: unavailable (store error)` means the write happened but no renewed token was stored. Tokens of other markers stay valid while the write left their windows untouched; one that refuses gets a fresh token from `show`. Do not reread to check for duplicates or wait for disk persistence after success. Use `log --file` for an audit or interrupted-work recovery, not after every write. `--wait-persist` is a diagnostic that waits five seconds for disk evidence after an editor write; it does not change a confirmed success.

Every refusal prints its code with the cause and next step. Exit 2 means invalid arguments or a gate timeout. Exit 3 means a target, snapshot, or cursor refusal: refresh only the affected context and reconcile before retrying (a keystroke inside the write window is already retried once by the writer). Exit 4 means an I/O failure, an unavailable editor, or an uncertain write: inspect the diagnostic, the live buffer and the journal before any further write; `eval-applied` means the edit is in the editor but Obsidian's save or sync did not finish, so never retry it. Disk alone cannot decide whether a write landed while the file is open in an editor. Never bypass the gates; `OBS_WRITE_NO_WAIT` is for tests. A note open in several Obsidian panes is fine while their text matches; not-yet-loaded tabs are ignored, and a note open only in reading view is written like a closed note. Editable panes whose text keeps differing refuse within about 3 s (`anchor-buffer-diverged`, exit 3): do not pick a side; relay the message: the user saves anything needed from the pane they will close outside the note first, because pasting into the note syncs over the other panes.

Retain successful partial progress and report any conflict. A batch is not a transaction. Do not replay successful writes after a later failure. Never write a watched note with shell redirection, a heredoc into the file, or the Write/Edit tools (a heredoc as the guarded writer's stdin is the intended path); Obsidian reloads from disk and unsaved typing is lost. While a watcher runs, a hook (`scripts/write_guard.py`) denies such writes to its note. Whole-file replacement of a note the user may be editing is forbidden; a necessary whole-file operation requires the user to save and stop editing, followed by an immediate fresh read.

Run sweeps only while the user is not typing in the affected region. For document-wide Markdown footnote renumbering, obtain a saved-and-paused window and preserve the user's additions. Typst and LaTeX number their own footnotes.

### Typst, LaTeX, and other editors

`.typ` and `.tex` targets are not edited in Obsidian and must never receive CriticMarkup. Markers still carry requests; use ID-addressed commands once the user authorizes direct disk writes there, individually or through a scoped chat policy. Reply with `answer` (a `// CLAUDE(id): ...` or `% CLAUDE(id): ...` line of its own); never append a reply after the user's `;;` on the same line. `answer` refuses a marker inside a raw, verbatim or fenced region (`answer-inside-literal`); answer such a marker in chat. A sidecar is available on request, not required.

Before any write to a target whose editor buffer the wrapper cannot inspect, have the user save and pause editing, then read the affected text fresh and use the exact anchored disk path. Use `--allow-outside-vault` only for a target outside the vault (every file is, when no vault is configured). Sign-off protects marker composition, not unsaved prose. Do not promise editor undo or live-buffer safety. After a successful authorized command write, consume its marker through the same guarded disk path; question markers remain. A Markdown sidecar in Obsidian still uses the normal Markdown rules.

## Watcher reference

The bundled `scripts/watch_markers.py` polls the saved file for annotation comments and emits marker deltas through the composition and removal gates described below. Invocation:

```bash
python3 ~/.claude/skills/co-edit/scripts/watch_markers.py <file> \
    --poll 1 --settle 1 \
    [--prefixes COMMA,LIST] [--debounce 15] \
    [--cursor-guard auto|on|off] [--profile markdown|typst|latex] \
    [--require-signoff | --no-require-signoff] [--signoff ';;'] \
    [--context 2] [--removal-grace 30] \
    [--ignore-under-heading "## Applied"] [--ignore-under-heading "## Archived"]
```

`--poll 1 --settle 1` is the recommended Obsidian preset. Keep the cursor guard enabled and retain the full debounce fallback when no positive cursor signal is available.

Behavior:

- **Heading exclusions**: use `--ignore-under-heading "## Applied" --ignore-under-heading "## Archived"` for sidecar archives. An optional Markdown `#` prefix is stripped; the flag matches case-sensitively at any heading level when the comment-stripped title equals the flag or starts with it followed by whitespace, so `"## Applied"` covers `Applied` and `Applied 2026-09-17` but not `Appliedness`. Matching ancestors also exclude their descendants. Content markers and near-miss diagnostics are suppressed under matching ancestors; valid PAUSE controls remain active everywhere.
- **Profile dispatch**: the extension picks the profile (see Profile reference; anything unrecognized is markdown); `--profile` overrides, and the banner shows `profile=<name>` only when it isn't markdown. An unset `--require-signoff` means the profile's default.

- **Cursor guard (default auto):** in focused Obsidian, events wait while the cursor sits inside a comment or tracked change and go out `--settle` seconds after it leaves; without a positive cursor signal the full `--debounce` applies. Guard status lines go to stderr. The host's notification stream carries only marker `+`/`-`/`* duplicates`/`~ tidy` events, the startup banner, and PAUSE transitions; there is nothing to acknowledge or act on when the guard holds. Tiers and hold counters: `scripts/README.md`.
- **Sign-off mode (`--require-signoff`, per-profile default)**: opt-in for Markdown (the cursor guard already covers composition there) and default-on for Typst and LaTeX (no cursor guard exists for either); `--require-signoff`/`--no-require-signoff` override either default explicitly. When active, markers stay invisible until their text contains the sign-off symbol (default `;;`, configurable via `--signoff`; a speakable word like `over over` works better for pure dictation); the first occurrence terminates the body and anything after it (a closing `"` or `*/`) is ignored. Gives the user full manual control over when a marker fires. PAUSE control markers and the user's tracked changes are exempt. **This is the only composition guard that works in editors whose cursor the watcher cannot see (Typora etc.)**; suggest it when the user edits outside Obsidian.
- PAUSE always needs a non-empty author, even with `--prefixes`: `<!-- PAUSE: ... -->` holds nothing.
- Outputs delta-only, **location-enriched** events; the event carries everything needed to locate and act on the marker, so no grep/read round-trip is required before triaging:
  - Added: `+ <id> [TYPE] L<n> (<heading > chain>): "<full text>"`, followed by numbered context: all marker lines plus `--context` surrounding lines each side, default 2, each capped at 2,000 characters with ellipses while the marker itself is always complete, then the writer line `writer: --file F --target TOKEN`, the target token for this marker (Safety and recovery under Writer reference). The token carries the line witness only when the event printed the thread's full lines (no line cut, `--context` above 0); otherwise the event still serves answers and resolves, and `show --target TOKEN --lines 0` gives a token for prose edits. A marker without a token gets `writer: no target token (REASON); use show --file F --id ID` instead: identical surroundings (answer in chat or ask which copy), invalid UTF-8 in the note, a store error, or too costly. Use the supplied context directly; use `show --id ID --lines N` for uncropped lines. `--context 0` emits the header and the writer line only.
  - Removed: `- <id> [TYPE] ~L<n> (<heading > chain>): "<full text>"`; one line, no context block; `~L` is the **last-known** position (the marker is already gone, so lines may have shifted). The user's tracked change never gets one: its removal (accepted, rejected or withdrawn) is a stderr `# settled:` line, on every path (grace expiry, a reword's pair, a group that only lost copies and has no open survivor), so a reworded mark shows only its `+`.
  - Duplicates: `* duplicates [TYPE] "<text>": N copies (was M)`, then for each current copy a status line (`open` or `answered`, ID, line number, `target TOKEN` or `no target token (REASON)`) followed by its `>` source line(s). It replaces `+`/`-` for a changed group of identical markers with two or more copies before or after the change and at least one left, because IDs count occurrences: adding or removing a copy renumbers the copies after it, so no copy keeps a provable identity. Removing every copy gives plain `-` events; rewording one of two copies gives this event for the old text plus a `+` for the new; one batch can mix it with plain events for other texts. For the user's identical tracked changes (two `{++,++}`), a group that only lost copies settles quietly when every surviving copy is answered, and is re-listed otherwise. `answered` means a same-ID answer right after the marker or, for CriticMarkup, a Claude reply later in its thread (for a tracked change, one naming an ID of the same text).
  - Tidy: `~ tidy [TYPE] "<text>": the suggestion left …`, then per orphaned Claude reply `reply <reply id> L<n>` and its `>` line(s), then the writer hint. It replaces the quiet settle of the user's tracked change when Claude's replies to it (naming any copy's ID of that text) outlived it: no complete mark directly before their thread, not inside another comment or a fence, and no unclosed mark opener earlier in the paragraph (a reply skipped for that reason stays: clutter, never a wrong deletion). It is listed once per text per poll and follows the removal's own timing (grace, reword pair, duplicate group), so a cut-paste move or a restored mark tidies nothing.
  - Marker text is full/untruncated (1500-char pathology cap only). The heading chain is the enclosing headings in the format's heading syntax (`#` ATX in Markdown, `=` runs in Typst, `\section`-family commands in LaTeX); a document's single top-level title is omitted in Markdown and Typst (docs with multiple top-level sections keep them) but NOT in LaTeX, where a lone `\section` is a real section rather than the document title. Location is display metadata only; a marker drifting lines because text above it changed fires no event and doesn't reset the debounce.
- **Removal grace (default 30s, `--removal-grace`)**: a lone stabilized removal waits out a grace window; if the marker reappears (cut-paste move), both halves are cancelled silently. Otherwise its `-` is emitted on the first poll after expiry that PAUSE does not hold, outside the cursor and settle gates; a PAUSE release ends every running grace at once. Removals co-stabilizing with additions (a reword's immediate `-`/`+` pair) skip the grace. A grace that expires while an identical copy survives (two deleted, one restored) becomes a `* duplicates` event through the normal gates instead.
- **Self-removal acks**: `resolve` and `edit` pre-ack the IDs they remove, so those removals emit no event; never write acks by hand. Ack mechanics: `scripts/README.md`.
- **Quoting exclusions**: only single-line quoted spans (backtick spans, `\verb`/`\lstinline`) and the sidecar's `**Anchor:**` lines are excluded; markers inside fences, YAML frontmatter, block comments, raw blocks and verbatim environments are live.
- **Near-miss diagnostics (stderr only)**: `# near-miss: L<n> <reason>` plus the source line, reason `quoted`, `no-signoff`, `lowercase-type` or `no-author`; reported once after `--debounce`, also while PAUSE-held.
- On startup, prints `# initial markers: N content` (all content markers, answered ones included), with `, K answered (not listed)` when K > 0, followed by the unanswered ones (location-enriched header lines, no context blocks), each ending in `target TOKEN` (or `no target token (REASON)`); see Session lifecycle for reconciliation.

IDs hash normalized type, text and occurrence index: editing text produces removed+added, moving a unique marker keeps its ID, and identical markers follow the duplicates rule in the event formats above.

### Running monitors

**OMP:** use the installed `monitor` extension, not background Bash or a repeated `hub wait`. Create a private runtime directory with `mktemp -d /tmp/coedit.XXXXXX` for diagnostic logs. Start each watcher with a distinct stable name; `<script>`, `<file>`, and `<stderr-log>` below are absolute paths:

```text
monitor(
  op="start", name="coedit-main",
  application="/bin/sh",
  args=["-c", "exec python3 -u \"$1\" \"$2\" --poll 1 --settle 1 2>>\"$3\"",
        "co-edit", "<script>/watch_markers.py", "<file>", "<stderr-log>"],
  cwd="<target-directory>"
)
```

Start `coedit-sidecar` only on request, with a separate diagnostic log and `--ignore-under-heading "## Applied" --ignore-under-heading "## Archived"` in the fixed command. Paths travel as positional arguments, never interpolated shell code. Stdout carries watcher events; stderr carries diagnostics. Report diagnostic log paths at setup.

OMP monitor output wakes the idle agent and arrives while it is busy. Monitors are **session-owned, not persistent daemons**: session switching, branching/tree navigation, or shutdown stops them. On return/resume, explicitly restart and reconcile; never claim a document is still watched solely because an old message says so. `monitor(op="list")` checks liveness, and `monitor(op="stop", name=...)` stops a watcher. The `/monitor` command offers the same operations. If the tool schema requires unused fields on list/stop, supply a valid name, `application="true"`, `args=[]`, and the target cwd; those extra fields are ignored for those operations.

**Claude Code:** start `Monitor(command="python3 -u ~/.claude/skills/co-edit/scripts/watch_markers.py <file> --poll 1 --settle 1", description="co-edit main: <file>", timeout_ms=1800000)`, quoting the file path for the shell; keep the command start exactly as written, since the settings exclude only that form from the sandbox. Its stdout notifications and stderr output file provide the same event/diagnostic split. Monitors expire after 30 minutes. After a Monitor expiry, re-arm with no chat message. Re-arm only the files still in use, reconcile each fresh startup banner, and stop re-arming after about an hour without markers; say so once. Use the event-driven monitor rather than a background pipeline.

The monitor's name/description identifies its file. On a watcher exit, report the failure and inspect its diagnostic log before restarting.

For a missing event, inspect stderr for `# near-miss:` and report the observed reason. Removal-grace state does not survive a watcher restart, so reconcile current markers and recorded work even if no removal event arrived.

Keep `.*.coedit-acks` out of git through the user's global gitignore or the repository's `.git/info/exclude`, not its shared `.gitignore`. These files suppress self-removal notifications; they are not an edit log or evidence that a write succeeded.
