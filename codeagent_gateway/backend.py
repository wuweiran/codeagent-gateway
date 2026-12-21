"""Outbound HTTP and the built-in CodeAgent service."""
import json
import logging
import threading
import time
import uuid
from email.utils import parsedate_to_datetime
import http.cookiejar
import http.client
import ssl
import socket
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .errors import GatewayError, require
from .diagnostics import token_error_summary, upstream_error_summary, request_size_summary
from .streaming import read_events
from .defaults import w3_config
from .w3 import W3Session
from .lifecycle import current_control
from .connections import ConnectionPool
from .tracing import request_kind


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class CancellableConnection:
    def connect(self):
        control = current_control()
        if control:
            control.check()
        super().connect()
        if control:
            try:
                control.track(self.sock)
            except ConnectionAbortedError:
                self.close()
                raise

    def send(self, data):
        control = current_control()
        if control:
            control.check()
        return super().send(data)


class HTTPConnection(CancellableConnection, http.client.HTTPConnection):
    pass


class HTTPSConnection(CancellableConnection, http.client.HTTPSConnection):
    pass


class HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, pool=None):
        super().__init__()
        self.pool = pool

    def http_open(self, request):
        if self.pool and request.selector.split('?')[0].endswith('/chat/completions') and not request.has_proxy():
            return self.pool.open(request, lambda: HTTPConnection(request.host, timeout=request.timeout))
        return self.do_open(HTTPConnection, request)


class HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, context=None, pool=None):
        super().__init__(context=context)
        self.pool = pool

    def https_open(self, request):
        if self.pool and request.selector.split('?')[0].endswith('/chat/completions') and not request.has_proxy():
            return self.pool.open(request, lambda: HTTPSConnection(request.host, timeout=request.timeout, context=self._context))
        return self.do_open(HTTPSConnection, request, context=self._context)


