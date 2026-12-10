"""Persistence helpers for per-model AI parameters.

Stores tuned parameters for each AI model (``heuristic``, ``goal_oriented``,
``monte_carlo``, ``monte_carlo_goal``) as plain JSON files under
``playtest/ai/model_params/<model_id>.json``.

Pure Python stdlib only so AI isolation and offline Termux portability hold.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Optional

MODEL_PARAMS_DIR = Path(__file__).resolve().parent / "model_params"
SCHEMA_VERSION = "netframe.ai-model-params/1"


def default_model_params_path(model_id: str) -> Path:
    """Return canonical JSON path for ``model_id``."""
    safe = "".join(ch for ch in str(model_id).lower() if ch.isalnum() or ch in ("_", "-"))
    return MODEL_PARAMS_DIR / f"{safe}.json"


def load_model_params(path: str | Path) -> Optional[dict[str, Any]]:
    """Load saved parameter JSON if present and valid, else ``None``."""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def save_model_params(
    model_id: str,
    payload: Mapping[str, Any],
    *,
    path: Optional[str | Path] = None,
    version: int = 1,
) -> Path:
    """Atomically write parameter JSON for ``model_id``."""
    out = Path(path) if path is not None else default_model_params_path(model_id)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "model": str(model_id),
        "version": int(version),
    }
    doc.update(payload)
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(out)
    return out
