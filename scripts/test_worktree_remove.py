"""Tests for scripts/worktree_remove.sh (odoo-worktree-remove) with fake dropdb/pgrep.

Run: python3 -m unittest scripts/test_worktree_remove.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import ports  # noqa: E402

SCRIPT = SCRIPTS / "worktree_remove.sh"


class WorktreeRemoveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.log = self.base / "calls.log"
        fake = self.base / "bin"
        fake.mkdir()
        (fake / "dropdb").write_text('#!/bin/sh\necho "dropdb $* pw=${PGPASSWORD:+set}" >> "$FAKE_LOG"\n')
        (fake / "pgrep").write_text(
            '#!/bin/sh\necho "pgrep $*" >> "$FAKE_LOG"\n'
            'if [ -f "$FAKE_PIDFILE" ]; then cat "$FAKE_PIDFILE"; rm -f "$FAKE_PIDFILE"; exit 0; fi\nexit 1\n')
        (fake / "port-tool").write_text('#!/bin/sh\necho "port-tool $*" >> "$FAKE_LOG"\n')
        for tool in fake.iterdir():
            tool.chmod(0o755)
        self.register = self.base / "ports.toml"
        self.register.write_text(
            'version = 1\nwork_root = "%s"\n\n[projects.demo]\nmain = 8100\nworktrees = [8300, 8349]\n'
            'worktree_tests = [24000, 25999]\ntest_block = 40\nremove_hook = "echo hook-ran $ODOO_REMOVED_DB >> $FAKE_LOG"\n'
            % self.base)
        self.env = dict(os.environ, PATH=f"{fake}:{os.environ['PATH']}", FAKE_LOG=str(self.log),
                        FAKE_PIDFILE=str(self.base / "pids"), ODOO_PORTS_REGISTER=str(self.register),
                        ODOO_PORTS_LOCK=str(self.base / "ports.lock"), XDG_CACHE_HOME=str(self.base / "cache"),
                        GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        self.env.pop("ODOO_WORKTREE_REMOVE_HOOK", None)
        self.main = self.base / "demo"
        self.git("init", "-q", "-b", "main", str(self.main))
        self.write_config(self.main, "demo", 8100)
        (self.main / ".gitignore").write_text("/.odoo/worktree.toml\n/.odoo/secrets.env\n/.odoo/data/\n/.odoo/odoo.conf\n")
        self.git("-C", str(self.main), "add", ".")
        self.git("-C", str(self.main), "commit", "-qm", "init")
        self.wt = self.base / "demo-feature"
        self.git("-C", str(self.main), "worktree", "add", "-q", "-b", "feature", str(self.wt))
        (self.wt / ".odoo" / "worktree.toml").write_text(
            '[database]\nname = "demo_feature"\nhost = "localhost"\n\n[ports]\nhttp = 8300\n'
            'test_range_start = 24000\ntest_range_end = 24039\n')
        (self.wt / ".odoo" / "secrets.env").write_text("DB_PASSWORD=not-printed\n")
        (self.wt / ".odoo" / "data" / "filestore" / "demo_feature").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        subprocess.run(["git", *args], check=True, env=self.env, capture_output=True)

    def write_config(self, root, project, http):
        (root / ".odoo").mkdir(parents=True, exist_ok=True)
        (root / ".odoo" / "config.toml").write_text(
            f'version = 1\n\n[project]\nname = "{project}"\n\n[database]\nname = "{project}"\n\n'
            f'[ports]\nhttp = {http}\n')

    def remove(self, *args):
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True,
                              env=self.env, stdin=subprocess.DEVNULL)

    def calls(self):
        return self.log.read_text() if self.log.exists() else ""

    def test_dry_run_changes_nothing(self):
        done = self.remove("--dry-run", str(self.wt))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("demo_feature (dropped)", done.stdout)
        self.assertTrue(self.wt.exists())
        self.assertNotIn("dropdb", self.calls())
        self.assertNotIn("port-tool", self.calls())

    def test_removes_folder_database_branch_and_runs_hook(self):
        (self.base / "pids").write_text("999999\n")
        done = self.remove("--yes", str(self.wt))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(self.wt.exists())
        calls = self.calls()
        self.assertIn("dropdb --host localhost --if-exists --force demo_feature pw=set", calls)
        self.assertIn("hook-ran demo_feature", calls)
        self.assertNotIn("not-printed", done.stdout + done.stderr)
        listing = subprocess.run(["git", "-C", str(self.main), "worktree", "list"], capture_output=True,
                                 text=True, env=self.env).stdout
        self.assertNotIn("demo-feature", listing)
        branches = subprocess.run(["git", "-C", str(self.main), "branch"], capture_output=True,
                                  text=True, env=self.env).stdout
        self.assertNotIn("feature", branches)

    def test_ports_are_free_once_the_folder_is_gone(self):
        register = ports.load_register(self.register, required=True)
        before = ports.allocate(register, "demo", owners=ports.claims(register),
                                is_listening=lambda port: False)
        self.assertEqual(before["http"], 8301)
        self.assertEqual(self.remove("--yes", str(self.wt)).returncode, 0)
        after = ports.allocate(register, "demo", owners=ports.claims(register),
                               is_listening=lambda port: False)
        self.assertEqual(after["http"], 8300)

    def test_refuses_uncommitted_work(self):
        (self.wt / "new.py").write_text("x = 1\n")
        done = self.remove("--yes", str(self.wt))
        self.assertEqual(done.returncode, 1)
        self.assertIn("uncommitted", done.stdout)
        self.assertTrue(self.wt.exists())
        self.assertNotIn("dropdb", self.calls())

    def test_refuses_unpushed_commits_unless_forced(self):
        (self.wt / "work.py").write_text("x = 1\n")
        self.git("-C", str(self.wt), "add", "work.py")
        self.git("-C", str(self.wt), "commit", "-qm", "work")
        done = self.remove("--yes", str(self.wt))
        self.assertEqual(done.returncode, 1)
        self.assertIn("not in any other branch", done.stdout)
        self.assertTrue(self.wt.exists())
        forced = self.remove("--yes", "--force", str(self.wt))
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertFalse(self.wt.exists())

    def test_merged_commits_are_not_at_risk(self):
        (self.wt / "work.py").write_text("x = 1\n")
        self.git("-C", str(self.wt), "add", "work.py")
        self.git("-C", str(self.wt), "commit", "-qm", "work")
        self.git("-C", str(self.main), "merge", "-q", "--ff-only", "feature")
        done = self.remove("--yes", str(self.wt))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_refuses_primary_checkout(self):
        done = self.remove("--yes", str(self.main))
        self.assertEqual(done.returncode, 1)
        self.assertIn("primary checkout", done.stderr)

    def test_refuses_primary_database(self):
        (self.wt / ".odoo" / "worktree.toml").write_text('[ports]\nhttp = 8300\n')
        done = self.remove("--yes", str(self.wt))
        self.assertEqual(done.returncode, 1)
        self.assertIn("primary checkout's database", done.stderr)
        self.assertTrue(self.wt.exists())

    def test_needs_yes_without_terminal(self):
        done = self.remove(str(self.wt))
        self.assertEqual(done.returncode, 1)
        self.assertIn("--yes", done.stderr)
        self.assertTrue(self.wt.exists())

    def test_explicit_hook_wins(self):
        done = self.remove("--yes", "--hook", "echo explicit >> $FAKE_LOG", str(self.wt))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("explicit", self.calls())
        self.assertNotIn("hook-ran", self.calls())

    def share_main_filestore(self):
        """Link the worktree's filestore to the primary one, as filestore_link.sh does."""
        main_data = self.main / ".odoo" / "data"
        with open(self.main / ".odoo" / "config.toml", "a") as fh:
            fh.write('\n[odoo]\ndata_dir = "%s"\n' % main_data)
        with open(self.wt / ".odoo" / "worktree.toml", "a") as fh:
            fh.write('\n[odoo]\ndata_dir = "%s"\n' % (self.wt / ".odoo" / "data"))
        (self.wt / ".odoo" / "data" / "filestore" / "demo_feature").rmdir()
        done = subprocess.run(["bash", str(SCRIPTS / "filestore_link.sh"), str(self.wt)],
                              capture_output=True, text=True, env=self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        main_fs = main_data / "filestore" / "demo"
        (main_fs / "ab").mkdir(parents=True, exist_ok=True)
        (main_fs / "ab" / "logo").write_text("main logo")
        link = self.wt / ".odoo" / "data" / "filestore" / "demo_feature"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(main_fs))
        return main_fs, link

    def test_filestore_link_is_idempotent_and_keeps_copies(self):
        main_fs, link = self.share_main_filestore()
        again = subprocess.run(["bash", str(SCRIPTS / "filestore_link.sh"), str(self.wt)],
                               capture_output=True, text=True, env=self.env)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(os.readlink(link), str(main_fs))
        link.unlink()
        link.mkdir()
        (link / "copied").write_text("x")
        fixed = subprocess.run(["bash", str(SCRIPTS / "filestore_link.sh"), str(self.wt)],
                               capture_output=True, text=True, env=self.env)
        self.assertEqual(fixed.returncode, 0, fixed.stderr)
        self.assertTrue(link.is_symlink())
        baks = list(link.parent.glob("demo_feature.bak-*"))
        self.assertEqual(len(baks), 1)
        self.assertEqual((baks[0] / "copied").read_text(), "x")

    def test_remove_unlinks_shared_filestore_but_never_deletes_main(self):
        main_fs, link = self.share_main_filestore()
        done = self.remove("--yes", str(self.wt))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(self.wt.exists())
        self.assertIn("primary filestore untouched", done.stdout)
        self.assertEqual((main_fs / "ab" / "logo").read_text(), "main logo")

    def test_remove_refuses_real_filestore_inside_primary_checkout(self):
        main_fs, link = self.share_main_filestore()
        # The worktree's data dir aliases the primary one: its filestore dir is a real directory
        # inside the primary checkout and must never be rm -rf'd.
        wt_data = self.wt / ".odoo" / "data"
        link.unlink()
        wt_data.joinpath("filestore").rmdir()
        wt_data.rmdir()
        wt_data.symlink_to(self.main / ".odoo" / "data")
        (main_fs.parent / "demo_feature").mkdir()
        (main_fs.parent / "demo_feature" / "keep").write_text("k")
        done = self.remove("--yes", "--force", str(self.wt))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("primary checkout's filestore", done.stderr)
        self.assertEqual((main_fs / "ab" / "logo").read_text(), "main logo")
        self.assertTrue((main_fs.parent / "demo_feature" / "keep").exists())

    def shared_worktree(self):
        """A worktree whose .odoo links to the primary folder, with a pool allocation."""
        wt = self.base / "demo-shared"
        self.git("-C", str(self.main), "worktree", "add", "-q", "-b", "shared", str(wt))
        self.git("-C", str(wt), "update-index", "--skip-worktree", ".odoo/config.toml")
        import shutil
        shutil.rmtree(wt / ".odoo")
        (wt / ".odoo").symlink_to(self.main / ".odoo")
        exclude = self.main / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("/.odoo\n")
        register = ports.load_register(self.register, required=True)
        allocated = ports.assign(register, "demo", wt, "demo_shared",
                                 environ={"ODOO_PORTS_LOCK": str(self.base / "ports.lock")})
        conf = self.base / "cache" / "odoo-utils" / "conf" / "demo-shared.conf"
        conf.parent.mkdir(parents=True)
        conf.write_text("[options]\n")
        (self.main / ".odoo" / "demo_shared.log").write_text("log\n")
        (self.main / ".odoo" / "demo.log").write_text("main log\n")
        (self.main / ".odoo" / "odoo.conf").write_text("[options]\nmain\n")
        return wt, allocated, conf

    def test_shared_worktree_removal_never_targets_the_main_server(self):
        wt, allocated, conf = self.shared_worktree()
        done = self.remove("--yes", str(wt))
        self.assertEqual(done.returncode, 0, done.stderr)
        calls = self.calls()
        self.assertIn(f"pgrep -f -- -c {conf}", calls)
        self.assertNotIn(str(self.main / ".odoo" / "odoo.conf"), calls)
        self.assertIn("dropdb --if-exists --force demo_shared", calls)
        self.assertEqual((self.main / ".odoo" / "odoo.conf").read_text(), "[options]\nmain\n")
        self.assertEqual((self.main / ".odoo" / "demo.log").read_text(), "main log\n")
        self.assertTrue((self.main / ".odoo" / "config.toml").is_file())

    def test_shared_worktree_removal_releases_ports_and_deletes_its_files(self):
        wt, allocated, conf = self.shared_worktree()
        done = self.remove("--yes", str(wt))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(
            f"port-tool release {allocated['http']} {allocated['gevent']} --owner odoo-demo_shared",
            self.calls(),
        )
        self.assertFalse(conf.exists())
        self.assertFalse((self.main / ".odoo" / "demo_shared.log").exists())
        self.assertFalse(wt.exists())
        allocation = self.main / ".git" / "worktrees" / "demo-shared" / "odoo-worktree.toml"
        self.assertFalse(allocation.exists())

if __name__ == "__main__":
    unittest.main()
