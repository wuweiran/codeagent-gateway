"""Loopback-only HTTP gateway with a shared backend and no agent loop."""
import hmac
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .errors import GatewayError
from .protocols import parse_request
from .streaming import Output
from .chat import is_stream, stream_chunks, read_completion, completion_chunks

LOG = logging.getLogger('codeagent_gateway')
ROUTES = {'/v1/chat/completions': 'chat', '/v1/messages': 'messages', '/v1/responses': 'responses'}
MAX_BODY = 8 * 1024 * 1024


def make_server(backend, key, port=8787, max_concurrent=3):
    if not isinstance(key, str) or len(key) < 16:
        raise GatewayError('gateway_key must contain at least 16 characters')
    slots = threading.BoundedSemaphore(max_concurrent)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass  # Do not log headers, query strings, prompts or raw upstream errors.

        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def authorized(self):
            supplied = self.headers.get('Authorization', '')
            supplied = supplied[7:] if supplied.startswith('Bearer ') else self.headers.get('x-api-key', '')
            return hmac.compare_digest(supplied.encode(), key.encode())

        def respond(self, status, data, headers=None):
            raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            self.wfile.write(raw)

        def failure(self, error):
            self.respond(error.status, {'type': 'error', 'error': {'type': error.code, 'message': str(error), 'code': error.code, 'param': None}}, headers=error.headers)

        def do_GET(self):
            path = urlsplit(self.path).path
            try:
                if path == '/health':
                    return self.respond(200, {'status': 'ok'})
                if not self.authorized():
                    return self.failure(GatewayError('Invalid gateway API key', 401, 'authentication_error'))
                if path == '/v1/models':
                    data = backend.model_list()
                    # Include Anthropic model-list fields alongside OpenAI's object field.
                    for model in data:
                        model.update(type='model', display_name=model['id'], created_at='1970-01-01T00:00:00Z')
                    return self.respond(200, {'object': 'list', 'data': data, 'has_more': False,
                                             'first_id': data[0]['id'] if data else None, 'last_id': data[-1]['id'] if data else None})
                self.failure(GatewayError('Endpoint not supported', 404, 'not_found_error'))
            except GatewayError as error:
                self.failure(error)
            except (ConnectionError, TimeoutError):
                pass

        def do_POST(self):
            path = urlsplit(self.path).path
            protocol = ROUTES.get(path)
            started = time.monotonic()
            acquired, streaming, response = False, False, None
            try:
                if not self.authorized():
                    raise GatewayError('Invalid gateway API key', 401, 'authentication_error')
                if protocol is None:
                    raise GatewayError('Endpoint not supported', 404, 'not_found_error')
                if self.headers.get('Transfer-Encoding'):
                    raise GatewayError('Chunked request bodies are unsupported; send Content-Length')
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                except ValueError:
                    raise GatewayError('Invalid Content-Length') from None
                if not 0 < size <= MAX_BODY:
                    raise GatewayError('Request size must be between 1 byte and 8 MiB', 413)
                body = self.rfile.read(size)
                if len(body) != size:
                    raise GatewayError('Incomplete request body')
                try:
                    request = parse_request(protocol, json.loads(body))
                except (ValueError, KeyError, TypeError, AttributeError):
                    raise GatewayError('Malformed request; check message and tool fields') from None
                acquired = slots.acquire(blocking=False)
                if not acquired:
                    raise GatewayError('Gateway concurrency limit reached; retry later', 429, 'rate_limit_error')
                response = backend.open_completion(request)
                if protocol == 'chat':
                    count = request.body.get('n') or 1
                    if not request.stream:
                        self.respond(200, read_completion(response, count))
                        LOG.info('%s completed in %.2fs', path, time.monotonic() - started)
                        return
                    if is_stream(response):
                        source = stream_chunks(response, count)
                    else:
                        full = read_completion(response, count)
                        source = completion_chunks(full, (request.body.get('stream_options') or {}).get('include_usage', False))
                    first = next(source, None)
                    if first is None:
                        raise GatewayError('Upstream returned an empty stream', 502, 'upstream_error')
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    self.close_connection = True
                    streaming = True
                    self.sse(None, first)
                    for event in source:
                        self.sse(None, event)
                    self.wfile.write(b'data: [DONE]\n\n')
                    self.wfile.flush()
                    LOG.info('%s completed in %.2fs', path, time.monotonic() - started)
                    return
                source = backend.events(response)
                first = next(source, None)
                if first is None:
                    raise GatewayError('Upstream returned an empty stream', 502, 'upstream_error')
                def chunks():
                    yield first
                    yield from source
                output = Output(request)
                if request.stream:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    self.close_connection = True
                    streaming = True
                for kind, event in output.events(chunks()):
                    if streaming:
                        self.sse(kind, event)
                if not streaming:
                    self.respond(200, output.result)
                LOG.info('%s completed in %.2fs', path, time.monotonic() - started)
            except (ConnectionError, TimeoutError):
                LOG.info('%s client disconnected or timed out', path if protocol else 'unknown')
            except Exception as exc:
                error = exc if isinstance(exc, GatewayError) else GatewayError('Unexpected gateway error', 500, 'internal_error')
                LOG.warning('%s failed: %s (HTTP %s)', path if protocol else 'unknown', error.code, error.status)
                try:
                    if streaming:
                        self.sse(None if protocol == 'chat' else 'error', {'type': 'error', 'error': {'type': error.code, 'message': str(error), 'code': error.code, 'param': None}})
                    else:
                        self.failure(error)
                except (ConnectionError, TimeoutError):
                    pass
            finally:
                if response is not None:
                    response.close()
                if acquired:
                    slots.release()
                self.close_connection = True

        def sse(self, kind, value):
            prefix = f'event: {kind}\n' if kind else ''
            self.wfile.write((prefix + 'data: ' + json.dumps(value, ensure_ascii=False) + '\n\n').encode('utf-8'))
            self.wfile.flush()

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    return server
