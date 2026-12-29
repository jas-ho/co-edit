#!/usr/bin/env python3
"""The co-edit PreToolUse hook: deny direct writes to notes that have a live
co-edit watcher, and run co-edit script calls outside Claude Code's sandbox.

A watcher registers the note it watches (`register`); this file is also the
PreToolUse hook for Claude Code (Write/Edit/MultiEdit/NotebookEdit/Bash) and
Codex (Bash/apply_patch). A direct disk write under a note open in Obsidian
makes the editor reload and drop the user's unsaved typing; the writer
(obs_write.py) goes through the live buffer instead. Agents lose the skill
text to compaction, so the rule is enforced here, not only in SKILL.md.

Registry: one JSON file per watcher under $COEDIT_STATE_DIR/watching
(default ~/.cache/coedit/watching). The watcher holds an exclusive flock on
its entry for its lifetime, so an entry is live exactly while its lock is
held; SIGKILL releases the lock and leaves a stale file the hook cleans up.
On Windows the open handle itself is the lock: nobody can delete a file that
another process holds open, so an entry that can be deleted was stale.

The Bash check is a heuristic over three command families seen in practice:
shell redirects onto the note, `sed -i`/`perl -i` naming it, and inline
Python (`-c` or a heredoc) that names it in a string literal and writes. It
guards a cooperative agent's habits, not an adversary: nested `bash -c`,
escaped quotes inside `python -c "..."`, `$'...'`, `cat <<EOF | python3`,
general variables and `cd` tracking are out of scope. Literal Python write
targets (including a preceding literal shell assignment in an unquoted
heredoc) are distinguished from inputs; ambiguous writes remain denied. The hook fails open on
internal errors and on commands over MAX_COMMAND characters.

Routing: the Obsidian CLI cannot run inside Claude Code's Bash sandbox, so a
Bash call that fits a small whitelist grammar (co-edit script runs plus cd,
assignments and echo; see `routable`) gets dangerouslyDisableSandbox: true.
Everything else is left alone, and native Windows has no sandbox to leave. `sandboxed()` lets the scripts detect a
sandbox they still end up in.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import unicodedata
import uuid
from pathlib import Path

WINDOWS = os.name == "nt"
if not WINDOWS:
    import fcntl

WRITER = "python3 ~/.claude/skills/co-edit/scripts/obs_write.py"


def sandboxed() -> bool:
    """True inside a macOS seatbelt (Claude Code's Bash and Monitor sandbox,
    Codex's sandbox), where the obsidian CLI cannot run. Sandboxes on other
    platforms are not detected."""
    if sys.platform != "darwin":
        return False
    import ctypes
    check = ctypes.CDLL("/usr/lib/libSystem.B.dylib").sandbox_check
    check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]  # variadic: declare fixed args
    check.restype = ctypes.c_int
    return check(os.getpid(), None, 0) != 0


def utf8_streams() -> None:
    """On Windows, read and write piped text as UTF-8 with plain newlines; the default
    there is the old code page, which garbles umlauts and has no emoji."""
    if not WINDOWS:
        return
    for stream, options in ((sys.stdin, {}), (sys.stdout, {"newline": "\n"}),
                            (sys.stderr, {"newline": "\n", "errors": "backslashreplace"})):
        if hasattr(stream, "reconfigure"):  # not under a test's StringIO
            stream.reconfigure(encoding="utf-8", **options)


def state_dir() -> Path:
    """$COEDIT_STATE_DIR, else ~/.cache/coedit: outside the vault; tests set a temp
    one. Defined here because this hook must load without the other scripts."""
    base = os.environ.get("COEDIT_STATE_DIR")
    return Path(base) if base else Path.home() / ".cache" / "coedit"


def fold(path) -> str:
    """Key under which macOS treats two spellings as one file: neither upper/lower
    case nor the composed or decomposed form of an accent matters."""
    return unicodedata.normalize("NFC", str(path)).casefold()


def real_path(path: Path) -> Path:
    """`path` with ~ and symlinks resolved and, on macOS, spelled as on disk.
    Obsidian compares paths exactly, so ~/notes/A.md for ~/Notes/a.md would make
    an open note look closed. A path that cannot be opened is only resolved."""
    path = Path(path).expanduser().resolve()
    if WINDOWS or not hasattr(fcntl, "F_GETPATH"):  # resolve() finds the spelling on disk on Windows
        return path
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            found = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        finally:
            os.close(fd)
    except OSError:
        return path
    found = os.fsdecode(found.split(b"\0", 1)[0])
    return Path(found) if fold(found) == fold(path) else path  # a hard link may answer with its other name


def registry_dir() -> Path:
    return state_dir() / "watching"


def register(note: Path):
    """Publish a live registration for `note`. Keep the returned handle for
    the watcher's lifetime and pass it to `unregister` on exit; the lock is
    held while the file object stays open."""
    d = registry_dir()
    d.mkdir(parents=True, exist_ok=True)
    name = uuid.uuid4().hex
    if WINDOWS:  # an open file cannot be renamed: write the entry in place
        entry = d / f"{name}.json"
        fh = open(entry, "w", encoding="utf-8")
        json.dump({"path": str(real_path(note)), "pid": os.getpid()}, fh)
        fh.flush()
        return fh, entry
    tmp = d / f".{name}.tmp"
    fh = open(tmp, "w+")
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    json.dump({"path": str(real_path(note)), "pid": os.getpid()}, fh)
    fh.flush()
    entry = d / f"{name}.json"
    os.replace(tmp, entry)
    return fh, entry


def unregister(handle) -> None:
    fh, entry = handle
    if WINDOWS:  # an open file cannot be deleted
        fh.close()
    entry.unlink(missing_ok=True)
    fh.close()


def live_paths() -> set[str]:
    """Canonical paths of notes with a live watcher; stale entries removed."""
    d = registry_dir()
    try:
        entries = [p for p in d.iterdir() if p.suffix == ".json"]
    except OSError:
        return set()
    live: set[str] = set()
    for entry in entries:
        try:
            if WINDOWS:
                try:
                    entry.unlink()
                except PermissionError:  # its watcher holds it open
                    live.add(json.loads(entry.read_text(encoding="utf-8"))["path"])
                continue
            with open(entry) as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    live.add(json.load(fh)["path"])
                    continue
                fcntl.flock(fh, fcntl.LOCK_UN)
            entry.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return live


def drive_path(token: str) -> str:
    """Git Bash's /c/Users/x as C:/Users/x; anything else unchanged."""
    return re.sub(r"^/([A-Za-z])(?=/|$)", lambda m: m[1].upper() + ":" + ("" if m.end() < len(token) else "/"), token)


def canonical(token: str, cwd: str) -> str:
    if WINDOWS:
        token, cwd = drive_path(token), drive_path(cwd)
    return str((Path(cwd) / Path(token).expanduser()).resolve())


def names_note(token: str, note: str, cwd: str) -> bool:
    """A bare token equal to the note's basename matches (the command may
    `cd` first); a token with a directory part must resolve to the note."""
    token = token.strip("'\"")
    if not token:
        return False
    if "/" not in token and not (WINDOWS and "\\" in token):
        return fold(token) == fold(os.path.basename(note))
    try:
        return fold(canonical(token, cwd)) == fold(note)
    except (OSError, RuntimeError, ValueError):
        return False


# One left-to-right pass: keep heredoc openers (their quoted delimiter), drop
# other quoted text, so `<<` inside quotes never starts a heredoc.
# A heredoc delimiter is one shell word (quoted pieces may join: 'EOF''x' is
# EOFx); the shell compares against it with the quotes removed.
DELIM_WORD = r"(?:'[^']*'|\"[^\"]*\"|[^\s;&|<>()'\"])+"
OPENER_OR_QUOTED_RE = re.compile(r"(<<-?[ \t]*" + DELIM_WORD + r")|'[^']*'|\"[^\"]*\"")
HEREDOC_RE = re.compile(r"(?<!<)<<(-?)(?!<)[ \t]*(" + DELIM_WORD + ")")
MAX_COMMAND = 100_000  # longer commands are not inspected (hook timeout)
ASSIGN_RE = re.compile(r"[A-Za-z_]\w*=")
INPLACE_FLAG_RE = re.compile(r"-[A-HJ-Za-hj-z]*i")  # -i, -pi, -Ei; not perl -Ilib
PY_WRITE_RE = re.compile(
    r"""open\([^)]*,\s*(?:mode\s*=\s*)?['"][^'"]*[wax+]|\.write\(|write_(?:text|bytes)\(|os\.(?:replace|rename)\("""
)
PY_LITERAL_RE = re.compile(r"'([^'\n]*)'" r'|"([^"\n]*)"')
PY_CMD_RE = re.compile(r"python(?:3(?:\.\d+)?)?")


def split_heredocs(command: str) -> tuple[str, list[str]]:
    """Return (shell text without heredoc bodies, bodies in order)."""
    lines = command.split("\n")
    shell, docs, i = [], [], 0
    while i < len(lines):
        line = lines[i]
        shell.append(line)
        i += 1
        # heredoc operators count only outside comments and quotes
        live = OPENER_OR_QUOTED_RE.sub(lambda m: m.group(1) or "", strip_comments(line))
        for m in HEREDOC_RE.finditer(live):
            end = re.sub(r"['\"\\\\]", "", m.group(2))  # quote removal, as the shell does
            k = i
            while k < len(lines) and (lines[k].lstrip("\t") if m.group(1) else lines[k]) != end:
                k += 1
            if k == len(lines):
                continue  # no terminator: scan the lines as commands, never hide them
            docs.append("\n".join(lines[i:k]))
            i = k + 1
    return "\n".join(shell), docs


def strip_comments(shell: str) -> str:
    """Drop `# ...` to end of line where `#` starts an unquoted word."""
    out, quote, i = [], "", 0
    while i < len(shell):
        c = shell[i]
        if c == "\\" and quote != "'":
            out.append(shell[i:i + 2])
            i += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or shell[i - 1] in " \t\n;&|("):
            while i < len(shell) and shell[i] != "\n":
                i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def segments(shell: str) -> list[list[str]]:
    """Split shell text into simple commands of shell words. Quotes are
    kept, so an operator is exactly an unquoted punctuation word: redirects
    (`>`, `>>`, `&>`, `>|`; a descriptor number is its own word before
    them) stay in the list, separators end a command."""
    lex = shlex.shlex(strip_comments(shell), posix=False, punctuation_chars=";&|<>()\n")
    lex.whitespace = " \t\r"
    lex.commenters = ""
    lex.wordchars += ":@%+,{}[]$!^#" + "".join(c for c in set(shell) if not c.isascii())  # Über.md is one word
    try:
        tokens = list(lex)
    except ValueError:  # unbalanced quote: fall back to plain words
        tokens = shell.split()
    out, cur = [], []
    for tok in tokens:
        if tok and set(tok) <= set(";&|()\n"):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        out.append(cur)
    return out


