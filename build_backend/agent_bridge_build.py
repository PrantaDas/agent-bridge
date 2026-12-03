"""A tiny PEP 517 build backend, standard library only.

It lets `pip install .`, `pipx install .` and `uv tool install .` work
offline, without downloading setuptools or any other build tool. It knows
only this project: a pure-Python package `agent_bridge` with one console
script. Metadata mirrors pyproject.toml; tests/test_packaging.py keeps the two
in step.
"""

import base64
import hashlib
import io
import os
import re
import tarfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = "agent-bridge"
DIST = "agent_bridge"
SUMMARY = "Let AI coding assistants on one machine (Claude Code, Codex or any MCP client) message each other, claim shared resources and agree on decisions. Local-only MCP server, no dependencies."
REQUIRES_PYTHON = ">=3.9"
LICENSE = "MIT"
SCRIPTS = {"agent-bridge": "agent_bridge.cli:main"}
CLASSIFIERS = [
    "Development Status :: 3 - Alpha",
    "Environment :: Console",
    "Intended Audience :: Developers",
    "License :: OSI Approved :: MIT License",
    "Operating System :: MacOS",
    "Operating System :: POSIX :: Linux",
    "Programming Language :: Python :: 3",
    "Programming Language :: Python :: 3 :: Only",
    "Topic :: Software Development",
]
SDIST_FILES = ["pyproject.toml", "README.md", "LICENSE", "CHANGELOG.md", "CONTRIBUTING.md", "bridge.py"]
SDIST_DIRS = ["agent_bridge", "build_backend", "tests"]
ZIP_TIME = (1980, 1, 1, 0, 0, 0)


def version():
    with open(os.path.join(ROOT, DIST, "__init__.py"), encoding="utf-8") as f:
        return re.search(r'^__version__ = "([^"]+)"', f.read(), re.M).group(1)


def _readme():
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
        return f.read()


def metadata():
    lines = [
        "Metadata-Version: 2.1",
        "Name: %s" % NAME,
        "Version: %s" % version(),
        "Summary: %s" % SUMMARY,
        "License: %s" % LICENSE,
        "Requires-Python: %s" % REQUIRES_PYTHON,
    ]
    lines += ["Classifier: %s" % c for c in CLASSIFIERS]
    lines.append("Description-Content-Type: text/markdown")
    return "\n".join(lines) + "\n\n" + _readme()


def _package_files():
    out = []
    for folder in SDIST_DIRS:
        base = os.path.join(ROOT, folder)
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
            for fn in sorted(filenames):
                if fn.endswith((".pyc", ".pyo")) or fn.startswith("."):
                    continue
                full = os.path.join(dirpath, fn)
                out.append(os.path.relpath(full, ROOT).replace(os.sep, "/"))
    return out


def _record_line(path, data):
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return "%s,sha256=%s,%d" % (path, digest, len(data))


def _write_wheel(wheel_directory, files):
    ver = version()
    info = "%s-%s.dist-info" % (DIST, ver)
    name = "%s-%s-py3-none-any.whl" % (DIST, ver)
    entries = list(files)
    entries.append(("%s/METADATA" % info, metadata().encode("utf-8")))
    entries.append((
        "%s/WHEEL" % info,
        b"Wheel-Version: 1.0\nGenerator: agent_bridge_build\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    ))
    scripts = "".join("%s = %s\n" % kv for kv in SCRIPTS.items())
    entries.append(("%s/entry_points.txt" % info, ("[console_scripts]\n" + scripts).encode("utf-8")))
    with open(os.path.join(ROOT, "LICENSE"), "rb") as f:
        entries.append(("%s/LICENSE" % info, f.read()))
    record = "\n".join(_record_line(p, d) for p, d in entries) + "\n%s/RECORD,,\n" % info
    entries.append(("%s/RECORD" % info, record.encode("utf-8")))
    path = os.path.join(wheel_directory, name)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in entries:
            zi = zipfile.ZipInfo(arcname, ZIP_TIME)
            zi.external_attr = 0o644 << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, data)
    return name


# -- PEP 517 hooks -------------------------------------------------------------


def get_requires_for_build_wheel(config_settings=None):
    return []


def get_requires_for_build_sdist(config_settings=None):
    return []


def get_requires_for_build_editable(config_settings=None):
    return []


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    files = []
    for rel in _package_files():
        if rel.startswith(DIST + "/"):
            with open(os.path.join(ROOT, rel), "rb") as f:
                files.append((rel, f.read()))
    return _write_wheel(wheel_directory, files)


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    return _write_wheel(wheel_directory, [("%s.pth" % DIST, (ROOT + "\n").encode("utf-8"))])


def build_sdist(sdist_directory, config_settings=None):
    base = "%s-%s" % (DIST, version())
    name = base + ".tar.gz"
    path = os.path.join(sdist_directory, name)
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as tar:

        def add(arcname, data, mode=0o644):
            ti = tarfile.TarInfo("%s/%s" % (base, arcname))
            ti.size, ti.mode, ti.mtime = len(data), mode, 315532800
            tar.addfile(ti, io.BytesIO(data))

        add("PKG-INFO", metadata().encode("utf-8"))
        for rel in SDIST_FILES + _package_files():
            full = os.path.join(ROOT, rel)
            if os.path.isfile(full):
                with open(full, "rb") as f:
                    add(rel, f.read(), 0o755 if rel == "bridge.py" else 0o644)
    return name
