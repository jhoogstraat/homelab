#!/usr/bin/env python3
"""Replace vulnerable npm packages with published fixes, preserving module paths."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

fixed = {"tar": "7.5.19", "proxy-addr": "2.0.8", "seroval": "1.6.2", "shell-quote": "1.11.0", "cross-spawn": "7.1.2"}


def release(version):
    """Numeric release tuple; pre-release suffixes are ignored."""
    return tuple(int(part) for part in version.split("-")[0].split("+")[0].split("."))


roots = [Path("/app/node_modules"), Path("/usr/local/lib/node_modules")]
packages = []
for root in roots:
    for path in root.rglob("package.json"):
        try:
            package = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        # Only older copies: never downgrade a dependency the upstream image already updated.
        name, version = package.get("name"), package.get("version")
        if name in fixed and isinstance(version, str) and release(version) < release(fixed[name]):
            packages.append((path.parent, package["name"]))
for target, name in packages:
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run(["npm", "install", "--prefix", directory, "--ignore-scripts", "--no-audit", "--no-fund", name + "@" + fixed[name]], check=True)
        modules = Path(directory) / "node_modules"
        installed = modules / name
        shutil.rmtree(target)
        shutil.copytree(installed, target, symlinks=True)
        # Dependencies stay nested, so existing pnpm/npm links keep resolving.
        for dependency in modules.iterdir():
            if not dependency.is_dir() or dependency.name == ".bin" or dependency == installed:
                continue
            if name.startswith("@") and dependency.name == name.split("/")[0]:
                continue
            shutil.copytree(dependency, target / "node_modules" / dependency.name, symlinks=True, dirs_exist_ok=True)
        print(f"Patched {target}: {name}@{fixed[name]}", flush=True)
