"""Loads and validates .archguard.yml."""
from dataclasses import dataclass, field
from pathlib import Path

from .util import as_list


class ArchGuardError(Exception):
    pass


SEVERITIES = ("error", "warn")
ACTIONS = ("error", "warn", "off", "error-on-ai-generated", "warn-on-ai-generated")
RESERVED = {"name", "type", "scope", "exclude", "action", "message"}
DEFAULT_THRESHOLDS = {"complexity": 15, "function-length": 60, "file-length": 500, "fan-out": 15}


@dataclass
class Rule:
    name: str
    type: str
    scope: list
    exclude: list
    action: str
    params: dict
    message: str = ""


@dataclass
class Config:
    root: Path
    rules: list = field(default_factory=list)
    exclude: list = field(default_factory=list)
    source_roots: list = field(default_factory=lambda: [".", "src"])
    ai: dict = field(default_factory=dict)
    review: dict = field(default_factory=dict)
    refactor: dict = field(default_factory=dict)


def _parse_yaml(text: str):
    try:
        import yaml  # type: ignore
    except ImportError:
        from . import miniyaml
        return miniyaml.loads(text)
    return yaml.safe_load(text) or {}


def infer_type(name: str, raw: dict) -> str:
    if raw.get("type"):
        return str(raw["type"])
    n = name.lower()
    if "disallow-imports" in raw:
        return "boundary"
    if "allow-only-imports" in raw:
        return "allowlist"
    if "cyclomatic" in n or "complexity" in n:
        return "complexity"
    if "function" in n and ("length" in n or "lines" in n):
        return "function-length"
    if "file" in n and ("length" in n or "lines" in n):
        return "file-length"
    if "cycle" in n or "circular" in n:
        return "cycles"
    if "fan-out" in n or "fanout" in n:
        return "fan-out"
    raise ArchGuardError(f"Cannot infer type of rule '{name}'. Add an explicit `type:`.")


def load_config(root: Path, path=None) -> Config:
    cfg_path = Path(path) if path else None
    if cfg_path is None:
        for candidate in (".archguard.yml", ".archguard.yaml"):
            if (root / candidate).is_file():
                cfg_path = root / candidate
                break
    if cfg_path is None or not cfg_path.is_file():
        raise ArchGuardError("No .archguard.yml found. Run `archguard init` first.")
    try:
        data = _parse_yaml(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - surface any parser failure uniformly
        raise ArchGuardError(f"Invalid YAML in {cfg_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ArchGuardError(f"{cfg_path} must contain a mapping at the top level.")

    cfg = Config(root=root)
    cfg.exclude = as_list(data.get("exclude"))
    cfg.source_roots = as_list(data.get("source-roots")) or [".", "src"]
    cfg.ai = data.get("ai-detection") or {}
    cfg.review = data.get("review") or {}
    cfg.refactor = data.get("refactor") or {}

    for raw in data.get("rules") or []:
        if not isinstance(raw, dict) or "name" not in raw:
            raise ArchGuardError("Every rule needs a `name`.")
        name = str(raw["name"])
        rtype = infer_type(name, raw)
        action = str(raw.get("action", "error"))
        if action not in ACTIONS:
            raise ArchGuardError(f"Rule '{name}': action must be one of {', '.join(ACTIONS)}.")
        params = {k: v for k, v in raw.items() if k not in RESERVED}
        if rtype in DEFAULT_THRESHOLDS:
            params.setdefault("threshold", DEFAULT_THRESHOLDS[rtype])
        if rtype == "boundary":
            params["disallow-imports"] = as_list(params.get("disallow-imports"))
        if rtype == "allowlist":
            params["allow-only-imports"] = as_list(params.get("allow-only-imports"))
        cfg.rules.append(Rule(name, rtype, as_list(raw.get("scope")) or ["**"],
                              as_list(raw.get("exclude")), action, params,
                              str(raw.get("message", ""))))
    return cfg
