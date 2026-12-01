"""Outbound HTTP and two small backend modes: OpenAI-compatible and W3."""
import json
import os
import ssl
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .errors import GatewayError, require
from .streaming import read_events


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Transport:
    def __init__(self, config):
        context = ssl.create_default_context(cafile=config.get('ca_file'))
        handlers = [NoRedirect(), urllib.request.HTTPSHandler(context=context)]
        if not config.get('environment_proxy', False):
            handlers.append(urllib.request.ProxyHandler({}))
        self.opener = urllib.request.build_opener(*handlers)
        self.timeout = config.get('timeout', 120)
        require(isinstance(self.timeout, (float, int)) and 0 < self.timeout <= 1800, 'timeout must be 1..1800 seconds')

    def open(self, url, body=None, headers=None, timeout=None):
        parsed = urlsplit(url)
        require(parsed.scheme in ('https', 'http') and parsed.hostname and not parsed.username and not parsed.password,
                'Invalid configured endpoint URL')
        request = urllib.request.Request(url, headers={'Content-Type': 'application/json', **(headers or {})},
                                         data=None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8'))
        try:
            return self.opener.open(request, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            # Do not expose raw upstream error bodies: they may contain tokens/prompts.
            raise GatewayError(f'Upstream HTTP {status}; check model, credentials and service permissions',
                               status if status in (400, 401, 403, 404, 429) else 502, 'upstream_error') from None
        except (OSError, urllib.error.URLError):
            raise GatewayError('Cannot reach upstream or request timed out; check network, proxy and CA configuration',
                               502, 'upstream_connection_error') from None

    def json(self, url, body=None, headers=None, timeout=None):
        with self.open(url, body, headers, timeout) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise GatewayError('Upstream JSON response too large', 502, 'upstream_error')
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError):
            raise GatewayError('Upstream did not return JSON', 502, 'upstream_error') from None


class Backend:
    def __init__(self, config, config_dir):
        self.config = config
        self.transport = Transport(config)
        self.w3 = None
        if config.get('backend', 'openai') == 'w3':
            from .w3 import W3Session
            self.w3 = W3Session(config['w3'], config_dir / 'session.json', self.transport)
        else:
            require(config.get('backend', 'openai') == 'openai', 'backend must be openai or w3')
        self.mapping = config.get('models', {})
        require(isinstance(self.mapping, dict) and all(isinstance(k, str) and isinstance(v, str) and k and v for k, v in self.mapping.items()),
                'models must map public aliases to actual model IDs')

    def headers(self):
        if self.w3:
            return self.w3.headers()
        name = self.config.get('api_key_env', 'CODEAGENT_UPSTREAM_KEY')
        token = os.environ.get(name)
        if not token:
            raise GatewayError(f'Set the {name} environment variable before starting the gateway', 503, 'credentials_missing')
        return {'Authorization': 'Bearer ' + token}

    def model_list(self):
        return [{'id': name, 'object': 'model', 'created': 0, 'owned_by': 'codeagent-gateway'} for name in self.mapping]

    def discover(self):
        if self.w3:
            return self.w3.models()
        return self.transport.json(self.config['base_url'].rstrip('/') + '/models', headers=self.headers())

    def open_completion(self, request):
        if request.model not in self.mapping:
            raise GatewayError('Unknown model alias; configure models or inspect /v1/models', 404, 'model_not_found')
        body = dict(request.body, model=self.mapping[request.model])
        body.setdefault('max_tokens', self.config.get('max_output_tokens', 4096))
        if self.w3:
            # The ZIP maps effort levels to an on/off flag. First release explicitly disables it.
            body['enable_thinking'] = False
            url = self.config['w3']['inference_base'].rstrip('/') + '/api/v2/chat/completions'
        else:
            url = self.config['base_url'].rstrip('/') + '/chat/completions'
        response = self.transport.open(url, body, self.headers())
        return response

    @staticmethod
    def events(response):
        try:
            yield from read_events(response)
        except GatewayError:
            raise
        except (OSError, ValueError, UnicodeError, TypeError, KeyError):
            raise GatewayError('Upstream stream was interrupted or malformed', 502, 'upstream_error') from None
