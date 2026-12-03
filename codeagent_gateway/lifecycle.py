"""Per-request cancellation and bounded delivery from blocking upstream I/O."""
import queue
import socket
import threading

from .errors import GatewayError

_local = threading.local()


def current_control():
    return getattr(_local, 'control', None)


class RequestControl:
    def __init__(self):
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.sockets = set()

    def check(self):
        if self.cancelled.is_set():
            raise ConnectionAbortedError('Request cancelled')

    def track(self, sock):
        with self.lock:
            self.check()
            self.sockets.add(sock)

    def cancel(self):
        with self.lock:
            self.cancelled.set()
            for sock in self.sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


class ResponsePump:
    def __init__(self, backend, request, release):
        self.control = RequestControl()
        self.queue = queue.Queue(maxsize=8)
        self.thread = threading.Thread(target=self.run, args=(backend, request, release), daemon=True)
        self.thread.start()

    def put(self, kind, value):
        while not self.control.cancelled.is_set():
            try:
                self.queue.put((kind, value), timeout=0.2)
                return
            except queue.Full:
                pass
        self.control.check()

    def run(self, backend, request, release):
        from .chat import is_stream, stream_chunks, read_completion, completion_chunks
        from .streaming import Output, read_events
        response = None
        _local.control = self.control
        try:
            self.control.check()
            if request.protocol == 'messages':
                from .context import compact
                if compact(backend, request):
                    from .messages import MessagesOutput
                    request.context['paused'] = True
                    output = MessagesOutput(request)
                    for kind, event in output.events([{'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}]):
                        if request.stream:
                            self.put('event', (kind, event))
                    if not request.stream:
                        self.put('json', output.result)
                    self.put('done', None)
                    return
            response = backend.open_completion(request)
            self.control.check()
            if request.protocol == 'chat':
                count = request.body.get('n') or 1
                if not request.stream:
                    self.put('json', read_completion(response, count))
                else:
                    source = (stream_chunks(response, count) if is_stream(response) else
                              completion_chunks(read_completion(response, count),
                                                (request.body.get('stream_options') or {}).get('include_usage', False)))
                    for event in source:
                        self.put('event', (None, event))
                    self.put('chat_done', None)
            else:
                source = read_events(response, require_done=True) if request.protocol == 'messages' else backend.events(response)
                first = next(source, None)
                if first is None:
                    raise GatewayError('Upstream returned an empty stream', 502, 'upstream_error')
                def chunks():
                    yield first
                    yield from source
                output = Output(request)
                for kind, event in output.events(chunks()):
                    if request.stream:
                        self.put('event', (kind, event))
                if not request.stream:
                    self.put('json', output.result)
            self.put('done', None)
        except Exception as error:
            if request.protocol == 'messages' and isinstance(error, (ValueError, TypeError, KeyError, AttributeError)):
                error = GatewayError('Malformed upstream Messages conversion input', 502, 'upstream_protocol_error')
            if not self.control.cancelled.is_set():
                try:
                    self.put('error', error)
                except ConnectionAbortedError:
                    pass
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                _local.control = None
                release()
