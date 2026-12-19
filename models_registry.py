"""P03 model settings at runtime: environment > ai-workflow-registry ``models.yaml`` > code default.

SUE-2751 Y3. ``p03_settings()`` returns, by variable name, the value config.py and
``main.load_config`` use instead of ``os.getenv``; the caller keeps its code default for a name
that is absent.

- Only the variables in ``BINDINGS`` may override the registry, and the registry must bind each
  setting to exactly that variable: P03 never reads a variable named by the registry.
- The registry (``uses.p03.transcript_note`` and every model it names) is validated in full
  before the environment is read, so an override cannot hide an invalid registry value.
- Each override is then validated the same way (allowed mode and effort, positive token limits,
  registered model of the selected provider with pricing on its call path), so invalid input
  stops P03 before any client, request or write.
- Without ``MODELS_REGISTRY_PATH`` and with no registry at the default path, resolution is
  exactly what it was before the registry: the variable if set, else the code default. An
  explicit ``MODELS_REGISTRY_PATH`` that does not exist is an error.

Errors name registry paths and variable names only, never a value.
"""
import logging
import os
from pathlib import Path

from filename_utils import validate_llm_suffix
from llm_responses import LEGACY_CHAT_PRICE_PER_1M, responses_model_has_pricing
from models_registry_validation import RegistryError, load_registry

USE = "p03.transcript_note"
DEFAULT_PATH = "~/work/ai-workflow-registry/models.yaml"
MODES = ("direct_luna", "legacy_two_stage")
EFFORTS = ("low", "medium", "high")
CLIENT_PROVIDERS = ("openai", "openrouter")  # main._create_llm_provider_client
FIXED_MODEL_PROVIDERS = {"responses_model": "openai", "preprocess_model": "openai"}

# variable: (node under uses.p03.transcript_note, value field, field naming the variable, kind)
BINDINGS = {
    "LLM_PIPELINE_MODE": (("pipeline_mode",), "value", "env", "mode"),
    "DIRECT_LLM_MODEL": (("direct", "model"), "value", "env", "responses_model"),
    "DIRECT_LLM_REASONING_EFFORT": (("direct", "reasoning_effort"), "value", "env", "effort"),
    "DIRECT_MAX_INPUT_TOKENS": (("direct", "max_input"), "value", "env", "tokens"),
    "DIRECT_MAX_OUTPUT_TOKENS": (("direct", "max_output"), "value", "env", "tokens"),
    "MAIN_LLM_OUTPUT_SUFFIX": (("direct", "output_suffix"), "value", "env", "suffix"),
    "MAIN_LLM_PROVIDER": (("legacy_two_stage", "main"), "provider", "provider_env", "provider"),
    "MAIN_LLM_MODEL": (("legacy_two_stage", "main"), "model", "env", "main_model"),
    "PREPROCESS_LLM_MODEL": (("legacy_two_stage", "preprocess"), "model", "env", "preprocess_model"),
    "MAIN_LLM_FALLBACK_PROVIDER": (("legacy_two_stage", "fallback"), None, "provider_env", "fallback_provider"),
    "MAIN_LLM_FALLBACK_MODEL": (("legacy_two_stage", "fallback"), None, "model_env", "fallback_model"),
}
# The runtime derives the suffix (luna-<effort>, main.load_config) and enables a fallback only from
# the environment, so the registry records these but never supplies them.
ENV_ONLY = ("MAIN_LLM_OUTPUT_SUFFIX", "MAIN_LLM_FALLBACK_PROVIDER", "MAIN_LLM_FALLBACK_MODEL")
KEYS = {
    (): {"pipeline_mode", "direct", "legacy_two_stage", "stt"},
    ("direct",): {"model", "reasoning_effort", "max_input", "max_output", "output_suffix"},
    ("legacy_two_stage",): {"main", "preprocess", "fallback"},
    ("pipeline_mode",): {"value", "env", "allowed", "code_default"},
    ("legacy_two_stage", "main"): {"provider", "model", "env", "provider_env", "code_default"},
    ("legacy_two_stage", "preprocess"): {"model", "env", "code_default"},
    ("legacy_two_stage", "fallback"): {"value", "provider_env", "model_env"},
}
SETTING_KEYS = {"value", "env", "code_default"}