def unquote(word: str) -> str:
    if len(word) >= 2 and word[0] == word[-1] and word[0] in "'\"":
        return word[1:-1]
    return word


def is_python(word: str) -> bool:
    return PY_CMD_RE.fullmatch(os.path.basename(word)) is not None


def python_write_targets(code: str, hit) -> list[str | None] | None:
    """Prove watched literals are read-only, then resolve literal write targets.

    None means no export exception: a safe write alone cannot prove the rest
    of the code safe. Watched paths may only feed read-mode open() or a direct
    Path(...).read_text()/read_bytes(). A top-level literal alias is accepted
    only when every use of that name feeds one of those reads.
    """
    # These mechanisms can hide writes from the bounded target inspection.
    # Check source text too, so aliases/imports and code inside strings cannot
    # turn a known-safe output into an exemption for another write.
    if re.search(r"\b(?:exec|eval|compile|__import__|getattr|subprocess|shutil|"
                 r"system|popen|link|symlink|unlink|remove)\b|\.\s*open\s*\(", code):
        return None
    import ast  # only Python writes mentioning a watched note need parsing

    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return None
    assignments: dict[str, list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name):
                        assignments.setdefault(name.id, []).append(node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            for name in ast.walk(node.target):
                if isinstance(name, ast.Name):
                    assignments.setdefault(name.id, []).extend([node, node])

    # A name bound by any other Python scope is not a proven path alias.
    for node in ast.walk(tree):
        rebound = []
        if isinstance(node, ast.arg):
            rebound = [node.arg]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            rebound = [node.name]
        elif isinstance(node, ast.ExceptHandler) and node.name:
            rebound = [node.name]
        elif isinstance(node, ast.withitem) and node.optional_vars:
            rebound = [n.id for n in ast.walk(node.optional_vars) if isinstance(n, ast.Name)]
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Del):
            rebound = [node.id]
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            rebound = [node.name]
        elif isinstance(node, ast.MatchMapping) and node.rest:
            rebound = [node.rest]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            if any(a.name == "*" for a in node.names):
                return None  # imported bindings could replace open or Path
            rebound = [a.asname or a.name.split(".")[0] for a in node.names
                       if not (isinstance(node, ast.ImportFrom) and node.module == "pathlib"
                               and a.name == "Path" and a.asname is None)]
        for name in rebound:
            assignments.setdefault(name, []).extend([node, node])
    if "Path" in assignments or "open" in assignments:
        return None

    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def read_use(node):
        call = parents.get(node)
        if not (isinstance(call, ast.Call) and call.args and call.args[0] is node
                and isinstance(call.func, ast.Name)):
            return False
        if call.func.id == "open":
            # Unknown kwargs/openers or duplicate modes cannot prove a read.
            if len(call.args) > 2 or any(k.arg not in {"mode", "encoding", "errors", "newline", "buffering", "closefd"}
                                         for k in call.keywords):
                return False
            modes = call.args[1:] + [k.value for k in call.keywords if k.arg == "mode"]
            return not modes or (len(modes) == 1 and isinstance(modes[0], ast.Constant)
                                 and modes[0].value in ("r", "rb", "rt"))
        if call.func.id == "Path" and len(call.args) == 1 and not call.keywords:
            method = parents.get(call)
            invocation = parents.get(method)
            return (isinstance(method, ast.Attribute) and method.value is call
                    and method.attr in {"read_text", "read_bytes"}
                    and isinstance(invocation, ast.Call) and invocation.func is method)
        return False

    watched = [node for node in ast.walk(tree)
               if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))
               and hit(os.fsdecode(node.value))]
    if not watched:
        return None
    for node in watched:
        if read_use(node):
            continue
        binding = parents.get(node)
        if not (isinstance(binding, ast.Assign) and parents.get(binding) is tree
                and binding.value is node and len(binding.targets) == 1
                and isinstance(binding.targets[0], ast.Name)):
            return None
        name = binding.targets[0].id
        uses = [use for use in ast.walk(tree)
                if isinstance(use, ast.Name) and use.id == name and isinstance(use.ctx, ast.Load)]
        if len(assignments.get(name, [])) != 1 or not uses or not all(read_use(use) for use in uses):
            return None

    def literal(node, seen=frozenset()):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value if not any(c in node.value for c in "$`\\") else None
        if isinstance(node, ast.Name) and node.id not in seen and len(assignments.get(node.id, [])) == 1:
            return literal(assignments[node.id][0], seen | {node.id})
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Path" and len(node.args) == 1:
            return literal(node.args[0], seen)
        return None

    def path_receiver(node, seen=frozenset()):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Path":
            return True
        if isinstance(node, ast.Name) and node.id not in seen and len(assignments.get(node.id, [])) == 1:
            return path_receiver(assignments[node.id][0], seen | {node.id})
        return False

    def open_target(node):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open" and node.args:
            return literal(node.args[0])
        return None

    targets = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "open":
            mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "mode"), ast.Constant("r"))
            mode = literal(mode)
            if mode is None or any(c in mode for c in "wax+"):
                targets.append(open_target(node))
        elif isinstance(func, ast.Attribute):
            if func.attr in {"write_text", "write_bytes"}:
                targets.append(literal(func.value))
            elif func.attr in {"write", "writelines", "truncate"}:
                targets.append(open_target(func.value))
            elif func.attr in {"replace", "rename"}:
                if isinstance(func.value, ast.Name) and func.value.id == "os":
                    if len(node.args) != 2 or node.keywords:
                        targets.append(None)
                    else:
                        targets.extend(literal(arg) for arg in node.args)
                elif func.attr == "rename" or path_receiver(func.value) or len(node.args) < 2:
                    # str.replace needs old and new; a one-argument/keyword
                    # replacement on an unknown receiver may be a Path write.
                    targets.append(literal(func.value))
                    targets.append(literal(node.args[0]) if node.args else None)
    return targets


