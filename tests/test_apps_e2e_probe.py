"""Fast checks on the L4 ChatGPT-app harness's grader (no app, no model, no Node).

The L4 tier (``tests/test_apps_e2e.py``) is opt-in and heavy, so its oracle,
``mcp_probe.py``, would otherwise only ever be exercised by real runs - and a
grader that wrongly says PASS looks exactly like a healthy suite. These tests
pin the two ways it could say PASS without evidence:

* a failed tool call counted as a successful round-trip (the log lines below are
  shapes recorded from real ChatGPT-app runs), and
* a scenario whose expected iframe text is already in the app's static bundle,
  so the DOM check would pass on an empty app shell in any host that renders
  the shell before (or without) a successful tool result.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from tests.test_template import TestTemplate, slow_test

_REPO = Path(__file__).resolve().parents[1]
_HARNESS = _REPO / ".agents/skills/chatgpt-app-e2e/scripts"
_SCENARIOS = sorted((_HARNESS / "scenarios").glob("*.json"))


def _load_probe():
    # The harness script is not a package (it lives under .agents/), so it can
    # only be loaded by path; the path is fixed to this repo's own file.
    spec = importlib.util.spec_from_file_location(  # noqa: TID251 - load the in-repo harness script, not arbitrary input
        "mcp_probe", _HARNESS / "mcp_probe.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


probe = _load_probe()


def _line(payload: dict) -> str:
    return json.dumps({"type": "response_item", "payload": payload})


def _call(call_id: str, name: str) -> str:
    return _line(
        {
            "type": "function_call",
            "name": name,
            "namespace": "mcp__srv",
            "call_id": call_id,
        }
    )


def _output(call_id: str, output: object) -> str:
    return _line({"type": "function_call_output", "call_id": call_id, "output": output})


_OK_JSON = (
    'Wall time: 0.2659 seconds\nOutput:\n{"gmail_connected":false,"subscriptions":[]}'
)
# Recorded from real runs: both were graded as successful round-trips before.
_TOOL_ERROR = [
    {"type": "input_text", "text": "Wall time: 0.5498 seconds\nOutput:"},
    {"type": "input_text", "text": "Error executing tool gmail_list_inbox"},
]
_APPROVAL_REFUSED = [
    {"type": "input_text", "text": "Wall time: 0.0061 seconds\nOutput:"},
    {
        "type": "input_text",
        "text": "MCP tool call requires approval, but approval policy is never",
    },
]


def _graded(rows: list[dict]) -> list[dict]:
    """Rows without the raw result ``text`` (kept for ``result_contains``)."""
    return [{k: v for k, v in r.items() if k != "text"} for r in rows]


def _write_session(tmp_path: Path, *lines: str) -> str:
    path = tmp_path / "rollout.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return str(path)


class TestSessionEvents(TestTemplate):
    @pytest.mark.parametrize(
        ("output", "ok"),
        [
            (_OK_JSON, True),
            (_TOOL_ERROR, False),
            (_APPROVAL_REFUSED, False),
            ("Wall time: 0.1 seconds\nOutput:\n", False),
            ('Wall time: 0.1 seconds\nOutput:\n{"isError": true}', False),
            (None, False),
        ],
    )
    def test_function_call_output(self, tmp_path, output, ok):
        rows = probe._session_events(
            _write_session(
                tmp_path, _call("c1", "webhook_settings"), _output("c1", output)
            )
        )
        assert _graded(rows) == [
            {"event": "call", "tool": "webhook_settings"},
            {"event": "result", "tool": "webhook_settings", "ok": ok},
        ]
        assert rows[1]["text"] == probe._plain_text(output)

    @pytest.mark.parametrize(
        ("result", "ok"),
        [
            ({"Ok": {"content": [], "structuredContent": {}}}, True),
            ({"Ok": {"content": [], "isError": True}}, False),
            ({"Err": "transport closed"}, False),
            ({}, False),
            ({"Ok": None}, False),
            ({"Ok": {"isError": False}}, False),
            (None, False),
        ],
    )
    def test_mcp_tool_call_end(self, tmp_path, result, ok):
        end = _line(
            {
                "type": "mcp_tool_call_end",
                "call_id": "c1",
                "invocation": {"server": "srv", "tool": "webhook_settings"},
                "result": result,
            }
        )
        rows = probe._session_events(_write_session(tmp_path, end))
        assert _graded(rows) == [
            {"event": "result", "tool": "webhook_settings", "ok": ok}
        ]
        assert rows[0]["text"] == probe._plain_text(result)


class TestAssertScenario(TestTemplate):
    def test_rendered_shell_after_failed_call_is_a_fail(
        self, tmp_path, monkeypatch, capsys
    ):
        """The scenario that must fail: the iframe rendered and matched, but the
        tool call errored. Before the fix this graded PASS."""
        monkeypatch.setattr(probe, "E2E_HOME", str(tmp_path))
        session = _write_session(
            tmp_path, _call("c1", "webhook_settings"), _output("c1", _TOOL_ERROR)
        )
        (tmp_path / "pw_result_demo.json").write_text(
            json.dumps({"session": session, "rendered": True, "matched": ["Settings"]})
        )
        scenario = tmp_path / "demo.json"
        scenario.write_text(
            json.dumps(
                {"expect": {"tool_called": "webhook_settings", "round_trip": True}}
            )
        )
        assert probe.assert_scenario(str(scenario)) == 1
        assert "RESULT: FAIL" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("output", "want", "code"),
        [
            (_OK_JSON, ["subscriptions"], 0),
            (_OK_JSON, ["Board pack"], 1),
            # Text in a failed result does not count, even when it matches.
            (_TOOL_ERROR, ["gmail_list_inbox"], 1),
            # Matched unescaped: the tool's JSON carries \u00eb and \" escapes
            # (json.dumps default), which a raw substring match would miss.
            (
                "Wall time: 0.1 seconds\nOutput:\n"
                + json.dumps({"to": "Zoë", "s": '"final"'}),
                ["Zoë", '"final"'],
                0,
            ),
        ],
    )
    def test_result_contains(self, tmp_path, monkeypatch, capsys, output, want, code):
        """``result_contains`` grades the tool-under-test's successful payload,
        for a headless tool whose answer never reaches the iframe."""
        monkeypatch.setattr(probe, "E2E_HOME", str(tmp_path))
        session = _write_session(
            tmp_path, _call("c1", "webhook_settings"), _output("c1", output)
        )
        (tmp_path / "pw_result_demo.json").write_text(
            json.dumps({"session": session, "rendered": True})
        )
        scenario = tmp_path / "demo.json"
        scenario.write_text(
            json.dumps(
                {
                    "expect": {
                        "tool_called": "webhook_settings",
                        "round_trip": False,
                        "result_contains": want,
                    }
                }
            )
        )
        assert probe.assert_scenario(str(scenario)) == code
        capsys.readouterr()


class TestScenarioOracles(TestTemplate):
    @pytest.mark.parametrize("scenario", _SCENARIOS, ids=lambda p: p.stem)
    def test_dom_check_needs_tool_data(self, scenario):
        """At least one expected string must be absent from the app's static
        bundle: otherwise the app shell alone satisfies the DOM check, and a
        failed tool call can still grade PASS on it."""
        sc = json.loads(scenario.read_text())
        app = sc["app_uri"].rsplit("/", 1)[-1]
        bundle = (_REPO / "mcp_server/apps" / app / "dist/mcp-app.html").read_text()
        expected = sc["expect"].get("dom_contains", [])
        assert expected, f"{scenario.name}: no dom_contains to grade the render on"
        data_only = [s for s in expected if s not in bundle]
        assert data_only, (
            f"{scenario.name}: every expected string {expected} is already in "
            f"{app}/dist/mcp-app.html, so an empty app shell passes the DOM check; "
            "expect at least one string only seeded data can produce"
        )


class TestSeedFixtures(TestTemplate):
    @slow_test  # three seed.py subprocesses, each importing the app (~20s)
    def test_reseed_refreshes_fixtures_without_minting_keys(self, tmp_path):
        """up.sh seeds a fresh DB once, then re-applies fixtures on every bring-up
        (E2E_SEED_FIXTURES_ONLY=1). Repeating both must leave one API key and one
        seeded webhook, which the settings scenarios expect to see."""
        db = tmp_path / "e2e.db"
        env = {
            **os.environ,
            "DEV_ENV": "dev",
            "BACKEND_DB_URI": f"sqlite:///{db}",
            "E2E_USER_ID": "e2e-user",
            # a valid key of the test's own, so a developer's .env can't break it
            "GOOGLE_TOKEN_ENC_KEY": Fernet.generate_key().decode(),
        }
        for fixtures_only in ("0", "1", "1"):
            out = subprocess.run(
                [sys.executable, str(_HARNESS / "seed.py")],
                cwd=_REPO,
                env={**env, "E2E_SEED_FIXTURES_ONLY": fixtures_only},
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            if fixtures_only == "1":
                assert not out, "a fixtures-only seed must not print (mint) a key"
        with sqlite3.connect(db) as conn:
            keys = conn.execute("select count(*) from api_keys").fetchone()[0]
            hooks = conn.execute(
                "select user_id, url from webhook_subscriptions"
            ).fetchall()
        assert keys == 1
        assert hooks == [("e2e-user", "https://seeded-hook.e2e.example/settings")]
