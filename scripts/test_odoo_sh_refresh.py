"""Regression tests for the refresh row-count check and the filestore opt-in.

Run: python3 -m unittest scripts/test_odoo_sh_refresh.py
"""

import datetime as dt
import types
import unittest
from unittest.mock import patch

import tempfile
from pathlib import Path

from scripts.odoo_sh_refresh import SAST, Failed, Refresh, check_config, copy_dump, unexpected_errors


class WorktreeTargetTest(unittest.TestCase):
    def test_shared_worktree_resolves_its_private_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / 'ibcorr'
            root = Path(tmp) / 'ibcorr-refresh-test'
            (main / '.odoo').mkdir(parents=True)
            root.mkdir()
            (main / '.odoo/config.toml').write_text('version=1\n[project]\nname="ibcorr"\n[database]\nname="ibcorr"\n')
            (root / '.odoo').symlink_to(main / '.odoo', target_is_directory=True)
            refresh = Refresh.__new__(Refresh)
            refresh.checkout = root
            with patch('scripts.odoo_sh_refresh.runtime_config.primary_worktree', return_value=main), \
                    patch('scripts.odoo_sh_refresh.runtime_config.worktree_allocation_path', return_value=root / 'allocation.toml'):
                self.assertEqual(refresh.project_database(), 'ibcorr_refresh_test')

    def test_main_checkout_keeps_its_machine_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.odoo').mkdir()
            (root / '.odoo/config.toml').write_text('version=1\n[database]\nname="portable"\n')
            (root / '.odoo/worktree.toml').write_text('[database]\nname="local_main"\n')
            refresh = Refresh.__new__(Refresh)
            refresh.checkout = root
            self.assertEqual(refresh.project_database(), 'local_main')


class CountsTest(unittest.TestCase):
    def make_refresh(self, baseline, counts):
        refresh = Refresh.__new__(Refresh)
        refresh.status = {"row_counts": baseline}
        refresh.min_ratio = 0.9
        refresh.warnings = []
        refresh.step = lambda name: None
        refresh.counts = lambda: counts
        return refresh

    @patch("scripts.odoo_sh_refresh.log")
    def test_legacy_pair_uses_last_good_count(self, _log):
        refresh = self.make_refresh({"account_move": [58024, 58167]}, {"account_move": 58167})

        refresh.sanity()

        self.assertEqual(refresh.status["row_counts"], {"account_move": 58167})

    @patch("scripts.odoo_sh_refresh.log")
    def test_legacy_pair_still_detects_drop(self, _log):
        refresh = self.make_refresh({"account_move": [100, 200]}, {"account_move": 150})

        with self.assertRaisesRegex(Failed, "account_move 150 \\(was 200\\)"):
            refresh.sanity()

        self.assertEqual(refresh.status["row_counts"], {"account_move": [100, 200]})


class FilestoreTest(unittest.TestCase):
    def make_refresh(self, with_filestore=False, opt_in=False, days=("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"),
                     last=None):
        refresh = Refresh.__new__(Refresh)
        refresh.args = types.SimpleNamespace(with_filestore=with_filestore)
        refresh.filestore_opt_in = opt_in
        refresh.days = list(days)
        refresh.filestore_max_age = dt.timedelta(days=7)
        refresh.filestore_remote = "/remote/filestore"
        refresh.ssh_target = "user@host"
        refresh.db = "db"
        refresh.status = {"filestore_copied": last} if last else {}
        refresh.step = lambda name: None
        refresh.calls = []
        refresh.rsync = lambda *a, **k: refresh.calls.append(a)
        return refresh

    @patch("scripts.odoo_sh_refresh.log")
    def test_default_skips_even_on_its_day_and_when_stale(self, _log):
        refresh = self.make_refresh()  # every day listed, never copied before
        refresh.filestore()
        self.assertEqual(refresh.calls, [])
        self.assertNotIn("filestore_copied", refresh.status)

    @patch("scripts.odoo_sh_refresh.log")
    def test_cli_opt_in_copies(self, _log):
        with tempfile.TemporaryDirectory() as tmp:
            refresh = self.make_refresh(with_filestore=True, days=())
            refresh.data_dir = Path(tmp)
            refresh.filestore()
        self.assertEqual(len(refresh.calls), 1)
        self.assertIn("filestore_copied", refresh.status)

    @patch("scripts.odoo_sh_refresh.log")
    def test_config_opt_in_uses_schedule(self, _log):
        with tempfile.TemporaryDirectory() as tmp:
            refresh = self.make_refresh(opt_in=True)
            refresh.data_dir = Path(tmp)
            refresh.filestore()
        self.assertEqual(len(refresh.calls), 1)

    @patch("scripts.odoo_sh_refresh.log")
    def test_config_opt_in_off_day_recent_copy_keeps(self, _log):
        today = dt.datetime.now(SAST).date().isoformat()
        refresh = self.make_refresh(opt_in=True, days=(), last=today)
        refresh.filestore()
        self.assertEqual(refresh.calls, [])

    def test_filestore_keys_optional_in_config(self):
        config = {
            "source": {"ssh": 1, "key": 1, "dump": 1},
            "target": {k: 1 for k in ("database", "checkout", "conf", "report_url", "data_dir", "session",
                                      "lock", "state_dir", "data_source")},
            "run": {k: 1 for k in ("fresh", "min_free_gb", "min_backup_age_min", "max_backup_age_hours",
                                   "allowed_restore_errors", "min_ratio", "count_tables", "neutralize_sql")},
        }
        try:
            check_config(config)
        except Failed as exc:
            self.assertNotIn("filestore", str(exc))


