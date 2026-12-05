from io import BytesIO
import base64
import json
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import auth_recovery as recovery

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.obj = {'auth_mode':'chatgpt','custom_setting':'keep','tokens':{
            'account_id':'test','access_token':'old-access','refresh_token':'old-refresh',
            'id_token':'old-id','login_owner_id':'keep-owner'}}
        self.old = json.dumps(self.obj).encode()

    def exchange(self, payload):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = BytesIO(json.dumps(payload).encode())
        with patch.object(recovery.urllib.request, 'build_opener', return_value=opener):
            result = recovery.refreshed_copy(self.old)
        return result, opener

    def test_direct_refresh_preserves_metadata_and_rotates_tokens(self):
        (data, error), opener = self.exchange({'access_token':'new-access','refresh_token':'new-refresh','id_token':'new-id'})
        self.assertIsNone(error)
        obj = json.loads(data)
        self.assertEqual(obj['custom_setting'], 'keep')
        self.assertEqual(obj['tokens']['login_owner_id'], 'keep-owner')
        self.assertEqual(obj['tokens']['account_id'], 'test')
        self.assertEqual(obj['tokens']['refresh_token'], 'new-refresh')
        self.assertIn('last_refresh', obj)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, recovery.TOKEN_URL)
        self.assertEqual(request.method, 'POST')
        self.assertEqual(json.loads(request.data), {'client_id':recovery.CLIENT_ID,
            'grant_type':'refresh_token','refresh_token':'old-refresh','refresh_reason':'forced'})
        opener.open.assert_called_once()

    def test_omitted_rotated_fields_keep_existing_tokens(self):
        (data, error), _ = self.exchange({'access_token':'new-access'})
        self.assertIsNone(error)
        self.assertEqual(json.loads(data)['tokens']['refresh_token'], 'old-refresh')
        self.assertEqual(json.loads(data)['tokens']['id_token'], 'old-id')

    def test_explicit_permanent_codes_require_login_without_leaking_server_body(self):
        for code in recovery.PERMANENT_CODES:
            for status in (400, 401):
                with self.subTest(code=code, status=status):
                    opener = MagicMock()
                    opener.open.side_effect = urllib.error.HTTPError(recovery.TOKEN_URL,status,'secret',{},
                        BytesIO(json.dumps({'error':{'code':code,'message':'old-refresh secret'}}).encode()))
                    with patch.object(recovery.urllib.request,'build_opener',return_value=opener):
                        data,error = recovery.refreshed_copy(self.old)
                    self.assertEqual(data, self.old)
                    self.assertTrue(error.login_required)
                    self.assertIn(recovery.LOGIN_REQUIRED, str(error))
                    self.assertNotIn('secret', str(error))
                    self.assertNotIn('old-refresh', str(error))
                    opener.open.assert_called_once()

    def test_generic_http_errors_are_not_proof_of_login_requirement(self):
        for status,code in ((401,'invalid_client'),(401,None),(429,'rate_limit'),(500,'invalid_grant'),(403,None)):
            with self.subTest(status=status):
                opener = MagicMock()
                opener.open.side_effect = urllib.error.HTTPError(recovery.TOKEN_URL,status,'secret',{},
                    BytesIO(json.dumps({'error':code}).encode()))
                with patch.object(recovery.urllib.request,'build_opener',return_value=opener):
                    data,error = recovery.refreshed_copy(self.old)
                self.assertEqual(data,self.old)
                self.assertFalse(error.login_required)
                self.assertNotIn('secret',str(error))

    def test_network_and_invalid_payload_preserve_original_and_are_not_permanent(self):
        opener = MagicMock()
        opener.open.side_effect = OSError('secret network detail')
        with patch.object(recovery.urllib.request,'build_opener',return_value=opener):
            data,error = recovery.refreshed_copy(self.old)
        self.assertEqual(data,self.old)
        self.assertFalse(error.login_required)
        self.assertNotIn('secret',str(error))
        (data,error),_ = self.exchange({'refresh_token':'changed-but-no-access'})
        self.assertEqual(data,self.old)
        self.assertFalse(error.login_required)

    def test_mismatched_identity_is_rejected(self):
        claims = {'https://api.openai.com/auth':{'chatgpt_account_id':'different'}}
        token = 'x.'+base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')+'.x'
        (data,error),_ = self.exchange({'access_token':token})
        self.assertEqual(data,self.old)
        self.assertFalse(error.login_required)

    def test_foreign_issuer_never_receives_credentials(self):
        self.obj['tokens']['oauth_provenance']={'issuer':'https://evil.invalid','client_id':'custom'}
        with patch.object(recovery.urllib.request,'build_opener') as opener:
            data,error = recovery.refreshed_copy(json.dumps(self.obj).encode())
        opener.assert_not_called()
        self.assertFalse(error.login_required)

    def test_missing_refresh_grant_requires_new_credential_without_network(self):
        del self.obj['tokens']['refresh_token']
        with patch.object(recovery.urllib.request,'build_opener') as opener:
            data,error = recovery.refreshed_copy(json.dumps(self.obj).encode())
        opener.assert_not_called()
        self.assertTrue(error.login_required)
