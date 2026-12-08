"""W3 browser OAuth flow inferred from Provider 0.1.9. Requires intranet validation."""
import base64
import ctypes
import json
import math
import logging
import os
import socket
import threading
import time
import uuid
import webbrowser
from ctypes import wintypes
from urllib.parse import urlencode, urlsplit

from .errors import GatewayError, require
from .defaults import INFERENCE_HOSTS


def business_data(payload):
    if not isinstance(payload, dict):
        raise GatewayError('Unrecognized W3 response', 502, 'w3_error')
    code = str(payload.get('code', payload.get('statusCode', ''))).upper()
    if payload.get('success') is False or payload.get('error') or code in ('ERROR', 'FAIL', 'FAILED', 'UNAUTHORIZED', 'FORBIDDEN') or (code.isdigit() and 400 <= int(code) <= 599):
        raise GatewayError('W3 rejected the request; check account and service permissions', 502, 'w3_error')
    return payload.get('data', payload)


def protect(data, decrypt=False):
    """Current Windows user's DPAPI; no optional keyring dependency."""
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(data)
    incoming = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    outgoing = Blob()
    api = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not api(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing)):
        raise GatewayError('Windows credential protection failed', 500, 'credential_store_error')
    try:
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(outgoing.data, ctypes.c_void_p))


def save_session(path, value):
    data = json.dumps(value).encode()
    envelope = {'storage': 'dpapi' if os.name == 'nt' else 'file', 'data':
                base64.b64encode(protect(data) if os.name == 'nt' else data).decode()}
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(envelope, stream)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def load_session(path):
    if not path.exists():
        raise GatewayError('Run codeagent-gateway login first', 503, 'login_required')
    try:
        envelope = json.loads(path.read_text(encoding='utf-8'))
        data = base64.b64decode(envelope['data'], validate=True)
        if envelope['storage'] == 'dpapi':
            if os.name != 'nt':
                raise ValueError()
            data = protect(data, decrypt=True)
        elif envelope['storage'] != 'file':
            raise ValueError()
        return json.loads(data)
    except (ValueError, KeyError, OSError):
        raise GatewayError('Cannot load saved session; log in again on this computer', 503, 'login_required') from None


