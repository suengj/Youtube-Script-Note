"""Read-only drift checks against the reviewed models registry."""

import ast
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
FIELDS = {
    "LLM_PIPELINE_MODE": ("pipeline_mode",),
    "DIRECT_LLM_MODEL": ("direct", "model"),
    "DIRECT_LLM_REASONING_EFFORT": ("direct", "reasoning_effort"),
    "DIRECT_MAX_INPUT_TOKENS": ("direct", "max_input_tokens"),
    "DIRECT_MAX_OUTPUT_TOKENS": ("direct", "max_output_tokens"),
    "MAIN_LLM_MODEL": ("legacy_two_stage", "main"),
    "PREPROCESS_LLM_MODEL": ("legacy_two_stage", "preprocess"),
}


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

    def test_short_context_prices(self):
        pricing = json.loads((ROOT / "pricing/openai_pricing_2026-10-01.json").read_text(encoding="utf-8"))
        for model, data in pricing["models"].items():
            with self.subTest(model=model):
                self.assertEqual(data["short_context"], self.registry["models"][model]["price"])

    def test_jev_model(self):
        tree = ast.parse((ROOT / "scripts/jev_classify/jev.py").read_text(encoding="utf-8"))
        self.assertEqual(ast.literal_eval(assignment(tree, "JEV_MODEL")),
                         self.registry["uses"]["p03.classify"]["model"]["value"])