if __name__ == "__main__":
    unittest.main()


class ZipSourceTest(unittest.TestCase):
    """--zip restores a backup zip downloaded from Odoo.sh (dump.sql + filestore/) instead of SSH."""

    def make_refresh(self, tmp):
        import zipfile
        tmp = Path(tmp)
        archive = tmp / 'ntz-consult-ibcorr-main-29844790_2026-10-26_162114_test_fs.zip'
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('dump.sql', 'CREATE TABLE x ();\n')
            z.writestr('filestore/ab/abc', 'new')
        refresh = Refresh.__new__(Refresh)
        refresh.args = types.SimpleNamespace(zip=str(archive), with_filestore=False)
        refresh.zip = archive
        refresh.state = tmp / 'state'
        refresh.state.mkdir()
        refresh.dump = tmp / 'dump.sql'
        refresh.data_dir = tmp / 'data'
        refresh.db = 'ibcorr'
        refresh.status = {}
        refresh.step = lambda name: None
        refresh.psql = lambda *a, **k: '1'
        return refresh

    def test_backup_time_and_size_come_from_the_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            refresh = self.make_refresh(tmp)
            moment, size = refresh.zip_backup()
            self.assertEqual(moment, dt.datetime(2026, 10, 26, 16, 21, 14, tzinfo=dt.timezone.utc))
            self.assertEqual(size, len('CREATE TABLE x ();\n'))

    @patch('scripts.odoo_sh_refresh.log')
    def test_download_extracts_the_dump(self, _log):
        with tempfile.TemporaryDirectory() as tmp:
            refresh = self.make_refresh(tmp)
            refresh.download()
            self.assertEqual(refresh.dump.read_text(), 'CREATE TABLE x ();\n')
            self.assertEqual(refresh.dump.stat().st_mode & 0o777, 0o600)

    @patch('scripts.odoo_sh_refresh.log')
    def test_filestore_is_replaced_from_the_zip(self, _log):
        with tempfile.TemporaryDirectory() as tmp:
            refresh = self.make_refresh(tmp)
            target = refresh.data_dir / 'filestore' / 'ibcorr'
            (target / 'old').mkdir(parents=True)
            (target / 'old/gone').write_text('old')
            refresh.filestore()
            self.assertEqual((target / 'ab/abc').read_text(), 'new')
            self.assertFalse((target / 'old/gone').exists())
            self.assertFalse((refresh.state / 'filestore.part').exists())

    @patch('scripts.odoo_sh_refresh.log')
    def test_a_zip_with_no_filestore_files_keeps_the_filestore(self, _log):
        import zipfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            archive = tmp / 'ntz-consult-ibcorr-main-29844790_2026-11-27_122416_test_nofs.zip'
            with zipfile.ZipFile(archive, 'w') as z:
                z.writestr('dump.sql', 'CREATE TABLE x ();\n')
                z.writestr('filestore/', '')
            refresh = self.make_refresh(tmp)
            refresh.zip = archive
            refresh.args.zip = str(archive)
            target = refresh.data_dir / 'filestore' / 'ibcorr'
            (target / 'old').mkdir(parents=True)
            (target / 'old/kept').write_text('kept')
            refresh.filestore()
            self.assertEqual((target / 'old/kept').read_text(), 'kept')
            self.assertNotIn('filestore_copied', refresh.status)


