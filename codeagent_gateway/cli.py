"""Commands are intentionally small: init, login, models, serve."""
import argparse
import json
import logging
import os
from pathlib import Path
import secrets
import zipfile

from .backend import Backend
from .errors import GatewayError
from .server import make_server


def initialize(path, provider_zip=None, region=None):
    value = {'backend': 'openai', 'base_url': 'https://your-service.example/v1',
             'api_key_env': 'CODEAGENT_UPSTREAM_KEY', 'gateway_key': secrets.token_urlsafe(24),
             'port': 8787, 'timeout': 120, 'max_concurrent': 3, 'models': {}}
    if provider_zip:
        # Read only connection configuration; never import or execute uploaded plugin code.
        with zipfile.ZipFile(provider_zip) as archive:
            names = [n for n in archive.namelist() if n.endswith('/config.json') or n == 'config.json']
            if len(names) != 1 or archive.getinfo(names[0]).file_size > 65536:
                raise GatewayError('Provider ZIP must contain exactly one small config.json')
            cfg = json.loads(archive.read(names[0]))
        hosts = cfg['inferenceHosts']
        if region not in hosts:
            raise GatewayError('Choose --region from: ' + ', '.join(hosts))
        value.pop('base_url')
        value.pop('api_key_env')
        value['backend'] = 'w3'
        value['w3'] = {'auth_base': cfg['authBaseUrl'], 'api_base': cfg['apiBase'],
                       'inference_base': hosts[region], 'region': region, 'client_id': cfg['oauthClientId'],
                       'scope': cfg['oauthScope'], 'scope_resource': cfg['oauthScopeResource'],
                       'client_version': cfg.get('clientVersion', '1.2615.01'), 'department': cfg.get('department', '')}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.write('\n')
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description='Local CodeAgent API gateway; no GUI or agent runtime')
    parser.add_argument('--config', type=Path, default=Path('gateway.json'), help='Config file (default: ./gateway.json)')
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init', help='Create configuration without overwriting existing files')
    init.add_argument('--provider-zip', type=Path)
    init.add_argument('--region', help='Explicit region from the Provider ZIP configuration')
    login = commands.add_parser('login', help='Log in to W3 using the system browser and MFA')
    login.add_argument('--account', help='W3 account; prompted if omitted')
    commands.add_parser('models', help='Read available model IDs from the configured upstream')
    commands.add_parser('serve', help='Start the loopback-only API gateway')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    try:
        if args.command == 'init':
            initialize(args.config, args.provider_zip, args.region)
            print(f'Created {args.config}. Configure model aliases before serving.')
            return 0
        config = json.loads(args.config.read_text(encoding='utf-8'))
        backend = Backend(config, args.config.resolve().parent)
        if args.command == 'login':
            if backend.w3 is None:
                raise GatewayError('login is only needed for the W3 backend; OpenAI-compatible services use api_key_env')
            backend.w3.login(args.account or input('W3 account: '))
            print('Login verified. Session saved locally; no password is stored.')
        elif args.command == 'models':
            print(json.dumps(backend.discover(), ensure_ascii=False, indent=2))
        else:
            if not backend.mapping:
                raise GatewayError('Configure at least one model alias in gateway.json; use models to discover IDs')
            port, concurrency = config.get('port', 8787), config.get('max_concurrent', 3)
            if type(port) is not int or not 1024 <= port <= 65535 or type(concurrency) is not int or not 1 <= concurrency <= 32:
                raise GatewayError('port must be 1024..65535 and max_concurrent 1..32')
            with make_server(backend, config['gateway_key'], port, concurrency) as server:
                print(f'Listening on http://127.0.0.1:{server.server_port}', flush=True)
                print('OpenAI/Codex base URL: /v1; Anthropic base URL: server root. Ctrl+C stops the server.', flush=True)
                server.serve_forever()
        return 0
    except KeyboardInterrupt:
        print('\nStopped.')
        return 0
    except (GatewayError, OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        # Configuration errors may contain secrets; print only safe explicit errors.
        print('Error: ' + (str(error) if isinstance(error, GatewayError) else 'Cannot load/write configuration or access the requested file. Check paths and JSON fields.'))
        return 1
