"""Smoke tests for you-should-know.

Stdlib only. Run from the repository root:

    python -m unittest discover -s tests -v

Every test points ``HERMES_HOME`` at a temporary directory, so nothing touches a
real Hermes profile.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_FILE = REPO_ROOT / "__init__.py"


def _ensure_hermes_constants():
    """Make ``hermes_constants.get_hermes_home`` available outside Hermes.

    When the tests run inside a Hermes checkout the real module is used. When
    they run from a plain checkout, a stub resolves the same contract — the
    ``HERMES_HOME`` environment variable — so the suite stays hermetic.
    """
    try:
        import hermes_constants  # noqa: F401
        return
    except ModuleNotFoundError:
        pass

    stub = types.ModuleType("hermes_constants")

    def get_hermes_home() -> Path:
        return Path(os.environ["HERMES_HOME"])

    stub.get_hermes_home = get_hermes_home
    sys.modules["hermes_constants"] = stub


def _load_plugin():
    """Import ``__init__.py`` as a module (the directory name has a hyphen)."""
    spec = importlib.util.spec_from_file_location("you_should_know_plugin", PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["you_should_know_plugin"] = module
    spec.loader.exec_module(module)
    return module


class FakeLlmResult:
    def __init__(self, parsed, model="fake-model"):
        self.parsed = parsed
        self.text = ""
        self.model = model


class FakeLlm:
    def __init__(self, parsed):
        self.parsed = parsed
        self.calls = []

    def complete_structured(self, **kwargs):
        self.calls.append(kwargs)
        return FakeLlmResult(self.parsed)


class FakeCtx:
    """The slice of PluginContext the plugin actually uses."""

    def __init__(self, parsed, settings=None):
        self.config = dict(settings or {})
        self.hooks = {}
        self.commands = {}
        self.llm = FakeLlm(parsed)

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def set_config(self, key, value):
        self.config[key] = value

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_command(self, name, handler, description="", args_hint=""):
        self.commands[name] = handler


def _tool_turn() -> list:
    """A conversation with tool activity, long enough for the transcript budget."""
    return [
        {"role": "user", "content": "Deploy the migration to the staging database and clean up afterwards."},
        {
            "role": "assistant",
            "content": "I will inspect the schema first, then apply the migration and drop the obsolete index.",
            "tool_calls": [
                {
                    "function": {
                        "name": "terminal",
                        "arguments": '{"command": "python migrate.py --drop-legacy-index"}',
                    }
                }
            ],
        },
        {
            "role": "tool",
            "name": "terminal",
            "content": "migration applied; legacy_index dropped; 1 row updated; backup kept at ./backups/pre-migrate.sqlite",
        },
        {
            "role": "assistant",
            "content": (
                "The migration is applied and the obsolete index is gone. I kept a backup in ./backups. "
                "Nothing else was changed, and the service was not restarted."
            ),
        },
    ]


class PluginSmokeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = self._tmp.name
        _ensure_hermes_constants()
        self.plugin = _load_plugin()

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_transcript_renderer_keeps_the_tail_and_strips_system(self):
        transcript = self.plugin.build_transcript(_tool_turn(), max_chars=4000)
        self.assertIn("TOOL RESULT (terminal)", transcript)
        self.assertIn("legacy_index dropped", transcript)
        self.assertNotIn("SYSTEM", transcript)

    def test_store_round_trip(self):
        store = self.plugin.store
        note = store.add_note(
            session_id="s1",
            turn_id="t1",
            phase="midturn",
            note="Legacy index was dropped; rollback needs a rebuild.",
            detail="migrate.py --drop-legacy-index removed legacy_index.",
            confidence=0.9,
            model="fake",
        )
        self.assertTrue(note["id"])
        open_note = store.latest_open_note(session_id="s1", max_age_seconds=900)
        self.assertEqual(open_note["id"], note["id"])
        store.dismiss(note["id"], "known")
        stats = store.note_stats()
        self.assertEqual(stats["known"], 1)
        self.assertEqual(stats["produced"], 1)
        self.assertIsNone(store.latest_open_note(session_id="s1", max_age_seconds=900))

    def test_hook_creates_one_note_end_to_end(self):
        ctx = FakeCtx(
            {
                "should_notify": True,
                "note": "Migration dropped legacy_index; rollback now needs a rebuild.",
                "detail": "terminal ran migrate.py --drop-legacy-index and reported legacy_index dropped.",
                "confidence": 0.92,
            }
        )
        self.plugin.register(ctx)
        self.assertEqual(
            set(ctx.hooks), {"pre_api_request", "post_llm_call", "on_session_end"}
        )
        self.assertIn("ysknow", ctx.commands)

        ctx.hooks["pre_api_request"](
            platform="desktop",
            session_id="session-abc",
            turn_id="turn-1",
            api_call_count=3,
            request_messages=_tool_turn(),
        )

        note = None
        deadline = time.time() + 3.0
        while time.time() < deadline and note is None:
            note = self.plugin.store.latest_open_note(
                session_id="session-abc", max_age_seconds=900
            )
            if note is None:
                time.sleep(0.05)

        self.assertIsNotNone(note, "side review did not produce a note")
        self.assertIn("legacy_index", note["note"])
        self.assertEqual(note["session_id"], "session-abc")
        self.assertEqual(len(ctx.llm.calls), 1)
        self.assertEqual(ctx.llm.calls[0]["purpose"], "youshouldknow.midturn")

        # A second identical finding inside the cooldown must not duplicate.
        ctx.hooks["pre_api_request"](
            platform="desktop",
            session_id="session-abc",
            turn_id="turn-1",
            api_call_count=4,
            request_messages=_tool_turn(),
        )
        time.sleep(0.15)
        self.assertEqual(len(ctx.llm.calls), 1, "cooldown did not suppress the second review")

    def test_messaging_platforms_are_skipped(self):
        ctx = FakeCtx(
            {"should_notify": True, "note": "x", "detail": "", "confidence": 0.99}
        )
        self.plugin.register(ctx)
        ctx.hooks["pre_api_request"](
            platform="telegram",
            session_id="session-tg",
            turn_id="turn-1",
            api_call_count=5,
            request_messages=_tool_turn(),
        )
        time.sleep(0.2)
        self.assertEqual(ctx.llm.calls, [])
        self.assertIsNone(
            self.plugin.store.latest_open_note(session_id="session-tg", max_age_seconds=900)
        )

    def test_both_workers_preserve_calling_context(self):
        import contextvars
        import threading
        from unittest.mock import patch

        scope = contextvars.ContextVar("profile")
        seen = []
        done = threading.Event()

        def review(ctx, *, phase, **kwargs):
            seen.append((phase, scope.get(None)))
            done.set()

        ctx = FakeCtx({})
        self.plugin.register(ctx)
        with patch.object(self.plugin, "_review", review):
            for phase, hook in [("midturn", "pre_api_request"), ("end", "post_llm_call")]:
                done.clear()
                token = scope.set(phase + "-profile")
                try:
                    ctx.hooks[hook](platform="desktop", session_id=phase, turn_id="t",
                                    api_call_count=3, conversation_history=_tool_turn(),
                                    assistant_response="Long reply. " * 50)
                finally:
                    scope.reset(token)
                self.assertTrue(done.wait(3))
        self.assertEqual(seen, [("midturn", "midturn-profile"), ("end", "end-profile")])

    def test_command_status_and_toggle(self):
        ctx = FakeCtx({"should_notify": False, "note": "", "confidence": 0})
        self.plugin.register(ctx)
        handler = ctx.commands["ysknow"]
        self.assertIn("enabled=True", handler("status"))
        self.assertIn("off", handler("off").lower())
        self.assertFalse(ctx.config["enabled"])
        self.assertIn("on", handler("on").lower())
        self.assertTrue(ctx.config["enabled"])


if __name__ == "__main__":
    unittest.main()