class W3Session:
    def __init__(self, config, path, transport):
        self.config, self.path, self.transport = config, path, transport
        self.lock = threading.Lock()
        self.route_lock = threading.Lock()
        self.selected_region = None
        keys = ('api_base', 'auth_base') if config.get('region') == 'auto' else ('api_base', 'auth_base', 'inference_base')
        for key in keys:
            parsed = urlsplit(config.get(key, ''))
            require(parsed.scheme == 'https' and parsed.hostname and not parsed.query and not parsed.fragment,
                    f'w3.{key} must be an HTTPS base URL without query parameters')
        require(config.get('region') in ('auto', *INFERENCE_HOSTS), 'Invalid W3 region')
        self.session = None
        self.routes = {}

    def token(self, payload, account):
        data = business_data(payload)
        require(isinstance(data, dict) and isinstance(data.get('access_token'), str) and data['access_token'], 'W3 did not return an access token')
        returned = data.get('userAccount') or data.get('account') or account
        require(isinstance(returned, str) and returned.casefold() == account.casefold(), 'W3 returned a different account')
        expires = data.get('expires') or data.get('expires_at')
        if expires is None:
            expires = time.time() + float(data.get('expires_in') or 3 * 86400)
        expires = float(expires)
        require(math.isfinite(expires), 'Invalid token expiration')
        if expires > 100_000_000_000:
            expires /= 1000
        return {'account': account, 'access_token': data['access_token'], 'refresh_token': data.get('refresh_token', ''), 'expires': expires}

    def login(self, account, announce=print, *, password=''):
        require(isinstance(account, str) and account.strip(), 'Account is required')
        account = account.strip()
        cfg = self.config
        if hasattr(self.transport, 'cookies'):
            self.transport.cookies.clear()
        code = uuid.uuid4().hex
        # Standard query delimiters; the supplied ZIP omits these, requiring intranet confirmation.
        callback = cfg['api_base'].rstrip('/') + '/oauth/callback?' + urlencode({'client_code': code})
        authorize = cfg['auth_base'].rstrip('/') + '/oauth2/authorize?' + urlencode({
            'client_id': cfg['client_id'], 'redirect_uri': callback, 'scope': cfg['scope'],
            'response_type': 'code', 'scope_resource': cfg['scope_resource']})
        authorized = False
        if password:
            from .password_login import authorize_password
            try:
                authorized = authorize_password(self, account, password, authorize, announce)
            finally:
                password = None
        if not authorized:
            if hasattr(self.transport, 'cookies'):
                self.transport.cookies.clear()
            announce('请在浏览器完成 W3 登录和多因素认证，按 Ctrl+C 可取消。')
            if not webbrowser.open(authorize):
                announce('请在浏览器打开以下授权地址：' + authorize)
        announce('正在等待浏览器授权结果…')
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            try:
                payload = self.transport.json(cfg['api_base'].rstrip('/') + '/oauth/getToken',
                    {'clientCode': code, 'redirectUrl': callback}, {'x-agent-user-account': account}, timeout=10)
            except GatewayError as error:
                if error.status not in (401, 403, 404, 425, 429, 500, 502, 503, 504):
                    raise GatewayError(f'W3 [token] POST /oauth/getToken failed: HTTP {error.status}. '
                                       'Server detail: ' + (getattr(error, 'diagnostic', None) or 'unavailable; no server error description was returned.'),
                                       error.status, 'w3_token_error') from None
                time.sleep(1)
                continue
            data = payload.get('data', payload) if isinstance(payload, dict) else None
            if isinstance(data, dict) and data.get('access_token'):
                session = self.token(payload, account)
                announce('已收到授权，正在验证账号…')
                try:
                    detail = business_data(self.transport.json(cfg['api_base'].rstrip('/') + '/auth/internal/getUserDetail', {},
                        {'x-auth-token': session['access_token'], 'x-agent-user-account': account}, timeout=15))
                except GatewayError as error:
                    raise GatewayError(f'W3 [verify] POST /auth/internal/getUserDetail failed: HTTP {error.status} '
                                       f'({error.code}). Token received, but account verification did not succeed.',
                                       error.status, 'w3_verify_error') from None
                require(isinstance(detail, dict) and ('departmentPath' in detail or detail.get('userAccount') or detail.get('account')),
                        'W3 user details could not be verified')
                returned = detail.get('userAccount') or detail.get('account')
                require(not returned or isinstance(returned, str) and returned.casefold() == account.casefold(), 'W3 user details belong to a different account')
                session['department'] = cfg.get('department') or detail.get('departmentPath', '')
                region = str(detail.get('region', '')).strip().lower()
                region = {'y': 'yellow', 'g': 'green'}.get(region, region)
                if region in INFERENCE_HOSTS:
                    session['region'] = region
                self.selected_region = None
                save_session(self.path, session)
                self.session = session
                return
            time.sleep(1)
        raise GatewayError('W3 browser login timed out; confirm authorization and retry', 504, 'login_timeout')

    def access(self):
        with self.lock:
            session = self.session or load_session(self.path)
            if session['expires'] <= time.time() + 300:
                if not session.get('refresh_token'):
                    raise GatewayError('Session expired; run login again', 401, 'login_required')
                payload = self.transport.json(self.config['api_base'].rstrip('/') + '/oauth/refreshToken', {},
                    {'x-refresh-token': session['refresh_token'], 'x-agent-user-account': session['account']})
                updated = self.token(payload, session['account'])
                updated['refresh_token'] = updated.get('refresh_token') or session['refresh_token']
                updated['department'] = session.get('department', '')
                if session.get('region') in INFERENCE_HOSTS:
                    updated['region'] = session['region']
                save_session(self.path, updated)
                session = updated
            self.session = session
            return dict(session)

    def inference_base(self):
        if self.config['region'] != 'auto':
            self.selected_region = self.config['region']
            return self.config['inference_base']
        with self.route_lock:
            account_region = (self.session or {}).get('region')
            if account_region in INFERENCE_HOSTS:
                self.selected_region = account_region
                return INFERENCE_HOSTS[account_region]
            if self.selected_region:
                return INFERENCE_HOSTS[self.selected_region]
            failures = []
            log = logging.getLogger(__name__)
            for region, host in INFERENCE_HOSTS.items():
                parsed = urlsplit(host)
                port = parsed.port or (443 if parsed.scheme == 'https' else 80)
                log.debug('W3 [region:%s] probing TCP %s:%s (timeout=2s)', region, parsed.hostname, port)
                try:
                    with socket.create_connection((parsed.hostname, port), timeout=2):
                        pass
                except OSError as error:
                    category = ('DNS lookup failure' if isinstance(error, socket.gaierror) else
                                'network timeout' if isinstance(error, TimeoutError) else
                                'connection refused' if isinstance(error, ConnectionRefusedError) else
                                'TCP connection failure')
                    failures.append(f'{region}: {category}')
                    log.debug('W3 [region:%s] TCP probe failed: %s', region, category)
                    continue
                self.selected_region = region
                logging.getLogger(__name__).debug('Selected CodeAgent service: %s', region)
                return host
            log.warning('W3 [region] all probes failed; inference was NOT sent. %s', '; '.join(failures))
            raise GatewayError('Cannot automatically select a CodeAgent service. Check company network/VPN, '
                               'and connectivity to the configured inference hosts. ' + '; '.join(failures), 502, 'region_detection_failed')

    def headers(self, region=None):
        session = self.access()
        if region is None:
            self.inference_base()
        version = self.config.get('client_version', '1.2615.01')
        return {'x-auth-token': session['access_token'], 'x-agent-user-account': session['account'],
                'depart': session.get('department', ''), 'x-agent-user-department': session.get('department', ''),
                'Agent-Type': 'AgentCenter', 'area': region or self.selected_region or ('' if self.config['region'] == 'auto' else self.config['region']), 'plugin-version': 'cli-' + version,
                'x-agent-client-version': version, 'app-id': self.config['client_id'],
                'x-innercc-request-kind': 'chat', 'x-error-propagation': 'true', 'X-Language': 'en-us'}

    def completion_url(self, entry, target):
        base = self.routes.get(target, {}).get('apiBaseUrl') or self.routes.get(entry, {}).get('apiBaseUrl')
        if not base:
            return self.inference_base().rstrip('/') + '/api/v2/chat/completions'
        require(isinstance(base, str), 'Invalid catalog apiBaseUrl')
        parsed = urlsplit(base)
        # Only known service hosts or explicitly configured endpoints may receive W3 credentials.
        trusted = {urlsplit(url).hostname for url in (*INFERENCE_HOSTS.values(),
                   self.config['api_base'], self.config.get('inference_base', '')) if url}
        require(parsed.scheme == 'https' and parsed.hostname in trusted and parsed.port in (None, 443)
                and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment,
                'Catalog apiBaseUrl is not a trusted CodeAgent HTTPS endpoint')
        path = parsed.path.rstrip('/')
        require(not any(part in ('.', '..') for part in path.split('/')), 'Invalid catalog endpoint path')
        return base.rstrip('/') if path.endswith('/chat/completions') else base.rstrip('/') + '/chat/completions'

    def models(self):
        headers = self.headers()  # Authenticate first; a cache cannot bypass an expired login.
        account = self.session.get('account') if self.session else headers.get('x-agent-user-account')
        identity = {'account': account, 'api_base': self.config['api_base'],
                    'region': self.selected_region}
        cache_path = self.path.with_name('catalog-cache.json')
        try:
            data = self.transport.json(self.config['api_base'].rstrip('/') + '/chat/modles?checkUserPermission=TRUE', headers=headers)
            routes = {}
            result = self.catalog(data, routes)
        except GatewayError as error:
            if error.status not in (429, 500, 502, 503, 504) or error.code not in ('upstream_error', 'upstream_connection_error'):
                raise
            try:
                cache = load_session(cache_path)
                age = time.time() - cache['saved_at']
                if cache['identity'] != identity or not 0 <= age <= 86400:
                    raise ValueError()
                result, routes = cache['result'], cache['routes']
                if not isinstance(result.get('data'), list) or not isinstance(routes, dict):
                    raise ValueError()
            except (GatewayError, OSError, ValueError, TypeError, KeyError, AttributeError):
                raise error from None
            logging.getLogger(__name__).warning('模型目录暂不可用，使用 %.0f 分钟前的本地缓存', age / 60)
        else:
            try:
                save_session(cache_path, {'identity': identity, 'saved_at': time.time(), 'result': result, 'routes': routes})
            except (OSError, GatewayError):
                logging.getLogger(__name__).warning('无法保存模型目录缓存，本次继续使用最新目录')
        self.routes = routes
        return result

    @staticmethod
    def route_models_of(row):
        config = row.get('customConfig') or {}
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except ValueError:
                config = {}
        if not isinstance(config, dict):
            config = {}
        malformed = False
        for value in (row.get('route_models'), config.get('route_models')):
            if value is None or value == '':
                continue
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    malformed = True
                    continue
            if not isinstance(value, list):
                malformed = True
                continue
            if value:
                return value
        if malformed:
            raise GatewayError('Invalid route_models format; refresh the model catalog', 502, 'model_route_error')
        return []

    def resolve_model(self, model):
        row = self.routes.get(model, {})
        legacy = row.get('autoRouteTo') if row.get('isAutoRoute') else None
        if isinstance(legacy, str) and legacy.strip():
            target = legacy.strip()
        else:
            entries = self.route_models_of(row)
            if not entries:
                if row.get('isAutoRoute'):
                    raise GatewayError('Auto model has no target; refresh the model catalog', 502, 'model_route_error')
                return model
            candidates = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                level = str(entry.get('model_level') or entry.get('modelLevel') or '').strip().lower()
                target = entry.get('model_id') or entry.get('modelId')
                if level != 'classifier' and isinstance(target, str) and target.strip():
                    candidates.append((level, target.strip()))
            if not candidates:
                raise GatewayError('Auto model has no usable inference target', 502, 'model_route_error')
            target = next((value for level in ('large', 'medium', 'small')
                           for candidate_level, value in candidates if candidate_level == level), candidates[0][1])
        if target == model:
            raise GatewayError('Auto model routes to itself; refresh the model catalog', 502, 'model_route_error')
        logging.getLogger(__name__).debug('W3 [model-route] %r -> %r', model, target)
        return target

    def requires_thinking(self, model, target):
        """Honor explicit customConfig true on the entry or routed model."""
        for model_id in dict.fromkeys((model, target)):
            custom = self.routes.get(model_id, {}).get('customConfig')
            if isinstance(custom, str):
                try:
                    custom = json.loads(custom)
                except ValueError:
                    continue
            if isinstance(custom, dict) and custom.get('enable_thinking') is True:
                return True
        return False

    def model_defaults(self, model, target):
        """Merge entry and resolved target defaults without exposing catalog internals."""
        defaults = {}
        for model_id in dict.fromkeys((model, target)):
            row = self.routes.get(model_id, {})
            def object_value(key):
                value = row.get(key)
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        value = None
                return value if isinstance(value, dict) else {}
            parameters = object_value('modelParam')
            custom = object_value('customConfig')
            parameters = dict(parameters)
            # Only known generation controls belong in the request, not routing metadata.
            if type(custom.get('enable_thinking')) is bool:
                parameters['enable_thinking'] = custom['enable_thinking']
            if isinstance(custom.get('reasoning_effort'), str):
                parameters.setdefault('reasoning_effort', custom['reasoning_effort'])
            defaults.update(parameters)
        return defaults

    @staticmethod
    def catalog(data, routes=None):
        rows = business_data(data) if isinstance(data, dict) else data
        if isinstance(rows, dict):
            rows = rows.get('models', rows.get('list'))
        if not isinstance(rows, list):
            raise GatewayError('Unrecognized W3 model catalog', 502, 'w3_error')
        result = []
        for row in rows:
            if not isinstance(row, (str, dict)):
                raise GatewayError('Unrecognized W3 model entry', 502, 'w3_error')
            model = row if isinstance(row, str) else next((row[k] for k in ('modelId', 'model', 'name', 'id') if row.get(k)), None)
            if isinstance(model, str) and model.strip():
                item = {'id': model}
                if routes is not None and isinstance(row, dict):
                    routes[model] = {key: row[key] for key in ('isAutoRoute', 'autoRouteTo', 'route_models', 'customConfig', 'modelParam', 'apiBaseUrl') if key in row}
                if isinstance(row, dict):
                    custom = row.get('customConfig', {})
                    if isinstance(custom, str):
                        try:
                            custom = json.loads(custom)
                        except ValueError:
                            custom = {}
                    if not isinstance(custom, dict):
                        custom = {}
                    # Publish only explicit reasoning defaults, never the raw catalog.
                    # A boolean switch is not a list of effort levels.
                    thinking = custom.get('enable_thinking')
                    effort = custom.get('reasoning_effort')
                    if type(thinking) is bool:
                        item['enable_thinking'] = thinking
                    if isinstance(effort, str) and effort:
                        item['reasoning_effort'] = effort
                    for target, keys in (('context_window', ('context', 'contextWindow', 'context_window', 'context_length')),
                                         ('max_input_tokens', ('input', 'maxInputTokens', 'max_input_tokens')),
                                         ('max_output_tokens', ('output', 'maxOutputTokens', 'max_output_tokens', 'maxTokens'))):
                        for source in (row, custom):
                            for key in keys:
                                value = source.get(key)
                                if isinstance(value, str) and value.isdecimal():
                                    value = int(value)
                                if type(value) is int and value > 0:
                                    item[target] = value
                                    break
                            if target in item:
                                break
                    if 'context_window' in item:
                        item['contextWindow'] = item['context_window']
                    for key in ('vision', 'modalities'):
                        if key in row and isinstance(row[key], (str, bool, list, dict)):
                            item[key] = row[key]
                result.append(item)
        if rows and not result:
            raise GatewayError('Model catalog contains no valid IDs', 502, 'w3_error')
        return {'data': result}
