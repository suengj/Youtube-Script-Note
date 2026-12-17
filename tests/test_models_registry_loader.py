import logging
import pytest
import yaml

import models_registry as registry


@pytest.fixture
def registry_file(tmp_path, monkeypatch):
    data = {
        'secrets': 'forbidden', 'schema_version': 1, 'updated': '2026-12-17',
        'providers': {'openai': {'api_key_env': 'OPENAI_API_KEY'}},
        'models': {'gpt-6-luna': {'provider': 'openai', 'price': {'input': 1, 'output': 2}},
                   'nano': {'provider': 'openai', 'price': {'input': 1, 'output': 2}}},
        'suspended': [], 'uses': {'p03.transcript_note': {
            'pipeline_mode': {'value': 'direct_luna', 'env': 'LLM_PIPELINE_MODE'},
            'direct': {
                'model': {'value': 'gpt-6-luna', 'env': 'DIRECT_LLM_MODEL'},
                'reasoning_effort': {'value': 'low', 'env': 'DIRECT_LLM_REASONING_EFFORT'},
                'max_input_tokens': {'value': 200000, 'env': 'DIRECT_MAX_INPUT_TOKENS'},
                'max_output_tokens': {'value': 32000, 'env': 'DIRECT_MAX_OUTPUT_TOKENS'},
                'output_suffix': {'value': 'luna-low', 'env': 'MAIN_LLM_OUTPUT_SUFFIX'},
            },
            'legacy_two_stage': {'preprocess': {'model': 'nano', 'env': 'PREPROCESS_LLM_MODEL'}},
        }},
    }
    path = tmp_path / 'models.yaml'
    path.write_text(yaml.safe_dump(data))
    monkeypatch.setenv('MODELS_REGISTRY_PATH', str(path))
    for env in registry._ENV.values():
        monkeypatch.delenv(env, raising=False)
    return path


def test_precedence_and_missing(registry_file, monkeypatch, caplog):
    assert registry.resolve('pipeline_mode', 'legacy_two_stage') == 'direct_luna'
    assert registry.resolve('direct.model', 'default') == 'gpt-6-luna'
    assert registry.resolve('direct.reasoning_effort', 'medium') == 'low'
    assert registry.resolve('direct.max_input_tokens', 0) == 200000
    assert registry.resolve('direct.max_output_tokens', 0) == 32000
    assert registry.resolve('direct.output_suffix', 'default') == 'luna-low'
    assert registry.resolve('legacy_two_stage.preprocess', 'default') == 'nano'
    monkeypatch.setenv('LLM_PIPELINE_MODE', 'legacy_two_stage')
    assert registry.resolve('pipeline_mode', 'default') == 'legacy_two_stage'
    registry_file.unlink()
    with caplog.at_level(logging.WARNING):
        assert registry.resolve('pipeline_mode', 'default') == 'legacy_two_stage'
        monkeypatch.delenv('LLM_PIPELINE_MODE')
        assert registry.resolve('pipeline_mode', 'default') == 'default'
    assert len(caplog.records) == 1


def test_uses_environment_name_from_registry(registry_file, monkeypatch):
    data = yaml.safe_load(registry_file.read_text())
    data['uses']['p03.transcript_note']['pipeline_mode']['env'] = 'CUSTOM_MODE'
    registry_file.write_text(yaml.safe_dump(data))
    monkeypatch.setenv('CUSTOM_MODE', 'legacy_two_stage')
    assert registry.resolve('pipeline_mode', 'default') == 'legacy_two_stage'


@pytest.mark.parametrize('mutation', ['syntax', 'duplicate', 'reference', 'secret', 'price', 'required'])
def test_invalid_registry_fails_even_with_env(registry_file, monkeypatch, mutation):
    text = registry_file.read_text()
    if mutation == 'syntax':
        text = 'broken: ['
    elif mutation == 'duplicate':
        text += '\nsecrets: forbidden\n'
    elif mutation == 'secret':
        text += '\nextra: sk-testsecret\n'
    else:
        data = yaml.safe_load(text)
        if mutation == 'reference':
            data['uses']['p03.transcript_note']['direct']['model']['value'] = 'unknown'
        elif mutation == 'price':
            data['models']['gpt-6-luna']['price']['input'] = -1
        else:
            del data['updated']
        text = yaml.safe_dump(data)
    registry_file.write_text(text)
    monkeypatch.setenv('LLM_PIPELINE_MODE', 'direct_luna')
    with pytest.raises(ValueError) as exc:
        registry.resolve('pipeline_mode', 'default')
    assert str(exc.value) and '\n' not in str(exc.value)
    assert 'sk-testsecret' not in str(exc.value)
