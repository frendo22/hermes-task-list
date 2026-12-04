"""Shared test setup: Hermes on sys.path, the plugin loaded as a package, a temp HERMES_HOME per test.

Run the tests with Hermes's own Python so its dependencies (fastapi for the backend tests) import:
    hermes --run-module unittest discover -s tests -t tests
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import site
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any

HERMES_SOURCE_ROOT: Path = Path(os.environ.get("HERMES_SOURCE_ROOT", Path.home() / ".hermes" / "hermes-agent"))
PLUGIN_ROOT: Path = Path(__file__).resolve().parent.parent
PACKAGE_NAME: str = "hermes_task_list_plugin"


def _ensure_hermes_importable() -> None:
    root: str = str(HERMES_SOURCE_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from pm.environments import install_key, site_packages

        facts: Path = HERMES_SOURCE_ROOT.parent / "installs" / install_key(HERMES_SOURCE_ROOT) / "facts.json"
        if facts.is_file():
            env_value: Any = json.loads(facts.read_text(encoding="utf-8-sig")).get("packages", {}).get("venv", {}).get("environment")
            if isinstance(env_value, str) and env_value:
                packages: Path = site_packages(Path(env_value))
                if packages.is_dir() and str(packages) not in sys.path:
                    site.addsitedir(str(packages))
    except Exception:
        pass


def load_package() -> types.ModuleType:
    if PACKAGE_NAME in sys.modules:
        return sys.modules[PACKAGE_NAME]
    spec = importlib.util.spec_from_file_location(
        PACKAGE_NAME, PLUGIN_ROOT / "__init__.py", submodule_search_locations=[str(PLUGIN_ROOT)])
    assert spec is not None and spec.loader is not None
    module: types.ModuleType = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE_NAME] = module
    spec.loader.exec_module(module)
    return module


def submodule(name: str) -> types.ModuleType:
    load_package()
    return importlib.import_module(f"{PACKAGE_NAME}.{name}")


_ensure_hermes_importable()


class HomeTestCase(unittest.TestCase):
    """Gives each test an empty HERMES_HOME, so plugin_db() opens a fresh database there."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="task-list-test-")
        self.home: Path = Path(self._tmp.name)
        self._old_home: str | None = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = str(self.home)

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._old_home
        self._tmp.cleanup()
