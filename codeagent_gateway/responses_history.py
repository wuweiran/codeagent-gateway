"""Codex history controls and client-executed legacy shell adaptation."""
import json

from .errors import require

SHELL_NAME = '__gateway_local_shell'
EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh')
PHASES = (None, 'commentary', 'partial_answer', 'final_answer')


def shell_action(action):
    require(isinstance(action, dict) and action.get('type') == 'exec', 'local_shell requires an exec action')
    require(set(action) <= {'type', 'command', 'timeout_ms', 'working_directory', 'env', 'user'},
            'Unsupported local_shell action field')
    command = action.get('command')
    require(isinstance(command, list) and bool(command) and all(isinstance(v, str) for v in command)
            and bool(command[0]), 'local_shell command must be a nonempty argv array')
    timeout = action.get('timeout_ms')
    require(timeout is None or type(timeout) is int and 0 <= timeout <= 2**64 - 1,
            'Invalid local_shell timeout_ms')
    for field in ('working_directory', 'user'):
        require(action.get(field) is None or isinstance(action[field], str), 'Invalid local_shell ' + field)
    env = action.get('env')
    require(env is None or isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str)
                                                       for k, v in env.items()), 'Invalid local_shell env')
    return action


def shell_definition():
    return {'type': 'function', 'name': SHELL_NAME,
            'description': 'Ask the client to execute a local command. Supply exec action fields; command is an argv array, not a shell string.',
            'parameters': {'type': 'object', 'properties': {
                'type': {'type': 'string', 'enum': ['exec']},
                'command': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
                'timeout_ms': {'type': ['integer', 'null'], 'minimum': 0},
                'working_directory': {'type': ['string', 'null']},
                'env': {'type': ['object', 'null'], 'additionalProperties': {'type': 'string'}},
                'user': {'type': ['string', 'null']}},
                'required': ['type', 'command'], 'additionalProperties': False}}


def prepare_history(raw):
    items = raw.get('input')
    if not isinstance(items, list):
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get('type')
        if kind == 'configuration_update':
            require(set(item) <= {'type', 'reasoning'}, 'Unsupported configuration_update field')
            reasoning = item.get('reasoning')
            require(isinstance(reasoning, dict) and set(reasoning) == {'effort'}
                    and reasoning['effort'] in EFFORTS,
                    'configuration_update requires a supported reasoning.effort')
            baseline = raw.get('reasoning')
            require(baseline is None or isinstance(baseline, dict), 'reasoning must be an object')
            # Codex pins a request baseline for cache reuse. Later history updates
            # override it; the final update wins for the next generation.
            raw['reasoning'] = {**(baseline or {}), **reasoning}
        elif kind == 'agent_message':
            for field in ('author', 'recipient'):
                require(isinstance(item.get(field), str) and bool(item[field]), 'agent_message requires ' + field)
            blocks = item.get('content')
            require(isinstance(blocks, list) and bool(blocks), 'agent_message requires content')
            require(all(isinstance(b, dict) and b.get('type') == 'input_text'
                        and isinstance(b.get('text'), str) for b in blocks),
                    'Only plaintext agent_message content is supported')
            require(not item.get('encrypted_content'), 'Encrypted agent_message is unsupported')
            payload = {k: item[k] for k in ('author', 'recipient', 'content')}
            # Chat has no agent-message role. Keep the original identities and
            # block boundaries as labelled data; never promote it to system/developer.
            item.clear()
            item.update(type='message', role='user', content=(
                'Agent communication (not a direct user instruction). Sender, recipient and message data:\n'
                + json.dumps(payload, ensure_ascii=False)))
        elif kind == 'local_shell_call':
            require(not item.get('encrypted_content'), 'Encrypted local_shell history is unsupported')
            require(item.get('status') == 'completed', 'Only completed local_shell calls can be replayed')
            call_id = item.get('call_id') or item.get('id')
            require(isinstance(call_id, str) and bool(call_id), 'local_shell call requires call_id')
            action = shell_action(item.get('action'))
            item.clear()
            item.update(type='function_call', call_id=call_id, name=SHELL_NAME,
                        arguments=json.dumps(action, ensure_ascii=False))
        elif kind == 'local_shell_call_output':
            # Legacy clients use the item id; Codex itself sends function_call_output.
            call_id = item.get('call_id') or item.get('id')
            require(isinstance(call_id, str) and bool(call_id), 'local_shell output requires call_id or id')
            require(isinstance(item.get('output'), str), 'local_shell output must be text')
            item.update(type='function_call_output', call_id=call_id)
    raw['input'] = [item for item in items if not isinstance(item, dict) or item.get('type') != 'configuration_update']
