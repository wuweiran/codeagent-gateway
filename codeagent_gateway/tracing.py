"""Request correlation without inferring client conversations from prompts."""
import uuid

TITLE_PROMPT = 'Generate a concise, sentence-case title (3-7 words)'


def session_id(headers):
    # Codex uses session-id. x-session-id is an explicit gateway client option.
    for name in ('x-session-id', 'session-id'):
        value = headers.get(name)
        if isinstance(value, str) and len(value) <= 64:
            try:
                return str(uuid.UUID(value))
            except ValueError:
                pass
    return None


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
