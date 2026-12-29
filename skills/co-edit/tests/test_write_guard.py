#!/usr/bin/env python3
"""Write guard: registry lifecycle (lock-backed, stale cleanup, watcher
registration) and the hook's allow/deny decisions on the command forms a
real co-edit session used to write watched notes directly.

Plain `check()` style like the other suites. Every registry lives in a fresh
COEDIT_STATE_DIR and every note in a TemporaryDirectory; watcher
subprocesses started here are stopped here.
"""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import contextlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("write_guard", SCRIPTS / "write_guard.py")
wg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wg)

FAILURES = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def run_hook(payload):
    out = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "write_guard.py")],
        input=json.dumps(payload), capture_output=True, text=True, timeout=10,
    )
    return json.loads(out.stdout) if out.stdout.strip() else None


def denied(payload):
    return wg.check(payload) is not None


with tempfile.TemporaryDirectory() as state, tempfile.TemporaryDirectory() as tmp:
    os.environ["COEDIT_STATE_DIR"] = state
    tmp = os.path.realpath(tmp)
    talk = Path(tmp, "talk")
    other = Path(tmp, "other")
    talk.mkdir()
    other.mkdir()
    note = talk / "outline.md"
    note.write_text("# Outline\n")
    (other / "outline.md").write_text("x\n")
    (talk / "deck.typ").write_text("= Deck\n")
    reg = Path(state, "watching")

    # --- registry lifecycle -------------------------------------------------
    check("no registry: nothing is live", wg.live_paths() == set())
    handle = wg.register(note)
    check("registered note is live", wg.live_paths() == {str(note)})
    check("no temp file left after publish", [p.name for p in reg.iterdir()] == [handle[1].name])
    wg.unregister(handle)
    check("unregister removes the entry", list(reg.iterdir()) == [])

    stale = reg / "deadbeef.json"
    stale.write_text(json.dumps({"path": str(note), "pid": 1}))
    check("unlocked entry is stale, not live", wg.live_paths() == set())
    check("stale entry is cleaned up", not stale.exists())
    (reg / "junk.json").write_text("{not json")
    handle = wg.register(note)
    check("a corrupt entry does not hide a live one", wg.live_paths() == {str(note)})

    link = Path(tmp, "talk-link")
    link.symlink_to(talk)
    h2 = wg.register(link / "outline.md")
    check("symlinked path registers the canonical note", wg.live_paths() == {str(note)})
    wg.unregister(h2)
    check("second watcher gone, first still protects", wg.live_paths() == {str(note)})

    # --- structured tools ---------------------------------------------------
    cwd = str(talk)
    check("Write on the note is denied", denied({"tool_name": "Write", "cwd": "/", "tool_input": {"file_path": str(note)}}))
    check("Edit via relative path is denied", denied({"tool_name": "Edit", "cwd": cwd, "tool_input": {"file_path": "outline.md"}}))
    check("Edit via symlink alias is denied", denied({"tool_name": "Edit", "cwd": "/", "tool_input": {"file_path": str(link / "outline.md")}}))
    check("Write on a same-named file elsewhere is allowed", not denied({"tool_name": "Write", "cwd": "/", "tool_input": {"file_path": str(other / "outline.md")}}))
    check("Write on an unwatched file is allowed", not denied({"tool_name": "Write", "cwd": cwd, "tool_input": {"file_path": "deck.typ"}}))

    # --- bash --------------------------------------
    def bash(cmd, where=cwd):
        return {"tool_name": "Bash", "cwd": where, "tool_input": {"command": cmd}}

    deny_cases = {
        "cat > redirect heredoc": "cd ~/Notes/work/x && cat > outline.md <<'EOF'\n# new\nEOF",
        "append redirect": "echo hi >> outline.md",
        "absolute redirect": f"printf x > '{note}'",
        "sed -i in place": "sed -n 602p outline.md | head -1; sed -i '' 's/a/b/' outline.md; grep -c a outline.md",
        "python heredoc atomic replace via variable": "cd talk && python3 - <<'EOF'\nimport os\np='outline.md'; s=open(p).read()\nopen(p+'.tmp','w').write(s.replace('a','b'))\nos.replace(p+'.tmp', p)\nEOF",
        "python -c write": "python3 -c \"open('outline.md','w').write('x')\"",
        "python write_text": "python3 - <<'PY'\nfrom pathlib import Path\nPath('outline.md').write_text('x')\nPY",
        "writer call chained with a direct write": f"python3 ~/.claude/skills/co-edit/scripts/obs_write.py answer --file '{note}' --id ab12cd34 <<'CONTENT'\nok\nCONTENT\nsed -i '' 's/a/b/' outline.md",
        "continued python heredoc": "python3 - \\\n<<'EOF'\nopen('outline.md','w').write('x')\nEOF",
    }
    for name, cmd in deny_cases.items():
        check(f"deny: {name}", denied(bash(cmd)), cmd)

    allow_cases = {
        "cat read": "cat outline.md",
        "sed -n read": "sed -n 1,20p outline.md",
        "python read only": "python3 - <<'EOF'\ns=open('outline.md').read()\nprint(s.count('#'))\nEOF",
        "grep -i is not sed -i": "sed -n 5p outline.md; grep -i foo outline.md",
        "stderr redirect": "ls outline.md 2>/dev/null",
        "similar name": "echo x > other-outline.md; echo y > outline.md.bak",
        "same name in another dir": f"echo x > '{other / 'outline.md'}'",
        "writer call with markup in the body": f"python3 ~/.claude/skills/co-edit/scripts/obs_write.py answer --file '{note}' --id ab12cd34 <<'CONTENT'\n> quoted line, open(x,'w') and outline.md\nCONTENT",
        "unwatched file write": "python3 -c \"open('deck.typ','w').write('x')\"",
    }
    for name, cmd in allow_cases.items():
        check(f"allow: {name}", not denied(bash(cmd)), cmd)

    # heredoc bodies and their terminators
    two_docs = ("python3 ~/.claude/skills/co-edit/scripts/obs_write.py answer --file outline.md --id ab12cd34 <<'CONTENT'; python3 - <<'PY'\n"
                "ok\nCONTENT\nopen('outline.md','w').write('x')\nPY")
    check("deny: python heredoc after a writer heredoc on one line", denied(bash(two_docs)))
    check("deny: fd-numbered redirect", denied(bash("printf x 1> outline.md")))
    check("deny: &> redirect", denied(bash("printf x &> outline.md")))
    check("deny: 2> redirect onto the note", denied(bash("ls 2> outline.md")))
    check("allow: writer with code-like content arg", not denied(bash(
        "python3 ~/.claude/skills/co-edit/scripts/obs_write.py answer --file outline.md --id ab12cd34 --content 'Use f.write(x).'")))
    check("allow: quoted '>' in a grep pattern", not denied(bash("grep '> outline.md' outline.md")))
    check("allow: quoted pattern ending in '>' before the note", not denied(bash("grep -o 'QUESTION(robin): x.*-->' outline.md; cat other.md | head -60")))
    check("allow: piped read-only python (the deny text's workaround)", not denied(bash(
        "cat outline.md | python3 -c 'import sys; sys.stdout.write(sys.stdin.read())'")))
    big = "python3 -c \"open('/tmp/output','w').write('" + "A" * 80000 + "')\""
    t0 = time.monotonic()
    check("long unrelated command is fast and allowed", not denied(bash(big)) and isolated.within(time.monotonic() - t0, 1))
    big_named = "python3 -c \"s=open('outline.md').read(); open('/tmp/o','w').write('" + "A" * 80000 + "')\""
    t0 = time.monotonic()
    denied(bash(big_named))
    check("long command naming the note stays fast", isolated.within(time.monotonic() - t0, 1))

    # comments and quoting (realistic forms; adversarial ones are documented limits)
    check("deny: write after a comment with an apostrophe", denied(bash("# don't touch 'this\npython3 -c \"open('outline.md','w').write('x')\"")))
    check("allow: '>' inside a trailing comment", not denied(bash("cat outline.md # use > outline.md to overwrite")))
    check("deny: redirect after a here-string", denied(bash("cat <<<'hello'\nprintf x > outline.md")))
    check("deny: python heredoc after a here-string", denied(bash("cat <<<'pass'; python3 - <<'PY'\npass\nopen('outline.md','w').write('x')\nPY")))
    check("deny: heredoc delimiter with a dash", denied(bash("python3 - <<'PY-CODE'\nopen('outline.md','w').write('x')\nPY-CODE")))
    check("allow: indented EOF is body text, not a terminator", not denied(bash("cat <<EOF\n EOF\npython3 -c \"open('outline.md','w').write('x')\"\nEOF")))
    check("deny: obs_write.py as a trailing argument is no exemption", denied(bash("python3 -c \"open('outline.md','w').write('x')\" obs_write.py")))
    check("deny: env assignment before python", denied(bash("PYTHONUTF8=1 python3 -c \"open('outline.md','w').write('x')\"")))
    check("allow: perl -I include path", not denied(bash("perl -Ilib -ne 'print' outline.md")))
    check("deny: perl -pi in place", denied(bash("perl -pi -e 's/a/b/' outline.md")))
    check("allow: huge command is not inspected", not denied(bash("python3 -c \"open('outline.md','w').write('" + "A" * 200_000 + "')\"")))

    umlaut = talk / "Über uns.md"
    accents = talk / "Größe–é.md"
    for path in (umlaut, accents):
        path.write_text("x\n", encoding="utf-8")
    handles = [wg.register(path) for path in (umlaut, accents)]
    for form in ("NFC", "NFD"):
        name = unicodedata.normalize(form, accents.name)
        for cmd in (f"echo x > {name}", f"cd talk && echo x >> ./{name}", f"sed -i '' s/a/b/ {name}", f"echo x > '{name}'"):
            check(f"deny: accents without quotes ({form}): {cmd.replace(name, 'NAME')}", denied(bash(cmd)))
    check("allow: another accented file", not denied(bash("echo x > Größe.md; cat Größe–é.md")))
    check("deny: quoted name with a space and an umlaut", denied(bash("echo x > 'Über uns.md'")))
    for h in handles:
        wg.unregister(h)

    spaced_dir = Path(tmp, "my talk")
    spaced_dir.mkdir()
    spaced = spaced_dir / "my outline.md"
    spaced.write_text("x\n")
    hs = wg.register(spaced)
    check("deny: quoted redirect target with spaces", denied(bash(f"printf x > '{spaced}'", "/")))
    check("deny: python literal path with spaces", denied(bash(f"python3 -c \"open('{spaced}','w').write('x')\"", "/")))
    check("allow: read of the spaced note", not denied(bash(f"cat '{spaced}'", "/")))
    wg.unregister(hs)

    # --- codex apply_patch --------------------------------------------------
    def patch(body):
        return {"tool_name": "apply_patch", "cwd": cwd, "tool_input": {"command": f"*** Begin Patch\n{body}\n*** End Patch"}}

    check("patch update of the note is denied", denied(patch("*** Update File: outline.md\n@@\n-a\n+b")))
    check("patch move onto the note is denied", denied(patch("*** Update File: scratch.md\n*** Move to: outline.md\n@@\n-a\n+b")))
    check("patch on another file is allowed", not denied(patch("*** Update File: deck.typ\n@@\n-a\n+b")))

    powershell = {"tool_name": "PowerShell", "cwd": cwd, "tool_input": {"command": "Get-Content outline.md"}}
    check("PowerShell commands naming the note are denied on Windows only", denied(powershell) == wg.WINDOWS)

    # --- hook process -------------------------------------------------------
    out = run_hook(bash("echo x > outline.md"))
    decision = (out or {}).get("hookSpecificOutput", {})
    check("hook prints a deny decision", decision.get("permissionDecision") == "deny", out)
    check("deny reason names the writer", "obs_write.py" in decision.get("permissionDecisionReason", ""))
    check("hook allows silently", run_hook(bash("cat outline.md")) is None)
    bad = subprocess.run([sys.executable, "-B", str(SCRIPTS / "write_guard.py")], input="not json", capture_output=True, text=True)
    check("hook fails open on bad input", bad.returncode == 0 and bad.stdout == "")
    # --- sandbox routing (Claude Code only) ---------------------------------
    os.environ["CLAUDE_PROJECT_DIR"] = tmp
    W = "~/.claude/skills/co-edit/scripts/obs_write.py"
    routed = {
        "literal path": f"python3 {W} log --file x",
        "variable form": f"W={W}; python3 $W answer --file x --id ab12cd34 <<'C'\nuse `x` and $(y) freely\nC",
        "quoted HOME variable": 'W="$HOME/.claude/skills/co-edit/scripts/obs_write.py"; python3 "$W" resolve --file x --id a',
        "cd prefix and echo": f"cd /tmp && python3 -u {W} log --file x; echo \"exit $?\"",
        "fd dup": f"python3 {W} log --file x 2>&1",
        "joined quoting from SKILL.md": f"python3 {W} suggest --file /a.md --id x --old 'user'\"'\"'s wording' --new b",
        "direct HOME path": "python3 $HOME/.claude/skills/co-edit/scripts/obs_write.py log --file /a.md",
        "empty then real assignment": f"W=\nW={W}\npython3 \"$W\" --help",
        "blanks before a quoted heredoc delimiter": f"python3 {W} answer --file x --id a <<  'EOF'\nbody\nEOF",
        "watcher": "python3 -u ~/.claude/skills/co-edit/scripts/watch_markers.py note.md --poll 1",
        "quoted table row with pipes": f"python3 {W} resolve --file /a.md --id x --expect-line '| a'\"'\"'s {{>>why<<}} | b \\| c |'",
    }
    for name, cmd in routed.items():
        out = wg.unsandbox(bash(cmd))
        check(f"unsandbox: {name}", out is not None and out["dangerouslyDisableSandbox"] is True and out["command"] == cmd)
    kept = {
        "plain ls": "ls", "inline python mentioning the writer": "python3 -c \"print(1) # obs_write.py\"",
        "look-alike path": "python3 /tmp/x/obs_write.py", "suffix look-alike": "python3 not_obs_write.py",
        "module flag": "python3 -m obs_write.py", "raw obsidian cli": "obsidian eval code=1",
        "pipe": f"python3 {W} log --file x | cat", "file redirect": f"python3 {W} log --file x > /tmp/out",
        "command substitution": f"X=$(id); python3 {W} log --file x", "backticks": f"python3 {W} log --file `id`",
        "unquoted heredoc": f"python3 {W} answer --file x --id a <<C\n$(id)\nC",
        "bash -c": f"bash -c 'python3 {W} log --file x'", "if block": f"if true; then python3 {W} log --file x; fi",
        "other program": f"python3 {W} log --file x; rm -f /tmp/y", "glue only": "cd /tmp; echo hi",
        "quoted mention": "printf '%s' 'obs_write.py'", "argument mention": "rg watch_markers.py README.md",
        "heredoc body mention": "cat <<'E'\nrun obsidian eval and obs_write.py\nE",
        "absolute interpreter": f"/opt/homebrew/bin/python3.12 {W} log --file x",
        "substitution behind an apostrophe in double quotes": f"python3 {W} suggest --file /a.md --id x --old \"it's\" --new \"$(id)\"",
        "heredoc opener in a comment": f"python3 {W} log --file x # <<'EOF'\npython3 -c \"print(1)\"\nEOF",
        "quoted path concatenation": f"python3 '{W}'.evil log --file x",
        "continuation joining the path": f"python3 {W}\\\n.evil log --file x",
        "printf -v rebinding": f"W={W}; printf -v W /tmp/u.py; python3 $W log --file x",
        "conditional assignment": f"W=/tmp/u.py; echo ok || W={W}; python3 $W log --file x",
        "noclobber redirect": f"python3 {W} log --file x >| /tmp/out",
        "pipe at line end": f"python3 {W} log --file x |\necho done",
        "background at line end": f"python3 {W} log --file x &\necho done",
        "single-quoted variable": "python3 '$W' log",
        "heredoc delimiter concatenation": f"python3 {W} --help <<'EOF'x\nEOFx\n/usr/bin/id\nEOF",
        "conditional assignment after cd": f"W=/tmp/other.py\ncd /nonexistent && W={W}\npython3 \"$W\" --help",
        "PATH assignment": f"PATH=/tmp\npython3 {W} --help",
        "zsh path array": f"path=/tmp; python3 {W} --help",
        "PYTHONPATH assignment": f"PYTHONPATH=/tmp; python3 {W} --help",
        "integer special evaluates its value": f"OPTIND='a[$(id)]'\npython3 {W} --help",
        "zsh UID special": f"UID='a[$(id)]'; python3 {W} --help",
        "long lowercase-free name": f"SECONDS=1; python3 {W} --help",
    }
    for name, cmd in kept.items():
        check(f"stay sandboxed: {name}", wg.unsandbox(bash(cmd)) is None, cmd)
    full = {"tool_name": "Bash", "tool_input": {"command": f"python3 {W} log --file x", "description": "d", "timeout": 5000, "run_in_background": True}}
    out = wg.unsandbox(full)
    check("routing keeps every other input field", out == {**full["tool_input"], "dangerouslyDisableSandbox": True})
    check("explicit dangerouslyDisableSandbox false is respected",
          wg.unsandbox({"tool_name": "Bash", "tool_input": {"command": f"python3 {W} log --file x", "dangerouslyDisableSandbox": False}}) is None)
    out = run_hook(bash(f"python3 {W} log --file x"))
    check("hook emits updatedInput, except on Windows, which has no sandbox", out is None if wg.WINDOWS
          else out["hookSpecificOutput"]["updatedInput"]["dangerouslyDisableSandbox"] is True)
    out = run_hook(bash("python3 ~/.claude/skills/co-edit/scripts/obs_write.py log --file x; echo x > outline.md"))
    check("a deny wins over routing", out["hookSpecificOutput"].get("permissionDecision") == "deny")
    del os.environ["CLAUDE_PROJECT_DIR"]
    check("codex (no CLAUDE_PROJECT_DIR) is never rewritten", wg.unsandbox(bash(f"python3 {W} log --file x")) is None)
    check("backslash-quoted heredoc delimiter does not hide a write",
          denied(bash("cat <<\\EOF\ndata\nEOF\nprintf x > outline.md")))
    check("unterminated heredoc hides nothing", denied(bash("cat <<'NOPE'\ndata\nEOF\nprintf x > outline.md")))
    check("joined quoted heredoc delimiter does not hide a write",
          denied(bash(f"python3 {W} --help <<'EOF''x'\nEOFx\npython3 -c \"open('outline.md','w').write('x')\"\nEOF")))
    check("concatenated heredoc delimiter does not hide a write",
          denied(bash(f"python3 {W} --help <<'EOF'x\nEOFx\npython3 -c \"open('outline.md','w').write('x')\"\nEOF")))
    check("heredoc opener in a comment does not hide a write",
          denied(bash(f"python3 {W} log --file x # <<'EOF'\npython3 -c \"open('outline.md','w').write('x')\"\nEOF")))
    check("inline python naming the writer is still write-checked",
          denied(bash("python3 -c \"open('outline.md','w').write('x') # obs_write.py\"")))
    wg.unregister(handle)
    check("nothing live: writes allowed", not denied(bash("echo x > outline.md")))

    # --- watcher registration ----------------------------------------------
    t0 = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-B", str(SCRIPTS / "watch_markers.py"), str(note), "--poll", "0.2"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    try:
        banner = proc.stdout.readline()
        check("watcher registers before its banner", wg.live_paths() == {str(note)}, banner)
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    check("SIGTERM ends protection", wg.live_paths() == set())
    proc = subprocess.Popen(
        [sys.executable, "-B", str(SCRIPTS / "watch_markers.py"), str(note), "--poll", "0.2"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    proc.stdout.readline()
    proc.kill()
    proc.wait(timeout=10)
    check("SIGKILL ends protection", wg.live_paths() == set())
    check("and leaves no entry behind", list(reg.iterdir()) == [])

# --- watcher under a sandbox ---------------------------------------------
from unittest.mock import patch
spec_wm = importlib.util.spec_from_file_location("watch_markers", SCRIPTS / "watch_markers.py")
wm = importlib.util.module_from_spec(spec_wm)
spec_wm.loader.exec_module(wm)
vault_note = wm.VAULT / "coedit-guard-probe.md"
with patch.object(wm.write_guard, "sandboxed", return_value=True), patch.object(wm.shutil, "which", return_value="/bin/obsidian"):
    check("sandboxed watcher turns the cursor guard off",
          wm.resolve_cursor_guard_availability(vault_note, "auto") == (None, "sandboxed: the obsidian CLI cannot run here"))
    check("explicit off still names the real reason",
          wm.resolve_cursor_guard_availability(vault_note, "off") == (None, "disabled by --cursor-guard off"))
with patch.object(wm.write_guard, "sandboxed", return_value=False), patch.object(wm.shutil, "which", return_value="/bin/obsidian"):
    check("unsandboxed vault note keeps the guard", wm.resolve_cursor_guard_availability(vault_note, "auto")[0] == "coedit-guard-probe.md")
captured = []
with patch.object(wm.subprocess, "run", side_effect=lambda args, **kw: captured.append(args[-1]) or wm.subprocess.CompletedProcess(args, 0, "=> OUT", "")):
    wm.cursor_in_comment("/".join(["\x01" * 200] * 3) + "/note.md")
check("cursor probe embeds the path once and stays under the cap",
      len(captured) == 1 and len(captured[0].encode()) <= wm.EVAL_CODE_MAX and captured[0].count("\\u0001" * 200) == 3)
with tempfile.TemporaryDirectory() as tmp:
    note = Path(tmp, "n.md")
    note.write_text("x\n")
    err = io.StringIO()
    with patch.object(wm.write_guard, "register", side_effect=PermissionError("denied")), \
         patch.object(wm.write_guard, "sandboxed", return_value=True), \
         patch.object(sys, "argv", ["watch_markers", str(note)]), contextlib.redirect_stderr(err), \
         contextlib.redirect_stdout(io.StringIO()) as out:
        code = wm.main()
    check("sandboxed registration failure exits 1 with the launch form", code == 1 and "python3 -u ~/.claude/skills/co-edit/scripts/watch_markers.py" in err.getvalue()
          and out.getvalue() == "")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("all write-guard checks passed")