def bash_target(command: str, notes: set[str], cwd: str) -> str | None:
    command = command.replace("\\\n", " ")
    if len(command) > MAX_COMMAND or not any(fold(os.path.basename(n)) in fold(command) for n in notes):
        return None
    shell, docs = split_heredocs(command)

    def hit(word: str) -> str | None:
        return next((n for n in notes if names_note(word, n, cwd)), None)

    def code_hit(code: str) -> str | None:
        if not PY_WRITE_RE.search(code):
            return None
        mentioned = next((found for m in PY_LITERAL_RE.finditer(code)
                          if (found := hit(m.group(1) or m.group(2) or ""))), None)
        if not mentioned:
            return None
        targets = python_write_targets(code, hit)
        if targets is not None and targets and all(t is not None and not hit(t) for t in targets):
            return None
        return mentioned

    assigned = {w.partition("=")[0]: unquote(w.partition("=")[2])
                for words in segments(shell) if words and all(ASSIGN_RE.match(x) for x in words)
                for w in words}
    doc_index = 0
    literal_shell: dict[str, str] = {}
    leading_assignments = True
    # segments() drops control operators; assignments separated by &&/|| or
    # pipelines/backgrounding are not proven to have executed in this shell.
    unconditional_assignments = not re.search(r"[&|]", shell)
    for words in segments(shell):
        heredocs = sum(1 for w in words if w in ("<<", "<<-"))
        bodies = docs[doc_index:doc_index + heredocs]
        doc_index += heredocs
        original = words[:]
        if unconditional_assignments and leading_assignments and words and all(ASSIGN_RE.match(w) for w in words):
            for word in words:
                key, _, value = word.partition("=")
                value = unquote(value)
                if re.fullmatch(r"/[A-Za-z0-9_./-]+", value):
                    literal_shell[key] = value
                else:
                    literal_shell.pop(key, None)
        if words and not all(ASSIGN_RE.match(w) for w in words):
            leading_assignments = False
            if ASSIGN_RE.match(words[0]):
                literal_shell.clear()  # command-scoped assignment/redirection ordering
        while words and ASSIGN_RE.match(words[0]):
            words = words[1:]  # VAR=value prefixes
        # Redirect targets: the word after any operator ending in `>`/`>|`.
        for op, target in zip(words, words[1:]):
            if set(op) <= set("&>|") and op.endswith((">", ">|")) and (found := hit(target)):
                return found
        program = os.path.basename(words[0]) if words else ""
        if program in ("sed", "perl") and any(INPLACE_FLAG_RE.match(w) for w in words[1:]):
            if found := next(filter(None, map(hit, words[1:])), None):
                return found
        if not words or not is_python(words[0]):
            if words:
                literal_shell.clear()  # preceding commands could rebind a variable
            continue
        if coedit_script(words, assigned):
            continue  # the writer's arguments and stdin body are data
        if "-c" in words[:-1] and (found := code_hit(unquote(words[words.index("-c") + 1]))):
            return found
        for body in bodies:
            # Only expand a simple known assignment for an unquoted heredoc.
            quoted = any(w in ("<<", "<<-") and i + 1 < len(original)
                         and any(c in original[i + 1] for c in "'\"\\")
                         for i, w in enumerate(original))
            if not quoted:
                body = re.sub(r"\$([A-Za-z_]\w*)|\$\{([A-Za-z_]\w*)\}",
                              lambda m: literal_shell.get(m[1] or m[2], m[0]), body)
            if found := code_hit(body):
                return found
        literal_shell.clear()
    return None


