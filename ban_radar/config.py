"""Configuration loading: YAML file + `.env` overrides.

Everything data-shaped (providers, subreddits, terms, categories) comes from
`config.yaml`. Secrets come from the environment or a `600`-perm `.env`.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML ships with the system python here
    yaml = None  # type: ignore

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.yaml"
ENV_PATH = PROJECT_ROOT / ".env"

_ENV_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE env file (no shell expansion)."""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _ENV_RE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        result[key] = value
    return result


class Config(dict):
    """Dict with attribute-style access for nested maps (read-only convenience)."""

    def __getattr__(self, name: str) -> Any:  # pragma: no cover - trivial
        try:
            value = self[name]
        except KeyError:  # pragma: no cover
            raise AttributeError(name) from None
        return Config(value) if isinstance(value, dict) else value


_DEFAULTS: dict[str, Any] = {
    "timezone": "UTC",
    "data_dir": "data",
    "providers": [],
    "search": {"ban_terms": [], "research_terms": []},
    "relevance": {"require_ban_term": True, "min_score": 0.12, "weights": {}},
    "categories": [],
    "ban_types": [],
    "sources": {},
    "dedupe": {"enabled": True, "simhash_threshold": 3, "window_days": 14, "cross_platform": True},
    "classify": {"llm": {}},
    "server": {"host": "127.0.0.1", "port": 8099, "page_size": 50},
    "scheduler": {"interval_minutes": 30, "initial_backfill_days": 30, "keep_raw_days": 30},
}


def load_config(path: Path | str | None = None) -> dict[str, Any]:
    """Load config.yaml merged over built-in defaults, plus `.env` into os.environ."""
    cfg_path = Path(path) if path else CONFIG_PATH
    if yaml is None:
        raise RuntimeError("PyYAML is required (pip install pyyaml)")
    if not cfg_path.is_file():
        raise FileNotFoundError(f"config file not found: {cfg_path}")

    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{cfg_path} must contain a YAML mapping at the top level")

    merged: dict[str, Any] = dict(_DEFAULTS)
    _deep_merge(merged, raw)

    # `.env` never overrides a real environment variable.
    for key, value in parse_env_file(ENV_PATH).items():
        os.environ.setdefault(key, value)

    merged["_config_path"] = str(cfg_path)
    data_dir = merged.get("data_dir") or "data"
    merged["data_dir"] = str(data_dir if Path(data_dir).is_absolute() else PROJECT_ROOT / data_dir)
    return merged


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> None:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default) or default


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name, "")).strip() or default)
    except (TypeError, ValueError):
        return default


def data_path(cfg: dict[str, Any], *parts: str) -> Path:
    """Path inside the configured data directory (created on demand)."""
    target = Path(cfg["data_dir"]).joinpath(*parts) if parts else Path(cfg["data_dir"])
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def as_list(value: Any) -> list[str]:
    """Normalise a config value into a list of stripped strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value)]