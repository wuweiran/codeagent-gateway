"""Bounded HTTP/1.1 idle pool for direct inference, with exclusive connection leases."""
import select
import threading
import time

from .lifecycle import current_control


class ConnectionPool:
    def __init__(self):
        self.lock = threading.Lock()
        self.idle = []
        self.closed = False

    def take(self, key, factory):
        with self.lock:
            kept, chosen = [], None
            for origin, created, conn in self.idle:
                stale = time.monotonic() - created > 30 or conn.sock is None
                if not stale:
                    try:
                        stale = bool(select.select([conn.sock], [], [], 0)[0])
                    except (OSError, ValueError):
                        stale = True
                if stale or self.closed:
                    conn.close()
                elif origin == key and chosen is None:
                    chosen = conn
                else:
                    kept.append((origin, created, conn))
            self.idle = kept
        return chosen or factory()

    def put(self, key, conn):
        with self.lock:
            if self.closed or len(self.idle) >= 12 or sum(k == key for k, _, _ in self.idle) >= 3:
                conn.close()
            else:
                self.idle.append((key, time.monotonic(), conn))

    def close(self):
        with self.lock:
            self.closed = True
            for _, _, conn in self.idle:
                conn.close()
            self.idle.clear()

    def open(self, req, factory):
        key = (req.type, req.host)
        conn = self.take(key, factory)
        control = current_control()
        try:
            if control:
                control.check()
            conn.timeout = req.timeout
            if conn.sock is not None:
                conn.sock.settimeout(req.timeout)
                if control:
                    control.track(conn.sock)
            headers = dict(req.unredirected_hdrs)
            headers.update(req.headers)
            headers = {k: v for k, v in headers.items() if k.lower() != 'connection'}
            conn.request(req.get_method(), req.selector, req.data, headers)
            response = conn.getresponse()
            return PooledResponse(response, conn, self, key, control, req.full_url)
        except BaseException:
            if control and conn.sock is not None:
                control.untrack(conn.sock)
            conn.close()
            raise


class PooledResponse:
    def __init__(self, raw, conn, pool, key, control, url):
        self.raw, self.conn, self.pool, self.key = raw, conn, pool, key
        self.control, self.url = control, url
        self.headers, self.code, self.msg = raw.headers, raw.status, raw.reason
        self.sock = conn.sock
        self.failed = self.closed = False

    def __getattr__(self, name):
        return getattr(self.raw, name)

    def info(self):
        return self.headers

    def geturl(self):
        return self.url

    def read(self, *args):
        return self._read('read', *args)

    def readline(self, *args):
        return self._read('readline', *args)

    def _read(self, method, *args):
        try:
            if self.control:
                self.control.check()
            return getattr(self.raw, method)(*args)
        except BaseException:
            self.failed = True
            raise

    def finish_stream(self):
        # [DONE] can precede the terminating HTTP chunk. Give framing a short,
        # bounded chance to finish; do not drain arbitrary data or wait indefinitely.
        if self.raw.isclosed() or self.raw.will_close or self.sock is None:
            return
        timeout = self.sock.gettimeout()
        try:
            self.sock.settimeout(min(timeout, 0.2) if timeout is not None else 0.2)
            if self.read(1):
                self.failed = True
        except (OSError, ValueError):
            self.failed = True
        finally:
            try:
                self.sock.settimeout(timeout)
            except OSError:
                self.failed = True

    def close(self):
        if self.closed:
            return
        self.closed = True
        reusable = (not self.failed and self.raw.isclosed() and self.raw.length in (None, 0)
                    and not self.raw.will_close and self.conn.sock is not None)
        if self.control:
            reusable = self.control.untrack(self.sock) and reusable
        self.raw.close()
        if reusable:
            self.pool.put(self.key, self.conn)
        else:
            self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
