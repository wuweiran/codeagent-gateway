import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "reference"))
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from codeagent_gateway.backend import Backend
from codeagent_gateway.cli import initialize, main
from codeagent_gateway.protocols import parse_request
from codeagent_gateway.errors import GatewayError


class ModelsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'gateway.json'
        self.config = initialize(self.path)
        self.backend = Backend(self.config, self.path.parent)
        self.backend.w3.models = Mock(return_value={'data': [{'id': 'real-one'}, {'id': 'real-two'}]})

    def test_real_ids_listed_and_accepted_without_mapping(self):
        self.assertNotIn('models', self.config)
        self.assertEqual([m['id'] for m in self.backend.model_list()], ['real-one', 'real-two'])
        self.backend.w3.inference_base = Mock(return_value='https://example.test')
        self.backend.w3.headers = Mock(return_value={})
        self.backend.transport.open = Mock()
        for protocol, body in [('chat', {'messages': [{'role': 'user', 'content': 'hi'}]}),
                               ('messages', {'messages': [{'role': 'user', 'content': 'hi'}]}),
                               ('responses', {'input': 'hi'})]:
            self.backend.open_completion(parse_request(protocol, {'model': 'real-two', **body}))
            self.assertEqual(self.backend.transport.open.call_args.args[1]['model'], 'real-two')
            self.assertNotIn('max_tokens', self.backend.transport.open.call_args.args[1])
        self.backend.w3.models.return_value = {'data': [
            {'id': 'real-one', 'max_output_tokens': 65536},
            {'id': 'real-two', 'max_output_tokens': 102400}]}
        self.backend.discover()
        for protocol, body in [('messages', {'messages': [{'role': 'user', 'content': 'hi'}]}),
                               ('responses', {'input': 'hi'})]:
            for config_limit, client_limit, expected in ((None, None, 102400), (32768, None, 32768),
                                                         (32768, 8192, 8192)):
                with self.subTest(protocol=protocol, config=config_limit, client=client_limit):
                    self.backend.config['max_output_tokens'] = config_limit
                    raw = {'model': 'real-two', **body}
                    if client_limit is not None:
                        raw['max_tokens' if protocol == 'messages' else 'max_output_tokens'] = client_limit
                    self.backend.open_completion(parse_request(protocol, raw))
                    self.assertEqual(self.backend.transport.open.call_args.args[1]['max_tokens'], expected)
        self.backend.config.pop('max_output_tokens')
        self.backend.w3.resolve_model = Mock(return_value='real-one')
        self.backend.open_completion(parse_request('responses', {'model': 'real-two', 'input': 'hi'}))
        self.assertEqual(self.backend.transport.open.call_args.args[1]['max_tokens'], 65536)

    def test_login_lists_without_prompt_or_config_mutation(self):
        before = self.path.read_bytes()
        self.backend.w3.login = Mock()
        with patch('codeagent_gateway.cli.Backend', return_value=self.backend), patch('codeagent_gateway.cli.getpass.getpass', return_value=''), patch('builtins.input', side_effect=AssertionError('unexpected selection')), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['--config', str(self.path), 'login', '--account', 'user']), 0)
        self.assertIn('real-two', output.getvalue())
        self.assertEqual(self.path.read_bytes(), before)

    def test_refresh_updates_models_and_does_not_expose_aliases(self):
        self.backend.mapping = {'legacy': 'real-one'}
        self.backend.model_list()
        self.backend.w3.models.return_value = {'data': [{'id': 'new'}]}
        self.assertEqual([m['id'] for m in self.backend.model_list()], ['new'])
        with self.assertRaises(GatewayError):
            self.backend.open_completion(parse_request('responses', {'model': 'real-two', 'input': 'hi'}))

    def test_serve_without_mapping_or_prompt(self):
        fake_server = Mock()
        fake_server.server_port = 8787
        manager = Mock()
        manager.__enter__ = Mock(return_value=fake_server)
        manager.__exit__ = Mock(return_value=False)
        with patch('codeagent_gateway.cli.Backend', return_value=self.backend), patch('codeagent_gateway.cli.make_server', return_value=manager), patch('builtins.input', side_effect=AssertionError('unexpected prompt')), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(['--config', str(self.path), 'serve']), 0)
        fake_server.serve_forever.assert_called_once()
