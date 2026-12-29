"""Target tokens: stable identity for co-edit ID writes.

Whoever shows the agent a marker mints a token for it. The token names an
immutable binding: the marker's thread (Markdown) or span with WINDOW_CONTEXT raw
characters on each side, minted only if that window's text occurs exactly once
in the note, plus the marker's source, offsets, edge flags, a display hash and,
when the full line(s) were shown and no markup spanning lines touches them, a
line hash. A write finds the window exactly once in the current note (edges
checked after counting), and a full-note parse must show a live marker of the
same type and text there with the same scope. Nothing parses an excerpt.

This module never parses notes itself: callers pass the profile's candidates as
(qualified (type, text), candidate) pairs, so the watcher and the writer share it
without importing each other.
"""

import hashlib
import json
import math
import os
import re
import time
from pathlib import Path

import state
from profiles import (CRITIC_COMMENT_RE, MARKDOWN, critic_thread, line_bounds, spanning_marks,
                      thread_scope, touches)

WINDOW_CONTEXT = 20  # raw characters on each side of the scope
EXCERPT_EXTRA = 40  # display: the window plus this much on each side
WORK_LIMIT = 50_000_000  # occurrences of a source times window length
SHOW_LIMIT = 200_000  # characters `show` may print
RETENTION_S = 14 * 24 * 3600
SCHEMA = 1


