import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "reference"))
import io
import json
import unittest
import urllib.error
from unittest.mock import Mock
from codeagent_gateway.backend import Transport
from codeagent_gateway.diagnostics import token_error_summary
from codeagent_gateway.errors import GatewayError


class DiagnosticTests(unittest.TestCase):
    def test_redacts_request_values_and_credentials(self):
        payload = {'code': 400, 'message': 'redirectUri mismatch https://host/path?code=123 user123 abc123secret tokenvalue password=short',
                   'access_token': 'tokenvalue', 'data': {'refresh_token': 'NEVERPRINT'}}
        result = token_error_summary(json.dumps(payload).encode(), {'clientCode': 'abc123secret'}, {'x-agent-user-account': 'user123'})
        self.assertIn('redirectUri mismatch', result)
        for secret in ('https://host', 'user123', 'abc123secret', 'tokenvalue', 'short', 'NEVERPRINT'):
            self.assertNotIn(secret, result)

    def test_html_not_printed(self):
        self.assertNotIn('SECRET', token_error_summary(b'<html>SECRET</html>', {}, {}))

    def test_only_token_endpoint_attaches_diagnostics(self):
        for path in ('/oauth/getToken', '/api/v2/chat/completions'):
            transport = Transport({})
            transport.opener.open = Mock(side_effect=urllib.error.HTTPError('https://example.test' + path, 400, 'bad', {},
                io.BytesIO(b'{"code": "INVALID_REDIRECT", "message": "redirectUri invalid"}')))
            with self.assertRaises(GatewayError) as caught:
                transport.open('https://example.test' + path, {'clientCode': 'secret'}, {})
            if path.endswith('getToken'):
                self.assertIn('INVALID_REDIRECT', caught.exception.diagnostic)
            else:
                self.assertIsNone(caught.exception.diagnostic)

        body = {'messages': [{'role': 'user', 'content': [
                    {'type': 'text', 'text': '中文消息'},
                    {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,PRIVATEIMAGE'}}]}],
                'tools': [{'type': 'function', 'function': {'name': 'private_tool', 'parameters': {}}}]}
        for proxy in (False, True):
            transport = Transport({'environment_proxy': proxy})
            transport.opener.open = Mock(side_effect=urllib.error.HTTPError(
                'https://example.test/chat/completions', 413, 'large', {}, io.BytesIO(b'Payload too large')))
            with self.assertRaises(GatewayError) as caught:
                transport.open('https://example.test/chat/completions', body)
            error = str(caught.exception)
            self.assertEqual(caught.exception.status, 413)
            self.assertIn('Payload too large', error)
            details = json.loads(error.split('; request_size=')[1])
            wire = transport.opener.open.call_args.args[0].data
            self.assertEqual(details['total_bytes'], len(wire))
            self.assertEqual(details['messages_bytes_including_images'], len(json.dumps(body['messages'], ensure_ascii=False).encode()))
            self.assertEqual(details['image_blocks_bytes_within_messages'], len(json.dumps(body['messages'][0]['content'][1], ensure_ascii=False).encode()))
            self.assertEqual(details['tool_definitions_bytes'], len(json.dumps(body['tools'], ensure_ascii=False).encode()))
            self.assertEqual(details['image_count'], 1)
            self.assertEqual(details['message_count'], 1)
            self.assertNotIn('PRIVATEIMAGE', error)
            self.assertNotIn('private_tool', error)
            self.assertNotIn('中文消息', error)

        # Exercise the final wire body at and above the byte boundary.
        limit = 4 * 1024 * 1024
        for proxy in (False, True):
            transport = Transport({'environment_proxy': proxy})
            transport.opener.open = Mock(return_value=object())
            for extra in (0, 1):
                large = json.loads(json.dumps(body))
                large['messages'].append({'role': 'tool', 'tool_call_id': 'call_1', 'content': 'keep result'})
                base = len(json.dumps(large, ensure_ascii=False).encode())
                large['messages'][0]['content'][0]['text'] += 'x' * (limit - base + extra)
                original = json.dumps(large, ensure_ascii=False)
                if extra:
                    with self.assertLogs('codeagent_gateway', level='WARNING') as logs:
                        transport.open('https://example.test/chat/completions', large)
                    self.assertEqual(len(logs.output), 1)
                    self.assertIn('images=1', logs.output[0])
                    self.assertNotIn('PRIVATEIMAGE', logs.output[0])
                else:
                    with self.assertNoLogs('codeagent_gateway', level='WARNING'):
                        transport.open('https://example.test/chat/completions', large)
                sent = json.loads(transport.opener.open.call_args.args[0].data)
                self.assertEqual(sent['messages'][0]['content'][1],
                                 {'type': 'text', 'text': ''} if extra else large['messages'][0]['content'][1])
                self.assertEqual(sent['messages'][0]['content'][0], large['messages'][0]['content'][0])
                self.assertEqual(sent['messages'][1], large['messages'][1])
                self.assertEqual(sent['tools'], large['tools'])
                self.assertEqual(json.dumps(large, ensure_ascii=False), original)
            # Other endpoints and oversized text-only requests stay untouched.
            for path, payload in (('/oauth/getToken', large),
                                  ('/chat/completions', {'messages': [{'role': 'user', 'content': 'x' * limit}]})):
                with self.assertNoLogs('codeagent_gateway', level='WARNING'):
                    transport.open('https://example.test' + path, payload)
                self.assertEqual(json.loads(transport.opener.open.call_args.args[0].data), payload)
