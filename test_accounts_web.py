import http.client
from io import BytesIO
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import accounts_web
import codex_accounts as accounts


class DashboardTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        codex_home = root / "codex"
        codex_home.mkdir()
        self.active = b'{"tokens":{"account_id":"sample-account","access_token":"sample-secret"}}'
        (codex_home / "auth.json").write_bytes(self.active)
        self.enterContext(patch.object(accounts, "store_path", return_value=root / "store"))
        self.enterContext(patch.object(accounts, "codex_home", return_value=codex_home))
        self.server = self.enterContext(accounts_web.DashboardServer(0))
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, *, body=None, headers=None, raw=None):
        connection = http.client.HTTPConnection(self.server.host, timeout=5)
        self.addCleanup(connection.close)
        request_headers = {"X-Codex-Token": self.server.token, **(headers or {})}
        if raw is not None:
            data = raw
            request_headers.setdefault("Content-Type", "application/zip")
        else:
            data = json.dumps(body) if body is not None else None
            request_headers.setdefault("Content-Type", "application/json")
        if data is not None:
            request_headers.setdefault("Origin", self.server.origin)
        connection.request("POST" if data is not None else "GET", path, body=data, headers=request_headers)
        response = connection.getresponse()
        return response.status, response.read()

    def test_dashboard_blocks_cross_origin_and_rebound_requests(self):
        self.assertEqual(self.request("/", headers={"Host": "other.example"})[0], 403)
        self.assertEqual(self.request("/api/dashboard", headers={"X-Codex-Token": "bad"})[0], 403)
        self.assertEqual(self.request("/api/save", body={"name": "personal"},
                                      headers={"Origin": "https://other.example"})[0], 403)
        self.assertEqual(accounts.profile_ids(), {})

    def test_web_and_terminal_share_profiles_and_zip_format(self):
        self.assertEqual(self.request("/api/save", body={"name": "personal"})[0], 200)
        self.assertEqual(accounts.read_saved("personal"), self.active)
        status, dashboard = self.request("/api/dashboard")
        self.assertEqual(status, 200)
        self.assertNotIn(b"sample-secret", dashboard)
        self.assertEqual(json.loads(dashboard)["active"]["name"], "personal")

        status, archive = self.request("/api/export", body={})
        self.assertEqual(status, 200)
        with ZipFile(BytesIO(archive)) as bundle:
            self.assertEqual(bundle.read("profiles/personal/auth.json"), self.active)
        self.assertEqual(self.request("/api/remove", body={"name": "personal"})[0], 200)
        self.assertEqual(accounts.profile_ids(), {})
        self.assertEqual(self.request("/api/import", raw=archive)[0], 200)
        self.assertEqual(accounts.read_saved("personal"), self.active)

    def test_switch_uses_existing_backup_and_active_account_logic(self):
        other = b'{"tokens":{"account_id":"other-account","access_token":"other-secret"}}'
        accounts.save_profile("work", other)
        with patch.object(accounts, "close_clients"), patch.object(accounts, "assert_clients_closed"):
            self.assertEqual(self.request("/api/switch", body={"name": "work"})[0], 200)
        self.assertEqual(accounts.read_active()[1], other)
        backups = list((accounts.store_path() / "backups").iterdir())
        self.assertEqual([accounts.read_package(path) for path in backups], [self.active])
