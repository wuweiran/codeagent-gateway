"""Commands are intentionally small: init, login, models, serve."""
import argparse
import json
import getpass
import logging
import os
from pathlib import Path
import secrets

from .backend import Backend
from .defaults import INFERENCE_HOSTS
from .errors import GatewayError
from .server import make_server


def initialize(path, region='auto'):
    if region not in ('auto', *INFERENCE_HOSTS):
        raise GatewayError('Choose --region auto, yellow or green')
    value = {'region': region, 'gateway_key': secrets.token_urlsafe(24),
             'port': 8787, 'timeout': 120, 'max_concurrent': 3}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.write('\n')
    return value


def prompt_login(backend, account=None):
    account = account or input('W3 account: ').strip()
    password = getpass.getpass('W3 password (Enter for browser login): ')
    try:
        backend.w3.login(account, password=password)
    finally:
        password = None
    print('Login verified. Session saved locally; no password is stored.')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Local CodeAgent API gateway; no GUI or agent runtime')
    parser.add_argument('--config', type=Path, default=Path('gateway.json'), help='Config file (default: ./gateway.json)')
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init', help='Create configuration without overwriting existing files')
    init.add_argument('--region', default='auto', choices=('auto', *INFERENCE_HOSTS), help='Normally detected automatically; override for troubleshooting')
    start = commands.add_parser('start', help='Initialize, log in if needed, and start the gateway')
    start.add_argument('--account', help='W3 account; prompted when login is needed')
    login = commands.add_parser('login', help='Log in with a password, or leave it blank for browser login')
    login.add_argument('--account', help='W3 account; prompted if omitted')
    commands.add_parser('models', help='List available models')
    commands.add_parser('serve', help='Start the loopback-only API gateway')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', datefmt='%H:%M:%S')
    try:
        if args.command == 'init':
            initialize(args.config, args.region)
            print(f'Created {args.config}. Next: run login.')
            return 0
        if args.command == 'start' and not args.config.exists():
            initialize(args.config)
            print(f'Created {args.config}.')
        config = json.loads(args.config.read_text(encoding='utf-8'))
        backend = Backend(config, args.config.resolve().parent)
        if args.command == 'login':
            prompt_login(backend, args.account)
            print(json.dumps(backend.discover(), ensure_ascii=False, indent=2))
        elif args.command == 'models':
            print(json.dumps(backend.discover(), ensure_ascii=False, indent=2))
        else:
            if args.command == 'start':
                try:
                    backend.w3.access()
                except GatewayError as error:
                    if error.code != 'login_required' and error.status not in (401, 403):
                        raise
                    prompt_login(backend, args.account)
            try:
                catalog = backend.discover()['data']
            except GatewayError as error:
                if args.command != 'start' or error.status != 401:
                    raise
                prompt_login(backend, args.account)
                catalog = backend.discover()['data']
            if not catalog:
                raise GatewayError('No models available for this account; check CodeAgent permissions')
            print(f'{len(catalog)} models available (exact IDs):')
            for model in catalog:
                limits = ', '.join(f'{key}={model[key]}' for key in ('context_window', 'max_input_tokens', 'max_output_tokens') if key in model)
                print(f'  {model["id"]}  [{limits or "token limits not reported by upstream"}]')
            port, concurrency = config.get('port', 8787), config.get('max_concurrent', 3)
            if type(port) is not int or not 1024 <= port <= 65535 or type(concurrency) is not int or not 1 <= concurrency <= 32:
                raise GatewayError('port must be 1024..65535 and max_concurrent 1..32')
            with make_server(backend, config['gateway_key'], port, concurrency) as server:
                base = f'http://127.0.0.1:{server.server_port}'
                print(f'VS Code / Chat Completions base URL: {base}/v1')
                print(f'Codex / Responses base URL: {base}/v1')
                print(f'Claude Code / Messages base URL: {base}')
                print(f'Chat Completions endpoint: {base}/v1/chat/completions')
                print(f'Responses endpoint: {base}/v1/responses')
                print(f'Messages endpoint: {base}/v1/messages')
                print(f'Model list: {base}/v1/models')
                print(f'API key: use gateway_key in {args.config.resolve()} (not an arbitrary value).')
                print('Messages/Responses client compatibility is still experimental. Ctrl+C stops the server.', flush=True)
                server.serve_forever()
        return 0
    except KeyboardInterrupt:
        print('\nStopped.')
        return 0
    except (GatewayError, OSError, ValueError, KeyError, EOFError) as error:
        # Configuration errors may contain secrets; print only safe explicit errors.
        print('Error: ' + (str(error) if isinstance(error, GatewayError) else 'Cannot load/write configuration or access the requested file. Check paths and JSON fields.'))
        return 1
