"""Client-executed Responses tool discovery and selection for a chat upstream."""
import json
from .errors import require
from .responses import tool_identity
from .responses_history import SHELL_NAME, shell_definition

SEARCH_NAME = '__gateway_client_tool_search'


def prepare_search(raw):
    searches = []
    def has_search(value):
        if isinstance(value, dict):
            return value.get('type') == 'tool_search' or any(has_search(v) for k, v in value.items() if k in ('tools', 'input'))
        return isinstance(value, list) and any(has_search(v) for v in value)
    deferred_mode = has_search(raw)
    deferred_names = set()

    def declarations(batch, from_search=False, nested=False):
        require(isinstance(batch, list), 'tools must be an array')
        result = []
        for tool in batch:
            require(isinstance(tool, dict), 'Invalid tool definition')
            kind = tool.get('type')
            if kind == 'local_shell':
                require(not nested and not from_search, 'local_shell must be a top-level tool declaration')
                require(set(tool) == {'type'}, 'Unsupported local_shell declaration field')
                result.append(shell_definition())
            elif kind == 'tool_search':
                require(not from_search, 'Search results cannot declare another tool search')
                require(tool.get('execution') == 'client', 'Only client-executed tool search is supported')
                require(not searches, 'Only one client tool search declaration is supported')
                params = tool.get('parameters') or {'type': 'object', 'properties': {
                    'query': {'type': 'string'}, 'limit': {'type': 'integer'}}, 'required': ['query']}
                require(isinstance(params, dict), 'Tool search parameters must be a schema object')
                searches.append(SEARCH_NAME)
                result.append({'type': 'function', 'name': SEARCH_NAME,
                               'description': tool.get('description') or 'Search deferred tools. The client loads matching tools for the next turn.',
                               'parameters': params})
            elif kind == 'namespace':
                require(type(tool.get('defer_loading', False)) is bool, 'defer_loading must be boolean')
                if deferred_mode and tool.get('defer_loading') and not from_search:
                    continue
                members = declarations(tool.get('tools'), from_search, nested=True)
                if members:
                    result.append(dict(tool, tools=members))
            else:
                require(tool.get('name') not in (SEARCH_NAME, SHELL_NAME), 'Reserved tool name')
                require(type(tool.get('defer_loading', False)) is bool, 'defer_loading must be boolean')
                if not nested and not from_search and tool.get('defer_loading'):
                    deferred_names.add(tool.get('name'))
                if from_search or not deferred_mode or not tool.get('defer_loading'):
                    result.append(dict(tool, _loaded_deferred=bool(from_search and not nested and (tool.get('defer_loading') or tool.get('name') in deferred_names))))
        return result

    raw['tools'] = declarations(raw.get('tools', []))
    items = raw.get('input')
    if isinstance(items, list):
        expanded = []
        for item in items:
            expanded.append(item)
            if not isinstance(item, dict):
                continue
            kind = item.get('type')
            if kind == 'additional_tools':
                item['tools'] = declarations(item.get('tools'))
            elif kind in ('tool_search_call', 'tool_search_output'):
                require(item.get('execution') == 'client', 'Only client-executed tool search history is supported')
                require(isinstance(item.get('call_id'), str) and item['call_id'], 'Tool search requires call_id')
                if kind == 'tool_search_call':
                    args = item.get('arguments')
                    require(isinstance(args, (dict, str)), 'Invalid tool search arguments')
                    item.update(type='function_call', name=SEARCH_NAME,
                                arguments=json.dumps(args) if isinstance(args, dict) else args)
                else:
                    require(item.get('status') == 'completed', 'Tool search output must be completed')
                    found = declarations(item.get('tools'), from_search=True)
                    expanded.append({'type': 'additional_tools', 'role': 'developer', 'tools': found})
                    item.update(type='function_call_output', output=json.dumps({'loaded_tools': found}, ensure_ascii=False))
        raw['input'] = expanded
    return set(searches)


def select_tools(raw, body, identities, custom, searches):
    choice = raw.get('tool_choice', 'auto')
    available = {t['function']['name']: t for t in body.get('tools', [])}

    def resolve(ref):
        require(isinstance(ref, dict), 'Invalid tool choice entry')
        kind = ref.get('type')
        if kind == 'local_shell':
            require(SHELL_NAME in available, 'Undeclared local_shell tool')
            return {SHELL_NAME}
        if kind == 'tool_search':
            require(SEARCH_NAME in available and SEARCH_NAME in searches, 'Undeclared tool search')
            return {SEARCH_NAME}
        if kind == 'namespace':
            matched = {name for name, identity in identities.items() if identity.get('namespace') == ref.get('name') and name in available}
            require(bool(matched), 'Unknown namespace in tool_choice')
            return matched
        require(kind in ('function', 'custom'), 'Unsupported tool_choice')
        name = reference_name(ref, identities)
        require(name in available, 'tool_choice references an unavailable tool')
        require((name in custom) == (kind == 'custom'), 'tool_choice type does not match declaration')
        return {name}

    selected = set(available)
    if isinstance(choice, dict) and choice.get('type') == 'allowed_tools':
        mode = choice.get('mode')
        require(mode in ('auto', 'required'), 'Invalid allowed_tools mode')
        refs = choice.get('tools')
        require(isinstance(refs, list) and bool(refs), 'allowed_tools requires a nonempty tools array')
        selected = set().union(*(resolve(ref) for ref in refs))
        body['tools'] = [t for name, t in available.items() if name in selected]
        body['tool_choice'] = mode
    elif isinstance(choice, dict):
        require(choice.get('type') != 'namespace', 'Use allowed_tools to select a namespace')
        selected = resolve(choice)
        body['tool_choice'] = {'type': 'function', 'function': {'name': next(iter(selected))}}
    else:
        require(choice in ('auto', 'none', 'required'), 'Invalid tool_choice')
        require(choice != 'required' or bool(available), 'Required tool_choice needs tools')
        body['tool_choice'] = choice
        if choice == 'none':
            selected = set()
    return selected


def reference_name(ref, identities):
    name, namespace = ref.get('name'), ref.get('namespace')
    fallback = tool_identity(name, namespace)
    identity = {'name': name, **({'namespace': namespace} if namespace else {})}
    return next((alias for alias, value in identities.items() if value == identity), fallback)
