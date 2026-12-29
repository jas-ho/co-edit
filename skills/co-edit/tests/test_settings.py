#!/usr/bin/env python3
"""Settings contract: what config.toml may say, what happens without one, and that
Obsidian calls only ever reach the configured vault."""

import isolated  # noqa: F401  (first: temporary config, vault and state)
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import settings  # noqa: E402
import watch_markers as wm  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    print(f"[{'ok' if cond else 'FAIL'}] {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def problem(text):
    """The ValueError for a config with this content, or None when it is accepted."""
    config = isolated.ROOT / "probe.toml"
    config.write_text(text, encoding="utf-8")
    try:
        settings.read(config)
    except ValueError as e:
        return str(e)
    return None


def run(script, *args, config=None, stdin="", env=None):
    """A script run as the user would run it, optionally with another config file."""
    child = {**os.environ, "OBS_WRITE_NO_WAIT": "1", **(env or {})}
    if config is not None:
        child["COEDIT_CONFIG"] = str(config)
    return subprocess.run([sys.executable, "-B", str(SCRIPTS / script), *map(str, args)],
                          input=stdin, capture_output=True, text=True, timeout=30, env=child)


# --- the file itself ---
check("test settings are the temporary ones", (settings.VAULT, settings.NAME) == (isolated.VAULT, "sam"))
missing = isolated.ROOT / "no-such.toml"
check("a missing file means no vault and a neutral name", settings.read(missing) == (None, "you"))
check("~ expands", settings.read(isolated.CONFIG)[0] == isolated.VAULT and problem('vault = "~"') is None)
for label, text, want in (
        ("relative vault", 'vault = "Notes"', "absolute path"),
        ("vault under an unknown user's home", 'vault = "~no-such-user/Notes"', "absolute path"),
        ("vault that does not exist", f'vault = "{isolated.ROOT.as_posix()}/no/such/folder"', "not a folder"),
        ("vault of the wrong type", "vault = 3", "absolute path"),
        ("name that would close the marker", 'name = "a)b"', "name must be"),
        ("name with a line break", 'name = "a\\nb"', "name must be"),
        ("empty name", 'name = ""', "name must be"),
        ("name of the wrong type", "name = 1", "name must be"),
        ("misspelled setting", 'valut = "/tmp"', "unknown setting: valut"),
        ("broken TOML", "vault = ", "cannot read it")):
    check(f"refused: {label}", want in (problem(text) or ""), problem(text))
locked = isolated.ROOT / "locked"  # on Windows the mode has no effect, so this is skipped
locked.mkdir(mode=0o300)
if not os.access(locked, os.R_OK):  # root can read it anyway
    check("refused: vault that cannot be read", "cannot be read" in (problem(f'vault = "{locked}"') or ""))
locked.chmod(0o700)
for name in ("Jo Anne", "j.doe", "Zoë", "a_b-c"):
    profile_text = f"<!-- TODO({name}): x -->"
    check(f"accepted name is a working marker: {name}", problem(f'name = "{name}"') is None
          and [c.author for _, _, c in wm.iter_markers(profile_text, wm.MARKDOWN)] == [name])

# --- other spellings of the same file (macOS ignores case and accent form) ---
real = isolated.VAULT / "Über.md"
real.write_text("text\n", encoding="utf-8")
decomposed = isolated.VAULT / unicodedata.normalize("NFD", "Café.md")
decomposed.write_text("text\n", encoding="utf-8")
check("a decomposed file name reaches Obsidian composed", settings.vault_relpath(decomposed) == unicodedata.normalize("NFC", "Café.md"))
if (isolated.ROOT / "vault").exists():  # case-insensitive disk, the macOS default
    shouted = isolated.ROOT / "vault" / "ÜBER.MD"
    check("another case finds the note under its real name", settings.vault_relpath(shouted) == "Über.md", settings.vault_relpath(shouted))
    probe_code = f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import settings; print(settings.vault_relpath(settings.Path(sys.argv[1])))"
    lower = isolated.ROOT / "lower.toml"
    lower.write_text(f'vault = "{isolated.ROOT.as_posix()}/vault"\n', encoding="utf-8")
    out = subprocess.run([sys.executable, "-B", "-c", probe_code, str(real)], capture_output=True, text=True, env={**os.environ, "COEDIT_CONFIG": str(lower)})
    check("a vault configured in another case still holds its notes", out.stdout.strip() == "Über.md", out.stdout + out.stderr)
    handle = wm.write_guard.register(shouted)
    for label, call in (("Write", {"tool_name": "Write", "tool_input": {"file_path": str(shouted)}}),
                        ("shell redirect", {"tool_name": "Bash", "tool_input": {"command": f"echo x > '{shouted}'"}})):
        out = run("write_guard.py", stdin=json.dumps({**call, "cwd": "/"}))
        check(f"the hook denies a {label} in another case", '"deny"' in out.stdout and "Über.md" in json.loads(out.stdout)["hookSpecificOutput"]["permissionDecisionReason"], out.stdout + out.stderr)
    wm.write_guard.unregister(handle)
else:
    print("[skip] case-sensitive disk: spelling checks not run")

# --- a config that cannot be used ---
broken = isolated.ROOT / "broken.toml"
broken.write_text('vault = "relative"\n', encoding="utf-8")
note = isolated.VAULT / "n.md"
note.write_text("text\n", encoding="utf-8")
for script, args in (("obs_write.py", ("append", "--file", note, "--content", "x")), ("watch_markers.py", (note,))):
    out = run(script, *args, config=broken)
    check(f"{script} stops on a broken config and names the file", out.returncode == 2 and str(broken) in out.stderr
          and "Traceback" not in out.stderr, out.stderr)
for script in ("obs_write.py", "watch_markers.py"):
    check(f"{script} --help works", run(script, "--help").returncode == 0)
hook = run("write_guard.py", config=broken, stdin=json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": "/"}))
check("the hook ignores a broken config", (hook.returncode, hook.stdout, hook.stderr) == (0, "", ""), hook.stderr)

# --- no config: nothing is written without the explicit flag ---
for suffix in (".md", ".typ", ".tex"):
    f = isolated.ROOT / f"plain{suffix}"
    f.write_text("text\n", encoding="utf-8")
    out = run("obs_write.py", "append", "--file", f, "--content", "new", config=missing)
    check(f"no vault: {suffix} write refuses and names the config", out.returncode == 4 and str(missing) in out.stderr
          and f.read_text() == "text\n", out.stderr)
    out = run("obs_write.py", "append", "--file", f, "--content", "new", "--allow-outside-vault", config=missing)
    check(f"no vault: {suffix} write lands with --allow-outside-vault", out.returncode == 0 and f.read_text() == "text\nnew\n", out.stderr)

# --- Obsidian calls reach the configured vault only ---
argv = wm.eval_argv("(() => 1)()")
check("vault= comes before the command", argv[:3] == [wm.OBSIDIAN, "vault=Vault", "eval"], argv)
node = shutil.which("node")
if node:
    code = wm.eval_argv("ran = 1, 'answer'")[3].removeprefix("code=")
    for base, want in ((str(isolated.VAULT), "answer 1"), ("/elsewhere/Vault", "WRONG-VAULT 0")):
        js = f"let ran = 0; const app = {{vault: {{adapter: {{basePath: {json.dumps(base)}}}}}}}; const out = {code}; console.log(out, ran);"
        out = subprocess.run([node, "-e", js], capture_output=True, text=True)
        check(f"a vault at {'the configured' if want == 'answer 1' else 'another'} path answers {want}", out.stdout.strip() == want, out.stderr)
    for ours, theirs in (("NFC", "NFD"), ("NFD", "NFC")):
        configured = settings.Path(unicodedata.normalize(ours, "/v/Café"))
        with patch.object(wm, "VAULT", configured), patch.object(wm, "VAULT_AS_GIVEN", configured):
            code = wm.eval_argv("'answer'")[3].removeprefix("code=")
        js = f"const app = {{vault: {{adapter: {{basePath: {json.dumps(str(settings.Path(unicodedata.normalize(theirs, '/v/Café'))))}}}}}}}; console.log({code});"
        out = subprocess.run([node, "-e", js], capture_output=True, text=True)
        check(f"a vault configured as {ours} is the same vault when Obsidian says {theirs}", out.stdout.strip() == "answer", out.stdout + out.stderr)
# A stand-in `obsidian` on PATH: whatever it answers, short of a real probe result,
# the note keeps its content and the writer does not report success.
if isolated.WINDOWS:
    print("[skip] Windows: no stand-in obsidian command (it would have to be a real .exe or .com)")
with tempfile.TemporaryDirectory() as bin_dir:
    fake = Path(bin_dir, "obsidian")
    unsandboxed = "import sys, runpy; sys.path.insert(0, %r); import write_guard; write_guard.sandboxed = lambda: False; " \
                  "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')" % str(SCRIPTS)
    for label, body in (("another vault", "echo '=> WRONG-VAULT'"), ("vault not found", "echo 'Vault not found.'"),
                        ("garbage", "echo '=> STATE:{'"), ("nothing", ":"), ("a crash", "exit 1")) if not isolated.WINDOWS else ():
        fake.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        fake.chmod(0o755)
        note.write_text("text\n", encoding="utf-8")
        out = subprocess.run([sys.executable, "-B", "-c", unsandboxed, str(SCRIPTS / "obs_write.py"), "append", "--file", str(note), "--content", "new"],
                             capture_output=True, text=True, timeout=60,
                             env={**os.environ, "OBS_WRITE_NO_WAIT": "1", "PATH": f"{bin_dir}:{os.environ['PATH']}"})
        check(f"Obsidian answers with {label}: refused, note unchanged",
              out.returncode in (2, 3, 4) and note.read_text() == "text\n" and "Traceback" not in out.stderr, (out.returncode, out.stderr))

# --- where the journal lives, and what the examples say ---
probe = [sys.executable, "-B", "-c", f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import obs_write; print(obs_write.JOURNAL)"]
out = subprocess.run(probe, capture_output=True, text=True)
check("the journal defaults to the state folder", out.stdout.strip() == str(isolated.ROOT / "state" / "journal.jsonl"), out.stdout + out.stderr)
for profile in wm.PROFILES.values():
    check(f"{profile.name} examples use the configured name",
          "TODO(sam)" in profile.marker_example and "PAUSE(sam)" in profile.pause_line, profile)
with patch.object(settings, "VAULT", None):
    check("without a vault no path is vault-relative", settings.vault_relpath(note) is None)

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("all settings checks passed")
