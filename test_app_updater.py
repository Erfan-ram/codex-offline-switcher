from io import BytesIO
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

import app_updater as updater

SHA = "a" * 40


def archive(extra=None):
    stream = BytesIO()
    with ZipFile(stream, "w") as bundle:
        for name in sorted(updater.REQUIRED):
            bundle.writestr("repo-revision/" + name, b"# new code\n" if name.endswith(".py") else b"new asset")
        for name, data in (extra or {}).items():
            bundle.writestr("repo-revision/" + name, data)
    return stream.getvalue()


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in updater.REQUIRED:
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"# previous\n" if name.endswith(".py") else b"previous asset")
        for name in ("accounts.sqlite3", "auth.json", "config.toml", "settings.json", "profiles/keep/auth.json", "backups/keep.txt"):
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"private user data")
        self.metadata = {"latest": SHA, "current": None, "available": True}

    def test_apply_changes_only_runtime_and_keeps_backup_and_user_data(self):
        old = {name: (self.root / name).read_bytes() for name in updater.REQUIRED}
        data_names = ["accounts.sqlite3", "auth.json", "config.toml", "settings.json", "profiles/keep/auth.json", "backups/keep.txt"]
        bundle = archive({**dict.fromkeys(data_names, b"do not install"),
                          "Close-CodexAndVSCode.ps1": b"# updated launcher"})
        with patch.object(updater, "check", return_value=self.metadata), patch.object(updater, "fetch", return_value=bundle):
            result = updater.apply(self.root, SHA)
        self.assertTrue(result["updated"])
        self.assertEqual(updater.current_version(self.root), SHA)
        self.assertEqual((self.root / "Close-CodexAndVSCode.ps1").read_bytes(), b"# updated launcher")
        for name in data_names:
            self.assertEqual((self.root / name).read_bytes(), b"private user data")
        for name in updater.REQUIRED:
            self.assertEqual((Path(result["backup"]) / name).read_bytes(), old[name])

    def test_replace_failure_rolls_back_every_changed_file(self):
        old = {name: (self.root / name).read_bytes() for name in updater.REQUIRED}
        real_replace = updater.os.replace
        calls = 0
        def replace(source, destination):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated disk failure")
            return real_replace(source, destination)
        with patch.object(updater, "check", return_value=self.metadata), patch.object(updater, "fetch", return_value=archive()), \
             patch.object(updater.os, "replace", side_effect=replace):
            with self.assertRaises(updater.UpdateError):
                updater.apply(self.root, SHA)
        for name in updater.REQUIRED:
            self.assertEqual((self.root / name).read_bytes(), old[name])
        self.assertIsNone(updater.current_version(self.root))

    def test_broken_python_or_missing_runtime_is_rejected_before_install(self):
        for contents in (archive({"new_module.py": b"def invalid !"}), b"not a zip"):
            with self.assertRaises(updater.UpdateError):
                updater.read_archive(contents)
        stream = BytesIO()
        with ZipFile(stream, "w") as bundle:
            bundle.writestr("repo/README.md", "incomplete")
        with self.assertRaises(updater.UpdateError):
            updater.read_archive(stream.getvalue())

    def test_traversal_symlinks_and_duplicate_paths_are_rejected(self):
        for name, symlink in (("repo/../auth.json", False), ("/absolute/file.py", False), ("repo/link.py", True)):
            stream = BytesIO()
            with ZipFile(stream, "w") as bundle:
                entry = ZipInfo(name)
                if symlink:
                    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
                bundle.writestr(entry, "target")
            with self.assertRaises(updater.UpdateError):
                updater.read_archive(stream.getvalue())

    def test_import_health_failure_leaves_installed_files_untouched(self):
        from subprocess import CompletedProcess
        with patch.object(updater, "check", return_value=self.metadata), patch.object(updater, "fetch", return_value=archive()), \
             patch.object(updater.subprocess, "run", return_value=CompletedProcess([], 1)):
            with self.assertRaises(updater.UpdateError):
                updater.apply(self.root, SHA)
        self.assertEqual((self.root / "accounts_web.py").read_bytes(), b"# previous\n")
        self.assertIsNone(updater.current_version(self.root))

    def test_checkout_and_changed_remote_commit_are_not_overwritten(self):
        (self.root / ".git").write_text("gitdir: other")
        with self.assertRaises(updater.UpdateError):
            updater.apply(self.root, SHA)
        (self.root / ".git").unlink()
        with patch.object(updater, "check", return_value={"latest": "b" * 40}):
            with self.assertRaises(updater.UpdateError):
                updater.apply(self.root, SHA)

    def test_current_version_does_not_download_or_apply_again(self):
        (self.root / updater.VERSION_FILE).write_text(json.dumps({"commit": SHA}))
        with patch.object(updater, "check", return_value=self.metadata), patch.object(updater, "fetch") as fetch:
            self.assertFalse(updater.apply(self.root, SHA)["updated"])
        fetch.assert_not_called()

    def test_check_reports_exact_commit_and_fixed_main_source(self):
        response = {"sha": SHA, "commit": {"message": "Improve dashboard\nMore details"}}
        with patch.object(updater, "fetch", return_value=json.dumps([response]).encode()) as fetch:
            result = updater.check(self.root)
        self.assertEqual(result["latest"], SHA)
        self.assertEqual(result["summary"], "Improve dashboard")
        self.assertIn("/commits?sha=main&per_page=1", fetch.call_args.args[0])

    def test_checkout_check_does_not_offer_install_or_contact_github(self):
        (self.root / ".git").write_text("gitdir: other")
        with patch.object(updater, "fetch") as fetch:
            self.assertEqual(updater.check(self.root), {"available": False, "installable": False})
        fetch.assert_not_called()

    def test_download_error_is_not_misreported_as_invalid_metadata(self):
        with patch.object(updater, "fetch", side_effect=updater.UpdateError("download limit")):
            with self.assertRaisesRegex(updater.UpdateError, "download limit"):
                updater.check(self.root)

    def test_invalid_metadata_is_rejected_without_exposing_response(self):
        for response in (b'<html>proxy error</html>', b'[]', b'{"secret":"private"}'):
            with patch.object(updater, "fetch", return_value=response):
                with self.assertRaises(updater.UpdateError) as error:
                    updater.check(self.root)
                self.assertNotIn('private', str(error.exception))
