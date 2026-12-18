"""Read-only drift checks between P03 code, its OpenAI pricing manifest and the models registry.

SUE-2751 Y1. The registry is ai-workflow-registry ``models.yaml``, read from
``MODELS_REGISTRY_PATH`` or ``~/work/ai-workflow-registry/models.yaml``. A missing
registry fails these checks instead of skipping them.

* The registry is loaded strictly: duplicate keys, merge keys, wrong section types and
  missing sections fail. Every key of every P03 use is classified (``P03_SHAPE``); an
  unclassified use, key or binding shape fails.
* Every model a P03 binding or route names must exist in the registry with the provider
  the binding declares; every OpenAI one must be in the pricing manifest.
* Short- and long-context rates actually billed by ``llm_responses._price`` must equal
  the registry base prices times the registry long-context multipliers.
* Code defaults must equal the registry bindings wherever they are read: ``config.py``,
  every write to ``main.load_config``'s dict (incl. the ``get_config_dict()`` overlay),
  every other read of a bound key or env name in any call shape (``.get``/``getenv``/
  ``environ``/``setdefault``/``getattr``, positional or keyword, aliased imports, ``or``
  defaults, env helpers), and the ``jev.py`` model pins and route models. Unparseable
  read shapes fail.
* ``load_config`` ends with ``return config`` and returns only its own dict; no code (not
  even ``load_config`` outside that dict) writes, pops or overrides a bound key or env name.
* Every model/provider hand-off (call argument, parameter default, class/instance
  attribute, dict entry, returned value) that carries a binding is listed in
  ``MODEL_SITES`` and passes exactly the registry binding listed there; ``or`` defaults
  after any read shape (call, subscript, ``config.NAME``) are registry defaults.
* From each hand-off to the provider request (and the price and identity computed from
  it), ``FORWARD_SITES`` fixes that the same parameter or ``self`` attribute is forwarded
  unchanged; forwarding it anywhere unlisted, or storing that attribute elsewhere, fails.
"""
import ast
import copy
import json
import math
import os
import re
from pathlib import Path

import pytest
import yaml

import llm_responses

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = Path.home() / "work" / "ai-workflow-registry" / "models.yaml"
TRANSCRIPT_USE = "p03.transcript_note"
CLASSIFY_USE = "p03.classify"
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
DISABLED = "none"  # registry value of a switched-off optional model binding

# Every key of every P03 use, classified. Anything not listed here fails the checks.
SETTING, MODEL, OPTIONAL_MODEL, ROUTE, ENGINE, NOTE = (
    "setting", "model", "optional model", "route", "engine", "note")
P03_SHAPE = {
    TRANSCRIPT_USE: {
        "pipeline_mode": SETTING,
        "direct": {"model": MODEL, "reasoning_effort": SETTING, "max_input": SETTING,
                   "max_output": SETTING, "output_suffix": SETTING},
        "legacy_two_stage": {"main": MODEL, "preprocess": MODEL, "fallback": OPTIONAL_MODEL},
        "stt": ENGINE,
    },
    CLASSIFY_USE: {"model": MODEL, "pending_route": ROUTE, "note": NOTE},
}
SETTING_KEYS = {"value", "env", "allowed", "code_default"}
BINDING_KEYS = {"value", "model", "code_default", "env", "model_env", "provider", "provider_env"}
ROUTE_MODEL_KEYS = {"primary", "over_free_limit", "fallback", "legacy_cached"}
ROUTE_ENV_KEYS = {"env", "daily_limit_env"}
ENGINE_KEYS = {"engine", "status", "note"}
# Transcript bindings billed through the OpenAI manifest (llm_responses / OpenAI client).
OPENAI_BINDINGS = (("direct", "model"), ("legacy_two_stage", "main"), ("legacy_two_stage", "preprocess"))

# Registry path under p03.transcript_note -> where the code reads its default:
# "config" = config.py module name, "main" = main.load_config key, "provider" = load_config provider key.
CODE_BINDINGS = {
    ("pipeline_mode",): {"config": "LLM_PIPELINE_MODE", "main": "LLM_PIPELINE_MODE"},
    ("direct", "model"): {"config": "MAIN_LLM_MODEL", "main": "DIRECT_LLM_MODEL"},
    ("direct", "reasoning_effort"): {"config": "DIRECT_LLM_REASONING_EFFORT", "main": "DIRECT_LLM_REASONING_EFFORT"},
    ("direct", "max_input"): {"config": "DIRECT_MAX_INPUT_TOKENS", "main": "DIRECT_MAX_INPUT_TOKENS"},
    ("direct", "max_output"): {"config": "DIRECT_MAX_OUTPUT_TOKENS", "main": "DIRECT_MAX_OUTPUT_TOKENS"},
    ("legacy_two_stage", "main"): {"main": "MAIN_LLM_MODEL", "provider": "MAIN_LLM_PROVIDER"},
    ("legacy_two_stage", "preprocess"): {"main": "PREPROCESS_LLM_MODEL"},
    ("legacy_two_stage", "fallback"): {"main": "MAIN_LLM_FALLBACK_MODEL", "provider": "MAIN_LLM_FALLBACK_PROVIDER"},
}
# Secondary defaults that knowingly differ from the registry: (file, key, default) -> reason.
SECONDARY_DEFAULT_EXCEPTIONS = {
    ("main.py", "DIRECT_LLM_REASONING_EFFORT", ""):
        "run-metadata label, only read in direct mode after load_config set the key",
}
CONFIG_READ_METHODS = {"get", "keys", "items", "values", "copy"}
# jev.py route provider labels -> registry provider; module constants -> pending_route slot.
ROUTE_PROVIDERS = {"jev": "typesafe", "openrouter": "openrouter"}
JEV_ROUTE_SLOTS = {"DECIDER_MODEL": "primary", "OVER_LIMIT_MODEL": "over_free_limit"}

# Components _price bills. Long context scales input and cached input by the registry
# input_x and output by output_x; cache writes are never scaled (llm_responses._price).
REQUIRED_COMPONENTS = {"input", "cached_input", "output"}
BILLED_COMPONENTS = REQUIRED_COMPONENTS | {"cache_write"}
MULTIPLIER_KEYS = {"input_x", "output_x"}
SCALED_BY = {"input": "input_x", "cached_input": "input_x", "output": "output_x", "cache_write": None}
TOKENS = {"cached_input": 1_000, "cache_write": 2_000, "output": 5_000}


def same(actual, expected):
    """Equality that also requires the same type (no 1 == 1.0 == True)."""
    return type(actual) is type(expected) and actual == expected


def mapping(value, where):
    assert type(value) is dict, f"{where} must be a mapping, got {type(value).__name__}"
    return value


def env_name(value, where):
    assert type(value) is str and ENV_NAME.fullmatch(value), f"{where} = {value!r} is not an env name"
    return value


# --- registry loading and shape ------------------------------------------------------------

class StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate and merge keys instead of keeping the last value."""


def _strict_mapping(loader, node):
    seen = set()
    for key_node, _ in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            raise yaml.constructor.ConstructorError(None, None, "merge keys are not allowed", key_node.start_mark)
        key = loader.construct_object(key_node, deep=True)
        try:
            duplicate = key in seen
        except TypeError:
            raise yaml.constructor.ConstructorError(None, None, f"unhashable key {key!r}", key_node.start_mark)
        if duplicate:
            raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
        seen.add(key)
    return loader.construct_mapping(node, deep=True)


StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _strict_mapping)


def validate_registry(data):
    """Top-level sections and model provider references; fails closed on type or section drift."""
    mapping(data, "registry")
    assert same(data.get("schema_version"), 1), f"unsupported registry schema {data.get('schema_version')!r}"
    providers = mapping(data.get("providers"), "registry providers")
    models = mapping(data.get("models"), "registry models")
    mapping(data.get("uses"), "registry uses")
    assert providers and models, "registry providers and models must not be empty"
    for model_id, entry in models.items():
        assert type(model_id) is str and model_id, f"model id {model_id!r} must be a string"
        provider = mapping(entry, f"models.{model_id}").get("provider")
        assert type(provider) is str and provider in providers, (
            f"models.{model_id}.provider {provider!r} is not a registry provider")
    return data


def load_registry(text):
    try:
        data = yaml.load(text, Loader=StrictLoader)
    except yaml.YAMLError as exc:
        raise AssertionError(f"malformed registry YAML: {exc}") from exc
    return validate_registry(data)


def load_manifest(text):
    def pairs(items):
        keys = [key for key, _ in items]
        assert len(set(keys)) == len(keys), f"duplicate keys in pricing manifest: {keys}"
        return dict(items)
    return json.loads(text, object_pairs_hook=pairs)


def use_entry(registry, key):
    uses = mapping(mapping(registry, "registry").get("uses"), "registry uses")
    return mapping(uses.get(key), f"uses.{key}")


def binding(entry, path):
    node = entry
    for part in path:
        node = mapping(node, ".".join(path)).get(part)
    return mapping(node, ".".join(path))


def registry_model(registry, model_id):
    models = mapping(mapping(registry, "registry").get("models"), "registry models")
    assert type(model_id) is str and model_id in models, f"model {model_id!r} is not in the registry"
    entry = mapping(models[model_id], f"models.{model_id}")
    assert type(entry.get("provider")) is str, f"models.{model_id}.provider must be a string"
    return entry


def shape_at(path):
    node = P03_SHAPE[TRANSCRIPT_USE]
    for part in path:
        node = node[part]
    return node


def _model_binding(node, where, optional, refs):
    node = mapping(node, where)
    unknown = set(node) - BINDING_KEYS
    assert not unknown, f"{where} has unclassified keys {sorted(map(repr, unknown))}"
    present = [key for key in ("value", "model") if key in node]
    assert len(present) == 1, f"{where} needs exactly one of value/model"
    model_envs = [key for key in ("env", "model_env") if key in node]
    assert len(model_envs) == 1, f"{where} needs exactly one of env/model_env"
    if node[model_envs[0]] is not None:
        env_name(node[model_envs[0]], f"{where}.{model_envs[0]}")
    if "provider_env" in node:
        env_name(node["provider_env"], f"{where}.provider_env")
    model_id = node[present[0]]
    if same(model_id, DISABLED):
        assert optional, f"{where} is required and cannot be disabled"
        declared = {"provider", "code_default"} & node.keys()
        assert present == ["value"] and not declared, f"disabled {where} declares {sorted(declared) or 'model'}"
        return
    assert type(model_id) is str and model_id, f"{where} model {model_id!r} must be a model id"
    if "provider_env" in node:
        assert "provider" in node, f"{where} reads provider_env but declares no provider"
    declared = node.get("provider")
    assert declared is None or (type(declared) is str and declared), f"{where}.provider = {declared!r}"
    for model in [model_id] + ([node["code_default"]] if "code_default" in node else []):
        refs.append((where, model, declared))


def _route(node, where, refs):
    node = mapping(node, where)
    unknown = set(node) - ROUTE_MODEL_KEYS - ROUTE_ENV_KEYS
    assert not unknown, f"{where} has unclassified keys {sorted(map(repr, unknown))}"
    assert "primary" in node, f"{where} has no primary"
    for key in sorted(ROUTE_ENV_KEYS & node.keys()):
        env_name(node[key], f"{where}.{key}")
    for key in sorted(ROUTE_MODEL_KEYS & node.keys()):
        values = node[key] if key == "legacy_cached" else [node[key]]
        assert type(values) is list and values, f"{where}.{key} = {node[key]!r}"
        for model in values:
            refs.append((f"{where}.{key}", model, None))


def _walk(node, shape, where, refs):
    if type(shape) is dict:
        node = mapping(node, where)
        unknown = set(node) - shape.keys()
        assert not unknown, f"{where} has unclassified keys {sorted(map(repr, unknown))}"
        missing = sorted(key for key, kind in shape.items() if kind != NOTE and key not in node)
        assert not missing, f"{where} lacks {missing}"
        for key in sorted(node):
            _walk(node[key], shape[key], f"{where}.{key}", refs)
    elif shape in (MODEL, OPTIONAL_MODEL):
        _model_binding(node, where, shape == OPTIONAL_MODEL, refs)
    elif shape == ROUTE:
        _route(node, where, refs)
    elif shape == SETTING:
        node = mapping(node, where)
        unknown = set(node) - SETTING_KEYS
        assert not unknown and "value" in node, f"{where} must be a setting {{value, env, ...}}: {sorted(map(repr, node))}"
        assert node.get("env") is None or env_name(node["env"], f"{where}.env")
    elif shape == ENGINE:
        node = mapping(node, where)
        assert set(node) <= ENGINE_KEYS and type(node.get("engine")) is str, f"{where} must be an engine entry"
        assert same(node.get("status"), "legacy"), f"{where} is an active engine; classify its model calls"
    else:
        assert shape == NOTE and type(node) is str, f"{where} must be a note string"


def p03_references(registry):
    """Every model reference in the P03 uses as (where, model_id, declared provider or None).

    Dangling references, unknown providers and provider mismatches fail here.
    """
    validate_registry(registry)
    uses = registry["uses"]
    p03 = {key for key in uses if type(key) is not str or key.startswith("p03.")}
    assert p03 == P03_SHAPE.keys(), f"unclassified P03 uses {sorted(map(repr, p03 ^ P03_SHAPE.keys()))}"
    refs = []
    for use, shape in P03_SHAPE.items():
        _walk(uses[use], shape, use, refs)
    for where, model_id, declared in refs:
        model = registry_model(registry, model_id)
        if declared is not None:
            assert same(declared, model["provider"]), (
                f"{where} declares provider {declared!r}, registry {model_id} is {model['provider']!r}")
    return refs


def required_openai_models(registry):
    """Model ids P03 needs priced: every OpenAI model any P03 binding or route names."""
    refs = p03_references(registry)
    provider = {model_id: registry["models"][model_id]["provider"] for _, model_id, _ in refs}
    for path in OPENAI_BINDINGS:
        where = f"{TRANSCRIPT_USE}.{'.'.join(path)}"
        bound = [model_id for ref, model_id, _ in refs if ref == where]
        assert bound, f"{where} names no model"
        for model_id in bound:
            assert same(provider[model_id], "openai"), f"{model_id} is billed by the OpenAI manifest"
    return {model_id for model_id, name in provider.items() if name == "openai"}


# --- pricing -------------------------------------------------------------------------------

def rate_table(value, where):
    table = mapping(value, where)
    assert table, f"{where} is empty"
    for component, rate in table.items():
        assert type(component) is str and component in BILLED_COMPONENTS, f"{where} has unbilled {component!r}"
        assert type(rate) is float and math.isfinite(rate) and rate >= 0, f"{where}.{component} = {rate!r}"
    missing = REQUIRED_COMPONENTS - table.keys()
    assert not missing, f"{where} lacks {sorted(missing)}"
    return table


def long_multipliers(model_id, model):
    factors = {"input_x": 1.0, "output_x": 1.0}
    if "long_context" in model:
        declared = mapping(model["long_context"], f"models.{model_id}.long_context")
        unknown = set(declared) - MULTIPLIER_KEYS
        assert not unknown, f"models.{model_id}.long_context has unchecked keys {sorted(map(str, unknown))}"
        for key, factor in declared.items():
            assert type(factor) is float and math.isfinite(factor) and factor > 0, f"{model_id} {key} = {factor!r}"
            factors[key] = factor
    return {component: factors[key] if key else 1.0 for component, key in SCALED_BY.items()}


def billed_rates(price_fn, model_id, input_tokens, components, version):
    """Per-1M-token rates the billing function actually charges for one call."""
    cached = TOKENS["cached_input"]
    cache_write = TOKENS["cache_write"] if "cache_write" in components else 0
    output = TOKENS["output"]
    fresh = input_tokens - cached - cache_write
    assert fresh > 0
    cost, parts, billed_version = price_fn(model_id, input_tokens, cached, cache_write, output)
    assert cost is not None, f"{model_id} was not priced"
    assert same(billed_version, version), f"{model_id} priced from manifest {billed_version!r}, expected {version!r}"
    counts = {"input": fresh, "cached_input": cached, "cache_write": cache_write, "output": output}
    rates = {}
    for component in BILLED_COMPONENTS:
        part = parts.get(component + "_usd")
        if component in components:
            assert type(part) is float, f"{model_id} {component} was not billed"
            rates[component] = part * 1_000_000 / counts[component]
        else:
            assert part is None, f"{model_id} billed unexpected {component}"
    assert math.isclose(cost, sum(parts[c + "_usd"] for c in components), rel_tol=1e-12)
    return rates


def check_pricing(registry, manifest, price_fn, required):
    priced = mapping(mapping(manifest, "manifest").get("models"), "manifest models")
    assert priced, "pricing manifest prices no models"
    assert required, "no required P03 models were derived from the registry"
    missing = sorted(required - priced.keys())
    assert not missing, f"required P03 models missing from the pricing manifest: {missing}"
    boundary = manifest.get("long_context_boundary_tokens")
    assert type(boundary) is int and boundary > sum(TOKENS.values()), f"boundary {boundary!r}"
    version = manifest.get("version")
    assert type(version) is str and version, "manifest version must be a non-empty string"
    for model_id in sorted(priced):
        model = registry_model(registry, model_id)
        assert same(model["provider"], "openai"), f"manifest prices non-OpenAI model {model_id}"
        base = rate_table(model.get("price"), f"models.{model_id}.price")
        data = mapping(priced[model_id], f"manifest {model_id}")
        for context in ("short_context", "long_context"):
            table = rate_table(data.get(context), f"manifest {model_id}.{context}")
            assert table.keys() == base.keys(), f"{model_id} {context} components differ from the registry"
        for component, rate in base.items():
            listed = data["short_context"][component]
            assert same(listed, rate), f"{model_id} short {component}: manifest {listed!r}, registry {rate!r}"
        scale = long_multipliers(model_id, model)
        for context, tokens, factors in (("short", boundary, dict.fromkeys(base, 1.0)),
                                         ("long", boundary + 1, scale)):
            billed = billed_rates(price_fn, model_id, tokens, base.keys(), version)
            for component, rate in base.items():
                expected = rate * factors[component]
                assert math.isclose(billed[component], expected, rel_tol=1e-12, abs_tol=0.0), (
                    f"{model_id} {context}-context {component}: billed {billed[component]!r}, "
                    f"registry expects {expected!r}")


# --- code defaults -------------------------------------------------------------------------

def resolve_default(node, env, names=None):
    """Value of a default built only from os.getenv(env, <str>), .strip(), .lower() and int().

    With ``names`` (a module tree) a bare name is resolved, once, to its single module assignment.
    """
    if isinstance(node, ast.Name) and names is not None:
        return resolve_default(module_value(names, node.id), env)
    if isinstance(node, ast.Call) and not node.keywords:
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr == "getenv"
                and isinstance(func.value, ast.Name) and func.value.id == "os"):
            assert len(node.args) == 2 and all(
                isinstance(arg, ast.Constant) and type(arg.value) is str for arg in node.args), (
                f"unsupported getenv call: {ast.unparse(node)}")
            assert same(node.args[0].value, env), f"code reads {node.args[0].value!r}, registry env is {env!r}"
            return node.args[1].value
        if isinstance(func, ast.Attribute) and func.attr in ("strip", "lower") and not node.args:
            inner = resolve_default(func.value, env, names)
            assert type(inner) is str
            return getattr(inner, func.attr)()
        if isinstance(func, ast.Name) and func.id == "int" and len(node.args) == 1:
            inner = resolve_default(node.args[0], env, names)
            assert type(inner) is str
            return int(inner)
    raise AssertionError(f"unsupported default expression: {ast.unparse(node)}")


def bindings_of(tree, name):
    """How many times ``name`` is bound anywhere in ``tree`` (assignments, imports, defs, global)."""
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == name and not isinstance(node.ctx, ast.Load):
            count += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            count += 1
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            count += sum((alias.asname or alias.name.split(".")[0]) == name for alias in node.names)
        elif isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
            count += 1
    return count


def module_value(tree, name):
    found = [node.value for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
             and any(isinstance(t, ast.Name) and t.id == name
                     for t in (node.targets if isinstance(node, ast.Assign) else [node.target]))]
    assert len(found) == 1 and found[0] is not None and bindings_of(tree, name) == 1, (
        f"expected exactly one binding of {name}, a top-level assignment")
    return found[0]


def dict_literal(node, where):
    assert isinstance(node, ast.Dict), f"{where} must be a dict literal"
    keys = [key.value if isinstance(key, ast.Constant) and type(key.value) is str else None for key in node.keys]
    assert None not in keys and len(set(keys)) == len(keys), f"{where} keys must be unique string literals"
    return dict(zip(keys, node.values))


def config_overlay(config_tree):
    """Key -> value expression of the dict config.get_config_dict() returns."""
    functions = [n for n in config_tree.body if isinstance(n, ast.FunctionDef) and n.name == "get_config_dict"]
    assert len(functions) == 1 and bindings_of(config_tree, "get_config_dict") == 1, "expected one get_config_dict()"
    func = functions[0]
    body = func.body[1:] if ast.get_docstring(func) is not None else func.body
    assert not func.args.args and len(body) == 1 and isinstance(body[0], ast.Return), (
        "get_config_dict() must only return a dict literal")
    return dict_literal(body[0].value, "get_config_dict()")


def loop_constants(func):
    """Loop names whose every binding is a for-target over a literal tuple of string constants."""
    values, loops = {}, {}
    for node in ast.walk(func):
        if not isinstance(node, (ast.For, ast.AsyncFor)) or not isinstance(node.iter, (ast.Tuple, ast.List)):
            continue
        target = node.target
        names = [target] if isinstance(target, ast.Name) else list(getattr(target, "elts", []))
        for index, name in enumerate(names):
            if not isinstance(name, ast.Name):
                continue
            items = node.iter.elts if isinstance(target, ast.Name) else [
                element.elts[index] if isinstance(element, ast.Tuple) and len(element.elts) == len(names) else None
                for element in node.iter.elts]
            consts = {item.value for item in items if isinstance(item, ast.Constant) and type(item.value) is str}
            exact = bool(items) and all(isinstance(item, ast.Constant) and type(item.value) is str for item in items)
            prior = values.get(name.id, set())
            values[name.id] = prior | consts if exact and prior is not None else None
            loops[name.id] = loops.get(name.id, 0) + 1
    return {name: found for name, found in values.items()
            if found is not None and bindings_of(func, name) == loops[name]}


def load_config_writes(main_src, config_src):
    """Every expression main.load_config() may store under each key, with the tree that names resolve in.

    The initial dict, ``config.update(get_config_dict())`` (resolved into config.py),
    ``config.update({...})``, ``config[KEY] = ...`` and ``config.setdefault(KEY, ...)`` are
    modelled; any other use of ``config`` that could change it fails closed.
    """
    tree, config_tree = ast.parse(main_src), ast.parse(config_src)
    imported = any(isinstance(node, ast.ImportFrom) and node.module == "config" and node.level == 0
                   and any(a.name == "get_config_dict" and a.asname is None for a in node.names)
                   for node in tree.body)
    assert imported and bindings_of(tree, "get_config_dict") == 1, "main.py must import get_config_dict from config"
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "load_config"]
    assert len(functions) == 1 and bindings_of(tree, "load_config") == 1, "expected one load_config()"
    func = functions[0]
    # Every path ends in ``return config``: the last statement returns it, so no path falls off the end
    # (None), and every other return is checked below.
    last = func.body[-1]
    assert isinstance(last, ast.Return) and isinstance(last.value, ast.Name) and last.value.id == "config", (
        f"load_config must return config itself: it ends with {ast.unparse(last)[:80]!r}")
    initial = dict_literal(module_value(func, "config"), "load_config config")
    writes = {key: [("main.load_config", value, None)] for key, value in initial.items()}
    loops = loop_constants(func)
    parents = {child: parent for parent in ast.walk(func) for child in ast.iter_child_nodes(parent)}

    def keys_of(node):
        if isinstance(node, ast.Constant) and type(node.value) is str:
            return [node.value]
        assert isinstance(node, ast.Name) and node.id in loops, f"unresolvable load_config key {ast.unparse(node)}"
        return sorted(loops[node.id])

    def record(keys, value, label, names=None):
        for key in keys:
            writes.setdefault(key, []).append((label, value, names))

    for node in ast.walk(func):
        # The mapping load_config returns is the one modelled here, never a copy or a merge of it.
        assert not isinstance(node, (ast.Yield, ast.YieldFrom)) and not (
            isinstance(node, ast.Return) and not (isinstance(node.value, ast.Name) and node.value.id == "config")), (
            f"load_config must return config itself: {ast.unparse(node)}")
        if not (isinstance(node, ast.Name) and node.id == "config"):
            continue
        parent = parents.get(node)
        if not isinstance(node.ctx, ast.Load):
            assert isinstance(parent, ast.Assign) and parent.value is module_value(func, "config"), (
                "load_config rebinds config")
            continue
        if isinstance(parent, ast.Subscript) and parent.value is node:
            if isinstance(parent.ctx, ast.Load):
                continue
            stmt = parents.get(parent)
            assert isinstance(parent.ctx, ast.Store) and isinstance(stmt, ast.Assign), (
                f"unsupported write to config: {ast.unparse(stmt or parent)}")
            record(keys_of(parent.slice), stmt.value, "main.load_config")
        elif isinstance(parent, ast.Attribute) and parent.value is node:
            call = parents.get(parent)
            if parent.attr in CONFIG_READ_METHODS:
                continue
            assert isinstance(call, ast.Call) and call.func is parent and not call.keywords, (
                f"unsupported use of config.{parent.attr}")
            if parent.attr == "setdefault" and len(call.args) == 2:
                record(keys_of(call.args[0]), call.args[1], "main.load_config setdefault")
            elif parent.attr == "update" and len(call.args) == 1:
                arg = call.args[0]
                if (isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name)
                        and arg.func.id == "get_config_dict" and not arg.args and not arg.keywords):
                    for key, value in config_overlay(config_tree).items():
                        record([key], value, "config.get_config_dict", config_tree)
                else:
                    for key, value in dict_literal(arg, "config.update() argument").items():
                        record([key], value, "main.load_config update")
            else:
                raise AssertionError(f"unsupported call config.{parent.attr}: {ast.unparse(call)}")
        elif isinstance(parent, ast.Return) or (isinstance(parent, ast.Compare) and node in parent.comparators):
            continue
        else:
            raise AssertionError(f"config escapes load_config: {ast.unparse(parent)}")
    return writes


def code_expectations(registry):
    """(where, code names, value env, expected value, provider env, expected provider) per bound default."""
    p03_references(registry)  # shape, dangling references and provider declarations
    transcript = use_entry(registry, TRANSCRIPT_USE)
    rows = []
    for path, code in CODE_BINDINGS.items():
        where = f"{TRANSCRIPT_USE}.{'.'.join(path)}"
        entry = binding(transcript, path)
        envs = [entry[key] for key in ("env", "model_env") if key in entry]
        assert len(envs) == 1, f"{where} needs exactly one of env/model_env"
        env = env_name(envs[0], f"{where} env")
        disabled = shape_at(path) == OPTIONAL_MODEL and same(entry.get("value"), DISABLED)
        if disabled:
            expected, provider = "", ""
        elif "code_default" in entry:
            expected, provider = entry["code_default"], entry.get("provider")
        else:
            present = [key for key in ("value", "model") if key in entry]
            assert len(present) == 1, f"{where} needs exactly one of value/model or a code_default"
            expected, provider = entry[present[0]], entry.get("provider")
        provider_env = None
        if "provider" in code:
            provider_env = env_name(entry.get("provider_env"), f"{where}.provider_env")
            assert disabled or type(provider) is str, f"{where} has no provider for {code['provider']}"
        else:
            assert "provider_env" not in entry and "provider" not in entry, (
                f"{where} declares a provider that the code never reads")
        rows.append((where, code, env, expected, provider_env, provider))
    return rows


def check_code_defaults(registry, config_src, main_src):
    config_tree = ast.parse(config_src)
    writes = load_config_writes(main_src, config_src)
    for where, code, env, expected, provider_env, provider in code_expectations(registry):
        checks = [(code["main"], env, expected)]
        if provider_env:
            checks.append((code["provider"], provider_env, provider))
        for key, key_env, value in checks:
            found = writes.get(key, [])
            assert found and found[0][0] == "main.load_config", f"main.load_config has no initial {key}"
            for label, expression, names in found:
                actual = resolve_default(expression, key_env, names)
                assert same(actual, value), f"{label} {key} for {where}: {actual!r}, registry {value!r}"
        if code.get("config"):
            actual = resolve_default(module_value(config_tree, code["config"]), env)
            assert same(actual, expected), f"config.py {code['config']} for {where}: {actual!r}, registry {expected!r}"


# --- every other read, write and hand-off of a bound value --------------------------------

READ_METHODS = {"get", "setdefault", "pop"}
LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical", "log"}
# Calls whose positional arguments are not handed on: logging, predicates, and str() (seen through).
PASSIVE_CALLS = {"print", "bool", "isinstance", "len", "str"}
SITE_NAME = re.compile(r"(?:\w+_)?(?:model|provider)")
LEGACY = f"{TRANSCRIPT_USE}.legacy_two_stage"
# main.MainLlmConfig fields -> the binding they carry.
FIELD_SLOTS = {"primary_model": f"{LEGACY}.main", "primary_provider": f"{LEGACY}.main.provider",
               "fallback_model": f"{LEGACY}.fallback", "fallback_provider": f"{LEGACY}.fallback.provider"}
JEV_PATH = "scripts/jev_classify/jev.py"
JEV_SLOTS = {"JEV_MODEL": f"{CLASSIFY_USE}.model",
             **{name: f"{CLASSIFY_USE}.pending_route.{slot}" for name, slot in JEV_ROUTE_SLOTS.items()}}
_D, _M, _P, _F = f"{TRANSCRIPT_USE}.direct.model", f"{LEGACY}.main", f"{LEGACY}.preprocess", f"{LEGACY}.fallback"
_MP, _FP = f"{_M}.provider", f"{_F}.provider"
_CLIENTS, _SUMMARIZE = ("main.py", "initialize_clients", "MainLlmConfig"), ("main.py", "MainLlmConfig.summarize",
                                                                          "stt.summarize_with_chunking")
_VIDEO, _SMOKE = ("main.py", "process_single_video"), ("scripts/smoke_test_main_llm.py", "main", "MainLlmConfig")
# Every place the code hands a model or provider binding on: (file, enclosing def/class, callee or
# "def"/"class"/"attr"/"dict", keyword or "#<position>") -> the binding passed at each occurrence, in
# source order ("a|b" = either, by branch). A site passing a binding that is not listed here fails,
# and so does a listed site that is missing or passes anything else (a literal, a helper call, ...).
MODEL_SITES = {
    ("main.py", "run_direct_summary", "call_responses", "model"): (_D,),
    ("main.py", "initialize_clients", "_create_llm_provider_client", "#0"): (_MP, _FP),
    (*_CLIENTS, "primary_model"): (_M,), (*_CLIENTS, "primary_provider"): (_MP,),
    (*_CLIENTS, "fallback_model"): (_F,), (*_CLIENTS, "fallback_provider"): (_FP,),
    (*_SUMMARIZE, "model"): (_M,), (*_SUMMARIZE, "primary_provider"): (_MP,),
    (*_SUMMARIZE, "fallback_model"): (_F,), (*_SUMMARIZE, "fallback_provider"): (_FP,),
    (*_VIDEO, "pre.minimize", "model"): (_P,),
    (*_VIDEO, "job_workspace.load_generation_result", "model"): (f"{_D}|{_M}",),  # generation cache identity
    (*_VIDEO, "job_workspace.load_generation_model", "model"): (f"{_D}|{_M}",),
    (*_VIDEO, "job_workspace.save_generation_result", "model"): (f"{_D}|{_M}",),
    (*_VIDEO, "dict", "provider"): (_MP,),  # run metadata
    ("scripts/retry_small_summary_auto_subs.py", "process_one_vid", "stt.token_minimizer_chunked", "model"): (_P,),
    (*_SMOKE, "primary_provider"): (_MP,), (*_SMOKE, "fallback_model"): (_F,), (*_SMOKE, "fallback_provider"): (_FP,),
    ("benchmarks/llm/benchmark.py", "run_fallback_benchmark", "run_preprocess", "model"): (_P,),
    (JEV_PATH, "rubric_hash", "def", "model"): (JEV_SLOTS["JEV_MODEL"],),
    (JEV_PATH, "JevProvider", "class", "model"): (JEV_SLOTS["JEV_MODEL"],),
    (JEV_PATH, "JevProvider.__init__", "def", "model"): (JEV_SLOTS["JEV_MODEL"],),
    (JEV_PATH, "DeciderFirstProvider", "class", "model"): (JEV_SLOTS["DECIDER_MODEL"],),
    (JEV_PATH, "DeciderFirstProvider.classify_detail", "JevProvider", "model"): (JEV_SLOTS["OVER_LIMIT_MODEL"],),
    # cache identity: (provider.name, provider.model, ...) or ("jev", JEV_MODEL, "unconfigured")
    ("scripts/jev_classify/classify.py", "classify_if_needed", "cache_key", "#2"): (f"?|{JEV_SLOTS['JEV_MODEL']}",),
}
_STT, _CHAT = "stt_function_v3.py", "client.chat.completions.create"
# The rest of each chain, from the MODEL_SITES hand-off to the provider request (and the price/identity
# computed from the same value): (file, enclosing def, callee or "dict"/"attr", keyword or "#<position>")
# -> what is forwarded at each occurrence, in source order: "param:<name>" (that parameter of the enclosing
# function, never rebound), "self.<attr>" or "local:<name>" (a local bound once). In each function listed
# here, handing a forwarded value to any unlisted site fails, and so does any store to a forwarded
# ``self.<attr>`` that is not listed.
FORWARD_SITES = {
    # direct: main.run_direct_summary -> call_responses(model=) -> Responses request and its price
    ("llm_responses.py", "call_responses", "client.responses.create", "model"): ("param:model",),
    ("llm_responses.py", "call_responses", "_price", "#0"): ("param:model",),
    # legacy main + fallback: MainLlmConfig.summarize -> summarize_with_chunking -> response_text_5mini -> once
    (_STT, "summarize_with_chunking", "dict", "fallback_model"): ("param:fallback_model",),
    (_STT, "summarize_with_chunking", "response_text_5mini", "model"): ("param:model",) * 3,
    (_STT, "summarize_with_chunking", "response_text_5mini", "**"): ("local:llm_kwargs",) * 3,
    (_STT, "response_text_5mini", "_response_text_5mini_once", "#2"): ("param:model", "param:fallback_model"),
    (_STT, "response_text_5mini", "model_used_callback", "#0"): ("param:model", "param:fallback_model"),
    (_STT, "_response_text_5mini_once", _CHAT, "model"): ("param:model",),
    (_STT, "_response_text_5mini_once", "_estimate_llm_cost_usd", "#0"): ("param:model",),
    # legacy preprocess: pre.minimize -> token_minimizer_chunked -> token_minimizer -> request
    ("preprocess_backend.py", "CloudApiTranscriptPreprocessor.minimize", "stt.token_minimizer_chunked", "model"):
        ("param:model",),
    (_STT, "token_minimizer_chunked", "token_minimizer", "#4"): ("param:model",) * 3,
    (_STT, "token_minimizer", _CHAT, "model"): ("param:model",),
    # JEV / Decider: constructor model -> self.model -> request body, identity and reported details
    (JEV_PATH, "rubric_hash", "dict", "model"): ("param:model",),
    (JEV_PATH, "JevProvider.__init__", "attr", "model"): ("param:model",),
    (JEV_PATH, "JevProvider.__init__", "classifier_identity", "#1"): ("param:model",),
    (JEV_PATH, "JevProvider.classify_detail", "dict", "model"): ("self.model",),
    (JEV_PATH, "DeciderFirstProvider.__init__", "classifier_identity", "#1"): ("self.model",),
    (JEV_PATH, "DeciderFirstProvider.classify_detail", "dict", "model"): ("self.model",),
    (JEV_PATH, "DeciderFirstProvider.classify_detail", "details.update", "model"): ("self.model", "local:jev.model"),
}
CONFIG_OWNERS = {("main.py", "load_config"), ("config.py", "get_config_dict")}  # the only writers of bound keys
_PARSED, _SCOPED, _INDEX, _LOOPS, _PARENTS = {}, {}, {}, {}, {}  # caches; all but the first keyed by id() of a tree


def parse(src):
    if src not in _PARSED:
        _PARSED[src] = ast.parse(src)
    return _PARSED[src]


def _cached(cache, node, build):
    entry = cache.get(id(node))
    if entry is None or entry[0] is not node:
        entry = cache[id(node)] = (node, build(node))
    return entry[1]


def scoped(tree):
    """Every node (in no set order) with its enclosing defs/classes as a dotted name, innermost function and parent."""
    def build(root):
        found, stack = [], [(root, "", None)]
        while stack:
            node, qual, func = stack.pop()
            for child in ast.iter_child_nodes(node):
                found.append((child, qual, func, node))
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    inner = f"{qual}.{child.name}" if qual else child.name
                    stack.append((child, inner, func if isinstance(child, ast.ClassDef) else child))
                else:
                    stack.append((child, qual, func))
        return found
    return _cached(_SCOPED, tree, build)


def bound_values(tree, func, name):
    """Every binding of ``name`` in function ``func`` (None: module scope) of ``tree``: the assigned
    expression, or None for any other binding (parameter, loop target, import, global, ...)."""
    def build(tree):
        nodes = scoped(tree)
        declared = {(id(func), name) for node, _, func, _ in nodes if isinstance(node, ast.Global) for name in node.names}
        index = {}
        for node, _, func, parent in nodes:
            value, names = None, []
            if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                names = [node.id]
                targets = (parent.targets if isinstance(parent, ast.Assign) else
                           [parent.target] if isinstance(parent, ast.AnnAssign) else [])
                value = parent.value if targets == [node] else None
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.asname or alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, (ast.arg, ast.Nonlocal)):
                names = [node.arg] if isinstance(node, ast.arg) else list(node.names)
            for found in names:
                scope = None if (id(func), found) in declared else func
                index.setdefault((id(scope), found), []).append(value)
        return index
    return _cached(_INDEX, tree, build).get((id(func), name), [])


def key_names(node, tree, func):
    """The strings a key or env-name expression can be: a literal, or a name bound only to literals; else None."""
    if isinstance(node, ast.Constant):
        return {node.value} if type(node.value) is str else set()
    if not isinstance(node, ast.Name):
        return None
    local = func is not None and bound_values(tree, func, node.id)
    if local:
        loops = _cached(_LOOPS, func, loop_constants)
        if node.id in loops:
            return loops[node.id]
    values = local or bound_values(tree, None, node.id)
    if values and all(isinstance(value, ast.Constant) and type(value.value) is str for value in values):
        return {value.value for value in values}
    return None


def read_call(node):
    """(kind, key, default, plain shape) of a getenv / os.environ / mapping / getattr read, else None."""
    func = node.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
    args = list(node.args)
    if name == "getenv":
        kind = "env"
    elif name in READ_METHODS and isinstance(func, ast.Attribute):
        receiver = func.value
        owner = receiver.id if isinstance(receiver, ast.Name) else getattr(receiver, "attr", None)
        kind = "env" if owner == "environ" else "key"
        if owner == "dict":  # dict.get(mapping, key, default)
            args = args[1:]
    elif name == "getattr" and isinstance(func, ast.Name):
        kind, args = "attr", args[1:]
    else:
        return None
    keywords = {kw.arg: kw.value for kw in node.keywords}
    key = args[0] if args else keywords.get("key")
    default = args[1] if len(args) > 1 else keywords.get("default")
    allowed = {"key", "default"} - ({"key"} if args else set()) - ({"default"} if len(args) > 1 else set())
    plain = len(args) <= 2 and not any(isinstance(arg, ast.Starred) for arg in args) and set(keywords) <= allowed
    return kind, key, default, plain


def bound_defaults(registry):
    """Registry default per load_config key, env name and config.py name, and the disabled ones."""
    tables, disabled = {"key": {}, "env": {}, "attr": {}}, set()
    for where, code, env, expected, provider_env, provider in code_expectations(registry):
        pairs = [("key", code["main"], expected), ("env", env, expected)]
        if provider_env:
            pairs += [("key", code["provider"], provider), ("env", provider_env, provider)]
        if code.get("config"):
            pairs.append(("attr", code["config"], expected))
        for kind, name, value in pairs:
            value = str(value) if kind == "env" and type(value) is int else value
            assert same(tables[kind].setdefault(name, value), value), f"{name} has conflicting registry defaults"
            if same(value, ""):
                disabled.add((kind, name))
    return tables, disabled


def parameter_values(func, name, trees):
    """Literal values every caller passes for parameter ``name`` of module function ``func``; None if unknown."""
    params = func.args.posonlyargs + func.args.args
    position = next((index for index, arg in enumerate(params) if arg.arg == name), None)
    values = set()
    for tree in trees.values():
        for node, _, outer, parent in scoped(tree):
            if not (isinstance(node, ast.Name) and node.id == func.name) or isinstance(node.ctx, ast.Store):
                continue
            if not (isinstance(parent, ast.Call) and parent.func is node):
                return None  # the helper escapes: its callers cannot all be seen
            keywords = {kw.arg: kw.value for kw in parent.keywords}
            arg = (parent.args[position] if position is not None and position < len(parent.args)
                   else keywords.get(name))
            names = key_names(arg, tree, outer) if arg is not None else None
            if names is None:
                return None
            values |= names
    return values


def parents_of(tree):
    return _cached(_PARENTS, tree, lambda root: {id(node): parent for node, _, _, parent in scoped(root)})


def or_defaults(node, tree):
    """Operands after ``node`` in ``node or <default> ...``, looking through .strip()/.lower()/str()."""
    parents = parents_of(tree)
    while True:
        parent = parents.get(id(node))
        outer = parents.get(id(parent))
        if (isinstance(parent, ast.Attribute) and parent.attr in ("strip", "lower") and isinstance(outer, ast.Call)
                and outer.func is parent and not outer.args and not outer.keywords):
            node = outer
        elif (isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.func.id == "str"
              and len(parent.args) == 1 and parent.args[0] is node):
            node = parent
        else:
            break
    if isinstance(parent, ast.BoolOp) and isinstance(parent.op, ast.Or):
        return parent.values[[id(value) for value in parent.values].index(id(node)) + 1:]
    return []


def bound_read(node, tree, attrs):
    """(kind, key, default, plain shape) of any read of a key, env name or config.py name, else None:
    the call shapes of read_call, ``x[KEY]`` / ``os.environ[ENV]``, ``config.NAME`` and a bare NAME imported
    from config."""
    if isinstance(node, ast.Call):
        return read_call(node)
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
        receiver = node.value
        owner = receiver.id if isinstance(receiver, ast.Name) else getattr(receiver, "attr", None)
        return "env" if owner == "environ" else "key", node.slice, None, True
    if (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and node.attr in attrs
            and isinstance(node.value, ast.Name)):
        return "attr", ast.Constant(node.attr), None, True
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in attrs and any(
            isinstance(top, ast.ImportFrom) and top.module == "config"
            and any((alias.asname or alias.name) == node.id for alias in top.names) for top in ast.walk(tree)):
        return "attr", ast.Constant(node.id), None, True
    return None


def check_secondary_defaults(registry, sources):
    """Every other default of a bound key, env name or config.py name, in any read shape, equals the registry."""
    tables, disabled = bound_defaults(registry)
    trees = {rel: parse(src) for rel, src in sorted(sources.items())}
    for rel, tree in trees.items():
        for node, qual, func, parent in scoped(tree):
            read = bound_read(node, tree, tables["attr"])
            if not read:
                continue
            kind, key, default, plain = read
            where = f"{rel}:{node.lineno}"
            assert not isinstance(key, ast.Starred) and not (key is None and any(
                kw.arg is None for kw in node.keywords)), f"{where}: unsupported read shape"
            names = key_names(key, tree, func) if key is not None else None
            if names is None and kind == "env":
                # An env helper (def f(name): os.getenv(name)) is followed to its callers; it may not read a bound env.
                helper = func in tree.body and isinstance(key, ast.Name) and bound_values(tree, func, key.id) == [None]
                passed = parameter_values(func, key.id, trees) if helper else None
                assert passed is not None, f"{where}: environment variable name is not a literal"
                hit = sorted(passed & tables["env"].keys())
                assert not hit, f"{where}: reads bound env {hit} through helper {func.name}()"
                continue
            if names is None:
                continue
            bound = sorted(names & tables[kind].keys())
            if not bound:
                continue
            where = f"{where} {ast.unparse(node)}"
            assert plain, f"{where}: unsupported read shape"
            defaults = ([] if default is None else [default]) + or_defaults(node, tree)  # read or <default>
            for name in bound:
                expected = tables[kind][name]
                for value in defaults:
                    assert isinstance(value, ast.Constant), f"{where}: default is not a literal ({ast.unparse(value)})"
                    if (rel, name, value.value) in SECONDARY_DEFAULT_EXCEPTIONS:
                        continue
                    if value.value is None and (kind, name) in disabled:
                        continue  # None and '' both leave a disabled binding off
                    assert same(value.value, expected), f"{where}: default {value.value!r}, registry {expected!r}"


def owned_writes(rel, tree):
    """The nodes load_config_writes models: writes through load_config's ``config`` (its initial dict,
    ``config[...] =`` and ``config.update({...})``) and the dict get_config_dict returns. Nothing else in
    those two functions is exempt, so they cannot set an environment variable or another mapping."""
    owned = set()
    for top in tree.body:
        if not (isinstance(top, ast.FunctionDef) and (rel, top.name) in CONFIG_OWNERS):
            continue
        if top.name == "get_config_dict":
            owned |= {id(node.value) for node in ast.walk(top) if isinstance(node, ast.Return)
                      and isinstance(node.value, ast.Dict)}
            continue
        owned.add(id(module_value(top, "config")))
        for node in ast.walk(top):
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "config":
                owned.add(id(node))
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "update"
                  and isinstance(node.func.value, ast.Name) and node.func.value.id == "config"
                  and len(node.args) == 1 and isinstance(node.args[0], ast.Dict)):
                owned.add(id(node.args[0]))
    return owned


def check_bound_writes(registry, sources):
    """Bound keys and env names are written only through load_config's own dict and get_config_dict."""
    tables, _ = bound_defaults(registry)
    bound = tables["key"].keys() | tables["env"].keys()
    for rel, src in sorted(sources.items()):
        tree = parse(src)
        owned = owned_writes(rel, tree)
        for node, qual, func, _ in scoped(tree):
            if id(node) in owned:
                continue
            written = set()
            if isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
                written = key_names(node.slice, tree, func) or set()
            elif isinstance(node, ast.Dict):
                written = {key.value for key in node.keys if isinstance(key, ast.Constant) and type(key.value) is str}
            elif isinstance(node, ast.Call):
                written = {kw.arg for kw in node.keywords if kw.arg}
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
                if name in ("pop", "putenv", "unsetenv") and node.args:
                    written |= key_names(node.args[0], tree, func) or set()
            hit = sorted(written & bound)
            assert not hit, f"{rel}:{node.lineno} {ast.unparse(node)[:120]}: writes {hit} outside load_config's config"


