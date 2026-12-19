"""SUE-2751 Y3: P03 resolves its model settings environment > models.yaml > code default at runtime.

Tests exercise the real entry points (config.py at import, ``main.load_config``,
``main.main``, the benchmark CLIs and the retry CLI) with a copy of the ai-workflow-registry ``models.yaml``
(``MODELS_REGISTRY_PATH`` or ``~/work/ai-workflow-registry/models.yaml``) edited per case.

- R305: the registry must bind each setting to its approved variable; P03 reads no other variable,
  so a registry cannot point a model field at a credential.
- R306: registry values are validated before any override is applied; an override cannot hide an
  invalid registry value. Overrides are validated the same way (permitted values only).
- R307: the legacy main model (and preprocess) resolve through the registry; the variable still wins.
- Invalid input stops P03 before any client, request or write, and no message or log carries a
  value: errors name registry paths and variable names only.
- Without a registry, resolution is unchanged: the variable if set, else the code default.
"""
import importlib
import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import config as p03_config
import llm_responses
import main
import models_registry
from models_registry import BINDINGS, RegistryError, p03_settings

USE = "p03.transcript_note"
SECRET = "sk-y3SENTINELsecretVALUE0123456789"
BAD = "y3-SENTINEL-value"
LLM_KEYS = ("MAIN_LLM_PROVIDER", "MAIN_LLM_MODEL", "DIRECT_LLM_MODEL", "LLM_PIPELINE_MODE",
            "DIRECT_LLM_REASONING_EFFORT", "DIRECT_MAX_INPUT_TOKENS", "DIRECT_MAX_OUTPUT_TOKENS",
            "MAIN_LLM_FALLBACK_PROVIDER", "MAIN_LLM_FALLBACK_MODEL", "MAIN_LLM_OUTPUT_SUFFIX",
            "PREPROCESS_LLM_MODEL")


def _source_registry():
    override = os.environ.get("MODELS_REGISTRY_PATH")
    path = Path(override).expanduser() if override else Path.home() / "work" / "ai-workflow-registry" / "models.yaml"
    if not path.is_file():
        pytest.fail(f"models registry not found at {path}; set MODELS_REGISTRY_PATH")
    return path.read_text(encoding="utf-8")


SOURCE = None


