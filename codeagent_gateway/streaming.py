"""SSE framing and incremental text output. Tool arguments are validated before emission."""
import json
import time
import uuid

from .errors import GatewayError


def uid(prefix):
    return prefix + uuid.uuid4().hex


def read_events(response, require_done=False):
    if 'text/event-stream' not in response.headers.get('Content-Type', '').lower():
        data = response.read(8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024:
            raise GatewayError('Upstream response too large', 502, 'upstream_error')
        yield json.loads(data)
        return
    lines, size = [], 0
    while True:
        raw = response.readline(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise GatewayError('Upstream SSE line too large', 502, 'upstream_error')
        if not raw:
            if lines:
                value = '\n'.join(lines)
                if value == '[DONE]':
                    if hasattr(response, 'finish_stream'):
                        response.finish_stream()
                    return
                yield json.loads(value)
            if require_done:
                raise GatewayError('Upstream SSE ended without [DONE]', 502, 'incomplete_upstream_stream')
            return
        line = raw.decode('utf-8').rstrip('\r\n')
        if not line:
            if lines:
                value = '\n'.join(lines)
                lines, size = [], 0
                if value == '[DONE]':
                    if hasattr(response, 'finish_stream'):
                        response.finish_stream()
                    return
                yield json.loads(value)
        elif line.startswith('data:'):
            lines.append(line[5:].lstrip(' '))
            size += len(line)
            if size > 2 * 1024 * 1024:
                raise GatewayError('Upstream SSE event too large', 502, 'upstream_error')


class Output:
    def __init__(self, request):
        self.request = request
        self.id = uid({'chat': 'chatcmpl-', 'messages': 'msg_', 'responses': 'resp_'}[request.protocol])
        self.created = int(time.time())
        self.text = ''
        self.calls = {}
        self.finish = None
        self.usage = {'prompt_tokens': 0, 'completion_tokens': 0}
        self.message_id = uid('msg_')
        self.sequence = 0
        self.result = None

    def event(self, kind, **fields):
        value = {'type': kind, **fields}
        if self.request.protocol == 'responses':
            value['sequence_number'] = self.sequence
            self.sequence += 1
        return kind, value

    def response(self, output, status='completed'):
        return {'id': self.id, 'object': 'response', 'created_at': self.created,
                'model': self.request.model, 'status': status, 'output': output,
                'error': None, 'incomplete_details': {'reason': 'max_output_tokens'} if status == 'incomplete' else None,
                'parallel_tool_calls': self.request.body.get('parallel_tool_calls', True),
                'usage': {'input_tokens': self.usage['prompt_tokens'], 'output_tokens': self.usage['completion_tokens'],
                          'total_tokens': sum(self.usage.values())}, 'store': False}

    def chat(self, delta=None, finish=None):
        return {'id': self.id, 'object': 'chat.completion.chunk', 'created': self.created,
                'model': self.request.model, 'choices': [{'index': 0, 'delta': delta or {}, 'finish_reason': finish}]}

    def message(self, content, stop=None):
        return {'id': self.id, 'type': 'message', 'role': 'assistant', 'model': self.request.model,
                'content': content, 'stop_reason': stop, 'stop_sequence': None,
                'usage': {'input_tokens': self.usage['prompt_tokens'], 'output_tokens': self.usage['completion_tokens']}}

    def events(self, upstream):
        if self.request.protocol == 'responses':
            from .responses_output import ResponsesOutput
            output = ResponsesOutput(self.request)
            yield from output.events(upstream)
            self.result = output.result
            return
        if self.request.protocol == 'messages':
            from .messages import MessagesOutput
            output = MessagesOutput(self.request)
            yield from output.events(upstream)
            self.result = output.result
            return
        protocol = self.request.protocol
        if protocol == 'responses':
            yield self.event('response.created', response=self.response([], 'in_progress'))
            yield self.event('response.in_progress', response=self.response([], 'in_progress'))
        elif protocol == 'messages':
            yield self.event('message_start', message=self.message([]))
        else:
            yield None, self.chat({'role': 'assistant', 'content': ''})
        for chunk in upstream:
            if not isinstance(chunk, dict) or chunk.get('error') or chunk.get('type') == 'error' or chunk.get('success') is False:
                raise GatewayError('Upstream returned an error event', 502, 'upstream_error')
            usage = chunk.get('usage') or {}
            for key in self.usage:
                if key in usage:
                    self.usage[key] = int(usage[key])
            for choice in chunk.get('choices', []):
                if choice.get('index', 0) != 0:
                    raise GatewayError('Multiple upstream choices are unsupported', 502, 'upstream_error')
                full = 'message' in choice
                delta = choice.get('message') if full else choice.get('delta')
                delta = delta or {}
                text = delta.get('content') or ''
                if not isinstance(text, str):
                    raise GatewayError('Upstream returned non-text content', 502, 'upstream_error')
                if text:
                    if not self.text:
                        if protocol == 'messages':
                            yield self.event('content_block_start', index=0, content_block={'type': 'text', 'text': ''})
                        elif protocol == 'responses':
                            yield self.event('response.output_item.added', output_index=0, item={
                                'id': self.message_id, 'type': 'message', 'role': 'assistant', 'status': 'in_progress', 'content': []})
                            yield self.event('response.content_part.added', item_id=self.message_id, output_index=0,
                                             content_index=0, part={'type': 'output_text', 'text': '', 'annotations': []})
                    self.text += text
                    if protocol == 'chat':
                        yield None, self.chat({'content': text})
                    elif protocol == 'messages':
                        yield self.event('content_block_delta', index=0, delta={'type': 'text_delta', 'text': text})
                    else:
                        yield self.event('response.output_text.delta', item_id=self.message_id, output_index=0,
                                         content_index=0, delta=text)
                for index, call in enumerate(delta.get('tool_calls') or []):
                    key = call.get('index', index)
                    slot = self.calls.setdefault(key, {'id': '', 'name': '', 'arguments': ''})
                    if call.get('id'):
                        slot['id'] = call['id']
                    fn = call.get('function') or {}
                    slot['name'] += fn.get('name') or ''
                    arg = fn.get('arguments') or ''
                    slot['arguments'] += arg if isinstance(arg, str) else json.dumps(arg, ensure_ascii=False)
                if choice.get('finish_reason'):
                    self.finish = choice['finish_reason']
                elif full:
                    self.finish = 'tool_calls' if self.calls else 'stop'
                if len(self.text) + sum(len(c['arguments']) for c in self.calls.values()) > 8 * 1024 * 1024:
                    raise GatewayError('Upstream output limit exceeded', 502, 'upstream_error')
        if self.finish not in ('stop', 'tool_calls', 'length'):
            raise GatewayError('Upstream stream did not finish normally', 502, 'incomplete_upstream_stream')
        if self.finish == 'length':
            self.calls = {}  # Never execute a potentially incomplete tool call.
        allowed = {tool['function']['name'] for tool in self.request.body.get('tools', [])}
        for call in self.calls.values():
            if not call['id'] or call['name'] not in allowed:
                raise GatewayError('Upstream returned an unknown tool or missing call ID', 502, 'invalid_tool_call')
            try:
                call['parsed'] = json.loads(call['arguments'])
                if not isinstance(call['parsed'], dict):
                    raise ValueError()
                if call['name'] in self.request.custom_tools and not isinstance(call['parsed'].get('input'), str):
                    raise ValueError()
            except ValueError:
                raise GatewayError('Upstream tool arguments are not a valid JSON object', 502, 'invalid_tool_call') from None
        if self.finish == 'tool_calls' and not self.calls:
            raise GatewayError('Upstream requested tool use without a tool call', 502, 'invalid_tool_call')
        if protocol == 'chat':
            calls = [{'id': c['id'], 'type': 'function', 'function': {'name': c['name'], 'arguments': c['arguments']}}
                     for c in self.calls.values()]
            if calls:
                yield None, self.chat({'tool_calls': [dict(index=i, **c) for i, c in enumerate(calls)]})
            reason = 'length' if self.finish == 'length' else 'tool_calls' if calls else 'stop'
            final = self.chat(finish=reason)
            final['usage'] = dict(self.usage, total_tokens=sum(self.usage.values()))
            yield None, final
            self.result = {'id': self.id, 'object': 'chat.completion', 'created': self.created,
                           'model': self.request.model, 'usage': final['usage'], 'choices': [{'index': 0,
                           'message': dict(role='assistant', content=self.text, **({'tool_calls': calls} if calls else {})),
                           'finish_reason': reason}]}
        elif protocol == 'messages':
            content = []
            if self.text:
                content.append({'type': 'text', 'text': self.text})
                yield self.event('content_block_stop', index=0)
            for call in self.calls.values():
                index = len(content)
                block = {'type': 'tool_use', 'id': call['id'], 'name': call['name'], 'input': call['parsed']}
                content.append(block)
                yield self.event('content_block_start', index=index, content_block=dict(block, input={}))
                yield self.event('content_block_delta', index=index, delta={'type': 'input_json_delta', 'partial_json': call['arguments']})
                yield self.event('content_block_stop', index=index)
            stop = 'max_tokens' if self.finish == 'length' else 'tool_use' if self.calls else 'end_turn'
            self.result = self.message(content, stop)
            yield self.event('message_delta', delta={'stop_reason': stop, 'stop_sequence': None}, usage=self.result['usage'])
            yield self.event('message_stop')
        else:
            output = []
            if self.text:
                part = {'type': 'output_text', 'text': self.text, 'annotations': []}
                item = {'id': self.message_id, 'type': 'message', 'role': 'assistant', 'status': 'completed', 'content': [part]}
                output.append(item)
                yield self.event('response.output_text.done', item_id=self.message_id, output_index=0, content_index=0, text=self.text)
                yield self.event('response.content_part.done', item_id=self.message_id, output_index=0, content_index=0, part=part)
                yield self.event('response.output_item.done', output_index=0, item=item)
            for call in self.calls.values():
                index = len(output)
                custom = call['name'] in self.request.custom_tools
                field = 'input' if custom else 'arguments'
                value = call['parsed']['input'] if custom else call['arguments']
                item = {'id': uid('ct_' if custom else 'fc_'), 'type': 'custom_tool_call' if custom else 'function_call',
                        'call_id': call['id'], 'name': call['name'], field: value, 'status': 'completed'}
                output.append(item)
                yield self.event('response.output_item.added', output_index=index, item=dict(item, status='in_progress', **{field: ''}))
                event = 'response.custom_tool_call_input' if custom else 'response.function_call_arguments'
                yield self.event(event + '.delta', item_id=item['id'], output_index=index, delta=value)
                yield self.event(event + '.done', item_id=item['id'], output_index=index, **{field: value})
                yield self.event('response.output_item.done', output_index=index, item=item)
            status = 'incomplete' if self.finish == 'length' else 'completed'
            self.result = self.response(output, status)
            yield self.event('response.' + status, response=self.result)