def binding_slots(registry):
    """load_config key / env name -> the model or provider binding it carries."""
    slots = {"key": {}, "env": {}}
    for path, (where, code, env, _, provider_env, _) in zip(CODE_BINDINGS, code_expectations(registry)):
        if shape_at(path) in (MODEL, OPTIONAL_MODEL):
            slots["key"][code["main"]] = slots["env"][env] = where
            if provider_env:
                slots["key"][code["provider"]] = slots["env"][provider_env] = f"{where}.provider"
    return slots


def _unwrap(node):
    """``node`` without .strip()/.lower()/str() around it (the wrappers or_defaults looks through)."""
    while isinstance(node, ast.Call) and not node.keywords:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("strip", "lower") and not node.args:
            node = func.value
        elif isinstance(func, ast.Name) and func.id == "str" and len(node.args) == 1:
            node = node.args[0]
        else:
            break
    return node


def slots_of(node, tree, func, slots, seen=()):
    """The model/provider bindings an expression passes on ("?" for a branch that passes none)."""
    none = frozenset()

    def recurse(child):
        return slots_of(child, tree, func, slots, seen)

    if isinstance(node, ast.Call):
        read = read_call(node)
        if read and read[0] in slots:
            names = key_names(read[1], tree, func) if read[1] is not None else None
            return frozenset(slots[read[0]][name] for name in names or () if name in slots[read[0]])
        call = node.func
        if isinstance(call, ast.Attribute) and call.attr in ("strip", "lower") and not node.args:
            return recurse(call.value)
        if isinstance(call, ast.Name) and call.id == "str" and len(node.args) == 1:
            return recurse(node.args[0])
        return none
    if isinstance(node, ast.Subscript):
        receiver = node.value
        owner = receiver.id if isinstance(receiver, ast.Name) else getattr(receiver, "attr", None)
        table = slots["env" if owner == "environ" else "key"]
        return frozenset(table[name] for name in key_names(node.slice, tree, func) or () if name in table)
    if isinstance(node, ast.Attribute):
        found = FIELD_SLOTS.get(node.attr) or JEV_SLOTS.get(node.attr)
        return frozenset([found]) if found else none
    if isinstance(node, ast.Name):
        if node.id in seen:
            return none  # a rebinding through itself carries only what its other bindings carry
        local = bound_values(tree, func, node.id) if func is not None else []
        if not local:
            return frozenset([JEV_SLOTS[node.id]]) if node.id in JEV_SLOTS else none
        found = [none if value is None else slots_of(value, tree, func, slots, seen + (node.id,)) for value in local]
        return frozenset().union(*(slots or {"?"} for slots in found)) if any(found) else none  # every binding
    if isinstance(node, ast.BoolOp):
        parts = [recurse(value) for value in node.values]
        if not any(parts):
            return none
        assert isinstance(node.op, ast.Or), f"conditional model expression {ast.unparse(node)}"
        # Every operand may be the result: a binding carries its slot and None leaves it unset. A literal
        # is a default only right after a direct read (check_secondary_defaults compares it with the
        # registry); any other operand (a literal after an alias or field, a helper call) is a branch that
        # carries no binding ("?").
        found, direct_read = set(), False
        for value, part in zip(node.values, parts):
            if part:
                found |= part
                read = _unwrap(value)
                direct_read = (isinstance(read, ast.Subscript)
                               or (isinstance(read, ast.Call) and read_call(read) is not None))
            elif not (isinstance(value, ast.Constant) and (
                    value.value is None or (direct_read and type(value.value) is str))):
                found.add("?")
        return frozenset(found)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set, ast.Starred)):  # containers carry their items
        return frozenset().union(*(recurse(item) for item in ([node.value] if isinstance(node, ast.Starred) else node.elts)))
    if isinstance(node, ast.IfExp):
        branches = [recurse(node.body), recurse(node.orelse)]
        return frozenset().union(*(branch or {"?"} for branch in branches)) if any(branches) else none
    return none


