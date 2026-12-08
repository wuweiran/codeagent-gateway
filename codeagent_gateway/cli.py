"""Commands are intentionally small: init, login, models, serve."""
import argparse
import json
import getpass
import os
from pathlib import Path

from .console import configure_output, configure_logging, status, styled, error_text
from .backend import Backend
from .defaults import INFERENCE_HOSTS
from .errors import GatewayError
from .server import make_server


def initialize(path, region='auto'):
    if region not in ('auto', *INFERENCE_HOSTS):
        raise GatewayError('--region 可选值为 auto、yellow 或 green')
    value = {'region': region,
             'port': 8787, 'timeout': 120, 'max_concurrent': 3}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.write('\n')
    return value


def prompt_login(backend, account=None):
    account = account or input('W3 账号：').strip()
    password = getpass.getpass('W3 密码（直接回车使用浏览器登录）：')
    try:
        backend.w3.login(account, password=password)
    finally:
        password = None
    status('登录成功', '登录状态已保存在本机，不保存密码。', '32')


def main(argv=None):
    configure_output()
    parser = argparse.ArgumentParser(description='CodeAgent 本地 API 网关')
    parser.add_argument('--config', type=Path, default=Path('gateway.json'), help='配置文件（默认：./gateway.json）')
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init', help='创建配置，不覆盖已有文件')
    init.add_argument('--region', default='auto', choices=('auto', *INFERENCE_HOSTS), help='默认自动选择，仅排障时需要指定')
    start = commands.add_parser('start', help='一键启动：自动创建配置、按需登录并启动服务')
    start.add_argument('--account', help='W3 账号；需要登录时会提示输入')
    login = commands.add_parser('login', help='密码登录；密码留空使用浏览器登录')
    login.add_argument('--account', help='W3 账号；省略时提示输入')
    commands.add_parser('models', help='列出可用模型（JSON）')
    commands.add_parser('serve', help='启动本机 API 服务')
    for command in commands.choices.values():
        command.add_argument('--debug', action='store_true', help='显示连接、路由和上游请求的详细排障日志')
    args = parser.parse_args(argv)
    configure_logging(args.debug)
    try:
        if args.command == 'init':
            initialize(args.config, args.region)
            status('已创建', f'{args.config}。下一步：codeagent-gateway start')
            return 0
        if args.command == 'start' and not args.config.exists():
            initialize(args.config)
            status('已创建', str(args.config))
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
                raise GatewayError('当前账号没有可用模型，请检查 CodeAgent 模型权限')
            print('\n' + styled(f'可用模型（{len(catalog)} 个，以下为真实 ID）', '1'))
            for model in catalog:
                limits = ', '.join(f'{dict(context_window="上下文", max_input_tokens="输入", max_output_tokens="输出")[key]}: {model[key]:,}' for key in ('context_window', 'max_input_tokens', 'max_output_tokens') if key in model)
                print(f'  {model["id"]}  [{limits or "网关未提取到 token 上限"}]')
            port, concurrency = config.get('port', 8787), config.get('max_concurrent', 3)
            if type(port) is not int or not 1024 <= port <= 65535 or type(concurrency) is not int or not 1 <= concurrency <= 32:
                raise GatewayError('port 应为 1024–65535，max_concurrent 应为 1–32')
            with make_server(backend, port=port, max_concurrent=concurrency) as server:
                base = f'http://127.0.0.1:{server.server_port}'
                print('\n' + styled('CodeAgent Gateway', '1'))
                status('服务就绪', base, '32')
                print('\n客户端配置地址（Base URL）')
                print(f'  VS Code / OpenAI     {base}/v1')
                print(f'  Codex                {base}/v1  （实验性支持）')
                print(f'  Claude Code          {base}  （实验性支持）')
                print('\n完整 API 地址')
                for label, route in (('Chat Completions', 'chat/completions'), ('Responses', 'responses'),
                                     ('Messages', 'messages'), ('Token count (估算)', 'messages/count_tokens'), ('Models', 'models')):
                    print(f'  {label:<21}{base}/v1/{route}')
                print(f'  {"Codex 模型目录":<21}{base}/codex/models')
                print('\nAPI key：填写 local 即可，也接受其他任意值。')
                print('按 Ctrl+C 停止。排障时使用 start --debug。\n', flush=True)
                server.serve_forever()
        return 0
    except KeyboardInterrupt:
        print()
        status('已停止', '网关已关闭。')
        return 0
    except (GatewayError, OSError, ValueError, KeyError, EOFError) as error:
        # Configuration errors may contain secrets; print only safe explicit errors.
        status('错误', error_text(error) if isinstance(error, GatewayError) else '无法读取配置或启动网关，请检查配置文件、文件权限及端口占用。', '31')
        return 1
