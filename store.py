"""On-disk state shared by the you-should-know agent plugin and its backend routes.

Both halves run in the same Hermes profile but in different import contexts (the
agent loads this plugin as a package, the web server imports ``plugin_api.py`` by
path), so every reader/writer goes through this module, loaded by path, with a
process-wide lock and atomic replace. No dependency on plugin loading order.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

PLUGIN_ID = "you-should-know"
MAX_NOTES = 50
MAX_SESSIONS = 40

_LOCK = threading.RLock()


# --------------------------------------------------------------------------- paths

def data_dir() -> Path:
    from hermes_constants import get_hermes_home

    root = get_hermes_home() / "plugin-data" / PLUGIN_ID
    root.mkdir(parents=True, exist_ok=True)
    return root


def state_path() -> Path:
    return data_dir() / "state.json"


def _empty_state() -> Dict[str, Any]:
    return {
        "version": 1,
        "notes": [],
        "stats": {
            "reviews": 0,
            "produced": 0,
            "dismissed": 0,
            "known": 0,
            "known_streak": 0,
            "llm_errors": 0,
            "last_error": None,
            "last_error_at": None,
            "last_review_at": None,
            "last_note_at": None,
        },
        "sessions": {},
    }


# --------------------------------------------------------------------------- io

def load() -> Dict[str, Any]:
    """Read the state file. A corrupt file is quarantined, not fatal."""
    path = state_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_state()
    except OSError:
        return _empty_state()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        try:
            path.replace(path.with_suffix(".corrupt.json"))
        except OSError:
            pass
        return _empty_state()
    if not isinstance(data, dict):
        return _empty_state()
    base = _empty_state()
    base.update({k: v for k, v in data.items() if k in base})
    if not isinstance(base.get("notes"), list):
        base["notes"] = []
    if not isinstance(base.get("stats"), dict):
        base["stats"] = _empty_state()["stats"]
    else:
        merged = _empty_state()["stats"]
        merged.update(base["stats"])
        base["stats"] = merged
    if not isinstance(base.get("sessions"), dict):
        base["sessions"] = {}
    return base


def save(state: Dict[str, Any]) -> None:
    """Atomic write: temp file in the same directory, then os.replace."""
    path = state_path()
    payload = json.dumps(state, ensure_ascii=False, indent=1, sort_keys=False)
    fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def update(mutator: Callable[[Dict[str, Any]], Any]) -> Dict[str, Any]:
    """Locked read-modify-write. Returns the state after mutation."""
    with _LOCK:
        state = load()
        mutator(state)
        save(state)
        return state


# --------------------------------------------------------------------------- notes

def _trim(state: Dict[str, Any]) -> None:
    notes = state.get("notes") or []
    if len(notes) > MAX_NOTES:
        del notes[:-MAX_NOTES]
    sessions = state.get("sessions") or {}
    if len(sessions) > MAX_SESSIONS:
        # Keep the most recently touched sessions only.
        ordered = sorted(
            sessions.items(),
            key=lambda kv: float((kv[1] or {}).get("updated_at") or 0.0),
            reverse=True,
        )
        state["sessions"] = dict(ordered[:MAX_SESSIONS])


def session_entry(state: Dict[str, Any], session_id: str) -> Dict[str, Any]:
    """Mutable per-session bookkeeping record (created on first touch)."""
    sessions = state.setdefault("sessions", {})
    entry = sessions.get(session_id)
    if not isinstance(entry, dict):
        entry = {}
        sessions[session_id] = entry
    entry.setdefault("fingerprints", [])
    entry.setdefault("reviews_turn", 0)
    entry.setdefault("turn_id", "")
    entry.setdefault("last_review_at", 0.0)
    entry.setdefault("inflight", False)
    entry["updated_at"] = time.time()
    return entry


def add_note(
    *,
    session_id: str,
    turn_id: str,
    phase: str,
    note: str,
    detail: str,
    confidence: float,
    model: str = "",
) -> Dict[str, Any]:
    """Append one surfaced note and return it."""
    now = time.time()
    record = {
        "id": uuid.uuid4().hex[:12],
        "session_id": session_id,
        "turn_id": turn_id,
        "phase": phase,
        "note": note,
        "detail": detail,
        "confidence": round(float(confidence), 3),
        "model": model,
        "created_at": now,
        "status": "open",
    }

    def _mutate(state: Dict[str, Any]) -> None:
        state.setdefault("notes", []).append(record)
        stats = state.setdefault("stats", _empty_state()["stats"])
        stats["produced"] = int(stats.get("produced") or 0) + 1
        stats["last_note_at"] = now
        _trim(state)

    update(_mutate)
    return record


def dismiss(note_id: str, reason: str = "dismissed") -> Optional[Dict[str, Any]]:
    """Mark a note dismissed/known; returns the note or None when unknown."""
    reason = "known" if reason == "known" else "dismissed"
    found: Dict[str, Any] = {}

    def _mutate(state: Dict[str, Any]) -> None:
        for note in state.get("notes") or []:
            if note.get("id") != note_id:
                continue
            if note.get("status") == "open":
                note["status"] = reason
                note["closed_at"] = time.time()
                stats = state.setdefault("stats", _empty_state()["stats"])
                stats[reason] = int(stats.get(reason) or 0) + 1
                if reason == "known":
                    stats["known_streak"] = int(stats.get("known_streak") or 0) + 1
                else:
                    stats["known_streak"] = 0
            found.update(note)
            break

    update(_mutate)
    return found or None


def latest_open_note(session_id: str = "", max_age_seconds: float = 900.0) -> Optional[Dict[str, Any]]:
    """Newest open note for the session, or the newest open note anywhere when the
    session key doesn't match (runtime ids differ between hooks and the UI)."""
    state = load()
    cutoff = time.time() - max(0.0, float(max_age_seconds or 0.0))
    notes = [
        n
        for n in state.get("notes") or []
        if n.get("status") == "open" and float(n.get("created_at") or 0) >= cutoff
    ]
    if not notes:
        return None
    if session_id:
        exact = [n for n in notes if n.get("session_id") == session_id]
        if exact:
            return max(exact, key=lambda n: float(n.get("created_at") or 0))
    return max(notes, key=lambda n: float(n.get("created_at") or 0))