def model_sites(tree):
    """(enclosing name, callee or kind, argument, value, function scope) for every value handed on."""
    for node, qual, func, parent in scoped(tree):
        if isinstance(node, ast.Call):
            callee = ast.unparse(node.func)
            passive = (isinstance(node.func, ast.Name) and node.func.id in PASSIVE_CALLS) or (
                isinstance(node.func, ast.Attribute) and node.func.attr in LOG_METHODS)
            for index, arg in enumerate([] if passive else node.args):
                yield qual, callee, f"#{index}", arg, func
            for kw in node.keywords:
                if kw.arg is None or SITE_NAME.fullmatch(kw.arg):
                    yield qual, callee, kw.arg or "**", kw.value, func
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            positional = args.posonlyargs + args.args
            pairs = list(zip(positional[len(positional) - len(args.defaults):], args.defaults))
            for arg, default in pairs + list(zip(args.kwonlyargs, args.kw_defaults)):
                if default is not None and SITE_NAME.fullmatch(arg.arg):
                    yield f"{qual}.{node.name}" if qual else node.name, "def", arg.arg, default, func
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Attribute) and SITE_NAME.fullmatch(target.attr):
                    yield qual, "attr", target.attr, node.value, func
                elif (isinstance(target, ast.Name) and isinstance(parent, ast.ClassDef)
                      and SITE_NAME.fullmatch(target.id)):
                    yield qual, "class", target.id, node.value, func
        elif isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom)) and node.value is not None:
            yield qual, "return", "value", node.value, func
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                name = key.value if isinstance(key, ast.Constant) and type(key.value) is str else ast.unparse(key or value)
                yield qual, "dict", "**" if key is None else name, value, func


def check_model_sites(registry, sources, sites=None):
    """Each model/provider binding reaches only the call, default or field the registry slot names."""
    sites = MODEL_SITES if sites is None else sites
    slots = binding_slots(registry)
    p03_references(registry)
    known = {*slots["key"].values(), *JEV_SLOTS.values(), *FIELD_SLOTS.values(), "?"}
    found = {}
    for rel, src in sorted(sources.items()):
        tree = parse(src)
        for qual, callee, arg, value, func in model_sites(tree):
            site = (rel, qual, callee, arg)
            if (rel, qual) in CONFIG_OWNERS:
                continue  # load_config / get_config_dict are modelled completely by load_config_writes
            passed = slots_of(value, tree, func, slots)
            if site in sites:
                found.setdefault(site, []).append(((value.lineno, value.col_offset), "|".join(sorted(passed)) or "-"))
            else:
                assert not passed, (f"unclassified model site {rel}:{value.lineno} {qual} {callee} {arg}="
                                    f"{ast.unparse(value)} passes {sorted(passed)}")
    for site, expected in sites.items():
        assert all(set(slot.split("|")) <= known for slot in expected), f"{site} names an unknown binding"
        if site[0] in sources:
            passed = [slot for _, slot in sorted(found.get(site, []))]  # in source order
            assert passed == list(expected), f"model site {site}: code passes {passed}, registry binding {list(expected)}"


