import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "reference"))
import os
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from codeagent_gateway.backend import Backend
from codeagent_gateway.errors import GatewayError
from codeagent_gateway.protocols import parse_request
from codeagent_gateway.server import make_server
from codeagent_gateway.streaming import Output, read_events

KEY = 'local-fixture-key-123456'
TOOL = {'type': 'function', 'function': {'name': 'read_file', 'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}}}}}


def chunk(delta, finish=None):
    return {'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append(body)
        if self.server.mode == 'unauthorized':
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"error":"SECRET-UPSTREAM-CREDENTIAL"}')
            return
        if self.server.mode == 'json':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'choices': [{'message': {'role': 'assistant', 'content': 'JSON OK'}, 'finish_reason': 'stop'}]}).encode())
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        if self.server.mode == 'error':
            events = [{'error': {'message': 'SECRET-UPSTREAM-CREDENTIAL'}}]
        elif self.server.mode == 'truncated':
            events = [chunk({'content': 'partial'})]
        elif self.server.mode in ('length', 'content_filter'):
            events = [chunk({'tool_calls': [{'index': 0, 'id': 'call_fixture',
                       'function': {'name': 'read_file', 'arguments': '{"path":'}}]}, self.server.mode)]
        elif self.server.mode == 'tool':
            events = [chunk({'tool_calls': [{'index': 0, 'id': 'call_fixture', 'function': {'name': 'read_', 'arguments': '{"path":'}}]}),
                      chunk({'tool_calls': [{'index': 0, 'function': {'name': 'file', 'arguments': '"hello.txt"}'}}]}, 'tool_calls')]
        elif self.server.mode == 'custom':
            events = [chunk({'tool_calls': [{'index': 0, 'id': 'call_patch', 'function': {'name': 'apply_patch', 'arguments': '{"input":"patch body"}'}}]}, 'tool_calls')]
        else:
            events = [chunk({'content': '你好'}), chunk({'content': ' OK'}, 'stop')]
        events.append({'choices': [], 'usage': {'prompt_tokens': 7, 'completion_tokens': 3}})
        try:
            for event in events:
                raw = ('data: ' + json.dumps(event, ensure_ascii=False) + '\r\n\r\n').encode()
                # Deliberately split UTF-8 and JSON across writes.
                for offset in range(0, len(raw), 7):
                    self.wfile.write(raw[offset:offset + 7])
                    self.wfile.flush()
            self.wfile.write(b'data: [DONE]\n\n')
        except (BrokenPipeError, ConnectionResetError):
            pass  # Gateway deliberately closes rejected upstream streams.



class GatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get('CODEAGENT_GATEWAY_BIN'):
            from rust_http import setup
            return setup(cls, Upstream, chat=False)
        cls.temp = tempfile.TemporaryDirectory()
        cls.upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        cls.upstream.calls = []
        cls.upstream.mode = 'text'
        cls.upthread = threading.Thread(target=cls.upstream.serve_forever, daemon=True)
        cls.upthread.start()
        cls.backend = Backend({'region': 'yellow', 'models': {'public': 'actual'}}, Path(cls.temp.name))
        cls.backend.w3.models = lambda: {'data': [{'id': 'actual'}]}
        cls.backend.w3.session = dict(account='fixture', access_token='fixture', expires=9999999999)
        real_open = cls.backend.transport.open
        def local_open(url, body=None, headers=None, timeout=None):
            assert url.endswith('/api/v2/chat/completions')
            assert headers['x-auth-token'] == 'fixture'
            if body.get('enable_thinking') is not None:
                assert body['enable_thinking'] is False
            return real_open(f'http://127.0.0.1:{cls.upstream.server_port}/api/v2/chat/completions', body, headers, timeout)
        cls.backend.transport.open = local_open
        cls.gateway = make_server(cls.backend, KEY, port=0)
        cls.thread = threading.Thread(target=cls.gateway.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.gateway.server_port}'
        cls.client = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def tearDownClass(cls):
        if os.environ.get('CODEAGENT_GATEWAY_BIN'):
            from rust_http import teardown
            return teardown(cls)
        for server, thread in ((cls.gateway, cls.thread), (cls.upstream, cls.upthread)):
            server.shutdown()
            server.server_close()
            thread.join(2)
        cls.temp.cleanup()

    def setUp(self):
        self.upstream.mode = 'text'
        self.upstream.calls.clear()

    def call(self, path, body=None, headers=None):
        request = urllib.request.Request(self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers if headers is not None else {'Authorization': 'Bearer ' + KEY, 'Content-Type': 'application/json'})
        try:
            response = self.client.open(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.read().decode()

    def test_all_protocols_nonstream_and_query_paths(self):
        for path, body in [('/v1/chat/completions', {'messages': [{'role': 'user', 'content': 'hi'}]}),
                           ('/v1/messages?beta=true', {'messages': [{'role': 'user', 'content': 'hi'}], 'max_tokens': 50}),
                           ('/v1/responses', {'input': 'hi', 'store': False})]:
            with self.subTest(path=path):
                status, raw = self.call(path, {'model': 'public', **body})
                self.assertEqual(status, 200, raw)
                self.assertIn('你好 OK', raw)
                self.assertEqual(self.upstream.calls[-1]['model'], 'actual')
                self.assertNotIn('actual', raw)

    def test_stream_events_finish_and_sequence_numbers(self):
        for path in ('/v1/chat/completions', '/v1/messages?beta=true', '/v1/responses'):
            body = {'model': 'public', 'stream': True, 'messages': [{'role': 'user', 'content': 'hi'}], 'input': 'hi'}
            status, raw = self.call(path, body)
            self.assertEqual(status, 200)
            if 'responses' in path:
                events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith('data: ')]
                self.assertEqual(events[-1]['type'], 'response.completed')
                self.assertEqual([e['sequence_number'] for e in events], list(range(len(events))))
                self.assertEqual(events[-1]['response']['usage']['total_tokens'], 10)
            elif 'messages' in path:
                self.assertIn('event: message_stop', raw)
            else:
                self.assertTrue(raw.endswith('data: [DONE]\n\n'))

    def test_auth_models_and_unknown_model(self):
        self.assertEqual(self.call('/health', headers={})[0], 200)
        self.assertEqual(self.call('/v1/models', headers={})[0], 200)
        self.assertEqual(self.call('/v1/models?limit=10', headers={'x-api-key': KEY})[0], 200)
        status, raw = self.call('/codex/models?client_version=0.162.1', headers={})
        self.assertEqual(status, 200)
        model = json.loads(raw)['models'][0]
        self.assertEqual(model['slug'], 'actual')
        self.assertEqual(model['base_instructions'], model['model_messages']['instructions_template'])
        self.assertIn('# Autonomy and persistence', model['base_instructions'])
        self.assertFalse(model['use_responses_lite'])
        self.assertNotIn('context_window', model)
        cases = (
                ('{"input":["text","image"],"output":["text"]}', ['text', 'image']),
                ({'input': ['text', 'image', 'image']}, ['text', 'image']),
                ({'input': ['text'], 'output': ['image']}, ['text']),
                ('invalid json', ['text']), (None, ['text']))
        rust = os.environ.get('CODEAGENT_GATEWAY_BIN')
        if rust:
            cases = ((True, ['text', 'image']), (False, ['text']), ('true', ['text']), (None, ['text']))
        for declaration, expected in cases:
            with self.subTest(modalities=declaration):
                row = {'id': 'actual', 'modalities': declaration, 'vision': True}
                if rust:
                    row = {'model_alias': 'actual', 'model_parameters': {
                        'supports_images': declaration}}
                with patch.object(self.backend.w3, 'models', return_value={'data': [row]}):
                    _, raw = self.call('/v1/models')
                    public = json.loads(raw)['data'][0]
                    self.assertNotIn('modalities', public)
                    self.assertNotIn('vision', public)
                    _, raw = self.call('/codex/models')
                    self.assertEqual(json.loads(raw)['models'][0]['input_modalities'], expected)
                    if not rust:
                        self.assertIn('modalities', self.backend.model_metadata['actual'])
        status, _ = self.call('/v1/responses', {'model': 'missing', 'input': 'hi'})
        self.assertEqual(status, 404)
        self.assertFalse(self.upstream.calls)

    def test_anthropic_tool_roundtrip(self):
        self.upstream.mode = 'tool'
        tool = {'name': 'read_file', 'input_schema': TOOL['function']['parameters']}
        body = {'model': 'public', 'messages': [{'role': 'user', 'content': 'read hello.txt'}], 'tools': [tool], 'max_tokens': 50}
        status, raw = self.call('/v1/messages?beta=true', body)
        self.assertEqual(status, 200, raw)
        reply = json.loads(raw)
        self.assertEqual(reply['stop_reason'], 'tool_use')
        self.assertEqual(reply['content'][0]['input'], {'path': 'hello.txt'})
        body['messages'] += [{'role': 'assistant', 'content': reply['content']},
                             {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'call_fixture', 'content': 'file contents'},
                                                          {'type': 'text', 'text': 'now summarize'}]}]
        self.upstream.mode = 'text'
        self.assertEqual(self.call('/v1/messages', body)[0], 200)
        history = self.upstream.calls[-1]['messages']
        self.assertEqual(history[-2]['tool_call_id'], 'call_fixture')
        self.assertEqual(history[-2]['content'], 'file contents')
        self.assertEqual(history[-1]['role'], 'user')

    def test_responses_function_roundtrip(self):
        self.upstream.mode = 'tool'
        body = {'model': 'public', 'input': 'read', 'tools': [{'type': 'function', **TOOL['function']}]}
        status, raw = self.call('/v1/responses', body)
        self.assertEqual(status, 200, raw)
        output = json.loads(raw)['output']
        self.assertEqual(output[0]['call_id'], 'call_fixture')
        body['input'] = [{'role': 'user', 'content': 'read'}, *output,
                         {'type': 'function_call_output', 'call_id': 'call_fixture', 'output': 'contents'}]
        self.upstream.mode = 'text'
        self.assertEqual(self.call('/v1/responses', body)[0], 200)
        self.assertEqual(self.upstream.calls[-1]['messages'][-1]['role'], 'tool')

    def test_custom_tool_roundtrip(self):
        self.upstream.mode = 'custom'
        body = {'model': 'public', 'input': 'patch', 'tools': [{'type': 'custom', 'name': 'apply_patch'}]}
        status, raw = self.call('/v1/responses', body)
        self.assertEqual(status, 200, raw)
        output = json.loads(raw)['output']
        self.assertEqual(output[0]['type'], 'custom_tool_call')
        self.assertEqual(output[0]['input'], 'patch body')
        body['input'] = [*output, {'type': 'custom_tool_call_output', 'call_id': 'call_patch', 'output': 'done'}]
        self.upstream.mode = 'text'
        self.assertEqual(self.call('/v1/responses', body)[0], 200)
        self.assertEqual(json.loads(self.upstream.calls[-1]['messages'][0]['tool_calls'][0]['function']['arguments']), {'input': 'patch body'})

    def test_upstream_http_error_preserves_body(self):
        self.upstream.mode = 'unauthorized'
        status, raw = self.call('/v1/responses', {'model': 'public', 'input': 'hi'})
        self.assertEqual(status, 401)
        self.assertIn('SECRET', raw)

    def test_partial_stream_is_not_success(self):
        self.upstream.mode = 'truncated'
        status, raw = self.call('/v1/responses', {'model': 'public', 'input': 'hi', 'stream': True})
        self.assertEqual(status, 200)
        self.assertIn('event: response.failed', raw)
        self.assertNotIn('response.completed', raw)
        status, _ = self.call('/v1/responses', {'model': 'public', 'input': 'hi'})
        self.assertEqual(status, 502)
        for reason, limit in (('length', None), ('content_filter', 8192)):
            self.upstream.mode = reason
            body = {'model': 'public', 'input': 'hi', 'stream': True,
                    'tools': [{'type': 'function', **TOOL['function']}]}
            if limit is not None:
                body['max_output_tokens'] = limit
            _, raw = self.call('/v1/responses', body)
            failed = next(json.loads(line[6:]) for line in raw.splitlines()
                          if line.startswith('data: ') and json.loads(line[6:]).get("type") == "response.failed")
            message = failed['response']['error']['message']
            details = json.loads(message.split('; ', 2)[2])
            self.assertEqual(details['finish_reason'], reason)
            self.assertEqual(details['output_limits'], {'max_tokens': limit} if limit else {})
            self.assertEqual(details['output_limits'].get('max_tokens'), self.upstream.calls[-1].get('max_tokens'))
            self.assertEqual(details['usage'], {'prompt_tokens': 7, 'completion_tokens': 3})
            self.assertNotIn('response.function_call_arguments.done', raw)
            self.assertNotIn('response.completed', raw)

    def test_error_event_never_leaks_body(self):
        self.upstream.mode = 'error'
        _, raw = self.call('/v1/messages', {'model': 'public', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True})
        self.assertIn('event: error', raw)
        self.assertNotIn('SECRET', raw)
        self.assertNotIn('event: message_stop', raw)

    def test_json_upstream_is_accepted(self):
        self.upstream.mode = 'json'
        status, raw = self.call('/v1/responses', {'model': 'public', 'input': 'hi'})
        self.assertEqual(status, 200)
        self.assertIn('JSON OK', raw)

    def test_unsupported_state_and_vision_return_errors_before_inference(self):
        for body in ({'previous_response_id': 'old', 'input': 'hi'}, {'store': True, 'input': 'hi'},
                     {'input': [{'role': 'user', 'content': [{'type': 'input_image', 'file_id': 'file_unsupported'}]}]},
                     {'tools': [{'type': 'web_search'}], 'input': 'hi'}):
            with self.subTest(body=body):
                status, _ = self.call('/v1/responses', {'model': 'public', **body})
                self.assertEqual(status, 400)
        self.assertFalse(self.upstream.calls)

    def test_concurrency_rejection(self):
        if os.environ.get("CODEAGENT_GATEWAY_BIN"):
            self.skipTest("Python server constructor unit test; Rust semaphore tested separately")
        server = make_server(self.backend, KEY, port=0, max_concurrent=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        old = self.base
        try:
            self.base = f'http://127.0.0.1:{server.server_port}'
            self.assertEqual(self.call('/v1/responses', {'model': 'public', 'input': 'hi'})[0], 429)
        finally:
            self.base = old
            server.shutdown()
            server.server_close()
            thread.join(2)


class ProtocolTests(unittest.TestCase):
    def test_partial_tool_arguments_are_not_executed(self):
        request = parse_request('messages', {'model': 'public', 'messages': [{'role': 'user', 'content': 'read'}],
                                            'tools': [{'name': 'read_file', 'input_schema': {}}]})
        output = Output(request)
        events = list(output.events([chunk({'tool_calls': [{'id': 'c', 'function': {'name': 'read_file', 'arguments': '{'}}]}, 'length')]))
        self.assertEqual(output.result['stop_reason'], 'max_tokens')
        self.assertFalse(any(e[1].get('content_block', {}).get('type') == 'tool_use' for e in events))

    def test_invalid_tool_json_fails(self):
        request = parse_request('chat', {'model': 'public', 'messages': [{'role': 'user', 'content': 'read'}], 'tools': [TOOL]})
        with self.assertRaises(GatewayError):
            list(Output(request).events([chunk({'tool_calls': [{'id': 'c', 'function': {'name': 'read_file', 'arguments': '{'}}]}, 'tool_calls')]))

    def test_tool_blocks_close_before_next_block(self):
        request = parse_request('messages', {'model': 'public', 'messages': [{'role': 'user', 'content': 'read'}],
                                            'tools': [{'name': 'read_file', 'input_schema': {}}]})
        source = [chunk({'content': 'Reading'}), chunk({'tool_calls': [
            {'index': 0, 'id': 'a', 'function': {'name': 'read_file', 'arguments': '{}'}},
            {'index': 1, 'id': 'b', 'function': {'name': 'read_file', 'arguments': '{}'}}]}, 'tool_calls')]
        opened = None
        for kind, event in Output(request).events(source):
            if kind == 'content_block_start':
                self.assertIsNone(opened)
                opened = event['index']
            elif kind == 'content_block_stop':
                self.assertEqual(opened, event['index'])
                opened = None
        self.assertIsNone(opened)

    def test_sse_comments_multiline_and_unterminated_tail(self):
        response = io.BytesIO(b':ping\r\ndata: {"choices":\r\ndata: []}\r\n\r\ndata: {"usage":{}}')
        response.headers = {'Content-Type': 'text/event-stream'}
        self.assertEqual(list(read_events(response)), [{'choices': []}, {'usage': {}}])

    def test_invalid_message_blocks_report_location(self):
        with self.assertRaises(GatewayError):
            parse_request('messages', {'model': 'x', 'messages': [{'role': 'assistant', 'content': [{'type': 'thinking', 'thinking': 'private'}]}]})
        invalid = {'type': 'document', 'text': 'PRIVATE-CONTENT'}
        valid = {'type': 'text', 'text': 'ok'}
        cases = [({'system': [valid, invalid], 'messages': [{'role': 'user', 'content': 'hi'}]}, 'system[1].type')]
        for role in ('system', 'developer', 'user', 'assistant'):
            cases.append(({'messages': [{'role': role, 'content': [valid, invalid]}]}, 'messages[0].content[1].type'))
        cases.append(({'messages': [
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'call_a', 'name': 'read_file', 'input': {}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'call_a', 'content': [valid, invalid]}]}]},
            'messages[1].content[0].content[1].type'))
        for body, path in cases:
            with self.subTest(path=path, role=body.get('messages', [{}])[0].get('role')):
                with self.assertRaises(GatewayError) as caught:
                    parse_request('messages', {'model': 'x', **body})
                self.assertIn(path, str(caught.exception))
                self.assertIn("received 'document'", str(caught.exception))
                self.assertNotIn('PRIVATE-CONTENT', str(caught.exception))

    def test_request_does_not_mutate_history(self):
        body = {'model': 'x', 'messages': [{'role': 'developer', 'content': 'test'}]}
        self.assertEqual(parse_request('chat', body).body['messages'][0]['role'], 'developer')
        self.assertEqual(body['messages'][0]['role'], 'developer')


if __name__ == '__main__':
    unittest.main()