class RestoreErrorsTest(unittest.TestCase):
    def test_odoo_sh_column_option_is_not_an_error(self):
        # Odoo.sh dumps set a column option that a newer local Postgres does not know (2026-11-17).
        lines = ['ERROR:  unrecognized parameter "pg_attver"'] * 14 + [
            'ERROR:  must be owner of extension vector', 'ERROR:  relation "x" does not exist']
        self.assertEqual(unexpected_errors(lines), lines[14:])

    def test_other_unrecognized_parameters_still_count(self):
        lines = ['ERROR:  unrecognized parameter "fillfactor2"']
        self.assertEqual(unexpected_errors(lines), lines)


class SkipTableDataTest(unittest.TestCase):
    SAMPLE_DUMP = (
        b"CREATE TABLE public.ibcorr_import_sage_raw (id integer);\n"
        b"CREATE TABLE public.sale_order (id integer);\n"
        b"COPY public.ibcorr_import_sage_raw (id) FROM stdin;\n"
        b"1\n"
        b"2\n"
        b"3\n"
        b"\\.\n"
        b"COPY public.sale_order (id) FROM stdin;\n"
        b"10\n"
        b"\\.\n"
        b"CREATE INDEX idx_sage_raw ON public.ibcorr_import_sage_raw (id);\n"
    )

    def test_copy_dump_drops_only_skipped_table_rows_and_keeps_schema(self):
        import io
        dest = io.BytesIO()
        skipped = copy_dump(io.BytesIO(self.SAMPLE_DUMP), dest, ["public.ibcorr_import_sage_raw"])
        out = dest.getvalue()
        self.assertEqual(skipped, {"public.ibcorr_import_sage_raw": 3})
        self.assertIn(b"CREATE TABLE public.ibcorr_import_sage_raw", out)
        self.assertIn(b"CREATE INDEX idx_sage_raw", out)
        self.assertNotIn(b"COPY public.ibcorr_import_sage_raw", out)
        self.assertIn(b"COPY public.sale_order (id) FROM stdin;\n10\n\\.\n", out)

    def test_copy_dump_handles_quoted_and_unqualified_names(self):
        import io
        quoted = self.SAMPLE_DUMP.replace(
            b"COPY public.ibcorr_import_sage_raw", b'COPY "public"."ibcorr_import_sage_raw"'
        )
        dest = io.BytesIO()
        skipped = copy_dump(io.BytesIO(quoted), dest, ["ibcorr_import_sage_raw"])
        self.assertEqual(skipped, {"public.ibcorr_import_sage_raw": 3})
        self.assertNotIn(b'COPY "public"."ibcorr_import_sage_raw"', dest.getvalue())

    def test_copy_dump_empty_skip_passes_through_verbatim(self):
        import io
        dest = io.BytesIO()
        skipped = copy_dump(io.BytesIO(self.SAMPLE_DUMP), dest, [])
        self.assertEqual(skipped, {})
        self.assertEqual(dest.getvalue(), self.SAMPLE_DUMP)

    @patch("scripts.odoo_sh_refresh.log")
    def test_zip_download_applies_skip_table_data(self, _log):
        import zipfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            archive = tmp / "ntz-consult-ibcorr-main-29844790_2026-11-30_000000_test.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("dump.sql", self.SAMPLE_DUMP)
            refresh = Refresh.__new__(Refresh)
            refresh.args = types.SimpleNamespace(zip=str(archive), with_filestore=False)
            refresh.zip = archive
            refresh.state = tmp / "state"
            refresh.state.mkdir()
            refresh.dump = tmp / "dump.sql"
            refresh.db = "ibcorr"
            refresh.skip_table_data = ["public.ibcorr_import_sage_raw"]
            refresh.status = {}
            refresh.step = lambda name: None
            refresh.psql = lambda *a, **k: "1"
            refresh.download()
            out = refresh.dump.read_bytes()
            self.assertNotIn(b"COPY public.ibcorr_import_sage_raw", out)
            self.assertIn(b"COPY public.sale_order", out)

    def test_skip_table_data_is_optional_in_config(self):
        config = {
            "source": {"ssh": 1, "key": 1, "dump": 1},
            "target": {k: 1 for k in ("database", "checkout", "conf", "report_url", "data_dir", "session",
                                      "lock", "state_dir", "data_source")},
            "run": {k: 1 for k in ("fresh", "min_free_gb", "min_backup_age_min", "max_backup_age_hours",
                                   "allowed_restore_errors", "min_ratio", "count_tables", "neutralize_sql",
                                   "skip_table_data")},
        }
        check_config(config)