def patch_targets(patch: str) -> list[str]:
    prefixes = ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: ")
    return [line.split(": ", 1)[1].strip() for line in patch.splitlines()
            if line.startswith(prefixes)]


def check(payload: dict) -> str | None:
    """Return the protected note a tool call would write directly, if any."""
    notes = live_paths()
    if not notes:
        return None
    tool = payload.get("tool_name")
    args = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or os.getcwd()

    def watched(target: str) -> str | None:
        key = fold(canonical(target, cwd))
        return next((n for n in notes if fold(n) == key), None)

    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        path = args.get("file_path") or args.get("notebook_path")
        return watched(path) if path else None
    command = args.get("command")
    if not isinstance(command, str):
        return None
    if tool == "apply_patch" or command.lstrip().startswith("*** Begin Patch"):
        for target in patch_targets(command):
            if note := watched(target):
                return note
        return None
    if tool in ("Bash", "exec_command", "shell"):
        return bash_target(command, notes, cwd)
    if WINDOWS and tool == "PowerShell":
        return powershell_target(command, notes)
    return None


def powershell_target(command: str, notes: set[str]) -> str | None:
    """The watched note a PowerShell command names, reads included: PowerShell is not
    parsed, and the same work can be done through Bash, where it is."""
    text = fold(command)
    return next((n for n in notes if re.search(
        r"(?<![\w.-])" + re.escape(fold(os.path.basename(n))) + r"(?![\w-])", text)), None)


