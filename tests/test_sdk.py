import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "reference"))
"""Optional official-client checks; install tests/requirements-sdk.txt to run."""
import unittest
import test_chat as fixtures

try:
    from openai import OpenAI, DefaultHttpxClient, RateLimitError, APIError
except ImportError:
    OpenAI = None


@unittest.skipIf(OpenAI is None, 'Optional OpenAI SDK is not installed')
class SDKTests(unittest.TestCase):
    setUpClass = classmethod(fixtures.ChatHTTPTests.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.ChatHTTPTests.tearDownClass.__func__)

    def setUp(self):
        fixtures.ChatHTTPTests.setUp(self)
        self.sdk = OpenAI(base_url=f'http://127.0.0.1:{self.gateway.server_port}/v1', api_key=fixtures.KEY,
                          max_retries=0, http_client=DefaultHttpxClient(trust_env=False))
        self.addCleanup(self.sdk.close)

    def test_native_completion_and_usage(self):
        result = self.sdk.chat.completions.create(model='real', messages=[{'role': 'user', 'content': 'hello'}])
        self.assertEqual(result.id, 'chatcmpl-original')
        self.assertEqual(result.choices[0].message.refusal, 'No')
        self.assertEqual(result.choices[0].message.reasoning_content, 'thought')
        self.assertEqual(result.usage.completion_tokens_details.reasoning_tokens, 2)

    def test_stream_tool_fragments(self):
        self.up.content_type = 'text/event-stream'
        self.up.payload = [fixtures.event({'role': 'assistant', 'tool_calls': [
            {'index': 0, 'id': 'c', 'type': 'function', 'function': {'name': 'read', 'arguments': '{'}}]}),
            fixtures.event({'tool_calls': [{'index': 0, 'function': {'arguments': '"path":"a"}'}}]}, 'tool_calls')]
        with self.sdk.chat.completions.create(model='real', messages=[{'role': 'user', 'content': 'hello'}], stream=True) as stream:
            chunks = list(stream)
        self.assertEqual(chunks[0].choices[0].delta.tool_calls[0].function.arguments, '{')
        self.assertEqual(chunks[-1].choices[0].finish_reason, 'tool_calls')

    def test_rate_limit_exception(self):
        self.up.status = 429
        with self.assertRaises(RateLimitError) as caught:
            self.sdk.chat.completions.create(model='real', messages=[{'role': 'user', 'content': 'hello'}])
        self.assertEqual(caught.exception.response.headers['retry-after'], '7')

    def test_stream_error_raises_in_sdk(self):
        self.up.content_type = 'text/event-stream'
        self.up.payload = [fixtures.event({'content': 'partial'}), {'error': {'message': 'secret'}}]
        with self.sdk.chat.completions.create(model='real', messages=[{'role': 'user', 'content': 'hello'}], stream=True) as stream:
            with self.assertRaises(APIError):
                list(stream)
