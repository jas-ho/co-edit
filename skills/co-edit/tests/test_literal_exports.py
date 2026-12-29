"""Shapes of real commands that only read a watched note and must be allowed."""
import isolated  # noqa: F401  (first: temporary config, vault and state)
import importlib.util
import os
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('write_guard', Path(__file__).resolve().parents[1] / 'scripts/write_guard.py')
wg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wg)

# Inert submitted code, never executed. A safe export must not exempt any of
# these writes or indirect execution mechanisms (independent review, repair 1).
BYPASS_WRITES = (
    "shutil.copy('/s/o', 'watched.md')",
    "shutil.move('/s/o', 'watched.md')",
    "shutil.copyfile('/s/o', 'watched.md')",
    "os.system('cp /s/o watched.md')",
    "os.system(\"sed -i '' 's/a/b/' watched.md\")",
    "subprocess.run(['cp', '/s/o', 'watched.md'])",
    "os.link('/s/o', 'watched.md')",
    "os.symlink('watched.md', '/s/l')",
    "Path('watched.md').open('w')",
    "io.open('watched.md', 'w').close()",
    """exec("open('wat'+'ched.md','w').write('x')")""",
    "Path('watched.md').unlink()",
)


class LiteralExports(unittest.TestCase):
    note = os.path.abspath('/vault/watched.md')  # with a drive letter on Windows

    def hit(self, command):
        return wg.bash_target(command, {self.note}, '/vault')

    def test_four_observed_shapes(self):
        shapes = [
            "cd /scratch && S=/vault/sidecar.md; grep '^##' $S; python3 - <<'PY'\nF='/vault/watched.md'\nL=open(F).read().split('\\n')\nout=[]\nfor line in L:\n out.append(line[:70].replace('<!--',''))\nopen('threads.md','w').write('\\n'.join(out))\nPY",
            "S=/scratch\npython3 - <<EOF\nF='/vault/watched.md'\nt=open(F).read()\nout=[l for l in t.split('\\n')]\nopen('$S/v4-clean.md','w').write('\\n'.join(out))\nEOF\ncat > /scratch/prompt.md <<'EOF'\nreview\nEOF",
            "python3 - <<'EOF'\nt=open('watched.md').read()\nparas=[]\nfor p in t.split('\\n'):\n paras.append(p.strip())\nopen('/scratch/accepted.txt','w').write('\\n'.join(paras))\nEOF",
            "cd /scratch && python3 -I - <<'EOF'\nsrc=open('/vault/watched.md',encoding='utf-8').read()\ndef accept(t):\n return t.strip()\nfull=accept(src)\nopen('v4_accepted.txt','w').write(full)\nEOF",
        ]
        for command in shapes:
            with self.subTest(command=command):
                self.assertIsNone(self.hit(command))

    def test_dynamic_protected_and_mixed_writes_remain_denied(self):
        for code in [
            "t=open('watched.md').read(); open(target,'w').write(t)",
            "t=open('watched.md').read(); open('safe','w').write(t); open('watched.md','w').write(t)",
            "t=open('watched.md').read(); open('safe','w').write(t); open(target,'w').write(t)",
            "t=open('watched.md').read(); p='safe'; p='watched.md'; open(p,'w').write(t)",
            "t=open('watched.md').read(); f.write(t)",
            "t=open('watched.md').read(); open('safe','w').write(t); get_target().replace('watched.md')",
            "t=open('watched.md').read(); open('safe','w').write(t); get_target().replace(target=target)",
            "p='safe'; t=open('watched.md').read()\ndef f(p): open(p,'w').write(t)\nf('watched.md')",
            "p='safe'; t=open('watched.md').read(); f=lambda p: open(p,'w').write(t); f('watched.md')",
            "t=open('watched.md').read(); Path=unknown; Path('safe').write_text(t)",
            "t=open('watched.md').read(); open=unknown; open('safe','w').write(t)",
            "from pathlib import Path; p=Path('watched.md'); p.write_bytes(b'x')",
            "import os; t=open('watched.md').read(); os.replace('safe', 'watched.md')",
        ]:
            with self.subTest(code=code):
                self.assertEqual(self.hit("python3 - <<'PY'\n" + code + '\nPY'), self.note)
        for prefix in ('S=$UNKNOWN', 'S=$(pwd)', 'S=/scratch\nS=$UNKNOWN', 'S=/scratch\nmutate_variables', 'false && S=/scratch'):
            self.assertEqual(self.hit(prefix + "\npython3 - <<EOF\nt=open('watched.md').read(); open('$S/out','w').write(t)\nEOF"), self.note)

    def test_literal_pathlib_export(self):
        self.assertIsNone(self.hit("python3 - <<'PY'\nfrom pathlib import Path\np=Path('/scratch/out')\ns=Path('watched.md').read_text()\np.write_text(s)\nPY"))

    def test_ambiguous_pattern_and_async_bindings(self):
        for code in (
            "p='safe'\nt=open('watched.md').read()\nmatch 'watched.md':\n case p: open(p,'w').write(t)",
            "p='safe'\nt=open('watched.md').read()\nasync def f():\n async for p in paths: open(p,'w').write(t)",
            "import os\nt=open('watched.md').read(); open('safe','w').write(t); os.replace(src='safe', dst='watched.md')",
        ):
            with self.subTest(code=code):
                self.assertEqual(self.hit("python3 - <<'PY'\n" + code + "\nPY"), self.note)

    def test_conditional_shell_assignment_is_not_a_literal_proof(self):
        command = "S=/vault || S=/scratch\npython3 - <<PY\ns=open('/vault/watched.md').read(); open('$S/watched.md','w').write(s)\nPY"
        self.assertEqual(self.hit(command), self.note)

    def test_decoy_literal_output_does_not_exempt_other_writes(self):
        prefix = "t=open('watched.md').read(); open('/s/o','w').write(t); "
        for operation in BYPASS_WRITES:
            with self.subTest(operation=operation):
                self.assertEqual(self.hit("python3 - <<'PY'\n" + prefix + operation + "\nPY"), self.note)

    def test_indirect_execution_and_mutation_mechanisms_stay_denied(self):
        for operation in (
            "eval(code)", "compile(code, 'x', 'exec')", "__import__('os')",
            "getattr(obj, method)(path)", "os.popen(command)", "os.remove(path)",
            "from os import system as run", "import shutil as files",
            "from builtins import *", "unknown.open('w')", "unknown . open ('w')",
        ):
            with self.subTest(operation=operation):
                code = "t=open('watched.md').read(); open('/s/o','w').write(t); " + operation
                self.assertEqual(self.hit("python3 - <<'PY'\n" + code + "\nPY"), self.note)

    def test_every_watched_occurrence_must_feed_a_read(self):
        for extra in (
            "unknown('watched.md')", "unknown(b'watched.md')", "p=Path('watched.md')", "p='watched.md'",
            "open('watched.md', mode)", "open('watched.md', 'r+')",
            "open('watched.md', opener=unknown)", "open('watched.md', **kwargs)",
            "F='watched.md'; unknown(F)",
            "F='watched.md'; open(F).read(); unknown(F)",
            "F='watched.md'; G=F; open(G).read()",
            "F='watched.md'; F='safe'; open(F).read()",
        ):
            with self.subTest(extra=extra):
                code = "t=open('watched.md').read(); open('/s/o','w').write(t); " + extra
                self.assertEqual(self.hit("python3 - <<'PY'\n" + code + "\nPY"), self.note)

    def test_read_only_forms_allow_literal_exports(self):
        for read in (
            "open('watched.md').read()", "open('watched.md', 'r').read()",
            "open('watched.md', 'rb').read()", "open('watched.md', mode='rt').read()",
            "Path('watched.md').read_text()", "Path('watched.md').read_bytes()",
        ):
            with self.subTest(read=read):
                code = "from pathlib import Path\nt=" + read + "\nopen('/s/o','w').write(t)"
                self.assertIsNone(self.hit("python3 - <<'PY'\n" + code + "\nPY"))


if __name__ == '__main__':
    unittest.main()