def forwarded(node, tree, func):
    """What an expression forwards: "param:<name>", "self.<attr>", "local:<name>[.<attr>]", else "-"."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.value.id == "self":
            return f"self.{node.attr}"
        owner = forwarded(node.value, tree, func)
        return f"{owner}.{node.attr}" if owner.startswith("local:") else "-"
    if isinstance(node, ast.Name) and func is not None:
        args = func.args
        params = {arg.arg for arg in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg] if arg}
        values = bound_values(tree, func, node.id)
        if node.id in params:
            return f"param:{node.id}" if values == [None] else "-"
        if len(values) == 1 and values[0] is not None:
            return f"local:{node.id}"
    return "-"


def _shallow(value):
    """Nodes of a site value, without the arguments of nested calls or the entries of nested dicts:
    those are sites of their own."""
    stack = [value]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, ast.Call):
            stack.append(node.func)
        elif not isinstance(node, ast.Dict):
            stack.extend(ast.iter_child_nodes(node))


def check_forward_sites(sources, sites=None):
    """Each P03 model value reaches its provider request (and the price/identity built from it) unchanged."""
    sites = FORWARD_SITES if sites is None else sites
    sites = {site: expected for site, expected in sites.items() if site[0] in sources}
    tracked, attrs = {}, set()
    for (rel, qual, _, _), expected in sites.items():
        tracked.setdefault((rel, qual), set()).update(expected)
        attrs |= {(rel, qual.split(".")[0], value[len("self."):]) for value in expected if value.startswith("self.")}
    found = {}
    for rel in sorted({site[0] for site in sites}):
        tree = parse(sources[rel])
        for qual, callee, arg, value, func in model_sites(tree):
            site = (rel, qual, callee, arg)
            if site in sites:
                found.setdefault(site, []).append(((value.lineno, value.col_offset), forwarded(value, tree, func)))
                continue
            carried = {forwarded(node, tree, func) for node in _shallow(value)} & tracked.get((rel, qual), set())
            assert not carried, (f"unclassified forward site {rel}:{value.lineno} {qual} {callee} {arg}="
                                 f"{ast.unparse(value)[:80]} forwards {sorted(carried)}")
        # Every store to a forwarded self.<attr> is a listed plain assignment (no augmented, del or setattr).
        for node, qual, _, parent in scoped(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr")
                    and any(key[:2] == (rel, qual.split(".")[0]) for key in attrs)):
                names = {arg.value for arg in node.args[1:2] if isinstance(arg, ast.Constant)}
                assert len(node.args) > 1 and len(names) == 1, f"{rel}:{node.lineno} computed {ast.unparse(node)[:80]}"
                target = next(iter(names))
            elif (isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load)
                  and isinstance(node.value, ast.Name) and node.value.id == "self"):
                target = node.attr
                if isinstance(parent, ast.Assign) and parent.targets == [node] and (rel, qual, "attr", target) in sites:
                    continue
            else:
                continue
            assert (rel, qual.split(".")[0], target) not in attrs, (
                f"unlisted store {rel}:{node.lineno} {qual}: {ast.unparse(parent if isinstance(node, ast.Attribute) else node)[:80]}")
    for site, expected in sites.items():
        passed = [value for _, value in sorted(found.get(site, []))]
        assert passed == list(expected), f"forward site {site}: code passes {passed}, expected {list(expected)}"


def code_sources():
    sources = {}
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if rel.parts[0] == "tests" or any(part.startswith(".") or part in ("__pycache__", "site-packages")
                                          for part in rel.parts):
            continue
        sources[rel.as_posix()] = path.read_text(encoding="utf-8")
    assert {"main.py", "config.py"} <= sources.keys(), "repository sources not found"
    return sources


def check_jev_pin(registry, jev_src):
    refs = p03_references(registry)
    classify = use_entry(registry, CLASSIFY_USE)
    pin = binding(classify, ("model",))
    assert "env" in pin and pin["env"] is None, "jev.py has no model override; registry env must be null"
    model = registry_model(registry, pin.get("value"))
    assert same(model["provider"], "typesafe"), f"{pin['value']} is not a JEV (typesafe) model"
    tree = ast.parse(jev_src)
    expression = module_value(tree, "JEV_MODEL")
    assert isinstance(expression, ast.Constant) and same(expression.value, pin["value"]), (
        f"jev.py JEV_MODEL {ast.unparse(expression)} differs from registry {pin['value']!r}")
    route = binding(classify, ("pending_route",))
    constants = {"JEV_MODEL": pin["value"]}
    for name, slot in JEV_ROUTE_SLOTS.items():
        expression = module_value(tree, name)
        assert isinstance(expression, ast.Constant) and same(expression.value, route.get(slot)), (
            f"jev.py {name} {ast.unparse(expression)} differs from registry pending_route.{slot}")
        constants[name] = expression.value
    routes = module_value(tree, "ROUTE_MODELS")
    assert isinstance(routes, ast.Tuple) and routes.elts, "jev.py ROUTE_MODELS must be a literal tuple"
    classified = {model_id for where, model_id, _ in refs if where.startswith(CLASSIFY_USE + ".")}
    for item in routes.elts:
        assert isinstance(item, ast.Tuple) and len(item.elts) == 2, f"route {ast.unparse(item)}"
        label, target = item.elts
        assert isinstance(label, ast.Constant) and label.value in ROUTE_PROVIDERS, f"route provider {ast.unparse(label)}"
        assert isinstance(target, ast.Name) and target.id in constants, f"route model {ast.unparse(target)}"
        model_id = constants[target.id]
        assert model_id in classified, f"jev.py routes to {model_id!r}, which {CLASSIFY_USE} does not name"
        assert same(registry_model(registry, model_id)["provider"], ROUTE_PROVIDERS[label.value]), (
            f"jev.py routes {model_id} as {label.value!r}")
    check_model_sites(registry, {JEV_PATH: jev_src})
    check_forward_sites({JEV_PATH: jev_src})


# --- checks against the real registry, manifest and code ---------------------------------

@pytest.fixture(scope="module")
def registry():
    override = os.environ.get("MODELS_REGISTRY_PATH")
    path = Path(override).expanduser() if override is not None else DEFAULT_REGISTRY
    if not path.is_file():
        pytest.fail(f"models registry not found at {path!s}; set MODELS_REGISTRY_PATH "
                    "to ai-workflow-registry/models.yaml")
    return load_registry(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def manifest():
    return load_manifest(Path(llm_responses.PRICING_PATH).read_text(encoding="utf-8"))


def test_required_p03_models_are_priced_at_registry_rates(registry, manifest):
    check_pricing(registry, manifest, llm_responses._price, required_openai_models(registry))


def test_code_defaults_match_registry(registry):
    sources = code_sources()
    check_code_defaults(registry, sources["config.py"], sources["main.py"])
    check_secondary_defaults(registry, sources)
    check_bound_writes(registry, sources)
    check_model_sites(registry, sources)
    check_forward_sites(sources)


def test_jev_pin_matches_registry(registry):
    check_jev_pin(registry, (ROOT / "scripts" / "jev_classify" / "jev.py").read_text(encoding="utf-8"))


# --- the checks reject drift (synthetic inputs; no registry checkout needed) --------------

def synthetic():
    registry = {
        "schema_version": 1,
        "providers": {"openai": {"api_key_env": {"env": "OPENAI_API_KEY"}},
                      "typesafe": {"api_key_file_env": {"env": "JEV_API_KEY_FILE"}},
                      "openrouter": {"api_key_env": {"env": "OPENROUTER_API_KEY"}},
                      "xai": {"api_key_env": {"env": "XAI_API_KEY"}}},
        "models": {
            "gpt-6-luna": {"provider": "openai",
                           "price": {"input": 0.10, "cached_input": 0.01, "cache_write": 0.125, "output": 0.50},
                           "long_context": {"input_x": 2.0, "output_x": 1.5}},
            "gpt-5-mini-2025-08-07": {"provider": "openai",
                                      "price": {"input": 0.25, "cached_input": 0.025, "output": 2.0}},
            "gpt-5-nano-2025-08-07": {"provider": "openai",
                                      "price": {"input": 0.05, "cached_input": 0.005, "output": 0.40}},
            "gpt-6.2-sol": {"provider": "openai", "price": {"input": 2.0, "cached_input": 0.2, "output": 10.0}},
            "grok-5": {"provider": "xai", "price": {"input": 1.0, "output": 2.0}},
            "jev-1.13.0": {"provider": "typesafe", "price": {"input": 0.042, "output": 0.0}},
            "jev-1.16.0": {"provider": "typesafe", "price": {"input": 0.042, "output": 0.0}},
            "perplexity/pplx-decider-v1.3:free": {"provider": "openrouter", "price": {"input": 0.0, "output": 0.0}},
        },
        "uses": {
            TRANSCRIPT_USE: {
                "pipeline_mode": {"value": "direct_luna", "env": "LLM_PIPELINE_MODE",
                                  "allowed": ["direct_luna", "legacy_two_stage"], "code_default": "legacy_two_stage"},
                "direct": {
                    "model": {"value": "gpt-6-luna", "env": "DIRECT_LLM_MODEL"},
                    "reasoning_effort": {"value": "low", "env": "DIRECT_LLM_REASONING_EFFORT",
                                         "code_default": "medium"},
                    "max_input": {"value": 200000, "env": "DIRECT_MAX_INPUT_TOKENS"},
                    "max_output": {"value": 32000, "env": "DIRECT_MAX_OUTPUT_TOKENS"},
                    "output_suffix": {"value": "luna-low", "env": "MAIN_LLM_OUTPUT_SUFFIX"},
                },
                "legacy_two_stage": {
                    "main": {"provider": "openai", "model": "gpt-5-mini-2025-08-07", "env": "MAIN_LLM_MODEL",
                             "provider_env": "MAIN_LLM_PROVIDER"},
                    "preprocess": {"model": "gpt-5-nano-2025-08-07", "env": "PREPROCESS_LLM_MODEL"},
                    "fallback": {"provider_env": "MAIN_LLM_FALLBACK_PROVIDER", "model_env": "MAIN_LLM_FALLBACK_MODEL",
                                 "value": "none"},
                },
                "stt": {"engine": "mlx-whisper", "status": "legacy", "note": "no call path"},
            },
            CLASSIFY_USE: {
                "model": {"value": "jev-1.13.0", "env": None},
                "pending_route": {"primary": "perplexity/pplx-decider-v1.3:free", "over_free_limit": "jev-1.16.0",
                                  "legacy_cached": ["jev-1.13.0"], "env": "P03_CLASSIFY_ROUTE",
                                  "daily_limit_env": "P03_DECIDER_DAILY_LIMIT"},
                "note": "rollout awaits verification",
            },
            "kdb.graph": {"deep": ["gpt-6.2-sol"]},
        },
    }
    manifest = {"version": "test", "long_context_boundary_tokens": 272000, "models": {}}
    for model_id in ("gpt-6-luna", "gpt-5-mini-2025-08-07", "gpt-5-nano-2025-08-07"):
        price = registry["models"][model_id]["price"]
        manifest["models"][model_id] = {"short_context": dict(price), "long_context": dict(price)}
    return registry, manifest


def run_pricing(tmp_path, monkeypatch, registry, manifest):
    path = tmp_path / "pricing.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(llm_responses, "PRICING_PATH", path)
    check_pricing(registry, manifest, llm_responses._price, required_openai_models(registry))


def test_pricing_check_accepts_consistent_inputs(tmp_path, monkeypatch):
    registry, manifest = synthetic()
    run_pricing(tmp_path, monkeypatch, registry, manifest)


def _transcript(r):
    return r["uses"][TRANSCRIPT_USE]


def _fallback(r, **fields):
    entry = {"provider_env": "MAIN_LLM_FALLBACK_PROVIDER", "model_env": "MAIN_LLM_FALLBACK_MODEL"}
    entry.update(fields)
    _transcript(r)["legacy_two_stage"]["fallback"] = entry


PRICING_DRIFT = [
    ("drop-manifest-model", lambda r, m: m["models"].pop("gpt-5-nano-2025-08-07"), "missing from the pricing"),
    ("empty-manifest", lambda r, m: m.update(models={}), "prices no models"),
    ("drop-registry-model", lambda r, m: r["models"].pop("gpt-5-nano-2025-08-07"), "not in the registry"),
    ("scalar-binding", lambda r, m: _transcript(r)["direct"].update(model="gpt-6-luna"), "must be a mapping"),
    ("bound-model-not-openai", lambda r, m: r["models"]["gpt-5-mini-2025-08-07"].update(provider="xai"),
     "declares provider"),
    ("declared-provider-differs", lambda r, m: _transcript(r)["legacy_two_stage"]["main"].update(provider="xai"),
     "declares provider"),
    ("unpriced-p03-openai-fallback",
     lambda r, m: _fallback(r, provider="openai", value="gpt-6.2-sol"), "missing from the pricing"),
    # R283 (review round 1): references outside the three fixed transcript bindings.
    ("dangling-fallback-declaring-openai",
     lambda r, m: _fallback(r, provider="openai", model="gpt-7-absent"), "'gpt-7-absent' is not in the registry"),
    ("dangling-fallback-without-provider",
     lambda r, m: _fallback(r, value="gpt-7-absent"), "reads provider_env but declares no provider"),
    ("dangling-binding-without-provider",
     lambda r, m: _transcript(r)["legacy_two_stage"]["preprocess"].update(model="gpt-7-absent"),
     "'gpt-7-absent' is not in the registry"),
    ("fallback-provider-mismatch", lambda r, m: _fallback(r, provider="openai", value="grok-5"), "declares provider"),
    ("disabled-fallback-declares-provider",
     lambda r, m: _fallback(r, provider="openai", value="none"), "disabled"),
    ("disabled-fallback-declares-model",
     lambda r, m: _fallback(r, model="none"), "disabled"),
    ("disabled-fallback-null", lambda r, m: _fallback(r, value=None), "must be a model id"),
    ("disabled-required-binding",
     lambda r, m: _transcript(r)["legacy_two_stage"]["preprocess"].update(model="none"), "cannot be disabled"),
    ("dangling-code-default",
     lambda r, m: _transcript(r)["direct"]["model"].update(code_default="gpt-7-absent"), "not in the registry"),
    ("dangling-route-primary",
     lambda r, m: r["uses"][CLASSIFY_USE]["pending_route"].update(primary="absent/decider"), "not in the registry"),
    ("dangling-route-legacy-cached",
     lambda r, m: r["uses"][CLASSIFY_USE]["pending_route"]["legacy_cached"].append("jev-0.9"), "not in the registry"),
    ("route-legacy-cached-scalar",
     lambda r, m: r["uses"][CLASSIFY_USE]["pending_route"].update(legacy_cached="jev-1.13.0"), "legacy_cached"),
    ("unclassified-route-key",
     lambda r, m: r["uses"][CLASSIFY_USE]["pending_route"].update(secondary="gpt-7-absent"), "unclassified keys"),
    ("unclassified-binding-key",
     lambda r, m: _transcript(r)["direct"].update(fallback_model={"value": "gpt-7-absent"}), "unclassified keys"),
    ("unclassified-binding-field",
     lambda r, m: _transcript(r)["direct"]["model"].update(alt_model="gpt-7-absent"), "unclassified keys"),
    ("unclassified-p03-use",
     lambda r, m: r["uses"].update({"p03.summary": {"model": {"value": "gpt-7-absent"}}}), "unclassified P03 uses"),
    ("setting-carries-model",
     lambda r, m: _transcript(r)["direct"]["reasoning_effort"].update(model="gpt-7-absent"), "must be a setting"),
    ("active-stt-engine", lambda r, m: _transcript(r)["stt"].update(status="active"), "active engine"),
    ("missing-binding", lambda r, m: _transcript(r)["legacy_two_stage"].pop("preprocess"), "lacks ['preprocess']"),
    ("model-provider-unknown",
     lambda r, m: r["models"]["jev-1.16.0"].update(provider="typesafe-v2"), "not a registry provider"),
    ("binding-env-not-name",
     lambda r, m: _transcript(r)["direct"]["model"].update(env="direct-llm-model"), "not an env name"),
    ("long-input-drift", lambda r, m: m["models"]["gpt-6-luna"]["long_context"].update(input=0.20), "long-context input"),
    ("long-cached-drift", lambda r, m: m["models"]["gpt-6-luna"]["long_context"].update(cached_input=0.02),
     "long-context cached_input"),
    ("long-output-drift-unscaled-model",
     lambda r, m: m["models"]["gpt-5-mini-2025-08-07"]["long_context"].update(output=3.0), "long-context output"),
    ("luna-multiplier-drift", lambda r, m: r["models"]["gpt-6-luna"]["long_context"].update(output_x=2.0),
     "long-context output"),
    ("unknown-multiplier", lambda r, m: r["models"]["gpt-6-luna"]["long_context"].update(cache_write_x=2.0),
     "unchecked keys"),
    ("multiplier-on-unscaled-model",
     lambda r, m: r["models"]["gpt-5-mini-2025-08-07"].update(long_context={"input_x": 2.0}), "long-context input"),
    ("multiplier-wrong-type", lambda r, m: r["models"]["gpt-6-luna"]["long_context"].update(input_x="2.0"),
     "input_x"),
    ("short-rate-int", lambda r, m: m["models"]["gpt-5-mini-2025-08-07"]["short_context"].update(output=2),
     "short_context.output = 2"),
    ("short-rate-string", lambda r, m: m["models"]["gpt-6-luna"]["short_context"].update(input="0.10"),
     "short_context.input"),
    ("short-rate-bool", lambda r, m: m["models"]["gpt-6-luna"]["short_context"].update(output=True),
     "short_context.output"),
    ("registry-rate-drift", lambda r, m: r["models"]["gpt-5-nano-2025-08-07"]["price"].update(input=0.06),
     "short input"),
    ("manifest-extra-component",
     lambda r, m: m["models"]["gpt-5-nano-2025-08-07"]["short_context"].update(cache_write=0.1), "components differ"),
    ("boundary-string", lambda r, m: m.update(long_context_boundary_tokens="272000"), "boundary"),
    ("boundary-bool", lambda r, m: m.update(long_context_boundary_tokens=True), "boundary"),
    ("manifest-prices-unknown-model",
     lambda r, m: m["models"].update({"gpt-unknown": copy.deepcopy(m["models"]["gpt-5-nano-2025-08-07"])}),
     "'gpt-unknown' is not in the registry"),
    ("manifest-prices-non-openai",
     lambda r, m: m["models"].update({"jev-1.13.0": {
         "short_context": {"input": 0.042, "cached_input": 0.0, "output": 0.0},
         "long_context": {"input": 0.042, "cached_input": 0.0, "output": 0.0}}}), "non-OpenAI"),
]


@pytest.mark.parametrize("mutate,match", [case[1:] for case in PRICING_DRIFT], ids=[case[0] for case in PRICING_DRIFT])
def test_pricing_check_rejects_drift(tmp_path, monkeypatch, mutate, match):
    registry, manifest = synthetic()
    mutate(registry, manifest)
    with pytest.raises(AssertionError, match=re.escape(match)):
        run_pricing(tmp_path, monkeypatch, registry, manifest)


# R283/R284 sweep (review round 1): malformed registry YAML fails closed when loaded.
REGISTRY_YAML_DRIFT = [
    ("duplicate-schema-version", lambda t: t.replace("schema_version: 1\n", "schema_version: 2\nschema_version: 1\n"),
     "duplicate key 'schema_version'"),
    ("duplicate-model-id", lambda t: t.replace("  gpt-5-nano-2025-08-07:\n", "  gpt-5-nano-2025-08-07:\n    provider: xai\n"
                                                                            "  gpt-5-nano-2025-08-07:\n"),
     "duplicate key 'gpt-5-nano-2025-08-07'"),
    ("duplicate-binding-field", lambda t: t.replace("        model: gpt-5-mini-2025-08-07\n",
                                                    "        model: grok-5\n        model: gpt-5-mini-2025-08-07\n"),
     "duplicate key 'model'"),
    ("merge-key", lambda t: t.replace("  gpt-6.2-sol:\n", "  gpt-6.2-sol:\n    <<: {provider: xai}\n"), "merge keys"),
    ("schema-version-string", lambda t: t.replace("schema_version: 1\n", "schema_version: '1'\n"), "unsupported"),
    ("schema-version-bool", lambda t: t.replace("schema_version: 1\n", "schema_version: true\n"), "unsupported"),
    ("schema-version-float", lambda t: t.replace("schema_version: 1\n", "schema_version: 1.0\n"), "unsupported"),
    ("models-list", lambda t: t.replace("models:\n", "models: []\nold_models:\n", 1), "registry models must be"),
    ("missing-uses", lambda t: t.replace("uses:\n", "old_uses:\n"), "registry uses must be"),
    ("missing-providers", lambda t: t.replace("providers:\n", "old_providers:\n"), "registry providers must be"),
    ("document-list", lambda t: "- " + t.replace("\n", "\n  "), "registry must be a mapping"),
    ("two-documents", lambda t: t + "---\nschema_version: 1\n", "malformed registry YAML"),
    ("no-value-means-false", lambda t: t.replace("value: none", "value: no"), "must be a model id"),
]


def test_registry_loader_accepts_synthetic_yaml():
    registry, _ = synthetic()
    assert load_registry(yaml.safe_dump(registry, sort_keys=False)) == registry


@pytest.mark.parametrize("edit,match", [case[1:] for case in REGISTRY_YAML_DRIFT],
                         ids=[case[0] for case in REGISTRY_YAML_DRIFT])
def test_registry_loader_rejects_malformed_yaml(edit, match):
    registry, _ = synthetic()
    text = yaml.safe_dump(registry, sort_keys=False)
    edited = edit(text)
    assert edited != text
    with pytest.raises(AssertionError, match=re.escape(match)):
        required_openai_models(load_registry(edited))


def test_manifest_loader_rejects_duplicate_keys():
    assert load_manifest('{"version": "a", "models": {}}') == {"version": "a", "models": {}}
    with pytest.raises(AssertionError, match="duplicate keys"):
        load_manifest('{"version": "a", "models": {"m": {"short_context": {"input": 1.0, "input": 2.0}}}}')


CONFIG_SRC = '''
import os
LLM_PIPELINE_MODE = os.getenv("LLM_PIPELINE_MODE", "legacy_two_stage").strip().lower()
MAIN_LLM_MODEL = os.getenv("DIRECT_LLM_MODEL", "gpt-6-luna").strip()
DIRECT_LLM_REASONING_EFFORT = os.getenv("DIRECT_LLM_REASONING_EFFORT", "medium").strip().lower()
DIRECT_MAX_INPUT_TOKENS = int(os.getenv("DIRECT_MAX_INPUT_TOKENS", "200000"))
DIRECT_MAX_OUTPUT_TOKENS = int(os.getenv("DIRECT_MAX_OUTPUT_TOKENS", "32000"))
AUDIO_SIZE_THRESHOLD_MB = 1024


def get_config_dict():
    """Overlay applied by main.load_config."""
    return {
        "AUDIO_SIZE_THRESHOLD_MB": AUDIO_SIZE_THRESHOLD_MB,
        "LLM_PIPELINE_MODE": LLM_PIPELINE_MODE,
        "DIRECT_LLM_MODEL": MAIN_LLM_MODEL,
        "DIRECT_LLM_REASONING_EFFORT": DIRECT_LLM_REASONING_EFFORT,
        "DIRECT_MAX_INPUT_TOKENS": DIRECT_MAX_INPUT_TOKENS,
        "DIRECT_MAX_OUTPUT_TOKENS": DIRECT_MAX_OUTPUT_TOKENS,
    }
'''

MAIN_SRC = '''
import os
from config import get_config_dict


def load_config() -> dict:
    config = {
        'MAIN_LLM_PROVIDER': os.getenv('MAIN_LLM_PROVIDER', 'openai').strip().lower(),
        'MAIN_LLM_MODEL': os.getenv('MAIN_LLM_MODEL', 'gpt-5-mini-2025-08-07').strip(),
        'DIRECT_LLM_MODEL': os.getenv('DIRECT_LLM_MODEL', 'gpt-6-luna').strip(),
        'LLM_PIPELINE_MODE': os.getenv('LLM_PIPELINE_MODE', 'legacy_two_stage').strip().lower(),
        'DIRECT_LLM_REASONING_EFFORT': os.getenv('DIRECT_LLM_REASONING_EFFORT', 'medium').strip().lower(),
        'DIRECT_MAX_INPUT_TOKENS': int(os.getenv('DIRECT_MAX_INPUT_TOKENS', '200000')),
        'DIRECT_MAX_OUTPUT_TOKENS': int(os.getenv('DIRECT_MAX_OUTPUT_TOKENS', '32000')),
        'MAIN_LLM_FALLBACK_PROVIDER': os.getenv('MAIN_LLM_FALLBACK_PROVIDER', '').strip().lower(),
        'MAIN_LLM_FALLBACK_MODEL': os.getenv('MAIN_LLM_FALLBACK_MODEL', '').strip(),
        'PREPROCESS_LLM_MODEL': os.getenv('PREPROCESS_LLM_MODEL', 'gpt-5-nano-2025-08-07').strip(),
    }
    try:
        config.update(get_config_dict())
    except Exception:
        config.update({'AUDIO_SIZE_THRESHOLD_MB': 1024})
    for _name, _default in (("LIVE_REPLAY_WAIT_HOURS", 72), ("LIVE_RETRY_MIN_INTERVAL_MIN", 60)):
        _value = os.getenv(_name, "").strip()
        if _value:
            config[_name] = float(_value)
        else:
            config.setdefault(_name, _default)
    if config['LLM_PIPELINE_MODE'] not in {'direct_luna', 'legacy_two_stage'}:
        raise ValueError('LLM_PIPELINE_MODE must be direct_luna or legacy_two_stage')
    config['VIDEO_WORKERS'] = min(2, max(1, int(config.get('VIDEO_WORKERS', 2))))
    return config


def run(config):
    logger.info("%s %s", config.get("DIRECT_LLM_MODEL", "gpt-6-luna"), config.get("MAIN_LLM_PROVIDER", "openai"))


@dataclass
class MainLlmConfig:
    primary_client: object
    primary_model: str
    primary_provider: str
    fallback_client: object = None
    fallback_model: str = None
    fallback_provider: str = None

    def summarize(self, transcription):
        return stt.summarize_with_chunking(
            transcription, client=self.primary_client, model=self.primary_model, primary_provider=self.primary_provider,
            fallback_client=self.fallback_client, fallback_model=self.fallback_model,
            fallback_provider=self.fallback_provider)


def run_direct_summary(client, transcription, config):
    return call_responses(
        client,
        model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna"),
        input_text=transcription,
        effort=config.get("DIRECT_LLM_REASONING_EFFORT", "medium"),
    )


def initialize_clients(config, openai_client):
    primary_provider = config.get('MAIN_LLM_PROVIDER', 'openai')
    primary_client = _create_llm_provider_client(primary_provider, config, openai_client)
    fallback_client = None
    fallback_provider = config.get('MAIN_LLM_FALLBACK_PROVIDER') or None
    fallback_model = config.get('MAIN_LLM_FALLBACK_MODEL') or None
    if fallback_provider and fallback_model:
        fallback_client = _create_llm_provider_client(fallback_provider, config, openai_client)
    return MainLlmConfig(
        primary_client=primary_client,
        primary_model=config.get('MAIN_LLM_MODEL', 'gpt-5-mini-2025-08-07'),
        primary_provider=primary_provider,
        fallback_client=fallback_client,
        fallback_model=fallback_model,
        fallback_provider=fallback_provider,
    )
'''
# The real MODEL_SITES rows of the main.py functions MAIN_SRC mirrors.
MAIN_SITES = {site: slots for site, slots in MODEL_SITES.items()
              if site[:2] in {("main.py", "run_direct_summary"), ("main.py", "initialize_clients"),
                              ("main.py", "MainLlmConfig.summarize")}}

JEV_SRC = '''
JEV_MODEL = "jev-1.13.0"
DECIDER_MODEL = "perplexity/pplx-decider-v1.3:free"
OVER_LIMIT_MODEL = "jev-1.16.0"
ROUTE_MODELS = (("jev", JEV_MODEL), ("openrouter", DECIDER_MODEL), ("jev", OVER_LIMIT_MODEL))


def rubric_hash(model: str = JEV_MODEL) -> str:
    payload = {"questions": QUESTIONS, "model": model}
    return digest(payload)


class JevProvider:
    name = "jev"
    model = JEV_MODEL

    def __init__(self, *, opener=None, model: str = JEV_MODEL):
        self.model = model
        self.prompt_version = classifier_identity(self.name, model)[2]
        self._opener = opener

    def classify_detail(self, text):
        body = {"state": text, "model": self.model, "questions": QUESTIONS}
        return send(self._opener, body)


class DeciderFirstProvider:
    name = "openrouter"
    model = DECIDER_MODEL

    def __init__(self, *, opener=None):
        self.prompt_version = classifier_identity(self.name, self.model)[2]
        self._opener = opener

    def classify_detail(self, text):
        body = {"state": text, "model": self.model, "questions": QUESTIONS}
        if send(self._opener, body):
            details = {}
            details.update(classifier=self.name, model=self.model)
            return details
        jev = JevProvider(model=OVER_LIMIT_MODEL, opener=self._opener)
        details = jev.classify_detail(text)
        details.update(classifier=jev.name, model=jev.model)
        return details
'''

LOAD_CONFIG_TAIL = "    return config\n"


def _in_load_config(lines):
    """MAIN_SRC with ``lines`` inserted just before load_config's return."""
    return MAIN_SRC.replace(LOAD_CONFIG_TAIL, "".join(f"    {line}\n" for line in lines) + LOAD_CONFIG_TAIL, 1)


