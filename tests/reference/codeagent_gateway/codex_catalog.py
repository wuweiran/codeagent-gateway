"""Codex model discovery, independent of the OpenAI/Anthropic model list."""
import json
from functools import lru_cache
from importlib.resources import files


@lru_cache(maxsize=1)
def instructions():
    from pathlib import Path
    return (Path(__file__).resolve().parents[3] / 'assets/codex_instructions.md').read_text(encoding='utf-8')


def reasoning_options(row):
    """Translate explicit defaults without inventing an upstream effort range."""
    from .responses_history import EFFORTS
    effort = row.get('reasoning_effort')
    switch = row.get('enable_thinking')
    levels = []
    if type(switch) is bool:
        levels.append({'effort': 'none', 'description': '关闭思考'})
    if isinstance(effort, str) and effort in EFFORTS and effort != 'none':
        levels.append({'effort': effort, 'description': '上游声明的默认推理强度：' + effort})
    elif effort == 'none' and not levels:
        levels.append({'effort': 'none', 'description': '上游声明的默认推理强度：none'})
    result = {'supported_reasoning_levels': levels}
    if switch is False:
        result['default_reasoning_level'] = 'none'
    elif isinstance(effort, str) and effort in EFFORTS and not (switch is True and effort == 'none'):
        result['default_reasoning_level'] = effort
    # enable_thinking=true alone cannot express the enabled/default state as a
    # Codex effort enum. Omit a misleading sole "none" selection in that case.
    if switch is True and not any(v['effort'] != 'none' for v in levels):
        result['supported_reasoning_levels'] = []
    return result


def input_modalities(row):
    """Read the upstream input declaration; output modalities do not imply vision."""
    modalities = row.get('modalities')
    if isinstance(modalities, str):
        try:
            modalities = json.loads(modalities)
        except ValueError:
            return ['text']
    inputs = modalities.get('input') if isinstance(modalities, dict) else None
    if not isinstance(inputs, list):
        return ['text']
    return [kind for kind in ('text', 'image') if kind in inputs] or ['text']


def catalog(rows):
    prompt = instructions()
    models = []
    for row in rows:
        model = {
            'slug': row['id'], 'display_name': row['id'],
            'description': 'CodeAgent gateway model',
            'base_instructions': prompt,
            'model_messages': {'instructions_template': prompt},
            **reasoning_options(row),
            'shell_type': 'shell_command', 'visibility': 'list',
            'supported_in_api': True, 'priority': len(models),
            'support_verbosity': False,
            'truncation_policy': {'mode': 'tokens', 'limit': 10000},
            'experimental_supported_tools': [
                'request_user_input_async', 'send_message_to_user_async', 'clock',
            ],
            'input_modalities': input_modalities(row),
            'supports_search_tool': False,
            'use_responses_lite': False,
            'upgrade': None,
        }
        # Only report limits explicitly supplied by the upstream model catalog.
        window = row.get('context_window')
        if type(window) is int and window > 0:
            model['context_window'] = window
        models.append(model)
    return {'models': models}
