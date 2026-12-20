"""Read-only drift checks against the reviewed models registry."""

import ast
import copy
import json
import math
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import yaml


ROOT = Path(__file__).resolve().parents[1]
FIELDS = {
    "LLM_PIPELINE_MODE": ("pipeline_mode",),
    "DIRECT_LLM_MODEL": ("direct", "model"),
    "DIRECT_LLM_REASONING_EFFORT": ("direct", "reasoning_effort"),
    "DIRECT_MAX_INPUT_TOKENS": ("direct", "max_input"),
    "DIRECT_MAX_OUTPUT_TOKENS": ("direct", "max_output"),
    "MAIN_LLM_MODEL": ("legacy_two_stage", "main"),
    "PREPROCESS_LLM_MODEL": ("legacy_two_stage", "preprocess"),
}
PRICING = ROOT / "pricing/openai_pricing_2026-10-01.json"
# Models P03 bills; the registry's P03 bindings are added to this set at check time.
REQUIRED_P03_MODELS = frozenset({"gpt-6-luna", "gpt-5-mini-2025-08-07", "gpt-5-nano-2025-08-07"})


def registry_path():
    override = os.environ.get("MODELS_REGISTRY_PATH")
    if override is not None:
        return Path(override).expanduser()
    candidates = [Path.home() / "work/ai-workflow-registry/models.yaml",
                  Path.home() / "work/fix-wt/reg-models/models.yaml"]
    return next((path for path in candidates if path.is_file()), candidates[0])


def assignment(tree, name):
    return next(node.value for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == name
                        for target in node.targets))


def default_value(expression):
    # Evaluate only the selected default expression with an empty environment;
    # importing the application would read unrelated environment and dependencies.
    empty_os = SimpleNamespace(getenv=lambda _name, default=None: default)
    return eval(compile(ast.Expression(expression), "<default>", "eval"),
                {"__builtins__": {}, "os": empty_os, "int": int})


def required_models(registry):
    transcript = registry["uses"]["p03.transcript_note"]
    legacy = transcript["legacy_two_stage"]
    return REQUIRED_P03_MODELS | {transcript["direct"]["model"]["value"],
                                  legacy["main"]["model"], legacy["preprocess"]["model"]}


def billed_rates(llm_responses, model, input_tokens, has_cache_write):
    """Per-token rates the real billing code charges for one call."""
    cached, cache_write, output = 1_000, 2_000 if has_cache_write else 0, 3_000
    _, parts, _ = llm_responses._price(model, input_tokens, cached, cache_write, output)
    counts = {"input": input_tokens - cached - cache_write, "cached_input": cached, "output": output}
    if has_cache_write:
        counts["cache_write"] = cache_write
    return {key: None if parts.get(f"{key}_usd") is None else parts[f"{key}_usd"] * 1_000_000 / count
            for key, count in counts.items()}


def price_problems(manifest_path, registry):
    """Compare the pricing manifest and the billed rates with the registry; [] means no drift."""
    import llm_responses

    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    models = manifest.get("models")
    if not isinstance(models, dict) or not models:
        return ["manifest models missing or empty"]
    problems = []
    luna_x = registry["models"]["gpt-6-luna"].get("long_context", {})
    manifest_x = manifest.get("gpt_6_luna_long_context_multiplier") or {}
    for key, factor in (("input", "input_x"), ("cached_input", "input_x"), ("output", "output_x")):
        if manifest_x.get(key) is None or manifest_x.get(key) != luna_x.get(factor):
            problems.append(f"gpt-6-luna long-context multiplier {key}: {manifest_x.get(key)} != {luna_x.get(factor)}")
    boundary = int(manifest["long_context_boundary_tokens"])
    for model in sorted(required_models(registry)):
        price = registry["models"].get(model, {}).get("price")
        data = models.get(model)
        if not price or not isinstance(data, dict) or not data.get("short_context") or not data.get("long_context"):
            problems.append(f"{model}: missing from the manifest or the registry, or without short/long rates")
            continue
        if data["short_context"] != price:
            problems.append(f"{model}: short_context {data['short_context']} != registry {price}")
        factors = registry["models"][model].get("long_context", {})
        expected_long = {key: rate * factors.get("output_x" if key == "output" else "input_x", 1.0)
                         if key != "cache_write" else rate for key, rate in price.items()}
        with mock.patch.object(llm_responses, "PRICING_PATH", Path(manifest_path)):
            for label, tokens, expected in (("short", boundary, price),
                                            ("long", boundary + 1_000_000, expected_long)):
                billed = billed_rates(llm_responses, model, tokens, "cache_write" in price)
                for key, rate in expected.items():
                    if billed.get(key) is None or not math.isclose(billed[key], rate, rel_tol=1e-9):
                        problems.append(f"{model}: billed {label} {key} {billed.get(key)} != {rate}")
    return problems


class ModelsRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = registry_path()
        if not path.is_file():
            raise FileNotFoundError(f"Models registry not found: {path}")
        with path.open(encoding="utf-8") as handle:
            cls.registry = yaml.safe_load(handle)
        cls.transcript = cls.registry["uses"]["p03.transcript_note"]

    def entry(self, field):
        entry = self.transcript
        for key in FIELDS[field]:
            entry = entry[key]
        return entry

    def test_config_defaults(self):
        tree = ast.parse((ROOT / "config.py").read_text(encoding="utf-8"))
        for field in list(FIELDS)[:5]:
            # config.py calls the direct model MAIN_LLM_MODEL.
            name = "MAIN_LLM_MODEL" if field == "DIRECT_LLM_MODEL" else field
            with self.subTest(field=field):
                entry = self.entry(field)
                self.assertEqual(default_value(assignment(tree, name)),
                                 entry.get("code_default", entry.get("value", entry.get("model"))))

    def test_load_config_defaults(self):
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        function = next(node for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == "load_config")
        config = assignment(function, "config")
        expressions = {ast.literal_eval(key): value
                       for key, value in zip(config.keys, config.values)}
        for field in FIELDS:
            with self.subTest(field=field):
                entry = self.entry(field)
                self.assertEqual(default_value(expressions[field]),
                                 entry.get("code_default", entry.get("value", entry.get("model"))))

    def test_intentional_operational_values(self):
        # Record operational choices independently of the code defaults.
        self.assertEqual(self.entry("LLM_PIPELINE_MODE")["value"], "direct_luna")
        self.assertEqual(self.entry("DIRECT_LLM_REASONING_EFFORT")["value"], "low")

    def test_prices_match_registry(self):
        self.assertEqual(price_problems(PRICING, self.registry), [])

    def test_price_check_catches_mutants(self):
        def drop_nano(m): del m["models"]["gpt-5-nano-2025-08-07"]
        def empty_models(m): m["models"] = {}
        def luna_long_input(m): m["models"]["gpt-6-luna"]["long_context"]["input"] = 0.2
        def mini_long_output(m): m["models"]["gpt-5-mini-2025-08-07"]["long_context"]["output"] = 9.0
        def luna_multiplier(m): m["gpt_6_luna_long_context_multiplier"]["output"] = 2.0
        original = json.loads(PRICING.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            for mutate in (drop_nano, empty_models, luna_long_input, mini_long_output, luna_multiplier):
                with self.subTest(mutant=mutate.__name__):
                    manifest = copy.deepcopy(original)
                    mutate(manifest)
                    path = Path(tmp) / f"{mutate.__name__}.json"
                    path.write_text(json.dumps(manifest), encoding="utf-8")
                    self.assertNotEqual(price_problems(path, self.registry), [])

    def test_jev_model(self):
        tree = ast.parse((ROOT / "scripts/jev_classify/jev.py").read_text(encoding="utf-8"))
        self.assertEqual(ast.literal_eval(assignment(tree, "JEV_MODEL")),
                         self.registry["uses"]["p03.classify"]["model"]["value"])
