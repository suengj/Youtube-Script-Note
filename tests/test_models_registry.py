"""SUE-2751 Y1b: P03 sends and records exactly the registry models, priced at registry rates.

The registry is ai-workflow-registry ``models.yaml``, read from ``MODELS_REGISTRY_PATH`` or
``~/work/ai-workflow-registry/models.yaml``. A missing registry fails these tests.

Behaviour tests (decision D-Y1b): each P03 request path runs the real code with the registry
loaded and every provider transport stubbed: direct Responses, legacy main and fallback,
legacy preprocess, JEV, and the Decider-first route with its over-limit JEV fallback. Each
asserts the model in the request actually sent, and in the cost and identity records the code
writes, equals the registry value. Transcript runs start at the CLI (``main.main``), so the
config travels the real hand-off: load_config -> main -> process_videos -> initialize_clients
-> process_single_video. Model bindings run four ways: no registry and no bound variable set
(code defaults, the legacy resolution), the registry loaded at runtime with no bound variable set
(registry defaults), every bound variable exported at its registry value, and each model variable
overridden with another registered model.

``load_config`` must leave ``os.environ`` unchanged for every bound variable, set or unset.

Static checks kept: the registry declares every P03 binding with a registered model of the
expected provider, P03 modules name only registered model ids, every OpenAI model any P03
binding names (value, model or code_default, and route models) is in the pricing manifest,
the manifest prices only registered OpenAI models, and ``llm_responses._price`` bills short-
and long-context rates equal to the registry prices times its multipliers.
"""
import ast
import importlib
import io
import json
import logging
import math
import os
import re
import socket
import types
from pathlib import Path

import pandas as pd
import pytest
import yaml

import config as p03_config
import drive_api_sink
import job_workspace
import llm_responses
import main
import models_registry
import processed_video_registry
from scripts.jev_classify import classify as jev_classify
from scripts.jev_classify import jev
from scripts.jev_classify.taxonomy import TOPIC_IDS

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = Path.home() / "work" / "ai-workflow-registry" / "models.yaml"
TRANSCRIPT, CLASSIFY = "p03.transcript_note", "p03.classify"
VIDEO_ID = "p8rphwT9g-A"
CAPTION = "caption text about markets and rates"

# Every environment variable a P03 registry binding names (checked against the registry below).
BOUND_ENV = (
    "LLM_PIPELINE_MODE", "DIRECT_LLM_MODEL", "DIRECT_LLM_REASONING_EFFORT", "DIRECT_MAX_INPUT_TOKENS",
    "DIRECT_MAX_OUTPUT_TOKENS", "MAIN_LLM_OUTPUT_SUFFIX", "MAIN_LLM_MODEL", "MAIN_LLM_PROVIDER",
    "PREPROCESS_LLM_MODEL", "MAIN_LLM_FALLBACK_PROVIDER", "MAIN_LLM_FALLBACK_MODEL",
    "P03_CLASSIFY_ROUTE", "P03_DECIDER_DAILY_LIMIT",
)
# Values for the classify route variables, which the registry names but does not value.
ROUTE_ENV_VALUES = {"P03_CLASSIFY_ROUTE": "jev-1.13", "P03_DECIDER_DAILY_LIMIT": "300"}
# Modules on a P03 request path whose string literals must name only registered models.
P03_MODULES = ("main.py", "config.py", "llm_responses.py", "preprocess_backend.py",
               "scripts/jev_classify/jev.py", "scripts/jev_classify/classify.py")
# stt_function_v3 functions on the legacy chain (the rest of the module is retired code).
STT_CHAIN = ("token_minimizer", "token_minimizer_chunked", "summarize_with_chunking",
             "response_text_5mini", "_response_text_5mini_once")
MODEL_LITERAL = re.compile(r"(gpt-|o[1-9]-|grok-|claude-|jev-\d|deepseek/|perplexity/|google/|openai/)")
ROUTE_NAMES = {"decider-first", "jev-1.13"}  # P03_CLASSIFY_ROUTE values, not model ids


# --- registry ----------------------------------------------------------------------------

class StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys instead of keeping the last value."""


def _strict_mapping(loader, node):
    keys = [loader.construct_object(key, deep=True) for key, _ in node.value]
    duplicates = sorted({str(key) for key in keys if keys.count(key) > 1})
    if duplicates:
        raise yaml.constructor.ConstructorError(None, None, f"duplicate keys {duplicates}", node.start_mark)
    return loader.construct_mapping(node, deep=True)


StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _strict_mapping)


@pytest.fixture(scope="module")
def registry():
    override = os.environ.get("MODELS_REGISTRY_PATH")
    path = Path(override).expanduser() if override else DEFAULT_REGISTRY
    if not path.is_file():
        pytest.fail(f"models registry not found at {path}; set MODELS_REGISTRY_PATH to "
                    "ai-workflow-registry/models.yaml")
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=StrictLoader)
    assert type(data) is dict and data.get("schema_version") == 1, "unsupported registry"
    return data


def _model_of(node, where):
    assert type(node) is dict, f"{where} must be a mapping"
    model = node.get("model", node.get("value"))
    assert type(model) is str and model, f"{where} names no model"
    return model


@pytest.fixture(scope="module")
def reg(registry):
    """The registry values P03 must send: one per request path."""
    uses = registry["uses"]
    transcript, classify = uses[TRANSCRIPT], uses[CLASSIFY]
    legacy, route = transcript["legacy_two_stage"], classify["pending_route"]
    return types.SimpleNamespace(
        mode=transcript["pipeline_mode"],
        direct=_model_of(transcript["direct"]["model"], "direct.model"),
        main=_model_of(legacy["main"], "legacy_two_stage.main"),
        main_provider=legacy["main"]["provider"],
        preprocess=_model_of(legacy["preprocess"], "legacy_two_stage.preprocess"),
        fallback=_model_of(legacy["fallback"], "legacy_two_stage.fallback"),
        jev=_model_of(classify["model"], "classify.model"),
        decider=route["primary"],
        over_limit=route["over_free_limit"],
        models=registry["models"],
    )


def bound_env(registry):
    """Every env variable named under the P03 uses: {name: registry value or None}."""
    found = {}

    def walk(node):
        if type(node) is dict:
            value = node.get("model", node.get("value"))
            for key in ("env", "model_env", "daily_limit_env"):
                if type(node.get(key)) is str:
                    found[node[key]] = value if type(value) in (str, int) else None
            if type(node.get("provider_env")) is str:
                found[node["provider_env"]] = node.get("provider")
            for child in node.values():
                walk(child)

    for use in (TRANSCRIPT, CLASSIFY):
        walk(registry["uses"][use])
    return found


def registry_env(registry):
    """Environment a deployment exports from the registry: every bound transcript value."""
    env = {}
    for name, value in bound_env(registry).items():
        if name in ROUTE_ENV_VALUES or value in (None, "none"):
            continue
        env[name] = str(value)
    return env


def test_registry_declares_every_p03_binding(registry, reg):
    providers = {reg.direct: "openai", reg.main: reg.main_provider, reg.preprocess: "openai",
                 reg.jev: "typesafe", reg.over_limit: "typesafe", reg.decider: "openrouter"}
    for model, provider in providers.items():
        assert model in reg.models, f"P03 model {model!r} is not in the registry"
        assert reg.models[model]["provider"] == provider, f"{model} provider is {reg.models[model]['provider']!r}"
    assert reg.main_provider == "openai", "legacy main runs on the OpenAI client"
    assert reg.fallback == "none", "registry enables the legacy fallback; add its request test"
    assert all(model in reg.models for model in registry["uses"][CLASSIFY]["pending_route"]["legacy_cached"])
    assert reg.mode["value"] in reg.mode["allowed"]


def test_bound_env_list_matches_registry(registry):
    assert set(bound_env(registry)) == set(BOUND_ENV)


def _string_literals(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def test_p03_modules_name_only_registry_models(reg):
    found = []
    for rel in P03_MODULES:
        tree = ast.parse((ROOT / rel).read_text())
        for statement in tree.body:
            # The legacy price table also serves older env-only configurations.
            if rel == "llm_responses.py" and isinstance(statement, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == "LEGACY_CHAT_PRICE_PER_1M"
                    for target in statement.targets):
                continue
            found.extend((rel, line, text) for line, text in _string_literals(statement))
    stt_tree = ast.parse((ROOT / "stt_function_v3.py").read_text())
    for func in stt_tree.body:
        if isinstance(func, ast.FunctionDef) and func.name in STT_CHAIN:
            found += [("stt_function_v3.py", line, text) for line, text in _string_literals(func)]
    unknown = [f"{rel}:{line} {text!r}" for rel, line, text in found
               if MODEL_LITERAL.match(text) and text not in reg.models and text not in ROUTE_NAMES]
    assert not unknown, f"model ids missing from the registry: {unknown}"


# --- pricing -------------------------------------------------------------------------------

COMPONENTS = ("input", "cached_input", "cache_write", "output")
SCALED_BY = {"input": "input_x", "cached_input": "input_x", "output": "output_x", "cache_write": None}
TOKENS = {"cached_input": 1_000, "cache_write": 2_000, "output": 5_000}
ROUTE_MODEL_KEYS = ("primary", "over_free_limit", "fallback", "legacy_cached")


def p03_model_refs(registry):
    """Every model id the P03 uses name, as {where: model id}.

    A binding (a mapping with ``model`` or ``model_env``, or one stored under a ``model`` key)
    contributes its value/model and its ``code_default``; a route (a mapping with ``primary``)
    contributes every route model. ``none`` (disabled) is not a model.
    """
    refs = []

    def add(where, model):
        if model != "none":
            refs.append((where, model))

    def walk(node, where, under_model_key=False):
        if type(node) is not dict:
            return
        if under_model_key or "model" in node or "model_env" in node:
            for key in ("model", "value", "code_default"):
                if type(node.get(key)) is str:
                    add(f"{where}.{key}", node[key])
        if "primary" in node:
            for key in ROUTE_MODEL_KEYS:
                values = node.get(key)
                for model in values if type(values) is list else [values] if values is not None else []:
                    add(f"{where}.{key}", model)
        for key, child in node.items():
            walk(child, f"{where}.{key}", key == "model")

    for use in (TRANSCRIPT, CLASSIFY):
        walk(registry["uses"][use], use)
    return refs


def _string_leaves(node, where=""):
    if type(node) is dict:
        for key, child in node.items():
            yield from _string_leaves(child, f"{where}.{key}")
    elif type(node) is list:
        for index, child in enumerate(node):
            yield from _string_leaves(child, f"{where}[{index}]")
    elif type(node) is str:
        yield where, node


def test_every_p03_model_reference_is_classified_and_registered(registry):
    refs = p03_model_refs(registry)
    assert refs, "no P03 model references found"
    unregistered = [f"{where}={model!r}" for where, model in refs if model not in registry["models"]]
    assert not unregistered, f"P03 references unregistered models: {unregistered}"
    classified = {where for where, _ in refs}
    for use in (TRANSCRIPT, CLASSIFY):
        stray = [f"{use}{where}={text!r}" for where, text in _string_leaves(registry["uses"][use])
                 if (text in registry["models"] or MODEL_LITERAL.match(text))
                 and re.sub(r"\[\d+\]$", "", f"{use}{where}") not in classified]
        assert not stray, f"model ids outside a binding or route (not priced or checked): {stray}"


def _same(actual, expected):
    return type(actual) is type(expected) and actual == expected


def _billed_rates(model, input_tokens, components):
    counts = {"cached_input": TOKENS["cached_input"], "output": TOKENS["output"],
              "cache_write": TOKENS["cache_write"] if "cache_write" in components else 0}
    counts["input"] = input_tokens - counts["cached_input"] - counts["cache_write"]
    cost, parts, version = llm_responses._price(model, input_tokens, counts["cached_input"],
                                                counts["cache_write"], counts["output"])
    assert cost is not None, f"{model} was not priced"
    rates = {}
    for component in COMPONENTS:
        part = parts.get(component + "_usd")
        if component in components:
            assert type(part) is float, f"{model} {component} was not billed"
            rates[component] = part * 1_000_000 / counts[component]
        else:
            assert part is None, f"{model} billed unexpected {component}"
    assert math.isclose(cost, sum(rates[c] * counts[c] for c in rates) / 1_000_000, rel_tol=1e-12)
    return rates, version


def test_pricing_manifest_covers_every_p03_openai_model_at_registry_rates(registry):
    models = registry["models"]
    manifest = json.loads(Path(llm_responses.PRICING_PATH).read_text(encoding="utf-8"))
    priced = manifest["models"]
    boundary, version = manifest["long_context_boundary_tokens"], manifest["version"]
    assert type(boundary) is int and boundary > sum(TOKENS.values()), f"boundary {boundary!r}"
    assert type(version) is str and version, "manifest version"
    required = {model for _, model in p03_model_refs(registry) if models[model]["provider"] == "openai"}
    assert required, "no OpenAI model derived from the P03 bindings"
    missing = sorted(required - set(priced))
    assert not missing, f"P03 OpenAI models missing from the pricing manifest: {missing}"
    for model in sorted(priced):
        assert model in models, f"manifest prices {model!r}, which is not in the registry"
        entry = models[model]
        assert entry["provider"] == "openai", f"manifest prices non-OpenAI model {model}"
        price = entry["price"]
        assert set(price) <= set(COMPONENTS) and {"input", "cached_input", "output"} <= set(price), model
        short, long_rates = priced[model]["short_context"], priced[model]["long_context"]
        assert set(short) == set(price), f"{model} manifest components differ from the registry"
        assert set(long_rates) == set(price), f"{model} manifest long-context components differ"
        unequal = {c: (short[c], price[c]) for c in price if not _same(short[c], price[c])}
        assert not unequal, f"{model} manifest rates differ (manifest, registry): {unequal}"
        long = entry.get("long_context", {})
        assert set(long) <= {"input_x", "output_x"}, f"{model} has unchecked long-context keys"
        assert all(type(f) is float for f in long.values()), f"{model} long-context factors {long!r}"
        for tokens, scale in ((boundary, {}), (boundary + 1, long)):
            rates, billed_version = _billed_rates(model, tokens, price)
            assert billed_version == version
            for component, rate in price.items():
                factor = scale.get(SCALED_BY[component], 1.0) if SCALED_BY[component] else 1.0
                assert math.isclose(rates[component], rate * factor, rel_tol=1e-12), (
                    f"{model} {'long' if scale is long else 'short'}-context {component}: "
                    f"billed {rates[component]!r}, registry {rate * factor!r}")


# --- stubbed transports --------------------------------------------------------------------

@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access in an offline test")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class RateLimitError(Exception):
    """Named like the OpenAI SDK error the legacy route retries on its fallback."""


class FakeOpenAI:
    """Records every request; ``fail_models`` raise RateLimitError instead of answering."""
    requests: list
    fail_models: set

    def __init__(self, api_key=None, base_url=None):
        self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=self._chat))
        self.responses = types.SimpleNamespace(create=self._responses)

    def _record(self, endpoint, kwargs):
        FakeOpenAI.requests.append((endpoint, kwargs["model"]))
        if kwargs["model"] in FakeOpenAI.fail_models:
            raise RateLimitError("429 rate limit")

    def _chat(self, **kwargs):
        self._record("chat", kwargs)
        message = types.SimpleNamespace(content="# Title\n\n## 한눈에 보기\n- [확정] summary\n")
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)],
                                     usage=types.SimpleNamespace(prompt_tokens=1200, completion_tokens=300))

    def _responses(self, **kwargs):
        self._record("responses", kwargs)
        usage = types.SimpleNamespace(
            input_tokens=1200, output_tokens=300, total_tokens=1500,
            input_tokens_details=types.SimpleNamespace(cached_tokens=200, cache_write_tokens=100),
            output_tokens_details=types.SimpleNamespace(reasoning_tokens=100))
        return types.SimpleNamespace(id="resp_1", model=kwargs["model"], status="completed",
                                     service_tier="default", output_text="# Title\n\n## 한눈에 보기\n- summary",
                                     incomplete_details=None, usage=usage)


class FakeEncoding:
    def encode(self, text):
        return text.split()

    def decode(self, tokens):
        return " ".join(tokens)


class Sink:
    def __init__(self):
        self.uploads = []

    def already_uploaded(self, **kwargs):
        return False

    def upload_video(self, **kwargs):
        self.uploads.append(kwargs)
        return {"verified": True}


class StubStateWriter:
    """Holds output_df in memory (the real writer's CSV persistence is not under test)."""

    def __init__(self, **kwargs):
        self.output_df = kwargs["output_df"]

    def apply(self, result):
        pass

    def get_output_df(self):
        return self.output_df

    def get_crawl_queue_df(self):
        return None


class StubClaims:
    def __init__(self, *args):
        pass

    def recover_all_stale(self):
        return []

    def try_claim(self, *args, **kwargs):
        return True

    def release(self, *args):
        pass


@pytest.fixture
def p03(monkeypatch, tmp_path, registry):
    """Clean P03 environment; ``export(env)`` sets the environment a run starts with."""
    for name in BOUND_ENV + ("OPENROUTER_API_KEY", "XAI_API_KEY", "DATA_ROOT", "PREPROCESS_BACKEND",
                             "VIDEO_WORKERS", "JEV_BASE_URL", "JEV_ALLOWED_HOSTS", "P03_JEV_CLASSIFY",
                             "P03_SHEET_IMPORT_ENABLED", "P03_MANUAL_MAX", "LAUNCHD_SCHEDULED",
                             "CRON_SCHEDULED", "SYSTEMD_SCHEDULED"):
        monkeypatch.delenv(name, raising=False)
    for name in ("BASE_PATH", "WORK_PATH", "OUTPUT_MD_PATH", "HF_HOME"):
        (tmp_path / name.lower()).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("YOUTUBE_API_KEY", "yt-test")
    monkeypatch.setenv("TRANSCRIPT_CACHE_ENABLED", "false")
    monkeypatch.setenv("P03_DRIVE_BACKEND", "api")
    monkeypatch.setenv("P03_DRIVE_SYNC_ENABLED", "0")
    monkeypatch.setenv("P03_STATE_BACKUP", "0")
    monkeypatch.setenv("P03_MANUAL_SINCE", "2026-10-01")
    monkeypatch.setenv("P03_REPO_COMMIT", "test-revision")
    monkeypatch.setattr(main, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(FakeOpenAI, "requests", [], raising=False)
    monkeypatch.setattr(FakeOpenAI, "fail_models", set(), raising=False)
    monkeypatch.setattr(main.stt.tiktoken, "get_encoding", lambda name: FakeEncoding())

    def export(env=None):
        for name, value in (env or {}).items():
            if value is None:  # MODELS_REGISTRY_PATH: None = no registry (legacy resolution)
                monkeypatch.delenv(name, raising=False)
                monkeypatch.setattr(models_registry, "DEFAULT_PATH", str(tmp_path / "no-registry.yaml"))
            else:
                monkeypatch.setenv(name, value)
        importlib.reload(p03_config)  # config.py reads the environment at import

    yield export
    monkeypatch.undo()
    importlib.reload(p03_config)


def run_cli(monkeypatch, tmp_path):
    """Process one queued video the way P03 starts: ``main.main`` with real load_config,
    process_videos, initialize_clients and process_single_video over FakeOpenAI."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("DATA_ROOT", str(data))
    (data / "input_df.csv").write_text(
        f"date,url,category\n2026-10-01,https://www.youtube.com/watch?v={VIDEO_ID},manual\n", encoding="utf-8")
    processed_video_registry.write_registry(pd.DataFrame(columns=processed_video_registry.REGISTRY_COLUMNS),
                                            processed_video_registry.registry_path(data))
    sink, saved, results, clients = Sink(), [], [], []
    real_init, real_process = main.initialize_clients, main.process_single_video
    real_save = job_workspace.VideoJobWorkspace.save_generation_result

    def init_spy(config):
        clients.append(real_init(config))
        return clients[-1]

    def process_spy(**kwargs):
        results.append(real_process(**kwargs))
        return results[-1]

    def save_spy(self, **kwargs):
        saved.append(kwargs)
        return real_save(self, **kwargs)

    def download(**kwargs):
        subs = Path(kwargs["config"]["JOB_SUBS_DIR"]) / f"{VIDEO_ID}.en.vtt"
        subs.parent.mkdir(parents=True, exist_ok=True)
        subs.write_text(f"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n{CAPTION}\n", encoding="utf-8")
        return (None, "title", VIDEO_ID, 0, "", "", str(subs), "auto", "en", "channel", "20240101")

    def no_sheets():
        raise RuntimeError("Sheets disabled in tests")

    monkeypatch.setattr(main, "initialize_clients", init_spy)
    monkeypatch.setattr(main, "process_single_video", process_spy)
    monkeypatch.setattr(main, "SharedStateWriter", StubStateWriter)
    monkeypatch.setattr(main, "ClaimManager", StubClaims)
    monkeypatch.setattr(main, "_run_batch_cleanup", lambda *a, **k: None)
    monkeypatch.setattr(main.time, "sleep", lambda *_: None)
    monkeypatch.setattr(main.processed_video_registry, "read_sheet_marked_ids", lambda: set())
    monkeypatch.setattr(main.channel_crawl, "load_channel_df", lambda root: [])
    monkeypatch.setattr(main.channel_crawl, "_api_request", lambda *a, **k: {})
    monkeypatch.setattr(main.manual_video_input, "build_sheets_service", no_sheets)
    monkeypatch.setattr(drive_api_sink, "DriveApiSink", lambda *a, **k: sink)
    monkeypatch.setattr(job_workspace.VideoJobWorkspace, "save_generation_result", save_spy)
    monkeypatch.setattr(main.stt, "extract_youtube_id", lambda url: VIDEO_ID)
    monkeypatch.setattr(main.stt, "clear_last_ytdlp_failure", lambda: None)
    monkeypatch.setattr(main.stt, "yt_downloader", download)
    monkeypatch.setattr(main.stt, "subtitle_file_to_plain_text", lambda *a, **k: CAPTION)
    monkeypatch.setattr(main, "_find_exact_durable_full_transcript", lambda *a, **k: None)
    monkeypatch.setattr(main, "_read_durable_full_transcript", lambda *a, **k: (None, None))
    main.main(["--video-id", VIDEO_ID, "--max-videos", "1"])
    assert len(results) == 1 and len(clients) == 1, "the CLI did not process exactly one video"
    usage_log = data / "logs" / "llm_usage.jsonl"
    usage = [json.loads(line) for line in usage_log.read_text().splitlines()] if usage_log.exists() else []
    return types.SimpleNamespace(result=results[0], main_llm=clients[0][2], uploads=sink.uploads, saved=saved,
                                 usage=usage, requests=list(FakeOpenAI.requests))


def chat_cost_records(caplog):
    return [r for r in caplog.records if r.name == main.stt.__name__ and r.msg.startswith("LLM usage model=")]


def registry_cost(reg, model, **tokens):
    """Cost at registry rates; components the registry does not price are not billed."""
    price = reg.models[model]["price"]
    return sum(price[component] * count for component, count in tokens.items() if component in price) / 1_000_000


SCENARIOS = ("code defaults", "registry defaults", "registry env", "override")


def scenario(registry, reg, name, mode):
    """(env to export, models expected {direct, main, preprocess}) for one scenario and pipeline mode.

    code defaults: no registry and nothing bound is set (legacy resolution), except the mode when it
    differs from the registry's code_default: the code defaults must equal the registry values.
    registry defaults: the registry is loaded at runtime and nothing bound is set. registry env:
    every bound value exported, mode overridden only when the registry value differs. override:
    each model variable set to another registered OpenAI model.
    """
    mode_setting = registry["uses"][TRANSCRIPT]["pipeline_mode"]
    expected = {"direct": reg.direct, "main": reg.main, "preprocess": reg.preprocess}
    if name == "code defaults":
        env, default_mode = {"MODELS_REGISTRY_PATH": None}, mode_setting["code_default"]
    elif name == "registry defaults":
        env, default_mode = {}, mode_setting["value"]
    elif name == "registry env":
        env, default_mode = registry_env(registry), mode_setting["value"]
    else:
        expected = {"direct": reg.main, "main": reg.preprocess, "preprocess": reg.main}
        env, default_mode = {"DIRECT_LLM_MODEL": expected["direct"], "MAIN_LLM_MODEL": expected["main"],
                             "PREPROCESS_LLM_MODEL": expected["preprocess"]}, None
    if mode != default_mode:
        env = dict(env, LLM_PIPELINE_MODE=mode)
    return env, types.SimpleNamespace(**expected)


def test_override_scenario_uses_distinct_registered_openai_models(reg):
    overrides = (reg.main, reg.preprocess, reg.main)
    assert overrides != (reg.direct, reg.main, reg.preprocess) and reg.main != reg.preprocess
    assert all(reg.models[model]["provider"] == "openai" for model in overrides)
    assert reg.direct not in (reg.main, reg.preprocess), "override scenario needs a non-default direct model"


# --- direct (Responses) --------------------------------------------------------------------

@pytest.mark.parametrize("name", SCENARIOS)
def test_direct_request_and_records_use_registry_model(p03, registry, reg, name, monkeypatch, tmp_path):
    env, want = scenario(registry, reg, name, "direct_luna")
    p03(env)
    run = run_cli(monkeypatch, tmp_path)
    assert run.result.status == "success", run.result.error_message
    assert run.requests == [("responses", want.direct)], "request sent"
    [usage] = run.usage
    assert usage["model_requested"] == want.direct, "usage record"
    expected = registry_cost(reg, want.direct, input=900, cached_input=200, cache_write=100, output=300)
    assert expected > 0 and math.isclose(usage["est_cost_usd"], expected, rel_tol=1e-12), "cost record"
    [upload] = run.uploads
    assert upload["metadata"]["model"] == want.direct, "Drive metadata"
    assert run.result.metadata_updates["model"] == want.direct, "result metadata (ledger model)"
    assert upload["metadata"]["provider"] == reg.models[want.direct]["provider"], "Drive metadata provider"
    [saved] = run.saved
    assert saved["model"] == saved["generated_model"] == want.direct, "generation cache identity"


# --- legacy two-stage: preprocess, main, fallback -----------------------------------------

@pytest.mark.parametrize("name", SCENARIOS)
def test_legacy_preprocess_request_uses_registry_model(p03, registry, reg, name, monkeypatch, tmp_path):
    env, want = scenario(registry, reg, name, "legacy_two_stage")
    p03(env)
    run = run_cli(monkeypatch, tmp_path)
    assert run.result.status == "success", run.result.error_message
    assert run.requests[0] == ("chat", want.preprocess), "preprocess request sent"
    assert [model for _, model in run.requests].count(want.preprocess) == 1


@pytest.mark.parametrize("name", SCENARIOS)
def test_legacy_main_request_and_records_use_registry_model(p03, registry, reg, name, monkeypatch,
                                                            tmp_path, caplog):
    caplog.set_level(logging.INFO)
    env, want = scenario(registry, reg, name, "legacy_two_stage")
    p03(env)
    run = run_cli(monkeypatch, tmp_path)
    assert run.result.status == "success", run.result.error_message
    assert run.requests == [("chat", want.preprocess), ("chat", want.main)], "requests sent"
    assert not run.main_llm.has_fallback, "registry fallback is none"
    [record] = chat_cost_records(caplog)
    model, prompt_tokens, completion_tokens, _total, cost = record.args[:5]
    assert model == want.main, "cost record model"
    expected = registry_cost(reg, want.main, input=prompt_tokens, output=completion_tokens)
    assert expected > 0 and math.isclose(cost, expected, rel_tol=1e-12), "cost record"
    [upload] = run.uploads
    assert upload["metadata"]["model"] == want.main, "Drive metadata"
    assert run.result.metadata_updates["model"] == want.main, "result metadata (ledger model)"
    assert upload["metadata"]["provider"] == reg.main_provider, "Drive metadata provider"
    [saved] = run.saved
    assert saved["model"] == saved["generated_model"] == want.main, "generation cache identity"


def test_legacy_failure_sends_no_fallback_request_while_registry_disables_it(p03, reg, monkeypatch, tmp_path):
    p03({"LLM_PIPELINE_MODE": "legacy_two_stage"})
    FakeOpenAI.fail_models.add(reg.main)
    run = run_cli(monkeypatch, tmp_path)
    assert run.result.status == "api_error"
    assert run.requests == [("chat", reg.preprocess), ("chat", reg.main)], "requests sent"
    assert run.uploads == [] and run.saved == []


def test_legacy_fallback_sends_and_records_the_bound_fallback_model(p03, reg, monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    fallback = reg.preprocess  # a registered OpenAI model other than the primary
    assert fallback != reg.main and reg.models[fallback]["provider"] == "openai"
    p03({"LLM_PIPELINE_MODE": "legacy_two_stage", "MAIN_LLM_FALLBACK_PROVIDER": "openai",
         "MAIN_LLM_FALLBACK_MODEL": fallback})
    FakeOpenAI.fail_models.add(reg.main)
    run = run_cli(monkeypatch, tmp_path)
    assert run.result.status == "success", run.result.error_message
    assert run.requests == [("chat", reg.preprocess), ("chat", reg.main), ("chat", fallback)], "requests sent"
    [record] = chat_cost_records(caplog)
    model, prompt_tokens, completion_tokens, _total, cost = record.args[:5]
    assert model == fallback, "cost record model"
    expected = registry_cost(reg, fallback, input=prompt_tokens, output=completion_tokens)
    assert expected > 0 and math.isclose(cost, expected, rel_tol=1e-12), "cost record"
    [upload] = run.uploads
    assert upload["metadata"]["model"] == fallback, "Drive metadata"
    assert run.result.metadata_updates["model"] == fallback, "result metadata (ledger model)"
    [saved] = run.saved
    assert (saved["model"], saved["generated_model"]) == (reg.main, fallback), "generation cache identity"


# --- classification: JEV, Decider-first, over-limit JEV ----------------------------------

def _answers():
    probs = {str(i): p for i, p in enumerate([0.1, 0.2, 0.4, 0.2, 0.1])}
    answer = {"type": "score", "score": 2.0, "confidence": 0.9, "probabilities": probs,
              "legend": {str(i): f"level {i}" for i in range(5)}}
    return {topic: dict(answer) for topic in TOPIC_IDS[:-1]}


@pytest.fixture
def classify_run(monkeypatch, tmp_path):
    """Run classify_if_needed through the real route selection; returns (requests, index entry)."""
    requests = []

    def opener(request, timeout):
        body = json.loads(request.data)
        requests.append((request.full_url, body["model"]))
        reply = {"model": body["model"], "answers": _answers(), "usage": {"input_tokens": 10, "output_tokens": 1}}
        return io.BytesIO(json.dumps(reply).encode())

    key = tmp_path / "jev.key"
    key.write_text("jev-test-key\n", encoding="utf-8")
    for name in ("P03_CLASSIFY_ROUTE", "P03_DECIDER_DAILY_LIMIT", "OPENROUTER_API_KEY", "JEV_BASE_URL",
                 "JEV_ALLOWED_HOSTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JEV_API_KEY_FILE", str(key))
    monkeypatch.setenv("DECIDER_QUOTA_PATH", str(tmp_path / "decider" / "quota.json"))
    monkeypatch.setattr(jev, "_open_provider", opener)
    monkeypatch.setattr(jev_classify, "_PROVIDER", None)
    source = tmp_path / f"channel_title_{VIDEO_ID}_ko_luna-low.md"
    source.write_text(f"---\nvid: {VIDEO_ID}\nsource_url: https://www.youtube.com/watch?v={VIDEO_ID}\n"
                      "title: t\ntldr: s\n---\n\n# t\n\nbody\n", encoding="utf-8")
    index = tmp_path / "index.json"

    def run(**env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        outcome = jev_classify.classify_if_needed(source, index, now=lambda: "2026-12-18T00:00:00Z")
        assert outcome.action == "classified", outcome.error
        data = json.loads(index.read_text(encoding="utf-8"))
        return requests, data["entries"][VIDEO_ID], data["classifier_config"]

    return run


def assert_identity(entry, config, classifier, model):
    identity = (classifier, model, jev.classifier_identity(classifier, model)[2])
    assert (entry["classifier"], entry["model"], entry["prompt_version"]) == identity, "index entry identity"
    assert (config["classifier"], config["model"], config["prompt_version"]) == identity, "classifier_config"


def test_jev_route_request_and_identity_use_registry_model(classify_run, reg):
    requests, entry, config = classify_run(P03_CLASSIFY_ROUTE="jev-1.13")
    assert requests == [(f"{jev.DEFAULT_BASE_URL}/v1/systemone", reg.jev)], "request sent"
    assert_identity(entry, config, "jev", reg.jev)


def test_decider_route_request_and_identity_use_registry_primary(classify_run, reg):
    requests, entry, config = classify_run(OPENROUTER_API_KEY="or-test-key")
    assert requests == [(jev.OR_URL, reg.decider)], "request sent"
    assert entry["details"]["model"] == reg.decider
    assert_identity(entry, config, "openrouter", reg.decider)


@pytest.mark.parametrize("env", [{"OPENROUTER_API_KEY": "or-test-key", "P03_DECIDER_DAILY_LIMIT": "0"}, {}],
                         ids=["daily-limit-0", "no-decider-key"])
def test_decider_over_limit_request_and_identity_use_registry_model(classify_run, reg, env):
    requests, entry, config = classify_run(**env)
    assert requests == [(f"{jev.DEFAULT_BASE_URL}/v1/systemone", reg.over_limit)], "request sent"
    assert entry["details"]["model"] == reg.over_limit
    assert_identity(entry, config, "jev", reg.over_limit)


# --- load_config leaves the environment unchanged ---------------------------------------

def _valid_value(name, registry):
    if name in ROUTE_ENV_VALUES:
        return {name: ROUTE_ENV_VALUES[name]}
    value = bound_env(registry)[name]
    if name == "MAIN_LLM_FALLBACK_MODEL":
        return {name: registry["uses"][TRANSCRIPT]["legacy_two_stage"]["preprocess"]["model"],
                "MAIN_LLM_FALLBACK_PROVIDER": "openai"}
    if name == "MAIN_LLM_FALLBACK_PROVIDER":
        return {name: "openai"}
    return {name: str(value)}


@pytest.mark.parametrize("state", ["unset", "set"])
@pytest.mark.parametrize("name", BOUND_ENV)
def test_load_config_leaves_bound_env_unchanged(p03, registry, monkeypatch, name, state):
    if state == "set":
        for key, value in _valid_value(name, registry).items():
            monkeypatch.setenv(key, value)
    importlib.reload(p03_config)
    before = dict(os.environ)
    main.load_config()
    after = dict(os.environ)
    assert after == before, f"load_config changed {sorted(set(before.items()) ^ set(after.items()))}"
    assert (name in after) == (state == "set")