@pytest.fixture
def p03(monkeypatch, tmp_path):
    """Clean environment, OPENAI_API_KEY = SECRET, and helpers to write a registry copy and run."""
    global SOURCE
    SOURCE = SOURCE or _source_registry()
    for name in tuple(BINDINGS) + ("MODELS_REGISTRY_PATH", "OPENROUTER_API_KEY", "XAI_API_KEY", "CHANNEL_CRAWL"):
        monkeypatch.delenv(name, raising=False)
    for name in ("BASE_PATH", "WORK_PATH", "OUTPUT_MD_PATH", "HF_HOME"):
        (tmp_path / name.lower()).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.setenv("DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    monkeypatch.setenv("YOUTUBE_API_KEY", "yt-test")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # no registry at the default path

    class P03:
        def registry(self, edit=None, text=None):
            """Write a registry copy (``edit`` mutates the parsed data, ``text`` replaces it) and use it."""
            data = yaml.safe_load(SOURCE)
            if edit:
                edit(data)
            path = tmp_path / "models.yaml"
            path.write_text(text if text is not None else yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
            monkeypatch.setenv("MODELS_REGISTRY_PATH", str(path))
            return path

        def env(self, **values):
            for name, value in values.items():
                monkeypatch.setenv(name, value)

        def unset(self, name):
            monkeypatch.delenv(name, raising=False)

        def load(self):
            importlib.reload(p03_config)
            return main.load_config()

    yield P03()
    monkeypatch.undo()
    importlib.reload(p03_config)


def node(data, *path):
    entry = data["uses"][USE]
    for part in path:
        entry = entry[part]
    return entry


def assert_refused(p03, caplog, *where):
    """Startup refuses at config import, at load_config and in main.main: no client, request or write."""
    with pytest.raises(RegistryError) as at_import:
        importlib.reload(p03_config)
    with pytest.raises(RegistryError) as at_load:
        main.load_config()
    clients = []
    caplog.set_level(logging.DEBUG)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(main, "OpenAI", lambda *a, **k: clients.append(k))
        with pytest.raises(SystemExit) as exited:
            main.main(["--max-videos", "1"])
    assert exited.value.code == 1 and clients == [], "a client was created"
    assert not Path(os.environ["DATA_ROOT"]).exists(), "DATA_ROOT was created"
    for text in (str(at_import.value), str(at_load.value), caplog.text):
        assert SECRET not in text and BAD not in text, "a value reached an error or log"
    for part in where:
        assert part in str(at_load.value), (part, str(at_load.value))
    return str(at_load.value)


# --- R305: approved variables only --------------------------------------------------------

@pytest.mark.parametrize("name", list(BINDINGS))
def test_registry_binding_to_another_variable_is_refused(p03, caplog, name):
    path, _, env_field, _ = BINDINGS[name]
    p03.registry(lambda data: node(data, *path).__setitem__(env_field, "OPENAI_API_KEY"))
    assert_refused(p03, caplog, ".".join(path) + "." + env_field, name)


class SpyEnviron(dict):
    def __init__(self, values):
        super().__init__(values)
        self.read = set()

    def __contains__(self, key):
        self.read.add(key)
        return super().__contains__(key)

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self.read.add(key)
        return super().get(key, default)


@pytest.mark.parametrize("bind_secret", [False, True])
def test_only_registry_path_and_bound_variables_are_read(p03, bind_secret):
    path = p03.registry((lambda data: node(data, "direct", "model").__setitem__("env", "OPENAI_API_KEY"))
                        if bind_secret else None)
    environ = SpyEnviron({**os.environ, "MODELS_REGISTRY_PATH": str(path), "DIRECT_LLM_MODEL": "gpt-6-luna"})
    if bind_secret:
        with pytest.raises(RegistryError):
            p03_settings(environ)
        assert environ.read == {"MODELS_REGISTRY_PATH"}, "the environment was read before the registry passed"
    else:
        p03_settings(environ)
        assert environ.read <= set(BINDINGS) | {"MODELS_REGISTRY_PATH"}


# --- R306: registry values are validated before overrides ---------------------------------

def _set(*path_and_value):
    *path, field, value = path_and_value
    return lambda data: node(data, *path).__setitem__(field, value)


REGISTRY_CASES = {
    # case: (edit, override that would otherwise hide it)
    "effort typo (review repro)": (_set("direct", "reasoning_effort", "value", BAD), {"DIRECT_LLM_REASONING_EFFORT": "low"}),
    "effort code_default typo": (_set("direct", "reasoning_effort", "code_default", BAD), {}),
    "mode typo": (_set("pipeline_mode", "value", BAD), {"LLM_PIPELINE_MODE": "direct_luna"}),
    "code_default outside allowed": (_set("pipeline_mode", "allowed", ["direct_luna"]), {"LLM_PIPELINE_MODE": "direct_luna"}),
    "allowed unknown mode": (_set("pipeline_mode", "allowed", ["direct_luna", "legacy_two_stage", BAD]), {}),
    "max_input zero": (_set("direct", "max_input", "value", 0), {"DIRECT_MAX_INPUT_TOKENS": "1000"}),
    "max_output string": (_set("direct", "max_output", "value", "32000"), {"DIRECT_MAX_OUTPUT_TOKENS": "32000"}),
    "max_output bool": (_set("direct", "max_output", "value", True), {}),
    "direct model unregistered": (_set("direct", "model", "value", BAD), {"DIRECT_LLM_MODEL": "gpt-6-luna"}),
    "direct model anthropic": (_set("direct", "model", "value", "claude-haiku-5-5"), {"DIRECT_LLM_MODEL": "gpt-6-luna"}),
    "direct model other owner": (lambda data: data["models"]["gpt-6-luna"].__setitem__("owner", "projects"), {}),
    "main model legacy status": (lambda data: data["models"]["gpt-5-mini-2025-08-07"].__setitem__("status", "legacy"),
                                 {"MAIN_LLM_MODEL": "gpt-6-luna"}),
    "main provider unsupported": (_set("legacy_two_stage", "main", "provider", "xai"), {"MAIN_LLM_PROVIDER": "openai"}),
    "main provider not its model's": (_set("legacy_two_stage", "main", "provider", "openrouter"), {}),
    "preprocess anthropic": (_set("legacy_two_stage", "preprocess", "model", "claude-haiku-5-5"),
                             {"PREPROCESS_LLM_MODEL": "gpt-5-nano-2025-08-07"}),
    "fallback enabled in registry": (_set("legacy_two_stage", "fallback", "value", "gpt-6-luna"), {}),
    "suffix not derived": (_set("direct", "output_suffix", "value", "luna-high"), {"MAIN_LLM_OUTPUT_SUFFIX": "luna-low"}),
    "misspelt key": (_set("direct", "reasoning_efort", {"value": "high"}), {}),
    "extra field": (_set("direct", "model", "fallback", "gpt-6.2-sol"), {}),
    "missing binding": (lambda data: node(data, "direct").pop("max_input"), {"DIRECT_MAX_INPUT_TOKENS": "1000"}),
    "suspended model": (lambda data: (data["suspended"].append("gpt-6-luna")), {}),
    "model provider unregistered": (lambda data: data["models"]["gpt-6-luna"].__setitem__("provider", BAD), {}),
}


@pytest.mark.parametrize("case", list(REGISTRY_CASES))
def test_invalid_registry_value_is_refused_even_when_overridden(p03, caplog, case):
    edit, overrides = REGISTRY_CASES[case]
    p03.registry(edit)
    p03.env(**overrides)
    assert_refused(p03, caplog, f"uses.{USE}")


# --- permitted overrides ------------------------------------------------------------------

def _direct_only(data):
    node(data, "pipeline_mode").update(allowed=["direct_luna"], code_default="direct_luna")


def _owned_override(data):
    node(data, "direct", "model")["value"] = "gpt-5-mini-2025-08-07"
    data["models"]["gpt-6-luna"]["owner"] = "projects"


OVERRIDE_CASES = {
    # case: (variable the error names, environment)
    "mode typo": ("LLM_PIPELINE_MODE", {"LLM_PIPELINE_MODE": BAD}),
    "mode outside registry allowed": ("LLM_PIPELINE_MODE", {"LLM_PIPELINE_MODE": "legacy_two_stage"}),
    "direct unregistered": ("DIRECT_LLM_MODEL", {"DIRECT_LLM_MODEL": BAD}),
    "direct anthropic": ("DIRECT_LLM_MODEL", {"DIRECT_LLM_MODEL": "claude-haiku-5-5"}),
    "direct legacy status": ("DIRECT_LLM_MODEL", {"DIRECT_LLM_MODEL": "gpt-6.2-sol"}),
    "direct other owner": ("DIRECT_LLM_MODEL", {"DIRECT_LLM_MODEL": "gpt-6-luna"}),
    "effort typo": ("DIRECT_LLM_REASONING_EFFORT", {"DIRECT_LLM_REASONING_EFFORT": BAD}),
    "max_input not a number": ("DIRECT_MAX_INPUT_TOKENS", {"DIRECT_MAX_INPUT_TOKENS": BAD}),
    "max_output zero": ("DIRECT_MAX_OUTPUT_TOKENS", {"DIRECT_MAX_OUTPUT_TOKENS": "0"}),
    "invalid output suffix": ("MAIN_LLM_OUTPUT_SUFFIX", {"MAIN_LLM_OUTPUT_SUFFIX": f"{BAD}_suffix"}),
    "main unregistered": ("MAIN_LLM_MODEL", {"MAIN_LLM_MODEL": BAD}),
    "main provider typo": ("MAIN_LLM_PROVIDER", {"MAIN_LLM_PROVIDER": BAD}),
    "main provider not the model's": ("MAIN_LLM_PROVIDER", {"MAIN_LLM_PROVIDER": "openrouter",
                                                            "OPENROUTER_API_KEY": "or-test"}),
    "preprocess openrouter": ("PREPROCESS_LLM_MODEL", {"PREPROCESS_LLM_MODEL": "perplexity/pplx-decider-v1.3:free"}),
    "fallback unregistered": ("MAIN_LLM_FALLBACK_MODEL", {"MAIN_LLM_FALLBACK_PROVIDER": "openai",
                                                          "MAIN_LLM_FALLBACK_MODEL": BAD}),
    "fallback wrong provider": ("MAIN_LLM_FALLBACK_MODEL", {
        "MAIN_LLM_FALLBACK_PROVIDER": "openai", "MAIN_LLM_FALLBACK_MODEL": "deepseek/deepseek-v4.1-flash-1214:batch"}),
    "fallback provider typo": ("MAIN_LLM_FALLBACK_PROVIDER", {"MAIN_LLM_FALLBACK_PROVIDER": BAD}),
    "fallback without provider": ("MAIN_LLM_FALLBACK_MODEL", {"MAIN_LLM_FALLBACK_MODEL": "gpt-6-luna"}),
}


@pytest.mark.parametrize("case", list(OVERRIDE_CASES))
def test_invalid_override_is_refused_before_any_client_or_write(p03, caplog, case):
    name, env = OVERRIDE_CASES[case]
    edits = {"mode outside registry allowed": _direct_only,
             "direct legacy status": lambda data: data["models"]["gpt-6.2-sol"].__setitem__("status", "legacy"),
             "direct other owner": _owned_override}
    p03.registry(edits.get(case))
    p03.env(**env)
    assert_refused(p03, caplog, name)


def test_valid_overrides_win_over_the_registry(p03):
    p03.registry()
    p03.env(LLM_PIPELINE_MODE=" Legacy_Two_Stage ", DIRECT_LLM_MODEL=" gpt-5-nano-2025-08-07 ",
            DIRECT_LLM_REASONING_EFFORT="HIGH", DIRECT_MAX_INPUT_TOKENS=" 1000 ", DIRECT_MAX_OUTPUT_TOKENS="2000",
            MAIN_LLM_MODEL="gpt-5-nano-2025-08-07",
            PREPROCESS_LLM_MODEL="gpt-5-mini-2025-08-07", MAIN_LLM_FALLBACK_PROVIDER="OpenAI",
            MAIN_LLM_FALLBACK_MODEL="gpt-5-nano-2025-08-07", MAIN_LLM_OUTPUT_SUFFIX="sol")
    config = p03.load()
    assert {key: config[key] for key in LLM_KEYS} == {
        "MAIN_LLM_PROVIDER": "openai", "MAIN_LLM_MODEL": "gpt-5-nano-2025-08-07",
        "DIRECT_LLM_MODEL": "gpt-5-nano-2025-08-07",
        "LLM_PIPELINE_MODE": "legacy_two_stage", "DIRECT_LLM_REASONING_EFFORT": "high",
        "DIRECT_MAX_INPUT_TOKENS": 1000, "DIRECT_MAX_OUTPUT_TOKENS": 2000, "MAIN_LLM_FALLBACK_PROVIDER": "openai",
        "MAIN_LLM_FALLBACK_MODEL": "gpt-5-nano-2025-08-07", "MAIN_LLM_OUTPUT_SUFFIX": "sol",
        "PREPROCESS_LLM_MODEL": "gpt-5-mini-2025-08-07"}


@pytest.mark.parametrize("path, field, variable, unpriced, priced, estimator", [
    (("direct", "model"), "value", "DIRECT_LLM_MODEL", "gpt-6.2-sol", "gpt-6-luna", "Responses"),
    (("direct", "model"), "code_default", "DIRECT_LLM_MODEL", "gpt-6.2-sol", "gpt-6-luna", "Responses"),
    (("legacy_two_stage", "main"), "model", "MAIN_LLM_MODEL", "gpt-6-luna", "gpt-5-mini-2025-08-07", "legacy chat"),
    (("legacy_two_stage", "preprocess"), "model", "PREPROCESS_LLM_MODEL", "gpt-6-luna",
     "gpt-5-nano-2025-08-07", "legacy chat"),
])
def test_unpriceable_registry_model_is_refused_even_when_overridden(
        p03, caplog, path, field, variable, unpriced, priced, estimator):
    p03.registry(_set(*path, field, unpriced))
    p03.env(**{variable: priced})
    message = assert_refused(p03, caplog, ".".join((*path, field)), estimator)
    assert unpriced not in message


@pytest.mark.parametrize("variable, model, estimator", [
    ("DIRECT_LLM_MODEL", "gpt-6.2-sol", "Responses"),
    ("MAIN_LLM_MODEL", "gpt-6-luna", "legacy chat"),
    ("PREPROCESS_LLM_MODEL", "gpt-6-luna", "legacy chat"),
    ("MAIN_LLM_FALLBACK_MODEL", "gpt-6-luna", "legacy chat"),
])
def test_unpriceable_model_override_is_refused(p03, caplog, variable, model, estimator):
    p03.registry()
    p03.env(MAIN_LLM_FALLBACK_PROVIDER="openai", **{variable: model})
    message = assert_refused(p03, caplog, variable, estimator)
    assert model not in message


def test_responses_override_follows_the_estimator_table(p03, monkeypatch, tmp_path, caplog):
    p03.registry()
    p03.env(DIRECT_LLM_MODEL="gpt-6.2-sol")
    pricing = json.loads(llm_responses.PRICING_PATH.read_text(encoding="utf-8"))
    rates = {"input": 2.0, "cached_input": 0.2, "output": 10.0}
    pricing["models"]["gpt-6.2-sol"] = {"short_context": rates}
    path = tmp_path / "pricing.json"
    with monkeypatch.context() as mp:
        mp.setattr(llm_responses, "PRICING_PATH", path)
        path.write_text(json.dumps(pricing), encoding="utf-8")
        assert_refused(p03, caplog, "DIRECT_LLM_MODEL", "Responses")
        pricing["models"]["gpt-6.2-sol"]["long_context"] = rates
        path.write_text(json.dumps(pricing), encoding="utf-8")
        assert p03.load()["DIRECT_LLM_MODEL"] == "gpt-6.2-sol"


def test_chat_override_follows_the_estimator_table(p03, monkeypatch):
    import stt_function_v3

    p03.registry()
    p03.env(MAIN_LLM_MODEL="gpt-6-luna")
    monkeypatch.setitem(llm_responses.LEGACY_CHAT_PRICE_PER_1M, "gpt-6-luna", (0.1, 0.5))
    model = p03.load()["MAIN_LLM_MODEL"]
    assert model == "gpt-6-luna"
    assert stt_function_v3._estimate_llm_cost_usd(model, 1_000_000, 1_000_000) == pytest.approx(0.6)


def test_load_config_uses_latest_validated_model_settings_without_reload(p03):
    p03.registry()
    p03.load()
    p03.env(DIRECT_LLM_MODEL="gpt-5-nano-2025-08-07", DIRECT_LLM_REASONING_EFFORT="high")
    config = main.load_config()
    assert config["DIRECT_LLM_MODEL"] == "gpt-5-nano-2025-08-07"
    assert config["MAIN_LLM_OUTPUT_SUFFIX"] == "luna-high"


# --- R307: registry values reach load_config, legacy main model included ------------------

def _distinct(data):
    node(data, "pipeline_mode")["value"] = "legacy_two_stage"
    node(data, "direct", "model")["value"] = "gpt-5-nano-2025-08-07"
    node(data, "direct", "reasoning_effort")["value"] = "high"
    node(data, "direct", "output_suffix")["value"] = "luna-high"
    node(data, "direct", "max_input")["value"] = 150000
    node(data, "direct", "max_output")["value"] = 16000
    node(data, "legacy_two_stage", "main")["model"] = "gpt-5-nano-2025-08-07"
    node(data, "legacy_two_stage", "preprocess")["model"] = "gpt-5-mini-2025-08-07"


def test_registry_values_reach_load_config_including_the_legacy_main_model(p03):
    p03.registry(_distinct)
    config = p03.load()
    assert p03_config.get_config_dict()["DIRECT_LLM_MODEL"] == "gpt-5-nano-2025-08-07"
    assert {key: config[key] for key in LLM_KEYS} == {
        "MAIN_LLM_PROVIDER": "openai", "MAIN_LLM_MODEL": "gpt-5-nano-2025-08-07",
        "DIRECT_LLM_MODEL": "gpt-5-nano-2025-08-07",
        "LLM_PIPELINE_MODE": "legacy_two_stage", "DIRECT_LLM_REASONING_EFFORT": "high",
        "DIRECT_MAX_INPUT_TOKENS": 150000, "DIRECT_MAX_OUTPUT_TOKENS": 16000, "MAIN_LLM_FALLBACK_PROVIDER": "",
        "MAIN_LLM_FALLBACK_MODEL": "", "MAIN_LLM_OUTPUT_SUFFIX": "5-mini",
        "PREPROCESS_LLM_MODEL": "gpt-5-mini-2025-08-07"}
    p03.env(MAIN_LLM_MODEL="gpt-5-mini-2025-08-07", LLM_PIPELINE_MODE="direct_luna")
    config = p03.load()
    assert config["MAIN_LLM_MODEL"] == "gpt-5-mini-2025-08-07", "the variable wins over the registry"
    assert config["MAIN_LLM_OUTPUT_SUFFIX"] == "luna-high", "direct suffix derives from the registry effort"


def test_the_default_registry_path_is_used_when_present(p03, tmp_path):
    path = p03.registry(_distinct)
    p03.unset("MODELS_REGISTRY_PATH")
    default = tmp_path / "home" / "work" / "ai-workflow-registry" / "models.yaml"
    default.parent.mkdir(parents=True)
    default.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    assert p03.load()["MAIN_LLM_MODEL"] == "gpt-5-nano-2025-08-07"


@pytest.mark.parametrize("value", ["{missing}", "", "  "])
def test_an_explicit_registry_path_that_does_not_exist_is_refused(p03, caplog, tmp_path, value):
    p03.env(MODELS_REGISTRY_PATH=value.format(missing=tmp_path / "missing.yaml"))
    assert_refused(p03, caplog, "MODELS_REGISTRY_PATH")


# --- no registry: legacy resolution unchanged ---------------------------------------------

def legacy_values():
    """main.load_config's LLM keys exactly as on main before the registry (os.getenv only)."""
    return {
        "MAIN_LLM_PROVIDER": os.getenv("MAIN_LLM_PROVIDER", "openai").strip().lower(),
        "MAIN_LLM_MODEL": os.getenv("MAIN_LLM_MODEL", "gpt-5-mini-2025-08-07").strip(),
        "DIRECT_LLM_MODEL": os.getenv("DIRECT_LLM_MODEL", "gpt-6-luna").strip(),
        "LLM_PIPELINE_MODE": os.getenv("LLM_PIPELINE_MODE", "legacy_two_stage").strip().lower(),
        "DIRECT_LLM_REASONING_EFFORT": os.getenv("DIRECT_LLM_REASONING_EFFORT", "medium").strip().lower(),
        "DIRECT_MAX_INPUT_TOKENS": int(os.getenv("DIRECT_MAX_INPUT_TOKENS", "200000")),
        "DIRECT_MAX_OUTPUT_TOKENS": int(os.getenv("DIRECT_MAX_OUTPUT_TOKENS", "32000")),
        "MAIN_LLM_FALLBACK_PROVIDER": os.getenv("MAIN_LLM_FALLBACK_PROVIDER", "").strip().lower(),
        "MAIN_LLM_FALLBACK_MODEL": os.getenv("MAIN_LLM_FALLBACK_MODEL", "").strip(),
        "PREPROCESS_LLM_MODEL": os.getenv("PREPROCESS_LLM_MODEL", "gpt-5-nano-2025-08-07").strip(),
    }


LEGACY_ENVS = {
    "nothing set": {},
    "unregistered models and odd spelling": {
        "LLM_PIPELINE_MODE": " Direct_Luna ", "DIRECT_LLM_MODEL": " my-direct ", "DIRECT_LLM_REASONING_EFFORT": "HIGH",
        "DIRECT_MAX_INPUT_TOKENS": " 7 ", "DIRECT_MAX_OUTPUT_TOKENS": "8", "MAIN_LLM_PROVIDER": " OpenRouter ",
        "OPENROUTER_API_KEY": "or-test", "MAIN_LLM_MODEL": "deepseek/deepseek-v4-flash", "PREPROCESS_LLM_MODEL": "my-pre",
        "MAIN_LLM_FALLBACK_PROVIDER": "OpenRouter", "MAIN_LLM_FALLBACK_MODEL": "x-ai/grok", "MAIN_LLM_OUTPUT_SUFFIX": "dS4f"},
    "empty fallback": {"MAIN_LLM_FALLBACK_PROVIDER": "", "MAIN_LLM_FALLBACK_MODEL": ""},
}


@pytest.mark.parametrize("case", list(LEGACY_ENVS))
def test_without_a_registry_resolution_is_unchanged(p03, caplog, case):
    p03.env(**LEGACY_ENVS[case])
    caplog.set_level(logging.WARNING, logger=models_registry.__name__)
    config = p03.load()
    assert "Model registry not found" in caplog.text
    assert {key: config[key] for key in legacy_values()} == legacy_values()
    assert p03_settings() == {name: os.environ[name] for name in BINDINGS if name in os.environ}


# --- registry safety (D-A1 rules 2-3, duplicate keys, YAML types) -------------------------

def _text(old, new):
    return lambda source: source.replace(old, new, 1)


SAFETY_CASES = {
    "credential not an env reference": _text("api_key_env: {env: OPENAI_API_KEY}", f"api_key_env: {SECRET}"),
    "credential literal in env form": _text("{env: OPENAI_API_KEY}", f"{{env: {SECRET}}}"),
    "secret prefix in a note": _text("schema_version: 1", f"schema_version: 1\nnote: 'see {SECRET}'"),
    "secret prefix in a key": _text("schema_version: 1", f"schema_version: 1\nextra: {{{SECRET}: 1}}"),
    "credential query parameter": _text("schema_version: 1", f"schema_version: 1\nlink: https://x.test/a?ok=1&access_token={BAD}"),
    "header value": _text("schema_version: 1", f"schema_version: 1\nheaders: {{Authorization: '{BAD}'}}"),
    "duplicate key": _text("schema_version: 1", "schema_version: 1\nschema_version: 1"),
    "binary value": _text("schema_version: 1", "schema_version: 1\nblob: !!binary aGVsbG8="),
    "recursive alias": _text("schema_version: 1", "schema_version: 1\nloop: &a [*a]"),
    "unparseable with a value": _text("schema_version: 1", f"schema_version: 1\nbroken: [{BAD}"),
}


@pytest.mark.parametrize("case", list(SAFETY_CASES))
def test_unsafe_or_malformed_registry_is_refused_without_echoing_values(p03, caplog, case):
    p03.registry(text=SAFETY_CASES[case](SOURCE))
    message = assert_refused(p03, caplog, "model registry")
    assert SECRET not in message


def test_env_referenced_headers_are_accepted(p03):
    text = _text("schema_version: 1", "schema_version: 1\nheaders: {X-Api-Key: {env: SOME_KEY}, Authorization: $AUTH}")
    p03.registry(text=text(SOURCE))
    assert p03.load()["DIRECT_LLM_MODEL"]


# --- benchmark CLI ------------------------------------------------------------------------

def test_benchmark_refuses_an_invalid_registry_before_writing(p03, tmp_path):
    from benchmarks.llm import benchmark

    p03.registry(_set("direct", "reasoning_effort", "value", BAD))
    out = tmp_path / "bench-out"
    with pytest.raises(RegistryError):
        benchmark.main(["--stage", "preprocess", "--no-judge", "--output-dir", str(out)])
    assert not out.exists()


@pytest.mark.parametrize("env, field", [
    ({"MAIN_LLM_OUTPUT_SUFFIX": "luna_medium"}, "MAIN_LLM_OUTPUT_SUFFIX"),
    ({"DIRECT_LLM_MODEL": "gpt-6.2-sol"}, "DIRECT_LLM_MODEL"),
    ({"OPENAI_API_KEY": ""}, "OPENAI_API_KEY"),
])
def test_v5_benchmark_refuses_invalid_live_config_before_artifacts_or_client(
        p03, tmp_path, monkeypatch, env, field):
    import openai
    from benchmarks.llm import v5_single_pass

    p03.registry()
    p03.env(**env)
    source = tmp_path / "source.txt"
    source.write_text("Synthetic transcript for the offline regression test.", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"sources": [
        {"category": category, "video_id": category, "source_path": str(source)} for category in ("a", "b", "c")
    ]}), encoding="utf-8")
    out = tmp_path / "bench-out"
    clients = []

    def fake_client():
        clients.append(True)
        return v5_single_pass.FakeClient()

    monkeypatch.setattr(openai, "OpenAI", fake_client)
    monkeypatch.setattr(v5_single_pass.stt.tiktoken, "get_encoding", lambda _: SimpleNamespace(encode=str.split))
    monkeypatch.setattr(sys, "argv", ["v5_single_pass", "--manifest", str(manifest), "--out", str(out), "--arms", "B"])
    with pytest.raises(ValueError, match=field):
        v5_single_pass.main()
    assert not out.exists()
    assert not Path(os.environ["DATA_ROOT"]).exists()
    assert not clients


def test_retry_command_refuses_invalid_override_before_client(p03, tmp_path, monkeypatch):
    from scripts import retry_small_summary_auto_subs as retry

    p03.registry()
    p03.env(MAIN_LLM_OUTPUT_SUFFIX="luna_medium")
    base = tmp_path / "base"
    summary = base / "output_new" / "summary" / "abcdefghijk_summary.txt"
    summary.parent.mkdir(parents=True)
    summary.write_text("small", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["retry", "--base-path", str(base)])
    monkeypatch.setattr(main, "initialize_clients", lambda _: pytest.fail("client created before validation"))
    with pytest.raises(ValueError, match="MAIN_LLM_OUTPUT_SUFFIX"):
        retry.main()
    assert summary.read_text(encoding="utf-8") == "small"
    assert not Path(os.environ["DATA_ROOT"]).exists()
