# co-edit

A Claude Code skill for writing a document together with Claude. You keep typing in your editor and leave comments in the text; Claude picks up each comment shortly after you finish it, answers next to it, and proposes prose changes as tracked changes that you accept or reject.

It works on Markdown notes in Obsidian, and on Typst and LaTeX files in any editor.

This is an early version. The author uses it daily, but nobody else has followed the install steps yet, so expect rough edges and please open an issue when a step fails.

In a note, you write a comment:

```markdown
The survey covered {==most member states==}{>>which ones are missing?<<}.
```

Claude answers beside it:

```markdown
The survey covered {==most member states==}{>>which ones are missing?<<}{author="Claude">>CLAUDE(6d2975eb): Malta and Cyprus, see table 2.<<}.
```

The code in `CLAUDE(...)` says which comment the answer belongs to.

Ask for a change instead ("name them") and you get a tracked change in the sentence. The [Track Changes](https://github.com/philphilphil/obsidian-track-changes) plugin shows both in a review panel.

## How it works

- `watch_markers.py` polls the saved file and reports new, changed and removed comments to Claude. While you type in Obsidian, it waits until your cursor has left the comment; when it cannot see the cursor, it waits for 15 seconds without changes. In Typst and LaTeX a comment counts once it ends in `;;`.
- `obs_write.py` makes Claude's edits. If the note is open in Obsidian, it edits the text in the open editor, so unsaved typing survives. It refuses when the text around the target has changed since Claude read it.
- `write_guard.py` is a Claude Code hook. While a file is being watched, it blocks the usual ways Claude might write to that file directly (Write, Edit, shell redirects, `sed -i`, inline Python). When nothing is being watched it blocks nothing, and if it hits an error it lets the call through.

Before you install it:

- **It runs JavaScript inside Obsidian.** Both scripts use `obsidian eval`: the watcher to see where your cursor is, the writer to change the note and save it. This uses internals of Obsidian's editor and of the Track Changes plugin. In notes with `%% fold %%` markers it also calls the Creases plugin, if you have it, to fold sections again. Each call first checks that it reached the vault in your config.
- **The two scripts run outside Claude Code's sandbox**, because the Obsidian command cannot run inside it. The settings in step 3 of the install exclude the watcher from the sandbox. For the writer, the hook sets `dangerouslyDisableSandbox` on a Bash call, but only if the call runs nothing but these scripts, `cd`, `echo` and simple variable assignments. Claude Code's permission rules still apply, so expect to be asked unless you have allowed these commands.

## Requirements

- macOS. Windows is experimental, see [Windows](#windows). On Linux, only the test suite is run; nothing has been tried there with Obsidian.
- Claude Code.
- Python 3.11 or newer as `python3` on your `PATH`. The one Apple ships is older. No packages are needed.
- For Markdown in Obsidian: Obsidian (installer 1.12.7 or newer) with its command line interface, and the Track Changes community plugin (2.3.0 or newer). Turn the interface on under Settings > General > Command line interface and confirm the prompt; it creates `/usr/local/bin/obsidian` and asks for your admin password. If you turned it on in an older version, turn it off and on again. Obsidian must be running. The writer was last tested live with Obsidian 1.16.2, without the plugin installed; its protection for text in the plugin's reply boxes was built against Track Changes 2.3.0. An update to either can break it.

Typst and LaTeX need neither Obsidian nor the plugin.

## Install

The easiest way is to let Claude Code do it. Paste this:

```text
Read https://github.com/jas-ho/co-edit and walk me through the setup. Check what I already have, ask how I write (Obsidian, Typst or LaTeX, and where my files are) and adapt the config to that. Show me any change to my settings before you make it. Tell me when to restart Claude Code, and finish with a small test on a scratch file.
```

Or do it by hand:

1. Clone the repo somewhere permanent and link the skill. Keep the link at this path: the sandbox rule in step 3 depends on it.

   ```sh
   git clone https://github.com/jas-ho/co-edit.git ~/Code/co-edit
   mkdir -p ~/.claude/skills
   ln -s ~/Code/co-edit/skills/co-edit ~/.claude/skills/co-edit
   ```

2. Run `mkdir -p ~/.config/co-edit` and create `~/.config/co-edit/config.toml`:

   ```toml
   vault = "~/Notes"   # your Obsidian vault folder, the one that contains .obsidian
   name = "robin"      # shown in the example comments; comments under any name work
   ```

   Leave `vault` out if you only use Typst or LaTeX.

3. Merge this into `~/.claude/settings.json`. The hook applies to all your Claude Code sessions, so only link code you trust. The `sandbox` part starts the watcher outside the sandbox and only matters if you use the sandbox.

   ```json
   {
     "hooks": {
       "PreToolUse": [
         {
           "matcher": "Write|Edit|MultiEdit|NotebookEdit|Bash",
           "hooks": [
             {
               "type": "command",
               "command": "python3 ~/.claude/skills/co-edit/scripts/write_guard.py",
               "timeout": 10
             }
           ]
         }
       ]
     },
     "sandbox": {
       "excludedCommands": ["python3 -u ~/.claude/skills/co-edit/scripts/watch_markers.py *"]
     }
   }
   ```

4. Obsidian only: open Settings > Track Changes. Set "Your name". Under "Finalize for publish: defaults", set Deletions to "Accept (remove)" and Substitutions to "Accept (use new)"; otherwise Finalize rejects them.

5. Check the setup, then restart Claude Code:

   ```sh
   # Prints the help text, or says what is wrong with your config.toml.
   python3 ~/.claude/skills/co-edit/scripts/watch_markers.py --help
   # Obsidian only, with your vault's folder name. The path it prints must be the `vault` in your config, with `~` written out.
   obsidian "vault=Notes" eval code="app.vault.adapter.basePath"
   ```

   Claude Code may have a different `PATH` from your terminal, so also type these in Claude Code: `! python3 --version` must say 3.11 or newer, and for Obsidian `! command -v obsidian` must print a path. Without the `obsidian` command, co-edit refuses to write to notes in your vault.

   `sh ~/.claude/skills/co-edit/tests/checks.sh` runs the test suite (about three minutes). It uses its own temporary config, so it tests the code, not your setup.

### Windows

Experimental: the test suite runs on Windows, but nobody has used co-edit there with Obsidian or Claude Code yet. If you try it, please open an issue with what you find.

You need [Git for Windows](https://git-scm.com/downloads/win), because the watcher runs through Claude Code's Monitor tool, which needs Git Bash. You also need Python 3.11 or newer that answers to `python3`; the [Python Install Manager](https://docs.python.org/3/using/windows.html) provides that command. Type the commands in this README in Git Bash, with these differences:

- **Step 1:** make a folder junction instead of the `ln -s` line. In PowerShell:

  ```powershell
  New-Item -ItemType Junction -Path "$HOME\.claude\skills\co-edit" -Target "$HOME\Code\co-edit\skills\co-edit"
  ```

- **Step 2:** write the vault path with forward slashes, for example `vault = "C:/Users/robin/Notes"`. Backslashes inside double quotes break the file.
- **Step 3:** use `"matcher": "Write|Edit|MultiEdit|NotebookEdit|Bash|PowerShell"`. Leave out the `sandbox` part: Claude Code has no sandbox on Windows.
- **Step 5:** `! python3 --version` in Claude Code must print a version. If it does not, the hook cannot run, and notes are not protected from direct writes. For Obsidian, type `obsidian.com` instead of `obsidian` in both checks: `Obsidian.exe` is the app, `Obsidian.com` beside it is the command that answers.

While a file is watched, every PowerShell command that names it is refused, reading included; Claude uses Bash instead. If another program keeps a Typst or LaTeX file open so that it cannot be replaced, the write is refused after about a second and the file stays as it was.

## Use

Open the file in your editor and run `/co-edit path/to/file.md` in Claude Code. Claude says when it is watching.

| | Markdown in Obsidian | Typst | LaTeX |
| --- | --- | --- | --- |
| Comment | `{>>your request<<}`, or the plugin's insert comment command | `// TODO(robin): your request ;;` | `% TODO(robin): your request ;;` |
| Pause | `<!-- PAUSE(robin): ... -->` | `// PAUSE(robin): ...` | `% PAUSE(robin): ...` |
| Claude's prose changes | tracked changes | direct edits, after you agree in chat | direct edits, after you agree in chat |

Any word of two or more capital letters works in place of `TODO`, except `PAUSE` and `CLAUDE`, which are reserved. The name in parentheses is required. In Markdown, `<!-- TODO(robin): your request -->` works too. While a pause comment is in the file, new comments are held; delete it to send them all at once. A pause does not stop work Claude has already started: say so in chat. Say "stop co-edit" to end.

**Typst and LaTeX:** Claude cannot see your editor's unsaved text there. Save and stop typing before you let it write, and reload the file afterwards.

Put your own additions, such as a style guide to follow or abbreviations you use in comments, in `~/.config/co-edit/local.md`. Claude reads it along with the skill.

## Files it writes

- Next to a watched file: `<file>.coedit-archive.md` with resolved comment threads, and a short-lived `.<file>.coedit-acks`. Add `*.coedit-acks` to your global gitignore.
- In `~/.cache/coedit`: locks, comment tokens, and `journal.jsonl`, a log of every edit with file paths and the old and new text (long passages are cut off), resolved comments included. Do not use co-edit on a document whose text must not be stored there. The scripts only store it locally and never trim it. Claude reads parts of it to recover after an interruption. Set `COEDIT_STATE_DIR` to an absolute path to move the folder, for Claude Code as a whole, so that the watcher and the hook agree.

## Limits

- If a note is closed when Claude writes and you open it at that moment, there is a short window in which the two can collide.
- Comments inside code blocks, strings and verbatim sections count as requests too. To show one as an example, put it in inline code on a single line.
- Two Obsidian vaults with the same folder name can be mixed up by the `obsidian` command. If it reaches the wrong one, co-edit refuses to write; rename one of them.
- The write guard catches habits, not every possible command.
- Overleaf: a local watcher only sees what you have pulled.

## Uninstall

Remove the hook from `~/.claude/settings.json` first: Claude Code blocks tool calls when a hook's script is missing. Then stop any running watchers and delete the link `~/.claude/skills/co-edit`, the `excludedCommands` entry, the clone, `~/.config/co-edit` and `~/.cache/coedit` (or your `COEDIT_STATE_DIR`). The `.coedit-archive.md` files next to your documents stay until you delete them.

To update, stop co-edit in all sessions and run `git pull` in the clone.

## Licence

MIT, see [LICENSE](LICENSE).