def check_all_code_defaults(registry, config_src, main_src, extra=None):
    sources = {"config.py": config_src, "main.py": main_src, **(extra or {})}
    check_code_defaults(registry, config_src, main_src)
    check_secondary_defaults(registry, sources)
    check_bound_writes(registry, sources)
    check_model_sites(registry, sources, MAIN_SITES)


def test_code_default_checks_accept_consistent_inputs():
    registry, _ = synthetic()
    check_all_code_defaults(registry, CONFIG_SRC, MAIN_SRC)
    check_jev_pin(registry, JEV_SRC)


def _registry_main(r, **changes):
    entry = _transcript(r)["legacy_two_stage"]["main"]
    for key, value in changes.items():
        if value is None:
            entry.pop(key)
        else:
            entry[key] = value


MAIN_XAI = MAIN_SRC.replace("'MAIN_LLM_PROVIDER', 'openai'", "'MAIN_LLM_PROVIDER', 'xai'")

CODE_DRIFT = [
    ("effort-default", CONFIG_SRC.replace('"medium"', '"high"'), MAIN_SRC, None, None, "'high'"),
    ("preprocess-model", CONFIG_SRC, MAIN_SRC.replace("'gpt-5-nano-2025-08-07'", "'gpt-5-nano'"), None, None,
     "'gpt-5-nano'"),
    ("main-provider", CONFIG_SRC, MAIN_XAI, None, None, "'xai'"),
    ("env-name", CONFIG_SRC.replace('getenv("DIRECT_LLM_MODEL"', 'getenv("MAIN_LLM_MODEL"'), MAIN_SRC, None, None,
     "registry env is 'DIRECT_LLM_MODEL'"),
    ("unsupported-op", CONFIG_SRC.replace('"200000"))', '"200000")) // 2'), MAIN_SRC, None, None, "unsupported"),
    ("unsupported-method", CONFIG_SRC.replace(".strip().lower()", ".strip().upper()", 1), MAIN_SRC, None, None,
     "unsupported"),
    ("environ-get", CONFIG_SRC.replace('os.getenv("DIRECT_LLM_MODEL"', 'os.environ.get("DIRECT_LLM_MODEL"'),
     MAIN_SRC, None, None, "unsupported"),
    ("duplicate-assignment", CONFIG_SRC + 'MAIN_LLM_MODEL = "gpt-6-luna"\n', MAIN_SRC, None, None, "exactly one"),
    ("duplicate-key", CONFIG_SRC, MAIN_SRC.replace("        'PREPROCESS_LLM_MODEL'", "        'MAIN_LLM_MODEL': 'x',\n"
                                                    "        'PREPROCESS_LLM_MODEL'"), None, None, "unique"),
    ("missing-key", CONFIG_SRC, MAIN_SRC.replace("'PREPROCESS_LLM_MODEL': os", "'OTHER': os"), None, None,
     "no initial PREPROCESS_LLM_MODEL"),
    # R283 sweep: the disabled fallback must stay disabled in code.
    ("fallback-model-default", CONFIG_SRC,
     MAIN_SRC.replace("'MAIN_LLM_FALLBACK_MODEL', ''", "'MAIN_LLM_FALLBACK_MODEL', 'gpt-7-absent'"), None, None,
     "'gpt-7-absent'"),
    ("fallback-provider-default", CONFIG_SRC,
     MAIN_SRC.replace("'MAIN_LLM_FALLBACK_PROVIDER', ''", "'MAIN_LLM_FALLBACK_PROVIDER', 'openrouter'"), None, None,
     "'openrouter'"),
    # Review round 1 P1: defaults written after the initial dict (get_config_dict overlay and later writes).
    ("overlay-literal", CONFIG_SRC.replace('"DIRECT_LLM_MODEL": MAIN_LLM_MODEL', '"DIRECT_LLM_MODEL": "gpt-6.2-sol"'),
     MAIN_SRC, None, None, "unsupported default expression: 'gpt-6.2-sol'"),
    ("overlay-other-name",
     CONFIG_SRC.replace('"DIRECT_LLM_MODEL": MAIN_LLM_MODEL', '"DIRECT_LLM_MODEL": DIRECT_LLM_REASONING_EFFORT'),
     MAIN_SRC, None, None, "registry env is 'DIRECT_LLM_MODEL'"),
    ("overlay-new-key", CONFIG_SRC.replace('"LLM_PIPELINE_MODE": LLM_PIPELINE_MODE,',
                                           '"LLM_PIPELINE_MODE": LLM_PIPELINE_MODE,\n        "MAIN_LLM_PROVIDER": "xai",'),
     MAIN_SRC, None, None, "unsupported default expression: 'xai'"),
    ("overlay-name-reassigned", CONFIG_SRC + 'if AUDIO_SIZE_THRESHOLD_MB:\n    MAIN_LLM_MODEL = "gpt-6.2-sol"\n',
     MAIN_SRC, None, None, "exactly one"),
    ("overlay-not-literal", CONFIG_SRC.replace("    return {", "    return dict({").replace("\n    }\n", "\n    })\n"),
     MAIN_SRC, None, None,
     "get_config_dict() must be a dict literal"),
    ("overlay-spread", CONFIG_SRC.replace("    return {", "    return {**EXTRA, "), MAIN_SRC, None, None,
     "unique string literals"),
    ("overlay-other-function", CONFIG_SRC + "\n\ndef get_config_dict():\n    return {}\n", MAIN_SRC, None, None,
     "one get_config_dict"),
    ("overlay-not-imported", CONFIG_SRC, MAIN_SRC.replace("from config import get_config_dict",
                                                           "from settings import get_config_dict"), None, None,
     "must import get_config_dict"),
    ("later-assignment", CONFIG_SRC, _in_load_config(["config['DIRECT_LLM_MODEL'] = 'gpt-6.2-sol'"]), None, None,
     "unsupported default expression: 'gpt-6.2-sol'"),
    ("later-conditional-assignment", CONFIG_SRC,
     _in_load_config(["if config['LLM_PIPELINE_MODE'] == 'legacy_two_stage':",
                      "    config['MAIN_LLM_MODEL'] = 'gpt-6.2-sol'"]), None, None, "unsupported default expression"),
    ("except-branch-update", CONFIG_SRC,
     MAIN_SRC.replace("{'AUDIO_SIZE_THRESHOLD_MB': 1024}", "{'AUDIO_SIZE_THRESHOLD_MB': 1024, 'DIRECT_LLM_MODEL': 'x'}"),
     None, None, "unsupported default expression: 'x'"),
    ("update-other-call", CONFIG_SRC, _in_load_config(["config.update(load_overrides())"]), None, None,
     "must be a dict literal"),
    ("update-keywords", CONFIG_SRC, _in_load_config(["config.update(DIRECT_LLM_MODEL='x')"]), None, None,
     "unsupported use of config.update"),
    ("setdefault-bound-key", CONFIG_SRC, _in_load_config(["config.setdefault('MAIN_LLM_PROVIDER', 'xai')"]), None,
     None, "unsupported default expression: 'xai'"),
    ("loop-key-write", CONFIG_SRC,
     MAIN_SRC.replace('(("LIVE_REPLAY_WAIT_HOURS", 72),', '(("DIRECT_MAX_INPUT_TOKENS", 72),'), None, None,
     "unsupported default expression"),
    ("computed-key-write", CONFIG_SRC, _in_load_config(["config['DIRECT_' + 'LLM_MODEL'] = 'x'"]), None, None,
     "unresolvable load_config key"),
    ("augmented-write", CONFIG_SRC, _in_load_config(["config['DIRECT_LLM_MODEL'] += '-x'"]), None, None,
     "unsupported write to config"),
    ("pop-bound-key", CONFIG_SRC, _in_load_config(["config.pop('MAIN_LLM_PROVIDER')"]), None, None,
     "unsupported call config.pop"),
    ("del-bound-key", CONFIG_SRC, _in_load_config(["del config['MAIN_LLM_PROVIDER']"]), None, None,
     "unsupported write to config"),
    ("config-escapes", CONFIG_SRC, _in_load_config(["apply_overrides(config)"]), None, None, "config escapes"),
    ("config-rebound", CONFIG_SRC, _in_load_config(["config = dict(config, DIRECT_LLM_MODEL='x')"]), None, None,
     "exactly one binding of config"),
    # Every other default read after initialisation (consumers of the loaded config).
    ("secondary-get-default", CONFIG_SRC,
     MAIN_SRC.replace('config.get("DIRECT_LLM_MODEL", "gpt-6-luna")', 'config.get("DIRECT_LLM_MODEL", "gpt-6.2-sol")'),
     None, None, "default 'gpt-6.2-sol'"),
    ("secondary-provider-default", CONFIG_SRC,
     MAIN_SRC.replace('config.get("MAIN_LLM_PROVIDER", "openai")', 'config.get("MAIN_LLM_PROVIDER", "xai")'),
     None, None, "default 'xai'"),
    ("secondary-env-default", CONFIG_SRC, MAIN_SRC, None,
     {"scripts/tool.py": 'import os\nMODEL = os.getenv("PREPROCESS_LLM_MODEL", "gpt-5-nano")\n'}, "default 'gpt-5-nano'"),
    ("secondary-env-default-keyword", CONFIG_SRC, MAIN_SRC, None,
     {"scripts/tool.py": 'import os\nN = os.getenv("DIRECT_MAX_INPUT_TOKENS", default="100000")\n'},
     "default '100000'"),
    ("secondary-environ-default", CONFIG_SRC, MAIN_SRC, None,
     {"scripts/tool.py": 'import os\nP = os.environ.get("MAIN_LLM_FALLBACK_PROVIDER", "openrouter")\n'},
     "default 'openrouter'"),
    ("secondary-int-default", CONFIG_SRC, MAIN_SRC, None,
     {"bench.py": 'def f(c):\n    return c.get("DIRECT_MAX_OUTPUT_TOKENS", "32000")\n'}, "default '32000'"),
    ("secondary-non-literal-default", CONFIG_SRC, MAIN_SRC, None,
     {"bench.py": 'def f(c, d):\n    return c.get("MAIN_LLM_MODEL", d)\n'}, "default is not a literal"),
    ("exception-is-file-scoped", CONFIG_SRC, MAIN_SRC, None,
     {"bench.py": 'def f(c):\n    return c.get("DIRECT_LLM_REASONING_EFFORT", "")\n'}, "default ''"),
    # Review round 1 P1: the legacy main provider check cannot be switched off from the registry.
    ("provider-removed-keeps-provider-env", CONFIG_SRC, MAIN_XAI, lambda r: _registry_main(r, provider=None), None,
     "reads provider_env but declares no provider"),
    ("provider-and-provider-env-removed", CONFIG_SRC, MAIN_XAI,
     lambda r: _registry_main(r, provider=None, provider_env=None), None, "provider_env"),
    ("provider-env-renamed", CONFIG_SRC, MAIN_SRC, lambda r: _registry_main(r, provider_env="LLM_PROVIDER"), None,
     "registry env is 'LLM_PROVIDER'"),
    ("provider-only-in-registry", CONFIG_SRC, MAIN_SRC,
     lambda r: _transcript(r)["legacy_two_stage"]["preprocess"].update(provider="openai",
                                                                       provider_env="PREPROCESS_LLM_PROVIDER"),
     None, "declares a provider that the code never reads"),
    ("max-input-type", CONFIG_SRC, MAIN_SRC,
     lambda r: _transcript(r)["direct"]["max_input"].update(value="200000"), None, "registry '200000'"),
    ("dangling-reference", CONFIG_SRC, MAIN_SRC, lambda r: _fallback(r, provider="openai", model="gpt-7-absent"),
     None, "not in the registry"),
    # Review round 2 P1: the mapping load_config returns is the one checked, and nobody rewrites it later.
    *[(name, CONFIG_SRC, MAIN_SRC.replace(LOAD_CONFIG_TAIL, tail), None, None, "load_config must return config itself")
      for name, tail in (
          ("return-merged-copy", '    return config.copy() | {"DIRECT_LLM_MODEL": "gpt-6.2-sol"}\n'),
          ("return-spread", '    return {**config.copy(), "DIRECT_LLM_MODEL": "gpt-6.2-sol"}\n'),
          ("return-copy", "    return config.copy()\n"),
          ("return-early", "    if config['LLM_PIPELINE_MODE'] == 'direct_luna':\n"
                           "        return config.copy() | {'DIRECT_LLM_MODEL': 'gpt-6.2-sol'}\n    return config\n"),
          ("yield-config", "    yield config\n"))],
    *[(name, CONFIG_SRC, MAIN_SRC if name != "main-other-function" else MAIN_SRC + body, None,
       None if name == "main-other-function" else {"pipeline.py": body}, f"writes {keys} outside load_config")
      for name, body, keys in (
          ("caller-sets-key", "def settings():\n    config = load_config()\n    config['DIRECT_LLM_MODEL'] = 'x'\n",
           "['DIRECT_LLM_MODEL']"),
          ("caller-merges-dict", "def settings():\n    return {**load_config(), 'MAIN_LLM_PROVIDER': 'xai'}\n",
           "['MAIN_LLM_PROVIDER']"),
          ("caller-dict-keywords", "def settings():\n    return dict(load_config(), PREPROCESS_LLM_MODEL='x')\n",
           "['PREPROCESS_LLM_MODEL']"),
          ("caller-update-keywords", "def settings(config):\n    config.update(MAIN_LLM_MODEL='x')\n",
           "['MAIN_LLM_MODEL']"),
          ("caller-pops-key", "def settings(config):\n    config.pop('MAIN_LLM_FALLBACK_PROVIDER')\n",
           "['MAIN_LLM_FALLBACK_PROVIDER']"),
          ("caller-deletes-key", "def settings(config):\n    del config['MAIN_LLM_MODEL']\n", "['MAIN_LLM_MODEL']"),
          ("caller-constant-key", "KEY = 'DIRECT_LLM_MODEL'\n\n\ndef settings(config):\n    config[KEY] = 'x'\n",
           "['DIRECT_LLM_MODEL']"),
          ("environ-write", "import os\nos.environ['DIRECT_LLM_MODEL'] = 'x'\n", "['DIRECT_LLM_MODEL']"),
          ("putenv", "import os\nos.putenv('MAIN_LLM_PROVIDER', 'xai')\n", "['MAIN_LLM_PROVIDER']"),
          ("main-other-function", "\n\ndef patch(config):\n    config['MAIN_LLM_MODEL'] = 'x'\n", "['MAIN_LLM_MODEL']"))],
    # Review round 2 P1: every read shape of a bound key or env name (keywords, aliases, `or` defaults, helpers).
    ("direct-call-getenv-keywords", CONFIG_SRC,
     MAIN_SRC.replace('model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna")',
                      'model=os.getenv(key="DIRECT_LLM_MODEL", default="gpt-6.2-sol")'), None, None,
     "default 'gpt-6.2-sol', registry 'gpt-6-luna'"),
    *[(name, CONFIG_SRC, MAIN_SRC, None, {"tool.py": src}, match) for name, src, match in (
        ("getenv-keywords", 'import os\nM = os.getenv(key="MAIN_LLM_MODEL", default="x")\n', "default 'x'"),
        ("environ-get-keywords", 'import os\nP = os.environ.get(key="MAIN_LLM_PROVIDER", default="xai")\n',
         "default 'xai'"),
        ("from-os-getenv", 'from os import getenv\nM = getenv("PREPROCESS_LLM_MODEL", "x")\n', "default 'x'"),
        ("aliased-os", 'import os as _os\nM = _os.getenv("MAIN_LLM_MODEL", "x")\n', "default 'x'"),
        ("from-os-environ", 'from os import environ\nM = environ.get("DIRECT_LLM_MODEL", "x")\n', "default 'x'"),
        ("environ-setdefault", 'import os\nos.environ.setdefault("DIRECT_LLM_MODEL", "x")\n', "default 'x'"),
        ("get-keyword-default", 'def f(c):\n    return c.get("MAIN_LLM_MODEL", default="x")\n', "default 'x'"),
        ("dict-get-unbound", 'def f(c):\n    return dict.get(c, "MAIN_LLM_MODEL", "x")\n', "default 'x'"),
        ("or-default", 'def f(c):\n    return c.get("DIRECT_LLM_MODEL") or "x"\n', "default 'x'"),
        ("env-or-default", 'import os\nM = os.getenv("DIRECT_LLM_MODEL") or "x"\n', "default 'x'"),
        ("or-default-not-literal", 'def f(c, d):\n    return c.get("DIRECT_LLM_MODEL") or d\n',
         "default is not a literal"),
        ("or-enables-fallback", 'def f(c):\n    return c.get("MAIN_LLM_FALLBACK_MODEL") or "gpt-6-luna"\n',
         "default 'gpt-6-luna', registry ''"),
        ("constant-key-default", 'KEY = "DIRECT_LLM_MODEL"\n\n\ndef f(c):\n    return c.get(KEY, "x")\n',
         "default 'x'"),
        ("loop-env-default", 'import os\n\n\ndef f():\n    for name in ("LLM_PIPELINE_MODE", "DIRECT_LLM_MODEL"):\n'
                             '        os.getenv(name, "x")\n', "default 'x'"),
        ("computed-env-name", 'import os\nM = os.getenv("DIRECT_" + "LLM_MODEL", "x")\n', "name is not a literal"),
        ("starred-read", 'import os\nARGS = ("DIRECT_LLM_MODEL", "x")\nM = os.getenv(*ARGS)\n', "unsupported read"),
        ("kwargs-read", 'def f(c, kw):\n    return c.get("MAIN_LLM_MODEL", **kw)\n', "unsupported read shape"),
        ("env-helper", 'import os\n\n\ndef _env(name, default=""):\n    return os.getenv(name, default)\n\n\n'
                       'M = _env("DIRECT_LLM_MODEL", "x")\n', "reads bound env ['DIRECT_LLM_MODEL'] through helper"),
        ("env-helper-escapes", 'import os\n\n\ndef _env(name):\n    return os.getenv(name)\n\n\nREAD = _env\n',
         "name is not a literal"),
        ("getattr-config-default", 'import config\nM = getattr(config, "MAIN_LLM_MODEL", "x")\n',
         "default 'x', registry 'gpt-6-luna'"))],
    # Review round 2 P1 (sweep of the JEV finding): the binding each provider/client call is handed.
    *[(name, CONFIG_SRC, MAIN_SRC.replace(old, new), None, None, match) for name, old, new, match in (
        ("direct-call-main-model", 'model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna")',
         "model=config.get('MAIN_LLM_MODEL', 'gpt-5-mini-2025-08-07')", f"code passes ['{LEGACY}.main']"),
        ("direct-call-literal", 'model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna")', 'model="gpt-6.2-sol"',
         "code passes ['-']"),
        ("direct-call-helper", 'model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna")', "model=pick_model(config)",
         "code passes ['-']"),
        ("direct-call-local-alias", 'model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna")', "model=chosen",
         "code passes ['-']"),
        ("direct-call-dropped", 'model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna"),\n', "", "code passes []"),
        ("direct-call-conditional", 'model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna")',
         'model=config.get("DIRECT_LLM_MODEL") if client else config.get("MAIN_LLM_MODEL")',
         f"code passes ['{TRANSCRIPT_USE}.direct.model|{LEGACY}.main']"),
        ("direct-call-positional", 'model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna")',
         'config.get("DIRECT_LLM_MODEL", "gpt-6-luna")', "unclassified model site main.py"),
        ("direct-call-kwargs", 'model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna")',
         '**{"model": config.get("DIRECT_LLM_MODEL", "gpt-6-luna")}', "unclassified model site main.py"),
        ("summarize-model-swap", "model=self.primary_model", "model=self.fallback_model",
         f"code passes ['{LEGACY}.fallback']"),
        ("client-provider-swap", "_create_llm_provider_client(primary_provider,", "_create_llm_provider_client(fallback_provider,",
         f"code passes ['{LEGACY}.fallback.provider', '{LEGACY}.fallback.provider']"),
        ("fallback-reads-preprocess", "fallback_model = config.get('MAIN_LLM_FALLBACK_MODEL') or None",
         "fallback_model = config.get('PREPROCESS_LLM_MODEL')", f"code passes ['{LEGACY}.preprocess']"),
        ("fallback-rebound", "    if fallback_provider and fallback_model:",
         "    if not fallback_model:\n        fallback_model = config.get('MAIN_LLM_MODEL')\n"
         "    if fallback_provider and fallback_model:", f"code passes ['{LEGACY}.fallback|{LEGACY}.main']"))],
    ("direct-call-local-alias-of-binding", CONFIG_SRC,
     MAIN_SRC.replace("    return call_responses(", "    chosen = config.get('PREPROCESS_LLM_MODEL')\n    return call_responses(")
     .replace('model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna")', "model=chosen"), None, None,
     f"code passes ['{LEGACY}.preprocess']"),
    # Review round 3 P1: `or` defaults after subscript / attribute / imported-name reads, also through aliases.
    *[(name, CONFIG_SRC, MAIN_SRC.replace(old, new), None, None, match) for name, old, new, match in (
        ("subscript-or-fallback-provider", "config.get('MAIN_LLM_FALLBACK_PROVIDER') or None",
         "config['MAIN_LLM_FALLBACK_PROVIDER'] or 'openai'", "default 'openai', registry ''"),
        ("subscript-or-fallback-model", "config.get('MAIN_LLM_FALLBACK_MODEL') or None",
         "config['MAIN_LLM_FALLBACK_MODEL'] or 'gpt-6.2-sol'", "default 'gpt-6.2-sol', registry ''"),
        ("subscript-strip-or-default", "config.get('MAIN_LLM_FALLBACK_MODEL') or None",
         "str(config['MAIN_LLM_FALLBACK_MODEL']).strip() or 'gpt-6.2-sol'", "default 'gpt-6.2-sol', registry ''"),
        ("alias-or-default", "    fallback_model = config.get('MAIN_LLM_FALLBACK_MODEL') or None",
         "    chosen = config['MAIN_LLM_FALLBACK_MODEL']\n    fallback_model = chosen or 'gpt-6.2-sol'",
         f"'?|{LEGACY}.fallback'"),
        ("field-or-default", "model=self.primary_model,", "model=self.primary_model or 'gpt-6.2-sol',",
         f"code passes ['?|{LEGACY}.main']"))],
    *[(name, CONFIG_SRC, MAIN_SRC, None, {"tool.py": src}, match) for name, src, match in (
        ("environ-subscript-or", 'import os\nM = os.environ["PREPROCESS_LLM_MODEL"] or "x"\n', "default 'x'"),
        ("config-attribute-or", 'import config\nM = config.MAIN_LLM_MODEL or "x"\n', "default 'x', registry 'gpt-6-luna'"),
        ("imported-name-or", 'from config import MAIN_LLM_MODEL\nM = MAIN_LLM_MODEL or "x"\n',
         "default 'x', registry 'gpt-6-luna'"))],
    # Review round 3 P1: load_config itself may write nothing but its config dict.
    *[(name, CONFIG_SRC, MAIN_SRC.replace("    config = {\n", f"    {line}\n    config = {{\n", 1), None, None,
       f"writes {keys} outside load_config's config") for name, line, keys in (
        ("load-config-sets-environ", "os.environ['PREPROCESS_LLM_MODEL'] = 'gpt-6.2-sol'", "['PREPROCESS_LLM_MODEL']"),
        ("load-config-putenv", "os.putenv('MAIN_LLM_PROVIDER', 'xai')", "['MAIN_LLM_PROVIDER']"),
        ("load-config-environ-update", "os.environ.update({'DIRECT_LLM_MODEL': 'x'})", "['DIRECT_LLM_MODEL']"),
        ("load-config-environ-keywords", "os.environ.update(MAIN_LLM_MODEL='x')", "['MAIN_LLM_MODEL']"),
        ("load-config-other-dict", "overrides = {'MAIN_LLM_MODEL': 'x'}", "['MAIN_LLM_MODEL']"),
        ("load-config-environ-pop", "os.environ.pop('MAIN_LLM_FALLBACK_MODEL', None)", "['MAIN_LLM_FALLBACK_MODEL']"))],
    # Review round 3 P1: every path of load_config returns config (no fall-through None).
    *[(name, CONFIG_SRC, MAIN_SRC.replace(LOAD_CONFIG_TAIL, tail), None, None, "load_config must return config itself")
      for name, tail in (("return-dropped", ""),
                         ("return-only-in-branch", "    if config['VIDEO_WORKERS']:\n        return config\n"),
                         ("return-then-log", "    if config['VIDEO_WORKERS']:\n        return config\n"
                                            "    logger.info('no workers')\n"))],
    *[(name, CONFIG_SRC, MAIN_SRC, None, {"tool.py": src}, "unclassified model site tool.py") for name, src in (
        ("new-call-reads-key", "def f(client, config):\n    return client.responses.create(model=config['DIRECT_LLM_MODEL'])\n"),
        ("new-call-reads-env", "import os\n\n\ndef f(client):\n    return client.create(model=os.environ['PREPROCESS_LLM_MODEL'])\n"),
        ("new-request-body", "def body(config):\n    return {'model': config.get('MAIN_LLM_MODEL')}\n"),
        ("new-call-field", "def f(llm, client):\n    return client.create(model=llm.fallback_model)\n"),
        ("new-call-positional", "def f(client, config):\n    return make(str(config.get('MAIN_LLM_MODEL')).strip())\n"),
        ("new-helper-returns-key", "def pick(config):\n    return config.get('MAIN_LLM_MODEL')\n"),
        ("new-helper-returns-pair", "def pick(config):\n    return 'x', config.get('PREPROCESS_LLM_MODEL')\n"),
        ("new-dict-other-key", "def body(config):\n    return {'engine': config['DIRECT_LLM_MODEL']}\n"))],
]