class TargetError(Exception):
    """A refusal code (`target-changed`, ...) plus an optional detail."""

    def __init__(self, code: str, detail: str | None = None):
        super().__init__(code)
        self.code, self.detail = code, detail


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def canonical(binding: dict) -> str:
    return json.dumps(binding, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def token_of(binding: dict) -> str:
    return "t" + sha(canonical(binding))[:32]


def scope_of(raw: str, profile, span: tuple[int, int], cache: dict | None = None) -> tuple[int, int]:
    """The marker's thread in Markdown, the marker span in Typst/LaTeX. With a
    `cache` for this `raw`, one walk serves every member of a thread: all of a
    CriticMarkup thread's comments have the same thread_scope."""
    if profile is not MARKDOWN:
        return span
    if cache is None:
        return thread_scope(raw, span)
    scopes = cache.setdefault("scopes", {})
    if span not in scopes:
        if "comments" not in cache:
            cache["comments"] = list(CRITIC_COMMENT_RE.finditer(raw))
        comments = cache["comments"]
        scope = thread_scope(raw, span, comments)
        thread = critic_thread(raw, span, comments)
        for member in thread.comments if thread else ():
            scopes[member.span()] = scope
        scopes[span] = scope
    return scopes[span]


def window_of(raw: str, scope: tuple[int, int]) -> tuple[int, int]:
    return max(0, scope[0] - WINDOW_CONTEXT), min(len(raw), scope[1] + WINDOW_CONTEXT)


def occurs_once(raw: str, text: str) -> bool:
    """Exactly one occurrence, overlapping ones counted."""
    first = raw.find(text)
    return first != -1 and raw.find(text, first + 1) == -1


def occurrences(raw: str, text: str):
    """Start offsets of every occurrence, overlapping ones included."""
    at = raw.find(text)
    while at != -1:
        yield at
        at = raw.find(text, at + 1)


def excerpt(raw: str, span: tuple[int, int], window: tuple[int, int]) -> str:
    """The one-line display of a copy: JSON [before, source, after] over its window
    plus EXCERPT_EXTRA each side. Escapes everything; never used for matching."""
    lo, hi = max(0, window[0] - EXCERPT_EXTRA), min(len(raw), window[1] + EXCERPT_EXTRA)
    return json.dumps([raw[lo:span[0]], raw[span[0]:span[1]], raw[span[1]:hi]])


def spanning_touch(raw: str, lines: tuple[int, int], spanning=None) -> bool:
    """Markup spanning lines touches these line(s) and reaches beyond them: it
    decides `--old` eligibility from text outside them. A mark wholly inside the
    lines (a two-line highlight in a two-line thread) has its delimiters in them."""
    spanning = spanning_marks(raw) if spanning is None else spanning
    return any((touches(*lines, lo, hi) or lo <= lines[0] < hi) and not (lines[0] <= lo and hi <= lines[1])
               for lo, hi, _ in spanning)


def line_hash(raw: str, scope: tuple[int, int], shown: bool, spanning=None) -> str | None:
    """The line witness: the scope's full line(s), if they were shown in full and
    no markup spanning lines touches them; else None."""
    lines = line_bounds(raw, scope)
    if not shown or spanning_touch(raw, lines, spanning):
        return None
    return sha(raw[slice(*lines)])


def lines_fit(raw: str, profile, span: tuple[int, int], width: int, cache: dict | None = None) -> bool:
    """The marker's scope line(s) each fit a display of `width` characters, so an
    event that prints them prints them in full (watcher events cut at 2,000)."""
    lo, hi = line_bounds(raw, scope_of(raw, profile, span, cache))
    return all(len(row) <= width for row in raw[lo:hi].split("\n"))


def resolved(path) -> Path:
    """Every public entry point keys bindings and stores by the resolved path."""
    return Path(path).expanduser().resolve()


def bind(raw: str, profile, path: Path, qualified: tuple[str, str], candidate,
         lines_shown: bool, window: tuple[int, int] | None = None, cache: dict | None = None) -> dict:
    """The binding for one live marker, or TargetError: `target-not-unique`
    (another copy has identical surroundings) or `target-too-costly`. `window`
    overrides the fixed one (renewal keeps the old mapped window). `cache`, shared
    across calls on the same `raw`, holds its comment matches, spanning marks and
    source counts."""
    cache = {} if cache is None else cache
    path = resolved(path)
    if "spanning" not in cache:
        cache["spanning"] = spanning_marks(raw)
    a, b = candidate.span
    scope = scope_of(raw, profile, candidate.span, cache)
    lo, hi = window or window_of(raw, scope)
    src = raw[a:b]
    if ("count", src) not in cache:
        cache["count", src] = sum(1 for _ in occurrences(raw, src))
    if cache["count", src] * (hi - lo) > WORK_LIMIT:
        raise TargetError("target-too-costly")
    if not occurs_once(raw, raw[lo:hi]):
        raise TargetError("target-not-unique")
    return {
        "v": SCHEMA, "path": str(path), "profile": profile.name,
        "type": qualified[0], "text": qualified[1], "src": src,
        "window": sha(raw[lo:hi]), "left": a - lo, "right": hi - b,
        "at_start": lo == 0, "at_end": hi == len(raw),
        "scope": [scope[0] - a, scope[1] - a],
        "shown": sha(excerpt(raw, candidate.span, (lo, hi))),
        "lines": line_hash(raw, scope, lines_shown, cache["spanning"]),
    }


def match(raw: str, profile, binding: dict, candidates) -> tuple[object, tuple[int, int]]:
    """Write-rule steps 2 and 3: (candidate, window) of the bound marker in `raw`,
    else TargetError `target-changed` or `target-too-costly`."""
    if binding["profile"] != profile.name:
        raise TargetError("target-changed")
    src, left, right = binding["src"], binding["left"], binding["right"]
    starts = list(occurrences(raw, src))
    if len(starts) * (left + len(src) + right) > WORK_LIMIT:
        raise TargetError("target-too-costly")
    hits = [(at - left, at + len(src) + right) for at in starts
            if at - left >= 0 and at + len(src) + right <= len(raw)
            and sha(raw[at - left:at + len(src) + right]) == binding["window"]]
    if len(hits) != 1:
        raise TargetError("target-changed")
    lo, hi = hits[0]
    if (binding["at_start"] and lo != 0) or (binding["at_end"] and hi != len(raw)):
        raise TargetError("target-changed")
    span = (lo + left, lo + left + len(src))
    found = [c for q, c in candidates if c.span == span and tuple(q) == (binding["type"], binding["text"])]
    if len(found) != 1 or scope_of(raw, profile, span) != (span[0] + binding["scope"][0], span[0] + binding["scope"][1]):
        raise TargetError("target-changed")
    return found[0], (lo, hi)


def renew(after: str, profile, path: Path, binding: dict, span: tuple[int, int], window: tuple[int, int],
          edit, lines_ok: bool, candidates) -> dict | None:
    """The renewed binding of the written target in `after`, or None (spec:
    renewal of the written target). `edit` (start, stop, insertion) passed the
    window branch, so it lies inside `window`; the new window is that window mapped
    through it, never recomputed, so every character of evidence is kept."""
    (a, b), (s, e) = span, (edit.start, edit.stop)
    delta = len(edit.insertion) - (e - s)
    if s >= b:
        new_span = span
    elif e <= a:
        new_span = (a + delta, b + delta)
    else:
        return None  # the edit touches the source
    lo, hi = window[0], window[1] + delta  # lo <= s and e <= hi: the window's ends map so
    found = [(q, c) for q, c in candidates if c.span == new_span and after[slice(*new_span)] == binding["src"]
             and tuple(q) == (binding["type"], binding["text"])]
    if len(found) != 1:
        return None
    scope = scope_of(after, profile, new_span)
    if not (lo <= scope[0] and scope[1] <= hi):
        return None
    try:
        renewed = bind(after, profile, path, *found[0], lines_shown=True, window=(lo, hi))
    except TargetError:
        return None  # the mapped window is not unique in `after`, or too costly
    if not lines_ok:
        renewed["lines"] = None  # a null or stale witness stays null
    return renewed


def lines_match(raw: str, profile, binding: dict, span: tuple[int, int]) -> bool:
    """The line witness: the marker's scope line(s) now hash as when shown."""
    if binding["lines"] is None:
        return False
    return sha(raw[slice(*line_bounds(raw, scope_of(raw, profile, span)))]) == binding["lines"]


# ---------------------------------------------------------------------------
# Store: one JSON file per note under the state dir, outside the vault
# ---------------------------------------------------------------------------


def store_path(path: Path) -> Path:
    return state.state_dir() / "targets" / (hashlib.sha1(str(resolved(path)).encode()).hexdigest()[:16] + ".json")


def lock_path(store: Path) -> Path:
    """Next to the store, so the whole targets directory is private."""
    return store.with_suffix(".lock")


BINDING_TYPES = {  # key: accepted types (bool is checked before int, which it subclasses)
    "v": (int,), "path": (str,), "profile": (str,), "type": (str,), "text": (str,), "src": (str,),
    "window": (str,), "left": (int,), "right": (int,), "at_start": (bool,), "at_end": (bool,),
    "scope": (list,), "shown": (str,), "lines": (str, type(None)),
}


TOKEN_RE = re.compile(r"t[0-9a-f]{32}")
MAX_TIME = 1e11  # seconds since the epoch; anything beyond is a corrupt record


def _valid_time(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and (isinstance(value, int) or math.isfinite(value)) and 0 <= value <= MAX_TIME)


def _valid_binding(b) -> bool:
    if not isinstance(b, dict) or set(b) != set(BINDING_TYPES) or type(b["v"]) is not int or b["v"] != SCHEMA:
        return False
    for key, types in BINDING_TYPES.items():
        value = b[key]
        if isinstance(value, bool) != (bool in types) or not isinstance(value, types):
            return False
    return (b["left"] >= 0 and b["right"] >= 0 and len(b["scope"]) == 2
            and all(isinstance(x, int) and not isinstance(x, bool) for x in b["scope"]))


def _reject_constant(name: str):
    raise ValueError(f"{name} in target store")


def _parse(text: str | None) -> dict:
    """The records of a store file; `target-store-error` for anything that is not
    a well-formed store (any record included), never an empty substitute."""
    if text is None:
        return {}
    try:
        data = json.loads(text, parse_constant=_reject_constant)
        records = data["records"]
        if (type(data.get("v")) is not int or data["v"] != SCHEMA or not isinstance(records, dict)
                or not all(isinstance(token, str) and TOKEN_RE.fullmatch(token) and isinstance(r, dict)
                           and set(r) == {"binding", "minted"} and _valid_binding(r["binding"])
                           and _valid_time(r["minted"]) for token, r in records.items())):
            raise ValueError("schema")
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as e:
        raise TargetError("target-store-error", f"unreadable target store: {e}") from None
    return records


def load(path: Path, token: str) -> dict:
    """The binding for `token` (read-only: no lock file, prune or refresh).
    TargetError: `target-unknown`, `target-store-error`, `target-store-conflict`."""
    path = resolved(path)
    try:
        text = store_path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise TargetError("target-unknown") from None
    except (OSError, UnicodeError) as e:
        raise TargetError("target-store-error", str(e)) from None
    record = _parse(text).get(token)
    if record is None:
        raise TargetError("target-unknown")
    if token_of(record["binding"]) != token:
        raise TargetError("target-store-conflict")
    if record["binding"]["path"] != str(path):
        raise TargetError("target-unknown")
    return record["binding"]


def _private_dir(directory: Path) -> None:
    """Create `directory` and any missing ancestors 0700 (existing ancestors are
    left alone); the targets directory itself is always made 0700."""
    missing = []
    while not directory.exists() and directory != directory.parent:
        missing.append(directory)
        directory = directory.parent
    for created in reversed(missing):
        created.mkdir(mode=0o700, exist_ok=True)
        os.chmod(created, 0o700)
    os.chmod(missing[0] if missing else directory, 0o700)


def save(path: Path, bindings: list[dict]) -> list[str]:
    """Insert bindings in one locked update; return their tokens. An existing
    token keeps its record (refreshing its time); a different binding under the
    same token raises `target-store-conflict` and writes nothing. Records not
    minted for RETENTION_S are dropped."""
    store = store_path(path)
    tokens = []
    try:
        _private_dir(store.parent)
        with state.locked_text(store, lock_path(store)) as contents:
            records = _parse(contents.text)
            now = time.time()
            for binding in bindings:
                if not _valid_binding(binding):
                    raise TargetError("target-store-error", "refusing to store an invalid binding")
                token = token_of(binding)
                if token in records and records[token]["binding"] != binding:
                    raise TargetError("target-store-conflict")
                records[token] = {"binding": binding, "minted": now}
                tokens.append(token)
            records = {t: r for t, r in records.items() if now - r["minted"] <= RETENTION_S}
            contents.text = json.dumps({"v": SCHEMA, "records": records}, sort_keys=True)
    except (OSError, UnicodeError) as e:
        raise TargetError("target-store-error", str(e)) from None
    return tokens


def mint_many(raw: str, profile, path: Path, items, lines_shown) -> list[tuple[str | None, str | None]]:
    """[(token, None) or (None, reason)] per (qualified, candidate) in `items`, with
    one store update. `lines_shown(candidate)` says whether the caller prints the
    marker's full line(s). Store failures raise TargetError."""
    path = resolved(path)
    out, bindings, cache = [], [], {}
    for qualified, candidate in items:
        try:
            bindings.append(bind(raw, profile, path, qualified, candidate, lines_shown(candidate), cache=cache))
            out.append(len(bindings) - 1)
        except TargetError as e:
            out.append(e.code)
    tokens = save(path, bindings) if bindings else []
    return [(tokens[x], None) if isinstance(x, int) else (None, x) for x in out]
