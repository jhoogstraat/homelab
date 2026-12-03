import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "images/patch-node.py"


class NodeImagePatchTests(unittest.TestCase):
    def test_npm_metadata_is_not_copied_as_dependency_and_module_links_survive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "store/proxy-addr"
            target.mkdir(parents=True)
            package = target / "package.json"
            package.write_text('{"name":"proxy-addr","version":"2.0.7"}')
            link = root / "proxy-addr"
            link.symlink_to(target, target_is_directory=True)
            def install(args, **kwargs):
                modules = Path(args[args.index("--prefix") + 1]) / "node_modules"
                installed = modules / "proxy-addr"
                installed.mkdir(parents=True)
                (installed / "package.json").write_text('{"name":"proxy-addr","version":"2.0.8"}')
                dependency = modules / "dependency"
                dependency.mkdir()
                (dependency / "package.json").write_text('{"name":"dependency","version":"1.0.0"}')
                (modules / ".package-lock.json").write_text('{}')
                return subprocess.CompletedProcess(args, 0)
            def packages(path, pattern):
                return [package] if str(path) == "/app/node_modules" else []
            with patch.object(Path, "rglob", packages), patch("subprocess.run", install):
                runpy.run_path(str(SCRIPT), run_name="__main__")
            self.assertEqual(json.loads((link / "package.json").read_text())["version"], "2.0.8")
            self.assertTrue((link / "node_modules/dependency/package.json").is_file())
            self.assertFalse((link / "node_modules/.package-lock.json").exists())

    def test_only_older_copies_are_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifests = {}
            for version in ("7.0.6", "7.1.2", "8.0.0"):
                target = root / version / "cross-spawn"
                target.mkdir(parents=True)
                manifests[version] = target / "package.json"
                manifests[version].write_text(json.dumps({"name": "cross-spawn", "version": version}))
            installs = []
            def install(args, **kwargs):
                installs.append(args[-1])
                installed = Path(args[args.index("--prefix") + 1]) / "node_modules/cross-spawn"
                installed.mkdir(parents=True)
                (installed / "package.json").write_text('{"name":"cross-spawn","version":"7.1.2"}')
                return subprocess.CompletedProcess(args, 0)
            def packages(path, pattern):
                return list(manifests.values()) if str(path) == "/app/node_modules" else []
            with patch.object(Path, "rglob", packages), patch("subprocess.run", install):
                runpy.run_path(str(SCRIPT), run_name="__main__")
            self.assertEqual(installs, ["cross-spawn@7.1.2"])
            versions = {v: json.loads(m.read_text())["version"] for v, m in manifests.items()}
            self.assertEqual(versions, {"7.0.6": "7.1.2", "7.1.2": "7.1.2", "8.0.0": "8.0.0"})


class EsbuildImagePatchTests(unittest.TestCase):
    def test_all_native_copies_are_replaced_and_javascript_wrapper_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            native = root / 'native/esbuild'
            alias = root / 'wrapper/esbuild'
            javascript = root / 'javascript/esbuild'
            newer = root / 'newer/esbuild'
            for path in (native, alias, javascript, newer):
                path.parent.mkdir()
            native.write_bytes(b'\x7fELFvulnerable')
            alias.hardlink_to(native)
            javascript.write_text('#!/usr/bin/env node')
            newer.write_bytes(b'\x7fELFsafe')
            replacement = root / '0.18.20'
            replacement.write_bytes(b'\x7fELFpatched')
            original_is_file = Path.is_file
            original_copyfile = __import__('shutil').copyfile
            def copyfile(source, target):
                return original_copyfile(replacement, target)
            with patch.object(Path, 'rglob', return_value=[native, alias, javascript, newer]), \
                 patch.object(Path, 'is_file', lambda p: True if str(p) == '/tmp/esbuild/0.18.20' else original_is_file(p)), \
                 patch('subprocess.check_output', side_effect=lambda args, **kwargs: '0.28.1\n' if args[0] == str(newer) else '0.18.20\n'), \
                 patch('shutil.copyfile', copyfile):
                runpy.run_path(str(SCRIPT.with_name('patch-esbuild.py')), run_name='__main__')
            self.assertEqual(native.read_bytes(), replacement.read_bytes())
            self.assertEqual(alias.read_bytes(), replacement.read_bytes())
            self.assertEqual(javascript.read_text(), '#!/usr/bin/env node')
            self.assertEqual(newer.read_bytes(), b'\x7fELFsafe')
            self.assertEqual(native.stat().st_mode & 0o777, 0o755)
