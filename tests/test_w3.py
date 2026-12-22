import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "reference"))
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch, MagicMock
from urllib.parse import parse_qs, urlsplit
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
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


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
        self.assertEqual(transport.calls[0][1]['redirectUrl'], callback)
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

    def test_init_without_zip_and_no_overwrite(self):
        from codeagent_gateway.defaults import w3_config
        path = self.path.parent / 'gateway.json'
        result = initialize(path, 'yellow')
        resolved = w3_config(result)
        self.assertTrue(resolved['inference_base'].startswith('https://'))
        self.assertEqual(resolved['region'], 'yellow')
        self.assertNotIn('backend', result)
        self.assertNotIn('models', result)
        with self.assertRaises(FileExistsError):
            initialize(path, 'green')
        self.assertEqual(json.loads(path.read_text()), result)
        with self.assertRaises(GatewayError):
            initialize(self.path.parent / 'invalid.json', 'blue')

    def auto_session(self, replies):
        from codeagent_gateway.defaults import w3_config
        transport = FakeTransport(replies)
        session = W3Session(w3_config({}), self.path, transport)
        session.session = dict(account='user', access_token='token', expires=time.time() + 3600)
        return session, transport

    def test_default_init_is_auto(self):
        self.assertEqual(initialize(self.path.parent / 'gateway.json')['region'], 'auto')

    def test_auto_fallback_and_cache(self):
        from codeagent_gateway.defaults import INFERENCE_HOSTS
        session, transport = self.auto_session([])
        with patch('codeagent_gateway.w3.socket.create_connection', side_effect=[TimeoutError(), MagicMock()]) as connect:
            with ThreadPoolExecutor(max_workers=4) as pool:
                hosts = list(pool.map(lambda _: session.inference_base(), range(8)))
            self.assertEqual(connect.call_count, 2)
        self.assertEqual(hosts, [INFERENCE_HOSTS['green']] * 8)
        self.assertEqual(transport.calls, [])
        self.assertEqual(session.headers()['area'], 'green')

    def test_auto_network_timeout_tries_next_service(self):
        session, transport = self.auto_session([])
        with patch('codeagent_gateway.w3.socket.create_connection', side_effect=[TimeoutError(), MagicMock()]) as connect:
            self.assertTrue(session.inference_base())
            self.assertEqual(connect.call_args.kwargs['timeout'], 2)
        self.assertEqual(session.selected_region, 'green')
        self.assertEqual(transport.calls, [])

    def test_auto_all_fail_does_not_cache_or_guess(self):
        session, transport = self.auto_session([])
        with patch('codeagent_gateway.w3.socket.create_connection', side_effect=[TimeoutError(), OSError(), MagicMock()]):
            with self.assertRaises(GatewayError) as error:
                session.inference_base()
            self.assertEqual(error.exception.code, 'region_detection_failed')
            self.assertIsNone(session.selected_region)
            self.assertTrue(session.inference_base())
        self.assertEqual(transport.calls, [])

    def test_model_directory_uses_selected_region(self):
        session, transport = self.auto_session([{'data': [{'modelId': 'actual'}]}])
        with patch('codeagent_gateway.w3.socket.create_connection', return_value=MagicMock()):
            self.assertEqual(session.models(), {'data': [{'id': 'actual'}]})
        self.assertEqual(len(transport.calls), 1)
        self.assertTrue(transport.calls[0][0].startswith(session.config['api_base']))
        self.assertEqual(transport.calls[0][2]['area'], 'yellow')

    def test_manual_region_skips_probe(self):
        session = W3Session(self.cfg, self.path, FakeTransport([]))
        self.assertEqual(session.inference_base(), self.cfg['inference_base'])

    def test_token_http_400_reports_stage_without_retry(self):
        transport = FakeTransport([GatewayError('SECRET', 400, 'upstream_error')])
        with patch('codeagent_gateway.w3.webbrowser.open', return_value=True):
            with self.assertRaises(GatewayError) as caught:
                W3Session(self.cfg, self.path, transport).login('user', announce=lambda _: None)
        self.assertEqual(caught.exception.code, 'w3_token_error')
        self.assertIn('/oauth/getToken', str(caught.exception))
        self.assertNotIn('SECRET', str(caught.exception))
        self.assertEqual(len(transport.calls), 1)
        self.assertFalse(self.path.exists())

    def test_verification_http_400_reports_token_already_received(self):
        transport = FakeTransport([{'data': {'access_token': 'test'}}, GatewayError('SECRET', 400)])
        with patch('codeagent_gateway.w3.webbrowser.open', return_value=True):
            with self.assertRaises(GatewayError) as caught:
                W3Session(self.cfg, self.path, transport).login('user', announce=lambda _: None)
        self.assertEqual(caught.exception.code, 'w3_verify_error')
        self.assertIn('/auth/internal/getUserDetail', str(caught.exception))
        self.assertNotIn('SECRET', str(caught.exception))
        self.assertFalse(self.path.exists())

    def test_expiry_milliseconds(self):
        session = W3Session(self.cfg, self.path, FakeTransport([]))
        self.assertEqual(session.token({'access_token': 't', 'expires': 1900000000000}, 'user')['expires'], 1900000000)


if __name__ == '__main__':
    unittest.main()
