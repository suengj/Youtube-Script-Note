"""Load the reviewed model registry and resolve P03 settings."""
import logging
import os
from pathlib import Path

import yaml
from models_registry_validation import UniqueLoader, secret_paths, validate
_ENV = {
    'pipeline_mode': 'LLM_PIPELINE_MODE', 'direct.model': 'DIRECT_LLM_MODEL',
    'direct.reasoning_effort': 'DIRECT_LLM_REASONING_EFFORT',
    'direct.max_input_tokens': 'DIRECT_MAX_INPUT_TOKENS',
    'direct.max_output_tokens': 'DIRECT_MAX_OUTPUT_TOKENS',
    'direct.output_suffix': 'MAIN_LLM_OUTPUT_SUFFIX',
    'legacy_two_stage.preprocess': 'PREPROCESS_LLM_MODEL',
}
_warned = set()
def load(path):
    """Read and validate a registry, reporting failures without exposing values."""
    try:
        text = Path(path).read_text(encoding='utf-8')
        root = yaml.compose(text, Loader=yaml.SafeLoader)
        if secret_paths(root):
            raise ValueError('suspected secret in model registry')
        data = yaml.load(text, Loader=UniqueLoader)
        errors = validate(data)
        if errors:
            raise ValueError('invalid model registry schema')
        for key in _ENV:
            entry = data['uses']['p03.transcript_note']
            for part in key.split('.'):
                entry = entry[part]
            value_key = 'model' if key.endswith('.preprocess') else 'value'
            if (not isinstance(entry, dict) or not isinstance(entry.get('env'), str) or not entry['env'].isidentifier()
                    or not isinstance(entry.get(value_key), (int, str)) or isinstance(entry.get(value_key), bool)
                    or (key not in ('direct.max_input_tokens', 'direct.max_output_tokens') and not isinstance(entry.get(value_key), str))):
                raise ValueError('invalid P03 model registry entry')
        return data
    except FileNotFoundError:
        raise
    except ValueError as exc:
        raise ValueError(str(exc) if str(exc) in ('suspected secret in model registry', 'invalid model registry schema', 'invalid P03 model registry entry') else 'invalid YAML or duplicate mapping key') from None
    except (OSError, UnicodeError, yaml.YAMLError, KeyError, TypeError, RecursionError):
        raise ValueError('invalid model registry: unable to read or validate') from None

def resolve(consumer_path, code_default):
    """Resolve environment, registry, then code default, in that order."""
    key = consumer_path.removeprefix('p03.transcript_note.')
    path = Path(os.environ.get('MODELS_REGISTRY_PATH', '~/work/ai-workflow-registry/models.yaml')).expanduser()
    try:
        entry = load(path)['uses']['p03.transcript_note']
    except FileNotFoundError:
        if str(path) not in _warned:
            logging.getLogger(__name__).warning('Model registry missing; using environment and code defaults')
            _warned.add(str(path))
        return os.environ.get(_ENV[key], code_default)
    for part in key.split('.'):
        entry = entry[part]
    value = entry['model' if key.endswith('.preprocess') else 'value']
    return os.environ.get(entry['env'], value)
