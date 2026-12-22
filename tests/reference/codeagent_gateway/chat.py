"""Chat Completions relay: preserve upstream fields instead of text-only translation."""
import copy
import json

from .errors import GatewayError, require
from .streaming import read_events

MAX_RESPONSE = 32 * 1024 * 1024


def validate_request(raw):
    require(isinstance(raw.get('messages'), list) and raw['messages'], 'messages must be a nonempty array')
    for message in raw['messages']:
        require(isinstance(message, dict), 'Each message must be an object')
        require(message.get('role') in ('system', 'developer', 'user', 'assistant', 'tool', 'function'), 'Invalid message role')
        content = message.get('content')
        require(content is None or isinstance(content, (str, list)), 'Invalid message content')
        if isinstance(content, list):
            require(all(isinstance(part, dict) and isinstance(part.get('type'), str) for part in content), 'Invalid content part')
    for field in ('max_tokens', 'max_completion_tokens', 'n'):
        if raw.get(field) is not None:
            require(type(raw[field]) is int and raw[field] > 0, f'{field} must be a positive integer')
    require(not (raw.get('max_tokens') is not None and raw.get('max_completion_tokens') is not None),
            'Specify max_tokens or max_completion_tokens, not both')
    if raw.get('stream_options') is not None:
        require(raw.get('stream') is True and isinstance(raw['stream_options'], dict), 'stream_options requires stream:true')
    # This gateway has no completion storage CRUD routes; do not imply otherwise.
    require(raw.get('store') is not True, 'Stored completions are unsupported; use store:false')


def checked(value):
    if not isinstance(value, dict) or value.get('error') or value.get('success') is False or value.get('type') == 'error':
        raise GatewayError('Upstream returned an error response', 502, 'upstream_error')
    if not isinstance(value.get('choices'), list):
        raise GatewayError('Upstream did not return Chat Completions choices', 502, 'upstream_protocol_error')
    return value


def stream_chunks(response, expected=1):
    """Forward each delta, including partial tool arguments; never fabricate completion."""
    finished, seen = set(), set()
    total = 0
    try:
        for value in read_events(response, require_done=True):
            checked(value)
            total += len(json.dumps(value, ensure_ascii=False).encode('utf-8'))
            if total > MAX_RESPONSE:
                raise GatewayError('Upstream response too large', 502, 'upstream_error')
            for choice in value['choices']:
                index = choice.get('index', 0)
                if type(index) is not int or not 0 <= index < expected or index in finished:
                    raise GatewayError('Invalid or already completed choice index', 502, 'upstream_protocol_error')
                if not isinstance(choice.get('delta'), dict):
                    raise GatewayError('Upstream stream is missing delta', 502, 'upstream_protocol_error')
                seen.add(index)
                if choice.get('finish_reason') is not None:
                    finished.add(index)
            yield value
        if seen != set(range(expected)) or finished != seen:
            raise GatewayError('Upstream stream ended before all choices finished', 502, 'incomplete_upstream_stream')
    except GatewayError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        raise GatewayError('Upstream stream was interrupted or malformed', 502, 'upstream_error') from None


def is_stream(response):
    return 'text/event-stream' in response.headers.get('Content-Type', '').lower()


def read_completion(response, expected=1):
    try:
        if is_stream(response):
            return collect(stream_chunks(response, expected))
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise GatewayError('Upstream response too large', 502, 'upstream_error')
        value = checked(json.loads(raw))
        indices = set()
        for choice in value['choices']:
            index = choice.get('index', 0)
            if not isinstance(choice.get('message'), dict) or choice.get('finish_reason') is None or type(index) is not int or index in indices:
                raise GatewayError('Incomplete upstream completion', 502, 'upstream_protocol_error')
            indices.add(index)
        if indices != set(range(expected)):
            raise GatewayError('Upstream returned an unexpected number of choices', 502, 'upstream_protocol_error')
        return value
    except GatewayError:
        raise
    except (OSError, ValueError, TypeError, AttributeError):
        raise GatewayError('Upstream response was interrupted or malformed', 502, 'upstream_error') from None


def merge_delta(target, delta):
    """Fallback for upstreams that stream even when stream:false was requested."""
    for key, value in delta.items():
        if value is None:
            target.setdefault(key, None)
        elif key == 'tool_calls':
            calls = target.setdefault(key, [])
            for item in value:
                index = item.get('index', 0)
                if type(index) is not int or not 0 <= index <= 1024:
                    raise GatewayError('Invalid tool call index', 502, 'upstream_protocol_error')
                while len(calls) <= index:
                    calls.append({})
                merge_delta(calls[index], {k: v for k, v in item.items() if k != 'index'})
        elif isinstance(value, dict):
            if not isinstance(target.get(key), dict):
                target[key] = {}
            merge_delta(target[key], value)
        elif isinstance(value, list):
            if not isinstance(target.get(key), list):
                target[key] = []
            target[key].extend(copy.deepcopy(value))
        elif isinstance(value, str) and key not in ('role', 'id', 'type'):
            target[key] = (target.get(key) or '') + value
        else:
            target[key] = value


def collect(chunks):
    result, choices = {}, {}
    for chunk in chunks:
        result.update({k: v for k, v in chunk.items() if k not in ('choices', 'object') and v is not None})
        for choice in chunk['choices']:
            index = choice.get('index', 0)
            output = choices.setdefault(index, {'index': index, 'message': {'role': 'assistant', 'content': None}, 'finish_reason': None})
            merge_delta(output['message'], choice['delta'])
            for key, value in choice.items():
                if key not in ('delta', 'index'):
                    if key == 'logprobs' and isinstance(value, dict):
                        merge_delta(output.setdefault(key, {}), value)
                    else:
                        output[key] = value
    result.update(object='chat.completion', choices=[choices[i] for i in sorted(choices)])
    return result


def completion_chunks(value, include_usage=False):
    """Fallback for an upstream that ignores stream:true and returns JSON."""
    base = {k: v for k, v in value.items() if k not in ('choices', 'usage', 'object')}
    base['object'] = 'chat.completion.chunk'
    for choice in value['choices']:
        delta = copy.deepcopy(choice['message'])
        for index, call in enumerate(delta.get('tool_calls') or []):
            call['index'] = index
        fields = {k: v for k, v in choice.items() if k not in ('message', 'finish_reason')}
        yield {**base, 'choices': [{**fields, 'delta': delta, 'finish_reason': None}]}
        yield {**base, 'choices': [{'index': choice.get('index', 0), 'delta': {}, 'finish_reason': choice['finish_reason']}]}
    if include_usage and value.get('usage') is not None:
        yield {**base, 'choices': [], 'usage': value['usage']}
