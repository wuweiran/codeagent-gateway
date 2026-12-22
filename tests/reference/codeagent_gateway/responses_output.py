"""Responses SSE conversion. Tool calls are committed only after argument validation."""
import json

from .errors import GatewayError
from .responses_history import PHASES, shell_action
from .streaming import Output, uid


def bad(message):
    return GatewayError(message, 502, 'upstream_protocol_error')


class ResponsesOutput(Output):
    def __init__(self, request):
        super().__init__(request)
        self.tool_identities = request.context.get('tool_identities', {})
        self.items = []
        self.slots = {}
        self.raw_usage = {}
        self.phase = None
        self.signature = ''
        self.unsigned_reasoning = False
        self.allowed_tools = request.context.get('selected_tools', {t['function']['name'] for t in request.body.get('tools', [])})
        self.search_tools = request.context.get('search_tools', set())
        self.shell_tools = request.context.get('shell_tools', set())

    def response(self, output, status='completed'):
        usage = None
        if self.raw_usage:
            usage = {'input_tokens': self.raw_usage.get('prompt_tokens', 0),
                     'output_tokens': self.raw_usage.get('completion_tokens', 0)}
            usage['total_tokens'] = usage['input_tokens'] + usage['output_tokens']
            for src, dst, field in (('prompt_tokens_details', 'input_tokens_details', 'cached_tokens'),
                                    ('completion_tokens_details', 'output_tokens_details', 'reasoning_tokens')):
                details = self.raw_usage.get(src) or {}
                if field in details:
                    usage[dst] = {field: details[field]}
        return {'id': self.id, 'object': 'response', 'created_at': self.created,
                'model': self.request.model, 'status': status, 'output': output,
                'error': None, 'incomplete_details': {'reason': 'content_filter' if self.finish == 'content_filter' else 'max_output_tokens'} if status == 'incomplete' else None,
                'parallel_tool_calls': self.request.body.get('parallel_tool_calls', True),
                'usage': usage if status != 'in_progress' else None, 'store': False,
                **self.request.context.get('response_options', {})}

    def text_events(self, kind, text):
        if not isinstance(text, str):
            raise bad('Upstream text/reasoning must be a string')
        if not text:
            return
        thinking = kind == 'reasoning'
        slot = kind if thinking else ('text', self.phase)
        if slot not in self.slots:
            index = len(self.items)
            self.slots[slot] = index
            item = ({'id': uid('rs_'), 'type': 'reasoning', 'summary': []} if thinking else
                    {'id': uid('msg_'), 'type': 'message', 'role': 'assistant', 'content': []})
            if not thinking and self.phase is not None:
                item['phase'] = self.phase
            item['status'] = 'in_progress'
            self.items.append(item)
            yield self.event('response.output_item.added', output_index=index, item=dict(item))
            part = {'type': 'summary_text', 'text': ''} if thinking else {'type': 'output_text', 'text': '', 'annotations': []}
            item['summary' if thinking else 'content'] = [part]
            fields = {'item_id': item['id'], 'output_index': index, 'summary_index' if thinking else 'content_index': 0}
            yield self.event('response.reasoning_summary_part.added' if thinking else 'response.content_part.added', **fields, part=dict(part))
        index = self.slots[slot]
        item = self.items[index]
        item['summary' if thinking else 'content'][0]['text'] += text
        fields = {'item_id': item['id'], 'output_index': index, 'summary_index' if thinking else 'content_index': 0}
        yield self.event('response.reasoning_summary_text.delta' if thinking else 'response.output_text.delta', **fields, delta=text)

    def refusal_events(self, text):
        if not isinstance(text, str):
            raise bad('Upstream refusal must be a string')
        if not text:
            return
        slot = ('refusal', self.phase)
        if slot not in self.slots:
            self.slots[slot] = len(self.items)
            item = {'id': uid('msg_'), 'type': 'message', 'role': 'assistant',
                    'status': 'in_progress', 'content': []}
            if self.phase is not None:
                item['phase'] = self.phase
            self.items.append(item)
            index = self.slots[slot]
            yield self.event('response.output_item.added', output_index=index, item=dict(item))
            item['content'] = [{'type': 'refusal', 'refusal': ''}]
            yield self.event('response.content_part.added', item_id=item['id'], output_index=index,
                             content_index=0, part=dict(item['content'][0]))
        index = self.slots[slot]
        item = self.items[index]
        item['content'][0]['refusal'] += text
        yield self.event('response.refusal.delta', item_id=item['id'], output_index=index,
                         content_index=0, delta=text)

    def tool_events(self, call):
        # Names/IDs may arrive after arguments. Wait for a known function identity;
        # custom tools still need JSON decoding before their freeform input is exposed.
        if call['name'] in self.request.custom_tools or call['name'] in self.search_tools or call['name'] in self.shell_tools:
            return
        if not call['id'] or call['name'] not in self.allowed_tools:
            return
        if 'output_index' not in call:
            if any(c is not call and c['id'] == call['id'] for c in self.calls.values()):
                raise bad('Duplicate upstream call ID')
            call['output_index'] = len(self.items)
            call['sent'] = 0
            item = {'id': uid('fc_'), 'type': 'function_call', 'call_id': call['id'],
                    **self.tool_identities.get(call['name'], {'name': call['name']}), 'arguments': '', 'status': 'in_progress'}
            self.items.append(item)
            yield self.event('response.output_item.added', output_index=call['output_index'], item=dict(item))
        item = self.items[call['output_index']]
        if ({k: item[k] for k in ('name', 'namespace') if k in item} !=
                self.tool_identities.get(call['name'], {'name': call['name']}) or item['call_id'] != call['id']):
            raise bad('Upstream changed an already streamed tool identity')
        delta = call['arguments'][call['sent']:]
        if delta:
            item['arguments'] = call['arguments']
            call['sent'] = len(call['arguments'])
            yield self.event('response.function_call_arguments.delta', item_id=item['id'],
                             output_index=call['output_index'], delta=delta)

    def events(self, upstream):
        yield self.event('response.created', response=self.response([], 'in_progress'))
        yield self.event('response.in_progress', response=self.response([], 'in_progress'))
        size = 0
        for chunk in upstream:
            if not isinstance(chunk, dict) or chunk.get('error') or chunk.get('type') == 'error' or chunk.get('success') is False:
                raise bad('Upstream returned an error event')
            usage = chunk.get('usage') or {}
            if not isinstance(usage, dict):
                raise bad('Invalid upstream usage')
            for key in ('prompt_tokens', 'completion_tokens'):
                if key in usage:
                    if type(usage[key]) is not int or usage[key] < 0:
                        raise bad('Invalid upstream token count')
                    self.raw_usage[key] = usage[key]
            for key, field in (('prompt_tokens_details', 'cached_tokens'), ('completion_tokens_details', 'reasoning_tokens')):
                if usage.get(key) is not None:
                    details = usage[key]
                    if not isinstance(details, dict) or (field in details and (type(details[field]) is not int or details[field] < 0)):
                        raise bad('Invalid upstream usage details')
                    self.raw_usage[key] = {**self.raw_usage.get(key, {}), **details}
            choices = chunk.get('choices') or []
            if not isinstance(choices, list):
                raise bad('Invalid upstream choices')
            for choice in choices:
                if choice.get('index', 0) != 0:
                    raise bad('Multiple upstream choices are unsupported')
                delta = choice.get('message') if 'message' in choice else choice.get('delta')
                delta = delta or {}
                if self.finish and any(delta.get(k) for k in ('content', 'thinking', 'reasoning_content', 'reasoning', 'tool_calls', 'refusal')):
                    raise bad('Upstream sent content after finish_reason')
                if delta.get('phase') is not None:
                    phase = delta['phase']
                    if phase not in PHASES:
                        raise bad('Invalid upstream message phase')
                    if phase != self.phase:
                        # A new phase starts a new output message, even if revisiting a phase.
                        self.slots.pop(('text', phase), None)
                        self.slots.pop(('refusal', phase), None)
                        self.phase = phase
                if delta.get('refusal') is not None:
                    yield from self.refusal_events(delta['refusal'])
                    size += len(delta['refusal'])
                thinking = delta.get('thinking')
                if isinstance(thinking, dict) and thinking.get('signature') is not None:
                    signature = thinking['signature']
                    if not isinstance(signature, str):
                        raise bad('Upstream thinking signature must be a string')
                    self.signature += signature
                    size += len(signature)
                reason = thinking.get('content') if isinstance(thinking, dict) else None
                if reason is None:
                    reason = delta.get('reasoning_content', delta.get('reasoning'))
                    if reason:
                        self.unsigned_reasoning = True
                if self.signature and self.unsigned_reasoning:
                    raise bad('Cannot associate a signature with mixed reasoning sources')
                for kind, text in (('reasoning', reason), ('text', delta.get('content'))):
                    if text is not None:
                        if not isinstance(text, str):
                            raise bad('Upstream text/reasoning must be a string')
                        size += len(text)
                        yield from self.text_events(kind, text)
                for ordinal, call in enumerate(delta.get('tool_calls') or []):
                    key = call.get('index', ordinal)
                    if type(key) is not int or key < 0:
                        raise bad('Invalid upstream tool index')
                    slot = self.calls.setdefault(key, {'id': '', 'name': '', 'arguments': ''})
                    if call.get('id'):
                        if slot['id'] and slot['id'] != call['id']:
                            raise bad('Upstream changed tool call ID')
                        slot['id'] = call['id']
                    fn = call.get('function') or {}
                    if 'output_index' in slot and fn.get('name'):
                        raise bad('Upstream changed an already streamed tool name')
                    for field, target in (('name', 'name'), ('arguments', 'arguments')):
                        value = fn.get(field) or ''
                        if not isinstance(value, str):
                            raise bad('Tool name and arguments must be strings')
                        slot[target] += value
                        size += len(value)
                    yield from self.tool_events(slot)
                if choice.get('finish_reason'):
                    if self.finish and self.finish != choice['finish_reason']:
                        raise bad('Conflicting upstream finish reasons')
                    self.finish = choice['finish_reason']
            if size > 8 * 1024 * 1024:
                raise bad('Upstream output limit exceeded')
        if self.finish not in ('stop', 'tool_calls', 'length', 'content_filter'):
            raise bad('Missing or unsupported upstream finish reason')
        if self.finish in ('length', 'content_filter') and any('output_index' in c for c in self.calls.values()):
            diagnostics = {
                'finish_reason': self.finish,
                'output_limits': self.request.context.get('upstream_output_limits'),
                'usage': self.raw_usage or None,
            }
            raise bad('Upstream truncated a streamed tool call; no tool completion was emitted; '
                      + json.dumps(diagnostics, ensure_ascii=True, separators=(',', ':')))
        if self.signature and 'reasoning' not in self.slots:
            raise bad('Upstream signature has no reasoning content')
        if self.signature and self.finish not in ('length', 'content_filter'):
            from .responses import encode_thinking
            item = self.items[self.slots['reasoning']]
            item['encrypted_content'] = encode_thinking(self.request.model, {
                'content': item['summary'][0]['text'], 'signature': self.signature})
        allowed = self.allowed_tools
        completed_calls = []
        ids = set()
        if self.finish not in ('length', 'content_filter'):
            for call in self.calls.values():
                if not isinstance(call['id'], str) or not call['id'] or call['id'] in ids or call['name'] not in allowed:
                    raise bad('Unknown tool, duplicate or missing call ID')
                ids.add(call['id'])
                try:
                    parsed = json.loads(call['arguments'])
                except ValueError:
                    raise bad('Tool arguments are not valid JSON') from None
                if not isinstance(parsed, dict):
                    raise bad('Tool arguments must be a JSON object')
                custom = call['name'] in self.request.custom_tools
                if custom and not isinstance(parsed.get('input'), str):
                    raise bad('Custom tool input must be a string')
                field = 'input' if custom else 'arguments'
                if 'output_index' in call:
                    item = self.items[call['output_index']]
                    item[field] = parsed['input'] if custom else call['arguments']
                else:
                    item = {'id': uid('ct_' if custom else 'fc_'),
                            'type': 'custom_tool_call' if custom else 'function_call', 'call_id': call['id'],
                            **self.tool_identities.get(call['name'], {'name': call['name']}), field: parsed['input'] if custom else call['arguments'], 'status': 'in_progress'}
                if call['name'] in self.search_tools:
                    item = {'id': uid('tsc_'), 'type': 'tool_search_call', 'call_id': call['id'],
                            'execution': 'client', 'arguments': parsed, 'status': 'in_progress'}
                if call['name'] in self.shell_tools:
                    try:
                        action = shell_action(parsed)
                    except GatewayError as exc:
                        raise bad(str(exc)) from None
                    item = {'id': uid('lsh_'), 'type': 'local_shell_call', 'call_id': call['id'],
                            'action': action, 'status': 'in_progress'}
                completed_calls.append((item, call.get('output_index')))
            if self.finish == 'tool_calls' and not completed_calls:
                raise bad('Upstream requested tools without a call')
        buffered_indices = set()
        for item, index in completed_calls:
            if index is None:
                buffered_indices.add(len(self.items))
                self.items.append(item)
        # Codex builds history from output_item.done, so finish in output order.
        for index, item in enumerate(self.items):
            if item['type'] in ('reasoning', 'message'):
                thinking = item['type'] == 'reasoning'
                part = item['summary' if thinking else 'content'][0]
                fields = {'item_id': item['id'], 'output_index': index, 'summary_index' if thinking else 'content_index': 0}
                if part['type'] == 'refusal':
                    yield self.event('response.refusal.done', **fields, refusal=part['refusal'])
                else:
                    yield self.event('response.reasoning_summary_text.done' if thinking else 'response.output_text.done', **fields, text=part['text'])
                yield self.event('response.reasoning_summary_part.done' if thinking else 'response.content_part.done', **fields, part=dict(part))
                item['status'] = 'incomplete' if self.finish in ('length', 'content_filter') else 'completed'
            elif item['type'] in ('tool_search_call', 'local_shell_call'):
                yield self.event('response.output_item.added', output_index=index, item=dict(item))
                item['status'] = 'completed'
            else:
                custom = item['type'] == 'custom_tool_call'
                field = 'input' if custom else 'arguments'
                event = 'response.custom_tool_call_input' if custom else 'response.function_call_arguments'
                fields = {'item_id': item['id'], 'output_index': index}
                if custom:
                    fields['call_id'] = item['call_id']
                if index in buffered_indices:
                    yield self.event('response.output_item.added', output_index=index, item=dict(item, **{field: ''}))
                    yield self.event(event + '.delta', **fields, delta=item[field])
                item['status'] = 'completed'
                yield self.event(event + '.done', **fields, **{field: item[field]})
            yield self.event('response.output_item.done', output_index=index, item=item)
        status = 'incomplete' if self.finish in ('length', 'content_filter') else 'completed'
        self.result = self.response(self.items, status)
        yield self.event('response.' + status, response=self.result)
