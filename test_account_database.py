import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch

import codex_accounts as accounts


def credential(account, token):
    return json.dumps({"tokens": {"account_id": account, "access_token": token}}).encode()


class AccountDatabaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "store"
        self.enterContext(patch.object(accounts, "store_path", return_value=self.root))
        self.enterContext(patch.object(accounts, "codex_home", return_value=self.root.with_name("codex")))

    def legacy_snapshot(self, name, sequence, data):
        profile = self.root / "profiles" / name
        folder = profile / "snapshots" / f"20261128T000000{sequence:03d}Z-{'0' * 32}"
        folder.mkdir(parents=True)
        (profile / "identity.sha256").write_text(accounts.identity(data), encoding="ascii")
        accounts.write_files(folder, data)
        return folder

    def test_migration_preserves_history_and_runs_once(self):
        first = credential("account", "first")
        latest = credential("account", "latest")
        self.legacy_snapshot("personal", 0, first)
        legacy = self.legacy_snapshot("personal", 1, latest)

        self.assertEqual(accounts.read_saved("personal"), latest)
        self.assertEqual(accounts.profile_ids(), {"personal": accounts.identity(latest)})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.root / "accounts.sqlite3").stat().st_mode), 0o600)
        self.assertEqual(accounts.read_package(legacy), latest)

        with patch("builtins.input", return_value="y"):
            accounts.remove_profile("personal")
        self.assertEqual(accounts.profile_ids(), {})
        archived = sorted((self.root / "removed-profiles").glob("*/snapshots/*"))
        self.assertEqual([accounts.read_package(path) for path in archived], [first, latest])

    def test_migration_rolls_back_if_a_legacy_snapshot_is_corrupt(self):
        first = credential("first-account", "first")
        second = credential("second-account", "second")
        self.legacy_snapshot("first", 0, first)
        corrupt = self.legacy_snapshot("second", 0, second) / "SHA256.txt"
        checksum = corrupt.read_bytes()
        corrupt.write_bytes(b"bad checksum")
        with self.assertRaisesRegex(ValueError, "Could not migrate profile 'second'"):
            accounts.profile_ids()
        db = sqlite3.connect(self.root / "accounts.sqlite3")
        try:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall(), [])
        finally:
            db.close()
        corrupt.write_bytes(checksum)
        self.assertEqual(set(accounts.profile_ids()), {"first", "second"})

    def test_save_and_zip_round_trip_with_account_conflicts(self):
        first = credential("first-account", "first")
        updated = credential("first-account", "updated")
        second = credential("second-account", "second")
        self.assertEqual(accounts.save_profile(" PERSONAL ", first), "personal")
        accounts.save_profile("personal", updated)
        accounts.save_profile("work", second)
        with self.assertRaisesRegex(ValueError, "different account"):
            accounts.save_profile("personal", second)
        with self.assertRaisesRegex(ValueError, "already saved"):
            accounts.save_profile("duplicate", first)

        bundle = accounts.export_all()
        target = self.root.with_name("destination")
        with patch.object(accounts, "store_path", return_value=target):
            accounts.save_profile("personal", credential("third-account", "third"))
            accounts.save_profile("company", second)
            self.assertEqual(accounts.import_all(bundle), ["personal-1", "company"])
            self.assertEqual(accounts.read_saved("personal-1"), updated)
            self.assertEqual(accounts.read_saved("company"), second)

    def test_remove_keeps_profile_when_archiving_fails(self):
        data = credential("account", "token")
        accounts.save_profile("personal", data)
        with patch("builtins.input", return_value="y"), patch.object(
            accounts, "write_files", side_effect=OSError("archive failed")
        ):
            with self.assertRaisesRegex(OSError, "archive failed"):
                accounts.remove_profile("personal")
        self.assertEqual(accounts.read_saved("personal"), data)


if __name__ == "__main__":
    unittest.main()
