"""Text/function Messages adapter. Protocol reference: Anthropic Messages API.

Independent implementation; no upstream project code is vendored.
"""
import json
import logging

from .errors import GatewayError, require


def text_blocks(value):
    if isinstance(value, str):
        return value
    require(isinstance(value, list), 'Messages content must be text or a block array')
    parts = []
    for block in value:
        require(isinstance(block, dict) and block.get('type') == 'text',
                'Only text and function tools are supported; images and thinking are not yet supported')
        require(isinstance(block.get('text'), str), 'Text block requires text')
        parts.append(block['text'])
    return ''.join(parts)


def to_chat(raw):
    require(raw.get('store') is not True, 'Server-side storage is unsupported')
    require(raw.get('n', 1) == 1, 'Messages supports one output per request')
    for key in ('context_management', 'output_config', 'output_format'):
        require(not raw.get(key), f'{key} is not yet supported')
    require(not raw.get('thinking') or raw['thinking'] == {'type': 'disabled'},
            'Thinking is not yet supported; disable it for this version')
    body = {'model': raw['model'], 'stream': True, 'stream_options': {'include_usage': True}, 'messages': []}
    for key in ('temperature', 'top_p', 'max_tokens'):
        if key in raw:
            body[key] = raw[key]
    if 'max_tokens' in body:
        require(type(body['max_tokens']) is int and body['max_tokens'] > 0, 'max_tokens must be a positive integer')
    require(raw.get('top_k') is None, 'top_k has no portable Chat Completions equivalent')
    if 'stop_sequences' in raw:
        require(isinstance(raw['stop_sequences'], list) and all(isinstance(x, str) for x in raw['stop_sequences']),
                'stop_sequences must be a string array')
        body['stop'] = raw['stop_sequences']
    tools = raw.get('tools', [])
    require(isinstance(tools, list), 'tools must be an array')
    names = set()
    for tool in tools:
        require(isinstance(tool, dict) and tool.get('type', 'custom') == 'custom', 'Only custom function tools are supported')
        name = tool.get('name')
        require(isinstance(name, str) and name and name not in names, 'Tool names must be nonempty and unique')
        require(isinstance(tool.get('input_schema'), dict), 'Tool input_schema must be an object')
        require(not tool.get('defer_loading') and not tool.get('allowed_callers'), 'Deferred and programmatic tools are not yet supported')
        names.add(name)
        fn = {'name': name, 'parameters': tool['input_schema']}
        for key in ('description', 'strict'):
            if key in tool:
                fn[key] = tool[key]
        body.setdefault('tools', []).append({'type': 'function', 'function': fn})
    choice = raw.get('tool_choice')
    if choice is not None:
        require(isinstance(choice, dict) and choice.get('type') in ('auto', 'any', 'none', 'tool'), 'Invalid tool_choice')
        kind = choice['type']
        require(kind == 'none' or bool(tools), 'tool_choice requires tools')
        if kind == 'tool':
            require(choice.get('name') in names, 'tool_choice names an unknown tool')
            body['tool_choice'] = {'type': 'function', 'function': {'name': choice['name']}}
        else:
            body['tool_choice'] = {'any': 'required'}.get(kind, kind)
        if 'disable_parallel_tool_use' in choice:
            require(type(choice['disable_parallel_tool_use']) is bool, 'disable_parallel_tool_use must be boolean')
            body['parallel_tool_calls'] = not choice['disable_parallel_tool_use']
    if raw.get('system'):
        body['messages'].append({'role': 'system', 'content': text_blocks(raw['system'])})
    messages = raw.get('messages')
    require(isinstance(messages, list) and messages, 'messages must be a nonempty array')
    pending, used = set(), set()
    for message in messages:
        require(isinstance(message, dict) and message.get('role') in ('user', 'assistant'), 'Messages roles must be user or assistant')
        role, content = message['role'], message.get('content')
        if isinstance(content, str):
            require(not pending, 'Missing tool_result for preceding tool_use')
            body['messages'].append({'role': role, 'content': content})
            continue
        require(isinstance(content, list), 'Message content must be text or a block array')
        parts, calls, results = [], [], []
        seen_text = False
        for block in content:
            require(isinstance(block, dict), 'Invalid content block')
            kind = block.get('type')
            if kind == 'tool_result':
                require(role == 'user' and not seen_text, 'tool_result must precede user text')
                call_id = block.get('tool_use_id')
                require(isinstance(call_id, str) and call_id in pending, 'tool_result must reference a pending tool_use exactly once')
                require(type(block.get('is_error', False)) is bool, 'is_error must be boolean')
                pending.remove(call_id)
                text = text_blocks(block.get('content', ''))
                if block.get('is_error'):
                    text = 'Tool error: ' + text
                results.append({'role': 'tool', 'tool_call_id': call_id, 'content': text})
            elif kind == 'tool_use':
                require(role == 'assistant', 'tool_use requires assistant role')
                call_id, name = block.get('id'), block.get('name')
                require(isinstance(call_id, str) and call_id and call_id not in used, 'tool_use IDs must be nonempty and unique')
                require(isinstance(name, str) and name and isinstance(block.get('input'), dict), 'tool_use requires name and object input')
                used.add(call_id)
                calls.append({'id': call_id, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(block['input'], ensure_ascii=False)}})
            else:
                parts.append(text_blocks([block]))
                seen_text = True
        require(not pending, 'Missing tool_result for preceding tool_use')
        body['messages'].extend(results)
        if parts or calls:
            item = {'role': role, 'content': ''.join(parts) if parts else None}
            if calls:
                item['tool_calls'] = calls
                pending.update(c['id'] for c in calls)
            body['messages'].append(item)
    require(not pending, 'Missing tool_result for preceding tool_use')
    return body


