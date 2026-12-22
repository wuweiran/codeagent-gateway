"""Exercise Rust authentication refresh and catalog defaults against local TLS."""
import json
import os
import unittest
import urllib.request
import test_chat as fixtures


@unittest.skipUnless(os.environ.get('CODEAGENT_GATEWAY_BIN'), 'Requires Rust executable')
class RustBackendTests(unittest.TestCase):
    start_expired = True
    catalog_rows = [{'id': 'real', 'context': 100000, 'input': 90000, 'output': 10000,
                     'modalities': {'input': ['text', 'image'], 'output': ['text']},
                     'customConfig': {'enable_thinking': True}}]
    setUpClass = classmethod(fixtures.ChatHTTPTests.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.ChatHTTPTests.tearDownClass.__func__)
    setUp = fixtures.ChatHTTPTests.setUp
    call = fixtures.ChatHTTPTests.call

    def test_refresh_catalog_and_request_defaults(self):
        from codeagent_gateway.w3 import load_session
        self.assertEqual(len(self.refreshes), 1)
        session = load_session(self.root / 'session.json')
        self.assertEqual(session['access_token'], 'refreshed')
        self.assertEqual(session['refresh_token'], 'refresh-fixture')
        for _ in range(2):
            status, _ = self.call(enable_thinking=False)
            self.assertEqual(status, 200)
            self.assertIs(self.up.body['enable_thinking'], True)
            self.assertNotIn('max_tokens', self.up.body)
        request = urllib.request.Request(self.base + '/v1/responses',
            data=json.dumps({'model': 'real', 'input': 'hello'}).encode(),
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer local'})
        self.up.payload['choices'][0]['finish_reason'] = 'stop'
        with self.client.open(request) as response:
            response.read()
        self.assertEqual(self.up.body['max_tokens'], 10000)
        self.assertIs(self.up.body['enable_thinking'], True)
        self.assertEqual(len(self.refreshes), 1)
        with self.client.open(self.base + '/codex/models') as response:
            catalog = json.load(response)
        model = catalog['models'][0]
        self.assertEqual(model['context_window'], 100000)
        self.assertEqual(model['input_modalities'], ['text', 'image'])
