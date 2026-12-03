"""Messages stream state machine. Tools are provisional until successful message_stop."""
import json
from .errors import GatewayError


def bad(message):
    return GatewayError(message, 502, 'upstream_protocol_error')


def mapped_usage(usage):
    """Standard OpenAI prompt totals include prompt_tokens_details.cached_tokens."""
    result = {}
    for source, target in (('prompt_tokens', 'input_tokens'), ('completion_tokens', 'output_tokens')):
        value = usage.get(source)
        if value is not None:
            if type(value) is not int or value < 0:
                raise bad('Invalid upstream usage')
            result[target] = value
    details = usage.get('prompt_tokens_details') or {}
    if not isinstance(details, dict):
        raise bad('Invalid upstream prompt token details')
    cached = details.get('cached_tokens')
    if cached is not None:
        if type(cached) is not int or cached < 0:
            raise bad('Invalid upstream cached token usage')
        if 'input_tokens' in result:
            if cached > result['input_tokens']:
                raise bad('Cached tokens exceed total prompt tokens')
            result['input_tokens'] -= cached
            result['cache_read_input_tokens'] = cached
    return result


class MessagesStream:
    def __init__(self, owner):
        self.owner = owner
        self.content = []
        self.active = None
        self.calls = {}
        self.deferred = []
        self.ids = set()
        self.raw_usage = {}
        self.allowed = {t['function']['name'] for t in owner.request.body.get('tools', [])}

    def event(self, kind, **fields):
        return self.owner.event(kind, **fields)

    def close(self):
        if self.active is not None:
            if self.content[self.active]['type'] == 'thinking':
                yield self.event('content_block_delta', index=self.active,
                                 delta={'type': 'signature_delta', 'signature': self.content[self.active]['signature']})
            yield self.event('content_block_stop', index=self.active)
            self.active = None

    def text(self, kind, text, force=False):
        if not isinstance(text, str):
            raise bad('Non-string upstream text/reasoning')
        if not text and not force:
            return
        if self.active is not None and self.content[self.active]['type'] == 'tool_use':
            self.deferred.append((kind, text))
            return
        if kind == 'thinking' and self.owner.request.context.get('omit_thinking'):
            text = ''
        if self.active is None or self.content[self.active]['type'] != kind:
            yield from self.close()
            self.active = len(self.content)
            block = {'type': kind, kind: ''}
            if kind == 'thinking':
                block['signature'] = ''  # Explicitly unsigned; never forge an Anthropic signature.
            self.content.append(block)
            yield self.event('content_block_start', index=self.active, content_block=dict(block))
        self.content[self.active][kind] += text
        yield self.event('content_block_delta', index=self.active,
                         delta={'type': 'thinking_delta' if kind == 'thinking' else 'text_delta', kind: text})

    def signature(self, value):
        if not isinstance(value, str):
            raise bad('Non-string upstream thinking signature')
        if self.active is not None and self.content[self.active]['type'] == 'tool_use':
            self.deferred.append(('signature', value))
            return
        if self.active is None or self.content[self.active]['type'] != 'thinking':
            yield from self.text('thinking', '', force=True)
        self.content[self.active]['signature'] += value

    def emit_tool(self, call):
        if call['block'] is None:
            if not call['id'] or call['name'] not in self.allowed or not any(call['parts']):
                return  # Name and ID may be fragmented; wait until the declared name is known.
            if self.active is not None and self.content[self.active]['type'] == 'tool_use':
                return  # Hold interleaved calls until the active call has a validated end.
            yield from self.close()
            call['block'] = self.active = len(self.content)
            block = dict(type='tool_use', id=call['id'], name=call['name'], input={})
            self.content.append(block)
            yield self.event('content_block_start', index=self.active, content_block=dict(block))
        for part in call['parts'][call['sent']:]:
            if part:
                yield self.event('content_block_delta', index=call['block'],
                                 delta={'type': 'input_json_delta', 'partial_json': part})
        call['sent'] = len(call['parts'])

    def tool(self, item, position, emit=True):
        index = item.get('index', position)
        if type(index) is not int or not 0 <= index < 1024 or item.get('type', 'function') != 'function':
            raise bad('Invalid tool index or type')
        call = self.calls.setdefault(index, dict(id='', name='', parts=[], sent=0, block=None))
        ident = item.get('id')
        if ident:
            if not isinstance(ident, str) or (call['id'] and call['id'] != ident) or (not call['id'] and ident in self.ids):
                raise bad('Duplicate or changed tool call ID')
            call['id'] = ident
            self.ids.add(ident)
        fn = item.get('function') or {}
        name, args = fn.get('name') or '', fn.get('arguments') or ''
        if not isinstance(name, str) or not isinstance(args, str):
            raise bad('Invalid tool name/argument fragment')
        if name and call['block'] is not None:
            raise bad('Tool name changed after its block started')
        call['name'] += name
        call['parts'].append(args)
        if emit:
            yield from self.emit_tool(call)

    def finish(self, reason):
        if reason == 'length':
            if any(c['block'] is not None for c in self.calls.values()):
                raise bad('Tool arguments were truncated; discard all provisional tool calls')
            self.calls.clear()
        if self.calls and reason != 'tool_calls':
            raise bad('Tool calls returned without a tool_calls finish reason')
        if reason == 'tool_calls' and not self.calls:
            raise bad('Tool finish without tool calls')
        for call in self.calls.values():
            if not call['id'] or call['name'] not in self.allowed:
                raise bad('Unknown tool or missing tool call ID')
            try:
                call['parsed'] = json.loads(''.join(call['parts']))
                if not isinstance(call['parsed'], dict):
                    raise ValueError()
            except ValueError:
                raise bad('Invalid tool argument JSON; discard all provisional tool calls') from None
        # Validate ALL calls before closing any tool block or announcing success.
        for call in self.calls.values():
            if call['block'] is not None:
                self.content[call['block']]['input'] = call['parsed']
        yield from self.close()
        for call in self.calls.values():
            if call['block'] is None:
                yield from self.emit_tool(call)
                self.content[call['block']]['input'] = call['parsed']
                yield from self.close()
        deferred, self.deferred = self.deferred, []
        for kind, text in deferred:
            if kind == 'signature':
                yield from self.signature(text)
            else:
                yield from self.text(kind, text)
        yield from self.close()

    def events(self, chunks):
        yield self.event('message_start', message=self.owner.message([]))
        summary = self.owner.request.context.get('summary')
        if summary:
            self.content.append({'type': 'compaction', 'content': summary})
            yield self.event('content_block_start', index=0, content_block=dict(self.content[0]))
            yield self.event('content_block_stop', index=0)
        finish, total = None, 0
        for chunk in chunks:
            if not isinstance(chunk, dict) or chunk.get('error') or chunk.get('success') is False or chunk.get('type') == 'error':
                raise bad('Upstream returned an error event')
            total += len(json.dumps(chunk, ensure_ascii=False).encode())
            if total > 32 * 1024 * 1024:
                raise bad('Upstream output limit exceeded')
            usage = chunk.get('usage') or {}
            if not isinstance(usage, dict):
                raise bad('Invalid upstream usage object')
            self.raw_usage.update({k: v for k, v in usage.items() if v is not None})
            self.owner.usage.update(mapped_usage(self.raw_usage))
            if not isinstance(chunk.get('choices'), list):
                raise bad('Upstream is missing choices')
            for choice in chunk['choices']:
                if choice.get('index', 0) != 0 or finish is not None:
                    raise bad('Invalid choice index or content after completion')
                delta = choice.get('delta', choice.get('message'))
                if not isinstance(delta, dict):
                    raise bad('Upstream is missing message/delta')
                if delta.get('refusal') or delta.get('function_call') or delta.get('thinking_blocks'):
                    raise bad('Unsupported refusal, legacy tool call or provider-specific thinking blocks')
                thinking = delta.get('thinking')
                if thinking is not None:
                    if not isinstance(thinking, dict):
                        raise bad('Upstream thinking must be an object')
                    if not self.owner.request.body.get('enable_thinking'):
                        raise bad('Upstream returned thinking while disabled')
                    # The structured form wins over duplicate reasoning aliases.
                    reasoning = thinking.get('content', delta.get('reasoning_content', delta.get('reasoning', '')))
                    if reasoning is not None:
                        yield from self.text('thinking', reasoning)
                    if 'signature' in thinking:
                        yield from self.signature(thinking['signature'])
                else:
                    reasoning = delta.get('reasoning_content', delta.get('reasoning', '')) or ''
                    if reasoning:
                        if not self.owner.request.body.get('enable_thinking'):
                            raise bad('Upstream returned thinking while disabled')
                        yield from self.text('thinking', reasoning)
                yield from self.text('text', delta.get('content') or '')
                for position, call in enumerate(delta.get('tool_calls') or []):
                    yield from self.tool(call, position, emit=choice.get('finish_reason') != 'length')
                if choice.get('finish_reason') is not None:
                    finish = choice['finish_reason']
        if finish not in ('stop', 'length', 'tool_calls'):
            raise bad('Missing or unsupported upstream finish reason')
        yield from self.finish(finish)
        stop = {'stop': 'end_turn', 'length': 'max_tokens', 'tool_calls': 'tool_use'}[finish]
        if self.owner.request.context.get('paused'):
            stop = 'compaction'
        extra = self.owner.request.context.get('summary_usage', {})
        for key, value in mapped_usage(extra).items():
            self.owner.usage[key] = self.owner.usage.get(key, 0) + value
        self.owner.result = self.owner.message(self.content, stop)
        fields = {'delta': {'stop_reason': stop, 'stop_sequence': None}, 'usage': dict(self.owner.usage)}
        if self.owner.request.context.get('applied_edits'):
            fields['context_management'] = {'applied_edits': self.owner.request.context['applied_edits']}
        yield self.event('message_delta', **fields)
        yield self.event('message_stop')
