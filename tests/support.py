"""Load the plugin the way Hermes does (a package with relative imports) and fake the `hermes` CLI."""

import importlib.util
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load(name):
    """A fresh import of the package."""
    for key in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
        del sys.modules[key]
    spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakeCli:
    """A `hermes` on PATH, written in shell or Python. `dir` holds whatever the script records."""

    def __init__(self, script):
        self.dir = Path(tempfile.mkdtemp())
        exe = self.dir / "hermes"
        exe.write_text(script)
        exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
        self.path = os.environ["PATH"]
        os.environ["PATH"] = f"{self.dir}{os.pathsep}{self.path}"

    def close(self):
        os.environ["PATH"] = self.path
