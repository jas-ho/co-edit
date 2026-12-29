"""The user's settings, read once at import from $COEDIT_CONFIG, else
~/.config/co-edit/config.toml:

    vault = "~/Notes"   # the Obsidian vault folder (the one holding .obsidian)
    name = "robin"      # the name in your markers, e.g. <!-- TODO(robin): ... -->

Both are optional. Without `vault` every file counts as outside the vault: the
watcher runs without its cursor guard, and the writer refuses unless
--allow-outside-vault is given. `name` only fills the examples the watcher
prints; markers with any name are recognised. A file that cannot be used stops
the script instead of being ignored. The write guard hook does not import this
module, so a broken config never blocks unrelated tool calls."""

import os
import re
import sys
import unicodedata
from pathlib import Path

if sys.version_info < (3, 11):
    sys.exit(f"co-edit: needs Python 3.11 or newer; python3 here is {sys.version.split()[0]} ({sys.executable})")
import tomllib

from write_guard import real_path

CONFIG = Path(os.environ.get("COEDIT_CONFIG") or Path.home() / ".config" / "co-edit" / "config.toml")
# What the marker grammars accept between the parentheses, minus anything that
# could close a comment or need escaping.
NAME_RE = re.compile(r"\w[\w .-]*")


def read(config: Path) -> tuple[Path | None, str]:
    """(vault folder as given with ~ expanded, name); ValueError names the problem."""
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as e:
        raise ValueError(f"cannot read it: {e}") from e
    if unknown := sorted(data.keys() - {"vault", "name"}):
        raise ValueError(f"unknown setting: {', '.join(unknown)}")
    name, vault = data.get("name", "you"), data.get("vault")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ValueError("name must be letters, digits, spaces, '.', '_' or '-'")
    if vault is None:
        return None, name
    folder = Path(os.path.expanduser(vault)) if isinstance(vault, str) else Path()
    if not folder.is_absolute():
        raise ValueError("vault must be an absolute path (~ is allowed)")
    if not folder.is_dir():
        raise ValueError(f"vault is not a folder: {vault}")
    if not os.access(folder, os.R_OK):  # its spelling on disk could not be looked up
        raise ValueError(f"vault cannot be read: {vault}")
    return folder, name


try:
    # VAULT_AS_GIVEN keeps a symlinked spelling, which is the one Obsidian may have opened.
    VAULT_AS_GIVEN, NAME = read(CONFIG)
except ValueError as e:
    print(f"co-edit: {CONFIG}: {e}", file=sys.stderr)
    sys.exit(2)
VAULT = real_path(VAULT_AS_GIVEN) if VAULT_AS_GIVEN else None
VAULT_LABEL = str(VAULT) if VAULT else f"no vault set in {CONFIG}"


def vault_relpath(path: Path) -> str | None:
    """The note's path as Obsidian names it (relative to the vault, accents composed);
    None outside the vault or without one."""
    if VAULT is None:
        return None
    try:
        return unicodedata.normalize("NFC", real_path(path).relative_to(VAULT).as_posix())
    except ValueError:
        return None