def deny_reason(note: str) -> str:
    return (
        f"{note} has a live co-edit watcher; a direct disk write makes Obsidian "
        "reload it and drop the user's unsaved typing. Write through the writer: "
        f"{WRITER} answer|resolve|edit|suggest --file {shlex.quote(note)} --target TOKEN "
        "(see --help). To process the note read-only, pipe it in "
        "(cat note | python3 -c ...). For an intentional whole-file rewrite, "
        "ask the user to save and close the note first."
        + (" From PowerShell every command that names the note is refused: use the Bash tool." if WINDOWS else "")
    )


# Routing. The Obsidian CLI cannot run inside Claude Code's Bash sandbox, so a
# Bash call that only runs co-edit scripts is marked to run unsandboxed (it still
# goes through the normal permission flow). This is a whitelist GRAMMAR, not a
# shell parser: anything it does not recognise keeps the call sandboxed, and a
# writer that finds itself sandboxed exits 4 saying so. The grammar:
#   call     := assign* command ((";" | "&&" | newline) command)*
#   assign   := NAME=value              (only before the first command)
#   command  := python | "cd" word | "echo" word*
#   python   := ("python3" | "python") ["-u" | "-B"]* script arg*
#               [N>&M] [<<'DELIM' | << "DELIM"]   (quoted heredoc: stdin data)
#   (arguments may be words or $NAME; they are data to the trusted script)
#   script   := the bundled obs_write.py or watch_markers.py, as an absolute
#               path (~ and $HOME expanded where the shell would), or $NAME /
#               "$NAME" assigned such a path earlier in the call
#   word     := bare [A-Za-z0-9_@%+=:,./~^-] text | '...' | "..." without
#               $ ` \ (except exactly "$NAME", "$HOME/..." or "... $? ...")
# Adjacent literal pieces join into one word, as in the shell; a variable must
# be a whole word. A backslash is only accepted as a line continuation after
# whitespace.
SCRIPTS_DIR = Path(__file__).resolve().parent
COEDIT_SCRIPTS = {str(SCRIPTS_DIR / "obs_write.py"), str(SCRIPTS_DIR / "watch_markers.py")}
BARE_RE = re.compile(r"(?:\$\{?HOME\}?(?=/))?[A-Za-z0-9_@%+=:,./~^-]+")
VAR_RE = re.compile(r"\$\{?([A-Za-z_]\w*)\}?")
ASSIGN_START_RE = re.compile(r"([A-Za-z_]\w*)=")
HEREDOC_OP_RE = re.compile(r"<<(-?)[ \t]*(['\"])([A-Za-z_][\w.-]*)\2(?=[ \t\n;&<]|$)")
DUP_RE = re.compile(r"[0-9]>&[0-9]")
BOUNDARY = " \t\n;&<"


