#!/usr/bin/env python3
"""Validate the model registry without exposing suspected secrets."""
import datetime
import math
import re

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode


class DuplicateKeyError(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in seen:
                    raise DuplicateKeyError()
                seen.add(key)
            except TypeError:
                raise ValueError() from None
        return super().construct_mapping(node, deep=deep)


def valid_date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return False
    try:
        datetime.date.fromisoformat(value)
        return True
    except ValueError:
        return False


def secret_paths(root):
    # Derive known IDs directly from the representation tree, even with duplicates.
    ids = set()
    if isinstance(root, MappingNode):
        for key, value in root.value:
            if isinstance(key, ScalarNode) and key.value == 'models' and isinstance(value, MappingNode):
                ids.update(k.value for k, _ in value.value if isinstance(k, ScalarNode))
    found = []
    active = set()

    def suspicious(value):
        if re.match(r'^(?:sk-|AIza)', value):
            return True
        return (value not in ids and '/' not in value and '\\' not in value
                and bool(re.search(r'[A-Za-z0-9_-]{32,}', value)))

    def walk(node, path):
        if id(node) in active:
            return
        if isinstance(node, ScalarNode):
            if suspicious(node.value):
                found.append(path)
            return
        active.add(id(node))
        if isinstance(node, MappingNode):
            for key, value in node.value:
                label = key.value if isinstance(key, ScalarNode) else '<key>'
                safe_label = '<redacted>' if suspicious(label) else label
                child = f'{path}.{safe_label}'
                walk(key, child + '.<key>')
                walk(value, child)
        elif isinstance(node, SequenceNode):
            for index, value in enumerate(node.value):
                walk(value, f'{path}[{index}]')
        active.remove(id(node))

    if root is not None:
        walk(root, '$')
    return found


def validate(data):
    errors = []
    def error(path, message):
        errors.append(f'{path}: {message}')

    def mapping(value, path):
        if not isinstance(value, dict):
            error(path, 'must be a mapping')
            return False
        return True

    def number(value):
        return type(value) in (int, float) and math.isfinite(value) and value >= 0

    if not mapping(data, '$'):
        return errors
    for key in ('secrets', 'schema_version', 'updated', 'providers', 'models', 'suspended', 'uses'):
        if key not in data:
            error(f'$.{key}', 'required key missing')
    if 'secrets' in data and data['secrets'] != 'forbidden':
        error('$.secrets', 'must be forbidden')
    if 'schema_version' in data and (type(data['schema_version']) is not int or data['schema_version'] != 1):
        error('$.schema_version', 'must be 1')
    if 'updated' in data and not valid_date(data['updated']):
        error('$.updated', 'must be a YYYY-MM-DD string')
    if 'suspended' in data and not isinstance(data['suspended'], list):
        error('$.suspended', 'must be a list')
    providers = data.get('providers')
    if mapping(providers, '$.providers'):
        for name, provider in providers.items():
            path = f'$.providers.{name}'
            if mapping(provider, path):
                if len(provider) != 1 or not set(provider).issubset({'api_key_env', 'api_key_file_env'}):
                    error(path, 'must contain exactly one credential environment key')
                for value in provider.values():
                    if not isinstance(value, str) or not re.fullmatch(r'[A-Z0-9_]+', value):
                        error(path, 'environment name must contain only uppercase letters, digits and underscores')
    else:
        providers = {}
    models = data.get('models')
    if mapping(models, '$.models'):
        for model_id, model in models.items():
            path = f'$.models.{model_id}'
            if not mapping(model, path):
                continue
            provider = model.get('provider')
            if not isinstance(provider, str) or provider not in providers:
                error(path + '.provider', 'unknown provider')
            if 'owner' in model and not isinstance(model['owner'], str):
                error(path + '.owner', 'must be a string')
            if 'price' not in model and 'owner' not in model:
                error(path + '.price', 'required unless owner is set')
            if 'price' in model and mapping(model['price'], path + '.price'):
                price = model['price']
                for key in ('input', 'output'):
                    if key not in price:
                        error(path + '.price.' + key, 'required key missing')
                for key, value in price.items():
                    if key not in ('input', 'output', 'cached_input', 'cache_write') or not number(value):
                        error(path + '.price.' + str(key), 'must be an allowed nonnegative number')
            if 'batch_discount' in model and (not number(model['batch_discount']) or not 0 < model['batch_discount'] <= 1):
                error(path + '.batch_discount', 'must be greater than 0 and at most 1')
            if 'promo' in model and mapping(model['promo'], path + '.promo'):
                promo = model['promo']
                if not number(promo.get('input')):
                    error(path + '.promo.input', 'must be a nonnegative number')
                if not valid_date(promo.get('until_utc')):
                    error(path + '.promo.until_utc', 'must be a YYYY-MM-DD string')
            if 'status' in model and model['status'] not in ('active', 'legacy'):
                error(path + '.status', 'must be active or legacy')
            if 'verified' in model and type(model['verified']) is not bool:
                error(path + '.verified', 'must be a boolean')
    else:
        models = {}
    uses = data.get('uses')
    if mapping(uses, '$.uses'):
        active = set()
        def walk(value, path, parent=None):
            if isinstance(value, (dict, list)):
                if id(value) in active:
                    error(path, 'recursive aliases are not supported')
                    return
                active.add(id(value))
                if isinstance(value, dict):
                    if parent == 'model' and 'value' in value and 'env' in value:
                        ref = value['value']
                        if not isinstance(ref, str) or ref not in models:
                            error(path + '.value', 'unknown model')
                    for key, child in value.items():
                        child_path = f'{path}.{key}'
                        if key in ('model', 'primary', 'over_free_limit', 'when_credit_out', 'embed') and isinstance(child, str) and child not in models:
                            error(child_path, 'unknown model')
                        walk(child, child_path, key)
                else:
                    for index, child in enumerate(value):
                        child_path = f'{path}[{index}]'
                        if parent in ('legacy_cached', 'deep') and (not isinstance(child, str) or child not in models):
                            error(child_path, 'unknown model')
                        walk(child, child_path)
                active.remove(id(value))
        walk(uses, '$.uses')
    return errors


