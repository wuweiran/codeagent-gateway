"""Explicit, stateless Messages context edits; token thresholds use local estimates."""
import copy
import json
import logging
import math

from .errors import GatewayError, require

LOG = logging.getLogger('codeagent_gateway')
PLACEHOLDER = '[Tool result cleared by context management; retrieve it again if needed.]'


def estimate(value):
    def images(item):
        if isinstance(item, dict):
            return item.get('type') in ('image', 'image_url') or any(images(v) for v in item.values())
        return isinstance(item, list) and any(images(v) for v in item)
    require(not images(value), 'Token-triggered context edits require text-only history; image token counts are unavailable')
    return math.ceil(len(json.dumps(value, ensure_ascii=False).encode('utf-8')) / 3)


def number(spec, name, kind, default, minimum=0):
    value = spec.get(name, {'type': kind, 'value': default})
    require(isinstance(value, dict) and value.get('type') == kind and type(value.get('value')) is int and value['value'] >= minimum,
            f'{name} requires type:{kind} and integer value >= {minimum}')
    return value['value']



def clear_thinking(messages, edit):
    require(set(edit) <= {'type', 'keep'}, 'Unsupported thinking clearing option')
    keep = edit.get('keep', {'type': 'thinking_turns', 'value': 1})
    if keep == 'all' or keep == {'type': 'all'}:
        return None
    require(isinstance(keep, dict) and set(keep) == {'type', 'value'}, 'Invalid thinking keep option')
    count = number(edit, 'keep', 'thinking_turns', 1, 1)
    turns, turn = [], 0
    for message in messages:
        require(isinstance(message, dict), 'Invalid message')
        content = message.get('content')
        tool_results_only = isinstance(content, list) and bool(content) and all(
            isinstance(block, dict) and block.get('type') == 'tool_result' for block in content)
        if message.get('role') == 'user' and not tool_results_only:
            turn += 1
        turns.append(turn)
    cleared_turns, cleared_tokens = set(), 0
    for message, message_turn in zip(messages, turns):
        content = message.get('content')
        if message.get('role') != 'assistant' or not isinstance(content, list) or message_turn > turn - count:
            continue
        retained = []
        for block in content:
            if isinstance(block, dict) and block.get('type') in ('thinking', 'redacted_thinking'):
                field = 'thinking' if block['type'] == 'thinking' else 'data'
                require(isinstance(block.get(field), str), 'Invalid thinking history')
                cleared_tokens += estimate(block)
                cleared_turns.add(message_turn)
            else:
                retained.append(block)
        message['content'] = retained
    if not cleared_turns:
        return None
    messages[:] = [m for m in messages if not (m.get('role') == 'assistant' and m.get('content') == [])]
    LOG.info('上下文：清理 %s 轮旧思考，保留最近 %s 轮；释放 token 为本地估算', len(cleared_turns), count)
    return {'type': 'clear_thinking_20251015', 'cleared_thinking_turns': len(cleared_turns),
            'cleared_input_tokens': cleared_tokens}


def prepare(raw):
    raw = copy.deepcopy(raw)
    require(not raw.get('compaction'), 'Server-side compaction is unsupported; let the client harness summarize and send its managed history')
    meta = {'applied_edits': []}
    messages = raw.get('messages')
    require(isinstance(messages, list) and messages, 'messages must be a nonempty array')
    for message in messages:
        if isinstance(message, dict) and isinstance(message.get('content'), list):
            require(not any(isinstance(block, dict) and block.get('type') == 'compaction'
                            for block in message['content']),
                    'Compaction blocks are unsupported; send the client summary as ordinary text with the retained history')
    spec = raw.pop('context_management', None)
    if spec is None:
        return raw, meta
    require(isinstance(spec, dict) and set(spec) <= {'edits'} and isinstance(spec.get('edits'), list), 'Invalid context_management.edits')
    for index, edit in enumerate(spec['edits']):
        require(isinstance(edit, dict), 'Invalid context edit')
        kind = edit.get('type')
        if kind == 'clear_thinking_20251015':
            require(index == 0, 'clear_thinking_20251015 must be the first context edit')
            applied = clear_thinking(raw['messages'], edit)
            if applied:
                meta['applied_edits'].append(applied)
        elif kind == 'compact_20260112':
            raise GatewayError('compact_20260112 is unsupported; use the client harness for conversation compaction')
        elif kind == 'clear_tool_uses_20250919':
            require(set(edit) <= {'type', 'trigger', 'keep', 'exclude_tools', 'clear_at_least', 'clear_tool_inputs'}, 'Unsupported tool clearing option')
            require(edit.get('clear_tool_inputs', False) is False, 'clear_tool_inputs is not supported; tool inputs remain intact')
            keep = number(edit, 'keep', 'tool_uses', 3)
            excluded = edit.get('exclude_tools', [])
            require(isinstance(excluded, list) and all(isinstance(x, str) for x in excluded), 'exclude_tools must be strings')
            uses, results = {}, []
            for message in raw['messages']:
                for block in message.get('content', []) if isinstance(message.get('content'), list) else []:
                    if block.get('type') == 'tool_use':
                        uses[block.get('id')] = block.get('name')
                    elif block.get('type') == 'tool_result' and block.get('tool_use_id') in uses and uses[block['tool_use_id']] not in excluded and block.get('content') != PLACEHOLDER:
                        results.append(block)
            trigger = edit.get('trigger', {'type': 'input_tokens', 'value': 100000})
            require(isinstance(trigger, dict) and trigger.get('type') in ('input_tokens', 'tool_uses'), 'Unsupported clear trigger')
            threshold = number(edit, 'trigger', trigger['type'], 100000, 1)
            minimum = number(edit, 'clear_at_least', 'input_tokens', 0)
            measured = len(results) if trigger['type'] == 'tool_uses' else estimate({k: raw[k] for k in ('system', 'messages', 'tools') if k in raw})
            if measured < threshold:
                continue
            candidates = results[:max(0, len(results)-keep)]
            # Estimate only if token statistics/thresholds are needed; never delete images to guess their size.
            cleared = sum(max(0, estimate(b.get('content', ''))-estimate(PLACEHOLDER)) for b in candidates)
            if not candidates or cleared < minimum:
                continue
            for block in candidates:
                block['content'] = PLACEHOLDER
            meta['applied_edits'].append({'type': kind, 'cleared_tool_uses': len(candidates), 'cleared_input_tokens': cleared})
            LOG.info('上下文：清理 %s 个旧工具结果，保留最近 %s 个；释放 token 为本地估算', len(candidates), keep)
        else:
            raise GatewayError(f'Unsupported context edit: {kind}')
    return raw, meta
