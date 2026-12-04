"""Request correlation without inferring client conversations from prompts."""
import json
import uuid

TITLE_PROMPT = 'Generate a concise, sentence-case title (3-7 words)'


def valid_uuid(value):
    if isinstance(value, str) and len(value) <= 64:
        try:
            return str(uuid.UUID(value))
        except ValueError:
            pass
    return None


def session_id(headers, body=None):
    # Explicit headers win. Claude's Messages metadata is a JSON-encoded string,
    # not a user/account identifier to forward wholesale.
    for name in ('x-session-id', 'session-id'):
        value = valid_uuid(headers.get(name))
        if value:
            return value
    metadata = body.get('metadata') if isinstance(body, dict) else None
    encoded = metadata.get('user_id') if isinstance(metadata, dict) else None
    if not isinstance(encoded, str) or not 0 < len(encoded) <= 4096:
        return None
    try:
        value = json.loads(encoded)
    except (ValueError, RecursionError):
        return None
    return valid_uuid(value.get('session_id')) if isinstance(value, dict) else None


def request_kind(body):
    for message in body.get('messages', []):
        if message.get('role') not in ('system', 'developer'):
            continue
        content = message.get('content')
        if isinstance(content, list):
            content = ''.join(p.get('text', '') for p in content if isinstance(p, dict) and isinstance(p.get('text'), str))
        if isinstance(content, str) and TITLE_PROMPT in content:
            return 'title_generation'
    return 'main_conversation'
