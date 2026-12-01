"""Password SSO and consent handoff; MFA continues in the system browser."""
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request
from .errors import GatewayError, require


class ConsentForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.action = None
        self.values = []
        self.active = False
        self.found = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form' and not self.found:
            self.found = self.active = True
            self.action = attrs.get('action', '')
        elif tag == 'input' and self.active and attrs.get('name') and attrs.get('type', '').lower() == 'hidden':
            self.values.append((attrs['name'], attrs.get('value', '')))

    def handle_endtag(self, tag):
        if tag == 'form':
            self.active = False


def origin(url):
    parsed = urlsplit(url)
    require(parsed.scheme == 'https' and parsed.hostname and not parsed.username and not parsed.password,
            'Authorization requires a configured HTTPS service')
    return parsed.scheme, parsed.hostname.lower(), parsed.port or 443


def authorize_password(session, account, password, authorize, announce):
    from .w3 import business_data
    cfg, http = session.config, session.transport
    origin(cfg['login_url'])
    announce('W3 [password]: checking account login...')
    try:
        payload = http.json(cfg['login_url'], {'loginAccount': account, 'uid': account, 'password': password,
                            'encryptedPasswordSwitch': 'off'}, {'Content-Type': 'application/json; charset=UTF-8'}, timeout=15)
    except GatewayError as error:
        raise GatewayError(f'W3 [password] SSO login failed: HTTP {error.status}', error.status, 'w3_password_error') from None
    finally:
        password = None
    require(isinstance(payload, dict), 'W3 [password] Invalid SSO response')
    info = payload.get('accountInfo') or {}
    require(isinstance(info, dict), 'W3 [password] Invalid account information')
    if str(info.get('bifactor', '')).lower() in ('true', '1'):
        announce('W3 requires MFA; continue in your browser.')
        return False
    code = payload.get('statusCode')
    require(code in (None, '', 0, '0', 200, '200', 'SUCCESS', 'OK'), 'W3 [password] SSO rejected the account or password')
    business_data(payload)
    returned = info.get('userAccount') or info.get('account')
    require(not returned or isinstance(returned, str) and returned.casefold() == account.casefold(), 'W3 [password] SSO returned a different account')
    sso = {cookie.name: cookie.value for cookie in http.cookies if cookie.name in ('hwssot', 'hwsso_login')}
    if not sso:
        require(code not in (None, '') or payload.get('success') is True, 'W3 [password] SSO did not confirm login')
        announce('W3 requires browser authorization; opening your browser.')
        return False
    cookie_header = '; '.join(f'{key}={value}' for key, value in sso.items())
    allowed = {origin(cfg[key]) for key in ('auth_base', 'api_base', 'login_url')}
    announce('W3 [authorize]: completing SSO authorization...')
    with http.authorization(authorize, None, {'Cookie': cookie_header}, allowed) as response:
        html = response.read(2 * 1024 * 1024 + 1)
        require(len(html) <= 2 * 1024 * 1024, 'W3 authorization page too large')
        final_url = response.geturl()
    form = ConsentForm()
    form.feed(html.decode('utf-8', errors='replace'))
    if form.found:
        consent = urljoin(final_url, form.action)
        require(origin(consent) == origin(cfg['auth_base']), 'W3 consent form points outside the authorization service')
        cookie_request = Request(consent)
        http.cookies.add_cookie_header(cookie_request)
        consent_cookies = cookie_request.get_header('Cookie', '')
        combined = {}
        for pair in (consent_cookies + '; ' + cookie_header).split('; '):
            if '=' in pair:
                key, value = pair.split('=', 1)
                combined[key] = value
        cookie_header = '; '.join(f'{key}={value}' for key, value in combined.items())
        parsed = urlsplit(cfg['auth_base'])
        fields = [(key, value) for key, value in form.values if key != 'authorize'] + [('authorize', '1')]
        with http.authorization(consent, urlencode(fields).encode(),
                                {'Content-Type': 'application/x-www-form-urlencoded', 'Cookie': cookie_header,
                                 'Referer': authorize, 'Origin': f'{parsed.scheme}://{parsed.netloc}'}, allowed) as response:
            response.read(65536)
    return True
