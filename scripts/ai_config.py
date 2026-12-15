"""Shared AI / Gemini config helpers (model name from config/ai.yaml)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from common import CONFIG_DIR

AI_CONFIG_PATH = CONFIG_DIR / "ai.yaml"
CLEANUP_CONFIG_PATH = CONFIG_DIR / "cleanup.yaml"
FALLBACK_GEMINI_MODEL = "gemini-3.5-flash-lite"


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return data if isinstance(data, dict) else {}


def load_gemini_model() -> str:
    """Return the configured Gemini model name (ai.yaml, then cleanup.yaml)."""
    ai = _load_yaml(AI_CONFIG_PATH)
    model = str(ai.get("gemini_model") or ai.get("model") or "").strip()
    if model:
        return model
    cleanup = _load_yaml(CLEANUP_CONFIG_PATH)
    model = str(cleanup.get("model") or "").strip()
    if model:
        return model
    return FALLBACK_GEMINI_MODEL
