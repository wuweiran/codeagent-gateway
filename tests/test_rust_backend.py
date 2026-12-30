"""Exercise Rust authentication refresh and catalog defaults against local TLS."""
import json
import os
import subprocess
import unittest
import urllib.request
import test_chat as fixtures


@unittest.skipUnless(os.environ.get('CODEAGENT_GATEWAY_BIN'), 'Requires Rust executable')
class RustBackendTests(unittest.TestCase):
    toml_config = True
    bare_executable = True  # Exercise no-argument startup, including Windows config location.
    start_expired = True
    agent_id = 'fixture&test'
    catalog_rows = [{'model_alias': 'real', 'model_parameters': {
        'context_window': 100000, 'input_length': 90000, 'max_tokens': 10000,
        'supports_images': True, 'custom_config': {'enable_thinking': True}}}]
    setUpClass = classmethod(fixtures.ChatHTTPTests.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.ChatHTTPTests.tearDownClass.__func__)
    setUp = fixtures.ChatHTTPTests.setUp
    call = fixtures.ChatHTTPTests.call

    def test_refresh_catalog_and_request_defaults(self):
        from codeagent_gateway.w3 import load_session
        self.assertEqual(self.discovery_calls, 0)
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


@unittest.skipUnless(os.environ.get('CODEAGENT_GATEWAY_BIN'), 'Requires Rust executable')
class AgentCatalogTests(unittest.TestCase):
    catalog_rows = [
        {'model_alias': 'real', 'model_name': 'Vision Flash', 'model_parameters': {
            'supports_images': True, 'display_enabled': True, 'context_window': 100000,
            'input_length': 80000, 'max_tokens': 20000, 'temperature': 0,
            'custom_config': {'enable_thinking': False, 'model_param': json.dumps({
                'temperature': 1, 'tool_stream': True, 'top_p': 0.95, 'messages': []})}}},
        {'model_alias': 'auto', 'model_name': 'Auto Select', 'model_parameters': {
            'custom_config': {'route_models': json.dumps([
                {'model_id': 'judge', 'model_level': 'classifier'},
                {'model_id': 'real', 'model_level': 'small'},
                {'model_id': 'big', 'model_level': 'medium'},
                {'model_id': 'big', 'model_level': 'large'}]),
                'model_param': {'top_k': 11}, 'enable_thinking': True}}},
        {'model_alias': 'plain', 'model_name': '  ', 'model_parameters': {}},
        {'model_alias': 'hidden', 'model_parameters': {'display_enabled': False}},
        {'model_alias': 'disabled', 'model_parameters': {'enabled': False}},
    ]
    setUpClass = classmethod(fixtures.ChatHTTPTests.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.ChatHTTPTests.tearDownClass.__func__)
    setUp = fixtures.ChatHTTPTests.setUp
    call = fixtures.ChatHTTPTests.call

    def test_display_and_capabilities(self):
        with self.client.open(self.base + '/codex/models') as response:
            models = json.load(response)['models']
        self.assertEqual(self.discovery_calls, 1)
        self.assertEqual(self.catalog_path,
            '/service/v1/agent-center/agents/detail?agent_id=fixture%26test&include_busy_idle_info=true')
        self.assertEqual([(m['slug'], m['display_name']) for m in models],
                         [('real', 'Vision Flash'), ('auto', 'Auto Select'), ('plain', 'plain')])
        self.assertEqual(models[0]['input_modalities'], ['text', 'image'])
        self.assertEqual(models[0]['auto_compact_token_limit'], 72000)
        self.assertEqual(models[1]['input_modalities'], ['text'])
        with self.client.open(self.base + '/v1/models') as response:
            row = json.load(response)['data'][0]
        self.assertEqual(row['display_name'], 'Vision Flash')
        self.assertEqual(row['id'], 'real')
        self.assertEqual(row['max_output_tokens'], 20000)
        self.assertNotIn('modalities', row)
        self.rust_log.seek(0)
        output = self.rust_log.read()
        self.assertIn('  real  [上下文:', output)
        self.assertNotIn('Vision Flash', output)

    def test_models_command_keeps_ids(self):
        output = subprocess.check_output([
            os.environ['CODEAGENT_GATEWAY_BIN'], '--config', str(self.root / 'gateway.json'), 'models'
        ], timeout=10)
        rows = json.loads(output)['data']
        self.assertEqual([row['id'] for row in rows], ['real', 'auto', 'plain'])
        self.assertNotIn('display_name', rows[0])

    def test_routing_and_defaults(self):
        for invalid in ('Vision Flash', 'disabled', 'hidden', 'judge', 'big'):
            self.assertEqual(self.call(model=invalid)[0], 404)
        self.assertEqual(self.call(top_p=0.3, enable_thinking=True, tool_stream=False)[0], 200)
        self.assertEqual(self.up.body['model'], 'real')
        self.assertEqual(self.up.body['temperature'], 1)
        self.assertEqual(self.up.body['top_p'], 0.3)
        self.assertFalse(self.up.body['enable_thinking'])
        self.assertFalse(self.up.body['tool_stream'])
        self.assertEqual(self.up.body['messages'][0]['content'], 'hi')
        self.assertEqual(self.call(model='auto')[0], 200)
        self.assertEqual(self.up.body['model'], 'big')
        self.assertEqual(self.up.body['top_k'], 11)
        self.assertTrue(self.up.body['enable_thinking'])
