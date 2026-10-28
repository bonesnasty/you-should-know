"""Backend routes for you-should-know, mounted at /api/plugins/you-should-know/.

Reads and writes the same ``plugin-data/you-should-know/state.json`` the agent
half uses, so the desktop banner and the agent hooks never disagree about which
note is open. Loaded by the gateway's web server, not by the plugin loader, so
``store.py`` is imported by path instead of by package-relative import.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter, Request

router = APIRouter()


def _load_store():
    name = "you_should_know_store"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent.parent / "store.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - broken install
        raise RuntimeError(f"cannot load you-should-know store from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


store = _load_store()


@router.get("/note")
def get_note(session_id: str = "", max_age: float = 0.0) -> Dict[str, Any]:
    """Newest open note for this session (falling back to the newest open note).

    ``max_age`` defaults to the plugin's own window so a stale note cannot sit
    above the prompt forever after a restart.
    """
    settings = _settings()
    age = float(max_age or settings.get("max_note_age_seconds") or 900.0)
    note = store.latest_open_note(session_id=session_id, max_age_seconds=age)
    return {"note": note, "enabled": bool(settings.get("enabled", True))}


@router.post("/note/{note_id}/dismiss")
async def dismiss_note(note_id: str, request: Request, reason: str = "") -> Dict[str, Any]:
    """Accept ``{"reason": "known"|"dismissed"}`` in the body, or ``?reason=``.

    Read from the raw request rather than a pydantic model: this file is imported
    by path, and pydantic cannot resolve forward references to model classes in a
    module that is not registered under its own import name.
    """
    body_reason = ""
    try:
        payload = await request.json()
        if isinstance(payload, dict):
            body_reason = str(payload.get("reason") or "")
    except Exception:
        body_reason = ""
    reason = (body_reason or reason or "dismissed").strip().lower()
    note = store.dismiss(note_id, reason)
    if note is None:
        return {"ok": False, "error": "unknown note", "note_id": note_id}
    return {"ok": True, "note": note, "reason": reason}


@router.get("/status")
def get_status() -> Dict[str, Any]:
    settings = _settings()
    return {
        "version": "1.0.0",
        "enabled": bool(settings.get("enabled", True)),
        "settings": settings,
        "stats": store.note_stats(),
    }


def _settings() -> Dict[str, Any]:
    """Read the plugin's settings subtree without importing the agent half."""
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
        entry = ((cfg.get("plugins") or {}).get("entries") or {}).get("you-should-know") or {}
        settings = entry.get("settings") or entry.get("config") or {}
        return settings if isinstance(settings, dict) else {}
    except Exception:
        return {}
