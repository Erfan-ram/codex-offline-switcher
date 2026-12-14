import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import plistlib
import shlex
import sys
import tempfile
from threading import Event, Thread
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

    def test_terminal_requires_authorized_post(self):
        with patch.object(accounts_web, "open_terminal") as launch:
            self.assertEqual(self.request("/api/terminal", body={},
                                          headers={"Origin": "https://other.example"})[0], 403)
            self.assertEqual(self.request("/api/terminal")[0], 404)
            launch.assert_not_called()
            self.assertEqual(self.request("/api/terminal", body={})[0], 200)
            launch.assert_called_once_with()

    def test_dashboard_serves_local_font(self):
        status, content = self.request("/fonts/Vazirmatn-Variable.woff2")
        self.assertEqual(status, 200)
        self.assertTrue(content.startswith(b"wOF2"))

    def test_app_update_check_requires_authorized_local_request(self):
        with patch.object(accounts_web.app_updater, "check", return_value={"latest":"a" * 40, "available":True}) as check:
            self.assertEqual(self.request("/api/update/check", body={}, headers={"Origin":"https://other.example"})[0], 403)
            check.assert_not_called()
            status, content = self.request("/api/update/check", body={})
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(content)["available"])
            check.assert_called_once()

    def test_installed_update_restarts_even_if_browser_disconnects(self):
        restart = Event()
        with (patch.object(accounts_web.app_updater, "apply", return_value={"updated": True}),
              patch.object(accounts_web.DashboardHandler, "send_json", side_effect=BrokenPipeError),
              patch.object(self.server, "shutdown", side_effect=restart.set)):
            with self.assertRaises(http.client.RemoteDisconnected):
                self.request("/api/update/apply", body={"commit": "a" * 40})
            self.assertTrue(restart.wait(timeout=2))
        self.assertTrue(self.server.restart_requested)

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

    def test_import_detects_group_even_when_a_name_is_supplied(self):
        accounts.save_profile("personal", self.active)
        status, archive = self.request("/api/export", body={})
        self.assertEqual(status, 200)
        status, result = self.request("/api/import", raw=archive, headers={"X-Profile-Name": "ignored"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(result)["kind"], "group")
        self.assertEqual(set(accounts.profile_ids()), {"personal"})

    def test_import_single_requires_name_and_reports_detected_type(self):
        accounts.save_profile("personal", self.active)
        status, archive = self.request("/api/export", body={"name": "personal"})
        self.assertEqual(status, 200)
        self.assertEqual(self.request("/api/import", raw=archive)[0], 400)
        status, result = self.request("/api/import", raw=archive, headers={"X-Profile-Name": "personal"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(result)["kind"], "single")
        self.assertEqual(accounts.read_saved("personal"), self.active)

    def test_unsaved_active_account_can_be_saved_from_dashboard(self):
        status, content = self.request("/api/dashboard")
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(content)["active"]["name"])
        self.assertNotIn(b"sample-secret", content)
        self.assertEqual(accounts.profile_ids(), {})
        self.assertEqual(self.request("/api/save", body={"name": "current"})[0], 200)
        self.assertEqual(accounts.read_saved("current"), self.active)
        self.assertEqual(accounts.read_active()[1], self.active)

    def test_import_previews_single_and_group_without_saving(self):
        import base64
        claims = {"email": "example@example.test", "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"}}
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        data = json.dumps({"tokens": {"account_id": "preview-account", "access_token": "preview-secret",
                                     "id_token": "header." + encoded + ".signature"}}).encode()
        accounts.save_profile("preview", data)
        other = b'{"tokens":{"account_id":"second","access_token":"second-secret"}}'
        accounts.save_profile("second", other)
        single = self.request("/api/export", body={"name": "preview"})[1]
        group = self.request("/api/export", body={})[1]
        for name in ("preview", "second"):
            self.assertEqual(self.request("/api/remove", body={"name": name})[0], 200)
        for kind, archive, count in (("single", single, 1), ("group", group, 2)):
            with self.subTest(kind=kind):
                status, result = self.request("/api/import-preview", raw=archive)
                self.assertEqual(status, 200)
                payload = json.loads(result)
                self.assertEqual(payload["kind"], kind)
                self.assertEqual(len(payload["profiles"]), count)
                self.assertEqual(payload["profiles"][0]["email"], claims["email"])
                self.assertEqual(payload["profiles"][0]["plan"], "plus")
                self.assertNotIn(b"secret", result)
                self.assertNotIn(b"id_token", result)
                self.assertEqual(accounts.profile_ids(), {})
                self.assertEqual(accounts.read_active()[1], self.active)
        accounts.save_profile("existing", data)
        status, content = self.request("/api/import-preview", raw=single)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(content)["profiles"][0]["existing"], "existing")

    def test_preview_rejects_corrupt_zip_and_hash_without_saving(self):
        self.assertEqual(self.request("/api/import-preview", raw=b"not a zip")[0], 400)
        accounts.save_profile("personal", self.active)
        archive = self.request("/api/export", body={"name": "personal"})[1]
        damaged = BytesIO()
        with ZipFile(BytesIO(archive)) as source, ZipFile(damaged, "w") as destination:
            for entry in source.infolist():
                destination.writestr(entry.filename, b"{}" if entry.filename == "auth.json" else source.read(entry))
        self.assertEqual(self.request("/api/import-preview", raw=damaged.getvalue())[0], 400)
        self.assertEqual(accounts.read_saved("personal"), self.active)

    def test_warmup_is_one_web_search_request_and_preserves_credentials(self):
        from unittest.mock import MagicMock
        accounts.save_profile("personal", self.active)
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = BytesIO(
            b'data: {"type":"response.output_item.done","item":{"type":"web_search_call","status":"completed"}}\n\n'
            b'data: {"type":"response.completed","response":{"usage":{"output_tokens":200}}}\n\n')
        with patch.object(accounts_web.urllib.request, "build_opener", return_value=opener), \
             patch.object(accounts_web, "quota_for", side_effect=[{"five_hour":{"remaining":100,"reset":123}}, {"five_hour":{"remaining":99,"reset":123}}]):
            status, content = self.request("/api/warmup", body={"name": "personal"})
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(content)["web_search"])
            self.assertTrue(json.loads(content)["quota_decreased"])
            self.assertEqual(json.loads(content)["output_tokens"], 200)
            self.assertEqual(self.request("/api/warmup", body={"name": "personal"})[0], 400)
        opener.open.assert_called_once()
        sent = opener.open.call_args.args[0]
        payload = json.loads(sent.data)
        self.assertEqual(sent.full_url, "https://chatgpt.com/backend-api/codex/responses")
        self.assertEqual(payload["tools"], [{"type":"web_search"}])
        self.assertEqual(payload["tool_choice"], {"type":"web_search"})
        self.assertFalse(payload["store"])
        self.assertEqual(payload["reasoning"], {"effort": "low"})
        self.assertEqual(accounts.read_active()[1], self.active)
        self.assertEqual(accounts.read_saved("personal"), self.active)

    def test_refresh_inactive_saves_new_snapshot_and_preserves_active(self):
        old = b'{"tokens":{"account_id":"other","access_token":"old"}}'
        new = b'{"tokens":{"account_id":"other","access_token":"new"}}'
        accounts.save_profile("other", old)
        with patch.object(accounts_web.auth_recovery, "refreshed_copy", return_value=(new, None)) as refresh, \
             patch.object(accounts_web, "quota_for", return_value={"credits": 0}):
            status, content = self.request("/api/refresh-auth", body={"name": "other"})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(content)["verified"])
        refresh.assert_called_once_with(old)
        self.assertEqual(accounts.read_saved("other"), new)
        self.assertEqual(accounts.read_active()[1], self.active)
        with accounts.account_database() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT auth FROM snapshots WHERE profile='other' ORDER BY id")], [old, new])

    def test_refresh_active_only_syncs_live_snapshot(self):
        old = b'{"tokens":{"account_id":"sample-account","access_token":"old"}}'
        accounts.save_profile("personal", old)
        with patch.object(accounts_web.auth_recovery, "refreshed_copy") as refresh, \
             patch.object(accounts_web, "quota_for", return_value={"credits": 0}):
            self.assertEqual(self.request("/api/refresh-auth", body={"name": "personal"})[0], 200)
        refresh.assert_not_called()
        self.assertEqual(accounts.read_saved("personal"), self.active)
        self.assertEqual(accounts.read_active()[1], self.active)

    def test_refresh_failure_keeps_rotated_snapshot_and_reports_failure(self):
        old = b'{"tokens":{"account_id":"other","access_token":"old"}}'
        new = b'{"tokens":{"account_id":"other","access_token":"new"}}'
        accounts.save_profile("other", old)
        with patch.object(accounts_web.auth_recovery, "refreshed_copy", return_value=(new, "Refresh failed")):
            status, content = self.request("/api/refresh-auth", body={"name": "other"})
        self.assertEqual(status, 400)
        self.assertNotIn(b'"access_token"', content)
        self.assertEqual(accounts.read_saved("other"), new)
        self.assertEqual(accounts.read_active()[1], self.active)

    def test_refresh_does_not_overwrite_a_concurrent_profile_update(self):
        old = b'{"tokens":{"account_id":"other","access_token":"old"}}'
        changed = b'{"tokens":{"account_id":"other","access_token":"changed"}}'
        accounts.save_profile("other", old)
        def concurrent(_):
            accounts.save_profile("other", changed)
            return old + b' ', None
        with patch.object(accounts_web.auth_recovery, "refreshed_copy", side_effect=concurrent):
            self.assertEqual(self.request("/api/refresh-auth", body={"name": "other"})[0], 400)
        self.assertEqual(accounts.read_saved("other"), changed)

    def test_active_unauthorized_quota_does_not_rotate_running_desktop_credentials(self):
        accounts.save_profile("personal", self.active)
        with patch.object(accounts, "account_quota", return_value={"error": "Sign in again to check quota."}), \
             patch.object(accounts_web.auth_recovery, "refreshed_copy") as refresh:
            status, content = self.request("/api/quota", body={"name": "personal"})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(content)["refresh_available"])
        refresh.assert_not_called()

    def test_quota_automatically_refreshes_inactive_account_once(self):
        old = b'{"tokens":{"account_id":"other","access_token":"old","refresh_token":"refresh"}}'
        new = b'{"tokens":{"account_id":"other","access_token":"new","refresh_token":"rotated"}}'
        accounts.save_profile("other", old)
        healthy = {"credits": 0, "five_hour": {"used_percent": 12}, "weekly": None}
        with patch.object(accounts, "account_quota", side_effect=[{"error":"Sign in again to check quota."}, healthy]), \
             patch.object(accounts_web.auth_recovery, "refreshed_copy", return_value=(new,None)) as refresh:
            result = accounts_web.quota_for("other")
        self.assertEqual(result["five_hour"]["remaining"], 88)
        refresh.assert_called_once_with(old)
        self.assertEqual(accounts.read_saved("other"), new)
        self.assertEqual(accounts.read_active()[1], self.active)

    def test_permanent_rejection_is_cached_until_credential_changes(self):
        old = b'{"tokens":{"account_id":"other","access_token":"old","refresh_token":"refresh"}}'
        accounts.save_profile("other", old)
        failure = accounts_web.auth_recovery.RecoveryError("نیاز به لاگین مجدد اکانت", login_required=True)
        with patch.object(accounts, "account_quota", return_value={"error":"Sign in again to check quota."}), \
             patch.object(accounts_web.auth_recovery, "refreshed_copy", return_value=(old,failure)) as refresh:
            for _ in range(2):
                result = accounts_web.quota_for("other")
                self.assertEqual(result["auth_status"], "login_required")
            self.assertEqual(refresh.call_count, 1)
            accounts.save_profile("other", old + b' ')
            accounts_web.quota_for("other")
            self.assertEqual(refresh.call_count, 2)
        self.assertEqual(accounts.read_active()[1], self.active)

    def test_network_refresh_failure_does_not_claim_login_and_has_cooldown(self):
        old = b'{"tokens":{"account_id":"other","access_token":"old","refresh_token":"refresh"}}'
        accounts.save_profile("other", old)
        failure = accounts_web.auth_recovery.RecoveryError("Temporary failure")
        with patch.object(accounts, "account_quota", return_value={"error":"Sign in again to check quota."}), \
             patch.object(accounts_web.auth_recovery, "refreshed_copy", return_value=(old,failure)) as refresh:
            for _ in range(2):
                result = accounts_web.quota_for("other")
                self.assertEqual(result["auth_status"], "refresh_unavailable")
            refresh.assert_called_once()
        self.assertEqual(accounts.read_saved("other"), old)

    def test_non_auth_quota_failure_never_rotates_tokens(self):
        accounts.save_profile("personal", self.active)
        with patch.object(accounts, "account_quota", return_value={"error":"Could not read account quota."}), \
             patch.object(accounts_web.auth_recovery, "refreshed_copy") as refresh:
            result = accounts_web.quota_for("personal")
        refresh.assert_not_called()
        self.assertNotIn("auth_status", result)

    def test_stale_refresh_request_does_not_reuse_an_already_rotated_token(self):
        old = b'{"tokens":{"account_id":"other","access_token":"old","refresh_token":"old-refresh"}}'
        new = b'{"tokens":{"account_id":"other","access_token":"new","refresh_token":"new-refresh"}}'
        accounts.save_profile("other", new)
        with patch.object(accounts_web.auth_recovery, "refreshed_copy") as refresh:
            accounts_web.refresh_saved_auth("other", expected=old)
        refresh.assert_not_called()
        self.assertEqual(accounts.read_saved("other"), new)

    def test_successful_refresh_with_remaining_401_does_not_claim_login_required(self):
        old = b'{"tokens":{"account_id":"other","access_token":"old","refresh_token":"old-refresh"}}'
        new = b'{"tokens":{"account_id":"other","access_token":"new","refresh_token":"new-refresh"}}'
        accounts.save_profile("other", old)
        with patch.object(accounts, "account_quota", return_value={"error":"Sign in again to check quota."}), \
             patch.object(accounts_web.auth_recovery, "refreshed_copy", return_value=(new,None)) as refresh:
            result = accounts_web.quota_for("other")
        refresh.assert_called_once()
        self.assertEqual(result["auth_status"], "refresh_unavailable")
        self.assertEqual(accounts.read_saved("other"), new)

    def test_warmup_failure_does_not_retry_or_expose_upstream_content(self):
        from unittest.mock import MagicMock
        import urllib.error
        accounts.save_profile("personal", self.active)
        for status in (401, 429, 500):
            with self.subTest(status=status):
                opener = MagicMock()
                opener.open.side_effect = urllib.error.HTTPError("https://chatgpt.com", status,
                    "sample-secret", {}, BytesIO(b"sample-secret"))
                with patch.object(accounts_web.urllib.request, "build_opener", return_value=opener):
                    with self.assertRaises(accounts_web.DashboardError) as error:
                        accounts_web.warmup_request(json.loads(self.active)["tokens"])
                self.assertNotIn("sample-secret", str(error.exception))
                opener.open.assert_called_once()
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = BytesIO(b'data: {"type":"response.failed"}\n')
        with patch.object(accounts_web.urllib.request, "build_opener", return_value=opener):
            with self.assertRaises(accounts_web.DashboardError):
                accounts_web.warmup_request(json.loads(self.active)["tokens"])

    def test_warmup_does_not_repeat_when_percent_is_unchanged(self):
        accounts.save_profile("personal", self.active)
        quota = {"five_hour": {"remaining": 100, "reset": 123}}
        with patch.object(accounts_web, "quota_for", return_value=quota), \
             patch.object(accounts_web, "warmup_request", return_value={"web_search": True, "output_tokens": 200}) as inference:
            result = accounts_web.warmup_for("personal")
        inference.assert_called_once()
        self.assertEqual(result["requests"], 1)
        self.assertFalse(result["quota_decreased"])

    def test_warmup_skips_unmeasurable_quota_and_does_not_claim_search(self):
        accounts.save_profile("personal", self.active)
        with patch.object(accounts_web, "quota_for", return_value={"error": "Unavailable"}), \
             patch.object(accounts_web, "warmup_request") as inference:
            with self.assertRaises(accounts_web.DashboardError):
                accounts_web.warmup_for("personal")
        inference.assert_not_called()
        from unittest.mock import MagicMock
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = BytesIO(b'data: {"type":"response.completed"}\n')
        with patch.object(accounts_web.urllib.request, "build_opener", return_value=opener):
            result = accounts_web.warmup_request(json.loads(self.active)["tokens"])
        self.assertFalse(result["web_search"])

    def test_reset_options_only_disclose_available_reset_details(self):
        accounts.save_profile("personal", self.active)
        upstream = {"available_count": 1, "credits": [
            {"id": "credit-1", "status": "available", "title": "Full reset",
             "expires_at": "2026-12-15T00:00:00Z", "profile_user_id": "private-referrer"},
            {"id": "credit-2", "status": "redeemed"},
        ]}
        with patch.object(accounts, "fetch_usage", return_value=upstream) as fetch:
            status, body = self.request("/api/reset-options", body={"name": "personal"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["credits"], [
            {"id": "credit-1", "title": "Full reset", "expires_at": "2026-12-15T00:00:00Z"},
        ])
        fetch.assert_called_once_with("rate-limit-reset-credits", json.loads(self.active)["tokens"])

    def test_reset_requires_valid_request_and_posts_once_with_same_id(self):
        accounts.save_profile("personal", self.active)
        self.assertEqual(self.request("/api/reset", body={"name": "personal"})[0], 400)
        request_id = "f155950f-0659-4350-9560-2134a127be85"
        from unittest.mock import MagicMock
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = BytesIO(b'{"code":"reset"}')
        with patch.object(accounts.urllib.request, "build_opener", return_value=opener):
            status, result = self.request("/api/reset", body={"name": "personal", "request_id": request_id, "credit": "chosen-credit"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(result)["code"], "reset")
        sent = opener.open.call_args.args[0]
        self.assertEqual(sent.get_method(), "POST")
        self.assertEqual(json.loads(sent.data), {"redeem_request_id": request_id, "credit_id": "chosen-credit"})
        self.assertTrue(sent.full_url.endswith("/rate-limit-reset-credits/consume"))
        opener.open.assert_called_once()

    def test_switch_uses_existing_backup_and_active_account_logic(self):
        other = b'{"tokens":{"account_id":"other-account","access_token":"other-secret"}}'
        accounts.save_profile("work", other)
        targets = {"Codex": ["codex-desktop"], "Visual Studio Code": ["code"]}

        def reopen(commands):
            self.assertEqual(accounts.read_active()[1], other)
            self.assertEqual(commands, targets)
            return ("Codex",), ("Visual Studio Code",)

        with (patch.object(accounts, "close_clients", return_value=targets) as close,
              patch.object(accounts, "assert_clients_closed"),
              patch.object(accounts, "switch_restart_targets", return_value=targets),
              patch.object(accounts, "reopen_clients", side_effect=reopen) as launch):
            status, body = self.request("/api/switch", body={"name": "work"})
        self.assertEqual(status, 200)
        self.assertIn("دستی باز کن: Visual Studio Code", json.loads(body)["message"])
        close.assert_called_once_with(restart=True)
        launch.assert_called_once_with(targets)
        self.assertEqual(accounts.read_active()[1], other)
        backups = list((accounts.store_path() / "backups").iterdir())
        self.assertEqual([accounts.read_package(path) for path in backups], [self.active])

    def test_failed_switch_does_not_launch_clients_with_the_old_account(self):
        accounts.save_profile("work", self.active)
        with (patch.object(accounts, "close_clients", return_value={"Codex": ["codex-desktop"]}),
              patch.object(accounts, "update_local_auth", side_effect=ValueError("switch failed")),
              patch.object(accounts, "reopen_clients") as launch):
            self.assertEqual(self.request("/api/switch", body={"name": "work"})[0], 400)
        launch.assert_not_called()
        self.assertEqual(accounts.read_active()[1], self.active)

    def test_switch_with_auto_reopen_off_closes_but_never_launches(self):
        other = b'{"tokens":{"account_id":"other","access_token":"other-secret"}}'
        accounts.save_profile("work", other)
        with patch.object(accounts, "close_clients", return_value={}) as close, \
             patch.object(accounts, "assert_clients_closed"), \
             patch.object(accounts, "reopen_clients") as launch:
            status, _ = self.request("/api/switch", body={"name":"work", "auto_reopen":False})
        self.assertEqual(status, 200)
        close.assert_called_once_with()
        launch.assert_not_called()
        self.assertEqual(accounts.read_active()[1], other)

    def test_switch_rejects_non_boolean_auto_reopen(self):
        accounts.save_profile("work", self.active)
        with patch.object(accounts, "change_account") as change:
            self.assertEqual(self.request("/api/switch", body={"name":"work","auto_reopen":"false"})[0], 400)
        change.assert_not_called()

    def test_mac_reopens_only_clients_that_were_running(self):
        other = self.active.replace(b"sample-account", b"another-account")
        accounts.save_profile("personal", self.active)
        accounts.save_profile("work", other)
        fallback = ["/usr/bin/open", "-b", "com.openai.codex", "codex://launch"]
        running = ["/usr/bin/open", "-a", "/Applications/ChatGPT.app", "codex://launch"]
        editor = ["/usr/bin/open", "-a", "/Applications/Visual Studio Code.app"]
        expected = iter([
            (other, [("Visual Studio Code", editor), ("Codex", running)]),
            (self.active, [("Visual Studio Code", editor)]),
        ])

        def reopen(targets):
            credential, commands = next(expected)
            self.assertEqual(accounts.read_active()[1], credential)
            self.assertEqual(list(targets.items()), commands)
            return tuple(targets), ()

        with (patch.object(accounts.sys, "platform", "darwin"),
              patch.object(accounts, "close_clients", side_effect=[
                  {"Codex": running, "Visual Studio Code": editor}, {"Visual Studio Code": editor}, {},
              ]),
              patch.object(accounts, "assert_clients_closed"),
              patch.object(accounts, "reopen_clients", side_effect=reopen) as launch):
            for name in ("work", "personal", "work"):
                self.assertEqual(self.request("/api/switch", body={"name": name})[0], 200)
        self.assertEqual(launch.call_count, 2)
        self.assertEqual(accounts.read_active()[1], other)

    def test_web_deactivation_keeps_latest_credentials_for_offline_reactivation(self):
        accounts.save_profile("personal", self.active)
        auth_file = accounts.codex_home() / "auth.json"
        latest = self.active.replace(b"sample-secret", b"refreshed-secret")
        with (patch.object(accounts, "close_clients", side_effect=lambda: auth_file.write_bytes(latest)) as close,
              patch.object(accounts, "assert_clients_closed"),
              patch.object(accounts.urllib.request, "build_opener", side_effect=AssertionError("network access"))):
            self.assertEqual(self.request("/api/sign-out", body={})[0], 200)
            self.assertFalse(auth_file.exists())
            self.assertEqual(accounts.read_saved("personal"), latest)
            status, body = self.request("/api/dashboard")
            self.assertEqual(status, 200)
            self.assertIsNone(json.loads(body)["active"])
            self.assertFalse(json.loads(body)["profiles"][0]["active"])
            close.side_effect = None
            close.return_value = {}
            with patch.object(accounts, "reopen_clients", return_value=((), ())):
                self.assertEqual(self.request("/api/switch", body={"name": "personal"})[0], 200)
            self.assertEqual(auth_file.read_bytes(), latest)

    def test_terminal_o_saves_unsaved_account_before_deactivating_it(self):
        with (patch.object(accounts, "can_redraw", return_value=False),
              patch.object(accounts, "draw_screen"),
              patch.object(accounts, "close_clients", return_value={}),
              patch.object(accounts, "assert_clients_closed"),
              patch.object(accounts, "reopen_clients", return_value=((), ())),
              patch("builtins.input", side_effect=["o", "y", "s", "y", "q"])):
            accounts.terminal_menu()
        self.assertEqual(accounts.read_saved("account"), self.active)
        self.assertEqual(accounts.read_active()[1], self.active)

    def test_web_deactivation_does_not_clear_auth_when_snapshot_fails(self):
        with (patch.object(accounts, "close_clients"),
              patch.object(accounts, "assert_clients_closed"),
              patch.object(accounts, "save_profile_record", side_effect=OSError("cannot write snapshot"))):
            self.assertEqual(self.request("/api/sign-out", body={})[0], 400)
        self.assertEqual(accounts.read_active()[1], self.active)


class TerminalLaunchTests(unittest.TestCase):
    def setUp(self):
        # Never let a platform-simulation test close or launch real desktop apps.
        self.enterContext(patch.object(accounts.subprocess, "run", side_effect=AssertionError("Unmocked subprocess.run in test")))
        self.enterContext(patch.object(accounts.subprocess, "Popen", side_effect=AssertionError("Unmocked subprocess.Popen in test")))

    def test_windows_packaged_chatgpt_uses_registered_app_activation(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        chatgpt = root / "WindowsApps" / "OpenAI.Codex_version" / "ChatGPT.exe"
        editor = root / "Code.exe"
        chatgpt.parent.mkdir(parents=True)
        chatgpt.write_bytes(b"")
        editor.write_bytes(b"")
        data = json.dumps([{"Path": str(chatgpt), "AppId": "OpenAI.Codex_family!App"},
                           {"Path": str(editor), "AppId": None}])
        with patch.object(accounts.subprocess, "check_output", return_value=data):
            targets = accounts.windows_restart_targets("pwsh", [(1,"ChatGPT","ChatGPT.exe"),(2,"Code","Code.exe")])
        self.assertEqual(targets["ChatGPT"][1], "shell:AppsFolder\\OpenAI.Codex_family!App")
        self.assertEqual(Path(targets["ChatGPT"][0]).name, "explorer.exe")
        self.assertEqual(targets["Code"], [str(editor)])
        self.assertNotIn("Codex", targets)

    def test_windows_reopen_starts_chatgpt_before_editor_without_waiting(self):
        with patch.object(accounts.sys, "platform", "win32"), \
             patch.object(accounts.subprocess, "Popen") as launch:
            reopened, failed = accounts.reopen_clients({"Code":["Code.exe"], "ChatGPT":["explorer.exe","shell:AppsFolder\\OpenAI.App!App"]})
        self.assertEqual(reopened, ("ChatGPT", "Code"))
        self.assertEqual(failed, ())
        self.assertEqual(launch.call_args_list[0].args[0][0], "explorer.exe")
        self.assertEqual(launch.call_count, 2)

    def test_windows_never_adds_an_app_absent_from_running_snapshot(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        chatgpt = root / "ChatGPT.exe"
        chatgpt.write_bytes(b"")
        with patch.object(accounts.subprocess, "check_output", return_value=json.dumps({"Path":str(chatgpt),"AppId":None})):
            self.assertEqual(accounts.windows_restart_targets("pwsh", [(1,"Code","Code.exe")]), {})
        with patch.object(accounts.subprocess, "check_output") as query:
            self.assertEqual(accounts.windows_restart_targets("pwsh", []), {})
        query.assert_not_called()

    def test_windows_does_not_directly_execute_unresolved_windowsapps_binary(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        executable = root / "WindowsApps" / "ChatGPT.exe"
        executable.parent.mkdir()
        executable.write_bytes(b"")
        with patch.object(accounts.subprocess, "check_output", return_value=json.dumps({"Path":str(executable),"AppId":None})):
            self.assertEqual(accounts.windows_restart_targets("pwsh", [(1,"ChatGPT","ChatGPT.exe")]), {})

    def test_mac_closed_codex_is_not_inserted_into_restart_targets(self):
        with patch.object(accounts.sys, "platform", "darwin"):
            self.assertEqual(accounts.switch_restart_targets({}), {})
            self.assertEqual(accounts.switch_restart_targets({"Code":["open","Code"]}), {"Code":["open","Code"]})

    def test_mac_waits_for_vscode_and_its_helpers_before_signalling_other_clients(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bundle = root / "Visual Studio Code.app"
        editor = (101, bundle.stem, str(bundle / "Contents/MacOS/Electron"))
        renderer = (102, bundle.stem, str(bundle / "Contents/Frameworks/Code Helper.app/Contents/MacOS/Code Helper"))
        codex = (103, "codex", "/usr/local/bin/codex")
        bundle.mkdir()
        with (patch.object(accounts.sys, "platform", "darwin"),
              patch.object(accounts, "matching_processes", side_effect=[
                  [editor, renderer, codex], [renderer, codex], [codex], [], [],
              ]),
              patch.object(accounts.subprocess, "check_output", return_value="101 102 103"),
              patch.object(accounts.subprocess, "run") as quit_app,
              patch.object(accounts.time, "sleep"),
              patch.object(accounts.os, "kill") as signal_process):
            targets = accounts.close_clients(restart=True)
        self.assertEqual(quit_app.call_args.args[0][-1], "101")
        signal_process.assert_called_once_with(103, accounts.signal.SIGTERM)
        self.assertEqual(targets, {bundle.stem: ["/usr/bin/open", "-a", str(bundle)]})

    def test_mac_aborts_instead_of_killing_vscode_when_quit_is_cancelled(self):
        editor = (101, "Visual Studio Code", "/missing/Visual Studio Code.app/Contents/MacOS/Electron")
        with (patch.object(accounts.sys, "platform", "darwin"),
              patch.object(accounts, "matching_processes", return_value=[editor]),
              patch.object(accounts.subprocess, "check_output", return_value="101"),
              patch.object(accounts.subprocess, "run"),
              patch.object(accounts.time, "monotonic", side_effect=[0, 16]),
              patch.object(accounts.os, "kill") as signal_process):
            with self.assertRaisesRegex(ValueError, "VS Code did not quit normally"):
                accounts.close_clients()
        signal_process.assert_not_called()

    def test_mac_restart_opens_codex_window_from_the_shared_chatgpt_bundle(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bundle = root / "ChatGPT.app"
        executable = bundle / "Contents" / "MacOS" / "ChatGPT"
        executable.parent.mkdir(parents=True)
        (bundle / "Contents" / "Info.plist").write_bytes(
            plistlib.dumps({"CFBundleIdentifier": "com.openai.codex"})
        )
        code = root / "Visual Studio Code.app"
        code_executable = code / "Contents" / "MacOS" / "Electron"
        code_executable.parent.mkdir(parents=True)
        helper = bundle / "Contents" / "Frameworks" / "Codex Helper.app" / "Contents" / "MacOS" / "Codex Helper"
        helper.parent.mkdir(parents=True)
        running = [(1, "ChatGPT", str(executable)), (2, "ChatGPT", str(helper)),
                   (3, "Visual Studio Code", str(code_executable))]
        with patch.object(accounts.sys, "platform", "darwin"):
            self.assertEqual(accounts.desktop_restart_targets(running), {
                "Codex": ["/usr/bin/open", "-a", str(bundle), "codex://launch"],
                "Visual Studio Code": ["/usr/bin/open", "-a", str(code)],
            })

    def test_mac_launches_command_file_in_terminal(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (patch.object(accounts_web.sys, "platform", "darwin"),
              patch.object(accounts_web.tempfile, "mkdtemp", return_value=str(directory)),
              patch.dict(os.environ, {"CODEX_HOME": "/tmp/Codex user data"}),
              patch.object(accounts_web.subprocess, "run") as run):
            accounts_web.open_terminal()
        launcher = directory / "Codex Accounts.command"
        run.assert_called_once_with(["/usr/bin/open", "-a", "Terminal", str(launcher)], check=True, timeout=5)
        contents = launcher.read_text(encoding="utf-8")
        self.assertIn("export CODEX_HOME='/tmp/Codex user data'", contents)
        self.assertIn("exec " + shlex.join([sys.executable, str(Path(accounts.__file__).resolve())]), contents)

    def test_windows_opens_cmd_with_new_console(self):
        with (patch.object(accounts_web.sys, "platform", "win32"),
              patch.dict(os.environ, {"SystemRoot": "C:/Windows"}),
              patch.object(accounts_web.subprocess, "CREATE_NEW_CONSOLE", 16, create=True),
              patch.object(accounts_web.subprocess, "Popen") as start):
            accounts_web.open_terminal()
        args, kwargs = start.call_args
        self.assertIn('/k ""%CODEX_TERMINAL_PYTHON%" "%CODEX_TERMINAL_SCRIPT%""', args[0])
        self.assertEqual(Path(kwargs["executable"]).name, "cmd.exe")
        self.assertEqual(kwargs["creationflags"], 16)
        self.assertEqual(kwargs["env"]["CODEX_TERMINAL_SCRIPT"], str(Path(accounts.__file__).resolve()))

    def test_linux_runs_available_terminal_with_separate_arguments(self):
        terminal = "/usr/bin/gnome-terminal"
        with (patch.object(accounts_web.sys, "platform", "linux"),
              patch.object(accounts_web.shutil, "which", side_effect=lambda name: terminal if name == "gnome-terminal" else None),
              patch.object(accounts_web.subprocess, "Popen") as start):
            accounts_web.open_terminal()
        script = Path(accounts.__file__).resolve()
        start.assert_called_once_with([terminal, "--", sys.executable, str(script)],
                                      cwd=script.parent, start_new_session=True)
