"""Messages text, image and function adapter. Protocol reference: Anthropic Messages API.

Independent implementation; no upstream project code is vendored.
"""
import base64
import binascii
import json
import math
from urllib.parse import urlsplit
import logging

from .errors import GatewayError, require


def text_block(block, path):
    require(isinstance(block, dict), f'{path}: content block must be an object')
    if block.get('type') != 'text':
        kind = block.get('type')
        actual = repr(kind[:120]) if isinstance(kind, str) else ('missing' if 'type' not in block else type(kind).__name__)
        raise GatewayError(f'{path}.type: expected text; received {actual}')
    require(isinstance(block.get('text'), str), f'{path}.text: expected a string')
    return block['text']


def text_blocks(value, path):
    if isinstance(value, str):
        return value
    require(isinstance(value, list), f'{path}: expected text or a block array')
    return ''.join(text_block(block, f'{path}[{index}]') for index, block in enumerate(value))


def image_part(block):
    source = block.get('source')
    require(isinstance(source, dict), 'Image requires a source object')
    if source.get('type') == 'base64':
        media, data = source.get('media_type'), source.get('data')
        require(media in ('image/jpeg', 'image/png', 'image/gif', 'image/webp'), 'Unsupported image media_type')
        require(isinstance(data, str) and data, 'Image requires nonempty base64 data')
        try:
            base64.b64decode(data, validate=True)
        except (ValueError, binascii.Error):
            raise GatewayError('Invalid base64 image data') from None
        url = f'data:{media};base64,{data}'
    elif source.get('type') == 'url':
        url = source.get('url')
        require(isinstance(url, str), 'Image URL must be a string')
        parsed = urlsplit(url)
        require(parsed.scheme in ('http', 'https') and parsed.hostname and not parsed.username and not parsed.password,
                'Image URL must be HTTP(S) without credentials')
    else:
        raise GatewayError('Only base64 and URL image sources are supported; file IDs are unavailable')
    # The gateway does not fetch the image. The selected upstream model receives the URL/data URI.
    return {'type': 'image_url', 'image_url': {'url': url}}


def user_part(block, path):
    require(isinstance(block, dict), f'{path}: content block must be an object')
    if block.get('type') == 'image':
        return image_part(block)
    return {'type': 'text', 'text': text_block(block, path)}


def user_parts(value, path):
    if isinstance(value, str):
        return [{'type': 'text', 'text': value}]
    require(isinstance(value, list), f'{path}: expected text or a block array')
    return [user_part(block, f'{path}[{index}]') for index, block in enumerate(value)]


def packed(parts):
    return ''.join(p['text'] for p in parts) if all(p['type'] == 'text' for p in parts) else parts


def structured_output(raw, body):
    config = raw.get('output_config')
    if config is None:
        config = {}
    require(isinstance(config, dict), 'output_config must be an object')
    unknown = set(config) - {'format', 'effort'}
    require(not unknown, 'Unsupported output_config fields: ' + ', '.join(sorted(unknown)))
    effort = config.get('effort')
    require(effort is None or (isinstance(effort, str) and effort in ('low', 'medium', 'high', 'xhigh', 'max')),
            'output_config.effort must be low, medium, high, xhigh, max or null')
    if effort is not None:
        body['reasoning_effort'] = effort  # Independent from enable_thinking; backend forwards the requested level.
    old, new = raw.get('output_format'), config.get('format')
    require(not (old is not None and new is not None), 'Use output_format or output_config.format, not both')
    value = old if old is not None else new
    if value is not None:
        require(isinstance(value, dict) and value.get('type') == 'json_schema' and isinstance(value.get('schema'), dict),
                'Structured output requires type:json_schema and an object schema')
        body['response_format'] = {'type': 'json_schema', 'json_schema': {
            'name': 'codeagent_output', 'strict': True, 'schema': value['schema']}}