@pytest.mark.parametrize("config_src,main_src,mutate,extra,match", [case[1:] for case in CODE_DRIFT],
                         ids=[case[0] for case in CODE_DRIFT])
def test_code_default_check_rejects_drift(config_src, main_src, mutate, extra, match):
    assert mutate or extra or (config_src, main_src) != (CONFIG_SRC, MAIN_SRC), "the case changes nothing"
    registry, _ = synthetic()
    if mutate:
        mutate(registry)
    with pytest.raises(AssertionError, match=re.escape(match)):
        check_all_code_defaults(registry, config_src, main_src, extra)


JEV_DRIFT = [
    ("other-pin", JEV_SRC.replace('JEV_MODEL = "jev-1.13.0"', 'JEV_MODEL = "jev-1.16.0"'), None, "differs"),
    ("reassigned", JEV_SRC + 'JEV_MODEL = "jev-1.16.0"\n', None, "exactly one"),
    ("reassigned-in-function", JEV_SRC + 'def f():\n    global JEV_MODEL\n    JEV_MODEL = "jev-1.16.0"\n', None,
     "exactly one"),
    ("env-override", JEV_SRC, lambda r: r["uses"][CLASSIFY_USE]["model"].update(env="JEV_MODEL"), "env must be null"),
    ("env-missing", JEV_SRC, lambda r: r["uses"][CLASSIFY_USE]["model"].pop("env"), "env/model_env"),
    ("model-missing", JEV_SRC, lambda r: r["models"].pop("jev-1.13.0"), "not in the registry"),
    ("wrong-provider", JEV_SRC, lambda r: r["models"]["jev-1.13.0"].update(provider="openai"), "typesafe"),
    # Route models (Y2 jev.py) are model references too.
    ("decider-drift", JEV_SRC.replace("pplx-decider-v1.3:free", "pplx-decider-v1.4:free"), None,
     "DECIDER_MODEL"),
    ("over-limit-drift", JEV_SRC.replace('OVER_LIMIT_MODEL = "jev-1.16.0"', 'OVER_LIMIT_MODEL = "jev-1.17.0"'), None,
     "OVER_LIMIT_MODEL"),
    ("route-provider-label", JEV_SRC.replace('("openrouter", DECIDER_MODEL)', '("jev", DECIDER_MODEL)'), None,
     "routes perplexity/pplx-decider-v1.3:free as 'jev'"),
    ("route-unknown-label", JEV_SRC.replace('("openrouter", DECIDER_MODEL)', '("xai", DECIDER_MODEL)'), None,
     "route provider"),
    ("route-literal-model", JEV_SRC.replace('("jev", OVER_LIMIT_MODEL)', '("jev", "jev-1.17.0")'), None,
     "route model"),
    ("route-registry-provider", JEV_SRC,
     lambda r: r["models"]["perplexity/pplx-decider-v1.3:free"].update(provider="xai"), "as 'openrouter'"),
    # Review round 2 P1: the model each JEV/Decider provider is constructed with or requests.
    *[(name, JEV_SRC.replace(old, new), None, match) for name, old, new, match in (
        ("fallback-requests-pin", "JevProvider(model=OVER_LIMIT_MODEL", "JevProvider(model=JEV_MODEL",
         f"code passes ['{CLASSIFY_USE}.model']"),
        ("fallback-model-dropped", "JevProvider(model=OVER_LIMIT_MODEL, ", "JevProvider(", "code passes []"),
        ("fallback-literal", "JevProvider(model=OVER_LIMIT_MODEL", 'JevProvider(model="jev-1.16.0"', "code passes ['-']"),
        ("fallback-local-alias", "        jev = JevProvider(model=OVER_LIMIT_MODEL",
         "        chosen = JEV_MODEL\n        jev = JevProvider(model=chosen", f"code passes ['{CLASSIFY_USE}.model']"),
        ("decider-class-model", "    model = DECIDER_MODEL", "    model = OVER_LIMIT_MODEL",
         f"code passes ['{CLASSIFY_USE}.pending_route.over_free_limit']"),
        ("init-default", "opener=None, model: str = JEV_MODEL)", "opener=None, model: str = OVER_LIMIT_MODEL)",
         f"code passes ['{CLASSIFY_USE}.pending_route.over_free_limit']"),
        ("rubric-default", "def rubric_hash(model: str = JEV_MODEL)", "def rubric_hash(model: str = DECIDER_MODEL)",
         f"code passes ['{CLASSIFY_USE}.pending_route.primary']"),
        ("request-body-constant", '"model": self.model, "questions": QUESTIONS}\n        return send',
         '"model": JEV_MODEL, "questions": QUESTIONS}\n        return send', "unclassified model site"),
        ("instance-model-constant", "        self.model = model", "        self.model = JEV_MODEL",
         "unclassified model site"),
        # Review round 3 P1: the model each provider finally requests is the one it was constructed with.
        ("request-body-literal", '"model": self.model, "questions": QUESTIONS}\n        return send',
         '"model": "jev-1.13.0", "questions": QUESTIONS}\n        return send',
         f"forward site ('{JEV_PATH}', 'JevProvider.classify_detail', 'dict', 'model'): code passes ['-']"),
        ("decider-body-literal", '"model": self.model, "questions": QUESTIONS}\n        if send',
         '"model": "jev-1.16.0", "questions": QUESTIONS}\n        if send',
         "'DeciderFirstProvider.classify_detail', 'dict', 'model'): code passes ['-']"),
        ("request-body-dropped", '"model": self.model, "questions": QUESTIONS}\n        return send',
         '"questions": QUESTIONS}\n        return send', "'JevProvider.classify_detail', 'dict', 'model'): code passes []"),
        ("instance-model-literal", "        self.model = model", '        self.model = "jev-1.16.0"',
         "'JevProvider.__init__', 'attr', 'model'): code passes ['-']"),
        ("constructor-param-rebound", "        self.model = model", '        model = "jev-1.16.0"\n        self.model = model',
         "'JevProvider.__init__', 'attr', 'model'): code passes ['-']"),
        ("late-model-store", "        body = {\"state\": text, \"model\": self.model, \"questions\": QUESTIONS}\n        return send",
         "        self.model = \"jev-1.13.0\"\n        body = {\"state\": text, \"model\": self.model, \"questions\": QUESTIONS}\n"
         "        return send", "unlisted store"),
        ("setattr-model-store", "        return send(self._opener, body)",
         "        setattr(self, 'model', 'jev-1.13.0')\n        return send(self._opener, body)", "unlisted store"),
        ("augmented-model-store", "        return send(self._opener, body)",
         "        self.model += ''\n        return send(self._opener, body)", "unlisted store"),
        ("decider-instance-store", "        self._opener = opener\n\n    def classify_detail(self, text):\n        body",
         "        self._opener = opener\n        self.model = 'jev-1.16.0'\n\n    def classify_detail(self, text):\n        body",
         "unlisted store"),
        ("identity-literal", "classifier_identity(self.name, model)", "classifier_identity(self.name, 'jev-1.13.0')",
         "'JevProvider.__init__', 'classifier_identity', '#1'): code passes ['-']"),
        ("rubric-payload-literal", '"model": model}', '"model": "jev-1.13.0"}', "'rubric_hash', 'dict', 'model'): code passes ['-']"),
        ("decider-reports-literal", "details.update(classifier=self.name, model=self.model)",
         "details.update(classifier=self.name, model='pplx')", "code passes ['-', 'local:jev.model']"),
        ("decider-model-handed-on", "        return details\n        jev",
         "        log_model(self.model)\n        return details\n        jev", "unclassified forward site"))],
]