class MessagesOutput:
    def __init__(self, request):
        from .streaming import uid
        self.request = request
        self.id = uid('msg_')
        self.result = None
        self.usage = {'input_tokens': 0, 'output_tokens': 0}

    def message(self, content, stop=None):
        return dict(id=self.id, type='message', role='assistant', model=self.request.model,
                    content=content, stop_reason=stop, stop_sequence=None, usage=dict(self.usage))

    @staticmethod
    def event(kind, **fields):
        return kind, dict(type=kind, **fields)

    def events(self, chunks):
        yield self.event('message_start', message=self.message([]))
        calls, content, finish, usage_keys = {}, [], None, set()
        text_open = False
        total = 0
        allowed = {t['function']['name'] for t in self.request.body.get('tools', [])}
        for chunk in chunks:
            if not isinstance(chunk, dict) or chunk.get('error') or chunk.get('type') == 'error' or chunk.get('success') is False:
                raise GatewayError('Upstream returned an error event', 502, 'upstream_error')
            total += len(json.dumps(chunk, ensure_ascii=False).encode('utf-8'))
            if total > 32 * 1024 * 1024:
                raise GatewayError('Upstream output limit exceeded', 502, 'upstream_error')
            for source, target in (('prompt_tokens', 'input_tokens'), ('completion_tokens', 'output_tokens')):
                value = (chunk.get('usage') or {}).get(source)
                if value is not None:
                    if type(value) is not int or value < 0:
                        raise GatewayError('Invalid upstream usage', 502, 'upstream_protocol_error')
                    self.usage[target] = value
                    usage_keys.add(target)
            choices = chunk.get('choices')
            if not isinstance(choices, list):
                raise GatewayError('Upstream response is missing choices', 502, 'upstream_protocol_error')
            for choice in choices:
                if choice.get('index', 0) != 0 or finish is not None:
                    raise GatewayError('Unexpected choice after completion or invalid choice index', 502, 'upstream_protocol_error')
                delta = choice.get('delta', choice.get('message'))
                if not isinstance(delta, dict):
                    raise GatewayError('Upstream response is missing message/delta', 502, 'upstream_protocol_error')
                if delta.get('reasoning_content') or delta.get('thinking_blocks') or delta.get('reasoning'):
                    raise GatewayError('Upstream returned thinking despite thinking being disabled', 502, 'upstream_protocol_error')
                text = delta.get('content') or ''
                if not isinstance(text, str):
                    raise GatewayError('Upstream returned non-text content', 502, 'upstream_protocol_error')
                if delta.get('function_call'):
                    raise GatewayError('Legacy function_call output is unsupported; use tool_calls', 502, 'upstream_protocol_error')
                if delta.get('refusal'):
                    raise GatewayError('Upstream refused the request', 502, 'upstream_refusal')
                if text:
                    if not text_open:
                        content.append({'type': 'text', 'text': ''})
                        text_open = True
                        yield self.event('content_block_start', index=len(content)-1, content_block={'type': 'text', 'text': ''})
                    content[-1]['text'] += text
                    yield self.event('content_block_delta', index=len(content)-1, delta={'type': 'text_delta', 'text': text})
                for position, call in enumerate(delta.get('tool_calls') or []):
                    index = call.get('index', position)
                    if type(index) is not int or not 0 <= index < 1024 or call.get('type', 'function') != 'function':
                        raise GatewayError('Invalid upstream tool index/type', 502, 'invalid_tool_call')
                    slot = calls.setdefault(index, {'id': '', 'name': '', 'parts': []})
                    if call.get('id'):
                        if slot['id'] and slot['id'] != call['id']:
                            raise GatewayError('Upstream changed a tool call ID', 502, 'invalid_tool_call')
                        slot['id'] = call['id']
                    fn = call.get('function') or {}
                    name, args = fn.get('name', ''), fn.get('arguments', '')
                    name = '' if name is None else name
                    args = '' if args is None else args
                    if not isinstance(name, str) or not isinstance(args, str):
                        raise GatewayError('Tool name and argument fragments must be strings', 502, 'invalid_tool_call')
                    slot['name'] += name
                    slot['parts'].append(args)
                # Process the payload first: the final chunk can include both content and finish_reason.
                if choice.get('finish_reason') is not None:
                    finish = choice['finish_reason']
        if finish not in ('stop', 'length', 'tool_calls'):
            raise GatewayError('Upstream stream ended without a supported finish reason', 502, 'incomplete_upstream_stream')
        if text_open:
            yield self.event('content_block_stop', index=len(content)-1)
        if finish == 'length':
            calls.clear()  # A truncated tool invocation must never be presented as executable.
        if calls and finish != 'tool_calls':
            raise GatewayError('Tool calls returned without tool_calls finish reason', 502, 'invalid_tool_call')
        ids = set()
        for call in calls.values():
            if not isinstance(call['id'], str) or not call['id'] or call['id'] in ids or call['name'] not in allowed:
                raise GatewayError('Unknown tool, duplicate or missing tool call ID', 502, 'invalid_tool_call')
            ids.add(call['id'])
            try:
                parsed = json.loads(''.join(call['parts']))
                if not isinstance(parsed, dict):
                    raise ValueError()
            except ValueError:
                raise GatewayError('Upstream tool arguments are not a valid JSON object', 502, 'invalid_tool_call') from None
            call['parsed'] = parsed
        if finish == 'tool_calls' and not calls:
            raise GatewayError('Upstream requested tools without any tool calls', 502, 'invalid_tool_call')
        for call in calls.values():
            index = len(content)
            block = dict(type='tool_use', id=call['id'], name=call['name'], input=call['parsed'])
            content.append(block)
            yield self.event('content_block_start', index=index, content_block=dict(block, input={}))
            for part in call['parts']:
                if part:
                    yield self.event('content_block_delta', index=index, delta={'type': 'input_json_delta', 'partial_json': part})
            yield self.event('content_block_stop', index=index)
        if len(usage_keys) != 2:
            logging.getLogger('codeagent_gateway').debug('Messages 上游未提供完整 usage；缺失字段使用协议占位值 0，不代表实际用量')
        stop = {'stop': 'end_turn', 'length': 'max_tokens', 'tool_calls': 'tool_use'}[finish]
        self.result = self.message(content, stop)
        yield self.event('message_delta', delta={'stop_reason': stop, 'stop_sequence': None}, usage=dict(self.usage))
        yield self.event('message_stop')


def error_body(error):
    kind = ('authentication_error' if error.status == 401 else 'permission_error' if error.status == 403 else
            'not_found_error' if error.status == 404 else 'request_too_large' if error.status == 413 else
            'rate_limit_error' if error.status == 429 else 'invalid_request_error' if error.status < 500 else 'api_error')
    return {'type': 'error', 'error': {'type': kind, 'message': str(error)}}