def recent_note_fingerprints(session_id: str) -> List[str]:
    state = load()
    entry = (state.get("sessions") or {}).get(session_id) or {}
    marks = entry.get("fingerprints") or []
    return [str(m) for m in marks if isinstance(m, str)]


def record_fingerprint(session_id: str, fingerprint: str, *, keep: int = 12) -> None:
    def _mutate(state: Dict[str, Any]) -> None:
        entry = session_entry(state, session_id)
        marks = [m for m in entry.get("fingerprints", []) if m != fingerprint]
        marks.append(fingerprint)
        entry["fingerprints"] = marks[-keep:]

    update(_mutate)


def note_stats() -> Dict[str, Any]:
    state = load()
    stats = dict(state.get("stats") or {})
    stats["open"] = len([n for n in state.get("notes") or [] if n.get("status") == "open"])
    stats["retained"] = len(state.get("notes") or [])
    return stats


def bump_stat(key: str, amount: int = 1, *, error: str = "") -> None:
    def _mutate(state: Dict[str, Any]) -> None:
        stats = state.setdefault("stats", _empty_state()["stats"])
        stats[key] = int(stats.get(key) or 0) + amount
        if key == "llm_errors" and error:
            stats["last_error"] = error[:400]
            stats["last_error_at"] = time.time()

    update(_mutate)


def clear_session(session_id: str) -> None:
    def _mutate(state: Dict[str, Any]) -> None:
        (state.get("sessions") or {}).pop(session_id, None)

    update(_mutate)
