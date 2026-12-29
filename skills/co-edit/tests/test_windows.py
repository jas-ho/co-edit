#!/usr/bin/env python3
"""What differs on Windows: path spellings, files held open by another program, the
console encoding, and PowerShell. The parts that need Windows are skipped elsewhere."""

import isolated  # (first: temporary config, vault and state)
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import obs_write as ow  # noqa: E402
import state  # noqa: E402
import watch_markers as wm  # noqa: E402
import write_guard as wg  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    print(f"[{'ok' if cond else 'FAIL'}] {name}" + (f": {detail!a}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def raised(call):
    try:
        call()
    except Exception as e:
        return e
    return None


# --- everywhere: text rules ---
for given, want in (("/c/Users/x/a.md", "C:/Users/x/a.md"), ("/D/a.md", "D:/a.md"), ("/c", "C:/"),
                    ("/cat/a.md", "/cat/a.md"), ("C:/a.md", "C:/a.md"), ("c/a.md", "c/a.md")):
    check(f"Git Bash path {given}", wg.drive_path(given) == want, wg.drive_path(given))
NOTES = {os.path.join("Notes", "Über uns.md")}
for command, hit in ((r"Set-Content 'C:\Users\x\Notes\Über uns.md' 'x'", True), ("'x' > '.\\ÜBER UNS.md'", True),
                     ("Get-Content 'Über uns.md.bak'", True), ("Set-Content 'Nicht über uns.md' 'x'", True),
                     ("Set-Content 'x-Über uns.md' 'x'", False), ("Get-ChildItem", False)):
    check(f"PowerShell {command}", (wg.powershell_target(command, NOTES) is not None) == hit)

# --- everywhere: waiting for a file another program has open ---
with tempfile.TemporaryDirectory() as tmp, patch.object(state, "WINDOWS", True), patch.object(state.time, "sleep"):
    source, target = Path(tmp, "new"), Path(tmp, "note.typ")
    source.write_text("new")
    target.write_text("old")
    real, busy = os.replace, [PermissionError("in use")] * 3
    with patch.object(state.os, "replace", side_effect=lambda a, b: real(a, b) if not busy else (_ for _ in ()).throw(busy.pop())):
        state.replace(source, target)
    check("a short lock is waited out", target.read_text() == "new" and not busy)
    with patch.object(state.os, "replace", side_effect=PermissionError("in use")) as tried:
        check("a lasting lock is reported", isinstance(raised(lambda: state.replace(source, target)), PermissionError)
              and tried.call_count == state.REPLACE_TRIES)

    def user_saves():
        target.write_text("typed meanwhile")

    with patch.object(state.os, "replace", side_effect=PermissionError("in use")), \
         patch.object(ow.Path, "unlink"), patch.object(state.time, "sleep", side_effect=lambda _: user_saves()):
        landed, detail = ow.file_write(target, "new", "ours")
    check("a file saved while we waited is left alone", not landed and "changed while" in detail
          and target.read_text() == "typed meanwhile", detail)

if not isolated.WINDOWS:
    print("[skip] not Windows: open files, console encoding, hook and command lookup not run")
else:
    # Children run without Python's UTF-8 mode, as for a user, even if this process has it.
    CHILD = {**os.environ, "OBS_WRITE_NO_WAIT": "1", "PYTHONUTF8": "0"}
    CHILD.pop("PYTHONIOENCODING", None)

    def run(script, *args, stdin=""):
        return subprocess.run([sys.executable, "-B", str(SCRIPTS / script), *map(str, args)], input=stdin.encode("utf-8"),
                              capture_output=True, timeout=60, env=CHILD)

    folder = isolated.ROOT / "Größe"
    folder.mkdir()
    paper = folder / "Über.typ"
    text = "= Titel\nText. // TODO(robin): schöner 😀 → bitte ;;\n"
    paper.write_bytes(text.encode("utf-8"))

    # --- encoding, through the real scripts ---
    out = run("obs_write.py", "append", "--file", paper, "--allow-outside-vault", stdin="Grüße 😀 aus Łódź\r\n")
    after = paper.read_bytes().decode("utf-8")
    check("piped text lands as UTF-8, the rest stays", out.returncode == 0 and after.startswith(text)
          and after[len(text):].strip("\n") == "Grüße 😀 aus Łódź" and "\r" not in after,
          (out, paper.read_bytes()))
    check("output has plain newlines", out.stdout.startswith(b"ok\n"), out.stdout)
    watcher = subprocess.Popen([sys.executable, "-B", "-u", str(SCRIPTS / "watch_markers.py"), str(paper), "--poll", "0.2"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=CHILD)
    lines = []
    reader = threading.Thread(target=lambda: lines.extend(iter(watcher.stdout.readline, b"")), daemon=True)
    reader.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not any("schöner 😀 → bitte".encode("utf-8") in line for line in lines):
        time.sleep(0.1)
    check("the watcher prints the request as UTF-8", any("schöner 😀 → bitte".encode("utf-8") in line for line in lines), lines)
    check("the watched file is live", wg.live_paths() == {str(paper)}, wg.live_paths())

    # --- the hook, with every spelling a tool call may use ---
    bash_path = "/" + paper.as_posix().replace(":", "", 1)
    bash_path = "/" + bash_path[1].lower() + bash_path[2:]
    for label, call in (
            ("Write", {"tool_name": "Write", "tool_input": {"file_path": str(paper)}}),
            ("Write with forward slashes", {"tool_name": "Write", "tool_input": {"file_path": paper.as_posix()}}),
            ("Edit in another case", {"tool_name": "Edit", "tool_input": {"file_path": str(paper).upper()}}),
            ("Edit with a Git Bash path", {"tool_name": "Edit", "tool_input": {"file_path": bash_path}}),
            ("redirect to a Git Bash path", {"tool_name": "Bash", "tool_input": {"command": f"echo x > '{bash_path}'"}}),
            ("redirect to a Windows path", {"tool_name": "Bash", "tool_input": {"command": f"echo x > '{paper}'"}}),
            ("redirect after cd", {"tool_name": "Bash", "tool_input": {"command": f"cd '{bash_path.rsplit('/', 1)[0]}' && echo x > Über.typ"}}),
            ("inline Python with an escaped path", {"tool_name": "Bash", "tool_input": {
                "command": "python3 - <<'EOF'\nopen(%s, 'w').write('x')\nEOF" % json.dumps(str(paper), ensure_ascii=False)}}),
            ("PowerShell", {"tool_name": "PowerShell", "tool_input": {"command": f"Set-Content '{paper}' x"}})):
        for escaped in (True, False):
            out = run("write_guard.py", stdin=json.dumps({**call, "cwd": str(isolated.ROOT)}, ensure_ascii=escaped))
            check(f"the hook denies: {label}{'' if escaped else ', raw UTF-8'}", b'"deny"' in out.stdout, out)
    writer_call = {"tool_name": "Bash", "cwd": str(isolated.ROOT), "tool_input": {"command":
                   f"python3 ~/.claude/skills/co-edit/scripts/obs_write.py answer --file '{bash_path}' --target t1 <<'EOF'\nUse f.write(x).\nEOF"}}
    out = run("write_guard.py", stdin=json.dumps(writer_call))
    check("the hook leaves writer calls alone", (out.returncode, out.stdout) == (0, b""), out)

    # --- files held open ---
    with open(paper, encoding="utf-8"):
        out = run("obs_write.py", "append", "--file", paper, "--content", "zu spät", "--allow-outside-vault")
    check("a file another program keeps open is refused, not half written", out.returncode != 0 and b"Traceback" not in out.stderr
          and "zu spät" not in paper.read_text(encoding="utf-8") and not list(folder.glob("*.obswrite")), out)
    handle = open(paper, encoding="utf-8")
    threading.Timer(0.3, handle.close).start()
    landed = ow.file_write(paper, paper.read_text(encoding="utf-8"), paper.read_text(encoding="utf-8") + "danach\n")
    check("a file that is released in time is written", landed == (True, "file-write-ok")
          and paper.read_text(encoding="utf-8").endswith("danach\n"), landed)
    watcher.kill()
    watcher.wait(timeout=10)
    check("a killed watcher no longer protects", wg.live_paths() == set() and not list(wg.registry_dir().iterdir()))

    # --- the command that answers is Obsidian.com, not the app Obsidian.exe ---
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy(os.path.join(os.environ["SystemRoot"], "System32", "where.exe"), Path(tmp, "Obsidian.com"))
        Path(tmp, "Obsidian.exe").touch()  # not a program: starting it would fail
        with patch.dict(os.environ, {"PATH": tmp + os.pathsep + os.environ["PATH"], "PATHEXT": ".EXE;.COM"}):
            ok, _, error = ow.obsidian_eval("1")
            check("Obsidian.com is the program that runs", "eval-unavailable" not in error and "eval-code" not in error, error)
            check("and is found whatever PATHEXT says", shutil.which(wm.OBSIDIAN) is not None)

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("all Windows checks passed")
