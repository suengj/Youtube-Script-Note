"""Strict, value-free loading of the ai-workflow-registry ``models.yaml`` (SUE-2751 Y3).

The safety rules are the registry's own (ai-workflow-registry ``tools/validate_models.py``, decision
D-A1 rules 2-3), applied by P03 at startup so a registry that fails them never configures a run:

- every key whose name looks like a credential (and every value under ``headers``) is an
  environment reference, ``{env: NAME}``, ``${NAME}`` or ``$NAME``;
- no scalar anywhere (keys included, no slash or URL exemption) starts a known credential prefix
  or carries a URL query parameter whose name looks like a credential.

Duplicate keys, unsupported YAML types and recursive aliases are rejected. Errors carry YAML paths
only: never a value, and a key that itself looks like a credential is shown as ``<key>``.
"""
import re
from pathlib import Path
from urllib.parse import unquote

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
ENV_REFERENCE = re.compile(r"\$(?:\{[A-Z][A-Z0-9_]*\}|[A-Z][A-Z0-9_]*)")
CREDENTIAL_KEY = re.compile(
    r"api_key|apikey|token|secret|password|passwd|authorization|auth|bearer|credential|\Aheaders\Z",
    re.IGNORECASE,
)
SECRET_PREFIX = re.compile(r"sk-|sk_|Bearer |ghp_|gho_|github_pat_|AKIA|xox|AIza")
# Over-matches on purpose (any "?name=", "&name=" or ";name=" in any text): rejecting is the safe side.
QUERY_NAME = re.compile(r"[?&;]([^=&;#?\s]*)=")
SAFE_LABEL = re.compile(r"[A-Za-z0-9_.:/@-]{1,64}")
STR_TAG, MAP_TAG = "tag:yaml.org,2002:str", "tag:yaml.org,2002:map"
UNSUPPORTED_TAGS = {"tag:yaml.org,2002:" + name for name in ("binary", "omap", "pairs", "set")}


class RegistryError(ValueError):
    """Invalid model registry or override. The message names paths and variables, never values."""


class StrictLoader(yaml.SafeLoader):
    def construct_object(self, node, deep=False):
        if node.tag in UNSUPPORTED_TAGS:
            raise RegistryError("model registry: unsupported YAML value type")
        return super().construct_object(node, deep=deep)

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        if len(result) != len(node.value):
            raise RegistryError("model registry: duplicate mapping key")
        return result


def has_secret(text):
    return bool(SECRET_PREFIX.search(text)) or any(
        CREDENTIAL_KEY.search(unquote(name)) for name in QUERY_NAME.findall(text))


def safety_errors(root):
    """D-A1 rules 2-3 on the composed (not yet constructed) YAML tree; returns redacted messages."""
    errors, active = [], set()

    def is_str(node):
        return isinstance(node, ScalarNode) and node.tag == STR_TAG

    def env_ref(node):
        if is_str(node):
            return ENV_REFERENCE.fullmatch(node.value) is not None
        if isinstance(node, MappingNode) and node.tag == MAP_TAG and len(node.value) == 1:
            (key, value), = node.value
            return is_str(key) and key.value == "env" and is_str(value) and ENV_NAME.fullmatch(value.value)
        return False

    def walk(node, path, headers=False):
        if isinstance(node, ScalarNode):
            if has_secret(node.value):
                errors.append(f"{path}: suspected credential value")
            return
        if id(node) in active:
            errors.append(f"{path}: recursive alias")
            return
        active.add(id(node))
        if isinstance(node, MappingNode):
            if node.tag != MAP_TAG:
                errors.append(f"{path}: mapping must use the YAML mapping tag")
            for key, value in node.value:
                name = key.value if is_str(key) else None
                shown = name if name and SAFE_LABEL.fullmatch(name) and not has_secret(name) else "<key>"
                child = f"{path}.{shown}"
                walk(key, child + "(key)")
                header_map = (not headers and name is not None and name.lower() == "headers"
                              and isinstance(value, MappingNode) and not env_ref(value))
                credential = headers or (name is not None and CREDENTIAL_KEY.search(name))
                if credential and not header_map and not (name and env_ref(value)):
                    errors.append(f"{child}: credential must be an environment reference")
                walk(value, child, headers=header_map)
        elif isinstance(node, SequenceNode):
            for index, item in enumerate(node.value):
                walk(item, f"{path}[{index}]")
        active.discard(id(node))

    if root is not None:
        walk(root, "$")
    return errors


def load_registry(path):
    """Read, safety-check and strictly construct the registry at ``path``; RegistryError otherwise."""
    try:
        text = Path(path).read_text(encoding="utf-8")
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except (OSError, UnicodeError, yaml.YAMLError, RecursionError):
        # YAML error text can quote the file; report none of it.
        raise RegistryError("model registry: unreadable or not valid YAML") from None
    errors = safety_errors(root)
    if errors:
        raise RegistryError("model registry: " + "; ".join(errors[:5]))
    try:
        data = yaml.load(text, Loader=StrictLoader)
    except RegistryError:
        raise
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        raise RegistryError("model registry: invalid YAML value") from None
    if type(data) is not dict or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise RegistryError("model registry: schema_version must be 1")
    for key in ("providers", "models"):
        if type(data.get(key)) is not dict:
            raise RegistryError(f"model registry: {key} must be a mapping")
    suspended = data.get("suspended", [])
    if type(suspended) is not list or not all(isinstance(model, str) for model in suspended):
        raise RegistryError("model registry: suspended must be a list of model ids")
    return data
