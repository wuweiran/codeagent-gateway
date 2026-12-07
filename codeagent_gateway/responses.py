"""Stateless Responses request helpers; execution and conversation state stay in the client."""
import logging
import json

from .errors import require
from .messages import image_part

LOG = logging.getLogger('codeagent_gateway')


def content(value):
    if isinstance(value, str):
        return value
    require(isinstance(value, list), 'Responses content must be text or a block array')
    parts = []
    for block in value:
        require(isinstance(block, dict), 'Invalid Responses content block')
        kind = block.get('type')
        if kind in ('input_text', 'output_text', 'text'):
            require(isinstance(block.get('text'), str), 'Text block requires text')
            parts.append({'type': 'text', 'text': block['text']})
        elif kind == 'refusal':
            require(isinstance(block.get('refusal'), str), 'Refusal block requires text')
            parts.append({'type': 'text', 'text': block['refusal']})
        elif kind == 'input_image':
            url = block.get('image_url')
            require(not block.get('file_id') and isinstance(url, str), 'Images require image_url; file IDs are unavailable')
            if url.startswith('data:'):
                header, sep, data = url.partition(',')
                require(sep and header.endswith(';base64'), 'Image data URI must contain base64')
                source = {'type': 'base64', 'media_type': header[5:-7], 'data': data}
            else:
                source = {'type': 'url', 'url': url}
            part = image_part({'source': source})
            detail = block.get('detail', 'auto')
            require(detail in ('auto', 'low', 'high'), 'Unsupported image detail')
            part['image_url']['detail'] = detail
            parts.append(part)
        else:
            require(False, f'Unsupported Responses content block: {kind}')
    return parts if any(p['type'] == 'image_url' for p in parts) else ''.join(p['text'] for p in parts)


def options(raw, body):
    reasoning = raw.get('reasoning')
    if reasoning is None:
        reasoning = {}
    require(isinstance(reasoning, dict), 'reasoning must be an object')
    unknown = set(reasoning) - {'effort', 'summary', 'context'}
    require(not unknown, 'Unsupported reasoning field: ' + ', '.join(sorted(unknown)))
    effort = reasoning.get('effort')
    require(effort in (None, 'none', 'minimal', 'low', 'medium', 'high', 'xhigh'), 'Invalid reasoning.effort')
    require(reasoning.get('summary') in (None, 'auto', 'concise', 'detailed'), 'Invalid reasoning.summary')
    require(reasoning.get('context') in (None, 'auto', 'current_turn', 'all_turns'), 'Invalid reasoning.context')
    # Codex sends context=all_turns. Like LiteLLM's chat bridge, extract only
    # parameters the upstream understands; context has no chat equivalent.
    # Keep supplied plaintext history intact rather than silently pruning it.
    if reasoning.get('context') is not None:
        LOG.debug('Responses reasoning.context 为上游不支持的提示；保留客户端提供的明文推理历史')
    if effort is not None:
        body['reasoning_effort'] = effort
        body['enable_thinking'] = effort != 'none'
    text = raw.get('text') or {}
    require(isinstance(text, dict) and set(text) <= {'format', 'verbosity'}, 'Invalid text options')
    require(text.get('verbosity') in (None, 'low', 'medium', 'high'), 'Invalid text.verbosity')
    if text.get('verbosity') is not None:
        LOG.debug('Responses text.verbosity 为展示提示，内部接口不保证执行')
    fmt = text.get('format') or {'type': 'text'}
    require(isinstance(fmt, dict), 'text.format must be an object')
    kind = fmt.get('type')
    require(kind in ('text', 'json_object', 'json_schema'), 'Unsupported text.format')
    if kind == 'json_schema':
        require(isinstance(fmt.get('name'), str) and fmt['name'], 'JSON schema requires name')
        require(isinstance(fmt.get('schema'), dict), 'JSON schema requires schema object')
        require(fmt.get('strict') is None or type(fmt['strict']) is bool, 'strict must be boolean')
        body['response_format'] = {'type': kind, 'json_schema': {
            k: fmt[k] for k in ('name', 'schema', 'description', 'strict') if k in fmt}}
    elif kind == 'json_object':
        body['response_format'] = {'type': kind}
    require(raw.get('truncation') in (None, 'disabled'), 'Automatic history truncation is unavailable; use truncation:disabled')
    body['stream_options'] = {'include_usage': True}


def reasoning_text(item):
    require(not item.get('encrypted_content'), 'Encrypted reasoning cannot be replayed to CodeAgent; send plaintext history')
    blocks = item.get('content') or item.get('summary') or []
    require(isinstance(blocks, list), 'Invalid reasoning history')
    parts = []
    for block in blocks:
        require(isinstance(block, dict) and block.get('type') in ('reasoning_text', 'summary_text')
                and isinstance(block.get('text'), str), 'Invalid reasoning text block')
        parts.append(block['text'])
    return ''.join(parts)


# A versioned serialization carrier, not encryption or an OpenAI reasoning blob.
# Like LiteLLM's thinking-block bridge, preserve only a real upstream signature.
REASONING_PREFIX = 'codeagent_thinking_v1:'


def encode_thinking(model, thinking):
    return REASONING_PREFIX + json.dumps({'model': model, 'thinking': thinking},
                                         ensure_ascii=False, separators=(',', ':'))


