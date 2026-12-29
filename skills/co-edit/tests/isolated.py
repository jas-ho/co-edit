"""Import this first in every test and capture script: it points config, vault,
state and journal at a temporary folder, so no test reads or writes the user's
own. Child processes inherit it. The configured name differs from the one in
the fixtures (`robin`), so an example that ignores the setting shows up. HOME is
temporary too, with the skill installed as the README says: a symlink (on Windows
a folder junction, which needs no special rights) at ~/.claude/skills/co-edit."""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="coedit-tests-")).resolve()
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)
VAULT = ROOT / "Vault"
VAULT.mkdir()
CONFIG = ROOT / "config.toml"
CONFIG.write_text(f'vault = "{VAULT.as_posix()}"\nname = "sam"\n', encoding="utf-8")
INSTALLED = ROOT / "home" / ".claude" / "skills" / "co-edit"
INSTALLED.parent.mkdir(parents=True)
SKILL = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"
if WINDOWS:
    import _winapi
    _winapi.CreateJunction(str(SKILL), str(INSTALLED))
    atexit.register(os.rmdir, INSTALLED)  # runs before the rmtree above: only the junction goes
else:
    INSTALLED.symlink_to(SKILL)
os.environ["HOME"] = os.environ["USERPROFILE"] = str(ROOT / "home")
os.environ["COEDIT_CONFIG"] = str(CONFIG)
os.environ["COEDIT_STATE_DIR"] = str(ROOT / "state")
for name in ("OBS_WRITE_JOURNAL", "OBS_WRITE_NO_WAIT"):
    os.environ.pop(name, None)


def mode_is(path: Path, mode: int) -> bool:
    """The permission bits of `path`; Windows has none, so there the check is skipped."""
    if WINDOWS:
        print("[skip] Windows: no permission bits")
        return True
    return path.stat().st_mode & 0o777 == mode


def within(elapsed: float, limit: float) -> bool:
    """A speed check. Shared CI machines vary too much for the real limit, so they get
    five times as long; the printed time shows how far off they are."""
    if os.environ.get("CI") == "true":
        limit *= 5
    print(f"[time] {elapsed:.2f}s, limit {limit:g}s")
    return elapsed < limit
