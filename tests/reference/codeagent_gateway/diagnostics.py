"""Separate authentication diagnostics and readable upstream inference errors."""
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


def upstream_error_summary(raw, body=None, headers=None):
    """Readable raw inference error; preserve identifiers and parameter values."""
    text = raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else str(raw)
    # Escape terminal control characters without removing diagnostic information.
    return ''.join(c if c.isprintable() else json.dumps(c)[1:-1] for c in text)[:65536] or None


def request_size_summary(body, wire_bytes):
    """Measure serialized inference fields only after a 413; never include their content."""
    def size(value):
        return len(json.dumps(value, ensure_ascii=False).encode('utf-8'))

    messages = body.get('messages', [])
    image_bytes = image_count = 0
    pending = [messages]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if value.get('type') in ('image_url', 'input_image', 'image'):
                image_bytes += size(value)
                image_count += 1
            else:
                pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    tools = sum(size(body[key]) for key in ('tools', 'functions') if key in body)
    result = {
        'total_bytes': wire_bytes,
        'messages_bytes_including_images': size(messages) if 'messages' in body else 0,
        'image_blocks_bytes_within_messages': image_bytes,
        'image_count': image_count,
        'tool_definitions_bytes': tools,
        'message_count': len(messages) if isinstance(messages, list) else None,
    }
    return json.dumps(result, separators=(',', ':'))
