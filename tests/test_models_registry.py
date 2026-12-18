"""Read-only drift checks between P03 code, its OpenAI pricing manifest and the models registry.

SUE-2751 Y1. The registry is ai-workflow-registry ``models.yaml``, read from
``MODELS_REGISTRY_PATH`` or ``~/work/ai-workflow-registry/models.yaml``. A missing
registry fails these checks instead of skipping them.

* Every model a P03 registry entry binds (and every OpenAI model a P03 entry names)
  must exist in the registry and in the pricing manifest; deleting one fails.
* Short- and long-context rates actually billed by ``llm_responses._price`` must equal
  the registry base prices times the registry long-context multipliers.
* Code defaults in ``config.py``, ``main.load_config`` and ``jev.py`` must equal the
  registry bindings, read through the environment variable the registry names.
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

# Registry path under uses.p03.transcript_note -> (config.py module name, main.load_config key).
DEFAULT_BINDINGS = {
    ("pipeline_mode",): ("LLM_PIPELINE_MODE", "LLM_PIPELINE_MODE"),
    ("direct", "model"): ("MAIN_LLM_MODEL", "DIRECT_LLM_MODEL"),
    ("direct", "reasoning_effort"): ("DIRECT_LLM_REASONING_EFFORT", "DIRECT_LLM_REASONING_EFFORT"),
    ("direct", "max_input"): ("DIRECT_MAX_INPUT_TOKENS", "DIRECT_MAX_INPUT_TOKENS"),
    ("direct", "max_output"): ("DIRECT_MAX_OUTPUT_TOKENS", "DIRECT_MAX_OUTPUT_TOKENS"),
    ("legacy_two_stage", "main"): (None, "MAIN_LLM_MODEL"),
    ("legacy_two_stage", "preprocess"): (None, "PREPROCESS_LLM_MODEL"),
}
# Transcript bindings whose values are model ids billed through the OpenAI manifest.
MODEL_BINDINGS = (("direct", "model"), ("legacy_two_stage", "main"), ("legacy_two_stage", "preprocess"))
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


def str_leaves(node):
    if type(node) is str:
        yield node
    elif type(node) is dict:
        for value in node.values():
            yield from str_leaves(value)
    elif type(node) is list:
        for value in node:
            yield from str_leaves(value)


def required_openai_models(registry):
    """Model ids P03 needs priced: its transcript bindings plus any OpenAI model a P03 use names."""
    transcript = use_entry(registry, TRANSCRIPT_USE)
    required = set()
    for path in MODEL_BINDINGS:
        entry = binding(transcript, path)
        ids = [entry[key] for key in ("value", "model", "code_default") if key in entry]
        assert ids, f"{TRANSCRIPT_USE}.{'.'.join(path)} names no model"
        for model_id in ids:
            model = registry_model(registry, model_id)
            assert same(model["provider"], "openai"), f"{model_id} is billed by the OpenAI manifest"
            if "provider" in entry:
                assert same(entry["provider"], model["provider"]), f"{'.'.join(path)} provider differs"
            required.add(model_id)
    models = registry["models"]
    for key, entry in registry["uses"].items():
        if type(key) is str and key.startswith("p03."):
            for leaf in str_leaves(entry):
                if leaf in models and same(mapping(models[leaf], leaf).get("provider"), "openai"):
                    required.add(leaf)
    return required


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


def resolve_default(node, env):
    """Value of a default expression built only from os.getenv(env, <str>), .strip(), .lower() and int()."""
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
            inner = resolve_default(func.value, env)
            assert type(inner) is str
            return getattr(inner, func.attr)()
        if isinstance(func, ast.Name) and func.id == "int" and len(node.args) == 1:
            inner = resolve_default(node.args[0], env)
            assert type(inner) is str
            return int(inner)
    raise AssertionError(f"unsupported default expression: {ast.unparse(node)}")


def module_value(tree, name):
    found = [node.value for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
             and any(isinstance(t, ast.Name) and t.id == name
                     for t in (node.targets if isinstance(node, ast.Assign) else [node.target]))]
    assert len(found) == 1 and found[0] is not None, f"expected one top-level assignment of {name}"
    return found[0]


def load_config_defaults(main_src):
    tree = ast.parse(main_src)
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "load_config"]
    assert len(functions) == 1, "expected one load_config()"
    config = module_value(functions[0], "config")
    assert isinstance(config, ast.Dict), "load_config config must be a dict literal"
    keys = [key.value if isinstance(key, ast.Constant) and type(key.value) is str else None
            for key in config.keys]
    assert None not in keys and len(set(keys)) == len(keys), "load_config keys must be unique strings"
    return dict(zip(keys, config.values))


def expected_default(entry, where):
    env = entry.get("env")
    assert type(env) is str and ENV_NAME.fullmatch(env), f"{where}.env = {env!r}"
    if "code_default" in entry:
        return env, entry["code_default"]
    present = [key for key in ("value", "model") if key in entry]
    assert len(present) == 1, f"{where} needs exactly one of value/model or a code_default"
    return env, entry[present[0]]


def check_code_defaults(registry, config_src, main_src):
    transcript = use_entry(registry, TRANSCRIPT_USE)
    config_tree = ast.parse(config_src)
    loaded = load_config_defaults(main_src)
    for path, (config_name, main_key) in DEFAULT_BINDINGS.items():
        where = f"{TRANSCRIPT_USE}.{'.'.join(path)}"
        entry = binding(transcript, path)
        env, expected = expected_default(entry, where)
        sources = [("main.load_config", loaded.get(main_key))]
        if config_name:
            sources.append(("config.py", module_value(config_tree, config_name)))
        for label, expression in sources:
            assert expression is not None, f"{label} has no {main_key}"
            actual = resolve_default(expression, env)
            assert same(actual, expected), f"{label} default for {where}: {actual!r}, registry {expected!r}"
        if "provider" in entry:
            provider_env = entry.get("provider_env")
            assert type(provider_env) is str and ENV_NAME.fullmatch(provider_env), f"{where}.provider_env"
            assert provider_env in loaded, f"main.load_config has no {provider_env}"
            actual = resolve_default(loaded[provider_env], provider_env)
            assert same(actual, entry["provider"]), f"main.load_config provider for {where}: {actual!r}"


def check_jev_pin(registry, jev_src):
    pin = binding(use_entry(registry, CLASSIFY_USE), ("model",))
    assert "env" in pin and pin["env"] is None, "jev.py has no model override; registry env must be null"
    model = registry_model(registry, pin.get("value"))
    assert same(model["provider"], "typesafe"), f"{pin['value']} is not a JEV (typesafe) model"
    expression = module_value(ast.parse(jev_src), "JEV_MODEL")
    assert isinstance(expression, ast.Constant) and same(expression.value, pin["value"]), (
        f"jev.py JEV_MODEL {ast.unparse(expression)} differs from registry {pin['value']!r}")


# --- checks against the real registry, manifest and code ---------------------------------

@pytest.fixture(scope="module")
def registry():
    override = os.environ.get("MODELS_REGISTRY_PATH")
    path = Path(override).expanduser() if override is not None else DEFAULT_REGISTRY
    if not path.is_file():
        pytest.fail(f"models registry not found at {path!s}; set MODELS_REGISTRY_PATH "
                    "to ai-workflow-registry/models.yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert type(data) is dict and same(data.get("schema_version"), 1), "unsupported registry schema"
    return data


@pytest.fixture(scope="module")
def manifest():
    return json.loads(Path(llm_responses.PRICING_PATH).read_text(encoding="utf-8"))


def test_required_p03_models_are_priced_at_registry_rates(registry, manifest):
    check_pricing(registry, manifest, llm_responses._price, required_openai_models(registry))


def test_code_defaults_match_registry(registry):
    check_code_defaults(registry, (ROOT / "config.py").read_text(encoding="utf-8"),
                        (ROOT / "main.py").read_text(encoding="utf-8"))


def test_jev_pin_matches_registry(registry):
    check_jev_pin(registry, (ROOT / "scripts" / "jev_classify" / "jev.py").read_text(encoding="utf-8"))


# --- the checks reject drift (synthetic inputs; no registry checkout needed) --------------

def synthetic():
    registry = {
        "schema_version": 1,
        "models": {
            "gpt-6-luna": {"provider": "openai",
                           "price": {"input": 0.10, "cached_input": 0.01, "cache_write": 0.125, "output": 0.50},
                           "long_context": {"input_x": 2.0, "output_x": 1.5}},
            "gpt-5-mini-2025-08-07": {"provider": "openai",
                                      "price": {"input": 0.25, "cached_input": 0.025, "output": 2.0}},
            "gpt-5-nano-2025-08-07": {"provider": "openai",
                                      "price": {"input": 0.05, "cached_input": 0.005, "output": 0.40}},
            "jev-1.13.0": {"provider": "typesafe", "price": {"input": 0.042, "output": 0.0}},
        },
        "uses": {
            TRANSCRIPT_USE: {
                "pipeline_mode": {"value": "direct_luna", "env": "LLM_PIPELINE_MODE",
                                  "code_default": "legacy_two_stage"},
                "direct": {
                    "model": {"value": "gpt-6-luna", "env": "DIRECT_LLM_MODEL"},
                    "reasoning_effort": {"value": "low", "env": "DIRECT_LLM_REASONING_EFFORT",
                                         "code_default": "medium"},
                    "max_input": {"value": 200000, "env": "DIRECT_MAX_INPUT_TOKENS"},
                    "max_output": {"value": 32000, "env": "DIRECT_MAX_OUTPUT_TOKENS"},
                },
                "legacy_two_stage": {
                    "main": {"provider": "openai", "model": "gpt-5-mini-2025-08-07", "env": "MAIN_LLM_MODEL",
                             "provider_env": "MAIN_LLM_PROVIDER"},
                    "preprocess": {"model": "gpt-5-nano-2025-08-07", "env": "PREPROCESS_LLM_MODEL"},
                },
            },
            CLASSIFY_USE: {"model": {"value": "jev-1.13.0", "env": None}},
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


def _drop_manifest_model(r, m):
    del m["models"]["gpt-5-nano-2025-08-07"]


def _empty_manifest(r, m):
    m["models"] = {}


def _drop_registry_model(r, m):
    del r["models"]["gpt-5-nano-2025-08-07"]


def _scalar_binding(r, m):
    r["uses"][TRANSCRIPT_USE]["direct"]["model"] = "gpt-6-luna"


def _bound_model_not_openai(r, m):
    r["models"]["gpt-5-mini-2025-08-07"]["provider"] = "xai"


def _declared_provider_differs(r, m):
    r["uses"][TRANSCRIPT_USE]["legacy_two_stage"]["main"]["provider"] = "xai"


def _unpriced_p03_openai_model(r, m):
    r["models"]["gpt-6.2-sol"] = {"provider": "openai", "price": {"input": 2.0, "cached_input": 0.2, "output": 10.0}}
    r["uses"][TRANSCRIPT_USE]["legacy_two_stage"]["fallback"] = {"value": "gpt-6.2-sol"}


def _long_input_drift(r, m):
    m["models"]["gpt-6-luna"]["long_context"]["input"] = 0.20


def _long_cached_drift(r, m):
    m["models"]["gpt-6-luna"]["long_context"]["cached_input"] = 0.02


def _long_output_drift_unscaled_model(r, m):
    m["models"]["gpt-5-mini-2025-08-07"]["long_context"]["output"] = 3.0


def _luna_multiplier_drift(r, m):
    r["models"]["gpt-6-luna"]["long_context"]["output_x"] = 2.0


def _unknown_multiplier(r, m):
    r["models"]["gpt-6-luna"]["long_context"]["cache_write_x"] = 2.0


def _multiplier_on_unscaled_model(r, m):
    r["models"]["gpt-5-mini-2025-08-07"]["long_context"] = {"input_x": 2.0}


def _multiplier_wrong_type(r, m):
    r["models"]["gpt-6-luna"]["long_context"]["input_x"] = "2.0"


def _short_rate_int(r, m):
    m["models"]["gpt-5-mini-2025-08-07"]["short_context"]["output"] = 2


def _short_rate_string(r, m):
    m["models"]["gpt-6-luna"]["short_context"]["input"] = "0.10"


def _short_rate_bool(r, m):
    m["models"]["gpt-6-luna"]["short_context"]["output"] = True


def _registry_rate_drift(r, m):
    r["models"]["gpt-5-nano-2025-08-07"]["price"]["input"] = 0.06


def _manifest_extra_component(r, m):
    m["models"]["gpt-5-nano-2025-08-07"]["short_context"]["cache_write"] = 0.1


def _boundary_string(r, m):
    m["long_context_boundary_tokens"] = "272000"


def _boundary_bool(r, m):
    m["long_context_boundary_tokens"] = True


def _manifest_prices_unknown_model(r, m):
    m["models"]["gpt-unknown"] = copy.deepcopy(m["models"]["gpt-5-nano-2025-08-07"])


def _manifest_prices_non_openai(r, m):
    m["models"]["jev-1.13.0"] = {"short_context": {"input": 0.042, "cached_input": 0.0, "output": 0.0},
                                 "long_context": {"input": 0.042, "cached_input": 0.0, "output": 0.0}}


@pytest.mark.parametrize("mutate", [
    _drop_manifest_model, _empty_manifest, _drop_registry_model, _scalar_binding, _bound_model_not_openai,
    _declared_provider_differs, _unpriced_p03_openai_model, _long_input_drift, _long_cached_drift,
    _long_output_drift_unscaled_model, _luna_multiplier_drift, _unknown_multiplier,
    _multiplier_on_unscaled_model, _multiplier_wrong_type, _short_rate_int, _short_rate_string,
    _short_rate_bool, _registry_rate_drift, _manifest_extra_component, _boundary_string, _boundary_bool,
    _manifest_prices_unknown_model, _manifest_prices_non_openai,
], ids=lambda f: f.__name__.lstrip("_"))
def test_pricing_check_rejects_drift(tmp_path, monkeypatch, mutate):
    registry, manifest = synthetic()
    mutate(registry, manifest)
    with pytest.raises(AssertionError):
        run_pricing(tmp_path, monkeypatch, registry, manifest)


CONFIG_SRC = '''
import os
LLM_PIPELINE_MODE = os.getenv("LLM_PIPELINE_MODE", "legacy_two_stage").strip().lower()
MAIN_LLM_MODEL = os.getenv("DIRECT_LLM_MODEL", "gpt-6-luna").strip()
DIRECT_LLM_REASONING_EFFORT = os.getenv("DIRECT_LLM_REASONING_EFFORT", "medium").strip().lower()
DIRECT_MAX_INPUT_TOKENS = int(os.getenv("DIRECT_MAX_INPUT_TOKENS", "200000"))
DIRECT_MAX_OUTPUT_TOKENS = int(os.getenv("DIRECT_MAX_OUTPUT_TOKENS", "32000"))
'''

MAIN_SRC = '''
import os
def load_config() -> dict:
    config = {
        'MAIN_LLM_PROVIDER': os.getenv('MAIN_LLM_PROVIDER', 'openai').strip().lower(),
        'MAIN_LLM_MODEL': os.getenv('MAIN_LLM_MODEL', 'gpt-5-mini-2025-08-07').strip(),
        'DIRECT_LLM_MODEL': os.getenv('DIRECT_LLM_MODEL', 'gpt-6-luna').strip(),
        'LLM_PIPELINE_MODE': os.getenv('LLM_PIPELINE_MODE', 'legacy_two_stage').strip().lower(),
        'DIRECT_LLM_REASONING_EFFORT': os.getenv('DIRECT_LLM_REASONING_EFFORT', 'medium').strip().lower(),
        'DIRECT_MAX_INPUT_TOKENS': int(os.getenv('DIRECT_MAX_INPUT_TOKENS', '200000')),
        'DIRECT_MAX_OUTPUT_TOKENS': int(os.getenv('DIRECT_MAX_OUTPUT_TOKENS', '32000')),
        'PREPROCESS_LLM_MODEL': os.getenv('PREPROCESS_LLM_MODEL', 'gpt-5-nano-2025-08-07').strip(),
    }
    return config
'''

JEV_SRC = 'JEV_MODEL = "jev-1.13.0"\n'


def test_code_default_checks_accept_consistent_inputs():
    registry, _ = synthetic()
    check_code_defaults(registry, CONFIG_SRC, MAIN_SRC)
    check_jev_pin(registry, JEV_SRC)


@pytest.mark.parametrize("config_src,main_src", [
    (CONFIG_SRC.replace('"medium"', '"high"'), MAIN_SRC),
    (CONFIG_SRC, MAIN_SRC.replace("'gpt-5-nano-2025-08-07'", "'gpt-5-nano'")),
    (CONFIG_SRC, MAIN_SRC.replace("'MAIN_LLM_PROVIDER', 'openai'", "'MAIN_LLM_PROVIDER', 'xai'")),
    (CONFIG_SRC.replace('getenv("DIRECT_LLM_MODEL"', 'getenv("MAIN_LLM_MODEL"'), MAIN_SRC),
    (CONFIG_SRC.replace('"200000"))', '"200000")) // 2'), MAIN_SRC),
    (CONFIG_SRC.replace(".strip().lower()", ".strip().upper()", 1), MAIN_SRC),
    (CONFIG_SRC.replace('os.getenv("DIRECT_LLM_MODEL"', 'os.environ.get("DIRECT_LLM_MODEL"'), MAIN_SRC),
    (CONFIG_SRC + 'MAIN_LLM_MODEL = "gpt-6-luna"\n', MAIN_SRC),
    (CONFIG_SRC, MAIN_SRC.replace("        'PREPROCESS_LLM_MODEL'", "        'MAIN_LLM_MODEL': 'x',\n"
                                  "        'PREPROCESS_LLM_MODEL'")),
    (CONFIG_SRC, MAIN_SRC.replace("'PREPROCESS_LLM_MODEL': os", "'OTHER': os")),
], ids=["effort-default", "preprocess-model", "main-provider", "env-name", "unsupported-op",
        "unsupported-method", "environ-get", "duplicate-assignment", "duplicate-key", "missing-key"])
def test_code_default_check_rejects_drift(config_src, main_src):
    registry, _ = synthetic()
    with pytest.raises(AssertionError):
        check_code_defaults(registry, config_src, main_src)


def test_code_default_check_rejects_registry_type_drift():
    registry, _ = synthetic()
    registry["uses"][TRANSCRIPT_USE]["direct"]["max_input"]["value"] = "200000"
    with pytest.raises(AssertionError):
        check_code_defaults(registry, CONFIG_SRC, MAIN_SRC)


@pytest.mark.parametrize("jev_src,mutate", [
    ('JEV_MODEL = "jev-1.16.0"\n', None),
    ('JEV_MODEL = "jev-1.13.0"\nJEV_MODEL = "jev-1.16.0"\n', None),
    (JEV_SRC, lambda r: r["uses"][CLASSIFY_USE]["model"].update(env="JEV_MODEL")),
    (JEV_SRC, lambda r: r["uses"][CLASSIFY_USE]["model"].pop("env")),
    (JEV_SRC, lambda r: r["models"].pop("jev-1.13.0")),
    (JEV_SRC, lambda r: r["models"]["jev-1.13.0"].update(provider="openai")),
], ids=["other-pin", "reassigned", "env-override", "env-missing", "model-missing", "wrong-provider"])
def test_jev_pin_check_rejects_drift(jev_src, mutate):
    registry, _ = synthetic()
    if mutate:
        mutate(registry)
    with pytest.raises(AssertionError):
        check_jev_pin(registry, jev_src)