def coedit_script(words: list[str], assigned: dict[str, str]) -> str | None:
    """The bundled co-edit script a python simple command runs, else None
    (for the write check, which treats that call's stdin as data)."""
    if not words or not is_python(words[0]):
        return None
    rest = [unquote(w) for w in words[1:]]
    while rest and rest[0] in ("-u", "-B"):
        rest = rest[1:]
    if not rest:
        return None
    script = rest[0]
    if (m := VAR_RE.fullmatch(script)):
        script = assigned.get(m.group(1), "")
    script = os.path.expanduser(_home(script))
    if WINDOWS:
        script = drive_path(script)
    if not os.path.isabs(script):
        return None
    resolved = str(Path(script).resolve())
    return resolved if resolved in COEDIT_SCRIPTS else None


SPECIAL_VARS = {"PATH", "HOME", "IFS", "ENV", "BASH_ENV", "CDPATH", "FPATH", "ZDOTDIR", "PS1", "PS2",
                "PS3", "PS4", "PROMPT_COMMAND", "GLOBIGNORE", "SHELLOPTS", "BASHOPTS", "TMPDIR", "PWD",
                "OLDPWD", "UID", "EUID", "GID", "EGID", "PPID", "MAIL", "HOST", "USER", "LANG", "TERM"}