def to_chat(raw):
    require(raw.get('store') is not True, 'Server-side storage is unsupported')
    require(raw.get('n', 1) == 1, 'Messages supports one output per request')
    for field in ('container', 'mcp_servers'):
        require(not raw.get(field), f'{field} requires an Anthropic server runtime and cannot be forwarded to CodeAgent')
    for key in ('context_management',):
        require(not raw.get(key), f'{key} is not yet supported')
    thinking = raw.get('thinking') or {'type': 'disabled'}
    require(isinstance(thinking, dict) and thinking.get('type') in ('disabled', 'enabled', 'adaptive'), 'Invalid thinking configuration')
    unknown = set(thinking) - {'type', 'budget_tokens', 'display'}
    require(not unknown, 'Unsupported thinking fields: ' + ', '.join(sorted(unknown)))
    display = thinking.get('display')
    require(display is None or display in ('summarized', 'omitted', 'updates'),
            'Unsupported thinking.display: ' + repr(display)[:80] + '; use summarized, omitted or updates')
    if display == 'updates':
        logging.getLogger('codeagent_gateway').debug('thinking.display=updates 使用普通 thinking 流；内部接口未提供独立进度摘要')
    require(display is None or thinking['type'] != 'disabled', 'thinking.display requires thinking enabled')
    if 'budget_tokens' in thinking:
        require(thinking['type'] == 'enabled' and type(thinking['budget_tokens']) is int and thinking['budget_tokens'] > 0,
                'thinking budget_tokens must be a positive integer for enabled thinking')
        logging.getLogger('codeagent_gateway').info('thinking 已启用；内部接口仅支持开关，budget_tokens 不作为硬限制')
    body = {'model': raw['model'], 'stream': True, 'stream_options': {'include_usage': True}, 'messages': []}
    body['enable_thinking'] = thinking['type'] != 'disabled'
    structured_output(raw, body)
    for key in ('temperature', 'top_p', 'max_tokens'):
        if key in raw:
            body[key] = raw[key]
    if 'max_tokens' in body:
        require(type(body['max_tokens']) is int and body['max_tokens'] > 0, 'max_tokens must be a positive integer')
    if raw.get('top_k') is not None:
        require(type(raw['top_k']) is int and raw['top_k'] >= 0, 'top_k must be a nonnegative integer')
        body['top_k'] = raw['top_k']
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
        require(type(tool.get('defer_loading', False)) is bool, 'defer_loading must be boolean')
        callers = tool.get('allowed_callers', ['direct'])
        require(isinstance(callers, list) and callers and all(c == 'direct' for c in callers),
                'Only allowed_callers:["direct"] is supported; server-side code execution is unavailable')
        if tool.get('defer_loading'):
            logging.getLogger('codeagent_gateway').debug('工具 %s：使用完整定义提前加载，不启用延迟工具搜索', name)
        names.add(name)
        fn = {'name': name, 'parameters': tool['input_schema']}
        require('description' not in tool or isinstance(tool['description'], str), 'Tool description must be text')
        require('strict' not in tool or type(tool['strict']) is bool, 'Tool strict must be boolean')
        for key in ('description', 'strict'):
            if key in tool:
                fn[key] = tool[key]
        if 'input_examples' in tool:
            examples = tool['input_examples']
            require(isinstance(examples, list) and all(isinstance(example, dict) for example in examples),
                    'input_examples must be an array of objects')
            if examples:
                fn['description'] = (fn.get('description') or '') + '\nExample inputs:\n' + json.dumps(examples, ensure_ascii=False)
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
        body['messages'].append({'role': 'system', 'content': text_blocks(raw['system'], 'system')})
    messages = raw.get('messages')
    require(isinstance(messages, list) and messages, 'messages must be a nonempty array')
    pending, used = set(), set()
    for index, message in enumerate(messages):
        require(isinstance(message, dict), f'messages[{index}] must be an object')
        role, content = message.get('role'), message.get('content')
        require(role in ('user', 'assistant', 'system', 'developer'),
                f'Unsupported messages[{index}].role: ' + repr(role)[:80])
        if 'output_config' in message:
            config = message['output_config']
            require(role == 'system' and isinstance(config, dict) and set(config) <= {'effort'},
                    f'messages[{index}].output_config only supports effort on system messages')
            # The beta effort-only system message changes a setting, not the
            # conversation. Like top-level effort, this is advisory for CodeAgent.
            structured_output({'output_config': config}, {})
            if config.get('effort') is not None:
                logging.getLogger('codeagent_gateway').debug('逐轮 effort 提示已接收；当前仅顶层 effort 映射到上游')
        if role in ('system', 'developer'):
            instruction = text_blocks(content if content is not None else [], f'messages[{index}].content')
            if instruction:
                require(not pending, 'System instructions cannot interrupt pending tool results')
                # Keep mid-conversation instructions at their original position.
                body['messages'].append({'role': 'system', 'content': instruction})
            continue
        if isinstance(content, str):
            require(not pending, 'Missing tool_result for preceding tool_use')
            body['messages'].append({'role': role, 'content': content})
            continue
        require(isinstance(content, list), 'Message content must be text or a block array')
        parts, calls, results, result_images, thoughts, signed_thoughts = [], [], [], [], [], []
        seen_text = False
        for block_index, block in enumerate(content):
            block_path = f'messages[{index}].content[{block_index}]'
            require(isinstance(block, dict), f'{block_path}: content block must be an object')
            kind = block.get('type')
            if kind == 'thinking':
                require(role == 'assistant' and isinstance(block.get('thinking'), str), 'Invalid thinking history')
                require(isinstance(block.get('signature'), str), 'Thinking history requires an explicit signature string (empty for unsigned)')
                if block['signature']:
                    signed_thoughts.append({'content': block['thinking'], 'signature': block['signature']})
                else:
                    thoughts.append(block['thinking'])
            elif kind == 'tool_result':
                require(role == 'user' and not seen_text, 'tool_result must precede user text')
                call_id = block.get('tool_use_id')
                require(isinstance(call_id, str) and call_id in pending, 'tool_result must reference a pending tool_use exactly once')
                require(type(block.get('is_error', False)) is bool, 'is_error must be boolean')
                pending.remove(call_id)
                result_parts = user_parts(block.get('content', ''), block_path + '.content')
                images = [p for p in result_parts if p['type'] == 'image_url']
                text = ''.join(p['text'] for p in result_parts if p['type'] == 'text')
                if images:
                    # Chat tool messages cannot portably carry images; attach them to a user turn
                    # after ALL tool results, explicitly associated with their originating call.
                    text += '\n[Images attached in the following user message for tool_use_id=' + call_id + ']'
                    result_images.extend([{'type': 'text', 'text': ('Failed tool result' if block.get('is_error') else 'Tool result') + ' with images, tool_use_id=' + call_id}, *result_parts])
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
                parts.append(user_part(block, block_path) if role == 'user' else {'type': 'text', 'text': text_block(block, block_path)})
                seen_text = True
        require(not pending, 'Missing tool_result for preceding tool_use')
        body['messages'].extend(results)
        if result_images:
            body['messages'].append({'role': 'user', 'content': result_images})
        if parts or calls or thoughts or signed_thoughts:
            item = {'role': role, 'content': packed(parts) if parts else None}
            if signed_thoughts:
                require(len(signed_thoughts) == 1 and not thoughts, 'Multiple or mixed signed thinking blocks cannot be represented by upstream thinking object')
                item['thinking'] = signed_thoughts[0]
            if thoughts:
                item['reasoning_content'] = ''.join(thoughts)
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
        result = dict(id=self.id, type='message', role='assistant', model=self.request.model,
                      content=content, stop_reason=stop, stop_sequence=None, usage=dict(self.usage))
        edits = self.request.context.get('applied_edits')
        if edits:
            result['context_management'] = {'applied_edits': edits}
        return result

    @staticmethod
    def event(kind, **fields):
        return kind, dict(type=kind, **fields)

    def events(self, chunks):
        from .messages_output import MessagesStream
        yield from MessagesStream(self).events(chunks)


