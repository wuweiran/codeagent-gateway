"""Exercise Rust authentication refresh and catalog defaults against local TLS."""
import json
import os
import unittest
import urllib.request
import test_chat as fixtures


@unittest.skipUnless(os.environ.get('CODEAGENT_GATEWAY_BIN'), 'Requires Rust executable')
class RustBackendTests(unittest.TestCase):
    toml_config = True
    bare_executable = True  # Exercise no-argument startup, including Windows config location.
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

    def test_console_layout_matches_original(self):
        status, _ = self.call()
        self.assertEqual(status, 200)
        self.rust_log.seek(0)
        output = self.rust_log.read()
        self.assertNotIn('\x1b[', output)
        self.assertIn('可用模型（1 个，以下为真实 ID）\n  real  [上下文: 100,000, 输入: 90,000, 输出: 10,000]', output)
        self.assertIn('\nCodeAgent Gateway\n服务就绪  ' + self.base, output)
        self.assertIn('客户端配置地址（Base URL）', output)
        self.assertIn('  VS Code / OpenAI     ' + self.base + '/v1', output)
        self.assertIn('完整 API 地址', output)
        self.assertIn('  Chat Completions     ' + self.base + '/v1/chat/completions', output)
        self.assertIn('按 Ctrl+C 停止。排障时使用 start --debug。', output)
        self.assertRegex(output, r'\d{2}:\d{2}:\d{2} 信息  \[\w{8}\] 收到请求 POST /v1/chat/completions')
        self.assertRegex(output, r"\d{2}:\d{2}:\d{2} 信息  \[\w{8}\] 完成 \| 模型='real' \| \d+\.\d{2}s")
        status, _ = self.call(messages=[])
        self.assertEqual(status, 400)
        self.rust_log.seek(0)
        self.assertRegex(self.rust_log.read(), r'\d{2}:\d{2}:\d{2} 错误  \[\w{8}\] HTTP 400 \| .* \| \d+\.\d{2}s')

    def test_codex_nullable_reasoning_history(self):
        self.up.payload['choices'][0]['finish_reason'] = 'stop'
        request = urllib.request.Request(self.base + '/v1/responses',
            data=json.dumps({'model': 'real', 'input': [
                {'type': 'reasoning', 'content': None, 'summary': [{'type': 'summary_text', 'text': 'previous reasoning'}]},
                {'role': 'user', 'content': 'continue'}]}).encode(),
            headers={'Content-Type': 'application/json'})
        with self.client.open(request) as response:
            self.assertEqual(response.status, 200)
            response.read()
        self.assertEqual(self.up.body['messages'][0]['reasoning_content'], 'previous reasoning')
