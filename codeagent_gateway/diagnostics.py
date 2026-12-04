"""Bounded, redacted error summaries for the W3 token handoff only."""
import json
import re
from urllib.parse import quote, quote_plus


def token_error_summary(raw, body, headers):
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        return 'Non-JSON error response (body omitted).'
    if not isinstance(payload, dict):
        return 'JSON error response has no readable error fields.'
    secrets = [str(v) for v in (headers or {}).values() if v]
    secrets += [str(v) for v in (body or {}).values() if v]
    def collect(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if re.search(r'token|secret|password|cookie|authorization|account|client.?code', key, re.I) and isinstance(item, (str, int)):
                    secrets.append(str(item))
                else:
                    collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)
    collect(payload)
    allowed = ('code', 'status', 'statusCode', 'errorCode', 'error', 'message', 'msg', 'error_description', 'errorMessage', 'detail')
    rows = []
    for source in (payload, payload.get('error')):
        if isinstance(source, dict):
            for key in allowed:
                value = source.get(key)
                if isinstance(value, (str, int)) and not isinstance(value, bool):
                    rows.append(f'{key}={value}')
    text = '; '.join(rows)
    if not text:
        return 'JSON error response has no readable error fields.'
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            for encoded in (secret, quote(secret, safe=''), quote_plus(secret)):
                text = re.sub(re.escape(encoded), '[redacted]', text, flags=re.I)
    text = re.sub(r'https?://[^\s<>"\']+', '[url]', text, flags=re.I)
    text = re.sub(r'(?i)(bearer\s+)\S+', r'\1[redacted]', text)
    text = re.sub(r'(?i)((?:access_token|refresh_token|password|secret|cookie|authorization|account|client_code)\s*[:=]\s*)[^\s;,]+', r'\1[redacted]', text)
    text = re.sub(r'[\w.+-]+@[\w.-]+', '[email]', text)
    text = re.sub(r'[A-Za-z0-9_./+=-]{24,}', '[identifier]', text)
    # Prevent terminal escape/control sequences and keep hand-typed diagnostics short.
    return ''.join(c if c.isprintable() else ' ' for c in text)[:500]


def upstream_error_summary(raw, body, headers):
    """Expose bounded business fields, not arbitrary response bodies or nested data."""
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(value, dict):
        return None
    allowed = ('code', 'error_code', 'errorCode', 'message', 'msg')
    selected = {}
    for source in (value, value.get('error')):
        if isinstance(source, dict):
            for key in allowed:
                if isinstance(source.get(key), (str, int)) and not isinstance(source[key], bool):
                    selected[key] = source[key]
    if not selected:
        return None
    # Collect request text recursively so a verbatim echoed prompt/tool payload is removed.
    secrets = {}
    def collect(item):
        if isinstance(item, str) and item:
            secrets[str(len(secrets))] = item
        elif isinstance(item, dict):
            for child in item.values():
                collect(child)
        elif isinstance(item, list):
            for child in item:
                collect(child)
    collect(body)
    # Reuse redaction, control-character removal and output size limits.
    normalized = {('errorCode' if k == 'error_code' else k): v for k, v in selected.items()}
    return token_error_summary(json.dumps(normalized).encode(), secrets, headers)