def error_body(error):
    kind = ('authentication_error' if error.status == 401 else 'permission_error' if error.status == 403 else
            'not_found_error' if error.status == 404 else 'request_too_large' if error.status == 413 else
            'rate_limit_error' if error.status == 429 else 'invalid_request_error' if error.status < 500 else 'api_error')
    return {'type': 'error', 'error': {'type': kind, 'message': str(error)}}


def estimate_input_tokens(raw):
    """Offline text-only heuristic, never a model tokenizer or a usage measurement."""
    require(isinstance(raw, dict) and isinstance(raw.get('model'), str) and raw['model'].strip(), 'model is required')
    from .context import prepare
    prepared, _ = prepare(raw)
    body = to_chat(prepared)
    for message in body['messages']:
        content = message.get('content')
        if isinstance(content, list) and any(part.get('type') == 'image_url' for part in content):
            raise GatewayError('Image token counting requires a model-specific tokenizer; only text estimates are available', 400, 'invalid_request_error')
    counted = {key: body[key] for key in ('messages', 'tools', 'response_format') if key in body}
    # Include tool schemas, call/result history and serialization overhead. Different models
    # tokenize differently: this is a rough sizing hint, not a context-limit guarantee.
    size = len(json.dumps(counted, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
    return max(1, math.ceil(size / 3) + 8 * len(body['messages']))
