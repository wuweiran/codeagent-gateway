"""Loopback-only HTTP gateway with a shared backend and no agent loop."""
import json
import logging
import queue
import select
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .console import error_text
from .errors import GatewayError
from .protocols import parse_request
from .lifecycle import ResponsePump
from .tracing import session_id
from .messages import error_body, estimate_input_tokens

LOG = logging.getLogger('codeagent_gateway')
ROUTES = {'/v1/chat/completions': 'chat', '/v1/messages': 'messages', '/v1/responses': 'responses', '/v1/messages/count_tokens': 'count_tokens'}
MAX_BODY = 8 * 1024 * 1024


def make_server(backend, key=None, port=8787, max_concurrent=3):
    # Legacy key argument is ignored; loopback clients may use any key or none.
    slots = threading.BoundedSemaphore(max_concurrent)
    request_timeout = getattr(backend, 'config', {}).get('request_timeout', 600)
    if type(request_timeout) not in (int, float) or not 0 < request_timeout <= 86400:
        raise GatewayError('request_timeout 应为 0–86400 秒之间的正数')

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass  # Do not log headers, query strings, prompts or raw upstream errors.

        def stage(self, message, *args):
            LOG.debug('[%s] ' + message, self.request_id, *args)

        def setup(self):
            super().setup()
            self.request_id = uuid.uuid4().hex[:8]
            self.connection.settimeout(30)
            self.stage('TCP connection accepted; waiting for HTTP request headers')

        def respond(self, status, data, headers=None):
            raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.stage('sending HTTP %s JSON response (%s bytes)', status, len(raw))
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            self.wfile.write(raw)
            self.wfile.flush()
            self.stage('HTTP %s response sent', status)

        def failure(self, error):
            if urlsplit(self.path).path in ('/v1/messages', '/v1/messages/count_tokens'):
                return self.respond(error.status, error_body(error), headers=error.headers)
            self.respond(error.status, {'type': 'error', 'error': {'type': error.code, 'message': str(error), 'code': error.code, 'param': None}}, headers=error.headers)

        def do_GET(self):
            path = urlsplit(self.path).path
            self.stage('received GET %s', path if path in ('/health', '/v1/models', '/codex/models') else '<unsupported route>')
            try:
                if path == '/health':
                    return self.respond(200, {'status': 'ok'})
                if path == '/codex/models':
                    from .codex_catalog import catalog
                    self.stage('fetching Codex model catalog')
                    return self.respond(200, catalog(backend.model_list()))
                if path == '/v1/models':
                    self.stage('fetching upstream model catalog')
                    data = backend.model_list()
                    # Include Anthropic model-list fields alongside OpenAI's object field.
                    for model in data:
                        for field in ('modalities', 'vision'):
                            model.pop(field, None)
                        model.update(type='model', display_name=model['id'], created_at='1970-01-01T00:00:00Z')
                    return self.respond(200, {'object': 'list', 'data': data, 'has_more': False,
                                             'first_id': data[0]['id'] if data else None, 'last_id': data[-1]['id'] if data else None})
                self.failure(GatewayError('Endpoint not supported', 404, 'not_found_error'))
            except GatewayError as error:
                self.failure(error)
            except (ConnectionError, TimeoutError):
                self.stage('client disconnected or timed out during GET')

        def do_POST(self):
            path = urlsplit(self.path).path
            protocol = ROUTES.get(path)
            started = time.monotonic()
            LOG.info('[%s] 收到请求 POST %s', self.request_id, path if protocol else '<unsupported route>')
            acquired, streaming, pump = False, False, None
            response_state, response_sequence = None, 0
            try:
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
                self.stage('reading request body (%s bytes)', size)
                body = self.rfile.read(size)
                if len(body) != size:
                    raise GatewayError('Incomplete request body')
                try:
                    raw = json.loads(body)
                    if protocol == 'count_tokens':
                        count = estimate_input_tokens(raw)
                        LOG.info('[%s] token 本地估算=%s（非模型精确计数；仅供上下文规划）', self.request_id, count)
                        self.respond(200, {'input_tokens': count}, headers={'X-CodeAgent-Token-Count': 'estimated-text-utf8-v1'})
                        return
                    request = parse_request(protocol, raw)
                    request.context['session_id'] = session_id(self.headers, raw if protocol == 'messages' else None)
                except (ValueError, KeyError, TypeError, AttributeError):
                    raise GatewayError('Malformed request; check message and tool fields') from None
                self.stage('request parsed; stream=%s; checking concurrency limit', request.stream)
                acquired = slots.acquire(blocking=False)
                if not acquired:
                    raise GatewayError('Gateway concurrency limit reached; retry later', 429, 'rate_limit_error')
                pump = ResponsePump(backend, request, slots.release)
                acquired = False  # Worker releases the slot only after its upstream I/O has stopped.
                waiting_since = time.monotonic()
                last_notice = waiting_since
                last_write = waiting_since
                while True:
                    now = time.monotonic()
                    if now - started >= request_timeout:
                        raise GatewayError('请求等待超过总时限，请稍后重试', 504, 'request_timeout')
                    # Check only after consuming the entire request body. Never consume client bytes.
                    readable, _, _ = select.select([self.connection], [], [], 0)
                    if readable and self.connection.recv(1, socket.MSG_PEEK) == b'':
                        raise ConnectionAbortedError('Client disconnected')
                    try:
                        kind, value = pump.queue.get(timeout=0.25)
                    except queue.Empty:
                        if now - last_notice >= 30:
                            LOG.info('[%s] 正在等待上游响应 | 已等待 %.0fs', self.request_id, now - waiting_since)
                            last_notice = now
                        if streaming and now - last_write >= 15:
                            self.wfile.write(b': keep-alive\n\n')
                            self.wfile.flush()
                            last_write = now
                        continue
                    waiting_since = last_notice = time.monotonic()
                    if kind == 'error':
                        raise value
                    if kind == 'done':
                        LOG.info('[%s] 完成 | 模型=%r | %.2fs', self.request_id, request.model, time.monotonic() - started)
                        break
                    if kind == 'json':
                        self.respond(200, value)
                    elif kind == 'event':
                        if not streaming:
                            self.send_response(200)
                            self.send_header('Content-Type', 'text/event-stream')
                            self.send_header('Cache-Control', 'no-cache')
                            self.send_header('Connection', 'close')
                            self.end_headers()
                            self.close_connection = True
                            streaming = True
                        if protocol == 'responses':
                            event = value[1]
                            response_sequence = event.get('sequence_number', response_sequence) + 1
                            if event.get('type') == 'response.created':
                                response_state = dict(event['response'])
                        self.sse(*value)
                    elif kind == 'chat_done':
                        self.wfile.write(b'data: [DONE]\n\n')
                        self.wfile.flush()
                    last_write = time.monotonic()
                    if kind in ('json', 'chat_done'):
                        LOG.info('[%s] 完成 | 模型=%r | %.2fs', self.request_id, request.model, time.monotonic() - started)
                        break
            except (ConnectionError, TimeoutError):
                LOG.warning('[%s] 客户端已断开或请求超时 | %.2fs', self.request_id, time.monotonic() - started)
            except Exception as exc:
                if pump is not None:
                    pump.control.cancel()
                error = exc if isinstance(exc, GatewayError) else GatewayError('Unexpected gateway error', 500, 'internal_error')
                LOG.error('[%s] HTTP %s | %s | %.2fs', self.request_id, error.status, error_text(error), time.monotonic() - started)
                try:
                    if streaming and protocol == 'responses':
                        failed = dict(response_state or {}, status='failed', output=[],
                                      error={'code': error.code, 'message': str(error)}, incomplete_details=None)
                        self.sse('response.failed', {'type': 'response.failed', 'sequence_number': response_sequence, 'response': failed})
                    elif streaming:
                        self.sse(None if protocol == 'chat' else 'error', error_body(error) if protocol == 'messages' else
                                 {'type': 'error', 'error': {'type': error.code, 'message': str(error), 'code': error.code, 'param': None}})
                    else:
                        self.failure(error)
                except (ConnectionError, TimeoutError):
                    pass
            finally:
                if pump is not None:
                    pump.control.cancel()
                if acquired:
                    slots.release()
                self.close_connection = True

        def sse(self, kind, value):
            prefix = f'event: {kind}\n' if kind else ''
            self.wfile.write((prefix + 'data: ' + json.dumps(value, ensure_ascii=False) + '\n\n').encode('utf-8'))
            self.wfile.flush()

    class GatewayServer(ThreadingHTTPServer):
        def server_close(self):
            super().server_close()
            transport = getattr(backend, 'transport', None)
            if transport is not None:
                transport.close()

    server = GatewayServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    return server
