import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import zipfile
from concurrent.futures import ThreadPoolExecutor

from codeagent_gateway.cli import initialize
from codeagent_gateway.errors import GatewayError
from codeagent_gateway.w3 import W3Session, load_session, save_session


class FakeTransport:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def json(self, url, body=None, headers=None, timeout=None):
        self.calls.append((url, body, headers))
        return next(self.replies)


class W3Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'session.json'
        self.cfg = dict(api_base='https://api.example', auth_base='https://auth.example',
                        inference_base='https://model.example', region='yellow',
                        client_id='client', scope='scope', scope_resource='resource')

    def test_session_roundtrip(self):
        value = {'access_token': 'test-secret', 'account': 'test'}
        save_session(self.path, value)
        self.assertEqual(load_session(self.path), value)
        self.assertNotIn('test-secret', self.path.read_text())
        if os.name != 'nt':
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])

    def test_login_query_verify_and_save(self):
        transport = FakeTransport([{'data': {'access_token': 'test', 'expires_in': 3600}},
                                   {'data': {'userAccount': 'USER', 'departmentPath': 'dept'}}])
        session = W3Session(self.cfg, self.path, transport)
        with patch('codeagent_gateway.w3.webbrowser.open', return_value=True) as browser:
            session.login('user', announce=lambda _: None)
        query = parse_qs(urlsplit(browser.call_args.args[0]).query)
        callback = query['redirect_uri'][0]
        self.assertIn('client_code', parse_qs(urlsplit(callback).query))
        self.assertEqual(transport.calls[0][1]['redirectUri'], callback)
        self.assertTrue(transport.calls[1][0].endswith('/auth/internal/getUserDetail'))
        self.assertEqual(load_session(self.path)['department'], 'dept')
        self.assertEqual(session.headers()['x-auth-token'], 'test')

    def test_wrong_account_not_saved(self):
        transport = FakeTransport([{'data': {'access_token': 'test'}}, {'data': {'account': 'other'}}])
        with patch('codeagent_gateway.w3.webbrowser.open', return_value=True):
            with self.assertRaises(GatewayError):
                W3Session(self.cfg, self.path, transport).login('user', announce=lambda _: None)
        self.assertFalse(self.path.exists())

    def test_parallel_refresh_once_and_keep_refresh_token(self):
        save_session(self.path, dict(account='user', access_token='old', refresh_token='refresh',
                                     expires=0, department='dept'))
        transport = FakeTransport([{'data': {'access_token': 'new', 'expires_in': 3600}}])
        session = W3Session(self.cfg, self.path, transport)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: session.access(), range(8)))
        self.assertEqual(len(transport.calls), 1)
        self.assertTrue(all(r['access_token'] == 'new' for r in results))
        self.assertEqual(load_session(self.path)['refresh_token'], 'refresh')

    def test_catalog_uses_real_ids(self):
        save_session(self.path, dict(account='user', access_token='token', expires=time.time() + 3600))
        transport = FakeTransport([{'data': [{'modelId': 'actual-id', 'name': 'Display name'}]}])
        self.assertEqual(W3Session(self.cfg, self.path, transport).models(), {'data': [{'id': 'actual-id'}]})

    def test_init_reads_zip_without_executing_code(self):
        config = dict(authBaseUrl='https://auth.example', apiBase='https://api.example',
                      inferenceHosts={'yellow': 'https://model.example'}, oauthClientId='client',
                      oauthScope='scope', oauthScopeResource='resource')
        archive = self.path.parent / 'provider.zip'
        with zipfile.ZipFile(archive, 'w') as file:
            file.writestr('provider/config.json', json.dumps(config))
            file.writestr('provider/scripts/provider.py', 'raise RuntimeError("must not run")')
        path = self.path.parent / 'gateway.json'
        result = initialize(path, archive, 'yellow')
        self.assertEqual(result['w3']['inference_base'], 'https://model.example')
        self.assertEqual(result['models'], {})
        with self.assertRaises(FileExistsError):
            initialize(path)
        self.assertEqual(json.loads(path.read_text()), result)

    def test_expiry_milliseconds(self):
        session = W3Session(self.cfg, self.path, FakeTransport([]))
        self.assertEqual(session.token({'access_token': 't', 'expires': 1900000000000}, 'user')['expires'], 1900000000)


if __name__ == '__main__':
    unittest.main()