@pytest.mark.parametrize("jev_src,mutate,match", [case[1:] for case in JEV_DRIFT], ids=[case[0] for case in JEV_DRIFT])
def test_jev_pin_check_rejects_drift(jev_src, mutate, match):
    assert mutate or jev_src != JEV_SRC, "the case changes nothing"
    registry, _ = synthetic()
    if mutate:
        mutate(registry)
    with pytest.raises(AssertionError, match=re.escape(match)):
        check_jev_pin(registry, jev_src)


# Review round 3 P1: in-memory mutations of the real sources (the reviewer's reproductions and the sweep).
# The forward chain needs no registry; the others run every code check against the real registry.
REAL_FORWARD_DRIFT = [
    ("responses-request-literal", "llm_responses.py", "model=model, instructions=instructions",
     'model="gpt-6.2-sol", instructions=instructions',
     "'call_responses', 'client.responses.create', 'model'): code passes ['-']"),
    ("responses-price-literal", "llm_responses.py", "_price(\n            model, rec.input_tokens",
     '_price(\n            "gpt-6-luna", rec.input_tokens', "'call_responses', '_price', '#0'): code passes ['-']"),
    ("responses-model-rebound", "llm_responses.py", "    source_sha = hashlib",
     '    model = "gpt-6.2-sol"\n    source_sha = hashlib', "code passes ['-']"),
    ("responses-second-request", "llm_responses.py", "        rec.latency_s = round(time.monotonic() - started, 3)\n        rec.model_returned",
     "        client.responses.retrieve(model)\n        rec.latency_s = round(time.monotonic() - started, 3)\n"
     "        rec.model_returned", "unclassified forward site llm_responses.py"),
    ("chat-request-literal", "stt_function_v3.py",
     "        model = model,\n        messages = INPUT_MESSAGE\n    )\n\n    response_text = completion.choices[0].message.content"
     "\n\n    usage = getattr(",
     '        model = "gpt-6.2-sol",\n        messages = INPUT_MESSAGE\n    )\n\n    response_text = completion.choices[0]'
     ".message.content\n\n    usage = getattr(",
     "'_response_text_5mini_once', 'client.chat.completions.create', 'model'): code passes ['-']"),
    ("chat-price-literal", "stt_function_v3.py", "_estimate_llm_cost_usd(model, pt, ct)",
     '_estimate_llm_cost_usd("gpt-5-mini-2025-08-07", pt, ct)', "'_estimate_llm_cost_usd', '#0'): code passes ['-']"),
    ("fallback-request-uses-primary", "stt_function_v3.py",
     "_response_text_5mini_once(INPUT_QUERY, fallback_client, fallback_model)",
     "_response_text_5mini_once(INPUT_QUERY, fallback_client, model)", "code passes ['param:model', 'param:model']"),
    ("fallback-not-forwarded", "stt_function_v3.py", '"fallback_model": fallback_model,', '"fallback_model": None,',
     "'summarize_with_chunking', 'dict', 'fallback_model'): code passes ['-']"),
    ("summary-model-literal", "stt_function_v3.py", "return response_text_5mini(merge_query, client, model=model,",
     'return response_text_5mini(merge_query, client, model="gpt-6.2-sol",', "'response_text_5mini', 'model'): code passes"),
    ("preprocess-request-literal", "stt_function_v3.py",
     "model = model,\n        messages = INPUT_MESSAGE\n    )\n\n    minimized_text",
     'model = "gpt-6.2-sol",\n        messages = INPUT_MESSAGE\n    )\n\n    minimized_text',
     "'token_minimizer', 'client.chat.completions.create', 'model'): code passes ['-']"),
    ("preprocess-chunk-default", "stt_function_v3.py", "part = token_minimizer(INPUT_ROLE, INPUT_QUERY, chunk, client, model)",
     "part = token_minimizer(INPUT_ROLE, INPUT_QUERY, chunk, client)", "'token_minimizer', '#4'): code passes"),
    ("preprocess-backend-literal", "preprocess_backend.py", "            model=model,\n            token_limit",
     '            model="gpt-5-nano-2025-08-07",\n            token_limit', "code passes ['-']"),
    ("jev-request-literal", JEV_PATH,
     '"model": self.model, "questions": build_questions()}', '"model": "jev-1.13.0", "questions": build_questions()}',
     "'JevProvider.classify_detail', 'dict', 'model'): code passes ['-']"),
    ("decider-request-literal", JEV_PATH,
     '"model": self.model, "questions": build_questions(),', '"model": "jev-1.16.0", "questions": build_questions(),',
     "'DeciderFirstProvider.classify_detail', 'dict', 'model'): code passes ['-']"),
    ("jev-instance-literal", JEV_PATH, "        self.model = model\n", '        self.model = "jev-1.13.0"\n',
     "'JevProvider.__init__', 'attr', 'model'): code passes ['-']"),
]


def _mutated(rel, old, new):
    sources = code_sources()
    assert sources[rel].count(old) == 1, f"{rel} no longer contains the mutated text exactly once"
    sources[rel] = sources[rel].replace(old, new)
    return sources


def test_forward_sites_accept_real_code():
    check_forward_sites(code_sources())


@pytest.mark.parametrize("rel,old,new,match", [case[1:] for case in REAL_FORWARD_DRIFT],
                         ids=[case[0] for case in REAL_FORWARD_DRIFT])
def test_forward_sites_reject_real_drift(rel, old, new, match):
    with pytest.raises(AssertionError, match=re.escape(match)):
        check_forward_sites(_mutated(rel, old, new))


REAL_CODE_DRIFT = [
    ("fallback-provider-subscript-or", "config.get('MAIN_LLM_FALLBACK_PROVIDER') or None",
     "config['MAIN_LLM_FALLBACK_PROVIDER'] or 'openai'", "default 'openai', registry ''"),
    ("fallback-model-subscript-or", "config.get('MAIN_LLM_FALLBACK_MODEL') or None",
     "config['MAIN_LLM_FALLBACK_MODEL'] or 'gpt-6.2-sol'", "default 'gpt-6.2-sol', registry ''"),
    ("load-config-sets-environ", "    default_base = linux_run_root",
     '    os.environ["PREPROCESS_LLM_MODEL"] = "gpt-6.2-sol"\n    default_base = linux_run_root',
     "writes ['PREPROCESS_LLM_MODEL'] outside load_config's config"),
    ("load-config-no-return", "    return config\n\ndef _create_llm_provider_client", "\ndef _create_llm_provider_client",
     "load_config must return config itself"),
]


@pytest.mark.parametrize("old,new,match", [case[1:] for case in REAL_CODE_DRIFT], ids=[case[0] for case in REAL_CODE_DRIFT])
def test_code_checks_reject_real_drift(registry, old, new, match):
    sources = _mutated("main.py", old, new)
    with pytest.raises(AssertionError, match=re.escape(match)):
        check_code_defaults(registry, sources["config.py"], sources["main.py"])
        check_secondary_defaults(registry, sources)
        check_bound_writes(registry, sources)
        check_model_sites(registry, sources)
        check_forward_sites(sources)