class Transport:
    def __init__(self, config):
        context = self.tls = ssl.create_default_context(cafile=config.get('ca_file'))
        self.environment_proxy = config.get('environment_proxy', False)
        self.cookies = http.cookiejar.CookieJar()
        self.pool = ConnectionPool()
        pool = None if self.environment_proxy else self.pool
        handlers = [NoRedirect(), urllib.request.HTTPCookieProcessor(self.cookies), HTTPHandler(pool), HTTPSHandler(context=context, pool=pool)]
        if not config.get('environment_proxy', False):
            handlers.append(urllib.request.ProxyHandler({}))
        self.opener = urllib.request.build_opener(*handlers)
        self.timeout = config.get('timeout', 120)
        require(isinstance(self.timeout, (float, int)) and 0 < self.timeout <= 1800, 'timeout must be 1..1800 seconds')

    def close(self):
        self.pool.close()

    def open(self, url, body=None, headers=None, timeout=None):
        control = current_control()
        if control:
            control.check()
        parsed = urlsplit(url)
        require(parsed.scheme in ('https', 'http') and parsed.hostname and not parsed.username and not parsed.password,
                'Invalid configured endpoint URL')
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
        if (data is not None and len(data) > 4 * 1024 * 1024
                and parsed.path.endswith('/chat/completions') and isinstance(body, dict)):
            # Empty text is valid chat content; an empty image URL is not.
            # Copy only changed messages so the client's history remains intact.
            messages = body.get('messages')
            cleared = 0
            if isinstance(messages, list):
                messages = list(messages)
                for index, message in enumerate(messages):
                    if not isinstance(message, dict) or not isinstance(message.get('content'), list):
                        continue
                    parts = []
                    for part in message['content']:
                        if isinstance(part, dict) and part.get('type') in ('image_url', 'input_image', 'image'):
                            parts.append({'type': 'text', 'text': ''})
                            cleared += 1
                        else:
                            parts.append(part)
                    messages[index] = dict(message, content=parts)
            if cleared:
                before = len(data)
                body = dict(body, messages=messages)
                data = json.dumps(body, ensure_ascii=False).encode('utf-8')
                logging.getLogger('codeagent_gateway').warning(
                    '上游请求超过 4 MiB，已清空图片内容 | images=%d | bytes=%d -> %d',
                    cleared, before, len(data))
        request = urllib.request.Request(url, headers={'Content-Type': 'application/json', **(headers or {})},
                                         data=data)
        try:
            return self.opener.open(request, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as error:
            status = error.code
            retry = error.headers.get('Retry-After', '')
            switch_model = error.headers.get('need-switch-model', '').strip().lower() in ('true', '1')
            delay = None
            try:
                delay = float(retry) if retry.isdecimal() else parsedate_to_datetime(retry).timestamp() - time.time()
                delay = max(0, delay)
            except (ValueError, TypeError, OverflowError):
                pass
            retry_headers = {'Retry-After': retry} if retry.isascii() and retry.isdecimal() and len(retry) <= 6 else {}
            diagnostic = None
            if parsed.path.endswith('/oauth/getToken'):
                try:
                    raw = error.read(65537)
                    diagnostic = token_error_summary(raw, body, headers) if len(raw) <= 65536 else 'Error response too large (body omitted).'
                except (OSError, ValueError):
                    diagnostic = 'Could not read token endpoint error details.'
            elif parsed.path.endswith('/chat/completions'):
                try:
                    raw = error.read(65537)
                    diagnostic = upstream_error_summary(raw[:65536])
                    if len(raw) > 65536:
                        diagnostic = (diagnostic or '') + ' [error body truncated at 64 KiB]'
                except (OSError, ValueError):
                    pass
            error.close()
            # Inference errors retain raw details; authentication diagnostics remain separate.
            failure = GatewayError(f'Upstream HTTP {status}; check model, credentials and service permissions',
                                   status if 400 <= status <= 599 else 502, 'upstream_error', headers=retry_headers)
            if diagnostic and parsed.path.endswith('/chat/completions'):
                failure.args = (f'Upstream HTTP {status}: {diagnostic}',)
            if status == 413 and parsed.path.endswith('/chat/completions') and isinstance(body, dict):
                failure.args = (str(failure) + '; request_size=' + request_size_summary(body, len(request.data or b'')),)
            if switch_model:
                failure.args = (str(failure) + '; service requests a different model',)
                failure.code = 'model_unavailable'
            elif status == 499:
                failure.args = ('Upstream cancelled the request (HTTP 499)',)
                failure.code = 'upstream_cancelled'
            failure.retry_delay = delay
            failure.no_retry = switch_model
            failure.diagnostic = diagnostic if parsed.path.endswith('/oauth/getToken') else None
            raise failure from None
        except (OSError, urllib.error.URLError, http.client.HTTPException) as error:
            reason = getattr(error, 'reason', error)
            category = ('TLS/certificate failure' if isinstance(reason, ssl.SSLError) else
                        'DNS lookup failure' if isinstance(reason, socket.gaierror) else
                        'network timeout' if isinstance(reason, TimeoutError) else
                        'connection refused' if isinstance(reason, ConnectionRefusedError) else
                        'network connection failure')
            raise GatewayError(f'{category}; no usable HTTP response. Check network, proxy and CA configuration',
                               502, 'upstream_connection_error') from None

    def authorization(self, url, body, headers, allowed):
        from .password_login import origin
        require(origin(url) in allowed, 'Unconfigured authorization destination')
        class Redirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, response_headers, newurl):
                require(origin(newurl) in allowed, 'Authorization redirected to an unconfigured service')
                redirected = super().redirect_request(req, fp, code, msg, response_headers, newurl)
                if redirected and origin(newurl) != origin(req.full_url):
                    for name in ('Cookie', 'Authorization', 'X-auth-token'):
                        redirected.remove_header(name)
                return redirected
        handlers = [Redirect(), HTTPHandler(), HTTPSHandler(context=self.tls),
                    urllib.request.HTTPCookieProcessor(self.cookies)]
        if not self.environment_proxy:
            handlers.append(urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        try:
            return opener.open(urllib.request.Request(url, data=body, headers=headers), timeout=20)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            raise GatewayError(f'W3 [authorize] HTTP {status}', status, 'w3_authorize_error') from None
        except (OSError, urllib.error.URLError):
            raise GatewayError('W3 [authorize] Connection failed; check network and certificates', 502, 'w3_authorize_error') from None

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
        require(config.get('backend', 'w3') == 'w3', 'Only CodeAgent is supported; recreate legacy OpenAI configuration with init')
        self.w3 = W3Session(w3_config(config), config_dir / 'session.json', self.transport)
        self.catalog = None
        self.model_metadata = {}
        self.catalog_checked = 0
        self.catalog_lock = threading.RLock()
        self.mapping = dict(config.get('models', {}))
        require(isinstance(self.mapping, dict) and all(isinstance(k, str) and isinstance(v, str) and k and v for k, v in self.mapping.items()),
                'models must map public aliases to actual model IDs')

    def headers(self):
        return self.w3.headers()

    def model_list(self):
        catalog = self.discover()['data']
        rows = {row['id']: row for row in catalog}
        return [dict(row, object='model', created=0, owned_by='codeagent-gateway') for row in rows.values()]

    def discover(self):
        with self.catalog_lock:
            result = self.w3.models()
            self.model_metadata = {row['id']: row for row in result['data']}
            self.catalog = set(self.model_metadata)
            self.catalog_checked = time.monotonic()
            return result

    def open_completion(self, request):
        with self.catalog_lock:
            if self.catalog is not None and time.monotonic() - self.catalog_checked >= 300:
                self.discover()
        if request.model in self.mapping:
            model = self.mapping[request.model]
        else:
            if self.catalog is None:
                self.discover()
            if request.model not in self.catalog:
                # Quote/escape the requested ID so whitespace, Unicode lookalikes,
                # and client-side model overrides are visible without logging input.
                requested = json.dumps(request.model[:256], ensure_ascii=True)
                raise GatewayError(f'Unknown model {requested}; refresh /v1/models or run models', 404, 'model_not_found')
            model = request.model
        entry_model = model
        model = self.w3.resolve_model(model)
        defaults = self.w3.model_defaults(entry_model, model)
        body = dict(request.body, model=model)
        if request.protocol != 'chat':
            if not any(body.get(key) is not None for key in ('max_tokens', 'max_completion_tokens')):
                limit = self.config.get('max_output_tokens')
                if limit is None:
                    # Auto entry and resolved target may both publish constraints.
                    limits = [self.model_metadata.get(name, {}).get('max_output_tokens')
                              for name in (entry_model, model)]
                    limits = [value for value in limits if type(value) is int and value > 0]
                    limit = min(limits) if limits else None
                if limit is not None:
                    body['max_tokens'] = limit
            body.setdefault('enable_thinking', False)
        else:
            if 'max_output_tokens' in self.config and not any(body.get(k) is not None for k in ('max_tokens', 'max_completion_tokens')):
                body['max_tokens'] = self.config['max_output_tokens']
        # Catalog parameters are generation defaults, never a source of conversation
        # data, tool definitions, routing or transport settings.
        for key in ('model', 'messages', 'stream', 'stream_options', 'tools', 'tool_choice',
                    'parallel_tool_calls', 'functions', 'function_call', 'store', 'user',
                    'metadata', 'n'):
            defaults.pop(key, None)
        thinking_keys = ('enable_thinking', 'thinking', 'chat_template_kwargs', 'reasoning')
        if any(key in body for key in thinking_keys):
            for key in thinking_keys:
                defaults.pop(key, None)
        if any(key in body for key in ('max_tokens', 'max_completion_tokens')):
            defaults.pop('max_tokens', None)
            defaults.pop('max_completion_tokens', None)
        body = {**defaults, **body}
        # Explicit native thinking controls win over the generic effort alias.
        # Unlike the old Umeko UI, an omitted setting does not mean "off".
        if 'reasoning_effort' in body:
            effort = body['reasoning_effort']
            if not any(key in body for key in thinking_keys) and effort is not None:
                body['enable_thinking'] = bool(effort) and str(effort).strip().casefold() not in ('', 'none', 'off', '无')
        # Some catalog models reject enable_thinking=false, including title
        # requests where Messages supplies its default disabled setting.
        if self.w3.requires_thinking(entry_model, model):
            body['enable_thinking'] = True
        if body.get('tools') and body.get('stream'):
            body.setdefault('tool_stream', True)
        # Keep only final wire limits for error diagnostics, after defaults merge.
        request.context['upstream_output_limits'] = {
            key: body[key] for key in ('max_tokens', 'max_completion_tokens') if key in body}
        headers = self.headers()
        headers.pop('x-innercc-request-kind', None)
        headers['x-codeagent-request-kind'] = request_kind(body)
        headers['x-snap-traceid'] = str(uuid.uuid4())
        if request.context.get('session_id'):
            headers['X-session-id'] = request.context['session_id']
        url = self.w3.completion_url(entry_model, model)
        for attempt in range(3):
            headers['x-snap-span-id'] = uuid.uuid4().hex[:16]
            try:
                return self.transport.open(url, body, headers)
            except GatewayError as error:
                # Retry explicit transient HTTP errors only, never ambiguous network
                # failures or a stream whose response headers have already arrived.
                if attempt == 2 or error.code != 'upstream_error' or error.status not in (429, 500, 502, 503, 504) or getattr(error, 'no_retry', False):
                    raise
                delay = getattr(error, 'retry_delay', None)
                delay = 2 ** attempt if delay is None else delay
                if delay > 30:
                    raise
                logging.getLogger(__name__).warning('上游 HTTP %s，%.1f 秒后重试（%s/2）', error.status, delay, attempt + 1)
                control = current_control()
                if control:
                    control.cancelled.wait(delay)
                    control.check()
                else:
                    time.sleep(delay)

    @staticmethod
    def events(response):
        try:
            yield from read_events(response)
        except GatewayError:
            raise
        except (OSError, ValueError, UnicodeError, TypeError, KeyError):
            raise GatewayError('Upstream stream was interrupted or malformed', 502, 'upstream_error') from None
