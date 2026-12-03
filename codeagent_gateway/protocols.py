"""Stateless text/function protocol adapters; tool execution stays in the client."""
import copy
import json
from dataclasses import dataclass, field

from .errors import GatewayError, require


def text_content(value):
    if isinstance(value, str):
        return value
    require(isinstance(value, list), 'content must be text or a text-block array')
    parts = []
    for block in value:
        require(isinstance(block, dict) and block.get('type') in ('text', 'input_text', 'output_text'),
                'Only text content is supported in this version; images and thinking blocks are not yet supported')
        require(isinstance(block.get('text'), str), 'Text block requires text')
        parts.append(block['text'])
    return '\n'.join(parts)


def arguments(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


@dataclass
class Request:
    protocol: str
    model: str
    body: dict
    stream: bool
    custom_tools: set = field(default_factory=set)
    context: dict = field(default_factory=dict)


def parse_request(protocol, raw):
    require(isinstance(raw, dict), 'Request must be a JSON object')
    raw = copy.deepcopy(raw)
    model = raw.get('model')
    require(isinstance(model, str) and model.strip(), 'model is required')
    require(type(raw.get('stream', False)) is bool or (protocol == 'chat' and raw.get('stream') is None), 'stream must be boolean')
    if protocol == 'chat':
        from .chat import validate_request
        validate_request(raw)
        return Request(protocol, model, raw, bool(raw.get('stream', False)))
    if protocol == 'messages':
        from .messages import to_chat
        from .context import prepare
        prepared, metadata = prepare(raw)
        body = to_chat(prepared)
        metadata['omit_thinking'] = (prepared.get('thinking') or {}).get('display') in ('omitted', 'updates')
        return Request(protocol, model, body, bool(raw.get('stream', False)), context=metadata)
    for key in ('previous_response_id', 'conversation', 'background'):
        require(not raw.get(key), f'{key} is unsupported; send complete history with each request')
    require(raw.get('store') is not True, 'Server-side storage is unsupported; use store:false')
    require(not raw.get('context_management'), 'context_management is not yet supported')
    require(not raw.get('thinking') or raw['thinking'] == {'type': 'disabled'},
            'Extended thinking is not yet supported; disable it for this version')
    require(not raw.get('reasoning') or raw['reasoning'].get('effort') in (None, 'none'),
            'Responses reasoning is not yet supported')
    if 'n' in raw:
        require(raw['n'] == 1, 'Only n=1 is supported')
    if raw.get('text'):
        require(raw['text'].get('format', {}).get('type', 'text') == 'text',
                'Structured response formats are not yet supported')
    body = {'model': model, 'stream': True, 'messages': []}
    for key in ('temperature', 'top_p', 'seed', 'parallel_tool_calls', 'stop'):
        if key in raw:
            body[key] = raw[key]
    limit = raw.get('max_output_tokens', raw.get('max_tokens', raw.get('max_completion_tokens')))
    if limit is not None:
        require(type(limit) is int and limit > 0, 'Output token limit must be a positive integer')
        body['max_tokens'] = limit
    custom = set()
    tools = []
    for tool in raw.get('tools', []):
        require(isinstance(tool, dict), 'Invalid tool definition')
        if protocol == 'chat':
            require(tool.get('type') == 'function', 'Only function tools are supported')
            fn = tool['function']
        elif protocol == 'messages':
            require(tool.get('type', 'custom') == 'custom', 'Server-side tools are unsupported')
            fn = {'name': tool['name'], 'description': tool.get('description', ''),
                  'parameters': tool['input_schema']}
        elif tool.get('type') == 'function':
            fn = {k: tool[k] for k in ('name', 'description', 'parameters', 'strict') if k in tool}
        elif tool.get('type') == 'custom':
            # Freeform tools are transported as a function with one string argument.
            # Grammar enforcement remains a client responsibility.
            custom.add(tool['name'])
            fn = {'name': tool['name'], 'description': tool.get('description', ''),
                  'parameters': {'type': 'object', 'properties': {'input': {'type': 'string'}},
                                 'required': ['input'], 'additionalProperties': False}}
        else:
            raise GatewayError('Only function and custom tools are supported; built-in hosted tools are unavailable')
        require(isinstance(fn.get('name'), str) and fn['name'], 'Tool name is required')
        require(isinstance(fn.get('parameters', {}), dict), 'Tool parameters must be a JSON schema object')
        tools.append({'type': 'function', 'function': fn})
    if tools:
        body['tools'] = tools
    if 'tool_choice' in raw:
        choice = raw['tool_choice']
        if isinstance(choice, dict):
            if protocol == 'messages':
                if 'disable_parallel_tool_use' in choice:
                    body['parallel_tool_calls'] = not choice['disable_parallel_tool_use']
                choice = ({'type': 'function', 'function': {'name': choice['name']}}
                          if choice.get('type') == 'tool' else {'any': 'required'}.get(choice.get('type'), choice.get('type')))
            elif protocol == 'responses':
                require(choice.get('type') in ('function', 'custom'), 'Unsupported tool_choice')
                choice = {'type': 'function', 'function': {'name': choice['name']}}
        body['tool_choice'] = choice
    messages = body['messages']
    if protocol == 'responses':
        if raw.get('instructions'):
            messages.append({'role': 'system', 'content': text_content(raw['instructions'])})
        items = raw.get('input', [])
        if isinstance(items, str):
            items = [{'role': 'user', 'content': items}]
        require(isinstance(items, list), 'input must be text or an array')
        for item in items:
            kind = item.get('type', 'message')
            if kind == 'message':
                messages.append({'role': item['role'], 'content': text_content(item['content'])})
            elif kind in ('function_call', 'custom_tool_call'):
                value = item.get('arguments', '') if kind == 'function_call' else json.dumps({'input': item['input']})
                messages.append({'role': 'assistant', 'content': '', 'tool_calls': [
                    {'id': item['call_id'], 'type': 'function', 'function': {'name': item['name'], 'arguments': arguments(value)}}]})
            elif kind in ('function_call_output', 'custom_tool_call_output'):
                messages.append({'role': 'tool', 'tool_call_id': item['call_id'], 'content': text_content(item['output'])})
            else:
                raise GatewayError(f'Unsupported Responses input item: {kind}')
    elif protocol == 'messages':
        if raw.get('system'):
            messages.append({'role': 'system', 'content': text_content(raw['system'])})
        if 'stop_sequences' in raw:
            body['stop'] = raw['stop_sequences']
        for message in raw.get('messages', []):
            content = message['content']
            if isinstance(content, str):
                messages.append({'role': message['role'], 'content': content})
                continue
            require(isinstance(content, list), 'Invalid message content')
            parts, calls, results = [], [], []
            for block in content:
                kind = block.get('type')
                if kind == 'tool_use':
                    calls.append({'id': block['id'], 'type': 'function', 'function': {
                        'name': block['name'], 'arguments': arguments(block['input'])}})
                elif kind == 'tool_result':
                    result = text_content(block.get('content', ''))
                    if block.get('is_error'):
                        result = 'Tool error: ' + result
                    results.append({'role': 'tool', 'tool_call_id': block['tool_use_id'], 'content': result})
                else:
                    parts.append(text_content([block]))
            # Tool results must precede new user text in the same turn.
            messages.extend(results)
            if parts or calls:
                msg = {'role': message['role'], 'content': '\n'.join(parts)}
                if calls:
                    msg['tool_calls'] = calls
                messages.append(msg)
    else:
        require(isinstance(raw.get('messages'), list), 'messages must be an array')
        for message in raw['messages']:
            msg = copy.deepcopy(message)
            msg['content'] = text_content(msg.get('content') or '')
            if msg.get('tool_calls'):
                require(msg['role'] == 'assistant', 'Only assistant messages can contain tool_calls')
            messages.append(msg)
    require(messages, 'At least one message is required')
    for message in messages:
        require(message.get('role') in ('system', 'developer', 'user', 'assistant', 'tool'), 'Invalid message role')
        if message['role'] == 'developer':
            message['role'] = 'system'
    # A few Chat backends require parallel call history in one assistant message.
    merged = []
    for message in messages:
        if (merged and message.get('tool_calls') and not message['content']
                and merged[-1].get('tool_calls') and not merged[-1]['content']):
            merged[-1]['tool_calls'].extend(message['tool_calls'])
        else:
            merged.append(message)
    body['messages'] = merged
    return Request(protocol, model, body, raw.get('stream', False), custom)
