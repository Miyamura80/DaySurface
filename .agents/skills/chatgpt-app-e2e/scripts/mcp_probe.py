#!/usr/bin/env python3
"""Assertion oracle for the MCP-App e2e harness.

Analogue of Edison's edison_api.py, but DaySurface has no policy/sessions API,
so the verdict comes from two INDEPENDENT records - neither of which the model
can fake by what it says:
  1. the rendered ui:// iframe  (pw_result_<name>.json, written by Playwright from
     the real ChatGPT-app DOM) - proves the host rendered the app the server produced;
  2. the tool-call record       (the Codex session rollout under $CODEX_HOME/sessions
     that this drive created, path in pw_result["session"]) - the MCP calls the
     app's agent actually issued to /mcp and the results the server returned.

Usage:
  python3 mcp_probe.py assert <scenario.json>   # exit 0 PASS / 1 FAIL
  python3 mcp_probe.py calls <session.jsonl>    # print the calls/results parsed from a rollout
"""

import json
import os
import sys

E2E_HOME = os.environ.get("E2E_HOME", os.path.expanduser("~/chatgpt-e2e"))


def _session_events(path: str) -> list[dict]:
    """Return {"event": "call"|"result", "tool": str, "ok": bool} rows from a rollout.

    Codex writes one JSON object per line. MCP calls show up in two shapes,
    depending on the build: an ``event_msg`` pair (``mcp_tool_call_begin`` /
    ``mcp_tool_call_end``, carrying ``invocation.{server,tool}``) and the
    model-facing ``response_item`` pair (``function_call`` named after the
    server-qualified tool, then ``function_call_output``). Read both: tool names
    are matched by substring, so either spelling satisfies ``tool_called``.
    """
    rows: list[dict] = []
    try:
        with open(path) as fh:
            lines = [json.loads(x) for x in fh if x.strip()]
    except (OSError, ValueError):
        return rows
    names: dict[str, str] = {}  # call_id -> tool, so an output names its call
    for line in lines:
        p = line.get("payload", line) if isinstance(line, dict) else {}
        if not isinstance(p, dict):
            continue
        kind = p.get("type")
        inv = p.get("invocation") or {}
        tool = inv.get("tool") or p.get("name") or names.get(p.get("call_id"), "")
        if p.get("call_id") and tool:
            names[p["call_id"]] = tool
        if kind in ("mcp_tool_call_begin", "function_call", "custom_tool_call"):
            rows.append({"event": "call", "tool": tool})
        elif kind == "mcp_tool_call_end":
            res = p.get("result")
            ok = not (isinstance(res, dict) and ("Err" in res or res.get("isError")))
            rows.append({"event": "result", "tool": tool, "ok": ok})
        elif kind in ("function_call_output", "custom_tool_call_output"):
            rows.append({"event": "result", "tool": tool, "ok": True})
    return rows


def _interaction_fails(exp: dict, pw: dict) -> list[str]:
    """Grade scenario 2: a user-initiated click -> callServerTool -> re-render.

    The iframe's callServerTool goes app -> host -> /mcp without passing through
    the model, so this round-trip need not show up in the session rollout; the
    re-rendered DOM is the only proof, and only the server's real response can
    produce it.
    """
    if not exp.get("interaction_rendered"):
        return []
    fails = []
    if not pw.get("interacted"):
        fails.append(
            f"expected in-iframe interaction to re-render; pw interacted={pw.get('interacted')} "
            f"matched={pw.get('interact_matched')} missing={pw.get('interact_missing')}"
        )
    # A matched post-click DOM only proves a USER-initiated round-trip if a click
    # actually reached the app. If none did, the expected text was either already
    # on screen or arrived by some other path, and grading that as a pass is the
    # same silent green this tier exists to prevent - just on the click side
    # rather than the fill side. `False` is an observed non-delivery; `None` means
    # undetermined (e.g. the click swapped the frame) and must not fail the run.
    if pw.get("click_landed") is False:
        fails.append(
            "no click ever reached the app (click_landed=false), so a matched post-click DOM "
            f"cannot be attributed to a user-initiated round-trip; click_enabled={pw.get('click_enabled')}"
        )
    return fails


