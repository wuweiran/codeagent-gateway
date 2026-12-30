"""Run the existing HTTP contract tests against the Rust executable and local TLS upstream."""
import base64
import json
import os
from pathlib import Path
import socket
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import types
import urllib.request
from http.server import ThreadingHTTPServer


def setup(cls, handler, chat=False):
    cls.temp = tempfile.TemporaryDirectory()
    root = Path(cls.temp.name)
    cls.client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    rows = getattr(cls, 'catalog_rows', [{'model_alias': 'real' if chat else 'actual', 'model_parameters': {}}])
    cls.root = root
    cls.refreshes = []
    cls.discovery_calls = 0
    cls.backend = types.SimpleNamespace(
        w3=types.SimpleNamespace(models=lambda: {'data': rows}), model_metadata={},
        transport=types.SimpleNamespace(cookies=types.SimpleNamespace(clear=lambda: None)))
    class TLSUpstream(handler):
        def do_POST(self):
            if self.path == '/oauth/refreshToken':
                cls.refreshes.append(dict(self.headers))
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                data = json.dumps({'data': {'access_token': 'refreshed', 'expires_in': 3600}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            return super().do_POST()
        def do_GET(self):
            if self.path == ('/service/v1/agent-center/agents/useragents?show_plugin=true'
                             '&is_primary_agent=true&supported_client=CodeAgentCLI'):
                cls.discovery_calls += 1
                payload = {'total': 2, 'agents': [
                    {'alias': {'alias_en_us': 'Other'}, 'agent_id': 'unused'},
                    {'alias': {'alias_en_us': 'CodeAgentCLI'}, 'alias_en_us': None,
                     'agent_id': 'fixture&test'}]}
            elif self.path == '/service/v1/agent-center/agents/detail?agent_id=fixture%26test&include_busy_idle_info=true':
                cls.catalog_path = self.path
                payload = {'gpts': {'models': cls.backend.w3.models()['data']}}
            else:
                self.send_error(404)
                return
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    upstream = ThreadingHTTPServer(('127.0.0.1', 0), TLSUpstream)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    fixtures = Path(__file__).parent / 'fixtures'
    tls.load_cert_chain(fixtures / 'localhost-cert.pem', fixtures / 'localhost-key.pem')
    upstream.socket = tls.wrap_socket(upstream.socket, server_side=True)
    upstream.calls = []
    upstream.mode = 'text'
    cls.up = cls.upstream = upstream
    cls.upthread = threading.Thread(target=upstream.serve_forever, daemon=True)
    cls.upthread.start()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    cls.gateway = types.SimpleNamespace(server_port=port)
    cls.base = f'http://127.0.0.1:{port}'
    base = f'https://127.0.0.1:{upstream.server_port}'
    config = {'region': 'yellow', 'port': port, 'ca_file': str((fixtures / 'localhost-cert.pem').resolve()),
              'w3': {'api_base': base, 'auth_base': base, 'inference_base': base}}
    config['w3']['promptcenter_base'] = base + '/service'
    if getattr(cls, 'agent_id', None):
        config['w3']['agent_id'] = cls.agent_id
    if not chat:
        config['models'] = {'public': 'actual'}
    config_path = root / ('gateway.toml' if getattr(cls, 'toml_config', False) else 'gateway.json')
    if config_path.suffix == '.toml':
        lines = [f'{k} = {json.dumps(v)}' for k, v in config.items() if not isinstance(v, dict)]
        for k, table in config.items():
            if isinstance(table, dict):
                lines.append(f'[{k}]')
                lines.extend(f'{name} = {json.dumps(value)}' for name, value in table.items())
        config_path.write_text('\n'.join(lines), encoding='utf-8')
    else:
        config_path.write_text(json.dumps(config), encoding='utf-8')
    from codeagent_gateway.w3 import save_session
    save_session(root / 'session.json', dict(account='fixture', access_token='fixture', refresh_token='refresh-fixture',
        expires=1 if getattr(cls, 'start_expired', False) else 9999999999))
    cls.rust_log = open(root / 'gateway.log', 'w+', encoding='utf-8')
    args = [os.environ['CODEAGENT_GATEWAY_BIN'], '--config', str(config_path), 'serve']
    cwd = None
    if getattr(cls, 'bare_executable', False):
        exe = root / ('gateway.exe' if os.name == 'nt' else 'gateway')
        shutil.copy2(os.environ['CODEAGENT_GATEWAY_BIN'], exe)
        args = [str(exe)]
        # On Windows, launch from another folder to exercise exe-adjacent config.
        cwd = root / 'launch' if os.name == 'nt' else root
        cwd.mkdir(exist_ok=True)
    cls.process = subprocess.Popen(args, cwd=cwd, stdout=cls.rust_log, stderr=subprocess.STDOUT)
    for _ in range(100):
        if cls.process.poll() is not None:
            cls.rust_log.seek(0)
            raise RuntimeError(cls.rust_log.read())
        try:
            with cls.client.open(cls.base + '/health', timeout=.2) as response:
                if response.status == 200:
                    return
        except OSError:
            time.sleep(.05)
    raise RuntimeError('Rust gateway did not start')


def teardown(cls):
    cls.process.terminate()
    cls.process.wait(timeout=10)
    cls.upstream.shutdown()
    cls.upstream.server_close()
    cls.upthread.join(2)
    cls.rust_log.close()
    cls.temp.cleanup()
