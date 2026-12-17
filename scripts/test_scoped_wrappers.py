"""Contract tests for scoped test/install/upgrade guardrails in test.sh, install.sh, upgrade.sh.

Run: python3 -m unittest scripts/test_scoped_wrappers.py
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent

REGISTER = """\
version = 1
gevent_offset = 500
public_offset = 10000
work_root = "{work}"

[projects.alpha]
main = 8096
main_test = [9096, 9197]
worktrees = [8201, 8249]
worktree_tests = [10000, 14899]
test_block = 100
"""


class ScopedWrappersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        self.repo = self.work / "alpha"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

        self.odoo_root = self.base / "odoo_src"
        (self.odoo_root / "odoo").mkdir(parents=True)
        self.calls_log = self.base / "odoo_calls.log"
        self.broad_log = self.base / "broad-runs.log"

        odoo_bin = self.odoo_root / "odoo" / "odoo-bin"
        odoo_bin.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{self.calls_log}"\nexit 0\n'
        )
        odoo_bin.chmod(odoo_bin.stat().st_mode | stat.S_IEXEC)

        self.fake_bin = self.repo / ".venv" / "bin"
        self.fake_bin.mkdir(parents=True)
        fake_python = self.fake_bin / "python"
        fake_python.write_text(
            f'#!/usr/bin/env bash\n'
            f'if [[ "$1" == "-c" && "$2" == "import websocket" ]]; then exit 0; fi\n'
            f'if [[ "$1" == "{odoo_bin}" ]]; then shift; exec "{odoo_bin}" "$@"; fi\n'
            f'exec python3 "$@"\n'
        )
        fake_python.chmod(fake_python.stat().st_mode | stat.S_IEXEC)

        fake_psql = self.fake_bin / "psql"
        fake_psql.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"latest_version"* ]]; then echo " 19.0.1.0"; else echo " installed"; fi\n'
        )
        fake_psql.chmod(fake_psql.stat().st_mode | stat.S_IEXEC)

        # Fake custom addon with Python tests, JS test, and migration script
        mod = self.repo / "mymod"
        (mod / "tests").mkdir(parents=True)
        (mod / "__manifest__.py").write_text("{'name': 'MyMod', 'version': '19.0.1.1'}\n")
        (mod / "tests" / "test_unit.py").write_text(
            "class TestUnit:\n"
            "    def test_ok(self):\n"
            "        pass\n"
        )
        (mod / "static" / "tests").mkdir(parents=True)
        (mod / "static" / "tests" / "widget.test.js").write_text("// test\n")
        (mod / "migrations" / "19.0.1.1").mkdir(parents=True)
        (mod / "migrations" / "19.0.1.1" / "post-migrate.py").write_text("def migrate(cr, v): pass\n")

        # Second module with no JS tests
        nojs = self.repo / "nojsmod"
        nojs.mkdir()
        (nojs / "__manifest__.py").write_text("{'name': 'NoJS', 'version': '19.0.1.0'}\n")

        # Project .odoo config
        (self.repo / ".odoo").mkdir()
        (self.repo / ".odoo" / "config.toml").write_text(
            'version = 1\n\n'
            '[project]\nname = "alpha"\n\n'
            f'[odoo]\nroot = "{self.odoo_root}"\ndata_dir = "{self.repo}/.odoo/data"\n'
            f'python_bin = "{self.fake_bin}"\n\n'
            '[database]\nname = "alpha"\n\n'
            '[ports]\nhttp = 8096\ntest_http = 9096\ntest_gevent = 9097\n'
            'test_range_start = 9096\ntest_range_end = 9197\n'
        )

        self.register_path = self.base / "ports.toml"
        self.register_path.write_text(REGISTER.format(work=self.work))

        self.env = os.environ.copy()
        self.env.update({
            "PATH": f"{self.fake_bin}:{self.env['PATH']}",
            "ODOO_PORTS_REGISTER": str(self.register_path),
            "ODOO_PORT_TOOL": "none",
            "ODOO_BROAD_RUN_LOG": str(self.broad_log),
            "TMPDIR": str(self.base),
        })

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, script_name: str, *args: str):
        return subprocess.run(
            ["bash", str(SCRIPTS / script_name), *args],
            cwd=self.repo,
            env=self.env,
            text=True,
            capture_output=True,
        )

    def calls(self) -> list[str]:
        if not self.calls_log.exists():
            return []
        return self.calls_log.read_text().splitlines()

    def test_targeted_python_tests_pass_and_pass_exact_tag(self):
        res = self.run_script("test.sh", "--test", "mymod", "test_unit.py:TestUnit.test_ok")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("--test-tags=/mymod:TestUnit.test_ok", self.calls()[0])

    def test_invalid_python_selector_fails_before_starting_odoo(self):
        for bad in ("missing.py:TestUnit.test_ok", "test_unit.py:NoClass", "test_unit.py:TestUnit.no_method", "NoClass", "bad:selector:here"):
            res = self.run_script("test.sh", "--test", "mymod", bad)
            self.assertNotEqual(res.returncode, 0, f"expected fail for {bad}")
        self.assertEqual(self.calls(), [])

    def test_bare_module_and_testall_are_refused_without_approval(self):
        for args in (("--test", "mymod"), ("--testall",), ("--test-js",), ("--test-js", "mymod"), ("--test-js-all",)):
            res = self.run_script("test.sh", *args)
            self.assertEqual(res.returncode, 2, f"{args}: {res.stderr}")
            self.assertIn("Refused broad test run", res.stderr)
            self.assertNotIn("--approved", res.stderr)
        self.assertEqual(self.calls(), [])

    def test_targeted_js_test_passes_and_missing_js_never_falls_back(self):
        ok = self.run_script("test.sh", "--test-js", "mymod", "widget.test.js")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("web:WebSuite.test_unit_desktop[@mymod/widget]", self.calls()[-1])

        missing = self.run_script("test.sh", "--test-js", "mymod", "missing.test.js", "--agent")
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(len(self.calls()), 1)

        nojs = self.run_script("test.sh", "--test-js", "nojsmod", "--agent", "--approved", "Gerhard 2026-12-17")
        self.assertEqual(nojs.returncode, 1)
        self.assertIn("Refusing to fall back", nojs.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_approved_broad_test_runs_and_logs(self):
        res = self.run_script("test.sh", "--test", "mymod", "--approved", "Gerhard OK 2026-12-17")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("--test-tags=/mymod", self.calls()[0])
        log_text = self.broad_log.read_text()
        self.assertIn("tool=odoo-test", log_text)
        self.assertIn("Gerhard OK 2026-12-17", log_text)

    def test_upgrade_flag_prints_migration_preflight(self):
        res = self.run_script("test.sh", "--test", "mymod", "test_unit.py:TestUnit.test_ok", "--upgrade")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Migration preflight: mymod has 1 migration script(s)", res.stderr)

    def test_install_refuses_bulk_and_allows_single_update_with_preflight(self):
        for args in (("--all",), ("--update-all",), ("--update", "all"), ("--update", "base")):
            res = self.run_script("install.sh", *args)
            self.assertEqual(res.returncode, 2, f"{args}: {res.stderr}")
            self.assertNotIn("--approved", res.stderr)
        self.assertEqual(self.calls(), [])

        ok = self.run_script("install.sh", "--update", "mymod")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("Migration preflight: mymod", ok.stdout)
        self.assertEqual(len(self.calls()), 1)

        approved = self.run_script("install.sh", "--update-all", "--approved", "Gerhard OK 2026-12-17")
        self.assertEqual(approved.returncode, 0, approved.stderr)
        self.assertIn("tool=odoo-install", self.broad_log.read_text())

    def test_upgrade_refuses_broad_and_allows_narrow_with_preflight(self):
        for target in ("all", "base", "m1,m2,m3,m4"):
            res = self.run_script("upgrade.sh", target)
            self.assertEqual(res.returncode, 2, f"{target}: {res.stderr}")
            self.assertNotIn("--approved", res.stderr)
        self.assertEqual(self.calls(), [])

        ok = self.run_script("upgrade.sh", "mymod")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("Migration preflight: mymod has 1 migration script(s)", ok.stdout)
        self.assertEqual(len(self.calls()), 1)

        approved = self.run_script("upgrade.sh", "--approved", "Gerhard OK 2026-12-17", "all")
        self.assertEqual(approved.returncode, 0, approved.stderr)
        self.assertIn("tool=odoo-upgrade", self.broad_log.read_text())


if __name__ == "__main__":
    unittest.main()