SPECIAL_PREFIXES = ("PYTHON", "LD_", "DYLD_", "BASH_", "ZSH", "UV_")


def assignable(name: str) -> bool:
    """A call may only assign short uppercase names (W, F, OLD, OLD1: up to four
    letters and two digits) that are not set in the environment and are not
    shell or Python specials. PATH=/tmp would swap python3, zsh's lowercase
    `path` is the PATH array, and integer specials such as OPTIND evaluate
    their value arithmetically, running any $(...) inside a subscript."""
    return (re.fullmatch(r"[A-Z]{1,4}[0-9]{0,2}", name) is not None and name not in os.environ
            and name not in SPECIAL_VARS and not name.startswith(SPECIAL_PREFIXES))


def _home(text: str) -> str:
    return re.sub(r"^\$\{?HOME\}?(?=/)", lambda _: os.path.expanduser("~"), text)


def _lex(command: str) -> list[tuple] | None:
    """Tokens (kind, value) of a call inside the routing grammar, else None."""
    tokens, heredocs, i, n = [], [], 0, len(command)

    def piece_at(j):
        """(piece, end) for one quoted or bare piece at j, else (None, j).
        A piece is ("text", str, flags) or ("var", NAME)."""
        c = command[j] if j < n else ""
        if c == "'":
            k = command.find("'", j + 1)
            return (None, j) if k < 0 else (("text", command[j + 1:k], ""), k + 1)
        if c == '"':
            k = command.find('"', j + 1)
            body = command[j + 1:k] if k >= 0 else ""
            if k < 0 or "`" in body or "\\" in body:
                return None, j
            if (m := VAR_RE.fullmatch(body)):
                return ("var", m.group(1)), k + 1
            if re.fullmatch(r"\$\{?HOME\}?/[^$]*", body):
                return ("text", _home(body), ""), k + 1
            if "$" in body.replace("$?", ""):
                return None, j
            return ("text", body, "status" if "$?" in body else ""), k + 1
        if c == "$" and not command.startswith(("$HOME/", "${HOME}/"), j):
            m = VAR_RE.match(command, j)
            return (None, j) if not m else (("var", m.group(1)), m.end())
        if (m := BARE_RE.match(command, j)):
            return ("bare", m.group(0), ""), m.end()
        return None, j

    def value_at(j):
        """(token, end) for one shell word at j: adjacent literal pieces join
        (as in the shell); a variable must be the whole word."""
        pieces = []
        while j < n and command[j] not in BOUNDARY + "\\":
            piece, j = piece_at(j)
            if piece is None:
                return None, j
            pieces.append(piece)
        if len(pieces) == 1 and pieces[0][0] == "var":
            return pieces[0], j
        if not pieces or any(p[0] == "var" for p in pieces):
            return None, j
        if pieces[0][0] == "bare":  # ~ and $HOME expand only at the start of an unquoted word
            pieces[0] = ("bare", os.path.expanduser(_home(pieces[0][1])), "")
        return ("word", "".join(p[1] for p in pieces), "status" if any(p[2] for p in pieces) else ""), j

    while i < n:
        c = command[i]
        if c in " \t":
            i += 1
        elif c == "\\" and command[i + 1:i + 2] == "\n" and (i == 0 or command[i - 1] in " \t"):
            i += 2
        elif c == "\n":
            tokens.append(("sep",))
            i += 1
            for dash, delim in heredocs:  # heredoc bodies are data, never tokens
                while i < n:
                    end = command.find("\n", i)
                    line = command[i:end if end >= 0 else n]
                    i = n if end < 0 else end + 1
                    if (line.lstrip("\t") if dash else line) == delim:
                        break
                else:
                    return None
            heredocs = []
        elif command.startswith("&&", i) or c == ";":
            tokens.append(("sep",))
            i += 2 if c == "&" else 1
        elif (m := HEREDOC_OP_RE.match(command, i)):
            heredocs.append((m.group(1), m.group(3)))
            tokens.append(("heredoc",))
            i = m.end()
        elif (m := DUP_RE.match(command, i)):
            tokens.append(("dup",))
            i = m.end()
        elif (m := ASSIGN_START_RE.match(command, i)) and (not tokens or tokens[-1] == ("sep",)):
            token, end = value_at(m.end()) if m.end() < n and command[m.end()] not in BOUNDARY else (("word", "", ""), m.end())
            if token is None:
                return None
            tokens.append(("assign", m.group(1), token))
            i = end
        else:
            token, end = value_at(i)
            if token is None:
                return None
            tokens.append(token)
            i = end
    return None if heredocs else tokens