_warned = set()


def _fail(where, problem):
    raise RegistryError(f"{where} {problem}")


def registry_path(environ):
    """The registry to use, or None for legacy resolution (no explicit path, no default file)."""
    if "MODELS_REGISTRY_PATH" in environ:
        path = Path(environ["MODELS_REGISTRY_PATH"].strip()).expanduser()
        if not environ["MODELS_REGISTRY_PATH"].strip() or not path.is_file():
            _fail("MODELS_REGISTRY_PATH", "does not name a registry file")
        return path
    path = Path(DEFAULT_PATH).expanduser()
    if path.is_file():
        return path
    if str(path) not in _warned:
        _warned.add(str(path))
        logging.getLogger(__name__).warning("Model registry not found at %s; using environment and code defaults", path)
    return None


class _Registry:
    def __init__(self, data):
        self.providers, self.models = data["providers"], data["models"]
        self.suspended = set(data.get("suspended", []))
        use = data.get("uses", {}).get(USE) if type(data.get("uses")) is dict else None
        self.use = self._group(use, ())
        self.modes = MODES

    def _group(self, node, path):
        where = ".".join(("uses", USE) + path)
        if type(node) is not dict:
            _fail(where, "must be a mapping")
        if not set(node) <= KEYS[path]:
            _fail(where, "has a key P03 does not read")
        return node

    def node(self, path):
        group = self.use
        for depth, part in enumerate(path):
            if depth:
                group = self._group(group, path[:depth])
            if part not in group:
                _fail(".".join(("uses", USE) + path), "is missing")
            group = group[part]
        allowed = KEYS.get(path, SETTING_KEYS)
        if type(group) is not dict or not set(group) <= allowed:
            _fail(".".join(("uses", USE) + path), "must be a mapping of " + ", ".join(sorted(allowed)))
        return group

    def model(self, model_id, where, provider, *, responses=False):
        entry = self.models.get(model_id) if isinstance(model_id, str) else None
        if type(entry) is not dict:
            _fail(where, "names a model the registry does not list")
        if entry.get("status") == "legacy" or model_id in self.suspended or "owner" in entry:
            _fail(where, "names a model P03 may not call (legacy, suspended or another owner's)")
        if not isinstance(entry.get("provider"), str) or entry["provider"] not in self.providers:
            _fail(where, "names a model whose provider is not registered")
        if provider is not None and entry["provider"] != provider:
            _fail(where, f"must name a model of provider {provider}")
        if responses:
            if not responses_model_has_pricing(model_id):
                _fail(where, "must name a model with Responses pricing")
        elif not all(rate > 0 for rate in LEGACY_CHAT_PRICE_PER_1M.get(model_id, (0, 0))):
            _fail(where, "must name a model with legacy chat pricing")

    def value(self, kind, raw, where, from_env, provider=None):
        """The value as P03 consumes it (env: stripped, lower-cased where the code does), validated."""
        if kind == "tokens":
            if from_env:
                try:
                    number = int(raw)
                except ValueError:
                    number = 0
            else:
                number = raw if type(raw) is int else 0
            if number < 1:
                _fail(where, "must be a positive integer")
            return number
        if not isinstance(raw, str):
            _fail(where, "must be a string")
        text = raw.strip() if from_env else raw
        if from_env and kind in ("mode", "effort", "provider", "fallback_provider"):
            text = text.lower()
        if kind == "mode" and text not in self.modes:
            _fail(where, "must be one of the allowed pipeline modes")
        if kind == "effort" and text not in EFFORTS:
            _fail(where, "must be low, medium or high")
        if kind in ("provider", "fallback_provider") and (text not in CLIENT_PROVIDERS or text not in self.providers):
            _fail(where, "must be a registered provider P03 can call: " + ", ".join(CLIENT_PROVIDERS))
        if kind.endswith("model"):
            self.model(text, where, provider, responses=kind == "responses_model")
        return text

    def defaults(self):
        """Validate every P03 binding; return the registry value of each setting the registry supplies."""
        mode = self.node(("pipeline_mode",))
        allowed = mode.get("allowed", list(MODES))
        if type(allowed) is not list or not allowed or not all(isinstance(m, str) and m in MODES for m in allowed):
            _fail(f"uses.{USE}.pipeline_mode.allowed", "must be a non-empty list of " + ", ".join(MODES))
        self.modes = tuple(allowed)
        main = self.node(("legacy_two_stage", "main"))
        values = {}
        for name, (path, field, env_field, kind) in BINDINGS.items():
            node, where = self.node(path), ".".join(("uses", USE) + path)
            if node.get(env_field) != name:  # R305: never read a variable the registry chose
                _fail(f"{where}.{env_field}", f"must be {name}")
            provider = main.get("provider") if kind == "main_model" else FIXED_MODEL_PROVIDERS.get(kind)
            if field is None:  # fallback: disabled in the registry, enabled only by the environment
                if node.get("value") != "none":
                    _fail(f"{where}.value", "must be none")
                continue
            if field not in node:
                _fail(f"{where}.{field}", "is missing")
            if kind == "suffix":
                if node[field] != "luna-" + values["DIRECT_LLM_REASONING_EFFORT"]:
                    _fail(f"{where}.value", "must be luna-<direct.reasoning_effort.value>, the suffix the runtime derives")
                continue
            values[name] = self.value(kind, node[field], f"{where}.{field}", False, provider)
            if "code_default" in node:
                self.value(kind, node["code_default"], f"{where}.code_default", False, provider)
        return values

    def effective(self, defaults, overrides):
        """Validate each override, then the combination P03 will run with."""
        consumed = {}
        for name, (_, _, _, kind) in BINDINGS.items():
            if name in overrides and kind not in ("suffix", "fallback_provider", "fallback_model"):
                provider = FIXED_MODEL_PROVIDERS.get(kind)
                consumed[name] = self.value(kind, overrides[name], name, True, provider)
            elif name in defaults:
                consumed[name] = defaults[name]
        main_provider = self.models[consumed["MAIN_LLM_MODEL"]]["provider"]
        if main_provider != consumed["MAIN_LLM_PROVIDER"]:
            _fail("MAIN_LLM_MODEL", "must name a model of MAIN_LLM_PROVIDER")
        if "MAIN_LLM_OUTPUT_SUFFIX" in overrides:
            try:
                validate_llm_suffix(overrides["MAIN_LLM_OUTPUT_SUFFIX"].strip())
            except ValueError:
                raise RegistryError("MAIN_LLM_OUTPUT_SUFFIX must be usable in a note filename") from None
        fallback_provider = overrides.get("MAIN_LLM_FALLBACK_PROVIDER", "").strip().lower()
        fallback_model = overrides.get("MAIN_LLM_FALLBACK_MODEL", "").strip()
        if fallback_provider:
            self.value("fallback_provider", fallback_provider, "MAIN_LLM_FALLBACK_PROVIDER", True)
        if fallback_model:
            if not fallback_provider:
                _fail("MAIN_LLM_FALLBACK_MODEL", "requires MAIN_LLM_FALLBACK_PROVIDER")
            self.model(fallback_model, "MAIN_LLM_FALLBACK_MODEL", fallback_provider)


def p03_settings(environ=None):
    """Effective P03 model settings by variable name (environment > registry); RegistryError if invalid."""
    environ = os.environ if environ is None else environ
    path = registry_path(environ)
    if path is None:  # legacy resolution, unchanged: the variable if set, else the caller's default
        return {name: environ[name] for name in BINDINGS if name in environ}
    registry = _Registry(load_registry(path))
    defaults = registry.defaults()  # validated before any variable is read
    overrides = {name: environ[name] for name in BINDINGS if name in environ}
    registry.effective(defaults, overrides)
    settings = {name: str(value) for name, value in defaults.items() if name not in ENV_ONLY}
    settings.update(overrides)
    return settings
