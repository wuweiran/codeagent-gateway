import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "reference"))
import os
import copy
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import concurrent.futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from codeagent_gateway.backend import Backend
from codeagent_gateway.chat import read_completion, stream_chunks
from codeagent_gateway.errors import GatewayError
from codeagent_gateway.protocols import parse_request
from codeagent_gateway.server import make_server

KEY = 'chat-test-local-key-12345'


def event(delta, finish=None, index=0, **extras):
    return {'id': 'chatcmpl-native', 'object': 'chat.completion.chunk', 'created': 123,
            'model': 'real', 'choices': [{'index': index, 'delta': delta, 'finish_reason': finish}], **extras}


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.server.body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.send_response(self.server.status)
        if self.server.cookie_test:
            if self.server.cookie_seen is None:
                self.server.cookie_seen = ''
                self.send_header('Set-Cookie', 'handoff=fixture; Path=/; HttpOnly')
            else:
                self.server.cookie_seen = self.headers.get('Cookie', '')
        if self.server.status == 429:
            self.send_header('Retry-After', '7')
        self.send_header('Content-Type', self.server.content_type)
        self.end_headers()
        try:
            if self.server.content_type == 'application/json':
                self.wfile.write(json.dumps(self.server.payload).encode())
            else:
                for number, item in enumerate(self.server.payload):
                    self.wfile.write(('data: ' + json.dumps(item, ensure_ascii=False) + '\n\n').encode())
                    self.wfile.flush()
                    if number == 0 and self.server.gate is not None:
                        self.server.gate.wait(5)
                if self.server.done:
                    self.wfile.write(b'data: [DONE]\n\n')
        except (BrokenPipeError, ConnectionResetError):
            pass


class ChatHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get('CODEAGENT_GATEWAY_BIN'):
            from rust_http import setup
            return setup(cls, Upstream, chat=True)
        cls.temp = tempfile.TemporaryDirectory()
        cls.up = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        cls.backend = Backend({'region': 'yellow'}, Path(cls.temp.name))
        cls.backend.w3.models = lambda: {'data': [{'id': 'real'}]}
        cls.backend.w3.session = dict(account='test', access_token='test', expires=9999999999)
        real_open = cls.backend.transport.open
        cls.backend.transport.open = lambda url, body=None, headers=None, timeout=None: real_open(
            f'http://127.0.0.1:{cls.up.server_port}/api/v2/chat/completions', body, headers, timeout)
        cls.gateway = make_server(cls.backend, KEY, port=0)
        cls.threads = []
        for server in (cls.up, cls.gateway):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cls.threads.append(thread)
        cls.client = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def tearDownClass(cls):
        if os.environ.get('CODEAGENT_GATEWAY_BIN'):
            from rust_http import teardown
            return teardown(cls)
        for server in (cls.gateway, cls.up):
            server.shutdown()
            server.server_close()
        for thread in cls.threads:
            thread.join(2)
        cls.temp.cleanup()

    def setUp(self):
        self.up.body = None
        self.up.done = True
        self.up.gate = None
        self.up.status = 200
        self.up.cookie_test = False
        self.up.cookie_seen = None
        self.up.content_type = 'application/json'
        self.up.payload = {'id': 'chatcmpl-original', 'object': 'chat.completion', 'created': 123, 'model': 'real',
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': None, 'refusal': 'No',
                                              'reasoning_content': 'thought', 'annotations': [{'type': 'citation', 'url': 'https://example.test'}]},
                         'finish_reason': 'content_filter', 'logprobs': None}],
            'usage': {'prompt_tokens': 12, 'completion_tokens': 3, 'total_tokens': 15,
                      'completion_tokens_details': {'reasoning_tokens': 2}},
            'system_fingerprint': 'fp_native', 'service_tier': 'default', 'custom_extension': {'ok': True}}

    def call(self, **extra):
        body = {'model': 'real', 'messages': [{'role': 'user', 'content': 'hi'}], **extra}
        req = urllib.request.Request(f'http://127.0.0.1:{self.gateway.server_port}/v1/chat/completions',
            data=json.dumps(body).encode(), headers={'Authorization': 'Bearer ' + KEY, 'Content-Type': 'application/json'})
        try:
            with self.client.open(req, timeout=5) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def test_native_json_response_is_not_reconstructed(self):
        status, raw = self.call()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), self.up.payload)
        self.assertNotIn('max_tokens', self.up.body)
        self.assertNotIn('enable_thinking', self.up.body)
        self.assertFalse(self.up.body.get('stream', False))

    def test_multimodal_and_parameters_preserved(self):
        params = dict(messages=[{'role': 'developer', 'content': 'rules'}, {'role': 'user', 'content': [
            {'type': 'text', 'text': 'describe'}, {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AA==', 'detail': 'high'}},
            {'type': 'input_audio', 'input_audio': {'data': 'AA==', 'format': 'wav'}},
            {'type': 'file', 'file': {'filename': 'a.txt', 'file_data': 'data:text/plain;base64,YQ=='}}]}],
            response_format={'type': 'json_schema', 'json_schema': {'name': 'answer', 'strict': True, 'schema': {'type': 'object'}}},
            temperature=0.3, top_p=0.9, frequency_penalty=0.2, presence_penalty=0.1,
            logit_bias={'42': -1}, logprobs=True, top_logprobs=2, max_completion_tokens=100,
            seed=7, stop=['END'], user='client', metadata={'job': 'test'}, store=False,
            modalities=['text', 'audio'], audio={'voice': 'alloy', 'format': 'wav'},
            prediction={'type': 'content', 'content': 'hello'}, service_tier='default',
            parallel_tool_calls=False, vendor_option={'on': True})
        status, _ = self.call(**params)
        self.assertEqual(status, 200)
        for key, value in params.items():
            self.assertEqual(self.up.body[key], value, key)
        self.assertNotIn('max_tokens', self.up.body)

    def test_reasoning_enabled_and_explicit_switch_wins(self):
        self.call(reasoning_effort='high')
        self.assertTrue(self.up.body['enable_thinking'])
        self.assertEqual(self.up.body['reasoning_effort'], 'high')
        self.call(reasoning_effort='none')
        self.assertFalse(self.up.body['enable_thinking'])
        self.call(reasoning_effort='high', enable_thinking=False)
        self.assertFalse(self.up.body['enable_thinking'])

    def test_function_tools_and_legacy_history_preserved(self):
        params = dict(messages=[{'role': 'assistant', 'content': None, 'function_call': {'name': 'f', 'arguments': '{}'}},
                                {'role': 'function', 'name': 'f', 'content': 'ok'}],
                      functions=[{'name': 'f', 'parameters': {'type': 'object'}}], function_call={'name': 'f'},
                      tools=[{'type': 'function', 'function': {'name': 'g', 'strict': True, 'parameters': {'type': 'object'}}}],
                      tool_choice={'type': 'function', 'function': {'name': 'g'}})
        self.assertEqual(self.call(**params)[0], 200)
        for key, value in params.items():
            self.assertEqual(self.up.body[key], value)

    def test_multiple_choices_stream_and_usage_details_preserved(self):
        self.up.content_type = 'text/event-stream'
        self.up.payload = [event({'role': 'assistant', 'reasoning_content': 'thought'}, index=0),
                           event({'content': 'two'}, index=1), event({'content': 'one'}, 'stop', 0),
                           event({'refusal': 'No'}, 'content_filter', 1),
                           {'id': 'chatcmpl-native', 'choices': [], 'usage': self.up.payload['usage']}]
        status, raw = self.call(stream=True, n=2, stream_options={'include_usage': True})
        self.assertEqual(status, 200)
        values = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith('data: ') and line != 'data: [DONE]']
        self.assertEqual(values, self.up.payload)
        self.assertTrue(raw.endswith('data: [DONE]\n\n'))
        self.assertEqual(self.up.body['n'], 2)
        self.assertEqual(self.up.body['stream_options'], {'include_usage': True})

    def test_tool_argument_fragments_not_buffered_or_rewritten(self):
        self.up.content_type = 'text/event-stream'
        self.up.payload = [event({'tool_calls': [{'index': 0, 'id': 'call_1', 'type': 'function', 'function': {'name': 'read', 'arguments': '{'}}]}),
                           event({'tool_calls': [{'index': 0, 'function': {'arguments': '"path":"a"}'}}]}, 'tool_calls')]
        status, raw = self.call(stream=True)
        self.assertEqual(status, 200)
        values = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith('data: {')]
        self.assertEqual(values, self.up.payload)

    def test_sse_fallback_for_nonstream_collects_choices_tools_and_logprobs(self):
        self.up.content_type = 'text/event-stream'
        self.up.payload = [event({'content': 'a', 'reasoning_content': 'r'}, index=1),
                           event({'content': 'b'}, 'length', 1),
                           event({'tool_calls': [{'index': 0, 'id': 'c', 'type': 'function', 'function': {'name': 'f', 'arguments': '{'}}]}),
                           event({'tool_calls': [{'index': 0, 'function': {'arguments': '}'}}]}, 'tool_calls')]
        self.up.payload[0]['choices'][0]['logprobs'] = {'content': [{'token': 'a', 'logprob': -0.1}]}
        self.up.payload[1]['choices'][0]['logprobs'] = {'content': [{'token': 'b', 'logprob': -0.2}]}
        status, raw = self.call(n=2)
        self.assertEqual(status, 200)
        value = json.loads(raw)
        self.assertEqual(value['choices'][0]['message']['tool_calls'][0]['function']['arguments'], '{}')
        self.assertEqual(value['choices'][1]['message']['content'], 'ab')
        self.assertEqual(len(value['choices'][1]['logprobs']['content']), 2)
        self.assertEqual(value['choices'][1]['finish_reason'], 'length')

    def test_missing_done_or_missing_finished_choice_is_error(self):
        self.up.content_type = 'text/event-stream'
        self.up.payload = [event({'content': 'hello'}, 'stop')]
        self.up.done = False
        status, raw = self.call(stream=True)
        self.assertEqual(status, 200)
        self.assertIn('incomplete_upstream_stream', raw)
        self.assertNotIn('data: [DONE]', raw)
        self.up.done = True
        status, raw = self.call(n=2)
        self.assertEqual(status, 502)
        self.assertIn('incomplete_upstream_stream', raw)

    def test_json_to_stream_fallback(self):
        status, raw = self.call(stream=True, stream_options={'include_usage': True})
        self.assertEqual(status, 200)
        self.assertIn('reasoning_content', raw)
        self.assertIn('completion_tokens_details', raw)
        self.assertTrue(raw.endswith('data: [DONE]\n\n'))

    def test_first_error_before_headers_and_late_error_no_done(self):
        self.up.content_type = 'text/event-stream'
        self.up.payload = [{'error': {'message': 'SECRET'}}]
        status, raw = self.call(stream=True)
        self.assertEqual(status, 502)
        self.assertNotIn('SECRET', raw)
        self.up.payload.insert(0, event({'content': 'hi'}))
        status, raw = self.call(stream=True)
        self.assertEqual(status, 200)
        self.assertIn('upstream_error', raw)
        self.assertNotIn('data: [DONE]', raw)
        self.assertNotIn('SECRET', raw)

    def test_tool_result_roundtrip_preserves_ids_and_parallel_calls(self):
        calls = [{'id': 'c1', 'type': 'function', 'function': {'name': 'read', 'arguments': '{"path":"a"}'}},
                 {'id': 'c2', 'type': 'function', 'function': {'name': 'read', 'arguments': '{"path":"b"}'}}]
        self.up.payload['choices'][0].update(message={'role': 'assistant', 'content': None, 'tool_calls': calls}, finish_reason='tool_calls')
        status, raw = self.call()
        self.assertEqual(status, 200)
        assistant = json.loads(raw)['choices'][0]['message']
        history = [{'role': 'user', 'content': 'read'}, assistant,
                   {'role': 'tool', 'tool_call_id': 'c1', 'content': 'A'},
                   {'role': 'tool', 'tool_call_id': 'c2', 'content': 'B'}]
        self.call(messages=history)
        self.assertEqual(self.up.body['messages'], history)

    def test_first_delta_arrives_before_upstream_finishes(self):
        self.up.content_type = 'text/event-stream'
        self.up.payload = [event({'tool_calls': [{'index': 0, 'id': 'c', 'function': {'name': 'f', 'arguments': '{'}}]}),
                           event({'tool_calls': [{'index': 0, 'function': {'arguments': '}'}}]}, 'tool_calls')]
        gate = self.up.gate = threading.Event()
        def read_first():
            request = urllib.request.Request(f'http://127.0.0.1:{self.gateway.server_port}/v1/chat/completions',
                data=json.dumps({'model': 'real', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True}).encode(),
                headers={'Authorization': 'Bearer ' + KEY})
            with self.client.open(request, timeout=3) as response:
                return response.readline().decode()
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(read_first)
            try:
                line = future.result(timeout=2)
                self.assertIn('tool_calls', line)
                self.assertFalse(gate.is_set())
            finally:
                gate.set()

    @unittest.skipUnless(os.environ.get('CODEAGENT_GATEWAY_BIN'), 'Rust connection lifecycle test')
    def test_concurrency_slots_release_on_disconnect(self):
        self.up.content_type = 'text/event-stream'
        self.up.payload = [event({'content': 'hello'}), event({}, 'stop')]
        gate = self.up.gate = threading.Event()
        streams = []
        def open_stream():
            request = urllib.request.Request(
                f'http://127.0.0.1:{self.gateway.server_port}/v1/chat/completions',
                data=json.dumps({'model': 'real', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True}).encode(),
                headers={'Authorization': 'Bearer ' + KEY})
            return self.client.open(request, timeout=3)
        try:
            for _ in range(3):
                response = open_stream()
                self.assertIn(b'hello', response.readline())
                streams.append(response)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                open_stream()
            with caught.exception as error:
                self.assertEqual(error.code, 429)
            streams.pop().close()
            import time
            deadline = time.monotonic() + 2
            while True:
                try:
                    response = open_stream()
                    streams.append(response)
                    self.assertIn(b'hello', response.readline())
                    break
                except urllib.error.HTTPError as error:
                    error.close()
                    if error.code != 429 or time.monotonic() >= deadline:
                        raise
                    time.sleep(.02)
            self.assertFalse(gate.is_set())
        finally:
            for response in streams:
                response.close()
            gate.set()

    def test_http_429_status_and_retry_after(self):
        self.up.status = 429
        self.up.payload = {'error': {'message': 'quota exceeded; password=SECRET'}}
        request = urllib.request.Request(f'http://127.0.0.1:{self.gateway.server_port}/v1/chat/completions',
            data=json.dumps({'model': 'real', 'messages': [{'role': 'user', 'content': 'hi'}]}).encode(),
            headers={'Authorization': 'Bearer ' + KEY})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.client.open(request)
        with caught.exception as error:
            self.assertEqual(error.code, 429)
            self.assertEqual(error.headers['Retry-After'], '7')
            self.assertIn('SECRET', error.read().decode())

    def test_upstream_cookies_retained_inside_transport(self):
        self.up.cookie_test = True
        self.backend.transport.cookies.clear()
        self.call()
        self.call()
        self.assertIn('handoff=fixture', self.up.cookie_seen)

    def test_invalid_parameters_explicit_error(self):
        for params in ({'n': 0}, {'max_tokens': 3, 'max_completion_tokens': 4}, {'store': True}, {'stream_options': {'include_usage': True}}):
            self.assertEqual(self.call(**params)[0], 400)
        self.assertIsNone(self.up.body)


class ChatParsingTests(unittest.TestCase):
    def test_no_mutation_or_role_rewriting(self):
        value = {'model': 'real', 'messages': [{'role': 'developer', 'content': 'rules'},
                 {'role': 'assistant', 'content': None, 'reasoning_content': 'r', 'tool_calls': []}],
                 'response_format': {'type': 'json_object'}, 'n': 2}
        before = copy.deepcopy(value)
        parsed = parse_request('chat', value)
        self.assertEqual(parsed.body, value)
        parsed.body['messages'][0]['content'] = 'changed'
        self.assertEqual(value, before)