def routable(command: str) -> bool:
    """True when the call fits the routing grammar and runs a co-edit script."""
    tokens = _lex(command.replace("\r", ""))
    if not tokens:
        return False
    commands, current = [], []
    for token in tokens + [("sep",)]:
        if token == ("sep",):
            if current:
                commands.append(current)
            current = []
        else:
            current.append(token)
    assigned: dict[str, str] = {}
    runs = False
    started = False  # a command ran: later assignments may be conditional (&&)
    for cmd in commands:
        if all(t[0] == "assign" for t in cmd):
            if started or any(t[2][0] != "word" or t[2][2] or not assignable(t[1]) for t in cmd):
                return False  # plain assignments, only before the first command
            assigned.update((t[1], t[2][1]) for t in cmd)
            continue
        started = True
        head = cmd[0][1] if cmd[0][0] == "word" and not cmd[0][2] else None
        plain = [t for t in cmd[1:] if t[0] == "word"]
        if head == "cd" and len(cmd) == 2 and len(plain) == 1 and not plain[0][2]:
            continue
        if head == "echo" and len(plain) == len(cmd) - 1:
            continue
        if head not in ("python3", "python"):
            return False
        rest = cmd[1:]
        while rest and rest[0][0] == "word" and rest[0][1] in ("-u", "-B"):
            rest = rest[1:]
        if not rest:
            return False
        script = assigned.get(rest[0][1], "") if rest[0][0] == "var" else rest[0][1]
        if not os.path.isabs(script) or str(Path(script).resolve()) not in COEDIT_SCRIPTS:
            return False
        if any(t[0] == "assign" or (t[0] == "word" and t[2]) for t in rest[1:]):
            return False
        runs = True
    return runs


def unsandbox(payload: dict) -> dict | None:
    """Claude Code Bash input with dangerouslyDisableSandbox set, or None."""
    args = payload.get("tool_input") or {}
    command = args.get("command")
    if (payload.get("tool_name") != "Bash" or "CLAUDE_PROJECT_DIR" not in os.environ
            or not isinstance(command, str) or "dangerouslyDisableSandbox" in args
            or len(command) > MAX_COMMAND or not routable(command)):
        return None
    return {**args, "dangerouslyDisableSandbox": True}


def main() -> int:
    try:
        payload = json.load(sys.stdin.buffer)  # bytes: JSON is UTF-8 whatever the console's encoding
        note = check(payload)
        updated = None if note or WINDOWS else unsandbox(payload)
    except Exception as e:  # fail open: a guard bug must not block unrelated work
        print(f"coedit write guard error (allowed): {e}", file=sys.stderr)
        return 0
    if note:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": deny_reason(note),
        }}))
    elif updated:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": updated,
        }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
