"""plugin_host_child must import only stdlib + pure-stdlib Hermes modules before hermes_bootstrap.

The parent gateway often runs under a bare managed Python whose site-packages contain only pip;
third-party dependencies (such as ruamel.yaml) are injected in-process by
``hermes_bootstrap`` -> ``pm.environments.activate_dependencies()`` AFTER ``main()`` /
``extract_profiles_main()`` redirects stdio via ``_take_protocol_streams()``.
Any top-level import in ``hermes_cli.plugin_host_child`` that transitively pulls in third-party
packages crashes the child with ``ModuleNotFoundError`` before the JSON-RPC ``hello`` handshake.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_plugin_host_child_imports_zero_third_party_packages_before_bootstrap() -> None:
    """Importing ``hermes_cli.plugin_host_child`` must not require ``ruamel``/``yaml`` or load any
    module from ``site-packages`` / ``dist-packages`` prior to ``import hermes_bootstrap``.
    """
    probe = r"""
import importlib.abc
import json
import sys


class _BlockThirdPartyYaml(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        top = fullname.split(".", 1)[0]
        if top in {"ruamel", "yaml"}:
            raise ModuleNotFoundError(f"blocked pre-bootstrap third-party import: {fullname}", name=fullname)
        return None


sys.meta_path.insert(0, _BlockThirdPartyYaml())
before = set(sys.modules)
import hermes_cli.plugin_host_child  # noqa: F401

site_modules = sorted(
    name
    for name in set(sys.modules) - before
    if (
        (f := getattr(sys.modules[name], "__file__", None))
        and any(part in f.replace("\\", "/").lower() for part in ("/site-packages/", "/dist-packages/"))
    )
)
bootstrap_loaded = "hermes_bootstrap" in sys.modules
print(json.dumps({"site_modules": site_modules, "bootstrap_loaded": bootstrap_loaded}))
"""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "LANG", "LC_ALL"}
    }
    env["PYTHONPATH"] = str(_REPO_ROOT)

    result = subprocess.run(
        [sys.executable, "-P", "-B", "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, (
        f"hermes_cli.plugin_host_child failed to import before hermes_bootstrap:\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["bootstrap_loaded"] is False, "hermes_bootstrap must not run at module import time"
    assert payload["site_modules"] == [], f"third-party modules imported pre-bootstrap: {payload['site_modules']}"
