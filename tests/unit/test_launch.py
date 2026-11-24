# SPDX-License-Identifier: GPL-3.0-or-later
"""New Python processes load this package, never a palemu/ folder in the current directory."""
import ast
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import palemu
from palemu import paths
from palemu.cli import inside

ROOT = pathlib.Path(__file__).resolve().parents[2]


def fake_package(where: str) -> None:
    """A palemu/ folder that says so when it runs."""
    pkg = os.path.join(where, "palemu")
    os.makedirs(pkg)
    open(os.path.join(pkg, "__init__.py"), "w").close()
    with open(os.path.join(pkg, "__main__.py"), "w") as f:
        f.write('print("fake palemu")\n')


class PythonModuleTest(unittest.TestCase):
    def test_current_directory_is_not_imported(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_package(tmp)
            env = dict(os.environ, PYTHONPATH=str(ROOT))
            out = subprocess.run(paths.python_module("palemu") + ["--version"], cwd=tmp, env=env,
                                 capture_output=True, text=True, timeout=60).stdout
        self.assertNotIn("fake palemu", out)
        self.assertIn(palemu.__version__, out)

    def test_another_python(self):
        self.assertEqual(paths.python_module("palemu", "/usr/bin/python3"),
                         ["/usr/bin/python3", "-P", "-m", "palemu"])

    def test_no_other_module_starts_python_itself(self):
        """Every `-m` goes through paths.python_module, so none can leave -P out."""
        for path in (ROOT / "palemu").rglob("*.py"):
            if path.name == "paths.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                if isinstance(node, ast.Constant) and node.value == "-m":
                    self.fail("{}:{} starts a module without paths.python_module".format(path, node.lineno))


class RootReexecTest(unittest.TestCase):
    def test_sudo_runs_python_without_the_current_directory(self):
        with mock.patch.object(inside.os, "geteuid", return_value=1000), \
                mock.patch.object(inside, "root_only", return_value=True), \
                mock.patch.object(inside.os, "execvp") as execvp, \
                mock.patch.object(inside.sys, "argv", ["palemu", "shell", "1"]):
            inside.reexec_as_root()
        argv = execvp.call_args.args[1]
        python = argv.index(sys.executable)
        self.assertEqual(argv[python:], [sys.executable, "-P", "-m", "palemu", "shell", "1"])


class InstalledLauncherTest(unittest.TestCase):
    def test_launcher_ignores_the_current_directory(self):
        """Run the launcher install.sh writes, from a folder holding a fake palemu/."""
        script = (ROOT / "scripts" / "install.sh").read_text()
        start = script.index("#!/bin/sh\nexport PATH=")
        body = script[start:script.index("\nEOF\n", start)]
        body = body.replace("$LIBDIR", str(ROOT)).replace("$module", "palemu").replace("\\$", "$")
        with tempfile.TemporaryDirectory() as tmp:
            launcher = os.path.join(tmp, "palemu-launcher")
            with open(launcher, "w") as f:
                f.write(body + "\n")
            os.chmod(launcher, 0o755)
            work = os.path.join(tmp, "work")
            fake_package(work)
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            out = subprocess.run([launcher, "--version"], cwd=work, env=env,
                                 capture_output=True, text=True, timeout=60).stdout
        self.assertNotIn("fake palemu", out)
        self.assertIn(palemu.__version__, out)


if __name__ == "__main__":
    unittest.main()
