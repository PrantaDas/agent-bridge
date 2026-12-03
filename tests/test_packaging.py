"""Packaging: the in-tree build backend produces a valid wheel and sdist and
agrees with pyproject.toml. Set AGENT_BRIDGE_SLOW_TESTS=1 to also install the
wheel into a throwaway virtualenv, offline."""

import os
import re
import subprocess
import sys
import tarfile
import unittest
import zipfile

from tests.helpers import ROOT, TempCase, clean_env

sys.path.insert(0, os.path.join(ROOT, "build_backend"))
import agent_bridge_build as backend  # noqa: E402

from agent_bridge import __version__  # noqa: E402


def pyproject():
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as f:
        return f.read()


class PackagingTests(TempCase):
    def test_pyproject_matches_backend(self):
        text = pyproject()
        self.assertIn('version = "%s"' % __version__, text)
        self.assertEqual(backend.version(), __version__)
        self.assertIn('name = "%s"' % backend.NAME, text)
        self.assertIn('requires-python = "%s"' % backend.REQUIRES_PYTHON, text)
        self.assertIn('description = "%s"' % backend.SUMMARY, text)
        self.assertIn("dependencies = []", text)
        self.assertIn("requires = []", text)
        for script, target in backend.SCRIPTS.items():
            self.assertIn('%s = "%s"' % (script, target), text)
        for c in backend.CLASSIFIERS:
            self.assertIn('"%s"' % c, text)

    def test_wheel_and_sdist(self):
        name = backend.build_wheel(self.tmp)
        self.assertEqual(name, "agent_bridge-%s-py3-none-any.whl" % __version__)
        with zipfile.ZipFile(os.path.join(self.tmp, name)) as zf:
            names = zf.namelist()
            self.assertIn("agent_bridge/cli.py", names)
            self.assertFalse([n for n in names if "__pycache__" in n or n.startswith("tests/")])
            info = "agent_bridge-%s.dist-info/" % __version__
            self.assertIn("agent-bridge = agent_bridge.cli:main", zf.read(info + "entry_points.txt").decode())
            meta = zf.read(info + "METADATA").decode()
            self.assertIn("Version: %s" % __version__, meta)
            record = zf.read(info + "RECORD").decode().splitlines()
            self.assertEqual(len(record), len(names))
        sdist = backend.build_sdist(self.tmp)
        with tarfile.open(os.path.join(self.tmp, sdist)) as tar:
            members = tar.getnames()
        base = "agent_bridge-%s/" % __version__
        for must in ("PKG-INFO", "pyproject.toml", "LICENSE", "README.md", "bridge.py",
                     "agent_bridge/server.py", "build_backend/agent_bridge_build.py", "tests/test_store.py"):
            self.assertIn(base + must, members)

    def test_no_machine_specific_paths(self):
        pattern = re.compile(r"/Users/[A-Za-z]|/home/[a-z]")
        for folder, _, files in os.walk(ROOT):
            if any(part in folder for part in (".git", "__pycache__")):
                continue
            for fn in files:
                if fn.endswith((".py", ".md", ".toml", ".txt")) or fn in ("LICENSE",):
                    path = os.path.join(folder, fn)
                    with open(path, encoding="utf-8") as f:
                        text = f.read()
                    if fn == "test_packaging.py":
                        continue
                    self.assertIsNone(pattern.search(text), "machine-specific text in %s" % path)

    @unittest.skipUnless(os.environ.get("AGENT_BRIDGE_SLOW_TESTS") == "1", "set AGENT_BRIDGE_SLOW_TESTS=1")
    def test_offline_pip_install_into_venv(self):
        venv = os.path.join(self.tmp, "venv")
        subprocess.run([sys.executable, "-m", "venv", venv], check=True, timeout=120)
        pip = os.path.join(venv, "bin", "pip")
        p = subprocess.run([pip, "install", "--no-index", "--disable-pip-version-check", "-q", ROOT],
                           capture_output=True, timeout=300, env=clean_env())
        self.assertEqual(p.returncode, 0, p.stderr.decode()[-2000:])
        exe = os.path.join(venv, "bin", "agent-bridge")
        out = subprocess.run([exe, "--version"], capture_output=True, timeout=30).stdout.decode()
        self.assertIn(__version__, out)


if __name__ == "__main__":
    unittest.main()
