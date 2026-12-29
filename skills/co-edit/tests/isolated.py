"""Import this first in every test and capture script: it points config, vault,
state and journal at a temporary folder, so no test reads or writes the user's
own. Child processes inherit it. The configured name differs from the one in
the fixtures (`robin`), so an example that ignores the setting shows up. HOME is
temporary too, with the skill installed as the README says: a symlink at
~/.claude/skills/co-edit."""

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
CONFIG.write_text(f'vault = "{VAULT}"\nname = "sam"\n', encoding="utf-8")
INSTALLED = ROOT / "home" / ".claude" / "skills" / "co-edit"
INSTALLED.parent.mkdir(parents=True)
INSTALLED.symlink_to(Path(__file__).resolve().parents[1])
os.environ["HOME"] = str(ROOT / "home")
os.environ["COEDIT_CONFIG"] = str(CONFIG)
os.environ["COEDIT_STATE_DIR"] = str(ROOT / "state")
for name in ("OBS_WRITE_JOURNAL", "OBS_WRITE_NO_WAIT"):
    os.environ.pop(name, None)
