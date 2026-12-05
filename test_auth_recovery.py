from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

import auth_recovery as recovery


class RecoveryTests(unittest.TestCase):
    def test_official_refresh_uses_isolated_home_and_no_model_or_login(self):
        old = b'{"tokens":{"account_id":"test","access_token":"old"}}'
        new = b'{"tokens":{"account_id":"test","access_token":"new"}}'
        proc = MagicMock()
        proc.stdout = StringIO('{"id":1,"result":{}}\n{"id":2,"result":{"account":{"type":"chatgpt"}}}\n')
        def start(command, **kwargs):
            home = Path(kwargs["env"]["CODEX_HOME"])
            self.assertEqual((home / "auth.json").read_bytes(), old)
            self.assertEqual(command[1:], ["app-server", "--listen", "stdio://"])
            self.assertNotIn("CODEX_AUTH_FILE", kwargs["env"])
            self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
            (home / "auth.json").write_bytes(new)
            return proc
        with patch.object(recovery, "codex_executable", return_value="codex"), \
             patch.object(recovery.subprocess, "Popen", side_effect=start), \
             patch.dict(recovery.os.environ, {"CODEX_AUTH_FILE": "do-not-use", "OPENAI_API_KEY": "secret"}):
            data, error = recovery.refreshed_copy(old)
        self.assertEqual(data, new)
        self.assertIsNone(error)
        messages = [json.loads(call.args[0]) for call in proc.stdin.write.call_args_list]
        self.assertEqual([message["method"] for message in messages], ["initialize", "initialized", "account/read"])
        self.assertEqual(messages[-1]["params"], {"refreshToken": True})
        proc.terminate.assert_called_once()

    def test_null_account_and_rpc_errors_never_expose_raw_messages(self):
        data = b'{"tokens":{"account_id":"test","access_token":"secret"}}'
        for reply in ({"result": {"account": None}}, {"error": {"message": "refresh_token_reused secret"}}):
            proc = MagicMock()
            proc.stdout = StringIO(json.dumps({"id":1,"result":{}}) + '\n' + json.dumps({"id":2, **reply}) + '\n')
            with patch.object(recovery, "codex_executable", return_value="codex"), \
                 patch.object(recovery.subprocess, "Popen", return_value=proc):
                updated, error = recovery.refreshed_copy(data)
            self.assertEqual(updated, data)
            self.assertTrue(error)
            self.assertNotIn("secret", error)
