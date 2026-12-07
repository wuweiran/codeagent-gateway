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
        metadata['omit_thinking'] = (prepared.get('thinking') or {}).get('display') == 'omitted'
        return Request(protocol, model, body, bool(raw.get('stream', False)), context=metadata)
    require(protocol == 'responses', 'Unknown protocol')
    require(raw.get('n', 1) == 1, 'Only n=1 is supported')
    for key in ('previous_response_id', 'conversation', 'background'):
        require(not raw.get(key), f'{key} is unsupported; send complete history with each request')
    require(raw.get('store') is not True, 'Server-side storage is unsupported; use store:false')
    require(not raw.get('context_management'), 'context_management is not yet supported')
    require(not raw.get('thinking') or raw['thinking'] == {'type': 'disabled'},
            'Extended thinking is not yet supported; disable it for this version')
    body = {'model': model, 'stream': True, 'messages': []}
    for key in ('temperature', 'top_p', 'seed', 'parallel_tool_calls', 'stop'):
        if key in raw:
            body[key] = raw[key]
    limit = raw.get('max_output_tokens', raw.get('max_tokens', raw.get('max_completion_tokens')))
    if limit is not None:
        require(type(limit) is int and limit > 0, 'Output token limit must be a positive integer')
        body['max_tokens'] = limit
    from .responses import content, options, reasoning_message, custom_description, tool_declarations, tool_identity
    from .responses_history import prepare_history, PHASES, SHELL_NAME
    prepare_history(raw)
    options(raw, body)
    from .responses_tools import prepare_search, select_tools, reference_name
    search_tools = prepare_search(raw)
    custom = set()
    tools = []
    declarations, tool_identities = tool_declarations(raw)
    for tool in declarations:
        require(isinstance(tool, dict), 'Invalid tool definition')
        if tool.get('type') == 'function':
            fn = {k: tool[k] for k in ('name', 'description', 'parameters', 'strict') if k in tool}
        elif tool.get('type') == 'custom':
            # Freeform tools are transported as a function with one string argument.
            # Grammar is a model instruction; the upstream does not enforce it.
            require(isinstance(tool.get('name'), str) and tool['name'], 'Tool name is required')
            custom.add(tool['name'])
            fn = {'name': tool['name'], 'description': custom_description(tool),
                  'parameters': {'type': 'object', 'properties': {'input': {'type': 'string'}},
                                 'required': ['input'], 'additionalProperties': False}}
        else:
            raise GatewayError('Only function and custom tools are supported; built-in hosted tools are unavailable')
        require(isinstance(fn.get('name'), str) and fn['name'], 'Tool name is required')
        require(not any(t['function']['name'] == fn['name'] for t in tools), 'Duplicate tool name')
        require(isinstance(fn.get('parameters', {}), dict), 'Tool parameters must be a JSON schema object')
        tools.append({'type': 'function', 'function': fn})
    if tools:
        body['tools'] = tools
    selected_tools = select_tools(raw, body, tool_identities, custom, search_tools)
    messages = body['messages']
    if protocol == 'responses':
        if raw.get('instructions'):
            messages.append({'role': 'system', 'content': text_content(raw['instructions'])})
        items = raw.get('input', [])
        if isinstance(items, str):
            items = [{'role': 'user', 'content': items}]
        require(isinstance(items, list), 'input must be text or an array')
        pending, seen, images_pending = set(), set(), []
        for item in items:
            require(isinstance(item, dict), 'Responses input items must be objects')
            kind = item.get('type', 'message')
            require(kind == 'reasoning' or not item.get('encrypted_content'), 'Encrypted input items are unsupported')
            if kind == 'additional_tools':
                # Already collected into the upstream tool catalog; not a chat message.
                continue
            if kind not in ('function_call_output', 'custom_tool_call_output') and images_pending:
                require(not pending, 'All parallel tool results must precede the next message')
                messages.append({'role': 'user', 'content': images_pending})
                images_pending = []
            if kind == 'message':
                require(not pending or item.get('role') == 'assistant', 'Missing tool results before the next message')
                phase = item.get('phase')
                require(phase in PHASES, 'Invalid message phase')
                require(phase is None or item.get('role') == 'assistant', 'Only assistant messages can have phase')
                messages.append({'role': item.get('role'), 'content': content(item.get('content')),
                                 **({'phase': phase} if phase is not None else {})})
            elif kind == 'reasoning':
                message = reasoning_message(item, model)
                if message:
                    messages.append(message)
            elif kind in ('function_call', 'custom_tool_call'):
                require(isinstance(item.get('call_id'), str) and item['call_id'] and item['call_id'] not in seen, 'Missing or duplicate call_id')
                require(isinstance(item.get('name'), str) and item['name'], 'Tool call requires name')
                require(isinstance(item.get('arguments' if kind == 'function_call' else 'input'), str), 'Tool call payload must be a string')
                pending.add(item['call_id'])
                seen.add(item['call_id'])
                value = item.get('arguments', '') if kind == 'function_call' else json.dumps({'input': item['input']})
                messages.append({'role': 'assistant', 'content': None, 'tool_calls': [
                    {'id': item['call_id'], 'type': 'function', 'function': {'name': reference_name(item, tool_identities), 'arguments': arguments(value)}}]})
            elif kind in ('function_call_output', 'custom_tool_call_output'):
                require(isinstance(item.get('call_id'), str) and item['call_id'] in pending, 'Tool output requires a matching call_id in history')
                pending.remove(item['call_id'])
                result = content(item.get('output'))
                images = [p for p in result if p['type'] == 'image_url'] if isinstance(result, list) else []
                result_text = ''.join(p['text'] for p in result if p['type'] == 'text') if isinstance(result, list) else result
                messages.append({'role': 'tool', 'tool_call_id': item['call_id'], 'content': result_text})
                if images:
                    images_pending.extend([{'type': 'text', 'text': 'Images from tool result ' + item['call_id']}, *images])
            else:
                raise GatewayError(f'Unsupported Responses input item: {kind}')
        require(not pending, 'Missing tool results in history')
        if images_pending:
            messages.append({'role': 'user', 'content': images_pending})
    require(messages, 'At least one message is required')
    for message in messages:
        require(message.get('role') in ('system', 'developer', 'user', 'assistant', 'tool'), 'Invalid message role')
        if message['role'] == 'developer':
            message['role'] = 'system'
    # Responses splits one assistant turn into reasoning, message and tool items.
    merged = []
    for message in messages:
        if (merged and message['role'] == 'assistant' and merged[-1]['role'] == 'assistant'
                and not ('phase' in message and 'phase' in merged[-1] and message['phase'] != merged[-1]['phase'])
                and not (message.get('thinking') and (merged[-1].get('thinking') or merged[-1].get('reasoning_content')))
                and not (message.get('reasoning_content') and merged[-1].get('thinking'))):
            prior = merged[-1]
            for key in ('phase', 'thinking'):
                if key in message:
                    prior[key] = message[key]
            if message.get('content'):
                require(not isinstance(prior.get('content'), list) and not isinstance(message['content'], list),
                        'Adjacent multimodal assistant messages are unsupported')
                prior['content'] = (prior.get('content') or '') + message['content']
            if message.get('reasoning_content'):
                prior['reasoning_content'] = prior.get('reasoning_content', '') + message['reasoning_content']
            if message.get('tool_calls'):
                prior.setdefault('tool_calls', []).extend(message['tool_calls'])
        else:
            merged.append(message)
    body['messages'] = merged
    return Request(protocol, model, body, raw.get('stream', False), custom, {'tool_identities': tool_identities, 'selected_tools': selected_tools, 'search_tools': search_tools, 'shell_tools': {SHELL_NAME} & {t['function']['name'] for t in tools}, 'response_options': {k: raw[k] for k in ('reasoning', 'text', 'instructions', 'metadata') if k in raw}})
