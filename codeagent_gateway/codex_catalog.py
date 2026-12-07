"""Codex model discovery, independent of the OpenAI/Anthropic model list."""
from functools import lru_cache
from importlib.resources import files


@lru_cache(maxsize=1)
def instructions():
    return files('codeagent_gateway').joinpath('assets/codex_instructions.md').read_text(encoding='utf-8')


def catalog(rows):
    prompt = instructions()
    models = []
    for row in rows:
        model = {
            'slug': row['id'], 'display_name': row['id'],
            'description': 'CodeAgent gateway model',
            'base_instructions': prompt,
            'model_messages': {'instructions_template': prompt},
            'supported_reasoning_levels': [],
            'shell_type': 'shell_command', 'visibility': 'list',
            'supported_in_api': True, 'priority': len(models),
            'support_verbosity': False,
            'truncation_policy': {'mode': 'tokens', 'limit': 10000},
            'experimental_supported_tools': [],
            'input_modalities': ['text'],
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