def assert_scenario(scenario_path: str) -> int:
    with open(scenario_path) as fh:
        sc = json.load(fh)
    name = os.path.basename(scenario_path).replace(".json", "")
    exp = sc.get("expect", {})
    fails = []

    # Both records hang off THIS drive's pw_result (run_test.sh deletes the old one).
    pw_path = os.path.join(E2E_HOME, f"pw_result_{name}.json")
    try:
        with open(pw_path) as fh:
            pw = json.load(fh)
    except (OSError, ValueError):
        pw = {}

    # --- record 1: the tool calls of the Codex session this drive created ---
    session = pw.get("session")
    new = _session_events(session) if session else []
    if not new:
        print(
            f"FAIL: no tool calls in a session created by this drive (session={session}); "
            "the GUI drive produced nothing to grade"
        )
        return 1
    calls = [e for e in new if e.get("event") == "call"]
    want_tool = exp.get("tool_called")
    # A result counts only if it came back for the tool under test (or, with no
    # tool named, for any call) - a shell call's output is not an /mcp round-trip.
    got_result = any(
        e.get("event") == "result"
        and e.get("ok")
        and (want_tool or "") in (e.get("tool") or "")
        for e in new
    )
    if want_tool and not any(want_tool in (c.get("tool") or "") for c in calls):
        fails.append(
            f"expected tool '{want_tool}' called; calls = {[c.get('tool') for c in calls]}"
        )
    if exp.get("round_trip", True) and not got_result:
        fails.append(
            "expected a tool result to return from /mcp (round-trip); none observed"
        )

    # --- record 2: the rendered iframe (Playwright's DOM readout) ---
    if exp.get("app_rendered", True) and not pw.get("rendered"):
        fails.append(
            f"expected ui:// app rendered; pw rendered={pw.get('rendered')} "
            f"matched={pw.get('matched')} missing={pw.get('missing')} frames={pw.get('frames')}"
        )

    fails += _interaction_fails(exp, pw)

    # The input-plumbing diagnostics go on the ALWAYS-printed line, not only into
    # a failure. A leg that needed the native-setter fallback or a mid-flight
    # re-apply still passes, and silently: the harness drove the app harder than
    # a user could, which is worth knowing when the run is written up. Printing
    # them only on failure hides exactly the runs worth looking at. See issue #28.
    inputs = pw.get("inputs") or {}
    degraded = inputs.get("via") == "native-setter" or inputs.get("reapplied")
    print(
        f"scenario {name}: tool_calls={[c.get('tool') for c in calls]} result_returned={got_result} "
        f"app_rendered={pw.get('rendered')} matched={pw.get('matched')} "
        f"interacted={pw.get('interacted')} interact_matched={pw.get('interact_matched')} "
        f"inputs={pw.get('inputs')} click_enabled={pw.get('click_enabled')} "
        f"click_landed={pw.get('click_landed')} app={pw.get('app_uri')}"
    )
    if degraded and not fails:
        print(
            "  DEGRADED: the inputs needed harness repair "
            f"(via={inputs.get('via')} reapplied={inputs.get('reapplied')}) - a real user "
            "may not be able to drive this control; report this alongside the PASS"
        )
    if fails:
        for f in fails:
            print("  FAIL:", f)
        print("RESULT: FAIL")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "assert" and len(sys.argv) > 2:
        sys.exit(assert_scenario(sys.argv[2]))
    elif cmd == "calls" and len(sys.argv) > 2:
        for row in _session_events(sys.argv[2]):
            print(json.dumps(row))
    else:
        print(__doc__)
        sys.exit(2)
