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