def reasoning_message(item, model):
    carrier = item.get('encrypted_content')
    if not carrier:
        value = reasoning_text(item)
        return {'role': 'assistant', 'content': None, 'reasoning_content': value} if value else None
    require(isinstance(carrier, str) and carrier.startswith(REASONING_PREFIX)
            and len(carrier) <= 8 * 1024 * 1024,
            'Only gateway-issued reasoning carriers can be replayed; OpenAI encrypted reasoning is unsupported')
    try:
        data = json.loads(carrier[len(REASONING_PREFIX):])
    except ValueError:
        require(False, 'Invalid reasoning carrier')
    require(isinstance(data, dict) and data.get('model') == model, 'Reasoning carrier model mismatch')
    thinking = data.get('thinking')
    require(isinstance(thinking, dict) and set(thinking) == {'content', 'signature'}
            and isinstance(thinking['content'], str) and isinstance(thinking['signature'], str)
            and bool(thinking['signature']), 'Invalid signed reasoning carrier')
    return {'role': 'assistant', 'content': None, 'thinking': thinking}


def removed_tools(item):
    """Recognize only Codex's standalone developer removal notice, not user prose."""
    if item.get('type', 'message') != 'message' or item.get('role') != 'developer':
        return set(), set()
    value = item.get('content')
    if isinstance(value, list):
        if not all(isinstance(b, dict) and b.get('type') in ('input_text', 'text')
                   and isinstance(b.get('text'), str) for b in value):
            return set(), set()
        value = ''.join(b['text'] for b in value)
    if not isinstance(value, str):
        return set(), set()
    headers = {
        'The following tools are no longer available. Do not call them:': 'tools',
        'The following namespaces are no longer available. Do not call tools in them unless those tools are declared in a later update:': 'namespaces',
    }
    removed = {'tools': set(), 'namespaces': set()}
    for section in value.strip().split('\n\n'):
        lines = section.splitlines()
        if not lines or lines[0] not in headers or len(lines) < 2:
            return set(), set()
        for line in lines[1:]:
            if not line.startswith('- ') or not line[2:] or line[2:] != line[2:].strip():
                return set(), set()
            removed[headers[lines[0]]].add(line[2:])
    return removed['tools'], removed['namespaces']


def custom_description(tool):
    description = tool.get('description', '')
    require(isinstance(description, str), 'Tool description must be text')
    fmt = tool.get('format')
    if fmt is None:
        return description
    require(isinstance(fmt, dict), 'Custom tool format must be an object')
    if fmt.get('type') == 'text':
        return description
    require(fmt.get('type') == 'grammar' and fmt.get('syntax') in ('lark', 'regex'), 'Unsupported custom tool format')
    require(isinstance(fmt.get('definition'), str) and fmt['definition'], 'Custom grammar requires definition')
    return (description + '\n\nThe input string must follow this ' + fmt['syntax'] +
            ' grammar:\n' + fmt['definition'])


def tool_identity(name, namespace=None):
    """Stable, bounded chat name; retain the original identity for Responses."""
    import hashlib
    import re
    import json
    require(isinstance(name, str) and bool(name), 'Tool name is required')
    require(namespace is None or isinstance(namespace, str) and bool(namespace), 'Invalid tool namespace')
    if namespace is None:
        return name
    identity = json.dumps([namespace, name], ensure_ascii=False).encode()
    prefix = re.sub(r'[^a-zA-Z0-9_-]', '_', namespace + '__' + name)[:43]
    return prefix + '_' + hashlib.sha256(identity).hexdigest()[:20]


def tool_declarations(raw):
    """Merge Responses Lite declarations by identity, latest definition wins.

    Codex declares changed namespace members incrementally. Other members remain
    available; exact Codex developer removal notices revoke future calls only.
    """
    definitions, identities = {}, {}

    def add(batch, update=False):
        require(isinstance(batch, list), 'tools must be an array')
        seen = set()
        for declaration in batch:
            require(isinstance(declaration, dict), 'Invalid tool definition')
            namespace = None
            description = ''
            members = [declaration]
            if declaration.get('type') == 'namespace':
                namespace = declaration.get('name')
                require(isinstance(namespace, str) and bool(namespace), 'Namespace requires name')
                description = declaration.get('description', '')
                require(isinstance(description, str), 'Namespace description must be text')
                members = declaration.get('tools')
                require(isinstance(members, list), 'Namespace tools must be an array')
            for member in members:
                require(isinstance(member, dict), 'Invalid namespace member')
                require(member.get('type') in ('function', 'custom'),
                        'Only function and custom tools are supported; built-in hosted tools are unavailable')
                name = member.get('name')
                alias = tool_identity(name, namespace)
                identity = {'name': name, **({'namespace': namespace} if namespace else {})}
                if namespace is None and member.get('_loaded_deferred'):
                    identity['namespace'] = name
                require(alias not in seen, 'Duplicate tool name')
                seen.add(alias)
                require(alias not in identities or identities[alias] == identity, 'Tool name collision')
                require(update or alias not in definitions, 'Duplicate tool name')
                tool = dict(member, name=alias)
                if namespace:
                    detail = member.get('description', '')
                    require(isinstance(detail, str), 'Tool description must be text')
                    tool['description'] = '\n\n'.join(filter(None, [namespace + '.' + name, description, detail]))
                definitions[alias] = tool
                identities[alias] = identity

    add(raw.get('tools', []))
    items = raw.get('input', [])
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get('type') == 'additional_tools':
                require(item.get('role') in ('developer', 'system'), 'additional_tools requires developer or system role')
                add(item.get('tools'), update=True)
            elif isinstance(item, dict):
                removed, namespaces = removed_tools(item)
                for alias in list(definitions):
                    identity = identities[alias]
                    full_name = '.'.join(identity[k] for k in ('namespace', 'name') if k in identity)
                    if full_name in removed or identity.get('namespace') in namespaces:
                        del definitions[alias]
    return list(definitions.values()), identities
